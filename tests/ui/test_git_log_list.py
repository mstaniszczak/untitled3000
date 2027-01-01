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


def pixel(bmp: wx.Bitmap, x: int, y: int) -> tuple[int, int, int]:
    img = bmp.ConvertToImage()
    return (img.GetRed(x, y), img.GetGreen(x, y), img.GetBlue(x, y))


def has_colour(bmp: wx.Bitmap, x: int, y: int, want: str, *, reach: int = 1) -> bool:
    """A pixel within ``reach`` of (x, y) is (nearly) the colour ``want``."""
    w = wx.Colour(want)
    for dx in range(-reach, reach + 1):
        for dy in range(-reach, reach + 1):
            r, g, b = pixel(bmp, x + dx, y + dy)
            if abs(r - w.Red()) + abs(g - w.Green()) + abs(b - w.Blue()) < 60:
                return True
    return False


def test_collapsed_lanes_paint_stubs(listing: Any) -> None:
    from untitled3000.services.git.graph import STUB
    from untitled3000.services.git.logview import is_evicted_stub

    lst, _panel, _frame = listing
    lst.apply_theme(_theme())
    model = synthetic(max_lanes=2)
    lst.max_lanes = 2
    assert any(s.kind == 3 for g in model.graphs for s in g.own), "the history makes stubs"
    lst.set_model(model)
    bmp = render(lst)
    st = lst.style
    h = lst.row_height
    base = st.pad + st.lane_w // 2
    palette = lane_palette(True)
    stubs = [(n, s) for n, g in enumerate(model.graphs) for s in g.own if s.kind == STUB]
    evicted = [(n, s) for n, s in stubs if is_evicted_stub(model.graphs, n, s)]
    assert evicted, "a lane is collapsed in some row"
    seen: dict[int, int] = {}
    for n, seg in stubs:
        colour_ = palette[seg.color % len(palette)]
        xa = base + seg.from_col * st.lane_w
        ym = n * h + h // 2
        k = seen[n] = seen.get(n, -1) + 1  # the k-th stub of a row sits k arrows further right
        # the arrow sits next to the node, in the lane's own colour
        assert has_colour(bmp, xa + st.radius + 3 + 2 + k * (st.arrow + 2), ym, colour_), (n, seg)
    for n, seg in evicted:
        # the collapsed lane's line arrives from above in its colour (not the node's)
        xa = base + seg.from_col * st.lane_w
        assert has_colour(bmp, xa, n * h + h // 4, palette[seg.color % len(palette)]), (n, seg)
    # the stub_in arrow above a node is in the node's colour
    for n, g in enumerate(model.graphs):
        if g.stub_in:
            x = base + g.col * st.lane_w
            assert has_colour(bmp, x, n * h + h // 2 - st.radius - 2 - 1, palette[g.color % 8])
    lst.max_lanes = 24
    lst.set_model(synthetic())
    render(lst)


def wide_model(lanes: int, max_lanes: int) -> LogModel:
    tips = [commit(f"t{i}", f"p{i}") for i in range(lanes)]
    rows = [*tips, *[commit(f"p{i}") for i in range(lanes)]]
    layout = GraphLayout(max_lanes)
    model = LogModel()
    model.extend(rows, layout.feed(rows))
    return model


def test_graph_column_follows_the_widest_lane(listing: Any) -> None:
    lst, panel, _frame = listing
    lst.apply_theme(_theme())
    lst.max_lanes = 24
    st = lst.style
    model = wide_model(20, 24)
    lst.set_model(model)
    assert lst.widths["graph"] >= 20 * st.lane_w, "every lane fits, not only the first 8"
    assert panel.header.GetColumn(0).GetWidth() == lst.widths["graph"]
    # lane 15 (a column well beyond the old fixed width) is painted
    lst.scroll_to_row(10)
    bmp = render(lst)
    n = min(lst.end_row() - 1, 19)
    x = st.pad + st.lane_w // 2 + 15 * st.lane_w
    y = (n - lst.first_row()) * lst.row_height + lst.row_height // 4
    assert x > 110
    assert has_colour(bmp, x, y, lane_palette(True)[15 % 8]), (n, x, y)
    # the user's width wins
    panel.set_widths({"graph": 100}, True)
    assert not lst.graph_auto
    lst.set_model(wide_model(20, 24))
    assert lst.widths["graph"] == lst.FromDIP(100) or lst.widths["graph"] == 100


def test_graph_column_is_capped_by_max_lanes(listing: Any) -> None:
    lst, _panel, _frame = listing
    lst.apply_theme(_theme())
    lst.max_lanes = 4
    lst.set_model(wide_model(12, 4))
    st = lst.style
    # four lanes + the overflow column for the stubs, nothing more
    assert lst.widths["graph"] == 5 * st.lane_w + 2 * st.pad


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


def test_a_new_font_or_scale_resizes_the_rows_and_the_scroll_unit(listing: Any) -> None:
    lst, _panel, _frame = listing
    lst.apply_theme(_theme())
    lst.set_model(wide_model(20, 24))
    h = lst.row_height
    assert lst.GetScrollPixelsPerUnit()[1] == h
    font = lst.GetFont()
    font.SetFractionalPointSize(font.GetFractionalPointSize() * 2)
    lst.SetFont(font)
    lst.apply_theme(_theme())  # a theme change rebuilds the style
    assert lst.row_height > h
    assert lst.GetScrollPixelsPerUnit()[1] == lst.row_height
    h2 = lst.row_height
    font.SetFractionalPointSize(font.GetFractionalPointSize() / 2)
    lst.SetFont(font)
    lst.GetEventHandler().ProcessEvent(wx.DPIChangedEvent())
    assert lst.row_height < h2
    assert lst.GetScrollPixelsPerUnit()[1] == lst.row_height
    render(lst)


def test_a_200k_row_history_scrolls_and_paints_its_last_page(listing: Any) -> None:
    lst, _panel, _frame = listing
    lst.apply_theme(_theme())
    n = 200_000
    rows = []
    for i in range(n):
        parents = (f"c{i + 1}",) if i + 1 < n else ()
        if i % 50 == 0 and i + 3 < n:
            parents = (f"c{i + 1}", f"c{i + 3}")  # now and then a merge
        rows.append(commit(f"c{i}", *parents))
    model = LogModel()
    layout = GraphLayout(24)
    for k in range(0, n, 2000):
        part = rows[k : k + 2000]
        model.extend(part, layout.feed(part))
    t0 = time.perf_counter()
    lst.set_model(model)
    assert lst.row_total() == n
    assert time.perf_counter() - t0 < 1.0  # setting the count is O(1)
    chosen: list[str | None] = []
    lst.on_select = lambda r: chosen.append(r.oid if r else None)

    def key(code: int) -> None:
        evt = wx.KeyEvent(wx.wxEVT_KEY_DOWN)
        evt.SetKeyCode(code)
        lst.GetEventHandler().ProcessEvent(evt)

    key(wx.WXK_END)
    assert lst.selected_oid() == f"c{n - 1}"
    assert lst.end_row() == n and lst.first_row() > n - 100
    t0 = time.perf_counter()
    bmp = render(lst)  # the last page
    assert time.perf_counter() - t0 < 1.0
    assert len(colours_in(bmp, lst.widths["graph"] + 10, lst.widths["graph"] + 200)) > 1
    key(wx.WXK_PAGEUP)
    assert lst.selection < n - 1
    back = lst.selection
    key(wx.WXK_PAGEDOWN)
    assert lst.selection > back
    key(wx.WXK_HOME)
    assert lst.selected_oid() == "c0" and lst.first_row() == 0
    key(wx.WXK_PAGEDOWN)
    assert 5 < lst.selection < 100
    render(lst)
