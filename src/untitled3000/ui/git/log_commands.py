"""Git Log commands (``git.show_log``, ``git.show_history``, ``git.copy_commit_hash``,
``view.toggle_git_log``); they act on ``frame.ext.get("git_log")``
(:class:`~untitled3000.ui.git.log_controller.GitLogController`)."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from untitled3000.core.commands import CommandContext, CommandSet

if TYPE_CHECKING:
    from untitled3000.ui.git.log_controller import GitLogController

COMMANDS = CommandSet(owner="builtin")


def _log(ctx: CommandContext) -> GitLogController:
    return ctx.window.ext.get("git_log")


def _path_of(ctx: CommandContext, path: str | None) -> Path | None:
    """The file or folder a command acts on: the ``path`` argument (the file tree's menu),
    the tab the menu was opened on, else the active tab's file."""
    if path:
        return Path(path)
    if ctx.target is not None:
        from untitled3000.ui.tab_ops import page_path

        return page_path(ctx.target)
    view = ctx.view
    return view.buffer.path if view is not None else None


@COMMANDS.command(
    "view.toggle_git_log",
    title="View: Toggle Git Log Pane",
    is_checked=lambda c: c.window.panes.is_shown("git_log"),
)
def toggle_git_log(ctx: CommandContext) -> None:
    """Show or hide the Git Log pane (dockable and floating like every pane). Showing it
    loads the history of the project's repository."""
    w = ctx.window
    if w.panes.is_shown("git_log"):
        w.panes.show("git_log", False)
        w.after_layout_change()
    else:
        _log(ctx).show()


@COMMANDS.command("git.show_log", title="Git: Show Log")
def show_log(ctx: CommandContext) -> None:
    """Open the Git Log pane: the commit graph of the repository of the active tab (else of
    the project) with the ref tree on the left, filters above the list and the details of
    the selected commit with its changed files on the right."""
    _log(ctx).show()


@COMMANDS.command("git.show_history", title="Git: Show History")
def show_history(ctx: CommandContext, path: str | None = None) -> None:
    """Open the Git Log pane narrowed to one file or folder (the active tab's, the tab or
    file-tree item the menu was opened on; `path`): only the commits that touched it. A
    single file is followed across renames. The path chip above the list removes the
    filter."""
    target = _path_of(ctx, path)
    if target is None:
        ctx.window.set_status_message("Git history: this tab has no file yet")
        return
    _log(ctx).show(target)


@COMMANDS.command("git.copy_commit_hash", title="Git: Copy Commit Hash")
def copy_commit_hash(ctx: CommandContext, oid: str | None = None, short: bool = False) -> None:
    """Copy the hash of a commit of the Git Log (the selected one when run from the menu or
    palette; `oid` names one; `short: true` copies the first 7 characters)."""
    log = _log(ctx)
    target = oid or log.selected
    if not target:
        ctx.window.set_status_message("Git Log: no commit selected")
        return
    log.copy_hash(target, short=short)
