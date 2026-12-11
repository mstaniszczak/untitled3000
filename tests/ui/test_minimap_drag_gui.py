"""Wiring of the proportional minimap drag (see ``core/minimap_drag.py`` for the maths)."""

from __future__ import annotations

from typing import Any

import wx

from untitled3000.core.minimap_drag import MinimapGeometry


def _mouse(kind: int, y: int, *, left: bool = True) -> wx.MouseEvent:
    evt = wx.MouseEvent(kind)
    evt.SetX(5)
    evt.SetY(y)
    evt.SetLeftDown(left)
    return evt


def test_drag_follows_the_fraction_and_a_still_mouse_does_not_move_the_editor(u3k: Any) -> None:
    view = u3k.new_file()
    view.SetText("\n".join(f"line {i}" for i in range(20_000)))
    mm = u3k.minimap
    mm.attach(view, u3k.app.theme)
    mm.sync()
    geo = mm._geometry()
    assert geo is not None
    mm._grab = geo.viewport_height_px / 2  # as after a press outside the highlight
    mm._dragging = True
    y = geo.track_px // 2 + int(mm._grab)
    mm.ProcessEvent(_mouse(wx.wxEVT_MOTION, y))
    first = view.GetFirstVisibleLine()
    # y is a whole pixel (the halves of an odd track / grab are cut off): up to one pixel
    # off the middle, and a pixel of the track is editor_span / track_px lines
    assert abs(first - geo.editor_first(0.5)) <= geo.editor_span / geo.track_px + 1
    for _ in range(5):  # still mouse: no drift
        mm.ProcessEvent(_mouse(wx.wxEVT_MOTION, y))
    assert view.GetFirstVisibleLine() == first
    mm.ProcessEvent(_mouse(wx.wxEVT_MOTION, 100_000))  # far below: last line reachable
    assert (
        view.GetFirstVisibleLine()
        == MinimapGeometry(
            geo.total_lines, geo.mm_rows, geo.ed_total, geo.ed_rows, geo.line_h
        ).editor_span
    )
