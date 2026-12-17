"""Variables, watches, the debug console's evaluate, completions."""

from __future__ import annotations

import functools
import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from untitled3000.ui.debug.model import (
    start_error_text,
)

if TYPE_CHECKING:
    from untitled3000.services.dap import (
        EvaluateResult,
        Scope,
        Variable,
    )

from untitled3000.ui.debug.host import (
    BridgeHost,
    when_done,
)

log = logging.getLogger(__name__)


class InspectionMixin(BridgeHost):
    """Inspection of the debugger bridge."""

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
        when_done(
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
        when_done(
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
        when_done(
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
            when_done(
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

        when_done(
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
        when_done(
            self.app.dispatcher, m.completions(text, column, self.frame_id), ok, lambda e: ok([])
        )
