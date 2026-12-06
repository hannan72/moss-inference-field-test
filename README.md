# moss-inference-field-test

A one-day field test of Moss Inference (private beta): the Inference API and the Tasks API, checked against what docs.moss.dev said on 25 Nov 2026. Run on 3 Dec 2026.

Claude wrote the test scripts with me, ran them and clicked through the portal checks. I chose what to test, read every result and wrote the page.

Not affiliated with Moss. Python standard library only, no SDK, Linux or macOS.

## What is here
| File | What it does |
|---|---|
| `inference_tests.py` | Groups b1 to b10: auth and errors, refused fields, streaming, reply limits, function tools, structured output, retrieval, caches, one burst, too-big requests. Only `moss/fastlane-1` |
| `tasks_tests.py` | Groups c1 to c9: bad requests, one goal five times, output schemas, limits, cancelling, idempotency, files, hard pages, a hidden instruction (optional) |
| `make_index.py`, `data/faq.json` | Builds the small made-up shop index for b7 and b8 |
| `ground_truth.py` | Recomputes the expected task answers from the practice sites. Free |
| `ledger.py` | One spend ledger for all runs: $1 inference, $5 tasks, $1 portal, $7 in all |
| `moss_http.py` | The client: guards, pacing, logging without the project id and key |
| `summarise.py`, `scan_secrets.py` | Tables of counts and costs; a search for secrets before publishing |
| `dry_run.py`, `tests/` | Everything offline against a fake server, with deliberate mistakes the checks must notice |

## Run it
1. Offline, no account: `python3 dry_run.py`, then `python3 ground_truth.py`.
2. Set the two values in your own terminal. They are never read from a file:
   ```bash
   read -rs -p "Project id: " MOSS_PROJECT_ID; echo; export MOSS_PROJECT_ID
   ```
   ```bash
   read -rs -p "Project key: " MOSS_PROJECT_KEY; echo; export MOSS_PROJECT_KEY
   ```
3. In the portal, leave the project's system prompt empty and default indexes off. Both change the answers.
4. `python3 make_index.py create --live`
5. `python3 inference_tests.py --live --only b1`, then the other groups.
6. `python3 tasks_tests.py --plan`, then `python3 tasks_tests.py --live --only c1`, then the other groups.
7. A few hours later: `python3 tasks_tests.py --live --refresh`, because traffic costs arrive late.
8. `python3 make_index.py delete --live`, `python3 summarise.py`, `python3 scan_secrets.py`.

Without `--live`, every script talks to the fake server on your own machine. `python3 ledger.py` shows the spend.

## Reading the results
- PASS: matches the docs or the checked answer. DIFFERS: does not. NOTE: recorded, not judged. ERROR: the check could not run. SKIP: left out on purpose.
- Every row in `results/differs.md` names its log line and request ids. A DIFFERS can be a mistake in the check, so read the line first.
- `logs/*.jsonl` has one line per request: time, request, status, some headers, reply or events, usage, estimated cost. The project id and key are removed.

## Checks corrected during the day
The logs are left as they were written, so three rows in `results/differs.md` and one check in the code need this context.
- b2, "the message names the field": the first version wanted the word `web_search` in the message for a refused `tool_choice`. Moss's message names `tool_choice`, which is clear, so the check was changed after the run. What still stands in that row is the image sent by `file_id`.
- b8 ran twice. In the first run (09:36 UTC) the script took the 202 from `addDocs` as a failure and did not wait for the build job, so "change the document" and "'41' on try 6" from that run prove nothing. The script was fixed, and the second run (09:40 UTC onwards) is the one to read. Its row "addDocs answers 200 with a job id" is a real difference: the docs say 200, Moss answers 202.
- b7, "33 index names": it passed because made-up names are refused as not found before they are counted, so it says nothing about the limit of 32. The check is now called "33 made-up index names", and a note that names the real index 33 times was added to the code. That note was never run live, because the key was already deleted.

## Limits of these tests
- One day, small samples, black box. Five runs is the most any one task gets.
- Costs are computed from the public prices and the reported usage, not read from the bill.
- The structured-output check covers types, required, enum, lists and extra keys, not all of JSON Schema.
- Not tested: speed, other models, vendor keys, MCP servers, the 20-queued-tasks limit, anything that needs another project.
- "How far past the limit" and "did it repeat the text" are recorded, because the docs give no rule.
