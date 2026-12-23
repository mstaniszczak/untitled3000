"""Execution control: continue / step / pause / stop / restart / run to line."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from untitled3000.core.launch import NO_PAUSE_REASON
from untitled3000.ui.debug.model import (
    start_error_text,
)

if TYPE_CHECKING:
    from untitled3000.services.dap import (
        DebugManager,
    )
    from untitled3000.ui.editor.view import EditorView

from untitled3000.ui.debug.host import (
    BridgeHost,
    when_done,
)

log = logging.getLogger(__name__)


class ControlMixin(BridgeHost):
    """Execution control of the debugger bridge."""

    # == execution control ===================================================================
    def control(self, what: str, fut_fn: Callable[[DebugManager], Any]) -> None:
        """Send one request to the running session (``what`` names it in an error message);
        public for the Docker debug controller (a restart ends the session this way)."""
        self._control(what, fut_fn)

    def _control(self, what: str, fut_fn: Callable[[DebugManager], Any]) -> None:
        m = self._manager
        if m is None or not self.alive:
            self.frame.set_status_message("No debug session")
            return
        fut = fut_fn(m)
        when_done(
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
        if not self.pauseable:
            self.frame.set_status_message(NO_PAUSE_REASON)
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
        self.life.restart_requested()  # the old session's end keeps the project binding

        def failed(exc: BaseException) -> None:
            if self.life.restarting:
                self.life.restart_failed()
                if not self.life.open:  # the old session ended, no new one: let go now
                    self._unbind_session()
            self.frame.show_error(f"Debug restart: {start_error_text(exc)}")

        when_done(self.app.dispatcher, self.manager.restart(), lambda _sid: None, failed)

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
