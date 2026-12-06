"""Builds, checks or deletes the small made-up shop index that b7 and b8 use. Plain HTTP, no SDK.

    python3 make_index.py create            offline, fake server
    python3 make_index.py create --live     really build it (about 1 KB)
    python3 make_index.py delete --live     remove it at the end
"""
import json
import struct

from inference_tests import m_data, wait_job
from ledger import SpendStop
from moss_http import INDEX, GuardError, arguments, connect


def create(m):
    docs = json.loads(m_data().read_text(encoding="utf-8"))
    r = m.manage("initUpload", indexName=INDEX, modelId="moss-minilm", docCount=len(docs), dimension=0)
    if r.status != 200:
        return f"initUpload returned {r.status}: {r.body.get('error')}"
    text = json.dumps(docs, ensure_ascii=False).encode("utf-8")
    status = m.upload(r.body["uploadUrl"], b"MOSS" + struct.pack("<IIII", 1, len(docs), 0, len(text)) + text)
    if status not in (200, 201, 204):
        return f"the upload returned {status}"
    b = m.manage("startBuild", jobId=r.body["jobId"])
    if b.status != 202:
        return f"startBuild returned {b.status}: {b.body.get('error')}"
    return "built" if wait_job(m, b) else "the build did not complete, look at logs/index.jsonl"


def check(m):
    r = m.manage("getIndex", indexName=INDEX)
    return f"{r.status} status={r.body.get('status')} documents={r.body.get('docCount')}"


def delete(m):
    return f"{m.manage('deleteIndex', indexName=INDEX).status}"


if __name__ == "__main__":
    ap = arguments(__doc__)
    ap.add_argument("what", choices=("create", "check", "delete"))
    a = ap.parse_args()
    moss = connect(a.live, a.out, with_index=a.what != "create")
    moss.group = moss.test = "index"
    try:
        print(f"{INDEX}: {a.what}:", {"create": create, "check": check, "delete": delete}[a.what](moss), "" if moss.live else "(offline)")
    except (SpendStop, GuardError) as e:
        raise SystemExit(f"STOP: {e}")
