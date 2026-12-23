"""Ctrl+click in the editor (ui/editor/ctrl_click.py, ``editor.ctrl_click``): real mouse
events through the view's handlers, a fake definition provider behind ``lsp.goto_definition``."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import wx
import wx.stc as stc

from tests.ui.conftest import pump, wait_project
from untitled3000 import api
from untitled3000.ui.editor.ctrl_click import LINK_INDICATOR, ctrl_click_mode

SOURCE = "def greet():\n    return 1\n\n\nvalue = greet()\nother = 2\n\n"


class FakeRuntime:
    name = "fake-defs"
    stopped = False

    def view(self, ed: Any) -> Any:
        return ed


@pytest.fixture
def project(u3k: Any, tmp_path: Path) -> Path:
    root = tmp_path / "proj"
    root.mkdir()
    (root / "app.py").write_text(SOURCE, encoding="utf-8")
    (root / "defs.py").write_text("# targets\nclass One:\n    pass\n", encoding="utf-8")
    u3k.open_folder(root)
    wait_project(u3k)
    return root.resolve()


@pytest.fixture
def asked(u3k: Any, project: Path) -> list[int]:
    """A definition provider for every .py file: answers one place in defs.py."""
    calls: list[int] = []

    def provider(view: Any, pos: int) -> api.Location:
        calls.append(pos)
        return api.Location(project / "defs.py", 1, 6)

    u3k.app.plugins.provider_hub.add(
        FakeRuntime(), "definition", provider, syntaxes=None, globs=["*.py"], timeout=5.0
    )
    return calls


def _open(frame: Any, root: Path, mode: str | None) -> Any:
    p = root / "app.py"
    frame.open_file(p)
    assert pump(lambda: frame.active_view() is not None and frame.active_view().buffer.path == p)
    view = frame.active_view()
    if mode is not None:
        view.overrides["editor.ctrl_click"] = mode
    return view


def _offset(view: Any, needle: str, at: int = 1) -> int:
    text = view.GetText()
    return len(text[: text.index(needle) + at].encode("utf-8"))


def _point(view: Any, offset: int) -> wx.Point:
    pt = view.PointFromPosition(offset)
    return wx.Point(pt.x + 2, pt.y + view.TextHeight(0) // 2)


def _mouse(view: Any, kind: int, pt: wx.Point, *, ctrl: bool = True, alt: bool = False) -> None:
    evt = wx.MouseEvent(kind)
    evt.SetEventObject(view)
    evt.SetId(view.GetId())
    evt.SetPosition(pt)
    evt.SetControlDown(ctrl)
    evt.SetRawControlDown(ctrl)
    evt.SetAltDown(alt)
    evt.SetLeftDown(kind == wx.wxEVT_LEFT_DOWN)
    view.GetEventHandler().ProcessEvent(evt)


def _click(view: Any, offset: int, *, ctrl: bool = True, alt: bool = False) -> None:
    pt = _point(view, offset)
    _mouse(view, wx.wxEVT_LEFT_DOWN, pt, ctrl=ctrl, alt=alt)
    _mouse(view, wx.wxEVT_LEFT_UP, pt, ctrl=ctrl, alt=alt)


def _underlined(view: Any) -> list[int]:
    return [i for i in range(view.GetLength()) if view.IndicatorValueAt(LINK_INDICATOR, i)]


def _arrived(frame: Any, root: Path) -> None:
    p = root / "defs.py"
    assert pump(
        lambda: frame.active_view() is not None and frame.active_view().buffer.path == p,
        timeout=10.0,
    ), frame.GetStatusBar().GetStatusText()


def test_setting_values(u3k: Any, project: Path) -> None:
    view = _open(u3k, project, None)
    assert ctrl_click_mode(view) == "add_caret"
    view.overrides["editor.ctrl_click"] = "definition"
    assert ctrl_click_mode(view) == "definition"
    view.overrides["editor.ctrl_click"] = "nonsense"
    assert ctrl_click_mode(view) == "add_caret"


def test_ctrl_click_goes_to_the_definition(u3k: Any, project: Path, asked: list[int]) -> None:
    view = _open(u3k, project, "definition")
    view.GotoPos(0)
    _click(view, _offset(view, "= greet()", 4))
    _arrived(u3k, project)
    assert len(asked) == 1
    assert view.GetSelections() == 1
    assert u3k.active_view().GetCurrentLine() == 1


def test_ctrl_click_on_whitespace_does_nothing_harmful(
    u3k: Any, project: Path, asked: list[int]
) -> None:
    view = _open(u3k, project, "definition")
    view.GotoPos(0)
    _click(view, view.PositionFromLine(2))  # the empty line
    pump(lambda: False, timeout=0.3)
    assert u3k.active_view() is view
    assert view.GetSelections() == 1
    assert not view.HasCapture()


def test_ctrl_alt_click_adds_a_caret(u3k: Any, project: Path, asked: list[int]) -> None:
    view = _open(u3k, project, "definition")
    view.GotoPos(0)
    _click(view, _offset(view, "other", 2), alt=True)
    pump(lambda: False, timeout=0.2)
    assert view.GetSelections() == 2
    assert asked == []
    assert u3k.active_view() is view


def test_add_caret_is_unchanged(u3k: Any, project: Path, asked: list[int]) -> None:
    view = _open(u3k, project, "add_caret")
    view.GotoPos(0)
    _click(view, _offset(view, "= greet()", 4))
    pump(lambda: False, timeout=0.2)
    assert view.GetSelections() == 2
    assert asked == []
    # no underline either
    _mouse(view, wx.wxEVT_MOTION, _point(view, _offset(view, "= greet()", 4)))
    assert _underlined(view) == []


def test_ctrl_drag_still_selects_a_range(u3k: Any, project: Path, asked: list[int]) -> None:
    view = _open(u3k, project, "definition")
    view.GotoPos(0)
    a = _offset(view, "other", 0)
    p0, p1 = _point(view, a), _point(view, a + 4)
    _mouse(view, wx.wxEVT_LEFT_DOWN, p0)
    move = wx.MouseEvent(wx.wxEVT_MOTION)
    move.SetEventObject(view)
    move.SetPosition(p1)
    move.SetControlDown(True)
    move.SetLeftDown(True)
    view.GetEventHandler().ProcessEvent(move)
    _mouse(view, wx.wxEVT_LEFT_UP, p1)
    pump(lambda: False, timeout=0.2)
    assert view.GetSelections() == 2
    assert view.GetSelectionNStart(1) == a
    assert view.GetSelectionNEnd(1) == a + 4
    assert asked == []
    assert not view.HasCapture()


def test_underline_appears_and_goes_away(u3k: Any, project: Path, asked: list[int]) -> None:
    view = _open(u3k, project, "definition")
    a = _offset(view, "= greet()", 2)
    _mouse(view, wx.wxEVT_MOTION, _point(view, a + 3))
    assert _underlined(view) == list(range(a, a + len("greet")))
    assert asked == []  # hovering never asks a provider
    # onto whitespace: gone
    _mouse(view, wx.wxEVT_MOTION, _point(view, _offset(view, "= greet()", 1)))
    assert _underlined(view) == []
    # back on the name, then Ctrl released
    _mouse(view, wx.wxEVT_MOTION, _point(view, a + 3))
    assert _underlined(view)
    key = wx.KeyEvent(wx.wxEVT_KEY_UP)
    key.SetEventObject(view)
    key.m_keyCode = wx.WXK_CONTROL  # pyright: ignore[reportAttributeAccessIssue]
    view.GetEventHandler().ProcessEvent(key)
    assert _underlined(view) == []
    assert view.GetSTCCursor() == stc.STC_CURSORNORMAL
    # the mouse leaves
    _mouse(view, wx.wxEVT_MOTION, _point(view, a + 3))
    assert _underlined(view)
    leave = wx.MouseEvent(wx.wxEVT_LEAVE_WINDOW)
    leave.SetEventObject(view)
    view.GetEventHandler().ProcessEvent(leave)
    assert _underlined(view) == []


def test_motion_without_ctrl_underlines_nothing(u3k: Any, project: Path) -> None:
    view = _open(u3k, project, "definition")
    _mouse(view, wx.wxEVT_MOTION, _point(view, _offset(view, "= greet()", 4)), ctrl=False)
    assert _underlined(view) == []


def test_punctuation_and_the_space_next_to_a_name_are_no_name(
    u3k: Any, project: Path, asked: list[int]
) -> None:
    view = _open(u3k, project, "definition")
    view.GotoPos(0)
    paren = _offset(view, "greet()", 5)  # the "("
    space = _offset(view, "= greet()", 1)  # the space before the name
    for off in (paren, space):
        # the left half of the character: the nearest boundary is the name's edge
        pt = view.PointFromPosition(off)
        pt = wx.Point(pt.x + 1, pt.y + view.TextHeight(0) // 2)
        _mouse(view, wx.wxEVT_MOTION, pt)
        assert _underlined(view) == []
        _mouse(view, wx.wxEVT_LEFT_DOWN, pt)
        _mouse(view, wx.wxEVT_LEFT_UP, pt)
    pump(lambda: False, timeout=0.3)
    assert asked == []
    assert u3k.active_view() is view


def test_underline_shows_and_clear_removes_it(u3k: Any, project: Path) -> None:
    view = _open(u3k, project, "definition")
    a = _offset(view, "= greet()", 2)
    view.ctrl_click._underline_at(_point(view, a + 1))
    assert _underlined(view)
    view.ctrl_click.clear()
    assert _underlined(view) == []


def test_a_settings_change_takes_effect_at_once(u3k: Any, project: Path) -> None:
    view = _open(u3k, project, "definition")
    a = _offset(view, "= greet()", 2)
    _mouse(view, wx.wxEVT_MOTION, _point(view, a + 1))
    assert _underlined(view)
    view.overrides["editor.ctrl_click"] = "add_caret"
    _mouse(view, wx.wxEVT_MOTION, _point(view, a + 1))
    assert _underlined(view) == []
    view.GotoPos(0)
    _click(view, a + 1)
    assert view.GetSelections() == 2


def test_an_unwired_view_keeps_add_caret(u3k: Any, project: Path) -> None:
    view = _open(u3k, project, "definition")
    view.on_goto_definition = None  # as a view the window did not wire
    a = _offset(view, "= greet()", 2)
    _mouse(view, wx.wxEVT_MOTION, _point(view, a + 1))
    assert _underlined(view) == []
    view.GotoPos(0)
    _click(view, a + 1)
    assert view.GetSelections() == 2


def test_ctrl_alt_click_on_a_caret_adds_no_duplicate(
    u3k: Any, project: Path, asked: list[int]
) -> None:
    view = _open(u3k, project, "definition")
    off = _offset(view, "other", 2)
    view.GotoPos(0)
    _click(view, off, alt=True)
    assert view.GetSelections() == 2
    _click(view, off, alt=True)  # on the caret just added
    assert view.GetSelections() == 1
    _click(view, view.PositionFromLine(0), alt=True)  # on the only caret
    assert view.GetSelections() == 1


def test_losing_the_focus_clears_the_underline(u3k: Any, project: Path) -> None:
    view = _open(u3k, project, "definition")
    a = _offset(view, "= greet()", 2)
    _mouse(view, wx.wxEVT_MOTION, _point(view, a + 1))
    assert _underlined(view)
    evt = wx.FocusEvent(wx.wxEVT_KILL_FOCUS)
    evt.SetEventObject(view)
    view.GetEventHandler().ProcessEvent(evt)
    assert _underlined(view) == []
    _mouse(view, wx.wxEVT_MOTION, _point(view, a + 1))
    lost = wx.MouseCaptureLostEvent(view.GetId())
    lost.SetEventObject(view)
    view.GetEventHandler().ProcessEvent(lost)
    assert _underlined(view) == []


def test_a_fast_second_ctrl_click_is_swallowed(u3k: Any, project: Path, asked: list[int]) -> None:
    view = _open(u3k, project, "definition")
    view.GotoPos(0)
    pt = _point(view, _offset(view, "= greet()", 4))
    _mouse(view, wx.wxEVT_LEFT_DCLICK, pt)
    pump(lambda: False, timeout=0.2)
    assert view.GetSelections() == 1
    assert view.GetSelectionStart() == view.GetSelectionEnd() == 0
    assert asked == []


def test_a_huge_line_is_not_scanned(u3k: Any, project: Path) -> None:
    view = _open(u3k, project, "definition")
    view.SetText("x" * 30_000)
    _mouse(view, wx.wxEVT_MOTION, _point(view, 5))
    assert _underlined(view) == []
