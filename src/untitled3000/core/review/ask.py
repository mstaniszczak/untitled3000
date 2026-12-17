r"""Ask the agent about a hunk: the prompt and the notes (pure, no wx, no I/O).

The reviewer clicks *Ask the agent* on a hunk of a diff tab (or runs ``review.ask_agent``); the
editor opens the prompt box prefilled with a **question id**, the file and the lines of the
hunk, and an instruction to answer through the tool ``answer_review_question``. Since 0.10.0 a
question is a **review thread** (``origin == "ask"``, ``core.review.threads``) kept in the same
store as the comments of an agent diff, created when the prompt went out; the agent's answer is
a message of that thread (``reply_review_thread`` and ``answer_review_question`` both add it).

On an agent diff the question shows as a thread; on any other diff this module turns the
questions of the file into **notes** on the hunk (:func:`annotate_threads`): "Asked ..." until
the agent answers, then the answer; a note is **outdated** when the lines no longer hold what
they held when the question was asked.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from untitled3000.core.review import guide as G
from untitled3000.core.review import threads as T
from untitled3000.core.review.annotations import (
    DiffFacts,
    HunkAction,
    HunkAnnotation,
    HunkFacts,
    Note,
)

SCHEMA_VERSION = 1
#: the older tool an agent calls to answer a question (served by ``services/review/thread_tool.py``)
TOOL_NAME = "answer_review_question"
#: provider id, the action it offers on every hunk, and where it sits in the merge
PROVIDER_ID = "ask"
ACTION_ID = "ask"
ACTION_LABEL = "Ask the agent"
RESOLVE_ID = "resolve"
RESOLVE_LABEL = "Resolve question"
ORDER = 50

#: the longest answer taken (the channel's note cap minus the prefix)
MAX_ANSWER = G.MAX_NOTE_TEXT
#: the note of a question nobody answered (yet)
PENDING_NOTE = "Asked — the answer will appear here; see the terminal"
ANSWER_PREFIX = "Answer: "

type Side = Literal["new", "old"]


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


def typed_question(prompt: str) -> str:
    """What the reviewer typed after the prefill's ``My question:``."""
    i = prompt.rfind("My question:")
    return prompt[i + len("My question:") :].strip() if i >= 0 else ""


# -- the notes ---------------------------------------------------------------------------------
def _hunk_in(facts: DiffFacts, side: Side, start: int, end: int) -> HunkFacts | None:
    for h in facts.hunks:
        lines = h.new_lines if side == "new" else h.old_lines
        if lines is not None and lines[0] <= end and start <= lines[1]:
            return h
    return None


def _lines(start: int, end: int | None) -> str:
    return str(start) if end is None or end == start else f"{start}-{end}"


def ask_action() -> HunkAction:
    return HunkAction(
        ACTION_ID,
        ACTION_LABEL,
        "Open the prompt box about this hunk: the agent answers through a tool and the "
        "answer shows here as a note",
    )


def resolve_action() -> HunkAction:
    return HunkAction(
        RESOLVE_ID,
        RESOLVE_LABEL,
        "The agent answered: mark the question resolved (its note goes away)",
    )


def answered_at(
    threads: Sequence[T.Thread], facts: DiffFacts, rel: str, hunk_index: int
) -> list[T.Thread]:
    """The answered, unresolved questions whose note sits on hunk ``hunk_index``."""
    out: list[T.Thread] = []
    for th in threads:
        if th.origin != "ask" or th.resolved or th.path != rel:
            continue
        if not any(m.author == "agent" for m in th.messages):
            continue
        p = T.PLACEMENTS.place(th, facts.new_text if th.side == "new" else facts.old_text)
        own = _hunk_in(facts, th.side, p.start, p.end)  # type: ignore[arg-type]
        if own is not None and own.index == hunk_index:
            out.append(th)
    return out


def _answer_text(thread: T.Thread) -> str:
    """The note of a question: the pending text, or the agent's newest message."""
    last = thread.messages[-1]
    if last.author != "agent":
        return PENDING_NOTE
    about = ""
    if last.about is not None:
        about = f" (about {last.about[0]}:{_lines(last.about[1], last.about[2])})"
    return f"Answer{about}: {last.text}"


def annotate_threads(
    threads: Sequence[T.Thread], facts: DiffFacts, rel: str
) -> list[HunkAnnotation]:
    """The annotations of ``facts``' hunks: the *Ask the agent* action on every hunk that
    changes a line, and a note per question (``origin == "ask"`` thread) about this file,
    oldest first. ``rel``: the file's project-relative path. The note sits at the hunk the
    question's lines belong to (``outdated`` when they changed); an answer that names other
    lines also shows, plainly, on the first hunk of this diff those lines touch. On an agent
    diff the questions are threads of the page, so no note is made there."""
    notes: dict[int, list[Note]] = {}
    if facts.kind != "agent":
        for th in threads:
            if th.origin != "ask" or th.resolved:
                continue
            p = T.PLACEMENTS.place(th, facts.new_text if th.side == "new" else facts.old_text)
            own = _hunk_in(facts, th.side, p.start, p.end) if th.path == rel else None  # type: ignore[arg-type]
            if own is not None:
                outdated = p.kind not in ("placed", "moved")
                notes.setdefault(own.index, []).append(Note(_answer_text(th), "agent", outdated))
            for m in th.messages:
                if m.author != "agent" or m.about is None or m.about[0] != rel:
                    continue
                alt = _hunk_in(facts, "new", m.about[1], m.about[2])
                if alt is not None and (own is None or alt.index != own.index):
                    notes.setdefault(alt.index, []).append(
                        Note(ANSWER_PREFIX + m.text, "agent", False)
                    )
    action = ask_action()
    out: list[HunkAnnotation] = []
    for h in facts.hunks:
        if hunk_span(h) is None:
            continue
        actions = (action,)
        if facts.kind != "agent" and answered_at(threads, facts, rel, h.index):
            actions = (action, resolve_action())
        out.append(
            HunkAnnotation(hunk=h.index, notes=tuple(notes.get(h.index, ())), actions=actions)
        )
    return out
