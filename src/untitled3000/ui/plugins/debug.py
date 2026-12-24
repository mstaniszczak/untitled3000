"""Debug sessions for plugins (Plugin API 1.3.0): ``ctx.debug``.

One app-wide :class:`PluginDebug` (``host.debug``, made when a plugin first touches
``ctx.debug``) follows the sessions of every window's debugger (``frame.debug``, a
:class:`~untitled3000.ui.debug.bridge.DebugBridge`): it is one of the bridge's
``listeners``, called on the GUI thread with each manager event *after* the bridge handled
it — so the Debug UI is up to date (a plugin's ``on_ended`` may start the next session at
once) — and with ``None`` when the window closes.

* A session is a :class:`_Record` (app-wide: id ``"<window>:<session id>"``, state,
  configuration, the plugin that started it, the current stop); each plugin gets its own
  :class:`_Session` handle of it, so its callbacks run guarded under its runtime and go
  with its subscriptions. A manager restart (a new session id) is a new record.
* **Stops**: the record asks ``stack_trace(thread, 0, 20)`` once per stop when some
  plugin holds a handle, then hands :class:`api.StoppedEvent` to the ``on_stopped``
  callbacks (a stop that was resumed meanwhile is dropped).
* **Starting** (:meth:`PluginDebug.start`): the configuration is checked at once
  (``core/plugin_debug.session_config`` + ``core/launch.config_from_json``), then
  ``bridge.start_config`` runs it like a picked one; the bridge's next ``initializing``
  session is the plugin's (one session per window). The :class:`api.Pending` resolves
  with the handle when the manager's start future does.
* **Requests** go straight to the window's ``DebugManager`` (thread-safe futures) with the
  session id; failures become :class:`api.DebugError`.
"""

from __future__ import annotations

import concurrent.futures
import dataclasses
import itertools
import logging
import os
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from untitled3000 import api
from untitled3000.core.disposable import Disposable
from untitled3000.core.paths import path_key
from untitled3000.core.plugin_debug import (
    PluginState,
    check_eval_context,
    check_python_path,
    config_json,
    plugin_state,
    session_config,
    stop_frame,
)
from untitled3000.ui.plugins.facade import expose
from untitled3000.ui.plugins.host_services import PendingResult

if TYPE_CHECKING:
    from untitled3000.ui.debug.bridge import DebugBridge
    from untitled3000.ui.main_frame import MainFrame
    from untitled3000.ui.plugins.host import PluginHost
    from untitled3000.ui.plugins.wx_runtime import PluginRuntime

log = logging.getLogger(__name__)


def _own(ev: api.StoppedEvent | None) -> api.StoppedEvent | None:
    """A copy of ``ev`` for one plugin: its ``frames`` list is its own (not shared)."""
    return dataclasses.replace(ev, frames=list(ev.frames)) if ev is not None else None


STOP_FRAMES = 20  # frames fetched for a StoppedEvent


def debug_error(exc: BaseException) -> api.DebugError:
    """A debugger failure as the plugins see it."""
    if isinstance(exc, api.DebugError):
        return exc
    from untitled3000.services.dap import AdapterNotRunning, NoSession
    from untitled3000.ui.debug.model import start_error_text

    if isinstance(exc, AdapterNotRunning | NoSession):
        err = api.DebugError("the session has ended")
    elif isinstance(exc, concurrent.futures.CancelledError):
        err = api.DebugError("the request was cancelled")
    else:
        err = api.DebugError(start_error_text(exc))
    err.__cause__ = exc
    return err


def _frame(f: Any) -> api.StackFrame:
    path = f.path
    return api.StackFrame(
        f.id, f.name, Path(path) if path else None, f.line if f.line >= 0 else None
    )


class _Record:
    """One debug session, app-wide."""

    def __init__(self, owner: PluginDebug, bridge: DebugBridge, sid: int, number: int) -> None:
        self.owner = owner
        self.bridge = bridge
        self.sid = sid
        self.id = f"{number}:{sid}"
        self.name = bridge.sname
        cfg = bridge.sconfig
        self.config: dict[str, Any] = config_json(cfg) if cfg is not None else {"name": self.name}
        self.started_by: str | None = None
        self.project_root: Path | None = bridge.frame.project_root
        self.state: PluginState = "running"
        self.exit_code: int | None = None
        self.last_stop: api.StoppedEvent | None = None
        self.stop_gen = 0
        self.handles: dict[int, _Session] = {}

    def handle(self, rt: PluginRuntime) -> _Session:
        h = self.handles.get(id(rt))
        if h is None or h.rt is not rt:
            h = self.handles[id(rt)] = _Session(self, rt)
        return h

    def live_handles(self) -> list[_Session]:
        return [h for h in self.handles.values() if not h.rt.stopped]

    # -- events (GUI thread) --------------------------------------------------------------------
    def stopped(self, thread_id: int | None, reason: str) -> None:
        self.state = "stopped"
        self.last_stop = None
        self.stop_gen += 1
        gen = self.stop_gen
        if not self.live_handles():
            return
        fut = self.bridge.manager.stack_trace(thread_id, 0, STOP_FRAMES, session_id=self.sid)
        dispatcher = self.owner.dispatcher

        def arrived(f: concurrent.futures.Future[Any]) -> None:
            dispatcher.post(lambda: self._got_stack(gen, thread_id, reason, f))

        fut.add_done_callback(arrived)

    def _got_stack(
        self, gen: int, thread_id: int | None, reason: str, f: concurrent.futures.Future[Any]
    ) -> None:
        if gen != self.stop_gen or self.state != "stopped":
            return  # resumed meanwhile
        frames: list[api.StackFrame] = []
        if not f.cancelled() and f.exception() is None:
            frames = [_frame(fr) for fr in f.result().frames]
        top = stop_frame(frames, lambda fr: fr.path)
        ev = api.StoppedEvent(reason, thread_id, top.id if top is not None else None, frames)
        self.last_stop = ev
        for h in self.live_handles():
            h.fire_stopped(ev)

    def continued(self) -> None:
        was = self.state
        self.state = "running"
        self.last_stop = None
        self.stop_gen += 1
        if was == "stopped":
            for h in self.live_handles():
                h.fire(h.continued_fns, "on_continued")

    def ended(self) -> None:
        if self.state == "ended":
            return
        self.state = "ended"
        self.last_stop = None
        self.stop_gen += 1
        for h in self.live_handles():
            h.fire(h.ended_fns, "on_ended")
            h.clear()


class _Session(api.DebugSession):
    """One plugin's handle of a :class:`_Record`."""

    def __init__(self, record: _Record, rt: PluginRuntime) -> None:
        self.record = record
        self.rt = rt
        self.stopped_fns: list[Callable[[api.StoppedEvent], None]] = []
        self.continued_fns: list[Callable[[], None]] = []
        self.ended_fns: list[Callable[[], None]] = []

    def __repr__(self) -> str:
        return f"<DebugSession {self.id} {self.name!r} {self.state}>"

    # -- properties -----------------------------------------------------------------------------
    @property
    def id(self) -> str:
        return self.record.id

    @property
    def name(self) -> str:
        return self.record.name

    @property
    def config(self) -> dict[str, Any]:
        import copy

        return copy.deepcopy(self.record.config)

    @property
    def started_by(self) -> str | None:
        return self.record.started_by

    @property
    def project_root(self) -> Path | None:
        return self.record.project_root

    @property
    def state(self) -> api.DebugSessionState:
        return self.record.state

    @property
    def exit_code(self) -> int | None:
        return self.record.exit_code

    @property
    def last_stop(self) -> api.StoppedEvent | None:
        return _own(self.record.last_stop)

    # -- callbacks ------------------------------------------------------------------------------
    def _add[F](self, fns: list[F], fn: F, what: str) -> Disposable:
        if not callable(fn):
            raise TypeError(f"{what} needs a function")
        if self.rt.stopped:
            raise RuntimeError("the plugin has stopped")
        fns.append(fn)

        def remove() -> None:
            if fn in fns:
                fns.remove(fn)

        return self.rt.subscriptions.add(Disposable(remove))

    def on_stopped(self, fn: Callable[[api.StoppedEvent], None]) -> Disposable:
        d = self._add(self.stopped_fns, fn, "on_stopped")
        rec = self.record
        stop = rec.last_stop
        if rec.state == "stopped" and stop is not None:
            gen = rec.stop_gen

            def late() -> None:  # registered while stopped: this stop too
                if rec.stop_gen == gen and fn in self.stopped_fns:
                    self.rt.guard("debug on_stopped", fn, _own(stop))

            self.rt.host.app.dispatcher.post(late)
        return d

    def on_continued(self, fn: Callable[[], None]) -> Disposable:
        return self._add(self.continued_fns, fn, "on_continued")

    def on_ended(self, fn: Callable[[], None]) -> Disposable:
        d = self._add(self.ended_fns, fn, "on_ended")
        if self.record.state == "ended":
            self.ended_fns.remove(fn)
            self.rt.host.app.dispatcher.post(lambda: self.rt.guard("debug on_ended", fn))
        return d

    def fire_stopped(self, ev: api.StoppedEvent) -> None:
        for fn in list(self.stopped_fns):
            self.rt.guard("debug on_stopped", fn, _own(ev))

    def fire(self, fns: list[Callable[[], None]], what: str) -> None:
        for fn in list(fns):
            self.rt.guard(f"debug {what}", fn)

    def clear(self) -> None:
        self.stopped_fns.clear()
        self.continued_fns.clear()
        self.ended_fns.clear()

    # -- requests -------------------------------------------------------------------------------
    def _request[T](
        self,
        what: str,
        call: Callable[[Any], concurrent.futures.Future[Any]],
        convert: Callable[[Any], T],
    ) -> api.Pending[T]:
        pending: PendingResult[T] = PendingResult(self.rt, f"debug {what}")
        rec = self.record
        if rec.state == "ended":
            pending.set_exception(api.DebugError("the session has ended"))
            return pending
        try:
            fut = call(rec.bridge.manager)
        except Exception as e:
            pending.set_exception(debug_error(e))
            return pending

        def done(f: concurrent.futures.Future[Any]) -> None:
            if f.cancelled():
                pending.set_exception(api.DebugError("the request was cancelled"))
                return
            exc = f.exception()
            if exc is not None:
                pending.set_exception(debug_error(exc))
                return
            try:
                pending.set_result(convert(f.result()))
            except Exception as e:
                pending.set_exception(debug_error(e))

        fut.add_done_callback(done)
        return pending

    def _frame_id(self, frame_id: int | None) -> int | None:
        if frame_id is not None:
            if isinstance(frame_id, bool) or not isinstance(frame_id, int):
                raise TypeError("frame_id must be an int")
            return frame_id
        stop = self.record.last_stop
        return stop.frame_id if stop is not None and self.record.state == "stopped" else None

    def stack_trace(self, thread_id: int | None = None) -> api.Pending[list[api.StackFrame]]:
        if thread_id is not None and (
            isinstance(thread_id, bool) or not isinstance(thread_id, int)
        ):
            raise TypeError("thread_id must be an int")
        sid = self.record.sid
        return self._request(
            "stack_trace",
            lambda m: m.stack_trace(thread_id, 0, 0, session_id=sid),
            lambda page: [_frame(f) for f in page.frames],
        )

    def evaluate(
        self,
        expression: str,
        *,
        frame_id: int | None = None,
        context: api.EvalContext = "repl",
    ) -> api.Pending[api.EvalResult]:
        if not isinstance(expression, str):
            raise TypeError("expression must be a str")
        ctx = check_eval_context(context)
        fid = self._frame_id(frame_id)
        sid = self.record.sid
        return self._request(
            "evaluate",
            lambda m: m.evaluate(expression, fid, ctx, session_id=sid),
            lambda r: api.EvalResult(r.result, r.type or None, r.variables_reference),
        )

    def scopes(self, frame_id: int | None = None) -> api.Pending[list[api.Scope]]:
        fid = self._frame_id(frame_id)
        sid = self.record.sid
        if fid is None:
            pending: PendingResult[list[api.Scope]] = PendingResult(self.rt, "debug scopes")
            pending.set_exception(api.DebugError("the session is not stopped"))
            return pending
        return self._request(
            "scopes",
            lambda m: m.scopes(fid, session_id=sid),
            lambda scopes: [api.Scope(s.name, s.variables_reference) for s in scopes],
        )

    def variables(self, reference: int) -> api.Pending[list[api.Variable]]:
        if isinstance(reference, bool) or not isinstance(reference, int):
            raise TypeError("reference must be an int")
        if reference <= 0:
            raise ValueError("reference must be a variables_reference > 0")
        sid = self.record.sid
        return self._request(
            "variables",
            lambda m: m.variables(reference, session_id=sid),
            lambda vs: [
                api.Variable(v.name, v.value, v.type or None, v.variables_reference) for v in vs
            ],
        )

    def stop(self) -> None:
        rec = self.record
        if rec.state == "ended":
            return

        def go() -> None:
            if rec.state != "ended" and not rec.bridge.closed:
                rec.bridge.manager.terminate(rec.sid)

        self.rt.host.app.dispatcher.post(go)


class _DebugApi(api.Debug):
    """``ctx.debug`` of one plugin."""

    def __init__(self, rt: PluginRuntime) -> None:
        self.rt = rt

    @property
    def _owner(self) -> PluginDebug:
        return self.rt.host.debug

    @property
    def sessions(self) -> list[api.DebugSession]:
        return [expose(r.handle(self.rt)) for r in self._owner.live_records()]

    def start(
        self,
        config: Mapping[str, Any],
        *,
        name: str | None = None,
        project_root: str | Path | None = None,
        python_path: Sequence[str | Path] | None = None,
    ) -> api.Pending[api.DebugSession]:
        if self.rt.stopped:
            raise RuntimeError("the plugin has stopped")
        return self._owner.start(
            self.rt, config, name=name, project_root=project_root, python_path=python_path
        )

    def on_session_started(self, fn: Callable[[api.DebugSession], None]) -> Disposable:
        return self._owner.add_listener(self.rt, "started", fn)

    def on_session_ended(self, fn: Callable[[api.DebugSession], None]) -> Disposable:
        return self._owner.add_listener(self.rt, "ended", fn)


class PluginDebug:
    def __init__(self, host: PluginHost) -> None:
        self.host = host
        self.dispatcher = host.app.dispatcher
        self.records: dict[tuple[int, int], _Record] = {}
        self._numbers: dict[int, int] = {}  # id(bridge) → window number in session ids
        self._count = itertools.count(1)
        self._bridges: list[DebugBridge] = []
        self._listeners: list[tuple[str, PluginRuntime, Callable[[api.DebugSession], None]]] = []
        # a plugin's start waiting for its session: id(bridge) → (plugin, configuration)
        self._expect: dict[int, tuple[str, dict[str, Any]]] = {}
        for frame in host.app.windows:
            self.attach_window(frame)

    def api_for(self, rt: PluginRuntime) -> api.Debug:
        return _DebugApi(rt)

    # -- windows --------------------------------------------------------------------------------
    def attach_window(self, frame: MainFrame) -> None:
        bridge = getattr(frame, "debug", None) if frame else None
        if bridge is None or bridge.closed or any(b is bridge for b in self._bridges):
            return
        self._bridges.append(bridge)
        self._numbers[id(bridge)] = next(self._count)
        bridge.listeners.append(self._on_event)
        if bridge.sid is not None and bridge.alive:  # a session that runs already
            rec = self._record(bridge, bridge.sid)
            rec.state = plugin_state(bridge.sstate or "running")

    def _record(self, bridge: DebugBridge, sid: int) -> _Record:
        key = (id(bridge), sid)
        rec = self.records.get(key)
        if rec is None:
            rec = self.records[key] = _Record(self, bridge, sid, self._numbers[id(bridge)])
        return rec

    def live_records(self) -> list[_Record]:
        return [r for r in self.records.values() if r.state != "ended"]

    # -- the bridges' events (GUI thread) -------------------------------------------------------
    def _on_event(self, bridge: DebugBridge, ev: Any) -> None:
        if ev is None:  # the window closes
            for key, rec in list(self.records.items()):
                if rec.bridge is bridge:
                    self._end(key, rec)
            self._bridges = [b for b in self._bridges if b is not bridge]
            self._expect.pop(id(bridge), None)
            return
        from untitled3000.services.dap import events as E

        key = (id(bridge), ev.session_id)
        rec = self.records.get(key)
        match ev:
            case E.SessionStateEvent(state="initializing"):
                if rec is None:
                    rec = self._record(bridge, ev.session_id)
                    if ev.name:
                        rec.name = ev.name
                    expected = self._expect.pop(id(bridge), None)
                    if expected is not None:
                        rec.started_by, rec.config = expected
                    self._fire("started", rec)
            case E.SessionStateEvent(state="terminated"):
                if rec is not None:
                    if ev.exit_code is not None:
                        rec.exit_code = ev.exit_code
                    self._end(key, rec)
            case E.SessionStateEvent(state="exited"):
                if rec is not None and ev.exit_code is not None:
                    rec.exit_code = ev.exit_code
            case E.SessionStateEvent(state="running"):
                if rec is not None and rec.state == "stopped":
                    rec.continued()
            case E.StoppedEvent():
                if rec is not None:
                    rec.stopped(ev.thread_id, ev.reason or "")
            case E.ContinuedEvent():
                if rec is not None and rec.state == "stopped":
                    rec.continued()
            case E.ExitedEvent():
                if rec is not None:
                    rec.exit_code = ev.exit_code
            case _:
                pass

    def _end(self, key: tuple[int, int], rec: _Record) -> None:
        rec.ended()
        self.records.pop(key, None)
        self._fire("ended", rec)

    def _fire(self, kind: str, rec: _Record) -> None:
        for k, rt, fn in list(self._listeners):
            if k == kind and not rt.stopped:
                rt.guard(f"debug on_session_{kind}", fn, expose(rec.handle(rt)))

    def add_listener(
        self, rt: PluginRuntime, kind: str, fn: Callable[[api.DebugSession], None]
    ) -> Disposable:
        if not callable(fn):
            raise TypeError(f"on_session_{kind} needs a function")
        if rt.stopped:
            raise RuntimeError("the plugin has stopped")
        entry = (kind, rt, fn)
        self._listeners.append(entry)

        def remove() -> None:
            if entry in self._listeners:
                self._listeners.remove(entry)

        return rt.subscriptions.add(Disposable(remove))

    # -- starting -------------------------------------------------------------------------------
    def _frame_for(self, project_root: Any) -> MainFrame:
        app = self.host.app
        if project_root is None:
            frame = app.active_window()
            if frame is None:
                raise ValueError("no editor window is open")
            return frame
        if not isinstance(project_root, str | os.PathLike):
            raise TypeError(f"project_root must be a path, not {type(project_root).__name__}")
        key = path_key(os.fspath(project_root))  # pyright: ignore[reportUnknownArgumentType]
        for frame in app.windows:
            if frame and frame.project_root is not None and path_key(frame.project_root) == key:
                return frame
        raise ValueError(f"no window shows the project {project_root}")

    def start(
        self,
        rt: PluginRuntime,
        config: Any,
        *,
        name: Any,
        project_root: Any,
        python_path: Any,
    ) -> api.Pending[api.DebugSession]:
        from untitled3000.core.launch import config_from_json
        from untitled3000.services.dap import DebugManager

        paths = check_python_path(python_path)
        raw = session_config(config, plugin=rt.name, name=name, python_path=paths)
        launch = config_from_json(raw, known_types=DebugManager.known_types())  # ValueError
        frame = self._frame_for(project_root)
        self.attach_window(frame)
        bridge = frame.debug
        pending: PendingResult[api.DebugSession] = PendingResult(rt, "debug.start")

        def ready(sid: int) -> None:
            self._expect.pop(id(bridge), None)
            rec = self._record(bridge, sid)
            if rec.started_by is None:
                rec.started_by, rec.config = rt.name, raw
            pending.set_result(expose(rec.handle(rt)))

        def failed(exc: BaseException) -> None:
            self._expect.pop(id(bridge), None)
            pending.set_exception(debug_error(exc))

        if bridge.alive:
            failed(api.DebugError(f'"{bridge.sname}" is running in this window: stop it first'))
            return pending
        self._expect[id(bridge)] = (rt.name, raw)
        bridge.start_config(launch, ready=ready, failed=failed)
        return pending

    def close(self) -> None:
        for b in self._bridges:
            if self._on_event in b.listeners:
                b.listeners.remove(self._on_event)
        self._bridges = []
        self.records.clear()
        self._listeners.clear()
