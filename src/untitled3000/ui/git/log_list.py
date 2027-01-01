"""The commit list of the Git Log view: an own-paint virtual list with a lane graph.

Why own paint (G0 spike, ``findings.md``): a stock ``wx.VListBox`` draws every row through
its own DC callbacks and already needs 26 ms per page with rows that draw nothing; this
``wx.ScrolledWindow`` (one scroll unit per row; the spike's ``VScrolledWindow`` asks a Python
callback for every row's height whenever the row count changes, 40 ms at 40 000 rows) paints
a page in ~6 ms (p95 12 ms on git/git, 87k rows) because

* only the rows in the update region are drawn, into one ``AutoBufferedPaintDC``;
* the graph column of **all** those rows goes through **one** ``GraphicsContext`` per paint
  (a context per row costs 40-190 us), with the straight lines of a colour batched into one
  ``StrokeLineSegments`` and the curves of a colour into one path;
* text is drawn with the DC (``dc.DrawText`` 12-17 us; ``gc.DrawText`` 300-420 us).

Selection, keyboard, hit-testing and the tooltip are ours. The list shows a
:class:`~untitled3000.services.git.logview.LogModel`; rows come in while it is shown
(:meth:`CommitList.rows_added`) and the scroll position stays.

Colours come from the theme (:meth:`CommitList.apply_theme`); lane colours are the palette of
``services/git/logview.py`` modulo its size. Sizes go through ``FromDIP``.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import TYPE_CHECKING, ClassVar

import wx

from untitled3000.services.git.graph import BRANCH_OUT, MERGE_IN, STRAIGHT, STUB, RowGraph
from untitled3000.services.git.logview import (
    LogModel,
    absolute_date,
    badge_text,
    graph_columns,
    is_evicted_stub,
    lane_palette,
    ref_badges,
    relative_date,
    row_name,
    stub_partner,
    theme_lane_palette,
)
from untitled3000.ui.editor.styling import colour

if TYPE_CHECKING:
    from untitled3000.core.theme import Theme
    from untitled3000.services.git.models import LogRow, RefLabel

COLUMNS = ("graph", "subject", "author", "date")
DEFAULT_WIDTHS = {"graph": 110, "subject": 560, "author": 150, "date": 110}  # DIP
MIN_WIDTH = 24  # DIP
_CACHE_MAX = 20000

# badge fill (and text) per kind: readable on a light and on a dark list
_BADGE = {
    "head": ("#1f6fd0", "#ffffff"),
    "branch": ("#2e7d50", "#ffffff"),
    "remote": ("#4a6fa5", "#ffffff"),
    "tag": ("#e3b341", "#1b1b1b"),
}


class _Style:
    """Pens, brushes, fonts and metrics of one theme / DPI: made once, used by every paint."""

    def __init__(self, win: wx.Window, theme: Theme | None) -> None:
        dark = theme.dark if theme is not None else False
        sysc = wx.SystemSettings.GetColour

        def tc(key: str, fallback: wx.Colour) -> wx.Colour:
            if theme is None:
                return fallback
            try:
                return colour(theme.color(key))
            except KeyError, ValueError:
                return fallback

        self.dark = dark
        self.bg = tc("background", sysc(wx.SYS_COLOUR_WINDOW))
        self.fg = tc("foreground", sysc(wx.SYS_COLOUR_WINDOWTEXT))
        self.dim = tc("palette_hint", wx.Colour(120, 120, 120))
        self.sel_bg = tc("selection", sysc(wx.SYS_COLOUR_HIGHLIGHT))
        self.sel_bg_off = tc("selection_inactive", sysc(wx.SYS_COLOUR_BTNFACE))
        self.sel_fg = tc("selection_foreground", sysc(wx.SYS_COLOUR_HIGHLIGHTTEXT))
        self.bg_brush = wx.Brush(self.bg)
        self.sel_brush = wx.Brush(self.sel_bg)
        self.sel_off_brush = wx.Brush(self.sel_bg_off)
        self.lane_w = win.FromDIP(12)
        self.pad = win.FromDIP(6)
        self.radius = win.FromDIP(4)
        self.pen_w = max(2, win.FromDIP(2))
        self.palette = theme_lane_palette(theme) if theme is not None else lane_palette(dark)
        self.pens = [wx.Pen(wx.Colour(c), self.pen_w) for c in self.palette]
        self.brushes = [wx.Brush(wx.Colour(c)) for c in self.palette]
        self.dim_pen = wx.Pen(self.dim, self.pen_w)
        self.dim_brush = wx.Brush(self.dim)
        self.font = win.GetFont()
        self.small = win.GetFont()
        self.small.SetFractionalPointSize(max(6.0, self.font.GetFractionalPointSize() - 1.5))
        self.badge_brushes = {k: wx.Brush(wx.Colour(v[0])) for k, v in _BADGE.items()}
        self.badge_text = {k: wx.Colour(v[1]) for k, v in _BADGE.items()}
        self.badge_pen = wx.TRANSPARENT_PEN
        self.text_h = win.GetTextExtent("Ag")[1]  # the window's own font: no DC outside a paint
        self.row_h = max(self.text_h + win.FromDIP(6), win.FromDIP(22))
        self.badge_gap = win.FromDIP(4)
        self.badge_pad = win.FromDIP(4)
        self.arrow = win.FromDIP(4)


class CommitList(wx.ScrolledWindow):
    """The virtual list. ``on_select(row or None)`` after the selection changed (click or
    key), ``on_activate(row)`` for Enter, ``on_context(row, screen position)`` for a right
    click, ``on_load_more()`` when the "load more" row is chosen."""

    def __init__(self, parent: wx.Window) -> None:
        super().__init__(parent, style=wx.BORDER_NONE | wx.WANTS_CHARS | wx.VSCROLL)
        self.SetBackgroundStyle(wx.BG_STYLE_PAINT)
        self.on_select: Callable[[LogRow | None], None] = lambda _row: None
        self.on_activate: Callable[[LogRow], None] = lambda _row: None
        self.on_context: Callable[[LogRow, wx.Point], None] = lambda _row, _pos: None
        self.on_load_more: Callable[[], None] = lambda: None
        self.model: LogModel | None = None
        self.max_lanes = 24
        self.message = ""  # shown in the middle while there are no rows ("Loading…")
        self.more_text = "Load more commits…"
        self._theme: Theme | None = None
        self._style: _Style | None = None
        self._rows = 0
        self._sel = -1  # selected row index (== len(rows): the "load more" row)
        self._widths = {k: self.FromDIP(v) for k, v in DEFAULT_WIDTHS.items()}
        self._subject_auto = True  # the subject column fills what the others leave
        self._graph_auto = True  # the graph column follows the widest lane (until resized)
        #: called after the graph column changed its width on its own (the header follows)
        self.on_auto_width: Callable[[], None] = lambda: None
        self._now = time.time()
        self._fit: dict[tuple[str, int, int], str] = {}
        self._extent: dict[tuple[int, str], int] = {}
        self._tip_key: tuple[int, str] | None = None
        self._partners: dict[tuple[int, int, bool], int] = {}  # stub arrow -> its other end
        self.Bind(wx.EVT_PAINT, self._on_paint)
        self.Bind(wx.EVT_SIZE, self._on_size)
        self.Bind(wx.EVT_LEFT_DOWN, self._on_left_down)
        self.Bind(wx.EVT_RIGHT_DOWN, self._on_right_down)
        self.Bind(wx.EVT_KEY_DOWN, self._on_key)
        self.Bind(wx.EVT_MOTION, self._on_motion)
        self.Bind(wx.EVT_SET_FOCUS, lambda e: (self.Refresh(), e.Skip()))
        self.Bind(wx.EVT_KILL_FOCUS, lambda e: (self.Refresh(), e.Skip()))
        self.Bind(wx.EVT_ERASE_BACKGROUND, lambda e: None)
        self.Bind(wx.EVT_DPI_CHANGED, self._on_dpi_changed)
        self.Bind(wx.EVT_CONTEXT_MENU, self._on_context_menu)
        self.set_row_count(0)

    # -- style --------------------------------------------------------------------------
    @property
    def style(self) -> _Style:
        if self._style is None:
            self._style = _Style(self, self._theme)
        return self._style

    def _on_dpi_changed(self, evt: wx.DPIChangedEvent) -> None:
        evt.Skip()
        self._style = None  # pens, fonts and the row height are made for the new scale
        self._fit.clear()
        self._extent.clear()
        self.set_row_count(self.row_total())
        self.fit_graph()
        self.Refresh()

    def apply_theme(self, theme: Theme) -> None:
        self._theme = theme
        self._style = None
        self._fit.clear()
        self._extent.clear()
        self.SetBackgroundColour(colour(theme.color("background")))
        self.set_row_count(self.row_total())  # the row height may have changed
        self.fit_graph()
        self.Refresh()

    @property
    def row_height(self) -> int:
        return self.style.row_h

    # -- scrolling: a plain ScrolledWindow with one scroll unit per row. A VScrolledWindow asks
    # the Python height callback for every row whenever the count changes (40 ms at 40 000
    # rows, growing while a load runs); here setting the count is O(1).
    def set_row_count(self, n: int) -> None:
        self._rows = n
        first = min(self.first_row(), max(0, n - 1))
        self.SetScrollbars(0, self.style.row_h, 0, n, 0, first, True)

    def first_row(self) -> int:
        return self.GetViewStart()[1]

    def end_row(self) -> int:
        """The first row below the visible page (rows partly visible count as visible)."""
        h = self.style.row_h
        return min(self._rows, self.first_row() + (self.GetClientSize().height + h - 1) // h)

    def scroll_to_row(self, row: int) -> None:
        self.Scroll(0, max(0, min(row, self._rows - 1)))

    # -- the model ----------------------------------------------------------------------
    def row_total(self) -> int:
        """Rows shown: the commits and, after a cut load, the "load more" row."""
        m = self.model
        if m is None:
            return 0
        return len(m.rows) + (1 if m.truncated else 0)

    def set_model(self, model: LogModel | None, *, keep_oid: str | None = None) -> None:
        """Show ``model``; ``keep_oid`` stays selected when the new list has it."""
        self.model = model
        self._partners.clear()
        self._now = time.time()
        self._sel = -1
        self.set_row_count(self.row_total())
        self.fit_graph()
        if keep_oid is not None and model is not None:
            i = model.index_of(keep_oid)
            if i is not None:
                self._sel = i
        self.Refresh()

    def rows_added(self) -> None:
        """The model grew (or got its "load more" row): keep the scroll position."""
        first = self.first_row()
        self._partners.clear()  # the other end may have been loaded now
        self._now = time.time()
        self.set_row_count(self.row_total())
        self.fit_graph()
        if self._rows and first < self._rows:
            self.scroll_to_row(first)
        self.Refresh()

    def set_message(self, text: str) -> None:
        self.message = text
        self.Refresh()

    # -- selection / scrolling ----------------------------------------------------------
    @property
    def selection(self) -> int:
        return self._sel

    def selected_row(self) -> LogRow | None:
        m = self.model
        if m is not None and 0 <= self._sel < len(m.rows):
            return m.rows[self._sel]
        return None

    def selected_oid(self) -> str | None:
        r = self.selected_row()
        return r.oid if r is not None else None

    def top_oid(self) -> str | None:
        m = self.model
        first = self.first_row()
        if m is not None and 0 <= first < len(m.rows):
            return m.rows[first].oid
        return None

    def scroll_to_oid(self, oid: str) -> bool:
        i = self.model.index_of(oid) if self.model is not None else None
        if i is None:
            return False
        self.scroll_to_row(i)
        self.Refresh()
        return True

    def select_oid(self, oid: str, *, notify: bool = True) -> bool:
        """Select the commit ``oid`` (scrolled into view); False when it is not loaded."""
        i = self.model.index_of(oid) if self.model is not None else None
        if i is None:
            return False
        self.select_index(i, notify=notify)
        return True

    def select_index(self, index: int, *, notify: bool = True) -> None:
        total = self.row_total()
        if total == 0:
            return
        index = max(0, min(index, total - 1))
        changed = index != self._sel
        self._sel = index
        self._reveal(index)
        self.Refresh()
        if changed:
            row = self.selected_row()
            self.SetName(row_name(row, self._now) if row is not None else "Commits")
            if notify:
                self.on_select(row)

    def move(self, delta: int) -> None:
        """Select the row ``delta`` rows further (the keys Down / Up and ``j`` / ``k``)."""
        total = self.row_total()
        if total:
            cur = self._sel
            self._choose(0 if cur < 0 else max(0, min(cur + delta, total - 1)))

    def clear_selection(self) -> None:
        self._sel = -1
        self.Refresh()

    def _reveal(self, index: int) -> None:
        first, last = self.first_row(), self.end_row()
        if index < first:
            self.scroll_to_row(index)
        elif index >= last - 1:
            # the row ends the page: scroll so it is the last whole row
            page = max(1, last - first - 1)
            self.scroll_to_row(max(0, index - page + 1))

    # -- columns ------------------------------------------------------------------------
    @property
    def widths(self) -> dict[str, int]:
        return dict(self._widths)

    def set_widths(self, widths: dict[str, int], *, subject_auto: bool | None = None) -> None:
        for k, v in widths.items():
            if k in self._widths:
                self._widths[k] = max(self.FromDIP(MIN_WIDTH), int(v))
                if k == "graph":
                    self._graph_auto = False  # the user's width (or a remembered one) wins
        if subject_auto is not None:
            self._subject_auto = subject_auto
        self._fit.clear()
        self.Refresh()

    @property
    def subject_auto(self) -> bool:
        return self._subject_auto

    @property
    def graph_auto(self) -> bool:
        return self._graph_auto

    def fit_graph(self) -> bool:
        """Make the graph column as wide as the lanes seen so far need (``max_lanes`` caps
        it), unless the user set its width. True when the width changed."""
        m = self.model
        if not self._graph_auto or m is None:
            return False
        st = self.style
        new = max(
            self.FromDIP(MIN_WIDTH),
            graph_columns(m, self.max_lanes) * st.lane_w + 2 * st.pad,
        )
        if new == self._widths["graph"]:
            return False
        self._widths["graph"] = new
        self.fill_subject()
        self._fit.clear()
        self.on_auto_width()
        return True

    def fill_subject(self) -> bool:
        """Give the subject column what the other three leave (while the user has not set
        it). True when its width changed."""
        if not self._subject_auto:
            return False
        w = self.GetClientSize().width
        rest = w - self._widths["graph"] - self._widths["author"] - self._widths["date"]
        new = max(self.FromDIP(120), rest)
        if new == self._widths["subject"]:
            return False
        self._widths["subject"] = new
        return True

    def _on_size(self, evt: wx.SizeEvent) -> None:
        self.fill_subject()
        self.Refresh()
        evt.Skip()

    # -- painting -----------------------------------------------------------------------
    def _on_paint(self, _evt: wx.PaintEvent) -> None:
        dc = wx.AutoBufferedPaintDC(self)
        self.render(dc, self.GetUpdateRegion().GetBox())

    def render(self, dc: wx.DC, box: wx.Rect | None = None) -> None:
        """Draw the visible rows (those in ``box``, default all) into ``dc``: the paint
        handler's body, also used to draw a page into a memory DC."""
        st = self.style
        dc.SetBackground(st.bg_brush)
        dc.Clear()
        model = self.model
        total = self.row_total()
        if model is None or total == 0:
            self._paint_message(dc, st)
            return
        h = st.row_h
        width = self.GetClientSize().width
        first = self.first_row()
        last = min(self.end_row(), total)
        if box is not None and box.height > 0:
            lo = max(first, first + box.y // h)
            hi = min(last, first + (box.y + box.height) // h + 1)
        else:
            lo, hi = first, last
        if lo >= hi:
            return
        focused = self.HasFocus()
        # selection background
        if lo <= self._sel < hi:
            dc.SetPen(wx.TRANSPARENT_PEN)
            dc.SetBrush(st.sel_brush if focused else st.sel_off_brush)
            dc.DrawRectangle(0, (self._sel - first) * h, width, h)
        nrows = len(model.rows)
        gend = min(hi, nrows)
        if lo < gend:
            self._paint_graph(dc, st, model, lo, gend, first)
        self._paint_text(dc, st, model, lo, hi, first, width, focused)

    def _paint_message(self, dc: wx.DC, st: _Style) -> None:
        if not self.message:
            return
        dc.SetFont(st.font)
        dc.SetTextForeground(st.dim)
        w, h = self.GetClientSize()
        tw, th = dc.GetTextExtent(self.message)
        dc.DrawText(self.message, max(st.pad, (w - tw) // 2), max(st.pad, (h - th) // 3))

    def _paint_graph(
        self, dc: wx.DC, st: _Style, model: LogModel, lo: int, hi: int, first: int
    ) -> None:
        """The graph column of rows ``lo..hi``: one GraphicsContext, lines batched by
        colour, then curves, then the nodes on top."""
        gc = wx.GraphicsContext.CreateFromUnknownDC(dc)
        h = st.row_h
        gw = self._widths["graph"]
        gc.Clip(0, (lo - first) * h, gw, (hi - lo) * h)
        palette_n = len(st.pens)
        pad = st.pad
        lw = st.lane_w
        base = pad + lw // 2
        lines: dict[int, tuple[list[tuple[float, float]], list[tuple[float, float]]]] = {}
        curves: dict[int, wx.GraphicsPath] = {}
        nodes: list[tuple[int, int, int, bool, bool]] = []  # x, y, colour, merge, selected
        # arrow triangles per colour: (x, y, direction) with direction 0 = down (a line comes
        # in from the collapsed lanes), 1 = right (a line leaves towards them)
        arrows: dict[int, list[tuple[float, float, int]]] = {}
        graphs = model.graphs
        rows = model.rows
        r = st.radius
        for n in range(lo, hi):
            g: RowGraph = graphs[n]
            y0 = (n - first) * h
            y1 = y0 + h
            ym = y0 + h // 2
            cx = base + g.col * lw
            if g.top and not g.stub_in:
                _line(lines, g.color % palette_n, cx, y0, cx, ym)
            elif g.stub_in:  # the node's lane came from the collapsed lanes
                arrows.setdefault(g.color % palette_n, []).append((cx, ym - r - 2, 0))
            for seg in g.passing:
                x = base + seg.from_col * lw
                _line(lines, seg.color % palette_n, x, y0, x, y1)
            stubs = 0
            for seg in g.own:
                c = seg.color % palette_n
                xa = base + seg.from_col * lw
                if seg.kind == STRAIGHT:
                    _line(lines, c, xa, ym, xa, y1)
                elif seg.kind in (MERGE_IN, BRANCH_OUT):
                    xb = base + seg.to_col * lw
                    path = curves.get(c)
                    if path is None:
                        path = curves[c] = gc.CreatePath()
                    mid = (ym + y1) / 2
                    path.MoveToPoint(xa, ym)
                    path.AddCurveToPoint(xa, mid, xb, mid, xb, y1)
                elif seg.kind == STUB:
                    # ``from_col`` is the node's column. A lane collapsed in this row arrives
                    # from above and ends here; the arrow points to the overflow side.
                    if is_evicted_stub(graphs, n, seg):
                        _line(lines, c, xa, y0, xa, ym)
                    ax = xa + r + 3 + stubs * (st.arrow + 2)
                    arrows.setdefault(c, []).append((ax, ym, 1))
                    stubs += 1
            nodes.append((cx, ym, g.color % palette_n, len(rows[n].parents) > 1, n == self._sel))
        for c, (begin, end) in lines.items():
            gc.SetPen(st.pens[c])
            gc.StrokeLineSegments(begin, end)
        for c, path in curves.items():
            gc.SetPen(st.pens[c])
            gc.StrokePath(path)
        for x, y, c, merge, selected in nodes:
            gc.SetPen(st.pens[c])
            if merge:
                gc.SetBrush(st.sel_brush if selected else st.bg_brush)
                gc.DrawRectangle(x - r, y - r, 2 * r, 2 * r)
            else:
                gc.SetBrush(st.brushes[c])
                gc.DrawEllipse(x - r, y - r, 2 * r, 2 * r)
        if arrows:
            gc.SetPen(wx.TRANSPARENT_PEN)
            a = st.arrow
            for c, items in arrows.items():
                path = gc.CreatePath()
                for x, y, direction in items:
                    if direction == 0:
                        path.MoveToPoint(x - a, y - a)
                        path.AddLineToPoint(x + a, y - a)
                        path.AddLineToPoint(x, y + 1)
                    else:
                        path.MoveToPoint(x, y - a)
                        path.AddLineToPoint(x + a + 1, y)
                        path.AddLineToPoint(x, y + a)
                    path.CloseSubpath()
                gc.SetBrush(st.brushes[c])
                gc.FillPath(path)
        gc.ResetClip()
        del gc

    def _text_w(self, dc: wx.DC, font_id: int, text: str) -> int:
        key = (font_id, text)
        w = self._extent.get(key)
        if w is None:
            if len(self._extent) > _CACHE_MAX:
                self._extent.clear()
            w = self._extent[key] = dc.GetTextExtent(text)[0]
        return w

    def _fit_text(self, dc: wx.DC, font_id: int, text: str, avail: int) -> str:
        if avail <= 0:
            return ""
        w = self._text_w(dc, font_id, text)
        if w <= avail:
            return text
        key = (text, font_id, avail)
        hit = self._fit.get(key)
        if hit is not None:
            return hit
        n = int(len(text) * avail / max(w, 1)) - 1
        s = ""
        while n > 0:
            s = text[:n].rstrip() + "\u2026"
            if dc.GetTextExtent(s)[0] <= avail:
                break
            n -= max(1, n // 12)
        else:
            s = ""
        if len(self._fit) > _CACHE_MAX:
            self._fit.clear()
        self._fit[key] = s
        return s

    def _paint_text(
        self,
        dc: wx.DC,
        st: _Style,
        model: LogModel,
        lo: int,
        hi: int,
        first: int,
        width: int,
        focused: bool,
    ) -> None:
        h = st.row_h
        gw, sw, aw = self._widths["graph"], self._widths["subject"], self._widths["author"]
        pad = st.pad
        nrows = len(model.rows)
        # pass 1: ref badges (small font); remember where each row's subject starts
        starts: dict[int, int] = {}
        dc.SetFont(st.small)
        bh = h - 2 * self.FromDIP(3)
        for n in range(lo, min(hi, nrows)):
            row = model.rows[n]
            x = gw + pad
            if row.refs:
                shown, more = ref_badges(row.refs)
                y = (n - first) * h
                limit = gw + sw - pad
                items: list[tuple[str, str]] = [(badge_text(r), _kind(r)) for r in shown]
                if more:
                    items.append((f"+{more}", "more"))
                for text, kind in items:
                    bw = self._text_w(dc, 2, text) + 2 * st.badge_pad
                    if x + bw > limit:
                        break
                    if kind == "more":
                        dc.SetTextForeground(st.dim)
                    else:
                        dc.SetPen(st.badge_pen)
                        dc.SetBrush(st.badge_brushes[kind])
                        dc.DrawRoundedRectangle(x, y + (h - bh) // 2, bw, bh, self.FromDIP(3))
                        dc.SetTextForeground(st.badge_text[kind])
                    th = dc.GetCharHeight()
                    dc.DrawText(text, x + st.badge_pad, y + (h - th) // 2)
                    x += bw + st.badge_gap
            starts[n] = x
        # pass 2: subject, author, date (normal font)
        dc.SetFont(st.font)
        ty = (h - st.text_h) // 2
        for n in range(lo, hi):
            y = (n - first) * h + ty
            selected = n == self._sel and focused
            if n >= nrows:  # the "load more" row
                dc.SetTextForeground(st.sel_fg if selected else st.dim)
                dc.DrawText(f"{self.more_text} ({nrows})", gw + pad, y)
                continue
            row = model.rows[n]
            fg = st.sel_fg if selected else st.fg
            dim = st.sel_fg if selected else st.dim
            x = starts.get(n, gw + pad)
            dc.SetTextForeground(fg)
            dc.DrawText(self._fit_text(dc, 1, row.subject, gw + sw - pad - x), x, y)
            dc.SetTextForeground(dim)
            dc.DrawText(self._fit_text(dc, 3, row.author, aw - 2 * pad), gw + sw + pad, y)
            when = relative_date(row.author_time, self._now)
            dc.DrawText(when, gw + sw + aw + pad, y)

    # -- mouse / keys ---------------------------------------------------------------------
    def hit_row(self, y: int) -> int:
        """The row at window y (-1: none)."""
        n = self.first_row() + y // max(1, self.style.row_h)
        return n if 0 <= n < self.row_total() else -1

    def _choose(self, index: int) -> None:
        m = self.model
        if m is not None and index == len(m.rows) < self.row_total():  # the "load more" row
            self._sel = index
            self.Refresh()
            self.on_load_more()
            return
        self.select_index(index)

    def stub_at(self, x: int, y: int) -> tuple[int, int, bool] | None:
        """The stub arrow under window point ``(x, y)``: ``(row, lane colour, leaves)``
        with ``leaves`` true for an arrow where the lane goes into the collapsed lanes
        (pointing right), false for the one where a commit arrives from them. None when no
        arrow is there. The geometry is the paint's."""
        m = self.model
        i = self.hit_row(y)
        if m is None or i < 0 or i >= len(m.rows) or x >= self._widths["graph"]:
            return None
        st = self.style
        g = m.graphs[i]
        h, r, a = st.row_h, st.radius, st.arrow
        ym = (i - self.first_row()) * h + h // 2
        base = st.pad + st.lane_w // 2
        cx = base + g.col * st.lane_w
        near = a + 2
        if g.stub_in and abs(x - cx) <= near and abs(y - (ym - r - 2)) <= near:
            return i, g.color, False
        stubs = 0
        for seg in g.own:
            if seg.kind != STUB:
                continue
            ax = base + seg.from_col * st.lane_w + r + 3 + stubs * (a + 2)
            stubs += 1
            if abs(x - ax) <= near and abs(y - ym) <= near:
                return i, seg.color, True
        return None

    def stub_other(self, row: int, color: int, leaves: bool) -> int:
        """The row at the other end of the lane of an arrow, -1 when it is not loaded. The
        search reads rows, so it runs once per arrow (a click, a new tooltip) and is kept until
        the list changes."""
        key = (row, color, leaves)
        hit = self._partners.get(key)
        if hit is None:
            m = self.model
            found = stub_partner(m.graphs, row, color, forward=leaves) if m is not None else None
            hit = self._partners[key] = -1 if found is None else found
        return hit

    @staticmethod
    def stub_tip(row: int, other: int, leaves: bool) -> str:
        where = (
            "" if other < 0 else f"; {abs(other - row)} rows {'away' if other > row else 'above'}"
        )
        if leaves:
            return f"Branch continues \u2014 lane collapsed{where}"
        return f"Branch comes from a collapsed lane{where}"

    def _on_left_down(self, evt: wx.MouseEvent) -> None:
        self.SetFocus()
        stub = self.stub_at(evt.GetX(), evt.GetY())
        if stub is not None:
            other = self.stub_other(*stub)
            if other >= 0:
                self.select_index(other)  # the other end of the collapsed lane
                evt.Skip(False)
                return
        i = self.hit_row(evt.GetY())
        if i >= 0:
            self._choose(i)
        evt.Skip(False)

    def _on_right_down(self, evt: wx.MouseEvent) -> None:
        self.SetFocus()
        i = self.hit_row(evt.GetY())
        if i < 0 or self.model is None or i >= len(self.model.rows):
            return
        if i != self._sel:
            self.select_index(i)
        self.on_context(self.model.rows[i], self.ClientToScreen(evt.GetPosition()))

    def _on_context_menu(self, evt: wx.ContextMenuEvent) -> None:
        # the keyboard's menu key / Shift+F10: at the selected row
        pos = evt.GetPosition()
        if pos != wx.DefaultPosition:
            return  # a mouse right click: handled in _on_right_down
        row = self.selected_row()
        if row is None:
            return
        st = self.style
        y = (self._sel - self.first_row() + 1) * st.row_h
        self.on_context(row, self.ClientToScreen(wx.Point(self.style.pad, y)))

    def _on_key(self, evt: wx.KeyEvent) -> None:
        total = self.row_total()
        key = evt.GetKeyCode()
        page = max(1, self.end_row() - self.first_row() - 1)
        cur = self._sel
        if total == 0:
            evt.Skip()
            return
        if key == wx.WXK_DOWN:
            self._choose(0 if cur < 0 else min(cur + 1, total - 1))
        elif key == wx.WXK_UP:
            self._choose(0 if cur < 0 else max(cur - 1, 0))
        elif key == wx.WXK_PAGEDOWN:
            self._choose(min(max(cur, 0) + page, total - 1))
        elif key == wx.WXK_PAGEUP:
            self._choose(max(max(cur, 0) - page, 0))
        elif key == wx.WXK_HOME:
            self._choose(0)
        elif key == wx.WXK_END:
            self._choose(total - 1)
        elif key in (wx.WXK_RETURN, wx.WXK_NUMPAD_ENTER):
            row = self.selected_row()
            if row is not None:
                self.on_activate(row)
        else:
            evt.Skip()

    def _on_motion(self, evt: wx.MouseEvent) -> None:
        evt.Skip()
        m = self.model
        i = self.hit_row(evt.GetY())
        if m is None or i < 0 or i >= len(m.rows):
            key = None
            tip: str | None = ""
        else:
            row = m.rows[i]
            x = evt.GetX()
            w = self._widths
            if x >= w["graph"] + w["subject"] + w["author"]:
                tip = absolute_date(row.author_time)
                key = (i, "date")
            elif x >= w["graph"]:
                tip = f"{row.short_oid}  {row.subject}"
                key = (i, "subject")
            else:
                stub = self.stub_at(x, evt.GetY())
                if stub is not None:
                    tip, key = None, (i, f"stub{stub[2]}{stub[1]}")  # the text is made below
                else:
                    tip, key = "", (i, "graph")
        if key != self._tip_key:
            self._tip_key = key
            if tip is None:
                stub = self.stub_at(evt.GetX(), evt.GetY())
                tip = self.stub_tip(stub[0], self.stub_other(*stub), stub[2]) if stub else ""
            self.SetToolTip(tip)


def _kind(ref: RefLabel) -> str:
    return "head" if ref.current or ref.kind == "head" else ref.kind


def _line(
    lines: dict[int, tuple[list[tuple[float, float]], list[tuple[float, float]]]],
    colour_index: int,
    x0: float,
    y0: float,
    x1: float,
    y1: float,
) -> None:
    pair = lines.get(colour_index)
    if pair is None:
        pair = lines[colour_index] = ([], [])
    pair[0].append((x0, y0))
    pair[1].append((x1, y1))


class CommitListPanel(wx.Panel):
    """The header (column titles, resizable) above a :class:`CommitList`. The list's column
    widths are the truth; the header follows them (rebuilt when they change without a drag)."""

    TITLES: ClassVar[dict[str, str]] = {
        "graph": "Graph",
        "subject": "Subject",
        "author": "Author",
        "date": "Date",
    }

    def __init__(self, parent: wx.Window) -> None:
        super().__init__(parent)
        self.list = CommitList(self)
        self.header = wx.HeaderCtrlSimple(self, style=0)
        #: ``(widths, subject_auto)`` after the user resized a column
        self.on_widths_changed: Callable[[dict[str, int], bool], None] = lambda w, a: None
        self._shown: dict[str, int] = {}
        self._sync_header()
        sizer = wx.BoxSizer(wx.VERTICAL)
        sizer.Add(self.header, 0, wx.EXPAND)
        sizer.Add(self.list, 1, wx.EXPAND)
        self.SetSizer(sizer)
        self.header.Bind(wx.EVT_HEADER_RESIZING, self._on_resizing)
        self.header.Bind(wx.EVT_HEADER_END_RESIZE, self._on_end_resize)
        self.list.Bind(wx.EVT_SIZE, self._on_list_size)
        self.list.on_auto_width = self._sync_header

    def _on_resizing(self, evt: wx.HeaderCtrlEvent) -> None:
        key = COLUMNS[evt.GetColumn()]
        self.list.set_widths({key: evt.GetWidth()}, subject_auto=self._auto_after(key))
        self._shown = self.list.widths  # the header is being dragged: it shows this already
        evt.Skip()

    def _auto_after(self, key: str) -> bool:
        return self.list.subject_auto and key != "subject"

    def _on_end_resize(self, evt: wx.HeaderCtrlEvent) -> None:
        evt.Skip()
        self.list.fill_subject()
        self._sync_header()
        widths = self.list.widths
        if self.list.graph_auto:
            del widths["graph"]  # not remembered: it follows the lanes
        self.on_widths_changed(widths, self.list.subject_auto)

    def _on_list_size(self, evt: wx.SizeEvent) -> None:
        evt.Skip()
        self._sync_header()

    def set_widths(self, widths: dict[str, int], subject_auto: bool) -> None:
        self.list.set_widths(widths, subject_auto=subject_auto)
        self.list.fill_subject()
        self._sync_header()

    def _sync_header(self) -> None:
        w = self.list.widths
        if w == self._shown:
            return
        self._shown = w
        self.header.Freeze()
        self.header.DeleteAllColumns()
        for key in COLUMNS:
            self.header.AppendColumn(
                wx.HeaderColumnSimple(self.TITLES[key], w[key], wx.ALIGN_LEFT, wx.COL_RESIZABLE)
            )
        self.header.Thaw()
