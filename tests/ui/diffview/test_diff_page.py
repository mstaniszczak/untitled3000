"""The diff view page (``data/webview/diff``) in a real web view (WebView2 / WebKitGTK /
WKWebView): one ``WebPage`` in a plain frame, fed ``init`` messages from ``docs.py`` the
way the diff tab will (``WebPage.send``), the page's messages collected from ``u3k.post``.

GUI tests (CI; locally only with ``-m gui``). Page state is read through the page's
``diffview.stats()`` and the DOM via small scripts that answer with ``u3k.post``. Without
windows: ``test_model_js.py`` (the pure helpers under node), ``test_page_files.py``."""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Iterator
from typing import Any

import pytest
import wx

from tests.ui.conftest import pump, show
from tests.ui.diffview import docs
from untitled3000.core import webview as rules
from untitled3000.core.paths import package_data_dir

pytestmark = pytest.mark.needs_webview

#: first paint of a 5000-row ``init`` — the spec's target is 200 ms on a desktop; CI
#: runners (and WebKitGTK under Xvfb) are much slower, so this only catches a regression
#: to "renders every row"
FIRST_PAINT_BUDGET_MS = 3000


class DiffPage:
    """A diff page in a frame: ``send`` host messages, read ``got`` page messages, ``probe``
    a JavaScript expression (its value comes back as a page message)."""

    def __init__(self, wx_app: wx.App) -> None:
        from untitled3000.ui.webview.page import WebPage

        self.got: list[dict[str, Any]] = []
        self.probes = 0
        self.frame = wx.Frame(None, title="diff page", size=(1100, 700))
        theme = rules.theme_vars(dark=True, ui={})

        def event(msg: rules.PageMessage) -> None:
            if msg.type == "message" and isinstance(msg.data, dict):
                self.got.append(msg.data)

        self.page = WebPage(
            self.frame,
            root=package_data_dir() / "webview" / "diff",
            entry="index.html",
            label="diff",
            boot=lambda: {"data": None, "state": None, "theme": theme, "dialog": False},
            on_event=event,
        )
        sizer = wx.BoxSizer(wx.VERTICAL)
        sizer.Add(self.page, 1, wx.EXPAND)
        self.frame.SetSizer(sizer)
        show(self.frame)
        assert self.page.ensure_built()
        assert pump(lambda: self.page.ready, timeout=30), "the page did not load"
        # "ready" comes from u3k.js at the top of <head>; diff.js (end of <body>) may still
        # be loading (WebView2): messages wait in the bridge, probes would not
        self.until("typeof window.diffview", lambda v: v == "object", timeout=30)

    def send(self, msg: dict[str, Any]) -> None:
        assert self.page.send(json.dumps(msg))

    def js(self, script: str) -> None:
        from untitled3000.ui import webview as shared

        shared.run_script(self.page.web, script)

    def probe(self, expr: str, timeout: float = 10) -> Any:
        self.probes += 1
        n = self.probes
        self.js(
            "(function () { var v; try { v = (function () { return " + expr + "; })(); }"
            " catch (e) { v = {error: String(e)}; }"
            f" u3k.post({{probe: {n}, value: v === undefined ? null : v}}); }})();"
        )
        assert pump(lambda: any(m.get("probe") == n for m in self.got), timeout), expr
        value = next(m["value"] for m in self.got if m.get("probe") == n)
        assert not (isinstance(value, dict) and set(value) == {"error"}), value
        return value

    def until(self, expr: str, check: Callable[[Any], bool], timeout: float = 15) -> Any:
        """Probe ``expr`` until ``check(value)`` (the page works asynchronously)."""
        deadline = time.monotonic() + timeout
        value = None
        while time.monotonic() < deadline:
            value = self.probe(expr)
            if check(value):
                return value
            pump(lambda: False, timeout=0.05)
        raise AssertionError(f"{expr}: {value!r}")

    def stats(self) -> dict[str, Any]:
        return self.probe("diffview.stats()")

    def init(self, msg: dict[str, Any], timeout: float = 30) -> dict[str, Any]:
        before = self.stats()["inits"]
        self.send(msg)
        return self.until("diffview.stats()", lambda s: s["inits"] == before + 1, timeout)

    def ops(self, op: str) -> list[dict[str, Any]]:
        return [m for m in self.got if m.get("op") == op]

    def wait_op(
        self, op: str, check: Callable[[dict[str, Any]], bool] = lambda m: True, timeout: float = 10
    ) -> dict[str, Any]:
        assert pump(lambda: any(check(m) for m in self.ops(op)), timeout), (op, self.ops(op))
        return [m for m in self.ops(op) if check(m)][-1]

    def close(self) -> None:
        self.frame.Destroy()
        pump(lambda: False, timeout=0.1)


@pytest.fixture
def diff(wx_app: wx.App) -> Iterator[DiffPage]:
    page = DiffPage(wx_app)
    try:
        yield page
    finally:
        page.close()


# small DOM helpers run in the page (classic script, no modules)
MOUSE = """
function __mouse(el, type, opts) {
  var r = el.getBoundingClientRect();
  var o = {bubbles: true, cancelable: true, button: 0, clientX: r.left + 4, clientY: r.top + 4};
  for (var k in (opts || {})) o[k] = opts[k];
  var target = type === "mousemove" || type === "mouseup" ? document : el;
  target.dispatchEvent(new MouseEvent(type, o));
}
function __key(target, key, opts) {
  var o = {key: key, bubbles: true, cancelable: true};
  for (var k in (opts || {})) o[k] = opts[k];
  (target || document.getElementById("scroller")).dispatchEvent(new KeyboardEvent("keydown", o));
}
"""


def test_init_renders_rows_hunks_styles_and_word_spans(diff: DiffPage) -> None:
    msg = docs.small_init()
    rows = msg["doc"]["rows"]
    stats = diff.init(msg)
    assert stats["loaded"] and stats["layout"] == "unified"
    assert stats["lines"] == len(rows)
    assert stats["domLines"] == len(rows)  # a small file: all in one chunk
    dom = diff.probe(
        "{hunks: document.querySelectorAll('.hunk').length,"
        " words: document.querySelectorAll('.ln.add .w, .ln.del .w').length,"
        " keywords: document.querySelectorAll('.tx .s1').length,"
        " notes: document.querySelectorAll('.note').length,"
        " stage: document.querySelectorAll('.hunk [data-a=stage-hunk]').length,"
        " path: document.getElementById('path').textContent,"
        " firstOld: document.querySelector('.ln .go').textContent,"
        " added: document.querySelectorAll('.ln.add').length,"
        " rowH: getComputedStyle(document.querySelector('.ln')).height}"
    )
    assert dom["hunks"] == len(msg["doc"]["hunks"]) == dom["stage"]
    assert dom["words"] > 0 and dom["keywords"] > 0
    assert dom["notes"] == 3  # 2 x "line ending changed", 1 x "no newline"
    assert dom["path"] == "src/app/greet.py"
    assert dom["firstOld"] == "1"
    assert dom["added"] == sum(1 for r in rows if r[0] == "+")
    assert dom["rowH"] == f"{stats['rowHeight']}px"
    # the page reports its (empty) cursor and selection after every init
    assert diff.wait_op("cursor")["row"] is None
    assert diff.wait_op("selection")["rows"] is None


def test_text_is_escaped(diff: DiffPage) -> None:
    msg = docs.small_init()
    msg["doc"]["rows"][0][5] = "<img src=x onerror=\"u3k.post({op: 'pwned'})\"><b>x</b>"
    msg["doc"]["rows"][0][6] = []
    diff.init(msg)
    got = diff.probe(
        "{text: document.querySelector('.ln .tx').textContent,"
        " imgs: document.querySelectorAll('.ln img, .ln b').length}"
    )
    assert got["text"].startswith("<img src=x")
    assert got["imgs"] == 0
    pump(lambda: False, timeout=0.3)
    assert not diff.ops("pwned")


def test_virtualisation_bounds_the_dom_and_follows_the_scroll(diff: DiffPage) -> None:
    msg = docs.big_init(5000)
    nrows = len(msg["doc"]["rows"])
    started = time.monotonic()
    stats = diff.init(msg)
    wall_ms = (time.monotonic() - started) * 1000
    assert stats["lines"] == nrows >= 5000
    assert 0 < stats["domLines"] <= 600, stats  # a few chunks of 100, never all rows
    assert stats["initMs"] < FIRST_PAINT_BUDGET_MS, stats
    assert wall_ms < FIRST_PAINT_BUDGET_MS * 3, wall_ms  # + the round trips of the probes
    if stats["paintMs"]:  # 0: no animation frame yet (an occluded window)
        assert stats["paintMs"] < FIRST_PAINT_BUDGET_MS, stats
    assert stats["total"] >= nrows * stats["rowHeight"]
    # the middle: other rows, still a bounded DOM
    diff.js("document.getElementById('scroller').scrollTop = diffview.stats().total / 2;")
    middle = nrows // 2
    lines = diff.until(
        "Array.prototype.map.call(document.querySelectorAll('.ln'), function (e) {"
        " return +e.getAttribute('data-l'); })",
        lambda ls: bool(ls) and min(ls) <= middle <= max(ls),
    )
    assert len(lines) <= 600
    # the end
    diff.js("var s = document.getElementById('scroller'); s.scrollTop = s.scrollHeight;")
    diff.until(
        "!!document.querySelector('.ln[data-l=\"" + str(nrows - 1) + "\"]')", lambda v: v is True
    )
    assert diff.stats()["domLines"] <= 600


def test_fifty_thousand_rows_stay_usable(diff: DiffPage) -> None:
    msg = docs.big_init(50_000)
    nrows = len(msg["doc"]["rows"])
    stats = diff.init(msg)
    assert stats["lines"] == nrows and stats["domLines"] <= 600
    assert stats["initMs"] < FIRST_PAINT_BUDGET_MS * 3, stats
    diff.js(MOUSE + "__key(null, 'End');")
    stats = diff.until("diffview.stats()", lambda s: s["cursor"] == nrows - 1)
    assert stats["domLines"] <= 600 and stats["scrollTop"] > 0
    diff.until(
        "!!document.querySelector('.ln.cur[data-l=\"" + str(nrows - 1) + "\"]')",
        lambda v: v is True,
    )


def test_layout_toggle_both_ways(diff: DiffPage) -> None:
    msg = docs.small_init()
    diff.init(msg)
    diff.send({"op": "layout", "layout": "split"})
    stats = diff.until("diffview.stats()", lambda s: s["layout"] == "split")
    assert stats["lines"] == len(msg["doc"]["split"])
    sides = diff.probe(
        "{sides: document.querySelectorAll('.ln .side').length,"
        " fills: document.querySelectorAll('.side.fill').length,"
        " on: document.querySelector('#layout .on').getAttribute('data-v')}"
    )
    assert sides["sides"] == 2 * len(msg["doc"]["split"])
    assert sides["fills"] == sum(1 for a, b in msg["doc"]["split"] if a < 0 or b < 0)
    assert sides["on"] == "split"
    assert not diff.ops("layout")  # the host's own toggle is not echoed
    diff.js("document.querySelector('[data-a=layout][data-v=unified]').click();")
    assert diff.wait_op("layout")["layout"] == "unified"
    assert diff.stats()["layout"] == "unified"


def test_gutter_selection_messages_and_stage_keys(diff: DiffPage) -> None:
    msg = docs.small_init()
    diff.init(msg)
    diff.js(
        MOUSE + "var a = document.querySelector('.ln[data-l=\"3\"] .gn');"
        " __mouse(a, 'mousedown'); __mouse(a, 'mouseup');"
        " var b = document.querySelector('.ln[data-l=\"6\"] .gn');"
        " __mouse(b, 'mousedown', {shiftKey: true}); __mouse(b, 'mouseup');"
    )
    assert diff.wait_op("selection", lambda m: m["rows"] == [3, 6])
    assert diff.wait_op("cursor", lambda m: m["row"] == 6)
    bar = diff.probe(
        "{shown: !document.getElementById('selbar').hidden,"
        " text: document.getElementById('selbar').textContent,"
        " sel: document.querySelectorAll('.ln.sel').length}"
    )
    assert bar["shown"] and "Stage lines" in bar["text"] and bar["sel"] == 4
    diff.js(MOUSE + "__key(null, 's');")
    stage = diff.wait_op("stage")
    assert stage["rows"] == [3, 4, 5, 6] and isinstance(stage["req"], int)
    diff.send({"op": "result", "req": stage["req"], "ok": False, "error": "patch failed"})
    diff.until("document.getElementById('toast').textContent", lambda t: t == "patch failed")
    # Escape clears the selection; without one "x" acts on the hunk at the cursor
    diff.js(MOUSE + "__key(null, 'Escape'); __key(null, 'x');")
    assert diff.wait_op("selection", lambda m: m["rows"] is None)
    discard = diff.wait_op("discard")
    assert discard == {"op": "discard", "hunk": 0, "req": discard["req"]}
    # a hunk bar's button
    diff.js("document.querySelectorAll('[data-a=stage-hunk]')[1].click();")
    assert diff.wait_op("stage", lambda m: m.get("hunk") == 1)
    # busy: the actions are dimmed
    diff.send({"op": "busy", "text": "Staging…"})
    diff.until("document.documentElement.classList.contains('busy')", lambda v: v is True)
    diff.send({"op": "busy", "text": None})
    diff.until("document.documentElement.classList.contains('busy')", lambda v: v is False)


def test_restore_buttons_follow_the_restore_cap(diff: DiffPage) -> None:
    msg = docs.small_init()
    rows = msg["doc"]["rows"]
    diff.init(dict(msg, caps=dict(msg["caps"], restore=False)))
    none = diff.probe("document.querySelectorAll('[data-a=restore-hunk]').length")
    assert none == 0
    diff.init(dict(msg, caps=dict(msg["caps"], restore=True), version=2))
    dom = diff.probe(
        "{hunks: document.querySelectorAll('.hunk').length,"
        " restore: document.querySelectorAll('.hunk [data-a=restore-hunk]').length,"
        " label: document.querySelector('[data-a=restore-hunk]').textContent}"
    )
    assert dom["restore"] == dom["hunks"] == len(msg["doc"]["hunks"])
    assert dom["label"] == "Restore hunk"
    diff.js("document.querySelectorAll('[data-a=restore-hunk]')[1].click();")
    got = diff.wait_op("restore", lambda m: m.get("hunk") == 1)
    assert isinstance(got["req"], int)
    # a selection of change rows: the bar offers "Restore lines", the request carries the rows
    change = next(i for i, r in enumerate(rows) if r[0] in "+-")
    diff.js(
        MOUSE + f"var g = document.querySelector('.ln[data-l=\"{change}\"] .gn');"
        " __mouse(g, 'mousedown'); __mouse(g, 'mouseup');"
    )
    diff.until(
        "document.getElementById('selbar').textContent", lambda t: "Restore lines" in t, timeout=10
    )
    diff.js("document.querySelector('[data-a=sel-restore]').click();")
    sel = diff.wait_op("restore", lambda m: "rows" in m)
    assert change in sel["rows"]


def test_messages_carry_the_shown_init_version(diff: DiffPage) -> None:
    msg = docs.small_init()
    diff.init(dict(msg, version=7))
    diff.js(MOUSE + "__key(null, 'ArrowDown'); __key(null, 'ArrowDown');")
    assert diff.wait_op("cursor", lambda m: m["row"] == 1 and m.get("version") == 7)
    # a new init (same rows, position kept): cursor / selection come again with its version
    diff.init(dict(msg, version=8, keepPosition=True))
    assert diff.wait_op("cursor", lambda m: m["row"] == 1 and m.get("version") == 8)
    assert diff.wait_op("selection", lambda m: m.get("version") == 8)
    diff.js(MOUSE + "__key(null, 'x');")
    discard = diff.wait_op("discard")
    assert discard["version"] == 8 and discard["hunk"] == 0


def test_keyboard_cursor_open_and_context_menu(diff: DiffPage) -> None:
    msg = docs.small_init()
    rows = msg["doc"]["rows"]
    diff.init(msg)
    diff.js(MOUSE + "__key(null, 'ArrowDown'); __key(null, 'ArrowDown'); __key(null, 'ArrowDown');")
    assert diff.wait_op("cursor", lambda m: m["row"] == 2)
    diff.js(MOUSE + "__key(null, 'ArrowDown', {shiftKey: true});")
    assert diff.wait_op("selection", lambda m: m["rows"] == [2, 3])
    diff.js(MOUSE + "__key(null, 'Enter');")
    opened = diff.wait_op("open")
    assert opened["side"] == "new" and opened["line"] == rows[3][2] and opened["column"] == 0
    # double click on a removed row: the old side
    removed = next(i for i, r in enumerate(rows) if r[0] == "-")
    diff.js(
        MOUSE + f"__mouse(document.querySelector('.ln[data-l=\"{removed}\"] .tx'), 'dblclick');"
    )
    assert diff.wait_op("open", lambda m: m["side"] == "old")["line"] == rows[removed][1]
    diff.js(MOUSE + "__mouse(document.querySelector('.ln[data-l=\"5\"] .tx'), 'contextmenu');")
    menu = diff.wait_op("menu")
    assert menu["row"] == 5 and isinstance(menu["x"], int) and isinstance(menu["y"], int)


def test_keys_on_a_focused_button_stay_with_the_button(diff: DiffPage) -> None:
    diff.init(docs.small_init())
    diff.js(MOUSE + "__key(null, 'ArrowDown'); __key(null, 'ArrowDown');")
    assert diff.wait_op("cursor", lambda m: m["row"] == 1)
    # Enter / letters on a button: no "open", no staging (the button handles Enter itself)
    diff.js(
        MOUSE + "var b = document.querySelector('[data-a=stage-hunk]');"
        " b.focus(); __key(b, 'Enter'); __key(b, ' '); __key(b, 's'); __key(b, 'x');"
    )
    diff.probe("1")  # the page has handled the events by now
    assert diff.ops("open") == [] and diff.ops("stage") == [] and diff.ops("discard") == []
    # the same keys elsewhere still work
    diff.js(MOUSE + "__key(null, 'Enter');")
    diff.wait_op("open")


def test_nav_and_reveal_answer_with_status(diff: DiffPage) -> None:
    msg = docs.pr_init()
    diff.init(msg)
    diff.send({"op": "nav", "what": "change", "dir": 1})
    assert diff.wait_op("status", lambda m: m["text"].startswith("Change 1 of "))
    first_change = diff.stats()["cursorRow"]
    assert msg["doc"]["rows"][first_change][0] in "+-"
    diff.send({"op": "nav", "what": "change", "dir": -1})
    assert diff.wait_op("status", lambda m: m["text"] == "No more changes")
    diff.send({"op": "nav", "what": "comment", "dir": 1})
    assert diff.wait_op("status", lambda m: m["text"] == f"Comment 1 of {len(msg['threads'])}")
    diff.send({"op": "nav", "what": "hunk", "dir": -1})
    assert diff.wait_op("status", lambda m: m["text"].startswith("Hunk 1 of "))
    diff.send({"op": "reveal", "side": "new", "line": 100})
    target = docs.row_of(msg["doc"], "new", 100)
    diff.until("diffview.stats().cursorRow", lambda r: r == target)
    diff.until(
        "!!document.querySelector('.ln.cur[data-l=\"" + str(target) + "\"]')", lambda v: v is True
    )
    diff.send({"op": "reveal", "side": "new", "line": 5000})
    assert diff.wait_op("status", lambda m: m["text"] == "Line 5000 is not in this diff")


def test_find_searches_rows_that_are_not_rendered(diff: DiffPage) -> None:
    diff.init(docs.big_init(5000))
    diff.send({"op": "find", "action": "show"})
    diff.until("document.activeElement.id", lambda v: v == "find-q")
    diff.js(
        "var q = document.getElementById('find-q'); q.value = 'extra_4640';"
        " q.dispatchEvent(new Event('input', {bubbles: true}));"
    )
    diff.until("diffview.stats().find.matches", lambda n: n == 1)
    # the match is far below the first screen: the page scrolled there and highlighted it
    diff.until("diffview.stats().find.marks", lambda n: n >= 1)
    assert diff.stats()["domLines"] < 1000
    assert diff.probe("document.getElementById('find-n').textContent") == "1 / 1"
    diff.send({"op": "layout", "layout": "split"})
    diff.until(
        "diffview.stats().find", lambda f: f["matches"] == 1 and f["marks"] >= 1 and f["open"]
    )
    diff.send({"op": "find", "action": "close"})
    diff.until("diffview.stats().find", lambda f: not f["open"] and f["marks"] == 0)
    diff.send({"op": "find", "action": "next"})  # the query is still there: searches again
    diff.until("diffview.stats().find", lambda f: f["matches"] == 1 and f["marks"] >= 1)


def test_threads_orphans_review_bar_and_viewed(diff: DiffPage) -> None:
    msg = docs.pr_init()
    diff.init(msg)
    dom = diff.probe(
        "{threads: Array.prototype.map.call(document.querySelectorAll('#vbox .thread'),"
        " function (e) { return e.getAttribute('data-t'); }),"
        " collapsed: document.querySelectorAll('#vbox .thread.collapsed').length,"
        " orphans: document.querySelectorAll('#head .thread').length,"
        " suggestions: document.querySelectorAll('.sug').length,"
        " review: document.getElementById('review').textContent,"
        " viewed: !document.getElementById('viewed').hidden,"
        " scripts: document.querySelectorAll('.md script').length,"
        " time: document.querySelector('.cm .time').getAttribute('title')}"
    )
    # T4 (new line 101) is in the second chunk, below the first screens
    assert {"T1", "T2", "T3", "T5"} <= set(dom["threads"])
    assert dom["collapsed"] == 1 and dom["orphans"] == 1 and dom["suggestions"] == 1
    assert "1 pending comment" in dom["review"] and dom["viewed"]
    assert dom["scripts"] == 0 and dom["time"]
    diff.send({"op": "reveal", "side": "new", "line": 101})
    diff.until(
        "!!document.querySelector('.thread.outdated[data-t=T4] .badge.pend')", lambda v: v is True
    )
    diff.js("document.getElementById('scroller').scrollTop = 0;")
    diff.until(
        "!!document.querySelector('.thread[data-t=T1]')"
        " && !!document.querySelector('#head .thread') && diffview.stats().scrollTop === 0",
        lambda v: v is True,
    )
    # actions of a thread
    diff.js("document.querySelector('[data-a=apply]').click();")
    apply = diff.wait_op("applySuggestion")
    assert (apply["thread"], apply["comment"], apply["index"]) == ("T2", "C3", 0)
    diff.js("document.querySelector('.thread[data-t=T1] [data-a=resolve]').click();")
    assert diff.wait_op("resolve") | {"req": 0} == {
        "op": "resolve",
        "thread": "T1",
        "value": True,
        "req": 0,
    }
    diff.js("document.querySelector('.thread[data-t=T1] .cm[data-c=C2] [data-a=delete]').click();")
    assert diff.wait_op("delete")["comment"] == "C2"
    diff.js("document.querySelector('#head [data-a=open-thread]').click();")
    assert diff.wait_op("openThread")["thread"] == "T9"
    diff.js("document.querySelector('.md a').click();")
    assert diff.wait_op("link")["url"] == "https://example.com/doc"
    # a resolved thread opens and closes
    diff.js("document.querySelector('.thread.collapsed [data-a=toggle-thread]').click();")
    diff.until("document.querySelectorAll('#vbox .thread.collapsed').length", lambda n: n == 0)
    # new threads from the host: the blocks follow
    threads = msg["threads"][:2]
    diff.send({"op": "threads", "threads": threads, "orphans": []})
    diff.until(
        "[document.querySelectorAll('#vbox .thread').length,"
        " document.querySelectorAll('#head .thread').length]",
        lambda v: v == [2, 0],
    )
    # Viewed: optimistic, back on failure
    diff.js("document.getElementById('viewed-box').click();")
    viewed = diff.wait_op("viewed")
    assert viewed["value"] is True
    assert diff.probe("document.getElementById('viewed-box').checked") is True
    diff.send({"op": "result", "req": viewed["req"], "ok": False, "error": "offline"})
    diff.until("document.getElementById('viewed-box').checked", lambda v: v is False)
    # submit the review
    diff.js("document.querySelector('[data-a=review-open]').click();")
    diff.until("!!document.getElementById('submit-panel')", lambda v: v is True)
    diff.js(
        "var t = document.getElementById('submit-body'); t.value = 'LGTM';"
        " t.dispatchEvent(new Event('input', {bubbles: true}));"
        " document.querySelector('input[name=verdict][value=approve]').click();"
        " document.querySelector('[data-a=review-submit]').click();"
    )
    review = diff.wait_op("review")
    assert (review["action"], review["verdict"], review["body"]) == ("submit", "approve", "LGTM")
    diff.send({"op": "result", "req": review["req"], "ok": True})
    diff.until("!!document.getElementById('submit-panel')", lambda v: v is False)
    diff.send({"op": "review", "review": None})
    diff.until("document.getElementById('review').hidden", lambda v: v is True)


def test_composer_comment_keeps_text_on_failure(diff: DiffPage) -> None:
    msg = docs.pr_init()
    diff.init(msg)
    first = docs.row_of(msg["doc"], "new", 10)
    # drag on "+" over three lines (in view: the events find lines by their position)
    diff.js(
        f"document.querySelector('.ln[data-l=\"{first}\"]').scrollIntoView({{block: 'center'}});"
    )
    diff.until(f"!!document.querySelector('.ln[data-l=\"{first + 2}\"]')", lambda v: v is True)
    diff.js(
        MOUSE + f"__mouse(document.querySelector('.ln[data-l=\"{first}\"] .plus'), 'mousedown');"
        f" __mouse(document.querySelector('.ln[data-l=\"{first + 2}\"] .tx'), 'mousemove');"
        f" __mouse(document.querySelector('.ln[data-l=\"{first + 2}\"] .tx'), 'mouseup');"
    )
    composers = diff.until("diffview.stats().composers", lambda c: len(c) == 1)
    assert composers == [f"new:{first}:{first + 2}:new"]
    # preview through the host
    diff.js(
        "var t = document.querySelector('.composer textarea'); t.value = 'Looks **good**';"
        " t.dispatchEvent(new Event('input', {bubbles: true}));"
        " document.querySelector('.composer [data-a=cp-preview]').click();"
    )
    render = diff.wait_op("render")
    assert render["body"] == "Looks **good**"
    diff.send(
        {"op": "rendered", "req": render["req"], "html": "<p>Looks <strong>good</strong></p>"}
    )
    diff.until(
        "(document.querySelector('.cp-prev strong') || {}).textContent", lambda v: v == "good"
    )
    diff.js("document.querySelector('.composer [data-a=cp-write]').click();")
    diff.until(
        "document.querySelector('.composer textarea').value", lambda v: v == "Looks **good**"
    )
    # Ctrl+Enter = the primary button: a pending review → a review comment
    diff.js(
        MOUSE + "__key(document.querySelector('.composer textarea'), 'Enter', {ctrlKey: true});"
    )
    comment = diff.wait_op("comment")
    assert comment | {"req": 0} == {
        "op": "comment",
        "req": 0,
        "startRow": first,
        "endRow": first + 2,
        "body": "Looks **good**",
        "mode": "review",
    }
    assert isinstance(comment["req"], int)
    diff.send({"op": "result", "req": comment["req"], "ok": False, "error": "Not in the diff"})
    got = diff.until(
        "{err: (document.querySelector('.cp-err') || {}).textContent,"
        " text: document.querySelector('.composer textarea').value}",
        lambda v: v["err"] == "Not in the diff",
    )
    assert got["text"] == "Looks **good**"
    # again, now it works: the composer goes
    diff.js("document.querySelector('.composer [data-a=cp-submit][data-mode=single]').click();")
    again = diff.wait_op("comment", lambda m: m["mode"] == "single")
    diff.send({"op": "result", "req": again["req"], "ok": True})
    diff.until("diffview.stats().composers.length", lambda n: n == 0)


def test_focused_composer_stays_rendered_when_scrolled_away(diff: DiffPage) -> None:
    msg = docs.pr_init()
    diff.init(msg)
    first = docs.row_of(msg["doc"], "new", 10)
    diff.js(
        f"document.querySelector('.ln[data-l=\"{first}\"]').scrollIntoView({{block: 'center'}});"
    )
    diff.until(f"!!document.querySelector('.ln[data-l=\"{first}\"] .plus')", lambda v: v is True)
    diff.js(
        MOUSE + f"var p = document.querySelector('.ln[data-l=\"{first}\"] .plus');"
        " __mouse(p, 'mousedown'); __mouse(p, 'mouseup');"
    )
    diff.until("diffview.stats().composers.length", lambda n: n == 1)
    diff.js(
        "var t = document.querySelector('.composer textarea'); t.focus(); t.value = 'draft';"
        " t.dispatchEvent(new Event('input', {bubbles: true}));"
        " document.getElementById('scroller').scrollTop = 1e9;"
    )
    diff.probe("1")
    pump(lambda: False, timeout=0.3)
    # the focused box is still there: typing goes into it, the shortcuts stay quiet
    got = diff.probe(
        "{kept: document.activeElement.className === 'cp-text', text: document.activeElement.value}"
    )
    assert got == {"kept": True, "text": "draft"}
    assert diff.ops("stage") == [] and diff.ops("discard") == []


def test_result_after_a_refresh_still_finds_the_composer(diff: DiffPage) -> None:
    msg = docs.pr_init()
    diff.init(msg)
    first = docs.row_of(msg["doc"], "new", 10)
    diff.js(
        f"document.querySelector('.ln[data-l=\"{first}\"]').scrollIntoView({{block: 'center'}});"
    )
    diff.until(f"!!document.querySelector('.ln[data-l=\"{first}\"] .plus')", lambda v: v is True)
    diff.js(
        MOUSE + f"var p = document.querySelector('.ln[data-l=\"{first}\"] .plus');"
        " __mouse(p, 'mousedown'); __mouse(p, 'mouseup');"
    )
    diff.until("diffview.stats().composers.length", lambda n: n == 1)
    diff.js(
        "var t = document.querySelector('.composer textarea'); t.value = 'Once';"
        " t.dispatchEvent(new Event('input', {bubbles: true}));"
        " document.querySelector('.composer [data-a=cp-submit]').click();"
    )
    sent = diff.wait_op("comment")
    # the diff is refreshed while the comment is on its way: still sending
    diff.init(dict(msg, version=2, keepPosition=True))
    got = diff.until(
        "{n: diffview.stats().composers.length,"
        " off: !!document.querySelector('.composer [data-a=cp-submit][disabled]')}",
        lambda v: v["n"] == 1,
    )
    assert got["off"] is True
    diff.send({"op": "result", "req": sent["req"], "ok": True})
    diff.until("diffview.stats().composers.length", lambda n: n == 0)


def test_draft_on_changed_code_is_marked_not_moved(diff: DiffPage) -> None:
    msg = docs.pr_init()
    diff.init(msg)
    first = docs.row_of(msg["doc"], "new", 10)
    diff.js(
        f"document.querySelector('.ln[data-l=\"{first}\"]').scrollIntoView({{block: 'center'}});"
    )
    diff.until(f"!!document.querySelector('.ln[data-l=\"{first}\"] .plus')", lambda v: v is True)
    diff.js(
        MOUSE + f"var p = document.querySelector('.ln[data-l=\"{first}\"] .plus');"
        " __mouse(p, 'mousedown'); __mouse(p, 'mouseup');"
        " var t = document.querySelector('.composer textarea'); t.value = 'Keep';"
        " t.dispatchEvent(new Event('input', {bubbles: true}));"
    )
    diff.until("diffview.stats().composers.length", lambda n: n == 1)
    # the same document: no warning
    diff.init(dict(msg, version=2, keepPosition=True))
    diff.probe("1")
    assert diff.probe("!!document.querySelector('.cp-warn')") is False
    # the text of that row changed (same numbers)
    changed = json.loads(json.dumps(msg))
    changed["version"] = 3
    changed["keepPosition"] = True
    changed["doc"]["rows"][first][5] = "something else entirely"
    diff.init(changed)
    diff.until("!!document.querySelector('.cp-warn')", lambda v: v is True)
    assert diff.probe("diffview.stats().composers.length") == 1


def test_reply_with_a_suggestion_and_edit(diff: DiffPage) -> None:
    msg = docs.pr_init()
    diff.init(msg)
    diff.js("document.querySelector('.thread[data-t=T1] [data-a=reply]').click();")
    diff.until("diffview.stats().composers", lambda c: c == ["reply:T1"])
    diff.js("document.querySelector('.composer.inner [data-a=cp-suggest]').click();")
    text = diff.until("document.querySelector('.composer.inner textarea').value", lambda v: bool(v))
    assert text.startswith("```suggestion\nvalue_9 = 90  # changed\n") and text.endswith("```\n")
    diff.js(
        "document.querySelector('.composer.inner [data-a=cp-submit][data-mode=single]').click();"
    )
    reply = diff.wait_op("reply")
    assert reply["thread"] == "T1" and reply["body"] == text and reply["mode"] == "single"
    diff.send({"op": "result", "req": reply["req"], "ok": True})
    diff.until("diffview.stats().composers.length", lambda n: n == 0)
    # Edit starts from the comment's Markdown source
    diff.js("document.querySelector('.cm[data-c=C2] [data-a=edit]').click();")
    diff.until(
        "(document.querySelector('.cm[data-c=C2] textarea') || {}).value",
        lambda v: v == "It keeps the values in one place.",
    )
    diff.js(
        "var t = document.querySelector('.cm[data-c=C2] textarea'); t.value = 'Fixed';"
        " t.dispatchEvent(new Event('input', {bubbles: true}));"
        " document.querySelector('.cm[data-c=C2] [data-a=cp-submit]').click();"
    )
    edit = diff.wait_op("edit")
    assert (edit["comment"], edit["body"]) == ("C2", "Fixed")


def test_keep_position_on_refresh(diff: DiffPage) -> None:
    msg = docs.big_init(5000)
    diff.init(msg)
    target = 3000
    diff.send({"op": "reveal", "side": "new", "line": target})
    row = docs.row_of(msg["doc"], "new", target)
    diff.until("diffview.stats().cursorRow", lambda r: r == row)
    before = diff.stats()["scrollTop"]
    again = dict(msg, keepPosition=True)
    stats = diff.init(again)
    assert stats["cursorRow"] == row
    assert abs(stats["scrollTop"] - before) <= stats["rowHeight"] * 2
    fresh = diff.init(dict(msg, keepPosition=False))
    assert fresh["cursor"] == -1 and fresh["scrollTop"] == 0


def test_copy_builds_text_without_gutters(diff: DiffPage) -> None:
    msg = docs.small_init()
    rows = msg["doc"]["rows"]
    diff.init(msg)
    diff.js(
        MOUSE + "var a = document.querySelector('.ln[data-l=\"0\"] .gn');"
        " __mouse(a, 'mousedown'); __mouse(a, 'mouseup');"
        " var b = document.querySelector('.ln[data-l=\"2\"] .gn');"
        " __mouse(b, 'mousedown', {shiftKey: true}); __mouse(b, 'mouseup');"
        " document.querySelector('[data-a=sel-copy]').click();"
    )
    assert diff.wait_op("copy")["text"] == "\n".join(r[5] for r in rows[:3])
    # a text selection in the code column: the code only
    diff.js(
        "var s = window.getSelection(); var r = document.createRange();"
        " r.setStartBefore(document.querySelector('.ln[data-l=\"0\"] .tx'));"
        " r.setEndAfter(document.querySelector('.ln[data-l=\"1\"] .tx'));"
        " s.removeAllRanges(); s.addRange(r); var ev;"
        " try { ev = new ClipboardEvent('copy', {bubbles: true, cancelable: true,"
        " clipboardData: new DataTransfer()}); }"
        " catch (e) { ev = new Event('copy', {bubbles: true, cancelable: true}); }"
        " document.dispatchEvent(ev);"
    )
    assert diff.wait_op("copy", lambda m: m["text"] == f"{rows[0][5]}\n{rows[1][5]}")


def test_styles_message_and_gap_rows(diff: DiffPage) -> None:
    msg = docs.hunks_only_init()
    diff.init(msg)
    gaps = diff.probe(
        "Array.prototype.map.call(document.querySelectorAll('.ln.gap'), function (e) {"
        " return e.textContent; })"
    )
    assert len(gaps) == sum(1 for r in msg["doc"]["rows"] if r[0] == "gap")
    assert all("not loaded" in g for g in gaps)
    assert "Only the changed parts" in diff.probe("document.getElementById('head').textContent")
    small = docs.small_init()
    for row in small["doc"]["rows"]:
        row[6] = []
    diff.init(small)
    assert diff.probe("document.querySelectorAll('.tx .s1').length") == 0
    runs = [[i, r[6]] for i, r in enumerate(docs.small_init()["doc"]["rows"]) if r[6]]
    diff.send({"op": "styles", "styles": docs.STYLES, "runs": runs})
    diff.until("document.querySelectorAll('.tx .s1').length", lambda n: n > 0)
    css = diff.probe("document.getElementById('syntax').textContent")
    assert ".s1{color:#569cd6;font-weight:bold}" in css


def _click_lines(diff: DiffPage, first: int, last: int | None = None) -> None:
    script = (
        MOUSE + f"var a = document.querySelector('.ln[data-l=\"{first}\"] .gn');"
        " __mouse(a, 'mousedown'); __mouse(a, 'mouseup');"
    )
    if last is not None:
        script += (
            f"var b = document.querySelector('.ln[data-l=\"{last}\"] .gn');"
            " __mouse(b, 'mousedown', {shiftKey: true}); __mouse(b, 'mouseup');"
        )
    diff.js(script)


def test_folded_hunks_are_never_acted_on_unseen(diff: DiffPage) -> None:
    # hunk 1 of the small document = lines 14..30; line 13 lies between hunks
    fold = {"hunk": 1, "key": None, "badges": [], "collapsed": "cosmetic", "notes": []}
    fold |= {"reviewed": None, "actions": []}
    msg = docs.small_init() | {"version": 1, "annotations": [fold]}
    diff.init(msg)
    diff.until("diffview.stats().hidden", lambda n: n == 17)
    # a selection across the folded hunk: the stage key shows it first, the next press stages
    _click_lines(diff, 12, 32)
    assert diff.wait_op("selection", lambda m: m["rows"] == [12, 32])
    diff.js(MOUSE + "__key(null, 's');")
    diff.until("diffview.stats().hidden", lambda n: n == 0)
    assert diff.wait_op("status", lambda m: "press again" in m["text"])
    assert not diff.ops("stage")
    diff.js(MOUSE + "__key(null, 's');")
    assert diff.wait_op("stage")["rows"] == list(range(12, 33))
    diff.send({"op": "result", "req": diff.ops("stage")[-1]["req"], "ok": True})
    # annotations that would fold the hunk under the cursor leave it open
    diff.init(docs.small_init() | {"version": 2})
    _click_lines(diff, 20)
    assert diff.wait_op("cursor", lambda m: m["row"] == 20)
    diff.send({"op": "annotations", "version": 2, "hunks": [fold]})
    diff.until("diffview.stats().annotated", lambda n: n == 1)
    assert diff.stats()["hidden"] == 0
    # folding it by hand moves the cursor off its lines
    diff.js("document.querySelector('.rv-toggle[data-h=\"1\"]').click();")
    diff.until("diffview.stats().hidden", lambda n: n == 17)
    assert diff.wait_op("cursor", lambda m: m["row"] == 13)
    # a find match inside the folded hunk opens it
    diff.send({"op": "find", "action": "show"})
    diff.until("document.activeElement.id", lambda v: v == "find-q")
    diff.js(
        "var q = document.getElementById('find-q'); q.value = 'def unused';"
        " q.dispatchEvent(new Event('input', {bubbles: true}));"
    )
    diff.until("diffview.stats().find.matches", lambda n: n == 1)
    diff.until("diffview.stats().hidden", lambda n: n == 0)
    assert diff.wait_op("cursor", lambda m: m["row"] == 17)


MARKED = (
    "Array.from(document.querySelectorAll('.ln')).filter(e => e.querySelector('.lm')).map(e =>"
    " [+e.getAttribute('data-l'), Array.from(e.querySelectorAll('.lm')).map(m =>"
    " m.className.replace('lm ', ''))])"
)
TEXT_AT = (
    "Array.from(document.querySelectorAll('.ln .tx')).map(e => {"
    " var r = e.getBoundingClientRect(); return [r.left, r.top, r.height]; })"
)


def _mark(side: str, first: int, last: int, kind: str, tooltip: str = "") -> dict[str, Any]:
    return {"side": side, "first": first, "last": last, "kind": kind, "tooltip": tooltip}


def _marks(hunk: int, *marks: dict[str, Any], collapsed: str | None = None) -> dict[str, Any]:
    return {
        "hunk": hunk,
        "key": None,
        "badges": [],
        "collapsed": collapsed,
        "notes": [],
        "reviewed": None,
        "actions": [],
        "marks": list(marks),
    }


HUNK_0 = _marks(
    0,
    _mark("new", 6, 8, "uncovered", "Not run"),
    _mark("new", 6, 6, "diag-error", "<b>boom</b>"),
    _mark("old", 5, 5, "diag-warning"),
    _mark("new", 12, 12, "diag-error", "a line outside every hunk"),
)


def test_line_marks_of_the_review_assist(diff: DiffPage) -> None:
    msg: dict[str, Any] = {**docs.small_init(), "version": 1}
    rows = msg["doc"]["rows"]
    diff.init(msg)
    before = diff.probe(TEXT_AT)
    # a message that brings only marks: nothing moves, a text selection survives
    diff.js(
        "var s = window.getSelection(); var r = document.createRange();"
        " r.selectNodeContents(document.querySelector('.ln[data-l=\"6\"] .tx'));"
        " s.removeAllRanges(); s.addRange(r);"
    )
    diff.send({"op": "annotations", "version": 1, "hunks": [HUNK_0]})
    diff.until("diffview.stats().marks", lambda n: n == 5)
    assert diff.probe(MARKED) == [
        [5, ["lm-sign k-diag-warning"]],
        [6, ["lm-sign k-diag-error", "lm-bar k-uncovered"]],
        [7, ["lm-bar k-uncovered"]],
        [9, ["lm-bar k-uncovered"]],
    ]
    assert diff.probe(TEXT_AT) == before
    assert diff.probe("window.getSelection().toString()") == rows[6][5]
    # every text in the tooltip of the gutter, as text; the page's own words without one
    title = "document.querySelector('.ln[data-l=\"%d\"] %s').title"
    for cell in (".gn", ".mk", ".lm-sign", ".lm-bar"):
        assert diff.probe(title % (6, cell)) == "<b>boom</b>\nNot run"
    assert diff.probe(title % (5, ".lm-sign")) == "Warning"
    # told apart without colour too
    looks = diff.probe(
        "{letter: getComputedStyle(document.querySelector('.k-diag-error'), '::before').content,"
        " bar: getComputedStyle(document.querySelector('.lm-bar')).backgroundColor,"
        " width: getComputedStyle(document.querySelector('.lm-bar')).width}"
    )
    assert looks["letter"] == '"E"' and looks["width"] == "4px"
    assert looks["bar"] not in ("", "transparent", "rgba(0, 0, 0, 0)")
    # a click on a letter is a click in the gutter; copying gives the code only
    diff.js(
        MOUSE + "var m = document.querySelector('.ln[data-l=\"6\"] .lm-sign');"
        " __mouse(m, 'mousedown'); __mouse(m, 'mouseup');"
        " var b = document.querySelector('.ln[data-l=\"9\"] .mk');"
        " __mouse(b, 'mousedown', {shiftKey: true}); __mouse(b, 'mouseup');"
        " document.querySelector('[data-a=sel-copy]').click();"
    )
    assert diff.wait_op("selection", lambda m: m["rows"] == [6, 9])
    assert diff.wait_op("copy")["text"] == "\n".join(r[5] for r in rows[6:10])
    # split: each mark on its own side
    diff.send({"op": "layout", "layout": "split"})
    diff.until("diffview.stats()", lambda s: s["layout"] == "split" and s["marks"] == 5)
    side = (
        "Array.from(document.querySelectorAll('.ln[data-l=\"5\"] .side.%s .lm'))"
        ".map(m => m.className)"
    )
    assert diff.probe(side % "l") == ["lm lm-sign k-diag-warning"]
    assert diff.probe(side % "r") == ["lm lm-sign k-diag-error", "lm lm-bar k-uncovered"]
    # other marks replace them, none take everything away
    other = _marks(0, _mark("new", 3, 3, "uncovered-stale"))
    diff.send({"op": "annotations", "version": 1, "hunks": [other]})
    diff.until(MARKED, lambda m: m == [[2, ["lm-bar k-uncovered-stale"]]])
    diff.send({"op": "annotations", "version": 1, "hunks": []})
    diff.until("diffview.stats().marks", lambda n: n == 0)
    left = "document.querySelectorAll('.ln .g[title], .ln .mk[title], .gp.lm-on').length"
    assert diff.probe(left) == 0


def test_line_marks_of_a_folded_hunk_come_with_its_lines(diff: DiffPage) -> None:
    fold = _marks(1, _mark("new", 18, 18, "some-kind"), collapsed="cosmetic: 17 lines")
    diff.init(docs.small_init() | {"version": 1, "annotations": [HUNK_0, fold]})
    diff.until("diffview.stats()", lambda s: s["hidden"] == 17 and s["marks"] == 5)
    diff.js("document.querySelector('.rv-toggle[data-h=\"1\"]').click();")
    diff.until("diffview.stats()", lambda s: s["hidden"] == 0 and s["marks"] == 6)
    assert [24, ["lm-sign k-diag-info"]] in diff.probe(MARKED)  # an unknown kind
    diff.js("document.querySelector('.rv-toggle[data-h=\"1\"]').click();")
    diff.until("diffview.stats()", lambda s: s["hidden"] == 17 and s["marks"] == 5)


def test_line_marks_follow_the_scroll_and_the_theme(diff: DiffPage) -> None:
    msg: dict[str, Any] = {**docs.big_init(5000), "version": 1}
    hunks = [
        _marks(i, _mark("new", 1, 10**6, "uncovered")) for i in range(len(msg["doc"]["hunks"]))
    ]
    diff.init(msg | {"annotations": hunks})
    count = (
        "{all: document.querySelectorAll('.ln.add').length,"
        " marked: document.querySelectorAll('.ln.add .lm-bar').length,"
        " removed: document.querySelectorAll('.ln.del .lm').length}"
    )

    def every_added_line(c: dict[str, int]) -> bool:
        return 0 < c["all"] == c["marked"] and c["removed"] == 0

    diff.until(count, every_added_line)
    diff.js("document.getElementById('scroller').scrollTop = diffview.stats().total / 2;")
    diff.until("diffview.stats().scrollTop", lambda y: y > 0)
    diff.until(count, every_added_line)
    diff.js("document.documentElement.style.setProperty('--u3k-warning', 'rgb(1, 2, 3)');")
    color = "getComputedStyle(document.querySelector('.lm-bar')).backgroundColor"
    diff.until(color, lambda c: c == "rgb(1, 2, 3)")


# -- the minimap (minimap.js) -------------------------------------------------------------
MM_STATE = "diffview.stats().minimap"
MM_BOX = (
    "(function () { var b = document.getElementById('mm-box').getBoundingClientRect();"
    " var m = document.getElementById('mm').getBoundingClientRect();"
    " return {top: b.top - m.top, height: b.height, strip: m.height,"
    " scroll: document.getElementById('scroller').scrollTop}; })()"
)
# the canvas colour at a strip position (device pixels): [r, g, b, a]
MM_PIXEL = (
    "(function (f) { var c = document.getElementById('mm-cv'); var x = Math.floor(c.width * 0.25);"
    " var y = Math.floor(c.height * f); return Array.from(c.getContext('2d')"
    ".getImageData(x, y, 1, 1).data); })"
)
POINTER = """
function __pointer(el, type, y) {
  var r = el.getBoundingClientRect();
  // a real pointer reports the pressed button in `buttons` until the release
  el.dispatchEvent(new PointerEvent(type, {bubbles: true, cancelable: true, button: 0,
    buttons: type === 'pointerup' ? 0 : 1, pointerId: 1, clientX: r.left + 10,
    clientY: r.top + y}));
}
"""


def test_minimap_shows_for_a_long_diff_and_follows_the_scroll(diff: DiffPage) -> None:
    diff.init(docs.big_init(5000) | {"version": 1, "minimap": True})
    diff.until(MM_STATE, lambda s: s["shown"] and s["height"] > 0)
    assert diff.probe("document.getElementById('mm').hidden") is False
    box = diff.until(MM_BOX, lambda b: b["height"] > 0)
    assert box["top"] == 0 and box["height"] < box["strip"]
    diff.js("document.getElementById('scroller').scrollTop = diffview.stats().total / 2;")
    moved = diff.until(MM_BOX, lambda b: b["top"] > box["strip"] / 4)
    assert moved["top"] + moved["height"] <= moved["strip"] + 1
    # the strip is not a tab stop and hides from assistive technology
    assert diff.probe("document.getElementById('mm').getAttribute('aria-hidden')") == "true"
    assert diff.probe("document.getElementById('mm').tabIndex") == -1


def test_minimap_box_follows_the_scroll_without_animation_frames(diff: DiffPage) -> None:
    """A page that is not on screen may get no animation frames: the box moves anyway. Both
    places are visited before, so no newly measured row draws the strip (and the box) again."""
    diff.init(docs.big_init(5000) | {"version": 1, "minimap": True})
    diff.until(MM_STATE, lambda s: s["shown"] and s["height"] > 0)
    go = "document.getElementById('scroller').scrollTop = diffview.stats().total * {};"
    for part in (0.75, 0.25, 0.75, 0.25):
        diff.js(go.format(part))
        diff.until(MM_BOX, lambda b, p=part: abs(b["top"] / b["strip"] - p) < 0.05)
        pump(lambda: False, timeout=0.4)  # the debounced draw is over
    diff.js("window.requestAnimationFrame = function () { return 1; };" + go.format(0.75))
    diff.until(MM_BOX, lambda b: abs(b["top"] / b["strip"] - 0.75) < 0.05, timeout=5)


def test_minimap_click_jumps_and_drag_scrolls(diff: DiffPage) -> None:
    diff.init(docs.big_init(5000) | {"version": 1, "minimap": True})
    diff.until(MM_STATE, lambda s: s["shown"] and s["height"] > 0)
    strip = diff.probe(MM_BOX)["strip"]
    diff.js(
        POINTER + "var m = document.getElementById('mm');"
        f" __pointer(m, 'pointerdown', {strip * 0.75}); __pointer(m, 'pointerup', {strip * 0.75});"
    )
    stats = diff.until("diffview.stats()", lambda s: s["scrollTop"] > 0)
    assert 0.6 < stats["scrollTop"] / stats["total"] < 0.85
    # the click did not move the cursor; the page keeps (gets) the keyboard focus
    assert stats["cursor"] == -1
    assert diff.probe("document.activeElement.id") == "scroller"
    # a drag follows the pointer and stops at the button release
    diff.js(
        POINTER + "var m = document.getElementById('mm');"
        f" __pointer(m, 'pointerdown', {strip * 0.1}); __pointer(m, 'pointermove', {strip * 0.3});"
        f" __pointer(m, 'pointerup', {strip * 0.3}); __pointer(m, 'pointermove', {strip * 0.9});"
    )
    after = diff.until("diffview.stats()", lambda s: 0.1 < s["scrollTop"] / s["total"] < 0.4)
    assert after["scrollTop"] < stats["scrollTop"]
    # the wheel over the strip scrolls the page
    before = diff.probe("diffview.stats().scrollTop")
    diff.js(
        "document.getElementById('mm').dispatchEvent(new WheelEvent('wheel',"
        " {bubbles: true, cancelable: true, deltaY: 300, deltaMode: 0}));"
    )
    diff.until("diffview.stats().scrollTop", lambda y: y > before)


# pixels of the strip: per canvas row whether the middle column / the right edge is inked
MM_COLUMNS = (
    "(function () { var c = document.getElementById('mm-cv'); var ctx = c.getContext('2d');"
    " var mid = ctx.getImageData(Math.floor(c.width / 2) - 1, 0, 1, c.height).data;"
    " var edge = ctx.getImageData(c.width - 2, 0, 1, c.height).data; var out = [];"
    " for (var y = 0; y < c.height; y++) out.push([mid[y * 4 + 3] > 0, edge[y * 4 + 3] > 0,"
    " edge[y * 4], edge[y * 4 + 1], edge[y * 4 + 2]]); return out; })()"
)


def test_minimap_draws_added_and_removed_lines_and_marks(diff: DiffPage) -> None:
    msg = docs.big_init(5000) | {"version": 1, "minimap": True}
    diff.init(msg)
    diff.until(MM_STATE, lambda s: s["shown"] and s["height"] > 0)
    # somewhere on the left half of the strip there are green (added) and red (removed) pixels
    scan = (
        "(function () { var c = document.getElementById('mm-cv'); var d = c.getContext('2d')"
        ".getImageData(0, 0, Math.floor(c.width / 2), c.height).data; var g = 0, r = 0;"
        " for (var i = 0; i < d.length; i += 4) { if (!d[i + 3]) continue;"
        " if (d[i + 1] > d[i]) g++; else if (d[i] > d[i + 1]) r++; }"
        " return {green: g, red: r}; })()"
    )
    colours = diff.until(scan, lambda c: c["green"] > 0 and c["red"] > 0)
    assert colours["green"] > 0 and colours["red"] > 0
    # unified runs fill the whole width, so only a canvas row inked at the right edge but not in
    # the middle can be a mark: there are none without marks ...
    only_edge = lambda cols: [c for c in cols if c[1] and not c[0]]  # noqa: E731
    assert only_edge(diff.probe(MM_COLUMNS)) == []
    # ... and, with an error mark on context lines, such rows come in the error colour
    hunks = [
        _marks(i, _mark("new", 1, 10**6, "diag-error")) for i in range(len(msg["doc"]["hunks"]))
    ]
    diff.send({"op": "annotations", "version": 1, "hunks": hunks})
    diff.until(MM_COLUMNS, lambda cols: len(only_edge(cols)) > 0)
    expected = diff.probe(
        "(function () { var c = document.createElement('canvas').getContext('2d');"
        " c.fillStyle = getComputedStyle(document.documentElement).getPropertyValue('--dv-error')"
        " || '#f14c4c'; c.fillRect(0, 0, 1, 1); return Array.from(c.getImageData(0, 0, 1, 1).data)"
        ".slice(0, 3); })()"
    )
    rows = only_edge(diff.probe(MM_COLUMNS))
    # colours may differ a little between two canvases (alpha rounding, colour management)
    assert all(abs(a - b) <= 16 for a, b in zip(rows[0][2:5], expected, strict=True))


HASH = (
    "(function () { var c = document.getElementById('mm-cv'); var d = c.getContext('2d')"
    ".getImageData(0, 0, c.width, c.height).data; var h = 0;"
    " for (var i = 0; i < d.length; i++) h = (h * 31 + d[i] + i) % 1000003; return h; })()"
)


def test_minimap_follows_layout_folds_and_marks_changes(diff: DiffPage) -> None:
    diff.init(docs.big_init(5000) | {"version": 1, "minimap": True})
    diff.until(MM_STATE, lambda s: s["shown"] and s["height"] > 0)
    unified = diff.until(HASH, lambda h: h != 0)
    # split view draws the removed lines on the left half and the added ones on the right
    diff.send({"op": "layout", "layout": "split"})
    diff.until("diffview.stats().layout", lambda v: v == "split")
    split = diff.until(HASH, lambda h: h not in (0, unified))
    # a folded hunk takes its lines out of the strip: the page gets shorter, the box taller
    box = diff.probe(MM_BOX)["height"]
    total = diff.stats()["total"]
    fold = _marks(0, collapsed="cosmetic: lines folded away")
    diff.send({"op": "annotations", "version": 1, "hunks": [fold]})
    diff.until("diffview.stats()", lambda s: s["hidden"] > 0 and s["total"] < total)
    diff.until(HASH, lambda h: h not in (0, split))
    assert diff.probe(MM_BOX)["height"] >= box
    # marks change the picture too (on a hunk that is not folded: a folded one shows no lines)
    folded = diff.probe(HASH)
    marks = _marks(1, _mark("new", 1, 10**6, "diag-error"))
    diff.send({"op": "annotations", "version": 1, "hunks": [fold, marks]})
    diff.until(HASH, lambda h: h not in (0, folded))


def test_minimap_is_hidden_when_the_page_does_not_scroll(diff: DiffPage) -> None:
    diff.frame.SetSize((1100, 1600))  # tall enough for the whole small diff, whatever the font
    diff.init(docs.small_init() | {"version": 1, "minimap": True})
    fits = (
        "document.getElementById('scroller').scrollHeight"
        " <= document.getElementById('scroller').clientHeight"
    )
    diff.until(fits, lambda v: v is True)
    diff.until(MM_STATE, lambda s: s["on"] and not s["shown"])
    assert diff.probe("document.getElementById('mm').hidden") is True
    # a long diff brings it, a short one takes it away again
    diff.init(docs.big_init(5000) | {"version": 2, "minimap": True})
    diff.until(MM_STATE, lambda s: s["shown"])
    diff.init(docs.small_init() | {"version": 3, "minimap": True})
    diff.until(MM_STATE, lambda s: not s["shown"])


def test_minimap_setting_off_hides_the_strip_and_back_on_live(diff: DiffPage) -> None:
    diff.init(docs.big_init(5000) | {"version": 1, "minimap": False})
    diff.until(MM_STATE, lambda s: not s["on"] and not s["shown"])
    assert diff.probe("document.getElementById('mm').hidden") is True
    diff.send({"op": "minimap", "value": True})
    diff.until(MM_STATE, lambda s: s["on"] and s["shown"])
    diff.send({"op": "minimap", "value": False})
    diff.until(MM_STATE, lambda s: not s["on"] and not s["shown"])
    assert diff.probe("document.getElementById('mm').hidden") is True


def test_minimap_leaves_the_page_keys_and_find_alone(diff: DiffPage) -> None:
    diff.init(docs.big_init(5000) | {"version": 1, "minimap": True})
    diff.until(MM_STATE, lambda s: s["shown"])
    diff.js(MOUSE + "__key(null, 'ArrowDown'); __key(null, 'ArrowDown');")
    diff.until("diffview.stats().cursor", lambda c: c >= 1)
    diff.send({"op": "find", "action": "show"})
    diff.until("document.activeElement.id", lambda v: v == "find-q")
    diff.js(
        "var q = document.getElementById('find-q'); q.value = 'extra_4640';"
        " q.dispatchEvent(new Event('input', {bubbles: true}));"
    )
    diff.until("diffview.stats().find", lambda f: f["matches"] == 1 and f["marks"] >= 1)
    # the find bar sits left of the strip, and the strip is still there and up to date
    right = diff.probe(
        "[document.getElementById('find').getBoundingClientRect().right,"
        " document.getElementById('mm').getBoundingClientRect().left]"
    )
    assert right[0] <= right[1]
    diff.until(MM_STATE, lambda s: s["shown"])
    # Escape closes the bar and gives the focus back to the page
    diff.js(MOUSE + "__key(document.getElementById('find-q'), 'Escape');")
    diff.until("diffview.stats().find.open", lambda v: v is False)
    diff.until("document.activeElement.id", lambda v: v == "scroller")
