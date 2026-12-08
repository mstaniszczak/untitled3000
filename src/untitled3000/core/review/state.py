"""The reviewed state of hunks (no wx, no I/O): which hunks the user has marked as reviewed.

A hunk is recognised by its **content key** (:func:`hunk_key`): a hash of the file's path
relative to the project root (``/`` separators) and the hunk's removed + added lines — no
line numbers, no context. So the mark survives lines moving above the hunk and is shared by
every diff showing the same change (working tree ↔ HEAD, the staged diff, the Agent changes
diff); a hunk whose changed lines differ has another key, i.e. it is unreviewed again.
Two hunks of one file with identical changed lines share a key (marking one marks both).

:class:`ReviewState` is the in-memory set of marked keys of one project: mark / unmark,
counting, pruning of keys no current diff has, an age cap and a size cap. The store
(``services/review/state_store.py``) keeps it in a file; its format is a contract
(``docs/dev/review-assist.md``). Not thread-safe: the owner locks.
"""

from __future__ import annotations

import hashlib
from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass

#: the store format's version (``{"version": 1, "hunks": {key: {"t": seconds, "p": path}}}``)
VERSION = 1
#: marks older than this (days, since last marked or seen) are dropped
MAX_AGE_DAYS = 90
#: at most this many marks per project; the oldest go first
MAX_MARKS = 50_000
#: a mark seen again is touched (kept alive) at most this often (seconds)
TOUCH_AFTER = 24 * 3600
#: stored path cap (characters)
MAX_PATH = 500

KEY_LENGTH = 32  # hex digits (128 bits of SHA-256)


def hunk_key(path: str, removed: Sequence[str], added: Sequence[str]) -> str:
    """The content key of a hunk: ``path`` is relative to the project root (backslashes are
    read as separators); ``removed`` / ``added`` are the texts of its ``-`` / ``+`` lines
    without line ends. Every part is length-prefixed, so no two different inputs give the
    same bytes."""
    h = hashlib.sha256(b"u3k-review-hunk-v1\0")
    h.update(_part(norm_path(path)))
    for tag, lines in ((b"-", removed), (b"+", added)):
        h.update(tag + str(len(lines)).encode() + b"\0")
        for line in lines:
            h.update(_part(line))
    return h.hexdigest()[:KEY_LENGTH]


def norm_path(path: str) -> str:
    """``path`` with ``/`` separators, no leading ``./`` or ``/``."""
    p = path.replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return p.lstrip("/")


def _part(text: str) -> bytes:
    data = text.encode("utf-8", "surrogatepass")
    return str(len(data)).encode() + b":" + data


@dataclass(frozen=True, slots=True)
class Mark:
    """One marked hunk: when it was marked or last seen (``t``, unix seconds) and the file
    it was in (``path``: informative; ``mark_file`` / ``clear_file`` and the cap use it)."""

    t: int
    path: str = ""


class ReviewState:
    """The marked hunks of one project (``key`` → :class:`Mark`)."""

    def __init__(self, marks: Mapping[str, Mark] | None = None) -> None:
        self._marks: dict[str, Mark] = dict(marks or {})
        self.dirty = False

    # -- queries ---------------------------------------------------------------------------------
    def __len__(self) -> int:
        return len(self._marks)

    def __contains__(self, key: object) -> bool:
        return key in self._marks

    def __iter__(self) -> Iterator[str]:
        return iter(self._marks)

    def get(self, key: str) -> Mark | None:
        return self._marks.get(key)

    def is_marked(self, key: str) -> bool:
        return key in self._marks

    def count(self, keys: Iterable[str]) -> int:
        """How many of ``keys`` (each counted once per occurrence) are marked."""
        marks = self._marks
        return sum(1 for k in keys if k in marks)

    def items(self) -> list[tuple[str, Mark]]:
        return list(self._marks.items())

    def adopt(self, key: str, mark: Mark) -> None:
        """Take over a mark another process saved (newer time wins); not a change to save."""
        old = self._marks.get(key)
        if old is None or mark.t > old.t:
            self._marks[key] = mark

    def keys_of(self, path: str) -> list[str]:
        """The marked keys stored for file ``path``."""
        p = norm_path(path)
        return [k for k, m in self._marks.items() if m.path == p]

    # -- changes (each returns how many marks changed) ---------------------------------------------
    def mark(self, key: str, path: str, now: float) -> bool:
        """Mark ``key`` (seen in ``path``) reviewed at ``now``. True when it was not marked."""
        new = key not in self._marks
        self._marks[key] = Mark(int(now), norm_path(path)[:MAX_PATH])
        self.dirty = True
        return new

    def mark_all(self, keys: Iterable[str], path: str, now: float) -> int:
        return sum(1 for k in keys if self.mark(k, path, now))

    def unmark(self, key: str) -> bool:
        """Drop ``key``'s mark. True when it was marked."""
        if self._marks.pop(key, None) is None:
            return False
        self.dirty = True
        return True

    def unmark_all(self, keys: Iterable[str]) -> int:
        return sum(1 for k in keys if self.unmark(k))

    def seen(self, keys: Iterable[str], now: float) -> int:
        """The marked ``keys`` are in a diff shown now: refresh their time when it is older
        than :data:`TOUCH_AFTER` (so a mark in use never ages out). Returns how many."""
        n = 0
        for k in keys:
            m = self._marks.get(k)
            if m is not None and now - m.t >= TOUCH_AFTER:
                self._marks[k] = Mark(int(now), m.path)
                n += 1
        if n:
            self.dirty = True
        return n

    def prune(self, live: Collection[str]) -> int:
        """Drop every mark whose key is not in ``live`` (the keys of every current diff).
        The caller decides what "every current diff" is; see ``ReviewService.prune``."""
        gone = [k for k in self._marks if k not in live]
        for k in gone:
            del self._marks[k]
        if gone:
            self.dirty = True
        return len(gone)

    def prune_age(self, now: float, max_age_days: float = MAX_AGE_DAYS) -> int:
        """Drop marks older than ``max_age_days``."""
        limit = now - max_age_days * 86400
        gone = [k for k, m in self._marks.items() if m.t < limit]
        for k in gone:
            del self._marks[k]
        if gone:
            self.dirty = True
        return len(gone)

    def cap(self, limit: int = MAX_MARKS) -> int:
        """Keep at most ``limit`` marks, dropping the oldest first."""
        extra = len(self._marks) - limit
        if extra <= 0:
            return 0
        oldest = sorted(self._marks.items(), key=lambda kv: (kv[1].t, kv[0]))[:extra]
        for k, _m in oldest:
            del self._marks[k]
        self.dirty = True
        return extra

    # -- file form ---------------------------------------------------------------------------------
    def to_json(self) -> dict[str, object]:
        return {
            "version": VERSION,
            "hunks": {k: {"t": m.t, "p": m.path} for k, m in sorted(self._marks.items())},
        }

    @classmethod
    def from_json(cls, data: object) -> ReviewState | None:
        """The state of a parsed file; None when it is not a version-1 state. Bad entries
        are skipped (the file may come from anywhere)."""
        if not isinstance(data, dict) or data.get("version") != VERSION:  # pyright: ignore[reportUnknownMemberType]
            return None
        hunks = data.get("hunks")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        if not isinstance(hunks, dict):
            return None
        marks: dict[str, Mark] = {}
        for key, entry in hunks.items():  # pyright: ignore[reportUnknownVariableType]
            if not isinstance(key, str) or not is_key(key) or not isinstance(entry, dict):
                continue
            t = entry.get("t")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
            p = entry.get("p", "")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
            if isinstance(t, bool) or not isinstance(t, int) or t < 0:
                continue
            marks[key] = Mark(t, p[:MAX_PATH] if isinstance(p, str) else "")
        return cls(marks)


def is_key(value: str) -> bool:
    """``value`` has the shape :func:`hunk_key` gives."""
    return len(value) == KEY_LENGTH and all(c in "0123456789abcdef" for c in value)


def reviewed_count(state: ReviewState, keys: Sequence[str]) -> tuple[int, int]:
    """``(reviewed, total)`` of a diff's hunk ``keys``."""
    return state.count(keys), len(keys)
