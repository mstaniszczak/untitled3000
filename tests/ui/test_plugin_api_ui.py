"""Plugin API 1.1.0 additions in the real editor, through a plugin's runtime (the built-in
``line_tools`` plugin's ``ctx``): context keys (``ctx.set_context``), status bar fields
(``ctx.status_field``), the caret (``View.set_caret``), undo groups (``View.begin_undo_group``),
the typed-text hook (``ctx.on_text_input``), scrolling (``View.scroll_to_line`` …).

The fixture plugin using all of them through its manifest (key bindings gated by its own
context keys): ``test_plugin_modal.py``."""

from __future__ import annotations

import sys
from typing import Any

import pytest

from tests.ui.conftest import pump


@pytest.fixture
def host(u3k: Any) -> Any:
    h = u3k.app.plugins
    h.start(defer=False)
    yield h
    h.shutdown()
    for mod in [m for m in sys.modules if m.startswith("u3k_plugins")]:
        del sys.modules[mod]


@pytest.fixture
def rt(host: Any) -> Any:
    """The ``ctx`` of an active plugin (``line_tools``)."""
    assert host.activate("line_tools")
    return host.records["line_tools"].runtime


# -- context keys --------------------------------------------------------------------------------
def test_set_context_global_and_per_view(host: Any, rt: Any, u3k: Any) -> None:
    a, b = u3k.new_file(), u3k.new_file()
    rt.set_context("line_tools.on", True)
    rt.set_context("line_tools.mode", "insert", view=rt.view(a))
    rt.set_context("line_tools.mode", "normal", view=rt.view(b))
    keys = host.ui.context_keys
    assert keys(u3k, a) == {"line_tools.on": True, "line_tools.mode": "insert"}
    assert keys(u3k, b) == {"line_tools.on": True, "line_tools.mode": "normal"}
    # the focus outside the editors: the active tab's values
    assert keys(u3k, None)["line_tools.mode"] == ("normal" if u3k.active_view() is b else "insert")
    assert u3k.context_keys()["line_tools.on"] is True  # merged into the window's keys
    rt.set_context("line_tools.on", None)
    assert "line_tools.on" not in keys(u3k, a)
    # closing a tab forgets its values
    bid = b.buffer.id
    assert u3k.close_view(b)
    assert pump(lambda: "line_tools.mode" not in host.ui.context.keys(bid))
    assert keys(u3k, a)["line_tools.mode"] == "insert"


def test_set_context_rejects_foreign_keys_and_values(rt: Any, u3k: Any) -> None:
    with pytest.raises(ValueError, match=r"must start with 'line_tools.'"):
        rt.set_context("vim.mode", "normal")
    with pytest.raises(ValueError):
        rt.set_context("line_tools", True)
    with pytest.raises(ValueError, match="value"):
        rt.set_context("line_tools.modes", ["a"])
    with pytest.raises(TypeError):
        rt.set_context("line_tools.mode", "x", view=u3k.new_file())  # not an api.View


def test_context_keys_go_when_the_plugin_stops(host: Any, rt: Any, u3k: Any) -> None:
    ed = u3k.new_file()
    rt.set_context("line_tools.on", True)
    rt.set_context("line_tools.mode", "insert", view=rt.view(ed))
    host.deactivate("line_tools")
    assert host.ui.context_keys(u3k, ed) == {}
    assert not host.ui.context
    rt.set_context("line_tools.on", True)  # a stopped runtime is ignored
    assert not host.ui.context


# -- status bar fields ---------------------------------------------------------------------------
def _spec(frame: Any, key: str) -> Any:
    return next(f for f in frame.ext.status.fields if f.name == key)


def test_status_field_shows_text_with_its_width_and_order(host: Any, rt: Any, u3k: Any) -> None:
    bar = u3k.ext.status
    field = rt.status_field("mode", width=170, order=5)
    key = "plugin:line_tools.mode"
    assert field.name == "mode" and field.text == ""
    assert bar.index(key) == bar.fixed  # order 5: before every subsystem field (10+)
    field.set("NORMAL")
    assert field.text == "NORMAL"
    assert u3k.status.GetStatusText(bar.index(key)) == "NORMAL"
    assert bar.widths()[bar.index(key) - bar.fixed] == 170
    # collapse_when_empty: no room until it has text
    cmd = rt.status_field("cmd", width=300, order=6, collapse_when_empty=True)
    ckey = "plugin:line_tools.cmd"
    assert bar.widths()[bar.index(ckey) - bar.fixed] == 0
    cmd.set(":w")
    assert bar.widths()[bar.index(ckey) - bar.fixed] == 300
    assert u3k.status.GetStatusText(bar.index(ckey)) == ":w"
    with pytest.raises(ValueError, match="exists already"):
        rt.status_field("mode")
    with pytest.raises(ValueError):
        rt.status_field("bad name")
    with pytest.raises(TypeError):
        field.set(3)  # type: ignore[arg-type]
    # dispose: gone; the plugin stopping removes the rest
    field.dispose()
    field.dispose()
    with pytest.raises(KeyError):
        bar.index(key)
    assert rt.status_field("mode").name == "mode"  # the name is free again
    host.deactivate("line_tools")
    assert not any(f.name.startswith("plugin:line_tools.") for f in bar.fields)
    assert not host.ui.fields


def test_status_field_click_and_menu_run_guarded(host: Any, rt: Any, u3k: Any) -> None:
    clicks: list[str] = []
    rt.status_field("a", on_click=lambda: clicks.append("a"))
    rt.status_field("b", menu=lambda: [("Sort Lines", "line_tools.sort_lines")])
    rt.status_field("c", on_click=lambda: 1 / 0)
    with pytest.raises(ValueError):
        rt.status_field("d", on_click=lambda: None, menu=lambda: [])
    _spec(u3k, "plugin:line_tools.a").on_click(None)
    assert clicks == ["a"]
    assert _spec(u3k, "plugin:line_tools.b").menu() == [("Sort Lines", "line_tools.sort_lines")]
    _spec(u3k, "plugin:line_tools.c").on_click(None)  # the error goes to the Plugins log
    assert any("status field c click failed" in e.message for e in host.log.entries)


def test_status_field_in_every_window(host: Any, rt: Any, u3k: Any) -> None:
    from tests.ui.conftest import new_window

    field = rt.status_field("mode", width=120)
    field.set("NORMAL")
    w2 = new_window(u3k.app)  # opened later: gets the field with the last text
    key = "plugin:line_tools.mode"
    assert w2.status.GetStatusText(w2.ext.status.index(key)) == "NORMAL"
    from untitled3000.ui.plugins.wx_api import WxWindow

    field.set("INSERT", window=WxWindow(w2, rt))  # only there
    assert w2.status.GetStatusText(w2.ext.status.index(key)) == "INSERT"
    assert u3k.status.GetStatusText(u3k.ext.status.index(key)) == "NORMAL"
    field.set("VISUAL")
    assert w2.status.GetStatusText(w2.ext.status.index(key)) == "VISUAL"
    assert u3k.status.GetStatusText(u3k.ext.status.index(key)) == "VISUAL"
    field.dispose()
    with pytest.raises(KeyError):
        w2.ext.status.index(key)


# -- caret -------------------------------------------------------------------------------------
def test_set_caret_block_and_overtype_restored_when_the_plugin_stops(
    host: Any, rt: Any, u3k: Any
) -> None:
    import wx.stc as stc

    a, b = u3k.new_file(), u3k.new_file()
    assert a.GetCaretStyle() & 0xF == stc.STC_CARETSTYLE_LINE and not a.GetOvertype()
    rt.view(a).set_caret("block")
    assert a.GetCaretStyle() & 0xF == stc.STC_CARETSTYLE_BLOCK
    assert b.GetCaretStyle() & 0xF == stc.STC_CARETSTYLE_LINE  # per view
    rt.view(a).set_caret(overtype=True)  # the style stays
    assert a.GetOvertype() and a.GetCaretStyle() & 0xF == stc.STC_CARETSTYLE_BLOCK
    rt.view(b).set_caret("line", overtype=False)
    rt.view(a).set_caret("line")
    assert a.GetCaretStyle() & 0xF == stc.STC_CARETSTYLE_LINE
    rt.view(a).set_caret("block")
    with pytest.raises(ValueError):
        rt.view(a).set_caret("underline")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        rt.view(a).set_caret(overtype=1)  # type: ignore[arg-type]
    host.deactivate("line_tools")
    assert a.GetCaretStyle() & 0xF == stc.STC_CARETSTYLE_LINE and not a.GetOvertype()
    assert b.GetCaretStyle() & 0xF == stc.STC_CARETSTYLE_LINE and not b.GetOvertype()


# -- View.apply_edits (API 1.8.0) --------------------------------------------------------------
def test_apply_edits_one_undo_step_and_selections_follow(rt: Any, u3k: Any) -> None:
    ed = u3k.new_file()
    old = "zażółć\nb\nc\n"
    ed.SetText(old)
    ed.EmptyUndoBuffer()
    view = rt.view(ed)
    n = len("zażółć\n")  # characters
    # out of order, in characters; the caret at the end of "b" sits at the end of an edit
    ed.set_selections([(len("zażółć\nb".encode()),) * 2])
    view.apply_edits([(n + 2, n + 3, "CC"), (0, 3, "ZA"), (n + 1, n + 1, "-")])
    assert ed.GetText() == "ZAółć\nb-\nCC\n"
    assert [(r.a, r.b) for r in view.selections()] == [(8, 8)]  # after the insertion
    ed.Undo()
    assert ed.GetText() == old and not ed.CanUndo()


def test_apply_edits_refuses_overlaps_and_changes_nothing(rt: Any, u3k: Any) -> None:
    ed = u3k.new_file()
    ed.SetText("abcdef")
    ed.EmptyUndoBuffer()
    with pytest.raises(ValueError):
        rt.view(ed).apply_edits([(0, 4, "x"), (2, 5, "y")])
    assert ed.GetText() == "abcdef" and not ed.CanUndo()


def test_apply_edits_explicit_selections_are_in_the_new_text(rt: Any, u3k: Any) -> None:
    ed = u3k.new_file()
    ed.SetText("ażb\nc")
    view = rt.view(ed)
    view.apply_edits([(0, 3, "xxxxx")], selections=[(0, 5), (6, 7)])
    assert ed.GetText() == "xxxxx\nc"
    assert [ed.GetTextRange(a, c) for a, c in ed.selections()] == ["xxxxx", "c"]


def test_apply_edits_caret_inside_a_replaced_range_goes_to_its_end(rt: Any, u3k: Any) -> None:
    ed = u3k.new_file()
    ed.SetText("c\nb\na")
    view = rt.view(ed)
    ed.set_selections([(2, 2)])
    view.apply_edits([(0, 5, "a\nb\nc!")])
    assert ed.GetCurrentPos() == len("a\nb\nc!")


@pytest.mark.parametrize(
    ("edits", "error"),
    [
        ([(0.0, 1, "x")], TypeError),
        ([(True, 1, "x")], TypeError),
        ([(0, "1", "x")], TypeError),
        ([(0, 1, b"x")], TypeError),
        ([(2, 1, "x")], ValueError),
        ([(-1, 1, "x")], ValueError),
        ([(0, 7, "x")], ValueError),
        ([(0, 1, "x"), (9, 9, "y")], ValueError),
    ],
)
def test_apply_edits_validates_before_changing_anything(
    rt: Any, u3k: Any, edits: list, error: type[Exception]
) -> None:
    ed = u3k.new_file()
    ed.SetText("ażbcd\n")  # 6 characters
    ed.EmptyUndoBuffer()
    ed.set_selections([(1, 3), (4, 4)])
    before = ed.selections()
    with pytest.raises(error):
        rt.view(ed).apply_edits(edits)
    assert ed.GetText() == "ażbcd\n" and not ed.CanUndo()
    assert ed.selections() == before


def test_apply_edits_validates_selections_against_the_new_text(rt: Any, u3k: Any) -> None:
    ed = u3k.new_file()
    ed.SetText("abc")
    ed.EmptyUndoBuffer()
    view = rt.view(ed)
    for bad, error in [([(0, 9)], ValueError), ([(True, 1)], TypeError), ([], ValueError)]:
        with pytest.raises(error):
            view.apply_edits([(0, 1, "xy")], selections=bad)
        assert ed.GetText() == "abc" and not ed.CanUndo()
    view.apply_edits([(0, 1, "xy")], selections=[(0, 4)])  # the new text has 4 characters
    assert ed.GetText() == "xybc"


def test_apply_edits_takes_a_generator_and_nothing_to_do_is_a_no_op(rt: Any, u3k: Any) -> None:
    ed = u3k.new_file()
    ed.SetText("abc")
    ed.EmptyUndoBuffer()
    ed.set_selections([(2, 1), (3, 3)])
    view = rt.view(ed)
    before = ed.selections()
    view.apply_edits(iter(()))
    assert ed.selections() == before and not ed.CanUndo()
    view.apply_edits((a, a + 1, c.upper()) for a, c in [(0, "a"), (2, "c")])
    assert ed.GetText() == "AbC"


# -- undo groups -------------------------------------------------------------------------------
def test_undo_group_spans_events_and_nests(rt: Any, u3k: Any) -> None:
    ed = u3k.new_file()
    ed.SetText("x")
    ed.EmptyUndoBuffer()
    view = rt.view(ed)
    group = view.begin_undo_group()
    view.insert(1, "a")  # separate edits, as if typed key by key
    ed.InsertText(ed.GetLength(), "b")
    with view.edit():  # nested
        view.insert(0, "<")
        view.insert(view.length(), ">")
    assert pump(lambda: False, timeout=0.05) is False  # events in between change nothing
    ed.InsertText(ed.GetLength(), "c")
    group.dispose()
    group.dispose()  # once only
    ed.InsertText(ed.GetLength(), "!")  # after the group: a step of its own
    assert ed.GetText() == "<xab>c!"
    ed.Undo()
    assert ed.GetText() == "<xab>c"
    ed.Undo()  # the whole group at once
    assert ed.GetText() == "x" and not ed.CanUndo()


def test_undo_group_left_open_ends_when_the_plugin_stops(host: Any, rt: Any, u3k: Any) -> None:
    ed = u3k.new_file()
    ed.SetText("x")
    ed.EmptyUndoBuffer()
    rt.view(ed).begin_undo_group()
    ed.InsertText(1, "p")
    ed.InsertText(0, "q")  # not next to "p": Scintilla would not merge them on its own
    host.deactivate("line_tools")
    ed.InsertText(3, "r")  # the group is closed: this is a new step
    ed.Undo()
    assert ed.GetText() == "qxp"
    ed.Undo()
    assert ed.GetText() == "x" and not ed.CanUndo()
    assert rt.view(ed).begin_undo_group().disposed  # a stopped plugin: a no-op handle
    ed.InsertText(0, "s")
    ed.InsertText(2, "t")
    ed.Undo()
    assert ed.GetText() == "sx"  # no group was begun


# -- typed text ----------------------------------------------------------------------------------
def type_char(ed: Any, ch: str) -> None:
    """What the platform sends for a typed character no key binding took (EVT_CHAR).

    An ASCII character goes through the editor's whole EVT_CHAR chain: our handler, then
    wxSTC's ``OnChar``, which inserts it from the key code. A non-ASCII one cannot: wxSTC
    inserts it from ``GetUnicodeChar()``, and on Windows a synthetic event has no way to
    set that (``SetUnicodeKey`` sets only ``GetUnicodeKey()``; ``GetUnicodeChar()`` stays
    0, so wxSTC would insert a NUL). A real WM_CHAR fills both. So for non-ASCII text our
    handler runs on its own and, when it lets the character through (``Skip``), the text
    is inserted at the caret as wxSTC does for typing."""
    import wx

    evt = wx.KeyEvent(wx.wxEVT_CHAR)
    evt.SetUnicodeKey(ord(ch))
    evt.SetEventObject(ed)
    if ord(ch) < 128:
        evt.SetKeyCode(ord(ch))
        ed.ProcessWindowEvent(evt)
        return
    evt.SetKeyCode(wx.WXK_NONE)
    ed._on_char(evt)
    if evt.GetSkipped():
        ed.AddText(ch)


def test_text_input_hook_sees_and_consumes_typed_characters(host: Any, rt: Any, u3k: Any) -> None:
    ed = u3k.new_file()
    view = rt.view(ed)
    seen: list[tuple[int, str]] = []

    def handler(inp: Any) -> bool:
        seen.append((inp.view.id, inp.text))
        return inp.text == "ą"  # e.g. a Vim command line takes AltGr / Option letters

    rt.set_context("line_tools.mode", "normal", view=view)
    rt.on_text_input(handler, when="line_tools.mode == 'normal'")
    type_char(ed, "ą")
    assert seen == [(view.id, "ą")] and ed.GetText() == ""  # consumed: nothing inserted
    type_char(ed, "x")
    assert seen[-1] == (view.id, "x") and ed.GetText() == "x"  # not consumed: inserted
    rt.set_context("line_tools.mode", "insert", view=view)  # the when clause is false now
    type_char(ed, "ą")
    assert len(seen) == 2 and ed.GetText() == "xą"
    with pytest.raises(ValueError):
        rt.on_text_input(handler, when="line_tools.mode ==")
    with pytest.raises(TypeError):
        rt.on_text_input("not a function")  # type: ignore[arg-type]
    host.deactivate("line_tools")
    assert not host.ui.text_hooks
    type_char(ed, "ą")
    assert ed.GetText() == "xąą"


def test_text_input_hooks_run_in_order_and_errors_insert_the_text(
    host: Any, rt: Any, u3k: Any
) -> None:
    ed = u3k.new_file()
    calls: list[str] = []

    def boom(inp: Any) -> bool:
        calls.append("boom")
        raise RuntimeError("broken handler")

    def takes(inp: Any) -> bool:
        calls.append("takes")
        return True

    first = rt.on_text_input(boom)
    rt.on_text_input(takes)
    type_char(ed, "a")
    assert calls == ["boom", "takes"] and ed.GetText() == ""
    assert any("text input handler failed" in e.message for e in host.log.entries)
    first.dispose()
    type_char(ed, "\t")  # control characters are not offered
    assert calls == ["boom", "takes"]
    type_char(ed, "b")
    assert calls == ["boom", "takes", "takes"]


# -- scrolling -----------------------------------------------------------------------------------
def test_scroll_by_document_lines_and_display_rows(rt: Any, u3k: Any) -> None:
    import wx.stc as stc

    ed = u3k.new_file()
    ed.SetWrapMode(stc.STC_WRAP_NONE)
    ed.SetText("\n".join(f"line {i}" for i in range(500)))
    pump(lambda: False, timeout=0.05)  # laid out
    view = rt.view(ed)
    page = view.page_lines()
    assert 1 <= page < 150
    view.scroll_to_line(200)  # zt
    assert view.visible_lines() == (200, 200 + page - 1)
    view.scroll_to_line(200, at="center")  # zz
    assert view.visible_lines()[0] == 200 - page // 2
    view.scroll_to_line(200, at="bottom")  # zb
    first, last = view.visible_lines()
    assert last == 200 and first == 200 - page + 1
    view.scroll_lines(3)  # Ctrl-E
    assert view.visible_lines()[0] == first + 3
    view.scroll_lines(-1000)  # Ctrl-Y past the start
    assert view.visible_lines()[0] == 0
    assert ed.GetCurrentPos() == 0  # the caret never moved
    view.scroll_to_line(9999)  # clamped to the last line
    assert view.visible_lines()[0] == 499
    # a closed fold: its lines take no display rows
    ed.HideLines(10, 19)
    assert view.shift_line(5, 10) == 25
    view.scroll_to_line(0)
    assert view.visible_lines() == (0, page - 1 if page <= 10 else page + 9)
    ed.ShowLines(10, 19)
    assert view.shift_line(5, 10) == 15
    with pytest.raises(ValueError):
        view.scroll_to_line(1, at="middle")
