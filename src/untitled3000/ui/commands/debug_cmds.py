"""Debugger commands: start / stop / step, breakpoints, watches, the debug console and the
debug panes (``ui/debug/bridge.py``). VS Code keys; F10 / F11 / Shift+F11 / Shift+F5 /
Ctrl+Shift+F5 only while a session runs (``debug_active``), so F11 stays full screen
otherwise."""

from __future__ import annotations

from typing import Any

from untitled3000.core.commands import CommandContext, CommandSet, has_view
from untitled3000.ui.debug import PANES

commands = CommandSet(owner="builtin")


def _dbg(ctx: CommandContext) -> Any:  # ui.debug.bridge.DebugBridge
    return ctx.window.debug


def _alive(ctx: CommandContext) -> bool:
    return bool(ctx.window.debug.alive)


def _stopped(ctx: CommandContext) -> bool:
    return bool(ctx.window.debug.stopped)


def _selection_or_word(ctx: CommandContext) -> str:
    view = ctx.view
    if view is None:
        return ""
    a, c = view.selections()[0]
    if a != c:
        return view.GetTextRange(min(a, c), max(a, c)).strip()
    found = _dbg(ctx).expression_at(view, view.GetCurrentPos())
    if found is None and view.GetCurrentPos() > 0:  # caret right after a name
        found = _dbg(ctx).expression_at(view, view.GetCurrentPos() - 1)
    return found[0] if found else ""


# -- sessions --------------------------------------------------------------------------------
@commands.command("debug.start", title="Debug: Start / Continue")
def start(ctx: CommandContext, name: str | None = None) -> None:
    """Start debugging with the launch configuration used last (the first time: pick one
    from `.untitled/launch.json`, or the built-in ones such as "Python: Current File"); while
    the program is paused, continue it. `name` starts that configuration."""
    _dbg(ctx).start(name=name)


@commands.command("debug.select_config", title="Debug: Select and Start Configuration…")
def select_config(ctx: CommandContext) -> None:
    """Pick a launch configuration (the one used last is on top) and start it; the choice is
    remembered per project for F5."""
    _dbg(ctx).start(pick=True)


@commands.command("debug.run_without_debugging", title="Debug: Run Without Debugging")
def run_without_debugging(ctx: CommandContext) -> None:
    """Run the last used launch configuration without the debugger (breakpoints are
    ignored); the output goes to the Debug Console."""
    _dbg(ctx).start(no_debug=True)


@commands.command("debug.stop", title="Debug: Stop", is_enabled=_alive)
def stop(ctx: CommandContext) -> None:
    """End the debug session: the program is terminated (an attached one keeps running)."""
    _dbg(ctx).stop()


@commands.command("debug.restart", title="Debug: Restart", is_enabled=_alive)
def restart(ctx: CommandContext) -> None:
    """Stop the program and start the same configuration again (same inputs)."""
    _dbg(ctx).restart()


@commands.command("debug.continue", title="Debug: Continue", is_enabled=_stopped)
def continue_(ctx: CommandContext) -> None:
    """Let the paused program run until the next breakpoint (F5 does this too)."""
    _dbg(ctx).continue_()


@commands.command(
    "debug.pause", title="Debug: Pause", is_enabled=lambda c: bool(c.window.debug.can_pause)
)
def pause(ctx: CommandContext) -> None:
    """Pause the running program where it is."""
    _dbg(ctx).pause()


@commands.command("debug.pause_unavailable")
def pause_unavailable(ctx: CommandContext) -> None:
    """F6 for a debugger that cannot pause the program (a pack's ``can_pause: false``): show
    the reason in the status bar."""
    _dbg(ctx).pause()


@commands.command("debug.step_over", title="Debug: Step Over", is_enabled=_stopped)
def step_over(ctx: CommandContext) -> None:
    """Run the current line, stopping again on the next one (calls are not entered)."""
    _dbg(ctx).step("over")


@commands.command("debug.step_into", title="Debug: Step Into", is_enabled=_stopped)
def step_into(ctx: CommandContext) -> None:
    """Step into the function called on the current line."""
    _dbg(ctx).step("into")


@commands.command("debug.step_out", title="Debug: Step Out", is_enabled=_stopped)
def step_out(ctx: CommandContext) -> None:
    """Run until the current function returns."""
    _dbg(ctx).step("out")


@commands.command(
    "debug.run_to_cursor",
    title="Debug: Run to Cursor",
    is_enabled=lambda c: _stopped(c) and has_view(c),
)
def run_to_cursor(ctx: CommandContext) -> None:
    """Continue until the program reaches the caret's line (a temporary breakpoint)."""
    _dbg(ctx).run_to_line(ctx.view)


# -- breakpoints -----------------------------------------------------------------------------
@commands.command("debug.toggle_breakpoint", title="Debug: Toggle Breakpoint", is_enabled=has_view)
def toggle_breakpoint(ctx: CommandContext) -> None:
    """Add or remove a breakpoint on the caret's line (also: click in the margin left of the
    line numbers)."""
    _dbg(ctx).toggle_breakpoint(ctx.view)


@commands.command("debug.edit_breakpoint", title="Debug: Edit Breakpoint…", is_enabled=has_view)
def edit_breakpoint(ctx: CommandContext, field: str = "condition") -> None:
    """Set the condition, hit count or log message of the breakpoint on the caret's line
    (adds one if there is none). `field`: which box gets the cursor (`condition`,
    `hit_condition`, `log_message`)."""
    focus = field if field in ("condition", "hit_condition", "log_message") else "condition"
    _dbg(ctx).edit_breakpoint(ctx.view, focus=focus)


@commands.command("debug.add_logpoint", title="Debug: Add Logpoint…", is_enabled=has_view)
def add_logpoint(ctx: CommandContext) -> None:
    """A breakpoint that prints a message (`x = {x}`: the braces are evaluated) to the Debug
    Console instead of stopping."""
    _dbg(ctx).edit_breakpoint(ctx.view, focus="log_message")


@commands.command(
    "debug.toggle_breakpoint_enabled",
    title="Debug: Enable / Disable Breakpoint",
    is_enabled=has_view,
)
def toggle_breakpoint_enabled(ctx: CommandContext) -> None:
    """Disable the breakpoint on the caret's line (it stays, grey) or enable it again."""
    _dbg(ctx).toggle_enabled_at(ctx.view)


@commands.command("debug.enable_all_breakpoints", title="Debug: Enable All Breakpoints")
def enable_all_breakpoints(ctx: CommandContext) -> None:
    """Enable every breakpoint of the project."""
    _dbg(ctx).set_all_enabled(True)


@commands.command("debug.disable_all_breakpoints", title="Debug: Disable All Breakpoints")
def disable_all_breakpoints(ctx: CommandContext) -> None:
    """Disable every breakpoint of the project (they stay where they are)."""
    _dbg(ctx).set_all_enabled(False)


@commands.command("debug.remove_all_breakpoints", title="Debug: Remove All Breakpoints")
def remove_all_breakpoints(ctx: CommandContext) -> None:
    """Remove every breakpoint of the project."""
    _dbg(ctx).remove_all_breakpoints()


# -- configurations ---------------------------------------------------------------------------
@commands.command("debug.open_launch_json", title="Debug: Open launch.json")
def open_launch_json(ctx: CommandContext) -> None:
    """Open the project's launch configurations, `.untitled/launch.json`; creates it first
    (with the built-in configurations, commented) when it does not exist."""
    _dbg(ctx).open_launch_json()


# -- inspection -------------------------------------------------------------------------------
@commands.command("debug.add_watch", title="Debug: Add to Watch")
def add_watch(ctx: CommandContext, expression: str | None = None) -> None:
    """Watch the selection or the name at the caret (asks when there is none); watches are
    evaluated every time the program stops and are kept per project."""
    from untitled3000.ui.debug import dialogs

    expr = expression if expression is not None else _selection_or_word(ctx)
    if not expr:
        expr = dialogs.ask_text(ctx.window, "Expression to watch:", title="Add Watch") or ""
    if expr:
        _dbg(ctx).add_watch(expr)


@commands.command("debug.evaluate_selection", title="Debug: Evaluate in Debug Console")
def evaluate_selection(ctx: CommandContext) -> None:
    """Evaluate the selection (or the name at the caret) in the paused frame; the result is
    printed in the Debug Console."""
    expr = _selection_or_word(ctx)
    if not expr:
        ctx.window.set_status_message("Select an expression to evaluate")
        return
    dbg = _dbg(ctx)
    dbg.panes.show("debug_console")
    ctx.window.after_layout_change()
    dbg.evaluate_console(expr)


@commands.command("debug.focus_console", title="Debug: Focus Debug Console")
def focus_console(ctx: CommandContext) -> None:
    """Show the Debug Console and put the cursor in its input line."""
    dbg = _dbg(ctx)
    dbg.panes.show("debug_console")
    ctx.window.after_layout_change()
    dbg.panes.console.focus_input()


@commands.command("debug.clear_console", title="Debug: Clear Debug Console")
def clear_console(ctx: CommandContext) -> None:
    """Remove all output from the Debug Console."""
    _dbg(ctx).panes.console.clear()


# -- panes ------------------------------------------------------------------------------------
def _toggle(ctx: CommandContext, name: str) -> None:
    w = ctx.window
    shown = not w.panes.is_shown(name)
    w.panes.show(name, shown)
    w.debug.pane_toggled(name, shown)
    w.after_layout_change()


def _pane_command(name: str, doc: str) -> None:
    def run(ctx: CommandContext) -> None:
        _toggle(ctx, name)

    commands.command(
        f"view.toggle_{name}",
        title=f"View: Toggle {PANES[name]} Pane",
        is_checked=lambda c: c.window.panes.is_shown(name),
        description=doc,
    )(run)


_pane_command(
    "debug_variables",
    "Show/hide the debugger's Variables pane: the paused frame's scopes and variables "
    "(expand to load; right click: Set Value, Copy, Add to Watch).",
)
_pane_command(
    "debug_watch",
    "Show/hide the Watch pane: expressions evaluated every time the program stops.",
)
_pane_command(
    "debug_stack",
    "Show/hide the Call Stack pane: threads and frames of the paused program, with the "
    "continue / step / stop buttons; click a frame to inspect it.",
)
_pane_command(
    "debug_breakpoints",
    "Show/hide the Breakpoints pane: exception breakpoints (Raised / Uncaught …) and every "
    "breakpoint of the project with an enable check box.",
)
_pane_command(
    "debug_console",
    "Show/hide the Debug Console: program output and an input line that evaluates in the "
    "paused frame.",
)


@commands.command(
    "view.toggle_debug_panes",
    title="View: Toggle Debug Panes",
    is_checked=lambda c: any(c.window.panes.is_shown(n) for n in PANES),
)
def toggle_debug_panes(ctx: CommandContext) -> None:
    """Show all debug panes (Variables, Watch, Call Stack, Breakpoints, Debug Console), or
    hide them all when any is shown."""
    w = ctx.window
    show = not any(w.panes.is_shown(n) for n in PANES)
    for n in PANES:
        p = w.panes.pane(n)
        if p.IsOk():
            p.Show(show)
        w.debug.pane_toggled(n, show)
    w.panes.update()
    w.after_layout_change()
