"""Undo journal: a mirror of Scintilla's undo history that can be saved with a hot-exit buffer.

Scintilla 5.0 has no API to read or write its undo stack, so the editor view feeds every text
modification notification into an :class:`UndoJournal` (spike S8):

* *user* changes are :meth:`UndoJournal.record`-ed; ``SC_STARTACTION`` on a notification
  means Scintilla started a new undo step (it already accounts for typing coalescing,
  ``BeginUndoAction`` groups and the save point), otherwise the change joins the current step.
  Consecutive inserts/deletes of a step are merged (typing a word = one op).
* *undo/redo* changes are :meth:`UndoJournal.performed`; at the last notification of an undo
  (redo) the journal moves one step back (forward) and checks that Scintilla did exactly what
  the journal says. Any mismatch — or undoing past the oldest kept step — *rebases* the
  journal: it forgets its steps and starts again from the current text. Persisted history can
  get shorter, but it is never wrong.

For hot exit a :class:`JournalSnapshot` is stored next to the buffer's *current* text; the
text of every earlier state follows by inverting the steps (:meth:`JournalSnapshot.base_text`).
Restoring = set the base text, replay the steps as undo groups, then undo the redo steps.

Positions are UTF-8 byte offsets (Scintilla), texts are ``str``.
"""

from __future__ import annotations

import itertools
import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Literal, NamedTuple

INSERT: Literal["i"] = "i"
DELETE: Literal["d"] = "d"
SCHEMA_VERSION = 1
DEFAULT_LIMIT_BYTES = 4 * 1024 * 1024
# Restoring costs about (ops replayed) x (text size) bytes moved (base_text + Scintilla's
# replay); ~2e9 ≈ 0.2-0.3 s worst case per buffer. Older steps beyond that are not saved.
REPLAY_BUDGET = 2_000_000_000

_uids = itertools.count(1)


def _utf8(text: str) -> bytes:
    return text.encode("utf-8", errors="surrogatepass")


def utf8_len(text: str) -> int:
    return len(text) if text.isascii() else len(_utf8(text))


class Op(NamedTuple):
    """One text change: insert ``text`` at ``pos`` or delete ``text`` found at ``pos``."""

    kind: Literal["i", "d"]
    pos: int  # UTF-8 byte offset
    text: str
    nbytes: int  # UTF-8 length of text

    @classmethod
    def insert(cls, pos: int, text: str) -> Op:
        return cls(INSERT, pos, text, utf8_len(text))

    @classmethod
    def delete(cls, pos: int, text: str) -> Op:
        return cls(DELETE, pos, text, utf8_len(text))

    def inverted(self) -> Op:
        return self._replace(kind=DELETE if self.kind == INSERT else INSERT)


def merge(prev: Op, op: Op) -> Op | None:
    """``prev`` followed by ``op`` as a single op, or ``None`` if they don't join up."""
    if prev.kind != op.kind:
        return None
    if op.kind == INSERT:
        if op.pos == prev.pos + prev.nbytes:  # typing on
            return Op(INSERT, prev.pos, prev.text + op.text, prev.nbytes + op.nbytes)
        return None
    if op.pos == prev.pos:  # Delete key
        return Op(DELETE, prev.pos, prev.text + op.text, prev.nbytes + op.nbytes)
    if op.pos + op.nbytes == prev.pos:  # Backspace
        return Op(DELETE, op.pos, op.text + prev.text, prev.nbytes + op.nbytes)
    return None


def append_op(ops: list[Op], op: Op) -> None:
    """Append ``op`` to a step, merging it into the last op when possible."""
    if ops:
        merged = merge(ops[-1], op)
        if merged is not None:
            ops[-1] = merged
            return
    ops.append(op)


class _Growing:
    """The last op of the newest step while it keeps merging (:func:`merge` semantics):
    the text is kept as parts and joined once when read, so a long run of small changes in
    one step costs O(total) instead of O(total²) (review W-29)."""

    __slots__ = ("head", "kind", "nbytes", "pos", "tail")

    def __init__(self, op: Op) -> None:
        self.kind: Literal["i", "d"] = op.kind
        self.pos, self.nbytes = op.pos, op.nbytes
        self.head: list[str] = []  # Backspace: prepended texts, newest last
        self.tail: list[str] = [op.text]  # typing on / Delete key: appended texts

    def extend(self, op: Op) -> bool:
        """Merge ``op`` in like :func:`merge` would; ``False`` if it doesn't join up."""
        if op.kind != self.kind:
            return False
        if op.kind == INSERT or op.pos == self.pos:
            if op.kind == INSERT and op.pos != self.pos + self.nbytes:
                return False
            self.tail.append(op.text)
        elif op.pos + op.nbytes == self.pos:
            self.head.append(op.text)
            self.pos = op.pos
        else:
            return False
        self.nbytes += op.nbytes
        return True

    def op(self) -> Op:
        if self.head:
            self.tail = ["".join(reversed(self.head)) + "".join(self.tail)]
            self.head = []
        elif len(self.tail) > 1:
            self.tail = ["".join(self.tail)]
        return Op(self.kind, self.pos, self.tail[0], self.nbytes)


def compact(ops: Sequence[Op]) -> list[Op]:
    out: list[Op] = []
    for op in ops:
        append_op(out, op)
    return out


def apply_op(buf: bytearray, op: Op) -> bool:
    """Apply ``op`` to UTF-8 ``buf`` in place; ``False`` (buf unchanged) if it doesn't fit."""
    data = _utf8(op.text)
    if op.kind == INSERT:
        if not 0 <= op.pos <= len(buf):
            return False
        buf[op.pos : op.pos] = data
        return True
    if op.pos < 0 or buf[op.pos : op.pos + len(data)] != data:
        return False
    del buf[op.pos : op.pos + len(data)]
    return True


@dataclass(frozen=True, slots=True)
class JournalSnapshot:
    """Immutable copy of a journal: ``steps[:cur]`` are done (undoable), ``steps[cur:]`` are
    redoable. ``save_at`` = number of done steps at which the text equals the file on disk
    (``None`` = no state in the history does)."""

    steps: tuple[tuple[Op, ...], ...]
    cur: int
    save_at: int | None
    revision: tuple[int, int] = (0, 0)  # (journal uid, change counter): skip unchanged writes

    @property
    def size(self) -> int:
        return sum(op.nbytes for step in self.steps for op in step)

    def base_text(self, current: str) -> str | None:
        """Text before the first step, given the ``current`` text (state after ``cur`` steps).

        ``None`` if the steps don't fit the text (stale or corrupt history): every inverted
        insert must find its text, and the redo steps must apply on top of ``current``.
        """
        cur_bytes = _utf8(current)
        buf = bytearray(cur_bytes)
        for step in reversed(self.steps[: self.cur]):
            for op in reversed(step):
                if not apply_op(buf, op.inverted()):
                    return None
        fwd = bytearray(cur_bytes)
        for step in self.steps[self.cur :]:
            for op in step:
                if not apply_op(fwd, op):
                    return None
        try:
            return bytes(buf).decode("utf-8", errors="surrogatepass")
        except UnicodeDecodeError:  # an op split a character: not a real history
            return None

    def limited(self, text_bytes: int, budget: int = REPLAY_BUDGET) -> JournalSnapshot:
        """The part of the history around the current state whose restore stays within
        ``budget`` (see ``REPLAY_BUDGET``): the farthest redo steps go first (undo is what
        matters after a restart), then the oldest done steps."""
        per_op = max(text_bytes, 1)
        max_ops = budget // per_op
        counts = [len(step) for step in self.steps]
        if sum(counts) <= max_ops:
            return self
        lo, hi = 0, len(self.steps)
        total = sum(counts)
        while total > max_ops and hi > self.cur:
            hi -= 1
            total -= counts[hi]
        while total > max_ops and lo < hi:
            total -= counts[lo]
            lo += 1
        save_at = self.save_at
        if save_at is not None:
            save_at = save_at - lo if lo <= save_at <= hi else None
        return JournalSnapshot(self.steps[lo:hi], self.cur - lo, save_at, self.revision)

    # -- JSON --------------------------------------------------------------------------------
    def to_json(self, text_hash: str) -> dict[str, Any]:
        return {
            "version": SCHEMA_VERSION,
            "text_hash": text_hash,
            "cur": self.cur,
            "save_at": self.save_at,
            "steps": [[[op.kind, op.pos, op.text] for op in step] for step in self.steps],
        }

    def dumps(self, text_hash: str) -> bytes:
        return _utf8(json.dumps(self.to_json(text_hash), ensure_ascii=False))

    @classmethod
    def from_json(cls, d: Any, text_hash: str) -> JournalSnapshot | None:
        """Parse a stored history; ``None`` if malformed or stored for a different text."""
        if not isinstance(d, dict) or d.get("version") != SCHEMA_VERSION:
            return None
        if d.get("text_hash") != text_hash:
            return None
        raw_steps, cur, save_at = d.get("steps"), _count(d.get("cur")), d.get("save_at")
        if not isinstance(raw_steps, list) or cur is None:
            return None
        if save_at is not None:
            save_at = _count(save_at)
            if save_at is None:
                return None
        steps: list[tuple[Op, ...]] = []
        for raw in raw_steps:
            if not isinstance(raw, list) or not raw:
                return None
            ops: list[Op] = []
            for r in raw:
                if not (
                    isinstance(r, list)
                    and len(r) == 3
                    and r[0] in (INSERT, DELETE)
                    and _is_count(r[1])
                    and isinstance(r[2], str)
                    and r[2]
                ):
                    return None
                ops.append(Op(r[0], r[1], r[2], utf8_len(r[2])))
            steps.append(tuple(ops))
        if cur > len(steps) or (save_at is not None and save_at > len(steps)):
            return None
        return cls(tuple(steps), cur, save_at)

    @classmethod
    def loads(cls, data: bytes, text_hash: str) -> JournalSnapshot | None:
        try:
            raw = json.loads(data.decode("utf-8", errors="surrogatepass"))
        except ValueError, RecursionError:  # also: an integer beyond the digit limit
            return None
        return cls.from_json(raw, text_hash)


def _is_count(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v >= 0


def _count(v: Any) -> int | None:
    return v if _is_count(v) else None


class UndoJournal:
    """Live mirror of one document's undo history (see module docstring).

    ``is_clean`` tells whether the document is at its save point right now; it is asked when
    the journal rebases, so the new base knows whether it equals the file on disk.
    """

    def __init__(
        self, *, limit_bytes: int = DEFAULT_LIMIT_BYTES, is_clean: Callable[[], bool] | None = None
    ) -> None:
        self.limit_bytes = limit_bytes
        self.is_clean = is_clean
        self.uid = next(_uids)
        self.revision = 0
        self.rebases = 0  # how often the journal had to start over (diagnostics/tests)
        self._steps: list[list[Op]] = []
        self.cur = 0
        self.save_at: int | None = 0
        self._sizes: list[int] = []  # bytes per step
        self._total = 0
        self._pending: list[Op] = []  # ops of the undo/redo in progress
        self._shared = False  # steps[-1] is referenced by a snapshot → copy before appending
        self._open: _Growing | None = None  # steps[-1][-1] while it keeps merging (stale there)

    # -- queries -----------------------------------------------------------------------------
    @property
    def enabled(self) -> bool:
        return self.limit_bytes > 0

    @property
    def size(self) -> int:
        return self._total

    @property
    def steps(self) -> list[list[Op]]:
        """The steps (oldest first); read-only for callers."""
        self._flush()
        return self._steps

    # -- state changes ------------------------------------------------------------------------
    def reset(self, *, clean: bool = True) -> None:
        """Forget all steps: the current text becomes the base (after load / EmptyUndoBuffer)."""
        self._steps, self._sizes = [], []
        self.cur, self._total = 0, 0
        self.save_at = 0 if clean else None
        self._pending = []
        self._shared = False
        self._open = None
        self.revision += 1

    def mark_saved(self) -> None:
        self.save_at = self.cur
        self.revision += 1

    def mark_unsaved(self) -> None:
        """No state in the history equals the file (e.g. text restored without history)."""
        self.save_at = None
        self.revision += 1

    def record(self, op: Op, *, start: bool) -> None:
        """A change made by the user (or code) — ``start``: Scintilla began a new undo step."""
        if self._pending:  # an undo/redo never reached its last notification
            self._rebase()
        if self.cur < len(self._steps):  # new change after undo: the redo steps are gone
            self._close()
            if self.save_at is not None and self.save_at > self.cur:
                self.save_at = None
            del self._steps[self.cur :]
            del self._sizes[self.cur :]
            self._total = sum(self._sizes)
            self._shared = True  # the new last step may be referenced by a snapshot
        if start or self.cur == 0:
            self._close()
            self._steps.append([op])
            self._sizes.append(op.nbytes)
            self.cur += 1
            self._shared = False
            self._open = _Growing(op)
        else:
            if self.save_at == self.cur:  # Scintilla never joins a step across the save point
                self.save_at = None
            if self._open is None or not self._open.extend(op):
                self._close()
                if self._shared:
                    self._steps[-1] = list(self._steps[-1])
                    self._shared = False
                append_op(self._steps[-1], op)
                self._open = _Growing(self._steps[-1][-1])
            self._sizes[-1] += op.nbytes
        self._total += op.nbytes
        self.revision += 1
        if self._total > self.limit_bytes:
            self._trim()

    def performed(self, op: Op, *, redo: bool, last: bool) -> None:
        """A change made by Scintilla's Undo/Redo; ``last``: final notification of that step."""
        self._pending.append(op)
        if not last:
            return
        self._close()
        pending, self._pending = self._pending, []
        if redo:
            ok = self.cur < len(self._steps) and compact(pending) == self._steps[self.cur]
            delta = 1
        else:
            ok = self.cur > 0 and (
                compact([o.inverted() for o in reversed(pending)]) == self._steps[self.cur - 1]
            )
            delta = -1
        if ok:
            self.cur += delta
            self.revision += 1
        else:
            self._rebase()

    def adopt(self, snap: JournalSnapshot) -> None:
        """Take over a restored history (the document was rebuilt to match it)."""
        self._steps = [list(s) for s in snap.steps]
        self._sizes = [sum(op.nbytes for op in s) for s in snap.steps]
        self._total = sum(self._sizes)
        self.cur, self.save_at = snap.cur, snap.save_at
        self._pending, self._shared, self._open = [], False, None
        self.revision += 1

    def snapshot(self) -> JournalSnapshot:
        """Immutable copy for saving off the GUI thread; O(number of steps)."""
        self._flush()
        self._shared = True
        return JournalSnapshot(
            tuple(tuple(s) for s in self._steps),
            self.cur,
            self.save_at,
            (self.uid, self.revision),
        )

    # -- internals ----------------------------------------------------------------------------
    def _flush(self) -> None:
        """Write the growing op into ``steps[-1][-1]`` (it may keep growing afterwards)."""
        if self._open is None:
            return
        op = self._open.op()
        if self._steps[-1][-1] is not op:
            if self._shared:
                self._steps[-1] = list(self._steps[-1])
                self._shared = False
            self._steps[-1][-1] = op

    def _close(self) -> None:
        """Flush and stop growing: the next change starts a new op (or a new step)."""
        self._flush()
        self._open = None

    def _rebase(self) -> None:
        clean = self.is_clean() if self.is_clean is not None else False
        self.rebases += 1
        self.reset(clean=clean)

    def _trim(self) -> None:
        """Drop the oldest done steps until the history fits the limit (keep the newest)."""
        drop, total = 0, self._total
        while total > self.limit_bytes and drop < self.cur - 1:
            total -= self._sizes[drop]
            drop += 1
        if total > self.limit_bytes:  # one step alone is too big: keep nothing
            self._rebase()
            return
        if drop:
            del self._steps[:drop]
            del self._sizes[:drop]
            self._total = total
            self.cur -= drop
            if self.save_at is not None:
                self.save_at = self.save_at - drop if self.save_at >= drop else None
