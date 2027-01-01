"""Git Log commands (``git.show_log``, ``git.show_history``, ``git.copy_commit_hash``,
``view.toggle_git_log``, the commit actions: ``git.checkout_commit``, ``git.create_branch_at``,
``git.create_tag_at``, ``git.cherry_pick``, ``git.revert_commit``, ``git.reset_to_commit``,
``git.compare_with_local`` and ``git.cherry_pick_continue`` / ``_abort``,
``git.revert_continue`` / ``_abort``); they act on ``frame.ext.get("git_log")``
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


@COMMANDS.command("git.toggle_favorite_ref", title="Git: Toggle Favourite Branch or Tag")
def toggle_favorite_ref(ctx: CommandContext, ref: str | None = None) -> None:
    """Star or unstar a branch or tag of the Git Log's ref tree (the one selected there; `ref`
    names one by its full name, e.g. `refs/heads/main`). Favourites are listed in a group at
    the top of the ref tree and remembered per project (in the user data folder, never in
    the project's files)."""
    _log(ctx).toggle_favorite(ref)


# -- commit actions (the Git Log's context menu) ------------------------------------------------
def _has_commit(ctx: CommandContext) -> bool:
    """A commit is selected in the Git Log (the commit actions' default target)."""
    w = ctx.window
    return w.ext.has("git_log") and w.ext.get("git_log").selected is not None


def _list_has_rows(ctx: CommandContext) -> bool:
    w = ctx.window
    return w.ext.has("git_log") and w.ext.get("git_log").pane.built


@COMMANDS.command(
    "git.log_select_next", title="Git Log: Next Commit", is_enabled=_list_has_rows
)  # fmt: skip
def log_select_next(ctx: CommandContext) -> None:
    """Select the next (older) commit in the Git Log list, like the Down key. Bound to `j`
    while the list has the focus."""
    _log(ctx).pane.list.move(1)


@COMMANDS.command(
    "git.log_select_previous", title="Git Log: Previous Commit", is_enabled=_list_has_rows
)  # fmt: skip
def log_select_previous(ctx: CommandContext) -> None:
    """Select the previous (newer) commit in the Git Log list, like the Up key. Bound to `k`
    while the list has the focus."""
    _log(ctx).pane.list.move(-1)


@COMMANDS.command("git.log_open_diff", title="Git Log: Open Diff of Commit", is_enabled=_has_commit)
def log_open_diff(ctx: CommandContext) -> None:
    """Open the DIFF tab of the first changed file of the selected commit of the Git Log (a
    merge against its first parent). Bound to Enter while the list has the focus; the other
    files are in the details, a click on one opens it. On the "Load more" row it reads on
    instead."""
    _log(ctx).pane.activate_selected()


def _operation(ctx: CommandContext) -> str | None:
    from untitled3000.ui.git.log_actions import operation_of

    if not ctx.window.ext.has("git_log"):
        return None
    return operation_of(_log(ctx).state)


@COMMANDS.command("git.checkout_commit", title="Git: Checkout Commit\u2026", is_enabled=_has_commit)
def checkout_commit(ctx: CommandContext, oid: str | None = None) -> None:
    """Check out a commit of the Git Log (the selected one; `oid` names one). When a branch
    points at it you choose between switching to that branch and a detached HEAD. A working
    tree that git cannot switch with is left alone and git's message is shown."""
    _log(ctx).actions.checkout(oid)


@COMMANDS.command(
    "git.create_branch_at", title="Git: New Branch at Commit\u2026", is_enabled=_has_commit
)
def create_branch_at(ctx: CommandContext, oid: str | None = None) -> None:
    """Create a branch at a commit of the Git Log (the selected one; `oid` names one); asks
    for the name. It is not checked out: Checkout\u2026 switches to it."""
    _log(ctx).actions.new_branch(oid)


@COMMANDS.command("git.create_tag_at", title="Git: New Tag at Commit\u2026", is_enabled=_has_commit)
def create_tag_at(ctx: CommandContext, oid: str | None = None) -> None:
    """Tag a commit of the Git Log (the selected one; `oid` names one): asks for the name
    (checked like git does) and an optional message, which makes the tag annotated."""
    _log(ctx).actions.new_tag(oid)


@COMMANDS.command("git.cherry_pick", title="Git: Cherry-Pick Commit", is_enabled=_has_commit)
def cherry_pick(ctx: CommandContext, oid: str | None = None) -> None:
    """Apply the change of a commit of the Git Log (the selected one; `oid` names one) on the
    current branch as a new commit. A merge commit is taken against its first parent (asks
    first). Conflicts stop it: resolve them in the Changes pane, then Continue or Abort
    (banner in the Git Log, `git.cherry_pick_continue` / `git.cherry_pick_abort`). A dirty
    tree git refuses to work in is left alone and git's message is shown."""
    _log(ctx).actions.pick("cherry_pick", oid)


@COMMANDS.command("git.revert_commit", title="Git: Revert Commit", is_enabled=_has_commit)
def revert_commit(ctx: CommandContext, oid: str | None = None) -> None:
    """Make a new commit that undoes a commit of the Git Log (the selected one; `oid` names
    one). Merge commits, conflicts and dirty trees as `git.cherry_pick`."""
    _log(ctx).actions.pick("revert", oid)


@COMMANDS.command(
    "git.reset_to_commit", title="Git: Reset Current Branch to Commit\u2026", is_enabled=_has_commit
)
def reset_to_commit(ctx: CommandContext, oid: str | None = None, mode: str = "mixed") -> None:
    """Move the current branch to a commit of the Git Log (the selected one; `oid` names
    one). `mode`: `soft` keeps the index and the files, `mixed` (default) resets the index,
    `hard` resets the files too: it lists the files that lose their changes and first keeps a
    copy of them in Local History (no reset when that fails). Always asks first."""
    _log(ctx).actions.reset(oid, mode)  # type: ignore[arg-type]


@COMMANDS.command(
    "git.compare_with_local", title="Git: Compare Commit with Working Tree\u2026",
    is_enabled=_has_commit,
)  # fmt: skip
def compare_with_local(ctx: CommandContext, oid: str | None = None) -> None:
    """List the files that differ between a commit of the Git Log (the selected one; `oid`
    names one) and the working tree; choosing one opens its diff (the commit's version
    against the file)."""
    _log(ctx).actions.compare_with_local(oid)


@COMMANDS.command(
    "git.cherry_pick_continue",
    title="Git: Continue Cherry-Pick",
    is_enabled=lambda c: _operation(c) == "cherry_pick",
)
def cherry_pick_continue(ctx: CommandContext) -> None:
    """Finish a cherry-pick that stopped on conflicts, after they are resolved and staged."""
    _log(ctx).actions.continue_operation("cherry_pick")


@COMMANDS.command(
    "git.cherry_pick_abort",
    title="Git: Abort Cherry-Pick\u2026",
    is_enabled=lambda c: _operation(c) == "cherry_pick",
)
def cherry_pick_abort(ctx: CommandContext) -> None:
    """Give up a cherry-pick that stopped: back to before it (asks first; the conflict
    resolutions so far are lost)."""
    _log(ctx).actions.abort_operation("cherry_pick")


@COMMANDS.command(
    "git.revert_continue",
    title="Git: Continue Revert",
    is_enabled=lambda c: _operation(c) == "revert",
)
def revert_continue(ctx: CommandContext) -> None:
    """Finish a revert that stopped on conflicts, after they are resolved and staged."""
    _log(ctx).actions.continue_operation("revert")


@COMMANDS.command(
    "git.revert_abort",
    title="Git: Abort Revert\u2026",
    is_enabled=lambda c: _operation(c) == "revert",
)
def revert_abort(ctx: CommandContext) -> None:
    """Give up a revert that stopped: back to before it (asks first; the conflict
    resolutions so far are lost)."""
    _log(ctx).actions.abort_operation("revert")
