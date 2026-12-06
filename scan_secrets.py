"""Looks for the project id, the key, parts of them, and other private text in the files that may be published.

    python3 scan_secrets.py          run it in the terminal that has MOSS_PROJECT_ID and MOSS_PROJECT_KEY set

It prints file names and line numbers, never the text it found. It is not gitleaks; run that too if you have it.
"""
import os
import re
from pathlib import Path

HERE = Path(__file__).resolve().parent
PART = 10  # a run of this many characters of the id or key is reported too
# Moss's own error text says "Bearer project_id:project_key", so that placeholder is not counted as a token.
PATTERNS = {"a bearer token": re.compile(r"Bearer\s+(?!project_id:project_key\b)[A-Za-z0-9_\-.]{8,}:[A-Za-z0-9_\-.]{8,}"), "a Moss access key": re.compile(r"moss_access_key_(?!x{3,})\w{4,}"),
            "a signed address": re.compile(r"X-Amz-Signature|r2\.cloudflarestorage\.com/"), "a home folder": re.compile(r"/home/[a-z]\w*/|/Users/\w+/"),
            "an email address": re.compile(r"[\w.+-]+@[\w-]+\.[a-z]{2,}"), "a private key": re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY")}


def repo_files():
    """The files listed in REPO-FILES.txt, plus everything in logs/ and results/."""
    listed = [x.strip() for x in (HERE / "REPO-FILES.txt").read_text(encoding="utf-8").splitlines() if x.strip() and not x.startswith("#")]
    made = [str(p.relative_to(HERE)) for d in ("logs", "results") for p in sorted((HERE / d).rglob("*")) if p.is_file() and "files" not in p.parts]
    return [f for f in listed if (HERE / f).is_file()] + made


def scan(paths, secrets):
    hits = []
    parts = {s[i:i + PART].lower() for s in secrets if len(s) >= PART for i in range(len(s) - PART + 1)}
    for path in paths:
        own = Path(path).name in ("scan_secrets.py", "test_suite.py")  # these hold the patterns and planted examples themselves
        for n, line in enumerate(Path(path).read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            low = line.lower()
            if any(s and s.lower() in low for s in secrets):
                hits.append((str(path), n, "the project id or key"))
            elif any(p in low for p in parts):
                hits.append((str(path), n, "part of the project id or key"))
            hits += [(str(path), n, what) for what, p in PATTERNS.items() if p.search(line) and not own]
    return hits


def main():
    secrets = [s for s in (os.environ.get("MOSS_PROJECT_ID"), os.environ.get("MOSS_PROJECT_KEY")) if s]
    files = repo_files()
    hits = scan([HERE / f for f in files], secrets)
    for path, n, what in hits:
        print(f"{Path(path).relative_to(HERE)}:{n}: {what}")
    listed = set(files)
    extra = sorted(str(p.relative_to(HERE)) for p in HERE.rglob("*") if p.is_file() and "__pycache__" not in p.parts and str(p.relative_to(HERE)) not in listed)
    print(f"{len(files)} files scanned, {len(hits)} findings, literal values checked: {len(secrets)} of 2")
    if len(secrets) < 2:
        print("The id and key are not set in this terminal, so only the patterns were checked.")
    print("Not for the repo:", ", ".join(extra) or "nothing")
    return 1 if hits else 0


if __name__ == "__main__":
    raise SystemExit(main())
