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
