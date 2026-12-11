"""The Docker :class:`~untitled3000.services.review.coverage_run.Target`: the tests of a
project whose Python is in a container run under coverage there (``review.run_coverage``).

**Which container** is decided as *Docker: Run Tests in Container* does (same functions):
``docker.service`` of project.json, else the only / first running service (``default_service``);
the mode ``docker.run_mode`` (``choose_mode``): ``exec`` into the service's running container
(by its id), else ``compose run --rm`` of a one-off container. The command is the project.json
``"docker": {"test_command"}`` (else the setting ``docker.test_command``) turned into a coverage
command by ``core/review/coverage_command``.

**Where the files are**: the working folder is the project's folder inside the container
(``ContainerMapper.to_container``), ``COVERAGE_FILE`` and the report are written to
``.untitled/local/coverage`` through the same bind mount, so ``coverage json`` (run in the
project's folder) names the files relative to the project, which is what the reader matches
exactly. No bind mount that covers the project (and so that folder), or a read-only one, is a
message. Never installs or starts anything: ``compose run`` of a one-off container is the only
exception (Compose itself builds or pulls an image that is missing), and it does not start the
service's dependencies (``--no-deps``).

**Cancel**: killing ``docker exec`` leaves the tests running in the container. In ``exec`` mode
each step starts through a small launcher (``coverage_command.LAUNCHER``) that makes its own
process group and leaves its id at a file whose name only this run knows;
:meth:`DockerTarget.terminate` ends that group with a second ``docker exec`` (nothing is ever
killed by a name or a pattern). A one-off container has a name of ours (``u3k-cov-<token>-<n>``)
and ``docker rm -f`` ends it. wx-free.
"""

from __future__ import annotations

import asyncio
import logging
import os
import posixpath
import secrets
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from untitled3000.core import project_state
from untitled3000.core.docker import BindMount, ContainerMapper, ContainerState, project_docker
from untitled3000.core.docker_pane import choose_mode, default_service, parse_command
from untitled3000.core.review import coverage_command as cc
from untitled3000.core.terminal_profiles import compose_command
from untitled3000.services.docker import DockerCli, DockerError, configured_cli
from untitled3000.services.review.coverage_run import SUBDIR, CoverageError, PlainTarget

log = logging.getLogger(__name__)

#: how long the kill of the tests may take (each docker command)
KILL_TIMEOUT = 15.0
PID_DIR = "/tmp"  # inside the container


@dataclass(frozen=True, slots=True)
class DockerSettings:
    """The window's Docker settings (read on the GUI thread, used on the loop)."""

    docker: Sequence[str] | None = None  # the docker command prefix (None = the setting / PATH)
    docker_path: str = ""  # setting docker.docker_path
    run_mode: str = "auto"  # setting docker.run_mode
    test_command: str = "pytest"  # setting docker.test_command


class DockerTarget(PlainTarget):
    """The project's Python inside a container (see the module docstring)."""

    def __init__(
        self,
        cli: DockerCli,
        *,
        service: str,
        mode: Literal["exec", "run"],
        container: str,
        workdir: str,
        mapper: ContainerMapper,
        command: cc.CoverageCommand,
        token: str | None = None,
    ) -> None:
        self.cli = cli
        self.service = service
        self.mode = mode
        self.container = container  # the id of the running container (exec mode)
        self.workdir = workdir
        self.mapper = mapper
        self.command = command
        self.token = token or secrets.token_hex(6)
        self._step = 0
        self._pidfile = ""
        self._name = ""

    @property
    def python(self) -> str:
        return self.command.python

    @property
    def needs_pytest(self) -> bool:
        return self.command.pytest

    @property
    def where(self) -> str:
        how = (
            "running container"
            if self.mode == "exec"
            else "a new container, without the services it depends on"
        )
        return f"Docker {self.service} ({how}): {self.python}, in {self.workdir}"

    @property
    def cwd(self) -> str | None:
        return self.cli.argv(["version"])[1]

    def tests_args(self, extra: Sequence[str]) -> list[str]:
        # the extra arguments are part of ``command`` (resolved with them): pytest only
        return list(self.command.args)

    def install_hint(self, modules: Sequence[str]) -> str:
        return (
            f"add {' and '.join(modules)} to the image (its Dockerfile / requirements), "
            "then rebuild it"
        )

    def path(self, host: Path) -> str:
        inside = self.mapper.to_container(host)
        if inside is None:
            raise CoverageError(
                f"{host} is not inside a bind mount of the service {self.service!r}"
            )
        return inside

    def launch(
        self, args: Sequence[str], env: Mapping[str, str]
    ) -> tuple[list[str], dict[str, str]]:
        self._step += 1
        if self.mode == "exec":
            self._pidfile = f"{PID_DIR}/u3k-cov-{self.token}-{self._step}.pid"
            inner = cc.launch_args(self.python, self._pidfile, args)
            head = ["exec", "-w", self.workdir]  # no -T: that is compose's; no TTY is the default
            for k, v in env.items():
                head += ["-e", f"{k}={v}"]
            argv, _cwd = self.cli.argv([*head, self.container, *inner])
        else:
            self._name = f"u3k-cov-{self.token}-{self._step}"
            run = compose_command(
                self.cli.compose_args(),
                self.service,
                [self.python, *args],
                workdir=self.workdir,
                mode="run",
                env=env,
                no_tty=True,
                name=self._name,
                no_deps=True,
            )
            argv, _cwd = self.cli.argv(run)
        penv = self.cli.process_env()
        return argv, ({**os.environ} if penv is None else penv)

    def start_failed(self, rc: int) -> str | None:
        if rc in (125, 126, 127):  # docker's own: could not start / not executable / not found
            return (
                f"docker could not run {self.python} in the container (exit code {rc}): is Python "
                "installed in the image, and is the container fine? "
                "Try the same command with Docker: Run Tests in Container."
            )
        return None

    async def terminate(self) -> None:
        """End what the last step started inside the container. Never raises."""
        try:
            if self.mode == "exec":
                if self._pidfile:
                    await self.cli.run(
                        ["exec", self.container, *cc.kill_args(self.python, self._pidfile)],
                        timeout=KILL_TIMEOUT,
                        check=False,
                    )
            elif self._name:
                await self.cli.run(["rm", "-f", self._name], timeout=KILL_TIMEOUT, check=False)
        except DockerError, OSError:
            log.warning("coverage: could not end the tests inside the container", exc_info=True)


def _only(items: Sequence[ContainerState], service: str, running: bool) -> list[ContainerState]:
    found = [c for c in items if c.service == service and c.running == running]
    return sorted(found, key=lambda c: c.name)


async def resolve_docker_target(
    root: Path,
    extra_args: Sequence[str],
    settings: DockerSettings,
    *,
    token: str | None = None,
) -> DockerTarget:
    """The :class:`DockerTarget` of the project at ``root`` (asks the docker CLI: on the loop).
    :class:`CoverageError` with a readable message for anything that makes a run impossible."""
    from untitled3000.services.plugin_backend_transports import read_project

    raw = await asyncio.to_thread(read_project, root)
    cfg = project_docker(raw)
    text = cfg.test_command or settings.test_command or "pytest"
    try:
        command = cc.coverage_args(parse_command(text), extra_args)
    except (cc.UnsupportedCommand, ValueError) as e:
        raise CoverageError(f"Docker test command ({text}): {e}") from e
    cli = configured_cli(
        root, project=raw, docker=settings.docker, docker_path=settings.docker_path
    )
    try:
        project = await cli.config()
        containers = await cli.ps()
    except DockerError as e:
        raise CoverageError(f"Docker does not answer: {e}") from e
    if cfg.service and project.service(cfg.service) is None:
        raise CoverageError(f"No service {cfg.service!r} in the compose file")
    service = default_service(project, containers, cfg.service)
    svc = project.service(service) if service else None
    if service is None or svc is None:
        raise CoverageError("The compose file has no services")
    running = _only(containers, service, True)
    mode = choose_mode(settings.run_mode, bool(running))
    if mode == "exec" and not running:
        raise CoverageError(
            f'The service {service!r} is not running and docker.run_mode is "exec": start it '
            '(Docker pane) or set docker.run_mode to "auto".'
        )
    mapper = ContainerMapper.for_service(svc, cli.place)
    workdir = mapper.to_container(root)
    if workdir is None:
        raise CoverageError(
            f"No bind mount of the service {service!r} covers the project folder, so the "
            "coverage report cannot reach this machine. Mount the project into the container "
            "(volumes: - .:/app) or run coverage yourself inside it."
        )
    out = project_state.local_dir(root) / SUBDIR
    out_inside = mapper.to_container(out)
    if out_inside is None:
        raise CoverageError(
            f"No bind mount of the service {service!r} covers {out}, where the coverage report "
            "is kept (it is outside the project's mount)."
        )
    for inside in (workdir, out_inside):
        bind = _bind_of(svc.binds, inside)
        if bind is not None and bind.read_only:
            raise CoverageError(
                f"The bind mount of {bind.target} in the service {service!r} is read-only: the "
                "coverage data cannot be written to .untitled/local/coverage."
            )
    first = running[0] if running else None
    container = (first.container_id or first.name) if first is not None else ""
    return DockerTarget(
        cli,
        service=service,
        mode=mode,
        container=container,
        workdir=workdir,
        mapper=mapper,
        command=command,
        token=token,
    )


def _bind_of(binds: Sequence[BindMount], inside: str) -> BindMount | None:
    """The bind mount (the most specific one) that holds the container path ``inside``."""
    best: BindMount | None = None
    path = posixpath.normpath(inside)
    for b in binds:
        t = posixpath.normpath(b.target)
        if (path == t or path.startswith(t.rstrip("/") + "/")) and (
            best is None or len(t) > len(posixpath.normpath(best.target))
        ):
            best = b
    return best
