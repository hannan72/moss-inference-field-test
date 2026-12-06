"""Small client for the work sample. Python standard library only.

- No SDK: SDKs retry on their own, which would hide errors. Nothing here is retried, because a repeated POST could bill twice.
- Every billable call is reserved in the spend ledger first (ledger.py).
- Every call is logged, with the project id and key removed.
- Guards: one model, no vendor models, no vendor keys, no MCP servers, practice sites only.
- Nothing reaches Moss unless a script is run with --live. Without it, a fake server on this machine answers.
"""
import argparse
import contextlib
import hashlib
import http.client
import json
import os
import re
import ssl
import sys
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import quote, urlsplit

from ledger import LIVE_LEDGER, Ledger, SpendStop

HERE = Path(__file__).resolve().parent
LIVE_BASE = "https://inference.moss.dev/v1"
LIVE_MANAGE = "https://service.usemoss.dev/v1/manage"
CHAT, RESP, TASKS = "/chat/completions", "/responses", "/tasks"
MODEL, INDEX = "moss/fastlane-1", "shop-faq"
CONTEXT = 262_144

# What a request may name. The two "does-not-exist" names only check the refusal.
INFERENCE_MODELS = {None, MODEL, "moss", "moss/does-not-exist"}
TASK_MODELS = {"moss-fast", "moss-does-not-exist"}
SITES = {"books.toscrape.com", "quotes.toscrape.com", "the-internet.herokuapp.com", "example.com", "does-not-exist.invalid"}
MAX_TASK_USD = 0.15

# Public prices on 25 Nov 2026, in USD
PRICE_IN, PRICE_CACHED, PRICE_OUT, PRICE_RETRIEVAL = 0.25e-6, 0.03e-6, 1.75e-6, 0.0005

KEEP_HEADERS = ("content-type", "x-moss-request-id", "x-ratelimit-limit-requests", "x-ratelimit-remaining-requests", "x-ratelimit-reset-requests",
                "x-ratelimit-limit-tokens", "x-ratelimit-remaining-tokens", "x-ratelimit-reset-tokens", "retry-after", "x-should-retry", "idempotent-replayed")
PRESENT_ONLY = ("x-moss-retrieve-ms",)  # only whether it was there; this suite does not measure speed


# an error message may name the project or organisation by another id
OTHER_IDS = re.compile(r"\b(project|organi[sz]ation|org|workspace|account)\s+(?=[\w-]*\d)[\w-]{6,}", re.I)

# a reply may hold a signed address, such as a live view or a download
URL_SECRETS = re.compile(r"([?&](?:token|access_token|sig|signature|key|X-Amz-[A-Za-z-]+)=)[^&\s\"'\\]+", re.I)


class GuardError(Exception):
    """A script tried something this work sample does not allow. Ends the whole run."""


class Reply:
    def __init__(self, status, headers, raw):
        self.status, self.headers, self.raw, self.call, self.cost = status, headers, raw, None, 0.0
        try:
            self.json = json.loads(raw)
        except ValueError:
            self.json = None

    @property
    def body(self):
        return self.json if isinstance(self.json, dict) else {}

    @property
    def error(self):
        e = self.body.get("error")
        return e if isinstance(e, dict) else {}

    @property
    def usage(self):
        u = self.body.get("usage")
        return u if isinstance(u, dict) else {}

    @property
    def request_id(self):
        return self.headers.get("x-moss-request-id")


class Stream(Reply):
    """A streamed reply: the SSE data strings, and the parsed ones."""

    def __init__(self, status, headers, raw, data, bad_utf8, cut):
        super().__init__(status, headers, raw)
        self.data, self.bad_utf8, self.cut = data, bad_utf8, cut
        self.events = []
        for d in data:
            with contextlib.suppress(ValueError):
                if d != "[DONE]":
                    self.events.append(json.loads(d))

    @property
    def usage(self):
        for e in reversed(self.events):
            u = e.get("usage") or (e.get("response") or {}).get("usage")
            if u:
                return u
        return {}


def retry_after(rep):
    """Seconds to wait, 0 when the header is missing or not a number."""
    try:
        return float(rep.headers.get("retry-after") or 0)
    except ValueError:
        return 0.0


def count(usage, *names):
    for n in names:
        if isinstance(usage.get(n), int):
            return usage[n]
    return 0


def tokens(usage):
    """(prompt, cached, reply) tokens, from either API's field names."""
    details = usage.get("prompt_tokens_details") or usage.get("input_tokens_details") or {}
    return count(usage, "prompt_tokens", "input_tokens"), count(details, "cached_tokens"), count(usage, "completion_tokens", "output_tokens")


def price(usage, retrievals=0):
    prompt, cached, reply = tokens(usage)
    return (prompt - cached) * PRICE_IN + cached * PRICE_CACHED + reply * PRICE_OUT + retrievals * PRICE_RETRIEVAL


def searches(body, headers):
    """Retrievals billed before the model runs."""
    h = {k.lower(): v for k, v in (headers or {}).items()}
    return 1 if h.get("x-moss-indexes") and h.get("x-moss-retrieve", "on") != "off" else 0


def worst_case(body, headers):
    """The most one call can cost: one token per byte sent, all the reply tokens it may have, and its searches."""
    if not isinstance(body, dict):
        return 0.001
    sent = min(len(json.dumps(body, ensure_ascii=False).encode()), CONTEXT) + 6_000  # room for retrieved facts and a project prompt
    limit = body.get("max_output_tokens", body.get("max_tokens"))
    reply = limit if isinstance(limit, int) and limit > 0 else CONTEXT
    n = body.get("n") if isinstance(body.get("n"), int) else 1
    usd = sent * PRICE_IN + reply * max(1, n) * PRICE_OUT + searches(body, headers) * PRICE_RETRIEVAL
    tools = body.get("tools") if isinstance(body.get("tools"), list) else []
    if any(isinstance(t, dict) and t.get("type") == "moss_search" for t in tools):
        usd += 0.10  # up to 10 rounds of 8 searches
    return usd


def shorten(value, limit=20_000):
    """Keeps log lines readable: a very long body becomes its size and its start."""
    if isinstance(value, bytes):
        value = value.decode("utf-8", "replace")
    s = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return value if len(s) <= limit else {"cut": True, "characters": len(s), "start": s[:300]}


class Moss:
    def __init__(self, out, base, manage, pid, key, pause=0.0):
        if len(pid) < 6 or len(key) < 8:
            raise SystemExit("The project id or key is too short to remove from the logs safely.")
        self.base, self.manage_url, self.pid, self.key, self.pause = base.rstrip("/"), manage, pid, key, pause
        self.live = urlsplit(base).hostname != "127.0.0.1"
        self.out = Path(out)
        self.out.mkdir(parents=True, exist_ok=True)
        self.ledger = Ledger(self.out / "ledger.jsonl")
        self.run, self.group, self.test = time.strftime("%m%d-%H%M%S"), "misc", "-"
        self.own_page = None
        self._n, self._last, self._lock = 0, 0.0, threading.Lock()
        self._hide = []
        for secret, label in ((key, "<key>"), (pid, "<project>")):
            forms = {secret, quote(secret, safe=""), json.dumps(secret)[1:-1]}
            self._hide += [(re.compile(re.escape(f), re.I), label) for f in sorted(forms, key=len, reverse=True)]

    # --- logging -------------------------------------------------------------
    def redact(self, text):
        for pattern, label in self._hide:
            text = pattern.sub(label, text)
        return URL_SECRETS.sub(r"\1<hidden>", OTHER_IDS.sub(r"\1 <id>", text))

    def write(self, row):
        line = self.redact(json.dumps({"t": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "test": self.test, **row}, ensure_ascii=False))
        if self.key.lower() in line.lower() or self.pid.lower() in line.lower():
            raise GuardError("the project id or key survived redaction, so nothing was written")
        with self._lock, open(self.out / f"{self.group}.jsonl", "a", encoding="utf-8", errors="backslashreplace") as f:
            f.write(line + "\n")

    def log_call(self, method, path, body, headers, auth, rep=None, error=None, stream=False, keep_body=True):
        with self._lock:
            self._n += 1
            call = f"{self.run}-{self._n:03d}"
        row = {"kind": "call", "call": call, "method": method, "path": path, "auth": auth, "send_headers": headers or {}, "request": shorten(body)}
        if rep is not None:
            row.update(status=rep.status, headers={k: v for k, v in rep.headers.items() if k in KEEP_HEADERS}, request_id=rep.request_id,
                       usage=rep.usage or None, cost_usd=round(rep.cost, 6))
            row["headers"].update({k: "present" for k in PRESENT_ONLY if k in rep.headers})
            if stream and rep.status == 200:
                row.update(events=shorten(rep.data, 40_000), stopped_early=rep.cut, lines_not_utf8=rep.bad_utf8)
            elif not keep_body:
                row["reply"] = {"bytes": len(rep.raw), "sha256": hashlib.sha256(rep.raw).hexdigest()}
            else:
                row["reply"] = shorten(rep.json if rep.json is not None else rep.raw)
        if error:
            row["error"] = error
        self.write(row)
        return call

    # --- guards --------------------------------------------------------------
    def _guard(self, path, body, headers):
        if any(k.lower() == "x-moss-provider-key" for k in headers or {}):
            raise GuardError("no vendor keys in this suite")
        if not isinstance(body, dict):
            return
        tools = body.get("tools") if isinstance(body.get("tools"), list) else []
        if any(isinstance(t, dict) and t.get("type") == "mcp" for t in tools):
            raise GuardError("no MCP servers in this suite")
        if path in (CHAT, RESP) and body.get("model") not in INFERENCE_MODELS:
            raise GuardError(f"model {body.get('model')!r} is not allowed")
        if path == TASKS:
            if body.get("model") not in TASK_MODELS:
                raise GuardError(f"task model {body.get('model')!r} is not allowed (leaving it out runs a dearer one)")
            env = body.get("environment") if isinstance(body.get("environment"), dict) else {}
            url = env.get("start_url")
            if url and urlsplit(url).hostname not in SITES and url != self.own_page:
                raise GuardError(f"{urlsplit(url).hostname} is not a practice site")

    # --- http ----------------------------------------------------------------
    def _authorization(self, auth):
        return {"normal": f"Bearer {self.pid}:{self.key}", "none": None, "made-up key": "Bearer nobody:nothing-real",
                "key and id swapped": f"Bearer {self.key}:{self.pid}", "no colon": f"Bearer {self.pid}{self.key}", "key only": f"Bearer {self.key}",
                "id only": f"Bearer {self.pid}", "scheme missing": f"{self.pid}:{self.key}"}[auth]

    def _pace(self):
        with self._lock:
            wait = self._last + self.pause - time.monotonic()
            self._last = time.monotonic() + max(0, wait)
        if wait > 0:
            time.sleep(wait)

    @staticmethod
    def _open(url):
        u = urlsplit(url)
        if u.scheme == "https":
            return http.client.HTTPSConnection(u.hostname, u.port, timeout=200, context=ssl.create_default_context())
        if u.hostname != "127.0.0.1":
            raise GuardError("plain http is only for the offline server")
        return http.client.HTTPConnection(u.hostname, u.port, timeout=30)

    def _send(self, method, url, data, headers):
        conn, u = self._open(url), urlsplit(url)
        try:
            conn.request(method, u.path + (f"?{u.query}" if u.query else ""), data, headers)
        except (BrokenPipeError, ConnectionResetError):
            pass  # the server may have answered before it had the whole body, so read the answer if there is one
        return conn, conn.getresponse()

    def _start(self, method, path, body, headers, auth, reserve):
        self._guard(path, body, headers)
        hold = None
        if method == "POST" and path in (CHAT, RESP):
            usd = worst_case(body, headers) if reserve is None else reserve
            hold = (self.ledger.reserve("inference", usd, self.test), usd)
        self._pace()
        h = {"Content-Type": "application/json", "User-Agent": "moss-field-test/1", **(headers or {})}
        if self._authorization(auth):
            h["Authorization"] = self._authorization(auth)
        data = body if body is None or isinstance(body, bytes) else body.encode() if isinstance(body, str) else json.dumps(body).encode()
        return hold, data, h

    def _settle(self, hold, rep, body, headers):
        if not hold:
            return
        key, usd = hold
        if rep.status == 424 or rep.status >= 500 or (rep.status < 300 and not rep.usage):
            rep.cost = usd
            self.ledger.settle(key, usd, f"status {rep.status}, no usage reported: counted in full")
        elif rep.status >= 400:
            self.ledger.settle(key, 0, f"refused with {rep.status}")
        else:
            rep.cost = price(rep.usage, searches(body, headers) + tool_searches(rep))
            self.ledger.settle(key, rep.cost, "from usage")

    def _after(self, rep):
        if rep.status == 429 and rep.error.get("code") == "usage_limit_exceeded":
            raise SpendStop("Moss says the credits are used up")
        if rep.status == 429 and self.group != "b9":
            time.sleep(min(retry_after(rep) or 2, 30) if self.live else 0)

    def call(self, method, path, body=None, headers=None, auth="normal", reserve=None, log=True, keep_body=True):
        """One request, never retried."""
        hold, data, h = self._start(method, path, body, headers, auth, reserve)
        try:
            conn, r = self._send(method, self.base + path, data, h)
            raw = r.read()
            conn.close()
        except (OSError, http.client.HTTPException) as e:  # the reservation stays open and counts in full
            self.log_call(method, path, body, headers, auth, error=repr(e))
            raise
        rep = Reply(r.status, {k.lower(): v for k, v in r.getheaders()}, raw)
        self._settle(hold, rep, body, headers)
        if log:
            rep.call = self.log_call(method, path, body, headers, auth, rep, keep_body=keep_body)
        self._after(rep)
        return rep

    def stream(self, path, body, headers=None, stop_after=None, reserve=None):
        """One streamed request. stop_after hangs up after that many data lines."""
        body = {**body, "stream": True}
        hold, data, h = self._start("POST", path, body, headers, "normal", reserve)
        lines, bad, cut, raw = [], 0, False, b""
        try:
            conn, r = self._send("POST", self.base + path, data, h)
            if r.status != 200:
                raw = r.read()
            else:
                while line := r.readline():
                    if not line.startswith(b"data:"):
                        continue
                    chunk = line[5:].strip()
                    try:
                        lines.append(chunk.decode("utf-8"))
                    except UnicodeDecodeError:
                        bad += 1
                        lines.append(chunk.decode("utf-8", "replace"))
                    if stop_after and len(lines) >= stop_after:
                        cut = True
                        break
            conn.close()
        except (OSError, http.client.HTTPException) as e:
            self.log_call("POST", path, body, headers, "normal", error=repr(e), stream=True)
            raise
        rep = Stream(r.status, {k.lower(): v for k, v in r.getheaders()}, raw, lines, bad, cut)
        self._settle(hold, rep, body, headers)
        rep.call = self.log_call("POST", path, body, headers, "normal", rep, stream=True)
        self._after(rep)
        return rep

    def manage(self, action, **fields):
        """The index API. Reading is free; building the small index is reserved at one cent."""
        hold = self.ledger.reserve("inference", 0.01, f"index {action}") if action in ("startBuild", "addDocs") else None
        self._pace()
        body = {"action": action, "projectId": self.pid, **fields}
        conn, r = self._send("POST", self.manage_url, json.dumps(body).encode(),
                             {"Content-Type": "application/json", "User-Agent": "moss-field-test/1", "x-service-version": "v1", "x-project-key": self.key})
        rep = Reply(r.status, {k.lower(): v for k, v in r.getheaders()}, r.read())
        conn.close()
        if hold:
            self.ledger.settle(hold, 0.01 if rep.status < 300 else 0, "ingest estimate")
        shown = {**rep.body, "uploadUrl": "<upload url, signed>"} if "uploadUrl" in rep.body else rep.json
        clean = Reply(rep.status, rep.headers, json.dumps(shown).encode() if rep.json is not None else rep.raw)
        rep.call = self.log_call("POST", f"manage:{action}", {k: v for k, v in fields.items()}, None, "project key header", clean)
        return rep

    def upload(self, url, data):
        """Sends index documents to the signed address Moss gave. The address itself is never logged."""
        host = urlsplit(url).hostname or ""
        if not (host == "127.0.0.1" if not self.live else url.startswith("https://") and host.endswith(".r2.cloudflarestorage.com")):
            raise GuardError("the upload address is not on the documented host, so nothing was sent")
        conn, r = self._send("PUT", url, data, {})
        r.read()
        conn.close()
        self.write({"kind": "call", "method": "PUT", "path": "<upload url, signed>", "status": r.status, "bytes": len(data)})
        return r.status


def tool_searches(rep):
    """moss_search calls in a reply, from either API."""
    body = rep.body
    if isinstance(rep, Stream):
        finals = [e["response"] for e in rep.events if isinstance(e.get("response"), dict)]
        body = finals[-1] if finals else {}
        steps = [e["moss_tool_step"] for e in rep.events if isinstance(e.get("moss_tool_step"), dict) and e["moss_tool_step"].get("type") == "call"]
        if steps:
            return sum(s.get("name") == "moss_search" for s in steps)
    items = body.get("output") if isinstance(body.get("output"), list) else []
    n = sum(1 for i in items if isinstance(i, dict) and i.get("type") == "mcp_call" and i.get("name") == "moss_search")
    steps = body.get("moss_tool_steps") if isinstance(body.get("moss_tool_steps"), list) else []
    calls = [s for s in steps if isinstance(s, dict) and s.get("name") == "moss_search"]
    return n + (sum(s.get("type") == "call" for s in calls) or len(calls))


class Report:
    """PASS: matches the docs or the checked answer. DIFFERS: does not. NOTE: recorded, not judged.
    ERROR: the check could not run. SKIP: left out on purpose."""

    def __init__(self, moss, quiet=False):
        self.m, self.rows, self.quiet = moss, [], quiet

    def start(self, test):
        self.m.group = self.m.test = test

    def add(self, case, verdict, expected, got, *replies):
        row = {"kind": "check", "test": self.m.test, "case": case, "verdict": verdict, "expected": str(expected), "got": str(got)[:1500],
               "calls": [r.call for r in replies if r is not None and r.call], "request_ids": [r.request_id for r in replies if r is not None and r.request_id]}
        self.rows.append(row)
        self.m.write(row)
        if not self.quiet:
            print(f"{verdict:8}{self.m.test:4}{case}: {self.m.redact(str(got))[:110]}")

    def check(self, case, ok, expected, got, *replies, judge_busy=False):
        busy = [] if judge_busy else [r.status for r in replies if r is not None and (r.status == 429 or r.status >= 500)]
        if busy and not ok:
            return self.add(case, "ERROR", expected, f"not judged, the server answered {busy}: {got}", *replies)
        self.add(case, "PASS" if ok else "DIFFERS", expected, got, *replies)

    def note(self, case, got, *replies, expected="not documented, recorded only"):
        self.add(case, "NOTE", expected, got, *replies)

    def refused(self, case, r, status, code=None, typ=None):
        ok = r.status == status and code in (None, r.error.get("code")) and typ in (None, r.error.get("type"))
        got = f"{r.status} type={r.error.get('type')} code={r.error.get('code')} message={str(r.error.get('message'))[:140]}"
        self.check(case, ok, " ".join(str(x) for x in (status, typ, code) if x), got, r)

    @contextlib.contextmanager
    def block(self, case):
        """One failing check does not stop the others. A spend stop or a guard does."""
        try:
            yield
        except (SpendStop, GuardError):
            raise
        except Exception as e:
            self.add(case, "ERROR", "the check can run", repr(e))

    def totals(self):
        return {v: sum(r["verdict"] == v for r in self.rows) for v in ("PASS", "DIFFERS", "NOTE", "ERROR", "SKIP")}


def arguments(doc, groups=None):
    ap = argparse.ArgumentParser(description=doc, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--live", action="store_true", help="really call Moss (needs MOSS_PROJECT_ID and MOSS_PROJECT_KEY in this terminal)")
    ap.add_argument("--out", help="where an offline run writes (default: a new temporary folder)")
    if groups:
        ap.add_argument("--only", nargs="+", choices=groups, default=list(groups), metavar="GROUP", help=" ".join(groups))
    return ap


def connect(live, out=None, with_index=True):
    """The real service with --live, otherwise the offline server."""
    if not live:
        sys.path.insert(0, str(HERE / "tests"))
        import fake_moss
        fake_moss.reset(with_index)
        base, manage = fake_moss.serve()
        return Moss(out or tempfile.mkdtemp(prefix="moss-dry-run-"), base, manage, fake_moss.PROJECT, fake_moss.KEY)
    if os.environ.get("MOSS_OFFLINE"):
        raise SystemExit("MOSS_OFFLINE is set, so --live is refused.")
    pid, key = os.environ.get("MOSS_PROJECT_ID", ""), os.environ.get("MOSS_PROJECT_KEY", "")
    if not (pid and key):
        raise SystemExit("Set MOSS_PROJECT_ID and MOSS_PROJECT_KEY in this terminal with read -rs. See README.md.")
    if (HERE / ".env").exists():
        raise SystemExit("There is a .env file here. This suite never reads keys from a file: remove it first.")
    logs = LIVE_LEDGER.parent
    if any(logs.glob("[bc]*.jsonl")) and not LIVE_LEDGER.exists():
        raise SystemExit("There are logs but no ledger, so the spend so far is unknown. Restore logs/ledger.jsonl first.")
    return Moss(logs, LIVE_BASE, LIVE_MANAGE, pid, key, pause=0.7)


def finish(moss, rep):
    t, spent = rep.totals(), moss.ledger.totals()
    print(" ".join(f"{k} {v}" for k, v in t.items()), f"| counted so far: ${spent['total']:.4f}", f"| logs in {moss.out}", "" if moss.live else "| OFFLINE RUN, fake server")
