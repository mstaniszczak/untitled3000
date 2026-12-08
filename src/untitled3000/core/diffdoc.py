"""The diff view's document: a whole file as rows of a diff (pure, no I/O, no wx).

A :class:`DiffDocument` is what the diff page renders (``docs/dev/diffview.md``): one
:class:`Row` per shown line, in order —

* ``" "`` context (both line numbers), ``"-"`` removed (old number), ``"+"`` added (new
  number), placed **in the file** like GitHub / GitLab show them;
* ``"gap"`` — lines that are not available (``gap`` old / ``gap_new`` new lines), only in a
  *hunks-only* document (texts missing, too big, or not matching the hunks) or with a
  limited ``context``. ``gap == -1`` is a gap of unknown size after the last hunk (see
  *Expanding gaps*).

Line numbers are **1-based**. ``text`` is the decoded line without its EOL; lines are split
like the editor splits them (``\\n``, ``\\r\\n``, lone ``\\r`` — see
:func:`untitled3000.core.line_changes.split_lines`). ``no_eol`` marks a line without a line
break at the end of its side; ``eol_changed`` marks a ``-``/``+`` pair whose lines differ
only in a trailing ``\\r`` (CRLF ↔ LF; the page shows "line ending changed").

**Hunks** (:class:`DocHunk`) are row ranges ``first..last`` — the hunk's own lines including
the context lines inside the hunk, not the file context laid around it. ``source`` is the
index into the :class:`~untitled3000.core.gitdiff.FileDiff`'s hunks (stageable) or None for
computed hunks. A row's ``hunk`` is the index into ``DiffDocument.hunks``; its ``index`` is
the line index inside the source hunk, so :meth:`DiffDocument.lines_in` turns selected rows
straight into a :func:`~untitled3000.core.gitdiff.build_patch` selection.

**Split pairing** (``split``, one ``(left row | -1, right row | -1)`` per split-view line):
a *change block* is a run of ``-``/``+`` rows of one hunk; its i-th removed row pairs with
its i-th added row, the longer side's rest with ``-1`` (a filler on the other side).
Context and gap rows pair with themselves. The same pairs feed ``eol_changed`` and the word
spans of :mod:`untitled3000.core.intraline`.

Builders
--------
* :func:`from_hunks` — git's (or a forge's) hunks laid over the whole file. Every hunk line
  and every line between hunks is checked against the texts; a mismatch, a missing text or
  more than ``max_lines`` lines on a side falls back to **hunks only** (gap rows between /
  around the hunks). A side that does not exist (added / deleted file) may be passed as
  None — it is the empty text.
* :func:`from_texts` — computed with :func:`~untitled3000.core.line_changes.diff_blocks`
  (``ignore_whitespace``: lines compared with every whitespace run removed; the rows still
  show the real text, context rows the new side's). Hunks are formed like git's (changes
  closer than ``2 * context`` lines merge; ``context=None`` keeps the whole file and uses
  git's default of 3 lines for the hunk ranges) and are not stageable. None = empty text.

Expanding gaps
--------------
A hunks-only document of a change request whose commits are not local can load the lines of
its gaps from the host (the file at the head commit). ``from_hunks(..., expand=...)`` lays
those lines out as ordinary context rows (``hunk=None``: outside the host's hunks, so a host
that only takes comments inside the diff refuses them — the page shows why). ``expand`` maps a
*gap key* (the index of the host hunk after the gap; ``len(fd.hunks)`` for the end of the
file) to ``(from_above, from_below)``: lines shown below the hunk above the gap / above the
hunk below it. :func:`expand_step` computes the new pair for a click; :func:`head_matches`
checks that a fetched file is the one the hunks describe. With ``open_end`` a gap of unknown
size follows the last hunk when it ends in full context (the file probably continues).

:meth:`DiffDocument.to_wire` produces the page's compact JSON form (see the spec's "Wire
form"); syntax style runs come from the host (already UTF-16), word spans from
:mod:`~untitled3000.core.intraline`. :func:`anchor` places a review thread on rows.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any, Literal

from untitled3000.core import intraline
from untitled3000.core.gitdiff import DiffLine, FileDiff
from untitled3000.core.line_changes import diff_blocks

type RowKind = Literal[" ", "+", "-", "gap"]
type Side = Literal["old", "new"]
type StyleRuns = Sequence[Sequence[int]]  # [(start, length, style)], UTF-16 offsets

#: Default ``max_lines`` of :func:`from_hunks` (the ``diff.max_lines`` setting's default).
MAX_LINES = 50_000
#: Context lines of computed hunks when ``from_texts(context=None)`` (git's default).
DEFAULT_CONTEXT = 3
#: Wire ``flags`` bits.
FLAG_NO_EOL = 1
FLAG_EOL_CHANGED = 2
#: Wire ``flags`` of a gap row (only when the gap can be expanded): a hunk lies above /
#: below it (lines can be loaded downwards from the one above / upwards from the one below).
FLAG_GAP_ABOVE = 4
FLAG_GAP_BELOW = 8
#: Lines one *load more* click adds to a gap.
EXPAND_STEP = 10

_EOL = re.compile(r"(\r\n|\r|\n)")
_WS = re.compile(r"\s+")
# comparison suffix per line terminator ("\n" never occurs inside a line: it marks "no EOL")
_EOL_KEY = {"\r\n": "\r", "\n": "", "\r": "", "": "\n"}


@dataclass(frozen=True, slots=True)
class Row:
    kind: RowKind
    old: int | None  # 1-based old line number (None for "+" and "gap")
    new: int | None  # 1-based new line number (None for "-" and "gap")
    text: str  # decoded line, no EOL ("" for "gap")
    hunk: int | None = None  # index into DiffDocument.hunks (None: outside every hunk)
    index: int | None = None  # index into the source FileDiff.hunks[...].lines (staging)
    no_eol: bool = False  # the line has no newline at the end of its side
    eol_changed: bool = False  # "-"/"+" pair that differs only in "\r"
    gap: int = 0  # "gap": number of old lines not available
    gap_new: int = 0  # "gap": number of new lines not available
    gap_key: int = -1  # "gap": the key of ``from_hunks(expand=...)`` (-1: not expandable)
    gap_above: bool = False  # "gap": a hunk lies above it (lines can load downwards)
    gap_below: bool = False  # "gap": a hunk lies below it (lines can load upwards)


@dataclass(frozen=True, slots=True)
class DocHunk:
    first: int  # first row (inclusive)
    last: int  # last row (inclusive) — the hunk's own lines, not the context around it
    header: str  # "@@ -a,b +c,d @@ section"
    source: int | None  # index into the FileDiff's hunks (None: computed, not stageable)


@dataclass(frozen=True, slots=True)
class Anchor:
    row: int  # row of the (last) line
    start_row: int | None = None  # first row of a multi-line range (None: single line)


@dataclass(frozen=True, slots=True)
class DiffDocument:
    rows: tuple[Row, ...]
    hunks: tuple[DocHunk, ...]
    split: tuple[tuple[int, int], ...]  # (left row | -1, right row | -1) per split line
    complete: bool  # False: has "gap" rows (texts missing / too big / mismatch)
    _old: dict[int, int] = field(init=False, repr=False, compare=False, hash=False)
    _new: dict[int, int] = field(init=False, repr=False, compare=False, hash=False)

    def __post_init__(self) -> None:
        old: dict[int, int] = {}
        new: dict[int, int] = {}
        for i, r in enumerate(self.rows):
            if r.old is not None:
                old[r.old] = i
            if r.new is not None:
                new[r.new] = i
        object.__setattr__(self, "_old", old)
        object.__setattr__(self, "_new", new)

    def row_of(self, side: Side, line: int) -> int | None:
        """The row showing 1-based ``line`` of ``side`` (None: not in the document)."""
        return (self._old if side == "old" else self._new).get(line)

    def change_rows(self) -> list[int]:
        """The first row of each change block (next / previous change)."""
        out: list[int] = []
        prev: Row | None = None
        for i, r in enumerate(self.rows):
            if _is_change(r) and not (
                prev is not None and _is_change(prev) and prev.hunk == r.hunk
            ):
                out.append(i)
            prev = r
        return out

    def lines_in(self, rows: Iterable[int]) -> dict[int, frozenset[int]]:
        """Rows → ``{source hunk: line indices}`` for :func:`core.gitdiff.build_patch`.

        Only ``+``/``-`` rows of stageable hunks count; context / gap rows, rows of computed
        hunks and out-of-range rows are ignored. Hunks without selected lines are absent.
        """
        out: dict[int, set[int]] = {}
        n = len(self.rows)
        for r in rows:
            if not 0 <= r < n:
                continue
            row = self.rows[r]
            if not _is_change(row) or row.hunk is None or row.index is None:
                continue
            src = self.hunks[row.hunk].source
            if src is not None:
                out.setdefault(src, set()).add(row.index)
        return {k: frozenset(v) for k, v in sorted(out.items())}

    def to_wire(
        self,
        styles: Mapping[int, StyleRuns] | None = None,
        *,
        word_diff: bool = True,
        expandable: bool = False,
    ) -> dict[str, Any]:
        """The page's JSON form (spec: "Wire form").

        ``styles`` maps a row to its syntax style runs ``[(start, length, style)]`` in UTF-16
        code units (computed by the host); rows without an entry get ``[]``. ``word_diff``
        adds the intraline spans of every split pair. ``expandable``: the gap rows carry
        the flags that make the page offer *load more lines*.
        """
        rows = self.rows
        words: dict[int, list[intraline.Span]] = {}
        if word_diff:
            for left, right in self.split:
                if left < 0 or right < 0 or left == right:
                    continue
                a, b = rows[left], rows[right]
                if a.eol_changed or a.text == b.text:
                    continue
                sa, sb = intraline.changes(a.text, b.text)
                if sa:
                    words[left] = sa
                if sb:
                    words[right] = sb
        out_rows: list[list[Any]] = []
        for i, r in enumerate(rows):
            if r.kind == "gap":
                gflags = 0
                if expandable and r.gap_key >= 0:
                    gflags = (FLAG_GAP_ABOVE if r.gap_above else 0) | (
                        FLAG_GAP_BELOW if r.gap_below else 0
                    )
                out_rows.append(["gap", None, None, None, gflags, "", [r.gap, r.gap_new], []])
                continue
            flags = (FLAG_NO_EOL if r.no_eol else 0) | (FLAG_EOL_CHANGED if r.eol_changed else 0)
            runs = styles.get(i) if styles else None
            out_rows.append(
                [
                    r.kind,
                    r.old,
                    r.new,
                    r.hunk,
                    flags,
                    r.text,
                    [list(x) for x in runs] if runs else [],
                    [list(s) for s in words[i]] if i in words else [],
                ]
            )
        return {
            "rows": out_rows,
            "hunks": [
                {
                    "first": h.first,
                    "last": h.last,
                    "header": h.header,
                    "stage": h.source is not None,
                }
                for h in self.hunks
            ],
            "split": [list(p) for p in self.split],
            "complete": self.complete,
        }


def anchor(
    doc: DiffDocument,
    side: Side,
    line: int,
    start_side: Side | None = None,
    start_line: int | None = None,
) -> Anchor | None:
    """Rows of a review thread on ``line`` of ``side`` (+ a range from ``start_line``).

    None when the (last) line is not in the document (a gap, outside the file). A range
    start that is not in the document, or lies after the end row, is dropped
    (``start_row=None``). Whether an outdated thread still belongs there is the forge
    layer's decision.
    """
    row = doc.row_of(side, line)
    if row is None:
        return None
    start: int | None = None
    if start_line is not None:
        s = doc.row_of(start_side or side, start_line)
        if s is not None and s <= row:
            start = s
    return Anchor(row, start)


# ------------------------------------------------------------------------------- building


def _is_change(r: Row) -> bool:
    return r.kind == "-" or r.kind == "+"


def _split(text: str) -> tuple[list[str], list[str]]:
    """Lines without terminators and each line's terminator (``""``: unterminated last)."""
    parts = _EOL.split(text)
    lines = parts[0::2]
    eols = parts[1::2]
    eols.append("")
    if lines[-1] == "":
        lines.pop()
        eols.pop()
    return lines, eols


def _hunk_header(a1: int, a2: int, b1: int, b2: int) -> str:
    """git's header for 0-based ranges ``a[a1:a2]`` → ``b[b1:b2]``."""
    oc, nc = a2 - a1, b2 - b1
    return f"@@ -{a1 + 1 if oc else a1},{oc} +{b1 + 1 if nc else b1},{nc} @@"


def _finish(rows: list[Row], cr: list[bool], hunks: list[DocHunk], complete: bool) -> DiffDocument:
    """Split pairing + ``eol_changed`` (``cr``: the row's line ended with ``\\r\\n``)."""
    split: list[tuple[int, int]] = []
    i, n = 0, len(rows)
    while i < n:
        r = rows[i]
        if not _is_change(r):
            split.append((i, i))
            i += 1
            continue
        removed: list[int] = []
        added: list[int] = []
        j = i
        while j < n and _is_change(rows[j]) and rows[j].hunk == r.hunk:
            (removed if rows[j].kind == "-" else added).append(j)
            j += 1
        for k in range(max(len(removed), len(added))):
            a = removed[k] if k < len(removed) else -1
            b = added[k] if k < len(added) else -1
            if a >= 0 and b >= 0 and cr[a] != cr[b] and rows[a].text == rows[b].text:
                rows[a] = replace(rows[a], eol_changed=True)
                rows[b] = replace(rows[b], eol_changed=True)
            split.append((a, b))
        i = j
    return DiffDocument(tuple(rows), tuple(hunks), tuple(split), complete)


def _before(start: int, count: int) -> int:
    """Lines before a hunk side (git: a count-0 side's start is the line before)."""
    return start - 1 if count else start


def from_hunks(
    old_text: str | None,
    new_text: str | None,
    fd: FileDiff,
    *,
    max_lines: int = MAX_LINES,
    encoding: str = "utf-8",
    expand: Mapping[int, tuple[int, int]] | None = None,
    open_end: bool = False,
) -> DiffDocument:
    """``fd``'s hunks over the whole file, or hunks only (see the module docstring).

    ``encoding`` decodes the hunk lines (bytes); it must be the encoding the host used for
    the texts, or the lines will not match and the document falls back to hunks only.
    ``expand`` / ``open_end``: see *Expanding gaps*; only a hunks-only document uses them
    (``new_text`` is then the file at the head commit, ``old_text`` None).
    """
    if fd.binary:
        return DiffDocument((), (), (), True)
    if old_text is None and (fd.old_path is None or fd.status == "added"):
        old_text = ""
    if new_text is None and (fd.new_path is None or fd.status == "deleted"):
        new_text = ""
    old = _split(old_text) if old_text is not None else None
    new = _split(new_text) if new_text is not None else None
    if (
        old is not None
        and new is not None
        and len(old[0]) <= max_lines
        and len(new[0]) <= max_lines
    ):
        doc = _whole(old[0], old[1], new[0], new[1], fd, encoding)
        if doc is not None:
            return doc
    return _hunks_only(
        fd,
        len(old[0]) if old is not None else None,
        len(new[0]) if new is not None else None,
        encoding,
        new if expand is not None else None,
        expand or {},
        open_end,
    )


def head_matches(new_text: str, fd: FileDiff, encoding: str = "utf-8") -> bool:
    """``new_text`` has every line the hunks of ``fd`` show on the new side, where they say."""
    new = _split(new_text)[0]
    for h in fd.hunks:
        n = _before(h.new_start, h.new_count)
        for ln in h.lines:
            if ln.kind == "-":
                continue
            text = _line_text(ln, encoding)
            if n >= len(new) or new[n].removeprefix("\ufeff") != text.removeprefix("\ufeff"):
                return False
            n += 1
    return True


def count_lines(text: str) -> int:
    """Lines of ``text`` as the document splits them."""
    return len(_split(text)[0])


def lines_after(fd: FileDiff, total: int) -> int:
    """Lines of a ``total``-line new side after the last hunk of ``fd``."""
    if not fd.hunks:
        return total
    h = fd.hunks[-1]
    return max(total - (_before(h.new_start, h.new_count) + h.new_count), 0)


def expand_step(
    state: tuple[int, int], how: str, remaining: int, *, above: bool, below: bool
) -> tuple[int, int]:
    """The ``expand`` entry of a gap after a click: ``how`` is ``"down"`` (:data:`EXPAND_STEP`
    lines from the hunk above), ``"up"`` (from the hunk below) or ``"all"``; ``remaining``
    is the gap's current size. A gap of at most one step is loaded whole. A direction the
    gap has no hunk for loads from the side it has (the start / the end of the file)."""
    a, b = state
    if how == "down" and not above:
        how = "up"
    elif how == "up" and not below:
        how = "down"
    take = remaining if how == "all" or remaining <= EXPAND_STEP else EXPAND_STEP
    if how == "up" or (how == "all" and not above):
        return a, b + take
    return a + take, b


def _line_text(ln: DiffLine, encoding: str) -> str:
    """A hunk line's text: decoded (invalid bytes replaced), without the ``\r`` of CRLF."""
    if encoding.lower().replace("_", "-") in ("utf-8", "utf8"):
        return ln.text
    try:
        return ln.content.decode(encoding, "replace").removesuffix("\r")
    except LookupError:
        return ln.text


def _whole(
    a: list[str], ae: list[str], b: list[str], be: list[str], fd: FileDiff, encoding: str
) -> DiffDocument | None:
    """The whole-file layout; None when the hunks do not match the texts."""
    rows: list[Row] = []
    cr: list[bool] = []
    hunks: list[DocHunk] = []
    o = n = 0  # 0-based next old / new line
    la, lb = len(a), len(b)

    def context_to(o_end: int) -> bool:
        nonlocal o, n
        if o_end < o or n + (o_end - o) > lb:
            return False
        while o < o_end:
            if a[o] != b[n] or (ae[o] == "") != (be[n] == ""):
                return False
            rows.append(Row(" ", o + 1, n + 1, b[n], no_eol=be[n] == ""))
            cr.append(be[n] == "\r\n")
            o += 1
            n += 1
        return True

    for k, h in enumerate(fd.hunks):
        bo = _before(h.old_start, h.old_count)
        if bo - o != _before(h.new_start, h.new_count) - n or not context_to(bo):
            return None
        if not h.lines:
            continue
        dk = len(hunks)
        first = len(rows)
        for idx, ln in enumerate(h.lines):
            text = _line_text(ln, encoding)
            old_no = new_no = None
            if ln.kind != "+":
                if o >= la or a[o] != text or ln.no_newline != (ae[o] == ""):
                    return None
                o += 1
                old_no = o
            if ln.kind != "-":
                if n >= lb or b[n] != text or ln.no_newline != (be[n] == ""):
                    return None
                n += 1
                new_no = n
            rows.append(Row(ln.kind, old_no, new_no, text, dk, idx, ln.no_newline))
            cr.append(ln.content.endswith(b"\r"))
        hunks.append(DocHunk(first, len(rows) - 1, h.header, k))
    if la - o != lb - n or not context_to(la):
        return None
    return _finish(rows, cr, hunks, True)


def _may_continue(fd: FileDiff) -> bool:
    """The last hunk ends in a full default context, so the file probably goes on."""
    if fd.status == "deleted" or not fd.hunks:
        return False
    tail = 0
    for ln in reversed(fd.hunks[-1].lines):
        if ln.kind != " ":
            break
        tail += 1
    return tail >= DEFAULT_CONTEXT


def _hunks_only(
    fd: FileDiff,
    old_total: int | None,
    new_total: int | None,
    encoding: str,
    new_src: tuple[list[str], list[str]] | None = None,
    expand: Mapping[int, tuple[int, int]] | None = None,
    open_end: bool = False,
) -> DiffDocument:
    """The hunks' rows with gap rows between / around them (``new_src``: the new side's
    lines + terminators, to lay the lines of an expanded gap out as context)."""
    rows: list[Row] = []
    cr: list[bool] = []
    hunks: list[DocHunk] = []
    o = n = 0  # lines covered so far on each side
    last = len(fd.hunks)  # the gap key of the end of the file

    def context(o0: int, n0: int, count: int) -> None:
        assert new_src is not None
        lines, eols = new_src
        for i in range(count):
            rows.append(Row(" ", o0 + i + 1, n0 + i + 1, lines[n0 + i], no_eol=eols[n0 + i] == ""))
            cr.append(eols[n0 + i] == "\r\n")

    def gap_row(key: int, go: int, gn: int) -> None:
        rows.append(
            Row(
                "gap",
                None,
                None,
                "",
                gap=go,
                gap_new=gn,
                gap_key=key,
                gap_above=key > 0,
                gap_below=key < last,
            )
        )
        cr.append(False)

    def gap(key: int, go: int, gn: int) -> None:
        go, gn = max(go, 0), max(gn, 0)
        if not (go or gn):
            return
        if new_src is None or go != gn or n + gn > len(new_src[0]):
            gap_row(key, go, gn)
            return
        a, b = (expand or {}).get(key, (0, 0))
        a = min(max(a, 0), gn) if key > 0 else 0
        b = min(max(b, 0), gn - a) if key < last else 0
        context(o, n, a)
        if gn - a - b > 0:
            gap_row(key, gn - a - b, gn - a - b)
        context(o + gn - b, n + gn - b, b)

    for k, h in enumerate(fd.hunks):
        bo, bn = _before(h.old_start, h.old_count), _before(h.new_start, h.new_count)
        gap(k, bo - o, bn - n)
        o, n = bo + h.old_count, bn + h.new_count
        if not h.lines:
            continue
        dk = len(hunks)
        first = len(rows)
        for idx, ln in enumerate(h.lines):
            text = _line_text(ln, encoding)
            rows.append(Row(ln.kind, ln.old_lineno, ln.new_lineno, text, dk, idx, ln.no_newline))
            cr.append(ln.content.endswith(b"\r"))
        hunks.append(DocHunk(first, len(rows) - 1, h.header, k))
    # after the last hunk both sides have the same number of (unchanged) lines left
    rest_old = old_total - o if old_total is not None else None
    rest_new = new_total - n if new_total is not None else None
    if rest_old is None:
        rest_old = rest_new
    if rest_new is None:
        rest_new = rest_old
    if rest_old is not None and rest_new is not None:
        gap(last, rest_old, rest_new)
        complete = not any(r.kind == "gap" for r in rows)
    else:  # both texts missing: what follows the last hunk is unknown
        complete = False
        if open_end and _may_continue(fd):
            gap_row(last, -1, -1)
    return _finish(rows, cr, hunks, complete)


def ignore_whitespace_key(line: str) -> str:
    """The comparison key of a line when whitespace is ignored (``from_texts(...,
    ignore_whitespace=True)``): the line with every whitespace run removed."""
    return _WS.sub("", line)


def from_texts(
    old_text: str | None,
    new_text: str | None,
    *,
    ignore_whitespace: bool = False,
    context: int | None = None,
) -> DiffDocument:
    """A computed document (see the module docstring); hunks are not stageable."""
    a, ae = _split(old_text or "")
    b, be = _split(new_text or "")
    if ignore_whitespace:
        ka = [ignore_whitespace_key(x) for x in a]
        kb = [ignore_whitespace_key(x) for x in b]
    else:  # git compares the "\r" of CRLF and the missing final newline too
        ka = [x + _EOL_KEY[e] for x, e in zip(a, ae, strict=True)]
        kb = [x + _EOL_KEY[e] for x, e in zip(b, be, strict=True)]
    blocks = diff_blocks(ka, kb)
    ctx = DEFAULT_CONTEXT if context is None else max(context, 0)
    groups: list[list[tuple[int, int, int, int]]] = []
    for blk in blocks:
        if groups and blk[0] - groups[-1][-1][1] <= 2 * ctx:
            groups[-1].append(blk)
        else:
            groups.append([blk])

    rows: list[Row] = []
    cr: list[bool] = []
    hunks: list[DocHunk] = []
    o = n = 0

    def same(o_end: int, hunk: int | None) -> None:
        nonlocal o, n
        while o < o_end:
            rows.append(Row(" ", o + 1, n + 1, b[n], hunk, None, be[n] == ""))
            cr.append(be[n] == "\r\n")
            o += 1
            n += 1

    for g in groups:
        ha1 = max(g[0][0] - ctx, 0)
        ha2 = min(g[-1][1] + ctx, len(a))
        hb1 = g[0][2] - (g[0][0] - ha1)
        hb2 = g[-1][3] + (ha2 - g[-1][1])
        if context is None:
            same(ha1, None)
        elif ha1 > o:
            rows.append(Row("gap", None, None, "", gap=ha1 - o, gap_new=hb1 - n))
            cr.append(False)
            o, n = ha1, hb1
        dk = len(hunks)
        first = len(rows)
        for i1, i2, j1, j2 in g:
            same(i1, dk)
            for i in range(i1, i2):
                rows.append(Row("-", i + 1, None, a[i], dk, None, ae[i] == ""))
                cr.append(ae[i] == "\r\n")
            for j in range(j1, j2):
                rows.append(Row("+", None, j + 1, b[j], dk, None, be[j] == ""))
                cr.append(be[j] == "\r\n")
            o, n = i2, j2
        same(ha2, dk)
        hunks.append(DocHunk(first, len(rows) - 1, _hunk_header(ha1, ha2, hb1, hb2), None))
    if context is None:
        same(len(a), None)
    elif o < len(a):
        rows.append(Row("gap", None, None, "", gap=len(a) - o, gap_new=len(b) - n))
        cr.append(False)
    complete = not any(r.kind == "gap" for r in rows)
    return _finish(rows, cr, hunks, complete)
