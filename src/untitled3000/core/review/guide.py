r"""The agent's review guide: schema v1, validation and anchors (pure, no wx, no I/O).

An agent that finished a turn which changed files may hand the editor a **guide** for the
person who reviews that work (the tool ``submit_review_guide``, ``services/review/guide_tool.py``):

.. code-block:: json

    {
      "summary": "What changed and why, a few sentences.",
      "order": [{"path": "src/app.py", "start": 10, "end": 40, "why": "the new entry point"}],
      "notes": [{"path": "src/app.py", "start": 22, "end": 25, "text": "Retries three times."}],
      "attention": ["The migration is not reversible."],
      "turn": "cp-1700000000000-0123456789ab"
    }

* ``summary`` (required): plain text, at most :data:`MAX_SUMMARY` UTF-16 code units;
* ``order``: the files or line ranges to read first, at most :data:`MAX_ORDER`; an item is an
  object (``path``; ``start`` / ``end`` optional; ``why`` optional) or a bare path string;
* ``notes``: at most :data:`MAX_NOTES`; ``path``, ``start`` (1-based line of the file as it is
  now), ``end`` (default ``start``) and ``text``;
* ``attention``: short strings (risks, things to check), at most :data:`MAX_ATTENTION`;
* ``turn``: the id of a checkpoint (``Agent changes`` lists them), normally left out.

**Schema v1 is a contract** (``docs/dev/review-assist.md``): a change that breaks an old
guide needs a new version. Everything in a guide is **untrusted** text from a process the
user's agent drives: it is cleaned (:func:`~untitled3000.core.review.annotations.clean_text`:
control and bidi characters removed) and cut to its cap, and every ``path`` must resolve
**inside the project** (:func:`resolve_path`; mapped WSL paths included) or the whole guide
is refused. :func:`parse_guide` reports every problem as a short factual line (they go back to
the model so it can retry; no input is echoed beyond a cut of 40 characters).

**Anchors.** A note names lines of the file as it is when the guide arrives. The note is
shown on the first hunk of the diff whose new-side lines overlap that range
(:func:`annotate_file`). It is remembered two ways and shows **outdated** when either one
changes: the digest of the lines of its range, taken from the file when the guide arrived
(:func:`range_digest`, ``GuideNote.digest``), and the digest of the hunk's own content — the
removed and added lines — the first time the note found its hunk (:func:`hunk_digest`).
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from untitled3000.core.lines import split_lines
from untitled3000.core.paths import PathNotMappable, is_inside, path_key
from untitled3000.core.review.annotations import (
    MAX_NOTE,
    DiffFacts,
    HunkAnnotation,
    HunkFacts,
    Note,
    clean_text,
)

SCHEMA_VERSION = 1
#: the tool an agent calls to submit a guide (``services/review/guide_tool.py``)
TOOL_NAME = "submit_review_guide"

#: the snippet ``review.copy_agent_instructions`` puts on the clipboard for a project's
#: ``CLAUDE.md`` (the editor never edits that file itself)
AGENT_INSTRUCTIONS = (
    "## Review guide\n"
    "At the end of a turn that changed files, call the `submit_review_guide` tool once "
    "(MCP server `untitled3000`): a short summary of what changed and why, the files or "
    "line ranges to read first, short notes on specific lines, and what deserves extra "
    "attention. Paths are relative to the project folder. Skip it when nothing changed.\n"
    "\n"
    "## Review questions\n"
    'When a prompt says "Review question <id>", answer it by calling the '
    "`answer_review_question` tool (same MCP server) with that `question_id` and a short "
    "plain-text answer, and say it in the terminal as well. Never call it otherwise.\n"
)

#: caps (UTF-16 code units for texts, like the annotation channel; counts for lists)
MAX_SUMMARY = 2000
MAX_WHY = 200
MAX_ATTENTION_TEXT = 300
MAX_ORDER = 30
MAX_NOTES = 60
MAX_ATTENTION = 10
#: the longest note text taken (the channel's own cap, :data:`MAX_NOTE`, minus the prefix)
MAX_NOTE_TEXT = MAX_NOTE - 100
#: the longest path string accepted
MAX_PATH = 1024
#: the highest line number accepted
MAX_LINE = 10_000_000
#: the most characters of all texts and paths of one guide together
MAX_GUIDE_CHARS = 200_000
#: errors reported at once (the rest is counted)
MAX_ERRORS = 8
#: longest piece of input an error line quotes
_QUOTE = 40

_TURN = re.compile(r"[A-Za-z0-9_.:-]{1,64}")


class GuideError(ValueError):
    """A guide that cannot be taken. ``errors``: short factual lines for the model."""

    def __init__(self, errors: Sequence[str]) -> None:
        self.errors = tuple(errors)
        super().__init__("; ".join(self.errors))


@dataclass(frozen=True, slots=True)
class OrderItem:
    """A place to read: ``path`` is the editor's absolute path, ``rel`` the project-relative
    one (``/``); ``start`` / ``end``: lines (None: the whole file); ``why``: a short reason."""

    path: str
    rel: str
    start: int | None = None
    end: int | None = None
    why: str = ""


@dataclass(frozen=True, slots=True)
class GuideNote:
    """A note on lines ``start``-``end`` (1-based, inclusive) of a file. ``digest``: of those
    lines when the guide arrived (None: the file could not be read)."""

    path: str
    rel: str
    start: int
    end: int
    text: str
    digest: str | None = None


@dataclass(frozen=True, slots=True)
class Guide:
    summary: str
    order: tuple[OrderItem, ...] = ()
    notes: tuple[GuideNote, ...] = ()
    attention: tuple[str, ...] = ()
    turn: str | None = None

    def size(self) -> int:
        """Characters held (texts and paths; the store's budget counts them)."""
        return (
            len(self.summary)
            + sum(len(o.path) + len(o.rel) + len(o.why) for o in self.order)
            + sum(len(n.path) + len(n.rel) + len(n.text) for n in self.notes)
            + sum(len(a) for a in self.attention)
        )

    def files(self) -> frozenset[str]:
        """:func:`~untitled3000.core.paths.path_key` of every file the guide names."""
        return frozenset(path_key(x.path) for x in (*self.order, *self.notes))


# -- paths -------------------------------------------------------------------------------------
def resolve_path(
    raw: object,
    root: Path,
    to_host: Callable[..., Path],
    cwd: str | None = None,
) -> tuple[Path, str]:
    """``(editor path, project-relative path with "/")`` of ``raw`` — a path as the agent
    writes it: relative to the project, or absolute in its own environment (``to_host``:
    ``PathMapper.to_host``; ``cwd``: the project root as the agent sees it). Raises
    ``ValueError`` (a short text) for anything that is not a plain path inside ``root``:
    not a string, empty, too long, a NUL, ``..`` that leaves the project, another drive, a
    network share, another WSL distribution. Lexical only: no file system access."""
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("path must be a non-empty string")
    if len(raw) > MAX_PATH:
        raise ValueError("path is too long")
    if "\0" in raw:
        raise ValueError("path has a NUL character")
    try:
        host = to_host(raw.strip(), cwd=cwd)
    except PathNotMappable:
        raise ValueError("path is outside the project") from None
    except ValueError, OSError:
        raise ValueError("path is not valid") from None
    if not is_inside(host, root):
        raise ValueError("path is outside the project")
    try:
        rel = Path(host).relative_to(root).as_posix()
    except ValueError:  # same folder, other spelling (case, a mapped path)
        rel = _rel_by_key(host, root)
    if rel in ("", "."):
        raise ValueError("path is the project folder itself, not a file")
    return Path(host), rel


def _rel_by_key(host: Path, root: Path) -> str:
    n = len(path_key(root).rstrip("\\/"))
    return path_key(host)[n:].lstrip("\\/").replace("\\", "/") if n else ""


# -- validation --------------------------------------------------------------------------------
def _quote(value: object) -> str:
    s = value if isinstance(value, str) else repr(value)
    s = clean_text(s, _QUOTE)
    return f" ({s!r})" if s else ""


def _line(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if 1 <= value <= MAX_LINE else None


def _seq(value: object, name: str, limit: int, errors: list[str]) -> list[Any]:
    if value is None:
        return []
    if not isinstance(value, list):
        errors.append(f"{name} must be a list")
        return []
    if len(value) > limit:
        errors.append(f"{name} has {len(value)} items, at most {limit} are taken")
        return []
    return value


def parse_guide(
    arguments: object,
    root: Path,
    to_host: Callable[..., Path],
    cwd: str | None = None,
) -> Guide:
    """The :class:`Guide` of the tool's ``arguments`` (schema v1, see the module docstring).
    Raises :class:`GuideError` with every problem found (up to :data:`MAX_ERRORS`): a guide
    is taken whole or not at all. ``root`` / ``to_host`` / ``cwd``: :func:`resolve_path`."""
    errors: list[str] = []
    if not isinstance(arguments, Mapping):
        raise GuideError(["arguments must be an object"])
    args: Mapping[str, Any] = arguments

    summary = ""
    if not isinstance(args.get("summary"), str):
        errors.append("summary is required and must be a string")
    else:
        summary = clean_text(args["summary"], MAX_SUMMARY, multiline=True)
        if not summary:
            errors.append("summary must not be empty")

    def where(item: Any, name: str) -> tuple[Path, str] | None:
        try:
            return resolve_path(
                item.get("path") if isinstance(item, Mapping) else item, root, to_host, cwd
            )
        except ValueError as e:
            raw = item.get("path") if isinstance(item, Mapping) else item
            errors.append(f"{name}.path{_quote(raw)}: {e}")
            return None

    order: list[OrderItem] = []
    for i, item in enumerate(_seq(args.get("order"), "order", MAX_ORDER, errors)):
        name = f"order[{i}]"
        if not isinstance(item, (str, Mapping)):
            errors.append(f"{name} must be an object or a path string")
            continue
        got = where(item, name)
        start = end = None
        why = ""
        if isinstance(item, Mapping):
            if item.get("start") is not None:
                start = _line(item["start"])
                if start is None:
                    errors.append(f"{name}.start must be an integer line number >= 1")
            if item.get("end") is not None:
                end = _line(item["end"])
                if end is None:
                    errors.append(f"{name}.end must be an integer line number >= 1")
            if start is None and end is not None:
                errors.append(f"{name}.end needs a start")
            elif start is not None and end is not None and end < start:
                errors.append(f"{name}.end is before start")
            why = clean_text(item.get("why"), MAX_WHY)
        if got is not None:
            order.append(OrderItem(str(got[0]), got[1], start, end or start, why))

    notes: list[GuideNote] = []
    for i, item in enumerate(_seq(args.get("notes"), "notes", MAX_NOTES, errors)):
        name = f"notes[{i}]"
        if not isinstance(item, Mapping):
            errors.append(f"{name} must be an object")
            continue
        got = where(item, name)
        start = _line(item.get("start"))
        end = start if item.get("end") is None else _line(item.get("end"))
        text = clean_text(item.get("text"), MAX_NOTE_TEXT, multiline=True)
        if start is None:
            errors.append(f"{name}.start is required: an integer line number >= 1")
        elif end is None:
            errors.append(f"{name}.end must be an integer line number >= 1")
        elif end < start:
            errors.append(f"{name}.end is before start")
        if not text:
            errors.append(f"{name}.text is required")
        if got is not None and start is not None and end is not None and end >= start and text:
            notes.append(GuideNote(str(got[0]), got[1], start, end, text))

    attention: list[str] = []
    for i, item in enumerate(_seq(args.get("attention"), "attention", MAX_ATTENTION, errors)):
        text = clean_text(item, MAX_ATTENTION_TEXT)
        if not isinstance(item, str):
            errors.append(f"attention[{i}] must be a string")
        elif text:
            attention.append(text)

    turn = args.get("turn")
    if turn is not None and not (isinstance(turn, str) and _TURN.fullmatch(turn)):
        errors.append("turn must be a checkpoint id (letters, digits, _ . : -)")
        turn = None

    total = (
        len(summary)
        + sum(len(o.rel) + len(o.why) for o in order)
        + sum(len(n.rel) + len(n.text) for n in notes)
        + sum(len(a) for a in attention)
    )
    if total > MAX_GUIDE_CHARS:
        errors.append(f"the guide is too large ({total} characters, at most {MAX_GUIDE_CHARS})")
    if errors:
        more = len(errors) - MAX_ERRORS
        shown = errors[:MAX_ERRORS] + ([f"... and {more} more"] if more > 0 else [])
        raise GuideError(shown)
    return Guide(summary, tuple(order), tuple(notes), tuple(attention), turn)


# -- anchors -----------------------------------------------------------------------------------
def _digest(lines: Iterable[str]) -> str:
    h = hashlib.blake2b(digest_size=12)
    for line in lines:
        h.update(line.encode("utf-8", "surrogatepass"))
        h.update(b"\n")
    return h.hexdigest()


def range_digest(text: str, start: int, end: int) -> str:
    """A digest of lines ``start``-``end`` (1-based, inclusive) of ``text``, counted by the
    editor's rule (``core.lines``), as the hunks' line numbers are."""
    return _digest(split_lines(text)[start - 1 : end])


def hunk_digest(hunk: HunkFacts) -> str:
    """A digest of a hunk's content: its removed and its added lines."""
    return _digest((*hunk.removed, "\0", *hunk.added))


def with_digests(guide: Guide, texts: Mapping[str, str | None]) -> Guide:
    """``guide`` with every note's range digest taken from ``texts`` (``path_key`` → the
    file's text now; a missing or None text leaves the digest unset)."""
    notes = []
    for n in guide.notes:
        text = texts.get(path_key(n.path))
        digest = range_digest(text, n.start, n.end) if text is not None else None
        notes.append(replace(n, digest=digest))
    return replace(guide, notes=tuple(notes))


def hunk_for(note: GuideNote, facts: DiffFacts) -> HunkFacts | None:
    """The first hunk whose new-side lines overlap the note's range (None: none does)."""
    for h in facts.hunks:
        if h.new_lines is not None and h.new_lines[0] <= note.end and note.start <= h.new_lines[1]:
            return h
    return None


def annotate_file(
    notes: Sequence[tuple[int, GuideNote]],
    anchors: Mapping[int, str],
    facts: DiffFacts,
) -> tuple[list[HunkAnnotation], dict[int, str]]:
    """The annotations of ``facts``' hunks for the guide ``notes`` of this file — ``(key,
    note)`` pairs, the key identifying the note to the caller — and the hunk digests to
    remember (``key`` → digest; ``anchors``: the ones remembered so far). A note shows
    **outdated** when the lines of its range differ from when the guide arrived or its
    hunk's content differs from the one remembered. A note whose lines no hunk touches is not
    shown."""
    per_hunk: dict[int, list[Note]] = {}
    remember: dict[int, str] = {}
    for key, note in notes:
        hunk = hunk_for(note, facts)
        if hunk is None:
            continue
        now = hunk_digest(hunk)
        old = anchors.get(key)
        outdated = old is not None and old != now
        if note.digest is not None and facts.new_text is not None:
            outdated = outdated or range_digest(facts.new_text, note.start, note.end) != note.digest
        if old is None and not outdated:
            remember[key] = now
        lines = f"Line {note.start}" if note.end == note.start else f"Lines {note.start}-{note.end}"
        per_hunk.setdefault(hunk.index, []).append(Note(f"{lines}: {note.text}", "agent", outdated))
    return [HunkAnnotation(hunk=i, notes=tuple(ns)) for i, ns in sorted(per_hunk.items())], remember


# -- the tour ----------------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class TourStep:
    """One stop of the tour: ``path`` (the editor's), ``rel`` for display, ``line`` to
    reveal (None: the top), ``text``: what to look at."""

    path: str
    rel: str
    line: int | None
    text: str


def tour_steps(guide: Guide) -> tuple[TourStep, ...]:
    """The guide's ``order`` as tour steps."""
    return tuple(TourStep(x.path, x.rel, x.start, x.why) for x in guide.order)


def tour_wire(guide: Guide, current: int | None) -> dict[str, Any]:
    """The Agent changes page's form of the guide (message ``state``, field ``tour``)."""
    return {
        "summary": guide.summary,
        "attention": list(guide.attention),
        "steps": [{"rel": s.rel, "line": s.line, "text": s.text} for s in tour_steps(guide)],
        "current": current,
    }
