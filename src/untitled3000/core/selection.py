"""Multi-selection semantics, independent of Scintilla.

All positions are byte offsets into the UTF-8 text (what Scintilla uses). "Word" characters
are ASCII letters/digits/underscore and every non-ASCII byte (so Polish words are words),
like Scintilla's default classification.

Semantics:
* Alt+F3 (:func:`find_all_under`): empty main selection → word under caret, whole-word and
  case-sensitive; non-empty → literal, case-sensitive. Selects every occurrence.
* Ctrl+D (:func:`add_next`): empty selection(s) → expand to the word(s) under the caret(s)
  and switch to whole-word mode; otherwise add the next occurrence (wrapping) of the main
  selection's text after the last added one. The new region becomes the main one.
* Ctrl+K Ctrl+D (:func:`skip_next`): drop the last added region and add the next occurrence.
* Ctrl+U (:func:`undo_step`): revert the last selection step.
* Ctrl+Alt+Up/Down (:func:`add_caret_line`): add a caret on the line above/below the
  top/bottom-most caret, keeping the goal column (in characters).

Every operation returns a new :class:`SelectionState` whose ``history`` lets Ctrl+U step back.
"""

from __future__ import annotations

import itertools
from bisect import bisect_left, bisect_right
from dataclasses import dataclass, field

Sel = tuple[int, int]  # (anchor, caret)


@dataclass(frozen=True)
class SelectionState:
    sels: list[Sel]
    main: int = 0
    whole_word: bool = False  # Ctrl+D mode, set when started from an empty caret
    goal_column: int | None = None  # Ctrl+Alt+Up/Down wanted column (characters)
    history: tuple[SelectionState, ...] = field(default=(), repr=False, compare=False)

    @property
    def main_sel(self) -> Sel:
        return self.sels[self.main]

    def _next(self, sels: list[Sel], main: int, **changes: object) -> SelectionState:
        snapshot = SelectionState(
            self.sels, self.main, self.whole_word, self.goal_column, self.history
        )
        kw: dict[str, object] = {"whole_word": self.whole_word, "goal_column": None}
        kw.update(changes)
        return SelectionState(sels, main, history=(*self.history, snapshot)[-200:], **kw)  # type: ignore[arg-type]


def _is_word_byte(b: int) -> bool:
    return b >= 0x80 or b == 0x5F or 0x30 <= b <= 0x39 or 0x41 <= b <= 0x5A or 0x61 <= b <= 0x7A


def word_at(text: bytes, pos: int) -> Sel | None:
    """``(start, end)`` of the word touching ``pos`` (caret inside or right after), or None."""
    n = len(text)
    pos = max(0, min(pos, n))
    if pos < n and _is_word_byte(text[pos]):
        start = pos
    elif pos > 0 and _is_word_byte(text[pos - 1]):
        start = pos - 1
    else:
        return None
    while start > 0 and _is_word_byte(text[start - 1]):
        start -= 1
    end = start
    while end < n and _is_word_byte(text[end]):
        end += 1
    return start, end


def _is_whole_word(text: bytes, start: int, end: int) -> bool:
    before_ok = start == 0 or not _is_word_byte(text[start - 1])
    after_ok = end >= len(text) or not _is_word_byte(text[end])
    return before_ok and after_ok


def find_all(text: bytes, needle: bytes, *, whole_word: bool) -> list[Sel]:
    """Non-overlapping, case-sensitive occurrences of ``needle`` as ``(start, end)``."""
    if not needle:
        return []
    out: list[Sel] = []
    i = text.find(needle)
    while i >= 0:
        end = i + len(needle)
        if not whole_word or _is_whole_word(text, i, end):
            out.append((i, end))
            i = text.find(needle, end)
        else:
            i = text.find(needle, i + 1)
    return out


def _region(sel: Sel) -> Sel:
    a, c = sel
    return (a, c) if a <= c else (c, a)


def _find_next(
    text: bytes, needle: bytes, after: int, whole_word: bool, taken: set[Sel]
) -> Sel | None:
    """Next occurrence starting at/after ``after`` (wrapping) not already in ``taken``.
    Searches forward from ``after`` and stops at the first hit (listing every occurrence of
    a 5 MB file first cost Ctrl+D 170 ms per press, W-28)."""
    if not needle:
        return None
    n = len(needle)
    for lo, hi in ((after, len(text)), (0, after)):
        i = text.find(needle, lo)
        while 0 <= i < hi:
            end = i + n
            if whole_word and not _is_whole_word(text, i, end):
                i = text.find(needle, i + 1)
            elif (i, end) in taken:
                i = text.find(needle, end)
            else:
                return i, end
    return None


def find_all_under(text: bytes, state: SelectionState) -> SelectionState:
    a, c = state.main_sel
    if a == c:
        w = word_at(text, c)
        if w is None:
            return state
        needle, whole = text[w[0] : w[1]], True
        main_region = w
    else:
        main_region = _region((a, c))
        needle, whole = text[main_region[0] : main_region[1]], False
    regions = find_all(text, needle, whole_word=whole)
    if not regions:
        return state
    main = regions.index(main_region) if main_region in regions else 0
    return state._next(regions, main, whole_word=whole)


def add_next(text: bytes, state: SelectionState) -> SelectionState:
    if any(a == c for a, c in state.sels):
        # expand every empty caret to its word; enter whole-word mode
        sels: list[Sel] = []
        for a, c in state.sels:
            if a == c:
                w = word_at(text, c)
                sels.append(w if w is not None else (a, c))
            else:
                sels.append((a, c))
        if sels == state.sels:
            return state
        return state._next(_dedupe(sels), min(state.main, len(_dedupe(sels)) - 1), whole_word=True)
    start, end = _region(state.main_sel)
    needle = text[start:end]
    taken = {_region(s) for s in state.sels}
    nxt = _find_next(text, needle, end, state.whole_word, taken)
    if nxt is None:
        return state
    sels = [*state.sels, nxt]
    return state._next(sels, len(sels) - 1)


def skip_next(text: bytes, state: SelectionState) -> SelectionState:
    a, c = state.main_sel
    if a == c:
        return add_next(text, state)
    start, end = _region((a, c))
    needle = text[start:end]
    rest = [s for i, s in enumerate(state.sels) if i != state.main]
    taken = {_region(s) for s in rest} | {(start, end)}
    nxt = _find_next(text, needle, end, state.whole_word, taken)
    if nxt is None:
        return state
    sels = [*rest, nxt]
    return state._next(sels, len(sels) - 1)


def undo_step(state: SelectionState) -> SelectionState:
    if not state.history:
        return state
    return state.history[-1]


def _line_starts(text: bytes) -> list[int]:
    starts = [0]
    i = text.find(b"\n")
    while i >= 0:
        starts.append(i + 1)
        i = text.find(b"\n", i + 1)
    return starts


def _line_of(starts: list[int], pos: int) -> int:
    lo, hi = 0, len(starts) - 1
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if starts[mid] <= pos:
            lo = mid
        else:
            hi = mid - 1
    return lo


def _line_bytes(text: bytes, starts: list[int], line: int) -> bytes:
    end = starts[line + 1] - 1 if line + 1 < len(starts) else len(text)
    chunk = text[starts[line] : end]
    return chunk[:-1] if chunk.endswith(b"\r") else chunk


def _char_col(line: bytes, byte_col: int) -> int:
    return len(line[:byte_col].decode("utf-8", errors="replace"))


def _byte_col(line: bytes, char_col: int) -> int:
    s = line.decode("utf-8", errors="replace")
    return len(s[: min(char_col, len(s))].encode("utf-8"))


def add_caret_line(text: bytes, state: SelectionState, *, down: bool) -> SelectionState:
    starts = _line_starts(text)
    carets = [c for _, c in state.sels]
    edge = max(carets) if down else min(carets)
    line = _line_of(starts, edge)
    target = line + 1 if down else line - 1
    # a trailing "\n" creates an empty last "line" that Scintilla also has; allow it
    if target < 0 or target >= len(starts):
        return state
    goal = state.goal_column
    if goal is None:
        main_caret = state.main_sel[1]
        mline = _line_of(starts, main_caret)
        goal = _char_col(_line_bytes(text, starts, mline), main_caret - starts[mline])
    pos = starts[target] + _byte_col(_line_bytes(text, starts, target), goal)
    if any(c == pos and a == pos for a, c in state.sels):
        return state
    sels = [*state.sels, (pos, pos)]
    return state._next(sels, state.main, goal_column=goal)


def selections_from_changes(changes: list[tuple[str, int, int]]) -> list[Sel]:
    """Selections to show after an Undo/Redo, from the modifications it performed.

    ``changes`` are ``("insert" | "delete", pos, length)`` in the order Scintilla reported them
    (each position is valid in the document *at that moment*). Re-inserted text becomes a
    selected region, a deletion leaves a caret where the text was — so undoing a multi-caret
    edit gives you all the carets / selections back instead of a single caret.
    """
    return _PointList(_backwards(changes)).run(changes)


def _backwards(changes: list[tuple[str, int, int]]) -> bool:
    """Do the changes mostly go from the end of the document to its start?"""
    down = sum(1 for a, b in itertools.pairwise(changes) if b[1] < a[1])
    up = sum(1 for a, b in itertools.pairwise(changes) if b[1] > a[1])
    return down > up


class _PointList:
    """Every region end as a point in one sorted list; a change moves the points at or after
    its position. Linear for the usual Undo / Redo of an edit made at many places (Replace All,
    multi-caret typing), where moving every later point per change was quadratic:

    * points are stored as ``coord - base``: moving the points after a change touches the
      shorter side (those points, or ``base`` plus the points before them);
    * ``coord`` is the position (``sign`` 1) or minus the position (``sign`` -1, for changes
      that go backwards), so new points land at the end of the list instead of its start.
    """

    def __init__(self, backwards: bool) -> None:
        self.sign = -1 if backwards else 1
        self.vals: list[int] = []  # coord - base, sorted
        self.owners: list[int] = []  # region index * 2 + (0 = start, 1 = end)
        self.base = 0
        self.alive: list[bool] = []

    def _key(self, pos: int) -> int:
        return self.sign * pos - self.base

    def _at_or_after(self, pos: int) -> tuple[int, int]:
        """Index range of the points with a position >= ``pos``."""
        if self.sign > 0:
            return bisect_left(self.vals, self._key(pos)), len(self.vals)
        return 0, bisect_right(self.vals, self._key(pos))

    def _between(self, pos: int, end: int) -> tuple[int, int]:
        """Index range of the points strictly between ``pos`` and ``end``."""
        if self.sign > 0:
            return bisect_right(self.vals, self._key(pos)), bisect_left(self.vals, self._key(end))
        return bisect_right(self.vals, self._key(end)), bisect_left(self.vals, self._key(pos))

    def _move(self, lo: int, hi: int, delta: int) -> None:
        """Move the positions of the points ``lo:hi`` (a prefix or a suffix) by ``delta``."""
        vals, n = self.vals, len(self.vals)
        if lo >= hi or delta == 0:
            return
        d = self.sign * delta
        if hi - lo <= n - (hi - lo):
            for i in range(lo, hi):
                vals[i] += d
        else:  # move everything via ``base``, then the (shorter) rest back
            self.base += d
            for i in range(hi, n) if lo == 0 else range(lo):
                vals[i] -= d

    def _add_region(self, start: int, end: int) -> None:
        r = len(self.alive)
        self.alive.append(True)
        for pos, owner in ((start, 2 * r), (end, 2 * r + 1)):
            i = bisect_right(self.vals, self._key(pos))
            self.vals.insert(i, self._key(pos))
            self.owners.insert(i, owner)

    def _drop_carets_at(self, pos: int) -> None:
        vals, owners = self.vals, self.owners
        lo = bisect_left(vals, self._key(pos))
        hi = bisect_right(vals, self._key(pos))
        if hi - lo < 2:
            return
        seen: dict[int, int] = {}
        for o in owners[lo:hi]:
            seen[o >> 1] = seen.get(o >> 1, 0) + 1
        carets = {r for r, count in seen.items() if count == 2}
        if not carets:
            return
        keep = [j for j in range(lo, hi) if owners[j] >> 1 not in carets]
        vals[lo:hi] = [vals[j] for j in keep]
        owners[lo:hi] = [owners[j] for j in keep]
        for r in carets:
            self.alive[r] = False

    def run(self, changes: list[tuple[str, int, int]]) -> list[Sel]:
        for kind, pos, length in changes:
            if kind == "insert":
                # a caret left by a deletion at this very spot is replaced by the inserted text
                self._drop_carets_at(pos)
                self._move(*self._at_or_after(pos), length)
                self._add_region(pos, pos + length)
            else:  # delete [pos, pos+length): points inside collapse to pos
                end = pos + length
                lo, hi = self._between(pos, end)
                for i in range(lo, hi):
                    self.vals[i] = self._key(pos)
                self._move(*self._at_or_after(end), -length)
                self._add_region(pos, pos)
        final = [[0, 0] for _ in self.alive]
        for v, o in zip(self.vals, self.owners, strict=True):
            final[o >> 1][o & 1] = self.sign * (v + self.base)
        # an insert and a delete at the same spot → keep the (larger) region
        out: dict[int, int] = {}
        for r, (start, end) in enumerate(final):
            if self.alive[r] and end > out.get(start, start - 1):
                out[start] = end
        return [(s, e) for s, e in sorted(out.items())]


def _dedupe(sels: list[Sel]) -> list[Sel]:
    seen: set[Sel] = set()
    out: list[Sel] = []
    for s in sels:
        r = _region(s)
        if r not in seen:
            seen.add(r)
            out.append(s)
    return out
