"""
Derive the browsable current-state tree from an archived snapshot.

AGENT-EDITABLE. This is the half of the pipeline the repair agent may change
(PLAN.md §7), because everything it does is replayable: point it at any archived date
and it rebuilds that month from bytes that are already on disk. If the upstream shape
changes and this file has to be rewritten, the entire history can be re-derived under
the new rules, and old-parse vs new-parse diffed to see exactly what moved.

Nothing here may fetch. If this file needs the network, the split has been broken.

Writes:
    data/myscheme/census.json           totals and facets
    data/myscheme/schemes/<slug>.json   one record per scheme, overwritten each month

One file per scheme, overwritten rather than date-keyed, is what makes /changes free:
git already stores the history, so `git log -p data/myscheme/schemes/pm-kisan.json` is
the change feed for that scheme and `git show <sha>:<path>` is any past snapshot. Keys
are sorted and the JSON is indented so those diffs are line-wise and readable.
"""

import argparse
import gzip
import html
import json
import os
import re
import shutil
import sys

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(_REPO, "collect"), _REPO]
from common import ROOT, read_json, write_json, today  # noqa: E402
from progress import finished  # noqa: E402

SAFE = set("abcdefghijklmnopqrstuvwxyz0123456789-_")


def safe_name(slug):
    """Slugs come from an external system; keep them from escaping the directory."""
    s = "".join(c if c in SAFE else "-" for c in slug.lower())[:120]
    return s or "unnamed"


def record_of(body):
    """Pull the scheme record out of an API envelope, tolerating shape drift."""
    if isinstance(body, dict):
        data = body.get("data")
        if isinstance(data, dict):
            # Some responses nest the record under an `en` language key.
            if len(data) == 1 and isinstance(next(iter(data.values())), dict):
                only = next(iter(data.values()))
                if "schemeName" in only or "schemeShortTitle" in only:
                    return only
            return data
    return body


def _inline(nodes):
    out = ""
    for x in nodes or []:
        t = x.get("text") or _inline(x.get("children"))
        out += f"[{t}]({x['link']})" if x.get("link") and t.strip() else t
    return out


def _blocks(nodes, bullet="- "):
    """myScheme's rich-text tree as markdown lines, nested lists flattened to one level.

    Text and links run together into a line; any other node starts a new one. Alignment
    wrappers nest to any depth around paragraphs, lists and single items, so they are
    walked through rather than read as text.
    """
    lines, run = [], []

    def flush():
        text = _inline(run).strip()
        if text:
            lines.append(text)
        run.clear()

    for x in nodes or []:
        if "children" not in x or x.get("type") == "link":
            run.append(x)
            continue
        flush()
        kind, kids = x.get("type"), x["children"]
        if kind == "table_row":
            cells = [" ".join(_blocks([c])) for c in kids or []]
            if any(cells):
                lines.append(" | ".join(cells))
        elif kind == "list_item":
            item = _blocks(kids)
            if item and not item[0].startswith(("- ", "1. ")):
                item[0] = bullet + item[0]
            lines += item
        else:
            lines += _blocks(kids, {"ol_list": "1. ", "ul_list": "- "}.get(kind, bullet))
    flush()
    return lines


def _has_table(nodes):
    return any(x.get("type") == "table" or _has_table(x.get("children")) for x in nodes or [])


def documents_md(en):
    """The documents an applicant needs, as markdown; "" where myScheme lists none.

    myScheme holds the list twice, as markdown and as a rich-text tree, and leaves the
    markdown blank on some records whose tree is filled (6 of 120 sampled, December 2026).
    Reading the markdown alone would have published those as listing nothing. The markdown
    also runs the cells of a table together (himcare), so a table is read from the tree.
    """
    en = en or {}
    tree = en.get("documents_required")
    if _has_table(tree):
        return "\n".join(_blocks(tree))
    t = en.get("documentsRequired_md") or ""
    for _ in range(64):         # escaped a varying number of times: see md() in site/build.py
        u = html.unescape(t)
        if u == t:
            break
        t = u
    t = re.sub(r"<br\s*/?>", "\n", t, flags=re.I).replace("\u00a0", " ")
    t = re.sub(r"\n\s*\n+", "\n\n", t).strip()
    return t or "\n".join(_blocks(tree))


def documents(date, root=ROOT):
    """(snapshot, {slug: markdown}) from the newest finished documents archive up to DATE.

    Collected after the scheme records and on their own clock, so a month can be published
    while its documents are still arriving. Until they finish, the last finished set stands:
    a partial one would read as schemes that list nothing.
    """
    base = os.path.join(root, "archive", "myscheme_documents")
    have = sorted(os.listdir(base), reverse=True) if os.path.isdir(base) else []
    for d in have:
        if d <= date and finished("myscheme_documents", d, root):
            out = {}
            with gzip.open(os.path.join(base, d, "documents.ndjson.gz"), "rb") as fh:
                for line in fh:
                    row = json.loads(line)
                    data = row["body"].get("data")
                    out[row["slug"]] = documents_md(data.get("en") if isinstance(data, dict) else None)
            return d, out
    return None, {}


def explode(date):
    src = os.path.join(ROOT, "archive", "myscheme", date)
    if not os.path.isdir(src):
        raise SystemExit(f"no archive at archive/myscheme/{date}")

    status = read_json("status.json", {})
    if status.get("snapshot") == date and status.get("verdict") != "COMPLETE":
        raise SystemExit(
            f"snapshot {date} is {status.get('verdict')} — refusing to build from it.\n"
            "An incomplete snapshot does not just lose records, it manufactures false\n"
            "change events downstream. See PLAN.md §8."
        )

    # --- census
    census_path = os.path.join(src, "census.json.gz")
    if os.path.exists(census_path):
        with gzip.open(census_path, "rb") as fh:
            doc = json.loads(fh.read())
        d = doc["data"]
        write_json("data/myscheme/census.json", {
            "snapshot": date,
            "total": d["summary"]["total"],
            "facets": {f["identifier"]: {e["label"]: e["count"] for e in f["entries"]}
                       for f in d.get("facets", [])},
        })

    # --- list-only fields. beneficiaryState is returned by the search endpoint and NOT
    # by the per-scheme detail endpoint, so building records from details alone dropped
    # the state dimension entirely — a register of Indian schemes with no idea which
    # state each belongs to. Merge it back in from the same snapshot's list pages.
    listed, list_skipped = {}, 0
    lp = os.path.join(src, "list.ndjson.gz")
    if os.path.exists(lp):
        with gzip.open(lp, "rb") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    items = json.loads(line)["data"]["hits"]["items"]
                except (ValueError, KeyError, TypeError):
                    # A whole page of list items: those records lose beneficiaryState,
                    # which Uttar Pradesh and every state classifier filter on.
                    list_skipped += 1
                    continue
                for it in items:
                    f = it.get("fields", it)
                    if f.get("slug"):
                        listed[f["slug"]] = f

    # --- schemes. Rebuild the directory so a scheme that vanished upstream disappears
    # from the tree, and shows up as a deletion in the diff rather than lingering.
    out_dir = os.path.join(ROOT, "data", "myscheme", "schemes")
    if os.path.isdir(out_dir):
        shutil.rmtree(out_dir)
    os.makedirs(out_dir, exist_ok=True)

    docs_date, docs = documents(date)
    print(f"  required documents: {len(docs)} schemes, from {docs_date or 'no finished archive'}")

    n, skipped, written = 0, 0, {}
    details = os.path.join(src, "details.ndjson.gz")
    with gzip.open(details, "rb") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
                rec = record_of(row.get("body"))
            except Exception:
                skipped += 1
                continue
            if not isinstance(rec, dict) or not row.get("slug"):
                skipped += 1
                continue
            rec["_slug"] = row.get("slug")
            rec["_snapshot"] = date
            lf = listed.get(row.get("slug"))
            if lf:
                rec["_list"] = {k: lf[k] for k in
                                ("beneficiaryState", "schemeCategory", "tags",
                                 "schemeFor", "level", "nodalMinistryName")
                                if k in lf}
            # Absent when nobody has asked yet, and an empty md when myScheme lists none.
            if row["slug"] in docs:
                rec["_documents"] = {"snapshot": docs_date, "md": docs[row["slug"]]}
            # Two slugs can make one file name ("a.b" and "a-b"), and the second would
            # overwrite the first while both were counted.
            fname = safe_name(row["slug"])
            if fname in written:
                raise SystemExit(f"slugs {written[fname]!r} and {row['slug']!r} both write {fname}.json")
            written[fname] = row["slug"]
            write_json(f"data/myscheme/schemes/{fname}.json", rec)
            n += 1

    return n, skipped, list_skipped


def main():
    ap = argparse.ArgumentParser(description="Rebuild data/ from an archived snapshot.")
    ap.add_argument("--date", default=today())
    args = ap.parse_args()
    n, skipped, list_skipped = explode(args.date)
    print(f"built data/myscheme from snapshot {args.date}: {n} schemes"
          + (f", {skipped} unparseable" if skipped else ""))
    if list_skipped:
        sys.exit(f"{list_skipped} list page(s) do not parse: their schemes have no state tag")
    if skipped:
        # A detail that does not parse is a scheme missing from data/, as surely as a list
        # page that does not parse is a state tag missing; both fail the step.
        sys.exit(f"{skipped} detail record(s) do not parse: those schemes are missing from data/")


if __name__ == "__main__":
    main()
