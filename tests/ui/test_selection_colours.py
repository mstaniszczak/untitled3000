"""Selection colours: the text colour inside selections, the inactive selection on focus loss,
the find panel keeping the current match in the focused colours."""

from __future__ import annotations

from typing import Any

import pytest
import wx

from tests.ui.conftest import pump
from untitled3000.core.theme import parse_theme
from untitled3000.ui.editor import styling

THEME = {
    "ui": {
        "background": "#ffffff",
        "foreground": "#111111",
        "selection": "#aaccff",
        "selection_inactive": "#eeeeee",
        "additional_selection": "#cceeff",
    }
}


class _Recorder:
    """Stands in for a StyledTextCtrl: records the selection calls."""

    def __init__(self) -> None:
        self.calls: dict[str, tuple[Any, ...]] = {}

    def __getattr__(self, name: str) -> Any:
        def record(*args: Any) -> None:
            self.calls[name] = tuple(
                a.GetAsString(wx.C2S_HTML_SYNTAX).lower() if isinstance(a, wx.Colour) else a
                for a in args
            )

        return record


def test_selected_text_keeps_syntax_colours_without_selection_foreground(wx_app: Any) -> None:
    ed = _Recorder()
    styling.apply_selection_colours(ed, parse_theme(THEME))  # type: ignore[arg-type]
    assert ed.calls["SetSelBackground"] == (True, "#aaccff")
    assert ed.calls["SetAdditionalSelBackground"] == ("#cceeff",)
    # wxSTC's default (white, the system's highlight text) is switched off
    assert ed.calls["SetSelForeground"][0] is False


def test_selection_foreground_and_inactive_colours(wx_app: Any) -> None:
    theme = parse_theme({"ui": {**THEME["ui"], "selection_foreground": "#000000"}})
    ed = _Recorder()
    styling.apply_selection_colours(ed, theme, active=False)  # type: ignore[arg-type]
    assert ed.calls["SetSelBackground"] == (True, "#eeeeee")
    assert ed.calls["SetAdditionalSelBackground"] == ("#eeeeee",)
    assert ed.calls["SetSelForeground"] == (True, "#000000")
    assert ed.calls["SetAdditionalSelForeground"] == ("#000000",)
    # a theme without selection_inactive keeps the focused colour
    ed = _Recorder()
    bare = {k: v for k, v in THEME["ui"].items() if k != "selection_inactive"}
    styling.apply_selection_colours(ed, parse_theme({"ui": bare}), active=False)  # type: ignore[arg-type]
    assert ed.calls["SetSelBackground"] == (True, "#aaccff")


# macOS: wx.Window.FindFocus reads the key window's first responder, and a quiet window is
# never the key window (FindFocus is None); elsewhere it works in a quiet window
@pytest.mark.gui_focus(platforms=("darwin",))
def test_view_selection_goes_inactive_with_the_focus_except_in_the_find_panel(u3k: Any) -> None:
    view = u3k.new_file()
    view.SetText("one area two area\n")
    view.SetFocus()
    assert pump(lambda: view.selection_active)
    # the focus elsewhere: inactive colours
    other = wx.TextCtrl(u3k)
    try:
        other.SetFocus()
        assert pump(lambda: not view.selection_active)
        view.SetFocus()
        assert pump(lambda: view.selection_active)
        # the find panel: the current match (the selection) stays in the focused colours
        assert u3k.run_command("find.show")
        panel = u3k.find_panel
        panel.find_text.SetValue("area")
        assert pump(lambda: view.GetSelectedText() == "area")  # search as you type: a pause
        assert pump(lambda: wx.Window.FindFocus() is panel.find_text)
        assert view.selection_active
        # moving inside the panel (a text field: macOS buttons do not take the keyboard focus)
        panel.open(replace=True)  # shows the replace field
        panel.replace_text.SetFocus()
        assert pump(lambda: wx.Window.FindFocus() is panel.replace_text)
        assert view.selection_active
        other.SetFocus()  # leaving the panel elsewhere
        assert pump(lambda: not view.selection_active)
        panel.find_text.SetFocus()
        assert pump(lambda: view.selection_active)
        panel.close()  # back to the editor
        assert pump(lambda: wx.Window.FindFocus() is view)
        assert view.selection_active
    finally:
        other.Destroy()
