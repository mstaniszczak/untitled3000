"""MicroPython as a window subsystem (``ui/subsystems.py``): the REPL and Device Files
panes, the board status field, its context keys and its shutdown — all registered through
the window's extension points (``ui/extensions.py``).

The per-window :class:`~untitled3000.ui.micropython.bridge.DeviceBridge` is provided as
``frame.ext.get("micropython")`` (``frame.micropython``); the commands live in
``ui/commands/micropython_cmds.py``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from untitled3000.ui.main_frame import MainFrame

CONTEXT_KEYS: dict[str, str] = {
    "repl_focus": "true when the focus is in the MicroPython REPL pane (it keeps typing, "
    "arrows, Tab, Ctrl+C / Ctrl+D / Ctrl+E …; other shortcuts stay global)",
    "micropython_connected": "true while this window is connected to a MicroPython board",
    "micropython_mounted": "true while a local folder is mounted on the board "
    "(MicroPython: Mount Project Folder on Board)",
    "micropython_flashing": "true while this window is flashing firmware to a board "
    "(MicroPython: Flash Firmware…; other board operations wait, Cancel Firmware Flashing "
    "is available)",
}

STATUS_FIELD = "device"  # the connection field of the status bar
BOARD_FIELD = "board"  # the board of the active file (ui/micropython/bridge.py)
TARGET_FIELD = "target"  # the active target, only with 2+ targets (ui/micropython/bridge.py)
MOUNT_FIELD = "mount"  # "mounted: <folder>" while a folder is mounted on the board


def install(frame: MainFrame) -> None:
    from untitled3000.ui.extensions import StatusField, WorkspaceHook
    from untitled3000.ui.micropython.bridge import DeviceBridge
    from untitled3000.ui.micropython.chart import ChartPane
    from untitled3000.ui.micropython.files import DeviceFilesPane
    from untitled3000.ui.micropython.imports import ImportChecks
    from untitled3000.ui.micropython.pinout import PinoutPane
    from untitled3000.ui.micropython.pins import PinChecks
    from untitled3000.ui.micropython.repl import ReplPane
    from untitled3000.ui.panes import PaneSpec

    ext = frame.ext
    repl = ReplPane(frame, frame)
    ext.add_pane(
        PaneSpec("repl", "MicroPython REPL", "bottom", (600, 240), visible=False),
        repl,
        on_shown=repl.ensure_built,
    )
    files = DeviceFilesPane(frame, frame)
    ext.add_pane(
        PaneSpec("device_files", "Device Files", "left", (280, 360), visible=False, position=3),
        files,
        on_shown=files.ensure_built,
    )
    pinout = PinoutPane(frame, frame)
    ext.add_pane(PaneSpec("pinout", "Pinout", "right", (380, 520), visible=False), pinout)
    ext.on_layout_change(pinout.layout_changed)  # shown: start; hidden: stop its timer
    ext.on_close(pinout.close)
    chart = ChartPane(frame, frame)  # the Live chart: free while hidden (no tap, no buffer)
    ext.add_pane(PaneSpec("mpy_chart", "Live chart", "bottom", (600, 240), visible=False), chart)
    ext.on_layout_change(chart.layout_changed)
    ext.on_close(chart.close)
    # before the bridge: it shows its first status at once (click → connect / port menu)
    ext.add_status_field(
        StatusField(STATUS_FIELD, 170, order=10, menu=lambda: bridge.status_menu())
    )

    # the board the active Python file is checked against; a click picks it
    def pick_board(_pos: Any) -> None:
        frame.run_command("micropython.select_board", None, "menu")

    ext.add_status_field(
        StatusField(BOARD_FIELD, 130, order=11, collapse_when_empty=True, on_click=pick_board)
    )

    # the project's active target (several targets only); a click picks it
    def pick_target(_pos: Any) -> None:
        frame.run_command("micropython.select_target", None, "menu")

    ext.add_status_field(
        StatusField(TARGET_FIELD, 140, order=12, collapse_when_empty=True, on_click=pick_target)
    )

    # a folder mounted on the board; a click unmounts it
    def unmount(_pos: Any) -> None:
        frame.run_command("micropython.unmount", None, "menu")

    ext.add_status_field(
        StatusField(MOUNT_FIELD, 170, order=13, collapse_when_empty=True, on_click=unmount)
    )
    # the board session is created on first use (connect / run / sync)
    bridge = DeviceBridge(frame, repl, files)
    ext.provide("micropython", bridge)
    pins = bridge.pins = PinChecks(
        bridge
    )  # pin diagnostics and hover for files that import machine
    imports = bridge.imports = ImportChecks(bridge)  # unknown imports, in the same store

    def keys(focus: Any) -> dict[str, Any]:
        return {
            "repl_focus": bridge.repl_has_focus(focus),
            "micropython_connected": bridge.connected,
            "micropython_mounted": bridge.mounted,
            "micropython_flashing": bridge.flashing,
        }

    ext.add_context_keys(keys)
    # closing the window while firmware is being written asks first (the bridge then stops it)
    ext.add_workspace_hook(WorkspaceHook(close_warnings=bridge.flash_close_warnings))

    def theme(t: Any) -> None:
        repl.apply_theme(t)
        files.apply_theme(t)

    ext.on_theme(theme)
    ext.on_close(imports.close)
    ext.on_close(pins.close)
    ext.on_layout_change(bridge.reapply_pane_names)  # a loaded layout brings its own captions
    ext.on_close(bridge.close)
