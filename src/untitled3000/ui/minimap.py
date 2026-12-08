"""Minimap: a second StyledTextCtrl showing the same document at a tiny font size.

* Shares the editor's Scintilla document (``SetDocPointer``) — no copy, edits appear live.
* Never uses ``SetReadOnly`` (it is a *document* flag and would lock the editor, spike S2);
  keyboard input is swallowed instead and mouse input drives the editor's scroll position.
* The visible region of the editor is shown with a background marker on those lines. Marker
  *data* lives in the shared document, marker *appearance* is per view, so the editor defines
  the same marker number as invisible.
* **Every decoration of the shared document is visible to the minimap** — the editor's
  diagnostics, find hits, git and merge-conflict markers, debugger lines, review threads —
  but their *look* is per view, and a number the minimap never defined is drawn with
  Scintilla's default style (an undefined indicator = a flat light underline: white lines
  across the minimap). So :func:`define_shared_decorations` first hides **every** marker and
  indicator number and then defines on purpose the few the minimap shows (see there). A new
  decoration added to the editor is therefore hidden in the minimap until it is given a
  minimap look here.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import wx
import wx.stc as stc

from untitled3000.core.minimap_drag import MinimapGeometry
from untitled3000.core.theme import Theme
from untitled3000.ui.deferred import post_alive
from untitled3000.ui.editor import decorations, git_decor, review_decor, styling
from untitled3000.ui.fonts import mono_face

if TYPE_CHECKING:
    from untitled3000.core.async_bridge import Dispatcher
    from untitled3000.ui.editor.view import EditorView

VIEWPORT_MARKER = 20  # below the folder markers (25..31)
FONT_SIZE = 2  # Scintilla clamps rendered size at 2 pt; ~3-4 px per line
# diagnostics shown in the minimap: a thin bar in the severity colour (info / hint hidden)
SHOWN_DIAGNOSTICS = (decorations.ERROR, decorations.WARNING)


def define_shared_decorations(mm: stc.StyledTextCtrl, theme: Theme) -> None:
    """The minimap's look for every decoration number of the shared document.

    Shown on purpose: the viewport (marker 20), find hits (indicator 9, a full box),
    errors / warnings (indicators 10 / 11, a thin bar under the text in the severity
    colour), unreviewed hunks (indicator 15, a bar on the hunk's first line) and
    merge-conflict blocks (markers 17-19 + 21, line backgrounds as in the editor).
    Everything else — info / hint / "unnecessary" indicators, diagnostic / git /
    debugger / review markers, below-the-line and end-of-line annotations — is hidden.
    """
    from untitled3000.ui.find_panel import define_find_indicator

    # 1) nothing leaks with Scintilla's default look (fold markers 25-31 need no margin here)
    for ind in range(stc.STC_INDICATOR_MAX + 1):
        mm.IndicatorSetStyle(ind, stc.STC_INDIC_HIDDEN)
    for marker in range(stc.STC_MARKNUM_FOLDEREND):
        mm.MarkerDefine(marker, stc.STC_MARK_EMPTY)
    mm.AnnotationSetVisible(stc.STC_ANNOTATION_HIDDEN)  # review threads
    mm.EOLAnnotationSetVisible(stc.STC_EOLANNOTATION_HIDDEN)  # git blame of the caret line
    # 2) what the minimap shows
    overlay = styling.colour(theme.color("minimap_viewport", theme.color("line_highlight")))
    mm.MarkerDefine(VIEWPORT_MARKER, stc.STC_MARK_BACKGROUND, overlay, overlay)
    mm.MarkerSetAlpha(VIEWPORT_MARKER, 90)
    define_find_indicator(mm, theme, minimap=True)
    for sev in SHOWN_DIAGNOSTICS:
        ind = decorations.INDICATORS[sev]
        mm.IndicatorSetStyle(ind, stc.STC_INDIC_COMPOSITIONTHICK)
        mm.IndicatorSetForeground(ind, styling.colour(decorations.severity_colour(theme, sev)))
        mm.IndicatorSetAlpha(ind, 255)
        mm.IndicatorSetUnder(ind, True)
    for part, marker in git_decor.CONFLICT_MARKERS.items():
        c = styling.colour(git_decor.conflict_colour(theme, part))
        mm.MarkerDefine(marker, stc.STC_MARK_BACKGROUND, c, c)
    # unreviewed hunks (first line): a bar in its own colour
    mm.IndicatorSetStyle(review_decor.INDICATOR, stc.STC_INDIC_FULLBOX)
    mm.IndicatorSetForeground(review_decor.INDICATOR, styling.colour(review_decor.colour(theme)))
    mm.IndicatorSetAlpha(review_decor.INDICATOR, 255)
    mm.IndicatorSetOutlineAlpha(review_decor.INDICATOR, 255)


class Minimap(stc.StyledTextCtrl):
    """One minimap per window (an AUI pane); :meth:`attach` follows the active editor by
    switching the shared document pointer — no extra Scintilla control per tab."""

    def __init__(self, parent: wx.Window, width: int = 110, *, dispatcher: Dispatcher) -> None:
        super().__init__(parent, size=(width, -1), style=wx.BORDER_NONE)
        self._dispatcher = dispatcher
        self.editor: EditorView | None = None
        self._styled: tuple[Theme, str, str] | None = None  # (theme, face, syntax) applied
        self._dragging = False
        self._grab = 0.0  # px from the viewport highlight's top to the pressed point
        self._last_range: tuple[int, int] | None = None
        self._own_doc = self.GetDocPointer()  # empty document shown when nothing is attached
        self.AddRefDocument(self._own_doc)
        for m in range(5):
            self.SetMarginWidth(m, 0)
        self.SetUseHorizontalScrollBar(False)
        self.SetUseVerticalScrollBar(False)
        self.SetCaretWidth(0)
        self.SetCaretLineVisible(False)
        self.SetIndentationGuides(stc.STC_IV_NONE)
        self.SetWrapMode(stc.STC_WRAP_NONE)
        self.SetExtraAscent(0)
        self.SetExtraDescent(0)
        self.UsePopUp(stc.STC_POPUP_NEVER)
        self.SetCursor(wx.Cursor(wx.CURSOR_ARROW))
        self.SetMouseDownCaptures(False)
        self.SetIdleStyling(stc.STC_IDLESTYLING_NONE)  # the editor styles the shared doc

        for evt in (wx.EVT_KEY_DOWN, wx.EVT_CHAR, wx.EVT_KEY_UP):
            self.Bind(evt, lambda e: None)  # read-only by swallowing input
        self.Bind(wx.EVT_LEFT_DOWN, self._on_left_down)
        self.Bind(wx.EVT_LEFT_UP, self._on_left_up)
        self.Bind(wx.EVT_MOTION, self._on_motion)
        self.Bind(wx.EVT_LEFT_DCLICK, self._on_left_down)
        self.Bind(wx.EVT_MOUSEWHEEL, self._on_wheel)
        self.Bind(wx.EVT_SET_FOCUS, self._on_focus)
        self.Bind(wx.EVT_SIZE, self._on_size)
        self.Bind(wx.EVT_MOUSE_CAPTURE_LOST, lambda e: setattr(self, "_dragging", False))

    # -- attaching --------------------------------------------------------------------------
    def attach(self, editor: EditorView | None, theme: Theme) -> None:
        """Show ``editor``'s document (None or a large file → empty minimap)."""
        if editor is not None and (not editor or editor.is_large()):
            editor = None
        old = self.editor
        if old is not None and old and old is not editor:
            old.MarkerDeleteAll(VIEWPORT_MARKER)  # marker data lives in the shared document
        self.editor = editor
        self._last_range = None
        if editor is None:
            self.SetDocPointer(self._own_doc)
            return
        if old is not editor:
            self.SetDocPointer(editor.GetDocPointer())
        editor.MarkerDefine(VIEWPORT_MARKER, stc.STC_MARK_EMPTY)  # invisible in the editor
        face = mono_face(str(editor.setting("editor.font_face", "Consolas")))
        styled = self._styled
        if styled is not None and styled[0] is theme and styled[1:] == (face, editor.buffer.syntax):
            self.sync()  # styles are per view: same look already (~20-80 ms saved per switch)
            return
        self.apply_theme(theme, face, editor.buffer.syntax)

    # -- styling ----------------------------------------------------------------------------
    def apply_theme(self, theme: Theme, face: str, syntax: str) -> None:
        self._styled = (theme, face, syntax)
        styling.apply_base_style(self, theme, face, FONT_SIZE)
        styling.apply_syntax(self, theme, syntax)
        self.SetSelBackground(True, styling.colour(theme.color("selection")))
        define_shared_decorations(self, theme)
        self.sync()

    # -- syncing with the editor ------------------------------------------------------------
    def sync(self) -> None:
        """Position the minimap and the viewport highlight for the editor's scroll position."""
        ed = self.editor
        if ed is None or not ed:
            return
        total = ed.GetLineCount()
        geo = self._geometry()
        if geo is None:
            return
        ed_first = ed.GetFirstVisibleLine()
        ed_top = ed.DocLineFromVisible(ed_first)
        ed_rows = max(1, ed.LinesOnScreen())
        ed_bottom = min(total - 1, ed.DocLineFromVisible(ed_first + ed_rows - 1))
        mm_rows = max(1, self.LinesOnScreen())
        first = geo.minimap_first(geo.fraction_for_editor(ed_first))
        if self.GetFirstVisibleLine() != first:
            self.SetFirstVisibleLine(first)
        # only lines the minimap shows can carry the highlight; a folded region of the editor
        # spans thousands of lines in a few rows (the minimap itself never folds)
        shown = self.GetFirstVisibleLine()
        lo, hi = max(ed_top, shown), min(ed_bottom, shown + mm_rows)
        rng = (lo, hi)
        if rng != self._last_range:
            self._last_range = rng
            self.MarkerDeleteAll(VIEWPORT_MARKER)
            for line in range(lo, hi + 1):
                self.MarkerAdd(line, VIEWPORT_MARKER)

    def _geometry(self) -> MinimapGeometry | None:
        ed = self.editor
        if ed is None or not ed:
            return None
        total = ed.GetLineCount()
        ed_total = ed.VisibleFromDocLine(total - 1) + max(1, ed.WrapCount(total - 1))
        return MinimapGeometry(
            total_lines=total,
            mm_rows=max(1, self.LinesOnScreen()),
            ed_total=ed_total,
            ed_rows=max(1, ed.LinesOnScreen()),
            line_h=max(1, self.TextHeight(0)),
        )

    def _begin_drag(self, y: int) -> None:
        """Press: grab the viewport highlight where it was pressed (nothing moves), or, when
        pressed outside it, put its centre under the mouse."""
        ed, geo = self.editor, self._geometry()
        if ed is None or geo is None:
            return
        f = geo.fraction_for_editor(ed.GetFirstVisibleLine())
        inside = geo.inside_viewport(y, f)
        self._grab = geo.grab_offset(y, f)
        if not inside:
            self._drag_editor_to(y)

    def _drag_editor_to(self, y: int) -> None:
        """Proportional drag: the editor's position comes from the mouse fraction along the
        track (the inverse of :meth:`sync`), never from the line under the mouse."""
        ed, geo = self.editor, self._geometry()
        if ed is None or geo is None:
            return
        first, _ = geo.drag(y, self._grab)
        if ed.GetFirstVisibleLine() != first:
            ed.SetFirstVisibleLine(first)
        self.sync()
        # paint now: Windows hands out WM_PAINT only when no input is waiting, so during a
        # drag (a steady stream of mouse moves) the minimap would repaint late and in jumps
        self.Update()

    # -- events -----------------------------------------------------------------------------
    def _on_left_down(self, evt: wx.MouseEvent) -> None:
        self._dragging = True
        if not self.HasCapture():
            self.CaptureMouse()
        self._begin_drag(evt.GetY())

    def _on_left_up(self, evt: wx.MouseEvent) -> None:
        self._dragging = False
        if self.HasCapture():
            self.ReleaseMouse()

    def _on_motion(self, evt: wx.MouseEvent) -> None:
        if self._dragging and evt.LeftIsDown():
            self._drag_editor_to(evt.GetY())

    def _on_wheel(self, evt: wx.MouseEvent) -> None:
        if self.editor is None or not self.editor:
            return
        lines = -evt.GetWheelRotation() // max(1, evt.GetWheelDelta()) * evt.GetLinesPerAction()
        self.editor.LineScroll(0, lines)
        self.sync()

    def _on_focus(self, evt: wx.FocusEvent) -> None:
        ed = self.editor
        if ed is not None and ed:
            post_alive(self._dispatcher, ed, ed.SetFocus)  # never keep keyboard focus

    def _on_size(self, evt: wx.SizeEvent) -> None:
        evt.Skip()
        post_alive(self._dispatcher, self, self._safe_sync)

    def _safe_sync(self) -> None:
        if self:
            self.sync()

    def detach(self) -> None:
        """Back to the minimap's own empty document (call before the window closes)."""
        self.attach(None, None)  # type: ignore[arg-type]
        self.ReleaseDocument(self._own_doc)
