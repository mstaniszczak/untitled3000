"""The review assist's page part ``data/webview/diff/review.js`` under node (skipped without
node): the ``annotations`` list checked, the hunk header's badges / reviewed state / folded
summary / buttons and the notes block — hostile text stays text (parsed back with Python's
HTML parser: only the page's own tags and attributes, the text exactly as given)."""

from __future__ import annotations

import json
import shutil
import subprocess
from html.parser import HTMLParser
from typing import Any

import pytest

from untitled3000.core.paths import package_data_dir

NODE = shutil.which("node")
REVIEW = package_data_dir() / "webview" / "diff" / "review.js"

pytestmark = pytest.mark.skipif(NODE is None, reason="node not found")

HOSTILE = '<img src=x onerror="alert(1)"> & </div><script>alert(2)</script>\'"'
SHORT = "<img src=x onerror=alert(1)>&\"'"  # fits a badge / label (48 characters)
TAGS = {"span", "div", "button"}
ATTRS = {"class", "title", "type", "data-a", "data-h", "data-p", "data-id", "data-n"}


def run(script: str, data: Any = None) -> Any:
    assert NODE is not None
    harness = (
        "const R = require(process.argv[1]);\n"
        "const data = JSON.parse(require('fs').readFileSync(0, 'utf8'));\n"
        f"const result = (function () {{ {script} }})();\n"
        "process.stdout.write(JSON.stringify(result));\n"
    )
    proc = subprocess.run(
        [NODE, "-e", harness, str(REVIEW)],
        input=json.dumps(data),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


class Parsed(HTMLParser):
    def __init__(self, html: str) -> None:
        super().__init__(convert_charrefs=True)
        self.tags: list[str] = []
        self.attrs: list[tuple[str, str | None]] = []
        self.text: list[str] = []
        self.feed(html)
        self.close()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tags.append(tag)
        self.attrs.extend(attrs)

    def handle_data(self, data: str) -> None:
        self.text.append(data)


def ann(**over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "hunk": 0,
        "key": None,
        "badges": [],
        "collapsed": None,
        "notes": [],
        "reviewed": None,
        "actions": [],
    }
    base.update(over)
    return base


def test_normalize_drops_what_the_page_cannot_use() -> None:
    data = [
        ann(hunk=0, reviewed=True, key="k1"),
        ann(hunk=5),  # no such hunk
        ann(hunk=-1),
        ann(hunk=1.5),
        "junk",
        None,
        ann(
            hunk=1,
            key="bad key",
            badges=[{"kind": "Bad Kind", "text": "t"}, {"kind": "x", "text": ""}, None],
            actions=[
                {"provider": "p", "id": "ok", "label": "Go"},
                {"provider": 'p"x', "id": "ok", "label": "Bad provider"},
                {"provider": "p", "id": "Bad Id", "label": "Bad id"},
            ],
            notes=[{"author": "<b>", "text": "n"}, {"text": ""}],
            reviewed="yes",
        ),
    ]
    got = run("return R.normalize(data, 2);", data)
    assert set(got) == {"0", "1"}
    assert got["0"]["reviewed"] is True and got["0"]["key"] == "k1"
    one = got["1"]
    assert one["key"] is None and one["reviewed"] is None
    assert one["badges"] == [{"kind": "info", "text": "t", "tooltip": ""}]
    assert [a["label"] for a in one["actions"]] == ["Go"]
    assert one["notes"] == []  # an author the page does not know (and an empty text)


def test_header_and_buttons_escape_hostile_text() -> None:
    data = ann(
        hunk=3,
        reviewed=False,
        collapsed=HOSTILE,
        badges=[{"kind": "cosmetic", "text": SHORT, "tooltip": HOSTILE}],
        actions=[{"provider": "p", "id": "mark", "label": SHORT, "tooltip": HOSTILE}],
    )
    got = run(
        "const a = R.normalize([data], 9)[3];"
        "return [R.headHtml(a, false), R.actsHtml(a, false, 3), R.headHtml(a, true),"
        " R.actsHtml(a, true, 3), R.folded(a, false), R.folded(a, true)];",
        data,
    )
    head, acts, head_open, acts_open, folded, folded_open = got
    for html in got[:4]:
        p = Parsed(html)
        assert set(p.tags) <= TAGS, html
        assert {k for k, _v in p.attrs} <= ATTRS, html
    p = Parsed(head)
    # the badge text, its tooltip and the folded summary: exactly the hostile text, as text
    assert SHORT in p.text and HOSTILE in p.text and ("title", HOSTILE) in p.attrs
    assert "Not reviewed" in "".join(p.text)
    assert HOSTILE not in "".join(Parsed(head_open).text[1:])  # no summary when shown
    a = Parsed(acts)
    assert ("data-a", "hunk-toggle") in a.attrs and "Show lines" in a.text
    assert ("data-a", "hunk-action") in a.attrs and ("data-p", "p") in a.attrs
    assert ("data-id", "mark") in a.attrs and ("data-h", "3") in a.attrs
    assert SHORT in a.text and ("title", HOSTILE) in a.attrs
    assert "Collapse" in Parsed(acts_open).text
    assert folded is True and folded_open is False


def test_notes_are_text_labelled_and_never_postable() -> None:
    data = ann(
        hunk=0,
        notes=[
            {"author": "agent", "text": HOSTILE + "\nsecond line", "outdated": True},
            {"author": "agent", "text": "plain"},
        ],
    )
    html = run("return R.notesHtml(R.normalize([data], 1)[0], 0);", data)
    p = Parsed(html)
    assert set(p.tags) <= TAGS and {k for k, _v in p.attrs} <= ATTRS
    assert "button" not in p.tags  # no reply / edit / post
    assert HOSTILE + "\nsecond line" in p.text and "plain" in p.text
    assert "Agent" in p.text and "Outdated" in p.text and "local only" in p.text
    assert run(
        "return R.notesHtml(R.normalize([data], 1)[0], 0) !== '' && R.notesHtml(null, 0) === '';",
        data,
    )


def test_nothing_without_annotations() -> None:
    assert run(
        "return [R.headHtml(null, false), R.actsHtml(undefined, false, 0), R.folded(null, false)];"
    ) == [
        "",
        "",
        False,
    ]


def test_open_key_prefers_the_content_key() -> None:
    got = run(
        "return [R.openKey({key: 'abc'}, '@@ -1 +1 @@'), R.openKey({key: null}, '@@ -1 +1 @@'),"
        " R.openKey(null, '')];"
    )
    assert got == ["k:abc", "h:@@ -1 +1 @@", "h:"]


def test_texts_are_cleaned_and_cut_like_the_host_cuts() -> None:
    smile = "\U0001f600"  # two UTF-16 units
    marks = "\u061c\u200b\u200c\u200d\u200e\u200f\u2060\ufeff\u202e\u2066"
    long_note = "n" * 3998 + smile  # 4000 units: within the cap, passes whole
    data = [
        ann(
            badges=[
                {"kind": "x", "text": "a" + marks + "b\u2028c"},
                {"kind": "x", "text": "x" + smile * 30},  # 61 units: cut
            ],
            notes=[
                {"author": "agent", "text": "one\u2028two\u2029three"},
                {"author": "agent", "text": long_note},
            ],
        )
    ]
    got = run("return R.normalize(data, 1)[0];", data)
    assert [b["text"] for b in got["badges"]] == ["ab c", "x" + smile * 23 + "…"]
    assert [n["text"] for n in got["notes"]] == ["one\ntwo\nthree", long_note]
    # lone surrogates (JSON escapes, as the host could never send them) are removed
    lone = run(
        'return R.normalize([{hunk: 0, badges: [{kind: "x", text: "a\\ud800b\\udc00c"}]}], 1)'
        "[0].badges[0].text;"
    )
    assert lone == "abc"


def test_the_python_and_the_page_caps_agree() -> None:
    from untitled3000.core.review import annotations as ra

    smile = "\U0001f600"
    texts = ["plain " * 20, smile * 40, "a" + smile * 40, "ab" + smile * 23 + "c"]
    host = [ra.clean_text(t, ra.MAX_SHORT) for t in texts]
    page = run(
        "return data.map(function (t) {"
        " var a = R.normalize([{hunk: 0, badges: [{kind: 'x', text: t}]}], 1)[0];"
        " return a.badges[0].text; });",
        texts,
    )
    assert page == host
    # what the host sent passes the page unchanged
    assert (
        run(
            "return data.map(function (t) {"
            " return R.normalize([{hunk: 0, badges: [{kind: 'x', text: t}]}], 1)[0].badges[0].text;"
            " });",
            host,
        )
        == host
    )


def test_only_known_authors_and_no_imitated_reviewed_state() -> None:
    data = [
        ann(
            notes=[
                {"author": "agent", "text": "kept"},
                {"author": "maintainer", "text": "dropped"},
                {"author": "Agent", "text": "dropped"},
                {"text": "no author: dropped"},
            ],
            badges=[
                {"kind": "x", "text": "\u2713 Reviewed"},
                {"kind": "ok", "text": "reviewed"},
                {"kind": "x", "text": "\u2705"},
                {"kind": "x", "text": "\u2714 done"},
                {"kind": "x", "text": "\u2611"},
                {"kind": "x", "text": "review me"},
            ],
        )
    ]
    got = run("return R.normalize(data, 1)[0];", data)
    assert [n["text"] for n in got["notes"]] == ["kept"]
    assert [b["text"] for b in got["badges"]] == ["review me"]
    html = run("return R.headHtml(R.normalize(data, 1)[0], false);", data)
    assert html.count("rv-state") == 0 and "rv-b" in html  # reviewed is null: no indicator


def test_folded_lines_in_a_range_and_the_nearest_shown_line() -> None:
    hidden = {"3": 1, "4": 1, "5": 1, "9": 0, "10": 2}
    got = run(
        "var h = {}; Object.keys(data).forEach(function (k) { h[+k] = data[k]; });"
        " return {"
        " sel: R.foldedIn(h, 0, 12), part: R.foldedIn(h, 4, 4), none: R.foldedIn(h, 6, 8),"
        " neg: R.foldedIn(h, -5, 3),"
        " up: R.nearestShown(h, 12, 4, -1), down: R.nearestShown(h, 12, 4, 1),"
        " shown: R.nearestShown(h, 12, 7, -1),"
        " edge: R.nearestShown({0: 0, 1: 0}, 3, 1, -1), all: R.nearestShown({0: 0, 1: 0}, 2, 0, -1)"
        " };",
        hidden,
    )
    assert got["sel"] == [0, 1, 2]  # sorted hunk indices, each once
    assert got["part"] == [1] and got["none"] == [] and got["neg"] == [1]
    assert (got["up"], got["down"], got["shown"]) == (2, 6, 7)
    assert got["edge"] == 2  # nothing above: the other way
    assert got["all"] == -1
