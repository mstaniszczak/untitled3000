"""The Docker support of one window (``frame.ext.get("docker")``) — docs/dev/docker.md.

:class:`DockerController` keeps one :class:`ProjectDocker` state per project and drives
the docker CLI (``services/docker``) on the AsyncRuntime; results come back through the
Dispatcher. It never starts, installs or changes anything by itself:

* **detection** runs only when the Docker pane is shown or a ``docker.*`` command runs —
  never at startup (a missing / stopped engine must not slow anything down): compose file?
  docker CLI where the project lives? engine? Compose v2? (``DockerCli.detect``);
* **services**: ``compose config`` + ``compose ps`` → rows; **live updates** through
  ``compose events --json`` while the pane is visible (a child process, restarted with
  back-off, killed when the pane is hidden, on a project switch and on close); every
  container event re-queries ``ps`` (debounced);
* **operations** (start / stop / restart / rebuild / pull, one service or all) stream their
  output into the pane's Output tab and can be cancelled (the process tree is killed);
  one at a time per project;
* **logs**: ``compose logs -f --tail N <service>`` per log tab, ANSI stripped, bounded;
* **terminals**: the resolver of ``compose`` terminal profiles
  (``TerminalManager.add_profile_resolver``) — Open Shell, Run Command, Run Tests open a
  terminal tab with ``docker compose exec`` (``run --rm`` when the service is not running).

GUI thread only, except :meth:`DockerController.resolve_compose` (runs on the loop and
touches no GUI state).
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import logging
import os
import shlex
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from untitled3000.core.async_bridge import Cancellable, Dispatcher, run_async
from untitled3000.core.paths import display_name, path_key
from untitled3000.platform import IS_MACOS, IS_WINDOWS

if TYPE_CHECKING:
    from untitled3000.core.docker import ComposeProject, ContainerState, ProjectDocker
    from untitled3000.core.docker_pane import (
        Action,
        Backoff,
        LogBuffer,
        Operation,
        PaneState,
        ServiceRow,
    )
    from untitled3000.core.terminal_profiles import ComposeLaunch, Profile
    from untitled3000.services.docker import DockerCli, DockerInfo
    from untitled3000.ui.docker.pane import DockerPane
    from untitled3000.ui.main_frame import MainFrame

log = logging.getLogger(__name__)

PANE = "docker"
REFRESH_DEBOUNCE = 0.3  # s after the last container event


def _dp() -> Any:
    """core/docker_pane, imported on first use (not at startup)."""
    from untitled3000.core import docker_pane

    return docker_pane


def _new_config() -> ProjectDocker:
    from untitled3000.core.docker import ProjectDocker

    return ProjectDocker()


def _new_backoff() -> Backoff:
    return _dp().Backoff()


def _new_buffer(max_lines: int = 5000) -> LogBuffer:
    return _dp().LogBuffer(max_lines)


class LinePump:
    """Lines from a stream (any thread) to the GUI, delivered at most every ``interval``
    seconds in one call: a chatty log costs the GUI a few text-control updates per second,
    never one per output batch (each Scintilla change costs milliseconds). At most
    ``max_lines`` wait (older ones are dropped — the view keeps no more)."""

    def __init__(
        self,
        dispatcher: Dispatcher,
        deliver: Callable[[list[str]], None],
        max_lines: int,
        interval: float = 0.1,
    ) -> None:
        self.dispatcher = dispatcher
        self.deliver = deliver
        self.max_lines = max_lines
        self.interval = interval
        self._lines: deque[str] = deque()
        self._lock = threading.Lock()
        self._timer: Cancellable | None = None

    def push(self, lines: list[str]) -> None:
        """Any thread."""
        with self._lock:
            self._lines.extend(lines)
            while len(self._lines) > self.max_lines:
                self._lines.popleft()
        self.dispatcher.post_latest(("docker-lines", id(self)), self._arm)

    def _arm(self) -> None:
        if self._timer is None:
            self._timer = self.dispatcher.call_later(self.interval, self.flush)

    def flush(self) -> None:
        """GUI thread: deliver what is waiting now."""
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        with self._lock:
            lines = list(self._lines)
            self._lines.clear()
        if lines:
            self.deliver(lines)


@dataclass(eq=False)
class LogStream:
    service: str
    buffer: LogBuffer
    future: concurrent.futures.Future[Any] | None = None
    status: str = "live"  # live / ended / stopped / failed: …

    @property
    def live(self) -> bool:
        return self.future is not None and not self.future.done()


@dataclass(eq=False)
class OpRun:
    op: Operation
    future: concurrent.futures.Future[Any] | None = None
    pump: LinePump | None = None
    result: str = ""  # "" while running; "done" / "failed: …" / "cancelled"

    @property
    def running(self) -> bool:
        return not self.result


@dataclass(eq=False)
class ProjectDockerState:
    """Docker as one project sees it (kept while the project is open in this window)."""

    root: Path
    state: PaneState = "checking"
    problem: str = ""
    config: ProjectDocker = field(default_factory=_new_config)
    cli: DockerCli | None = None
    info: DockerInfo | None = None
    project: ComposeProject | None = None
    containers: list[ContainerState] = field(default_factory=list)
    rows: list[ServiceRow] = field(default_factory=list)
    detecting: concurrent.futures.Future[Any] | None = None
    waiting: list[Callable[[], None]] = field(default_factory=list)  # run once ready
    refreshing: concurrent.futures.Future[Any] | None = None
    refresh_again: bool = False
    refresh_config: bool = True  # the next refresh re-reads ``compose config`` (not after events)
    refresh_timer: Cancellable | None = None
    events: concurrent.futures.Future[Any] | None = None
    events_timer: Cancellable | None = None
    backoff: Backoff = field(default_factory=_new_backoff)
    output: LogBuffer = field(default_factory=_new_buffer)
    op: OpRun | None = None
    logs: dict[str, LogStream] = field(default_factory=dict)
    history: list[str] = field(default_factory=list)  # commands run in a service, newest first
    gen: int = 0  # bumped by a re-detection: older results are dropped

    @property
    def distro(self) -> str | None:
        return self.cli.place.distro if self.cli is not None else None

    def default_service(self) -> str | None:
        """The service a shell / test run uses without asking (``"docker": {"service"}``
        first, see ``core.docker_pane.default_service``)."""
        return _dp().default_service(self.project, self.containers, self.config.service)

    @property
    def ready(self) -> bool:
        return self.state == "ready"


def _platform() -> str:
    return "windows" if IS_WINDOWS else "macos" if IS_MACOS else "linux"


class DockerController:
    def __init__(self, frame: MainFrame, pane: DockerPane) -> None:
        self.frame = frame
        self.app = frame.app
        self.dispatcher = frame.app.dispatcher
        self.pane = pane
        self.states: dict[str, ProjectDockerState] = {}
        self.closed = False
        self._docker_override: list[str] | None = None
        self.platform = _platform()
        self.clock: Callable[[], float] = time.monotonic
        # settings the resolver needs, read on the GUI thread (it runs on the loop)
        self._snap_docker: list[str] | None = None
        self._snap_mode = "auto"
        self.snapshot_settings()
        self._settings_sub = self.app.settings.subscribe(self.snapshot_settings)
        from untitled3000.core.events import ProjectConfigChanged

        self._config_sub = self.app.bus.on(ProjectConfigChanged, self.project_config_changed)

    @property
    def docker_command(self) -> list[str] | None:
        """The docker command for host projects (tests: ``[python, fake_docker.py, state]``);
        None = the setting docker.docker_path, else ``docker`` on PATH."""
        return self._docker_override

    @docker_command.setter
    def docker_command(self, value: list[str] | None) -> None:
        self._docker_override = list(value) if value is not None else None
        self.snapshot_settings()

    def snapshot_settings(self, _keys: object = None) -> None:
        self._snap_docker = self._docker()
        self._snap_mode = str(self.setting("run_mode", "auto") or "auto")

    # == settings ==========================================================================
    def setting(self, key: str, default: Any) -> Any:
        v = self.app.settings.get(f"docker.{key}", default)
        return default if v is None else v

    def _docker(self) -> list[str] | None:
        if self._docker_override is not None:
            return list(self._docker_override)
        from untitled3000.services.docker import docker_command

        return docker_command(str(self.setting("docker_path", "") or ""))

    def cli_for(self, root: Path) -> DockerCli | None:
        """The configured :class:`DockerCli` of ``root`` once the pane has detected it
        (``docker.docker_path`` + the project.json compose options), else None — also while
        it is checked again (project.json changed): the debugging and container-packages
        features then read project.json themselves, so all three agree."""
        st = self.states.get(path_key(root))
        return st.cli if st is not None and st.state != "checking" else None

    def project_config_changed(self, ev: Any) -> None:
        """``.untitled/project.json`` of ``ev.root`` changed (``ProjectConfigChanged``): a
        project whose Docker was checked already is checked again with the new compose
        options and service at once; one never checked reads it when it is."""
        if self.closed:
            return
        st = self.states.get(path_key(ev.root))
        if st is None or (st.state == "checking" and st.detecting is None and not st.waiting):
            return
        self.redetect(st)
        if self._is_current(st):
            self.frame.set_status_message("Docker: .untitled/project.json changed — reloaded")

    def docker_prefix(self) -> list[str] | None:
        """The docker command prefix from the settings (``docker.docker_path``; None = PATH)."""
        return self._docker()

    def max_lines(self) -> int:
        try:
            return max(100, int(self.setting("max_lines", 10000)))
        except TypeError, ValueError:
            return 10000

    # == states ============================================================================
    def state_for(self, root: Path | None) -> ProjectDockerState | None:
        if root is None:
            return None
        key = path_key(root)
        st = self.states.get(key)
        if st is None:
            st = ProjectDockerState(root, output=_new_buffer(self.max_lines()))
            self.states[key] = st
        return st

    def current(self) -> ProjectDockerState | None:
        return self.state_for(self.frame.project_root)

    def _is_current(self, st: ProjectDockerState) -> bool:
        root = self.frame.project_root
        return root is not None and path_key(root) == path_key(st.root)

    def ready_here(self) -> bool:
        st = self.states.get(path_key(self.frame.project_root)) if self.frame.project_root else None
        return st is not None and st.ready

    # == the pane ==========================================================================
    def pane_shown(self) -> bool:
        return self.frame.panes.is_shown(PANE)

    def show_pane(self, show: bool = True) -> None:
        if self.pane_shown() != show:
            self.frame.panes.show(PANE, show)
            self.frame.after_layout_change()

    def toggle_pane(self) -> None:
        self.show_pane(not self.pane_shown())

    def on_pane_shown(self) -> None:
        """The pane is visible (after a layout change): build it, check Docker once, start
        the live updates."""
        if self.closed:
            return
        self.pane.ensure_built()
        st = self.current()
        self.pane.show_project(st)
        if st is None:
            return
        if st.state == "checking" and st.detecting is None:
            self.detect(st)
        elif st.ready:
            self._start_events(st)

    def on_layout_change(self) -> None:
        if self.closed or self.pane_shown():
            return
        st = self.current()
        if st is not None:
            self._stop_events(st)

    # == workspaces ========================================================================
    def workspace_shown(self, root: Path | None, warm: bool) -> None:
        if self.closed:
            return
        if self.pane.built:
            self.pane.show_project(self.current())
        if self.pane_shown():
            self.on_pane_shown()

    def workspace_parked(self, root: Path | None) -> None:
        """A project switch: its streams end (operations finish on their own)."""
        st = self.states.get(path_key(root)) if root is not None else None
        if st is None:
            return
        self._stop_events(st)
        for stream in st.logs.values():
            self._stop_log(stream, "stopped (project switched)")

    def workspace_discarded(self, root: Path | None) -> None:
        st = self.states.pop(path_key(root), None) if root is not None else None
        if st is not None:
            self._drop(st)

    def _drop(self, st: ProjectDockerState) -> None:
        st.gen += 1
        self._stop_events(st)
        for fut in (st.detecting, st.refreshing):
            if fut is not None:
                fut.cancel()
        if st.refresh_timer is not None:
            st.refresh_timer.cancel()
        if st.op is not None and st.op.future is not None:
            st.op.future.cancel()
        for stream in st.logs.values():
            self._stop_log(stream, "stopped")

    def close(self) -> None:
        """The window closes: every docker child process is killed."""
        self.closed = True
        self._settings_sub.dispose()
        self._config_sub.dispose()
        for st in self.states.values():
            self._drop(st)

    # == detection =========================================================================
    def redetect(self, st: ProjectDockerState | None = None) -> None:
        """Refresh: check Docker again (engine started, compose file added …)."""
        st = st or self.current()
        if st is None:
            return
        self._stop_events(st)
        if st.detecting is not None:
            st.detecting.cancel()
            st.detecting = None
        st.gen += 1
        st.refresh_config = True
        st.state = "checking"
        st.backoff.reset()
        self.detect(st)

    def ensure_ready(self, then: Callable[[ProjectDockerState], None]) -> None:
        """Run ``then(state)`` once Docker is usable for the current project; otherwise
        show the pane with the explanation."""
        st = self.current()
        if st is None:
            self.frame.set_status_message("Docker: open a project with a compose file first")
            return
        if st.ready:
            then(st)
            return
        if st.state not in ("checking",) and st.detecting is None:
            # a known problem: check again (the user may have fixed it), then decide
            st.state = "checking"
            st.gen += 1
            st.refresh_config = True
        st.waiting.append(lambda: then(st) if st.ready else self._not_ready(st))
        if st.detecting is None:
            self.detect(st)

    def _not_ready(self, st: ProjectDockerState) -> None:
        from untitled3000.core.docker_pane import explain

        e = explain(st.state, problem=st.problem, distro=st.distro, platform=self.platform)
        self.frame.set_status_message(f"Docker: {e.headline}")
        self.show_pane(True)

    def detect(self, st: ProjectDockerState) -> None:
        gen = st.gen
        root = st.root
        docker = self._docker()
        environ = dict(os.environ)
        if self.pane.built and self._is_current(st):
            self.pane.show_project(st)

        async def job() -> tuple[Any, ...]:
            from untitled3000.core.docker import (
                compose_file_present,
                missing_compose_files,
                read_project_docker,
            )
            from untitled3000.services.docker import configured_cli

            def read() -> tuple[dict[str, Any], ProjectDocker, bool, list[str]]:
                raw, cfg = read_project_docker(root)
                present = compose_file_present(root, cfg, environ)
                missing = missing_compose_files(root, cfg) if cfg.compose_files else []
                return raw, cfg, present, missing

            raw, cfg, present, missing = await asyncio.to_thread(read)
            cli = configured_cli(root, project=raw, docker=docker)
            if not present:
                problem = "; ".join(f"not found: {m}" for m in missing)
                return cfg, cli, None, "no_compose", problem, None, []
            info = await cli.detect()
            if not info.ok:
                state: PaneState = (
                    "no_cli"
                    if not info.cli
                    else "no_engine"
                    if not info.engine
                    else "no_compose_v2"
                )
                return cfg, cli, info, state, info.problem, None, []
            project = await cli.config()
            containers = await cli.ps()
            return cfg, cli, info, "ready", "", project, containers

        def done(r: tuple[Any, ...]) -> None:
            if self.closed or gen != st.gen:
                return
            st.detecting = None
            st.config, st.cli, st.info, st.state, st.problem, st.project, st.containers = r
            st.rows = _dp().service_rows(st.project, st.containers)
            self._after_detect(st)

        def failed(e: BaseException) -> None:
            if self.closed or gen != st.gen:
                return
            st.detecting = None
            st.state, st.problem = "error", str(e) or type(e).__name__
            self._after_detect(st)

        st.detecting = run_async(
            self.app.runtime, self.dispatcher, job(), on_done=done, on_error=failed
        )

    def _after_detect(self, st: ProjectDockerState) -> None:
        if self._is_current(st) and self.pane.built:
            self.pane.show_project(st)
        waiting, st.waiting = st.waiting, []
        for fn in waiting:
            fn()
        if st.ready and self._is_current(st) and self.pane_shown():
            self._start_events(st)

    # == refresh (ps) ======================================================================
    def schedule_refresh(
        self, st: ProjectDockerState, delay: float = REFRESH_DEBOUNCE, *, config: bool = True
    ) -> None:
        if config:
            st.refresh_config = True
        if st.refresh_timer is not None:
            st.refresh_timer.cancel()
        st.refresh_timer = self.dispatcher.call_later(
            delay,
            lambda: self.refresh(st, config=False),  # the flag above carries the request
        )

    def refresh(self, st: ProjectDockerState | None = None, *, config: bool = True) -> None:
        """Re-read the compose config and the containers (coalesced while one runs).
        ``config=False`` (a container event: the files did not change) reuses the config
        read before, unless some earlier request asked for a new one."""
        st = st or self.current()
        if st is None or self.closed or not st.ready or st.cli is None:
            return
        st.refresh_timer = None
        if config:
            st.refresh_config = True
        if st.refreshing is not None and not st.refreshing.done():
            st.refresh_again = True
            return
        cli, gen = st.cli, st.gen
        known = st.project
        reread = st.refresh_config or known is None
        st.refresh_config = False

        async def job() -> tuple[ComposeProject, list[ContainerState]]:
            project = await cli.config() if reread or known is None else known
            return project, await cli.ps()

        def done(r: tuple[ComposeProject, list[ContainerState]]) -> None:
            if self.closed or gen != st.gen:
                return
            st.refreshing = None
            st.project, st.containers = r
            st.rows = _dp().service_rows(st.project, st.containers)
            if self._is_current(st) and self.pane.built:
                self.pane.update_rows(st)
            self._refresh_done(st)

        def failed(e: BaseException) -> None:
            if self.closed or gen != st.gen:
                return
            st.refreshing = None
            st.refresh_config = st.refresh_config or reread
            log.info("docker: refresh failed: %s", e)
            if self._is_current(st) and self.pane.built:
                self.pane.set_note(f"Refresh failed: {e}")
            self._refresh_done(st)

        st.refreshing = run_async(
            self.app.runtime, self.dispatcher, job(), on_done=done, on_error=failed
        )

    def _refresh_done(self, st: ProjectDockerState) -> None:
        if st.refresh_again:
            st.refresh_again = False
            self.refresh(st)

    # == events ============================================================================
    def _start_events(self, st: ProjectDockerState) -> None:
        if self.closed or not st.ready or st.cli is None or not bool(self.setting("live", True)):
            return
        if st.events is not None and not st.events.done():
            return
        if st.events_timer is not None:
            st.events_timer.cancel()
            st.events_timer = None
        cli, gen = st.cli, st.gen
        dispatcher = self.dispatcher
        started = self.clock()

        from untitled3000.core.docker import parse_event

        events_args = _dp().EVENTS_ARGS

        async def job() -> None:
            async for batch in cli.stream(cli.compose_args(*events_args)):
                if any(
                    (ev := parse_event(line)) is not None and ev.changes_state for line in batch
                ):
                    dispatcher.post_latest(("docker-event", id(st)), lambda: self._event(st, gen))

        def ended(_r: object = None) -> None:
            if self.closed or gen != st.gen:
                return
            st.events = None
            if not (self._is_current(st) and self.pane_shown()):
                return
            delay = st.backoff.next_delay(self.clock() - started)
            log.info("docker: events stream ended; restarting in %.0f s", delay)

            def again() -> None:
                st.events_timer = None
                if self._is_current(st) and self.pane_shown() and st.ready:
                    self._start_events(st)
                    self.refresh(st)  # what happened while it was down

            st.events_timer = self.dispatcher.call_later(delay, again)

        def failed(e: BaseException) -> None:
            log.info("docker: events stream failed: %s", e)
            ended()

        st.events = run_async(
            self.app.runtime, self.dispatcher, job(), on_done=ended, on_error=failed
        )

    def _event(self, st: ProjectDockerState, gen: int) -> None:
        if not self.closed and gen == st.gen:
            self.schedule_refresh(st, config=False)

    def _stop_events(self, st: ProjectDockerState) -> None:
        if st.events_timer is not None:
            st.events_timer.cancel()
            st.events_timer = None
        fut, st.events = st.events, None
        if fut is not None:
            fut.cancel()  # cancels the task: the stream kills its process tree

    def events_live(self) -> bool:
        st = self.current()
        return st is not None and st.events is not None and not st.events.done()

    # == operations ========================================================================
    def run_action(self, action: Action, service: str | None = None) -> None:
        """Start / stop / restart / rebuild / pull ``service`` (None = all services)."""
        self.ensure_ready(lambda st: self._run_op(st, _dp().operation(action, service)))

    def _run_op(self, st: ProjectDockerState, op: Operation) -> None:
        if st.op is not None and st.op.running:
            self.frame.set_status_message(
                f"Docker: {st.op.op.label} is still running — cancel it first"
            )
            return
        cli = st.cli
        assert cli is not None
        run = OpRun(op)
        st.op = run
        args = cli.compose_args(*op.args)
        header = f"$ docker {shlex.join(a for a in args if a not in ('--ansi', 'never'))}"
        self._output(st, ["", header] if len(st.output) else [header])
        if self._is_current(st):
            self.show_pane(True)
            if self.pane.built:
                self.pane.show_output()
                self.pane.set_busy(st)
        strip = _dp().strip_ansi
        pump = LinePump(self.dispatcher, lambda lines: self._output(st, lines), self.max_lines())
        run.pump = pump

        async def job() -> None:
            async for batch in cli.stream(args, merge_stderr=True, check=True):
                pump.push([strip(x) for x in batch])

        def finish(result: str, line: str) -> None:
            if run.result:  # cancelled already
                return
            pump.flush()
            run.result = result
            self._output(st, [line])
            if self._is_current(st) and self.pane.built:
                self.pane.set_busy(st)
            self.frame.set_status_message(f"Docker: {op.label} — {result}")
            self.refresh(st)
            # a new image: the copied container packages (LSP) may be stale
            if (
                result == "done"
                and op.action in ("rebuild", "pull")
                and self.frame.ext.has("docker_sitepackages")
            ):
                self.frame.ext.get("docker_sitepackages").image_changed(st.root)

        def failed(e: BaseException) -> None:
            code = getattr(e, "returncode", None)
            finish(
                f"failed (exit code {code})" if code is not None else f"failed: {e}",
                f"✖ {op.label} failed" + (f" (exit code {code})" if code is not None else f": {e}"),
            )

        run.future = run_async(
            self.app.runtime,
            self.dispatcher,
            job(),
            on_done=lambda _r: finish("done", f"✔ {op.label}: done"),
            on_error=failed,
        )

    def cancel_operation(self) -> bool:
        st = self.current()
        if st is None or st.op is None or not st.op.running:
            return False
        run = st.op
        if run.pump is not None:
            run.pump.flush()
        run.result = "cancelled"
        if run.future is not None:
            run.future.cancel()  # kills the process tree
        self._output(st, [f"■ {run.op.label}: cancelled"])
        if self.pane.built:
            self.pane.set_busy(st)
        self.refresh(st)
        return True

    def operation_running(self) -> bool:
        st = self.current()
        return st is not None and st.op is not None and st.op.running

    def _output(self, st: ProjectDockerState, lines: list[str]) -> None:
        if self.closed:
            return
        dropped = st.output.append(lines)
        if self._is_current(st) and self.pane.built:
            self.pane.append_output(lines, dropped)

    # == logs ==============================================================================
    def show_logs(self, service: str) -> None:
        self.ensure_ready(lambda st: self._open_log(st, service))

    def _open_log(self, st: ProjectDockerState, service: str) -> None:
        cli = st.cli
        assert cli is not None
        stream = st.logs.get(service)
        if stream is not None and stream.live:
            if self.pane.built:
                self.pane.select_log(service)
            return
        if stream is None:
            stream = LogStream(service, _new_buffer(self.max_lines()))
            st.logs[service] = stream
        else:
            stream.buffer.clear()
        stream.status = "live"
        self.show_pane(True)
        if self.pane.built:
            self.pane.open_log(stream)
        tail = int(self.setting("log_tail", 500) or 0)
        args = cli.compose_args(*_dp().logs_args(service, tail))
        strip = _dp().strip_ansi
        pump = LinePump(
            self.dispatcher, lambda lines: self._log_lines(st, stream, lines), self.max_lines()
        )

        async def job() -> None:
            async for batch in cli.stream(args, merge_stderr=True, check=True):
                pump.push([strip(x) for x in batch])

        def ended(status: str) -> None:
            if self.closed or st.logs.get(service) is not stream or stream.status != "live":
                return
            pump.flush()
            stream.status = status
            if self._is_current(st) and self.pane.built:
                self.pane.log_status(stream)

        stream.future = run_async(
            self.app.runtime,
            self.dispatcher,
            job(),
            on_done=lambda _r: ended("ended"),
            on_error=lambda e: ended(f"failed: {e}"),
        )

    def _log_lines(self, st: ProjectDockerState, stream: LogStream, lines: list[str]) -> None:
        if self.closed or st.logs.get(stream.service) is not stream:
            return
        dropped = stream.buffer.append(lines)
        if self._is_current(st) and self.pane.built:
            self.pane.append_log(stream, lines, dropped)

    def _stop_log(self, stream: LogStream, status: str) -> None:
        if stream.live:
            stream.status = status
            assert stream.future is not None
            stream.future.cancel()

    def close_log(self, service: str) -> None:
        """The log tab was closed: its stream ends."""
        st = self.current()
        stream = st.logs.pop(service, None) if st is not None else None
        if stream is not None:
            self._stop_log(stream, "closed")

    # == terminals =========================================================================
    def terminal_profile_id(self) -> str:
        return str(self.setting("terminal_profile", "compose") or "compose")

    def open_shell(self, service: str, *, folder: Path | None = None) -> None:
        """A terminal with a shell in ``service``, in the current folder's container path."""
        self._terminal({"service": service, "folder": str(folder) if folder else ""})

    def run_command(self, service: str, command: list[str], *, folder: Path | None = None) -> None:
        """A terminal running ``command`` in ``service`` (kept open after it ends)."""
        self._terminal(
            {"service": service, "command": command, "folder": str(folder) if folder else ""},
            close_on_exit="never",
        )

    def _terminal(self, options: dict[str, Any], *, close_on_exit: str | None = None) -> None:
        if not self.frame.ext.has("terminal"):
            self.frame.set_status_message("Docker: the terminal is not available")
            return
        term = self.frame.ext.get("terminal")
        term.new_terminal(self.terminal_profile_id(), close_on_exit=close_on_exit, options=options)

    async def resolve_compose(
        self, profile: Profile, root: Path | None, folder: Path, options: dict[str, Any]
    ) -> ComposeLaunch:
        """The terminal manager's resolver for ``compose`` profiles (on the loop): ask
        docker for the services and their state, pick the service, the mode and ``-w``."""
        from untitled3000.core.docker import (
            ContainerMapper,
            compose_file_present,
            read_project_docker,
        )
        from untitled3000.core.terminal_profiles import (
            ComposeLaunch,
            compose_command,
            compose_workdir,
        )
        from untitled3000.services.docker import configured_cli

        if root is None:
            raise ValueError("a compose terminal needs a project with a compose file")
        docker, mode_setting = self._snap_docker, self._snap_mode

        def read() -> tuple[dict[str, Any], ProjectDocker, bool]:
            raw, cfg = read_project_docker(root)
            return raw, cfg, compose_file_present(root, cfg, os.environ)

        raw, cfg, present = await asyncio.to_thread(read)
        if not present:
            raise ValueError(f"{display_name(root)} has no compose file (compose.yaml …)")
        cli = configured_cli(root, project=raw, docker=docker)
        project = await cli.config()
        containers = await cli.ps()
        wanted = str(options.get("service") or profile.service or cfg.service or "")
        if wanted and project.service(wanted) is None:
            raise ValueError(f"no service {wanted!r} in the compose file")
        service = _dp().default_service(project, containers, wanted)
        if service is None:
            raise ValueError("the compose file has no services")
        svc = project.service(service)
        assert svc is not None
        running = any(c.service == service and c.running for c in containers)
        mode = options.get("mode") or _dp().choose_mode(mode_setting, running)
        where = Path(str(options["folder"])) if options.get("folder") else folder
        mapper = ContainerMapper.for_service(svc, cli.place)
        workdir = compose_workdir(mapper, where, svc.working_dir)
        command = list(options.get("command") or profile.args)
        args = compose_command(
            cli.compose_args(), service, command, workdir=workdir, mode=mode, env=profile.env
        )
        if cli.place.in_wsl:
            program, prefix = "docker", []
        else:
            program, prefix = cli.docker[0], list(cli.docker[1:])
        shown = shlex.join(command) if command else ""
        title = f"{service}: {shown}" if shown else f"{service} (compose)"
        if len(title) > 40:
            title = title[:39] + "…"
        return ComposeLaunch(
            service,
            (*prefix, *args),
            program=program,
            workdir=workdir,
            mode=mode,
            title=title,
            paths=mapper,
            container_cwd=workdir or svc.working_dir,
        )

    # == container packages (ui/docker_packages) ============================================
    def packages_changed(self) -> None:
        """The container packages of the shown project changed (copy started, progress,
        done, cleared, offered): the pane's line follows."""
        if not self.closed and self.pane.built:
            self.pane.update_packages(self.current())

    def packages_line(self, st: ProjectDockerState | None) -> Any:
        """``core.docker_packages.PaneLine`` for the pane, or None (not a compose project,
        not ready, no packages provider)."""
        if st is None or not st.ready or not self.frame.ext.has("docker_sitepackages"):
            return None
        return self.frame.ext.get("docker_sitepackages").pane_line(st.root)

    def packages_action(self) -> None:
        if self.frame.ext.has("docker_sitepackages"):
            self.frame.ext.get("docker_sitepackages").pane_action(self.frame)

    # == helpers for commands ==============================================================
    def services(self) -> list[ServiceRow]:
        st = self.current()
        return list(st.rows) if st is not None else []

    def history(self, st: ProjectDockerState) -> list[str]:
        """Commands run in this project's services, newest first (this session)."""
        return list(st.history)

    def remember_command(self, st: ProjectDockerState, args: list[str]) -> None:
        text = shlex.join(args)
        if text in st.history:
            st.history.remove(text)
        st.history.insert(0, text)
        del st.history[20:]

    def current_folder(self) -> Path | None:
        """The folder of the active file when it is inside the project, else the project."""
        root = self.frame.project_root
        view = self.frame.active_view()
        path = view.buffer.path if view is not None else None
        if root is not None and path is not None:
            try:
                path.parent.relative_to(root)
                return path.parent
            except ValueError:
                pass
        return root
