"""The commit list widget of the Git Log view: paint smoke test into a memory DC (merges,
an octopus, stubs), selection, keys and hit-testing (``gui``)."""

from __future__ import annotations

import time
from typing import Any

import pytest
import wx

from tests.ui.conftest import pump, show
from untitled3000.services.git import GraphLayout, LogRow, RefLabel
from untitled3000.services.git.logview import LogModel, lane_palette
from untitled3000.ui.git.log_list import CommitList, CommitListPanel


def commit(oid: str, *parents: str, refs: tuple[RefLabel, ...] = ()) -> LogRow:
    now = int(time.time())
    return LogRow(
        oid, parents, "Ann", "a@e", now - 3600, "Ann", "a@e", now - 3600, f"S {oid}", refs
    )


def synthetic(max_lanes: int = 24) -> LogModel:
    """A merge, an octopus (four parents) and, with a small ``max_lanes``, collapsed lanes."""
    rows = [
        commit("t", "m", refs=(RefLabel("branch", "main", True), RefLabel("tag", "v1"))),
        commit("m", "a", "b"),  # merge
        commit("o", "a", "b", "c", "d", "e"),  # an octopus on its own tip
        commit("a", "r"),
        commit("b", "r"),
        commit("c", "r"),
        commit("d", "r"),
        commit("e", "r"),
        commit("r"),
    ]
    layout = GraphLayout(max_lanes)
    model = LogModel()
    model.extend(rows, layout.feed(rows))
    return model


@pytest.fixture
def listing(wx_app: wx.App):  # type: ignore[no-untyped-def]
    frame = wx.Frame(None, size=(900, 400))
    panel = CommitListPanel(frame)
    sizer = wx.BoxSizer(wx.VERTICAL)
    sizer.Add(panel, 1, wx.EXPAND)
    frame.SetSizer(sizer)
    show(frame)
    frame.Layout()
    yield panel.list, panel, frame
    frame.Destroy()


def render(lst: CommitList) -> wx.Bitmap:
    size = lst.GetClientSize()
    bmp = wx.Bitmap(max(size.width, 400), max(size.height, 200), 24)
    dc = wx.MemoryDC(bmp)
    lst.render(dc)
    dc.SelectObject(wx.NullBitmap)
    return bmp


def colours_in(bmp: wx.Bitmap, x0: int, x1: int) -> set[tuple[int, int, int]]:
    img = bmp.ConvertToImage()
    out = set()
    for x in range(x0, min(x1, img.GetWidth())):
        for y in range(img.GetHeight()):
            out.add((img.GetRed(x, y), img.GetGreen(x, y), img.GetBlue(x, y)))
    return out


def test_paint_draws_lane_colours_and_does_not_fail(listing: Any) -> None:
    lst, _panel, _frame = listing
    lst.apply_theme(_theme())
    lst.set_model(synthetic())
    bmp = render(lst)
    gw = lst.widths["graph"]
    seen = colours_in(bmp, 0, gw)
    palette = {wx.Colour(c).Get(False) for c in lane_palette(False)} | {
        wx.Colour(c).Get(False) for c in lane_palette(True)
    }
    assert seen & {tuple(c) for c in palette}, "no lane colour in the graph column"
    # the subject column has text pixels (not only the background)
    assert len(colours_in(bmp, gw + 10, gw + 200)) > 1


def _theme() -> Any:
    from untitled3000.core.theme import parse_theme

    return parse_theme(
        {"name": "t", "dark": True, "ui": {"background": "#101010", "foreground": "#dddddd"}}
    )


def test_collapsed_lanes_paint_stubs(listing: Any) -> None:
    lst, _panel, _frame = listing
    lst.apply_theme(_theme())
    model = synthetic(max_lanes=2)
    assert any(s.kind == 3 for g in model.graphs for s in g.own), "the history makes stubs"
    lst.set_model(model)
    render(lst)  # no exception
    lst.set_model(synthetic())
    render(lst)


def test_message_and_empty_model_paint(listing: Any) -> None:
    lst, _panel, _frame = listing
    lst.apply_theme(_theme())
    lst.set_message("Loading…")
    render(lst)
    lst.set_model(LogModel())
    render(lst)


def test_selection_keys_and_hit_testing(listing: Any) -> None:
    lst, _panel, _frame = listing
    lst.apply_theme(_theme())
    chosen: list[str | None] = []
    activated: list[str] = []
    lst.on_select = lambda r: chosen.append(r.oid if r else None)
    lst.on_activate = lambda r: activated.append(r.oid)
    lst.set_model(synthetic())
    pump(lambda: False, timeout=0.05)

    def key(code: int) -> None:
        evt = wx.KeyEvent(wx.wxEVT_KEY_DOWN)
        evt.SetKeyCode(code)
        lst.GetEventHandler().ProcessEvent(evt)

    # a click selects the row under the mouse
    h = lst.row_height
    down = wx.MouseEvent(wx.wxEVT_LEFT_DOWN)
    down.SetPosition(wx.Point(200, h * 2 + 3))
    lst.GetEventHandler().ProcessEvent(down)
    assert lst.selected_oid() == "o"
    key(wx.WXK_DOWN)
    key(wx.WXK_DOWN)
    assert lst.selected_oid() == "b"
    key(wx.WXK_HOME)
    assert lst.selected_oid() == "t"
    key(wx.WXK_UP)
    assert lst.selected_oid() == "t"  # stays at the top
    key(wx.WXK_END)
    assert lst.selected_oid() == "r"
    key(wx.WXK_RETURN)
    assert activated == ["r"]
    assert chosen == ["o", "a", "b", "t", "r"]
    assert lst.GetName().startswith("S r, Ann")  # a screen reader reads the row
    assert lst.select_oid("m") and lst.selected_oid() == "m"
    assert not lst.select_oid("nope")


def test_load_more_row(listing: Any) -> None:
    lst, _panel, _frame = listing
    lst.apply_theme(_theme())
    model = synthetic()
    model.truncated = True
    asked: list[int] = []
    lst.on_load_more = lambda: asked.append(1)
    lst.set_model(model)
    assert lst.row_total() == len(model) + 1
    render(lst)
    evt = wx.KeyEvent(wx.wxEVT_KEY_DOWN)
    evt.SetKeyCode(wx.WXK_END)
    lst.GetEventHandler().ProcessEvent(evt)
    assert asked == [1]
    assert lst.selected_oid() is None
    model.truncated = False
    lst.rows_added()
    assert lst.row_total() == len(model)


def test_columns_header_follows_the_list(listing: Any) -> None:
    lst, panel, frame = listing
    seen: list[dict[str, int]] = []
    panel.on_widths_changed = lambda w, a: seen.append(w)
    panel.set_widths({"graph": 200, "author": 90, "date": 80}, True)
    frame.Layout()
    assert lst.widths["graph"] == lst.FromDIP(200) or lst.widths["graph"] == 200
    assert lst.widths["subject"] > 100
    assert panel.header.GetColumn(0).GetWidth() == lst.widths["graph"]
