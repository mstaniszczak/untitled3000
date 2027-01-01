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
