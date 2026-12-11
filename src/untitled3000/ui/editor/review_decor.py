"""The minimap half of the editor's unreviewed-hunk marks (``ui/git/review_marks.py``).

The first line of each unreviewed hunk carries indicator :data:`INDICATOR` (container
indicators start at 8; registry: ``ui/editor/styling.py``). Indicator *data* lives in the
shared document, its *look* is per view: the editor draws it hidden (the gutter mark is a
plugin-margin cell), the minimap as a full box in :func:`colour` — see
``ui/minimap.define_shared_decorations``.
"""

from __future__ import annotations

from collections.abc import Iterable

import wx.stc as stc

from untitled3000.core.theme import Theme

INDICATOR = 15
DEFAULT_COLOUR = "#e3b341"


def colour(theme: Theme) -> str:
    """The mark's colour (hex), shared by the gutter and the minimap."""
    return theme.color("review_unreviewed", DEFAULT_COLOUR)


def define(ed: stc.StyledTextCtrl) -> None:
    """Hide the indicator in ``ed`` (an undefined number is drawn as a flat underline)."""
    ed.IndicatorSetStyle(INDICATOR, stc.STC_INDIC_HIDDEN)


def show(ed: stc.StyledTextCtrl, lines: Iterable[int]) -> None:
    """Mark the 0-based ``lines`` (replaces the previous marks): the whole line including
    its line end, so an empty line is marked too."""
    clear(ed)
    count = ed.GetLineCount()
    ed.SetIndicatorCurrent(INDICATOR)
    for line in lines:
        if not 0 <= line < count:
            continue
        start = ed.PositionFromLine(line)
        end = ed.PositionFromLine(line + 1) if line + 1 < count else ed.GetLineEndPosition(line)
        if end > start:
            ed.IndicatorFillRange(start, end - start)


def clear(ed: stc.StyledTextCtrl) -> None:
    ed.SetIndicatorCurrent(INDICATOR)
    ed.IndicatorClearRange(0, ed.GetLength())
