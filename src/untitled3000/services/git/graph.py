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

Rules: a commit takes the lane that waits for it (a new, lowest free lane when no commit
shown so far points at it); its first parent keeps that lane (and its colour); each further
parent takes the lane that already waits for it (``merge-in``, the line joins that lane) or
opens a new one to the right (``branch-out``). A first parent that already has a lane frees
the node's lane (``merge-in``). Every edge costs O(1): a dict maps a commit id to its lane.
Own algorithm (the classic "active lanes" walk); no code of gitk or git-graph is used.

Width cap: lanes with an index of ``max_lanes`` or more are not drawn. They stay reserved
(later rows still join them correctly); a node in such a lane is shown in the overflow
column ``max_lanes`` and lines that enter or leave the hidden area end in an arrow stub
(:data:`STUB`, plus :attr:`RowGraph.stub_in` above the node).
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import NamedTuple, Protocol

DEFAULT_MAX_LANES = 24  # proposed default of ``git.log.max_lanes``

# Segment kinds
STRAIGHT = 0  # a lane passes (or the node's lane continues): from == to
MERGE_IN = 1  # the line from the node joins a lane that already waits for the parent
BRANCH_OUT = 2  # the node opens a new lane for a further parent (``to`` is the new lane)
STUB = 3  # a line goes on in the hidden lanes: an arrow in the overflow column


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

    col: int  # the node's column (``max_lanes`` = the overflow column)
    color: int
    passing: tuple[Segment, ...]
    own: tuple[Segment, ...]
    top: bool  # a line comes into the node from above (it has a child in the list)
    stub_in: bool  # ... but through hidden lanes: an arrow above the node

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
        self._lanes: list[str | None] = []  # lane -> the commit it waits for (None: free)
        self._colors: list[int] = []
        self._where: dict[str, int] = {}  # commit -> its lane
        self._through: list[Segment | None] = [None] * max_lanes  # straight segments
        self._ver = 0  # bumped when ``_through`` changes
        self._passing_key: tuple[int, int] = (-1, -1)  # (version, node column) of the cache
        self._passing: tuple[Segment, ...] = ()
        self._straight: dict[tuple[int, int], tuple[Segment, ...]] = {}  # (col, colour) -> own
        self._next_color = 0
        self._rows = 0
        self._widest = 0  # most lanes in use at once

    @property
    def rows(self) -> int:
        """How many rows were laid out."""
        return self._rows

    @property
    def widest(self) -> int:
        """The largest lane index used so far, plus one (not capped)."""
        return self._widest

    @property
    def open_lanes(self) -> int:
        """Lanes that still wait for a commit."""
        return len(self._where)

    def _alloc(self, start: int) -> int:
        lanes = self._lanes
        try:
            k = lanes.index(None, start)
        except ValueError:
            k = len(lanes)
            lanes.append(None)
            self._colors.append(0)
            if k + 1 > self._widest:
                self._widest = k + 1
        return k

    def _new_color(self) -> int:
        c = self._next_color
        self._next_color = c + 1
        return c

    def feed(self, rows: Iterable[HasParents]) -> list[RowGraph]:
        cap = self.max_lanes
        lanes, colors, where, through = self._lanes, self._colors, self._where, self._through
        out: list[RowGraph] = []
        for row in rows:
            oid = row.oid
            col = where.pop(oid, -1)
            if col >= 0:
                top = True
                color = colors[col]
            else:  # a tip: no commit shown so far points at it
                top = False
                col = self._alloc(0)
                color = colors[col] = self._new_color()
            lanes[col] = None
            hidden = col >= cap
            node_col = cap if hidden else col
            extra: list[Segment] = []
            fresh: list[tuple[int, Segment]] = []  # lanes opened here: passing from the next row
            keep = False  # the node's lane goes on (its first parent has no lane yet)
            stubbed = False  # one arrow is enough for a node in the hidden area
            first = True
            for p in row.parents:
                j = where.get(p, -1)
                if j >= 0:
                    # the parent already has a lane: this line joins it
                    if j == col:  # a duplicate parent
                        continue
                    pc = color if first else colors[j]
                    if j < cap:
                        extra.append(Segment(node_col, j, pc, MERGE_IN))
                    elif not (hidden and stubbed):
                        extra.append(Segment(node_col, cap, pc, STUB))
                        stubbed = hidden
                elif first:
                    lanes[col] = p
                    where[p] = col
                    keep = True
                    if hidden:
                        extra.append(Segment(cap, cap, color, STUB))
                        stubbed = True
                else:
                    k = self._alloc(0)
                    pc = colors[k] = self._new_color()
                    lanes[k] = p
                    where[p] = k
                    if k < cap:
                        fresh.append((k, Segment(k, k, pc, STRAIGHT)))
                        extra.append(Segment(node_col, k, pc, BRANCH_OUT))
                    elif not (hidden and stubbed):
                        extra.append(Segment(node_col, cap, pc, STUB))
                        stubbed = hidden
                first = False
            # lanes passing behind this row: all but the node's own
            if self._passing_key != (self._ver, col):
                self._passing = tuple(
                    s for i, s in enumerate(through) if s is not None and i != col
                )
                self._passing_key = (self._ver, col)
            passing = self._passing
            own: tuple[Segment, ...]
            if keep and not hidden:
                base = self._straight.get((col, color))
                if base is None:
                    base = self._straight[(col, color)] = (Segment(col, col, color, STRAIGHT),)
                own = base + tuple(extra) if extra else base
                want: Segment | None = base[0]
            else:
                own = tuple(extra)
                want = None
            # the lane table for the next row
            if col < cap and through[col] != want:
                through[col] = want
                self._ver += 1
            for k, seg in fresh:
                through[k] = seg
                self._ver += 1
            out.append(RowGraph(node_col, color, passing, own, top, top and hidden))
        self._rows += len(out)
        return out
