"""Manager events: session state, stops, the end of a session."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, cast

from untitled3000.ui.debug.model import (
    exception_text,
)

if TYPE_CHECKING:
    from untitled3000.ui.debug.bridge import DebugBridge

    pass

from untitled3000.ui.debug.host import (
    STACK_PAGE,
    STALE_DELAY,
    BridgeHost,
    when_done,
)

log = logging.getLogger(__name__)


class EventsMixin(BridgeHost):
    """Event handling of the debugger bridge."""

    # == events ==============================================================================
    def _on_event(self, ev: Any) -> None:
        if self.closed or not self.frame:
            return
        self._handle_event(ev)
        self._tell_listeners(ev)

    def _tell_listeners(self, ev: Any) -> None:
        for fn in list(self.listeners):
            try:
                fn(cast("DebugBridge", self), ev)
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
            if not self.life.open:  # a session the UI did not start itself (restart)
                self.life.announced()
                self._reset_session(ev.name or self.sname)
                self.panes.console.begin(self.sname)
            self.sid = ev.session_id
            if ev.name:
                self.sname = ev.name
            self.sstate = "initializing"
        elif ev.state == "running":
            self.life.start_answered()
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
            self.life.start_answered()
            self._ended()
            return
        self._update_status()

    def _ended(self) -> None:
        waiter = self._waiter()
        if waiter is not None:  # ended before the start's answer (e.g. the debuggee exited)
            from untitled3000.core.launch import LaunchError

            waiter[1](LaunchError("the session ended while it started"))
        if not self.life.open:
            return
        self.life.ended()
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
        if not self.life.restarting:  # a restart's new session belongs to the same project
            self._unbind_session()
        self._release_dwell()
        self._hide_hover()
        self.repaint_all()
        self.panes.refresh_all()
        self._update_status()
        # a run that failed keeps the console up to show why; a restart keeps them all
        if not self.life.restarting:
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
        self.life.start_answered()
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

        when_done(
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

            when_done(self.app.dispatcher, m.exception_info(ev.thread_id), got_exc)
        elif ev.text or ev.description:
            self.frame.set_status_message(f"Paused: {ev.text or ev.description}")
        if self.setting("focus_on_stop", True) and reveal:
            top_window = self.frame
            if top_window.IsIconized():
                top_window.Iconize(False)
            top_window.Raise()
