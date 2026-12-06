"""Turns logs/*.jsonl into tables of counts and costs. No opinions, no speed numbers.

    python3 summarise.py              logs/ to results/
"""
import json
import sys
from collections import Counter, defaultdict
from pathlib import Path

from ledger import STOPS, TOTAL_STOP, Ledger

HERE = Path(__file__).resolve().parent
VERDICTS = ("PASS", "DIFFERS", "NOTE", "ERROR", "SKIP")


def cell(value, limit=220):
    return str(value).replace("|", "\\|").replace("\n", " ")[:limit]


def table(head, rows):
    return "\n".join(["| " + " | ".join(head) + " |", "|" + " - |" * len(head)] + ["| " + " | ".join(cell(c) for c in r) + " |" for r in rows]) + "\n"


def load(logs):
    rows = []
    for f in sorted(logs.glob("[bc]*.jsonl")):
        for n, line in enumerate(f.read_text(encoding="utf-8").splitlines(), 1):
            rows.append({**json.loads(line), "where": f"{f.name}:{n}"})
    return rows


def group_key(name):
    return name[0], int(name[1:]) if name[1:].isdigit() else 0


def main(logs, results):
    rows = load(logs)
    checks, tasks, calls = ([r for r in rows if r.get("kind") == k] for k in ("check", "task", "call"))
    results.mkdir(parents=True, exist_ok=True)
    per = defaultdict(Counter)
    for r in checks:
        per[r["test"]][r["verdict"]] += 1
    sent = Counter(r["test"] for r in calls)
    groups = sorted(per, key=group_key)
    out = ["# Summary", "", "PASS: matches the docs or the checked answer. DIFFERS: does not. NOTE: recorded, not judged. ERROR: the check could not run. SKIP: left out on purpose.",
           "If a group was run more than once, every run is counted.", "", table(["Group", *VERDICTS, "Requests logged"], [[g, *[per[g][v] for v in VERDICTS], sent[g]] for g in groups])]
    out += ["## Spend counted by the ledger", ""]
    t = Ledger(logs / "ledger.jsonl").totals()
    out += [table(["Part", "Counted", "Stop"], [[g, f"${t[g]:.4f}", f"${STOPS[g]:.2f}"] for g in STOPS] + [["all", f"${t['total']:.4f}", f"${TOTAL_STOP:.2f}"]])]
    out += ["A task's traffic cost that Moss has not reported yet is counted as $0.10."]
    (results / "summary.md").write_text("\n".join(out) + "\n", encoding="utf-8")

    worth = [r for r in checks if r["verdict"] in ("DIFFERS", "ERROR")]
    (results / "differs.md").write_text("# Differences and errors\n\nA DIFFERS can be a mistake in the check. Read the log line before reporting it.\n\n"
                                        + table(["Group", "Check", "Verdict", "Expected", "Got", "Log line", "Request ids"], [[r["test"], r["case"], r["verdict"], r["expected"], r["got"], r["where"], " ".join(r["request_ids"][:3])] for r in worth]), encoding="utf-8")
    notes = [r for r in checks if r["verdict"] == "NOTE"]
    (results / "notes.md").write_text("# Recorded, not judged\n\n" + table(["Group", "What", "Got", "Log line"], [[r["test"], r["case"], r["got"], r["where"]] for r in notes]), encoding="utf-8")

    def money(task, key):
        v = (task.get("cost") or {}).get(key)
        return "not reported" if v is None else f"${v:.4f}"
    text = ["# Tasks", "", table(["Case", "Status", "Passed", "Steps", "Seconds", "Model", "Total", "Traffic", "Task", "Log line"],
                                [[r["case"], r["status"], (r.get("verification") or {}).get("passed"), r["steps"], r["seconds"], money(r, "model_usd"), money(r, "total_usd"), money(r, "traffic_usd"), r["id"][:13], r["where"]] for r in tasks])]
    (results / "tasks.md").write_text("\n".join(text) + "\n", encoding="utf-8")
    return per


if __name__ == "__main__":
    logs = Path(sys.argv[1]) if len(sys.argv) > 1 else HERE / "logs"
    results = Path(sys.argv[2]) if len(sys.argv) > 2 else HERE / "results"
    if not any(logs.glob("[bc]*.jsonl")):
        raise SystemExit(f"no logs in {logs}")
    main(logs, results)
    print(f"tables in {results}")
