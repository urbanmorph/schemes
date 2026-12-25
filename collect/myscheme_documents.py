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
such record" is an answer; any other failure is not, and is named in the manifest. The
archive is complete when every scheme was asked for and no more than MAX_FAILED of them
failed, so one record the portal cannot serve does not withhold all the others.
"""

import argparse
import gzip
import json
import os
import signal
import sys
import zlib

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import ROOT, fetch, looks_like_error, today, utcnow, write_json  # noqa: E402
from myscheme import API, KEY_FALLBACK, headers, resolve_key  # noqa: E402

ARCHIVE = os.path.join("archive", "myscheme_documents")
SAVE_EVERY = 100         # requests, about two minutes at the monthly pace
GIVE_UP_AFTER = 10       # failures in a row, each already retried by fetch()
MAX_FAILED = 0.01        # of the schemes asked for


def repair(path):
    """Keep every whole record in an archive a kill may have cut short; return their slugs.

    A gzip with no ending cannot be appended to, nor read to its end. The clean copy
    replaces the original in one step, so a kill here loses nothing. (myscheme.py's
    _rewrite_clean truncates the original first, and that file is frozen.)
    """
    rows, slugs = [], set()
    try:
        with gzip.open(path, "rb") as fh:
            for line in fh:
                slugs.add(json.loads(line)["slug"])
                rows.append(line)
    except FileNotFoundError:
        return slugs
    except (EOFError, OSError, ValueError, zlib.error):
        pass                            # the cut: everything before it is whole
    with gzip.open(path + ".tmp", "wb") as fh:
        fh.writelines(rows)
    os.replace(path + ".tmp", path)
    return slugs


def answer(r):
    """(body, None) for an answer worth keeping, (None, why) for a failure.

    A 200 is not proof of a record: this API answers a request it dislikes with
    `data: null`, and archived that would be published as "lists no documents".
    """
    if not r.ok and r.status != 404:
        return None, f"http {r.status}"
    bad = looks_like_error(r.body)
    if bad:
        return None, bad
    try:
        body = r.json()
    except ValueError:
        return None, "not JSON"
    data = body.get("data") if isinstance(body, dict) else None
    if r.ok and not (isinstance(data, dict) and isinstance(data.get("en"), dict)):
        return None, "200 with no record"
    return body, None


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
    path, manifest = (os.path.join(out, f) for f in ("documents.ndjson.gz", "_manifest.json"))
    if os.path.exists(manifest):
        with open(manifest, encoding="utf-8") as fh:
            old = json.load(fh)
        if old.get("complete"):
            return old                  # nothing to do, so nothing is rewritten
    ids, without = scheme_ids(date, root)
    done = repair(path)
    todo = [(s, i) for s, i in ids if s not in done]
    man = {"source": "myscheme_documents", "started": utcnow(), "finished": None, "complete": False,
           "expected": len(ids), "written": len(ids) - len(todo), "resumed_from": len(done),
           "without_id": sorted(without), "errors": [], "error_count": 0}

    def save():
        write_json(manifest, dict(man, errors=man["errors"][:50]))

    save()
    if done:
        print(f"  resuming: {len(done)} already archived, {len(todo)} to go")
    in_a_row = 0
    with gzip.open(path, "ab") as fh:
        for n, (slug, _id) in enumerate(todo, 1):
            r = get(f"{API}/schemes/v6/public/schemes/{_id}/documents?lang=en",
                    headers=headers(key), pace=pace)
            body, bad = answer(r)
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
    # Set only here, after the gzip stream has closed.
    failed = len(ids) - man["written"]
    man["complete"] = bool(ids) and failed == man["error_count"] and failed <= len(ids) * MAX_FAILED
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
