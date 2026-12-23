"""State shared by the parts of the debugger bridge: the per-project state, the manager."""

from __future__ import annotations

import concurrent.futures
import logging
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from untitled3000.core.async_bridge import Cancellable
from untitled3000.core.debug_lifecycle import SessionLifecycle
from untitled3000.core.session import session_key
from untitled3000.ui.debug.model import (
    ProjectDebug,
)

if TYPE_CHECKING:
    from untitled3000.core.breakpoints import BreakpointStore
    from untitled3000.core.launch import LaunchConfig
    from untitled3000.core.watches import WatchList
    from untitled3000.services.dap import (
        DebugManager,
        EvaluateResult,
        ExceptionFilter,
        StackFrame,
        Thread,
    )
    from untitled3000.ui.debug.bridge import DebugBridge
    from untitled3000.ui.debug.panes import DebugPanes
    from untitled3000.ui.editor.view import EditorView
    from untitled3000.ui.main_frame import MainFrame

log = logging.getLogger(__name__)

DEBUG_SYNTAXES = frozenset({"python"})  # files that get the breakpoint margin without any
SEND_DELAY = 0.3  # s: breakpoints moved by typing are re-sent to the session after this
STALE_DELAY = 0.25  # s after "running" before the stack / variables are cleared (steps)
STACK_PAGE = 20
CLOSE_WAIT = 2.0  # s the closing window waits for the debuggee to stop (was 6)
STATUS_FIELD = "debug"  # the session field of the status bar (ui/extensions.py)
DOCKER_KEY = "docker"  # = core.docker_debug.DOCKER_KEY (not imported at startup)


type Waiter = tuple[Callable[[int], None], Callable[[BaseException], None]]


def when_done(
    dispatcher: Any,
    fut: concurrent.futures.Future[Any],
    ok: Callable[[Any], None],
    failed: Callable[[BaseException], None] | None = None,
) -> None:
    """Run ``ok(result)`` / ``failed(exc)`` on the GUI thread (cancellation: neither)."""

    def done(f: concurrent.futures.Future[Any]) -> None:
        if f.cancelled():
            return
        exc = f.exception()
        if exc is not None:
            if failed is not None:
                fail = failed
                dispatcher.post(lambda: fail(exc))
            else:
                log.debug("debug request failed: %s", exc)
            return
        result = f.result()
        dispatcher.post(lambda: ok(result))

    fut.add_done_callback(done)


class BridgeHost:
    """Everything the parts (``views``, ``breakpoint_ops``, ``launch`` …) share."""

    def __init__(self, frame: MainFrame) -> None:
        self.frame = frame
        self.app = frame.app
        self.closed = False
        self._manager: DebugManager | None = None
        self._projects: dict[str, ProjectDebug] = {}
        self._raw: dict[str, Any] = {}  # session data not parsed yet (parsed on first use)
        # -- the session (one at a time: DebugManager(max_sessions=1)) --
        self.sid: int | None = None
        self.sname = ""
        self.sstate: str | None = None  # None: no session yet in this window
        self.stop_reason = ""
        self.exit_code: int | None = None
        self.capabilities: dict[str, Any] = {}
        self.exc_filters: tuple[ExceptionFilter, ...] = ()
        self.stopped_thread: int | None = None
        self.threads: list[Thread] = []
        self.frames: dict[int, list[StackFrame]] = {}  # thread id → frames loaded so far
        self.frames_total: dict[int, int | None] = {}
        self.current_frame: StackFrame | None = None
        self.current_thread: int | None = None
        self.exec_mark: tuple[str, int] | None = None  # (path, 0-based line) of the top frame
        self.frame_mark: tuple[str, int] | None = None  # selected frame (when not the top one)
        self.watch_results: dict[int, EvaluateResult | str] = {}  # watch id → result / error
        self._gen = 0  # bumped on every stop / resume: late answers are dropped
        self._stale_timer: Cancellable | None = None
        self._send_timer: Cancellable | None = None
        # path → the store its breakpoints are sent from (a project switch in between must
        # not send another project's empty list for it)
        self._unsent: dict[str, BreakpointStore] = {}
        self._after_end: Callable[[], None] | None = None  # start again after a restart prompt
        self._temp_bp: tuple[BreakpointStore, int] | None = None  # run to cursor
        # the session's project: its state and root, fixed while it runs (review D-10)
        self._spd: ProjectDebug | None = None
        self._sroot: Path | None = None
        self._resync = False  # the shown project changed during the session
        self.life = SessionLifecycle()  # idle / starting / live / restarting …
        self._pending_evals: list[str] = []  # console input waiting for the stopped frame
        self._hover_gen = 0
        self._hover: tuple[EditorView, str] | None = None  # (view, text) of our call tip
        # read-only tabs with sources only the adapter has (container libraries), by path
        self._ref_views: dict[str, EditorView] = {}
        self._library_notes: set[str] = set()  # Debug Console advice already given
        self.sconfig: LaunchConfig | None = None  # the configuration of the session
        # (bridge, event) after each manager event, (bridge, None) when the window closes
        self.listeners: list[Callable[[DebugBridge, Any], None]] = []
        # a plugin's start (start_config): (ready(session id), failed(exception))
        self._start_waiter: Waiter | None = None
        self.panes: DebugPanes  # made by DebugBridge (it needs the finished host)

    if TYPE_CHECKING:
        # Implemented by the other parts (``views`` … ``hover``) that call each other through
        # ``self``; declared here once so every part type-checks on its own.
        @property
        def docker_debug(self) -> Any: ...
        @property
        def frame_id(self) -> int | None: ...
        def repaint_path(self, path: str) -> None: ...
        def repaint_all(self) -> None: ...
        def run_to_line(self, view: EditorView, line: int | None = None) -> None: ...
        def start(
            self, *, name: str | None = None, pick: bool = False, no_debug: bool = False
        ) -> None: ...
        def continue_(self) -> None: ...
        def stop(self) -> None: ...
        def _flush_send(self) -> None: ...
        def _unbind_session(self) -> None: ...
        def _view_line(self, view: EditorView, line: int | None) -> tuple[str, int] | None: ...
        def _bp_changed(self, path: str) -> None: ...
        def _load_threads(self, gen: int) -> None: ...
        def refresh_inspection(self) -> None: ...
        def _reset_session(self, name: str) -> None: ...
        def _update_status(self) -> None: ...
        def _waiter(self) -> Waiter | None: ...
        def _drop_temp_breakpoint(self) -> None: ...
        def _release_dwell(self) -> None: ...
        def _hide_hover(self) -> None: ...
        def _hide_panes(self, *, keep_console: bool) -> None: ...
        def select_frame(
            self, frame: StackFrame | None, *, reveal: bool = True, thread_id: int | None = None
        ) -> None: ...
        def _stack_failed(self, gen: int, exc: BaseException) -> None: ...
        def _ensure_dwell(self, view: EditorView) -> None: ...
        def _evaluate(self, expression: str) -> None: ...
        def evaluate_watches(self) -> None: ...
        def _on_event(self, ev: Any) -> None: ...
        def _ended(self) -> None: ...
        def toggle_breakpoint(self, view: EditorView, line: int | None = None) -> None: ...
        def _margin_menu(self, view: EditorView, line: int) -> None: ...
        def _hover_start(self, view: EditorView, pos: int) -> None: ...
        def _hover_end(self, view: EditorView) -> None: ...
        def _send(self, path: str, *, now: bool = False) -> None: ...

    # == state ===============================================================================
    @property
    def state(self) -> ProjectDebug:
        """The shown project's debug state."""
        return self._state_for(self.frame.project_root)

    def _state_for(self, root: Path | None) -> ProjectDebug:
        key = session_key(root)
        st = self._projects.get(key)
        if st is None:
            raw = self._raw.pop(key, None)
            st = ProjectDebug.from_json(raw) if raw is not None else ProjectDebug()
            self._projects[key] = st
        return st

    def _may_have_breakpoints(self) -> bool:
        """Cheap check (no parsing) whether the shown project has any breakpoint."""
        key = session_key(self.frame.project_root)
        st = self._projects.get(key)
        if st is not None:
            return len(st.store) > 0
        raw = self._raw.get(key)
        return isinstance(raw, dict) and bool(raw.get("breakpoints"))

    @property
    def store(self) -> BreakpointStore:
        return self.state.store

    @property
    def session_store(self) -> BreakpointStore:
        """The breakpoints of the session's project (the shown one without a session)."""
        return (self._spd or self.state).store

    @property
    def watches(self) -> WatchList:
        return self.state.watches

    @property
    def _starting(self) -> bool:
        return self.life.starting

    @property
    def alive(self) -> bool:
        return self.sstate in ("initializing", "running", "stopped", "exited") or self.life.starting

    @property
    def stopped(self) -> bool:
        return self.sstate == "stopped"

    @property
    def running(self) -> bool:
        return self.sstate == "running"

    @property
    def can_pause(self) -> bool:
        """The program runs and its debugger can be asked to pause it (a pack may say it
        cannot: ``"can_pause": false``)."""
        return self.running and self.pauseable

    @property
    def pauseable(self) -> bool:
        """The session's debugger type can pause (true without a live session: ``sconfig``
        is kept after a session ends, so it only counts while the session is alive)."""
        from untitled3000.core.launch import can_pause_type

        c = self.sconfig
        return can_pause_type(c.type if c is not None and self.alive else None)

    def context_keys(self) -> dict[str, bool]:
        return {
            "debug_active": self.alive,
            "debug_stopped": self.stopped,
            "debug_running": self.running,
            "debug_can_pause": self.can_pause,
        }

    def setting(self, key: str, default: Any) -> Any:
        return self.app.settings.get(f"debug.{key}", default)

    @property
    def manager_if_started(self) -> DebugManager | None:
        """The window's debug manager if one was created (never creates it)."""
        return self._manager

    @property
    def manager(self) -> DebugManager:
        """The window's debug manager (created on first use: keeps startup lean)."""
        if self._manager is None:
            from untitled3000.services.dap import DebugManager, settings_from

            app = self.app

            def sink(ev: Any) -> None:
                app.dispatcher.post(lambda: self._on_event(ev))

            self._manager = DebugManager(
                app.runtime,
                sink,
                settings=settings_from(app.settings.get),
                root=self.frame.project_root,
            )
            self._sync_all()
        return self._manager

    def _sync_all(self) -> None:
        """Hand the current project's breakpoints / filters to the manager."""
        m = self._manager
        if m is None:
            return
        self._sync_store(m, self.store)

    def _sync_store(self, m: DebugManager, st: BreakpointStore) -> None:
        m.set_all_breakpoints(st.snapshot())
        m.set_function_breakpoints(st.function_breakpoints)
        m.set_exception_filters(st.exception_filters, st.exception_conditions)
        self._unsent.clear()

    # == persistence / projects ==============================================================
    def capture(self) -> dict[str, Any]:
        """The current project's debug state for its session (``misc["debug"]``)."""
        key = session_key(self.frame.project_root)
        if key not in self._projects and key in self._raw:  # never used: saved as loaded
            raw = self._raw[key]
            return dict(raw) if isinstance(raw, dict) else {}
        return self.state.to_json()

    def restore_state(self, root: Path | None, data: Any) -> None:
        """A session was loaded: adopt its debug state (unless this project's state is
        already in memory, e.g. a warm workspace)."""
        key = session_key(root)
        current = self._projects.get(key)
        if current is not None and current.loaded:
            return
        self._projects.pop(key, None)
        self._raw[key] = data  # parsed when first needed (keeps startup lean)
        if key == session_key(self.frame.project_root):
            self.project_changed()

    def project_changed(self) -> None:
        """The window shows another project: its breakpoints, watches, panes. A running
        session keeps its own project's root and breakpoints; the manager is switched when
        it ends."""
        if self.closed:
            return
        m = self._manager
        if m is not None:
            if self._spd is not None:
                self._resync = True
            else:
                m.configure(root=self.frame.project_root)
                self._sync_all()
        self.repaint_all()
        self.panes.refresh_all()
