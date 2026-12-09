"""Ctrl+click → go to definition (ui/editor/ctrl_click.py) with no language server: the
built-in lookup (core/definitions) through ``lsp.goto_definition`` and real mouse events."""

from __future__ import annotations

from pathlib import Path

import pytest
import wx
import wx.stc as stc

from tests.ui.conftest import pump, wait_project
from untitled3000.ui.editor.ctrl_click import LINK_INDICATOR

FILES: dict[str, str] = {
    "composer.json": '{"autoload": {"psr-4": {"App\\\\": "src/"}}}\n',
    "src/Controller/BlogController.php": """<?php
namespace App\\Controller;

use App\\Service\\Greeter;

class BlogController
{
    public function index(): string
    {
        $greeter = new Greeter();
        return $greeter->greet();
    }
}
""",
    "src/Service/Greeter.php": """<?php
namespace App\\Service;

class Greeter
{
    public function greet(): string
    {
        return 'hi';
    }
}
""",
    "templates/blog/index.html.twig": """<a href="#" class="btn" onclick="toggleMenu()">x</a>
<p>{{ 3|price }}</p>
""",
    "assets/app.js": """function toggleMenu() {
}
""",
    "assets/styles/app.scss": """$gap: 4px;

.btn {
  margin: $gap;
}
""",
}

CTRL = "templates/blog/index.html.twig"
PHP = "src/Controller/BlogController.php"


@pytest.fixture
def project(u3k, tmp_path: Path) -> Path:
    from untitled3000.core.definitions import forget

    root = tmp_path / "proj"
    for rel, text in FILES.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    forget()
    u3k.open_folder(root)
    wait_project(u3k)
    return root.resolve()


def _open(frame, root: Path, rel: str):
    p = (root / rel).resolve()
    frame.open_file(p)
    assert pump(lambda: frame.active_view() is not None and frame.active_view().buffer.path == p)
    view = frame.active_view()
    assert view.lsp_doc is None  # no language server: the built-in lookup answers
    view.overrides["editor.ctrl_click"] = "definition"  # opt-in: the default adds a caret
    return view


def _offset(view, needle: str, at: int = 1) -> int:
    """Byte offset ``at`` characters into the first ``needle`` of the view."""
    text = view.GetText()
    i = text.index(needle) + at
    return len(text[:i].encode("utf-8"))


def _arrived(frame, root: Path, rel: str, line_text: str):
    """Wait until the active tab is ``rel`` with the caret on the line ``line_text``."""
    p = (root / rel).resolve()

    def ok() -> bool:
        v = frame.active_view()
        if v is None or v.buffer.path != p:
            return False
        line = v.GetLine(v.LineFromPosition(v.GetCurrentPos()))
        return line.strip() == line_text

    assert pump(ok, timeout=10.0), (
        frame.active_view().buffer.path,
        frame.GetStatusBar().GetStatusText(),
    )


def _click(view, offset: int, *, ctrl: bool = True, alt: bool = False) -> None:
    """A Ctrl(+Alt)+left-click at ``offset`` as the window gets it: LEFT_DOWN then
    LEFT_UP processed by the view's handlers (ours, then Scintilla's)."""
    pt = view.PointFromPosition(offset)
    pt = wx.Point(pt.x + 2, pt.y + view.TextHeight(0) // 2)
    for kind in (wx.wxEVT_LEFT_DOWN, wx.wxEVT_LEFT_UP):
        evt = wx.MouseEvent(kind)
        evt.SetEventObject(view)
        evt.SetId(view.GetId())
        evt.SetPosition(pt)
        evt.SetControlDown(ctrl)
        evt.SetRawControlDown(ctrl)
        evt.SetAltDown(alt)
        evt.SetLeftDown(kind == wx.wxEVT_LEFT_DOWN)
        view.GetEventHandler().ProcessEvent(evt)


@pytest.mark.parametrize(
    ("rel", "needle", "target", "line"),
    [
        (PHP, "Greeter();", "src/Service/Greeter.php", "class Greeter"),
        (PHP, "greet();", "src/Service/Greeter.php", "public function greet(): string"),
        (CTRL, "toggleMenu()", "assets/app.js", "function toggleMenu() {"),
        (CTRL, 'btn"', "assets/styles/app.scss", ".btn {"),
        ("assets/styles/app.scss", "$gap;", "assets/styles/app.scss", "$gap: 4px;"),
    ],
)
def test_goto_definition_command_uses_the_builtin_lookup(
    u3k, project: Path, rel: str, needle: str, target: str, line: str
) -> None:
    view = _open(u3k, project, rel)
    view.GotoPos(_offset(view, needle, 2))
    assert u3k.run_command("lsp.goto_definition")
    _arrived(u3k, project, target, line)


def test_ctrl_click_jumps_and_adds_no_caret(u3k, project: Path) -> None:
    view = _open(u3k, project, CTRL)
    _click(view, _offset(view, "toggleMenu()", 3))
    _arrived(u3k, project, "assets/app.js", "function toggleMenu() {")
    assert view.GetSelections() == 1
    # back in the template: the click left Scintilla able to take plain clicks / drags
    u3k.focus_view(view)
    _click(view, _offset(view, "price", 1), ctrl=False)
    assert view.GetSelections() == 1
    assert not view.HasCapture()


def test_ctrl_click_on_a_css_class(u3k, project: Path) -> None:
    view = _open(u3k, project, CTRL)
    _click(view, _offset(view, 'btn"', 1))
    _arrived(u3k, project, "assets/styles/app.scss", ".btn {")


def test_ctrl_alt_click_adds_a_caret(u3k, project: Path) -> None:
    view = _open(u3k, project, CTRL)
    view.GotoPos(0)
    _click(view, _offset(view, "price", 1), alt=True)
    assert view.GetSelections() == 2
    assert u3k.active_view() is view


def test_by_default_ctrl_click_adds_a_caret(
    u3k, project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The default (``"add_caret"``): the click is Scintilla's, nothing is underlined."""
    view = _open(u3k, project, CTRL)
    calls: list[object] = []
    monkeypatch.setattr(view, "on_goto_definition", calls.append)
    del view.overrides["editor.ctrl_click"]
    view.GotoPos(0)
    _click(view, _offset(view, "toggleMenu()", 3))
    pump(lambda: False, timeout=0.1)
    assert calls == []
    assert u3k.active_view() is view
    assert view.GetSelections() == 2


def _underlined(view) -> list[int]:
    return [i for i in range(view.GetLength()) if view.IndicatorValueAt(LINK_INDICATOR, i)]


def test_holding_ctrl_underlines_the_name_under_the_mouse(u3k, project: Path) -> None:
    view = _open(u3k, project, CTRL)
    a = _offset(view, "toggleMenu", 0)
    pt = view.PointFromPosition(a + 3)
    pt = wx.Point(pt.x + 2, pt.y + view.TextHeight(0) // 2)
    evt = wx.MouseEvent(wx.wxEVT_MOTION)
    evt.SetEventObject(view)
    evt.SetPosition(pt)
    evt.SetControlDown(True)
    evt.SetRawControlDown(True)
    view.GetEventHandler().ProcessEvent(evt)
    assert _underlined(view) == list(range(a, a + len("toggleMenu")))
    # Ctrl released: gone
    key = wx.KeyEvent(wx.wxEVT_KEY_UP)
    key.SetEventObject(view)
    key.m_keyCode = wx.WXK_CONTROL
    view.GetEventHandler().ProcessEvent(key)
    assert _underlined(view) == []
    assert view.GetSTCCursor() == stc.STC_CURSORNORMAL


def test_editor_menu_offers_goto_definition_without_a_server(u3k, project: Path) -> None:
    from untitled3000.ui import editor_menu

    for rel in (PHP, CTRL):
        view = _open(u3k, project, rel)
        ids = [e.command for e in editor_menu.entries(u3k, view) if e is not None]
        assert "lsp.goto_definition" in ids


def _foreground(frame) -> bool:
    import sys

    if sys.platform == "win32":
        import ctypes

        return ctypes.windll.user32.GetForegroundWindow() == frame.GetHandle()
    return frame.IsActive()


@pytest.mark.gui_focus
def test_real_ctrl_click_with_the_os_mouse_and_keyboard(u3k, project: Path) -> None:
    """Real input (``wx.UIActionSimulator``): the OS delivers Ctrl+click the way a user's
    click arrives (Scintilla's own mouse handling included), the hand pointer shows while
    Ctrl is held, and the jump happens with a single caret left behind."""
    view = _open(u3k, project, CTRL)
    u3k.Raise()
    view.SetFocus()
    if not pump(lambda: _foreground(u3k), timeout=3):
        pytest.skip("the window did not come to the foreground")
    a = _offset(view, "toggleMenu", 3)
    pt = view.PointFromPosition(a)
    screen = view.ClientToScreen(wx.Point(pt.x + 2, pt.y + view.TextHeight(0) // 2))
    sim = wx.UIActionSimulator()
    sim.MouseMove(screen)
    pump(lambda: False, timeout=0.1)
    sim.KeyDown(wx.WXK_CONTROL)
    try:
        assert pump(lambda: bool(_underlined(view)), timeout=2)
        sim.MouseMove(screen.x + 1, screen.y)  # Scintilla sets the pointer on a move
        pump(lambda: False, timeout=0.1)
        sim.MouseClick()
    finally:
        sim.KeyUp(wx.WXK_CONTROL)
    _arrived(u3k, project, "assets/app.js", "function toggleMenu() {")
    assert view.GetSelections() == 1
    assert u3k.active_view().GetSelections() == 1
    assert _underlined(view) == []
