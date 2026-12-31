"""Debugger commands: start / stop / step, breakpoints, watches, the debug console and the
debug panes (``ui/debug/bridge.py``). VS Code keys; F10 / F11 / Shift+F11 / Shift+F5 /
Ctrl+Shift+F5 only while a session runs (``debug_active``), so F11 stays full screen
otherwise."""

from __future__ import annotations

import logging
from typing import Any

from untitled3000.core.commands import CommandContext, CommandSet, has_view
from untitled3000.ui.debug import PANES

log = logging.getLogger(__name__)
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


def _row_id(command: str, breakpoint_id: object) -> int | None:
    """``breakpoint_id`` when it is a real int id (not a bool, not a string), else None and
    a log line: a wrong type from a key binding or a plugin is refused, never guessed."""
    if isinstance(breakpoint_id, int) and not isinstance(breakpoint_id, bool):
        return breakpoint_id
    log.warning("%s: breakpoint_id must be an int, got %r", command, breakpoint_id)
    return None


# By row: the breakpoints pane's context menu (and plugins) name the breakpoint by id. Hidden
# from the palette (they need an argument); the caret-based commands above stay the palette's.
@commands.command("debug.edit_breakpoint_by_id")
def edit_breakpoint_by_id(
    ctx: CommandContext, breakpoint_id: int, field: str = "condition"
) -> None:
    """Set the condition, hit count or log message of the breakpoint `breakpoint_id` (a row
    of the Breakpoints pane). `field`: which box gets the cursor (`condition`,
    `hit_condition`, `log_message`)."""
    focus = field if field in ("condition", "hit_condition", "log_message") else "condition"
    if (bp_id := _row_id("debug.edit_breakpoint_by_id", breakpoint_id)) is not None:
        _dbg(ctx).edit_breakpoint_by_id(bp_id, focus=focus)


@commands.command("debug.set_breakpoint_enabled_by_id")
def set_breakpoint_enabled_by_id(ctx: CommandContext, breakpoint_id: int, enabled: bool) -> None:
    """Enable or disable the breakpoint `breakpoint_id` (a row of the Breakpoints pane)."""
    if not isinstance(enabled, bool):
        log.warning("debug.set_breakpoint_enabled_by_id: enabled must be a bool, got %r", enabled)
        return
    if (bp_id := _row_id("debug.set_breakpoint_enabled_by_id", breakpoint_id)) is not None:
        _dbg(ctx).set_enabled(bp_id, enabled)


@commands.command("debug.remove_breakpoint_by_id")
def remove_breakpoint_by_id(ctx: CommandContext, breakpoint_id: int) -> None:
    """Remove the breakpoint `breakpoint_id` (a row of the Breakpoints pane)."""
    if (bp_id := _row_id("debug.remove_breakpoint_by_id", breakpoint_id)) is not None:
        _dbg(ctx).remove_breakpoint(bp_id)


@commands.command("debug.go_to_breakpoint_by_id")
def go_to_breakpoint_by_id(ctx: CommandContext, breakpoint_id: int) -> None:
    """Open the file of the breakpoint `breakpoint_id` at its line."""
    if (bp_id := _row_id("debug.go_to_breakpoint_by_id", breakpoint_id)) is not None:
        _dbg(ctx).go_to_breakpoint(bp_id)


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


def _watch_pane(ctx: CommandContext) -> Any:
    return _dbg(ctx).panes.watch


@commands.command(
    "debug.edit_watch",
    title="Debug: Edit Watch Expression…",
    is_enabled=lambda c: bool(c.window.debug.watches.items()),
)
def edit_watch(ctx: CommandContext, watch_id: int | None = None) -> None:
    """Change the expression of a watch: the one selected in the Watch pane (or `watch_id`);
    with several watches and none selected, pick it from a list."""
    from untitled3000.ui.palette import QuickItem

    w = ctx.window
    pane = _watch_pane(ctx)
    wid = watch_id if watch_id is not None else pane.selected_watch_id() if pane.built else None
    if wid is not None:
        pane.edit(wid)
        return
    items = [QuickItem(x.expression, "", x.id) for x in _dbg(ctx).watches.items()]
    if not items:
        w.set_status_message("No watch expressions")
        return
    w.quick_panel().show(
        items,
        lambda it: w.run_command("debug.edit_watch", {"watch_id": it.payload}),
        placeholder="Edit which watch…",
    )


@commands.command(
    "debug.remove_watch",
    title="Debug: Remove Watch",
    is_enabled=lambda c: bool(c.window.debug.watches.items()),
)
def remove_watch(ctx: CommandContext, watch_id: int | None = None) -> None:
    """Remove the watch selected in the Watch pane (or `watch_id`)."""
    pane = _watch_pane(ctx)
    wid = watch_id if watch_id is not None else pane.selected_watch_id() if pane.built else None
    if wid is None:
        ctx.window.set_status_message("Select a watch in the Watch pane first")
        return
    _dbg(ctx).remove_watch(wid)


@commands.command(
    "debug.remove_all_watches",
    title="Debug: Remove All Watches",
    is_enabled=lambda c: bool(c.window.debug.watches.items()),
)
def remove_all_watches(ctx: CommandContext) -> None:
    """Remove every watch expression of the project."""
    _dbg(ctx).clear_watches()


def _variable_node(ctx: CommandContext) -> Any:
    """The variable row selected in the Variables or Watch pane (the focused one first)."""
    import wx

    panes = _dbg(ctx).panes
    order = [panes.variables, panes.watch]
    focus = wx.Window.FindFocus()
    if focus is not None and panes.watch.built and panes.watch.vt.tree is focus:
        order.reverse()
    for pane in order:
        if pane.built:
            node = pane.selected_variable()
            if node is not None:
                return node
    return None


@commands.command(
    "debug.set_variable_value",
    title="Debug: Set Variable Value…",
    is_enabled=lambda c: bool(c.window.debug.stopped and c.window.debug.can_set_variable),
)
def set_variable_value(
    ctx: CommandContext,
    parent_ref: int | None = None,
    name: str | None = None,
    value: str | None = None,
) -> None:
    """Change the value of a variable while the program is paused; asks for the new value (an
    expression of the debugged language). Only for debuggers that support it. The pane menus
    pass the clicked row (`parent_ref`: the container's reference, `name`, its current
    `value`); without them it takes the variable selected in the pane that has the focus
    (Variables, else the children of a watch)."""
    from untitled3000.ui.debug import dialogs

    dbg = _dbg(ctx)
    if parent_ref is None or not name:
        node = _variable_node(ctx)
        if node is None or node.var is None:
            ctx.window.set_status_message("Select a variable in the Variables pane first")
            return
        parent_ref, name, value = node.parent_ref, node.var.name, node.var.value
    if parent_ref is None or parent_ref <= 0:
        ctx.window.set_status_message("This value cannot be changed")
        return
    old = value or ""
    new = dialogs.ask_text(ctx.window, f"New value of {name}:", old, title="Set Value")
    if new is None or new == old:
        return
    dbg.set_variable(parent_ref, name, new)


def _filter_rows(ctx: CommandContext) -> list[tuple[str, str, bool, bool, str]]:
    return list(_dbg(ctx).exception_filter_rows())


@commands.command(
    "debug.set_exception_filter",
    title="Debug: Toggle Exception Breakpoint…",
    is_enabled=lambda c: bool(c.window.debug.exception_filter_rows()),
)
def set_exception_filter(
    ctx: CommandContext, filter: str | None = None, enabled: bool | None = None
) -> None:
    """Break (or stop breaking) when the program raises an exception of a kind the debugger
    offers (Raised, Uncaught, ...). Without `filter` pick the kind from a list; without
    `enabled` the setting flips."""
    from untitled3000.ui.palette import QuickItem

    w = ctx.window
    rows = _filter_rows(ctx)
    if filter is None:
        items = [
            QuickItem(f"{label}  ({'on' if on else 'off'})", "", fid)
            for fid, label, on, _s, _c in rows
        ]
        w.quick_panel().show(
            items,
            lambda it: w.run_command("debug.set_exception_filter", {"filter": it.payload}),
            placeholder="Exception breakpoint…",
        )
        return
    row = next((r for r in rows if r[0] == filter), None)
    if row is None:
        w.set_status_message(f"No exception breakpoint {filter!r}")
        return
    _dbg(ctx).set_exception_filter(filter, (not row[2]) if enabled is None else bool(enabled))
    w.debug.panes.breakpoints.refresh()


@commands.command(
    "debug.set_exception_condition",
    title="Debug: Set Exception Breakpoint Condition…",
    is_enabled=lambda c: any(r[3] for r in c.window.debug.exception_filter_rows()),
)
def set_exception_condition(
    ctx: CommandContext, filter: str | None = None, condition: str | None = None
) -> None:
    """Break on an exception only when a condition holds (an expression of the debugged
    language; empty: always). `filter` picks the kind of exception (a list when omitted),
    `condition` skips the question."""
    from untitled3000.ui.debug import dialogs
    from untitled3000.ui.palette import QuickItem

    w = ctx.window
    dbg = _dbg(ctx)
    rows = [r for r in _filter_rows(ctx) if r[3]]
    if filter is None:
        items = [QuickItem(label, cond, fid) for fid, label, _on, _s, cond in rows]
        w.quick_panel().show(
            items,
            lambda it: w.run_command("debug.set_exception_condition", {"filter": it.payload}),
            placeholder="Condition for…",
        )
        return
    row = next((r for r in rows if r[0] == filter), None)
    if row is None:
        w.set_status_message(f"No exception breakpoint {filter!r} accepts a condition")
        return
    if condition is None:
        condition = dialogs.ask_text(w, f"Condition for {row[1]} (empty: always):", row[4])
        if condition is None:
            return
    dbg.set_exception_condition(filter, condition)
    dbg.panes.breakpoints.refresh()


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
