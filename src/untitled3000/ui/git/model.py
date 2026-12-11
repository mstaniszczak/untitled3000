"""Pure helpers of the git UI (no wx): texts, file-tree marks, Changes pane sections, line
mapping between the worktree and the index, change navigation.

Kept free of wx (and of the service's runtime parts) so it is unit-tested without a GUI and
cheap to import; the git models are only used as values.
"""

from __future__ import annotations

import os
import re
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from untitled3000.core.conflicts import Conflict
    from untitled3000.core.gitdiff import FileDiff
    from untitled3000.core.line_changes import LineChange
    from untitled3000.services.git.commandlog import CommandRecord
    from untitled3000.services.git.models import BlameLine, MergeState, Status, StatusEntry

type TreeKind = Literal[
    "conflicted", "modified", "deleted", "renamed", "added", "untracked", "ignored"
]
type SectionId = Literal["conflicts", "staged", "changes", "untracked"]

# A folder takes the colour of its "most important" changed descendant.
_PRIORITY: dict[str, int] = {
    "conflicted": 6,
    "modified": 5,
    "deleted": 4,
    "renamed": 3,
    "added": 2,
    "untracked": 1,
}
SUMMARY_MAX = 72  # characters of a commit subject shown in the blame annotation


# --------------------------------------------------------------------------- relative dates


def relative_time(timestamp: float, now: float | None = None) -> str:
    """``"3 days ago"`` (English, like git's ``--date=relative`` but rounder)."""
    now = time.time() if now is None else now
    s = now - timestamp
    if s < 45:
        return "just now"

    def ago(n: int, unit: str) -> str:
        return f"a{'n' if unit == 'hour' else ''} {unit} ago" if n == 1 else f"{n} {unit}s ago"

    minutes = s / 60
    if minutes < 45:
        return ago(max(1, round(minutes)), "minute")
    hours = minutes / 60
    if hours < 22:
        return ago(max(1, round(hours)), "hour")
    days = hours / 24
    if days < 1.5:
        return "yesterday"
    if days < 26:
        return ago(round(days), "day")
    if days < 320:
        return ago(max(1, round(days / 30.4)), "month")
    return ago(max(1, round(days / 365.25)), "year")


def blame_text(line: BlameLine | None, now: float | None = None) -> str:
    """The inline blame annotation: ``Marcin, 3 days ago · Fix things``."""
    if line is None:
        return ""
    if line.uncommitted:
        return "You · not committed yet"
    c = line.commit
    summary = c.summary.strip()
    if len(summary) > SUMMARY_MAX:
        summary = summary[: SUMMARY_MAX - 1].rstrip() + "…"
    who = c.author or "unknown"
    return f"{who}, {relative_time(c.author_time, now)} · {summary}"


# --------------------------------------------------------------------------- status texts


def entry_kind(e: StatusEntry) -> TreeKind:
    """How a changed path looks in the file tree."""
    if e.kind == "unmerged":
        return "conflicted"
    if e.kind == "untracked":
        return "untracked"
    if e.kind == "ignored":
        return "ignored"
    if e.kind in ("renamed", "copied"):
        return "renamed"
    if "D" in (e.index, e.worktree):
        return "deleted"
    if e.index == "A" or e.intent_to_add:
        return "added"
    return "modified"


def status_letter(e: StatusEntry, section: SectionId) -> str:
    """One letter for the Changes pane (VS Code style): M A D R C T U, ``!`` conflict."""
    if section == "conflicts":
        return "!"
    if section == "untracked":
        return "U"
    letter = e.index if section == "staged" else e.worktree
    return letter if letter not in (".", "?") else "M"


def branch_text(status: Status | None, merge: MergeState | None = None) -> str:
    """Status bar / pane header: ``main ↑1 ↓2``, ``(detached a1b2c3d)``, ``· MERGING``."""
    if status is None:
        return ""
    b = status.branch
    detached = f"(detached {b.oid[:7]})" if b.oid else "(detached)"
    text = b.head if b.head is not None else detached
    if b.ahead:
        text += f" ↑{b.ahead}"
    if b.behind:
        text += f" ↓{b.behind}"
    if merge is not None and merge.operation is not None:
        op = merge.operation.replace("_", "-").upper()
        op = {"MERGE": "MERGING", "REBASE": "REBASING", "AM": "APPLYING"}.get(op, op)
        if merge.step and merge.total:
            op += f" {merge.step}/{merge.total}"
        text += f" · {op}"
    return text


# --------------------------------------------------------------------------- file tree


def path_key(path: str | os.PathLike[str]) -> str:
    """Normalised key for comparing file-system paths (case-insensitive on Windows)."""
    return os.path.normcase(os.path.normpath(os.fspath(path)))


@dataclass
class TreeMarks:
    """Status of files and folders of one or more repositories, by :func:`path_key`."""

    files: dict[str, TreeKind] = field(default_factory=dict)
    dirs: dict[str, TreeKind] = field(default_factory=dict)
    ignored: set[str] = field(default_factory=set)  # ignored files / folders (prefixes)
    roots: set[str] = field(default_factory=set)  # repository roots (stop the ignored walk)

    def update(self, other: TreeMarks) -> None:
        self.files.update(other.files)
        for k, v in other.dirs.items():
            old = self.dirs.get(k)
            if old is None or _PRIORITY[v] > _PRIORITY[old]:
                self.dirs[k] = v
        self.ignored |= other.ignored
        self.roots |= other.roots

    def kind_of(self, path: str | os.PathLike[str], is_dir: bool) -> TreeKind | None:
        key = path_key(path)
        kind = (self.dirs if is_dir else self.files).get(key)
        if kind is not None:
            return kind
        if self.ignored:
            p = key
            while True:
                if p in self.ignored:
                    return "ignored"
                if p in self.roots:
                    break
                parent = os.path.dirname(p)
                if parent == p:
                    break
                p = parent
        return None


def tree_marks(status: Status, root: Path) -> TreeMarks:
    """File / folder marks for a repository's status (folders: most important child)."""
    marks = TreeMarks(roots={path_key(root)})
    root_key = path_key(root)
    for e in status.entries:
        rel = e.path.rstrip("/")
        abs_key = path_key(root.joinpath(*rel.split("/")))
        kind = entry_kind(e)
        if kind == "ignored":
            marks.ignored.add(abs_key)
            continue
        if e.path.endswith("/"):  # an untracked folder (not with --untracked-files=all)
            marks.dirs[abs_key] = kind
        else:
            marks.files[abs_key] = kind
        p = os.path.dirname(abs_key)
        while len(p) >= len(root_key):
            old = marks.dirs.get(p)
            if old is not None and _PRIORITY[old] >= _PRIORITY[kind]:
                break  # every ancestor already has at least this priority
            marks.dirs[p] = kind
            parent = os.path.dirname(p)
            if parent == p:
                break
            p = parent
    return marks


# --------------------------------------------------------------------------- Changes pane


@dataclass(frozen=True)
class Section:
    id: SectionId
    title: str
    entries: tuple[StatusEntry, ...]


SECTION_TITLES: dict[SectionId, str] = {
    "conflicts": "Merge Conflicts",
    "staged": "Staged Changes",
    "changes": "Changes",
    "untracked": "Untracked",
}


def sections(status: Status) -> list[Section]:
    """Merge conflicts / staged / changes / untracked (each sorted by path; may be empty)."""

    def by_path(entries: Iterable[StatusEntry]) -> tuple[StatusEntry, ...]:
        return tuple(sorted(entries, key=lambda e: e.path.casefold()))

    ents = [e for e in status.entries if e.kind != "ignored"]
    return [
        Section("conflicts", SECTION_TITLES["conflicts"], by_path(e for e in ents if e.conflicted)),
        Section("staged", SECTION_TITLES["staged"], by_path(e for e in ents if e.staged)),
        Section(
            "changes",
            SECTION_TITLES["changes"],
            by_path(e for e in ents if e.unstaged and e.kind != "untracked"),
        ),
        Section(
            "untracked",
            SECTION_TITLES["untracked"],
            by_path(e for e in ents if e.kind == "untracked"),
        ),
    ]


def hunk_at(fd: FileDiff, line: int) -> int | None:
    """Index of the hunk of ``fd`` whose new side contains ``line`` (1-based), or None.

    A pure deletion (new count 0) matches the lines on both sides of the removed block."""
    for i, h in enumerate(fd.hunks):
        if h.new_count == 0:
            if h.new_start <= line <= h.new_start + 1:
                return i
        elif h.new_start <= line < h.new_start + h.new_count:
            return i
    return None


def worktree_to_index_line(unstaged: FileDiff | None, line: int) -> int:
    """Map a 1-based worktree line to the index version of the file (through the unstaged
    diff). A line added in the worktree maps to the start of its hunk."""
    if unstaged is None:
        return line
    delta = 0
    for h in unstaged.hunks:
        first = h.new_start if h.new_count else h.new_start + 1
        if line < first:
            return line + delta
        if h.new_count and line < h.new_start + h.new_count:
            for dl in h.lines:
                if dl.new_lineno == line:
                    return dl.old_lineno if dl.old_lineno is not None else max(1, h.old_start)
            return max(1, h.old_start)
        delta += h.old_count - h.new_count
    return line + delta


def gutter_marks(changes: Sequence[LineChange]) -> list[tuple[str, int, int]]:
    """``core.line_changes`` regions → ``git_decor.show_gutter`` tuples."""
    return [(c.kind, c.start, c.end - c.start) for c in changes]


type MarkerRuns = dict[str, list[tuple[int, int]]]  # kind → sorted, disjoint [start, end)


def marker_runs(marks: Iterable[tuple[str, int, int]], line_count: int) -> MarkerRuns:
    """The lines ``git_decor.show_gutter`` marks for ``marks`` (``gutter_marks`` tuples) in a
    document of ``line_count`` lines: per kind, merged half-open line ranges. A deletion
    marks one line (the one after it, clamped to the last line)."""
    last = max(0, line_count - 1)
    spans: dict[str, list[tuple[int, int]]] = {}
    for kind, line, count in marks:
        if kind == "deleted":
            first = max(0, min(line, last))
            end = first + 1
        else:
            first, end = max(0, line), min(last, line + max(count, 1) - 1) + 1
        if first < end:
            spans.setdefault(kind, []).append((first, end))
    out: MarkerRuns = {}
    for kind, ranges in spans.items():
        merged: list[tuple[int, int]] = []
        for a, b in sorted(ranges):
            if merged and a <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(merged[-1][1], b))
            else:
                merged.append((a, b))
        out[kind] = merged
    return out


def _subtract(a: list[tuple[int, int]], b: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Ranges of ``a`` not covered by ``b`` (both sorted and disjoint)."""
    out: list[tuple[int, int]] = []
    j = 0
    for start, end in a:
        while j < len(b) and b[j][1] <= start:
            j += 1
        k = j
        cur = start
        while k < len(b) and b[k][0] < end:
            if b[k][0] > cur:
                out.append((cur, b[k][0]))
            cur = max(cur, b[k][1])
            k += 1
        if cur < end:
            out.append((cur, end))
    return out


def marker_runs_diff(
    old: MarkerRuns, new: MarkerRuns
) -> tuple[list[tuple[str, int, int]], list[tuple[str, int, int]]]:
    """``(removed, added)`` ``(kind, start, end)`` line ranges turning ``old`` into ``new``:
    repainting the gutter touches only the lines whose marks changed (review W-17)."""
    removed: list[tuple[str, int, int]] = []
    added: list[tuple[str, int, int]] = []
    for kind in sorted(old.keys() | new.keys()):
        o, n = old.get(kind, []), new.get(kind, [])
        removed += [(kind, a, b) for a, b in _subtract(o, n)]
        added += [(kind, a, b) for a, b in _subtract(n, o)]
    return removed, added


BLAME_WINDOW = 200  # lines blamed on each side of the caret in long files


END_OF_FILE = 1 << 62  # "every line after it" in a blame window


def _git_line_count(text: str) -> int:
    return text.count("\n") + (1 if text and not text.endswith("\n") else 0)


def blame_window(text: str, line: int, pad: int = BLAME_WINDOW) -> tuple[int, int] | None:
    """The 0-based lines (first, last) to blame around the caret ``line`` of ``text``, or
    None for the whole file when it is short. Blaming a long file whole after every typing
    pause cost git ~0.4 s and the event loop ~55 ms of parsing at 50 000 lines (W-17).
    A window reaching the file's last line ends at :data:`END_OF_FILE` (the editor's empty
    line after a final line break is no line for git); :func:`git_lines` gives git's range.
    """
    n = _git_line_count(text)
    if n <= 2 * pad + 1:
        return None
    hi = min(n - 1, max(0, min(line, n - 1)) + pad)
    lo = max(0, hi - 2 * pad)
    hi = min(n - 1, lo + 2 * pad)
    return lo, END_OF_FILE if hi == n - 1 else hi


def git_lines(window: tuple[int, int] | None, text: str) -> tuple[int, int] | None:
    """A :func:`blame_window` as the line range to pass to git (``-L``)."""
    if window is None or window[1] != END_OF_FILE:
        return window
    return window[0], _git_line_count(text) - 1


def next_change_line(changes: Sequence[LineChange], line: int, forward: bool) -> int | None:
    """First line of the next / previous change relative to the caret ``line`` (0-based),
    wrapping around; None without changes."""
    if not changes:
        return None
    starts = [c.start for c in changes]
    containing = next((c for c in changes if c.start <= line < max(c.end, c.start + 1)), None)
    if forward:
        return next((s for s in starts if s > line), starts[0])
    ref = containing.start if containing is not None else line + 1
    before = [s for s in starts if s < ref]
    return before[-1] if before else starts[-1]


# --------------------------------------------------------------------------- command log


def _took(rec: CommandRecord) -> str:
    if rec.duration is None:
        return ""
    ms = rec.duration * 1000
    return f"{ms:.0f} ms" if ms < 10_000 else f"{rec.duration:.1f} s"


def _state(rec: CommandRecord) -> str:
    if rec.state == "failed" and rec.returncode is not None:
        return f"failed · exit {rec.returncode}"
    return str(rec.state)


def command_hint(rec: CommandRecord) -> str:
    """``12:03:04 · 12 ms · ok`` / ``running…`` / ``… · 340 ms · failed · exit 128`` for the
    command log list."""
    if rec.state == "running" or rec.duration is None:
        return "running…"
    when = time.strftime("%H:%M:%S", time.localtime(rec.started))
    return f"{when} · {_took(rec)} · {_state(rec)}"


def command_failed(rec: CommandRecord) -> bool:
    return rec.state in ("failed", "timeout")


def command_text(rec: CommandRecord) -> str:
    """The log row's main text: the command itself (``glab api …``), ``✗`` when it failed."""
    return ("✗ " if command_failed(rec) else "") + rec.shown_command


def command_detail(rec: CommandRecord) -> str:
    """The log row's second line: the first stderr line of a failed command, then where it
    ran (``fatal: … · WSL Ubuntu-22.04 · /home/…/orders``)."""
    first = rec.first_error_line if command_failed(rec) else ""
    return " · ".join(s for s in (first, rec.place) if s)


def _wrapped(text: str, width: int) -> list[str]:
    import textwrap

    return textwrap.wrap(
        text, width, break_long_words=True, break_on_hyphens=False, subsequent_indent="    "
    ) or [""]


def command_details(rec: CommandRecord, *, width: int = 100, stderr_lines: int = 8) -> str:
    """Everything about one log entry (the row's tooltip), long lines wrapped: the command
    as a user would type it (inside WSL with ``wsl.exe -d … --cd …``; never the
    environment the runner passes), the folder, result, exit code, duration, the end of
    stderr."""
    out = _wrapped(rec.command_line, width)
    where = f"in {rec.wsl[1]} (WSL {rec.wsl[0]})" if rec.wsl is not None else f"in {rec.cwd}"
    out += _wrapped(where, width)
    when = time.strftime("%H:%M:%S", time.localtime(rec.started))
    if rec.state == "running" or rec.duration is None:
        out.append(f"{when} · running…")
    else:
        code = f" · exit code {rec.returncode}" if rec.returncode is not None else ""
        out.append(f"{when} · {_took(rec)} · {rec.state}{code}")
    if rec.stdin_size:
        out.append(f"stdin: {rec.stdin_size} bytes")
    err = [s for s in rec.stderr_tail.strip().splitlines() if s.strip()]
    if err:
        out.append("stderr:")
        for s in err[-stderr_lines:]:
            out += _wrapped("  " + s.rstrip(), width)
    return "\n".join(out)


def decode_blob(data: bytes, encoding: str) -> str:
    """Index / HEAD blob → text like the editor shows it (buffer's encoding, no BOM)."""
    try:
        text = data.decode(encoding, "replace")
    except LookupError:
        text = data.decode("utf-8", "replace")
    return text.removeprefix("\ufeff")


def encode_text(text: str, encoding: str) -> bytes:
    """Editor text → bytes for ``blame --contents`` (the buffer's encoding)."""
    try:
        return text.encode(encoding, "replace")
    except LookupError:
        return text.encode("utf-8", "replace")


_LINE = re.compile(r"[^\r\n]*(?:\r\n|\r|\n)|[^\r\n]+$")


def block_replacement(text: str, conflict: Conflict, resolved: str) -> str:
    """The text that replaces ``conflict``'s lines in ``text``, given ``resolved`` =
    ``core.conflicts.resolve(text, conflict, …)`` (everything around the block is equal)."""
    lines = _LINE.findall(text)
    prefix = sum(len(s) for s in lines[: conflict.start])
    suffix = sum(len(s) for s in lines[conflict.end + 1 :])
    return resolved[prefix : len(resolved) - suffix]
