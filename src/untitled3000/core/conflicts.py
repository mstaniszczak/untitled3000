"""Merge conflict markers: find them in a text and resolve one block.

A conflict block as git writes it (``merge.conflictStyle`` merge / diff3 / zdiff3)::

    <<<<<<< ours-label
    ours lines
    ||||||| base-label        (diff3 / zdiff3 only)
    base lines
    =======
    theirs lines
    >>>>>>> theirs-label

:func:`find_conflicts` returns the blocks with 0-based line numbers (lines split like
Scintilla: ``\\r\\n``, ``\\r``, ``\\n``); :func:`resolve` replaces one block with the chosen
side and keeps every other byte (line endings included) untouched. Markers are recognised at
the start of a line, exactly ``marker_size`` characters long (git's ``conflict-marker-size``
attribute, default 7) and followed by a space or the end of the line. Unterminated or
malformed blocks are skipped.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from untitled3000.core.lines import content_lines

type Choice = Literal["ours", "theirs", "both", "base"]


@dataclass(frozen=True, slots=True)
class LineRange:
    """Half-open range of 0-based lines ``[start, end)``."""

    start: int
    end: int

    def __len__(self) -> int:
        return self.end - self.start


@dataclass(frozen=True, slots=True)
class Conflict:
    start: int  # line of "<<<<<<<"
    end: int  # line of ">>>>>>>" (inclusive: the block is lines [start, end])
    ours: LineRange
    theirs: LineRange
    separator: int  # line of "======="
    base: LineRange | None = None  # diff3 / zdiff3 only
    base_marker: int | None = None  # line of "|||||||"
    ours_label: str = ""
    theirs_label: str = ""
    base_label: str = ""

    @property
    def lines(self) -> LineRange:
        """All lines of the block, markers included."""
        return LineRange(self.start, self.end + 1)


def _split_keepends(text: str) -> list[str]:
    return content_lines(text, keepends=True)


def _strip_eol(line: str) -> str:
    return line.rstrip("\r\n")


def _marker(line: str, char: str, size: int) -> str | None:
    """The label after a marker line of ``char * size`` (``""`` if none), else None."""
    body = _strip_eol(line)
    if not body.startswith(char * size):
        return None
    rest = body[size:]
    if rest == "":
        return ""
    if rest[0] in " \t":
        return rest[1:]
    return None


def find_conflicts(text: str, *, marker_size: int = 7) -> list[Conflict]:
    """Conflict blocks in ``text``, in order (see the module docstring)."""
    lines = _split_keepends(text)
    out: list[Conflict] = []
    i, n = 0, len(lines)
    while i < n:
        ours_label = _marker(lines[i], "<", marker_size)
        if ours_label is None:
            i += 1
            continue
        start = i
        base_marker: int | None = None
        base_label = ""
        separator: int | None = None
        end: int | None = None
        theirs_label = ""
        j = i + 1
        while j < n:
            line = lines[j]
            if _marker(line, "<", marker_size) is not None:
                break  # a new block starts before this one ended: malformed, restart there
            if separator is None:
                if base_marker is None:
                    label = _marker(line, "|", marker_size)
                    if label is not None:
                        base_marker, base_label = j, label
                        j += 1
                        continue
                if _marker(line, "=", marker_size) == "":
                    separator = j
            else:
                label = _marker(line, ">", marker_size)
                if label is not None:
                    end, theirs_label = j, label
                    break
            j += 1
        if separator is None or end is None:
            i = j if j > i + 1 else i + 1
            continue
        ours_end = base_marker if base_marker is not None else separator
        out.append(
            Conflict(
                start=start,
                end=end,
                ours=LineRange(start + 1, ours_end),
                theirs=LineRange(separator + 1, end),
                separator=separator,
                base=LineRange(base_marker + 1, separator) if base_marker is not None else None,
                base_marker=base_marker,
                ours_label=ours_label,
                theirs_label=theirs_label,
                base_label=base_label,
            )
        )
        i = end + 1
    return out


def resolve(text: str, conflict: Conflict, choice: Choice) -> str:
    """``text`` with ``conflict`` replaced by the chosen side(s).

    ``"both"`` = ours followed by theirs; ``"base"`` needs a diff3-style block (ValueError
    otherwise). If the block is the last thing in the text and the chosen side lacks a final
    line break, none is added.
    """
    lines = _split_keepends(text)
    if conflict.end >= len(lines):
        raise ValueError("conflict is outside the text")
    if choice == "ours":
        keep = lines[conflict.ours.start : conflict.ours.end]
    elif choice == "theirs":
        keep = lines[conflict.theirs.start : conflict.theirs.end]
    elif choice == "both":
        ours = lines[conflict.ours.start : conflict.ours.end]
        theirs = lines[conflict.theirs.start : conflict.theirs.end]
        if ours and not ours[-1].endswith(("\n", "\r")):
            ours = [*ours[:-1], ours[-1] + _eol_of(lines[conflict.start])]
        keep = ours + theirs
    elif choice == "base":
        if conflict.base is None:
            raise ValueError("conflict has no base section (not diff3 style)")
        keep = lines[conflict.base.start : conflict.base.end]
    else:  # pragma: no cover - guarded by the type
        raise ValueError(f"unknown choice: {choice!r}")
    return "".join(lines[: conflict.start] + keep + lines[conflict.end + 1 :])


def _eol_of(line: str) -> str:
    if line.endswith("\r\n"):
        return "\r\n"
    if line.endswith("\r"):
        return "\r"
    return "\n"
