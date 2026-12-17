"""Review assist commands: the reviewed state of the hunks of the active diff tab
(``docs/user/review-assist.md``). They act on the hunk at the diff's cursor — the same
function the hunk header's *Mark reviewed* button runs (``ui/diffview/reviewed.py``)."""

from __future__ import annotations

from typing import Any

from untitled3000.core.commands import CommandContext, CommandSet

commands = CommandSet(owner="builtin")


def _tab(ctx: CommandContext) -> Any:  # ui.diffview.tab.DiffTab | None
    from untitled3000.ui import diffview

    return diffview.active_tab(ctx.window)


def _has_diff(ctx: CommandContext) -> bool:
    tab = _tab(ctx)
    return tab is not None and getattr(tab.controller, "annotations", None) is not None


@commands.command("review.mark_hunk", title="Review: Mark Hunk Reviewed", is_enabled=_has_diff)
def mark_hunk(ctx: CommandContext) -> None:
    """Mark the hunk at the cursor of the active diff tab as reviewed. The mark follows the
    hunk's content (not its place): it shows in every diff of the same change, and a hunk
    whose changed lines differ is unreviewed again."""
    from untitled3000.ui.diffview import reviewed

    reviewed.mark_hunk(_tab(ctx), True)


@commands.command("review.unmark_hunk", title="Review: Mark Hunk Unreviewed", is_enabled=_has_diff)
def unmark_hunk(ctx: CommandContext) -> None:
    """Take the reviewed mark off the hunk at the cursor of the active diff tab."""
    from untitled3000.ui.diffview import reviewed

    reviewed.mark_hunk(_tab(ctx), False)


@commands.command("review.mark_file", title="Review: Mark File Reviewed", is_enabled=_has_diff)
def mark_file(ctx: CommandContext) -> None:
    """Mark every hunk of the active diff tab's file as reviewed."""
    from untitled3000.ui.diffview import reviewed

    reviewed.mark_file(_tab(ctx), True)


@commands.command("review.clear_file", title="Review: Clear File Review", is_enabled=_has_diff)
def clear_file(ctx: CommandContext) -> None:
    """Take the reviewed mark off every hunk of the active diff tab's file."""
    from untitled3000.ui.diffview import reviewed

    reviewed.mark_file(_tab(ctx), False)


@commands.command(
    "review.next_unreviewed", title="Review: Next Unreviewed Hunk", is_enabled=_has_diff
)
def next_unreviewed(ctx: CommandContext) -> None:
    """Move the active diff tab's cursor to the next hunk not marked reviewed (wraps round;
    the status bar says which one). Clicking the "N/M reviewed" status field does the same."""
    from untitled3000.ui.diffview import reviewed

    reviewed.goto_unreviewed(_tab(ctx), 1)


@commands.command(
    "review.prev_unreviewed", title="Review: Previous Unreviewed Hunk", is_enabled=_has_diff
)
def prev_unreviewed(ctx: CommandContext) -> None:
    """Move the active diff tab's cursor to the previous hunk not marked reviewed."""
    from untitled3000.ui.diffview import reviewed

    reviewed.goto_unreviewed(_tab(ctx), -1)


def _can_ask(ctx: CommandContext) -> bool:
    from untitled3000.ui.bridge.presence import claude_shown

    return _has_diff(ctx) and claude_shown(ctx.window)


@commands.command(
    "review.ask_agent", title="Review: Ask the Agent About This Hunk", is_enabled=_can_ask
)
def ask_agent(ctx: CommandContext) -> None:
    """Ask the project's Claude Code about the hunk at the cursor of the active diff tab (the
    hunk's *Ask the agent* button does the same). The prompt box opens prefilled with the file
    and lines of the hunk and a question id; type the question and press Enter. The agent
    answers in the terminal and, through its `answer_review_question` tool, as a note next to
    the hunk (marked as the agent's, local only). Until then the hunk shows "Asked"; an
    agent that never calls the tool leaves the answer in the terminal only. Needs
    `review.agent_guide` and a Claude Code started by the editor's terminal."""
    from untitled3000.ui.diffview import ask

    ask.ask_cursor_hunk(ctx.window, _tab(ctx))


def _has_threads(ctx: CommandContext) -> bool:
    tab = _tab(ctx)
    return tab is not None and getattr(tab, "threads", None) is not None


@commands.command(
    "review.comment_lines",
    title="Review: Comment on Lines with the Agent…",
    is_enabled=_has_threads,
)
def comment_lines(ctx: CommandContext) -> None:
    """Start a review thread on the selected lines (else the cursor line) of the active agent
    diff tab: type the comment, then the prompt box opens with the thread id, the lines and
    your text; when it is sent to Claude Code the thread appears in the diff and the agent
    replies in it through its `reply_review_thread` tool. Needs `review.agent_guide` and a
    Claude Code started by the editor's terminal."""
    _tab(ctx).threads.comment_selection()


@commands.command(
    "review.show_threads", title="Review: Show Review Threads", is_enabled=_has_threads
)
def show_threads(ctx: CommandContext) -> None:
    """List the review threads of the active agent diff tab (open ones first, with their
    last message) and jump to the chosen one."""
    from untitled3000.ui.diffview import threads_cmds

    threads_cmds.show_threads(ctx.window, _tab(ctx))


@commands.command(
    "review.copy_thread_markdown",
    title="Review: Copy Thread as Markdown",
    is_enabled=_has_threads,
)
def copy_thread_markdown(ctx: CommandContext) -> None:
    """Copy a review thread of the active agent diff tab (you pick it from a list) as
    Markdown: the lines it is about and every message, ready for a merge request comment or a
    commit message. Nothing is posted anywhere."""
    from untitled3000.ui.diffview import threads_cmds

    threads_cmds.copy_thread(ctx.window, _tab(ctx))


@commands.command("review.next_thread", title="Review: Next Review Thread", is_enabled=_has_threads)
def next_thread(ctx: CommandContext) -> None:
    """Move the cursor of the active agent diff tab to the next open review thread (wraps
    round; the status bar says which one)."""
    from untitled3000.ui.diffview import threads_cmds

    threads_cmds.goto_thread(ctx.window, _tab(ctx), 1)


@commands.command(
    "review.previous_thread", title="Review: Previous Review Thread", is_enabled=_has_threads
)
def previous_thread(ctx: CommandContext) -> None:
    """Move the cursor of the active agent diff tab to the previous open review thread."""
    from untitled3000.ui.diffview import threads_cmds

    threads_cmds.goto_thread(ctx.window, _tab(ctx), -1)
