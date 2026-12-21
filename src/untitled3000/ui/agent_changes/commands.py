"""The ``agent.*`` commands of the agent changes review (``review.py``)."""

from __future__ import annotations

from typing import TYPE_CHECKING

from untitled3000.core.commands import CommandContext, CommandSet

if TYPE_CHECKING:
    from untitled3000.ui.agent_changes.review import AgentReview

commands = CommandSet(owner="builtin")


def _review(ctx: CommandContext) -> AgentReview | None:
    ext = ctx.window.ext
    return ext.get("agent_changes") if ext.has("agent_changes") else None


def _has_project(ctx: CommandContext) -> bool:
    return _review(ctx) is not None and ctx.window.project_root is not None


def _has_target(ctx: CommandContext) -> bool:
    rv = _review(ctx)
    return rv is not None and not rv.model.busy and rv.change_for() is not None


def _can_change(ctx: CommandContext) -> bool:
    """Accept / revert of a file: not while the list shows a turn (a range), and not through
    a diff tab of another range than the list's."""
    rv = _review(ctx)
    return _has_target(ctx) and rv is not None and not rv.ranged() and not rv.tab_mismatch()


def _has_changes(ctx: CommandContext) -> bool:
    rv = _review(ctx)
    return rv is not None and bool(rv.by_key) and not rv.model.busy and not rv.ranged()


def _in_agent_diff(ctx: CommandContext) -> bool:
    """A hunk can be accepted / reverted in an agent diff tab of a range that is not a
    turn."""
    rv = _review(ctx)
    if rv is None or rv.model.busy:
        return False
    src = rv.active_source()
    return src is not None and src.until is None


@commands.command("agent.new_checkpoint", title="Agent: New Checkpoint", is_enabled=_has_project)
def new_checkpoint(ctx: CommandContext) -> None:
    """Take a checkpoint of the project now: the Agent changes pane then lists what changes
    from here on. One is also taken by itself before every prompt the editor sends to
    Claude Code (setting `agent_changes.enabled`)."""
    rv = _review(ctx)
    if rv is not None:
        rv.new_checkpoint()


@commands.command("agent.show_changes", title="Agent: Show Changes")
def show_changes(ctx: CommandContext) -> None:
    """Show and focus the Agent changes list (the files an AI agent changed since a
    checkpoint): the *Agent changes* tab of the project's Claude Code terminal (Terminal
    pane, next to *Console*; back to the console when the list already has the focus), or —
    in a project without a Claude Code terminal — the Agent changes pane (hidden again when
    it has the focus)."""
    rv = _review(ctx)
    if rv is not None:
        rv.toggle()


@commands.command("agent.open_diff", title="Agent: Open Diff of File", is_enabled=_has_target)
def open_diff(ctx: CommandContext) -> None:
    """Open the selected file of the Agent changes pane as a diff tab: its content at the
    checkpoint against its current text, with Accept / Revert per hunk."""
    rv = _review(ctx)
    if rv is not None:
        rv.open_diff()


@commands.command("agent.accept_file", title="Agent: Accept File", is_enabled=_can_change)
def accept_file(ctx: CommandContext) -> None:
    """Accept the agent's change of the selected file (or of the active agent diff tab): it
    leaves the review, the file stays as it is."""
    rv = _review(ctx)
    if rv is not None:
        rv.accept_file()


@commands.command("agent.revert_file", title="Agent: Revert File…", is_enabled=_can_change)
def revert_file(ctx: CommandContext) -> None:
    """Put the selected file (or the file of the active agent diff tab) back the way it was
    at the checkpoint — including your own later edits of it. An open file changes in its
    tab (Undo reverts it, Save writes it); a file that is not open is written (a file the
    agent created is deleted, after a question); the replaced content goes to the local
    history. A file whose open tab already has the checkpoint's text (an earlier revert put
    it there) is saved."""
    rv = _review(ctx)
    if rv is not None:
        rv.revert_file()


@commands.command("agent.accept_all", title="Agent: Accept All Changes", is_enabled=_has_changes)
def accept_all(ctx: CommandContext) -> None:
    """Accept every file the Agent changes pane lists: the review is empty afterwards (the
    files stay as they are)."""
    rv = _review(ctx)
    if rv is not None:
        rv.run_action("accept_all")


@commands.command("agent.revert_all", title="Agent: Revert All Changes…", is_enabled=_has_changes)
def revert_all(ctx: CommandContext) -> None:
    """Revert every file the Agent changes pane lists to the checkpoint (see
    `agent.revert_file`); files created by the agent are deleted after one question, and
    open tabs that already have the checkpoint's text are saved."""
    rv = _review(ctx)
    if rv is not None:
        rv.run_action("revert_all")


@commands.command("agent.accept_hunk", title="Agent: Accept Hunk", is_enabled=_in_agent_diff)
def accept_hunk(ctx: CommandContext) -> None:
    """In an agent diff tab: accept the selected lines, else the hunk at the cursor — they
    leave the review, the file is not changed."""
    rv = _review(ctx)
    if rv is not None and rv.active_source() is not None:
        from untitled3000.ui import diffview

        tab = diffview.active_tab(ctx.window)
        if tab is not None:
            tab.controller.apply_selection("keep")


@commands.command("agent.revert_hunk", title="Agent: Revert Hunk", is_enabled=_in_agent_diff)
def revert_hunk(ctx: CommandContext) -> None:
    """In an agent diff tab: put the selected lines, else the hunk at the cursor, back the
    way they were at the checkpoint — in the file's tab when it is open (one undo step, not
    saved), else in the file on disk at once (the replaced text is kept in the local
    history)."""
    rv = _review(ctx)
    if rv is not None and rv.active_source() is not None:
        from untitled3000.ui import diffview

        tab = diffview.active_tab(ctx.window)
        if tab is not None:
            tab.controller.apply_selection("undo")


@commands.command("review.show_last_turn", title="Review: Show Last Turn", is_enabled=_has_project)
def show_last_turn(ctx: CommandContext) -> None:
    """Show the Agent changes list on the last complete turn of the agent (from your prompt
    to the moment it stopped): only what changed during that turn, read-only — Accept and
    Revert work on "since a checkpoint". The list shows how many lines and files the turn
    changed and warns when it is over `review.turn_warn_lines` / `review.turn_warn_files`."""
    rv = _review(ctx)
    if rv is not None:
        rv.show_last_turn()


def _has_tour(ctx: CommandContext) -> bool:
    rv = _review(ctx)
    return rv is not None and rv.tour_source() is not None


@commands.command("review.next_tour_step", title="Review: Next Tour Step", is_enabled=_has_tour)
def next_tour_step(ctx: CommandContext) -> None:
    """Go to the next file or line range of the agent's review guide (the tour in the Agent
    changes pane: what the agent says to read first, in its order) and open it as a diff."""
    rv = _review(ctx)
    if rv is not None:
        rv.tour_step(1)


@commands.command("review.prev_tour_step", title="Review: Previous Tour Step", is_enabled=_has_tour)
def prev_tour_step(ctx: CommandContext) -> None:
    """Go back to the previous step of the agent's review guide (see
    `review.next_tour_step`)."""
    rv = _review(ctx)
    if rv is not None:
        rv.tour_step(-1)


@commands.command(
    "review.group_by_risk", title="Review: Group Agent Changes by Risk", is_enabled=_has_project
)
def group_by_risk(ctx: CommandContext) -> None:
    """List the Agent changes pane's hunks under their risk class (public API changes,
    dependencies, sensitive code, logic, tests, cosmetic), each line with the file, the
    lines and the reason; a click opens the diff at the hunk. The classes are heuristics:
    the reason is always shown and no hunk is hidden because of its class."""
    rv = _review(ctx)
    if rv is not None:
        rv.risk.set_mode("risk")


@commands.command(
    "review.group_by_file", title="Review: Group Agent Changes by File", is_enabled=_has_project
)
def group_by_file(ctx: CommandContext) -> None:
    """List the Agent changes pane one row per changed file (the default; see
    `review.group_by_risk` for the other way)."""
    rv = _review(ctx)
    if rv is not None:
        rv.risk.set_mode("file")


@commands.command("review.copy_agent_instructions", title="Review: Copy Agent Instructions")
def copy_agent_instructions(ctx: CommandContext) -> None:
    """Copy a short snippet for your project's CLAUDE.md that asks the agent to call
    `submit_review_guide` at the end of a turn that changed files and to answer a review
    question (see `review.ask_agent`) with `answer_review_question`. The editor never edits
    CLAUDE.md itself: paste it where you want it."""
    import wx

    from untitled3000.core.review.guide import AGENT_INSTRUCTIONS

    if not wx.TheClipboard.Open():
        ctx.window.set_status_message("Cannot open the clipboard")
        return
    try:
        wx.TheClipboard.SetData(wx.TextDataObject(AGENT_INSTRUCTIONS))
    finally:
        wx.TheClipboard.Close()
    ctx.window.set_status_message("Copied the review guide instructions for CLAUDE.md")
