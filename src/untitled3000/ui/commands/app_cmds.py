"""Application-level commands (palette, exit, about, log)."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

import wx

from untitled3000.core.commands import CommandContext, CommandSet
from untitled3000.core.keymap import format_keys
from untitled3000.core.paths import docs_dir
from untitled3000.ui.palette import QuickItem

commands = CommandSet(owner="builtin")


@commands.command("palette.show_commands", title="Command Palette: Show")
def show_commands(ctx: CommandContext) -> None:
    """List every command with a title; Enter runs it."""
    frame = ctx.window
    app = ctx.app
    run_ctx = frame.command_context("palette")
    infos = app.registry.palette_commands(run_ctx)
    rank = {cid: i for i, cid in enumerate(app.recent_commands)}
    infos.sort(key=lambda c: (rank.get(c.id, len(rank)), c.title or ""))
    items = []
    for info in infos:
        keys = app.keymap.keys_for(info.id)
        items.append(QuickItem(info.title or info.id, format_keys(keys) if keys else "", info.id))

    def run(item: QuickItem) -> None:
        frame.run_command(item.payload, None, "palette")

    frame.quick_panel().show(items, run, placeholder="Type a command…")


@commands.command("app.exit", title="Application: Exit", kind="application")
def exit_app(ctx: CommandContext) -> None:
    """Close all windows and quit (asks about unsaved files)."""
    for w in list(ctx.app.windows):
        if not w.Close():
            return


@commands.command("app.about", title="Help: About Untitled 3000")
def about(ctx: CommandContext) -> None:
    """Show the logo, the author, the version and the versions of Python, wxPython, Scintilla
    and, in an installed build, the bundled tools (ruff, basedpyright, Node.js, Python,
    ripgrep, Git), with a button that copies them, e.g. for a bug report."""
    from untitled3000.ui.about import AboutDialog

    with AboutDialog(ctx.window) as dlg:
        dlg.ShowModal()


def _docs_dir() -> Path:
    return docs_dir()  # the repository's docs/, or the copy bundled with an installed build


@commands.command("help.open_docs", title="Help: Documentation")
def open_docs(ctx: CommandContext, page: str = "README.md") -> None:
    """Show a documentation page (default: the index) in the documentation tab: rendered
    only, links between pages open in the same tab, ← / → (Alt+Left / Alt+Right) go back
    and forward."""
    path = _docs_dir() / page
    if not path.exists():
        ctx.window.show_error(f"Documentation not found: {path}")
        return
    ctx.window.open_docs(path)


@commands.command("help.tutorial", title="Help: Tutorial")
def tutorial(ctx: CommandContext) -> None:
    """Show the tutorial — a tour of the editor's main features on a small Django project —
    in the documentation tab (the first page of the user guide)."""
    open_docs(ctx, "user/tutorial.md")


@commands.command("help.create_tutorial_project", title="Help: Create Tutorial Project…")
def create_tutorial_project(ctx: CommandContext) -> None:
    """Copy the tutorial's sample project (Bookshelf, a small Django app with tests, a README
    and a docker compose file) into a new folder ``bookshelf`` inside a folder you pick, give
    it a short git history and open it as the project, with the tutorial beside it."""
    from untitled3000.ui.tutorial import create_project

    create_project(ctx.window)


def _docs_page(ctx: CommandContext):
    from untitled3000.ui.docs_viewer import DocsPage

    nb = ctx.window.active_notebook()
    idx = nb.GetSelection()
    page = nb.GetPage(idx) if idx >= 0 else None
    return page if isinstance(page, DocsPage) else None


@commands.command(
    "docs.back", title="Help: Documentation Back", is_enabled=lambda c: _docs_page(c) is not None
)
def docs_back(ctx: CommandContext) -> None:
    """Documentation tab: the previous page (like a browser's Back)."""
    page = _docs_page(ctx)
    if page is not None:
        page.go_back()


@commands.command(
    "docs.forward",
    title="Help: Documentation Forward",
    is_enabled=lambda c: _docs_page(c) is not None,
)
def docs_forward(ctx: CommandContext) -> None:
    """Documentation tab: the next page after going back."""
    page = _docs_page(ctx)
    if page is not None:
        page.go_forward()


@commands.command("help.edit_docs_page", title="Help: Open Documentation Source")
def edit_docs_page(ctx: CommandContext, page: str = "README.md") -> None:
    """Open a documentation page's Markdown source in a tab (instead of the rendered view)."""
    path = _docs_dir() / page
    if path.exists():
        ctx.window.open_file(path)
    else:
        ctx.window.show_error(f"Documentation not found: {path}")


@commands.command("help.command_reference", title="Help: Command Reference")
def command_reference(ctx: CommandContext) -> None:
    """Open the list of all commands with their ids, args and default keys."""
    open_docs(ctx, "user/reference/commands.md")


@commands.command("help.keybindings_guide", title="Help: Key Bindings Guide")
def keybindings_guide(ctx: CommandContext) -> None:
    """Open the guide explaining how to configure keyboard shortcuts."""
    open_docs(ctx, "user/keybindings.md")


@commands.command("help.settings_reference", title="Help: Settings Reference")
def settings_reference(ctx: CommandContext) -> None:
    """Open the list of all settings with defaults and descriptions."""
    open_docs(ctx, "user/reference/settings.md")


@commands.command("help.whats_new", title="Help: What's New")
def whats_new(ctx: CommandContext) -> None:
    """Show the changelog (CHANGELOG.md, shipped with the editor) in the documentation tab:
    what changed in each version, newest first."""
    ctx.app.updates.show_whats_new(ctx.window)


@commands.command("help.check_for_updates", title="Help: Check for Updates…")
def check_for_updates(ctx: CommandContext) -> None:
    """Ask GitHub now whether a newer Untitled 3000 release exists (one anonymous request,
    regardless of updates.check and the interval). Answers "You have the latest version",
    opens the release notes with a Download button, or says why GitHub could not be
    reached. Nothing is downloaded or installed."""
    ctx.app.updates.check_now()


@commands.command("app.open_log", title="Help: Open Log File")
def open_log(ctx: CommandContext) -> None:
    """Open the application log file in a tab."""
    path = ctx.app.paths.log_dir / "untitled3000.log"
    if path.exists():
        ctx.window.open_file(path)
    else:
        ctx.window.show_error(f"No log file yet ({path})")


@commands.command("app.open_data_folder", title="Help: Open Data Folder")
def open_data_folder(ctx: CommandContext) -> None:
    """Open the data folder (sessions, plugins) in the file manager."""
    folder = ctx.app.paths.data_dir
    from untitled3000 import platform

    if not platform.open_in_file_manager(folder):
        wx.LaunchDefaultApplication(str(folder))


# == the u3k shell command =====================================================================


def _run_shell_command_job(ctx: CommandContext, *, install: bool) -> None:
    """Write / remove the launcher off the GUI thread, then report in a message box."""
    import logging

    from untitled3000 import platform
    from untitled3000.core import shell_command as sc
    from untitled3000.core.paths import is_frozen, shell_command_dir
    from untitled3000.ui import dialogs

    frame = ctx.window
    app = ctx.app
    windows = platform.IS_WINDOWS
    frozen = is_frozen()
    bin_dir = shell_command_dir()
    # the installer's {app}\bin (Windows): Setup's own launcher, left to Setup
    setup_bin = Path(sys.executable).parent / "bin" if windows and frozen else None
    user_path = platform.user_path()
    expand = platform.UserPath.expand if windows else (lambda s: s)
    inherited = platform.inherited_path()
    target = sc.launch_target(
        frozen=frozen, executable=sys.executable, environ=dict(os.environ), windows=windows
    )

    def job() -> sc.ShellCommandResult:
        if install:
            return sc.install(
                target,
                bin_dir,
                windows=windows,
                user_path=user_path,
                inherited_path=inherited,
                setup_bin_dir=setup_bin,
                expand=expand,
            )
        return sc.uninstall(
            bin_dir, windows=windows, user_path=user_path, setup_bin_dir=setup_bin, expand=expand
        )

    def done(fut: Any) -> None:
        def show() -> None:
            try:
                result: sc.ShellCommandResult = fut.result()
            except sc.ShellCommandError as e:
                dialogs.inform(frame if frame else None, str(e), error=True)
                return
            except Exception as e:
                logging.getLogger(__name__).exception("u3k command")
                dialogs.inform(frame if frame else None, f"Failed: {e}", error=True)
                return
            if windows and result.script.parent == bin_dir:
                # terminals the editor starts from now on find u3k as well
                env_path = os.environ.get("PATH", "")
                edit = sc.path_with if install else sc.path_without
                updated = edit(env_path, str(bin_dir), windows=True, expand=expand)
                if updated is not None:
                    os.environ["PATH"] = updated
            dialogs.inform(frame if frame else None, result.message)

        app.dispatcher.post(show)

    app.runtime.run_blocking(job).add_done_callback(done)


@commands.command("app.install_shell_command", title="Application: Install 'u3k' Command in PATH")
def install_shell_command(ctx: CommandContext) -> None:
    """Make ``u3k`` available in terminals (PowerShell, cmd, bash, zsh): ``u3k .`` opens the
    current folder, ``u3k file.py`` a file, in the running editor (or a new one). Windows: writes
    ``u3k.cmd`` into ``%LOCALAPPDATA%\\Untitled3000\\bin`` and adds that folder to your user
    PATH (nothing to do when Setup's task *Add the u3k command to PATH* already did).
    Linux / macOS: writes ``~/.local/bin/u3k`` (the AppImage, the app's program, or this
    Python with ``-m untitled3000`` when run from source) and says so when that folder is
    not on your PATH. Never replaces a ``u3k`` the editor did not write; running it again
    updates the launcher (e.g. after the AppImage or the portable folder moved)."""
    _run_shell_command_job(ctx, install=True)


@commands.command(
    "app.uninstall_shell_command", title="Application: Uninstall 'u3k' Command from PATH"
)
def uninstall_shell_command(ctx: CommandContext) -> None:
    """Remove the ``u3k`` launcher **Application: Install 'u3k' Command in PATH** wrote and,
    on Windows, its folder from your user PATH — nothing else. The launcher of Setup's task
    stays (run Setup again without the task, or uninstall the editor)."""
    _run_shell_command_job(ctx, install=False)


@commands.command("app.set_default_editor", title="Application: Set as Default Editor…")
def set_default_editor(ctx: CommandContext) -> None:
    """Open the Windows page for choosing default apps (*Settings → Apps → Default apps*), on
    the page of this editor where Windows 11 22H2 or later has one, so you can pick it for
    text and code file types (``.py``, ``.md``, ``.json`` …). Needs the installed editor with
    Setup's task *Offer Untitled 3000 for text and code files* (on by default): the portable
    zip, a run from source and other systems get a short message saying why. Nothing is
    changed for you — the choice stays yours."""
    from untitled3000 import platform
    from untitled3000.core import file_associations as fa
    from untitled3000.ui import dialogs

    frame = ctx.window
    app = ctx.app
    exe = sys.executable

    def job() -> fa.DefaultAppsAction:
        windows = platform.IS_WINDOWS
        action = fa.default_apps_action(
            windows=windows,
            registered=windows and platform.default_apps_registered(exe),
            build=platform.windows_build(),
        )
        if action.uri:
            platform.open_default_apps_settings(action.uri)
        return action

    def done(fut: Any) -> None:
        def show() -> None:
            import logging

            try:
                action: fa.DefaultAppsAction = fut.result()
            except Exception as e:
                logging.getLogger(__name__).exception("default apps settings")
                dialogs.inform(frame if frame else None, f"Failed: {e}", error=True)
                return
            if action.message:
                dialogs.inform(frame if frame else None, action.message)

        app.dispatcher.post(show)

    app.runtime.run_blocking(job).add_done_callback(done)
