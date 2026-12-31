"""Pin checks of MicroPython files in the editor: squiggles, Problems rows, hover on a pin.

:class:`PinChecks` (one per window, ``frame.micropython.pins``) runs
:func:`~untitled3000.core.mpy_pins.analyze_pins` for the Python files that import ``machine``
against the board of each file (``DeviceBridge.board_for``) and shows the result like any
other diagnostics: its own :class:`~untitled3000.core.diagnostics.DiagnosticStore` is an
*extra store* of the window (``LspBridge.watch_store``: squiggles, gutter, hover, F8, status
counts; ``ProblemsPane.add_store``: the Problems pane), source ``micropython``. The hover on a
pin expression is an in-process hover source (``LspBridge.add_native_hover``).

* The GUI thread only takes the text and applies the result: the analysis (CPU) runs through
  ``AsyncRuntime.run_blocking`` and comes back through the ``Dispatcher``. A result whose
  :class:`~untitled3000.core.mpy_pin_sched.RunKey` is no longer current (the text or the board
  changed meanwhile) is dropped and the file is checked again.
* Typing is debounced: a timer (running only while a Python file is active) looks at the
  active view's change counter and checks once it has not moved for two ticks; opening,
  saving, switching tabs, a board change and a settings change check at once. Views that are
  not active are checked when they become active.
* While the text does not parse the previous analysis is kept (``stale``), the squiggles
  stay where they were (the store moves them with the edits).
* ``micropython.pin_checks`` (user setting, ``project.json`` override) = off: diagnostics are
  cleared and nothing runs.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from untitled3000.core.async_bridge import Cancellable, run_async
from untitled3000.core.diagnostics import DiagnosticStore
from untitled3000.core.disposable import Disposable
from untitled3000.core.events import (
    ActiveViewChanged,
    BufferClosed,
    BufferOpened,
    BufferSaved,
    ProjectConfigChanged,
    SettingsChanged,
)
from untitled3000.core.mpy_pin_sched import RunKey, Settle, is_current, needs_run
from untitled3000.core.paths import path_key
from untitled3000.ui.lsp.bridge import view_uri

if TYPE_CHECKING:
    import concurrent.futures

    from untitled3000.core.mpy_board_resolve import Resolution
    from untitled3000.core.mpy_pins import PinAnalysis
    from untitled3000.ui.editor.view import EditorView
    from untitled3000.ui.micropython.bridge import DeviceBridge

log = logging.getLogger(__name__)

SOURCE = "micropython"
TICK_S = 0.25  # the debounce looks at the active view this often (two quiet ticks = a check)
SETTING = "micropython.pin_checks"

type AnalysisCallback = Callable[[EditorView, "PinAnalysis | None"], None]


@dataclass(slots=True)
class _State:
    view: EditorView
    uri: str
    key: RunKey | None = None  # the last run started (or finished) for this key
    analysis: PinAnalysis | None = None
    applied_counter: int = -1  # change counter the analysis positions belong to
    running: bool = False
    board_id: str = ""  # the board of ``analysis``


class PinChecks:
    label = "MicroPython"  # hover header (LspBridge.add_native_hover)

    def __init__(self, bridge: DeviceBridge) -> None:
        self.bridge = bridge
        self.frame = bridge.frame
        self.app = bridge.app
        self.store = DiagnosticStore()
        self.closed = False
        self._states: dict[int, _State] = {}  # buffer id -> state
        self._listeners: list[AnalysisCallback] = []
        self._generation = 0  # bumped when pin_checks is switched
        self._project_checks: bool | None = None  # project.json override
        self._project_key: str | None = None  # the project it was read for
        self._timer: Cancellable | None = None
        self._settle = Settle(2)
        self._enabled = self.enabled()
        frame = self.frame
        frame.problems.add_store(self.store)
        frame.lsp.watch_store(self.store, counted=True)
        bus = self.app.bus
        self._subs: list[Disposable] = [
            bus.on(ActiveViewChanged, self._on_view_event, owner="window"),
            bus.on(BufferOpened, self._on_view_event, owner="window"),
            bus.on(BufferSaved, self._on_saved, owner="window"),
            bus.on(BufferClosed, self._on_closed, owner="window"),
            bus.on(SettingsChanged, self._on_settings, owner="window"),
            bus.on(ProjectConfigChanged, self._on_project_config, owner="window"),
            bridge.on_board_changed(self._on_board_changed),
            bridge.on_target_changed(self._on_target_changed),
            frame.lsp.add_native_hover(self),
        ]

    # ------------------------------------------------------------------ public API

    def analysis_for(self, view: EditorView) -> PinAnalysis | None:
        """The latest analysis of ``view`` (None: not analysed - not a Python file, checks off,
        or not active yet). May be ``stale`` (the text does not parse) or lag a few hundred
        milliseconds behind the text while it is being edited."""
        st = self._states.get(view.buffer.id)
        return st.analysis if st is not None else None

    def on_analysis_changed(self, callback: AnalysisCallback) -> Disposable:
        """``callback(view, analysis)`` whenever a view's analysis was replaced (also by one of
        a file that is not MicroPython: ``analysis.micropython`` False) and ``analysis=None``
        when it was dropped (checks switched off, the file is not Python any more, closed)."""
        self._listeners.append(callback)

        def remove() -> None:
            if callback in self._listeners:
                self._listeners.remove(callback)

        return Disposable(remove)

    def enabled(self) -> bool:
        """``micropython.pin_checks``: the project's value over the user's."""
        if self._project_checks is not None:
            return self._project_checks
        v = self.app.settings.get(SETTING, True)
        return v if isinstance(v, bool) else True

    def check(self, view: EditorView) -> None:
        """Check ``view`` now unless its current text and board were checked already."""
        if self.closed or not view:
            return
        bid = view.buffer.id
        if not self.enabled() or view.buffer.syntax != "python":
            self._drop(bid)
            return
        path = view.buffer.path
        if path is not None and not self.bridge.in_active_target(path):
            self._drop(bid)  # another target's file: its board is not the active one
            return
        st = self._states.get(bid)
        if st is not None and st.running:
            return  # its result decides whether another run is needed
        res = self.bridge.board_for(view)
        key = RunKey(bid, view.change_counter, res.board, self._generation)
        if st is not None and not needs_run(st.key, key):
            return
        if st is None:
            st = self._states[bid] = _State(view, view_uri(view))
        st.view = view
        self._start(st, key, res)

    # ------------------------------------------------------------------ running

    def _start(self, st: _State, key: RunKey, res: Resolution) -> None:
        from untitled3000.core.mpy_boards import find_board
        from untitled3000.core.mpy_pins import MAX_CHARS, PinAnalysis, analyze_pins

        view = st.view
        board = find_board(res.board)
        st.key = key
        if board is None or view.GetLength() > MAX_CHARS:  # over the cap: nothing to show
            self._apply(st, key, PinAnalysis(res.board))
            return
        text = view.GetText()
        if "machine" not in text:  # cheap: an ordinary Python file needs no worker
            self._apply(st, key, PinAnalysis(board.id))
            return
        st.running = True
        previous = st.analysis
        try:
            fut = self.app.runtime.run_blocking(analyze_pins, text, board, previous)
        except RuntimeError:  # the background loop is gone (shutting down)
            st.running = False
            return
        bid = key.buffer

        def done(f: concurrent.futures.Future[PinAnalysis]) -> None:
            if f.cancelled():
                return
            self.app.dispatcher.post(lambda: self._arrived(bid, key, f))

        fut.add_done_callback(done)

    def _arrived(self, bid: int, key: RunKey, fut: concurrent.futures.Future[PinAnalysis]) -> None:
        st = self._states.get(bid)
        if self.closed or st is None:
            return
        st.running = False
        view = st.view
        if not view or not self.enabled():
            return
        exc = fut.exception()
        if exc is not None:
            log.warning("pin analysis failed: %r", exc)
            return
        current = RunKey(
            bid, view.change_counter, self.bridge.board_for(view).board, key.generation
        )
        if not is_current(key, current) or key.generation != self._generation:
            st.key = None  # the text / board moved: the next tick checks again (debounced)
            return
        self._apply(st, key, fut.result())

    def _apply(self, st: _State, key: RunKey, analysis: PinAnalysis) -> None:
        view = st.view
        previous_board = st.board_id
        st.analysis = analysis
        st.applied_counter = key.counter
        st.board_id = analysis.board_id
        old_uri, st.uri = st.uri, view_uri(view)
        if old_uri != st.uri:
            self.store.set(old_uri, SOURCE, [])  # an untitled tab saved under a name
        keep = analysis.stale and analysis.micropython and previous_board == analysis.board_id
        if not keep:  # a stale result of the same board: the shifted squiggles are better
            diags = [replace(d.to_diagnostic(), server=SOURCE) for d in analysis.diagnostics]
            self.store.set(st.uri, SOURCE, diags if analysis.micropython else [])
        self.frame.lsp.sync_plugin_hover(view)  # the mouse shows the pin hover (or stops)
        self._notify(view, analysis)

    def _notify(self, view: EditorView, analysis: PinAnalysis | None) -> None:
        for cb in list(self._listeners):
            try:
                cb(view, analysis)
            except Exception:
                log.exception("pin analysis listener failed")

    def _drop(self, bid: int) -> None:
        st = self._states.pop(bid, None)
        if st is None:
            return
        self.store.set(st.uri, SOURCE, [])  # the store is shared with the import check
        if st.view:
            self.frame.lsp.sync_plugin_hover(st.view)
            self._notify(st.view, None)

    # ------------------------------------------------------------------ the debounce timer

    def _arm(self) -> None:
        if self._timer is not None or self.closed or not self.enabled():
            return
        self._timer = self.app.dispatcher.call_later(TICK_S, self._tick)

    def _tick(self) -> None:
        self._timer = None
        if self.closed or not self.enabled():
            return
        view = self.frame.active_view()
        if view is None or view.buffer.syntax != "python":
            self._settle.reset()
            return  # an event arms the timer again
        counter = view.change_counter
        if self._settle.feed((view.buffer.id, counter)):
            st = self._states.get(view.buffer.id)
            if st is None or st.key is None or st.key.counter != counter:
                self.check(view)
        self._arm()

    # ------------------------------------------------------------------ events

    def _check_active(self) -> None:
        view = self.frame.active_view()
        if view is not None:
            self.check(view)
            self._arm()

    def _on_view_event(self, ev: Any) -> None:
        self._load_project_setting()
        self._check_active()

    def _on_saved(self, ev: BufferSaved) -> None:
        st = self._states.get(ev.buffer_id)
        if st is not None:
            st.key = None  # a save may rename the file (untitled -> py): check again
        self._check_active()

    def _on_closed(self, ev: BufferClosed) -> None:
        self._drop(ev.buffer_id)

    def _on_board_changed(self, view: EditorView | None, res: Resolution) -> None:
        if view is not None:
            self.check(view)

    def _on_target_changed(self) -> None:
        for view in self.frame.views():
            if view.buffer.syntax == "python":
                self.check(view)

    def _on_settings(self, ev: SettingsChanged) -> None:
        if any(k == "micropython" or k.startswith("micropython.") for k in ev.keys):
            self._enabled_maybe_changed()

    def _on_project_config(self, ev: ProjectConfigChanged) -> None:
        root = self.frame.project_root
        if root is not None and path_key(root) == path_key(ev.root):
            self._project_key = None
            self._load_project_setting()

    def _enabled_maybe_changed(self) -> None:
        now = self.enabled()
        if now == self._enabled:
            return
        self._enabled = now
        self._generation += 1
        if not now:
            for bid in list(self._states):
                self._drop(bid)
            self.store.clear_server(SOURCE)
        else:
            self._check_active()

    # ------------------------------------------------------------------ project.json

    def _load_project_setting(self) -> None:
        """``micropython.pin_checks`` of the project's ``project.json`` (read in the
        background, once per project)."""
        root = self.frame.project_root
        if root is None:
            if self._project_key is not None or self._project_checks is not None:
                self._project_key, self._project_checks = None, None
                self._enabled_maybe_changed()
            return
        key = path_key(root)
        if key == self._project_key:
            return
        self._project_key = key
        self._project_checks = None
        path = root / ".untitled" / "project.json"

        async def read() -> bool | None:
            from untitled3000.core.project import load_project_config

            cfg, _err = await asyncio.to_thread(load_project_config, path)
            v = cfg.micropython.get("pin_checks")
            return v if isinstance(v, bool) else None

        def done(value: bool | None) -> None:
            if self.closed or self._project_key != key:
                return
            self._project_checks = value
            self._enabled_maybe_changed()

        try:
            run_async(
                self.app.runtime,
                self.app.dispatcher,
                read(),
                on_done=done,
                on_error=lambda e: log.debug("pin_checks: project.json not read: %r", e),
            )
        except RuntimeError:
            self._project_key = None

    # ------------------------------------------------------------------ hover source

    def applies(self, view: EditorView) -> bool:
        st = self._states.get(view.buffer.id)
        return (
            st is not None
            and st.analysis is not None
            and st.analysis.micropython
            and self.enabled()
        )

    def hover_markdown(self, view: EditorView, offset: int) -> str:
        """Markdown for the pin expression at byte ``offset`` ("" = none, or the text moved
        since the analysis)."""
        from untitled3000.core.mpy_boards import find_board
        from untitled3000.core.mpy_pin_hover import pin_hover

        st = self._states.get(view.buffer.id)
        analysis = st.analysis if st is not None else None
        if st is None or analysis is None or analysis.stale or not self.enabled():
            return ""
        if st.applied_counter != view.change_counter:
            return ""
        board = find_board(analysis.board_id)
        if board is None:
            return ""
        return pin_hover(analysis, board, view.pos_of(offset))

    # ------------------------------------------------------------------ lifetime

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        t, self._timer = self._timer, None
        if t is not None:
            t.cancel()
        for s in self._subs:
            s.dispose()
        self._subs.clear()
        self._listeners.clear()
        self._states.clear()
        self.store.clear()


__all__ = ["SETTING", "SOURCE", "PinChecks"]
