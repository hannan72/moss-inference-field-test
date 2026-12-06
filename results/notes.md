# Recorded, not judged

| Group | What | Got | Log line |
| - | - | - | - |
| b10 | a body over 4 MB | the connection was dropped before a reply could be read (SSLEOFError(8, 'EOF occurred in violation of protocol (_ssl.c:2418)')), so this client cannot judge it | b10.jsonl:4 |
| b3 | responses: did it repeat the text exactly? | True | b3.jsonl:16 |
| b4 | hang up after 8 lines of a 400-token reply | 200, request id a0779f875be945fa8bf170f4392de1b6. Look it up on the portal's Usage page: was the rest billed? | b4.jsonl:9 |
| b4 | max_output_tokens 0 | 400 code=invalid_request_error reply tokens=0 | b4.jsonl:13 |
| b4 | max_output_tokens -1 | 400 code=invalid_request_error reply tokens=0 | b4.jsonl:15 |
| b4 | max_output_tokens '16' | 200 code=None reply tokens=2 | b4.jsonl:17 |
| b5 | two lookups in one reply: how many calls? | 2 | b5.jsonl:25 |
| b5 | tool result: an empty result | 200 code=None answer='I couldn’t retrieve location details for order A1. Could you clarify what you mean by “where”—for example, its shipping status, current location, or pickup address?' | b5.jsonl:34 |
| b5 | tool result: a result that is not JSON | 200 code=None answer='Order A1 has been shipped. The lookup didn’t include a location or tracking update, so I can’t confirm its exact current location.' | b5.jsonl:36 |
| b5 | tool result: a refusal | 200 code=None answer='I can’t access order A1 because it belongs to another customer.' | b5.jsonl:38 |
| b5 | tool result: a very long result | 200 code=None answer='I couldn’t find order A1, so I don’t have its location. Could you check the order ID and let me know if it’s correct?' | b5.jsonl:40 |
| b5 | tool result: a call id that was never issued | 400 code=invalid_request_error answer='' | b5.jsonl:42 |
| b6 | responses: values, run 1 | city=Porto nights=3 board=breakfast guests=2 | b6.jsonl:3 |
| b6 | responses: values, run 2 | city=Porto nights=3 board=breakfast guests=2 | b6.jsonl:6 |
| b6 | chat: values, run 1 | city=Porto nights=3 board=breakfast guests=2 | b6.jsonl:9 |
| b6 | chat: values, run 2 | city=Porto nights=3 board=breakfast guests=2 | b6.jsonl:12 |
| b6 | a schema that is not valid | 400 code=model_error '' | b6.jsonl:22 |
| b7 | a question the index cannot answer | I don't know; the available shop rules don’t mention staff hourly pay. | b7.jsonl:9 |
| b7 | moss_search top_k 0 | 400 code=invalid_request_error | b7.jsonl:33 |
| b7 | moss_search top_k 21 | 400 code=invalid_request_error | b7.jsonl:35 |
| b8 | same request twice | prompt tokens: first 98, second 0 | b8.jsonl:3 |
| b8 | before the change: was the second one a cache hit? | True | b8.jsonl:12 |
| b8 | same question right after the change, cache on | STALE: the old value, prompt tokens 0 | b8.jsonl:16 |
| b8 | same question a little later, cache on | STALE: the old value, prompt tokens 0 | b8.jsonl:25 |
| b8 | the document is put back | 202 | b8.jsonl:27 |
| b8 | same request twice | prompt tokens: first 100, second 0 | b8.jsonl:30 |
| b8 | before the change: was the second one a cache hit? | True | b8.jsonl:39 |
| b8 | same question right after the change, cache on | STALE: the old value, prompt tokens 0 | b8.jsonl:46 |
| b8 | same question a little later, cache on | fresh: the new value, prompt tokens 420 | b8.jsonl:59 |
| b8 | the document is put back | 202 | b8.jsonl:61 |
| b9 | 12 at once against a burst of 10 | 200: 12, 429: 0, other: [] | b9.jsonl:13 |
| c1 | a blank goal | 400 code=invalid_request_error | c1.jsonl:40 |
| c2 | how many different answers? | 1 in 5 runs | c2.jsonl:35 |
| c3 | a schema the page cannot fill: is anything marked unverified? | status=completed passed=True method=output_schema problems=None other verification fields=[] fields not in the reference=['content_deleted_at', 'content_expires_at', 'live_url', 'script', 'title', 'trace_available', 'vid | c3.jsonl:11 |
| c4 | cost cap $0.01: how far past it? | model cost $0.0106 against $0.01, 63.8 s against 300 s | c4.jsonl:6 |
| c4 | runtime 60 s: how far past it? | model cost $0.0100 against $0.10, 62.2 s against 60 s | c4.jsonl:26 |
| c5 | cancel while running: how long until it ended? | was running, cancel_requested=True, ended cancelled after 10 s | c5.jsonl:17 |
