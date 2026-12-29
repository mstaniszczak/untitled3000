"""Terminal commands (``terminal.*``); they act on ``frame.ext.get("terminal")``
(:class:`~untitled3000.ui.terminal.manager.TerminalManager`)."""

from __future__ import annotations

from typing import Any

from untitled3000.core.commands import CommandContext, CommandSet

COMMANDS = CommandSet(owner="builtin")


def _term(ctx: CommandContext) -> Any:  # TerminalManager
    return ctx.window.ext.get("terminal")


def _has_profile(pid: str) -> Any:
    def check(ctx: CommandContext) -> bool:
        if not ctx.window.ext.has("terminal"):
            return False
        return any(p.id == pid for p in _term(ctx).available_profiles())

    return check


def _claude_shown(ctx: CommandContext) -> bool:
    from untitled3000.ui.bridge.presence import claude_shown

    return claude_shown(ctx.window)


def _has_terminal(ctx: CommandContext) -> bool:
    return ctx.window.ext.has("terminal") and _term(ctx).current() is not None


def _has_views(ctx: CommandContext) -> bool:
    """The current terminal's tab has views besides its console (a Claude Code terminal)."""
    return _has_terminal(ctx) and bool(_term(ctx).views_of(_term(ctx).current()))


def _terminal_shown(ctx: CommandContext) -> bool:
    """The Terminal pane is shown and has a terminal (clipboard commands never act on a
    hidden terminal)."""
    return _has_terminal(ctx) and bool(_term(ctx).pane_shown())


def _target(ctx: CommandContext, terminal: str | None) -> Any:
    """The terminal ``terminal`` (an id a menu names), else the current one."""
    return _term(ctx).terminals.get(terminal) if terminal else None


@COMMANDS.command(
    "terminal.toggle",
    title="Terminal: Toggle Terminal",
    is_checked=lambda c: c.window.panes.is_shown("terminal"),
)
def toggle(ctx: CommandContext) -> None:
    """Show the Terminal pane and put the keyboard focus into it (with
    ``terminal.start_on_show`` a project without a terminal gets one with its default
    profile); hide the pane when the terminal already has the focus."""
    m = _term(ctx)
    focused = ctx.keys.get("terminal_focus", False)
    if m.pane_shown() and focused:
        m.show_pane(False)
        view = ctx.window.active_view()
        if view is not None:
            ctx.window.focus_view(view)
        return
    m.show_pane(True)
    if m.current() is None:
        m.new_terminal()
    else:
        m.focus()


@COMMANDS.command("terminal.new", title="Terminal: New Terminal…")
def new(ctx: CommandContext, profile: str | None = None) -> None:
    """Start a new terminal in the project folder: pick its profile (PowerShell, WSL, a
    shell, Claude Code or one of your own from ``terminal.profiles``)."""
    m = _term(ctx)
    if profile:
        m.new_terminal(profile)
        return
    from untitled3000.ui.palette import QuickItem

    w = ctx.window
    items = [QuickItem(p.label, p.kind, p.id) for p in m.picker_profiles()]
    if not items:
        w.set_status_message("No terminal profiles — see the setting terminal.profiles")
        return
    w.quick_panel().show(
        items,
        lambda it: w.run_command("terminal.new", {"profile": it.payload}),
        placeholder="New terminal with profile…",
    )


@COMMANDS.command("terminal.run_script", title="Terminal: Run Project Script…")
def run_script(ctx: CommandContext, name: str | None = None, runner: str | None = None) -> None:
    """Run one of the project's scripts in a new terminal tab: pick it from the ``"scripts"``
    of the ``package.json`` and the ``composer.json`` nearest to the active file (up to the
    project folder; else the project folder's). ``package.json`` scripts run with the
    project's package manager (``pnpm-lock.yaml`` / ``yarn.lock`` / ``bun.lock`` → pnpm /
    yarn / bun, else ``packageManager``, else npm), Composer's with ``composer run-script``
    (its event hooks are left out). The tab opens in the folder of the file that declares the
    script, with the project's terminal profile (a WSL project: in WSL; a compose profile: in
    its service), and keeps the output when the script ends. A script is a program the
    project chose: in a folder that is not trusted the editor asks first. ``name`` (and
    ``runner``) run that script without the picker."""
    import asyncio

    from untitled3000.core.async_bridge import run_async
    from untitled3000.core.project_scripts import Script, project_scripts
    from untitled3000.core.trust import TrustNeeds
    from untitled3000.ui.palette import QuickItem

    w = ctx.window
    root = w.project_root
    if root is None:
        w.set_status_message("Run Project Script: open a project folder first")
        return
    if not w.app.trust.is_trusted(root):
        needs = TrustNeeds(programs=("the scripts of package.json and composer.json",))
        asked = w.app.trust.ask_for(w, root, needs)  # a dialog: the world may move on
        if not w or w.project_root != root:
            return
        if not asked:
            w.set_status_message(
                "Run Project Script: this folder is not trusted - Project: Trust This Folder "
                "lets it start programs"
            )
            return
    view = w.active_view()
    path = view.buffer.path if view is not None else None
    start = path.parent if path is not None else None
    problems: list[str] = []

    def start_script(script: Script) -> None:
        # the picker may have stayed open while the project or its trust changed
        if not w or w.project_root != root or not w.app.trust.is_trusted(root):
            if w:
                w.set_status_message("Run Project Script: the project changed - nothing was run")
            return
        if not w.ext.has("terminal"):
            w.set_status_message("Run Project Script: the terminal is not available")
            return
        _term(ctx).new_terminal(
            root=root,
            folder=script.folder or root,
            close_on_exit="never",
            title=script.title,
            command=script.argv,
        )

    def listed(scripts: list[Script]) -> None:
        if not w or w.project_root != root:
            return
        if problems:
            w.set_status_message("Run Project Script: " + "; ".join(problems))
        if name:
            wanted = [s for s in scripts if s.name == name and runner in (None, "", s.runner)]
            if wanted:
                start_script(wanted[0])
            elif not problems:
                w.set_status_message(f"No project script {name!r}")
            return
        if not scripts:
            if not problems:
                w.set_status_message("No scripts in package.json or composer.json")
            return
        w.quick_panel().show(
            [QuickItem(s.title, payload=s, detail=s.detail) for s in scripts],
            lambda it: start_script(it.payload),
            placeholder="Run project script…",
        )

    async def read() -> list[Script]:  # the manifests are read off the GUI thread
        return await asyncio.to_thread(project_scripts, start, root, problems)

    run_async(
        w.app.runtime,
        w.app.dispatcher,
        read(),
        on_done=listed,
        on_error=lambda e: w.set_status_message(f"Run Project Script: {e}"),
    )


@COMMANDS.command("terminal.new_default", title="Terminal: New Terminal (Default Profile)")
def new_default(ctx: CommandContext) -> None:
    """Start a new terminal with the project's default profile (``.untitled/project.json``
    ``terminal.default_profile``; inside WSL the project's distribution; else the setting
    ``terminal.default_profile``)."""
    _term(ctx).new_terminal()


@COMMANDS.command(
    "terminal.new_powershell",
    title="Terminal: New PowerShell",
    is_enabled=_has_profile("powershell"),
)
def new_powershell(ctx: CommandContext) -> None:
    """Start PowerShell in the project folder (PowerShell 7 ``pwsh.exe`` when installed,
    else Windows PowerShell)."""
    _term(ctx).new_terminal("powershell")


@COMMANDS.command("terminal.new_wsl", title="Terminal: New WSL", is_enabled=_has_profile("wsl"))
def new_wsl(ctx: CommandContext) -> None:
    """Start a WSL shell: for a project inside WSL in its own distribution and Linux folder,
    else the default distribution in the project folder."""
    _term(ctx).new_terminal("wsl")


@COMMANDS.command(
    "terminal.new_shell", title="Terminal: New Shell", is_enabled=_has_profile("shell")
)
def new_shell(ctx: CommandContext) -> None:
    """Start your login shell (``$SHELL``) in the project folder (Linux, macOS)."""
    _term(ctx).new_terminal("shell")


@COMMANDS.command(
    "terminal.new_claude", title="Terminal: New Claude Code", is_enabled=_claude_shown
)
def new_claude(ctx: CommandContext) -> None:
    """Start Claude Code (the ``claude`` CLI, your own login) in the project folder — for a
    project inside WSL the distribution's own ``claude``; connected to the editor's IDE
    bridge when it runs. Unavailable while the window hides the Claude integration
    (``claude.enabled``; *Claude: Check Installation*)."""
    _term(ctx).start_claude()


@COMMANDS.command("terminal.kill", title="Terminal: Kill Terminal", is_enabled=_has_terminal)
def kill(ctx: CommandContext, terminal: str | None = None) -> None:
    """End the shown terminal's process and everything it started; a terminal whose process
    already ended is closed. `terminal`: the id of the terminal a menu was opened on."""
    _term(ctx).kill(_target(ctx, terminal))


@COMMANDS.command("terminal.clear", title="Terminal: Clear", is_enabled=_has_terminal)
def clear(ctx: CommandContext, terminal: str | None = None) -> None:
    """Clear the shown terminal's screen and scrollback (the program keeps running).
    `terminal`: the id of the terminal a menu was opened on."""
    _term(ctx).clear(_target(ctx, terminal))


@COMMANDS.command("terminal.copy", title="Terminal: Copy", is_enabled=_terminal_shown)
def copy(ctx: CommandContext, terminal: str | None = None) -> None:
    """Copy the selected text of the shown terminal to the clipboard (nothing happens
    without a selection). In the terminal itself Ctrl+C stays the program's interrupt.
    Only while the Terminal pane is shown; `terminal`: the id a menu was opened on."""
    _term(ctx).copy_selection(_target(ctx, terminal))


@COMMANDS.command("terminal.paste", title="Terminal: Paste", is_enabled=_terminal_shown)
def paste(ctx: CommandContext, terminal: str | None = None) -> None:
    """Paste the clipboard into the shown terminal (control characters removed; text with a
    line break asks first unless the program accepts bracketed paste). Only while the
    Terminal pane is shown; `terminal`: the id a menu was opened on."""
    _term(ctx).paste_clipboard(_target(ctx, terminal))


@COMMANDS.command("terminal.select_all", title="Terminal: Select All", is_enabled=_terminal_shown)
def select_all(ctx: CommandContext, terminal: str | None = None) -> None:
    """Select everything on the shown terminal's screen and in its scrollback. Only while
    the Terminal pane is shown; `terminal`: the id a menu was opened on."""
    _term(ctx).select_all(_target(ctx, terminal))


@COMMANDS.command("terminal.next", title="Terminal: Next Terminal", is_enabled=_has_terminal)
def next_terminal(ctx: CommandContext) -> None:
    """Switch to the next terminal tab of the project (the first after the last)."""
    _term(ctx).cycle(1)


@COMMANDS.command(
    "terminal.previous", title="Terminal: Previous Terminal", is_enabled=_has_terminal
)
def previous_terminal(ctx: CommandContext) -> None:
    """Switch to the previous terminal tab of the project (the last before the first)."""
    _term(ctx).cycle(-1)


@COMMANDS.command("terminal.switch_view", title="Terminal: Switch View…", is_enabled=_has_views)
def switch_view(ctx: CommandContext, view: str | None = None) -> None:
    """Show another view in the current terminal's tab — the bottom tabs of a Claude Code
    terminal (*Console*, *Agent changes*), without the mouse. `view`: `console` or the key
    of a view (`agent_changes`); without it a picker lists the views of the tab."""
    from untitled3000.core.terminal_views import CONSOLE, CONSOLE_TITLE

    m = _term(ctx)
    cur = m.current()
    if cur is None:
        return
    options = [(CONSOLE, CONSOLE_TITLE), *((v.key, v.title()) for v in m.views_of(cur))]
    if view is not None:
        if view in dict(options):
            m.strip_action("view", view)
        else:
            ctx.window.set_status_message(f"This terminal has no view '{view}'")
        return
    from untitled3000.ui.palette import QuickItem

    w = ctx.window
    shown = m.view_key(cur)
    items = [QuickItem(t, "shown" if k == shown else "", k) for k, t in options]
    w.quick_panel().show(
        items,
        lambda it: w.run_command("terminal.switch_view", {"view": it.payload}),
        placeholder="Show view…",
    )
