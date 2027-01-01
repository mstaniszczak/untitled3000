"""Per-window MicroPython bridge: one :class:`DeviceSession` ↔ the REPL pane, the Device
Files pane, the status bar field and the ``micropython.*`` commands.

* **Lazy**: the service (and pyserial) is imported and the session created on first use
  (connect, run, sync …), never on the startup path.
* **Settings** are resolved per operation, off the GUI thread: the user's ``micropython``
  section, the project's ``.untitled/project.json`` ``"micropython"`` object on top, and the
  port picked in the port picker (remembered per project on this machine, see
  :class:`~.model.PortMemory`) on top of that.
* **Events** of the session (loop thread) are queued and drained on the GUI thread in one
  coalesced callback (``post_latest``), in order: output → REPL pane, connection state →
  header / status / panes, busy + progress → status field and the files pane.
* **Reconnect**: the service does not reconnect by itself. After an *unexpected*
  disconnect (cable, crash, a watchdog reset of a native-USB board) the bridge retries
  with a backoff for ``micropython.reconnect_auto_s`` seconds, attaching **without**
  Ctrl+C (an interrupted ``main.py`` would trip a ``machine.WDT`` watchdog again); the
  REPL header offers "Reconnect" when it gives up.
* **Edit on device**: a board file is downloaded to
  ``<user data>/micropython/device-files/<port>/<board path>`` and opened in a tab; saving
  that tab uploads it back (the mapping is the path itself, so it survives restarts).
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import copy
import logging
import time
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import wx

from untitled3000.core.async_bridge import Cancellable, run_async
from untitled3000.core.disposable import Disposable
from untitled3000.core.events import (
    ActiveViewChanged,
    BufferOpened,
    BufferSaved,
    ProjectConfigChanged,
    SettingsChanged,
)
from untitled3000.core.mpy_board_resolve import Resolution
from untitled3000.core.paths import normalize_path, path_key
from untitled3000.core.textpos import Pos
from untitled3000.ui.micropython import dialogs, model

if TYPE_CHECKING:
    from untitled3000.core.mpy_imports import BoardModules
    from untitled3000.core.mpy_sync import GeneratedFile, SyncPlan
    from untitled3000.services.micropython import (
        DeviceInfo,
        DeviceSession,
        MicroPythonSettings,
        MpyEvent,
        RemoteEntry,
        RunResult,
        SyncResult,
        Target,
    )
    from untitled3000.services.micropython.mpycross import ToolNeeded
    from untitled3000.services.secrets import SecretService
    from untitled3000.ui.editor.view import EditorView
    from untitled3000.ui.main_frame import MainFrame
    from untitled3000.ui.micropython.files import DeviceFilesPane
    from untitled3000.ui.micropython.flash import FlashController
    from untitled3000.ui.micropython.imports import ImportChecks
    from untitled3000.ui.micropython.packages import PackagesController
    from untitled3000.ui.micropython.pins import PinChecks
    from untitled3000.ui.micropython.repl import ReplPane
    from untitled3000.ui.micropython.unit_tests import UnitTestsController

log = logging.getLogger(__name__)

SECRETS_SERVER = "micropython-secrets"  # the server key of the password warnings

RECONNECT_DELAYS = (0.5, 1.0, 2.0, 3.0, 5.0)  # s between automatic reconnect attempts
BOARD_FIELD = "board"  # the status field (ui/micropython/subsystem.py)
TARGET_FIELD = "target"  # the active target, shown with 2+ targets (same place)
MOUNT_FIELD = "mount"  # "mounted: <folder>" while a folder is mounted on the board
ACTIVE_KEY = "\0active_target"  # in an operation's settings snapshot: the active target name
BOARD_POLL_S = 0.6  # the active Python file is checked for edits this often


class UiError(Exception):
    """A user-facing problem found by the UI itself (no sync root, nothing to run …)."""


@dataclass
class Resolved:
    """Settings for one operation (resolved off the GUI thread)."""

    settings: MicroPythonSettings
    target: Target  # the active target (the per-board keys)
    remembered_port: str | None
    project_root: Path | None
    project_exclude: list[str]


@dataclass
class _Reconnect:
    deadline: float
    port: str
    attempt: int = 0
    timer: Cancellable | None = None
    future: Any = None


class DeviceBridge:
    def __init__(self, frame: MainFrame, repl: ReplPane, files: DeviceFilesPane) -> None:
        self.frame = frame
        self.app = frame.app
        self.repl = repl
        self.files = files
        self.session: DeviceSession | None = None
        self.state = "disconnected"
        self.info: DeviceInfo | None = None
        self.port = ""  # resolved port of the current / last connection
        self.busy = ""  # name of the running operation
        self.progress = ""
        self.lost = False  # the last disconnect was unexpected
        self.lost_reason = ""
        self.running: Any = None  # concurrent future of micropython.run_current_file
        self.running_name = ""
        self.mount_event: Any = None  # the MountStateEvent of the folder mounted on the board
        self._mount_label = ""  # the target the mount was made for (2+ targets only)
        self.closed = False
        # listeners of the board's output, ``tap(text, stream)`` (the Live chart while shown);
        # the REPL is fed independently of them
        self.output_taps: list[Callable[[str, str], None]] = []
        self._compile_uris: set[str] = set()  # files with an mpy-cross diagnostic
        self._secret_uris: set[str] = set()  # files with a "looks like a password" warning
        self._secret_scope: tuple[str, str | None] = ("", None)  # project + target of those
        self.pins: PinChecks | None = None  # pin diagnostics + hover (ui/micropython/pins.py)
        self.imports: ImportChecks | None = None  # unknown imports (ui/micropython/imports.py)
        self.ports = model.PortMemory(self.app.paths.data_dir / "micropython.json")
        self.cache_root = self.app.paths.data_dir / "micropython" / "device-files"
        self._events: collections.deque[MpyEvent] = collections.deque()
        self._reconnect: _Reconnect | None = None
        self._connecting: Any = None
        self._status_text = ""
        # the board of the active file (see "board resolution" below)
        self._board_listeners: list[Callable[[EditorView | None, Resolution], None]] = []
        self._project_section: dict[str, Any] | None = None  # project.json "micropython" object
        self._project_board_key: str | None = None  # the project it was read for
        self._board_target_cache: tuple[Any, Target] | None = None
        # several targets in one project (docs/dev/micropython.md "Targets"): the choice kept
        # in local state, the names the project lists, what was already said about them
        self._active_stored: str | None = None
        self._target_names: tuple[str, ...] = ()
        self._section_for: str | None = None  # the project ``_project_section`` was read for
        self._problems_said: tuple[str, ...] = ()
        self._unknown_said: str | None = None
        self._target_listeners: list[Callable[[], None]] = []
        self._board_seen: tuple[int | None, Resolution | None] = (None, None)
        self._board_stamp: tuple[int, int] | None = None  # (view id, change counter) last read
        self._board_timer: Cancellable | None = None
        # the module list of the last board read (``help('modules')``), for the import check:
        # (label, names, port); kept after a disconnect, replaced when another board's list is known
        self.board_modules: BoardModules | None = None
        self._modules_listeners: list[Callable[[], None]] = []
        self._flash: FlashController | None = None  # firmware flashing (ui/micropython/flash.py)
        self._packages: PackagesController | None = None  # mip (ui/micropython/packages.py)
        self._tests: UnitTestsController | None = None  # unix-port tests (unit_tests.py)
        self._subs = [
            self.app.bus.on(BufferSaved, self._on_saved, owner="window"),
            self.app.bus.on(SettingsChanged, self._on_settings, owner="window"),
            self.app.bus.on(BufferSaved, self._board_event, owner="window"),
            self.app.bus.on(BufferOpened, self._board_event, owner="window"),
            self.app.bus.on(ActiveViewChanged, self._board_event, owner="window"),
            self.app.bus.on(ProjectConfigChanged, self._on_project_config, owner="window"),
        ]
        self.update_status()

    # ------------------------------------------------------------------ properties

    @property
    def connected(self) -> bool:
        s = self.session
        return s is not None and s.connected and self.state in ("connected", "resetting")

    @property
    def mounted(self) -> bool:
        """A local folder is mounted on the connected board."""
        return self.mount_event is not None

    @property
    def reconnecting(self) -> bool:
        return self._reconnect is not None

    @property
    def flashing(self) -> bool:
        """This window is flashing firmware (the port is not ours to use)."""
        return self._flash is not None and self._flash.active

    def flash_controller(self) -> FlashController:
        if self._flash is None:
            from untitled3000.ui.micropython.flash import FlashController

            self._flash = FlashController(self)
        return self._flash

    def packages(self) -> PackagesController:
        if self._packages is None:
            from untitled3000.ui.micropython.packages import PackagesController

            self._packages = PackagesController(self)
        return self._packages

    def unit_tests(self) -> UnitTestsController:
        if self._tests is None:
            from untitled3000.ui.micropython.unit_tests import UnitTestsController

            self._tests = UnitTestsController(self)
        return self._tests

    def flash_close_warnings(self) -> list[str]:
        return self._flash.close_warnings() if self._flash is not None else []

    def _refuse_while_flashing(self) -> bool:
        if self.flashing:
            self.frame.set_status_message(
                "MicroPython: the board's firmware is being flashed — wait for it to finish "
                "or cancel it (MicroPython: Cancel Firmware Flashing)"
            )
        return self.flashing

    def ui_setting(self, key: str, default: Any) -> Any:
        """A UI key of the ``micropython`` section (validated by type)."""
        v = self.app.settings.get(f"micropython.{key}", default)
        if isinstance(default, bool):
            return v if isinstance(v, bool) else default
        if isinstance(default, int):
            return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else default
        return v

    # ------------------------------------------------------------------ lifetime

    def close(self) -> None:
        """The window closes: stop reconnecting, leave the board in its REPL, close the port."""
        if self.closed:
            return
        self.closed = True
        if self._flash is not None:
            self._flash.close()
        if self._tests is not None:
            self._tests.close()
        self._stop_reconnect()
        self._stop_board_timer()
        for s in self._subs:
            s.dispose()
        s = self.session
        if s is not None and s.connected:
            with contextlib.suppress(RuntimeError):
                self.app.runtime.submit(s.disconnect())

    # ------------------------------------------------------------------ settings

    def _on_settings(self, ev: SettingsChanged) -> None:
        if self.closed:
            return
        if "micropython.repl_max_lines" in ev.keys:
            self.repl.set_max_lines(int(self.ui_setting("repl_max_lines", 5000)))
        if any(k == "micropython" or k.startswith("micropython.board") for k in ev.keys):
            self.refresh_board()

    def _snapshot(self) -> tuple[dict[str, Any], Path | None]:
        """The user's ``micropython`` section + the project root, read on the GUI thread."""
        section = self.app.settings.get("micropython")
        snap = dict(section) if isinstance(section, dict) else {}
        snap[ACTIVE_KEY] = self.active_target_name()  # the worker never reads bridge state
        return snap, self.frame.project_root

    async def _resolve(
        self, snap: dict[str, Any], root: Path | None, active: str | None = None
    ) -> Resolved:
        """Settings for one operation. ``active``: resolve for that target (the switch asks
        what port the target it is about to select wants), else the one the snapshot was taken
        with (never the live one: an operation keeps the target it started on)."""
        from untitled3000.core.project import load_project_config
        from untitled3000.services.micropython import settings_from, targets_from
        from untitled3000.services.micropython.config import active_target, resolve_active_name

        project: dict[str, Any] = {}
        exclude: list[str] = []
        if root is not None:
            cfg, _err = await asyncio.to_thread(
                load_project_config, root / ".untitled" / "project.json"
            )
            project = cfg.micropython
            exclude = cfg.exclude

        def get(key: str, default: Any) -> Any:
            return snap.get(key.split(".", 1)[1], default)

        name = active or snap.get(ACTIVE_KEY) or resolve_active_name(project, None)
        target = active_target(targets_from(get, project), name)
        remembered = await asyncio.to_thread(self.ports.get, root, target.name)
        return Resolved(settings_from(get, project), target, remembered, root, exclude)

    # ------------------------------------------------------------------ async plumbing

    def _submit[T](
        self,
        coro: Coroutine[Any, Any, T],
        what: str,
        on_done: Callable[[T], None] | None = None,
        on_error: Callable[[BaseException], None] | None = None,
    ) -> Any:
        def done(result: T) -> None:
            if not self.closed and on_done is not None:
                on_done(result)

        def failed(exc: BaseException) -> None:
            if self.closed:
                return
            if on_error is not None:
                on_error(exc)
            else:
                self.report(what, exc)

        return run_async(self.app.runtime, self.app.dispatcher, coro, on_done=done, on_error=failed)

    def report(self, what: str, exc: BaseException) -> None:
        from untitled3000.services.micropython import MpyError, OperationCancelled

        if isinstance(exc, OperationCancelled):
            self.frame.set_status_message(f"{what}: cancelled")
            return
        msg = str(exc) if isinstance(exc, (MpyError, UiError, OSError)) else repr(exc)
        self.frame.show_error(f"{what}: {msg}")

    async def _connect_coro(
        self,
        snap: dict[str, Any],
        root: Path | None,
        port: str | None = None,
        interrupt: bool | None = None,
        *,
        flash_ok: bool = False,
    ) -> tuple[Resolved, DeviceSession]:
        """Connected session (connects when needed; ``port`` given → that port). Refused while
        firmware is being flashed (``flash_ok``: the flasher's own reopening)."""
        if self.flashing and not flash_ok:
            raise UiError("the board's firmware is being flashed — wait for it to finish")
        r = await self._resolve(snap, root)
        st = r.settings
        s = self.session
        if s is not None and s.connected and (port is None or port in (s.port, s.resolved_port)):
            return r, s
        want = port or r.remembered_port or r.target.port
        intr = st.interrupt_on_connect if interrupt is None else interrupt
        if s is None:
            from untitled3000.services.micropython import DeviceSession

            s = DeviceSession(
                want,
                sink=self._sink,
                baudrate=st.baudrate,
                interrupt_on_connect=intr,
                reconnect_timeout=float(st.reconnect_timeout_s),
            )
            self.session = s
        else:
            if s.connected:
                await s.disconnect()
            s.port = want
            s.baudrate = st.baudrate
            s.interrupt_on_connect = intr
            s.reconnect_timeout = float(st.reconnect_timeout_s)
        await s.connect()
        return r, s

    def _with_session[T](
        self,
        what: str,
        fn: Callable[[Resolved, DeviceSession], Coroutine[Any, Any, T]],
        on_done: Callable[[T], None] | None = None,
        on_error: Callable[[BaseException], None] | None = None,
        target: str | None = None,
    ) -> Any:
        """Run ``fn(resolved, session)`` on the loop, connecting first if needed. ``target``:
        the target the operation belongs to (default: the active one now)."""
        snap, root = self._snapshot()
        if target is not None:
            snap[ACTIVE_KEY] = target

        async def go() -> T:
            r, s = await self._connect_coro(snap, root)
            return await fn(r, s)

        return self._submit(go(), what, on_done, on_error)

    # ------------------------------------------------------------------ events

    def _sink(self, ev: MpyEvent) -> None:  # loop thread
        self._events.append(ev)
        self.app.dispatcher.post_latest(("micropython", id(self)), self._drain)

    def _drain(self) -> None:
        if self.closed:
            self._events.clear()
            return
        from untitled3000.services.micropython import (
            BusyEvent,
            ConnectionStateEvent,
            MountStateEvent,
            OutputEvent,
            TransferProgressEvent,
        )

        out: list[str] = []
        stream = ""

        def flush() -> None:
            nonlocal stream
            if out:
                self.repl.write("".join(out), stream)
                out.clear()

        while self._events:
            ev = self._events.popleft()
            if isinstance(ev, OutputEvent):
                if ev.stream != stream:
                    flush()
                    stream = ev.stream
                out.append(ev.text)
                for tap in tuple(self.output_taps):
                    tap(ev.text, ev.stream)
                continue
            flush()
            if isinstance(ev, ConnectionStateEvent):
                self._on_state(ev)
            elif isinstance(ev, BusyEvent):
                self.busy = ev.operation if ev.busy else ""
                if not ev.busy:
                    self.progress = ""
                    self.files.set_progress(None)
            elif isinstance(ev, TransferProgressEvent):
                self.progress = model.progress_text(ev)
                self.files.set_progress(ev)
            elif isinstance(ev, MountStateEvent):
                self._on_mount(ev)
        flush()
        self.update_status()

    def _on_state(self, ev: Any) -> None:
        prev = self.state
        self.state = ev.state
        if ev.info is not None:
            self.info = ev.info
        quiet = self._reconnect is not None
        s = self.session
        if ev.state == "connecting":
            if not quiet:
                self.repl.info(f"Connecting to {ev.port}…")
        elif ev.state == "connected":
            if s is not None:
                self.port = s.resolved_port
            was_lost = self.lost or quiet
            self.lost = False
            self.lost_reason = ""
            self._stop_reconnect()
            if was_lost:
                self.repl.info(f"Reconnected to {self.port}.")
            if prev != "resetting" and bool(self.ui_setting("open_repl_on_connect", True)):
                self.show_repl()
            self.files.on_connected()
        elif ev.state == "resetting":
            self.repl.info("Hard reset: waiting for the board to come back…")
        elif ev.state == "disconnected":
            self.busy = ""
            self.progress = ""
            self.files.set_progress(None)
            if ev.unexpected:
                self.lost = True
                self.lost_reason = ev.message
                self.repl.info(f"Disconnected: {ev.message or 'connection lost'}")
                if not quiet:
                    self.frame.show_error(f"MicroPython: board disconnected ({ev.message})")
                    self._start_reconnect()
            elif not ev.message and prev not in ("disconnected", "connecting"):
                self.repl.info("Disconnected.")
            self.files.on_disconnected()
        self.repl.set_header(self.header_text(), self.state, lost=self.lost)
        if ev.state in ("connected", "disconnected"):
            self.refresh_board()  # the device is a source of the board
        if ev.state == "connected":
            self._load_cached_modules()

    def _on_mount(self, ev: Any) -> None:
        if ev.mounted:
            self.mount_event = ev
        else:
            self.mount_event = None
            self._mount_label = ""
            if ev.message:
                self.repl.info(f"The mounted folder is no longer mounted: {ev.message}.")
        self._update_mount_field()

    def _update_mount_field(self) -> None:
        ev = self.mount_event
        status = self.frame.ext.status
        if ev is None:
            status.set(MOUNT_FIELD, "")
            status.set_tip(MOUNT_FIELD, "")
            return
        name = Path(ev.root).name or ev.root
        label = f" · {self._mount_label}" if self._mount_label else ""
        status.set(MOUNT_FIELD, f"⛓ mounted: {name}{label}")
        mode = "writable" if ev.writable else "read-only"
        status.set_tip(
            MOUNT_FIELD,
            f"{ev.root} is mounted on the board at {ev.mount_point} ({mode}); click to unmount",
        )

    def header_text(self) -> str:
        if self._reconnect is not None:
            return f"Reconnecting to {self._reconnect.port}… (attempt {self._reconnect.attempt})"
        if self.state == "connected":
            what = self.info.summary if self.info is not None else "MicroPython board"
            return f"Connected: {what} on {self.port}"
        if self.state == "connecting":
            return "Connecting…"
        if self.state == "resetting":
            return "Resetting the board…"
        if self.lost:
            return f"Disconnected: {self.lost_reason or 'connection lost'}"
        return "Not connected"

    def update_status(self) -> None:
        if self.closed:
            return
        text = model.status_text(
            self.state,
            info=self.info,
            port=self.port,
            busy=self.busy,
            progress=self.progress,
            running=self.running_name if self.running is not None else "",
            reconnecting=self._reconnect is not None,
            lost=self.lost,
        )
        if text != self._status_text:
            self._status_text = text
            self.frame.ext.status.set("device", text)  # ui/micropython/subsystem.py
        self.repl.set_header(self.header_text(), self.state, lost=self.lost)

    # ------------------------------------------------------------------ board

    def on_board_changed(
        self, callback: Callable[[EditorView | None, Resolution], None]
    ) -> Disposable:
        """``callback(view, resolution)`` whenever the resolved board of the active Python
        view changes: another file became active, its ``# board:`` comment was edited or saved,
        ``micropython.board`` changed, a board was connected / disconnected."""
        self._board_listeners.append(callback)

        def remove() -> None:
            if callback in self._board_listeners:
                self._board_listeners.remove(callback)

        return Disposable(remove)

    def active_target_name(self) -> str | None:
        """The name of the active target (``None`` = the implicit one, the project lists no
        targets): the choice kept in local state while the project still has a target of that
        name, else its first target. The one place the readers ask."""
        from untitled3000.services.micropython.config import resolve_active_name

        if self._project_section is None:
            return self._active_stored
        return resolve_active_name(self._project_section, self._active_stored)

    @property
    def target_names(self) -> tuple[str, ...]:
        """The project's explicit targets (empty: only the implicit one)."""
        return self._target_names

    def target_label(self) -> str:
        """The active target's name when the project has 2+ targets, else ``""`` (what titles
        and messages add so that it is clear which board is meant)."""
        return (self.active_target_name() or "") if len(self._target_names) > 1 else ""

    def _label_of(self, name: str | None) -> str:
        """The label of target ``name`` (``""`` unless the project has 2+ targets)."""
        return (name or "") if len(self._target_names) > 1 else ""

    def _tagged(self, text: str, label: str | None = None) -> str:
        """``text`` with a target's name added (only with 2+ targets). ``label``: what the
        operation captured when it started (``None``: the active target now)."""
        if label is None:
            label = self.target_label()
        return f"{text} [{label}]" if label else text

    def on_target_changed(self, callback: Callable[[], None]) -> Disposable:
        """``callback()`` whenever the active target changed (another one was selected, or the
        project's list of targets changed which one is active): checks that depend on the
        target's sync root / board look again."""
        self._target_listeners.append(callback)

        def remove() -> None:
            if callback in self._target_listeners:
                self._target_listeners.remove(callback)

        return Disposable(remove)

    def active_target(self) -> Target:
        """The active target built from the user's settings and the project's object (cached;
        rebuilt when either changed). GUI thread."""
        return self._board_target()

    def in_active_target(self, path: Path) -> bool:
        """False when the project has 2+ targets and ``path`` lies outside the active target's
        sync root (the pin and import checks leave such a file alone); True otherwise."""
        root = self.frame.project_root
        if root is None or len(self._target_names) < 2:
            return True
        local = self._board_target().local_root(root)
        return Path(path_key(path)).is_relative_to(Path(path_key(local)))

    def board_setting(self) -> str:
        """``micropython.board`` of the active target: its entry in ``targets`` over the flat
        ``micropython.board`` of the project's ``project.json`` (read in the background; ``""``
        there = detect again) over the user settings; ``""`` = not set."""
        return self._board_target().board.strip()

    def _board_target(self) -> Target:
        """The active target for the board setting, rebuilt only when the user's section, the
        project's object or the active name changed (so a bad value is logged once, not on
        every refresh)."""
        from untitled3000.services.micropython import active_target, targets_from

        user = self.app.settings.get("micropython", None)
        active = self.active_target_name()
        key = (user, self._project_section, active)
        if self._board_target_cache is None or self._board_target_cache[0] != key:
            snap = dict(user) if isinstance(user, dict) else {}

            def get(k: str, default: Any) -> Any:
                return snap.get(k.split(".", 1)[1], default)

            problems: list[str] = []
            self._board_target_cache = (
                (copy.deepcopy(user), copy.deepcopy(self._project_section), active),
                active_target(targets_from(get, self._project_section, problems), active),
            )
            self._report_target_problems(problems)
        return self._board_target_cache[1]

    def _head_text(self, view: EditorView) -> str:
        """The first lines of the view (cheap: no copy of a big document)."""
        from untitled3000.core.mpy_board_resolve import HEAD_CHARS, HEAD_LINES

        last = min(view.GetLineCount(), HEAD_LINES) - 1
        end = view.GetLineEndPosition(last)
        if end > HEAD_CHARS:  # cut at a line start: never inside a UTF-8 sequence
            end = view.PositionFromLine(view.LineFromPosition(HEAD_CHARS))
        return view.GetTextRange(0, end) if end > 0 else ""

    def board_for(self, view: EditorView) -> Resolution:
        """Which board ``view`` is checked against: its ``# board:`` comment, the
        ``micropython.board`` setting, the connected device, else the default board (see
        :mod:`untitled3000.core.mpy_board_resolve`). Reads only the first lines of the view."""
        from untitled3000.core.mpy_board_resolve import board_comment, resolve_board

        found = board_comment(self._head_text(view))
        machine = self.info.machine if self.connected and self.info is not None else ""
        return resolve_board(
            comment=found[0] if found else None, setting=self.board_setting(), machine=machine
        )

    # ------------------------------------------------------------------ module list

    def on_modules_changed(self, callback: Callable[[], None]) -> Disposable:
        """``callback()`` whenever :attr:`board_modules` changed (the import check looks again)."""
        self._modules_listeners.append(callback)

        def remove() -> None:
            if callback in self._modules_listeners:
                self._modules_listeners.remove(callback)

        return Disposable(remove)

    def _info_port(self) -> str:
        """The MicroPython port of the connected board (``rp2`` ...), "" when unknown."""
        from untitled3000.core.mpy_board_resolve import board_from_machine
        from untitled3000.core.mpy_imports import port_of

        info = self.info
        return port_of(board_from_machine(info.machine) or "") if info is not None else ""

    def set_board_modules(
        self, label: str, names: frozenset[str] | None, port: str | None = None
    ) -> None:
        from untitled3000.core.mpy_imports import BoardModules

        new = (
            BoardModules(label, names, self._info_port() if port is None else port)
            if names
            else None
        )
        if new == self.board_modules:
            return
        self.board_modules = new
        for cb in list(self._modules_listeners):
            try:
                cb()
            except Exception:
                log.exception("modules listener failed")

    def _load_cached_modules(self) -> None:
        """After a connect: the board's module list from the cache of an earlier read (the
        board is not asked - ``micropython.read_board_modules`` does that)."""
        info = self.info
        if info is None:
            return

        async def look() -> tuple[str, frozenset[str] | None]:
            from untitled3000.services.micropython.imports import board_label, cached_modules

            return board_label(info), await asyncio.to_thread(cached_modules, info)

        def done(found: tuple[str, frozenset[str] | None]) -> None:
            label, names = found
            if names is not None:
                self.set_board_modules(label, names)
            elif self.board_modules is not None and self.board_modules.label != label:
                self.set_board_modules("", None)  # another board: its list is not known

        self._submit(look(), "board module list", done, lambda e: log.debug("modules: %r", e))

    def read_board_modules(self) -> None:
        """Ask the connected board for its module list (the device probe, once per board and
        firmware, then cached) - never stops a running program."""
        from untitled3000.services.micropython.probe import ProbeResult, probe

        async def go(r: Resolved, s: DeviceSession) -> ProbeResult:
            return await probe(s, interrupt=False)

        def done(res: ProbeResult) -> None:
            from untitled3000.services.micropython.imports import board_label

            say = self.frame.set_status_message
            if res.refused == "busy":
                say("MicroPython: the board is busy; try again when it is idle")
            elif res.refused == "program":
                say(
                    "MicroPython: the board may be running a program; stop it "
                    "(MicroPython: Stop) and read the modules again"
                )
            elif res.facts is None or res.facts.modules is None:
                say("MicroPython: the board did not list its modules")
            else:
                label = board_label(self.info)
                self.set_board_modules(label, res.facts.modules)
                say(f"MicroPython: {len(res.facts.modules)} board modules read ({label})")

        self._with_session("MicroPython: read board modules", go, done)

    def _board_event(self, ev: Any) -> None:
        if not self.closed:
            self.refresh_board()

    def _on_project_config(self, ev: ProjectConfigChanged) -> None:
        root = self.frame.project_root
        if not self.closed and root is not None and path_key(root) == path_key(ev.root):
            self._project_board_key = None  # read again
            self.refresh_board()

    def _load_project_board(self, root: Path) -> None:
        key = path_key(root)
        self._project_board_key = key
        if self._section_for != key:  # another project: nothing of the old one applies
            self._forget_project_targets()
        # a reload of the same project keeps the old section until the new one arrives, so
        # the checks never see the flat target in between

        async def read() -> tuple[dict[str, Any], str | None]:
            from untitled3000.core.project import load_project_config

            cfg, _err = await asyncio.to_thread(
                load_project_config, root / ".untitled" / "project.json"
            )
            stored = await asyncio.to_thread(self.ports.active, root)
            return dict(cfg.micropython), stored

        def done(out: tuple[dict[str, Any], str | None]) -> None:
            if self._project_board_key != key:
                return
            section, stored = out
            before = (self.active_target_name(), self.board_setting())
            self._project_section = section
            self._active_stored = stored
            self._section_for = key
            self._project_targets_changed()
            after = (self.active_target_name(), self.board_setting())
            if after != before:
                self.refresh_board()
            if after[0] != before[0]:  # a real change of the resolved target
                self._notify_target_changed()

        self._submit(read(), "MicroPython: read the project board", done, lambda e: None)

    def _forget_project_targets(self) -> None:
        had = bool(self._target_names)
        self._project_section = None
        self._active_stored = None
        self._section_for = None
        if had or self._target_names:
            self._project_targets_changed()
            self._notify_target_changed()

    def _project_targets_changed(self) -> None:
        """The project's ``targets`` were (re)read: names, the status field, the one-time notes
        about skipped entries / invalid values and a remembered target that is gone."""
        from untitled3000.services.micropython.config import parse_targets

        entries, _ = parse_targets(self._project_section)
        self._target_names = tuple(e.name for e in entries)
        self._board_target()  # builds the targets: reports their problems (once)
        unknown = None
        stored = self._active_stored
        if (
            stored is not None
            and self._target_names
            and stored.casefold() not in {n.casefold() for n in self._target_names}
        ):
            unknown = stored
        if unknown != self._unknown_said:
            self._unknown_said = unknown
            if unknown is not None:
                self.frame.set_status_message(
                    f"MicroPython: target {unknown!r} is not in the project any more — "
                    f"using {self._target_names[0]!r}"
                )
        self._update_target_field()

    def _report_target_problems(self, problems: list[str]) -> None:
        """Skipped entries and invalid values in ``targets``: a log line each and one status
        note, only when the list changed."""
        found = tuple(problems)
        if found == self._problems_said:
            return
        self._problems_said = found
        for p in found:
            log.warning("%s (skipped)", p)
        if found:
            self.frame.set_status_message(
                f"MicroPython: {len(found)} problem(s) in project.json targets ({found[0]})"
            )

    def _update_target_field(self) -> None:
        """The status field ``MicroPython: <name>`` (only with 2+ targets), the pane captions."""
        label = self.target_label()
        status = self.frame.ext.status
        status.set(TARGET_FIELD, f"MicroPython: {label}" if label else "")
        status.set_tip(
            TARGET_FIELD,
            f"Active MicroPython target: {label} (click to select another)" if label else "",
        )
        self._name_panes(label)

    def reapply_pane_names(self) -> None:
        """Layout changed (a saved layout was loaded): the pane captions name the target again."""
        if not self.closed:
            self._name_panes(self.target_label())

    def _name_panes(self, label: str) -> None:
        """Captions of the REPL, Device Files and Live chart panes name the target."""
        panes = self.frame.panes
        changed = False
        for name, title in (
            ("repl", "MicroPython REPL"),
            ("device_files", "Device Files"),
            ("mpy_chart", "Live chart"),
        ):
            try:
                info = panes.pane(name)
            except Exception:
                continue
            want = f"{title} · {label}" if label else title
            if info.caption != want:
                info.Caption(want)
                changed = True
        if changed:
            panes.update()

    def _notify_target_changed(self) -> None:
        self._board_seen = (None, None)
        for cb in list(self._target_listeners):
            try:
                cb()
            except Exception:
                log.exception("target listener failed")

    # ------------------------------------------------------------------ targets

    def select_target(self, name: str | None = None) -> None:
        """Select the active target of the project: ``name``, else a quick panel over the
        project's targets. The choice is kept on this computer (never in project.json)."""
        names = self._target_names
        if len(names) < 2:
            self.frame.set_status_message("MicroPython: this project has one target")
            return
        if self._refuse_while_flashing():
            return
        if self._refuse_switch_while_busy():
            return
        if name is not None:
            found = next((n for n in names if n.casefold() == name.casefold()), None)
            if found is None:
                self.frame.show_error(
                    f"MicroPython: no target named {name!r} (targets: {', '.join(names)})"
                )
                return
            self._switch_target(found)
            return
        from untitled3000.ui.palette import QuickItem

        current = self.active_target_name()
        items = [
            QuickItem(n, "active" if n == current else "", n)
            for n in names  # the active one is marked, not hidden: Enter on it does nothing
        ]
        self.frame.quick_panel().show(
            items,
            lambda it: self._switch_target(str(it.payload)),
            placeholder="MicroPython target…",
        )

    def _operation_in_progress(self) -> bool:
        """A run, a sync, a transfer, a connect … is under way: the target must not change
        under it."""
        s = self.session
        return (
            self.running is not None
            or bool(self.busy)
            or (s is not None and s.busy)
            or self.state in ("connecting", "resetting")
            or (self._connecting is not None and not self._connecting.done())
        )

    def _refuse_switch_while_busy(self) -> bool:
        if self._operation_in_progress():
            what = self.running_name or self.busy or "an operation"
            self.frame.set_status_message(
                f"MicroPython: {what} is still running — wait for it (or stop it) before "
                "selecting another target"
            )
            return True
        return False

    def _switch_target(self, name: str) -> None:
        if name == self.active_target_name():
            return
        if self._refuse_switch_while_busy():
            return
        snap, root = self._snapshot()

        async def wanted() -> tuple[str, str]:
            new = await self._resolve(snap, root, name)
            cur = await self._resolve(snap, root)
            return (
                new.remembered_port or new.target.port,
                cur.remembered_port or cur.target.port,
            )

        def decide(ports: tuple[str, str]) -> None:
            want, current = ports
            if self._refuse_switch_while_busy():  # something started while the ports were read
                return
            s = self.session
            held = self.connected or self._reconnect is not None
            if held and s is not None:
                if want in ("", "auto") and current in ("", "auto"):
                    same = True  # both pick the first board that looks like MicroPython
                elif want in ("", "auto"):
                    same = False  # the port is unknown: the connection might be another board
                else:
                    in_use = {s.port.casefold(), s.resolved_port.casefold()}
                    if self._reconnect is not None:
                        in_use.add(self._reconnect.port.casefold())
                    same = want.casefold() in in_use
                if not same:
                    where = self.port or (self._reconnect.port if self._reconnect else "")
                    uses = f"uses {want}" if want not in ("", "auto") else "has no fixed port"
                    kind = "connected" if self.connected else "reconnecting"
                    if self.connected and not dialogs.confirm(
                        self.frame,
                        f"The board is {kind} on {where}, target {name!r} {uses}. "
                        "Disconnect and switch?",
                        action="Disconnect and switch",
                    ):
                        return
                    if self._refuse_switch_while_busy():  # the dialog was modal: look again
                        return
                    self._stop_reconnect()  # never keep dialling the old board's port
                    self.lost = False
                    self.disconnect()
            self._apply_target(name, root)

        self._submit(wanted(), "MicroPython: select target", decide)

    def _apply_target(self, name: str, root: Path | None) -> None:
        self._active_stored = name
        self._board_target_cache = None
        if root is not None:
            self._submit(
                asyncio.to_thread(self.ports.set_active, root, name),
                "MicroPython: remember the target",
                None,
                lambda e: log.warning("target not remembered: %r", e),
            )
        self._update_target_field()
        self.refresh_board()
        self._notify_target_changed()
        self.frame.set_status_message(f"MicroPython: target {name}")

    def refresh_board(self) -> None:
        """Recompute the board of the active view: status field, tooltip, listeners.
        Cheap (the head of one view); called on tab / save / settings / connection events and
        by the debounce timer while a Python file is being edited."""
        from untitled3000.core.mpy_board_resolve import describe, field_text, imports_machine

        if self.closed:
            return
        if self._secret_uris and self._secret_scope != self._scope_key():
            self._clear_secret_warnings()
        root = self.frame.project_root
        if root is not None and self._project_board_key != path_key(root):
            self._load_project_board(root)
        elif root is None and self._project_board_key is not None:
            self._project_board_key = None
            self._forget_project_targets()
        view = self.frame.active_view()
        if view is None or view.buffer.syntax != "python":
            self._board_shown(view, None, "", "")
            self._stop_board_timer()
            return
        self._arm_board_timer(view)
        head = self._head_text(view)
        if not (self.connected or self.board_setting() or imports_machine(head)):
            self._board_shown(view, None, "", "")  # an ordinary Python file
            return
        res = self.board_for(view)
        self._board_shown(view, res, field_text(res), describe(res))

    def _board_shown(
        self, view: EditorView | None, res: Resolution | None, text: str, tip: str
    ) -> None:
        status = self.frame.ext.status
        status.set(BOARD_FIELD, text)
        status.set_tip(BOARD_FIELD, tip)
        seen = (id(view) if view is not None and res is not None else None, res)
        if seen == self._board_seen:
            return
        self._board_seen = seen
        if res is not None:
            for cb in list(self._board_listeners):
                try:
                    cb(view, res)
                except Exception:
                    log.exception("board listener failed")

    def _arm_board_timer(self, view: EditorView) -> None:
        """While a Python file is active, look at its change counter twice a second; the
        head is read again only after an edit (no work per keystroke)."""
        if self._board_timer is not None:
            return

        def tick() -> None:
            self._board_timer = None
            if self.closed:
                return
            v = self.frame.active_view()
            if v is None:
                return
            counter = getattr(getattr(v, "owner", None), "change_counter", 0)
            stamp = (id(v), counter)
            if stamp != self._board_stamp:
                self._board_stamp = stamp
                self.refresh_board()  # re-arms the timer
            else:
                self._arm_board_timer(v)

        owner = getattr(view, "owner", None)
        self._board_stamp = (id(view), getattr(owner, "change_counter", 0))
        self._board_timer = self.app.dispatcher.call_later(BOARD_POLL_S, tick)

    def _stop_board_timer(self) -> None:
        t, self._board_timer = self._board_timer, None
        if t is not None:
            t.cancel()

    def select_board(self) -> None:
        """Quick panel over the known boards (+ "Detect from device / default"); the choice
        is written to the project's ``.untitled/project.json`` (``micropython.board``) when a
        project is open, else to the user settings."""
        from untitled3000.core.mpy_boards import BOARDS
        from untitled3000.ui.palette import QuickItem

        current = self.board_setting()
        items = [
            QuickItem(b.name, b.id + (" · current" if b.id == current else ""), b.id)
            for b in BOARDS.values()
        ]
        items.append(
            QuickItem(
                "Detect from device / default",
                "current" if not current else "",
                "",
                detail="Clear micropython.board: the connected board decides, else the default",
            )
        )

        def chosen(it: QuickItem) -> None:
            self.set_board_setting(str(it.payload))

        where = "project" if self.frame.project_root is not None else "user settings"
        self.frame.quick_panel().show(
            items, chosen, placeholder=f"MicroPython board ({where}: micropython.board)…"
        )

    def set_board_setting(self, board: str) -> None:
        """Write ``micropython.board`` (``""`` clears it) to the project file, else the user
        settings file, in the background. In a project the file is read, changed and written
        again in the worker (an edit made meanwhile is kept); with several targets the value
        goes into the active target's entry (the ``targets`` array is written back, so
        comments inside it are not kept)."""
        from untitled3000.core.project import CONFIG_DIR, CONFIG_FILE
        from untitled3000.core.settings import read_project_layer

        app = self.app
        loader = app.settings_loader
        root = self.frame.project_root
        name = self.active_target_name()
        where = f" for target {name}" if len(self._target_names) > 1 and name else ""

        def applied(out: tuple[bool, Any]) -> None:
            changed, layer = out
            if self.closed:
                return
            if changed:
                if root is None:
                    data, errors = layer
                    loader.set_user_layer(data, errors)
                else:
                    loaded = loader.project_file
                    if loaded is not None and path_key(loaded) == path_key(file):
                        loader.set_project_layer(layer)
                    app.project_config_changed(root)
            self.refresh_board()
            self.frame.set_status_message(
                f"MicroPython: board set to {board}{where}"
                if board
                else f"MicroPython: board detected{where}"
            )

        if root is not None:
            from untitled3000.services.micropython.mip import write_target_key

            file = root / CONFIG_DIR / CONFIG_FILE

            def work() -> tuple[bool, Any]:
                changed = write_target_key(root, "board", board, name)
                return changed, read_project_layer(file)

            self._submit(asyncio.to_thread(work), "MicroPython: set the board", applied)
            return
        file = loader.user_file
        fut = app.plugins.settings_writer.write(
            file,
            ["micropython", "board"],
            board,
            scope="user",
            remove=not board,
            after=loader.read_user_layer,
        )

        def done(f: Any) -> None:
            exc = f.exception()
            if exc is not None:
                app.dispatcher.post(lambda: self.report("MicroPython: set the board", exc))
            else:
                out = f.result()
                app.dispatcher.post(lambda: applied(out))

        fut.add_done_callback(done)

    # ------------------------------------------------------------------ panes

    def show_repl(self, *, focus: bool = False) -> None:
        if not self.frame.panes.is_shown("repl"):
            self.frame.panes.show("repl", True)
            self.frame.after_layout_change()
        self.repl.ensure_built()
        if focus:
            self.repl.focus()

    def repl_has_focus(self, focus: wx.Window | None) -> bool:
        return focus is not None and focus is self.repl.view

    # ------------------------------------------------------------------ connection

    def connect(self, port: str | None = None, *, remember: bool = False) -> None:
        """Connect (to ``port``, else the remembered / configured port). ``remember``: store
        ``port`` for this project (the port picker)."""
        if self._refuse_while_flashing():
            return
        self._stop_reconnect()
        self.lost = False
        snap, root = self._snapshot()
        target = self.active_target_name()  # the remembered port belongs to this target
        if self.connected and port is None:
            self.frame.set_status_message(f"MicroPython: already connected to {self.port}")
            self.show_repl()
            return
        if self._connecting is not None and not self._connecting.done():
            return

        async def go() -> DeviceInfo | None:
            if remember:
                await asyncio.to_thread(self.ports.remember, root, port, target)
            _r, s = await self._connect_coro(snap, root, None if port == "auto" else port)
            return s.info

        def done(info: DeviceInfo | None) -> None:
            self._connecting = None
            self.frame.set_status_message(
                f"MicroPython: connected to {self.port}"
                + (f" ({info.summary})" if info is not None else "")
            )

        def failed(exc: BaseException) -> None:
            self._connecting = None
            self.repl.info(f"Cannot connect: {exc}")
            self.report("MicroPython: connect", exc)
            self.update_status()

        self._connecting = self._submit(go(), "MicroPython: connect", done, failed)

    def disconnect(self) -> None:
        self._stop_reconnect()
        self.lost = False
        s = self.session
        if s is None or (not s.connected and s.state != "connecting"):
            self.update_status()
            return
        # a connect under way (a reconnect attempt) finishes first, then this disconnects
        self._submit(s.disconnect(), "MicroPython: disconnect")

    def reconnect(self) -> None:
        """Header button / status menu after a lost connection: the same port again."""
        self.connect(self.port or None)

    def _start_reconnect(self) -> None:
        limit = int(self.ui_setting("reconnect_auto_s", 30))
        if limit <= 0 or not self.port:
            return
        self._reconnect = _Reconnect(time.monotonic() + limit, self.port)
        self._schedule_reconnect()

    def _schedule_reconnect(self) -> None:
        r = self._reconnect
        if r is None or self.closed:
            return
        delay = RECONNECT_DELAYS[min(r.attempt, len(RECONNECT_DELAYS) - 1)]
        if time.monotonic() + delay > r.deadline:
            self._reconnect = None
            self.repl.info("The board did not come back. Reconnect when it is ready.")
            self.update_status()
            return
        r.timer = self.app.dispatcher.call_later(delay, self._try_reconnect)
        self.update_status()

    def _try_reconnect(self) -> None:
        r = self._reconnect
        if r is None or self.closed:
            return
        r.attempt += 1
        snap, root = self._snapshot()

        def failed(exc: BaseException) -> None:
            if self._reconnect is r:
                self._schedule_reconnect()

        # attach without Ctrl+C: interrupting main.py again could trip a watchdog again
        r.future = self._submit(
            self._connect_coro(snap, root, r.port, interrupt=False),
            "MicroPython: reconnect",
            None,
            failed,
        )
        self.update_status()

    def _stop_reconnect(self) -> None:
        r, self._reconnect = self._reconnect, None
        if r is not None and r.timer is not None:
            r.timer.cancel()

    def select_port(self) -> None:
        """Quick panel over the serial ports (likely MicroPython boards first)."""
        from untitled3000.ui.palette import QuickItem

        async def ports() -> list[Any]:
            from untitled3000.services.micropython import list_ports_async

            return await list_ports_async()

        def show(found: list[Any]) -> None:
            items = [QuickItem("Auto-detect", "first board that looks like MicroPython", "auto")]
            for p in sorted(found, key=lambda p: not p.likely_micropython):
                hint = "likely MicroPython" if p.likely_micropython else p.description
                if self.connected and p.device == self.port:
                    hint = "connected · " + hint
                items.append(QuickItem(p.label, hint, p.device))
            items.append(
                QuickItem("Other port…", "type a name: COM7, /dev/ttyACM0, socket://…", None)
            )

            def chosen(it: QuickItem) -> None:
                port = it.payload
                if port is None:
                    port = dialogs.ask_text(self.frame, "Port name:", self.port or "COM")
                    if not port:
                        return
                self.connect(port, remember=True)

            self.frame.quick_panel().show(
                items, chosen, placeholder="Connect to a MicroPython board…"
            )

        self._submit(ports(), "MicroPython: list ports", show)

    def status_menu(self) -> list[tuple[str, str]]:
        """Entries of the status field's popup menu: (label, command id)."""
        items: list[tuple[str, str]] = []
        if self.connected:
            items.append(("Disconnect", "micropython.disconnect"))
        elif self._reconnect is not None:
            items.append(("Stop Reconnecting", "micropython.disconnect"))
        else:
            items.append(("Reconnect" if self.lost else "Connect", "micropython.connect"))
        items += [
            ("Select Port…", "micropython.select_port"),
            ("Show REPL", "micropython.focus_repl"),
            ("Device Files", "micropython.toggle_device_files"),
        ]
        if self.connected:
            items += [
                ("Soft Reset", "micropython.soft_reset"),
                ("Hard Reset", "micropython.hard_reset"),
            ]
        return items

    # ------------------------------------------------------------------ REPL input

    def repl_send(self, data: bytes | str) -> None:
        if self._refuse_while_flashing():
            return
        s = self.session
        if s is None or not s.connected:
            self.frame.set_status_message(
                "MicroPython: not connected — Connect from the REPL header or the status bar"
            )
            return
        s.repl_write(data)

    def interrupt(self) -> None:
        """Ctrl+C: stop the running file, cancel a file operation, or KeyboardInterrupt the
        program running in the REPL (``main.py``)."""
        if self._refuse_while_flashing():
            return
        s = self.session
        if s is None or not s.connected:
            self.frame.set_status_message("MicroPython: not connected")
            return
        if self.running is None and s.busy:
            s.cancel_operation()
            self.frame.set_status_message(f"MicroPython: cancelling {self.busy or 'operation'}…")
        else:
            s.interrupt()

    def paste(self, text: str) -> None:
        if (
            len(text) > model.PASTE_RUN_LIMIT
            and model.prompt_state(self.repl.term.current_line())[0]
        ):
            self.run_source(text, None, "paste")  # raw-paste: flow-controlled, no echo
            return
        self.repl_send(model.paste_bytes(text, self.repl.term.current_line()))

    # ------------------------------------------------------------------ run

    def run_view(self, view: EditorView) -> None:
        name = view.buffer.path.name if view.buffer.path is not None else view.buffer.display_name
        self.run_source(view.get_text(), view.buffer.path, name)

    def run_source(self, source: str, path: Path | None, name: str) -> None:
        if self._refuse_while_flashing():
            return
        if self.running is not None:
            self.frame.set_status_message(
                f"MicroPython: {self.running_name} is still running — stop it first"
            )
            return
        self.show_repl()
        snap, root = self._snapshot()
        label = self.target_label()  # the target the run started on
        self.repl.begin_run(path, name)
        self.running_name = name

        async def go() -> RunResult:
            from untitled3000.core.mpy_paths import DevicePathMapper

            r, s = await self._connect_coro(snap, root)
            st = r.settings
            tg = r.target
            base = root if root is not None else (path.parent if path is not None else None)
            mapper = tg.mapper(base) if base is not None else DevicePathMapper()
            if s.mount_root is not None:  # imports come from the PC: its files are at /remote
                mapper = DevicePathMapper(s.mount_root, s.mount_point, device_cwd=s.mount_point)
            return await s.run(
                source,
                local_path=path,
                mapper=mapper,
                timeout=st.run_timeout,
                soft_reset=st.soft_reset_before_run,
            )

        def done(res: RunResult) -> None:
            self._run_finished()
            tb = res.traceback
            if res.timed_out:
                self.frame.set_status_message(f"MicroPython: {name} stopped (time limit)")
            elif res.interrupted:
                self.frame.set_status_message(f"MicroPython: {name} stopped")
            elif tb is not None:
                loc = tb.location
                where = ""
                if loc is not None:
                    where = f"{loc.local_path.name if loc.local_path else loc.file}:{loc.line} "
                self.frame.show_error(f"MicroPython: {where}{tb.summary}")
            else:
                self.frame.set_status_message(
                    self._tagged(f"MicroPython: {name} finished ({res.duration:.1f} s)", label)
                )

        def failed(exc: BaseException) -> None:
            self._run_finished()
            self.report(f"MicroPython: run {name}", exc)

        self.running = self._submit(go(), f"MicroPython: run {name}", done, failed)
        self.update_status()

    def _run_finished(self) -> None:
        self.running = None
        self.running_name = ""
        self.repl.end_run()
        self.update_status()

    def stop(self) -> None:
        self.interrupt()

    # ------------------------------------------------------------------ mount

    def mount(self) -> None:
        """Mount the active target's sync root on the connected board (``/remote``)."""
        if self._refuse_while_flashing():
            return
        if not self.connected:
            self.frame.set_status_message("MicroPython: not connected")
            return
        if self.mounted:
            self.frame.set_status_message("MicroPython: a folder is already mounted")
            return
        if self.running is not None:
            self.frame.set_status_message(
                f"MicroPython: {self.running_name} is still running — stop it first"
            )
            return
        _snap, root = self._snapshot()
        if root is None:
            self.frame.show_error(
                "MicroPython: open the project folder first (the mount serves its sync_root)"
            )
            return
        self._mount_label = self.target_label()  # the target it was started for

        async def go(r: Resolved, s: DeviceSession) -> tuple[Path, str, bool]:
            from untitled3000.core.mpy_secrets import normalize_device_file

            local = r.target.local_root(root)
            if not await asyncio.to_thread(local.is_dir):
                raise UiError(f"the sync root {local} does not exist (micropython.sync_root)")
            writable = r.settings.mount_writable
            secrets = normalize_device_file(r.target.secrets_file)
            point = await s.mount(
                local,
                writable=writable,
                secrets=[secrets] if secrets else [],
                excludes=[*r.project_exclude, *r.target.sync_exclude],
            )
            return local, point, writable

        def done(res: tuple[Path, str, bool]) -> None:
            local, point, writable = res
            mode = "writable" if writable else "read-only"
            self.repl.info(f"Mounted {local} at {point} ({mode}).")
            self.frame.set_status_message(
                self._tagged(f"MicroPython: {local.name} mounted at {point} ({mode})")
            )

        def failed(exc: BaseException) -> None:
            self._mount_label = ""
            self.report("MicroPython: mount", exc)

        self._with_session("MicroPython: mount", go, done, failed)

    def unmount(self) -> None:
        s = self.session
        if s is None or not s.connected or not self.mounted:
            self.frame.set_status_message("MicroPython: nothing is mounted")
            return
        if self.running is not None:
            self.frame.set_status_message(
                f"MicroPython: {self.running_name} is still running — stop it first"
            )
            return

        def done(_: None) -> None:
            self.repl.info("Unmounted.")
            self.frame.set_status_message("MicroPython: folder unmounted")

        self._submit(s.unmount(), "MicroPython: unmount", done)

    # ------------------------------------------------------------------ resets

    def soft_reset(self) -> None:
        self.show_repl()
        self._with_session("MicroPython: soft reset", lambda r, s: s.soft_reset(run_main=True))

    def hard_reset(self) -> None:
        self.show_repl()

        def done(info: Any) -> None:
            self.frame.set_status_message("MicroPython: board reset and reconnected")

        self._with_session("MicroPython: hard reset", lambda r, s: s.hard_reset(), done)

    # ------------------------------------------------------------------ board info

    def board_info(self) -> None:
        """Read the board's facts (firmware, RAM, flash, ``.mpy`` version) on demand. A
        board that is running a program is only read after the user agreed to interrupt it."""
        from untitled3000.services.micropython.probe import probe

        label = self.target_label()

        def ask(interrupt: bool) -> None:
            async def go(r: Resolved, s: DeviceSession) -> Any:
                return await probe(s, modules=False, interrupt=interrupt)

            self.frame.set_status_message("MicroPython: reading the board…", timeout=0)
            self._with_session("MicroPython: board info", go, done, failed)

        def done(res: Any) -> None:
            self.frame.set_status_message("")
            if res.refused is not None:
                if dialogs.confirm(
                    self.frame,
                    "A program is running on the board. Reading the board info stops it.",
                    action="Stop it and read",
                ):
                    ask(True)
                return
            if res.cancelled or res.facts is None:
                self.frame.set_status_message("MicroPython: board info cancelled")
                return
            from untitled3000.core.mpy_budget import describe_board

            text = describe_board(res.facts)
            if res.error:
                text += f"\n\nThe board reported an error: {res.error}"
            dialogs.show_info(self.frame, f"Board info ({label})" if label else "Board info", text)

        def failed(exc: BaseException) -> None:
            self.frame.set_status_message("")
            self.report("MicroPython: board info", exc)

        ask(False)

    # ------------------------------------------------------------------ sync / upload

    def sync(self, *, download_ok: bool = False, target: str | None = None) -> None:
        """Plan (dry run) → review dialog → apply with progress. With
        ``micropython.mpy_compile`` the ``.py`` files are compiled first; the mpy-cross tool is
        downloaded only after the user agreed (``download_ok``). The whole sync belongs to the
        target it started on (``target``: the one a repeated call after the download question
        keeps)."""
        snap, root = self._snapshot()
        if target is not None:
            snap[ACTIVE_KEY] = target
        started = snap.get(ACTIVE_KEY)
        if root is None:
            self.frame.show_error(
                "MicroPython: open the project folder first (Sync copies its sync_root)"
            )
            return
        scope = (path_key(root), started)  # what the password warnings of this sync belong to
        svc = self._board_service()

        async def plan() -> SyncPlan | ToolNeeded:
            from untitled3000.services.micropython.mpycross import (
                MpyCrossError,
                ToolNeeded,
                make_compiler,
            )

            r, s = await self._connect_coro(snap, root)
            st = r.target
            local = st.local_root(root)
            if not await asyncio.to_thread(local.is_dir):
                raise UiError(f"the sync root {local} does not exist (micropython.sync_root)")
            compiler = None
            if st.compile_options.enabled:
                try:
                    tool = await make_compiler(
                        s.info,
                        st.compile_options,
                        allow_download=download_ok,
                        progress=lambda line: self.app.dispatcher.post(
                            lambda: self.frame.set_status_message(f"MicroPython: {line}", timeout=0)
                        ),
                    )
                except MpyCrossError as e:
                    raise UiError(str(e)) from None
                if isinstance(tool, ToolNeeded):
                    return tool
                compiler = tool
            generated, protect, secret_notes, withhold = await self._board_secrets_file(
                svc, r, root
            )
            plan = await s.plan_sync(
                local,
                device_root=st.device_root,
                excludes=[*r.project_exclude, *st.sync_exclude],
                delete_remote=st.sync_delete_remote,
                compiler=compiler,
                generated=generated,
                protect=protect,
                scan_secrets=True,
                notes=secret_notes,
                withhold=withhold,
            )
            return plan

        self._clear_compile_problems()  # a plan that fails (or compiles nothing) leaves none
        self._clear_secret_warnings()
        self.frame.set_status_message("MicroPython: comparing files with the board…", timeout=0)
        self._submit(plan(), "MicroPython: sync", lambda p: self._review_plan(p, started, scope))

    def _board_service(self) -> SecretService:
        """The app's one board-secrets service (the OS store + ``board-secrets.json``),
        created once on the GUI thread (``app.board_secret_service``) so two windows never
        write the index side by side. The returned object is thread-safe."""
        from untitled3000.platform.secrets import native_store
        from untitled3000.services.micropython.secrets import BOARD_INDEX_FILE, make_board_service

        svc = self.app.board_secret_service
        if svc is None:
            svc = make_board_service(native_store(), self.app.paths.data_dir / BOARD_INDEX_FILE)
            self.app.board_secret_service = svc
        return svc

    async def _board_secrets_file(
        self, svc: SecretService, r: Resolved, root: Path
    ) -> tuple[GeneratedFile | None, str | None, list[str], str | None]:
        """``(the file to write, the board path to leave alone, plan notes, a local file of that
        name to withhold)`` for this sync.
        A ``secrets_file`` that is not a relative ``.py`` path writes nothing (a note names
        the setting) and protects its normalised best guess; secrets that cannot all be read
        write nothing and protect the file (a partial file would break the program)."""
        from untitled3000.core.mpy_secrets import normalize_device_file, valid_device_file
        from untitled3000.services.micropython.secrets import BoardSecrets

        raw = r.target.secrets_file
        bs = BoardSecrets(svc, root, r.target.name)
        if not valid_device_file(raw):
            guess = normalize_device_file(raw)
            names = await asyncio.to_thread(bs.names)
            note = (
                f"micropython.secrets_file {raw!r} is not a relative .py path (like "
                "'secrets.py'); the board secrets were not written"
                if names
                else None
            )
            return None, guess, [note] if note else [], None
        result = await asyncio.to_thread(bs.generated_file, raw)
        notes = [result.note] if result.note else []
        withhold = raw if result.withhold else None
        return result.file, (raw if result.file is None else None), notes, withhold

    async def _is_secrets_path(
        self, snap: dict[str, Any], root: Path | None, device_path: str
    ) -> bool:
        """``device_path`` is the active target's secrets file on the board."""
        from untitled3000.core import mpy_paths
        from untitled3000.core.mpy_secrets import normalize_device_file

        t = (await self._resolve(snap, root)).target
        rel = normalize_device_file(t.secrets_file)
        if rel is None:
            return False
        secrets = mpy_paths.join(mpy_paths.normpath(t.device_root or "/"), rel)
        return mpy_paths.normpath(device_path) == secrets

    def edit_secrets(self) -> None:
        """Open the secrets dialog (names + masked values) for the project and target."""
        snap, root = self._snapshot()
        if root is None:
            self.frame.show_error(
                "MicroPython: open the project folder first (secrets are per project)"
            )
            return
        from untitled3000.services.micropython.secrets import BoardSecrets, SecretRead

        svc = self._board_service()

        async def load() -> tuple[BoardSecrets, str, SecretRead]:
            r = await self._resolve(snap, root)
            bs = BoardSecrets(svc, root, r.target.name)
            reason = await asyncio.to_thread(bs.unavailable)
            found = SecretRead(unavailable=reason) if reason else await asyncio.to_thread(bs.read)
            return bs, r.target.name, found

        def loaded(res: tuple[BoardSecrets, str, SecretRead]) -> None:
            bs, target, found = res
            if found.index_error is not None:
                dialogs.show_info(
                    self.frame,
                    "Board secrets",
                    f"{found.index_error} (board-secrets.json in the editor's user data folder "
                    "is damaged).\nNothing was changed.",
                )
                return
            if found.unavailable is not None and not found.unreadable:
                dialogs.show_info(
                    self.frame,
                    "Board secrets",
                    "There is no system credential store to keep the secrets in "
                    f"({found.unavailable}).\nNothing was changed.",
                )
                return
            if found.unavailable is not None:
                dialogs.show_info(
                    self.frame,
                    "Board secrets",
                    f"The credential store is not usable ({found.unavailable}), so the stored "
                    "secrets cannot be read or changed now.\nNothing was changed.",
                )
                return
            edit = dialogs.edit_secrets(
                self.frame, found.values, target, found.unreadable, bool(self._label_of(target))
            )
            if edit is None:
                return

            async def save() -> dict[str, str]:
                if edit.forget_all:
                    return await asyncio.to_thread(bs.forget_all)
                return await asyncio.to_thread(bs.apply, edit.changes)

            def saved(failed: dict[str, str]) -> None:
                n = len(edit.changes) if not edit.forget_all else 0
                if failed:
                    first = next(iter(failed))
                    self.frame.show_error(
                        f"MicroPython: {len(failed)} secret change(s) failed "
                        f"({first}: {failed[first]}); the others were saved"
                    )
                elif edit.forget_all:
                    self.frame.set_status_message(
                        "MicroPython: all secrets of this target forgotten"
                    )
                elif n:
                    self.frame.set_status_message(
                        f"MicroPython: {n} secret(s) saved; they reach the board with the next sync"
                    )
                else:
                    self.frame.set_status_message("MicroPython: secrets unchanged")

            self._submit(save(), "MicroPython: secrets", saved)

        self._submit(load(), "MicroPython: secrets", loaded)

    def _review_plan(
        self,
        plan: SyncPlan | ToolNeeded,
        started: str | None = None,
        scope: tuple[str, str | None] | None = None,
    ) -> None:
        label = self._label_of(started)
        self.frame.set_status_message("")
        from untitled3000.services.micropython.mpycross import ToolNeeded

        if isinstance(plan, ToolNeeded):
            if dialogs.confirm(
                self.frame,
                f"Compiling to .mpy needs the tool mpy-cross ({plan.requirement}), matching "
                "this board's firmware. It is downloaded once from PyPI into the editor's cache "
                "(nothing is installed system-wide).",
                action="Download and sync",
            ):
                self.sync(download_ok=True, target=started)
            else:
                self.frame.set_status_message("MicroPython: sync cancelled")
            return
        self._publish_compile_problems(plan)
        self._publish_secret_warnings(plan, scope)
        if plan.problems:
            first = plan.problems[0]
            self.frame.set_status_message(
                f"MicroPython: {len(plan.problems)} file(s) not compiled "
                f"({first.rel}: {first.reason()})"
            )
        if plan.is_noop:
            if not plan.problems:
                self.frame.set_status_message(
                    self._tagged(f"MicroPython: board is up to date ({plan.summary()})", label)
                )
            return
        if label:
            keep = dialogs.review_sync(self.frame, plan, target=label)
        else:
            keep = dialogs.review_sync(self.frame, plan)
        if keep is None:
            self.frame.set_status_message("MicroPython: sync cancelled")
            return
        self.apply_plan(model.filter_plan(plan, keep), target=started)

    def _clear_compile_problems(self) -> None:
        pins = self.pins
        if pins is None:
            return
        from untitled3000.core.mpy_compile import SERVER

        for uri in self._compile_uris:
            pins.store.set(uri, SERVER, [])
        self._compile_uris = set()

    def _publish_compile_problems(self, plan: SyncPlan) -> None:
        """mpy-cross errors as diagnostics on the source line (the pin checks' store, its own
        source name); files that compile now lose their old ones."""
        pins = self.pins
        if pins is None:
            return
        from untitled3000.core.diagnostics import Diagnostic, Severity
        from untitled3000.core.mpy_compile import SERVER
        from untitled3000.core.textpos import Pos, Span
        from untitled3000.core.uris import path_to_uri

        store = pins.store
        now: dict[str, Diagnostic] = {}
        for p in plan.problems:
            line = max((p.line or 1) - 1, 0)
            span = Span(Pos(line, 0), Pos(line, p.end_col))
            now[path_to_uri(p.path)] = Diagnostic(
                span, p.message, Severity.ERROR, source=SERVER, server=SERVER
            )
        for uri in self._compile_uris - set(now):
            store.set(uri, SERVER, [])
        for uri, diag in now.items():
            store.set(uri, SERVER, [diag])
        self._compile_uris = set(now)

    def _scope_key(self) -> tuple[str, str | None]:
        root = self.frame.project_root
        return (path_key(root) if root is not None else "", self.active_target_name())

    def _clear_secret_warnings(self) -> None:
        """The "looks like a password" warnings go (a failed or cancelled plan, another
        project or target): they come back with the next plan."""
        pins = self.pins
        if pins is not None:
            for uri in self._secret_uris:
                pins.store.set(uri, SECRETS_SERVER, [])
        self._secret_uris = set()

    def _publish_secret_warnings(
        self, plan: SyncPlan, scope: tuple[str, str | None] | None = None
    ) -> None:
        """Warnings (source ``micropython``) on the lines that look like a password; files
        that are clean now lose their old ones."""
        pins = self.pins
        if pins is None:
            return
        from untitled3000.core.diagnostics import Diagnostic, Severity
        from untitled3000.core.textpos import Pos, Span
        from untitled3000.core.uris import path_to_uri

        store = pins.store
        self._secret_scope = scope if scope is not None else self._scope_key()
        now: dict[str, list[Diagnostic]] = {}
        for f in plan.secret_files:
            now[path_to_uri(f.path)] = [
                Diagnostic(
                    Span(Pos(h.line - 1, h.col), Pos(h.line - 1, h.end_col)),
                    h.message,
                    Severity.WARNING,
                    source="micropython",
                    server=SECRETS_SERVER,
                )
                for h in f.hits
            ]
        for uri in self._secret_uris - set(now):
            store.set(uri, SECRETS_SERVER, [])
        for uri, diags in now.items():
            store.set(uri, SECRETS_SERVER, diags)
        self._secret_uris = set(now)

    def apply_plan(
        self,
        plan: SyncPlan,
        on_done: Callable[[SyncResult], None] | None = None,
        target: str | None = None,
    ) -> None:
        if plan.is_noop:
            return
        if target is None:
            target = self.active_target_name()
        label = self._label_of(target)

        def done(res: SyncResult) -> None:
            text = self._tagged(model.describe_sync(res), label)
            if res.failed:
                self.frame.show_error(f"MicroPython: {text}")
            else:
                self.frame.set_status_message(f"MicroPython: {text}")
            self.files.refresh()
            if on_done is not None:
                on_done(res)

        self._with_session(
            "MicroPython: sync", lambda r, s: s.apply_sync(plan), done, target=target
        )

    def upload_view(self, view: EditorView) -> None:
        """Upload the tab's text (saved or not) to its board path: the sync mapping for files
        under ``sync_root``, else asks (default ``/<name>``)."""
        from untitled3000.core.textfile import encode_text

        path = view.buffer.path
        if path is None:
            self.frame.show_error("MicroPython: save the file first (it needs a name on the board)")
            return
        data = encode_text(view.get_text(), view.buffer.fmt)
        snap, root = self._snapshot()

        async def target() -> str | None:
            r = await self._resolve(snap, root)
            if root is None:
                return None
            return r.target.mapper(root).to_device(path)

        def chosen(dev: str | None) -> None:
            if dev is None:
                dev = dialogs.ask_text(
                    self.frame,
                    f"{path.name} is outside the sync root. Board path:",
                    "/" + path.name,
                )
                if not dev:
                    return
            self.write_remote(
                dev,
                data,
                then=lambda: self.frame.set_status_message(
                    f"MicroPython: uploaded {path.name} → {dev}"
                ),
            )

        self._submit(target(), "MicroPython: upload", chosen)

    # ------------------------------------------------------------------ files (for the pane)

    def list_dir(
        self,
        path: str,
        on_done: Callable[[list[RemoteEntry]], None],
        on_error: Callable[[BaseException], None] | None = None,
    ) -> Any:
        return self._with_session(
            f"MicroPython: ls {path}", lambda r, s: s.listdir(path), on_done, on_error
        )

    def walk(self, path: str, on_done: Callable[[list[RemoteEntry]], None]) -> Any:
        return self._with_session(f"MicroPython: list {path}", lambda r, s: s.walk(path), on_done)

    def write_remote(
        self, path: str, data: bytes, *, then: Callable[[], None] | None = None
    ) -> None:
        def done(_: None) -> None:
            self.files.refresh()
            if then is not None:
                then()

        self._with_session(
            f"MicroPython: upload {path}", lambda r, s: s.write_file(path, data), done
        )

    async def _confirm_async(self, message: str, action: str) -> bool:
        """Ask the user from a coroutine on the loop: the question is shown on the GUI thread."""
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[bool] = loop.create_future()

        def ask() -> None:
            try:
                answer = dialogs.confirm(self.frame, message, action=action)
            except Exception as e:
                loop.call_soon_threadsafe(fut.set_exception, e)
                return
            loop.call_soon_threadsafe(fut.set_result, answer)

        self.app.dispatcher.post(ask)
        return await fut

    def upload_files(self, locals_: list[Path], device_dir: str) -> None:
        from untitled3000.core.mpy_paths import join

        if not locals_:
            return

        async def up(r: Resolved, s: DeviceSession) -> int:
            n = 0
            for p in locals_:
                if await asyncio.to_thread(p.is_dir):
                    plan = await s.plan_sync(
                        p, device_root=join(device_dir, p.name), excludes=r.target.sync_exclude
                    )
                    est = plan.flash_estimate()
                    if est is not None and not est.fits:
                        ok = await self._confirm_async(
                            f"{est.warning()}\n\nUpload {p.name} anyway?", "Upload anyway"
                        )
                        if not ok:
                            continue
                    await s.apply_sync(plan)
                else:
                    await s.upload(p, join(device_dir, p.name))
                n += 1
            return n

        def done(n: int) -> None:
            self.frame.set_status_message(f"MicroPython: uploaded {n} item(s) to {device_dir}")
            self.files.refresh()

        self._with_session("MicroPython: upload", up, done)

    def download(
        self, device_path: str, local: Path, then: Callable[[Path], None] | None = None
    ) -> None:
        def done(p: Path) -> None:
            self.frame.set_status_message(f"MicroPython: downloaded {device_path} → {p}")
            if then is not None:
                then(p)

        async def down(r: Resolved, s: DeviceSession) -> Path:
            await asyncio.to_thread(local.parent.mkdir, parents=True, exist_ok=True)
            return await s.download(device_path, local)

        def go() -> None:
            self._with_session(f"MicroPython: download {device_path}", down, done)

        snap, root = self._snapshot()
        if root is None or not _is_inside(local, root):
            go()
            return

        def holds_secrets() -> Coroutine[Any, Any, bool]:
            return self._is_secrets_path(snap, root, device_path)

        def checked(secret: bool) -> None:
            if secret and not dialogs.confirm(
                self.frame,
                f"{device_path} holds your secrets (passwords, keys).\n\nSave it into the project?",
                action="Save it",
            ):
                self.frame.set_status_message("MicroPython: download cancelled")
                return
            go()

        self._submit(holds_secrets(), f"MicroPython: download {device_path}", checked)

    def mkdir(self, path: str) -> None:
        self._with_session(
            f"MicroPython: mkdir {path}", lambda r, s: s.mkdir(path), lambda _: self.files.refresh()
        )

    def remove(self, path: str, *, recursive: bool) -> None:
        self._with_session(
            f"MicroPython: delete {path}",
            lambda r, s: s.remove(path, recursive=recursive),
            lambda _: self.files.refresh(),
        )

    def rename(self, src: str, dst: str) -> None:
        self._with_session(
            f"MicroPython: rename {src}",
            lambda r, s: s.rename(src, dst),
            lambda _: self.files.refresh(),
        )

    # ------------------------------------------------------------------ edit on device

    def edit_remote(self, device_path: str) -> None:
        """Download a board file into the edit cache and open it; saving uploads it back."""
        uid = self.info.unique_id if self.info is not None else ""
        port = model.board_key(self.port or "board", uid)
        try:
            local = model.cache_path(self.cache_root, port, device_path)
        except ValueError as e:
            self.frame.show_error(f"MicroPython: {e}")
            return
        local = normalize_path(local)
        view = self.frame.find_view(local)
        if view is not None and view.dirty:
            self.frame.focus_view(view)  # unsaved edits: never overwrite them with a download
            return

        def opened(p: Path) -> None:
            self.frame.open_file(p)

        snap, root = self._snapshot()

        def checked(secret: bool) -> None:
            if secret:  # plaintext secrets never go into the edit cache, an editor tab or undo
                self.frame.show_error(
                    f"MicroPython: {device_path} holds your secrets; use MicroPython: Edit Secrets…"
                )
                return
            self.download(device_path, local, opened)

        self._submit(
            self._is_secrets_path(snap, root, device_path),
            f"MicroPython: open {device_path}",
            checked,
        )

    def device_path_of(self, path: Path) -> tuple[str, str] | None:
        """``(port_slug, device_path)`` if ``path`` is an edit-on-device copy."""
        return model.cache_device_path(self.cache_root, path)

    def _on_saved(self, ev: BufferSaved) -> None:
        if self.closed:
            return
        found = self.device_path_of(Path(ev.path))
        if found is None:
            return
        slug, dev = found
        if not self.connected:
            self.frame.show_error(
                f"MicroPython: {dev} saved locally only — not connected (connect and save again)"
            )
            return
        uid = self.info.unique_id if self.info is not None else ""
        if not model.same_board(slug, self.port, uid):
            self.frame.show_error(
                f"MicroPython: {dev} belongs to another board ({slug}); connected is "
                f"{self.port}" + (f" ({uid})" if uid else "") + " — not uploaded"
            )
            return
        local = Path(ev.path)

        async def up(r: Resolved, s: DeviceSession) -> None:
            await s.upload(local, dev)

        def done(_: None) -> None:
            self.frame.set_status_message(f"MicroPython: saved {dev} on the board")
            self.files.refresh()

        self._with_session(f"MicroPython: upload {dev}", up, done)

    # ------------------------------------------------------------------ tracebacks

    def open_frame(self, file: str, line: int, stdin_path: Path | None) -> None:
        """A clicked ``File "…", line N`` line → the local file at that line."""
        snap, root = self._snapshot()

        async def where() -> Path | None:
            from untitled3000.core.mpy_paths import DevicePathMapper

            r = await self._resolve(snap, root)
            base = root if root is not None else (stdin_path.parent if stdin_path else None)
            mapper = (
                r.target.mapper(base, stdin_path)
                if base is not None
                else DevicePathMapper(None, "/", stdin_path)
            )
            local = mapper.to_local(file)
            if local is not None and not await asyncio.to_thread(local.is_file):
                return None
            return local

        def go(local: Path | None) -> None:
            if local is None:
                self.frame.set_status_message(f"MicroPython: no local file for {file}")
                return
            self.frame.open_at(local, Pos(max(0, line - 1), 0))

        self._submit(where(), "MicroPython: open", go)

    # ------------------------------------------------------------------ stubs

    def stubs_text(self) -> str:
        if self.info is None:
            return (
                "Connect a board first: the stub package depends on its MicroPython port and "
                "version.\n\nGeneral pattern (from the project root):\n"
                '    uv pip install --target typings "micropython-<port>-stubs==<major.minor>.*"\n'
                "e.g. micropython-esp32-stubs==1.24.* or micropython-rp2-stubs==1.24.*\n\n"
                "basedpyright reads stubs from typings/ by default; typings/ is never synced."
            )
        from untitled3000.services.micropython import stub_advice

        return stub_advice(self.info).text


def _is_inside(path: Path, root: Path) -> bool:
    """``path`` lies under ``root`` (no file access)."""
    try:
        normalize_path(path).relative_to(normalize_path(root))
    except ValueError:
        return False
    return True
