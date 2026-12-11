"""The minimap shares the editor's document, so it sees the *data* of every decoration
(diagnostics, find hits, git / conflict / debugger / review markers) — but their *look* is
per view. Regression: undefined diagnostic indicators were drawn with Scintilla's default
style (white lines across the minimap). The minimap must set a look for every number."""

from __future__ import annotations

from typing import Any

import wx
import wx.stc as stc

from untitled3000.ui import minimap as minimap_mod
from untitled3000.ui.editor import decorations, git_decor, review_decor
from untitled3000.ui.find_panel import FIND_INDICATOR

SCI_MARKERSYMBOLDEFINED = 2529  # no wrapper in wxPython


def _marker_symbol(ed: stc.StyledTextCtrl, n: int) -> int:
    return ed.SendMsg(SCI_MARKERSYMBOLDEFINED, n, 0)


def test_minimap_defines_a_look_for_every_decoration_number(u3k: Any) -> None:
    view = u3k.new_file()
    view.SetText("x = 1\ny = undefined\nz = 3\n")
    decorations.define(view, u3k.app.theme)  # the editor's own looks (as with a server)
    mm = u3k.minimap
    mm.attach(view, u3k.app.theme)
    shown_indicators = {
        FIND_INDICATOR: stc.STC_INDIC_FULLBOX,
        decorations.INDICATORS[decorations.ERROR]: stc.STC_INDIC_COMPOSITIONTHICK,
        decorations.INDICATORS[decorations.WARNING]: stc.STC_INDIC_COMPOSITIONTHICK,
        review_decor.INDICATOR: stc.STC_INDIC_FULLBOX,  # first line of an unreviewed hunk
    }
    for ind in range(stc.STC_INDICATOR_MAX + 1):
        want = shown_indicators.get(ind, stc.STC_INDIC_HIDDEN)
        assert mm.IndicatorGetStyle(ind) == want, f"indicator {ind}"
    # the bars carry the severity colours
    err = decorations.INDICATORS[decorations.ERROR]
    want_err = decorations.severity_colour(u3k.app.theme, decorations.ERROR)
    assert mm.IndicatorGetForeground(err) == wx.Colour(want_err)
    shown_markers = {minimap_mod.VIEWPORT_MARKER, *git_decor.CONFLICT_MARKERS.values()}
    for marker in range(stc.STC_MARKNUM_FOLDEREND):
        want = stc.STC_MARK_BACKGROUND if marker in shown_markers else stc.STC_MARK_EMPTY
        assert _marker_symbol(mm, marker) == want, f"marker {marker}"
    assert mm.AnnotationGetVisible() == stc.STC_ANNOTATION_HIDDEN
    assert mm.EOLAnnotationGetVisible() == stc.STC_EOLANNOTATION_HIDDEN
    # looks are per view: the editor keeps its squiggles and gutter dots
    assert view.IndicatorGetStyle(err) == stc.STC_INDIC_SQUIGGLEPIXMAP
    assert _marker_symbol(view, decorations.MARKERS[decorations.ERROR]) == stc.STC_MARK_CIRCLE
    # theme changes keep it that way
    mm.apply_theme(u3k.app.theme, "Consolas", view.buffer.syntax)
    assert mm.IndicatorGetStyle(decorations.INDICATORS[decorations.INFO]) == stc.STC_INDIC_HIDDEN
    assert mm.IndicatorGetStyle(decorations.UNNECESSARY_INDICATOR) == stc.STC_INDIC_HIDDEN
