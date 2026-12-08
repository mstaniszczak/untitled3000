"""The agent's review guides received so far, in memory and bounded (no wx).

One :class:`GuideStore` per application. A guide arrives from an agent's terminal
(``guide_tool.handle``, on the ``AsyncRuntime``'s loop) and is read from the loop (the
annotation provider) and the GUI thread (the tour), so every method takes the lock.

Each terminal of a project keeps its **latest** guide and, for a guide whose ``turn`` matched
a checkpoint, one per turn (:data:`MAX_TURNS`, the oldest go first); at most
:data:`MAX_TERMINALS` terminals are remembered (the one that submitted longest ago goes
first). Nothing is written to disk: a guide belongs to the work in front of the reviewer.
"""

from __future__ import annotations

import itertools
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field

from untitled3000.core.paths import path_key
from untitled3000.core.review.guide import Guide

MAX_TERMINALS = 16
MAX_TURNS = 20
#: characters of all guides kept together at most (about 4 MB; the oldest go first)
MAX_BUDGET = 4_000_000


@dataclass(eq=False)
class StoredGuide:
    """A guide with where it came from. ``anchors``: note index → the digest of the hunk the
    note was first shown on (``core.review.guide.annotate_file``)."""

    id: int
    guide: Guide
    terminal: str
    root: str  # path_key of the project root
    received: float
    turn: str | None = None  # the checkpoint id it matched
    anchors: dict[int, str] = field(default_factory=lambda: {})


class GuideStore:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._ids = itertools.count(1)
        #: (root key, terminal) -> its latest guide, least recently submitted first
        self._latest: OrderedDict[tuple[str, str], StoredGuide] = OrderedDict()
        self._turns: dict[tuple[str, str], OrderedDict[str, StoredGuide]] = {}

    def put(
        self, root: object, terminal: str, guide: Guide, *, turn: str | None = None
    ) -> StoredGuide:
        """Keep ``guide`` as the latest of ``terminal`` in project ``root`` (and as its
        ``turn``'s when given: a checkpoint id the caller verified)."""
        key = (path_key(str(root)), terminal)
        with self._lock:
            stored = StoredGuide(next(self._ids), guide, terminal, key[0], time.monotonic(), turn)
            self._latest.pop(key, None)
            self._latest[key] = stored
            if turn is not None:
                turns = self._turns.setdefault(key, OrderedDict())
                turns.pop(turn, None)
                turns[turn] = stored
                while len(turns) > MAX_TURNS:
                    turns.popitem(last=False)
            while len(self._latest) > MAX_TERMINALS:
                old, _ = self._latest.popitem(last=False)
                self._turns.pop(old, None)
            self._evict(stored)
            return stored

    def _evict(self, keep: StoredGuide) -> None:
        """Drop the oldest guides until the budget holds (``keep`` always stays)."""
        every = self._all()
        used = sum(s.guide.size() for s in every)
        for old in reversed(every):  # oldest first
            if used <= MAX_BUDGET:
                break
            if old is keep:
                continue
            used -= old.guide.size()
            for key in list(self._latest):
                if self._latest[key] is old:
                    del self._latest[key]
            for key, turns in list(self._turns.items()):
                for t in [t for t, s in turns.items() if s is old]:
                    del turns[t]
                if not turns:
                    del self._turns[key]

    def _all(self) -> list[StoredGuide]:
        seen: dict[int, StoredGuide] = {}
        for sg in self._latest.values():
            seen[sg.id] = sg
        for turns in self._turns.values():
            for sg in turns.values():
                seen[sg.id] = sg
        return sorted(seen.values(), key=lambda s: s.id, reverse=True)

    def guides(self) -> list[StoredGuide]:
        """Every guide kept, newest first."""
        with self._lock:
            return self._all()

    def for_file(self, file_key: str) -> list[StoredGuide]:
        """The guides naming the file ``file_key`` (:func:`path_key`), newest first."""
        with self._lock:
            return [s for s in self._all() if file_key in s.guide.files()]

    def newest(self, root: object, *, turn: str | None = None) -> StoredGuide | None:
        """The newest guide of project ``root``; with ``turn`` the one of that checkpoint
        when there is one, else the newest."""
        rk = path_key(str(root))
        with self._lock:
            mine = [s for s in self._all() if s.root == rk]
            if turn is not None:
                for s in mine:
                    if s.turn == turn:
                        return s
            return mine[0] if mine else None

    def remember(self, guide_id: int, note: int, digest: str) -> None:
        """Remember the hunk digest ``note`` of guide ``guide_id`` was first shown on."""
        with self._lock:
            for s in self._all():
                if s.id == guide_id:
                    s.anchors.setdefault(note, digest)
                    return

    def anchors(self, guide_id: int) -> dict[int, str]:
        with self._lock:
            return next((dict(s.anchors) for s in self._all() if s.id == guide_id), {})

    def for_terminal(
        self, root: object, terminal: str, *, turn: str | None = None
    ) -> StoredGuide | None:
        """The guide the tour of ``terminal`` (project ``root``) follows: the one of
        checkpoint ``turn`` when a guide matched it (from any terminal: a checkpoint id is
        unique), else the newest of **this terminal** — never another terminal's."""
        rk = path_key(str(root))
        with self._lock:
            mine = [s for s in self._all() if s.root == rk]
            if turn is not None:
                for s in mine:
                    if s.turn == turn:
                        return s
            return next((s for s in mine if s.terminal == terminal), None)

    def drop_terminal(self, terminal: str, root: object | None = None) -> bool:
        """Forget the guides of ``terminal`` (its terminal closed; ``root``: only in that
        project — terminal ids are per window). True when any was kept."""
        rk = None if root is None else path_key(str(root))
        with self._lock:
            keys = [k for k in self._latest if k[1] == terminal and (rk is None or k[0] == rk)]
            for k in keys:
                self._latest.pop(k, None)
                self._turns.pop(k, None)
            return bool(keys)

    def clear(self) -> None:
        with self._lock:
            self._latest.clear()
            self._turns.clear()
