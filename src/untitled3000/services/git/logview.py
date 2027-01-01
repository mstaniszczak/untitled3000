"""Pure parts of the Git Log view (``ui/git/log_*``): the loaded list, how a row reads (dates,
ref badges, accessible name), the lane colours and the loader that feeds the list in portions.
No wx; see ``docs/dev/git.md`` ("History", "UI side")."""

from __future__ import annotations

import contextlib
import time
from collections.abc import Callable, Iterable, Sequence
from typing import TYPE_CHECKING, Literal

from untitled3000.services.git.graph import STRAIGHT, STUB, GraphLayout, RowGraph, Segment
from untitled3000.services.git.models import LogRow, RefInfo, RefLabel, RefNode

if TYPE_CHECKING:
    from untitled3000.core.theme import Theme
    from untitled3000.services.git.history import LogFilters
    from untitled3000.services.git.repo import GitRepo

#: how many ref badges a row shows before "+N"
MAX_BADGES = 3
#: rows per portion of a load: the list paints as soon as git has written the first ones
LOAD_PORTION = 1000

# ---------------------------------------------------------------------------- lane colours

#: Lane colours readable on a light and on a dark background (the colour index of a lane is
#: taken modulo the palette size); the dark variants are lighter.
LANE_COLOURS_LIGHT: tuple[str, ...] = (
    "#1f6fd0", "#d1342f", "#17884f", "#c27a00", "#7c4dcc", "#c2307a", "#0e8a9c", "#6a8f0a",
)  # fmt: skip
LANE_COLOURS_DARK: tuple[str, ...] = (
    "#58a6ff", "#ff7b72", "#3fb950", "#e3b341", "#bc8cff", "#f778ba", "#39c5cf", "#a5d65a",
)  # fmt: skip


def lane_palette(dark: bool) -> tuple[str, ...]:
    return LANE_COLOURS_DARK if dark else LANE_COLOURS_LIGHT


#: least contrast ratio (WCAG) of a lane colour against the list's background
LANE_MIN_CONTRAST = 3.0
#: theme colours lanes are taken from, in this order: ``ui`` keys, then scope foregrounds
_LANE_UI_KEYS = ("git_modified", "git_deleted", "git_added", "diagnostic_warning", "palette_match")
_LANE_SCOPES = ("keyword", "function", "string", "number", "type", "constant")
LANE_COUNT = 8


def _rgb(c: str) -> tuple[int, int, int]:
    return int(c[1:3], 16), int(c[3:5], 16), int(c[5:7], 16)


def _hex(rgb: tuple[float, float, float]) -> str:
    r, g, b = (max(0, min(255, round(v))) for v in rgb)
    return f"#{r:02x}{g:02x}{b:02x}"


def _luminance(rgb: tuple[int, int, int]) -> float:
    def lin(v: int) -> float:
        x = v / 255
        return x / 12.92 if x <= 0.03928 else ((x + 0.055) / 1.055) ** 2.4

    r, g, b = rgb
    return 0.2126 * lin(r) + 0.7152 * lin(g) + 0.0722 * lin(b)


def contrast_ratio(a: str, b: str) -> float:
    """WCAG contrast ratio of two ``#rrggbb`` colours (1 to 21)."""
    la, lb = _luminance(_rgb(a)), _luminance(_rgb(b))
    hi, lo = max(la, lb), min(la, lb)
    return (hi + 0.05) / (lo + 0.05)


def with_contrast(colour: str, background: str, minimum: float = LANE_MIN_CONTRAST) -> str:
    """``colour`` moved towards black or white (whichever contrasts more with the background)
    until it has ``minimum`` contrast against ``background``; the hue stays."""
    if contrast_ratio(colour, background) >= minimum:
        return colour
    target = (
        (0.0, 0.0, 0.0)
        if contrast_ratio("#000000", background) >= contrast_ratio("#ffffff", background)
        else (255.0, 255.0, 255.0)
    )
    r, g, b = _rgb(colour)
    for step in range(1, 21):
        t = step / 20
        c = _hex(tuple(v + (w - v) * t for v, w in zip((r, g, b), target, strict=True)))  # type: ignore[arg-type]
        if contrast_ratio(c, background) >= minimum:
            return c
    return _hex(target)


def _far(a: str, b: str) -> bool:
    (r1, g1, b1), (r2, g2, b2) = _rgb(a), _rgb(b)
    return (r1 - r2) ** 2 + (g1 - g2) ** 2 + (b1 - b2) ** 2 >= 60**2


def theme_lane_palette(theme: Theme) -> tuple[str, ...]:
    """Lane colours of ``theme``: ``git_lane_0`` .. ``git_lane_7`` when the theme defines them,
    else derived from its accent colours (git, diagnostics, syntax). Every colour has at least
    :data:`LANE_MIN_CONTRAST` against the theme's background and the colours are told apart;
    the built-in palette fills up what the theme does not give. Always :data:`LANE_COUNT`."""
    bg = theme.ui.get("background", "#1e1e1e" if theme.dark else "#ffffff")
    wanted: list[str] = [
        theme.ui[k] for k in (f"git_lane_{i}" for i in range(LANE_COUNT)) if k in theme.ui
    ]
    if not wanted:
        wanted = [theme.ui[k] for k in _LANE_UI_KEYS if k in theme.ui]
        for name in _LANE_SCOPES:
            fg = theme.scopes.get(name)
            if fg is not None and fg.fg:
                wanted.append(fg.fg)
    out: list[str] = []
    for c in (*wanted, *lane_palette(theme.dark)):
        c = with_contrast(c, bg)
        if all(_far(c, o) for o in out):
            out.append(c)
        if len(out) == LANE_COUNT:
            return tuple(out)
    for c in lane_palette(theme.dark):  # not enough distinct colours: repeat the built-in ones
        if len(out) == LANE_COUNT:
            break
        out.append(with_contrast(c, bg))
    return tuple(out)


# ---------------------------------------------------------------------------- dates


def relative_date(ts: int, now: float) -> str:
    """``just now`` / ``5 min ago`` / ``3 h ago`` / ``4 d ago``; from a week on the date
    (``2026-11-30``, local time). A time in the future (a skewed clock) is a date."""
    age = now - ts
    if age < -300 or age >= 7 * 86400:
        return absolute_date(ts, with_time=False)
    if age < 60:
        return "just now"
    if age < 3600:
        return f"{int(age // 60)} min ago"
    if age < 86400:
        return f"{int(age // 3600)} h ago"
    return f"{int(age // 86400)} d ago"


def absolute_date(ts: int, *, with_time: bool = True) -> str:
    """Local time, ``2026-11-30 14:05:09`` (or only the date)."""
    try:
        t = time.localtime(ts)
    except OverflowError, OSError, ValueError:
        return "?"
    return time.strftime("%Y-%m-%d %H:%M:%S" if with_time else "%Y-%m-%d", t)


# ---------------------------------------------------------------------------- badges

_BADGE_ORDER: dict[str, int] = {"head": 0, "branch": 1, "remote": 2, "tag": 3}


def ref_badges(refs: Sequence[RefLabel], limit: int = MAX_BADGES) -> tuple[list[RefLabel], int]:
    """The badges a row shows and how many more there are (``+N``). The checked-out branch
    (and a detached HEAD) first, then local branches, remote branches and tags; ``refs/stash``
    and the like are no badges."""
    shown = [r for r in refs if r.kind in _BADGE_ORDER]
    shown.sort(key=lambda r: (not r.current, _BADGE_ORDER[r.kind]))  # stable
    if len(shown) <= limit:
        return shown, 0
    return shown[:limit], len(shown) - limit


def badge_text(ref: RefLabel) -> str:
    return "HEAD" if ref.kind == "head" else ref.name


def row_name(row: LogRow, now: float) -> str:
    """What a screen reader says for a row: subject, author, date."""
    return f"{row.subject}, {row.author}, {relative_date(row.author_time, now)}"


# ---------------------------------------------------------------------------- ref selection


def selected_refs(nodes: Iterable[RefNode], *, head: bool = False) -> tuple[str, ...]:
    """Names for ``LogFilters.refs`` from the selected ref-tree nodes: a leaf is its ref, a
    folder all the refs below it; ``head`` adds ``HEAD``. Duplicates are dropped, order kept."""
    out: list[str] = ["HEAD"] if head else []

    def leaves(n: RefNode) -> Iterable[RefInfo]:
        if n.ref is not None:
            yield n.ref
        for c in n.children:
            yield from leaves(c)

    for node in nodes:
        for ref in leaves(node):
            if ref.full not in out:
                out.append(ref.full)
    return tuple(out)


# ---------------------------------------------------------------------------- stubs


def is_evicted_stub(graphs: Sequence[RowGraph], n: int, seg: Segment) -> bool:
    """Is ``seg`` (a ``STUB`` of row ``n``) the end of a lane that was **collapsed in this
    row**? Then the lane's line arrives from above in the node's column (the row above has
    it as a straight segment of the same colour) and must end in an arrow; other stubs (a
    branch-out or merge-in that finds no free column) start at the node."""
    if n <= 0 or seg.kind != STUB or seg.color == graphs[n].color:
        return False
    prev = graphs[n - 1]
    for s in prev.passing + prev.own:
        if s.kind == STRAIGHT and s.from_col == seg.from_col and s.color == seg.color:
            return True
    return False


def stub_partner(graphs: Sequence[RowGraph], n: int, color: int, *, forward: bool) -> int | None:
    """The other end of a collapsed lane. ``forward``: row ``n`` sends lane ``color`` into the
    collapsed lanes; the answer is the first later row where a commit arrives from a collapsed
    lane of that colour (its ``stub_in`` arrow). Backward: row ``n`` has such an arrow; the
    answer is the last earlier row with a stub segment of that colour. None when the other end
    is not loaded (yet), or is a lane of another colour (a line that joined a collapsed lane
    carries its own colour, not the lane's)."""
    total = len(graphs)
    if forward:
        for m in range(n + 1, total):
            g = graphs[m]
            if g.stub_in and g.color == color:
                return m
    else:
        for m in range(n - 1, -1, -1):
            for s in graphs[m].own:
                if s.kind == STUB and s.color == color:
                    return m
    return None


def graph_columns(model: LogModel, max_lanes: int) -> int:
    """Lane columns the graph column needs: the rightmost lane used (capped at
    ``max_lanes``) and one more for the overflow arrows when a row has stubs."""
    cols = min(model.max_col + 1, max_lanes)
    return cols + 1 if model.has_stubs else cols


# ---------------------------------------------------------------------------- the list


class LogModel:
    """The rows loaded so far, with their lanes (``graphs[i]`` belongs to ``rows[i]``)."""

    def __init__(self) -> None:
        self.rows: list[LogRow] = []
        self.graphs: list[RowGraph] = []
        self._index: dict[str, int] = {}
        #: the rightmost lane column any row uses (nodes, passing lanes, diagonals)
        self.max_col = 0
        #: some row carries a stub arrow (the overflow column is needed)
        self.has_stubs = False
        self._last_passing: tuple[Segment, ...] | None = None
        #: the load stopped at its row limit: more rows exist ("Load more")
        self.truncated = False
        #: the load is finished (nothing more arrives unless asked for)
        self.complete = False

    def __len__(self) -> int:
        return len(self.rows)

    def extend(self, rows: Sequence[LogRow], graphs: Sequence[RowGraph]) -> None:
        base = len(self.rows)
        self.rows += rows
        self.graphs += graphs
        index = self._index
        for i, r in enumerate(rows):
            index[r.oid] = base + i
        mc = self.max_col
        last = self._last_passing
        for g in graphs:
            if g.col > mc:
                mc = g.col
            if g.passing is not last:  # the same tuple object while the lanes do not change
                last = g.passing
                for s in last:
                    if s.from_col > mc:
                        mc = s.from_col
            for s in g.own:
                if s.kind == STUB:
                    self.has_stubs = True
                elif s.to_col > mc:
                    mc = s.to_col
        self.max_col = mc
        self._last_passing = last

    def index_of(self, oid: str) -> int | None:
        return self._index.get(oid)

    def row_for(self, oid: str) -> LogRow | None:
        i = self._index.get(oid)
        return self.rows[i] if i is not None else None


# ---------------------------------------------------------------------------- the loader


async def stream_history(
    repo: GitRepo,
    filters: LogFilters,
    layout: GraphLayout,
    deliver: Callable[[list[LogRow], list[RowGraph]], None],
    *,
    order: Literal["topo", "date"] = "topo",
    limit: int | None = None,
    skip: int = 0,
) -> int:
    """Read the history with one ``git log`` and call ``deliver(rows, graphs)`` for every
    portion: the lanes are laid out here (on the loop's thread, not the GUI's); ``deliver``
    only hands the result over. Returns the rows delivered. Cancelling the task kills git."""
    total = 0
    async with contextlib.aclosing(
        repo.log_stream(filters=filters, order=order, limit=limit, skip=skip, portion=LOAD_PORTION)
    ) as stream:
        async for rows in stream:
            deliver(rows, layout.feed(rows))
            total += len(rows)
    return total
