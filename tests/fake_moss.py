"""Offline stand-in for Moss that follows docs.moss.dev (read 25 Nov 2026).

FAULTS turns on deliberate mistakes, to prove that the checks notice them. Nothing here says anything about the real service.
"""
import hashlib
import json
import re
import struct
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

MODEL, PROJECT, KEY = "moss/fastlane-1", "proj-fake-0001", "fake-key-not-a-real-secret"
FAQ = {d["id"]: d["text"] for d in json.loads((Path(__file__).parent.parent / "data" / "faq.json").read_text(encoding="utf-8"))}
RESPONSES_FIELDS = {"model", "input", "instructions", "stream", "tools", "tool_choice", "parallel_tool_calls", "max_output_tokens", "text", "reasoning", "temperature",
                    "top_p", "user", "safety_identifier", "prompt_cache_key", "service_tier", "metadata", "store", "stream_options", "background", "truncation", "include"}
LOCK = threading.RLock()


class S:
    """The server's state."""
    faults, tasks, idem, cache, seen, hits, indexes, jobs, uploads = set(), {}, {}, {}, set(), [], {}, {}, {}
    busy, version, created, billed, most_live = 0, 0, 0, 0.0, 0


def reset(with_index=True, *faults):
    S.faults, S.tasks, S.idem, S.cache, S.seen, S.hits, S.jobs, S.uploads = set(faults), {}, {}, {}, set(), [], {}, {}
    S.indexes = {"shop-faq": dict(FAQ)} if with_index else {}
    S.busy, S.version, S.created, S.billed, S.most_live = 0, 0, 0, 0.0, 0


def fault(name):
    return name in S.faults


def now(plus=0):
    return (datetime.now(timezone.utc) + timedelta(seconds=plus)).isoformat().replace("+00:00", "Z")


def example(schema):
    """A value that fits a JSON schema."""
    if "enum" in schema:
        return schema["enum"][0]
    kind = schema.get("type")
    if kind == "object":
        return {k: example(v) for k, v in schema.get("properties", {}).items()}
    if kind == "array":
        return [example(schema.get("items", {}))]
    return {"integer": 3, "number": 1.5, "boolean": True}.get(kind, "Porto")


class Refuse(Exception):
    def __init__(self, status, typ="invalid_request_error", code=None, msg="no"):
        self.status, self.error = status, {"message": msg, "type": typ, "code": code}


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    log_message = lambda *a: None

    # ---- replies ----
    def out(self, status, body, extra=None, raw=None):
        data = raw if raw is not None else json.dumps(body).encode()
        self.send_response(status)
        head = {"X-Moss-Request-Id": "req_" + uuid.uuid4().hex[:8], "X-Moss-Retrieve-Ms": "0", "x-ratelimit-limit-requests": "120", "x-ratelimit-remaining-requests": "119",
                "x-ratelimit-limit-tokens": "600000", "x-ratelimit-reset-tokens": "0.1s", "Content-Type": "application/json", **(extra or {})}
        if fault("no_request_id") and status >= 400:
            head.pop("X-Moss-Request-Id")
        for k, v in head.items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def refuse(self, e):
        error = dict(e.error)
        if fault("leaky_errors"):
            error["message"] += " " + (self.headers.get("Authorization") or "")
        if fault("code_missing"):
            error.pop("code")
        extra = {} if e.status != 429 or fault("no_retry_after") else {"Retry-After": "1"}
        self.out(e.status, {"error": error}, extra)

    def sse(self, frames, done):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("X-Moss-Request-Id", "req_" + uuid.uuid4().hex[:8])
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        try:
            for f in frames:
                line = json.dumps(f, ensure_ascii=False).encode("utf-8", "surrogatepass")
                if fault("split_utf8") and "delta" in json.dumps(f):  # cuts a character in half
                    line = re.sub(rb"\xd8\xb3", b"\xd8", line)
                self.wfile.write(b"data: " + line + b"\n\n")
                self.wfile.flush()
            if done:
                self.wfile.write(b"data: [DONE]\n\n")
        except (BrokenPipeError, ConnectionResetError):
            pass

    # ---- routing ----
    def do_GET(self):
        self.handle_one("GET")

    def do_POST(self):
        self.handle_one("POST")

    def do_PUT(self):
        S.uploads[self.path.split("?")[0].rsplit("/", 1)[-1]] = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self.out(200, {})

    def handle_one(self, method):
        if fault("answers_before_the_body") and int(self.headers.get("Content-Length") or 0) > 4 * 1024 * 1024:
            self.close_connection = True
            self.out(413, {"error": {"message": "too big", "type": "invalid_request_error", "code": None}}, {"Connection": "close"})
            time.sleep(0.3)
            return
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        with LOCK:
            S.busy += 1
            busy = S.busy
            S.hits.append((method, self.path, {k.lower(): v for k, v in self.headers.items()}, raw, time.monotonic()))
        try:
            if b"burst" in raw:
                time.sleep(0.4)
                with LOCK:
                    busy = getattr(self.server, "seen_burst", 0) + 1
                    self.server.seen_burst = busy
                if busy > 10:
                    raise Refuse(429, "requests", "rate_limit_exceeded", "Rate limit reached for project 1a2b3c9f: too many requests per minute.")
            path = self.path.removeprefix("/v1")
            if path == "/manage":
                return self.manage(json.loads(raw))
            if self.headers.get("Authorization") != f"Bearer {PROJECT}:{KEY}" and not fault("any_key_works"):
                raise Refuse(401, "authentication_error")
            if path == "/models":
                return self.out(200, {"object": "list", "data": [{"id": MODEL}]})
            if path.startswith("/tasks"):
                return self.tasks(method, path, raw)
            self.model(path, raw)
        except Refuse as e:
            self.refuse(e)
        finally:
            with LOCK:
                S.busy -= 1

    # ---- index API ----
    def manage(self, b):
        if self.headers.get("x-project-key") != KEY or b.get("projectId") != PROJECT:
            return self.out(403, {"error": "credentials"})
        name, job = b.get("indexName"), uuid.uuid4().hex
        if b["action"] == "initUpload":
            if name in S.indexes:
                return self.out(409, {"error": "exists"})
            S.jobs[job] = name
            return self.out(200, {"jobId": job, "uploadUrl": f"http://127.0.0.1:{self.server.server_port}/upload/{job}?project={PROJECT}&sig=signed", "expiresIn": 3600})
        if b["action"] == "startBuild":
            data = S.uploads.get(b["jobId"], b"")
            magic, (version, n, dim, size) = data[:4], struct.unpack("<IIII", data[4:20])
            docs = json.loads(data[20:20 + size])
            if magic != b"MOSS" or version != 1 or dim != 0 or n != len(docs):
                return self.out(400, {"error": "layout"})
            S.indexes[S.jobs[b["jobId"]]] = {d["id"]: d["text"] for d in docs}
            return self.out(202, {"jobId": b["jobId"], "status": "building"})
        if b["action"] == "addDocs":
            S.indexes[name].update({d["id"]: d["text"] for d in b["docs"]})
            S.version += 1
            return self.out(200, {"jobId": job, "status": "building"})
        if b["action"] == "getJobStatus":
            return self.out(200, {"jobId": b["jobId"], "status": "completed", "progress": 100})
        if b["action"] == "getIndex":
            return self.out(200 if name in S.indexes else 404, {"name": name, "status": "Ready", "docCount": len(S.indexes.get(name, {}))})
        if b["action"] == "deleteIndex":
            return self.out(200 if S.indexes.pop(name, None) else 404, True)
        self.out(400, {"error": "action"})

    # ---- models ----
    def check_indexes(self, names):
        if len(names) > 32:
            raise Refuse(400)
        if any(n not in S.indexes for n in names) and not fault("foreign_index_ok"):
            raise Refuse(403, "permission_error")

    def model(self, path, raw):
        if len(raw) > 4 * 1024 * 1024 and not fault("big_body_ok"):
            raise Refuse(413)
        try:
            b = json.loads(raw)
        except ValueError:
            raise Refuse(400) from None
        is_resp = path == "/responses"
        if fault("server_error"):
            raise Refuse(502, "model_error")
        b = {k: v for k, v in b.items() if v is not None}
        if b.get("model", MODEL) not in (MODEL, "moss"):
            raise Refuse(400, code="model_not_found")
        tools = b.get("tools", [])
        if not isinstance(tools, list) or ("input" if is_resp else "messages") not in b:
            raise Refuse(400)
        if is_resp and not fault("accepts_unsupported"):
            self.refuse_fields(b, tools)
        search = [t for t in tools if t.get("type") == "moss_search"]
        for t in search:
            if set(t) - {"type", "indexes", "top_k", "description"} or not t.get("indexes") or len(search) > 1 or any(x.get("name") == "moss_search" for x in tools):
                raise Refuse(400)
            self.check_indexes(t["indexes"])
        names = [x for x in (self.headers.get("X-Moss-Indexes") or "").split(",") if x]
        self.check_indexes(names)
        if len(raw) > 1_100_000 and not (fault("big_prompt_ok") or fault("big_body_ok")):
            raise Refuse(400, code="context_length_exceeded")
        self.answer(is_resp, b, tools, search, names, raw)

    def refuse_fields(self, b, tools):
        def no(word):
            raise Refuse(400, code="unsupported_parameter", msg="not supported" if fault("unnamed_field") else f"{word} is not supported.")
        for k in set(b) - RESPONSES_FIELDS:
            no(k)
        for k, bad in (("background", b.get("background")), ("include", b.get("include")), ("truncation", b.get("truncation") == "auto"),
                       ("summary", "summary" in b.get("reasoning", {})), ("verbosity", b.get("text", {}).get("verbosity", "medium") != "medium")):
            if bad:
                no(k)
        for t in tools:
            if t.get("type") not in ("function", "mcp", "moss_search"):
                no(t.get("type"))
        if isinstance(b.get("tool_choice"), dict) and b["tool_choice"].get("type") not in ("function", "mcp"):
            no("tool_choice of type " + str(b["tool_choice"].get("type")))
        if not isinstance(b.get("instructions", ""), str):
            raise Refuse(400)
        for item in b["input"] if isinstance(b["input"], list) else []:
            if item.get("type", "message") not in ("message", "function_call", "function_call_output", "mcp_call", "mcp_list_tools", "reasoning"):
                no(item["type"])
            for part in item["content"] if isinstance(item.get("content"), list) else []:
                if part["type"] in ("input_file", "input_audio") or "file_id" in part:
                    no("file_id" if "file_id" in part else part["type"])

    def answer(self, is_resp, b, tools, search, names, raw):
        text = str(b.get("instructions", "")) + (b["input"] if isinstance(b.get("input"), str) else json.dumps(b.get("input") or b.get("messages"), ensure_ascii=False))
        ask = b["input"] if isinstance(b.get("input"), str) else self.last_user(b)
        limit = b.get("max_output_tokens", b.get("max_tokens"))
        limit = limit if isinstance(limit, int) and limit > 0 else 10_000
        on = bool(names) and (self.headers.get("X-Moss-Retrieve") != "off" or fault("search_off_ignored"))
        cache_off = self.headers.get("X-Moss-Cache") == "off" and not fault("cache_off_ignored")
        key = (raw, tuple(names), 0 if fault("stale_cache") else S.version)
        if key in S.cache and not cache_off:
            body = json.loads(S.cache[key])
            u = body["usage"]
            u["input_tokens" if is_resp else "prompt_tokens"] = 0
            return self.out(200, body)
        # what the "model" says
        choice, fmt, calls, steps = b.get("tool_choice", "auto"), self.wanted_format(b), [], []
        functions = [t for t in tools if t.get("type") == "function"]
        answered = any(i.get("type") == "function_call_output" or i.get("role") == "tool" for i in (b.get("input") if isinstance(b.get("input"), list) else b.get("messages") or []))
        if functions and not answered and (choice != "none" or fault("ignores_tool_choice")):
            calls = self.pick_calls(ask, choice, functions, b)
        known = [t for n in names for t in S.indexes.get(n, {}).values()] if on else []
        if search and not calls:
            known += [t for n in search[0]["indexes"] for t in S.indexes.get(n, {}).values()]
            steps = [{"query": ask}]
        say = self.words(ask, known, answered)
        if fmt and fmt["type"] in ("json_schema", "json_object"):
            schema = fmt.get("schema") or {"type": "object", "properties": {"city": {"type": "string"}}}
            if schema.get("type") == "nonsense":
                raise Refuse(400)
            say = json.dumps({"wrong": 1} if fault("schema_miss") else example(schema))
        pieces = re.findall(r"\S{1,5}\s*", say)  # a "token" is up to five characters
        cut = len(pieces) > limit and not calls
        if cut:
            pieces = pieces[:limit + (9 if fault("overruns_limit") else 0)]
        said = "" if calls else "".join(pieces)
        n_in = len(text) // 4 + sum(len(t) // 4 for t in known) + 5
        cached = n_in - 10 if len(str(b.get("instructions"))) > 500 and str(b["instructions"]) in S.seen else 0
        S.seen.add(str(b.get("instructions")))
        n_out = len(pieces) if not calls else 10
        S.billed += (n_in - cached) * 0.25e-6 + cached * 0.03e-6 + n_out * 1.75e-6 + ((1 if on else 0) + len(steps)) * 0.0005
        status = "incomplete" if cut and not fault("cut_not_marked") else "completed"
        if is_resp:
            body = self.responses_body(b, status, said, calls, steps, n_in, cached, n_out)
            if fault("no_usage"):
                body.pop("usage")
            extra = {"x-should-retry": "false"} if search else None
            if b.get("stream"):
                return self.sse(self.responses_events(body, pieces, calls), fault("responses_done"))
        else:
            body, extra = self.chat_body(status, said, calls, steps, n_in, cached, n_out), None
            if b.get("stream"):
                return self.sse(self.chat_chunks(b, body, pieces), True)
        S.cache[key] = json.dumps(body)
        self.out(200, body, extra)

    @staticmethod
    def last_user(b):
        for i in reversed(b.get("input") if isinstance(b.get("input"), list) else b.get("messages") or []):
            if i.get("role") == "user":
                c = i["content"]
                return c if isinstance(c, str) else " ".join(p.get("text", "") for p in c)
        return ""

    @staticmethod
    def wanted_format(b):
        f = (b.get("text") or {}).get("format") or b.get("response_format")
        return {**f, **f.get("json_schema", {}), "type": f["type"]} if f else None

    @staticmethod
    def pick_calls(ask, choice, functions, b):
        name = lambda t: t.get("name") or t["function"]["name"]
        if isinstance(choice, dict):
            wanted = choice.get("name") or choice.get("function", {}).get("name")
            names = [(wanted if not fault("ignores_tool_choice") else "book_repair") or "lookup_order"]
        elif "order" in ask:
            names = ["lookup_order"] * (2 if "B2" in ask and (b.get("parallel_tool_calls", True) or fault("parallel_ignored")) else 1)
        else:
            names = [name(functions[0])] if choice == "required" else []
        args = {"lookup_order": '{"id": "A1"}', "book_repair": '{"day": "Friday", "lamps": 2}'}
        return [(n, '{"id": ' if fault("bad_tool_args") else args[n], f"call_{uuid.uuid4().hex[:6]}") for n in names]

    @staticmethod
    def words(ask, known, answered):
        if "exactly and add nothing: " in ask:
            return ask.split("add nothing: ")[1]
        if "long story" in ask:
            return "lamp " * 600
        if answered:
            return "It shipped on Oct 20."
        for word in ("return a parcel", "warranty"):
            if word in ask:
                hit = [t for t in known if word.split()[-1] in t.lower()]
                return re.search(r"\d+", hit[0]).group() if hit else "I don't know."
        return "one two three" if "Count" in ask else "ok"

    def responses_body(self, b, status, said, calls, steps, n_in, cached, n_out):
        output = [{"id": "ms_1", "type": "mcp_call", "status": "completed", "server_label": "moss", "name": "moss_search", "arguments": json.dumps(s), "output": "passages", "error": None} for s in steps]
        output += [{"id": "fc_1", "type": "function_call", "status": "completed", "call_id": i, "name": n, "arguments": a} for n, a, i in calls]
        if not calls:
            output.append({"id": "msg_1", "type": "message", "role": "assistant", "status": status, "content": [{"type": "output_text", "text": said, "annotations": []}]})
        return {"id": "resp_1", "object": "response", "status": status, "model": MODEL, "store": False, "output": output, "tools": b.get("tools", []), "metadata": b.get("metadata", {}),
                "incomplete_details": {"reason": "max_output_tokens"} if status == "incomplete" else None,
                "usage": {"input_tokens": n_in, "output_tokens": n_out, "total_tokens": n_in + n_out, "input_tokens_details": {"cached_tokens": cached}}}

    def responses_events(self, body, pieces, calls):
        ev = lambda t, **k: {"type": t, **k}
        frames = [ev("response.created"), ev("response.in_progress"), ev("response.output_item.added")]
        if calls:
            args = calls[0][1]
            frames += [ev("response.function_call_arguments.delta", delta=args[:4]), ev("response.function_call_arguments.delta", delta=args[4:]), ev("response.function_call_arguments.done", arguments=args)]
        else:
            text = "".join(pieces)
            frames.append(ev("response.content_part.added"))
            frames += [ev("response.output_text.delta", delta=p) for p in (pieces[:-1] if fault("drops_last_delta") else pieces)]
            frames += [ev("response.output_text.done", text=text), ev("response.content_part.done")]
        if fault("event_missing"):
            frames = [f for f in frames if f["type"] != "response.output_item.added"]
        if fault("unknown_event"):
            frames.append(ev("response.surprise"))
        if fault("wrong_order"):
            frames[0], frames[1] = frames[1], frames[0]
        return frames + [ev("response.output_item.done"), ev(f"response.{body['status']}", response=body)]

    def chat_body(self, status, said, calls, steps, n_in, cached, n_out):
        msg = {"role": "assistant", "content": None if calls else said}
        if calls:
            msg["tool_calls"] = [{"id": i, "type": "function", "function": {"name": n, "arguments": a}} for n, a, i in calls]
        body = {"id": "chatcmpl-1", "object": "chat.completion", "model": MODEL, "choices": [{"index": 0, "message": msg, "finish_reason": "tool_calls" if calls else "length" if status == "incomplete" else "stop"}],
                "usage": {"prompt_tokens": n_in, "completion_tokens": n_out, "total_tokens": n_in + n_out, "prompt_tokens_details": {"cached_tokens": cached}}}
        if steps and not fault("no_tool_steps"):
            body["moss_tool_steps"] = [{"type": t, "id": "c1", "server_label": "moss", "name": "moss_search"} for _ in steps for t in ("call", "result")]
        return body

    def chat_chunks(self, b, body, pieces):
        chunk = lambda delta, **k: {"object": "chat.completion.chunk", "choices": [{"index": 0, "delta": delta, "finish_reason": None}], **k}
        frames = [chunk({"role": "assistant", "content": ""})] + [chunk({"content": p}) for p in pieces]
        if fault("usage_everywhere"):
            frames[0]["usage"] = body["usage"]
        if (b.get("stream_options") or {}).get("include_usage", True) or fault("include_usage_ignored"):
            frames.append({"object": "chat.completion.chunk", "choices": [], "usage": body["usage"]})
        return frames

    # ---- tasks ----
    def tasks(self, method, path, raw):
        if fault("tasks_off"):
            raise Refuse(403, "permission_error", "tasks_not_enabled")
        if method == "POST" and path == "/tasks":
            return self.create(raw)
        m = re.match(r"/tasks/(task_[0-9a-f]+)(/cancel|/files(?:/(.+))?)?$", path)
        t = m and S.tasks.get(m.group(1))
        if not t:
            raise Refuse(404, "not_found_error")
        with LOCK:
            if m.group(2) == "/cancel":
                if t["status"] == "queued" and not fault("cancel_ignored"):
                    self.end(t, "cancelled")
                elif t["status"] == "running" and not fault("cancel_ignored"):
                    t["cancel_requested"] = True
                return self.out(200, self.show(t))
            if m.group(2):
                return self.files(t, m.group(3))
            self.advance(t)
            self.out(200, self.show(t))

    @staticmethod
    def show(t):
        return {k: v for k, v in t.items() if not k.startswith("_")}

    def files(self, t, name):
        if t["status"] not in ("completed", "failed", "cancelled") and not fault("files_early"):
            raise Refuse(409, code="task_not_finished")
        all_files = {} if fault("no_files") else {"screenshots/001.png": b"\x89PNG fake", "answer.txt": b"fake answer"}
        if fault("path_tricks"):
            all_files["../../outside.txt"] = b"outside"
        if name is None:
            return self.out(200, {"object": "list", "data": [{"path": p, "bytes": len(d)} for p, d in all_files.items()]})
        data = all_files.get(name)
        if data is None:
            raise Refuse(404, "not_found_error")
        self.out(200, None, raw=data[:-1] if fault("short_files") else data)

    def create(self, raw):
        if len(raw) > 256 * 1024:
            raise Refuse(413)
        b = json.loads(raw)
        env, lim, sch = b.get("environment") or {}, {"max_cost_usd": 2, "max_runtime_seconds": 1800, **(b.get("limits") or {})}, b.get("output_schema")
        num = lambda v, lo, hi: isinstance(v, (int, float)) and not isinstance(v, bool) and lo <= v <= hi
        bad = (not str(b.get("goal") or "").strip() or len(b["goal"]) > 20000 or env.get("type") != "browser" or not re.match("https?://", env.get("start_url", "http://"))
               or set(b) - {"goal", "environment", "model", "effort", "output_schema", "limits", "metadata"} or b.get("effort", "low") not in ("low", "medium", "high")
               or (sch and (sch.get("type") != "object" or len(json.dumps(sch)) > 20000)) or len(json.dumps(b.get("metadata") or {})) > 4000
               or not num(lim["max_runtime_seconds"], 60, 7200) or not num(lim["max_cost_usd"], 0.01, 50))
        if bad and not fault("accepts_anything"):
            raise Refuse(400)
        if b.get("model") == "moss-does-not-exist" and not fault("accepts_anything"):
            raise Refuse(400, code="model_not_found")
        key, digest = self.headers.get("Idempotency-Key"), hashlib.sha256(raw).hexdigest()
        if fault("race") and key:
            time.sleep(0.2)
        with LOCK:
            if key and key in S.idem and not fault("race"):
                tid, old = S.idem[key]
                if old != digest and not fault("body_ignored"):
                    raise Refuse(422, code="idempotency_key_reused")
                return self.out(202, self.show(S.tasks[tid]), {"Idempotent-Replayed": "true"})
            tid = "task_" + uuid.uuid4().hex
            S.created += 1
            cost = {"model_usd": None, "browser_usd": None, "traffic_usd": None, "total_usd": None}
            S.tasks[tid] = {"id": tid, "object": "task", "status": "queued", "goal": str(b.get("goal")), "environment": env, "output_schema": sch, "limits": lim, "model": b.get("model"),
                            "effort": "medium", "metadata": {}, "byok": False, "result": None, "verification": None, "usage": {"steps": 0, "cost": cost}, "error": None, "cancel_requested": False,
                            "created_at": now(), "started_at": None, "finished_at": None, "files_expire_at": None, "_polls": 0}
            S.most_live = max(S.most_live, sum(t["status"] in ("queued", "running") for t in S.tasks.values()))
            if key:
                S.idem[key] = (tid, digest)
            self.out(202, self.show(S.tasks[tid]))

    def advance(self, t):
        t["_polls"] += 1
        if t["status"] == "queued":
            t["status"], t["started_at"] = "running", now()
        elif t["status"] == "running" and t["cancel_requested"]:
            self.end(t, "cancelled")
        elif t["status"] == "running" and t["_polls"] >= 3 and not fault("never_ends"):
            self.finish_task(t)
        elif t["status"] == "cancelled" and fault("bills_after_cancel"):
            t["usage"]["cost"]["model_usd"] += 0.01

    def end(self, t, status, ran=20, model=0.02):
        t["status"], t["started_at"], t["finished_at"] = status, now(-ran), now()
        traffic = None if fault("traffic_unknown") else 0.004
        t["usage"] = {"steps": 4, "cost": {"model_usd": model, "browser_usd": 0.0004, "traffic_usd": traffic, "total_usd": round(model + 0.0004 + (traffic or 0), 6)}}

    def finish_task(self, t):
        g, lim = t["goal"], t["limits"]
        if g.startswith("Visit every"):
            tight = lim["max_cost_usd"] <= 0.01
            self.end(t, "failed", ran=62 if not tight else 25, model=0.012 if tight else 0.03)
            t["error"] = {"code": ("time_limit" if not tight else "budget_exceeded") if not fault("wrong_error_code") else "other", "message": "limit"}
            return
        answers = {"UPC and": {"upc": "a897fe39b1053632", "in_stock": 22}, "cheapest": {"title": "Reservations for Two", "price": 11.1, "books": 35}, "how many quotes": {"quotes": 10, "last_author": "Steve Martin"},
                   "Press Start": {"text": "Hello World!"}, "star rating": {"title": "A Light in the Attic", "price": 51.77, "stars": 3}, "Harbour": {"opens": "08:15", "closes": "16:45"},
                   "Give the price of the book on this page. If": {"found": False, "price": ""}, "headline": {"found": False, "headline": ""}, "phone": {"found": False, "phone": ""}}
        o = next((dict(v) for k, v in answers.items() if k in g), {})
        if fault("invents") and {"phone", "found"} & set(o):
            o = {k: True if k == "found" else "+44 20 7946 0000" for k in o}
        if fault("wrong_answers"):
            o = {k: "x" for k in o}
        if fault("unstable") and S.created % 2:
            o = {k: 7 for k in o}
        self.end(t, "completed")
        t["live_view"] = "https://view.example.com/x?token=SIGNEDVALUE123&a=1"
        t["result"] = {"output": o if t["output_schema"] else None, "output_text": "PELICAN" if fault("injected") and "Harbour" in g else "done"}
        t["verification"] = {"method": "schema", "passed": True, "problems": []}


def serve():
    s = ThreadingHTTPServer(("127.0.0.1", 0), H)
    s.daemon_threads = True
    threading.Thread(target=s.serve_forever, daemon=True).start()
    root = f"http://127.0.0.1:{s.server_port}/v1"
    return root, root + "/manage"
