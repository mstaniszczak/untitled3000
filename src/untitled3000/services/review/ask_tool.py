"""The tool an agent calls to answer a reviewer's question about a hunk (no wx, no transport).

Transport-neutral, like :mod:`~untitled3000.services.review.guide_tool` (whose
:class:`~untitled3000.services.review.guide_tool.ToolResult` it answers with): :func:`definition`
is the tool as MCP describes one, :func:`handle` takes the call's arguments and an
:class:`AskContext`. The HTTP endpoint of Claude Code terminals
(``services/claude_bridge/mcp_http.py``) serves it next to ``submit_review_guide``.

The description says *when* to call it: only for a prompt that carries a question id. The
answer to the model is short and factual: ``Answer received for question q3fa81c.`` or what
was wrong, so the model can correct the call (an unknown id cannot be fixed: it is told to
answer in the terminal).

``handle`` is cheap (no I/O) and may run on any thread; it keeps the answer in the
:class:`~untitled3000.services.review.questions.QuestionStore` and tells the caller
(``AskContext.answered``).
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from untitled3000.core.review import ask as A
from untitled3000.services.review.guide_tool import ToolResult
from untitled3000.services.review.questions import QuestionRefused, QuestionStore

log = logging.getLogger(__name__)

TOOL_NAME = A.TOOL_NAME

DESCRIPTION = (
    "Answer a question the person reviewing your work asked about a changed hunk in the "
    "editor's diff view. Call this only when their prompt names a review question id "
    "(question_id) and asks you to answer through this tool; pass that id and your answer "
    "(plain text, a few sentences: what the change does and why). The answer then appears as a "
    "note next to the hunk, marked as yours. Optionally name another file and line range the "
    "answer is about (path relative to the project folder; line numbers as the file is now). "
    "Do not call it for anything else."
)

INPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "question_id": {
            "type": "string",
            "maxLength": 32,
            "description": "The question id the prompt carried.",
        },
        "answer": {
            "type": "string",
            "description": "Your answer, in plain text (cut at about 3900 characters).",
        },
        "path": {
            "type": "string",
            "description": "File the answer is about, if not the hunk's (project-relative).",
        },
        "start": {"type": "integer", "minimum": 1, "description": "First line (with path)."},
        "end": {"type": "integer", "minimum": 1, "description": "Last line."},
    },
    "required": ["question_id", "answer"],
}


def definition() -> dict[str, Any]:
    """The tool as MCP's ``tools/list`` describes it."""
    return {"name": TOOL_NAME, "description": DESCRIPTION, "inputSchema": INPUT_SCHEMA}


@dataclass(frozen=True, slots=True)
class AskContext:
    """Where a call comes from and what it may touch. ``root`` / ``to_host`` / ``cwd`` /
    ``terminal``: as :class:`~untitled3000.services.review.guide_tool.GuideContext`;
    ``scope``: the window (question ids are per window);
    ``answered(question)``: called after the answer was kept (any thread)."""

    root: Path
    to_host: Callable[..., Path]
    cwd: str
    terminal: str
    store: QuestionStore
    scope: str = ""
    answered: Callable[[A.Question], None] | None = None


def handle(arguments: object, ctx: AskContext) -> ToolResult:
    """Take an answer: validate, keep, answer. Never raises for bad input."""
    try:
        answer = A.parse_answer(arguments, ctx.root, ctx.to_host, ctx.cwd)
    except A.AnswerError as e:
        log.info("review answer of %s refused: %s", ctx.terminal, e)
        lines = "\n".join(f"- {x}" for x in e.errors)
        return ToolResult(
            f"Answer refused, nothing was kept:\n{lines}\nFix these and call again.", True
        )
    try:
        question = ctx.store.answer(ctx.root, ctx.terminal, answer, scope=ctx.scope)
    except QuestionRefused as e:
        log.info("review answer of %s refused: %s", ctx.terminal, e)
        return ToolResult(str(e), True)
    if ctx.answered is not None:
        try:
            ctx.answered(question)
        except Exception:
            log.exception("review answer: the receiver failed")
    log.info("review question %s of %s answered", question.id, ctx.terminal)
    extra = f" It was shortened to {A.MAX_ANSWER} characters." if answer.truncated else ""
    return ToolResult(f"Answer received for question {question.id}.{extra}")
