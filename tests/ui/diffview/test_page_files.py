"""The diff view page's files (``data/webview/diff``) without a web view: everything is
local (no network, no CDN), no inline scripts, no ``eval``; and the ``init`` fixtures under
``fixtures/`` have the wire shape of docs/dev/diffview.md and match their generator
(``docs.py``)."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest

from tests.ui.diffview import docs
from untitled3000.core.paths import package_data_dir

PAGE = package_data_dir() / "webview" / "diff"
FILES = ("index.html", "diff.js", "model.js", "review.js", "minimap.js", "diff.css")


def test_page_files_exist_with_lf_endings() -> None:
    for name in FILES:
        data = (PAGE / name).read_bytes()
        assert data, name
        assert b"\r" not in data, f"{name}: CRLF"
        data.decode("utf-8")


def test_html_loads_only_local_files_and_no_inline_script() -> None:
    html = (PAGE / "index.html").read_text(encoding="utf-8")
    refs = re.findall(r"""(?:src|href)\s*=\s*["']([^"']+)["']""", html)
    assert set(refs) == {"diff.css", "model.js", "review.js", "minimap.js", "diff.js"}
    for m in re.finditer(r"<script\b([^>]*)>(.*?)</script>", html, re.S | re.I):
        assert "src=" in m.group(1), "inline <script> (the CSP refuses it)"
        assert not m.group(2).strip()
    assert not re.search(r"\son[a-z]+\s*=", html), "inline event handler"


@pytest.mark.parametrize("name", ["diff.js", "model.js", "review.js", "minimap.js", "diff.css"])
def test_no_network_and_no_eval(name: str) -> None:
    text = (PAGE / name).read_text(encoding="utf-8")
    code = re.sub(r"/\*.*?\*/", "", text, flags=re.S)  # comments may mention URLs
    assert not re.search(r"https?://|//cdn|@import|url\(", code), name
    assert not re.search(r"\beval\s*\(|new\s+Function\b|setTimeout\(\s*[\"']", code), name
    assert not re.search(r"\b(fetch|XMLHttpRequest|WebSocket|importScripts)\b", code), name


def test_inner_html_only_from_built_strings() -> None:
    """``innerHTML`` takes only strings the page builds with escaping (and the host's
    rendered comment HTML inside them) — never a value straight from a message field."""
    text = (PAGE / "diff.js").read_text(encoding="utf-8")
    sinks = re.findall(r"\.innerHTML\s*=\s*([^;]+);", text)
    assert sorted(s.strip() for s in sinks) == sorted(
        [
            "html",  # renderChunk: lines + blocks (escaped)
            "h",  # renderHead, placeSelbar
            "h",
        ]
    )


def test_review_js_builds_strings_only() -> None:
    """``review.js`` (the review assist's annotations, untrusted text) only returns escaped
    HTML strings: it touches no DOM and has no HTML sink of its own."""
    text = (PAGE / "review.js").read_text(encoding="utf-8")
    code = re.sub(r"/\*.*?\*/|//[^\n]*", "", text, flags=re.S)
    assert not re.search(r"\b(document|innerHTML|outerHTML|insertAdjacentHTML)\b", code)


def test_minimap_js_has_no_html_sink() -> None:
    """``minimap.js`` draws on a canvas and moves a box: no HTML is built there."""
    text = (PAGE / "minimap.js").read_text(encoding="utf-8")
    code = re.sub(r"/\*.*?\*/|//[^\n]*", "", text, flags=re.S)
    assert not re.search(r"\b(innerHTML|outerHTML|insertAdjacentHTML|document\.write)\b", code)


def _js_function(text: str, name: str) -> str:
    start = text.index(f"  function {name}(")
    end = text.find("\n  function ", start + 1)
    return text[start : end if end > 0 else len(text)]


@pytest.mark.parametrize("name", ["rowAction", "stageAction", "selectionComment"])
def test_line_operations_show_folded_hunks_first(name: str) -> None:
    """A selection over a folded hunk (review assist) never acts on lines the user cannot
    see: the operation opens the folds and stops (``revealFoldedSelection``) before it sends
    anything. The page itself is driven in ``test_diff_page.py`` (GUI)."""
    body = _js_function((PAGE / "diff.js").read_text(encoding="utf-8"), name)
    guard = body.find("if (revealFoldedSelection()) return;")
    sends = [i for i in (body.find("request("), body.find("openNewComment(")) if i >= 0]
    assert guard >= 0 and sends and guard < min(sends)


def test_folds_never_hide_the_cursor_or_a_find_match() -> None:
    text = (PAGE / "diff.js").read_text(encoding="utf-8")
    find = _js_function(text, "findGoto")
    assert find.index("S.hidden[m[0]] !== undefined") < find.index("lineTop(m[0])")
    assert "openFoldsAtCaret();" in _js_function(text, "onAnnotations")
    assert "openFoldsAtCaret();" in _js_function(text, "onInit")
    assert "caretOffFolds();" in text[text.index('case "hunk-toggle"') :][:300]


# -- the fixtures --------------------------------------------------------------------------
ROW_KINDS = {" ", "+", "-", "gap"}
CAPS = {
    "stage",
    "unstage",
    "discard",
    "lines",
    "comment",
    "commentOutsideHunks",
    "rangeAcrossHunks",
    "suggest",
    "review",
    "resolve",
    "viewed",
    "applySuggestion",
    "openInEditor",
}


def _ranges(value: Any, width: int) -> None:
    assert isinstance(value, list)
    for r in value:
        assert isinstance(r, list) and len(r) == width and all(isinstance(x, int) for x in r)
        assert r[0] >= 0 and r[1] > 0


def check_doc(doc: dict[str, Any], nstyles: int) -> None:
    rows = doc["rows"]
    assert set(doc) == {"rows", "hunks", "split", "complete"}
    last_old = last_new = 0
    for row in rows:
        assert isinstance(row, list) and len(row) == 8
        kind, old, new, hunk, flags, text, runs, words = row
        assert kind in ROW_KINDS
        assert isinstance(flags, int) and 0 <= flags <= 3
        assert isinstance(text, str) and "\n" not in text
        if kind == "gap":
            assert old is None and new is None and hunk is None and text == ""
            assert isinstance(runs, list) and len(runs) == 2 and words == []
            continue
        assert (old is None) == (kind == "+") and (new is None) == (kind == "-")
        assert hunk is None or 0 <= hunk < len(doc["hunks"])
        if old is not None:
            assert old > last_old
            last_old = old
        if new is not None:
            assert new > last_new
            last_new = new
        units = len(text.encode("utf-16-le", "surrogatepass")) // 2  # offsets are UTF-16
        _ranges(runs, 3)
        assert all(r[0] + r[1] <= units and 0 <= r[2] < nstyles for r in runs)
        _ranges(words, 2)
        assert all(r[0] + r[1] <= units for r in words)
    for h in doc["hunks"]:
        assert set(h) == {"first", "last", "header", "stage"}
        assert 0 <= h["first"] <= h["last"] < len(rows)
        assert h["header"].startswith("@@ ")
    seen_left: list[int] = []
    seen_right: list[int] = []
    for left, right in doc["split"]:
        assert left >= 0 or right >= 0
        if left >= 0:
            seen_left.append(left)
        if right >= 0:
            seen_right.append(right)
    assert seen_left == sorted(i for i, r in enumerate(rows) if r[0] != "+")
    assert seen_right == sorted(i for i, r in enumerate(rows) if r[0] != "-")
    # gap rows → not complete; without gaps a hunks-only document whose end is unknown (both
    # texts missing) is not complete either
    if any(r[0] == "gap" for r in rows):
        assert doc["complete"] is False
    assert isinstance(doc["complete"], bool)


def check_thread(t: dict[str, Any], nrows: int, *, orphan: bool) -> None:
    assert isinstance(t["id"], str)
    if orphan:
        assert t["row"] is None and isinstance(t["excerpt"], str)
    else:
        assert 0 <= t["row"] < nrows
        assert t["startRow"] is None or 0 <= t["startRow"] <= t["row"]
    assert t["side"] in ("old", "new")
    for key in ("outdated", "resolved", "collapsed", "canReply", "canResolve"):
        assert isinstance(t[key], bool), key
    for c in t["comments"]:
        assert {"id", "author", "time", "edited", "html", "pending", "canEdit", "canDelete"} <= set(
            c
        )
        for s in c["suggestions"]:
            assert set(s) == {"index", "old", "new", "canApply"}


def check_init(msg: dict[str, Any]) -> None:
    assert msg["op"] == "init"
    assert set(msg["source"]) == {"kind", "label", "detail"}
    assert {"path", "oldPath", "status", "binary", "tabSize", "language"} <= set(msg["file"])
    assert msg["layout"] in ("unified", "split")
    assert set(msg["caps"]) == CAPS
    styles = msg["styles"]
    assert all(set(s) <= {"fg", "bg", "bold", "italic", "underline"} for s in styles)
    check_doc(msg["doc"], len(styles))
    for t in msg["threads"]:
        check_thread(t, len(msg["doc"]["rows"]), orphan=False)
    for t in msg["orphans"]:
        check_thread(t, len(msg["doc"]["rows"]), orphan=True)
    review = msg["review"]
    assert review is None or (
        set(review) == {"pending", "count", "verdicts", "provider"}
        and set(review["verdicts"]) <= {"comment", "approve", "request_changes"}
    )
    viewed = msg["viewed"]
    assert viewed is None or (viewed["value"] in ("viewed", "unviewed", "changed"))


@pytest.mark.parametrize("name", sorted(docs.FIXTURE_BUILDERS))
def test_fixture_matches_its_generator_and_the_wire_shape(name: str) -> None:
    msg = docs.load(name)
    assert docs.dump(msg) == docs.dump(docs.FIXTURE_BUILDERS[name]()), (
        f"fixtures/{name} is stale: python -m tests.ui.diffview.docs"
    )
    check_init(msg)


def test_generated_big_documents_have_the_wire_shape() -> None:
    for layout in ("unified", "split"):
        msg = docs.big_init(5000, layout=layout)
        check_init(msg)
        assert len(msg["doc"]["rows"]) >= 5000


def test_fixtures_cover_what_the_page_shows() -> None:
    small = docs.load("small.json")["doc"]["rows"]
    assert any(r[4] & 1 for r in small) and any(r[4] & 2 for r in small)  # no EOL, EOL change
    assert any(r[7] for r in small) and any(r[6] for r in small)  # word spans, style runs
    pr = docs.load("pr.json")
    threads = pr["threads"]
    assert any(t["resolved"] and t["collapsed"] for t in threads)
    assert any(t["outdated"] for t in threads)
    assert any(c["pending"] for t in threads for c in t["comments"])
    assert any(c["suggestions"] for t in threads for c in t["comments"])
    assert any(t["side"] == "old" for t in threads)
    assert pr["orphans"] and pr["review"]["pending"]
    assert any(r[0] == "gap" for r in docs.load("hunks_only.json")["doc"]["rows"])


def test_fixtures_folder_is_data() -> None:
    assert Path(docs.FIXTURES).is_dir()
    assert sorted(p.name for p in docs.FIXTURES.iterdir()) == sorted(docs.FIXTURE_BUILDERS)
