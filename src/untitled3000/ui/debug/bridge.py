"""Per-window debugger bridge: editor views + debug panes ↔ the window's ``DebugManager``.

* **State per project** (:class:`~.model.ProjectDebug`: ``BreakpointStore``, ``WatchList``,
  last configuration, panes the user closed): kept in the project session's ``misc``
  (``capture`` / ``restore_state``), swapped on project switch (``project_changed``). A
  session stays with the project it was started in (``_spd`` / ``_sroot``): switching the
  shown project while it runs changes neither its breakpoints nor its root; the manager
  follows the shown project once the session has ended.
* **Breakpoints in the gutter** (``ui/debug/gutter.py``): the breakpoint margin left of the
  line numbers; click toggles, right click offers conditional / logpoint / enable / remove.
  Breakpoints follow edits (``BreakpointStore.shift`` from Scintilla's modification events)
  and are re-sent to a running session (debounced).
* **The manager** is created on first use (never at startup), configured with the project
  root + interpreter before every start, shut down with the window. Events arrive on the
  loop thread and are posted to the GUI thread (``_on_event``).
* **Stops**: the top frame's file opens at the line (arrow + line background), the panes
  refresh (call stack, variables, watches); continue clears the marks; the end of a session
  prints the exit code and resets the breakpoints' verified state.
* **Hover** while stopped: ``evaluate(context="hover")`` of the name under the mouse in a
  call tip; with a language server the debugger value comes first, the server's text below.
* **Plugins** (API 1.3.0, ``ui/plugins/debug.py``): :meth:`DebugBridge.start_config` starts
  a plugin's configuration like a picked one (no picker, no input prompts); every manager
  event is handed to ``listeners`` after the bridge handled it (``None`` when the window
  closes), so plugins can follow any session.

Never blocks the GUI thread: every manager call is a future handled via ``dispatcher.post``.
"""

from __future__ import annotations

import concurrent.futures
import dataclasses
import functools
import logging
import os
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

import wx
import wx.aui as aui
import wx.stc as stc

from untitled3000.core.async_bridge import Cancellable, run_async
from untitled3000.core.document import live_view
from untitled3000.core.paths import openable_from_remote, path_key
from untitled3000.core.session import session_key
from untitled3000.ui.debug import dialogs, gutter
from untitled3000.ui.debug.model import (
    HOVER_MAX,
    PANES,
    ProjectDebug,
    exception_text,
    hover_expression,
    hoverable_selection,
    launch_error_text,
    order_configs,
    start_error_text,
    status_text,
)
from untitled3000.ui.deferred import post_alive
from untitled3000.ui.editor import tips
from untitled3000.ui.editor.styling import MARGIN_DEBUG

if TYPE_CHECKING:
    from untitled3000.core.breakpoints import BreakpointStore
    from untitled3000.core.launch import LaunchConfig, LaunchFile, LaunchVariables
    from untitled3000.core.watches import WatchList
    from untitled3000.services.dap import (
        DebugManager,
        EvaluateResult,
        ExceptionFilter,
        Scope,
        StackFrame,
        Thread,
        Variable,
    )
    from untitled3000.ui.debug.panes import DebugPanes
    from untitled3000.ui.editor.view import EditorView
    from untitled3000.ui.main_frame import MainFrame

log = logging.getLogger(__name__)

DEBUG_SYNTAXES = frozenset({"python", "cpp"})  # files that get the breakpoint margin without any
SEND_DELAY = 0.3  # s: breakpoints moved by typing are re-sent to the session after this
STALE_DELAY = 0.25  # s after "running" before the stack / variables are cleared (steps)
STACK_PAGE = 20
CLOSE_WAIT = 2.0  # s the closing window waits for the debuggee to stop (was 6)
STATUS_FIELD = "debug"  # the session field of the status bar (ui/extensions.py)
DOCKER_KEY = "docker"  # = core.docker_debug.DOCKER_KEY (not imported at startup)


@dataclasses.dataclass
class _ViewHook:
    """Debugger state of one editor view (``EditorView.debug_doc``)."""

    on_modified: Callable[[stc.StyledTextEvent], None]
    on_margin: Callable[[stc.StyledTextEvent], None]
    on_margin_menu: Callable[[stc.StyledTextEvent], None]
    on_zoom: Callable[[stc.StyledTextEvent], None]
    on_dwell_start: Callable[[stc.StyledTextEvent], None]
    on_dwell_end: Callable[[stc.StyledTextEvent], None]
    icon_size: int = 0  # size the markers were defined for (0: not yet)
    dwell_set: bool = False  # the view holds the "debug" mouse dwell (View.acquire_dwell)


type _Waiter = tuple[Callable[[int], None], Callable[[BaseException], None]]


class _Shown:
    """``_launch(root=…)`` default: the project the window shows."""


_SHOWN = _Shown()


def _when_done(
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


class DebugBridge:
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
        self._restarting = False  # debug.restart: the next session continues this one
        self._starting = False
        self._open = False  # a session was started and has not ended yet (UI side)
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
        self._start_waiter: _Waiter | None = None
        from untitled3000.ui.debug.panes import DebugPanes

        self.panes: DebugPanes = DebugPanes(frame, self)
        frame.Bind(aui.EVT_AUI_PANE_CLOSE, self._on_pane_close)
        from untitled3000.ui.extensions import StatusField

        # session state; takes no room without a session (click → Call Stack)
        frame.ext.add_status_field(
            StatusField(
                STATUS_FIELD,
                260,
                order=20,
                collapse_when_empty=True,
                on_click=lambda _pos: post_alive(
                    self.app.dispatcher, frame, self.panes.show, "debug_stack", True
                ),
            )
        )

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
    def alive(self) -> bool:
        return self.sstate in ("initializing", "running", "stopped", "exited") or self._starting

    @property
    def stopped(self) -> bool:
        return self.sstate == "stopped"

    @property
    def running(self) -> bool:
        return self.sstate == "running"

    def context_keys(self) -> dict[str, bool]:
        return {
            "debug_active": self.alive,
            "debug_stopped": self.stopped,
            "debug_running": self.running,
        }

    def setting(self, key: str, default: Any) -> Any:
        return self.app.settings.get(f"debug.{key}", default)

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

    # == views ===============================================================================
    def attach(self, view: EditorView) -> None:
        """Track ``view`` (after its text is loaded / restored): margin, markers, edits."""
        if view.debug_doc is not None:
            self.repaint(view)
            return

        def on_modified(evt: stc.StyledTextEvent, v: EditorView = view) -> None:
            evt.Skip()
            if evt.GetLinesAdded():
                self._on_lines_changed(v, evt)

        def on_margin(evt: stc.StyledTextEvent, v: EditorView = view) -> None:
            if evt.GetMargin() != MARGIN_DEBUG:
                evt.Skip()
                return
            self.toggle_breakpoint(v, v.LineFromPosition(evt.GetPosition()))

        def on_margin_menu(evt: stc.StyledTextEvent, v: EditorView = view) -> None:
            if evt.GetMargin() != MARGIN_DEBUG:
                evt.Skip()
                return
            line = v.LineFromPosition(evt.GetPosition())
            post_alive(self.app.dispatcher, v, self._margin_menu, v, line)

        def on_zoom(evt: stc.StyledTextEvent, v: EditorView = view) -> None:
            evt.Skip()
            post_alive(self.app.dispatcher, v, self.repaint, v)

        def on_dwell_start(evt: stc.StyledTextEvent, v: EditorView = view) -> None:
            evt.Skip()
            self._hover_start(v, evt.GetPosition())

        def on_dwell_end(evt: stc.StyledTextEvent, v: EditorView = view) -> None:
            evt.Skip()
            self._hover_end(v)

        hook = _ViewHook(
            on_modified, on_margin, on_margin_menu, on_zoom, on_dwell_start, on_dwell_end
        )
        view.debug_doc = hook
        view.Bind(stc.EVT_STC_MODIFIED, on_modified)
        view.Bind(stc.EVT_STC_MARGINCLICK, on_margin)
        view.Bind(stc.EVT_STC_MARGIN_RIGHT_CLICK, on_margin_menu)
        view.Bind(stc.EVT_STC_ZOOM, on_zoom)
        view.Bind(stc.EVT_STC_DWELLSTART, on_dwell_start)
        view.Bind(stc.EVT_STC_DWELLEND, on_dwell_end)
        self.repaint(view)
        if self.stopped:
            self._ensure_dwell(view)

    def view_moved(self, old: EditorView, new: EditorView) -> None:
        """``old``'s tab moved to another window as ``new``, a view of the same document
        (``ui/editor/move.py``). The debugger's state of a view is only its handlers, its
        mouse dwell and its marker icons (breakpoints live in the store, by path): the old
        view lets go of them, the new one gets its own and repaints the markers."""
        self.detach(old)  # handlers and dwell only: the markers are document data
        self.attach(new)

    def detach(self, view: EditorView) -> None:
        hook: _ViewHook | None = getattr(view, "debug_doc", None)
        if hook is None:
            return
        view.debug_doc = None
        if not view:
            return
        view.release_dwell("debug")
        view.Unbind(stc.EVT_STC_MODIFIED, handler=hook.on_modified)
        view.Unbind(stc.EVT_STC_MARGINCLICK, handler=hook.on_margin)
        view.Unbind(stc.EVT_STC_MARGIN_RIGHT_CLICK, handler=hook.on_margin_menu)
        view.Unbind(stc.EVT_STC_ZOOM, handler=hook.on_zoom)
        view.Unbind(stc.EVT_STC_DWELLSTART, handler=hook.on_dwell_start)
        view.Unbind(stc.EVT_STC_DWELLEND, handler=hook.on_dwell_end)
        if self._hover is not None and self._hover[0] is view:
            self._hover = None

    def reconfigured(self, view: EditorView) -> None:
        """Settings / theme / syntax re-applied: redefine the icons, show / hide the margin."""
        hook: _ViewHook | None = view.debug_doc
        if hook is not None:
            hook.icon_size = 0  # theme may have changed
            self.repaint(view)

    def saved(self, view: EditorView, old_path: Path | None) -> None:
        """Save As / first save: breakpoints move with the file."""
        new = view.buffer.path
        renamed = old_path is not None and new is not None and path_key(old_path) != path_key(new)
        if renamed and self.store.rename_path(str(old_path), str(new)):
            self._send(str(old_path), now=True)
            self._send(str(new), now=True)
            self.panes.breakpoints_changed()
        self.repaint(view)

    def files_renamed(self, old: Path, new: Path) -> None:
        """A file or folder was renamed in the file tree: breakpoints of every file below it
        move along — also files without an open tab and projects in the background."""
        for st in self._parsed_states():
            moved = st.store.rename_under(str(old), str(new))
            if moved and st is self.state:
                for a, b in moved:
                    self._send(a, now=True)
                    self._send(b, now=True)
                self.panes.breakpoints_changed()

    def files_deleted(self, path: Path) -> None:
        """A file or folder was deleted in the file tree: its breakpoints go too."""
        for st in self._parsed_states():
            gone = st.store.remove_under(str(path))
            if gone and st is self.state:
                for p in gone:
                    self._send(p, now=True)
                self.panes.breakpoints_changed()

    def _parsed_states(self) -> list[ProjectDebug]:
        """Every project's state, parsing the ones still raw (rename / delete must reach
        projects in the background too)."""
        for key in list(self._raw):
            raw = self._raw.pop(key)
            if key not in self._projects:
                self._projects[key] = ProjectDebug.from_json(raw)
        return list(self._projects.values())

    def _views_of(self, path: str) -> list[EditorView]:
        key = path_key(path)
        return [v for v in self.frame.views() if v.buffer.path and path_key(v.buffer.path) == key]

    def _mark_line(self, mark: tuple[str, int] | None, path: Path | None) -> int | None:
        if mark is None or path is None or path_key(mark[0]) != path_key(path):
            return None
        return mark[1]

    def margin_wanted(self, view: EditorView, has_marks: bool) -> bool:
        if not self.setting("breakpoint_margin", True) or view.buffer.path is None:
            return False
        if has_marks or view.buffer.syntax in DEBUG_SYNTAXES:
            return True
        from untitled3000.core.launch import pack_debuggers_for  # language packs (1.8.0)

        return bool(pack_debuggers_for(view.buffer.syntax))

    def repaint(self, view: EditorView) -> None:
        """Markers + margin of ``view`` from the store and the execution marks."""
        hook: _ViewHook | None = view.debug_doc
        if hook is None or not view:
            return
        path = view.buffer.path
        exec_line = self._mark_line(self.exec_mark, path)
        frame_line = self._mark_line(self.frame_mark, path)
        if (
            hook.icon_size == 0
            and exec_line is None
            and frame_line is None
            and not self.margin_wanted(view, False)
            and not self._may_have_breakpoints()
        ):
            return  # nothing to show, never defined: keep it free (e.g. a Markdown file)
        bps = self.store.for_path(str(path)) if path is not None else []
        marks = bool(bps) or exec_line is not None or frame_line is not None
        show = self.margin_wanted(view, marks)
        if not show and not marks and hook.icon_size == 0:
            return
        size = gutter.icon_size(view)
        if hook.icon_size != size:
            gutter.define(view, self.app.theme)
            hook.icon_size = size
        gutter.show_margin(view, show)
        gutter.paint(
            view,
            bps,
            session_alive=self.alive and self.sstate != "initializing",
            exec_line=exec_line,
            frame_line=frame_line,
        )

    def repaint_path(self, path: str) -> None:
        for v in self._views_of(path):
            self.repaint(v)

    def repaint_all(self) -> None:
        for v in self.frame.views():
            self.repaint(v)

    def _on_lines_changed(self, view: EditorView, evt: stc.StyledTextEvent) -> None:
        path = view.buffer.path
        if path is None:
            return
        mt = evt.GetModificationType()
        length = view.GetLength()
        if (mt & stc.STC_MOD_INSERTTEXT and evt.GetLength() == length) or (
            mt & stc.STC_MOD_DELETETEXT and length == 0
        ):
            return  # the whole text was replaced (load / reload / restore): keep the lines
        added = evt.GetLinesAdded()
        pos = evt.GetPosition()
        line = view.LineFromPosition(pos)
        col = pos - view.PositionFromLine(line)
        moved = self.store.shift(str(path), line, added, column=col)
        for attr in ("exec_mark", "frame_mark"):
            mark = getattr(self, attr)
            if mark is not None and path_key(mark[0]) == path_key(path):
                setattr(self, attr, (mark[0], _shift_line(mark[1], line, added, col)))
        if moved:
            self._send(str(path))
            self.panes.breakpoints_changed()
        if moved or self.exec_mark or self.frame_mark:
            key = ("debug-repaint", id(getattr(view, "owner", view)))
            # a tab moved meanwhile (ui/editor/move.py): its new view, never the retired one
            self.app.dispatcher.post_latest(key, lambda: self.repaint(live_view(view) or view))

    # == breakpoints =========================================================================
    def _send(self, path: str, *, now: bool = False) -> None:
        """Give the manager the breakpoints of ``path`` (debounced unless ``now``)."""
        if self._manager is None:
            return  # created later with set_all_breakpoints
        self._unsent[path] = self.store
        if now:
            self._flush_send()
        elif self._send_timer is None:
            self._send_timer = self.app.dispatcher.call_later(SEND_DELAY, self._flush_send)

    def _flush_send(self) -> None:
        if self._send_timer is not None:
            self._send_timer.cancel()
            self._send_timer = None
        m = self._manager
        if m is None or self.closed:
            return
        for path, store in sorted(self._unsent.items()):
            m.set_breakpoints(path, store.for_path(path))
        self._unsent.clear()

    def _bp_changed(self, path: str) -> None:
        self.repaint_path(path)
        self._send(path, now=True)
        self.panes.breakpoints_changed()

    def _view_line(self, view: EditorView, line: int | None) -> tuple[str, int] | None:
        path = view.buffer.path
        if path is None:
            self.frame.set_status_message("Save the file first: breakpoints belong to files")
            return None
        if line is None:
            line = view.LineFromPosition(view.GetCurrentPos())
        return str(path), line

    def toggle_breakpoint(self, view: EditorView, line: int | None = None) -> None:
        where = self._view_line(view, line)
        if where is None:
            return
        path, line = where
        self.store.toggle(path, line)
        self._bp_changed(path)

    def edit_breakpoint(
        self, view: EditorView, line: int | None = None, *, focus: dialogs.Field = "condition"
    ) -> None:
        """Condition / hit count / log message of the breakpoint at ``line`` (added if none)."""
        where = self._view_line(view, line)
        if where is None:
            return
        path, line = where
        bp = self.store.at(path, line)
        self.edit_breakpoint_by_id(bp.id if bp else None, path=path, line=line, focus=focus)

    def edit_breakpoint_by_id(
        self,
        bp_id: int | None,
        *,
        path: str | None = None,
        line: int | None = None,
        focus: dialogs.Field = "condition",
    ) -> None:
        bp = self.store.get(bp_id) if bp_id is not None else None
        if bp is not None:
            path, line = bp.path, bp.line
        if path is None or line is None:
            return
        current = dialogs.BreakpointEdit(
            bp.condition if bp else "", bp.hit_condition if bp else "", bp.log_message if bp else ""
        )
        answer = dialogs.edit_breakpoint(
            self.frame, f"{Path(path).name}:{line + 1}", current, focus=focus
        )
        if answer is None:
            return
        fields = dataclasses.asdict(answer)
        if bp is None:
            self.store.add(path, line, **fields)
        else:
            self.store.update(bp.id, **fields)
        self._bp_changed(path)

    def set_enabled(self, bp_id: int, enabled: bool) -> None:
        bp = self.store.get(bp_id)
        if bp is not None and bp.enabled != enabled:
            self.store.set_enabled(bp_id, enabled)
            self._bp_changed(bp.path)

    def toggle_enabled_at(self, view: EditorView) -> None:
        where = self._view_line(view, None)
        if where is None:
            return
        bp = self.store.at(*where)
        if bp is None:
            self.frame.set_status_message("No breakpoint on this line")
            return
        self.set_enabled(bp.id, not bp.enabled)

    def remove_breakpoint(self, bp_id: int) -> None:
        bp = self.store.remove(bp_id)
        if bp is not None:
            self._bp_changed(bp.path)

    def remove_all_breakpoints(self) -> None:
        paths = self.store.paths()
        if not paths:
            return
        self.store.clear()
        for p in paths:
            self._bp_changed(p)

    def set_all_enabled(self, enabled: bool) -> None:
        paths = self.store.paths()
        self.store.set_all_enabled(enabled)
        for p in paths:
            self._bp_changed(p)

    def set_exception_filter(self, filter_id: str, enabled: bool) -> None:
        self.store.exception_filters[filter_id] = enabled
        self.store.revision += 1
        if self._manager is not None:
            st = self.store
            self._manager.set_exception_filters(st.exception_filters, st.exception_conditions)

    def set_exception_condition(self, filter_id: str, condition: str) -> None:
        st = self.store
        if condition:
            st.exception_conditions[filter_id] = condition
        else:
            st.exception_conditions.pop(filter_id, None)
        st.revision += 1
        if self._manager is not None:
            self._manager.set_exception_filters(st.exception_filters, st.exception_conditions)

    def exception_filter_rows(self) -> list[tuple[str, str, bool, bool, str]]:
        """``(filter id, label, enabled, supports condition, condition)`` for the pane:
        the session's filters, else those seen last time."""
        st = self.store
        rows: list[tuple[str, str, bool, bool, str]] = []
        if self.exc_filters:
            for f in self.exc_filters:
                on = st.exception_filters.get(f.filter, f.default)
                cond = st.exception_conditions.get(f.filter, "")
                rows.append((f.filter, f.label, on, f.supports_condition, cond))
        else:
            for fid, label, default in self.state.filters:
                on = st.exception_filters.get(fid, default)
                rows.append((fid, label, on, False, st.exception_conditions.get(fid, "")))
        return rows

    def _margin_menu(self, view: EditorView, line: int) -> None:
        if not view or view.buffer.path is None:
            return
        path = str(view.buffer.path)
        bp = self.store.at(path, line)
        menu = wx.Menu()

        def add(label: str, fn: Callable[[], None]) -> None:
            item = menu.Append(wx.ID_ANY, label)
            menu.Bind(wx.EVT_MENU, lambda e: fn(), item)

        if bp is None:
            add("Add Breakpoint", lambda: self.toggle_breakpoint(view, line))
            add("Add Conditional Breakpoint…", lambda: self.edit_breakpoint(view, line))
            add("Add Logpoint…", lambda: self.edit_breakpoint(view, line, focus="log_message"))
        else:
            add("Edit Breakpoint…", lambda: self.edit_breakpoint_by_id(bp.id))
            add(
                "Disable Breakpoint" if bp.enabled else "Enable Breakpoint",
                lambda: self.set_enabled(bp.id, not bp.enabled),
            )
            add("Remove Breakpoint", lambda: self.remove_breakpoint(bp.id))
        if self.stopped:
            menu.AppendSeparator()
            add("Run to Line", lambda: self.run_to_line(view, line))
        view.PopupMenu(menu)
        menu.Destroy()

    # == launching ===========================================================================
    def start(self, *, name: str | None = None, pick: bool = False, no_debug: bool = False) -> None:
        """F5: continue when stopped; otherwise start the last used (or a picked)
        configuration of the project's launch.json (built-in defaults without one)."""
        if self.alive:
            if self.stopped and name is None and not pick and not no_debug:
                self.continue_()
                return
            if self._starting:
                return
            if self.sstate == "running" and name is None and not pick and not no_debug:
                self.frame.set_status_message("The program is running (F6 pauses it)")
                return
            if not dialogs.confirm(
                self.frame, f'"{self.sname}" is running. Stop it and start again?', action="Stop"
            ):
                return
            self._after_end = functools.partial(self.start, name=name, pick=pick, no_debug=no_debug)
            self.stop()
            return
        root = self.frame.project_root
        active = self.frame.active_view()
        language = active.buffer.syntax if active is not None else None  # packs' templates

        def load() -> tuple[LaunchFile, Any]:
            from untitled3000.core.launch import load_launch_file
            from untitled3000.core.project import Project
            from untitled3000.services.dap import DebugManager

            if root is None:
                from untitled3000.core.launch import LaunchFile, default_configs

                return LaunchFile(default_configs(None, language)), None
            project = Project.open(root)
            lf = load_launch_file(
                project.launch_path,
                root=root,
                known_types=DebugManager.known_types(),
                language=language,
            )
            return lf, project.config.python

        async def work() -> tuple[LaunchFile, Any]:
            import asyncio

            return await asyncio.get_running_loop().run_in_executor(None, load)

        def loaded(result: tuple[LaunchFile, Any]) -> None:
            if self.closed or not self.frame:
                return
            lf, python = result
            self._choose(lf, python, name=name, pick=pick, no_debug=no_debug)

        run_async(
            self.app.runtime,
            self.app.dispatcher,
            work(),
            on_done=loaded,
            on_error=lambda e: self.frame.show_error(f"Debug: cannot read launch.json: {e}"),
        )

    def _choose(
        self, lf: LaunchFile, python: Any, *, name: str | None, pick: bool, no_debug: bool
    ) -> None:
        configs = list(lf.configs)
        if lf.errors:
            n = len(lf.errors)
            self.frame.show_error(
                f"launch.json: {n} problem{'s' if n != 1 else ''} — "
                f"{launch_error_text(lf.errors[0])}"
            )
            if not configs:
                self.show_launch_errors(lf)
                return
        if name is not None:
            cfg = lf.get(name)
            if cfg is None:
                self.frame.show_error(f'Debug: no launch configuration named "{name}"')
                return
            self._launch(cfg, python, no_debug=no_debug)
            return
        last = self.state.last_config
        if not pick and last is not None and lf.get(last) is not None:
            self._launch(lf.get(last), python, no_debug=no_debug)  # type: ignore[arg-type]
            return
        if not pick and len(configs) == 1:
            self._launch(configs[0], python, no_debug=no_debug)
            return
        self._pick(lf, python, no_debug=no_debug)

    def _pick(self, lf: LaunchFile, python: Any, *, no_debug: bool) -> None:
        from untitled3000.ui.palette import QuickItem

        items = [
            QuickItem(c.name, c.summary(), ("config", c))
            for c in order_configs(lf.configs, self.state.last_config)
        ]
        if lf.errors:
            items.append(
                QuickItem(
                    f"⚠ Show the problems in launch.json ({len(lf.errors)})", "", ("errors", lf)
                )
            )
        items.append(
            QuickItem(
                "Open launch.json" if lf.exists else "Create launch.json…",
                ".untitled/launch.json",
                ("open", None),
            )
        )

        def chosen(it: QuickItem) -> None:
            kind, payload = it.payload
            if kind == "config":
                post_alive(
                    self.app.dispatcher,
                    self.frame,
                    self._launch,
                    payload,
                    python,
                    no_debug=no_debug,
                )
            elif kind == "errors":
                post_alive(self.app.dispatcher, self.frame, self.show_launch_errors, payload)
            else:
                post_alive(self.app.dispatcher, self.frame, self.open_launch_json)

        verb = "run" if no_debug else "debug"
        self.frame.quick_panel().show(
            items, chosen, placeholder=f"Select a launch configuration to {verb}…"
        )

    def show_launch_errors(self, lf: LaunchFile) -> None:
        if not lf.errors:
            return
        path = lf.path or ".untitled/launch.json"
        idx = dialogs.launch_errors(self.frame, path, [launch_error_text(e) for e in lf.errors])
        if idx is None:
            return
        err = lf.errors[idx]
        self.open_at_char(Path(path), (err.line or 1) - 1, (err.col or 1) - 1)

    def open_at_char(self, path: Path, line: int, col: int) -> None:
        """Open ``path`` with the caret at 0-based ``line`` / character column ``col``."""

        def arrived(view: EditorView) -> None:
            ln = max(0, min(line, view.GetLineCount() - 1))
            text = view.GetLine(ln)
            pos = view.PositionFromLine(ln) + len(text[: max(0, col)].encode("utf-8"))
            pos = min(pos, view.GetLineEndPosition(ln))
            view.EnsureVisibleEnforcePolicy(ln)
            view.set_selections([(pos, pos)])
            view.VerticalCentreCaret()

        self.frame.open_file(path, then=arrived)

    def open_launch_json(self) -> None:
        """Open ``.untitled/launch.json`` (created from the built-in configurations first)."""
        root = self.frame.project_root
        if root is None:
            self.frame.show_error("Open a folder first: launch configurations belong to a project")
            return
        from untitled3000.core.project import CONFIG_DIR, LAUNCH_FILE

        path = root / CONFIG_DIR / LAUNCH_FILE
        active = self.frame.active_view()
        language = active.buffer.syntax if active is not None else None  # packs' templates

        def create() -> bool:
            if path.exists():
                return False
            from untitled3000.core.launch import starter_text

            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(starter_text(root, language).encode("utf-8"))
            return True

        async def work() -> bool:
            import asyncio

            return await asyncio.get_running_loop().run_in_executor(None, create)

        def done(created: bool) -> None:
            if created:
                self.frame.set_status_message("Created .untitled/launch.json")
            self.frame.open_file(path)

        run_async(
            self.app.runtime,
            self.app.dispatcher,
            work(),
            on_done=done,
            on_error=lambda e: self.frame.show_error(f"Cannot create {path}: {e}"),
        )

    def _launch(
        self,
        config: LaunchConfig,
        python: Any,
        *,
        no_debug: bool = False,
        variables: LaunchVariables | None = None,
        root: Path | _Shown | None = _SHOWN,
    ) -> bool:
        """Start ``config``; ``variables`` given (a restart of a Docker session, a plugin's
        start): no input prompts, those values. ``root``: the project the session belongs
        to (default: the shown one; a Docker restart passes the one it started in). False
        when it gave up before starting (a session runs, the window closes, the user
        cancelled, saving failed)."""
        from untitled3000.core.launch import LaunchVariables

        if self.alive or self.closed:
            return False
        frame = self.frame
        if isinstance(root, _Shown):
            root = frame.project_root
        if root is not None and not self.app.trust.is_trusted(root):
            # a debug session runs what the folder chooses (launch.json, its build step,
            # the project's interpreter): only in a trusted folder (ui/trust.py)
            from untitled3000.core.trust import TrustNeeds

            if not self.app.trust.ask_for(frame, root, TrustNeeds(launch=True)):
                frame.show_error(
                    "Debug: this folder is not trusted — Project: Trust This Folder lets "
                    "it start programs"
                )
                return False
        if variables is None:
            view = frame.active_view()
            file = view.buffer.path if view is not None else None
            if config.needs_file and file is None:
                frame.show_error(
                    f'"{config.name}" debugs the active tab\'s file: open (and save) one'
                )
                return False
            inputs: dict[str, str] = {}
            for inp in config.inputs:
                value = dialogs.ask_text(
                    frame, inp.description or inp.id, inp.default, title=config.name
                )
                if value is None:
                    return False
                inputs[inp.id] = value
            variables = LaunchVariables(
                workspace_folder=str(root) if root is not None else None,
                file=str(file) if file is not None else None,
                inputs=inputs,
            )
        if self.setting("save_before_start", True):
            for v in frame.views():
                if (
                    v.dirty
                    and v.buffer.path is not None
                    and not frame.save_view(v, sync=True, reason="auto")
                ):
                    return False
        if no_debug:
            config = dataclasses.replace(config, extra={**config.extra, "noDebug": True})
        self.sconfig = config
        self._restarting = False  # (a Docker restart starts its session here)
        self._spd, self._sroot = self._state_for(root), root
        if self._start_waiter is None:  # a plugin's configuration is not "the last used"
            self._spd.last_config = config.name
        from untitled3000.services.dap import settings_from

        m = self.manager
        m.configure(settings=settings_from(self.app.settings.get), root=root, project_python=python)
        self._flush_send()
        if self._spd is not self.state:  # a Docker restart of a project not shown
            self._sync_store(m, self._spd.store)
            self._resync = True  # back to the shown project's breakpoints at the end
        self._reset_session(config.name)
        self._starting = True
        self.panes.console.begin(f"{config.name}" + (" (without debugging)" if no_debug else ""))
        self._open_panes()
        self._update_status()
        docker = self.docker_debug if DOCKER_KEY in config.extra else None
        if DOCKER_KEY in config.extra and docker is None:
            from untitled3000.core.launch import LaunchError

            self._start_failed(LaunchError("Docker debugging is not available in this window"))
            return True
        if docker is not None:  # start the container under debugpy first, then attach
            launch_vars = variables
            docker.prepare(
                config,
                variables,
                ready=lambda cfg: self._start_session(cfg, launch_vars),
                failed=self._start_failed,
                root=root,
            )
            return True
        self._start_session(config, variables)
        return True

    def start_config(
        self,
        config: LaunchConfig,
        *,
        ready: Callable[[int], None],
        failed: Callable[[BaseException], None],
    ) -> None:
        """Start a plugin's ``config`` (Plugin API 1.3.0) like a configuration the user
        picked — the Debug UI, ``debug.save_before_start``, a ``"docker"`` block — but
        without the picker or input prompts (``${file…}`` = the active tab's file).
        ``ready(session id)`` once the session runs (or stopped on entry), else
        ``failed(exception)``: a session already runs in this window, the start failed."""
        from untitled3000.core.launch import LaunchError, LaunchVariables

        busy = "is running in this window: stop it first"
        if self.closed or not self.frame:
            failed(LaunchError("the window is closing"))
            return
        if self.alive or self._start_waiter is not None:
            failed(LaunchError(f'"{self.sname}" {busy}'))
            return
        root = self.frame.project_root

        def load() -> Any:
            if root is None:
                return None
            from untitled3000.core.project import Project

            return Project.open(root).config.python

        async def work() -> Any:
            import asyncio

            return await asyncio.get_running_loop().run_in_executor(None, load)

        def loaded(python: Any) -> None:
            if self.closed or not self.frame:
                failed(LaunchError("the window is closing"))
                return
            if self.alive or self._start_waiter is not None:
                failed(LaunchError(f'"{self.sname}" {busy}'))
                return
            view = self.frame.active_view()
            file = view.buffer.path if view is not None else None
            if config.needs_file and file is None:
                failed(LaunchError("${file} needs an active tab with a file", config=config.name))
                return
            variables = LaunchVariables(
                workspace_folder=str(root) if root is not None else None,
                file=str(file) if file is not None else None,
            )
            self._start_waiter = (ready, failed)
            if not self._launch(config, python, variables=variables):
                self._start_waiter = None
                failed(LaunchError("the session did not start (saving a file failed?)"))

        run_async(self.app.runtime, self.app.dispatcher, work(), on_done=loaded, on_error=failed)

    def _waiter(self) -> _Waiter | None:
        waiter, self._start_waiter = self._start_waiter, None
        return waiter

    @property
    def docker_debug(self) -> Any:
        """The window's Docker debug controller (``ui/docker_debug``), if installed."""
        ext = self.frame.ext
        return ext.get("docker_debug") if ext.has("docker_debug") else None

    def _start_session(self, config: LaunchConfig, variables: LaunchVariables) -> None:
        if not self._open or self.closed:
            return  # stopped while the container was starting
        self._check_mappings(config, variables)
        fut = self.manager.start(config, variables)

        def started(sid: int) -> None:
            self._starting = False
            if self.sid is None:
                self.sid = sid
            self._update_status()
            waiter = self._waiter()
            if waiter is not None:
                waiter[0](sid)

        _when_done(self.app.dispatcher, fut, started, self._start_failed)

    def _start_failed(self, exc: BaseException) -> None:
        self._starting = False
        waiter = self._waiter()
        if waiter is not None:
            waiter[1](exc)
        if not self._open:
            return  # the "terminated" event told it already
        msg = start_error_text(exc)
        self.panes.console.error(f"Could not start: {msg}\n")
        self.frame.show_error(f"Debug: {msg}")
        self.sstate = "terminated"
        self._ended()

    def _check_mappings(self, config: LaunchConfig, variables: LaunchVariables) -> None:
        """Attach with ``pathMappings`` (a container, another machine): warn about
        breakpoints in files no ``localRoot`` covers — they can never bind there."""
        if config.request != "attach" or not isinstance(config.extra.get("pathMappings"), list):
            return
        from untitled3000.core.docker_debug import NOT_MOUNTED, unmapped_files
        from untitled3000.core.launch import LaunchError, resolve

        try:
            mappings = resolve(config, variables).extra.get("pathMappings")
        except LaunchError:
            return  # the manager reports the configuration's problem
        if not isinstance(mappings, list):
            return
        snapshot = self.session_store.snapshot()
        files = [p for p, bps in snapshot.items() if any(b.enabled for b in bps)]
        bad = unmapped_files(files, mappings)
        if not bad:
            return
        root = self._sroot
        for path in bad:
            self.panes.console.error(f"{_shown_path(path, root)}: {NOT_MOUNTED}\n")
        n = len(bad)
        self.frame.set_status_message(
            f"{n} file{'s' if n != 1 else ''} with breakpoints {'are' if n != 1 else 'is'} "
            "not mounted into the container: those breakpoints can't bind",
            timeout=10,
        )

    def _reset_session(self, name: str) -> None:
        self.sid = None
        self.sname = name
        self.sstate = "initializing"
        self.stop_reason = ""
        self.exit_code = None
        self.threads = []
        self.frames = {}
        self.frames_total = {}
        self.current_frame = None
        self.current_thread = None
        self.stopped_thread = None
        self.exec_mark = self.frame_mark = None
        self._gen += 1
        self._open = True
        # container sources of an earlier session may be stale (other image, other code)
        self._ref_views.clear()
        self._library_notes.clear()

    def _open_panes(self) -> None:
        if not self.setting("open_panes_on_start", True):
            return
        hidden = self.state.hidden_panes
        wanted = [n for n in PANES if n not in hidden]
        if not wanted:
            return
        pm = self.frame.panes
        changed = False
        for n in wanted:
            p = pm.pane(n)
            if p.IsOk() and not p.IsShown():
                p.Show(True)
                changed = True
        if changed:
            pm.update()
            self.frame.after_layout_change()

    def _on_pane_close(self, evt: Any) -> None:
        evt.Skip()
        pane = evt.GetPane()
        name = pane.name if pane is not None else ""
        if name in PANES and self.alive:
            self.state.hidden_panes.add(name)

    def pane_toggled(self, name: str, shown: bool) -> None:
        """A debug pane was shown / hidden with a command (remembered for the next start)."""
        if shown:
            self.state.hidden_panes.discard(name)
        elif self.alive:
            self.state.hidden_panes.add(name)

    # == execution control ===================================================================
    def _control(self, what: str, fut_fn: Callable[[DebugManager], Any]) -> None:
        m = self._manager
        if m is None or not self.alive:
            self.frame.set_status_message("No debug session")
            return
        fut = fut_fn(m)
        _when_done(
            self.app.dispatcher,
            fut,
            lambda _r: None,
            lambda e: self.frame.show_error(f"Debug {what}: {start_error_text(e)}"),
        )

    def _thread(self) -> int | None:
        return self.current_thread if self.current_thread is not None else self.stopped_thread

    def continue_(self) -> None:
        if not self.stopped:
            self.frame.set_status_message("The program is not paused")
            return
        self._control("continue", lambda m: m.continue_(self._thread()))

    def step(self, kind: str) -> None:
        """``over`` / ``into`` / ``out``."""
        if not self.stopped:
            self.frame.set_status_message("Step: the program is not paused")
            return
        tid = self._thread()
        fns = {
            "over": lambda m: m.next(tid),
            "into": lambda m: m.step_in(tid),
            "out": lambda m: m.step_out(tid),
        }
        self._control(f"step {kind}", fns[kind])

    def pause(self) -> None:
        if not self.running:
            self.frame.set_status_message("The program is not running")
            return
        self._control("pause", lambda m: m.pause(None))

    def stop(self) -> None:
        if not self.alive:
            self.frame.set_status_message("No debug session")
            return
        docker = self.docker_debug
        if docker is not None and docker.preparing:
            docker.cancel()  # the container is still starting: stop that
            return
        self._control("stop", lambda m: m.terminate())

    def restart(self) -> None:
        if not self.alive or self._manager is None:
            self.start()
            return
        docker = self.docker_debug
        if docker is not None and docker.owns(self.sname):
            docker.restart()  # restart the container (new code), then attach again
            return
        name = self.sname
        self.panes.console.info(f"Restarting {name}…\n")
        self._flush_send()
        self._restarting = True  # the old session's end keeps the project binding

        def failed(exc: BaseException) -> None:
            if self._restarting:
                self._restarting = False
                if not self._open:  # the old session ended, no new one: let go now
                    self._unbind_session()
            self.frame.show_error(f"Debug restart: {start_error_text(exc)}")

        _when_done(self.app.dispatcher, self.manager.restart(), lambda _sid: None, failed)

    def run_to_line(self, view: EditorView, line: int | None = None) -> None:
        """Continue until ``line`` (a temporary breakpoint, removed at the next stop)."""
        if not self.stopped:
            self.frame.set_status_message("Run to cursor: the program is not paused")
            return
        where = self._view_line(view, line)
        if where is None:
            return
        path, line = where
        store = self.store
        if store.at(path, line) is None:
            bp = store.add(path, line)
            self._temp_bp = (store, bp.id)
            self._bp_changed(path)
        self.continue_()

    def _drop_temp_breakpoint(self) -> None:
        """Remove the run-to-cursor breakpoint from the store it was added to (ids start at
        1 in every project: the shown project may have another breakpoint with that id)."""
        temp, self._temp_bp = self._temp_bp, None
        if temp is None:
            return
        store, bp_id = temp
        bp = store.remove(bp_id)
        if bp is None:
            return
        if store is self.store:
            self._bp_changed(bp.path)
        elif self._manager is not None:
            self._manager.set_breakpoints(bp.path, store.for_path(bp.path))

    # == events ==============================================================================
    def _on_event(self, ev: Any) -> None:
        if self.closed or not self.frame:
            return
        self._handle_event(ev)
        self._tell_listeners(ev)

    def _tell_listeners(self, ev: Any) -> None:
        for fn in list(self.listeners):
            try:
                fn(self, ev)
            except Exception:
                log.exception("debug listener failed for %r", ev)

    def _handle_event(self, ev: Any) -> None:
        from untitled3000.services.dap import events as E

        if self.sid is not None and ev.session_id < self.sid:
            return  # an earlier session (restart)
        try:
            match ev:
                case E.SessionStateEvent():
                    self._on_state(ev)
                case E.CapabilitiesEvent():
                    self._on_capabilities(ev)
                case E.BreakpointStatusEvent():
                    store = self.session_store
                    changed = store.apply_status(ev.statuses)
                    if store is self.store:
                        for p in {b.path for b in changed}:
                            self.repaint_path(p)
                        if changed:
                            self.panes.breakpoints_changed()
                case E.StoppedEvent():
                    self._on_stopped(ev)
                case E.ContinuedEvent():
                    if self.sstate == "stopped":
                        self._on_running()
                case E.OutputEvent():
                    self.panes.console.output(ev.category, ev.output)
                case E.ExitedEvent():
                    self.exit_code = ev.exit_code
                case E.ThreadEvent():
                    if self.stopped:
                        self._load_threads(self._gen)
                case E.InvalidatedEvent():
                    if self.stopped:
                        self.refresh_inspection()
                case _:
                    pass
        except Exception:
            log.exception("debug event %r failed", ev)

    def _on_state(self, ev: Any) -> None:
        if ev.state == "initializing":
            if not self._open:  # a session the UI did not start itself (restart)
                self._restarting = False
                self._reset_session(ev.name or self.sname)
                self.panes.console.begin(self.sname)
            self.sid = ev.session_id
            if ev.name:
                self.sname = ev.name
            self.sstate = "initializing"
        elif ev.state == "running":
            self._starting = False
            if self.sstate != "running":
                self._on_running()
        elif ev.state == "stopped":
            self.sstate = "stopped"  # StoppedEvent does the work
        elif ev.state == "exited":
            self.sstate = "exited"
            if ev.exit_code is not None:
                self.exit_code = ev.exit_code
        elif ev.state == "terminated":
            if ev.exit_code is not None:
                self.exit_code = ev.exit_code
            if ev.error and ev.message:
                self.panes.console.error(ev.message.rstrip("\n") + "\n")
                self.frame.show_error(f"Debug: {ev.message.splitlines()[0]}")
            self.sstate = "terminated"
            self._starting = False
            self._ended()
            return
        self._update_status()

    def _ended(self) -> None:
        waiter = self._waiter()
        if waiter is not None:  # ended before the start's answer (e.g. the debuggee exited)
            from untitled3000.core.launch import LaunchError

            waiter[1](LaunchError("the session ended while it started"))
        if not self._open:
            return
        self._open = False
        code = self.exit_code
        self.panes.console.info(
            f"{self.sname}: ended" + (f" with exit code {code}" if code is not None else "") + "\n"
        )
        self._gen += 1
        self._drop_temp_breakpoint()
        self.exec_mark = self.frame_mark = None
        self.current_frame = None
        self.threads = []
        self.frames = {}
        self.session_store.clear_status()
        if not self._restarting:  # a restart's new session belongs to the same project
            self._unbind_session()
        self._release_dwell()
        self._hide_hover()
        self.repaint_all()
        self.panes.refresh_all()
        self._update_status()
        # a run that failed keeps the console up to show why; a restart keeps them all
        if not self._restarting:
            self._hide_panes(keep_console=self.exit_code not in (None, 0))
        docker = self.docker_debug
        if docker is not None:
            docker.session_ended(self.sname)
        after, self._after_end = self._after_end, None
        if after is not None:
            self.app.dispatcher.post(after)

    def _unbind_session(self) -> None:
        """The session ended: the manager follows the shown project again."""
        self._spd = None
        self._sroot = None
        if self._resync:
            self._resync = False
            m = self._manager
            if m is not None:
                m.configure(root=self.frame.project_root)
                self._sync_all()

    def _on_capabilities(self, ev: Any) -> None:
        self.capabilities = dict(ev.capabilities)
        self.exc_filters = tuple(ev.exception_filters)
        (self._spd or self.state).filters = [
            (f.filter, f.label, f.default) for f in self.exc_filters
        ]
        self.panes.breakpoints_changed()

    def _on_running(self) -> None:
        self.sstate = "running"
        self._gen += 1
        self._pending_evals.clear()
        self.exec_mark = self.frame_mark = None
        self._release_dwell()
        self._hide_hover()
        self.repaint_all()
        self._update_status()
        gen = self._gen
        if self._stale_timer is not None:
            self._stale_timer.cancel()

        def stale() -> None:
            self._stale_timer = None
            if gen == self._gen and self.running:
                self.current_frame = None
                self.threads = []
                self.frames = {}
                self.panes.refresh_inspection()

        self._stale_timer = self.app.dispatcher.call_later(STALE_DELAY, stale)

    def _on_stopped(self, ev: Any) -> None:
        self._starting = False
        self.sstate = "stopped"
        self.stop_reason = ev.reason or ""
        self.stopped_thread = ev.thread_id
        self.current_thread = ev.thread_id
        self._gen += 1
        gen = self._gen
        self._update_status()
        self._drop_temp_breakpoint()
        m = self.manager
        reveal = not ev.preserve_focus

        def got_stack(page: Any) -> None:
            if gen != self._gen:
                return
            tid = ev.thread_id
            frames = list(page.frames)
            if tid is None:
                tid = self.stopped_thread
            key = tid if tid is not None else 0
            self.frames = {key: frames}
            self.frames_total = {key: page.total}
            top = next((f for f in frames if f.path is not None and f.line >= 0), None)
            self.exec_mark = (top.path, top.line) if top is not None and top.path else None
            self.select_frame(top, reveal=reveal, thread_id=tid)
            self._load_threads(gen)

        _when_done(
            self.app.dispatcher,
            m.stack_trace(ev.thread_id, 0, STACK_PAGE),
            got_stack,
            lambda e: self._stack_failed(gen, e),
        )
        if ev.reason == "exception":

            def got_exc(info: Any) -> None:
                if gen != self._gen:
                    return
                text = exception_text(
                    info.type_name or info.exception_id, info.message, info.description
                )
                self.panes.console.error(f"Exception: {text}\n")
                self.frame.set_status_message(f"Stopped on exception: {text}", timeout=10)

            _when_done(self.app.dispatcher, m.exception_info(ev.thread_id), got_exc)
        elif ev.text or ev.description:
            self.frame.set_status_message(f"Paused: {ev.text or ev.description}")
        if self.setting("focus_on_stop", True) and reveal:
            top_window = self.frame
            if top_window.IsIconized():
                top_window.Iconize(False)
            top_window.Raise()

    def _stack_failed(self, gen: int, exc: BaseException) -> None:
        if gen != self._gen:
            return
        self.panes.console.error(f"Call stack: {start_error_text(exc)}\n")
        self.select_frame(None, reveal=False)

    def _load_threads(self, gen: int) -> None:
        m = self._manager
        if m is None:
            return

        def got(threads: list[Thread]) -> None:
            if gen != self._gen:
                return
            self.threads = list(threads)
            self.panes.stack_changed()

        _when_done(self.app.dispatcher, m.threads(), got)

    def load_frames(self, thread_id: int, *, more: bool = False) -> None:
        """Frames of another thread (expanding it in the Call Stack), or the next page."""
        m = self._manager
        if m is None or not self.stopped:
            return
        have = self.frames.get(thread_id, [])
        start = len(have) if more else 0
        gen = self._gen

        def got(page: Any) -> None:
            if gen != self._gen:
                return
            frames = (have if more else []) + list(page.frames)
            self.frames[thread_id] = frames
            self.frames_total[thread_id] = page.total
            self.panes.stack_changed()

        _when_done(self.app.dispatcher, m.stack_trace(thread_id, start, STACK_PAGE), got)

    def select_frame(
        self, frame: StackFrame | None, *, reveal: bool = True, thread_id: int | None = None
    ) -> None:
        """Make ``frame`` the context of variables, watches, console and hover."""
        self.current_frame = frame
        if thread_id is not None:
            self.current_thread = thread_id
        top_path = self.exec_mark
        if frame is not None and frame.path is not None and frame.line >= 0:
            mark = (frame.path, frame.line)
            self.frame_mark = None if mark == top_path else mark
            if reveal:
                self._reveal_frame(frame)
        else:
            self.frame_mark = None
        self.repaint_all()
        self.panes.stack_changed()
        self.refresh_inspection()
        if self.stopped:
            for v in self.frame.views():
                self._ensure_dwell(v)
        pending, self._pending_evals = self._pending_evals, []
        for expression in pending:  # typed while the stack was still loading
            self._evaluate(expression)

    def _reveal(self, path: str, line: int) -> None:
        from untitled3000.core.textpos import Pos

        if not openable_from_remote(path, self._local_roots()):
            # the adapter (maybe in a container the user does not control) named a file on
            # another computer: opening it would connect there with the user's credentials
            self.panes.console.error(f"{path}: not opened (a network path from the debugger)\n")
            return
        self.frame.open_at(path, Pos(line, 0), focus=True)

    def _local_roots(self) -> list[str]:
        """Folders the session's files may come from: the project and the configuration's
        ``cwd`` and ``pathMappings`` local roots (a project on a network share)."""
        roots = [str(r) for r in (self._sroot, self.frame.project_root) if r is not None]
        cfg = self.sconfig
        if cfg is not None:
            if cfg.cwd:
                roots.append(cfg.cwd)
            maps = cfg.extra.get("pathMappings")
            for mp in maps if isinstance(maps, list) else ():
                local = mp.get("localRoot") if isinstance(mp, dict) else None
                if isinstance(local, str) and local and "${" not in local:
                    roots.append(local)
        return roots

    def _reveal_frame(self, frame: StackFrame) -> None:
        """Show a frame's line: its file; for a source the adapter holds (``sourceReference``
        — e.g. a library inside a container) a local copy when one is known
        (``frame.ext.get("docker_sitepackages")``), else the content from the adapter in a
        read-only tab."""
        src = frame.source
        if src is None or src.source_reference <= 0:
            if frame.path is not None:
                self._reveal(frame.path, frame.line)
            return
        from untitled3000.core.docker_debug import container_path

        where = container_path(src.path) if src.path else ""
        ext = self.frame.ext
        if where and ext.has("docker_sitepackages"):
            packages = ext.get("docker_sitepackages")
            root = self.frame.project_root
            try:
                local = packages.local_source(root, where)
                note = "" if local is not None else packages.library_note(root, where)
            except Exception:
                log.debug("docker_sitepackages lookup failed for %s", where, exc_info=True)
                local, note = None, ""
            if local is not None:
                self._reveal(str(local), frame.line)
                return
            if note and note not in self._library_notes:
                self._library_notes.add(note)  # once per session
                self.panes.console.info(
                    f"{src.name or where}: read-only from the container: {note}\n"
                )
        key = where or f"<source {src.source_reference}>"
        view = self._ref_views.get(key)
        if view is not None and view and view in self.frame.views():
            self._show_ref_line(view, frame.line)
            return
        m = self._manager
        if m is None:
            return
        gen = self._gen
        name = src.name or (where.rsplit("/", 1)[-1] if where else "source")

        def got(text: str) -> None:
            if self.closed or not self.frame:
                return
            view = self._open_ref_tab(f"{name} (container, read-only)", text, where or name)
            self._ref_views[key] = view
            if gen == self._gen:
                self._show_ref_line(view, frame.line)

        def failed(exc: BaseException) -> None:
            self.panes.console.error(f"{where or name}: source not available ({exc})\n")

        _when_done(self.app.dispatcher, m.source(src.source_reference, src.path), got, failed)

    def _open_ref_tab(self, title: str, text: str, name: str) -> EditorView:
        view = self.frame.new_file()
        view.buffer.title = title
        view.SetText(text)
        if name.endswith(".py") and view.buffer.syntax != "python":
            view.set_syntax("python")
        view.EmptyUndoBuffer()
        view.SetSavePoint()
        view.SetReadOnly(True)
        self.frame._update_tab(view)  # pyright: ignore[reportPrivateUsage]
        return view

    def _show_ref_line(self, view: EditorView, line: int) -> None:
        ln = max(0, min(line, view.GetLineCount() - 1))
        start, end = view.PositionFromLine(ln), view.GetLineEndPosition(ln)
        self.frame.focus_view(view)
        view.EnsureVisibleEnforcePolicy(ln)
        view.set_selections([(end, start)])
        view.VerticalCentreCaret()

    def refresh_inspection(self) -> None:
        """Variables + watches of the selected frame (after a stop, frame change, evaluate)."""
        self.panes.refresh_inspection()
        self.evaluate_watches()

    # == inspection ==========================================================================
    @property
    def frame_id(self) -> int | None:
        return self.current_frame.id if self.current_frame is not None else None

    def scopes(self, ok: Callable[[list[Scope]], None]) -> None:
        m = self._manager
        fid = self.frame_id
        if m is None or fid is None or not self.stopped:
            ok([])
            return
        gen = self._gen
        _when_done(
            self.app.dispatcher,
            m.scopes(fid),
            lambda scopes: ok(scopes) if gen == self._gen else None,
            lambda e: ok([]),
        )

    def variables(
        self,
        ref: int,
        ok: Callable[[list[Variable]], None],
        failed: Callable[[str], None],
        *,
        start: int | None = None,
        count: int | None = None,
        indexed: bool = False,
    ) -> None:
        m = self._manager
        if m is None or not self.stopped:
            failed("not paused")
            return
        gen = self._gen
        fut = m.variables(ref, start=start, count=count, filter="indexed" if indexed else None)
        _when_done(
            self.app.dispatcher,
            fut,
            lambda vs: ok(vs) if gen == self._gen else None,
            lambda e: failed(start_error_text(e)) if gen == self._gen else None,
        )

    @property
    def can_set_variable(self) -> bool:
        return bool(self.capabilities.get("supportsSetVariable"))

    def set_variable(self, ref: int, name: str, value: str) -> None:
        m = self._manager
        if m is None or not self.stopped:
            return
        _when_done(
            self.app.dispatcher,
            m.set_variable(ref, name, value),
            lambda _v: self.refresh_inspection(),
            lambda e: self.frame.show_error(f"Set value of {name}: {start_error_text(e)}"),
        )

    def evaluate_watches(self) -> None:
        m = self._manager
        items = self.watches.items()
        if m is None or not self.stopped or self.frame_id is None:
            self.panes.watches_changed()
            return
        gen = self._gen
        fid = self.frame_id
        pending = {w.id for w in items}

        def finish(wid: int, value: EvaluateResult | str) -> None:
            if gen != self._gen:
                return
            self.watch_results[wid] = value
            pending.discard(wid)
            if not pending:
                self.panes.watches_changed()

        if not items:
            self.panes.watches_changed()
        for w in items:
            _when_done(
                self.app.dispatcher,
                m.evaluate(w.expression, fid, "watch"),
                functools.partial(finish, w.id),
                lambda e, wid=w.id: finish(wid, start_error_text(e)),
            )

    def add_watch(self, expression: str) -> None:
        w = self.watches.add(expression)
        if w is None:
            return
        self.panes.show("debug_watch")
        self.evaluate_watches()

    def edit_watch(self, watch_id: int, expression: str) -> None:
        self.watches.edit(watch_id, expression)
        self.watch_results.pop(watch_id, None)
        self.evaluate_watches()

    def remove_watch(self, watch_id: int) -> None:
        self.watches.remove(watch_id)
        self.watch_results.pop(watch_id, None)
        self.panes.watches_changed()

    def clear_watches(self) -> None:
        self.watches.clear()
        self.watch_results.clear()
        self.panes.watches_changed()

    def evaluate_console(self, expression: str) -> None:
        """Debug console input: evaluate in the selected frame (statements allowed)."""
        console = self.panes.console
        console.echo(expression)
        if self._manager is None or not self.alive or self.sstate == "initializing":
            console.error("No debug session (F5 starts one)\n")
            return
        if self.stopped and self.current_frame is None:
            self._pending_evals.append(expression)  # the stack is still loading
            return
        self._evaluate(expression)

    def _evaluate(self, expression: str) -> None:
        console = self.panes.console
        m = self._manager
        if m is None or not self.alive:
            return
        gen = self._gen

        def ok(r: EvaluateResult) -> None:
            if r.result != "" or r.type:
                console.result(r.result + "\n")
            if gen == self._gen and self.stopped:
                self.refresh_inspection()  # the expression may have changed the program state

        _when_done(
            self.app.dispatcher,
            m.evaluate(expression, self.frame_id, "repl"),
            ok,
            lambda e: console.error(start_error_text(e) + "\n"),
        )

    def completions(self, text: str, column: int, ok: Callable[[list[Any]], None]) -> None:
        m = self._manager
        if m is None or not self.stopped or not self.capabilities.get("supportsCompletionsRequest"):
            ok([])
            return
        _when_done(
            self.app.dispatcher, m.completions(text, column, self.frame_id), ok, lambda e: ok([])
        )

    # == hover ===============================================================================
    def _ensure_dwell(self, view: EditorView) -> None:
        hook: _ViewHook | None = view.debug_doc
        if hook is None or not view or not self.setting("hover", True):
            return
        delay = int(self.app.settings.get("lsp.hover_delay_ms", 500) or 500)
        view.acquire_dwell("debug", delay)
        hook.dwell_set = True

    def _release_dwell(self) -> None:
        for v in self.frame.all_views():
            hook: _ViewHook | None = v.debug_doc
            if hook is not None and hook.dwell_set:
                hook.dwell_set = False
                if v:
                    v.release_dwell("debug")

    def _hover_start(self, view: EditorView, pos: int) -> None:
        self._hover_gen += 1
        if not self.stopped or pos < 0 or not self.setting("hover", True):
            log.debug(
                "debug hover skipped: stopped=%s pos=%s setting=%s",
                self.stopped,
                pos,
                self.setting("hover", True),
            )
            return
        if self._manager is None or self.frame_id is None:
            log.debug("debug hover skipped: no session / frame (frame_id=%s)", self.frame_id)
            return
        expr = self.expression_at(view, pos)
        if expr is None:
            log.debug("debug hover skipped: no expression at %s", pos)
            return
        text, start = expr
        gen = self._hover_gen
        asked = time.monotonic()
        log.debug("debug hover: evaluate %r in frame %s", text, self.frame_id)

        def ok(r: EvaluateResult) -> None:
            ms = (time.monotonic() - asked) * 1000
            if gen != self._hover_gen or not view or not view.IsShownOnScreen():
                log.debug(
                    "debug hover of %r dropped after %.0f ms: mouse moved on / view hidden",
                    text,
                    ms,
                )
                return
            value = r.result if len(r.result) <= HOVER_MAX else r.result[:HOVER_MAX] + "…"
            tip = f"{text} = {value}"
            lsp_text = self._lsp_hover_text(view)
            self._hover = (view, tip)
            tips.define(view, self.app.theme)
            tips.show(view, start, f"{tip}\n\n{lsp_text}" if lsp_text else tip)
            log.debug(
                "debug hover of %r shown after %.0f ms (LSP text: %s, tip active: %s)",
                text,
                ms,
                bool(lsp_text),
                view.CallTipActive(),
            )

        _when_done(
            self.app.dispatcher,
            self._manager.evaluate(text, self.frame_id, "hover"),
            ok,
            lambda e: log.debug("debug hover of %r failed: %s", text, e),
        )

    def expression_at(self, view: EditorView, pos: int) -> tuple[str, int] | None:
        """The selection under ``pos``, else the dotted name there → (text, byte offset).
        A selection counts only when it is a name with attributes / simple indexes
        (:func:`~.model.hoverable_selection`): a hover never evaluates a call."""
        for a, c in view.selections():
            lo, hi = min(a, c), max(a, c)
            if lo <= pos < hi and view.LineFromPosition(lo) == view.LineFromPosition(hi):
                text = view.GetTextRange(lo, hi).strip()
                return (text, lo) if hoverable_selection(text) else None
        line = view.LineFromPosition(pos)
        start = view.PositionFromLine(line)
        text = view.GetLine(line).rstrip("\r\n")
        col = len(view.GetTextRange(start, pos))
        found = hover_expression(text, col)
        if found is None:
            return None
        expr, c0, _c1 = found
        return expr, start + len(text[:c0].encode("utf-8"))

    def _lsp_hover_text(self, view: EditorView) -> str:
        features = getattr(self.frame.lsp, "_features", None)
        if features is None:
            return ""
        getter = getattr(features, "hover_text_for", None)
        return (getter(view) or "") if getter is not None else ""

    def hover_prefix(self, view: EditorView) -> str:
        """Hook for the LSP hover: the debugger value shown for ``view`` (or "")."""
        if self._hover is not None and self._hover[0] is view and self.stopped:
            return self._hover[1]
        return ""

    def _hover_end(self, view: EditorView) -> None:
        self._hover_gen += 1
        if self._hover is not None and self._hover[0] is view:
            self._hover = None
            if view:
                tips.hide(view)

    def _hide_hover(self) -> None:
        self._hover_gen += 1
        hv, self._hover = self._hover, None
        if hv is not None and hv[0]:
            tips.hide(hv[0])

    def hide_popups(self) -> None:
        """Project switch / window deactivated: the hover tip is a separate window."""
        self._hide_hover()

    # == status / lifetime ===================================================================
    def _update_status(self) -> None:
        if self.closed or not self.frame:
            return
        if self.sstate is None:
            text = ""
        else:
            text = status_text(self.sname, self.sstate, self.stop_reason, self.exit_code)
        self.frame.ext.status.set(STATUS_FIELD, text)
        self.panes.stack_changed()

    def _hide_panes(self, *, keep_console: bool) -> None:
        """Session over: the debug panes go away (found in a click test). AUI keeps each
        hidden pane's place, size and floating position, and ``_open_panes`` shows them there
        again at the next session. A failing run keeps the console up to show why."""
        if not self.setting("hide_panes_on_end", True):
            return
        pm = self.frame.panes
        changed = False
        for name in PANES:
            if keep_console and name == "debug_console":
                continue
            p = pm.pane(name)
            if p.IsOk() and p.IsShown():
                p.Show(False)
                changed = True
        if changed:
            pm.update()
            self.frame.after_layout_change()

    def after_layout_change(self) -> None:
        self.panes.after_layout_change()

    def apply_theme(self) -> None:
        self.panes.apply_theme(self.app.theme)
        for v in self.frame.views():
            hook: _ViewHook | None = v.debug_doc
            if hook is not None:
                hook.icon_size = 0
                self.repaint(v)

    def close(self) -> None:
        """The window closes: end the session (waits up to ``CLOSE_WAIT`` s for the debuggee)."""
        self._tell_listeners(None)
        self.listeners = []
        self.closed = True
        for t in (self._send_timer, self._stale_timer):
            if t is not None:
                t.cancel()
        m, self._manager = self._manager, None
        if m is None:
            return
        live = bool(m.sessions())
        fut = m.shutdown()
        if live:
            try:
                fut.result(timeout=CLOSE_WAIT)
            except Exception:
                log.debug("debug manager shutdown", exc_info=True)


def _shift_line(mark: int, line: int, added: int, col: int) -> int:
    """Where an execution mark goes after an edit (like ``BreakpointStore.shift``)."""
    if added > 0:
        return mark + added if mark > line or (mark == line and col == 0) else mark
    last = line - added
    if mark > last:
        return mark + added
    return line if mark > line else mark


def _shown_path(path: str, root: Path | None) -> str:
    """``path`` relative to the project when inside it (for messages)."""
    if root is None:
        return path
    try:
        rel = os.path.relpath(path, root)
    except ValueError:  # another drive
        return path
    return path if rel.startswith("..") else rel


__all__ = ["DebugBridge"]
