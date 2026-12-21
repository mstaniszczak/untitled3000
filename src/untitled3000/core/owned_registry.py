"""A registry of named entries contributed by owners (language packs, API 1.8.0): each
registration is undone by its ``Disposable``; when several owners register one key the
first by rank wins (the plugin host ranks packs: ``plugins.pack_order``, then by name) and
the others are reported as :class:`Conflict`\\ s.

Readers on any thread get an immutable snapshot (:meth:`OwnedRegistry.snapshot`), replaced
whole on every change (copy-on-write), never a dict being changed.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from types import MappingProxyType

from untitled3000.core.disposable import Disposable

type Rank = tuple[int, str]


def default_rank(owner: str) -> Rank:
    return (0, owner)


@dataclass(frozen=True, slots=True)
class Conflict:
    """Two owners register ``key``: ``winner``'s entry is used, ``loser``'s skipped."""

    kind: str
    key: str
    winner: str
    loser: str


@dataclass(frozen=True, slots=True)
class Owned[V]:
    value: V
    owner: str


@dataclass(slots=True)
class _Entry[V]:
    key: str
    value: V
    owner: str
    rank: Rank
    seq: int


class OwnedRegistry[V]:
    """``key → value`` registrations with owners (module doc). ``kind`` names the entries
    in conflicts ("lexer", "debugger type" …)."""

    def __init__(self, kind: str) -> None:
        self.kind = kind
        self._entries: list[_Entry[V]] = []
        self._seq = 0
        self._snapshot: Mapping[str, Owned[V]] = MappingProxyType({})
        self._conflicts: tuple[Conflict, ...] = ()
        self._listeners: list[Callable[[], None]] = []
        self.generation = 0

    def register(self, key: str, value: V, owner: str, rank: Rank | None = None) -> Disposable:
        self._seq += 1
        entry = _Entry(key, value, owner, rank or default_rank(owner), self._seq)
        self._entries.append(entry)
        self._rebuild()

        def remove() -> None:
            if entry in self._entries:
                self._entries.remove(entry)
                self._rebuild()

        return Disposable(remove)

    def subscribe(self, fn: Callable[[], None]) -> Disposable:
        self._listeners.append(fn)
        return Disposable(lambda: self._listeners.remove(fn) if fn in self._listeners else None)

    def _rebuild(self) -> None:
        winners: dict[str, Owned[V]] = {}
        conflicts: list[Conflict] = []
        for e in sorted(self._entries, key=lambda e: (e.rank, e.seq)):
            have = winners.get(e.key)
            if have is None:
                winners[e.key] = Owned(e.value, e.owner)
            elif have.owner != e.owner:
                conflicts.append(Conflict(self.kind, e.key, have.owner, e.owner))
        self._snapshot = MappingProxyType(winners)
        self._conflicts = tuple(conflicts)
        self.generation += 1
        for fn in list(self._listeners):
            fn()

    # -- reading (any thread) ---------------------------------------------------------------
    def snapshot(self) -> Mapping[str, Owned[V]]:
        return self._snapshot

    def get(self, key: str) -> V | None:
        o = self._snapshot.get(key)
        return o.value if o is not None else None

    def owner(self, key: str) -> str:
        o = self._snapshot.get(key)
        return o.owner if o is not None else ""

    def values(self) -> list[V]:
        return [o.value for o in self._snapshot.values()]

    def conflicts(self) -> tuple[Conflict, ...]:
        return self._conflicts
