"""The debugger's front door for the UI: one :class:`DebugManager` per window (project).

One per window because breakpoints, watches and ``launch.json`` belong to the project the
window shows, and so do the debug panes. It runs at most ``max_sessions`` (default 1) sessions
at a time; every method takes an optional ``session_id`` (None = the newest live session), so
the API already fits several.

Threading
---------
* All state lives on the :class:`~untitled3000.core.async_bridge.AsyncRuntime` loop.
* Every public method may be called from the GUI thread (any thread, really) and never
  blocks: "fire and forget" methods (``set_breakpoints`` …) only enqueue
  (``loop.call_soon_threadsafe``, ordered); the others return a
  ``concurrent.futures.Future`` (``future.cancel()`` cancels the request).
* The event ``sink`` is called **on the loop thread**; the UI wraps it with
  ``dispatcher.post``.
* :meth:`DebugManager.sessions` / :meth:`DebugManager.active_session` return immutable
  snapshots and are safe from any thread.

Breakpoints
-----------
The UI owns the :class:`~untitled3000.core.breakpoints.BreakpointStore`; it gives the manager
the breakpoints of a file whenever they change (:meth:`DebugManager.set_breakpoints`, or
:meth:`DebugManager.set_all_breakpoints` once at start-up). The manager keeps the latest
copy, sends it to live sessions (``setBreakpoints`` for that file) and to every new session
during its handshake. Results come back as
:class:`~untitled3000.services.dap.events.BreakpointStatusEvent` → ``store.apply_status``.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import dataclasses
import functools
import itertools
import logging
import time
from collections.abc import Callable, Coroutine, Mapping, Sequence
from pathlib import Path
from typing import Any

from untitled3000.core.async_bridge import AsyncRuntime
from untitled3000.core.breakpoints import Breakpoint, FunctionBreakpoint
from untitled3000.core.launch import LaunchConfig, LaunchError, LaunchVariables, resolve
from untitled3000.core.paths import path_key
from untitled3000.services.dap import build
from untitled3000.services.dap import models as M
from untitled3000.services.dap.adapters import ProjectContext, get_adapter, known_types
from untitled3000.services.dap.config import DebugSettings
from untitled3000.services.dap.events import DebugEvent, OutputEvent
from untitled3000.services.dap.session import DebugSession, SessionInfo

log = logging.getLogger(__name__)

type Sink = Callable[[DebugEvent], None]


class NoSession(LookupError):
    """No (live) debug session with that id."""


class SessionActive(RuntimeError):
    """Starting another session would exceed ``max_sessions``: terminate one first."""


_UNSET: Any = object()


class DebugManager:
    def __init__(
        self,
        runtime: AsyncRuntime,
        sink: Sink,
        *,
        settings: DebugSettings | None = None,
        root: Path | None = None,
        project_python: Any = None,
        search_path: str | None = None,
        max_sessions: int = 1,
    ) -> None:
        self._runtime = runtime
        self._sink = sink
        self._settings = settings or DebugSettings()
        self._project = ProjectContext(root, project_python, search_path)
        self._max_sessions = max_sessions
        self._ids = itertools.count(1)
        self._sessions: dict[int, DebugSession] = {}
        self._launches: dict[int, tuple[LaunchConfig, LaunchVariables | None]] = {}
        self._trusted: dict[int, bool] = {}  # the folder's trust as each session started
        self._starting = 0
        # one per start in progress (build and prepare): set by terminate() / shutdown()
        self._start_stops: dict[asyncio.Event, str] = {}  # event → configuration type
        self._active_types: frozenset[str] = frozenset()  # replaced, never mutated (any thread)
        self._breakpoints: dict[str, tuple[str, tuple[Breakpoint, ...]]] = {}
        self._function_bps: tuple[FunctionBreakpoint, ...] = ()
        self._exc_choices: dict[str, bool] = {}
        self._exc_conditions: dict[str, str] = {}
        self._infos: dict[int, SessionInfo] = {}  # replaced, never mutated (any thread)
        self._closed = False

    # == snapshots (any thread) ==============================================================
    @property
    def settings(self) -> DebugSettings:
        return self._settings

    def sessions(self) -> list[SessionInfo]:
        """Live sessions, oldest first."""
        return [i for _, i in sorted(self._infos.items())]

    def active_session(self) -> SessionInfo | None:
        infos = self._infos
        return infos[max(infos)] if infos else None

    def types_running(self) -> frozenset[str]:
        """Any thread: the configuration types of the sessions started and not yet ended
        and of the starts in progress (a language pack being uninstalled stops its own
        first)."""
        return self._active_types

    @staticmethod
    def known_types() -> tuple[str, ...]:
        """Launch configuration ``type``\\ s with an adapter (for ``parse_launch``)."""
        return known_types()

    # == configuration (non-blocking) =======================================================
    def configure(
        self,
        *,
        settings: DebugSettings | None = None,
        root: Path | None = _UNSET,
        project_python: Any = _UNSET,
    ) -> None:
        """New settings / project; used by sessions started afterwards."""
        self._post(self._configure, settings, root, project_python)

    def set_breakpoints(self, path: str, breakpoints: Sequence[Breakpoint]) -> None:
        """All breakpoints of ``path`` (an empty list clears them)."""
        self._post(self._set_breakpoints, path, tuple(breakpoints))

    def set_all_breakpoints(self, by_path: Mapping[str, Sequence[Breakpoint]]) -> None:
        """Replace every file's breakpoints (``BreakpointStore.snapshot()``)."""
        self._post(self._set_all_breakpoints, {p: tuple(b) for p, b in by_path.items()})

    def set_function_breakpoints(self, breakpoints: Sequence[FunctionBreakpoint]) -> None:
        self._post(self._set_function_breakpoints, tuple(breakpoints))

    def set_exception_filters(
        self, choices: Mapping[str, bool], conditions: Mapping[str, str] | None = None
    ) -> None:
        """User choices for the adapter's exception filters (missing = adapter default)."""
        self._post(
            self._set_exception_filters,
            dict(choices),
            dict(conditions) if conditions is not None else None,
        )

    # == sessions ===========================================================================
    def start(
        self,
        config: LaunchConfig,
        variables: LaunchVariables | None = None,
        *,
        trusted: bool = False,
    ) -> concurrent.futures.Future[int]:
        """Start ``config`` (variables substituted here). The future gives the session id
        once the handshake is done (running or stopped on entry); it raises
        :class:`~untitled3000.core.launch.LaunchError` (bad configuration, missing input,
        interpreter not found), :class:`SessionActive`, ``DapError`` (the adapter refused
        the launch), ``TimeoutError`` or ``OSError`` (adapter not startable). ``trusted``:
        the project folder is trusted as the session starts (after the UI's trust gate):
        a language pack's ``project_dirs`` are searched for its adapter only then."""
        return self._submit(self._start(config, variables, trusted))

    def terminate(self, session_id: int | None = None) -> concurrent.futures.Future[None]:
        """Stop debugging (launch: end the debuggee; attach: detach). No-op without a
        session."""
        return self._submit(self._terminate(session_id))

    def disconnect(
        self, session_id: int | None = None, *, terminate_debuggee: bool | None = None
    ) -> concurrent.futures.Future[None]:
        return self._submit(self._disconnect(session_id, terminate_debuggee))

    def restart(self, session_id: int | None = None) -> concurrent.futures.Future[int]:
        """Terminate and start the same configuration again (same variables/inputs);
        the future gives the new session id."""
        return self._submit(self._restart(session_id))

    def shutdown(self) -> concurrent.futures.Future[None]:
        """End every session (window closing)."""
        self._closed = True
        return self._runtime.submit(self._shutdown())

    # == execution control ==================================================================
    def continue_(
        self, thread_id: int | None = None, *, session_id: int | None = None
    ) -> concurrent.futures.Future[None]:
        return self._call(session_id, lambda s: s.resume("continue", thread_id))

    def next(
        self,
        thread_id: int | None = None,
        *,
        granularity: M.StepGranularity | None = None,
        session_id: int | None = None,
    ) -> concurrent.futures.Future[None]:
        """Step over."""
        return self._call(
            session_id, lambda s: s.resume("next", thread_id, granularity=granularity)
        )

    def step_in(
        self,
        thread_id: int | None = None,
        *,
        granularity: M.StepGranularity | None = None,
        session_id: int | None = None,
    ) -> concurrent.futures.Future[None]:
        return self._call(
            session_id, lambda s: s.resume("stepIn", thread_id, granularity=granularity)
        )

    def step_out(
        self,
        thread_id: int | None = None,
        *,
        granularity: M.StepGranularity | None = None,
        session_id: int | None = None,
    ) -> concurrent.futures.Future[None]:
        return self._call(
            session_id, lambda s: s.resume("stepOut", thread_id, granularity=granularity)
        )

    def pause(
        self, thread_id: int | None = None, *, session_id: int | None = None
    ) -> concurrent.futures.Future[None]:
        return self._call(session_id, lambda s: s.pause(thread_id))

    # == inspection =========================================================================
    def threads(
        self, *, session_id: int | None = None
    ) -> concurrent.futures.Future[list[M.Thread]]:
        return self._call(session_id, lambda s: s.threads())

    def stack_trace(
        self,
        thread_id: int | None = None,
        start: int = 0,
        levels: int = 20,
        *,
        session_id: int | None = None,
    ) -> concurrent.futures.Future[M.StackPage]:
        """Frames ``start … start+levels-1`` of ``thread_id`` (None: the stopped thread);
        ``levels=0`` asks for all."""
        return self._call(session_id, lambda s: s.stack_trace(thread_id, start, levels))

    def scopes(
        self, frame_id: int, *, session_id: int | None = None
    ) -> concurrent.futures.Future[list[M.Scope]]:
        return self._call(session_id, lambda s: s.scopes(frame_id))

    def variables(
        self,
        variables_reference: int,
        *,
        start: int | None = None,
        count: int | None = None,
        filter: str | None = None,
        session_id: int | None = None,
    ) -> concurrent.futures.Future[list[M.Variable]]:
        """Children of a scope / variable (lazy: call on expand). Page large containers with
        ``filter="indexed"``, ``start``, ``count`` (``Variable.indexed_variables``)."""
        return self._call(
            session_id,
            lambda s: s.variables(variables_reference, start=start, count=count, filter=filter),
        )

    def evaluate(
        self,
        expression: str,
        frame_id: int | None = None,
        context: M.EvaluateContext = "repl",
        *,
        session_id: int | None = None,
    ) -> concurrent.futures.Future[M.EvaluateResult]:
        """``context``: ``watch`` (watches), ``repl`` (debug console; statements allowed),
        ``hover`` (editor tooltips; no side effects expected), ``clipboard``."""
        return self._call(session_id, lambda s: s.evaluate(expression, frame_id, context))

    def set_variable(
        self, variables_reference: int, name: str, value: str, *, session_id: int | None = None
    ) -> concurrent.futures.Future[M.Variable]:
        return self._call(session_id, lambda s: s.set_variable(variables_reference, name, value))

    def exception_info(
        self, thread_id: int | None = None, *, session_id: int | None = None
    ) -> concurrent.futures.Future[M.ExceptionInfo]:
        return self._call(session_id, lambda s: s.exception_info(thread_id))

    def completions(
        self, text: str, column: int, frame_id: int | None = None, *, session_id: int | None = None
    ) -> concurrent.futures.Future[list[M.Completion]]:
        return self._call(session_id, lambda s: s.completions(text, column, frame_id))

    def source(
        self, source_reference: int, path: str | None = None, *, session_id: int | None = None
    ) -> concurrent.futures.Future[str]:
        """Content of a source without a file (``Source.source_reference`` > 0)."""
        return self._call(session_id, lambda s: s.source(source_reference, path))

    # == loop side ==========================================================================
    def _configure(self, settings: DebugSettings | None, root: Any, project_python: Any) -> None:
        if settings is not None:
            self._settings = settings
        p = self._project
        self._project = ProjectContext(
            p.root if root is _UNSET else root,
            p.project_python if project_python is _UNSET else project_python,
            p.search_path,
        )

    def _live(self) -> list[DebugSession]:
        return [s for s in self._sessions.values() if s.alive]

    def _set_breakpoints(self, path: str, bps: tuple[Breakpoint, ...]) -> None:
        self._breakpoints[path_key(path)] = (path, bps)
        for s in self._live():
            s.update_breakpoints(path, bps)

    def _set_all_breakpoints(self, by_path: dict[str, tuple[Breakpoint, ...]]) -> None:
        old = self._breakpoints
        self._breakpoints = {path_key(p): (p, b) for p, b in by_path.items()}
        for key, (path, _) in old.items():
            if key not in self._breakpoints:
                self._breakpoints[key] = (path, ())  # cleared: tell live sessions once
        for s in self._live():
            for path, bps in self._breakpoints.values():
                s.update_breakpoints(path, bps)
        self._breakpoints = {k: v for k, v in self._breakpoints.items() if v[1]}

    def _set_function_breakpoints(self, bps: tuple[FunctionBreakpoint, ...]) -> None:
        self._function_bps = bps
        for s in self._live():
            s.update_function_breakpoints(bps)

    def _set_exception_filters(
        self, choices: dict[str, bool], conditions: dict[str, str] | None
    ) -> None:
        self._exc_choices = choices
        if conditions is not None:
            self._exc_conditions = conditions
        for s in self._live():
            s.update_exception_filters(choices, conditions)

    async def _start(
        self, config: LaunchConfig, variables: LaunchVariables | None, trusted: bool = False
    ) -> int:
        if self._closed:
            raise RuntimeError("the debug manager was shut down")
        if len(self._live()) + self._starting >= self._max_sessions:
            raise SessionActive("a debug session is already running")
        adapter = get_adapter(config.type)
        if adapter is None:
            raise LaunchError(f"no debug adapter for type {config.type!r}", config=config.name)
        self._starting += 1
        stop = asyncio.Event()
        self._start_stops[stop] = config.type
        self._refresh_types()
        try:
            resolved = resolve(config, variables or LaunchVariables())
            sid = next(self._ids)
            if resolved.build:
                await self._build(sid, resolved, stop)
                self._check_open(config)
            project = dataclasses.replace(
                self._project, trusted=trusted, file=variables.file if variables else None
            )
            prepared = await asyncio.to_thread(adapter.prepare, resolved, self._settings, project)
            self._check_open(config)
            if stop.is_set():  # Stop while the adapter was being prepared: start nothing
                raise LaunchError("the start was stopped", config=config.name)
            session = DebugSession(
                sid,
                resolved,
                prepared,
                self._emit,
                settings=self._settings,
                adapter_id=adapter.adapter_id,
                breakpoints={p: b for p, b in self._breakpoints.values()},
                function_breakpoints=self._function_bps,
                exception_filters=self._exc_choices,
                exception_conditions=self._exc_conditions,
                on_change=self._session_changed,
            )
            self._sessions[sid] = session
            self._launches[sid] = (config, variables)
            self._trusted[sid] = trusted
            self._session_changed(session)
        finally:
            self._starting -= 1
            self._start_stops.pop(stop, None)
            self._refresh_types()
        for note in prepared.notes:
            log.info("debug session %s (%s): %s", sid, config.name, note)
        await session.start()
        return sid

    def _check_open(self, config: LaunchConfig) -> None:
        """The window closed (:meth:`shutdown`) while a start was on its way (a long
        ``"build"``, finding the interpreter): start nothing without a UI."""
        if self._closed:
            raise LaunchError("the window was closed", config=config.name)

    def _refresh_types(self) -> None:
        self._active_types = frozenset(
            [c.type for c, _ in self._launches.values()] + list(self._start_stops.values())
        )

    async def _build(self, sid: int, config: LaunchConfig, stop: asyncio.Event) -> None:
        """Run the configuration's ``"build"`` command (``build.py``); raise
        :class:`LaunchError` when it fails or is stopped (``terminate()`` while it runs)."""
        assert config.build
        command = config.build

        def emit(category: str, text: str) -> None:
            self._emit(OutputEvent(sid, category, text))

        emit("console", f"> {build.describe(command)}\n")
        t0 = time.perf_counter()
        try:
            rc = await build.run_build(
                command, cwd=config.cwd, env=build.build_env(config.env), emit=emit, stop=stop
            )
        except OSError as e:
            raise LaunchError(f"cannot run the build command: {e}", config=config.name) from e
        if rc is None:
            raise LaunchError("the build was stopped", config=config.name)
        if rc != 0:
            raise LaunchError(f"the build failed (exit code {rc})", config=config.name)
        emit("console", f"Build finished in {time.perf_counter() - t0:.1f} s\n")

    async def _terminate(self, session_id: int | None) -> None:
        s = self._find(session_id)
        if s is not None:
            await s.terminate()
        elif session_id is None:  # a start on its way (build, prepare): its stop event
            for stop in list(self._start_stops):
                stop.set()

    async def _disconnect(self, session_id: int | None, terminate_debuggee: bool | None) -> None:
        s = self._find(session_id)
        if s is not None:
            await s.disconnect(terminate_debuggee)

    async def _restart(self, session_id: int | None) -> int:
        s = self._session(session_id)
        config, variables = self._launches[s.id]
        trusted = self._trusted.get(s.id, False)
        await s.terminate()
        await s.closed.wait()
        return await self._start(config, variables, trusted)

    async def _shutdown(self) -> None:
        for stop in list(self._start_stops):  # a start on its way: stop it (_check_open)
            stop.set()
        live = self._live()
        if not live:
            return

        async def end(s: DebugSession) -> None:
            try:
                async with asyncio.timeout(5.0):
                    await s.terminate()
            except Exception:
                log.debug("session %s: terminate failed", s.id, exc_info=True)
            await s.kill()

        await asyncio.gather(*(end(s) for s in live), return_exceptions=True)

    def _session_changed(self, session: DebugSession) -> None:
        infos = dict(self._infos)
        if session.alive:
            infos[session.id] = session.info()
        else:
            infos.pop(session.id, None)
            self._sessions.pop(session.id, None)
            self._launches.pop(session.id, None)
            self._trusted.pop(session.id, None)
        self._infos = infos
        self._refresh_types()

    def _find(self, session_id: int | None) -> DebugSession | None:
        if session_id is not None:
            s = self._sessions.get(session_id)
            return s if s is not None and s.alive else None
        live = self._live()
        return max(live, key=lambda s: s.id) if live else None

    def _session(self, session_id: int | None) -> DebugSession:
        s = self._find(session_id)
        if s is None:
            raise NoSession(
                "no debug session" if session_id is None else f"no session {session_id}"
            )
        return s

    # == plumbing ===========================================================================
    def _call[R](
        self, session_id: int | None, fn: Callable[[DebugSession], Coroutine[Any, Any, R]]
    ) -> concurrent.futures.Future[R]:
        async def run() -> R:
            return await fn(self._session(session_id))

        return self._submit(run())

    def _submit[R](self, coro: Coroutine[Any, Any, R]) -> concurrent.futures.Future[R]:
        return self._runtime.submit(coro)

    def _post(self, fn: Callable[..., None], *args: Any) -> None:
        if self._closed:
            return
        try:
            self._runtime.call_soon(functools.partial(self._guard, fn, *args))
        except RuntimeError:
            log.debug("debug manager: loop not running, dropped %s", fn.__name__)

    @staticmethod
    def _guard(fn: Callable[..., None], *args: Any) -> None:
        try:
            fn(*args)
        except Exception:
            log.exception("debug manager: %s failed", fn.__name__)

    def _emit(self, ev: DebugEvent) -> None:
        self._sink(ev)  # sessions guard (and log) sink failures
