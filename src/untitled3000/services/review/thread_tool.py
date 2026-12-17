"""The tool an agent calls to reply in a review thread (no wx, no transport).

Transport-neutral like :mod:`~untitled3000.services.review.ask_tool`: :func:`definition` is the
tool as MCP describes one, :func:`handle` takes the call's arguments and a
:class:`ThreadContext`. ``answer_review_question`` of C6.6 is served by the same code for the
ids of threads (``legacy=True``: its argument names ``question_id`` / ``answer``).

``handle`` is cheap (no I/O besides the store's queued save) and may run on any thread.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from untitled3000.core.review import threads as T
from untitled3000.services.review.guide_tool import ToolResult
from untitled3000.services.review.thread_store import ThreadRefused, ThreadStore

log = logging.getLogger(__name__)

TOOL_NAME = T.TOOL_NAME

DESCRIPTION = (
    "Reply in a review thread the person reviewing your work started in the editor's diff "
    "view. Call this only when their prompt names a review thread id (thread_id) and asks "
    "you to reply through this tool; pass that id and your reply (plain text, a few "
    "sentences: answer the question, or say what you changed and where). The reply appears "
    "in the same thread, marked as yours. You may reply up to three times to one prompt (for "
    "example: answer, fix the code, then say so). Optionally name another file and line range "
    "the reply is about (path relative to the project folder; line numbers as the file is "
    "now). You cannot resolve a thread; the person does that. Do not call it for anything else."
)

INPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "thread_id": {
            "type": "string",
            "maxLength": 32,
            "description": "The thread id the prompt carried.",
        },
        "text": {
            "type": "string",
            "description": "Your reply, in plain text (cut at about 3900 characters).",
        },
        "path": {
            "type": "string",
            "description": "File the reply is about, if any (project-relative).",
        },
        "start": {"type": "integer", "minimum": 1, "description": "First line (with path)."},
        "end": {"type": "integer", "minimum": 1, "description": "Last line."},
    },
    "required": ["thread_id", "text"],
}


def definition() -> dict[str, Any]:
    """The tool as MCP's ``tools/list`` describes it."""
    return {"name": TOOL_NAME, "description": DESCRIPTION, "inputSchema": INPUT_SCHEMA}


@dataclass(frozen=True, slots=True)
class ThreadContext:
    """Where a call comes from. ``root`` / ``to_host`` / ``cwd`` / ``terminal`` / ``scope``:
    as :class:`~untitled3000.services.review.ask_tool.AskContext`; ``replied(thread)``:
    called after the reply was kept (any thread)."""

    root: Path
    to_host: Callable[..., Path]
    cwd: str
    terminal: str
    store: ThreadStore
    scope: str = ""
    replied: Callable[[T.Thread], None] | None = None


def handle(arguments: object, ctx: ThreadContext, *, legacy: bool = False) -> ToolResult:
    """Take a reply: validate, keep, answer. Never raises for bad input."""
    keys = {"id_key": "question_id", "text_key": "answer"} if legacy else {}
    try:
        reply = T.parse_reply(arguments, ctx.root, ctx.to_host, ctx.cwd, **keys)
    except T.ReplyError as e:
        log.info("review reply of %s refused: %s", ctx.terminal, e)
        lines = "\n".join(f"- {x}" for x in e.errors)
        return ToolResult(
            f"Reply refused, nothing was kept:\n{lines}\nFix these and call again.", True
        )
    try:
        thread = ctx.store.reply(ctx.root, ctx.terminal, reply, scope=ctx.scope)
    except ThreadRefused as e:
        log.info("review reply of %s refused: %s", ctx.terminal, e)
        return ToolResult(str(e), True)
    if ctx.replied is not None:
        try:
            ctx.replied(thread)
        except Exception:
            log.exception("review reply: the receiver failed")
    log.info("review thread %s replied to by %s", thread.id, ctx.terminal)
    extra = f" It was shortened to {T.MAX_TEXT} characters." if reply.truncated else ""
    return ToolResult(f"Reply added to thread {thread.id}.{extra}")
