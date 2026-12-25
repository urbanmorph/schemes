"""Required documents: collect/myscheme_documents.py and the half of parse/explode.py that reads it.

Plain asserts and a temporary directory, like the other tests here. Nothing fetches: the
collector is handed a stub in place of the network.
"""
import gzip
import io
import json
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "collect"), os.path.join(ROOT, "parse"), ROOT]
import explode  # noqa: E402
import myscheme_documents as md  # noqa: E402
import progress  # noqa: E402
from common import Fetched  # noqa: E402

DATE = "2026-12-04"


def put_details(root, rows):
    d = os.path.join(root, "archive", "myscheme", DATE)
    os.makedirs(d, exist_ok=True)
    with gzip.open(os.path.join(d, "details.ndjson.gz"), "wb") as fh:
        for slug, _id in rows:
            data = {"_id": _id, "slug": slug, "en": {}} if _id else None
            fh.write(json.dumps({"slug": slug, "body": {"data": data}}).encode() + b"\n")


class Net:
    """Answers by scheme id; remembers what was asked."""

    def __init__(self, answers=None):
        self.answers, self.asked = answers or {}, []

    def __call__(self, url, headers=None, pace=0.0, **kw):
        _id = url.split("/schemes/")[-1].split("/")[0]
        self.asked.append(_id)
        a = self.answers.get(_id, 200)
        if a == "die":
            raise KeyboardInterrupt
        if isinstance(a, bytes):
            return Fetched(url, 200, a, 0.0, 1)
        body = json.dumps({"data": {"en": {"documentsRequired_md": f"1. {_id}"}}}).encode()
        return Fetched(url, a, body if a == 200 else b'{"message":"no"}', 0.0, 1)


def archived(root):
    with gzip.open(os.path.join(root, md.ARCHIVE, DATE, "documents.ndjson.gz"), "rb") as fh:
        return [json.loads(x) for x in fh]


def run(root, net):
    return md.collect(DATE, "k" * 12, 0, root=root, get=net)


def test_one_answer_is_kept_for_every_scheme_with_an_id():
    with tempfile.TemporaryDirectory() as t:
        put_details(t, [("a", "ida"), ("broken", None), ("b", "idb")])
        man = run(t, Net())
        assert [r["slug"] for r in archived(t)] == ["a", "b"]
        assert man["expected"] == man["written"] == 2 and man["without_id"] == ["broken"]
        assert progress.finished("myscheme_documents", DATE, t)


def test_a_second_run_asks_for_nothing_and_changes_nothing():
    with tempfile.TemporaryDirectory() as t:
        put_details(t, [("a", "ida")])
        run(t, Net())
        path = os.path.join(t, md.ARCHIVE, DATE, "documents.ndjson.gz")
        before = open(path, "rb").read()
        net = Net()
        run(t, net)
        assert net.asked == [] and open(path, "rb").read() == before


def test_a_killed_run_keeps_what_it_had_and_continues():
    with tempfile.TemporaryDirectory() as t:
        put_details(t, [("a", "ida"), ("b", "idb"), ("c", "idc")])
        try:
            run(t, Net({"idb": "die"}))
            raise AssertionError("the stub should have stopped the run")
        except KeyboardInterrupt:
            pass
        assert not progress.finished("myscheme_documents", DATE, t)
        net = Net()
        run(t, net)
        assert net.asked == ["idb", "idc"]
        assert [r["slug"] for r in archived(t)] == ["a", "b", "c"]
        assert progress.finished("myscheme_documents", DATE, t)


def test_a_failed_fetch_is_not_archived_and_is_asked_again():
    with tempfile.TemporaryDirectory() as t:
        put_details(t, [("a", "ida"), ("b", "idb")])
        man = run(t, Net({"ida": 500}))
        assert man["error_count"] == 1 and [r["slug"] for r in archived(t)] == ["b"]
        assert not progress.finished("myscheme_documents", DATE, t)
        net = Net()
        run(t, net)
        assert net.asked == ["ida"] and progress.finished("myscheme_documents", DATE, t)


def test_a_404_is_an_answer_and_does_not_hold_the_month_open():
    with tempfile.TemporaryDirectory() as t:
        put_details(t, [("a", "ida")])
        run(t, Net({"ida": 404}))
        assert archived(t)[0]["status"] == 404
        assert progress.finished("myscheme_documents", DATE, t)


def test_a_source_that_is_down_is_left_alone():
    with tempfile.TemporaryDirectory() as t:
        ids = [(f"s{i}", f"id{i}") for i in range(40)]
        put_details(t, ids)
        net = Net({i: 500 for _, i in ids})
        run(t, net)
        assert len(net.asked) == md.GIVE_UP_AFTER
        assert not progress.finished("myscheme_documents", DATE, t)


def test_one_scheme_that_always_fails_does_not_withhold_the_rest():
    with tempfile.TemporaryDirectory() as t:
        put_details(t, [(f"s{i}", f"id{i}") for i in range(200)])
        man = run(t, Net({"id7": 400}))
        assert man["complete"] and [e["slug"] for e in man["errors"]] == ["s7"]
        when, docs = explode.documents(DATE, t)
        assert when == DATE and len(docs) == 199 and "s7" not in docs


def test_too_many_failures_is_not_complete():
    with tempfile.TemporaryDirectory() as t:
        put_details(t, [(f"s{i}", f"id{i}") for i in range(200)])
        assert not run(t, Net({f"id{i}": 400 for i in (7, 50, 90)}))["complete"]


def test_a_200_with_no_record_in_it_is_a_failure():
    for body in (b'{"data": null, "message": "Internal error"}', b"null", b"[]", b'{"data": {"en": null}}'):
        with tempfile.TemporaryDirectory() as t:
            put_details(t, [("a", "ida")])
            man = run(t, Net({"ida": body}))
            assert man["error_count"] == 1 and archived(t) == [] and not man["complete"], body


def test_a_whole_file_with_no_gzip_ending_is_repaired_before_it_counts():
    with tempfile.TemporaryDirectory() as t:
        put_details(t, [("a", "ida"), ("b", "idb")])
        d = os.path.join(t, md.ARCHIVE, DATE)
        os.makedirs(d)
        raw = io.BytesIO()
        gz = gzip.GzipFile(fileobj=raw, mode="wb")
        for s in "ab":
            gz.write(json.dumps({"slug": s, "status": 200, "body": {"data": {"en": {}}}}).encode() + b"\n")
        gz.flush()
        with open(os.path.join(d, "documents.ndjson.gz"), "wb") as fh:
            fh.write(raw.getvalue())
        net = Net()
        assert run(t, net)["complete"] and net.asked == []
        assert explode.documents(DATE, t) == (DATE, {"a": "", "b": ""})


def test_a_kill_during_the_repair_loses_nothing():
    with tempfile.TemporaryDirectory() as t:
        put_details(t, [("a", "ida"), ("b", "idb")])
        run(t, Net({"idb": 500}))
        path = os.path.join(t, md.ARCHIVE, DATE, "documents.ndjson.gz")
        before, real = open(path, "rb").read(), os.replace

        def killed(*_):
            raise KeyboardInterrupt
        os.replace = killed
        try:
            run(t, Net())
            raise AssertionError("the repair should go through os.replace")
        except KeyboardInterrupt:
            pass
        finally:
            os.replace = real
        assert open(path, "rb").read() == before


# ---------------------------------------------------------------- parse/explode.py

def li(text):
    return {"type": "list_item", "children": [{"text": text}]}


def test_the_markdown_is_used_where_there_is_some():
    en = {"documentsRequired_md": "\n1. Aadhaar Card.\n1. Land papers.\n\n<br>\n\n", "documents_required": []}
    assert explode.documents_md(en) == "1. Aadhaar Card.\n1. Land papers."


def test_the_structured_list_is_read_where_the_markdown_is_blank():
    en = {"documentsRequired_md": "", "documents_required": [
        {"type": "paragraph", "children": [{"text": "For "}, {"text": "students", "bold": True}, {"text": ":"}]},
        {"type": "ol_list", "children": [li("Photograph."), li("Aadhaar Card."),
                                         {"type": "paragraph", "children": [{"text": ""}]}]},
        {"type": "ul_list", "children": [
            {"type": "list_item", "children": [
                {"text": "See "},
                {"type": "link", "link": "https://x.gov.in/f", "children": [{"text": "the form"}]}]},
            {"type": "list_item", "children": [{"text": "Any one:"}, {"type": "ul_list", "children": [li("PAN")]}]}]},
    ]}
    assert explode.documents_md(en) == (
        "For students:\n1. Photograph.\n1. Aadhaar Card.\n"
        "- See [the form](https://x.gov.in/f)\n- Any one:\n- PAN")


def para(text):
    return {"type": "paragraph", "children": [{"text": text}]}


def test_alignment_wrappers_keep_items_apart_and_in_order():
    wrap = lambda *kids: {"type": "align_justify", "children": list(kids)}  # noqa: E731
    en = {"documents_required": [
        wrap(para("Aadhaar Card."), para("Ration Card.")),
        wrap(wrap({"type": "ol_list", "children": [li("PAN."), wrap(li("Photo."))]}), para("Then:")),
        wrap(li("Bank passbook."))]}
    assert explode.documents_md(en).split("\n") == [
        "Aadhaar Card.", "Ration Card.", "1. PAN.", "1. Photo.", "Then:", "- Bank passbook."]


def test_a_table_is_read_from_the_tree_even_when_there_is_markdown():
    # himcare: the markdown runs every cell of its table into one line.
    cell = lambda t: {"type": "table_cell", "children": [{"text": t}]}  # noqa: E731
    en = {"documentsRequired_md": "**Category****Documents**BPLCopy of BPL certificate",
          "documents_required": [{"type": "align_left", "children": [{"type": "table", "children": [
              {"type": "table_row", "children": [cell("BPL"), cell("Copy of BPL certificate")]}]}]}]}
    assert explode.documents_md(en) == "BPL | Copy of BPL certificate"


def test_table_cells_stay_apart():
    cell = lambda t: {"type": "table_cell", "children": [{"text": t}]}  # noqa: E731
    en = {"documents_required": [{"type": "table", "children": [
        {"type": "table_row", "children": [cell("Student"), cell("Marksheet")]}]}]}
    assert explode.documents_md(en) == "Student | Marksheet"


def test_nothing_listed_is_empty():
    assert explode.documents_md({}) == "" and explode.documents_md(None) == ""
    assert explode.documents_md({"documentsRequired_md": "<br>\n&nbsp;"}) == ""


def test_an_unfinished_month_reads_the_last_finished_one():
    with tempfile.TemporaryDirectory() as t:
        put_details(t, [("a", "ida"), ("b", "idb")])
        run(t, Net())
        later = os.path.join(t, md.ARCHIVE, "2027-01-03")
        os.makedirs(later)
        with open(os.path.join(later, "_manifest.json"), "w") as fh:
            json.dump({"finished": None, "complete": False, "expected": 2, "written": 1}, fh)
        when, docs = explode.documents("2027-01-03", t)
        assert when == DATE and docs == {"a": "1. ida", "b": "1. idb"}
        assert explode.documents("2026-11-03", t) == (None, {}), "never a later month's"


def test_a_404_answer_is_a_scheme_with_no_list():
    with tempfile.TemporaryDirectory() as t:
        put_details(t, [("a", "ida")])
        run(t, Net({"ida": 404}))
        assert explode.documents(DATE, t) == (DATE, {"a": ""})


if __name__ == "__main__":
    bad = 0
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            try:
                fn()
                print("  ok  ", name)
            except Exception as e:  # noqa: BLE001
                bad += 1
                print("  FAIL", name, type(e).__name__, e)
    sys.exit(1 if bad else 0)
