"""Line-level changes of a buffer against a base text (git gutter, "revert change").

:func:`line_changes` compares the editor text with a base (the index or ``HEAD`` version of
the file) and returns the changed regions in *current* line numbers:

* ``added`` — lines ``[start, end)`` do not exist in the base;
* ``modified`` — lines ``[start, end)`` replace base lines ``[base_start, base_end)``;
* ``deleted`` — base lines ``[base_start, base_end)`` were removed; ``start == end`` is the
  current line *before which* they were (``start == line_count`` = after the last line). The
  gutter draws the marker between ``start - 1`` and ``start``.

Lines are split like Scintilla splits them (``\\r\\n``, ``\\r`` and ``\\n``) and compared
without their terminators, so a CRLF buffer against an LF index blob (``core.autocrlf``) is
not "all modified". A missing / added final newline marks the last line as modified (what
git reports as ``\\ No newline at end of file``).

The diff anchors on lines that are unique in both texts (patience diff), then runs
:class:`difflib.SequenceMatcher` on the small gaps between anchors: ~1-3 ms for a 5k-line file
with a few edits, where a plain ``SequenceMatcher`` takes ~35 ms.
"""

from __future__ import annotations

import bisect
import difflib
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from untitled3000.core.lines import content_lines

type ChangeKind = Literal["added", "modified", "deleted"]

# Windows bigger than this without unique anchors use SequenceMatcher's autojunk heuristic
# (fast, occasionally less minimal) instead of the exact but quadratic-ish search.
_AUTOJUNK_ABOVE = 2000


@dataclass(frozen=True, slots=True)
class LineChange:
    kind: ChangeKind
    start: int  # 0-based first changed line in the current text
    end: int  # exclusive; == start for "deleted"
    base_start: int  # 0-based lines of the base text this change replaces
    base_end: int  # exclusive; == base_start for "added"


def split_lines(text: str) -> tuple[list[str], bool]:
    """Lines without terminators and whether the text ends with a line terminator.

    ``"a\\nb\\n"`` → ``(["a", "b"], True)``; ``"a\\nb"`` → ``(["a", "b"], False)``;
    ``""`` → ``([], False)``. (Scintilla shows one more, empty line after a final
    terminator; that line is not part of the comparison.)
    """
    if not text:
        return [], False
    return content_lines(text), text[-1] in "\r\n"


def line_changes(base: str, current: str) -> list[LineChange]:
    """Changed regions of ``current`` relative to ``base``, in order (see module doc)."""
    a, a_eol = split_lines(base)
    b, b_eol = split_lines(current)
    changes: list[LineChange] = []
    for i1, i2, j1, j2 in diff_blocks(a, b):
        if i1 == i2:
            changes.append(LineChange("added", j1, j2, i1, i2))
        elif j1 == j2:
            changes.append(LineChange("deleted", j1, j1, i1, i2))
        else:
            changes.append(LineChange("modified", j1, j2, i1, i2))
    if a and b and a_eol != b_eol:
        # Only the terminator of the last line differs: git sees that line as modified.
        last = changes[-1] if changes else None
        if last is not None and last.kind != "deleted" and last.end == len(b):
            pass  # the last line is already part of an added / modified block
        elif last is not None and last.kind == "deleted" and last.start == len(b):
            if not b_eol:  # base "a\nb\n", current "a": the unterminated line replaces the tail
                changes[-1] = LineChange(
                    "modified", len(b) - 1, len(b), last.base_start - 1, last.base_end
                )
            # else the deleted tail carries the terminator change
        else:
            changes.append(LineChange("modified", len(b) - 1, len(b), len(a) - 1, len(a)))
    return changes


def diff_blocks(a: Sequence[str], b: Sequence[str]) -> list[tuple[int, int, int, int]]:
    """Non-equal blocks ``(i1, i2, j1, j2)`` turning ``a[i1:i2]`` into ``b[j1:j2]``, in order.

    Like the non-``equal`` opcodes of :class:`difflib.SequenceMatcher` (``replace`` blocks
    merged with adjacent inserts / deletes), computed with unique-line anchors first.
    """
    # The common prefix / suffix first, on the strings: a typical edit leaves almost the
    # whole file around it unchanged, and interning, pairing and sorting it line by line
    # was most of the cost.
    n = min(len(a), len(b))
    pre = 0
    while pre < n and a[pre] == b[pre]:
        pre += 1
    suf = 0
    while suf < n - pre and a[len(a) - 1 - suf] == b[len(b) - 1 - suf]:
        suf += 1
    a_mid, b_mid = a[pre : len(a) - suf], b[pre : len(b) - suf]
    if not a_mid and not b_mid:
        return []
    ids: dict[str, int] = {}
    ia = [ids.setdefault(x, len(ids)) for x in a_mid]
    ib = [ids.setdefault(x, len(ids)) for x in b_mid]
    matches = _matching_blocks(ia, ib)
    out: list[tuple[int, int, int, int]] = []
    i = j = 0
    for mi, mj, size in matches:
        if i < mi or j < mj:
            out.append((i + pre, mi + pre, j + pre, mj + pre))
        i, j = mi + size, mj + size
    if i < len(ia) or j < len(ib):
        out.append((i + pre, len(ia) + pre, j + pre, len(ib) + pre))
    return out


def _matching_blocks(a: list[int], b: list[int]) -> list[tuple[int, int, int]]:
    """Matching runs ``(i, j, size)`` in increasing order (no terminating sentinel)."""
    pairs: list[tuple[int, int]] = []  # matched (i, j) line pairs, later merged into runs
    stack = [(0, len(a), 0, len(b))]
    while stack:
        alo, ahi, blo, bhi = stack.pop()
        # common prefix / suffix
        while alo < ahi and blo < bhi and a[alo] == b[blo]:
            pairs.append((alo, blo))
            alo += 1
            blo += 1
        while alo < ahi and blo < bhi and a[ahi - 1] == b[bhi - 1]:
            ahi -= 1
            bhi -= 1
            pairs.append((ahi, bhi))
        if alo >= ahi or blo >= bhi:
            continue
        anchors = _unique_anchors(a, alo, ahi, b, blo, bhi)
        if not anchors:
            sm = difflib.SequenceMatcher(
                None, a[alo:ahi], b[blo:bhi], autojunk=(ahi - alo) + (bhi - blo) > _AUTOJUNK_ABOVE
            )
            for i, j, size in sm.get_matching_blocks():
                for k in range(size):
                    pairs.append((alo + i + k, blo + j + k))
            continue
        # recurse into the gaps between anchors (pushed in reverse: order does not matter,
        # pairs are sorted at the end)
        pi, pj = alo, blo
        for ai, bj in anchors:
            pairs.append((ai, bj))
            if pi < ai or pj < bj:
                stack.append((pi, ai, pj, bj))
            pi, pj = ai + 1, bj + 1
        if pi < ahi or pj < bhi:
            stack.append((pi, ahi, pj, bhi))
    pairs.sort()
    runs: list[tuple[int, int, int]] = []
    for i, j in pairs:
        if runs:
            ri, rj, size = runs[-1]
            if ri + size == i and rj + size == j:
                runs[-1] = (ri, rj, size + 1)
                continue
        runs.append((i, j, 1))
    return runs


def _unique_anchors(
    a: list[int], alo: int, ahi: int, b: list[int], blo: int, bhi: int
) -> list[tuple[int, int]]:
    """Lines unique in both windows, longest increasing subsequence by position (patience)."""
    count_a: dict[int, int] = {}
    for x in a[alo:ahi]:
        count_a[x] = count_a.get(x, 0) + 1
    pos_b: dict[int, int] = {}
    count_b: dict[int, int] = {}
    for j in range(blo, bhi):
        x = b[j]
        if count_a.get(x) == 1:
            count_b[x] = count_b.get(x, 0) + 1
            pos_b[x] = j
    cands = [
        (i, pos_b[a[i]]) for i in range(alo, ahi) if count_b.get(a[i]) == 1 and count_a[a[i]] == 1
    ]
    if not cands:
        return []
    return _lis(cands)


def _lis(cands: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Longest subsequence of ``cands`` (sorted by i) with increasing j (patience sorting)."""
    tails: list[int] = []  # j value at the end of the best run of each length
    tail_idx: list[int] = []
    prev: list[int] = [-1] * len(cands)
    for k, (_i, j) in enumerate(cands):
        pos = bisect.bisect_left(tails, j)
        if pos == len(tails):
            tails.append(j)
            tail_idx.append(k)
        else:
            tails[pos] = j
            tail_idx[pos] = k
        prev[k] = tail_idx[pos - 1] if pos else -1
    out: list[tuple[int, int]] = []
    k = tail_idx[-1]
    while k >= 0:
        out.append(cands[k])
        k = prev[k]
    out.reverse()
    return out
