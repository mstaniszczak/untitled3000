"""The tool an agent calls to hand the editor its review guide (no wx, no transport).

Transport-neutral: :func:`definition` is the tool as MCP (and similar protocols) describe
one — name, description, JSON input schema — and :func:`handle` takes the call's arguments
and a :class:`GuideContext` and answers a :class:`ToolResult`. The HTTP endpoint of Claude
Code terminals (``services/claude_bridge/mcp_http.py``) is one transport; another agent can
register the same tool on its own.

The description says *when* to call it: MCP tools are deferred in Claude Code and found
through a search, so the text has to match what the model is looking for. The answer is short
and factual (it goes into the model's context): ``Review guide received: N notes on M
files.`` or the validation errors, so the model can correct the call.

``handle`` runs on the ``AsyncRuntime``'s loop. It reads the files its notes name (a size
cap; only inside the project) to anchor the notes (``core/review/guide.py``), keeps the guide
in the :class:`~untitled3000.services.review.guides.GuideStore` and tells the caller
(``GuideContext.received``).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Collection
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from untitled3000.core.paths import is_inside, path_key
from untitled3000.core.review import guide as G
from untitled3000.services.review.guides import GuideStore, StoredGuide

log = logging.getLogger(__name__)

TOOL_NAME = G.TOOL_NAME
#: the largest file read to anchor the notes (a bigger one is anchored by its hunk only)
MAX_READ_BYTES = 4 * 1024 * 1024

DESCRIPTION = (
    "Hand the person who reviews your work a guide to it. Call this at the end of a turn "
    "that changed files, once, after the last edit and before your final answer: a summary "
    "of what changed and why, the files or line ranges to read first (in order), short notes "
    "on specific lines (shown next to the changed hunks in the editor's diff view, marked as "
    "yours), and the things that deserve extra attention (risks, side effects, what you did "
    "not test). Paths are relative to the project folder; line numbers are those of the "
    "files as they are now. Skip it for a turn that changed nothing."
)

INPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "summary": {
            "type": "string",
            "description": "What changed and why, in a few sentences.",
        },
        "order": {
            "type": "array",
            "maxItems": G.MAX_ORDER,
            "description": "Where to start reading, in the order to read it.",
            "items": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "File, relative to the project."},
                    "start": {"type": "integer", "minimum": 1, "description": "First line."},
                    "end": {"type": "integer", "minimum": 1, "description": "Last line."},
                    "why": {"type": "string", "description": "Why to read it first (short)."},
                },
                "required": ["path"],
            },
        },
        "notes": {
            "type": "array",
            "maxItems": G.MAX_NOTES,
            "description": "Short notes on specific lines.",
            "items": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "File, relative to the project."},
                    "start": {"type": "integer", "minimum": 1, "description": "First line."},
                    "end": {"type": "integer", "minimum": 1, "description": "Last line."},
                    "text": {"type": "string", "description": "The note (a few sentences)."},
                },
                "required": ["path", "start", "text"],
            },
        },
        "attention": {
            "type": "array",
            "maxItems": G.MAX_ATTENTION,
            "description": "Risks and things the reviewer should check; one short line each.",
            "items": {"type": "string"},
        },
        "turn": {
            "type": "string",
            "description": "Id of the checkpoint this guide is for; leave it out.",
        },
    },
    "required": ["summary"],
}


def definition() -> dict[str, Any]:
    """The tool as MCP's ``tools/list`` describes it."""
    return {"name": TOOL_NAME, "description": DESCRIPTION, "inputSchema": INPUT_SCHEMA}


@dataclass(frozen=True, slots=True)
class ToolResult:
    """What the model is told. ``is_error``: the call did not take effect (it may retry)."""

    text: str
    is_error: bool = False


@dataclass(frozen=True, slots=True)
class GuideContext:
    """Where a call comes from and what it may touch. ``root``: the project folder (editor
    path); ``to_host`` / ``cwd``: map a path of the agent's environment to the editor's
    (``PathMapper.to_host``; ``cwd`` is ``root`` as the agent sees it); ``terminal``: the
    terminal id; ``turns(root)``: the ids of the project's checkpoints (None: no turn is
    known); ``received(stored)``: called after the guide was kept (any thread); ``scope``: the
    window (terminal ids are per window)."""

    root: Path
    to_host: Callable[..., Path]
    cwd: str
    terminal: str
    store: GuideStore
    turns: Callable[[Path], Awaitable[Collection[str]]] | None = None
    received: Callable[[StoredGuide], None] | None = None
    scope: str = ""


def read_text(path: Path, root: Path) -> str | None:
    """The text of ``path`` for anchoring (None: not readable, too big, or not really inside
    ``root`` — a link out of the project)."""
    try:
        real = path.resolve()
        if not is_inside(real, root.resolve()):
            return None
        with real.open("rb") as f:
            data = f.read(MAX_READ_BYTES + 1)
    except OSError:
        return None
    if len(data) > MAX_READ_BYTES:
        return None
    return data.decode("utf-8", errors="replace")


def _read_all(paths: list[Path], root: Path) -> dict[str, str | None]:
    return {path_key(p): read_text(p, root) for p in paths}


async def handle(arguments: object, ctx: GuideContext) -> ToolResult:
    """Take a guide: validate, anchor, keep, answer. Never raises for bad input."""
    try:
        guide = G.parse_guide(arguments, ctx.root, ctx.to_host, ctx.cwd)
    except G.GuideError as e:
        log.info("review guide of %s refused: %s", ctx.terminal, e)
        lines = "\n".join(f"- {x}" for x in e.errors)
        return ToolResult(
            f"Review guide refused, nothing was kept:\n{lines}\nFix these and call again.", True
        )
    note_files = sorted({n.path for n in guide.notes})
    if note_files:
        texts = await asyncio.to_thread(_read_all, [Path(p) for p in note_files], ctx.root)
        guide = G.with_digests(guide, texts)
    matched: str | None = None
    if guide.turn and ctx.turns is not None:
        try:
            if guide.turn in await ctx.turns(ctx.root):
                matched = guide.turn
        except Exception:
            log.exception("review guide: listing the checkpoints failed")
    stored = ctx.store.put(ctx.root, ctx.terminal, guide, turn=matched, scope=ctx.scope)
    if ctx.received is not None:
        try:
            ctx.received(stored)
        except Exception:
            log.exception("review guide: the receiver failed")
    files = len({n.path for n in guide.notes})
    n = len(guide.notes)
    log.info("review guide of %s kept: %d notes on %d files", ctx.terminal, n, files)
    noun = "note" if n == 1 else "notes"
    return ToolResult(
        f"Review guide received: {n} {noun} on {files} {'file' if files == 1 else 'files'}."
    )
