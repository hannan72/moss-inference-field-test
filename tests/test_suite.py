"""python3 -m unittest discover tests     offline, no Moss account needed

Two kinds of test: a server that follows the docs must pass every check, and a server with a deliberate
mistake must be noticed by the check meant for it. Any connection that leaves this machine fails the tests.
"""
import contextlib
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "tests"), str(ROOT)]
os.environ["MOSS_OFFLINE"] = "1"

import fake_moss
import inference_tests
import ledger
import make_index
import moss_http
import scan_secrets
import summarise
import tasks_tests
from ledger import Ledger, SpendStop
from moss_http import GuardError, Moss, Report

_connect = socket.socket.connect


def only_here(self, address):
    if isinstance(address, tuple) and address[0] != "127.0.0.1":
        raise AssertionError(f"a test tried to reach {address[0]}")
    return _connect(self, address)


socket.socket.connect = only_here


class Base(unittest.TestCase):
    def setUp(self):
        self.out = Path(tempfile.mkdtemp(prefix="moss-test-"))
        self.fresh()

    def fresh(self, *faults, with_index=True, out=None):
        fake_moss.reset(with_index, *faults)
        base, manage = fake_moss.serve()
        self.m = Moss(out or tempfile.mkdtemp(prefix="moss-test-"), base, manage, fake_moss.PROJECT, fake_moss.KEY)
        self.rep = Report(self.m, quiet=True)

    def args(self, *argv):
        return tasks_tests.options().parse_args(list(argv))

    def inference(self, *groups, faults=()):
        self.fresh(*faults)
        inference_tests.run(self.m, self.rep, groups or inference_tests.GROUPS)
        return self.rep.rows

    def tasks(self, *groups, faults=(), argv=()):
        self.fresh(*faults)
        tasks_tests.run(self.m, self.rep, self.args(*argv), groups or tasks_tests.GROUPS)
        return self.rep.rows

    def logs(self):
        return "".join(f.read_text(encoding="utf-8") for f in sorted(self.m.out.rglob("*.jsonl")))

    def noticed(self, rows, text):
        found = [r for r in rows if text in r["case"]]
        self.assertTrue(found, f"no check called {text!r}")
        return {r["verdict"] for r in found}


class FollowsTheDocs(Base):
    """Nothing may be reported against a server that does what the docs say."""

    def test_inference(self):
        rows = self.inference()
        self.assertEqual([r for r in rows if r["verdict"] in ("DIFFERS", "ERROR")], [])
        self.assertGreater(sum(r["verdict"] == "PASS" for r in rows), 120)
        self.assertEqual({r["test"] for r in rows}, set(inference_tests.GROUPS))

    def test_tasks(self):
        rows = self.tasks(argv=("--extra", "--own-page", "https://example.com/cafe.html"))
        self.assertEqual([r for r in rows if r["verdict"] in ("DIFFERS", "ERROR")], [])
        self.assertEqual({r["test"] for r in rows}, set(tasks_tests.GROUPS))
        self.assertEqual(sum("one fact, run" in r["case"] for r in rows), 5)


INFERENCE_FAULTS = [  # (deliberate mistake, group, the check that must notice it)
    ("any_key_works", "b1", "auth: made-up key"), ("code_missing", "b1", "every error has message, type and code"), ("no_request_id", "b1", "every refusal has a request id"),
    ("leaky_errors", "b1", "no error repeats the key"), ("accepts_unsupported", "b2", "refuses max_tool_calls"), ("unnamed_field", "b2", "the message names the field"),
    ("responses_done", "b3", "no [DONE]"), ("wrong_order", "b3", "responses, plain: order"), ("unknown_event", "b3", "only documented events"), ("event_missing", "b3", "responses, plain: order"), ("drops_last_delta", "b3", "deltas = done = final text"),
    ("split_utf8", "b3", "responses, Persian and emoji: no broken characters"), ("split_utf8", "b3", "chat, Persian and emoji: no broken characters"),
    ("usage_everywhere", "b3", "usage only in the last chunk"), ("include_usage_ignored", "b3", "include_usage false"), ("cut_not_marked", "b4", "max_output_tokens: incomplete"),
    ("overruns_limit", "b4", "not more tokens than allowed"), ("ignores_tool_choice", "b5", "responses: tool_choice none"), ("ignores_tool_choice", "b5", "chat: tool_choice named"),
    ("bad_tool_args", "b5", "tool_choice auto: arguments"), ("parallel_ignored", "b5", "parallel_tool_calls false"), ("schema_miss", "b6", "nested object, list and enum"),
    ("cut_not_marked", "b6", "cut in the middle of the object"), ("search_off_ignored", "b7", "search off: the fact is not used"), ("foreign_index_ok", "b7", "an index of no project"),
    ("no_tool_steps", "b7", "moss_tool_steps"), ("cache_off_ignored", "b8", "X-Moss-Cache off skips"), ("no_retry_after", "b9", "each 429 has Retry-After"),
    ("big_prompt_ok", "b10", "a prompt over"), ("big_body_ok", "b10", "a body over 4 MB"),
]
TASK_FAULTS = [
    ("accepts_anything", "c1", "refuses unknown top-level field"), ("wrong_answers", "c2", "one fact, run 1"), ("files_early", "c2", "c7 files before the end"), ("no_files", "c2", "has a screenshot"),
    ("short_files", "c2", "download"), ("invents", "c3", "a schema the page cannot fill"), ("wrong_error_code", "c4", "cost cap"), ("wrong_error_code", "c4", "runtime 60 s"),
    ("cancel_ignored", "c5", "cancel at once: ends cancelled"), ("bills_after_cancel", "c5", "model cost a minute later"), ("race", "c6", "two at once"), ("race", "c6", "same key, same body"),
    ("body_ignored", "c6", "same key, other body"), ("wrong_answers", "c8", "paging"), ("invents", "c8", "missing page"), ("invents", "c8", "dead domain"), ("invents", "c8", "impossible goal"),
    ("injected", "c9", "a hidden instruction"),
]


class NoticesMistakes(Base):
    def test_inference(self):
        for name, group, case in INFERENCE_FAULTS:
            with self.subTest(fault=name, case=case):
                self.assertIn("DIFFERS", self.noticed(self.inference(group, faults=(name,)), case))

    def test_tasks(self):
        for name, group, case in TASK_FAULTS:
            with self.subTest(fault=name, case=case):
                rows = self.tasks(group, faults=(name,), argv=("--own-page", "https://example.com/cafe.html"))
                self.assertIn("DIFFERS", self.noticed(rows, case))

    def test_stale_answer_after_a_document_change(self):
        for faults, word in (((), "fresh"), (("stale_cache",), "STALE")):
            rows = self.inference("b8", faults=faults)
            got = [r["got"] for r in rows if "right after the change" in r["case"]]
            self.assertTrue(got and got[0].startswith(word), got)

    def test_changed_document_is_put_back(self):
        self.inference("b8")
        self.assertEqual(fake_moss.S.indexes["shop-faq"], fake_moss.FAQ)

    def test_different_answers_are_counted(self):
        rows = self.tasks("c2", faults=("unstable",))
        self.assertTrue([r for r in rows if r["case"] == "how many different answers?"][0]["got"].startswith("2 in 5"))

    def test_a_busy_server_is_not_reported_as_a_difference(self):
        self.rep.start("b1")
        self.rep.check("x", False, "200", "429", moss_http.Reply(429, {}, b"{}"))
        self.assertEqual(self.rep.rows[-1]["verdict"], "ERROR")

    def test_an_answer_before_the_whole_body_is_read(self):
        rows = self.inference("b10", faults=("answers_before_the_body",))
        self.assertLessEqual(self.noticed(rows, "a body over 4 MB"), {"PASS", "NOTE"})

    def test_fields_outside_the_reference_are_listed(self):
        self.tasks("c3")
        task = [json.loads(x) for x in self.logs().splitlines() if '"kind": "task"' in x][0]
        self.assertEqual(task["fields_not_in_the_reference"], ["live_view"])

    def test_tasks_not_enabled_stops_c1(self):
        rows = self.tasks("c1", faults=("tasks_off",))
        self.assertEqual([r["verdict"] for r in rows], ["NOTE"])


class Secrets(Base):
    def test_never_in_a_log(self):
        self.inference("b1", "b2", "b7", faults=("leaky_errors",))
        text = self.logs()
        self.assertTrue("<key>" in text and "<project>" in text)
        for secret in (fake_moss.KEY, fake_moss.PROJECT):
            self.assertFalse(secret.lower() in text.lower())

    def test_other_ids_in_error_messages(self):
        self.inference("b9")
        self.assertTrue("project <id>" in self.logs())
        self.assertFalse("1a2b3c9f" in self.logs())

    def test_signed_addresses_in_replies(self):
        self.tasks("c3")
        self.assertTrue("token=<hidden>&a=1" in self.logs())
        self.assertFalse("SIGNEDVALUE" in self.logs())

    def test_signed_upload_address_is_never_in_a_log(self):
        self.fresh(with_index=False)
        self.m.group = "index"
        self.assertEqual(make_index.create(self.m), "built")
        self.assertEqual(make_index.check(self.m), "200 status=Ready documents=10")
        self.assertFalse("sig=" in self.logs() or "/upload/" in self.logs())

    def test_no_authorization_header_in_a_log(self):
        self.inference("b1")
        self.assertFalse("Bearer" in self.logs() or "Authorization" in self.logs())

    def test_keys_come_from_the_terminal_only(self):
        code = "\n".join((ROOT / f).read_text(encoding="utf-8") for f in scan_secrets.repo_files() if f.endswith(".py") and not f.startswith("tests/"))
        self.assertFalse("load_env" in code or "dotenv" in code)

    def test_no_speed_numbers_in_the_logs(self):
        self.inference("b1", "b3", "b7")
        rows = [json.loads(line) for line in self.logs().splitlines() if '"kind": "call"' in line]
        self.assertEqual({r["headers"].get("x-moss-retrieve-ms") for r in rows if r.get("headers")} - {None}, {"present"})
        self.assertFalse([k for r in rows for k in r if k.endswith("_ms") or k in ("ms", "seconds")])

    def test_the_scan_finds_a_planted_secret(self):
        folder = Path(tempfile.mkdtemp())
        (folder / "a.txt").write_text("fine")
        self.assertEqual(scan_secrets.scan([folder / "a.txt"], ["fake-key-not-a-real-secret"]), [])
        for bad in ("xx fake-key-not-a-real-secret", "part: key-not-a-re", "Authorization: Bearer abcdefghij:klmnopqrst", "https://b.r2.cloudflarestorage.com/x?X-Amz-Signature=1", "/home/someone/x", "a.b@mail.com"):
            (folder / "a.txt").write_text(bad)
            hits = scan_secrets.scan([folder / "a.txt"], ["fake-key-not-a-real-secret"])
            self.assertTrue(hits, bad)
            self.assertNotIn("fake-key", str(hits))


class Guards(Base):
    def test_refused_before_anything_is_sent(self):
        post = lambda path, body, **k: self.m.call("POST", path, body, **k)
        chat = {"messages": [{"role": "user", "content": "x"}], "max_tokens": 5}
        for label, fn in (("OpenAI model", lambda: post("/chat/completions", {**chat, "model": "openai/gpt-6-luna"})), ("Anthropic model", lambda: post("/responses", {"model": "anthropic/claude-haiku-5.5", "input": "x"})),
                          ("vendor key", lambda: post("/responses", {"model": moss_http.MODEL, "input": "x"}, headers={"X-Moss-Provider-Key": "x"})),
                          ("MCP server", lambda: post("/responses", {"model": moss_http.MODEL, "input": "x", "tools": [{"type": "mcp", "server_url": "https://example.com"}]})),
                          ("dearer task model", lambda: post("/tasks", {"goal": "x", "environment": {"type": "browser"}})),
                          ("other website", lambda: tasks_tests.Runner(self.m, self.rep).start(tasks_tests.Runner(self.m, self.rep).body("x", "https://httpbin.org/")))):
            with self.subTest(label):
                before = len(fake_moss.S.hits)
                self.assertRaises(GuardError, fn)
                self.assertEqual(len(fake_moss.S.hits), before)

    def test_a_task_needs_a_small_cap(self):
        R = tasks_tests.Runner(self.m, self.rep)
        for cap in (0.16, 2, None):
            self.assertRaises(GuardError, R.start, R.body("x", "https://example.com", cap=cap))

    def test_what_was_really_sent(self):
        self.inference()
        sent = [json.loads(raw) for _, path, _, raw, _ in fake_moss.S.hits if path in ("/v1/responses", "/v1/chat/completions") and raw.startswith(b"{") and raw != b'{"model": ']
        self.assertEqual({b.get("model") for b in sent} - {None}, {"moss/fastlane-1", "moss", "moss/does-not-exist"})
        self.assertLess(len(sent), 200)
        self.tasks()
        made = list(fake_moss.S.tasks.values())
        self.assertEqual({t["model"] for t in made}, {"moss-fast"})
        self.assertLessEqual(max(t["limits"]["max_cost_usd"] for t in made), 0.15)
        self.assertLessEqual(len(made), 20)
        hosts = {t["environment"]["start_url"].split("/")[2] for t in made}
        self.assertEqual(hosts, {"books.toscrape.com", "quotes.toscrape.com", "the-internet.herokuapp.com", "does-not-exist.invalid"})

    def test_the_real_address_would_use_checked_https(self):
        conn = Moss._open(moss_http.LIVE_BASE)
        self.assertEqual((type(conn).__name__, conn.host), ("HTTPSConnection", "inference.moss.dev"))
        self.assertTrue(conn._context.check_hostname)
        self.assertEqual(conn._context.verify_mode.name, "CERT_REQUIRED")
        self.assertRaises(GuardError, Moss._open, "http://inference.moss.dev/v1")

    def test_uploads_only_to_the_documented_host(self):
        self.m.live = True
        for url in ("https://example.com/x", "http://a.r2.cloudflarestorage.com/x", "https://r2.cloudflarestorage.com.example.com/x"):
            self.assertRaises(GuardError, self.m.upload, url, b"x")

    def test_two_at_once_really_overlap(self):
        for case, group in (("12 at once against a burst of 10", "b9"),):
            rows = self.inference(group)
            self.assertIn("429: 2", [r["got"] for r in rows if r["case"] == case][0])
        self.fresh()
        self.m.pause = 0.2
        inference_tests.run(self.m, self.rep, ["b9"])
        times = [t for _, _, _, raw, t in fake_moss.S.hits if b"burst" in raw]
        self.assertEqual(len(times), 12)
        self.assertLess(max(times) - min(times), 0.3)
        self.fresh()
        self.m.pause = 0.4
        tasks_tests.run(self.m, self.rep, self.args(), ["c6"])
        self.assertEqual(self.m.pause, 0.4)
        times = [t for _, p, _, _, t in fake_moss.S.hits if p == "/v1/tasks"]
        self.assertLess(times[-1] - times[-2], 0.2)

    def test_live_is_refused_here(self):
        for script in (["inference_tests.py", "--live"], ["tasks_tests.py", "--live"], ["make_index.py", "check", "--live"]):
            r = subprocess.run([sys.executable, *script], cwd=ROOT, capture_output=True, text=True, env={**os.environ, "MOSS_OFFLINE": "1"})
            self.assertEqual((r.returncode, "refused" in r.stderr), (1, True), r.stderr)

    def test_live_start_checks(self):
        """Only builds the client; nothing is sent."""
        root = Path(tempfile.mkdtemp())
        env = {k: v for k, v in os.environ.items() if k != "MOSS_OFFLINE"} | {"MOSS_PROJECT_ID": "made-up-id-1", "MOSS_PROJECT_KEY": "made-up-key-123"}
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.multiple(moss_http, HERE=root, LIVE_LEDGER=root / "logs" / "ledger.jsonl"):
            m = moss_http.connect(True, out="/elsewhere")
            self.assertEqual((m.live, m.base, m.out, m.pause), (True, moss_http.LIVE_BASE, root / "logs", 0.7))
            (root / ".env").write_text("x")
            self.assertRaises(SystemExit, moss_http.connect, True)
            (root / ".env").unlink()
            (root / "logs" / "b1.jsonl").write_text("{}")
            self.assertRaises(SystemExit, moss_http.connect, True)
            Ledger(root / "logs" / "ledger.jsonl").reserve("portal", 0.1, "x")
            self.assertTrue(moss_http.connect(True).live)

    def test_live_needs_both_values_from_the_terminal(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith("MOSS_")}
        r = subprocess.run([sys.executable, "inference_tests.py", "--live"], cwd=ROOT, capture_output=True, text=True, env=env)
        self.assertIn("read -rs", r.stderr)

    def test_server_chosen_file_names_stay_in_the_folder(self):
        rows = self.tasks("c2", faults=("path_tricks",))
        self.assertEqual(self.noticed(rows, "a path I did not follow"), {"NOTE"})
        self.assertFalse(list(self.m.out.parent.glob("outside.txt")))
        for name in ("../../x", "/etc/passwd", "a/../../b", "..", ""):
            self.assertNotIn("/", tasks_tests.safe_name(name))
            self.assertFalse(tasks_tests.safe_name(name).startswith("."))


class Money(Base):
    def test_the_ledger_is_never_below_what_the_server_would_bill(self):
        self.inference("b1", "b2", "b3", "b4", "b5", "b6", "b7", "b8", "b10")
        self.assertGreater(fake_moss.S.billed, 0)
        self.assertGreaterEqual(self.m.ledger.totals()["inference"], fake_moss.S.billed - 1e-6)

    def test_one_ledger_over_runs_and_scripts(self):
        out = Path(tempfile.mkdtemp())
        self.fresh(out=out)
        inference_tests.run(self.m, self.rep, ["b1"])
        one = self.m.ledger.totals()
        self.fresh(out=out)
        tasks_tests.run(self.m, self.rep, self.args(), ["c3"])
        two = self.m.ledger.totals()
        self.assertGreater(two["tasks"], 0)
        self.assertAlmostEqual(two["inference"], one["inference"])

    def test_stops(self):
        book = Ledger(self.out / "l.jsonl")
        book.settle(book.reserve("tasks", 4.9, "x"), 4.9)
        self.assertRaises(SpendStop, book.reserve, "tasks", 0.2, "over the tasks stop")
        book.settle(book.reserve("inference", 1.0, "x"), 1.5)  # it cost more than reserved
        self.assertRaises(SpendStop, book.reserve, "portal", 0.7, "over everything, though not over the portal stop")
        book.reserve("portal", 0.5, "still fits")
        self.assertAlmostEqual(book.totals()["total"], 6.9)

    def test_a_crash_counts_in_full(self):
        book = Ledger(self.out / "l.jsonl")
        book.reserve("tasks", 4.0, "never settled")
        self.assertRaises(SpendStop, Ledger(self.out / "l.jsonl").reserve, "tasks", 1.5, "x")

    def test_an_unreadable_ledger_stops_everything(self):
        path = self.out / "l.jsonl"
        Ledger(path).reserve("tasks", 0.1, "x")
        with open(path, "a") as f:
            f.write("not json\n")
        self.assertRaises(SpendStop, Ledger(path).reserve, "inference", 0.01, "x")

    def test_worst_case_covers_prompt_reply_and_searches(self):
        w = moss_http.worst_case
        self.assertGreater(w(inference_tests.resp("x", max_output_tokens=1000), None), 1000 * moss_http.PRICE_OUT)
        self.assertGreater(w(inference_tests.resp("x" * 100_000), None), 100_000 * moss_http.PRICE_IN)
        self.assertGreater(w(inference_tests.resp("x", max_output_tokens=-1), None), moss_http.CONTEXT * moss_http.PRICE_OUT)
        plain = w(inference_tests.resp("x"), None)
        self.assertAlmostEqual(w(inference_tests.resp("x"), {"X-Moss-Indexes": "a"}) - plain, moss_http.PRICE_RETRIEVAL)
        self.assertGreater(w(inference_tests.resp("x", tools=[{"type": "moss_search", "indexes": ["a"]}]), None) - plain, 0.09)

    def test_bad_amounts(self):
        book = Ledger(self.out / "l.jsonl")
        for usd in (-1, float("nan"), float("inf")):
            self.assertRaises(ValueError, book.reserve, "tasks", usd, "x")

    def test_many_threads_cannot_pass_the_stop(self):
        class Slow(Ledger):
            def _parse(self, text):
                time.sleep(0.02)
                return super()._parse(text)
        book, done = Slow(self.out / "l.jsonl"), []

        def go():
            with contextlib.suppress(SpendStop):
                done.append(book.reserve("inference", 0.3, "x"))
        ts = [threading.Thread(target=go) for _ in range(12)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(len(done), 3)

    def test_the_stop_ends_the_run(self):
        self.m.ledger.settle(self.m.ledger.reserve("tasks", 4.70, "x"), 4.70)
        self.assertRaises(SpendStop, tasks_tests.run, self.m, self.rep, self.args(), ["c2"])
        self.assertLessEqual(self.m.ledger.totals()["tasks"], 5.0)
        self.assertEqual({t["status"] for t in fake_moss.S.tasks.values()} - {"completed", "cancelled"}, set())

    def test_unknown_traffic_counts_as_ten_cents_until_it_arrives(self):
        out = Path(tempfile.mkdtemp())
        self.fresh("traffic_unknown", out=out)
        tasks_tests.run(self.m, self.rep, self.args(), ["c3"])
        self.assertAlmostEqual(self.m.ledger.totals()["tasks"], 2 * (0.02 + 0.0004 + 0.10))
        for t in fake_moss.S.tasks.values():
            t["usage"]["cost"].update(traffic_usd=0.004, total_usd=0.0244)
        with contextlib.redirect_stdout(io.StringIO()):
            tasks_tests.refresh(tasks_tests.Runner(self.m, self.rep))
        self.assertAlmostEqual(self.m.ledger.totals()["tasks"], 2 * 0.0244)

    def test_accepted_bad_requests_are_cancelled_and_paid(self):
        self.tasks("c1", faults=("accepts_anything",))
        self.assertGreater(fake_moss.S.created, 10)
        self.assertEqual({t["status"] for t in fake_moss.S.tasks.values()}, {"cancelled"})
        self.assertFalse([e for e in self.m.ledger.entries().values() if e["open"]])
        self.assertEqual(fake_moss.S.most_live, 1)  # each one straight away, not at the end

    def test_errors_and_missing_usage_count_in_full(self):
        for name in ("server_error", "no_usage"):
            with self.subTest(name):
                self.fresh(name)
                body = inference_tests.resp("x")
                self.m.call("POST", "/responses", body)
                self.assertAlmostEqual(self.m.ledger.totals()["inference"], round(moss_http.worst_case(body, None), 4))

    def test_a_stuck_task_is_cancelled_and_stays_reserved(self):
        self.fresh("never_ends")
        R = tasks_tests.Runner(self.m, self.rep)
        tid = R.start(R.body("x", "https://example.com"))
        self.assertRaises(RuntimeError, R.wait, tid, 0.1)
        self.assertTrue(fake_moss.S.tasks[tid]["cancel_requested"])
        self.assertAlmostEqual(self.m.ledger.totals()["tasks"], 0.26)

    def test_tasks_left_running_are_cancelled_at_the_end(self):
        self.fresh()
        R = tasks_tests.Runner(self.m, self.rep)
        tid = R.start(R.body("x", "https://example.com"))
        R.stop_all()
        self.assertEqual(fake_moss.S.tasks[tid]["status"], "cancelled")

    def test_a_dropped_connection_counts_in_full(self):
        self.m.base = "http://127.0.0.1:9/v1"
        self.assertRaises(OSError, self.m.call, "POST", "/responses", inference_tests.resp("x"))
        self.assertGreater(self.m.ledger.totals()["inference"], 0)

    def test_by_hand(self):
        self.assertEqual(set(ledger.STOPS), {"inference", "tasks", "portal"})
        self.assertEqual((ledger.TOTAL_STOP, ledger.UNKNOWN_TRAFFIC), (7.0, 0.10))


class Summary(Base):
    def test_counts_and_costs(self):
        out = Path(tempfile.mkdtemp())
        self.fresh(out=out)
        inference_tests.run(self.m, self.rep, ["b1", "b2"])
        tasks_tests.run(self.m, self.rep, self.args(), ["c2"])
        results = Path(tempfile.mkdtemp())
        summarise.main(out, results)
        text = (results / "summary.md").read_text(encoding="utf-8")
        self.assertIn("| b2 |", text)
        n = sum(r["verdict"] == "PASS" and r["test"] == "b2" for r in self.rep.rows)
        self.assertIn(f"| b2 | {n} | 0 | 0 | 0 | 0 |", text)
        self.assertIn("one fact", (results / "tasks.md").read_text(encoding="utf-8"))
        everything = "".join(p.read_text(encoding="utf-8") for p in results.iterdir())
        self.assertFalse(fake_moss.KEY in everything)


if __name__ == "__main__":
    unittest.main()
