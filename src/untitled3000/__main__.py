"""Entry point: ``python -m untitled3000 [files...]``."""

from __future__ import annotations

import argparse
import contextlib
import logging
import os
import sys
import time
import traceback
from collections.abc import Callable
from pathlib import Path
from typing import Any

T0 = time.perf_counter()


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="untitled3000", description="Untitled 3000 editor")
    p.add_argument("files", nargs="*", help="files to open")
    p.add_argument("--debug", action="store_true", help="log to stderr at DEBUG level")
    p.add_argument(
        "--new-instance",
        action="store_true",
        help="start a separate editor even when one is running (otherwise the files and "
        "folders are opened in the running one); it neither restores nor keeps the session: "
        "no hot exit, unsaved tabs are asked about when it closes",
    )
    p.add_argument(
        "--bench-startup",
        action="store_true",
        help="print time to first idle after the window is shown, then exit",
    )
    p.add_argument(
        "--self-test",
        action="store_true",
        help="smoke-test this build (docs, preview, edit/save, git gutter), print the results "
        "and exit with 0 or 1; uses a temporary U3K_HOME unless one is set",
    )
    return p.parse_args(argv)


def command_line_paths(files: list[str]) -> list[Path]:
    """The files / folders given on the command line as absolute paths, relative ones taken
    from the current folder (``u3k .`` in a terminal opens the terminal's folder)."""
    from untitled3000.core.paths import normalize_path

    return [normalize_path(f) for f in files]


#: Modules an installed build runs for ``<exe> -m <module>`` (it has no separate Python).
FROZEN_PYTHON_MODULES = frozenset(
    {
        "debugpy.adapter",
        # the editor's own debug adapters (services/dap/web.py)
        "untitled3000.services.dap.bridges.php",
        "untitled3000.services.dap.bridges.node",
    }
)


def python_module_request(argv: list[str], *, frozen: bool) -> tuple[str, list[str]] | None:
    """``(module, its argv)`` when an installed build is started as ``<exe> -m <module> …``.

    The debugger starts its adapter with ``sys.executable -m debugpy.adapter``; in a
    PyInstaller build ``sys.executable`` is the editor, which then runs the bundled module
    instead of opening a window. Only :data:`FROZEN_PYTHON_MODULES`; never from source.
    """
    if frozen and len(argv) >= 2 and argv[0] == "-m" and argv[1] in FROZEN_PYTHON_MODULES:
        return argv[1], argv[2:]
    return None


def _run_python_module(module: str, args: list[str]) -> int:
    import runpy

    sys.argv = [module, *args]
    try:
        runpy.run_module(module, run_name="__main__", alter_sys=True)
    except SystemExit as e:
        return e.code if isinstance(e.code, int) else (0 if e.code is None else 1)
    return 0


def _set_window_icons(frame: object) -> None:
    """The app icon in the title bar / task switcher (Windows, Linux; macOS uses the
    bundle's icon)."""
    import wx

    from untitled3000.core.paths import package_data_dir

    bundle = wx.IconBundle()
    for size in (16, 32, 48, 256):  # title bar, task bar / Alt+Tab, HiDPI (≈ 2 ms each)
        png = package_data_dir() / "icons" / f"untitled3000-{size}.png"
        if png.is_file():
            bundle.AddIcon(wx.Icon(str(png), wx.BITMAP_TYPE_PNG))
    if not bundle.IsEmpty() and isinstance(frame, wx.TopLevelWindow):
        frame.SetIcons(bundle)


def _create_wx_app() -> Any:
    """The wx.App; on macOS it also receives files from Finder ("Open With", drops on the
    Dock icon) through ``MacOpenFiles`` — queued until the main window can open them."""
    import wx

    class App(wx.App):
        def __init__(self) -> None:
            self.open_files: Callable[[list[str]], None] | None = None
            self._queued: list[str] = []
            super().__init__(False)

        def MacOpenFiles(self, fileNames: list[str]) -> None:
            self._queued.extend(fileNames)
            # raw wx.CallAfter: the wx.App exists before the Application and its dispatcher
            wx.CallAfter(self._flush_files)

        def _flush_files(self) -> None:
            if self.open_files is None:
                # raw wx.CallLater: the wx.App exists before the Application and its dispatcher
                wx.CallLater(200, self._flush_files)
                return
            names, self._queued = self._queued, []
            if names:
                self.open_files(names)

    return App()


def main(argv: list[str] | None = None) -> int:
    import faulthandler

    if sys.stderr is not None:  # a crash in native code (wx, Scintilla) prints Python stacks
        faulthandler.enable()
    from untitled3000 import platform
    from untitled3000.core.paths import is_frozen

    platform.restore_child_environment()  # before anything starts a process
    platform.extend_tool_path()  # Finder / Dock apps get a minimal PATH (macOS)
    raw = sys.argv[1:] if argv is None else argv
    module = python_module_request(raw, frozen=is_frozen())
    if module is not None:
        return _run_python_module(*module)
    args = parse_args(argv)
    # relative paths mean the start directory, which the editor leaves right away: it must
    # never run a program found there (Windows looks in the current directory first)
    args.files = [str(p) for p in command_line_paths(args.files)]
    home_env = os.environ.get("U3K_HOME")
    if home_env and not os.path.isabs(home_env):
        os.environ["U3K_HOME"] = os.path.abspath(home_env)
    platform.leave_start_directory()
    from untitled3000.core import startup_trace as trace

    trace.start(T0, enabled=True if args.bench_startup else None)
    trace.mark("args")

    from untitled3000.core.log import setup_logging
    from untitled3000.core.paths import default_paths

    temp_home: str | None = None
    if args.self_test and not os.environ.get("U3K_HOME"):
        import tempfile

        temp_home = os.environ["U3K_HOME"] = tempfile.mkdtemp(prefix="u3k-selftest-home-")
    paths = default_paths()
    setup_logging(paths.log_dir, debug=args.debug)
    log = logging.getLogger("untitled3000")
    if platform.redirection_guard():
        log.warning(
            "started with Windows' RedirectionGuard (inherited from the program that started "
            "the editor, e.g. an installer): nothing the editor starts can follow junctions "
            "the user made (uv's Pythons among them), so a project .venv's language server or "
            "debugger fails ('No Python at', 'uv trampoline failed to spawn Python child "
            "process'). Start the editor from the Start menu instead."
        )
    started = _single_instance(args, paths.data_dir)
    if started.kind == "handed_over":
        return 0
    trace.mark("instance")

    import wx

    wx_app = _create_wx_app()
    wx_app.SetAppName("Untitled 3000")
    from untitled3000.ui.app import configure_wx

    configure_wx(debug=args.debug)

    from untitled3000.ui.app import Application
    from untitled3000.ui.commands import register_builtin_commands

    trace.mark("wx_app")
    app = Application(paths, separate=started.kind == "separate")
    register_builtin_commands(app.registry)
    app.plugins.start()  # manifests only: no plugin code runs before the window is up
    trace.mark("app_ready")

    app.sync_native_appearance(live=False)

    from untitled3000.ui.main_frame import MainFrame

    frame = MainFrame(app)
    trace.mark("frame_built")
    if trace.enabled():
        heartbeat = wx.Timer(frame)
        frame.Bind(wx.EVT_TIMER, lambda e: trace.tick(), heartbeat)
        heartbeat.Start(10)

        def stop_heartbeat(evt: wx.CloseEvent) -> None:
            # a timer firing at a destroyed owner crashes on macOS (segfault on exit of
            # --bench-startup in the first Mac build); Windows just drops the message
            heartbeat.Stop()
            evt.Skip()

        frame.Bind(wx.EVT_CLOSE, stop_heartbeat)
        import threading

        if os.environ.get("U3K_TRACE_STACKS"):  # bench/startup.py --stacks
            ms = float(os.environ.get("U3K_TRACE_STACKS_MS", "150") or 150)
            trace.start_watchdog(threading.get_ident(), ms)

        def first_paint(evt: wx.PaintEvent) -> None:
            trace.mark("first_paint")
            evt.Skip()

        frame.notebook.Bind(wx.EVT_PAINT, first_paint)
    _set_window_icons(frame)
    platform.announce_running()  # lets the Windows installer see a running editor
    wx_app.open_files = lambda names: frame.open_files(
        [Path(n) for n in names], create_missing=True
    )

    def excepthook(etype: type[BaseException], value: BaseException, tb: object) -> None:
        log.error("unhandled exception:\n%s", "".join(traceback.format_exception(etype, value, tb)))  # type: ignore[arg-type]
        try:
            for w in app.windows:
                w.show_error(f"Internal error: {etype.__name__}: {value} (see log)")
        except Exception:
            pass

    sys.excepthook = excepthook

    geo = app.state.window
    if geo is not None and _on_some_display(geo.x, geo.y, geo.width, geo.height):
        frame.SetRect(wx.Rect(geo.x, geo.y, geo.width, geo.height))
        if geo.maximized:
            frame.Maximize()
    frame.Show()
    trace.mark("shown")
    trace.tick(seed=True)  # startup_busy until the first heartbeat (restore runs first)
    # Restore the last workspace (project or scratch session, incl. hot-exit buffers) unless
    # a folder was given on the command line; files given are opened on top of it.
    paths = command_line_paths(args.files)
    folders = [p for p in paths if p.is_dir()]
    last = None if app.separate_instance else app.state.last_active_project
    from untitled3000.core.paths import classify_path

    if folders:
        frame.workspace.load(folders[0])
    elif last is not None and classify_path(last) == "remote":
        # WSL / network project: a stat may boot a stopped distro or hang on a share —
        # start with the scratch workspace and switch once a background check says it's there
        from untitled3000.ui.folder_picker import open_folder_checked

        frame.workspace.load(None)
        open_folder_checked(frame, last)
    elif last is not None and last.is_dir():
        frame.workspace.load(last)
    else:
        frame.workspace.load(None)
    trace.mark("workspace_load_returned")
    files = [p for p in paths if not p.is_dir()]
    if files:
        frame.open_files(files, create_missing=True)
    _serve_instance(started, app, frame)

    def ensure_a_tab() -> None:
        # restored tabs are placeholders until shown (ui/lazy_tabs.py): count pages; tabs
        # restored in floating windows count too (no untitled tab appears in one of them)
        if frame and not any(a.notebook.GetPageCount() for a in frame.areas.all()):
            frame.new_file()

    app.dispatcher.call_later(0.4, ensure_a_tab)  # opened files load asynchronously

    if args.bench_startup:
        linger = int(os.environ.get("U3K_BENCH_LINGER_MS", "0") or 0)

        def report() -> None:
            for line in trace.report():
                print(line, flush=True)
            if frame:
                frame.Close(force=True)

        def on_idle(evt: wx.IdleEvent) -> None:
            frame.Unbind(wx.EVT_IDLE, handler=on_idle)
            trace.mark("first_idle")
            print(f"startup_to_idle_ms {(time.perf_counter() - T0) * 1000:.0f}", flush=True)
            # U3K_BENCH_LINGER_MS: keep running so the asynchronous phases (tabs, tree,
            # index, git, language servers) show up in the trace
            app.dispatcher.call_later((50 + linger) / 1000, report)

        frame.Bind(wx.EVT_IDLE, on_idle)

    if not (args.bench_startup or args.self_test):
        app.updates.start()  # timers only: the check runs in the background, later
    app.settings_problems.start()  # a timer: settings files are checked after startup

    self_test = None
    if args.self_test:
        from untitled3000.ui.selftest import SelfTest

        self_test = SelfTest(frame)
        self_test.start()

    log.info("started in %.0f ms", (time.perf_counter() - T0) * 1000)
    wx_app.MainLoop()
    if started.server is not None:  # the window is gone: the next start owns the instance
        started.server.close()
    app.shutdown()
    if temp_home is not None:
        import shutil

        logging.shutdown()  # closes the log file inside it
        shutil.rmtree(temp_home, ignore_errors=True)
    code = self_test.exit_code if self_test is not None else 0
    _end_if_stuck(code)
    return code


def _single_instance(args: argparse.Namespace, data_dir: Path) -> Any:
    """Own the instance, or hand the command line to the editor that does
    (``services/single_instance.py``; before ``wx`` is imported, so a hand-over is quick)."""
    from untitled3000.services import single_instance

    log = logging.getLogger("untitled3000")
    started = single_instance.start(
        data_dir,
        [str(p) for p in command_line_paths(args.files)],
        new_instance=args.new_instance,
        hand_over=not (args.bench_startup or args.self_test),
    )
    if started.kind == "handed_over":
        log.info("handed %d path(s) over to the running editor", len(args.files))
    elif started.kind == "separate":
        log.warning("running as a separate editor without the session: %s", started.reason)
    return started


def _serve_instance(started: Any, app: Any, frame: Any) -> None:
    """The window is up: later starts hand their command line to it from now on."""
    if started.server is not None:
        from untitled3000.ui.instance_requests import InstanceRequests

        requests = InstanceRequests(
            app.dispatcher, lambda: frame if frame and not frame.closing else None
        )
        started.server.serve(requests.handle)
    elif started.kind == "separate":
        frame.set_status_message(
            f"Separate editor ({started.reason}): this window neither restores nor keeps "
            "the session — unsaved tabs are asked about when it closes",
            timeout=20,
        )


def _end_if_stuck(code: int, grace: float = 3.0) -> None:
    """The window is gone and the services are stopped; a non-daemon thread still blocked
    (a library's, a plugin's — e.g. on a hung network share) would keep the windowless
    process alive, holding the installer's mutex. Give such threads ``grace`` seconds,
    then end the process at once (logs flushed)."""
    import threading

    def stuck() -> list[threading.Thread]:
        main = threading.main_thread()
        return [t for t in threading.enumerate() if t is not main and not t.daemon]

    deadline = time.monotonic() + grace
    while stuck() and time.monotonic() < deadline:
        time.sleep(0.05)
    left = stuck()
    if not left:
        return
    logging.getLogger("untitled3000").warning(
        "exiting although threads still run: %s", ", ".join(t.name for t in left)
    )
    logging.shutdown()
    for stream in (sys.stdout, sys.stderr):
        if stream is not None:
            with contextlib.suppress(Exception):
                stream.flush()
    os._exit(code)


def _on_some_display(x: int, y: int, w: int, h: int) -> bool:
    """Don't restore a window onto a monitor that is no longer connected."""
    import wx

    for i in range(wx.Display.GetCount()):
        if wx.Display(i).GetGeometry().Intersects(wx.Rect(x, y, max(w, 1), max(h, 1))):
            return True
    return False


if __name__ == "__main__":
    sys.exit(main())
