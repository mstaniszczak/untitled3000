"""MicroPython commands: connect / port, REPL and Device Files panes, run the current file
on the board, sync, upload / download, resets, stub advice (``ui/micropython/bridge.py``)."""

from __future__ import annotations

from typing import Any

from untitled3000.core import mpy_flash_ui
from untitled3000.core.commands import CommandContext, CommandSet, has_view

commands = CommandSet(owner="builtin")


def _mpy(ctx: CommandContext) -> Any:  # ui.micropython.bridge.DeviceBridge
    return ctx.window.micropython


def _connected(ctx: CommandContext) -> bool:
    return bool(_mpy(ctx).connected)


# -- connection ------------------------------------------------------------------------------
@commands.command("micropython.connect", title="MicroPython: Connect")
def connect(ctx: CommandContext, port: str | None = None) -> None:
    """Connect to the board: `port`, else the port picked for this project in the port
    picker, else `micropython.port` (project file first; `"auto"` = the first USB port that
    looks like a MicroPython board). Stops the running program (Ctrl+C) to read the board's
    version unless `micropython.interrupt_on_connect` is false."""
    _mpy(ctx).connect(port)


@commands.command("micropython.disconnect", title="MicroPython: Disconnect")
def disconnect(ctx: CommandContext) -> None:
    """Close the board's serial port (the board keeps running; the port is free for other
    tools) and stop automatic reconnecting."""
    _mpy(ctx).disconnect()


@commands.command("micropython.select_port", title="MicroPython: Select Port…")
def select_port(ctx: CommandContext) -> None:
    """Pick the board's serial port (likely MicroPython boards first) and connect. The
    choice is remembered for this project on this computer; "Auto-detect" forgets it."""
    _mpy(ctx).select_port()


@commands.command("micropython.select_board", title="MicroPython: Select Board…")
def select_board(ctx: CommandContext) -> None:
    """Pick the board your MicroPython files are checked against (pin numbers and
    capabilities): one of the known boards, or "Detect from device / default". Stored as
    `micropython.board` in the project's `.untitled/project.json` when a project is open,
    else in the user settings. A `# board: <name>` comment in a file wins over it."""
    _mpy(ctx).select_board()


@commands.command(
    "micropython.select_target",
    title="MicroPython: Select Target…",
    is_enabled=lambda c: len(_mpy(c).target_names) > 1,
)
def select_target(ctx: CommandContext, name: str | None = None) -> None:
    """Pick which of the project's MicroPython targets (`micropython.targets` in
    `.untitled/project.json`: one entry per board, each with its own sync root, board, port
    and device root) the sync, run, checks, device files, packages and board info act on.
    Pass `name` to skip the picker. The choice is remembered for this project on this
    computer (never written to the project file). Switching to a target on another port
    while connected asks to disconnect first."""
    _mpy(ctx).select_target(name)


# -- panes -----------------------------------------------------------------------------------
@commands.command(
    "micropython.toggle_repl",
    title="MicroPython: Toggle REPL",
    is_checked=lambda c: c.window.panes.is_shown("repl"),
)
def toggle_repl(ctx: CommandContext) -> None:
    """Show/hide the MicroPython REPL pane (a terminal on the board: typing, history,
    Tab completion, Ctrl+C / Ctrl+D / Ctrl+E, clickable tracebacks)."""
    w = ctx.window
    w.panes.toggle("repl")
    w.after_layout_change()


@commands.command("micropython.focus_repl", title="MicroPython: Focus REPL")
def focus_repl(ctx: CommandContext) -> None:
    """Show the REPL pane and put the keyboard focus into it (Escape goes back to the
    editor)."""
    _mpy(ctx).show_repl(focus=True)


@commands.command(
    "micropython.toggle_device_files",
    title="MicroPython: Toggle Device Files",
    is_checked=lambda c: c.window.panes.is_shown("device_files"),
)
def toggle_device_files(ctx: CommandContext) -> None:
    """Show/hide the Device Files pane: the board's filesystem (open = edit on the board,
    upload, download, new folder, rename, delete)."""
    w = ctx.window
    w.panes.toggle("device_files")
    w.after_layout_change()


def _files(ctx: CommandContext) -> Any:  # ui.micropython.files.DeviceFilesPane
    pane = ctx.window.device_files_pane
    pane.ensure_built()
    return pane


def _file_selected(ctx: CommandContext) -> bool:
    """Connected, and a board entry is selected (a menu or button names its row itself)."""
    if not _connected(ctx):
        return False
    return ctx.source in ("menu", "button") or bool(ctx.window.device_files_pane.has_selection())


@commands.command(
    "micropython.open_device_file",
    title="MicroPython: Open Selected Device File",
    is_enabled=_file_selected,
)
def open_device_file(ctx: CommandContext, path: str | None = None) -> None:
    """Open a file of the Device Files pane for editing on the board (saving writes it back
    to the board): `path`, else the selected one."""
    _files(ctx).open_selected(path)


@commands.command(
    "micropython.download_device_file",
    title="MicroPython: Download Selected Device File…",
    is_enabled=_file_selected,
)
def download_device_file(ctx: CommandContext, path: str | None = None) -> None:
    """Save a copy of a board file (`path`, else the one selected in the Device Files pane)
    on this computer."""
    _files(ctx).download_selected(path)


@commands.command(
    "micropython.upload_files",
    title="MicroPython: Upload Files to the Board…",
    is_enabled=_connected,
)
def upload_files(ctx: CommandContext, folder: str | None = None) -> None:
    """Pick local files and copy them into a board folder: `folder`, else the folder
    selected in the Device Files pane (the board's root when none is selected)."""
    _files(ctx).upload_dialog(folder)


@commands.command(
    "micropython.upload_selected_in_files",
    title="MicroPython: Upload Selected File or Folder from the Files Pane",
    is_enabled=_connected,
)
def upload_selected_in_files(ctx: CommandContext, folder: str | None = None) -> None:
    """Copy the file or folder selected in the project's Files pane into a board folder:
    `folder`, else the folder selected in the Device Files pane."""
    _files(ctx).upload_sidebar_selection(folder)


@commands.command(
    "micropython.new_device_folder",
    title="MicroPython: New Folder on the Board…",
    is_enabled=_connected,
)
def new_device_folder(ctx: CommandContext, folder: str | None = None) -> None:
    """Create a folder (asks for the name) in `folder`, else in the folder selected in the
    Device Files pane."""
    _files(ctx).new_folder(folder)


@commands.command(
    "micropython.rename_device_file",
    title="MicroPython: Rename Selected Device File…",
    is_enabled=_file_selected,
)
def rename_device_file(ctx: CommandContext, path: str | None = None) -> None:
    """Rename a file or folder on the board (asks for the new name): `path`, else the one
    selected in the Device Files pane."""
    _files(ctx).rename_selected(path)


@commands.command(
    "micropython.delete_device_file",
    title="MicroPython: Delete Selected Device File…",
    is_enabled=_file_selected,
)
def delete_device_file(ctx: CommandContext, path: str | None = None) -> None:
    """Delete a file or folder from the board (asks first; a folder goes with everything in
    it): `path`, else the one selected in the Device Files pane."""
    _files(ctx).delete_selected(path)


@commands.command(
    "micropython.refresh_device_files",
    title="MicroPython: Refresh Device Files",
)
def refresh_device_files(ctx: CommandContext) -> None:
    """Read the board's folder listing again (the Device Files pane); without a connection
    the pane is emptied and says so."""
    _files(ctx).refresh()


@commands.command(
    "micropython.toggle_pinout",
    title="MicroPython: Toggle Pinout Pane",
    is_checked=lambda c: c.window.panes.is_shown("pinout"),
)
def toggle_pinout(ctx: CommandContext) -> None:
    """Show/hide the Pinout pane: the GPIO table of the board of the active file (ADC,
    touch, DAC, input-only and strapping / flash pin notes) with the pins the file uses;
    click a use to jump to it. The board comes from the file's `# board:` comment, the
    `micropython.board` setting or the connected board; the pane has a picker for it. Does
    nothing while hidden."""
    w = ctx.window
    w.panes.toggle("pinout")
    w.after_layout_change()


def _chart_shown(ctx: CommandContext) -> bool:
    return bool(ctx.window.panes.is_shown("mpy_chart"))


@commands.command(
    "micropython.toggle_live_chart",
    title="MicroPython: Toggle Live Chart",
    is_checked=_chart_shown,
)
def toggle_live_chart(ctx: CommandContext) -> None:
    """Show/hide the Live chart pane: a chart of the numbers the program on the board
    prints (`1 2 3`, `1,2,3` or `temp:21.5 hum=40` per line; anything else is ignored),
    drawn as they arrive. Pause, time window, series on/off, clear, Export CSV. While the
    pane is hidden nothing is parsed or kept."""
    w = ctx.window
    w.panes.toggle("mpy_chart")
    w.after_layout_change()


@commands.command(
    "micropython.export_chart_csv",
    title="MicroPython: Export Live Chart as CSV…",
    is_enabled=_chart_shown,
)
def export_chart_csv(ctx: CommandContext) -> None:
    """Save the samples in the Live chart's buffer (not only the visible window) as a CSV
    file: `time_s` and one column per series, an empty field is a gap."""
    ctx.window.panes.pane("mpy_chart").window.export_csv()


@commands.command(
    "micropython.clear_live_chart",
    title="MicroPython: Clear Live Chart",
    is_enabled=_chart_shown,
)
def clear_live_chart(ctx: CommandContext) -> None:
    """Empty the Live chart's buffer and start the series list and the time axis over."""
    ctx.window.panes.pane("mpy_chart").window.clear()


# -- run -------------------------------------------------------------------------------------
@commands.command(
    "micropython.run_current_file",
    title="MicroPython: Run Current File on the Board",
    is_enabled=has_view,
)
def run_current_file(ctx: CommandContext) -> None:
    """Run the active tab's text on the board without copying it (like `mpremote run`;
    connects first if needed). Output streams into the REPL pane, traceback lines link to
    the project files; stop it with Ctrl+C in the REPL or MicroPython: Stop."""
    if ctx.view is not None:
        _mpy(ctx).run_view(ctx.view)


@commands.command("micropython.stop", title="MicroPython: Stop (Ctrl+C)", is_enabled=_connected)
def stop(ctx: CommandContext) -> None:
    """Stop what runs on the board: the file started with Run Current File, a program
    running in the REPL (`main.py`) — KeyboardInterrupt — or a file transfer / sync."""
    _mpy(ctx).stop()


@commands.command("micropython.soft_reset", title="MicroPython: Soft Reset", is_enabled=_connected)
def soft_reset(ctx: CommandContext) -> None:
    """Restart the board's interpreter (like Ctrl+D in the REPL): `boot.py` and `main.py`
    run again, their output appears in the REPL."""
    _mpy(ctx).soft_reset()


@commands.command(
    "micropython.read_board_modules",
    title="MicroPython: Read Board Modules",
    is_enabled=_connected,
)
def read_board_modules(ctx: CommandContext) -> None:
    """Ask the connected board which modules its firmware has (`help('modules')`, one quick
    round trip, stored per board and firmware). The import check then judges the imports of
    your files against that exact list instead of the built-in list of the port. It is also
    read from the stored copy at every connect. Never stops a running program: when the board
    is busy or may be running one, it says so and does nothing."""
    _mpy(ctx).read_board_modules()


@commands.command("micropython.hard_reset", title="MicroPython: Hard Reset", is_enabled=_connected)
def hard_reset(ctx: CommandContext) -> None:
    """Reboot the board (`machine.reset()`), wait up to `micropython.reconnect_timeout_s`
    for it to come back and reconnect."""
    _mpy(ctx).hard_reset()


@commands.command("micropython.board_info", title="MicroPython: Board Info")
def board_info(ctx: CommandContext) -> None:
    """Show what the board says about itself: firmware version and build, machine, free RAM,
    flash total / free, CPU frequency and the `.mpy` format it loads. Read only when you ask;
    when a program is running on the board you are asked first, because reading stops it."""
    _mpy(ctx).board_info()


# -- files -----------------------------------------------------------------------------------
@commands.command("micropython.sync", title="MicroPython: Sync Project to the Board…")
def sync(ctx: CommandContext) -> None:
    """Copy new and changed files of `micropython.sync_root` (e.g. `esp32` for a project
    subfolder) to `micropython.device_root`: compares with the board first (size + SHA-256
    computed on the board), shows the plan (uploads / deletes to confirm, unchanged files),
    then uploads with progress."""
    _mpy(ctx).sync()


@commands.command(
    "micropython.mount",
    title="MicroPython: Mount Project Folder on Board",
    is_enabled=lambda c: _connected(c) and not _mpy(c).mounted,
)
def mount(ctx: CommandContext) -> None:
    """Let the connected board use the files of `micropython.sync_root` (of the active target)
    straight from this computer, without copying them: the folder appears on the board as
    `/remote`, which is its current directory, so `import` finds your modules there and Run
    Current File uses them. Read-only unless `micropython.mount_writable`; stays mounted over
    soft resets; ends with Hard Reset, Disconnect or Unmount. Needs a serial or socket
    connection (not WebREPL) and is slow over serial: each file is read over the cable."""
    _mpy(ctx).mount()


@commands.command(
    "micropython.unmount",
    title="MicroPython: Unmount Project Folder",
    is_enabled=lambda c: bool(_mpy(c).mounted),
)
def unmount(ctx: CommandContext) -> None:
    """End the mount: `/remote` disappears from the board and its current directory is `/`
    again. The board's own files were never touched."""
    _mpy(ctx).unmount()


@commands.command("micropython.edit_secrets", title="MicroPython: Edit Secrets…")
def edit_secrets(ctx: CommandContext) -> None:
    """Add, replace or delete the secrets of this project and target (Wi-Fi password, API
    keys): names and values, shown masked. They are kept in the system's credential store
    (not in the project, the settings or the logs); sync writes them to the board as
    `NAME = 'value'` lines in `micropython.secrets_file` (default `secrets.py`), which is never
    a file in your project. Without a credential store (no keychain) it says so and changes
    nothing."""
    _mpy(ctx).edit_secrets()


@commands.command(
    "micropython.upload_current_file",
    title="MicroPython: Upload Current File",
    is_enabled=has_view,
)
def upload_current_file(ctx: CommandContext) -> None:
    """Write the active tab's text (saved or not) to the board: to its place under
    `micropython.device_root` when the file is inside the sync root, else asks for the
    board path."""
    if ctx.view is not None:
        _mpy(ctx).upload_view(ctx.view)


@commands.command("micropython.download_file", title="MicroPython: Download File…")
def download_file(ctx: CommandContext) -> None:
    """Pick a file on the board and save a copy on this computer."""
    from untitled3000.ui.micropython import dialogs
    from untitled3000.ui.palette import QuickItem

    w = ctx.window
    br = _mpy(ctx)

    def listed(entries: list[Any]) -> None:
        items = [QuickItem(e.path, f"{e.size} B", e) for e in entries if not e.is_dir]
        if not items:
            w.set_status_message("MicroPython: no files on the board")
            return

        def chosen(it: QuickItem) -> None:
            e = it.payload
            local = dialogs.choose_save_path(w, e.name, w.project_root)
            if local is not None:
                br.download(e.path, local)

        w.quick_panel().show(items, chosen, placeholder="Download a file from the board…")

    br.walk("/", listed)


# -- firmware --------------------------------------------------------------------------------
@commands.command(
    "micropython.flash_firmware",
    title="MicroPython: Flash Firmware…",
    is_enabled=lambda c: not mpy_flash_ui.LOCK.active,
)
def flash_firmware(ctx: CommandContext) -> None:
    """Write MicroPython firmware to a board. Pick the board, the firmware file (`.bin` for
    ESP32 boards, `.uf2` for the Raspberry Pi Pico), the serial port (ESP32: optionally erase
    the flash first, which removes the board's files) or the BOOTSEL drive (Pico). The file
    is checked against the board first; flashing asks once, shows progress in the status bar,
    closes the REPL connection while it runs and reconnects afterwards. esptool runs from a
    private environment created on first use (needs internet once)."""
    _mpy(ctx).flash_controller().start()


@commands.command(
    "micropython.cancel_flash",
    title="MicroPython: Cancel Firmware Flashing",
    is_enabled=lambda c: bool(_mpy(c).flashing),
)
def cancel_flash(ctx: CommandContext) -> None:
    """Stop the firmware flash that is running (asks first: a board stopped in the middle of
    the write may be left without working firmware until it is flashed again)."""
    _mpy(ctx).flash_controller().request_cancel()


# -- tests without a board ---------------------------------------------------------------------
def _can_test(ctx: CommandContext) -> bool:
    return ctx.window.project_root is not None


def _can_test_file(ctx: CommandContext) -> bool:
    return ctx.window.project_root is not None and ctx.view is not None


def _tests_running(ctx: CommandContext) -> bool:
    return bool(_mpy(ctx).unit_tests().running)


@commands.command(
    "micropython.run_tests",
    title="MicroPython: Run Tests (No Board)",
    is_enabled=_can_test,
)
def run_tests(ctx: CommandContext) -> None:
    """Run the project's MicroPython tests on this computer with the unix port of MicroPython
    (no board needed): every file matching `micropython.test_glob` (default
    `tests/test_*.py`), `unittest.TestCase` classes. The default runner is Docker (the
    official `micropython/unix` image: no network, the project read-only; downloaded once after
    you confirm, about 330 MB); `micropython.unix_runner` = `command` uses a `micropython`
    program (`micropython.unix_command`, e.g. `wsl -e micropython`). The first run downloads
    `unittest` from micropython-lib into the cache. The run shows in the Debug Console,
    failures become Problems rows (cleared by the next run) and the results are written as
    JUnit XML to `.untitled/local/mpy-tests.xml`. `machine` and other board modules do not
    exist on the unix port: fake them in the tests."""
    _mpy(ctx).unit_tests().run_all()


@commands.command(
    "micropython.run_test_file",
    title="MicroPython: Run Current Test File (No Board)",
    is_enabled=_can_test_file,
)
def run_test_file(ctx: CommandContext) -> None:
    """Like Run Tests (No Board), but only the file of the active tab (it must be saved; the
    saved version runs). The file does not have to match `micropython.test_glob`."""
    view = ctx.view
    if view is not None:
        _mpy(ctx).unit_tests().run_file(view.buffer.path)


@commands.command(
    "micropython.cancel_tests",
    title="MicroPython: Cancel Tests",
    is_enabled=_tests_running,
)
def cancel_tests(ctx: CommandContext) -> None:
    """Stop the running unix-port tests: the process (and the Docker container) is killed;
    the Problems rows of the earlier run were already cleared."""
    _mpy(ctx).unit_tests().cancel()


# -- packages --------------------------------------------------------------------------------
def _has_project(ctx: CommandContext) -> bool:
    return ctx.window.project_root is not None


@commands.command(
    "micropython.install_package",
    title="MicroPython: Install Package (mip)…",
    is_enabled=_has_project,
)
def install_package(ctx: CommandContext, spec: str | None = None) -> None:
    """Install a micropython-lib package into `lib/` of the sync root (the board needs no
    network: the next sync uploads it). Pick from the package index (`micropython.mip_index`)
    or choose "Other source…" for `name@version`, `github:org/repo[/path][@ref]`,
    `gitlab:…`, `codeberg:…` or an https link to a package.json / .py / .mpy. Dependencies
    are installed too; files are `.mpy` for a connected board (its bytecode version), else
    `.py`. Files are checked against their published hash; what was installed is recorded
    in `.untitled/project.json` (`micropython.packages`). Pass `spec` to skip the picker."""
    _mpy(ctx).packages().install(spec)


@commands.command(
    "micropython.remove_package",
    title="MicroPython: Remove Package…",
    is_enabled=_has_project,
)
def remove_package(ctx: CommandContext) -> None:
    """Pick an installed package and delete its files from `lib/` (a file you changed is
    kept and reported); the package leaves the project's list. The board keeps its copy
    until a sync that deletes board files (`micropython.sync_delete_remote`)."""
    _mpy(ctx).packages().remove()


@commands.command(
    "micropython.restore_packages",
    title="MicroPython: Restore Packages…",
    is_enabled=_has_project,
)
def restore_packages(ctx: CommandContext) -> None:
    """Install the project's recorded packages again (missing files only) and check every
    file against the sha256 recorded when it was installed. A folder that is not trusted
    asks first, naming the places the packages would be downloaded from."""
    _mpy(ctx).packages().restore()


@commands.command(
    "micropython.list_packages",
    title="MicroPython: List Packages",
    is_enabled=_has_project,
)
def list_packages(ctx: CommandContext) -> None:
    """Show the packages recorded in the project (version, source, files) and which of their
    files are missing or changed in `lib/`. Downloads nothing."""
    _mpy(ctx).packages().show_list()


# -- help ------------------------------------------------------------------------------------
@commands.command("micropython.stubs_help", title="MicroPython: Type Stubs for the Board…")
def stubs_help(ctx: CommandContext) -> None:
    """Show which type stub package matches the connected board (`machine`, `network` …
    for completion and type checking), the command to install it into the project's
    `typings/` folder and the basedpyright setting. Installs nothing."""
    from untitled3000.ui.micropython import dialogs

    dialogs.show_text(ctx.window, "MicroPython type stubs", _mpy(ctx).stubs_text())
