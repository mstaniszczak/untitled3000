"""Unified diffs as git prints them: parse into files / hunks / lines, build partial patches.

Parsing (:func:`parse_diff`)
----------------------------
Input is the raw ``bytes`` of ``git diff --no-color --no-ext-diff --no-textconv
--src-prefix=a/ --dst-prefix=b/`` (see ``services/git/repo.py``). Line contents stay bytes
(``\\r`` of CRLF files included, any encoding), so a patch rebuilt from the parsed diff is
byte-identical to what git produced and applies cleanly. Paths are decoded from UTF-8
(``surrogateescape``, so non-UTF-8 names round-trip on POSIX); C-quoted names
(``"a/tab\\there"``) are unquoted. Hunk lines are read by the counts in the ``@@`` header,
not by their first character, so removed lines that look like headers (``--- x``) are safe.
An empty line inside a hunk is a blank context line (``diff.suppressBlankEmpty``).

Line numbers follow git: **1-based**; a count-0 side's ``start`` is the line *before* the
empty range (``-0,0`` at the start of a file).

Patches for staging (:func:`build_patch`, :func:`hunk_patch`, :func:`lines_patch`)
-------------------------------------------------------------------------------------
The patches are always meant to be applied **forward** (``git apply`` without ``-R``) to the
"old" side of the operation:

* staging (diff index → worktree, ``reverse=False``): applied with ``--cached`` to the index;
* unstaging (diff HEAD → index, ``reverse=True``): applied with ``--cached`` to the index;
* discarding (diff index → worktree, ``reverse=True``): applied to the worktree.

With ``reverse=True`` the hunk is inverted first (``+`` ↔ ``-``, sides swapped). Then, for a
selection of line indices: selected ``+``/``-`` lines stay changes, an **unselected ``-``
becomes context** (the line exists in the target and stays) and an **unselected ``+`` is
dropped**. Hunk headers are recomputed exactly (no ``--recount`` needed); later hunks are
shifted by the size change of earlier ones. ``\\ No newline at end of file`` markers are
kept consistent: a no-EOL line that is no longer the last line of its side gets its line
break back (a context line is split into ``-``/``+``).

File headers: ``new file mode`` when the target lacks the file, ``deleted file mode`` when
the result removes every line of a file that is deleted on the source side; otherwise a plain
modification of one path (rename / copy / mode-change information is *not* carried by hunk
patches — stage or unstage the whole file for those).
"""

from __future__ import annotations

import re
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Literal

type LineKind = Literal[" ", "+", "-"]
type FileStatus = Literal["modified", "added", "deleted", "renamed", "copied"]

_HUNK_RE = re.compile(rb"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@ ?(.*)$")
NO_NEWLINE = b"\\ No newline at end of file"


@dataclass(frozen=True, slots=True)
class DiffLine:
    kind: LineKind
    content: bytes  # without the "\n"; a "\r" (CRLF file) stays
    old_lineno: int | None  # 1-based, None for "+"
    new_lineno: int | None  # 1-based, None for "-"
    no_newline: bool = False  # followed by "\ No newline at end of file"

    @property
    def text(self) -> str:
        """Content decoded as UTF-8 (invalid bytes replaced), without a trailing ``\\r``."""
        return self.content.decode("utf-8", "replace").removesuffix("\r")


@dataclass(frozen=True, slots=True)
class Hunk:
    old_start: int
    old_count: int
    new_start: int
    new_count: int
    section: str  # text after the closing "@@" (function context), may be ""
    lines: tuple[DiffLine, ...]

    @property
    def header(self) -> str:
        return _hunk_header(self.old_start, self.old_count, self.new_start, self.new_count) + (
            f" {self.section}" if self.section else ""
        )

    def change_indices(self) -> list[int]:
        """Indices of the ``+``/``-`` lines."""
        return [i for i, ln in enumerate(self.lines) if ln.kind != " "]

    def first_change_line(self) -> int:
        """The 1-based new-side line of the first ``+``/``-`` line (for a removal: the line
        that follows it) — where an editor shows the hunk; at least 1."""
        line = self.new_start if self.new_count else self.new_start + 1
        for ln in self.lines:
            if ln.kind != " ":
                return max(1, ln.new_lineno if ln.new_lineno is not None else line)
            if ln.new_lineno is not None:
                line = ln.new_lineno + 1
        return max(1, line)

    def change_groups(self) -> list[list[int]]:
        """Indices of each contiguous run of ``+``/``-`` lines (split points for a hunk)."""
        groups: list[list[int]] = []
        current: list[int] = []
        for i, ln in enumerate(self.lines):
            if ln.kind == " ":
                if current:
                    groups.append(current)
                    current = []
            else:
                current.append(i)
        if current:
            groups.append(current)
        return groups


@dataclass(frozen=True, slots=True)
class FileDiff:
    old_path: str | None  # None = /dev/null (file added)
    new_path: str | None  # None = /dev/null (file deleted)
    status: FileStatus
    old_mode: str | None = None  # e.g. "100644"; None when unknown / absent
    new_mode: str | None = None
    binary: bool = False
    similarity: int | None = None  # renames / copies, percent
    hunks: tuple[Hunk, ...] = ()
    header: bytes = field(default=b"", repr=False)  # raw lines before the first hunk

    @property
    def path(self) -> str:
        """The path the change is shown under (new path, old one for deletions)."""
        p = self.new_path if self.new_path is not None else self.old_path
        assert p is not None
        return p

    @property
    def mode_changed(self) -> bool:
        return (
            self.old_mode is not None
            and self.new_mode is not None
            and self.old_mode != self.new_mode
        )


# --------------------------------------------------------------------------------- quoting

_UNESCAPE = {
    ord("a"): 7,
    ord("b"): 8,
    ord("t"): 9,
    ord("n"): 10,
    ord("v"): 11,
    ord("f"): 12,
    ord("r"): 13,
    ord('"'): 34,
    ord("\\"): 92,
}
_ESCAPE = {v: k for k, v in _UNESCAPE.items()}


def unquote_c(s: bytes) -> bytes:
    """Undo git's C-style quoting (``"a\\tb\\303\\274"`` → raw bytes); unquoted input as is."""
    if len(s) < 2 or not (s.startswith(b'"') and s.endswith(b'"')):
        return s
    out = bytearray()
    body = s[1:-1]
    i = 0
    while i < len(body):
        c = body[i]
        if c != 0x5C or i + 1 >= len(body):
            out.append(c)
            i += 1
            continue
        nxt = body[i + 1]
        if 0x30 <= nxt <= 0x37:
            out.append(int(body[i + 1 : i + 4], 8) & 0xFF)
            i += 4
            continue
        out.append(_UNESCAPE.get(nxt, nxt))
        i += 2
    return bytes(out)


def quote_c(s: bytes) -> bytes:
    """Quote a header path the way ``git apply`` accepts it (only when necessary)."""
    if not any(c < 0x21 or c in (0x22, 0x5C, 0x7F) or c >= 0x80 for c in s):
        return s
    out = bytearray(b'"')
    for c in s:
        if c in _ESCAPE:
            out += b"\\" + bytes([_ESCAPE[c]])
        elif c < 0x20 or c == 0x7F:
            out += b"\\%03o" % c
        else:
            out.append(c)  # spaces and UTF-8 bytes stay raw inside the quotes
    out += b'"'
    return bytes(out)


def decode_path(raw: bytes) -> str:
    return raw.decode("utf-8", "surrogateescape")


def encode_path(path: str) -> bytes:
    return path.encode("utf-8", "surrogateescape")


# --------------------------------------------------------------------------------- parsing


def _strip_prefix(name: bytes, prefix: bytes) -> bytes:
    return name[len(prefix) :] if name.startswith(prefix) else name


def _header_name(rest: bytes, prefix: bytes) -> str | None:
    """Path from a ``---``/``+++`` line remainder; None for ``/dev/null``."""
    if rest.endswith(b"\t"):
        rest = rest[:-1]  # git appends a TAB when the name contains a space
    if rest.startswith(b'"'):
        name = unquote_c(rest)
    else:
        tab = rest.find(b"\t")  # traditional "name<TAB>timestamp"
        name = rest[:tab] if tab >= 0 else rest
    if name == b"/dev/null":
        return None
    return decode_path(_strip_prefix(name, prefix))


def _split_quoted(rest: bytes) -> tuple[bytes, bytes] | None:
    """``"a/x" "b/y"`` or mixed quoting → the two raw names."""
    names: list[bytes] = []
    i = 0
    while i < len(rest) and len(names) < 2:
        if rest[i : i + 1] == b" ":
            i += 1
            continue
        if rest[i : i + 1] == b'"':
            j = i + 1
            while j < len(rest):
                if rest[j] == 0x5C:
                    j += 2
                    continue
                if rest[j] == 0x22:
                    break
                j += 1
            names.append(unquote_c(rest[i : j + 1]))
            i = j + 1
        else:
            if names:  # the second, unquoted name runs to the end
                names.append(rest[i:])
                break
            j = rest.find(b" ", i)
            if j < 0:
                return None
            names.append(rest[i:j])
            i = j + 1
    return (names[0], names[1]) if len(names) == 2 else None


def _git_header_names(rest: bytes) -> tuple[str | None, str | None]:
    """Best effort for ``diff --git a/X b/Y`` (only needed without ---/+++ lines)."""
    if rest.startswith(b'"') or rest.endswith(b'"'):
        pair = _split_quoted(rest)
        if pair is not None:
            return decode_path(_strip_prefix(pair[0], b"a/")), decode_path(
                _strip_prefix(pair[1], b"b/")
            )
    # unquoted: "a/NAME b/NAME" with the same name is the common case (spaces allowed)
    if rest.startswith(b"a/") and (len(rest) - 5) % 2 == 0:
        n = (len(rest) - 5) // 2
        first, sep, second = rest[2 : 2 + n], rest[2 + n : 5 + n], rest[5 + n :]
        if sep == b" b/" and first == second:
            name = decode_path(first)
            return name, name
    k = rest.find(b" b/")
    if k > 0:
        return decode_path(_strip_prefix(rest[:k], b"a/")), decode_path(rest[k + 3 :])
    return None, None


class _FileBuilder:
    def __init__(self, rest: bytes) -> None:
        self.git_old, self.git_new = _git_header_names(rest)
        self.old_path: str | None = self.git_old
        self.new_path: str | None = self.git_new
        self.saw_minus = self.saw_plus = False
        self.status: FileStatus = "modified"
        self.old_mode: str | None = None
        self.new_mode: str | None = None
        self.binary = False
        self.similarity: int | None = None
        self.hunks: list[Hunk] = []
        self.header: list[bytes] = []

    def build(self) -> FileDiff:
        status = self.status
        old_path, new_path = self.old_path, self.new_path
        if status == "added":
            old_path = None
        elif status == "deleted":
            new_path = None
        elif self.saw_minus and old_path is None:
            status = "added"
        elif self.saw_plus and new_path is None:
            status = "deleted"
        if old_path is None and new_path is None:
            old_path = new_path = self.git_old or self.git_new or ""
        return FileDiff(
            old_path=old_path,
            new_path=new_path,
            status=status,
            old_mode=self.old_mode,
            new_mode=self.new_mode,
            binary=self.binary,
            similarity=self.similarity,
            hunks=tuple(self.hunks),
            header=b"\n".join(self.header) + b"\n" if self.header else b"",
        )

    def header_line(self, line: bytes) -> None:
        self.header.append(line)
        if line.startswith(b"--- "):
            self.saw_minus = True
            self.old_path = _header_name(line[4:], b"a/")
        elif line.startswith(b"+++ "):
            self.saw_plus = True
            self.new_path = _header_name(line[4:], b"b/")
        elif line.startswith(b"new file mode "):
            self.status = "added"
            self.new_mode = line[14:].decode("ascii", "replace")
        elif line.startswith(b"deleted file mode "):
            self.status = "deleted"
            self.old_mode = line[18:].decode("ascii", "replace")
        elif line.startswith(b"old mode "):
            self.old_mode = line[9:].decode("ascii", "replace")
        elif line.startswith(b"new mode "):
            self.new_mode = line[9:].decode("ascii", "replace")
        elif line.startswith(b"index "):
            parts = line[6:].split(b" ")
            if len(parts) > 1:
                mode = parts[1].decode("ascii", "replace")
                if self.old_mode is None and self.status != "added":
                    self.old_mode = mode
                if self.new_mode is None and self.status != "deleted":
                    self.new_mode = mode
        elif line.startswith((b"similarity index ", b"dissimilarity index ")):
            pct = line.rsplit(b" ", 1)[-1].rstrip(b"%")
            if pct.isdigit():
                self.similarity = int(pct)
        elif line.startswith(b"rename from "):
            self.status = "renamed"
            self.old_path = decode_path(unquote_c(line[12:]))
        elif line.startswith(b"rename to "):
            self.status = "renamed"
            self.new_path = decode_path(unquote_c(line[10:]))
        elif line.startswith(b"copy from "):
            self.status = "copied"
            self.old_path = decode_path(unquote_c(line[10:]))
        elif line.startswith(b"copy to "):
            self.status = "copied"
            self.new_path = decode_path(unquote_c(line[8:]))
        elif line.startswith(b"Binary files ") or line == b"GIT binary patch":
            self.binary = True


def parse_diff(data: bytes) -> list[FileDiff]:
    """Parse the output of ``git diff`` (several files) into :class:`FileDiff` objects."""
    lines = data.split(b"\n")
    if lines and lines[-1] == b"":
        lines.pop()
    files: list[FileDiff] = []
    cur: _FileBuilder | None = None
    i, n = 0, len(lines)
    while i < n:
        line = lines[i]
        if line.startswith(b"diff --git "):
            if cur is not None:
                files.append(cur.build())
            cur = _FileBuilder(line[11:])
            cur.header.append(line)
            i += 1
            continue
        if line.startswith((b"diff --cc ", b"diff --combined ")):
            # a combined diff (unmerged path) has no two-sided form: skip its section
            # instead of reading it as more header lines of the previous file
            if cur is not None:
                files.append(cur.build())
            cur = None
            i += 1
            continue
        if cur is None:
            i += 1  # garbage before the first file (e.g. a warning)
            continue
        m = _HUNK_RE.match(line) if line.startswith(b"@@ ") else None
        if m is None:
            cur.header_line(line)
            i += 1
            continue
        hunk, i = _parse_hunk(lines, i, m)
        cur.hunks.append(hunk)
    if cur is not None:
        files.append(cur.build())
    return files


def _parse_hunk(lines: list[bytes], i: int, m: re.Match[bytes]) -> tuple[Hunk, int]:
    old_start = int(m.group(1))
    old_count = int(m.group(2)) if m.group(2) is not None else 1
    new_start = int(m.group(3))
    new_count = int(m.group(4)) if m.group(4) is not None else 1
    section = m.group(5).decode("utf-8", "replace")
    out: list[DiffLine] = []
    old_left, new_left = old_count, new_count
    old_no, new_no = old_start, new_start
    i += 1
    n = len(lines)
    while i < n and (old_left > 0 or new_left > 0):
        line = lines[i]
        tag = line[:1]
        if tag == b"\\":
            _mark_no_newline(out)
            i += 1
            continue
        if tag == b" " or line == b"":
            if old_left <= 0 or new_left <= 0:
                break
            out.append(DiffLine(" ", line[1:], old_no, new_no))
            old_no += 1
            new_no += 1
            old_left -= 1
            new_left -= 1
        elif tag == b"-":
            if old_left <= 0:
                break
            out.append(DiffLine("-", line[1:], old_no, None))
            old_no += 1
            old_left -= 1
        elif tag == b"+":
            if new_left <= 0:
                break
            out.append(DiffLine("+", line[1:], None, new_no))
            new_no += 1
            new_left -= 1
        else:
            break  # truncated / malformed hunk
        i += 1
    if i < n and lines[i].startswith(b"\\"):
        _mark_no_newline(out)
        i += 1
    return Hunk(old_start, old_count, new_start, new_count, section, tuple(out)), i


def _mark_no_newline(out: list[DiffLine]) -> None:
    if out:
        last = out[-1]
        out[-1] = DiffLine(last.kind, last.content, last.old_lineno, last.new_lineno, True)


# --------------------------------------------------------------------------------- patches


def _hunk_header(old_start: int, old_count: int, new_start: int, new_count: int) -> str:
    return f"@@ -{old_start},{old_count} +{new_start},{new_count} @@"


type _Op = tuple[LineKind, bytes, bool]  # kind, content, no_newline


def _select_ops(hunk: Hunk, selected: Collection[int] | None, reverse: bool) -> list[_Op]:
    ops: list[_Op] = []
    for idx, ln in enumerate(hunk.lines):
        kind: LineKind = ln.kind
        if reverse and kind != " ":
            kind = "+" if kind == "-" else "-"
        take = selected is None or idx in selected
        if kind == " ":
            ops.append((" ", ln.content, ln.no_newline))
        elif kind == "-":
            ops.append(("-" if take else " ", ln.content, ln.no_newline))
        elif take:
            ops.append(("+", ln.content, ln.no_newline))
    return _fix_no_newline(ops)


def _fix_no_newline(ops: list[_Op]) -> list[_Op]:
    """A no-EOL line that is not the last line of the new side gets its line break back."""
    last_new = max((k for k, op in enumerate(ops) if op[0] != "-"), default=-1)
    out: list[_Op] = []
    for k, (kind, content, noeol) in enumerate(ops):
        if noeol and kind != "-" and k != last_new:
            if kind == "+":
                out.append(("+", content, False))
            else:  # context: the old side keeps the unterminated line, the new side ends it
                out.append(("-", content, True))
                out.append(("+", content, False))
            continue
        out.append((kind, content, noeol))
    return out


def build_patch(
    fd: FileDiff,
    selection: Mapping[int, Collection[int] | None] | None = None,
    *,
    reverse: bool = False,
) -> bytes | None:
    """Patch for the chosen hunks / lines of ``fd`` (see the module docstring).

    ``selection`` maps hunk index → selected line indices within that hunk (``None`` = the
    whole hunk); ``None`` selects every hunk. Returns None when nothing would change.
    Raises ValueError for binary diffs / unknown hunk indices.
    """
    if fd.binary:
        raise ValueError(f"{fd.path}: binary files have no hunks")
    if selection is None:
        selection = dict.fromkeys(range(len(fd.hunks)))
    for k in selection:
        if not 0 <= k < len(fd.hunks):
            raise ValueError(f"{fd.path}: no hunk #{k}")
    body: list[bytes] = []
    offset = 0
    total_new = 0
    for k in sorted(selection):
        hunk = fd.hunks[k]
        ops = _select_ops(hunk, selection[k], reverse)
        if not any(op[0] != " " for op in ops):
            continue
        old_count = sum(1 for op in ops if op[0] != "+")
        new_count = sum(1 for op in ops if op[0] != "-")
        old_start = hunk.new_start if reverse else hunk.old_start
        before = old_start - 1 if old_count > 0 else old_start  # lines before the hunk
        new_before = before + offset
        new_start = new_before + 1 if new_count > 0 else new_before
        offset += new_count - old_count
        total_new += new_count
        body.append(_hunk_header(old_start, old_count, new_start, new_count).encode() + b"\n")
        for kind, content, noeol in ops:
            body.append(kind.encode() + content + b"\n")
            if noeol:
                body.append(NO_NEWLINE + b"\n")
    if not body:
        return None
    # "old" side = the target the patch is applied to
    src_old_path, src_new_path = (
        (fd.new_path, fd.old_path) if reverse else (fd.old_path, fd.new_path)
    )
    src_old_mode, src_new_mode = (
        (fd.new_mode, fd.old_mode) if reverse else (fd.old_mode, fd.new_mode)
    )
    old_exists = src_old_path is not None
    new_exists = src_new_path is not None or total_new > 0
    path = encode_path(src_old_path if src_old_path is not None else fd.path)
    head = [b"diff --git " + quote_c(b"a/" + path) + b" " + quote_c(b"b/" + path)]
    if not old_exists:
        head.append(b"new file mode " + (src_new_mode or src_old_mode or "100644").encode())
        head.append(b"--- /dev/null")
    else:
        if not new_exists:
            head.append(b"deleted file mode " + (src_old_mode or src_new_mode or "100644").encode())
        head.append(b"--- " + quote_c(b"a/" + path))
    head.append(b"+++ " + (quote_c(b"b/" + path) if new_exists else b"/dev/null"))
    return b"\n".join(head) + b"\n" + b"".join(body)


def hunk_patch(fd: FileDiff, hunk: int, *, reverse: bool = False) -> bytes | None:
    """Patch for one whole hunk (index into ``fd.hunks``)."""
    return build_patch(fd, {hunk: None}, reverse=reverse)


def lines_patch(
    fd: FileDiff, hunk: int, lines: Iterable[int], *, reverse: bool = False
) -> bytes | None:
    """Patch for the selected ``+``/``-`` lines (indices into ``fd.hunks[hunk].lines``)."""
    return build_patch(fd, {hunk: frozenset(lines)}, reverse=reverse)


# ------------------------------------------------------------------------ apply in Python

_LINE_RE = re.compile(rb"[^\n]*\n|[^\n]+")


class PatchMismatch(ValueError):
    """The text a patch is applied to does not contain the lines the patch expects."""


def apply_to_bytes(data: bytes, fd: FileDiff) -> bytes:
    """Apply the hunks of ``fd`` (a forward patch, see the module docstring) to ``data``.

    Unlike ``git apply`` this does no line-ending conversion: every line the patch keeps
    or does not touch stays byte-for-byte. Old-side lines are compared ignoring a
    trailing ``\r`` (the patch is in the index's LF form, the file may be CRLF) and
    inserted lines take the ending of their neighbour (CRLF when it is CRLF). A hunk is
    looked for at its recorded position first, then at the nearest place where its old
    side matches exactly; no match raises :class:`PatchMismatch` (nothing is changed
    then — the result is only returned). Does not create or delete files.
    """
    lines = _LINE_RE.findall(data)

    def bare(line: bytes) -> bytes:
        return line.removesuffix(b"\n").removesuffix(b"\r")

    def fits(pos: int, old: list[DiffLine]) -> bool:
        if pos < 0 or pos + len(old) > len(lines):
            return False
        for k, want in enumerate(old):
            have = lines[pos + k]
            if bare(have) != want.content.removesuffix(b"\r"):
                return False
            if have.endswith(b"\n") == want.no_newline:
                return False
        return True

    out: list[bytes] = []
    done = 0  # lines[:done] are in ``out``
    shift = 0
    for hunk in fd.hunks:
        old = [ln for ln in hunk.lines if ln.kind != "+"]
        guess = (hunk.old_start - 1 if hunk.old_count else hunk.old_start) + shift
        pos = None
        for dist in range(len(lines) + 1):
            for cand in (guess - dist, guess + dist):
                if cand >= done and fits(cand, old):
                    pos = cand
                    break
            if pos is not None:
                break
        if pos is None:
            raise PatchMismatch(f"{fd.path}: the lines changed since the diff was made")
        shift = pos - (hunk.old_start - 1 if hunk.old_count else hunk.old_start)
        out.extend(lines[done:pos])
        p = pos
        for ln in hunk.lines:
            if ln.kind == " ":
                out.append(lines[p])
                p += 1
            elif ln.kind == "-":
                p += 1
            else:
                ref = out[-1] if out else (lines[p] if p < len(lines) else b"")
                if ln.no_newline:
                    out.append(ln.content)
                else:
                    crlf = ref.endswith(b"\r\n") and not ln.content.endswith(b"\r")
                    out.append(ln.content + (b"\r\n" if crlf else b"\n"))
        done = p
    out.extend(lines[done:])
    return b"".join(out)
