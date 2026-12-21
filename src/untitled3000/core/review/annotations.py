"""Per-hunk annotations of the review assist (pure, no wx, no I/O).

A *provider* (``services/review/``) looks at one diff — :class:`DiffFacts`: the path, both
texts and its hunks as :class:`HunkFacts` — and returns :class:`HunkAnnotation` objects. The
diff tab merges the annotations of every provider (:func:`merge`, deterministic) and sends
them to the page (:meth:`MergedHunk.wire`), which shows them on the hunks of the DIFF tab:

* **badges** on the hunk's header (a kind that styles it, a short text, a tooltip);
* **collapsed**: the hunk's lines hidden behind one row with a one-line summary
  ("cosmetic: 12 lines"), expandable — collapsed only when a provider says so;
* **notes** under the hunk, in the look of a review comment but labelled with their author
  kind (``agent``) and never postable to a forge; ``outdated`` when the hunk changed since;
* **reviewed**: ``None`` (no state), ``True`` / ``False`` — an indicator on the header;
* **actions**: buttons on the header (id + label); a click goes back to the provider that
  offered it (``hunkAction``);
* **marks** on single lines (:class:`LineMark`): a range of lines of one side of the hunk, a
  kind that gives its look in the gutter (``uncovered``, ``diag-error`` …) and a tooltip.

**Hunk identity.** An annotation names its hunk by ``hunk`` = the index into
``DiffDocument.hunks`` of the document the facts were made from (``HunkFacts.index``); the
diff tab only shows annotations of the document they were computed for (its ``version``).
A provider that identifies hunks by their content (the reviewed state: a hash of the
removed + added lines) computes that key from ``HunkFacts`` itself and returns it as
``key``; the key travels to the page and back with an action, so the provider can act by
content.

**Untrusted text.** Every text may come from an agent: :func:`merge` strips control and
bidi-override characters, cuts every text to its cap and the number of badges / notes /
actions per hunk; the page puts texts into the DOM escaped, never as HTML.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from untitled3000.core.diffdoc import DiffDocument

#: caps of the merged annotations of one hunk
MAX_BADGES = 6
MAX_NOTES = 20
MAX_ACTIONS = 4
#: UTF-16 code units (what the page counts): badge text and action label / tooltips / the
#: collapsed summary / one note
MAX_SHORT = 48
MAX_TOOLTIP = 300
MAX_SUMMARY = 120
MAX_NOTE = 4000
#: an action's status message / error text (one line)
MAX_STATUS = 200
#: characters of note text in one diff (all hunks together); notes past it are dropped
MAX_NOTE_TOTAL = 200_000
#: line marks of **one provider** (:func:`clean`; per provider, so one with many marks never
#: pushes out another's): in one hunk / in one diff / UTF-16 units of tooltips in one diff
#: (past it a mark stays, without its tooltip)
MAX_MARKS = 500
MAX_MARK_TOTAL = 2000
MAX_MARK_TEXT = 100_000
#: line marks of all providers together (:func:`combine`, review.js): in one hunk / in one
#: diff — room for four providers at their caps
MAX_HUNK_MARKS = 4 * MAX_MARKS
MAX_DIFF_MARKS = 4 * MAX_MARK_TOTAL
#: the sides of a diff a mark is on
MARK_SIDES = ("old", "new")
#: line mark kinds the page has a look for (review.js ``MARKS``); any other token looks like
#: ``diag-info``
MARK_KINDS = ("uncovered", "uncovered-stale", "diag-error", "diag-warning", "diag-info")
#: note author kinds the page shows (a label each in review.js); a note of any other author
#: is dropped
AUTHORS = ("agent",)
#: check marks a badge may not show: the reviewed indicator's look belongs to the page (so
#: does the word "reviewed")
CHECK_MARKS = frozenset(chr(c) for c in (0x2611, 0x2705, 0x2713, 0x2714))

# ids of providers and actions, badge kinds, note authors: short lower-case tokens (they
# end up in CSS classes and data attributes)
_TOKEN = re.compile(r"[a-z0-9][a-z0-9_.-]{0,47}")
# a content key (a hash, base64 or hex): what a provider may give to recognise a hunk
_KEY = re.compile(r"[A-Za-z0-9_.:+/=-]{1,128}")
# removed from untrusted text (inclusive code point ranges): C0 / C1 controls except tab and
# newline; ALM; zero-width space / non-joiner / joiner, LRM, RLM; bidi embeddings and
# overrides; word joiner; bidi isolates; BOM; lone surrogates
REMOVED = (
    (0x00, 0x08),
    (0x0B, 0x1F),
    (0x7F, 0x9F),
    (0x061C, 0x061C),
    (0x200B, 0x200F),
    (0x202A, 0x202E),
    (0x2060, 0x2060),
    (0x2066, 0x2069),
    (0xFEFF, 0xFEFF),
    (0xD800, 0xDFFF),
)
_CONTROL = re.compile("[" + "".join(f"{chr(a)}-{chr(b)}" for a, b in REMOVED) + "]")
# line and paragraph separator: a line break (notes) / whitespace (one-line texts)
_SEPARATORS = {0x2028: "\n", 0x2029: "\n"}


def is_token(value: object) -> bool:
    """``value`` is a valid provider / action id, badge kind or note author."""
    return isinstance(value, str) and _TOKEN.fullmatch(value) is not None


def utf16_len(s: str) -> int:
    """Length of ``s`` in UTF-16 code units (JavaScript's ``length``)."""
    return len(s) + sum(1 for c in s if ord(c) > 0xFFFF)


def cut(s: str, limit: int) -> str:
    """``s`` cut to ``limit`` UTF-16 code units, the last one then ``…``, never inside a
    character (``review.js`` cuts the same way: a text within the cap passes as it is)."""
    if utf16_len(s) <= limit:
        return s
    out: list[str] = []
    n = 0
    for c in s:
        w = 2 if ord(c) > 0xFFFF else 1
        if n + w > limit - 1:
            break
        out.append(c)
        n += w
    return "".join(out) + "…"


def clean_text(value: object, limit: int, *, multiline: bool = False) -> str:
    """Untrusted text made safe to show: control, invisible and bidi characters and lone
    surrogates removed (:data:`REMOVED`), whitespace runs collapsed to one space
    (``multiline``: line breaks kept; CR LF, CR, the line and the paragraph separator become
    LF), cut to ``limit`` UTF-16 code units (:func:`cut`). Not a ``str``: ""."""
    if not isinstance(value, str):
        return ""
    s = value.replace("\r\n", "\n").replace("\r", "\n").translate(_SEPARATORS)
    s = _CONTROL.sub("", s)
    if multiline:
        s = "\n".join(line.rstrip() for line in s.split("\n")).strip("\n")
    else:
        s = " ".join(s.split())
    return cut(s, limit)


# -- what a provider returns ---------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class Badge:
    """A label on the hunk's header. ``kind`` (a token: ``cosmetic``, ``rename``, ``moved``
    …) styles it; ``text`` is what it says (short), ``tooltip`` the longer explanation."""

    kind: str
    text: str
    tooltip: str = ""


@dataclass(frozen=True, slots=True)
class Note:
    """A note under the hunk. ``author`` is the kind of author, not a name: one of
    :data:`AUTHORS` (else the note is dropped); ``outdated``: written for an earlier version
    of the hunk."""

    text: str
    author: str = "agent"
    outdated: bool = False


@dataclass(frozen=True, slots=True)
class HunkAction:
    """A button on the hunk's header. ``id`` (a token) comes back to the provider that offered
    it, with the hunk."""

    id: str
    label: str
    tooltip: str = ""


@dataclass(frozen=True, slots=True)
class LineMark:
    """A mark in the gutter of the lines ``first`` .. ``last`` (1-based, both included, like
    :class:`HunkFacts`' numbers) of one ``side`` (:data:`MARK_SIDES`) of the hunk. ``kind``
    (a token, see :data:`MARK_KINDS`) gives the look, ``tooltip`` says what it is (empty: the
    page's own words for the kind). Lines outside the hunk are cut off; a mark with no line
    inside it is dropped."""

    side: str
    first: int
    last: int
    kind: str
    tooltip: str = ""


@dataclass(frozen=True, slots=True)
class HunkAnnotation:
    """One provider's annotations of one hunk (see the module docstring)."""

    hunk: int  # index into DiffDocument.hunks (HunkFacts.index)
    key: str | None = None  # the provider's content key of the hunk (optional)
    badges: tuple[Badge, ...] = ()
    collapsed: str | None = None  # a one-line summary: the hunk is collapsed; None: shown
    notes: tuple[Note, ...] = ()
    reviewed: bool | None = None
    actions: tuple[HunkAction, ...] = ()
    marks: tuple[LineMark, ...] = ()


# -- what a provider gets ------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class HunkFacts:
    """One hunk of the shown document. Line numbers are 1-based; ``removed`` / ``added`` are
    the texts of the hunk's ``-`` / ``+`` rows in order (no line ending), ``removed_at`` /
    ``added_at`` their line numbers on the old / new side. ``old_lines`` / ``new_lines``:
    the first and last line of the side the hunk covers (context inside the hunk included;
    None: no line of that side)."""

    index: int
    header: str
    first_row: int
    last_row: int
    old_lines: tuple[int, int] | None
    new_lines: tuple[int, int] | None
    removed: tuple[str, ...]
    added: tuple[str, ...]
    removed_at: tuple[int, ...]
    added_at: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class FileTexts:
    """Another file of the same diff, as :attr:`DiffFacts.others` gives it: its path (named
    like :attr:`DiffFacts.path`) and both sides (None: that side does not exist)."""

    path: str
    old_text: str | None
    new_text: str | None


@dataclass(frozen=True, slots=True)
class DiffFacts:
    """What a provider knows about one diff (made off the GUI thread for each new document).

    ``path``: the file as the diff source names it (repository-relative with ``/`` for git
    diffs); ``kind``: the source's kind (``working``, ``staged``, ``untracked``, ``commit``,
    ``compare``, ``pr``, ``history``, ``agent`` …); ``worktree``: the file on disk (None:
    none); ``old_text`` / ``new_text``: the two sides (None: that side does not exist or is
    unknown); ``complete``: False when the document shows only the hunks (gaps);
    ``ignore_whitespace``: the hunks were computed ignoring whitespace; ``others``: the
    other files of the same diff with both sides, when the source has them at hand (a
    multi-file change; empty: unknown) — e.g. for code moved from one file to another;
    ``encoding``: the codec both texts were decoded with (bytes to compare with them:
    ``services.review.current``); ``checkpoint``: the id of the agent checkpoint the old side
    is the content at, for a diff "checkpoint ↔ current text" (None: any other diff)."""

    path: str
    kind: str
    worktree: Path | None
    old_text: str | None
    new_text: str | None
    hunks: tuple[HunkFacts, ...]
    complete: bool = True
    ignore_whitespace: bool = False
    others: tuple[FileTexts, ...] = ()
    encoding: str = "utf-8"
    checkpoint: str | None = None
    #: ``(start checkpoint id, turn end id | None)`` of an agent diff, a turn included
    agent_range: tuple[str, str | None] | None = None

    def hunk(self, index: int) -> HunkFacts | None:
        return self.hunks[index] if 0 <= index < len(self.hunks) else None


def facts_of(
    doc: DiffDocument,
    *,
    path: str,
    kind: str,
    worktree: Path | None,
    old_text: str | None,
    new_text: str | None,
    ignore_whitespace: bool = False,
    others: tuple[FileTexts, ...] = (),
    encoding: str = "utf-8",
    checkpoint: str | None = None,
    agent_range: tuple[str, str | None] | None = None,
) -> DiffFacts:
    """The :class:`DiffFacts` of ``doc`` (cost: the rows of its hunks)."""
    hunks: list[HunkFacts] = []
    rows = doc.rows
    for i, h in enumerate(doc.hunks):
        removed: list[str] = []
        added: list[str] = []
        removed_at: list[int] = []
        added_at: list[int] = []
        olds: list[int] = []
        news: list[int] = []
        for r in range(max(0, h.first), min(len(rows), h.last + 1)):
            row = rows[r]
            if row.old is not None:
                olds.append(row.old)
            if row.new is not None:
                news.append(row.new)
            if row.kind == "-" and row.old is not None:
                removed.append(row.text)
                removed_at.append(row.old)
            elif row.kind == "+" and row.new is not None:
                added.append(row.text)
                added_at.append(row.new)
        hunks.append(
            HunkFacts(
                index=i,
                header=h.header,
                first_row=h.first,
                last_row=h.last,
                old_lines=(min(olds), max(olds)) if olds else None,
                new_lines=(min(news), max(news)) if news else None,
                removed=tuple(removed),
                added=tuple(added),
                removed_at=tuple(removed_at),
                added_at=tuple(added_at),
            )
        )
    return DiffFacts(
        path=path,
        kind=kind,
        worktree=worktree,
        old_text=old_text,
        new_text=new_text,
        hunks=tuple(hunks),
        complete=doc.complete,
        ignore_whitespace=ignore_whitespace,
        others=others,
        encoding=encoding,
        checkpoint=checkpoint,
        agent_range=agent_range,
    )


# -- the merge -------------------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class MergedHunk:
    """The annotations of every provider for one hunk, cleaned and capped. ``actions`` pairs
    each action with the id of the provider that offered it."""

    hunk: int
    key: str | None = None
    badges: tuple[Badge, ...] = ()
    collapsed: str | None = None
    notes: tuple[Note, ...] = ()
    reviewed: bool | None = None
    actions: tuple[tuple[str, HunkAction], ...] = ()
    marks: tuple[LineMark, ...] = ()

    def offers(self, provider: str, action: str) -> bool:
        """``provider`` offered ``action`` on this hunk (a page message must name one)."""
        return any(p == provider and a.id == action for p, a in self.actions)

    def wire(self) -> dict[str, Any]:
        """The page's form (``docs/dev/review-assist.md``, message ``annotations``)."""
        return {
            "hunk": self.hunk,
            "key": self.key,
            "badges": [{"kind": b.kind, "text": b.text, "tooltip": b.tooltip} for b in self.badges],
            "collapsed": self.collapsed,
            "notes": [
                {"author": n.author, "text": n.text, "outdated": n.outdated} for n in self.notes
            ],
            "reviewed": self.reviewed,
            "actions": [
                {"provider": p, "id": a.id, "label": a.label, "tooltip": a.tooltip}
                for p, a in self.actions
            ],
            "marks": [
                {
                    "side": k.side,
                    "first": k.first,
                    "last": k.last,
                    "kind": k.kind,
                    "tooltip": k.tooltip,
                }
                for k in self.marks
            ],
        }


@dataclass(slots=True)
class _Acc:
    key: str | None = None
    badges: list[Badge] = field(default_factory=list)
    collapsed: str | None = None
    notes: list[Note] = field(default_factory=list)
    reviewed: bool | None = None
    actions: list[tuple[str, HunkAction]] = field(default_factory=list)
    marks: list[LineMark] = field(default_factory=list)


def imitates_reviewed(text: str) -> bool:
    """A badge text that would pass for the page's reviewed indicator (the word, a check)."""
    return "reviewed" in text.lower() or any(c in CHECK_MARKS for c in text)


def _badge(b: object) -> Badge | None:
    if not isinstance(b, Badge):
        return None
    text = clean_text(b.text, MAX_SHORT)
    if not text or imitates_reviewed(text):
        return None
    kind = b.kind if is_token(b.kind) else "info"
    return Badge(kind, text, clean_text(b.tooltip, MAX_TOOLTIP))


def _action(a: object) -> HunkAction | None:
    if not isinstance(a, HunkAction) or not is_token(a.id):
        return None
    label = clean_text(a.label, MAX_SHORT)
    if not label:
        return None
    return HunkAction(a.id, label, clean_text(a.tooltip, MAX_TOOLTIP))


def _seq(value: object) -> tuple[Any, ...]:
    return tuple(value) if isinstance(value, (tuple, list)) else ()


def _line(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _mark(m: object, hunk: HunkFacts) -> LineMark | None:
    """``m`` checked, its lines cut to those of ``hunk`` (None: wrong, or none left)."""
    if not isinstance(m, LineMark) or m.side not in MARK_SIDES:
        return None
    if not _line(m.first) or not _line(m.last) or m.first > m.last:
        return None
    lines = hunk.old_lines if m.side == "old" else hunk.new_lines
    if lines is None:
        return None
    first, last = max(m.first, lines[0]), min(m.last, lines[1])
    if first > last:
        return None
    kind = m.kind if is_token(m.kind) else "diag-info"
    return LineMark(m.side, first, last, kind, clean_text(m.tooltip, MAX_TOOLTIP))


@dataclass(slots=True)
class _MarkQuota:
    """What is left of one provider's caps on line marks."""

    total: int = MAX_MARK_TOTAL
    text: int = MAX_MARK_TEXT
    hunks: dict[int, int] = field(default_factory=dict)  # hunk -> marks it has

    def take(self, hunk: HunkFacts, marks: Iterable[object]) -> tuple[LineMark, ...]:
        out: list[LineMark] = []
        room = min(self.total, MAX_MARKS - self.hunks.get(hunk.index, 0))
        for m in marks:
            if len(out) >= room:
                break
            k = _mark(m, hunk)
            if k is None:
                continue
            size = utf16_len(k.tooltip)
            if size > self.text:
                k, size = LineMark(k.side, k.first, k.last, k.kind), 0
            self.text -= size
            out.append(k)
        self.total -= len(out)
        self.hunks[hunk.index] = self.hunks.get(hunk.index, 0) + len(out)
        return tuple(out)


def _clean_one(
    pid: str, a: object, hunk_count: int, hunks: Sequence[HunkFacts], quota: _MarkQuota
) -> MergedHunk | None:
    if not isinstance(a, HunkAnnotation):
        return None
    h = a.hunk
    if isinstance(h, bool) or not isinstance(h, int) or not 0 <= h < hunk_count:
        return None
    badges = [b for b in map(_badge, _seq(a.badges)[:MAX_BADGES]) if b is not None]
    notes: list[Note] = []
    for n in _seq(a.notes)[:MAX_NOTES]:
        if not isinstance(n, Note):
            continue
        text = clean_text(n.text, MAX_NOTE, multiline=True)
        if text and n.author in AUTHORS:
            notes.append(Note(text, n.author, bool(n.outdated)))
    actions = [(pid, x) for x in map(_action, _seq(a.actions)[:MAX_ACTIONS]) if x is not None]
    return MergedHunk(
        hunk=h,
        key=a.key if isinstance(a.key, str) and _KEY.fullmatch(a.key) else None,
        badges=tuple(badges),
        collapsed=None
        if a.collapsed is None
        else clean_text(a.collapsed, MAX_SUMMARY) or "collapsed",
        notes=tuple(notes),
        reviewed=a.reviewed if isinstance(a.reviewed, bool) else None,
        actions=tuple(actions),
        marks=quota.take(hunks[h], _seq(a.marks)) if h < len(hunks) else (),
    )


def clean(
    pid: str,
    annotations: Iterable[HunkAnnotation],
    hunk_count: int,
    hunks: Sequence[HunkFacts] = (),
) -> tuple[MergedHunk, ...]:
    """One provider's (``pid``) annotations validated, cleaned and capped, one entry per
    hunk — the costly part of :func:`merge` (it runs off the GUI thread). Annotations of a
    hunk outside ``0 .. hunk_count - 1``, of a wrong type or with invalid ids are dropped;
    texts go through :func:`clean_text`. ``hunks`` (``DiffFacts.hunks``) bounds the line marks:
    without the facts of its hunk a mark cannot be placed and is dropped."""
    quota = _MarkQuota()
    return combine(
        [[m for a in annotations if (m := _clean_one(pid, a, hunk_count, hunks, quota))]]
    )


def combine(parts: Iterable[Iterable[MergedHunk]]) -> tuple[MergedHunk, ...]:
    """Merge cleaned annotations (:func:`clean`), given **in provider order**; the result is
    sorted by hunk and depends on nothing else (deterministic):

    * badges, notes and actions: in provider order (and each provider's own order), capped
      per hunk (:data:`MAX_BADGES`, :data:`MAX_NOTES`, :data:`MAX_ACTIONS`); one provider's
      action id counts once per hunk; note text over :data:`MAX_NOTE_TOTAL` in the whole
      diff is dropped;
    * line marks: all of them, in provider order (:func:`clean` capped each provider's;
      :data:`MAX_HUNK_MARKS` / :data:`MAX_DIFF_MARKS` bound the whole);
    * ``collapsed``: the first provider that collapses the hunk gives the summary; not
      collapsed unless a provider says so;
    * ``reviewed`` and ``key``: the first provider that gives one.

    Hunks left with nothing to show are not in the result. Cheap (no text is cleaned here):
    the diff tab runs it on the GUI thread whenever one provider's annotations arrive."""
    acc: dict[int, _Acc] = {}
    note_chars = mark_count = 0
    for part in parts:
        for a in part:
            m = acc.setdefault(a.hunk, _Acc())
            if m.key is None:
                m.key = a.key
            m.badges.extend(a.badges[: MAX_BADGES - len(m.badges)])
            if m.collapsed is None:
                m.collapsed = a.collapsed
            for n in a.notes:
                if len(m.notes) < MAX_NOTES and note_chars + len(n.text) <= MAX_NOTE_TOTAL:
                    note_chars += len(n.text)
                    m.notes.append(n)
            if m.reviewed is None:
                m.reviewed = a.reviewed
            for p, x in a.actions:
                if len(m.actions) < MAX_ACTIONS and not any(
                    q == p and y.id == x.id for q, y in m.actions
                ):
                    m.actions.append((p, x))
            room = min(MAX_HUNK_MARKS - len(m.marks), MAX_DIFF_MARKS - mark_count)
            marks = a.marks[: max(room, 0)]
            m.marks.extend(marks)
            mark_count += len(marks)
    out: list[MergedHunk] = []
    for h in sorted(acc):
        m = acc[h]
        shown = m.badges or m.notes or m.actions or m.marks
        if not shown and m.collapsed is None and m.reviewed is None:
            continue
        out.append(
            MergedHunk(
                hunk=h,
                key=m.key,
                badges=tuple(m.badges),
                collapsed=m.collapsed,
                notes=tuple(m.notes),
                reviewed=m.reviewed,
                actions=tuple(m.actions),
                marks=tuple(m.marks),
            )
        )
    return tuple(out)


def merge(
    results: Iterable[tuple[str, Iterable[HunkAnnotation]]],
    hunk_count: int,
    hunks: Sequence[HunkFacts] = (),
) -> tuple[MergedHunk, ...]:
    """The annotations of several providers, given in provider order as ``(provider id,
    annotations)``: :func:`clean` of each (``hunks``: see there), then :func:`combine`."""
    return combine(clean(pid, anns, hunk_count, hunks) for pid, anns in results)


def wire(merged: Iterable[MergedHunk]) -> list[dict[str, Any]]:
    """The ``hunks`` list of the page's ``annotations`` message / ``init`` field."""
    return [m.wire() for m in merged]
