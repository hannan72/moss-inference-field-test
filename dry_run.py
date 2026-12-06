"""Everything offline in one go: the tests, every script against the fake server, the tables, the secret scan.

    python3 dry_run.py
"""
import json
import os
import re
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path

import scan_secrets

HERE = Path(__file__).resolve().parent
ENV = {k: v for k, v in os.environ.items() if not k.startswith("MOSS_")} | {"MOSS_OFFLINE": "1", "PYTHONDONTWRITEBYTECODE": "1"}
sys.path.insert(0, str(HERE / "tests"))


def run(*args):
    return subprocess.run([sys.executable, *args], cwd=HERE, env=ENV, capture_output=True, text=True)


def main():
    import fake_moss
    out, bad = Path(tempfile.mkdtemp(prefix="moss-dry-run-")), 0
    t = run("-m", "unittest", "discover", "tests")
    n = re.search(r"Ran (\d+) tests", t.stderr)
    print(f"unit tests: {n.group(1) if n else '?'} ran, {'all passed' if t.returncode == 0 else 'FAILED'}")
    bad += t.returncode != 0
    for script in (["make_index.py", "create"], ["make_index.py", "check"], ["make_index.py", "delete"], ["inference_tests.py"], ["tasks_tests.py", "--extra", "--own-page", "https://example.com/cafe.html"]):
        r = run(*script, "--out", str(out))
        print(f"{' '.join(script[:2]):26} exit {r.returncode}  {r.stdout.strip().splitlines()[-1][:120] if r.stdout.strip() else r.stderr.strip()[-120:]}")
        bad += r.returncode != 0
    rows = [json.loads(x) for f in out.glob("[bc]*.jsonl") for x in f.read_text(encoding="utf-8").splitlines()]
    verdicts = Counter(r["verdict"] for r in rows if r["kind"] == "check")
    print("checks:", dict(verdicts), "| requests logged:", sum(r["kind"] == "call" for r in rows), "| tasks made:", sum(r["kind"] == "task" for r in rows), "with a result row")
    bad += verdicts["DIFFERS"] + verdicts["ERROR"]
    s = run("summarise.py", str(out), str(out / "results"))
    print("tables:", "written" if s.returncode == 0 else s.stderr[-200:])
    bad += s.returncode != 0
    made = [p for p in out.rglob("*") if p.is_file() and "files" not in p.relative_to(out).parts]
    hits = scan_secrets.scan(made, [fake_moss.PROJECT, fake_moss.KEY])
    print(f"secret scan of the dry-run output: {len(made)} files, {len(hits)} findings")
    repo = scan_secrets.scan([HERE / f for f in scan_secrets.repo_files()], [])
    print(f"secret scan of the files for the repo: {len(scan_secrets.repo_files())} files, {len(repo)} findings")
    for path, line, what in hits + repo:
        print(f"  {Path(path).name}:{line}: {what}")
    bad += len(hits) + len(repo)
    print("DRY RUN OK" if not bad else "DRY RUN FAILED", "| output in", out)
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
