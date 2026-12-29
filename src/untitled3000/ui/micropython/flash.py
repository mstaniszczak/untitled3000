"""MicroPython: Flash Firmware… — the dialog and the controller (``FlashController``, one per
window, ``bridge.flash_controller()``).

Flow: :meth:`FlashController.start` asks :class:`FlashDialog` (no I/O on the GUI thread: ports,
BOOTSEL drives and the firmware check run on the AsyncRuntime) → confirms once → runs the
service (``services/micropython/flash``) with a status-bar progress ("Flashing ESP32-S3: writing
43 % — click to cancel") → shows the result.

The device session on the flashed port is closed through the service's ``before`` hook. It is
reopened from the result handler rather than ``after``: only there is the outcome known, and
a board that failed after esptool started writing (no firmware, no REPL) is better left
disconnected with a message than waited for. While a flash runs every other board operation of
the window refuses politely (``DeviceBridge._connect_coro``); the application has one flash at a
time (:data:`~untitled3000.core.mpy_flash_ui.LOCK`).

Pure decisions (what the dialog allows, texts) live in ``core/mpy_flash_ui.py``.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import wx

from untitled3000.core import mpy_flash_ui as flash_ui
from untitled3000.core.async_bridge import Cancellable, run_async
from untitled3000.core.mpy_board_resolve import resolve_board
from untitled3000.core.mpy_boards import BOARDS, Board
from untitled3000.core.mpy_flash import DEFAULT_BAUD, Uf2Drive, drives_for_board, flash_method
from untitled3000.ui.micropython import dialogs

if TYPE_CHECKING:
    from untitled3000.core.mpy_firmware_index import FirmwareFile
    from untitled3000.services.micropython import PortInfo
    from untitled3000.services.micropython.flash import (
        DownloadedFirmware,
        EsptoolEnv,
        FlashProgress,
        FlashResult,
    )
    from untitled3000.services.micropython.flash.download import Http
    from untitled3000.services.micropython.flash.models import FlashCancel
    from untitled3000.ui.micropython.bridge import DeviceBridge

log = logging.getLogger(__name__)

FOLDER_KEY = "micropython.flash_folder"  # GlobalState.misc: where Browse… looked last
RECONNECT_MIN_S = 10.0  # waiting for the board to come back: at least this long
RECONNECT_DELAYS = (0.5, 1.0, 2.0, 3.0, 5.0)


@dataclass(frozen=True, slots=True)
class FlashRequest:
    """What the dialog collected."""

    board: str  # an id of BOARDS
    firmware: Path
    port: str = ""  # esptool boards
    drive: str = ""  # UF2 boards: the BOOTSEL drive's root
    erase: bool = False
    baud: int = DEFAULT_BAUD


@dataclass
class _Outcome:
    result: FlashResult
    env_failed: bool = False  # the esptool environment could not be built (offer Retry)


def _same_port(a: str, b: str) -> bool:
    return bool(a.strip()) and a.strip().casefold() == b.strip().casefold()


def _has_page(board: Board) -> bool:
    """The board has a valid micropython.org page name (the Download… button needs it)."""
    from untitled3000.core.mpy_firmware_index import BadBoardName, page_url

    try:
        page_url(board.firmware_board or "")
    except BadBoardName:
        return False
    return True


# == the controller ===========================================================================
class FlashController:
    """Runs one flash at a time for a window (see the module doc)."""

    def __init__(self, bridge: DeviceBridge) -> None:
        self.bridge = bridge
        self.frame = bridge.frame
        self.app = bridge.app
        self.owner = id(bridge)
        # seams for tests (nothing here touches a real port or the network)
        self.env: EsptoolEnv | None = None
        self.esptool_cmd: Sequence[str] | None = None
        self.extra_env: dict[str, str] | None = None
        self.drive_roots: Callable[[], Iterable[str]] | None = None
        self.http: Http | None = None  # the firmware download's HTTP layer (None: the real one)
        self.firmware_cache: Path | None = None  # None: the user cache folder
        self.last_request: FlashRequest | None = None
        self.last_result: FlashResult | None = None
        self.phase = ""  # "", "preparing", "connecting", …, "reconnecting"
        self._board: Board | None = None
        self._cancel: Any = None  # FlashCancel
        self._task: asyncio.Task[Any] | None = None
        self._future: Any = None
        self._reconnect_future: Any = None
        self._target: str | None = None  # the port to reopen afterwards
        self._touched = False  # esptool / the copy started writing: the board is in flux
        self._cancelling = False
        self._pending: _Outcome | None = None

    # -- state ------------------------------------------------------------------------------
    @property
    def active(self) -> bool:
        return flash_ui.LOCK.held_by(self.owner)

    def close_warnings(self) -> list[str]:
        return [flash_ui.CLOSE_WARNING] if self.active else []

    def close(self) -> None:
        """The window closes (after the user confirmed): stop cleanly — esptool is killed by
        the service, a copy stops between chunks."""
        if not self.active:
            return
        self._stop(quiet=True)
        flash_ui.LOCK.release(self.owner)

    # -- the dialog's data ------------------------------------------------------------------
    def preselected_board(self) -> str:
        """The board of the active file / setting / connected device; "" when that is only the
        default fallback."""
        b = self.bridge
        view = self.frame.active_view()
        if view is not None and view.buffer.syntax == "python":
            res = b.board_for(view)
        else:
            machine = b.info.machine if b.connected and b.info is not None else ""
            res = resolve_board(setting=b.board_setting(), machine=machine)
        return flash_ui.preselect_board(res.source, res.board)

    def folder(self) -> str:
        last = self.app.state.misc.get(FOLDER_KEY)
        if isinstance(last, str) and last:
            return last
        root = self.frame.project_root
        return str(root) if root is not None else ""

    def remember_folder(self, path: Path) -> None:
        self.app.state.misc[FOLDER_KEY] = str(path.parent)

    def ports_coro(self) -> Any:
        """Ports (likely boards first) and the preferred one: the connected port, else the
        remembered / configured one. Create on the GUI thread, await on the loop."""
        snap, root = self.bridge._snapshot()  # pyright: ignore[reportPrivateUsage]
        connected = self.bridge.port if self.bridge.connected else ""

        async def go() -> tuple[list[PortInfo], str]:
            from untitled3000.services.micropython import list_ports_async

            r = await self.bridge._resolve(snap, root)  # pyright: ignore[reportPrivateUsage]
            ports = sorted(await list_ports_async(), key=lambda p: not p.likely_micropython)
            preferred = connected or r.remembered_port or r.settings.port
            return ports, "" if preferred == "auto" else preferred

        return go()

    def drives_coro(self, board: Board) -> Any:
        roots = self.drive_roots

        async def go() -> list[Uf2Drive]:
            from untitled3000.services.micropython.flash import list_uf2_drives

            found = await list_uf2_drives(list(roots()) if roots is not None else None)
            return drives_for_board(board, found)

        return go()

    def firmware_list_coro(self, board: Board) -> Any:
        """The files of the board's micropython.org page (create on the GUI thread, await on
        the loop)."""
        from untitled3000.services.micropython.flash import list_firmware_async

        return list_firmware_async(board, self.http)

    def firmware_download_coro(
        self, file: FirmwareFile, on_chunk: Callable[[int, int | None], None], cancel: FlashCancel
    ) -> Any:
        from untitled3000.services.micropython.flash import download_firmware_async

        return download_firmware_async(
            file, self.http, root=self.firmware_cache, on_chunk=on_chunk, cancel=cancel
        )

    @staticmethod
    def validate_coro(board: Board, path: Path) -> Any:
        from untitled3000.services.micropython.flash import validate_firmware

        return validate_firmware(board, path)

    # -- commands ---------------------------------------------------------------------------
    def start(self) -> None:
        """``micropython.flash_firmware``: dialog → confirm → flash."""
        if flash_ui.LOCK.active:
            self.frame.set_status_message("MicroPython: a firmware flash is already running")
            return
        req = dialogs.flash_firmware(self.frame, self)
        if req is None:
            return
        board = BOARDS[req.board]
        uf2 = flash_method(board) == "uf2"
        text = flash_ui.confirm_text(
            board.name, req.drive if uf2 else req.port, erase=req.erase and not uf2, uf2=uf2
        )
        if not dialogs.confirm(self.frame, text, action="Flash"):
            return
        self.begin(req)

    def request_cancel(self) -> None:
        """``micropython.cancel_flash``: ask, then stop."""
        if not self.active:
            self.frame.set_status_message("MicroPython: no firmware flash is running")
            return
        if self._cancelling:
            return
        if self.phase == "reconnecting":  # the flash is over: just stop waiting
            self._stop_reconnect_wait()
            return
        if not dialogs.confirm(self.frame, flash_ui.CANCEL_CONFIRM, action="Stop flashing"):
            return
        if not self.active or self._cancelling:
            return  # it ended while the question was open
        self._cancelling = True
        self.frame.set_status_message("MicroPython: stopping the flash…", timeout=0)
        self._stop(quiet=False)

    # -- running ----------------------------------------------------------------------------
    def _session_target(self, req: FlashRequest, uf2: bool) -> str | None:
        """The port to reopen afterwards: the connected (or reconnecting) session when it is on
        the flashed port; for a UF2 board (in BOOTSEL it has no port) the one it had."""
        b = self.bridge
        port = b.port
        if not port:
            return None
        if uf2:
            return port if (b.connected or b.reconnecting or b.lost) else None
        s = b.session
        mine = {port, s.port, s.resolved_port} if s is not None else {port}
        if (b.connected or b.reconnecting) and any(_same_port(m, req.port) for m in mine if m):
            return port
        return None

    def begin(self, req: FlashRequest) -> None:
        from untitled3000.services.micropython.flash import (
            EsptoolEnv,
            FlashCancel,
            FlashEnvError,
            FlashResult,
            flash_esp,
            flash_uf2,
        )

        b = self.bridge
        if not flash_ui.LOCK.acquire(self.owner):
            self.frame.set_status_message("MicroPython: a firmware flash is already running")
            return
        board = BOARDS[req.board]
        uf2 = flash_method(board) == "uf2"
        self.last_request, self.last_result = req, None
        self._board = board
        self._touched = False
        self._cancelling = False
        self._target = self._session_target(req, uf2)
        self.phase = "starting"
        if self._target is not None:
            b._stop_reconnect()  # pyright: ignore[reportPrivateUsage]
            b.lost = False
        cancel = FlashCancel()
        self._cancel = cancel
        dispatcher = self.app.dispatcher
        key = ("micropython-flash", self.owner)

        def progress(ev: FlashProgress) -> None:  # loop thread
            if ev.phase in ("erasing", "writing", "verifying", "resetting"):
                self._touched = True
            dispatcher.post_latest(key, lambda: self._on_progress(ev))

        async def before() -> None:
            if self._target is None:
                return
            s = b.session
            if s is not None and s.state != "disconnected":
                await s.disconnect()

        async def work() -> _Outcome:
            self._task = asyncio.current_task()
            try:
                if uf2:
                    res = await flash_uf2(
                        board,
                        req.firmware,
                        req.drive,
                        progress=progress,
                        cancel=cancel,
                        before=before,
                    )
                    return _Outcome(res)
                if self.env is None:
                    self.env = EsptoolEnv()
                env = self.env
                try:
                    await env.ensure(lambda line: self._prep(progress))
                except FlashEnvError as e:
                    return _Outcome(FlashResult("failed", str(e)), env_failed=True)
                res = await flash_esp(
                    board,
                    req.port,
                    req.firmware,
                    env=env,
                    progress=progress,
                    erase=req.erase,
                    baud=req.baud,
                    cancel=cancel,
                    before=before,
                    esptool_cmd=self.esptool_cmd,
                    extra_env=self.extra_env,
                )
                return _Outcome(res)
            except asyncio.CancelledError:
                if self.phase == "preparing" and not b.closed:
                    return _Outcome(FlashResult("cancelled", "Cancelled: nothing was written."))
                raise

        self._show(f"Flashing {board.name}: starting…")
        b.update_status()
        self._future = run_async(
            self.app.runtime, dispatcher, work(), on_done=self._done, on_error=self._crashed
        )

    def _prep(self, progress: Callable[[FlashProgress], None]) -> None:
        from untitled3000.services.micropython.flash import FlashProgress

        self.phase = "preparing"
        progress(FlashProgress("preparing", None, flash_ui.PREPARING_TEXT))

    def _stop(self, *, quiet: bool) -> None:
        cancel = self._cancel
        if cancel is not None:
            cancel.cancel()
        if self.phase == "preparing" and self._task is not None:
            self.app.runtime.call_soon(self._task.cancel)
        self._stop_reconnect_wait()
        if quiet:
            self._future = None

    def _stop_reconnect_wait(self) -> None:
        f, self._reconnect_future = self._reconnect_future, None
        if f is not None:
            f.cancel()
            if self.phase == "reconnecting" and self._pending is not None:
                self._finish(self._pending, False)

    # -- progress / result ------------------------------------------------------------------
    def _show(self, text: str) -> None:
        self.frame.set_status_action(
            f"{text} — click to cancel", self.request_cancel, timeout=0, polite=True
        )

    def _on_progress(self, ev: FlashProgress) -> None:
        if not self.active or self._board is None or self.bridge.closed:
            return
        if self.phase == "reconnecting":
            return
        self.phase = ev.phase
        self._show(flash_ui.progress_text(self._board.name, ev.phase, ev.percent))

    def _crashed(self, exc: BaseException) -> None:
        log.error("firmware flashing failed unexpectedly", exc_info=exc)
        self._release()
        if not self.bridge.closed:
            self.frame.show_error(f"MicroPython: flashing failed: {exc!r}")

    def _release(self) -> None:
        flash_ui.LOCK.release(self.owner)
        self.phase = ""
        self._cancelling = False
        self._future = None
        self._reconnect_future = None
        if not self.bridge.closed:
            self.bridge.update_status()

    def _done(self, out: _Outcome) -> None:  # GUI thread
        res = out.result
        self.last_result = res
        self._pending = out
        if self.bridge.closed or not self.active:
            self._release()
            return
        target = self._target
        if target is not None and (res.ok or not self._touched):
            self.phase = "reconnecting"
            self._show(f"Waiting for the board on {target}")
            self._reconnect_future = self._reconnect(target, lambda ok: self._finish(out, ok))
        else:
            self._finish(out, None)

    def _reconnect(self, target: str, then: Callable[[bool], None]) -> Any:
        """Reopen the session on ``target``, waiting for the port to reappear (native-USB
        boards re-enumerate after the flash)."""
        b = self.bridge
        snap, root = b._snapshot()  # pyright: ignore[reportPrivateUsage]

        async def go() -> bool:
            r = await b._resolve(snap, root)  # pyright: ignore[reportPrivateUsage]
            deadline = time.monotonic() + max(
                RECONNECT_MIN_S, float(r.settings.reconnect_timeout_s)
            )
            attempt = 0
            while True:
                try:
                    await b._connect_coro(snap, root, target, flash_ok=True)  # pyright: ignore[reportPrivateUsage]
                    return True
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    log.debug("flash: reconnect attempt %d: %s", attempt, e)
                delay = RECONNECT_DELAYS[min(attempt, len(RECONNECT_DELAYS) - 1)]
                attempt += 1
                if time.monotonic() + delay > deadline:
                    return False
                await asyncio.sleep(delay)

        def failed(exc: BaseException) -> None:
            then(False)

        return run_async(self.app.runtime, self.app.dispatcher, go(), on_done=then, on_error=failed)

    def _finish(self, out: _Outcome, reconnected: bool | None) -> None:
        if not self.active:
            return
        res, req, board = out.result, self.last_request, self._board
        target = self._target
        self._release()
        if self.bridge.closed or req is None or board is None:
            return
        frame, b = self.frame, self.bridge
        if reconnected is False and b.connected:
            reconnected = True  # connected after all (the cancel of the wait raced the connect)
        if res.ok:
            msg = f"MicroPython: {board.name} flashed"
            if reconnected:
                msg += f"; reconnected to {b.port}"
            elif reconnected is False:
                msg += f"; the board did not come back on {target} — Connect when it is ready"
            if res.warnings:
                msg += f" ({' '.join(res.warnings)})"
            frame.set_status_message(msg, timeout=10)
            b.repl.info(msg)
            self.remember_folder(req.firmware)
            return
        if res.status == "cancelled":
            msg = f"MicroPython: {res.message}"
            frame.show_error(msg)
            b.repl.info(msg)
            return
        msg = res.message
        if self._touched and target is not None:
            msg += " The REPL stays disconnected until the board works again."
        frame.set_status_message("MicroPython: flashing failed", timeout=6)
        b.repl.info(f"Flashing {board.name} failed: {res.message}")
        retry = dialogs.show_flash_failure(
            frame, msg, flash_ui.troubleshooting_hint(res.message), res.log, retry=out.env_failed
        )
        if retry:
            self.begin(req)


# == the dialog ===============================================================================
class FlashDialog(wx.Dialog):
    """Board, firmware file, port / BOOTSEL drive, options. :meth:`build_request` is what
    the Flash button returns; the button is enabled by ``core.mpy_flash_ui.can_flash``."""

    def __init__(self, parent: wx.Window | None, ctl: FlashController) -> None:
        super().__init__(
            parent,
            title="Flash MicroPython Firmware",
            style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER,
        )
        self.ctl = ctl
        self._alive = True
        self._boards = list(BOARDS.values())
        self._ports: list[PortInfo] = []
        self._port_shown: dict[str, str] = {}  # the text in the combo box -> the device name
        self._drives: list[Uf2Drive] = []
        self._preferred_port = ""
        self._fw_errors: tuple[str, ...] | None = None
        self._fw_warnings: tuple[str, ...] = ()
        self._fw_seq = 0
        self._fw_timer: Cancellable | None = None
        self._ports_loaded = False

        self.board = wx.Choice(
            self, choices=["Choose the board…", *[f"{b.name}  ({b.id})" for b in self._boards]]
        )
        self.firmware = wx.TextCtrl(self, size=(380, -1))
        self.browse = wx.Button(self, label="Browse…")
        self.download = wx.Button(self, label="Download…")
        self.download.SetToolTip(
            "Fetch the firmware from the official micropython.org page of the board "
            "(only when you click Download in the next window)"
        )
        self.download.Disable()
        self.check = wx.StaticText(self, label="")
        self.source_note = wx.StaticText(self, label="")  # what protected a downloaded file
        self._downloaded: Path | None = None
        self.download_dialog: Any = None  # the open sub-dialog (tests drive it)
        self.link = wx.StaticText(self, label=f"Download firmware: {flash_ui.DOWNLOAD_URL}")
        self.link.SetForegroundColour(wx.Colour(0, 90, 200))
        self.link.SetCursor(wx.Cursor(wx.CURSOR_HAND))
        self.link.SetToolTip("Opens the MicroPython download page in your browser")

        # esptool boards
        self.esp_panel = wx.Panel(self)
        self.port = wx.ComboBox(self.esp_panel, style=wx.CB_DROPDOWN, size=(300, -1))
        self.refresh_ports = wx.Button(self.esp_panel, label="Refresh")
        self.erase = wx.CheckBox(self.esp_panel, label="Erase flash first")
        self.erase_note = wx.StaticText(
            self.esp_panel,
            label="Erasing removes all files on the board (boot.py, main.py, your programs).",
        )
        self.baud = wx.Choice(self.esp_panel, choices=[str(v) for v in flash_ui.BAUDS])
        self.baud.SetSelection(0)
        # UF2 boards
        self.uf2_panel = wx.Panel(self)
        self.drive = wx.Choice(self.uf2_panel, size=(300, -1))
        self.refresh_drives = wx.Button(self.uf2_panel, label="Refresh")
        self.drive_help = wx.StaticText(self.uf2_panel, label="")

        self.reason = wx.StaticText(self, label="")
        self.flash_button = wx.Button(self, wx.ID_OK, "Flash")
        self.cancel_button = wx.Button(self, wx.ID_CANCEL, "Cancel")
        self.flash_button.Disable()
        self._layout()
        self._bind()
        sel = ctl.preselected_board()
        if sel:
            self.board.SetSelection(1 + [b.id for b in self._boards].index(sel))
        self._board_changed()
        self._load_ports()

    # -- layout / events --------------------------------------------------------------------
    def _layout(self) -> None:
        grid = wx.FlexGridSizer(0, 3, 6, 8)
        grid.AddGrowableCol(1)
        grid.Add(wx.StaticText(self, label="Board:"), 0, wx.ALIGN_CENTER_VERTICAL)
        grid.Add(self.board, 1, wx.EXPAND)
        grid.AddSpacer(0)
        grid.Add(wx.StaticText(self, label="Firmware file:"), 0, wx.ALIGN_CENTER_VERTICAL)
        grid.Add(self.firmware, 1, wx.EXPAND)
        files = wx.BoxSizer(wx.HORIZONTAL)
        files.Add(self.browse, 0, wx.RIGHT, 4)
        files.Add(self.download)
        grid.Add(files)
        grid.AddSpacer(0)
        grid.Add(self.check, 1, wx.EXPAND)
        grid.AddSpacer(0)
        grid.AddSpacer(0)
        grid.Add(self.source_note, 1, wx.EXPAND)
        grid.AddSpacer(0)

        esp = wx.FlexGridSizer(0, 3, 6, 8)
        esp.AddGrowableCol(1)
        esp.Add(wx.StaticText(self.esp_panel, label="Port:"), 0, wx.ALIGN_CENTER_VERTICAL)
        esp.Add(self.port, 1, wx.EXPAND)
        esp.Add(self.refresh_ports)
        esp.Add(wx.StaticText(self.esp_panel, label="Baud rate:"), 0, wx.ALIGN_CENTER_VERTICAL)
        esp.Add(self.baud)
        esp.AddSpacer(0)
        esp.AddSpacer(0)
        esp.Add(self.erase)
        esp.AddSpacer(0)
        esp.AddSpacer(0)
        esp.Add(self.erase_note, 1, wx.EXPAND)
        esp.AddSpacer(0)
        self.esp_panel.SetSizer(esp)

        uf2 = wx.FlexGridSizer(0, 3, 6, 8)
        uf2.AddGrowableCol(1)
        uf2.Add(wx.StaticText(self.uf2_panel, label="BOOTSEL drive:"), 0, wx.ALIGN_CENTER_VERTICAL)
        uf2.Add(self.drive, 1, wx.EXPAND)
        uf2.Add(self.refresh_drives)
        uf2.AddSpacer(0)
        uf2.Add(self.drive_help, 1, wx.EXPAND)
        uf2.AddSpacer(0)
        self.uf2_panel.SetSizer(uf2)

        buttons = wx.BoxSizer(wx.HORIZONTAL)
        buttons.AddStretchSpacer(1)
        buttons.Add(self.flash_button, 0, wx.RIGHT, 8)
        buttons.Add(self.cancel_button)

        root = wx.BoxSizer(wx.VERTICAL)
        root.Add(grid, 0, wx.EXPAND | wx.ALL, 10)
        root.Add(self.esp_panel, 0, wx.EXPAND | wx.LEFT | wx.RIGHT, 10)
        root.Add(self.uf2_panel, 0, wx.EXPAND | wx.LEFT | wx.RIGHT, 10)
        root.Add(self.link, 0, wx.ALL, 10)
        root.Add(self.reason, 0, wx.EXPAND | wx.LEFT | wx.RIGHT, 10)
        root.Add(buttons, 0, wx.EXPAND | wx.ALL, 10)
        self.SetSizerAndFit(root)

    def _bind(self) -> None:
        self.board.Bind(wx.EVT_CHOICE, lambda e: self._board_changed())
        self.firmware.Bind(wx.EVT_TEXT, lambda e: self._firmware_edited())
        self.browse.Bind(wx.EVT_BUTTON, lambda e: self._browse())
        self.download.Bind(wx.EVT_BUTTON, lambda e: self._download())
        self.link.Bind(wx.EVT_LEFT_UP, lambda e: self._open_downloads())
        self.refresh_ports.Bind(wx.EVT_BUTTON, lambda e: self._load_ports())
        self.refresh_drives.Bind(wx.EVT_BUTTON, lambda e: self._load_drives())
        self.port.Bind(wx.EVT_TEXT, lambda e: self._update())
        self.port.Bind(wx.EVT_COMBOBOX, lambda e: self._update())
        self.drive.Bind(wx.EVT_CHOICE, lambda e: self._update())
        self.baud.Bind(wx.EVT_CHOICE, lambda e: self._update())
        self.flash_button.Bind(wx.EVT_BUTTON, lambda e: self._accept())
        self.Bind(wx.EVT_WINDOW_DESTROY, self._destroyed)

    def _destroyed(self, evt: wx.WindowDestroyEvent) -> None:
        if evt.GetEventObject() is self:
            self._alive = False
            self._cancel_timer()
        evt.Skip()

    def _accept(self) -> None:
        if self.flash_button.IsEnabled():
            if self.IsModal():
                self.EndModal(wx.ID_OK)
            else:
                self.Hide()

    # -- state ------------------------------------------------------------------------------
    def selected_board(self) -> Board | None:
        i = self.board.GetSelection()
        return self._boards[i - 1] if i > 0 else None

    def _is_uf2(self) -> bool:
        b = self.selected_board()
        return b is not None and flash_method(b) == "uf2"

    def _port_value(self) -> str:
        text = self.port.GetValue().strip()
        return self._port_shown.get(text, text)

    def _drive_value(self) -> str:
        i = self.drive.GetSelection()
        return self._drives[i].path if 0 <= i < len(self._drives) else ""

    def _baud_value(self) -> int:
        i = self.baud.GetSelection()
        return flash_ui.BAUDS[i] if 0 <= i < len(flash_ui.BAUDS) else 0

    def form(self) -> flash_ui.FlashForm:
        b = self.selected_board()
        return flash_ui.FlashForm(
            board=b.id if b is not None else "",
            firmware=self.firmware.GetValue(),
            firmware_errors=self._fw_errors,
            port=self._port_value(),
            drive=self._drive_value(),
            baud=self._baud_value(),
            busy=flash_ui.LOCK.active,
        )

    def build_request(self) -> FlashRequest | None:
        form = self.form()
        if flash_ui.can_flash(form):
            return None
        uf2 = self._is_uf2()
        return FlashRequest(
            form.board,
            Path(form.firmware.strip()),
            port="" if uf2 else form.port,
            drive=form.drive if uf2 else "",
            erase=bool(self.erase.GetValue()) and not uf2,
            baud=form.baud,
        )

    def _update(self) -> None:
        if not self._alive:
            return
        reasons = flash_ui.can_flash(self.form())
        self.flash_button.Enable(not reasons)
        self.reason.SetLabel(reasons[0] if reasons else "")
        self.reason.Wrap(max(200, self.GetClientSize().width - 20))

    def _board_changed(self) -> None:
        uf2 = self._is_uf2()
        has = self.selected_board() is not None
        board = self.selected_board()
        self.download.Enable(board is not None and _has_page(board))
        self.esp_panel.Show(has and not uf2)
        self.uf2_panel.Show(has and uf2)
        self.Layout()
        self.Fit()
        self._fw_errors = None
        self._firmware_edited(immediate=True)
        if uf2:
            self._load_drives()
        self._update()

    # -- background work (never on the GUI thread) --------------------------------------------
    def _spawn(self, coro: Any, done: Callable[[Any], None]) -> None:
        app = self.ctl.app

        def ok(result: Any) -> None:
            if self._alive:
                done(result)

        def failed(exc: BaseException) -> None:
            log.warning("flash dialog: %r", exc)
            if self._alive:
                self.reason.SetLabel(f"Could not read the list: {exc}")

        run_async(app.runtime, app.dispatcher, coro, on_done=ok, on_error=failed)

    def _load_ports(self) -> None:
        def got(result: tuple[list[PortInfo], str]) -> None:
            ports, preferred = result
            current = self._port_value()
            self.port.Clear()
            self._port_shown = {}
            for p in ports:
                mark = " (connected)" if self.ctl.bridge.connected and p.device == preferred else ""
                self._port_shown[p.label + mark] = p.device
                self.port.Append(p.label + mark)
            self._ports = list(ports)
            want = current or preferred
            if not want:
                likely = [p for p in ports if p.likely_micropython]
                want = likely[0].device if len(likely) == 1 else ""
            for i, p in enumerate(ports):
                if p.device == want:
                    self.port.SetSelection(i)
                    break
            else:
                self.port.SetValue(want)
            self._ports_loaded = True
            self._update()

        self._spawn(self.ctl.ports_coro(), got)

    def _load_drives(self) -> None:
        board = self.selected_board()
        if board is None or not self._is_uf2():
            return

        def got(drives: list[Uf2Drive]) -> None:
            old = self._drive_value()
            self._drives = drives
            self.drive.Set([d.label for d in drives])
            idx = next((i for i, d in enumerate(drives) if d.path == old), 0 if drives else -1)
            if idx >= 0:
                self.drive.SetSelection(idx)
            from untitled3000.services.micropython.flash.uf2 import BOOTSEL_HELP

            self.drive_help.SetLabel("" if drives else "No BOOTSEL drive found. " + BOOTSEL_HELP)
            self.drive_help.Wrap(max(200, self.GetClientSize().width - 40))
            self.Layout()
            self._update()

        self._spawn(self.ctl.drives_coro(board), got)

    def _cancel_timer(self) -> None:
        t, self._fw_timer = self._fw_timer, None
        if t is not None:
            t.cancel()

    def _firmware_edited(self, *, immediate: bool = False) -> None:
        self._fw_seq += 1
        self._fw_errors = None
        self._fw_warnings = ()
        self._cancel_timer()
        self.check.SetLabel("")
        if self._downloaded is None or self.firmware.GetValue().strip() != str(self._downloaded):
            self._downloaded = None
            self.source_note.SetLabel("")  # a file the user chose: no download note
        if not self.firmware.GetValue().strip() or self.selected_board() is None:
            self._update()
            return
        self.check.SetLabel("Checking the file…")
        if immediate:
            self._validate(self._fw_seq)
        else:
            seq = self._fw_seq
            self._fw_timer = self.ctl.app.dispatcher.call_later(0.3, lambda: self._validate(seq))
        self._update()

    def _validate(self, seq: int) -> None:
        board = self.selected_board()
        text = self.firmware.GetValue().strip()
        if not self._alive or seq != self._fw_seq or board is None or not text:
            return

        def got(check: Any) -> None:
            if seq != self._fw_seq:
                return
            self._fw_errors = tuple(check.errors)
            self._fw_warnings = tuple(check.warnings)
            if check.errors:
                self.check.SetLabel(" ".join(check.errors))
            elif check.warnings:
                self.check.SetLabel("Warning: " + " ".join(check.warnings))
            else:
                self.check.SetLabel("The file looks right for this board.")
            self.check.Wrap(max(200, self.GetClientSize().width - 40))
            self.Layout()
            self._update()

        self._spawn(self.ctl.validate_coro(board, Path(text)), got)

    def _browse(self) -> None:
        board = self.selected_board()
        ext = "uf2" if self._is_uf2() else "bin"
        wildcard = f"Firmware (*.{ext})|*.{ext}|All files|*.*" if board else "All files|*.*"
        current = self.firmware.GetValue().strip()
        start = str(Path(current).parent) if current else self.ctl.folder()
        dlg = wx.FileDialog(
            self,
            "Firmware file",
            defaultDir=start,
            wildcard=wildcard,
            style=wx.FD_OPEN | wx.FD_FILE_MUST_EXIST,
        )
        try:
            if dlg.ShowModal() == wx.ID_OK:
                path = Path(dlg.GetPath())
                self.ctl.remember_folder(path)
                self.firmware.SetValue(str(path))
        finally:
            dlg.Destroy()

    def _download(self) -> None:
        """Download…: pick a release from the board's micropython.org page, fetch it into the
        cache and use it as the firmware file (the usual file checks then run on it)."""
        from untitled3000.ui.micropython.firmware_download import FirmwareDownloadDialog

        board = self.selected_board()
        if board is None or not _has_page(board):
            return
        dlg = FirmwareDownloadDialog(self, self.ctl, board)
        self.download_dialog = dlg
        try:
            if dlg.ShowModal() != wx.ID_OK or dlg.result is None:
                return
            self.use_download(dlg.result)
        finally:
            self.download_dialog = None
            dlg.Destroy()

    def use_download(self, done: DownloadedFirmware) -> None:
        """Take a downloaded file as the firmware: the path goes into the box (so the file is
        checked like any other), the note says which checks the download had."""
        from untitled3000.services.micropython.flash.download import checks_text

        self.firmware.SetValue(str(done.path))  # clears the note (a "chosen" file) ...
        self._downloaded = done.path  # ... so set the note after
        self.source_note.SetLabel(checks_text(done))
        self.source_note.Wrap(max(200, self.GetClientSize().width - 40))
        self.Layout()
        self.Fit()

    def _open_downloads(self) -> None:
        from untitled3000.ui.external import open_external

        open_external(flash_ui.DOWNLOAD_URL)


def ask(parent: wx.Window | None, ctl: FlashController) -> FlashRequest | None:
    """The modal dialog; None = cancelled."""
    dlg = FlashDialog(parent, ctl)
    try:
        if dlg.ShowModal() != wx.ID_OK:
            return None
        return dlg.build_request()
    finally:
        dlg.Destroy()
