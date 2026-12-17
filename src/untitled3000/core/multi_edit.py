"""The one way to apply many edits to a document (pure; no wx).

Editing commands that touch several ranges (toggle comment, change case, join lines,
Replace All) describe their work as a list of edits and let :func:`plan_edits` check it and
work out where the carets and selections end up. The editor side
(``ui/editor/apply_edits.py``) then applies the plan in one undo action.

Positions are the document's own: UTF-8 byte offsets, as Scintilla counts them. An edit is
``(start, end, replacement)``: the bytes ``[start, end)`` become ``replacement``. The
replacement is the caller's text, used as given: the helper never converts line endings.

Rules
-----
* Edits may be given in any order. Two edits overlap when one starts before the other ends;
  that raises :class:`OverlapError` (never a silent merge). Edits that only touch
  (``a.end == b.start``) are fine, and so are several insertions (``start == end``) at the
  same position: they end up in the order given.
* ``plan.steps`` are the edits from the end of the document backwards, so applying them one
  by one never invalidates the positions of the ones still to come.
* **Remapped selections** (``plan.selections``, same order as the input; each caret and
  anchor is moved on its own, so the direction of a selection is kept). For a position ``p``
  and the edit ``(start, end, text)`` nearest before it:

  - ``p`` before an edit, or at the start of a replaced range (``start == p < end``): the
    edit's own change does not move it; it moves only by the edits before it.
  - ``p`` at a pure insertion (``start == end == p``): ends up **after** the inserted text.
  - ``p`` strictly inside a replaced range (``start < p < end``): ends up at the **end of the
    replacement**; so does ``p == end``.
  - ``p`` after an edit: moved by the edit's length change.

Complexity: O(edits) to check and measure (a sort only when the edits are not already in
order) and O(log edits) per remapped position; the document is never scanned.
"""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from itertools import pairwise

Edit = tuple[int, int, str]
Sel = tuple[int, int]


class OverlapError(ValueError):
    """Two edits cover some of the same bytes."""


@dataclass(frozen=True, slots=True)
class EditPlan:
    steps: tuple[Edit, ...]
    """The edits from the end of the document backwards (apply in this order)."""
    selections: tuple[Sel, ...]
    """The input selections after the edits, in the input order."""


def plan_edits(edits: Iterable[Edit], selections: Sequence[Sel] = ()) -> EditPlan:
    """Check ``edits`` (see the module doc) and remap ``selections`` over them."""
    ordered = list(edits)
    for i, (start, end, _) in enumerate(ordered):
        if start < 0 or end < start:
            raise ValueError(f"bad edit range {start}..{end} (edit {i})")
    if any(ordered[i][:2] > ordered[i + 1][:2] for i in range(len(ordered) - 1)):
        ordered.sort(key=lambda e: e[:2])  # stable: same-position insertions keep their order
    for prev, nxt in pairwise(ordered):
        if nxt[0] < prev[1]:
            raise OverlapError(f"edits {prev[:2]} and {nxt[:2]} overlap")
    starts = [e[0] for e in ordered]
    shift_before = [0]  # shift_before[k]: total length change of the first k edits
    lengths: list[int] = []
    for start, end, text in ordered:
        n = len(text.encode())
        lengths.append(n)
        shift_before.append(shift_before[-1] + n - (end - start))

    def remap(p: int) -> int:
        k = bisect_right(starts, p)  # edits [0, k) start at or before p
        if k == 0:
            return p
        start, end, _ = ordered[k - 1]
        if p >= end:  # after the edit, at its end or at a pure insertion
            return p + shift_before[k]
        if p == start:
            return p + shift_before[k - 1]
        return start + shift_before[k - 1] + lengths[k - 1]

    return EditPlan(
        steps=tuple(reversed(ordered)),
        selections=tuple((remap(a), remap(c)) for a, c in selections),
    )


def diff_edit(old: str, new: str) -> Edit | None:
    """The one contiguous edit that turns ``old`` into ``new`` as ``(start, end, text)``
    with UTF-8 byte offsets into ``old`` (longest common prefix and suffix kept); ``None``
    when they are equal. For callers whose transformation returns the new text of a line."""
    if old == new:
        return None
    limit = min(len(old), len(new))
    prefix = 0
    while prefix < limit and old[prefix] == new[prefix]:
        prefix += 1
    suffix = 0
    while suffix < limit - prefix and old[len(old) - 1 - suffix] == new[len(new) - 1 - suffix]:
        suffix += 1
    start = len(old[:prefix].encode())
    end = len(old[: len(old) - suffix].encode())
    return start, end, new[prefix : len(new) - suffix]


def fold_ranges(ranges: Iterable[Sel]) -> list[Sel]:
    """Sorted ranges where overlapping or nested ones are folded into their union. Ranges that
    only touch (``a.end == b.start``) stay apart. For commands that edit "every range" but
    whose ranges (a caret widened to its word or line, a selection) may overlap: fold first,
    edit each union once, and :func:`plan_edits` never sees an overlap."""
    out: list[Sel] = []
    for start, end in sorted(ranges):
        if out and start < out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], end))
        else:
            out.append((start, end))
    return out


def _int(what: str, value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{what} must be an int, not {type(value).__name__}")
    return value


def check_edits(edits: Iterable[tuple[int, int, str]], length: int) -> list[Edit]:
    """The edits of a plugin as a list, each checked against a text of ``length`` positions:
    ints (not bools), ``0 <= start <= end <= length``, text a ``str``. ``TypeError`` for a
    wrong type, ``ValueError`` for a bad range; nothing else is looked at (overlaps are
    :func:`plan_edits`'s business)."""
    out: list[Edit] = []
    for i, (a, b, text) in enumerate(edits):
        start, end = _int("start", a), _int("end", b)
        if not isinstance(text, str):
            raise TypeError(f"edit text must be a str, not {type(text).__name__}")
        if start < 0 or end < start or end > length:
            raise ValueError(f"bad edit range {start}..{end} (edit {i}, text length {length})")
        out.append((start, end, text))
    return out


def check_positions(selections: Iterable[Sel], length: int) -> list[Sel]:
    """``(anchor, caret)`` pairs as a list, each an int (not bool) within ``0..length``."""
    out: list[Sel] = []
    for i, (a, b) in enumerate(selections):
        pair = (_int("selection anchor", a), _int("selection caret", b))
        if min(pair) < 0 or max(pair) > length:
            raise ValueError(f"bad selection {pair[0]}..{pair[1]} (selection {i}, length {length})")
        out.append(pair)
    return out


def length_after(length: int, edits: Iterable[Edit]) -> int:
    """The length (in characters) of a text of ``length`` after ``edits`` (characters)."""
    return length + sum(len(text) - (end - start) for start, end, text in edits)
