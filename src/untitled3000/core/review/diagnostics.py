"""Diagnostics on the changed lines of a diff (pure, no wx; ``docs/dev/review-assist.md``,
"Diagnostics").

The editor's diagnostics (language servers, settings problems, plugins) are about the lines
of a file *as it is now*. This module turns a file's diagnostics into line marks and a badge
on the hunks of a diff whose new side is that file:

* :class:`Finding` — a diagnostic reduced to what is shown: 1-based lines, severity, text
  (hints are dropped);
* :func:`findings_of` — the reduction (cheap, off the GUI thread);
* :func:`classify` — for an agent diff "checkpoint ↔ current": which findings are *new*
  (the same file did not have the same source / code / message then) and which "were there
  before"; duplicates are counted;
* :func:`hunk_annotations` — the marks and badges;
* :class:`Records` — what the diagnostics were when a checkpoint was taken (references to the
  stores' immutable tuples, capped, in memory only).
"""

from __future__ import annotations

import bisect
from collections import Counter, OrderedDict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field

from untitled3000.core.diagnostics import Diagnostic, Severity
from untitled3000.core.review.annotations import Badge, HunkAnnotation, HunkFacts, LineMark

PROVIDER_ID = "diagnostics"
BADGE_KIND = "diagnostics"
#: findings looked at per file (the rest of a file with more is ignored)
MAX_FINDINGS = 5000
#: message characters kept in a tooltip (the channel's cap is 300 for the whole text)
MAX_MESSAGE = 200
#: files / checkpoints a :class:`Records` keeps: per project, and in all
MAX_RECORD_FILES = 5000
RECORDS_PER_PROJECT = 8
RECORDS_TOTAL = 32

NEW = "new"
BEFORE = "before"

_MARK_KIND = {
    Severity.ERROR: "diag-error",
    Severity.WARNING: "diag-warning",
    Severity.INFORMATION: "diag-info",
}
_NAMES = {Severity.ERROR: "error", Severity.WARNING: "warning", Severity.INFORMATION: "info"}


@dataclass(frozen=True, slots=True)
class Finding:
    """One diagnostic as the diff shows it: lines ``first`` .. ``last`` (1-based, both
    included)."""

    first: int
    last: int
    severity: Severity
    message: str
    source: str = ""
    code: str = ""

    @property
    def identity(self) -> tuple[str, str, str]:
        """What "the same diagnostic" means across two moments (lines excluded: code moves)."""
        return (self.source, self.code, self.message)


def findings_of(diagnostics: Iterable[Diagnostic]) -> tuple[Finding, ...]:
    """The shown findings (errors, warnings, information) of a file's diagnostics, by
    position. A range that ends at column 0 of a later line does not include that line."""
    out: list[Finding] = []
    for d in diagnostics:
        if d.severity not in _MARK_KIND:
            continue
        first = d.range.start.line + 1
        end = d.range.end
        last = end.line + 1
        if end.col == 0 and end.line > d.range.start.line:
            last = end.line  # the range ends before that line starts
        out.append(Finding(first, max(first, last), d.severity, d.message, d.source, d.code_text))
        if len(out) >= MAX_FINDINGS:
            break
    out.sort(key=lambda f: (f.first, f.severity, f.last))
    return tuple(out)


def _covers(added: Sequence[int], f: Finding) -> bool:
    """``f`` covers some line of ``added`` (ascending)."""
    i = bisect.bisect_left(added, f.first)
    return i < len(added) and added[i] <= f.last


def classify(
    now: Sequence[Finding], before: Sequence[Finding] | None, added: Sequence[int] = ()
) -> list[str | None]:
    """For each of ``now``: :data:`NEW`, :data:`BEFORE` or None (``before`` is None: nothing
    can be said). The findings of the whole file take part, so equal ones are counted right:
    the occurrences on **unchanged** lines (``added``: the sorted added line numbers) use up
    the old count first — they were certainly there — and the ones on changed lines get what
    is left, in order; the surplus is new."""
    if before is None:
        return [None] * len(now)
    left = Counter(f.identity for f in before)
    out: list[str | None] = [None] * len(now)
    on_changed = [_covers(added, f) for f in now]
    for changed in (False, True):
        for i, f in enumerate(now):
            if on_changed[i] is not changed:
                continue
            if left[f.identity] > 0:
                left[f.identity] -= 1
                out[i] = BEFORE
            else:
                out[i] = NEW
    return out


def _tooltip(f: Finding, status: str | None) -> str:
    message = f.message.strip()
    if len(message) > MAX_MESSAGE:
        message = message[: MAX_MESSAGE - 1] + "…"
    who = " ".join(x for x in (f.source, f.code) if x)
    text = f"{message} ({who})" if who else message
    if status == NEW:
        return f"New: {text}"
    if status == BEFORE:
        return f"{text} (was there before)"
    return text


def _runs(lines: Sequence[int]) -> list[tuple[int, int]]:
    """``lines`` (ascending) as runs of consecutive numbers."""
    runs: list[tuple[int, int]] = []
    for n in lines:
        if runs and runs[-1][1] + 1 == n:
            runs[-1] = (runs[-1][0], n)
        else:
            runs.append((n, n))
    return runs


def _badge_text(counts: Mapping[Severity, int], *, new: bool) -> str:
    """``2 errors, 1 warning`` (``2 new errors, 1 new warning``)."""
    parts: list[str] = []
    for s in _MARK_KIND:
        n = counts.get(s, 0)
        if n:
            name = _NAMES[s] if n == 1 or s == Severity.INFORMATION else _NAMES[s] + "s"
            parts.append(f"{n} new {name}" if new else f"{n} {name}")
    return ", ".join(parts)


@dataclass(slots=True)
class _Tally:
    marks: list[LineMark] = field(default_factory=list)
    now: Counter[Severity] = field(default_factory=Counter)  # claim-free: everything
    new: Counter[Severity] = field(default_factory=Counter)
    old: Counter[Severity] = field(default_factory=Counter)


def hunk_annotations(
    hunks: Sequence[HunkFacts],
    findings: Sequence[Finding],
    status: Sequence[str | None],
) -> list[HunkAnnotation]:
    """The marks (one per finding and run of its added lines) and the badge of each hunk
    that has a finding on an added line. ``status`` is :func:`classify`'s answer: with it
    the badge counts the *new* findings only (``2 new errors``; a hunk with only older ones
    gets marks but no badge); without it, all of them. The counts come from every finding —
    the channel's caps on marks do not change them."""
    rows = sorted((n, h.index) for h in hunks for n in h.added_at)
    numbers = [n for n, _ in rows]
    tallies: dict[int, _Tally] = {}
    claimed = any(s is not None for s in status)
    for f, st in zip(findings, status, strict=True):
        lo = bisect.bisect_left(numbers, f.first)
        hi = bisect.bisect_right(numbers, f.last)
        per_hunk: dict[int, list[int]] = {}
        for n, h in rows[lo:hi]:
            per_hunk.setdefault(h, []).append(n)
        for h, lines in per_hunk.items():
            t = tallies.setdefault(h, _Tally())
            (t.new if st == NEW else t.old if st == BEFORE else t.now)[f.severity] += 1
            tip = _tooltip(f, st)
            kind = _MARK_KIND[f.severity]
            t.marks.extend(LineMark("new", a, b, kind, tip) for a, b in _runs(lines))
    out: list[HunkAnnotation] = []
    for index, t in sorted(tallies.items()):
        badges: tuple[Badge, ...] = ()
        counted = t.new if claimed else t.now
        if counted:
            badges = (Badge(BADGE_KIND, _badge_text(counted, new=claimed), _badge_tip(t)),)
        out.append(HunkAnnotation(index, badges=badges, marks=tuple(t.marks)))
    return out


def _badge_tip(t: _Tally) -> str:
    text = "Errors and warnings of the language servers on the lines this hunk adds"
    older = sum(t.old.values())
    if older:
        text += f"; {older} more were already there before (marked in the gutter)"
    return text


def _added(hunks: Sequence[HunkFacts]) -> list[int]:
    return sorted(n for h in hunks for n in h.added_at)


def not_checked(hunks: Sequence[HunkFacts]) -> list[HunkAnnotation]:
    """A quiet badge on the first hunk: nobody has checked the file."""
    if not hunks:
        return []
    return [
        HunkAnnotation(
            hunks[0].index,
            badges=(
                Badge(
                    BADGE_KIND,
                    "diagnostics: not checked",
                    "No language server has looked at this file, so there is nothing to show "
                    "here. Open the file in a tab to get its errors and warnings.",
                ),
            ),
        )
    ]


def annotations_for(
    hunks: Sequence[HunkFacts],
    now: Sequence[Finding],
    before: Sequence[Finding] | None,
    *,
    checked: bool,
    wanted: bool,
) -> list[HunkAnnotation]:
    """What the provider says about a diff whose new side is the file the findings are about.
    ``before``: the file's findings when the checkpoint was taken (None: no claim);
    ``checked``: some server looked at the file; ``wanted``: the editor has an enabled server
    for its language."""
    if now:
        return hunk_annotations(hunks, now, classify(now, before, _added(hunks)))
    if wanted and not checked:
        return not_checked(hunks)
    return []


@dataclass(frozen=True, slots=True)
class Record:
    """The diagnostics at one checkpoint: ``files`` (the stores' key of a file's URI → its
    diagnostics) and ``servers`` (the key → who had checked the file's text of that moment;
    an empty result too)."""

    files: Mapping[str, tuple[Diagnostic, ...]]
    servers: Mapping[str, frozenset[str]]

    def before(self, key: str, now: frozenset[str] = frozenset()) -> tuple[Diagnostic, ...] | None:
        """The file's diagnostics then; None = no claim: the file was not checked, or not by
        each of ``now``, the servers with diagnostics now (a slow server that had not answered
        yet would have its old problems called new)."""
        then = self.servers.get(key)
        if then is None or not now <= then:
            return None
        return self.files.get(key, ())


class Records:
    """In-memory :class:`Record` s by checkpoint id: ``per_project`` of a project (the
    oldest go first, the kept ones below excepted) and ``total`` in all. Nothing is written
    to disk. GUI thread.

    What the Agent changes list compares with stays: the **first record of the newest
    session** (the list's default start, ``agent_review.default_checkpoint``) and the newest
    ``manual`` one — however many prompts of a long session follow."""

    def __init__(self, per_project: int = RECORDS_PER_PROJECT, total: int = RECORDS_TOTAL) -> None:
        self.per_project = per_project
        self.total = total
        # id -> (project, session, origin, record), oldest first
        self._data: OrderedDict[str, tuple[str, str, str, Record]] = OrderedDict()

    def __len__(self) -> int:
        return len(self._data)

    def add(
        self, project: str, checkpoint: str, record: Record, session: str = "", origin: str = ""
    ) -> None:
        self._data.pop(checkpoint, None)
        self._data[checkpoint] = (project, session, origin, record)
        keep = self._protected(project)
        mine = [c for c, v in self._data.items() if v[0] == project]
        spare = [c for c in mine if c not in keep]
        for c in spare[: max(0, len(mine) - self.per_project)]:
            del self._data[c]
        if len(self._data) > self.total:
            protected = {c for p in {v[0] for v in self._data.values()} for c in self._protected(p)}
            for c in [c for c in self._data if c not in protected][: len(self._data) - self.total]:
                del self._data[c]

    def _protected(self, project: str) -> set[str]:
        mine = [(c, v) for c, v in self._data.items() if v[0] == project]
        if not mine:
            return set()
        keep: set[str] = set()
        newest_id, newest = mine[-1]
        keep.add(newest_id)
        if newest[1]:
            keep.add(next(c for c, v in mine if v[1] == newest[1]))
        manual = [c for c, v in mine if v[2] == "manual"]
        if manual:
            keep.add(manual[-1])
        return keep

    def get(self, checkpoint: str) -> Record | None:
        found = self._data.get(checkpoint)
        return found[3] if found else None


@dataclass(frozen=True, slots=True)
class Snapshot:
    """What the GUI thread knows about one file at one moment (immutable, handed to the
    provider on the loop). Equal snapshots mean the provider's answer would not change:
    ``text`` (the open tab's buffer, taken only for a provider run) and ``before`` (fixed
    once recorded) do not take part in the comparison; the buffer's ``stamp`` does."""

    diagnostics: tuple[Diagnostic, ...] = ()
    #: the open tab's change counter (None: the file is not open in a tab)
    stamp: int | None = None
    #: a server has checked the open document (an empty result too), or there are diagnostics
    checked: bool = False
    #: the editor has an enabled language server for the file's language
    wanted: bool = False
    text: str | None = field(default=None, compare=False)
    before: tuple[Diagnostic, ...] | None = field(default=None, compare=False)
