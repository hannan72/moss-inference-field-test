"""One spend ledger for every script and every run.

Before a billable call: reserve the most it could cost. After it: settle to what it did cost.
A reservation that is never settled counts in full, so a crash can only make the total too high.
A call that could pass a stop is not made.

    python3 ledger.py                                     show the totals
    python3 ledger.py add portal 0.20 "A3, five calls"    add spend made by hand
    python3 ledger.py correct <id> 0.02 "portal says so"  replace an entry with the real figure
"""
import argparse
import contextlib
import fcntl
import json
import math
import time
import uuid
from pathlib import Path

STOPS = {"inference": 1.00, "tasks": 5.00, "portal": 1.00}
TOTAL_STOP = 7.00
UNKNOWN_TRAFFIC = 0.10  # Moss can report a task's traffic cost hours later; until then it counts as this
LIVE_LEDGER = Path(__file__).resolve().parent / "logs" / "ledger.jsonl"


class SpendStop(Exception):
    """A call was not made because it could pass a spend stop. Ends the whole run."""


class Ledger:
    def __init__(self, path):
        self.path = Path(path)

    @contextlib.contextmanager
    def _locked(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path, "a+", encoding="utf-8") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            f.seek(0)
            yield f, self._parse(f.read())

    def _parse(self, text):
        entries = {}
        for n, line in enumerate(text.splitlines(), 1):
            try:
                row = json.loads(line)
                if row["op"] == "reserve":
                    entries[row["id"]] = {"group": row["group"], "usd": float(row["usd"]), "open": True,
                                          "what": row["what"], "ref": None, "unknown": False}
                else:
                    entries[row["id"]].update(usd=float(row["usd"]), open=False, ref=row.get("ref"), unknown=row.get("unknown", False))
            except (ValueError, KeyError, TypeError) as e:
                raise SpendStop(f"{self.path.name} line {n} is not readable ({e!r}), so the total is unknown")
        return entries

    @staticmethod
    def _sum(entries, group=None):
        return sum(e["usd"] for e in entries.values() if group in (None, e["group"]))

    @staticmethod
    def _write(f, **row):
        f.write(json.dumps({"t": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), **row}) + "\n")

    @staticmethod
    def _amount(usd):
        usd = float(usd)
        if not math.isfinite(usd) or usd < 0:
            raise ValueError(f"not an amount: {usd}")
        return usd

    def reserve(self, group, usd, what):
        usd = self._amount(usd)
        if group not in STOPS:
            raise ValueError(f"unknown group {group}")
        with self._locked() as (f, entries):
            mine, total = self._sum(entries, group), self._sum(entries)
            if mine + usd > STOPS[group] + 1e-9:
                raise SpendStop(f"{group}: ${mine:.2f} counted + ${usd:.2f} for this call is over the ${STOPS[group]:.2f} stop")
            if total + usd > TOTAL_STOP + 1e-9:
                raise SpendStop(f"all together: ${total:.2f} counted + ${usd:.2f} for this call is over the ${TOTAL_STOP:.2f} stop")
            key = uuid.uuid4().hex[:8]
            self._write(f, op="reserve", id=key, group=group, usd=round(usd, 6), what=what)
        return key

    def settle(self, key, usd, note="", ref=None, unknown=False):
        usd = self._amount(usd)
        with self._locked() as (f, entries):
            if key not in entries:
                raise ValueError(f"no entry {key}")
            self._write(f, op="settle", id=key, usd=round(usd, 6), note=note, ref=ref, unknown=unknown)

    def entries(self):
        with self._locked() as (_, entries):
            return entries

    def totals(self):
        entries = self.entries()
        return {**{g: round(self._sum(entries, g), 4) for g in STOPS}, "total": round(self._sum(entries), 4)}


def show(ledger):
    t = ledger.totals()
    for group, stop in STOPS.items():
        print(f"{group:10} ${t[group]:.4f} of ${stop:.2f}")
    print(f"{'total':10} ${t['total']:.4f} of ${TOTAL_STOP:.2f}")
    for key, e in ledger.entries().items():
        if e["open"] or e["unknown"]:
            print(f"  {key} ${e['usd']:.4f} {'not settled, counted in full' if e['open'] else 'traffic cost not known yet'}: {e['what']} {e['ref'] or ''}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd")
    add = sub.add_parser("add")
    add.add_argument("group", choices=STOPS)
    add.add_argument("usd", type=float)
    add.add_argument("what")
    fix = sub.add_parser("correct")
    fix.add_argument("id")
    fix.add_argument("usd", type=float)
    fix.add_argument("note")
    a = ap.parse_args()
    book = Ledger(LIVE_LEDGER)
    try:
        if a.cmd == "add":
            book.settle(book.reserve(a.group, a.usd, a.what), a.usd, "added by hand")
        elif a.cmd == "correct":
            ref = book.entries().get(a.id, {}).get("ref")
            book.settle(a.id, a.usd, a.note, ref=ref)
        show(book)
    except (SpendStop, ValueError) as e:
        raise SystemExit(f"STOP: {e}")
