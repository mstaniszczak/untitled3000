r"""Ask the agent about a hunk: the question, the answer, the notes (pure, no wx, no I/O).

The reviewer clicks *Ask the agent* on a hunk of a diff tab (or runs ``review.ask_agent``); the
editor opens the prompt box prefilled with a **question id**, the file and the lines of the
hunk, and an instruction to answer through the tool ``answer_review_question``
(``services/review/ask_tool.py``). The question is kept in memory (:class:`Question`,
``services/review/questions.py``) until the agent answers or it expires:

.. code-block:: json

    {
      "question_id": "q3fa81c",
      "answer": "The retry is capped at three attempts because ...",
      "path": "src/app.py", "start": 22, "end": 25
    }

* ``question_id`` (required): the id the prompt carried;
* ``answer`` (required): plain text, at most :data:`MAX_ANSWER` UTF-16 code units (longer is cut);
* ``path`` / ``start`` / ``end`` (optional, all or ``path`` + ``start`` only): the lines the
  answer is about, when they are not the hunk's own (the note then goes to the first hunk
  that overlaps them).

**Schema v1 is a contract** (``docs/dev/review-assist.md``). Everything in a call is
**untrusted** text from a process the user's agent drives: it is cleaned
(:func:`~untitled3000.core.review.annotations.clean_text`) and cut, and a ``path`` must
resolve **inside the project** (:func:`~untitled3000.core.review.guide.resolve_path`, mapped
WSL paths included) or the call is refused with short errors the model can read.

**Anchors.** A question remembers the digest of its hunk's content when it was asked
(:func:`~untitled3000.core.review.guide.hunk_digest`); its note — "Asked …" first, the answer
later — shows **outdated** when the hunk's removed + added lines differ from that. An answer
that names its own lines remembers the digest of the hunk it first appears on instead.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from untitled3000.core.paths import path_key
from untitled3000.core.review import guide as G
from untitled3000.core.review.annotations import (
    DiffFacts,
    HunkAction,
    HunkAnnotation,
    HunkFacts,
    Note,
    clean_text,
    cut,
)

SCHEMA_VERSION = 1
#: the tool an agent calls to answer a question (``services/review/ask_tool.py``)
TOOL_NAME = "answer_review_question"
#: provider id, the action it offers on every hunk, and where it sits in the merge
PROVIDER_ID = "ask"
ACTION_ID = "ask"
ACTION_LABEL = "Ask the agent"
ORDER = 50

#: the longest answer taken (the channel's note cap minus the prefix)
MAX_ANSWER = G.MAX_NOTE_TEXT
#: errors reported at once
MAX_ERRORS = 8
#: the note of a question nobody answered (yet)
PENDING_NOTE = "Asked — the answer will appear here; see the terminal"
ANSWER_PREFIX = "Answer: "

type Side = Literal["new", "old"]

_ID = re.compile(r"[A-Za-z0-9_.:-]{1,32}")


class AnswerError(ValueError):
    """A call that cannot be taken. ``errors``: short factual lines for the model."""

    def __init__(self, errors: Sequence[str]) -> None:
        self.errors = tuple(errors)
        super().__init__("; ".join(self.errors))


@dataclass(frozen=True, slots=True)
class Answer:
    """A validated call. ``path`` (the editor's) / ``rel`` / ``start`` / ``end``: where the
    answer says it belongs (all None: at the question's own hunk)."""

    question_id: str
    text: str
    path: str | None = None
    rel: str | None = None
    start: int | None = None
    end: int | None = None
    truncated: bool = False


@dataclass(eq=False, slots=True)
class Question:
    """A question asked about a hunk. ``path``: :func:`~untitled3000.core.paths.path_key` of
    the file; ``rel``: for display; ``side`` / ``start`` / ``end``: the changed lines of the
    hunk (the new side, the old side for a pure deletion; 1-based, inclusive); ``digest``:
    of the hunk's content (None: not seen yet); ``asked`` / ``answered``: monotonic seconds."""

    id: str
    terminal: str
    root: str
    path: str
    rel: str
    side: Side
    start: int
    end: int
    digest: str | None
    asked: float
    answer: str | None = None
    answered: float | None = None
    #: the window the question was asked in (terminal ids are per window)
    scope: str = ""
    #: where the answer says it belongs, when it named a file and lines (``alt_digest``: the
    #: hunk there when first seen); the question's own hunk stays its anchor
    alt_path: str | None = None
    alt_rel: str | None = None
    alt_start: int | None = None
    alt_end: int | None = None
    alt_digest: str | None = None


# -- what the editor asks ----------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class HunkSpan:
    """The changed lines of a hunk: ``side`` ``new`` (its added lines) or, for a pure
    deletion, ``old`` (its removed lines)."""

    side: Side
    start: int
    end: int

    @property
    def lines(self) -> str:
        return str(self.start) if self.start == self.end else f"{self.start}-{self.end}"


def hunk_span(hunk: HunkFacts) -> HunkSpan | None:
    """Which lines a question about ``hunk`` names (None: the hunk changes no line)."""
    if hunk.added_at:
        return HunkSpan("new", min(hunk.added_at), max(hunk.added_at))
    if hunk.removed_at:
        return HunkSpan("old", min(hunk.removed_at), max(hunk.removed_at))
    return None


def prompt_text(question_id: str, rel: str, span: HunkSpan) -> str:
    """What the prompt box starts with; the reviewer types the question after it."""
    where = (
        f"{rel} lines {span.lines}"
        if span.side == "new"
        else f"{rel}, where lines {span.lines} of the old version were removed"
    )
    return (
        f"Review question {question_id} about a change in {where}. Answer it with the "
        f"`{TOOL_NAME}` tool (question_id: {question_id}) so the answer shows next to the "
        "hunk in the editor's diff view, and say it here briefly as well. My question: "
    )


# -- validation --------------------------------------------------------------------------------
def _line(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if 1 <= value <= G.MAX_LINE else None


def valid_id(value: object) -> bool:
    return isinstance(value, str) and _ID.fullmatch(value) is not None


def _quote(value: object) -> str:
    s = clean_text(value if isinstance(value, str) else repr(value), 40)
    return f" ({s!r})" if s else ""


def parse_answer(
    arguments: object,
    root: Path,
    to_host: Callable[..., Path],
    cwd: str | None = None,
) -> Answer:
    """The :class:`Answer` of the tool's ``arguments`` (see the module docstring). Raises
    :class:`AnswerError` with every problem found (up to :data:`MAX_ERRORS`)."""
    errors: list[str] = []
    if not isinstance(arguments, Mapping):
        raise AnswerError(["arguments must be an object"])
    args: Mapping[str, Any] = arguments

    qid = args.get("question_id")
    if not isinstance(qid, str) or not qid.strip():
        errors.append("question_id is required: the id the question's prompt carried")
        qid = ""
    else:
        qid = qid.strip()
        if not valid_id(qid):
            errors.append("question_id is not a question id (letters, digits, _ . : -)")

    text = ""
    truncated = False
    if not isinstance(args.get("answer"), str):
        errors.append("answer is required and must be a string")
    else:
        full = clean_text(args["answer"], 10_000_000, multiline=True).strip()
        text = cut(full, MAX_ANSWER)
        truncated = text != full
        if not full:
            errors.append("answer must not be empty")

    path: Path | None = None
    rel: str | None = None
    start = end = None
    raw_path = args.get("path")
    if raw_path is not None:
        try:
            path, rel = G.resolve_path(raw_path, root, to_host, cwd)
        except ValueError as e:
            errors.append(f"path{_quote(raw_path)}: {e}")
        start = _line(args.get("start"))
        if start is None:
            errors.append("start is required with a path: an integer line number >= 1")
        elif args.get("end") is None:
            end = start
        else:
            end = _line(args.get("end"))
            if end is None:
                errors.append("end must be an integer line number >= 1")
            elif end < start:
                errors.append("end is before start")
    elif args.get("start") is not None or args.get("end") is not None:
        errors.append("start and end need a path")

    if errors:
        more = len(errors) - MAX_ERRORS
        shown = errors[:MAX_ERRORS] + ([f"... and {more} more"] if more > 0 else [])
        raise AnswerError(shown)
    return Answer(
        qid,
        text,
        str(path) if path is not None else None,
        rel,
        start,
        end,
        truncated,
    )


# -- the notes ---------------------------------------------------------------------------------
def _hunk_in(facts: DiffFacts, side: Side, start: int, end: int) -> HunkFacts | None:
    for h in facts.hunks:
        lines = h.new_lines if side == "new" else h.old_lines
        if lines is not None and lines[0] <= end and start <= lines[1]:
            return h
    return None


def hunk_of(q: Question, facts: DiffFacts) -> HunkFacts | None:
    """The first hunk the question's lines belong to (new side: the lines its new side
    covers; old side: the old lines). None: no hunk touches them any more."""
    return _hunk_in(facts, q.side, q.start, q.end)


def alt_hunk_of(q: Question, facts: DiffFacts) -> HunkFacts | None:
    """The first hunk the lines the answer named belong to (None: it named none, or none
    of this diff's hunks touches them)."""
    if q.alt_start is None or q.alt_end is None:
        return None
    return _hunk_in(facts, "new", q.alt_start, q.alt_end)


def _lines(start: int, end: int | None) -> str:
    return str(start) if end is None or end == start else f"{start}-{end}"


def ask_action() -> HunkAction:
    return HunkAction(
        ACTION_ID,
        ACTION_LABEL,
        "Open the prompt box about this hunk: the agent answers through a tool and the "
        "answer shows here as a note",
    )


def annotate_file(
    questions: Sequence[Question], facts: DiffFacts
) -> tuple[list[HunkAnnotation], dict[tuple[str, bool], str]]:
    """The annotations of ``facts``' hunks: the *Ask the agent* action on every hunk that
    changes a line, and a note per question about this file (pending or answered, oldest
    first), ``outdated`` when the hunk's content differs from the remembered digest.

    The note always sits at the question's own hunk, so an accepted answer never shows
    nowhere; an answer that named other lines also shows (without the suffix) on the first
    hunk of this diff those lines touch, when there is one. Also the digests to remember:
    ``(question id, alt)`` -> digest for the ones that had none."""
    key = path_key(facts.worktree) if facts.worktree is not None else ""
    notes: dict[int, list[Note]] = {}
    remember: dict[tuple[str, bool], str] = {}
    for q in questions:
        own = hunk_of(q, facts) if q.path == key else None
        if own is not None:
            now = G.hunk_digest(own)
            if q.digest is None:
                remember[(q.id, False)] = now
            if q.answer is None:
                text = PENDING_NOTE
            else:
                about = ""
                if q.alt_start is not None and q.alt_rel:
                    about = f" (about {q.alt_rel}:{_lines(q.alt_start, q.alt_end)})"
                text = f"Answer{about}: {q.answer}"
            outdated = q.digest is not None and q.digest != now
            notes.setdefault(own.index, []).append(Note(text, "agent", outdated))
        if q.answer is not None and q.alt_path == key:
            alt = alt_hunk_of(q, facts)
            if alt is not None and (own is None or alt.index != own.index):
                now = G.hunk_digest(alt)
                if q.alt_digest is None:
                    remember[(q.id, True)] = now
                outdated = q.alt_digest is not None and q.alt_digest != now
                notes.setdefault(alt.index, []).append(
                    Note(ANSWER_PREFIX + q.answer, "agent", outdated)
                )
    action = ask_action()
    out: list[HunkAnnotation] = []
    for h in facts.hunks:
        if hunk_span(h) is None:
            continue
        mine = tuple(notes.get(h.index, ()))
        out.append(HunkAnnotation(hunk=h.index, notes=mine, actions=(action,)))
    return out, remember
