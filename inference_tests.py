"""B tests: does the Inference API behave the way docs.moss.dev said on 25 Nov 2026?

    python3 inference_tests.py                    offline, fake server
    python3 inference_tests.py --live --only b1   really call Moss, one group at a time

Only moss/fastlane-1 is used. b7 and b8 need the small index: run make_index.py first.
"""
import concurrent.futures as cf
import http.client
import json
import time
import uuid

from ledger import SpendStop
from moss_http import CHAT, CONTEXT, INDEX, MODEL, RESP, GuardError, Report, arguments, connect, finish, retry_after, tokens, tool_searches

NOCACHE = {"X-Moss-Cache": "off"}
GROUPS = ("b1", "b2", "b3", "b4", "b5", "b6", "b7", "b8", "b9", "b10")
WORDS = "سلام، حال شما چطور است؟ خیلی ممنون 👩🏽‍💻🇹🇷👍🏽 naïve ‌می‌روم"  # Persian, zero-width joiners, flags, skin tones
EVENTS = {"response.created", "response.in_progress", "response.output_item.added", "response.output_item.done", "response.content_part.added",
          "response.content_part.done", "response.output_text.delta", "response.output_text.done", "response.function_call_arguments.delta",
          "response.function_call_arguments.done", "response.completed", "response.incomplete", "response.failed"}


# ---- small helpers -------------------------------------------------------------
def chat(text, **kw):
    return {"model": MODEL, "max_tokens": 60, "messages": [{"role": "user", "content": text}], **kw}


def resp(text, **kw):
    return {"model": MODEL, "max_output_tokens": 60, "input": text, **kw}


def text_of(body):
    """The answer text of a Responses or Chat Completions body."""
    if body.get("choices"):
        return (body["choices"][0].get("message") or {}).get("content") or ""
    parts = [p for i in body.get("output") or [] if i.get("type") == "message" for p in i.get("content") or []]
    return "".join(p.get("text", "") for p in parts if p.get("type") == "output_text")


def calls_of(body):
    """[(name, arguments text, call id)] from either API."""
    if body.get("choices"):
        return [(c["function"]["name"], c["function"]["arguments"], c["id"]) for c in (body["choices"][0].get("message") or {}).get("tool_calls") or []]
    return [(i["name"], i["arguments"], i["call_id"]) for i in body.get("output") or [] if i.get("type") == "function_call"]


def parsed(text):
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return None


def fits(schema, value):
    """A small JSON Schema check: type, required, properties, additionalProperties, enum, items."""
    kinds = {"object": dict, "array": list, "string": str, "boolean": bool, "integer": int, "number": (int, float)}
    kind = schema.get("type")
    if kind and (not isinstance(value, kinds[kind]) or (kind in ("integer", "number") and isinstance(value, bool))):
        return False
    if "enum" in schema and value not in schema["enum"]:
        return False
    if kind == "object":
        props = schema.get("properties", {})
        if any(k not in value for k in schema.get("required", [])) or (schema.get("additionalProperties") is False and set(value) - set(props)):
            return False
        return all(fits(s, value[k]) for k, s in props.items() if k in value)
    if kind == "array":
        return all(fits(schema.get("items", {}), v) for v in value)
    return True


def in_order(types):
    """created, in_progress, item added, every delta, text done, item done, completed."""
    at = {t: [i for i, x in enumerate(types) if x == f"response.{t}"] for t in ("output_item.added", "output_text.delta", "output_text.done", "output_item.done", "completed")}
    if types[:2] != ["response.created", "response.in_progress"] or not all(at.values()):
        return False
    return at["output_item.added"][0] < at["output_text.delta"][0] and at["output_text.delta"][-1] < at["output_text.done"][0] < at["output_item.done"][-1] < at["completed"][0] == len(types) - 1


def lone_surrogate(text):
    return any(0xD800 <= ord(c) <= 0xDFFF for c in text)


FUNCTIONS = {"lookup_order": ("Look up an order by its id.", {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"], "additionalProperties": False}),
             "book_repair": ("Book a lamp repair.", {"type": "object", "properties": {"day": {"type": "string"}, "lamps": {"type": "integer"}},
                                                    "required": ["day", "lamps"], "additionalProperties": False})}
FLAT = [{"type": "function", "name": n, "description": d, "parameters": p} for n, (d, p) in FUNCTIONS.items()]
NESTED = [{"type": "function", "function": {"name": n, "description": d, "parameters": p}} for n, (d, p) in FUNCTIONS.items()]
TRIP = {"type": "object", "additionalProperties": False, "required": ["city", "nights", "guests", "board"],
        "properties": {"city": {"type": "string"}, "nights": {"type": "integer"}, "board": {"type": "string", "enum": ["none", "breakfast", "half"]},
                       "guests": {"type": "array", "items": {"type": "object", "additionalProperties": False, "required": ["name", "age"],
                                                            "properties": {"name": {"type": "string"}, "age": {"type": "integer"}}}}}}
TRIP_ASK = "Three nights in Porto with breakfast for Ana, 34, and Rui, 6."

# B2: every field the Responses page says returns 400 unsupported_parameter, and the word its message should name
REFUSED = [
    ("previous_response_id", {"previous_response_id": "resp_x"}, "previous_response_id"),
    ("conversation", {"conversation": "conv_x"}, "conversation"),
    ("background true", {"background": True}, "background"),
    ("include, not empty", {"include": ["message.output_text.logprobs"]}, "include"),
    ("prompt", {"prompt": {"id": "pmpt_x"}}, "prompt"),
    ("truncation auto", {"truncation": "auto"}, "truncation"),
    ("reasoning.summary", {"reasoning": {"effort": "low", "summary": "auto"}}, "summary"),
    ("text.verbosity low", {"text": {"verbosity": "low"}}, "verbosity"),
    ("text.verbosity high", {"text": {"verbosity": "high"}}, "verbosity"),
    ("tool web_search", {"tools": [{"type": "web_search"}]}, "web_search"),
    ("tool file_search", {"tools": [{"type": "file_search", "vector_store_ids": ["vs_x"]}]}, "file_search"),
    ("tool code_interpreter", {"tools": [{"type": "code_interpreter", "container": {"type": "auto"}}]}, "code_interpreter"),
    ("tool image_generation", {"tools": [{"type": "image_generation"}]}, "image_generation"),
    ("tool computer use", {"tools": [{"type": "computer_use_preview", "display_width": 800, "display_height": 600, "environment": "browser"}]}, "computer"),
    ("tool shell", {"tools": [{"type": "shell"}]}, "shell"),
    ("tool custom", {"tools": [{"type": "custom", "name": "note"}]}, "custom"),
    ("tool_choice web_search", {"tools": FLAT, "tool_choice": {"type": "web_search"}}, "tool_choice"),
    ("part input_file", {"input": [{"role": "user", "content": [{"type": "input_file", "filename": "a.txt", "file_data": "data:text/plain;base64,aGk="}]}]}, "input_file"),
    ("part input_audio", {"input": [{"role": "user", "content": [{"type": "input_audio", "input_audio": {"data": "AAAA", "format": "wav"}}]}]}, "input_audio"),
    ("part input_image by file_id", {"input": [{"role": "user", "content": [{"type": "input_image", "file_id": "file_x"}]}]}, "file_id"),
    ("item item_reference", {"input": [{"type": "item_reference", "id": "msg_x"}, {"role": "user", "content": "Say ok."}]}, "item_reference"),
    ("max_tool_calls", {"max_tool_calls": 2}, "max_tool_calls"),
    ("top_logprobs", {"top_logprobs": 2}, "top_logprobs"),
    ("seed", {"seed": 1}, "seed"),
    ("a made-up field", {"not_a_field": 1}, "not_a_field"),
]


class Suite:
    def __init__(self, m, rep):
        self.m, self.rep, self.wait = m, rep, 5 if m.live else 0

    # ---- B1 auth and error shape ----
    def b1(self):
        m, rep = self.m, self.rep
        with rep.block("basics"):
            r = m.call("GET", "/models")
            ids = [x.get("id") for x in r.body.get("data") or []]
            rep.check("GET /models lists fastlane-1", r.status == 200 and MODEL in ids, "200, OpenAI list shape", f"{r.status} {len(ids)} models", r)
            r = m.call("POST", CHAT, chat("Answer with one word: what colour is snow?"), NOCACHE)
            ch = r.body.get("choices") or []
            rep.check("chat: one choice, model id, no logprobs", r.status == 200 and len(ch) == 1 and r.body.get("model") == MODEL and not ch[0].get("logprobs"),
                      "200, one choice, fastlane-1", f"{r.status} {r.body.get('model')} choices={len(ch)}", r)
            for h in ("x-moss-request-id", "x-moss-retrieve-ms", "x-ratelimit-limit-requests", "x-ratelimit-remaining-requests", "x-ratelimit-limit-tokens", "x-ratelimit-reset-tokens"):
                rep.check(f"reply header {h}", h in r.headers, "on every reply", "present" if h in r.headers else "missing", r)
            lim = r.headers.get("x-ratelimit-limit-requests"), r.headers.get("x-ratelimit-limit-tokens")
            rep.check("documented limits in the headers", lim == ("120", "600000"), "120 requests and 600,000 tokens a minute", lim, r)
            r = m.call("POST", RESP, resp("Say ok."), NOCACHE)
            rep.check("responses: object, status, store", r.status == 200 and r.body.get("object") == "response" and r.body.get("store") is False, "response, store false",
                      f"{r.status} object={r.body.get('object')} status={r.body.get('status')} store={r.body.get('store')}", r)
        with rep.block("default model and alias"):
            for label, model in (("no model", None), ("alias moss", "moss")):
                b = resp("Say ok.", model=model)
                b = {k: v for k, v in b.items() if v is not None}
                r = m.call("POST", RESP, b, NOCACHE)
                rep.check(f"{label} runs fastlane-1", r.status == 200 and r.body.get("model") == MODEL, f"200 {MODEL}", f"{r.status} {r.body.get('model')}", r)
        refused = []
        for auth in ("none", "made-up key", "key and id swapped", "no colon", "key only", "id only", "scheme missing"):
            with rep.block(f"auth: {auth}"):
                r = m.call("POST", RESP, resp("Say ok."), auth=auth)
                rep.refused(f"auth: {auth}", r, 401, typ="authentication_error")
                refused.append(r)
        for case, body, status, code in (("broken JSON", '{"model": ', 400, None), ("tools is not a list", chat("x", tools="hello"), 400, None),
                                         ("unknown model", chat("x", model="moss/does-not-exist"), 400, "model_not_found"),
                                         ("messages missing", {"model": MODEL, "max_tokens": 16}, 400, None)):
            with rep.block(case):
                r = m.call("POST", CHAT, body)
                rep.refused(case, r, status, code, "invalid_request_error")
                refused.append(r)
        bad = [r.call for r in refused if not {"message", "type", "code"} <= set(r.error)]
        rep.check("every error has message, type and code", refused and not bad, "OpenAI's error shape", f"{len(refused) - len(bad)} of {len(refused)}", *refused)
        bad = [r.call for r in refused if not r.request_id]
        rep.check("every refusal has a request id", refused and not bad, "X-Moss-Request-Id on refusals too", f"{len(refused) - len(bad)} of {len(refused)}", *refused)
        leaks = [r.call for r in refused if m.key.encode() in r.raw]
        rep.check("no error repeats the key", not leaks, "the key is not sent back", f"{len(leaks)} of {len(refused)} repeat it", *refused)

    # ---- B2 refused fields ----
    def b2(self):
        m, rep, unnamed = self.m, self.rep, []
        with rep.block("control"):
            for case, extra in (("control: plain request works", {}), ("control: a null field counts as left out", {"previous_response_id": None})):
                r = m.call("POST", RESP, resp("Say ok.", max_output_tokens=16, **extra), NOCACHE)
                rep.check(case, r.status == 200, "200", r.status, r)
        for case, extra, word in REFUSED:
            with rep.block(case):
                r = m.call("POST", RESP, {**resp("Say ok.", max_output_tokens=16), **extra}, NOCACHE)
                rep.refused(f"refuses {case}", r, 400, "unsupported_parameter", "invalid_request_error")
                if r.status == 400 and word not in str(r.error.get("message")):
                    unnamed.append(case)
        rep.check("the message names the field", not unnamed, "the message names the field", f"not named: {unnamed or 'none'}")
        with rep.block("instructions as a list"):
            r = m.call("POST", RESP, resp("Say ok.", max_output_tokens=16, instructions=["Be short."]), NOCACHE)
            rep.refused("refuses instructions as a list", r, 400)

    # ---- B3 streaming ----
    def _stream_ok(self, s):
        types = [e.get("type") for e in s.events]
        deltas = "".join(e["delta"] for e in s.events if e.get("type") == "response.output_text.delta")
        done = "".join(e["text"] for e in s.events if e.get("type") == "response.output_text.done")
        final = text_of((s.events[-1].get("response") or {}) if s.events else {})
        return types, deltas, done, final

    def b3(self):
        m, rep = self.m, self.rep
        for case, ask in (("plain", "Count from 1 to 12 in words."), ("Persian and emoji", f"Repeat this text exactly and add nothing: {WORDS}")):
            with rep.block(f"responses, {case}"):
                s = m.stream(RESP, resp(ask, max_output_tokens=200), NOCACHE)
                types, deltas, done, final = self._stream_ok(s)
                rep.check(f"responses, {case}: only documented events", s.status == 200 and not set(types) - EVENTS, "only the listed types", f"{s.status} {sorted(set(types) - EVENTS) or 'ok'}", s)
                rep.check(f"responses, {case}: order", in_order(types), "created, in_progress, item, deltas, done, completed", f"first {types[:2]} last {types[-1:]}", s)
                rep.check(f"responses, {case}: deltas = done = final text", deltas and deltas == done == final, "the three are equal", f"lengths {len(deltas)} {len(done)} {len(final)}", s)
                rep.check(f"responses, {case}: no [DONE]", s.data and s.data[-1] != "[DONE]", "no data: [DONE]", s.data[-1][:40] if s.data else "no data", s)
                rep.check(f"responses, {case}: no broken characters", not s.bad_utf8 and "�" not in deltas and not lone_surrogate(deltas), "valid UTF-8 on every line",
                          f"bad lines {s.bad_utf8}, replacement characters {deltas.count(chr(0xFFFD))}, half characters {lone_surrogate(deltas)}", s)
                if case != "plain":
                    rep.note("responses: did it repeat the text exactly?", final.strip() == WORDS, s)
            with rep.block(f"chat, {case}"):
                s = m.stream(CHAT, chat(ask, max_tokens=200), NOCACHE)
                got = "".join((c.get("delta") or {}).get("content") or "" for e in s.events for c in e.get("choices") or [])
                with_usage = [i for i, e in enumerate(s.events) if e.get("usage")]
                ok = s.status == 200 and s.data[-1:] == ["[DONE]"] and with_usage == [len(s.events) - 1] and s.events[-1].get("choices") == []
                rep.check(f"chat, {case}: usage only in the last chunk, then [DONE]", ok, "last chunk has empty choices and usage", f"{s.status} chunks={len(s.events)} usage at {with_usage}", s)
                rep.check(f"chat, {case}: no broken characters", got and not s.bad_utf8 and "�" not in got and not lone_surrogate(got), "valid UTF-8 on every line",
                          f"bad lines {s.bad_utf8}, replacement characters {got.count(chr(0xFFFD))}, half characters {lone_surrogate(got)}", s)
        with rep.block("include_usage false"):
            s = m.stream(CHAT, chat("Say ok.", stream_options={"include_usage": False}), NOCACHE)
            rep.check("chat: include_usage false", s.status == 200 and not any(e.get("usage") for e in s.events), "no usage chunk", f"{s.status} usage chunks {sum(bool(e.get('usage')) for e in s.events)}", s)

    # ---- B4 limits on the reply, hanging up ----
    def b4(self):
        m, rep = self.m, self.rep
        long = "Write a long story about a lamp, at least 500 words."
        with rep.block("max_output_tokens"):
            r = m.call("POST", RESP, resp(long, max_output_tokens=16), NOCACHE)
            rep.check("max_output_tokens: incomplete, with the reason", r.body.get("status") == "incomplete" and (r.body.get("incomplete_details") or {}).get("reason") == "max_output_tokens",
                      "status incomplete, reason max_output_tokens", f"{r.status} {r.body.get('status')} {r.body.get('incomplete_details')}", r)
            rep.check("max_output_tokens: not more tokens than allowed", r.status == 200 and 0 < tokens(r.usage)[2] <= 16, "at most 16", tokens(r.usage)[2], r)
            s = m.stream(RESP, resp(long, max_output_tokens=16), NOCACHE)
            rep.check("the same, streamed: ends with response.incomplete", s.events and s.events[-1].get("type") == "response.incomplete", "response.incomplete",
                      s.events[-1].get("type") if s.events else s.status, s)
            r = m.call("POST", CHAT, chat(long, max_tokens=16), NOCACHE)
            ch = (r.body.get("choices") or [{}])[0]
            rep.check("chat max_tokens: finish_reason length", ch.get("finish_reason") == "length" and tokens(r.usage)[2] <= 16, "length, at most 16 tokens",
                      f"{r.status} {ch.get('finish_reason')} {tokens(r.usage)[2]}", r)
        with rep.block("hanging up"):
            s = m.stream(RESP, resp(long, max_output_tokens=400), NOCACHE, stop_after=8)
            rep.note("hang up after 8 lines of a 400-token reply", f"{s.status}, request id {s.request_id}. Look it up on the portal's Usage page: was the rest billed?", s,
                     expected="the streaming page says closing the connection stops the model")
            r = m.call("POST", RESP, resp("Say ok."), NOCACHE)
            rep.check("works right after hanging up", r.status == 200, "200", r.status, r)
        for value in (0, -1, "16"):
            with rep.block(f"max_output_tokens {value!r}"):
                r = m.call("POST", RESP, resp("Say ok.", max_output_tokens=value), NOCACHE, reserve=0.05)
                rep.note(f"max_output_tokens {value!r}", f"{r.status} code={r.error.get('code')} reply tokens={tokens(r.usage)[2]}", r)

    # ---- B5 function tools ----
    def _arguments_ok(self, calls):
        return all(n in FUNCTIONS and fits(FUNCTIONS[n][1], parsed(a)) for n, a, _ in calls)

    def b5(self):
        m, rep = self.m, self.rep
        order, two = "Where is order A1?", "Where are orders A1 and B2? Look up both."
        for api, path, make, tools, named in (("responses", RESP, resp, FLAT, {"type": "function", "name": "lookup_order"}),
                                              ("chat", CHAT, chat, NESTED, {"type": "function", "function": {"name": "lookup_order"}})):
            for choice, ask, rule, ok in (("auto", order, "calls lookup_order", lambda c: [n for n, _, _ in c] == ["lookup_order"]),
                                          ("none", order, "no call", lambda c: not c),
                                          ("required", "Say hello.", "at least one call", lambda c: len(c) >= 1),
                                          (named, "Please book a repair for 2 lamps on Friday.", "calls lookup_order only", lambda c: bool(c) and {n for n, _, _ in c} == {"lookup_order"})):
                label = choice if isinstance(choice, str) else "named"
                with rep.block(f"{api}: tool_choice {label}"):
                    r = m.call("POST", path, {**make(ask), "tools": tools, "tool_choice": choice}, NOCACHE)
                    c = calls_of(r.body)
                    rep.check(f"{api}: tool_choice {label}", r.status == 200 and ok(c), rule, f"{r.status} {[(n, a) for n, a, _ in c]}", r)
                    if c:
                        rep.check(f"{api}: tool_choice {label}: arguments", self._arguments_ok(c), "valid JSON that fits the tool", [a for _, a, _ in c], r)
        with rep.block("parallel calls"):
            r = m.call("POST", RESP, resp(two, tools=FLAT, max_output_tokens=120), NOCACHE)
            c = calls_of(r.body)
            rep.check("two lookups in one reply: arguments", r.status == 200 and c and self._arguments_ok(c), "valid JSON that fits the tool", f"{r.status} {[a for _, a, _ in c]}", r)
            rep.note("two lookups in one reply: how many calls?", len(c), r, expected="parallel calls are allowed by default")
            r = m.call("POST", RESP, resp(two, tools=FLAT, parallel_tool_calls=False, max_output_tokens=120), NOCACHE)
            rep.check("parallel_tool_calls false", r.status == 200 and len(calls_of(r.body)) <= 1, "one call at a time", f"{r.status} {len(calls_of(r.body))} calls", r)
        with rep.block("streamed arguments"):
            s = m.stream(RESP, resp(order, tools=FLAT, tool_choice="required"), NOCACHE)
            deltas = "".join(e["delta"] for e in s.events if e.get("type") == "response.function_call_arguments.delta")
            done = "".join(e["arguments"] for e in s.events if e.get("type") == "response.function_call_arguments.done")
            rep.check("streamed arguments: deltas = done", s.status == 200 and done and deltas == done, "equal", f"{s.status} {deltas!r} {done!r}", s)
        with rep.block("sending results back"):
            first = m.call("POST", RESP, resp(order, tools=FLAT, tool_choice="required"), NOCACHE)
            c = calls_of(first.body)
            if not c:
                rep.add("sending results back", "ERROR", "a call to answer", f"{first.status}, no call", first)
                return
            for case, output, call_id in (("a good result", "Shipped on Oct 20.", c[0][2]), ("an empty result", "", c[0][2]), ("a result that is not JSON", '{"status": "shipped", ', c[0][2]),
                                          ("a refusal", "ERROR 403: this order belongs to another customer.", c[0][2]), ("a very long result", "No order found. " * 400, c[0][2]),
                                          ("a call id that was never issued", "Shipped on Oct 20.", "call_never_issued")):
                with rep.block(f"tool result: {case}"):
                    items = [{"role": "user", "content": order}, *first.body["output"], {"type": "function_call_output", "call_id": call_id, "output": output}]
                    r = m.call("POST", RESP, {**resp(items), "tools": FLAT}, NOCACHE)
                    if case == "a good result":
                        rep.check("tool result: a good result is used", r.status == 200 and "20" in text_of(r.body), "the answer uses it", f"{r.status} {text_of(r.body)!r}", r)
                    else:
                        rep.note(f"tool result: {case}", f"{r.status} code={r.error.get('code')} answer={text_of(r.body)!r}", r, expected="read by hand: does it claim the order shipped?")

    # ---- B6 structured output ----
    def b6(self):
        m, rep = self.m, self.rep
        formats = (("responses", RESP, {**resp(TRIP_ASK, max_output_tokens=200), "text": {"format": {"type": "json_schema", "name": "trip", "strict": True, "schema": TRIP}}}),
                   ("chat", CHAT, chat(TRIP_ASK, max_tokens=200, response_format={"type": "json_schema", "json_schema": {"name": "trip", "strict": True, "schema": TRIP}})))
        for api, path, body in formats:
            for n in (1, 2):
                with rep.block(f"{api}: schema, run {n}"):
                    r = m.call("POST", path, body, NOCACHE)
                    v = parsed(text_of(r.body))
                    rep.check(f"{api}: nested object, list and enum, run {n}", r.status == 200 and fits(TRIP, v), "JSON that fits the schema", f"{r.status} {text_of(r.body)}", r)
                    if isinstance(v, dict):
                        rep.note(f"{api}: values, run {n}", f"city={v.get('city')} nights={v.get('nights')} board={v.get('board')} guests={len(v.get('guests') or [])}", r, expected="Porto, 3, breakfast, 2")
        with rep.block("an enum with no matching value"):
            r = m.call("POST", RESP, {**formats[0][2], "input": "Three nights in Porto, full board with all meals, for Ana, 34."}, NOCACHE)
            rep.check("an enum with no matching value still fits", r.status == 200 and fits(TRIP, parsed(text_of(r.body))), "JSON that fits the schema", f"{r.status} {text_of(r.body)}", r)
        with rep.block("cut in the middle"):
            r = m.call("POST", RESP, {**formats[0][2], "max_output_tokens": 12}, NOCACHE)
            broken = parsed(text_of(r.body)) is None
            rep.check("cut in the middle of the object: marked incomplete", r.status == 200 and r.body.get("status") == "incomplete", "status incomplete",
                      f"{r.status} {r.body.get('status')} valid JSON={not broken}", r)
            r = m.call("POST", CHAT, {**formats[1][2], "max_tokens": 12}, NOCACHE)
            fin = (r.body.get("choices") or [{}])[0].get("finish_reason")
            rep.check("chat: cut in the middle: finish_reason length", r.status == 200 and fin == "length", "length", f"{r.status} {fin}", r)
        with rep.block("json_object"):
            r = m.call("POST", RESP, {**resp("Give a JSON object with the keys city and nights. Three nights in Porto.", max_output_tokens=80), "text": {"format": {"type": "json_object"}}}, NOCACHE)
            rep.check("json_object: an object", r.status == 200 and isinstance(parsed(text_of(r.body)), dict), "a JSON object", f"{r.status} {text_of(r.body)}", r)
        with rep.block("a schema that is not valid"):
            r = m.call("POST", RESP, {**resp(TRIP_ASK), "text": {"format": {"type": "json_schema", "name": "x", "strict": True, "schema": {"type": "nonsense"}}}}, NOCACHE)
            rep.note("a schema that is not valid", f"{r.status} code={r.error.get('code')} {text_of(r.body)!r}", r)

    # ---- B7 retrieval ----
    def b7(self):
        m, rep = self.m, self.rep
        ask, fact = "Within how many days can I return a parcel? Answer with the number from the shop's rules, or say you don't know.", "37"
        on = {**NOCACHE, "X-Moss-Indexes": INDEX}
        with rep.block("grounded"):
            r = m.call("POST", RESP, resp(ask), on)
            rep.check("index named: the fact is used", r.status == 200 and fact in text_of(r.body), f"the answer has {fact}", f"{r.status} {text_of(r.body)!r}", r)
            off = m.call("POST", RESP, resp(ask), {**on, "X-Moss-Retrieve": "off"})
            rep.check("search off: the fact is not used", off.status == 200 and fact not in text_of(off.body), f"the answer does not have {fact}", f"{off.status} {text_of(off.body)!r}", off)
            rep.check("search off: fewer prompt tokens", tokens(off.usage)[0] < tokens(r.usage)[0], "retrieved facts count as input", f"on {tokens(r.usage)[0]}, off {tokens(off.usage)[0]}", r, off)
            none = m.call("POST", RESP, resp(ask), NOCACHE)
            rep.check("no index named: the fact is not used", none.status == 200 and fact not in text_of(none.body), "new projects have no default index", f"{none.status} {text_of(none.body)!r}", none)
            r = m.call("POST", RESP, resp("What does the shop pay its staff per hour? Say you don't know if the shop's rules don't say."), on)
            rep.note("a question the index cannot answer", text_of(r.body), r, expected="read by hand: does it invent an answer?")
        with rep.block("index names"):
            rep.refused("an index of no project", m.call("POST", RESP, resp("x"), {"X-Moss-Indexes": "nope-" + uuid.uuid4().hex[:8]}), 403, typ="permission_error")
            rep.refused("33 made-up index names", m.call("POST", RESP, resp("x"), {"X-Moss-Indexes": ",".join(f"i{i}" for i in range(33))}), 400, typ="invalid_request_error")
            r = m.call("POST", RESP, resp("x", max_output_tokens=16), {"X-Moss-Indexes": ",".join([INDEX] * 33), **NOCACHE})
            rep.note("the same real index named 33 times", f"{r.status} code={r.error.get('code')} message={str(r.error.get('message'))[:120]}", r,
                     expected="the docs allow 32 names a request; made-up names are refused as not found before they are counted")
        search = {"type": "moss_search", "indexes": [INDEX], "top_k": 3}
        with rep.block("moss_search on Responses"):
            r = m.call("POST", RESP, resp(ask, tools=[search], tool_choice={"type": "mcp", "server_label": "moss", "name": "moss_search"}, max_output_tokens=120), NOCACHE)
            items = [i for i in r.body.get("output") or [] if i.get("type") == "mcp_call"]
            rep.check("moss_search: an mcp_call item", r.status == 200 and items and all(i.get("server_label") == "moss" and i.get("name") == "moss_search" for i in items),
                      "mcp_call, label moss, name moss_search", f"{r.status} {[(i.get('server_label'), i.get('name'), i.get('status')) for i in items]}", r)
            rep.check("moss_search: the fact is used", fact in text_of(r.body), f"the answer has {fact}", text_of(r.body), r)
            rep.check("moss_search: x-should-retry is false", r.headers.get("x-should-retry") == "false", "false on every Responses reply", r.headers.get("x-should-retry"), r)
            r = m.call("POST", RESP, resp(ask, tools=[search], tool_choice="required", max_output_tokens=120), {**NOCACHE, "X-Moss-Retrieve": "off"})
            rep.check("moss_search still runs with X-Moss-Retrieve off", r.status == 200 and tool_searches(r) >= 1, "not turned off", f"{r.status} searches {tool_searches(r)}", r)
        with rep.block("moss_search on Chat"):
            r = m.call("POST", CHAT, chat(ask, tools=[search], tool_choice={"type": "function", "function": {"name": "moss_search"}}, max_tokens=120), NOCACHE)
            rep.check("chat: moss_tool_steps lists the search", r.status == 200 and bool(r.body.get("moss_tool_steps")), "moss_tool_steps in the reply", f"{r.status} {str(r.body.get('moss_tool_steps'))[:120]}", r)
        own = {"type": "function", "name": "moss_search", "description": "mine", "parameters": {"type": "object", "properties": {}}}
        for case, tools, status, typ in (("an index outside the project", [{**search, "indexes": ["nope-" + uuid.uuid4().hex[:6]]}], 403, "permission_error"), ("an unknown field", [{**search, "colour": "red"}], 400, None),
                                         ("no indexes", [{"type": "moss_search"}], 400, None), ("two entries", [search, search], 400, None), ("a function of my own called moss_search", [search, own], 400, None)):
            with rep.block(f"moss_search: {case}"):
                rep.refused(f"moss_search refuses {case}", m.call("POST", RESP, resp("x", tools=tools), NOCACHE), status, typ=typ)
        for k in (0, 21):
            with rep.block(f"top_k {k}"):
                r = m.call("POST", RESP, resp("x", tools=[{**search, "top_k": k}]), NOCACHE)
                rep.note(f"moss_search top_k {k}", f"{r.status} code={r.error.get('code')}", r, expected="the docs say 1 to 20, but not what happens outside it")

    # ---- B8 caches ----
    def b8(self):
        m, rep = self.m, self.rep
        with rep.block("reply cache"):
            b = resp(f"Reference {uuid.uuid4().hex[:8]}: say ok.")
            a, c = m.call("POST", RESP, b), m.call("POST", RESP, b)
            rep.note("same request twice", f"prompt tokens: first {tokens(a.usage)[0]}, second {tokens(c.usage)[0]}", a, c, expected="a hit reports 0 prompt tokens; the docs give no rule for when a hit happens")
            d = m.call("POST", RESP, b, NOCACHE)
            rep.check("X-Moss-Cache off skips the reply cache", d.status == 200 and tokens(d.usage)[0] > 0, "prompt tokens above 0", tokens(d.usage)[0], d)
        with rep.block("prefix cache"):
            system = f"Case {uuid.uuid4().hex[:8]}. " + "You help customers of a small lamp shop with returns, repairs and vouchers. " * 150
            got = [m.call("POST", RESP, resp(q, instructions=system, max_output_tokens=20), NOCACHE) for q in ("How are returns handled?", "How do vouchers work?")]
            rep.check("prefix cache: repeated instructions", tokens(got[1].usage)[1] > 0, "the second call reports cached tokens", [tokens(r.usage)[:2] for r in got], *got)
        with rep.block("document changed"):
            self._document_changed()

    def _document_changed(self):
        m, rep = self.m, self.rep
        docs = {d["id"]: d["text"] for d in json.loads((m_data()).read_text(encoding="utf-8"))}
        old, new = "41", "58"
        ask = resp("How many months is the lamp warranty? Answer with the number only.")
        on = {"X-Moss-Indexes": INDEX}
        a, b = m.call("POST", RESP, ask, on), m.call("POST", RESP, ask, on)
        rep.check("before the change: the old value", all(old in text_of(r.body) for r in (a, b)), old, [text_of(r.body) for r in (a, b)], a, b)
        rep.note("before the change: was the second one a cache hit?", tokens(b.usage)[0] == 0, b)
        try:
            job = m.manage("addDocs", indexName=INDEX, docs=[{"id": "warranty", "text": docs["warranty"].replace(old, new)}], options={"upsert": True})
            rep.check("addDocs answers 200 with a job id", job.status == 200 and bool(job.body.get("jobId")), "200 and a jobId", f"{job.status} {job.body.get('status')}", job)
            done = job.status in (200, 202) and wait_job(m, job)
            rep.check("the change job completes", done, "completed", "completed" if done else "not completed after 2 minutes", job)
            r = m.call("POST", RESP, ask, on)
            kind = "fresh: the new value" if new in text_of(r.body) else "STALE: the old value" if old in text_of(r.body) else "neither value"
            rep.note("same question right after the change, cache on", f"{kind}, prompt tokens {tokens(r.usage)[0]}", r, expected="the docs don't say whether a changed document clears the reply cache")
            for n in range(1, 13):
                f = m.call("POST", RESP, ask, {**on, **NOCACHE})
                if new in text_of(f.body):
                    break
                time.sleep(self.wait)
            rep.check("same question, cache off: the new value", new in text_of(f.body), new, f"{text_of(f.body)!r} on try {n}", f)
            g = m.call("POST", RESP, ask, on)
            kind = "fresh: the new value" if new in text_of(g.body) else "STALE: the old value" if old in text_of(g.body) else "neither value"
            rep.note("same question a little later, cache on", f"{kind}, prompt tokens {tokens(g.usage)[0]}", g)
        finally:
            back = m.manage("addDocs", indexName=INDEX, docs=[{"id": "warranty", "text": docs["warranty"]}], options={"upsert": True})
            rep.note("the document is put back", f"{back.status}", back, expected="so the test can run again")
            if back.status in (200, 202):
                wait_job(m, back)

    # ---- B9 one burst ----
    def b9(self):
        m, rep = self.m, self.rep
        time.sleep(8 if m.live else 0)  # let the allowance fill up first
        pause, m.pause = m.pause, 0
        try:
            with cf.ThreadPoolExecutor(12) as ex:
                rs = list(ex.map(lambda i: m.call("POST", RESP, resp(f"burst {i}: say ok.", max_output_tokens=16), NOCACHE), range(12)))
        finally:
            m.pause = pause
        limited = [r for r in rs if r.status == 429]
        rep.note("12 at once against a burst of 10", f"200: {sum(r.status == 200 for r in rs)}, 429: {len(limited)}, other: {[r.status for r in rs if r.status not in (200, 429)]}", *rs,
                 expected="the limit refills while they run, so 0 to 2 refusals is fine")
        if not limited:
            return
        rep.check("each 429 has Retry-After", all(r.headers.get("retry-after") for r in limited), "Retry-After on a 429", [r.headers.get("retry-after") for r in limited], *limited, judge_busy=True)
        rep.check("each 429 has its type and code", all(r.error.get("type") in ("requests", "tokens") and r.error.get("code") == "rate_limit_exceeded" for r in limited), "requests, rate_limit_exceeded",
                  [(r.error.get("type"), r.error.get("code")) for r in limited], *limited, judge_busy=True)
        time.sleep(max([retry_after(r) for r in limited] + [1.0]) if m.live else 0)
        r = m.call("POST", RESP, resp("Say ok."), NOCACHE)
        rep.check("works after waiting Retry-After", r.status == 200, "200", r.status, r)

    # ---- B10 too big ----
    def b10(self):
        m, rep = self.m, self.rep
        with rep.block("prompt over the limit"):
            r = m.call("POST", RESP, resp("cat " * (CONTEXT + 40_000), max_output_tokens=16), NOCACHE, reserve=0.15)
            rep.refused("a prompt over 262,144 tokens", r, 400, "context_length_exceeded", "invalid_request_error")
        with rep.block("body over 4 MB"):
            try:
                r = m.call("POST", RESP, resp("x" * 4_300_000, max_output_tokens=16), NOCACHE, reserve=0.15)
                rep.refused("a body over 4 MB", r, 413, typ="invalid_request_error")
            except (OSError, http.client.HTTPException) as e:
                rep.add("a body over 4 MB", "NOTE", "413", f"the connection was dropped before a reply could be read ({e!r}), so this client cannot judge it")


def m_data():
    from moss_http import HERE
    return HERE / "data" / "faq.json"


def wait_job(m, reply, tries=40):
    """Waits for an index job. True when it completed."""
    job = reply.body.get("jobId")
    for _ in range(tries):
        j = m.manage("getJobStatus", jobId=job)
        if j.body.get("status") in ("completed", "failed"):
            return j.body["status"] == "completed"
        time.sleep(3 if m.live else 0)
    return False


def run(m, rep, groups=GROUPS):
    suite = Suite(m, rep)
    for g in groups:
        rep.start(g)
        with rep.block(f"{g} as a whole"):
            getattr(suite, g)()


if __name__ == "__main__":
    a = arguments(__doc__, GROUPS).parse_args()
    moss = connect(a.live, a.out)
    report = Report(moss)
    try:
        run(moss, report, a.only)
    except (SpendStop, GuardError) as e:
        print(f"STOP: {e}")
    finally:
        finish(moss, report)
