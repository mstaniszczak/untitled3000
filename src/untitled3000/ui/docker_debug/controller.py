"""Debugging Python in docker compose containers, for one window (``frame.ext.get(
"docker_debug")``; docs/dev/docker.md "Debugging").

The debugger (``ui/debug/bridge.py``) hands every configuration with a ``"docker"`` block
to :meth:`DockerDebugController.prepare`: the container is started under debugpy on the
AsyncRuntime (``services/docker/debug.py``), then the bridge attaches with the
configuration minus the block, ``connect`` set to the published port. The controller also
owns what happens around the session:

* **restart** (``debug.restart`` / ``docker.restart_debug_service``) — the service is
  restarted (Django runs with ``--noreload``: new code needs a new process) and attached
  again; a one-off run is started again;
* **the end** — a one-off container is removed; a service in debug mode is run normally
  again or kept, as ``debug.docker_after_stop`` says (``ask`` by default);
* **commands** — new configurations from templates into ``.untitled/launch.json``, "run
  service in debug mode", "run service normally again".

Every docker call runs on the AsyncRuntime; results come back through the dispatcher.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import dataclasses
import logging
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from untitled3000.core.async_bridge import run_async
from untitled3000.ui.docker_debug import dialogs

if TYPE_CHECKING:
    from untitled3000.core.docker import ComposeProject
    from untitled3000.core.docker_debug import DockerDebugSpec
    from untitled3000.core.launch import LaunchConfig, LaunchFile, LaunchVariables
    from untitled3000.services.docker.debug import DebugTarget, DockerDebugRunner
    from untitled3000.ui.main_frame import MainFrame

log = logging.getLogger(__name__)

AFTER_STOP = ("ask", "restore", "keep")


@dataclasses.dataclass
class _Session:
    """A debug session whose container this controller started."""

    config: LaunchConfig  # as the user picked it (with the "docker" block)
    variables: LaunchVariables
    spec: DockerDebugSpec
    target: DebugTarget
    runner: DockerDebugRunner
    root: Path  # the project it belongs to (the window may show another one by now)


@dataclasses.dataclass
class _Service:
    """A compose service this window put into debug mode (until it runs normally again)."""

    root: str
    service: str
    runner: DockerDebugRunner


class DockerDebugController:
    def __init__(self, frame: MainFrame) -> None:
        self.frame = frame
        self.app = frame.app
        self.closed = False
        self.docker_command: tuple[str, ...] | None = None  # docker CLI prefix (tests: fake)
        self._future: concurrent.futures.Future[Any] | None = None  # a container starting
        self._session: _Session | None = None
        self._last: _Session | None = None  # the last service-mode session (restart command)
        self._services: dict[tuple[str, str], _Service] = {}
        self._restart_next = False  # the next prepare restarts the service first
        self._preferred_service = ""  # project.json "docker": {"service"} (read by _load)
        self._restarting = False  # our session ends because of a restart
        self._pending_notes: tuple[str, ...] = ()

    # == state ===============================================================================
    @property
    def bridge(self) -> Any:  # ui.debug.bridge.DebugBridge
        return self.frame.debug

    @property
    def preparing(self) -> bool:
        return self._future is not None

    def debug_services(self, root: Path | None = None) -> list[str]:
        """Services of ``root`` (default: the shown project) this window runs in debug
        mode."""
        key = str(root or self.frame.project_root or "")
        return [s.service for (r, _), s in self._services.items() if r == key]

    def context_keys(self) -> dict[str, bool]:
        return {"docker_debug_service": bool(self.debug_services())}

    def owns(self, session_name: str) -> bool:
        """The debug session ``session_name`` runs in a container started here."""
        s = self._session
        return s is not None and s.config.name == session_name and not self.preparing

    def setting(self, key: str, default: Any) -> Any:
        return self.app.settings.get(f"debug.{key}", default)

    def _runner(self, root: Path) -> DockerDebugRunner:
        from untitled3000.core.docker_debug import cache_root
        from untitled3000.services.docker import DockerCli
        from untitled3000.services.docker.debug import DockerDebugRunner

        known: DockerCli | None = None
        if self.docker_command is not None:  # tests: the fake
            cli = DockerCli(root, docker=self.docker_command)
        elif self.frame.ext.has("docker"):
            pane = self.frame.ext.get("docker")
            known = pane.cli_for(root)  # docker_path + project.json files / profiles
            cli = known if known is not None else DockerCli(root, docker=pane.docker_prefix())
        else:
            cli = DockerCli(root)
        runner = DockerDebugRunner(cli, cache_root())
        runner.needs_config = known is None  # read project.json before the first docker call
        return runner

    def _console(self) -> Any:
        return self.bridge.panes.console

    def _emit(self) -> Callable[[str], None]:
        """``emit(text)`` from the loop thread → the Debug Console."""
        console, post = self._console(), self.app.dispatcher.post

        def emit(text: str) -> None:
            post(lambda: console.info(text))

        return emit

    def _timeout(self) -> float:
        v = self.setting("docker_start_timeout_s", 120)
        return (
            float(v) if isinstance(v, int | float) and not isinstance(v, bool) and v > 0 else 120.0
        )

    # == the debugger's hooks ================================================================
    def prepare(
        self,
        config: LaunchConfig,
        variables: LaunchVariables,
        *,
        ready: Callable[[LaunchConfig], None],
        failed: Callable[[BaseException], None],
        root: Path | None = None,
    ) -> None:
        """Start the container of ``config``; ``ready(attach_config)`` once debugpy listens
        in it, ``failed(exc)`` otherwise (both on the GUI thread). ``root``: the session's
        project (default: the shown one)."""
        from untitled3000.core.docker_debug import DockerDebugError, spec_from_extra
        from untitled3000.core.launch import LaunchError, resolve

        if root is None:
            root = self.frame.project_root
        try:
            resolved = resolve(config, variables)
            spec = spec_from_extra(resolved.extra)
        except LaunchError as e:
            failed(e)
            return
        except DockerDebugError as e:
            failed(LaunchError(str(e), config=config.name))
            return
        if spec is None:
            ready(config)
            return
        if root is None:
            failed(LaunchError("debugging in a container needs the project folder open"))
            return
        if resolved.port is None:
            failed(LaunchError('needs "connect": {"port": …}', config=config.name))
            return
        console = self._console()
        notes, self._pending_notes = self._pending_notes, ()
        for note in notes:
            console.info(f"Note: {note}\n")
        restart, self._restart_next = self._restart_next, False
        runner = self._runner(root)
        emit, timeout, host_port = self._emit(), self._timeout(), resolved.port
        key, post = (str(root), spec.service), self.app.dispatcher.post

        def mark() -> None:
            self._services.setdefault(key, _Service(key[0], key[1], runner))

        def up() -> None:  # loop thread: from now on it may run in debug mode (restorable)
            post(mark)

        async def work() -> DebugTarget:
            await runner.configure()
            if restart and spec.mode == "service":
                await runner.restart_service(spec.service, emit=emit)
            return await runner.start(
                spec, host_port=host_port, emit=emit, timeout=timeout, on_up=up
            )

        fut = self.app.runtime.submit(work())
        self._future = fut

        def done(f: concurrent.futures.Future[DebugTarget]) -> None:
            self.app.dispatcher.post(
                lambda: self._prepared(f, config, variables, spec, runner, ready, failed, root)
            )

        fut.add_done_callback(done)

    def _prepared(
        self,
        f: concurrent.futures.Future[DebugTarget],
        config: LaunchConfig,
        variables: LaunchVariables,
        spec: DockerDebugSpec,
        runner: DockerDebugRunner,
        ready: Callable[[LaunchConfig], None],
        failed: Callable[[BaseException], None],
        root: Path,
    ) -> None:
        from untitled3000.core.docker_debug import without_docker
        from untitled3000.core.launch import LaunchError
        from untitled3000.services.docker.debug import ContainerExited, DebugpyMissing

        if self._future is f:
            self._future = None
        if self.closed:
            return
        exc = asyncio.CancelledError() if f.cancelled() else f.exception()
        if isinstance(exc, asyncio.CancelledError):
            failed(LaunchError("stopped while the container was starting", config=config.name))
            return
        if exc is not None:
            if isinstance(exc, ContainerExited) and exc.logs:
                self._console().error(f"--- last output of the container ---\n{exc.logs}\n")
            failed(exc)
            if isinstance(exc, DebugpyMissing) and not spec.install_debugpy:
                self.app.dispatcher.post(lambda: self._offer_install(config, variables, spec))
            return
        target = f.result()
        session = _Session(config, variables, spec, target, runner, root)
        self._session = session
        if target.mode == "service":
            self._last = session
        console = self._console()
        for note in target.notes:
            console.info(f"Note: {note}\n")
        console.info(f"debugpy listens on {target.host}:{target.port}; attaching…\n")
        ready(
            dataclasses.replace(
                config, host=target.host, port=target.port, extra=without_docker(config.extra)
            )
        )

    def _offer_install(
        self, config: LaunchConfig, variables: LaunchVariables, spec: DockerDebugSpec
    ) -> None:
        if self.closed or not dialogs.ask_install_debugpy(self.frame, spec.service):
            return
        block = dict(config.extra.get("docker") or {})
        block["installDebugpy"] = True
        again = dataclasses.replace(config, extra={**config.extra, "docker": block})
        self.bridge._launch(again, None, variables=variables)  # pyright: ignore[reportPrivateUsage]

    def cancel(self) -> None:
        """Stop a container that is still starting (the debugger's Stop)."""
        fut = self._future
        if fut is not None:
            fut.cancel()

    def restart(self) -> None:
        """``debug.restart`` of our session: detach, restart the service (or start the
        one-off again), attach again."""
        s = self._session
        if s is None:
            return
        self._restarting = True
        self.bridge.life.restart_requested()  # keep the panes
        what = s.target.service if s.spec.mode == "service" else "the one-off container"
        self._console().info(f"Restarting {what}…\n")
        self.bridge._control("restart", lambda m: m.terminate())  # pyright: ignore[reportPrivateUsage]

    def session_ended(self, name: str) -> None:
        """The debugger's session ``name`` ended (detached, or the program finished)."""
        s = self._session
        if s is None or s.config.name != name:
            return
        self._session = None
        if s.spec.mode == "run":
            self._remove(s)
        if self._restarting:
            self._restarting = False
            if s.spec.mode == "service":
                self._restart_next = True
            self.app.dispatcher.post(lambda: self._relaunch(s))
            return
        if s.spec.mode == "run":
            return
        policy = self.setting("docker_after_stop", "ask")
        service, root = s.target.service, s.root
        if policy == "restore":
            self.restore(service, root=root)
        elif policy == "keep":
            self.frame.set_status_message(
                f'"{service}" keeps running in debug mode (Docker: Run Service Normally Again)',
                timeout=8,
            )
        else:
            self.app.dispatcher.post(lambda: self._ask_restore(service, root))

    def _relaunch(self, s: _Session) -> None:
        if not self.closed:  # the session's own project, also when another one is shown
            self.bridge._launch(s.config, None, variables=s.variables, root=s.root)  # pyright: ignore[reportPrivateUsage]

    def _ask_restore(self, service: str, root: Path) -> None:
        if self.closed or service not in self.debug_services(root):
            return
        if self.bridge.alive:
            return  # debugging again already (e.g. F5 right away)
        if dialogs.ask_restore(self.frame, service):
            self.restore(service, root=root)
        else:
            self.frame.set_status_message(
                f'"{service}" keeps running in debug mode (Docker: Run Service Normally Again)',
                timeout=8,
            )

    def _remove(self, s: _Session) -> None:
        try:
            self.app.runtime.submit(s.runner.remove(s.target))
        except RuntimeError:
            log.debug("runtime stopped: one-off container %s not removed", s.target.container)

    def close(self) -> None:
        """Window closing: stop a starting container; remove a one-off one."""
        self.cancel()
        s = self._session
        if s is not None and s.spec.mode == "run":
            self._remove(s)
        self.closed = True

    # == commands ============================================================================
    def restore(self, service: str | None = None, *, root: Path | None = None) -> None:
        """Run ``service`` (default: the only one in debug mode) of ``root`` (default: the
        shown project) normally again."""
        if service is None:
            names = self.debug_services()
            if not names:
                self.frame.set_status_message("No service runs in debug mode")
                return
            if len(names) > 1:
                self._pick_service(names, self.restore, "Run normally again…")
                return
            service = names[0]
        if root is None:
            root = self.frame.project_root
        if root is None:
            return
        key = (str(root), service)
        entry = self._services.get(key)
        runner = entry.runner if entry is not None else self._runner(root)
        name = service

        def done(_: None) -> None:
            self._services.pop(key, None)
            self.frame.set_status_message(f'"{name}" runs normally again')

        async def work() -> None:
            await runner.configure()
            await runner.restore(name)

        run_async(
            self.app.runtime,
            self.app.dispatcher,
            work(),
            on_done=done,
            on_error=lambda e: self.frame.show_error(f"Docker: {e}"),
        )

    def restart_service(self) -> None:
        """Restart the debug service and attach again (``docker.restart_debug_service``)."""
        bridge = self.bridge
        if bridge.alive:
            if self.owns(bridge.sname):
                bridge.restart()
            else:
                self.frame.set_status_message("Stop the current debug session first")
            return
        s = self._last
        if s is None or str(self.frame.project_root or "") not in {k[0] for k in self._services}:
            self.frame.set_status_message(
                "No service runs in debug mode yet: use Docker: Run Service in Debug Mode"
            )
            return
        self._restart_next = True
        bridge._launch(s.config, None, variables=s.variables, root=s.root)  # pyright: ignore[reportPrivateUsage]

    def _preferred_first(self, names: list[str]) -> list[str]:
        """``names`` with the project's service (project.json, read by ``_load``) first."""
        return sorted(names, key=lambda n: n != self._preferred_service)

    def _pick_service(
        self, names: list[str], then: Callable[[str], None], placeholder: str
    ) -> None:
        from untitled3000.ui.palette import QuickItem

        items = [QuickItem(n, "", n) for n in names]
        post = self.app.dispatcher.post
        self.frame.quick_panel().show(
            items, lambda it: post(lambda: then(it.payload)), placeholder=placeholder
        )

    def _load(
        self,
        then: Callable[[ComposeProject, LaunchFile], None],
    ) -> None:
        """The compose project and launch.json of the shown project (off the GUI thread)."""
        root = self.frame.project_root
        if root is None:
            self.frame.show_error("Open the project folder first")
            return
        runner = self._runner(root)
        trusted = self.app.trust.is_trusted(root)  # language packs' templates hooks

        async def work() -> tuple[ComposeProject, LaunchFile]:
            from untitled3000.core.launch import load_launch_file
            from untitled3000.core.project import Project
            from untitled3000.services.dap import DebugManager

            def launch() -> LaunchFile:
                from untitled3000.core.docker import project_docker

                project = Project.open(root)
                # project.json "docker": {"service": …} comes first in the pickers
                self._preferred_service = project_docker(project.config.raw).service
                return load_launch_file(
                    project.launch_path,
                    root=root,
                    known_types=DebugManager.known_types(),
                    trusted=trusted,
                )

            lf = await asyncio.to_thread(launch)
            await runner.configure()
            return await runner.cli.config(), lf

        run_async(
            self.app.runtime,
            self.app.dispatcher,
            work(),
            on_done=lambda r: then(r[0], r[1]),
            on_error=lambda e: self.frame.show_error(f"Docker: {e}"),
        )

    def debug_service(self, service: str | None = None) -> None:
        """Pick a Docker configuration (service mode) of launch.json or a service and run it
        in debug mode, then attach."""
        if self.bridge.alive:
            self.frame.set_status_message("A debug session is running: stop it first")
            return

        def loaded(project: ComposeProject, lf: LaunchFile) -> None:
            from untitled3000.ui.palette import QuickItem

            configs = [c for c in lf.configs if _docker_mode(c) == "service"]
            if service is not None:
                self._debug_own_command(project, lf, service)
                return
            items = [QuickItem(c.name, c.summary(), ("config", c.name)) for c in configs]
            items += [
                QuickItem(
                    f"{s.name}: its own command under debugpy",
                    " ".join(s.command) or "(the image's command)",
                    ("service", s.name),
                )
                for s in sorted(project.services, key=lambda s: s.name != self._preferred_service)
            ]
            if not items:
                self.frame.set_status_message("The compose project has no services")
                return
            post = self.app.dispatcher.post

            def chosen(it: QuickItem) -> None:
                kind, name = it.payload
                if kind == "config":
                    post(lambda: self.bridge.start(name=name))
                else:
                    post(lambda: self._debug_own_command(project, lf, name))

            self.frame.quick_panel().show(
                items, chosen, placeholder="Run in debug mode and attach…"
            )

        self._load(loaded)

    def _debug_own_command(self, project: ComposeProject, lf: LaunchFile, name: str) -> None:
        from untitled3000.core.docker import docker_place
        from untitled3000.core.docker_debug import DockerDebugError, new_entry, template
        from untitled3000.core.launch import config_from_json

        root = self.frame.project_root
        svc = project.service(name)
        if root is None or svc is None:
            self.frame.show_error(f'Docker: no service "{name}"')
            return
        try:
            entry = new_entry(
                template("service"),
                svc,
                docker_place(root),
                str(root),
                existing_names=[c.name for c in lf.configs],
                port=self._port(),
            )
        except DockerDebugError as e:
            self.frame.show_error(
                f"Docker: {e} (Docker: New Debug Configuration… has Django / pytest / script "
                "templates)"
            )
            return
        config = config_from_json(entry.config, known_types=("python",))
        self._pending_notes = entry.notes
        self.bridge._launch(config, None)  # pyright: ignore[reportPrivateUsage]

    def _port(self) -> int:
        from untitled3000.core.docker_debug import DEBUGPY_PORT

        v = self.setting("docker_port", DEBUGPY_PORT)
        return (
            v if isinstance(v, int) and not isinstance(v, bool) and 0 < v < 65535 else DEBUGPY_PORT
        )

    def new_config(self, template_id: str | None = None, service: str | None = None) -> None:
        """Pick a template (and a service); add the configuration to launch.json."""
        from untitled3000.core.docker_debug import TEMPLATES
        from untitled3000.ui.palette import QuickItem

        if self.frame.project_root is None:
            self.frame.show_error("Open the project folder first")
            return
        if template_id is None:
            post = self.app.dispatcher.post
            items = [QuickItem(t.label, t.detail, t.id) for t in TEMPLATES]
            self.frame.quick_panel().show(
                items,
                lambda it: post(lambda: self.new_config(it.payload, service)),
                placeholder="New Docker debug configuration…",
            )
            return
        view = self.frame.active_view()
        script = view.buffer.path if view is not None else None

        def loaded(project: ComposeProject, lf: LaunchFile) -> None:
            names = project.service_names
            if not names:
                self.frame.set_status_message("The compose project has no services")
                return
            if service is None and len(names) > 1:
                self._pick_service(
                    self._preferred_first(names),
                    lambda s: self._add_config(project, lf, template_id, s, script),
                    "Which service?",
                )
                return
            self._add_config(project, lf, template_id, service or names[0], script)

        self._load(loaded)

    def _add_config(
        self,
        project: ComposeProject,
        lf: LaunchFile,
        template_id: str,
        service: str,
        script: Path | None,
    ) -> None:
        from untitled3000.core.docker import docker_place
        from untitled3000.core.docker_debug import DockerDebugError, new_entry, template

        root = self.frame.project_root
        svc = project.service(service)
        if root is None or svc is None:
            self.frame.show_error(f'Docker: no service "{service}"')
            return
        try:
            entry = new_entry(
                template(template_id),
                svc,
                docker_place(root),
                str(root),
                existing_names=[c.name for c in lf.configs],
                port=self._port(),
                script_file=str(script) if script is not None else None,
            )
        except DockerDebugError as e:
            self.frame.show_error(f"Docker: {e}")
            return
        path = Path(lf.path) if lf.path else root / ".untitled" / "launch.json"
        name = str(entry.config["name"])
        trusted = self.app.trust.is_trusted(root)

        async def work() -> tuple[int, int]:
            return await asyncio.to_thread(_append_entry, path, root, entry, trusted)

        def done(pos: tuple[int, int]) -> None:
            self.frame.set_status_message(f'Added "{name}" to .untitled/launch.json', timeout=8)
            self.bridge.open_at_char(path, pos[0], pos[1])
            if entry.notes:
                dialogs.show_notes(self.frame, f'"{name}" was added to launch.json.', entry.notes)

        run_async(
            self.app.runtime,
            self.app.dispatcher,
            work(),
            on_done=done,
            on_error=lambda e: self.frame.show_error(f"Cannot add the configuration: {e}"),
        )


def _docker_mode(config: LaunchConfig) -> str | None:
    block = config.extra.get("docker")
    if not isinstance(block, dict):
        return None
    mode = block.get("mode", "service")
    return mode if isinstance(mode, str) else None


def _append_entry(path: Path, root: Path, entry: Any, trusted: bool = False) -> tuple[int, int]:
    """Add ``entry`` to launch.json (created from the starter text when missing; ``trusted``:
    the folder's trust, for the language packs' templates hooks); the 0-based (line,
    column) where it starts. Blocking."""
    from untitled3000.core.docker_debug import entry_jsonc
    from untitled3000.core.jsonc_edit import append_to_list
    from untitled3000.core.launch import starter_text

    try:
        text = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        text = starter_text(root, trusted=trusted)
    new, offset = append_to_list(text, ["configurations"], [entry_jsonc(entry)])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(new.encode("utf-8"))
    name_at = new.find('"name"', offset)  # the caret goes on the new entry's name
    offset = name_at if name_at >= 0 else offset
    line = new.count("\n", 0, offset)
    col = offset - (new.rfind("\n", 0, offset) + 1)
    return line, col
