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
    assert one["notes"] == [{"author": "agent", "text": "n", "outdated": False}]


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
