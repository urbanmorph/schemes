"""
myScheme required-documents collector — raw bytes only, no field extraction.

FROZEN CODE. Read PLAN.md §7 before editing. The repair agent may not touch this file.

myScheme serves the documents an applicant needs from their own address, one per scheme,
and not in the detail record collect/myscheme.py archives. This is a separate collector so
that file, and what its snapshots mean, stay as they were. Added December 2026 (issue #6).

Reads the scheme ids from archive/myscheme/D/details.ndjson.gz and writes, for run date D:

    archive/myscheme_documents/D/documents.ndjson.gz  one answer per scheme, one per line
    archive/myscheme_documents/D/_manifest.json       what was asked and what arrived

It resumes: a scheme already on disk is not asked for again. A 404 is kept, because "no
such record" is an answer; any other failure is not, and the next run asks again.
"""

import argparse
import gzip
import json
import os
import signal
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import ROOT, fetch, looks_like_error, today, utcnow, write_json  # noqa: E402
from myscheme import (API, KEY_FALLBACK, _readable_slugs, _rewrite_clean,  # noqa: E402
                      headers, resolve_key)

ARCHIVE = os.path.join("archive", "myscheme_documents")
SAVE_EVERY = 100         # requests, about two minutes at the monthly pace
GIVE_UP_AFTER = 10       # failures in a row, each already retried by fetch()


def scheme_ids(date, root=ROOT):
    """[(slug, id)] from the snapshot's own details, and the slugs whose record has no id."""
    ids, without = [], []
    with gzip.open(os.path.join(root, "archive", "myscheme", date, "details.ndjson.gz"), "rb") as fh:
        for line in fh:
            row = json.loads(line)
            data = row["body"].get("data")
            _id = data.get("_id") if isinstance(data, dict) else None
            if _id:
                ids.append((row["slug"], _id))
            else:
                without.append(row["slug"])
    return ids, without


def collect(date, key, pace, root=ROOT, get=fetch):
    out = os.path.join(root, ARCHIVE, date)
    os.makedirs(out, exist_ok=True)
    path = os.path.join(out, "documents.ndjson.gz")
    ids, without = scheme_ids(date, root)
    done = _readable_slugs(path)
    todo = [(s, i) for s, i in ids if s not in done]
    man = {"source": "myscheme_documents", "started": utcnow(), "expected": len(ids),
           "written": len(ids) - len(todo), "resumed_from": len(done),
           "without_id": sorted(without), "errors": [], "error_count": 0, "finished": None}

    def save():
        write_json(os.path.join(out, "_manifest.json"), dict(man, errors=man["errors"][:50]))

    if done and todo:
        _rewrite_clean(path, done)      # a killed run leaves a gzip that cannot be appended to
        print(f"  resuming: {len(done)} already archived, {len(todo)} to go")
    if todo:
        save()
        in_a_row = 0
        with gzip.open(path, "ab") as fh:
            for n, (slug, _id) in enumerate(todo, 1):
                r = get(f"{API}/schemes/v6/public/schemes/{_id}/documents?lang=en",
                        headers=headers(key), pace=pace)
                bad, body = None, None
                if r.ok or r.status == 404:
                    bad = looks_like_error(r.body)
                    try:
                        body = r.json()
                    except ValueError:
                        bad = bad or "not JSON"
                else:
                    bad = f"http {r.status}"
                if bad:
                    man["errors"].append({"slug": slug, "why": bad})
                    man["error_count"] += 1
                    in_a_row += 1
                    if in_a_row >= GIVE_UP_AFTER:
                        print(f"  {in_a_row} failures in a row ({bad}): stopping, the next run continues")
                        break
                    continue
                in_a_row = 0
                fh.write(json.dumps({"slug": slug, "id": _id, "status": r.status, "body": body},
                                    ensure_ascii=False, sort_keys=True).encode() + b"\n")
                man["written"] += 1
                if n % SAVE_EVERY == 0:
                    fh.flush()
                    save()
                    print(f"    documents {n}/{len(todo)}  ok={man['written']}/{len(ids)}")
    elif os.path.exists(os.path.join(out, "_manifest.json")):
        with open(os.path.join(out, "_manifest.json"), encoding="utf-8") as fh:
            old = json.load(fh)
        if old.get("finished") and old.get("written") == len(ids):
            return old                  # nothing to do, so nothing is rewritten
    man["finished"] = utcnow()
    save()
    return man


def main():
    ap = argparse.ArgumentParser(description="Collect myScheme's required documents (raw bytes only).")
    ap.add_argument("--date", default=today(), help="the myScheme snapshot to read ids from")
    ap.add_argument("--pace", type=float, default=0.7, help="seconds between requests")
    args = ap.parse_args()
    # run.sh stops a collector at its time budget with SIGTERM. Exiting through the normal
    # path closes the gzip stream, so nothing fetched since the last flush is lost.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    print(f"myScheme required documents {args.date}")
    key, _ = resolve_key(os.environ.get("MYSCHEME_KEY") or KEY_FALLBACK)
    man = collect(args.date, key, args.pace)
    print(f"  documents {man['written']}/{man['expected']} · errors {man['error_count']}")


if __name__ == "__main__":
    main()
