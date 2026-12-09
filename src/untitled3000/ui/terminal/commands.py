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
    """Run one of the project's scripts in a new terminal: pick it from the ``"scripts"``
    of ``package.json`` (run with the project's package manager: npm, pnpm, yarn or bun)
    and of ``composer.json`` (``composer run-script``). The tab keeps the output when the
    script ends. Only in a trusted folder: a script is a program the project chose."""
    from untitled3000.core.project_scripts import Script, read_scripts
    from untitled3000.core.terminal_profiles import Profile
    from untitled3000.ui.palette import QuickItem

    w = ctx.window
    root = w.project_root
    if root is None:
        w.set_status_message("Run Project Script: open a project folder first")
        return
    if not w.app.trust.is_trusted(root):
        w.set_status_message("Run Project Script: this folder is not trusted")
        return
    scripts = read_scripts(root)
    if not scripts:
        w.set_status_message("No scripts in package.json or composer.json")
        return

    def start(script: Script) -> None:
        profile = Profile(
            f"script:{script.runner}:{script.name}",
            script.title,
            command=(script.argv[0],),
            args=script.argv[1:],
        )
        _term(ctx).new_terminal(profile=profile, root=root, close_on_exit="never")

    if name:
        wanted = [s for s in scripts if s.name == name and runner in (None, "", s.runner)]
        if wanted:
            start(wanted[0])
        else:
            w.set_status_message(f"No project script {name!r}")
        return
    w.quick_panel().show(
        [QuickItem(s.title, payload=s, detail=s.detail) for s in scripts],
        lambda it: start(it.payload),
        placeholder="Run project script…",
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
def kill(ctx: CommandContext) -> None:
    """End the shown terminal's process and everything it started; a terminal whose process
    already ended is closed."""
    _term(ctx).kill()


@COMMANDS.command("terminal.clear", title="Terminal: Clear", is_enabled=_has_terminal)
def clear(ctx: CommandContext) -> None:
    """Clear the shown terminal's screen and scrollback (the program keeps running)."""
    _term(ctx).clear()
