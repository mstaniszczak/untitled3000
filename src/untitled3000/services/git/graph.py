"""Incremental lane layout of a commit graph (the "graph" column of the Git Log view).

Rows arrive newest first (``--topo-order`` / ``--date-order``: every commit comes before its
parents) in portions; :class:`GraphLayout` keeps the *active lanes* between portions. A lane
is a column that waits for one commit: the parent that a commit shown earlier points at.

For every row :meth:`GraphLayout.feed` returns a :class:`RowGraph`: the column and colour of
the commit's node, ``top`` (a line enters the node from above, in the node's column) and the
segments of the row (:attr:`RowGraph.segments`). A row is self-contained: a ``STRAIGHT``
segment in another column than the node's is a lane passing behind the row (full height), in
the node's column it is the line from the node down; ``MERGE_IN`` / ``BRANCH_OUT`` run
diagonally from the node (centre of the row) to the bottom of the row in the other column::

    * M (A, B)   node col 0, 0 straight, 0>1 branch-out   (B's lane opens)
    |\
    * |  A       node col 0, 0 straight, 1 straight
    | *  B       node col 1, 0 straight, 1>0 merge-in    (R already waits in lane 0)
    |/
    *    R       node col 0, top, no segments

Rules: a commit takes the lane that waits for it (a new lane when no commit shown so far
points at it); its first parent keeps that lane (and its colour); each further parent joins the
lane that already waits for it (``merge-in``) or opens a new one (``branch-out``). A first
parent that already has a lane ends the node's lane (``merge-in``). Every edge costs O(1): a
dict maps a commit id to its lane.
Own algorithm (the classic "active lanes" walk); no code of gitk or git-graph is used.

Width cap and display columns. A lane has a **logical id** (a counter; also its colour) that
never changes; the **display column** is separate and only exists for *visible* lanes
(``max_lanes`` columns, the lowest free one is taken first). A node is always drawn in a real
column ``< max_lanes``. When a commit needs a column (a tip, or its lane is collapsed) and none
is free, the visible lane that was *touched longest ago* (a node placed in it, a parent
assigned, a line merged in; passing rows do not count) is collapsed: its line leaves in this
row as a :data:`STUB` arrow (``Segment(col, max_lanes, ...)``) and its column goes to the
node. A collapsed lane stays reserved (later rows still join it: a merge-in to it is a stub
too); a commit found in a collapsed lane gets ``stub_in`` (an arrow above its node). A branch-out
without a free column is created collapsed (a stub, nobody is evicted). The overflow column
``max_lanes`` only ever holds arrows.
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Iterable
from heapq import heappop, heappush
from typing import NamedTuple, Protocol

DEFAULT_MAX_LANES = 24  # proposed default of ``git.log.max_lanes``

# Segment kinds
STRAIGHT = 0  # a lane passes (or the node's lane continues): from == to
MERGE_IN = 1  # the line from the node joins a lane that already waits for the parent
BRANCH_OUT = 2  # the node opens a new lane for a further parent (``to`` is the new lane)
STUB = 3  # a line leaves to / enters from the collapsed lanes: an arrow in the overflow column


class Segment(NamedTuple):
    """A line of the lower half of a row, from the top of the row (``from_col``) to the
    bottom (``to_col``). Columns are 0-based; ``max_lanes`` is the overflow column."""

    from_col: int
    to_col: int
    color: int  # index; the renderer takes it modulo its palette size
    kind: int  # STRAIGHT | MERGE_IN | BRANCH_OUT | STUB


class RowGraph(NamedTuple):
    """One row. ``passing`` (lanes that run behind the row, full height; usually the same
    tuple object as in the row above) and ``own`` (the lower half of the node: the line to
    its first parent in the node's lane, diagonals to other lanes, stubs) together are the
    lower half; ``segments`` joins them."""

    col: int  # the node's column, always < max_lanes
    color: int
    passing: tuple[Segment, ...]
    own: tuple[Segment, ...]
    top: bool  # a line comes into the node from above (it has a child in the list)
    stub_in: bool  # ... but from a collapsed lane: an arrow above the node

    @property
    def segments(self) -> tuple[Segment, ...]:
        return self.passing + self.own


class HasParents(Protocol):
    @property
    def oid(self) -> str: ...
    @property
    def parents(self) -> tuple[str, ...]: ...


class GraphLayout:
    """Assigns lanes row by row. Feed the rows in log order, in portions of any size
    (feeding them one by one gives the same layout as all at once)."""

    def __init__(self, max_lanes: int = DEFAULT_MAX_LANES) -> None:
        if max_lanes < 1:
            raise ValueError("max_lanes must be at least 1")
        self.max_lanes = max_lanes
        self._where: dict[str, int] = {}  # commit -> the logical lane waiting for it
        self._next_lane = 0  # logical lane ids (the colour is the id)
        self._col: dict[int, int] = {}  # visible lane -> its display column
        self._occ: list[int | None] = [None] * max_lanes  # column -> lane
        self._free: list[int] = list(range(max_lanes))  # min-heap of free columns
        self._lru: OrderedDict[int, None] = OrderedDict()  # visible lanes, least recent first
        self._through: list[Segment | None] = [None] * max_lanes  # straight segments by column
        self._ver = 0  # bumped when ``_through`` changes
        self._passing_key: tuple[int, int] = (-1, -1)  # (version, node column) of the cache
        self._passing: tuple[Segment, ...] = ()
        self._straight: dict[tuple[int, int], tuple[Segment, ...]] = {}  # (col, colour) -> own
        self._pending: list[tuple[int, Segment]] = []  # lanes opened in the current row
        self._rows = 0
        self._collapses = 0
        self._widest = 0  # most lanes waiting at once

    @property
    def rows(self) -> int:
        """How many rows were laid out."""
        return self._rows

    @property
    def widest(self) -> int:
        """The most lanes that waited at the same time (visible and collapsed)."""
        return self._widest

    @property
    def open_lanes(self) -> int:
        """Lanes that still wait for a commit."""
        return len(self._where)

    @property
    def collapses(self) -> int:
        """How often a lane lost its column (evicted, or opened without one). Every such
        lane gets a ``stub_in`` row where its commit shows up."""
        return self._collapses

    @property
    def collapsed_lanes(self) -> int:
        """Lanes that wait without a column."""
        return len(self._where) - len(self._col)

    def _set_through(self, col: int, seg: Segment | None) -> None:
        if self._through[col] != seg:
            self._through[col] = seg
            self._ver += 1

    def _place(self, lane: int, extra: list[Segment]) -> int:
        """A column for ``lane``: the lowest free one, else the one of the visible lane touched
        longest ago, which is collapsed (its stub goes to ``extra``)."""
        if self._free:
            col = heappop(self._free)
        else:
            victim = next(iter(self._lru))
            del self._lru[victim]
            col = self._col.pop(victim)
            extra.append(Segment(col, self.max_lanes, victim, STUB))
            self._collapses += 1
        self._col[lane] = col
        self._occ[col] = lane
        self._lru[lane] = None
        return col

    def _release(self, lane: int) -> None:
        col = self._col.pop(lane)
        del self._lru[lane]
        self._occ[col] = None
        heappush(self._free, col)
        self._set_through(col, None)

    def feed(self, rows: Iterable[HasParents]) -> list[RowGraph]:
        cap = self.max_lanes
        where, colmap, lru = self._where, self._col, self._lru
        out: list[RowGraph] = []
        for row in rows:
            lane = where.pop(row.oid, -1)
            top = lane >= 0
            stub_in = False
            if not top:  # a tip: no commit shown so far points at it
                lane = self._next_lane
                self._next_lane += 1
            extra: list[Segment] = []  # own lines, first the stub of an evicted lane
            col = colmap.get(lane, -1)
            if col < 0:
                stub_in = top  # the lane was collapsed
                col = self._place(lane, extra)
            else:
                lru.move_to_end(lane)
            color = lane
            ends = True  # the node's lane ends here (no parent takes it)
            first = True
            seen: tuple[str, ...] = ()
            for p in row.parents:
                if p in seen:  # a duplicate parent
                    continue
                if len(row.parents) > 1:
                    seen += (p,)
                other = where.get(p, -1)
                if other >= 0:
                    # the parent already has a lane: this line joins it
                    pc = color if first else other
                    ocol = colmap.get(other, -1)
                    if ocol >= 0:
                        extra.append(Segment(col, ocol, pc, MERGE_IN))
                        lru.move_to_end(other)
                    else:
                        extra.append(Segment(col, cap, pc, STUB))
                elif first:
                    where[p] = lane
                    ends = False
                else:
                    new = self._next_lane
                    self._next_lane += 1
                    where[p] = new
                    if self._free:
                        k = heappop(self._free)
                        colmap[new] = k
                        self._occ[k] = new
                        lru[new] = None
                        extra.append(Segment(col, k, new, BRANCH_OUT))
                        # a lane opened here passes behind the rows from the next one on
                        self._pending.append((k, Segment(k, k, new, STRAIGHT)))
                    else:
                        extra.append(Segment(col, cap, new, STUB))
                        self._collapses += 1
                first = False
            # lanes passing behind this row: all but the node's own
            if self._passing_key != (self._ver, col):
                self._passing = tuple(
                    s for i, s in enumerate(self._through) if s is not None and i != col
                )
                self._passing_key = (self._ver, col)
            passing = self._passing
            if ends:
                own = tuple(extra)
                self._release(lane)
            else:
                base = self._straight.get((col, color))
                if base is None:
                    base = self._straight[(col, color)] = (Segment(col, col, color, STRAIGHT),)
                own = base + tuple(extra) if extra else base
                self._set_through(col, base[0])
            for k, seg in self._pending:
                self._set_through(k, seg)
            self._pending.clear()
            if len(where) > self._widest:
                self._widest = len(where)
            out.append(RowGraph(col, color, passing, own, top, stub_in))
        self._rows += len(out)
        return out
