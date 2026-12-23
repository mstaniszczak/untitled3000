"""Ctrl+click on code: add a caret, or go to the definition (``editor.ctrl_click``).

* ``"add_caret"`` (default): Scintilla's own behaviour (Ctrl+click adds a caret, as in
  Sublime Text), no underline.
* ``"definition"``: Ctrl+click moves the caret to the clicked place and runs
  *Go to Definition* (``lsp.goto_definition``: the same command, providers and list of
  several answers as F12); while Ctrl is held the name under the mouse is underlined and
  the pointer becomes a hand, like a link. Ctrl+drag still adds a selection range.
  Ctrl+Alt+click adds a caret (a window manager on Linux may take it; *Selection: Add
  Caret Above / Below* add carets too). Ctrl on whitespace does nothing. Every other
  gesture (Alt / Shift+Alt rectangles, Shift, middle button) stays Scintilla's.

Nothing is asked while the mouse hovers: the lookup runs once, on the click. The view keeps
one :class:`CtrlClick`; the window sets :attr:`EditorView.on_goto_definition`.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import wx
import wx.stc as stc

if TYPE_CHECKING:
    from untitled3000.ui.editor.view import EditorView

from untitled3000.ui.editor.styling import MARGIN_COUNT

LINK_INDICATOR = 8  # container indicators start at 8 (registry: ui/editor/styling.py)
MAX_LINE_BYTES = 20_000  # longer lines are never scanned for a name under the mouse
MAX_WORD_BYTES = 200  # a "name" longer than this (minified code, a blob) is not underlined
_CURSOR_HAND = 8  # Scintilla's Window::Cursor::hand (what a hotspot shows); no STC_ constant
_CTRL_KEYS = (wx.WXK_CONTROL, wx.WXK_RAW_CONTROL, wx.WXK_COMMAND)


def ctrl_click_mode(view: EditorView) -> str:
    mode = str(view.setting("editor.ctrl_click", "add_caret") or "add_caret")
    return mode if mode in ("definition", "add_caret") else "add_caret"


def _plain_ctrl(evt: wx.MouseEvent | wx.KeyEvent) -> bool:
    """Ctrl (Cmd on macOS) without Alt / Shift."""
    return bool(evt.CmdDown() and not evt.AltDown() and not evt.ShiftDown())


class CtrlClick:
    def __init__(self, view: EditorView) -> None:
        self.view = view
        self._shown: tuple[int, int] | None = None  # the underlined byte range
        self._defined = False
        self._press: wx.Point | None = None  # a Ctrl+press waiting to become click or drag
        self._press_pos = 0
        self._drag_n = -1  # index of the selection a Ctrl+drag is stretching
        self._jump = True  # the press is Ctrl+click (False: Ctrl+Alt+click, a caret)
        self._on_name = False  # the press landed on a name
        view.Bind(wx.EVT_LEFT_DOWN, self._on_left_down)
        view.Bind(wx.EVT_LEFT_UP, self._on_left_up)
        view.Bind(wx.EVT_LEFT_DCLICK, self._on_dclick)
        view.Bind(wx.EVT_MOTION, self._on_motion)
        view.Bind(wx.EVT_MOUSE_CAPTURE_LOST, self._on_capture_lost)
        view.Bind(wx.EVT_KEY_DOWN, self._on_key)
        view.Bind(wx.EVT_KEY_UP, self._on_key)
        view.Bind(wx.EVT_LEAVE_WINDOW, self._on_leave)

    def define(self, colour: wx.Colour | None = None) -> None:
        """(Re)define the underline (after a theme change)."""
        ed = self.view
        ed.IndicatorSetStyle(LINK_INDICATOR, stc.STC_INDIC_PLAIN)
        ed.IndicatorSetForeground(
            LINK_INDICATOR, colour or ed.StyleGetForeground(stc.STC_STYLE_DEFAULT)
        )
        ed.IndicatorSetUnder(LINK_INDICATOR, False)
        self._defined = True

    # -- clicks -----------------------------------------------------------------------------
    def _active(self) -> bool:
        # a view the window did not wire (a proposal diff tab) keeps Scintilla's add-caret
        return (
            self.view.on_goto_definition is not None and ctrl_click_mode(self.view) == "definition"
        )

    def _on_left_down(self, evt: wx.MouseEvent) -> None:
        plain = _plain_ctrl(evt)
        if not (plain or (evt.CmdDown() and evt.AltDown() and not evt.ShiftDown())):
            evt.Skip()
            return
        if not self._active():
            evt.Skip()
            return
        view = self.view
        pos = view.PositionFromPoint(evt.GetPosition())
        if pos == stc.STC_INVALID_POSITION or evt.GetX() < self._margins_width():
            evt.Skip()  # the margins: Scintilla's click
            return
        self.clear()
        view.SetFocus()
        self._press = evt.GetPosition()
        self._press_pos = pos
        self._drag_n = -1
        self._jump = plain
        self._on_name = self._name_under(self._press) is not None
        if not plain:  # Ctrl+Alt+click: another caret (Ctrl+Alt+drag stretches it)
            self._add_caret(pos)
        if not view.HasCapture():
            view.CaptureMouse()

    def _add_caret(self, pos: int) -> None:
        """Another caret at ``pos``; on an existing one it is dropped (as Scintilla's
        Ctrl+click does when several exist) — never two carets in one place."""
        view = self.view
        n = view.GetSelections()
        for i in range(n):
            if view.GetSelectionNStart(i) <= pos <= view.GetSelectionNEnd(i):
                if n > 1:
                    view.DropSelectionN(i)
                return
        view.AddSelection(pos, pos)
        self._drag_n = view.GetSelections() - 1

    def _margins_width(self) -> int:
        view = self.view
        return sum(view.GetMarginWidth(i) for i in range(MARGIN_COUNT))

    def _on_dclick(self, evt: wx.MouseEvent) -> None:
        """A fast second Ctrl+click: the first one already acted (the jump or the caret), so
        it is swallowed (no word selection, no second caret) and only a lone one is Scintilla's."""
        if not (evt.CmdDown() and not evt.ShiftDown() and self._active()):
            evt.Skip()

    def _on_left_up(self, evt: wx.MouseEvent) -> None:
        if self._press is None:
            evt.Skip()
            return
        dragged = self._drag_n >= 0
        self._end_press()
        if dragged or not self._jump or not self._on_name:
            return  # (a click on whitespace does nothing)
        view = self.view
        view.SetEmptySelection(self._press_pos)
        cb = view.on_goto_definition
        if cb is not None:
            cb(view)  # the lookup answers later (a server, a worker thread): nothing blocks

    def _on_capture_lost(self, evt: wx.MouseCaptureLostEvent) -> None:
        evt.Skip()
        self.clear()
        self._press = None
        self._drag_n = -1

    def _end_press(self) -> None:
        self._press = None
        view = self.view
        if view.HasCapture():
            view.ReleaseMouse()

    # -- Ctrl(+Alt)+drag: a new selection range, as Scintilla does ---------------------------
    def _drag(self, evt: wx.MouseEvent) -> None:
        view = self.view
        press = self._press
        assert press is not None
        if self._drag_n < 0:
            slack = view.FromDIP(4)
            if abs(evt.GetX() - press.x) <= slack and abs(evt.GetY() - press.y) <= slack:
                return
            view.AddSelection(self._press_pos, self._press_pos)
            self._drag_n = view.GetSelections() - 1
        pos = view.PositionFromPoint(evt.GetPosition())
        if pos != stc.STC_INVALID_POSITION:
            view.SetSelectionNAnchor(self._drag_n, self._press_pos)
            view.SetSelectionNCaret(self._drag_n, pos)

    # -- the underline while Ctrl is held ---------------------------------------------------
    def _on_motion(self, evt: wx.MouseEvent) -> None:
        evt.Skip()
        if self._press is not None:
            if evt.LeftIsDown():
                self._drag(evt)
            return
        if _plain_ctrl(evt) and not evt.LeftIsDown() and self._active():
            self._underline_at(evt.GetPosition())
        elif self._shown is not None:
            self.clear()

    def _on_key(self, evt: wx.KeyEvent) -> None:
        evt.Skip()
        if evt.GetKeyCode() not in _CTRL_KEYS:
            if self._shown is not None:
                self.clear()
            return
        if evt.GetEventType() == wx.wxEVT_KEY_DOWN and _plain_ctrl(evt) and self._active():
            if self._shown is None:  # (the key repeats while it is held)
                pt = self.view.ScreenToClient(wx.GetMousePosition())
                if self.view.GetClientRect().Contains(pt):
                    self._underline_at(pt)
        else:
            self.clear()

    def _on_leave(self, evt: wx.MouseEvent) -> None:
        evt.Skip()
        if self._press is None:  # a captured press keeps getting its events
            self.clear()

    def _underline_at(self, pt: wx.Point) -> None:
        view = self.view
        word = self._name_under(pt)
        if word == self._shown:
            return
        self.clear()
        if word is None:
            return
        if not self._defined:
            self.define()
        a, b = word
        view.SetIndicatorCurrent(LINK_INDICATOR)
        view.IndicatorFillRange(a, b - a)
        # Scintilla sets the pointer itself on every mouse move: tell it which one
        view.SetSTCCursor(_CURSOR_HAND)
        self._shown = word

    def _name_under(self, pt: wx.Point) -> tuple[int, int] | None:
        """Byte range of the name whose character is under ``pt`` (not the nearest boundary:
        the space or bracket next to a name is no name)."""
        pos = self.view.CharPositionFromPointClose(pt.x, pt.y)
        return None if pos == stc.STC_INVALID_POSITION else self._word_at(pos)

    def _word_at(self, pos: int) -> tuple[int, int] | None:
        """Byte range of the name the character at ``pos`` belongs to (the view's word
        characters), or None."""
        view = self.view
        line = view.LineFromPosition(pos)
        if view.GetLineEndPosition(line) - view.PositionFromLine(line) > MAX_LINE_BYTES:
            return None  # a minified file: keep the mouse cheap
        a = view.WordStartPosition(pos, True)
        b = view.WordEndPosition(pos, True)
        if b <= pos or b - a > MAX_WORD_BYTES:
            return None
        return a, b

    def clear(self) -> None:
        if self._shown is None:
            return
        view = self.view
        if view:
            view.SetIndicatorCurrent(LINK_INDICATOR)
            view.IndicatorClearRange(0, view.GetLength())  # the text may have changed
            view.SetSTCCursor(stc.STC_CURSORNORMAL)
        self._shown = None
