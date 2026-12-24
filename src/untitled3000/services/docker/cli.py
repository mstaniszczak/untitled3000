"""The docker CLI for one project (no wx; run on the AsyncRuntime).

:class:`DockerCli` runs ``docker …`` / ``docker compose …`` **where the project lives**
(:func:`~untitled3000.core.docker.docker_place`): on the host for Windows / Linux / macOS
projects, inside the distribution for a project inside WSL. Everything else in Docker
support (pane, debugging, terminal profile, LSP cache) goes through it, so placement,
timeouts and error texts are the same everywhere.

* :meth:`DockerCli.detect` — is a docker CLI there, does the engine answer, which Compose.
* :meth:`DockerCli.run` / :meth:`DockerCli.compose` — run to completion (raises
  :class:`DockerError` with the CLI's message on a non-zero exit unless ``check=False``).
* :meth:`DockerCli.config` / :meth:`DockerCli.ps` — parsed compose config / containers.
* :meth:`DockerCli.stream` — a long-running command (``logs -f``, ``events``, ``build``)
  as batches of decoded lines (``merge_stderr`` for compose's progress output, ``check``
  for the exit code); leaving the ``async for`` (or cancelling) kills the tree.
* :meth:`DockerCli.for_project` — with the project.json ``"docker"`` compose files and
  profiles.
* :meth:`DockerCli.stream_bytes` — the same for binary output (``cp <ctr>:<path> -`` = a tar
  archive on stdout), raw chunks.

Never starts, stops or changes anything by itself — callers decide.
"""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import AsyncGenerator, AsyncIterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from untitled3000.core import programs
from untitled3000.core.docker import (
    ComposeOptions,
    ComposeProject,
    ContainerState,
    DockerPlace,
    ProjectDocker,
    compose_options,
    docker_argv,
    docker_place,
    parse_compose_config,
    parse_ps,
)
from untitled3000.services import process
from untitled3000.services.cli import CliNotFound, CliRunner, CliStartError, CliTimeout, Launch
from untitled3000.services.wsl import find_wsl

DEFAULT_TIMEOUT = 30.0
DETECT_TIMEOUT = 15.0


class DockerError(RuntimeError):
    """A docker command failed; ``str(e)`` is a one-line, user-presentable reason."""

    def __init__(self, message: str, *, returncode: int | None = None, stderr: str = "") -> None:
        super().__init__(message)
        self.returncode = returncode
        self.stderr = stderr


@dataclass(frozen=True, slots=True)
class DockerInfo:
    cli: bool  # a docker CLI was found where the project lives
    engine: bool = False  # the engine answered (`docker version` has a Server part)
    client_version: str = ""
    server_version: str = ""
    compose_version: str = ""  # "" = no Compose v2 plugin
    problem: str = ""  # why not usable (for the pane / status), "" when fine

    @property
    def ok(self) -> bool:
        return self.cli and self.engine and bool(self.compose_version)


def docker_command(docker_path: str | None) -> list[str] | None:
    """The setting ``docker.docker_path`` → the host docker command (``None`` = ``docker``
    on PATH). Projects inside WSL always use the distribution's docker."""
    path = (docker_path or "").strip()
    return [path] if path else None


def configured_cli(
    root: str | os.PathLike[str],
    *,
    docker_path: str | None = "",
    project: Mapping[str, Any] | None = None,
    docker: Sequence[str] | None = None,
    env: Mapping[str, str] | None = None,
) -> DockerCli:
    """The :class:`DockerCli` every Docker feature should use for a project: the
    ``.untitled/project.json`` ``"docker"`` object (``project``: ``ProjectConfig.raw`` —
    compose files, profiles) and the setting ``docker.docker_path``; ``docker`` (a command
    prefix, the fake in tests) wins over the setting."""
    from untitled3000.core.docker import project_docker

    cmd = list(docker) if docker is not None else docker_command(docker_path)
    return DockerCli.for_project(root, project_docker(project), docker=cmd, env=env)


def read_project_docker(root: str | os.PathLike[str]) -> ProjectDocker:
    """The ``"docker"`` object of ``<root>/.untitled/project.json`` (blocking: a file read;
    missing / broken file → defaults)."""
    from pathlib import Path

    from untitled3000.core.docker import project_docker
    from untitled3000.core.project import CONFIG_DIR, CONFIG_FILE, load_project_config

    cfg, _err = load_project_config(Path(root) / CONFIG_DIR / CONFIG_FILE)
    return project_docker(cfg.raw)


async def project_cli(
    root: str | os.PathLike[str],
    *,
    docker: Sequence[str] | None = None,
    env: Mapping[str, str] | None = None,
) -> DockerCli:
    """A :class:`DockerCli` with the project.json as it is on disk now (read in a thread)."""
    config = await asyncio.to_thread(read_project_docker, root)
    return DockerCli.for_project(root, config, docker=docker, env=env)


async def _merged(*streams: asyncio.StreamReader) -> AsyncIterator[list[bytes]]:
    """Line batches of several streams in arrival order, until all of them ended."""
    # unbounded: the sentinel must never wait for a consumer that is gone
    queue: asyncio.Queue[list[bytes] | None] = asyncio.Queue()

    async def pump(stream: asyncio.StreamReader) -> None:
        try:
            async for batch in process.iter_lines(stream):
                queue.put_nowait(batch)
        finally:
            queue.put_nowait(None)

    tasks = [asyncio.create_task(pump(s)) for s in streams]
    try:
        open_streams = len(tasks)
        while open_streams:
            batch = await queue.get()
            if batch is None:
                open_streams -= 1
            elif batch:
                yield batch
    finally:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


# compose's global options that take a value (``-f x.yml``): skipped to find the command
_COMPOSE_VALUE_OPTIONS = frozenset(
    {
        "-f",
        "--file",
        "-p",
        "--project-name",
        "--project-directory",
        "--env-file",
        "--profile",
        "--ansi",
        "--progress",
        "--parallel",
    }
)


def command_label(args: Sequence[str]) -> str:
    """``docker compose up`` for ``["compose", "-f", "x.yml", "-p", "p", "up", "-d"]``, else
    ``docker`` + the first two arguments: the command that failed, without its options (an error
    used to read "docker compose -f failed")."""
    if not args:
        return "docker"
    if args[0] != "compose":
        return "docker " + " ".join(args[:2])
    i = 1
    while i < len(args):
        a = args[i]
        if not a.startswith("-"):
            return f"docker compose {a}"
        i += 2 if a in _COMPOSE_VALUE_OPTIONS else 1
    return "docker compose"


def _first_line(text: str) -> str:
    for line in text.splitlines():
        line = line.strip()
        if line:
            return line[:300]
    return ""


class DockerCli:
    """docker for the project at ``root`` (``env``: extra environment for every command)."""

    def __init__(
        self,
        root: str | os.PathLike[str],
        *,
        docker: Sequence[str] | None = None,
        env: Mapping[str, str] | None = None,
        compose_files: Sequence[str] = (),
        profiles: Sequence[str] = (),
        options: ComposeOptions | None = None,
    ) -> None:
        self.root = os.fspath(root)
        self._cli = CliRunner()  # no command log for docker
        self.place: DockerPlace = docker_place(root)
        self.docker: tuple[str, ...] = tuple(docker or ("docker",))
        self.env = dict(env or {})
        #: -f files, --project-directory, --env-file, -p, --profile (CLI spelling)
        self.options = options or ComposeOptions(tuple(compose_files), profiles=tuple(profiles))

    @property
    def compose_files(self) -> tuple[str, ...]:
        """The ``-f`` files (empty = compose's own discovery in the project folder)."""
        return self.options.files

    @property
    def profiles(self) -> tuple[str, ...]:
        return self.options.profiles

    def with_compose_files(self, files: Sequence[str]) -> DockerCli:
        """The same CLI with other ``-f`` files (the debug override added); every other
        option (project directory, env files, project name, profiles) is kept."""
        return DockerCli(
            self.root, docker=self.docker, env=self.env, options=self.options.with_files(files)
        )

    @classmethod
    def for_project(
        cls,
        root: str | os.PathLike[str],
        config: ProjectDocker | None = None,
        *,
        docker: Sequence[str] | None = None,
        env: Mapping[str, str] | None = None,
    ) -> DockerCli:
        """The CLI for a project with its ``.untitled/project.json`` ``"docker"`` options
        (:func:`~untitled3000.core.docker.project_docker`: compose files — also outside the
        project —, project directory, env files, project name, profiles), resolved for
        where docker runs (:func:`~untitled3000.core.docker.compose_options`)."""
        cfg = config or ProjectDocker()
        return cls(root, docker=docker, env=env, options=compose_options(cfg, docker_place(root)))

    # -- argv ------------------------------------------------------------------------------
    def compose_args(self, *args: str) -> list[str]:
        """``compose [-f …] [--project-directory …] [--env-file …] [-p …] [--profile …]
        <args>`` (``-f`` only when files are configured — otherwise compose picks
        ``compose.yaml`` / ``docker-compose.yml`` itself)."""
        return ["compose", *self.options.args(), *args]

    def argv(self, args: Sequence[str]) -> tuple[list[str], str | None]:
        """``(argv, cwd)`` for ``docker <args>`` at this project's place."""
        wsl_exe = (find_wsl() or "wsl.exe") if self.place.in_wsl else "wsl.exe"
        env = self.env if self.place.in_wsl else None
        return docker_argv(self.place, args, docker=self.docker, wsl_exe=wsl_exe, env=env)

    def _env(self) -> dict[str, str] | None:
        if self.place.in_wsl or not self.env:
            return None
        return {**os.environ, **self.env}

    def process_env(self) -> dict[str, str] | None:
        """The environment of a process that runs :meth:`argv` (``None`` = inherit)."""
        return self._env()

    # -- running ---------------------------------------------------------------------------
    async def run(
        self,
        args: Sequence[str],
        *,
        timeout: float | None = DEFAULT_TIMEOUT,
        input: bytes | None = None,
        check: bool = True,
    ) -> process.CompletedProcess:
        argv, cwd = self.argv(args)
        if not self.place.in_wsl and programs.which(argv[0]) is None:
            raise DockerError("docker not found — is Docker installed?")
        launch = Launch(argv, cwd, self._env(), cwd or self.root)
        try:
            res = await self._cli.run(launch, input=input, timeout=timeout)
        except CliTimeout:
            raise DockerError(f"{command_label(args)} timed out") from None
        except (CliNotFound, CliStartError) as e:
            raise DockerError(f"docker could not start: {e.cause}") from None
        out = process.CompletedProcess(tuple(argv), res.returncode, res.stdout, res.stderr)
        if check and out.returncode != 0:
            err = out.stderr.decode("utf-8", "replace")
            reason = _first_line(err) or _first_line(out.stdout.decode("utf-8", "replace"))
            raise DockerError(
                f"{command_label(args)} failed: {reason or f'exit code {out.returncode}'}",
                returncode=out.returncode,
                stderr=err,
            )
        return out

    async def compose(
        self, *args: str, timeout: float | None = DEFAULT_TIMEOUT, check: bool = True
    ) -> process.CompletedProcess:
        return await self.run(self.compose_args(*args), timeout=timeout, check=check)

    async def stream(
        self, args: Sequence[str], *, merge_stderr: bool = False, check: bool = False
    ) -> AsyncIterator[list[str]]:
        """Batches of output lines of a long-running command; leaving the ``async for``
        (or cancelling) kills the process tree.

        ``merge_stderr`` also yields stderr lines, interleaved per batch as they arrive —
        compose prints its progress (``up``, ``build``, ``pull``, ``stop``) there. ``check``
        raises :class:`DockerError` (with ``returncode``) when the command ends with a
        non-zero exit code; a CLI that cannot start raises :class:`DockerError` either way.
        """
        argv, cwd = self.argv(args)
        if not self.place.in_wsl and programs.which(argv[0]) is None:
            raise DockerError("docker not found — is Docker installed?")
        try:
            running = process.running(argv, cwd=cwd, env=self._env(), stderr=merge_stderr)
            async with running as proc:
                assert proc.stdout is not None
                if not merge_stderr:
                    async for batch in process.iter_lines(proc.stdout):
                        yield [b.decode("utf-8", "replace") for b in batch]
                else:
                    assert proc.stderr is not None
                    async for batch in _merged(proc.stdout, proc.stderr):
                        yield [b.decode("utf-8", "replace") for b in batch]
                rc = await proc.wait()
        except OSError as e:
            raise DockerError(f"docker could not start: {e}") from None
        if check and rc != 0:
            raise DockerError(f"{command_label(args)} failed: exit code {rc}", returncode=rc)

    async def stream_bytes(
        self, args: Sequence[str], *, chunk_size: int = 1 << 16
    ) -> AsyncGenerator[bytes]:
        """Raw stdout chunks of ``docker <args>`` (binary: ``cp <ctr>:<path> -`` writes a tar
        archive), stderr collected on the side. After the last chunk a non-zero exit raises
        :class:`DockerError` with the CLI's first stderr line. Leaving the ``async for``
        early (or cancelling) kills the process tree."""
        argv, cwd = self.argv(args)
        if not self.place.in_wsl and programs.which(argv[0]) is None:
            raise DockerError("docker not found — is Docker installed?")
        try:
            async with process.running(argv, cwd=cwd, env=self._env()) as proc:
                assert proc.stdout is not None and proc.stderr is not None
                err_task = asyncio.ensure_future(proc.stderr.read())  # never let it fill up
                try:
                    while True:
                        chunk = await proc.stdout.read(chunk_size)
                        if not chunk:
                            break
                        yield chunk
                    err = (await err_task).decode("utf-8", "replace")
                    rc = await proc.wait()
                finally:
                    err_task.cancel()
        except OSError as e:
            raise DockerError(f"docker could not start: {e}") from None
        if rc != 0:
            reason = _first_line(err) or f"exit code {rc}"
            raise DockerError(f"{command_label(args)} failed: {reason}", returncode=rc, stderr=err)

    # -- queries ---------------------------------------------------------------------------
    async def detect(self) -> DockerInfo:
        """CLI present? engine running? Compose v2? Never raises."""
        try:
            out = await self.run(
                ["version", "--format", "json"], timeout=DETECT_TIMEOUT, check=False
            )
        except DockerError as e:
            return DockerInfo(cli=False, problem=str(e))
        client = server = ""
        try:
            data = json.loads(out.stdout or b"{}")
            client = str((data.get("Client") or {}).get("Version") or "")
            server = str((data.get("Server") or {}).get("Version") or "")
        except ValueError, AttributeError, TypeError, RecursionError:
            pass  # not the JSON shape docker prints: treated like no version
        if not client and out.returncode == 127:
            where = f" in WSL ({self.place.distro})" if self.place.in_wsl else ""
            return DockerInfo(cli=False, problem=f"docker not found{where}")
        if not server:
            reason = _first_line(out.stderr.decode("utf-8", "replace"))
            return DockerInfo(
                cli=True,
                client_version=client,
                problem=reason or "the Docker engine is not running",
            )
        try:
            comp = await self.run(
                ["compose", "version", "--short"], timeout=DETECT_TIMEOUT, check=False
            )
        except DockerError as e:
            return DockerInfo(True, True, client, server, problem=str(e))
        compose = comp.stdout.decode("utf-8", "replace").strip() if comp.returncode == 0 else ""
        return DockerInfo(
            True, True, client, server, compose, "" if compose else "docker compose (v2) is missing"
        )

    async def config(self) -> ComposeProject:
        out = await self.compose("config", "--format", "json")
        return parse_compose_config(out.stdout)

    async def ps(self) -> list[ContainerState]:
        out = await self.compose("ps", "--all", "--format", "json")
        return parse_ps(out.stdout)
