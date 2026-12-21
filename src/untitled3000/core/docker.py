r"""Docker / docker compose: the pure part (no wx, no subprocesses).

Everything Docker-related goes through the ``docker`` CLI (``services/docker``); this module
parses what it prints and decides *where* it runs and how paths map:

* :func:`parse_compose_config` — ``docker compose config --format json`` → a
  :class:`ComposeProject` (services, bind mounts, published ports, working dir, command).
* :func:`parse_ps` — ``docker compose ps --all --format json`` (one JSON object per line in
  Compose v2.21+, a JSON array in older versions) → :class:`ContainerState` list.
* :class:`ContainerMapper` — editor path ↔ path inside a service's container, from the
  service's **bind mounts** (named volumes and code baked into the image have no host side).
  It is composed with the WSL :class:`~untitled3000.core.claude_target.PathMapper`: for a
  project inside WSL the compose ``source`` paths are Linux paths (``/home/me/proj``) and the
  editor's paths are UNC paths (``\\wsl.localhost\Ubuntu\home\me\proj``).
  :meth:`ContainerMapper.path_mappings` gives debugpy's ``pathMappings``.
* :func:`parse_event` — one line of ``docker compose events --json`` → :class:`ComposeEvent`
  (``changes_state``: re-query ``ps``).
* :func:`project_docker` — the ``"docker"`` object of ``.untitled/project.json`` (default
  service, compose files, profiles, test command); :func:`compose_file_present`.
* :class:`DockerPlace` / :func:`docker_place` / :func:`docker_argv` — where the CLI runs:
  on the host (Windows, Linux, macOS) or, for a project inside WSL, inside that
  distribution (``wsl.exe -d <distro> … docker …``, like git / glab), so relative paths,
  contexts and the user's ``docker`` group are right.

Measured shapes (Docker Desktop 28.4, Compose v2.39): a bind mount's ``source`` is an
absolute host path — ``C:\…`` on Windows, ``/…`` inside WSL / on Linux / macOS; ``ports``
entries carry ``target`` (int), ``published`` (str), ``protocol`` and an optional ``host_ip``;
``command`` is a list (or null).
"""

from __future__ import annotations

import json
import os
import posixpath
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from untitled3000.core.paths import (
    PathMapper,
    PathNotMappable,
    is_windows_path,
    rel_under,
    safe_join,
    wsl_parts,
)
from untitled3000.core.wsl import wsl_command

COMPOSE_FILES = ("compose.yaml", "compose.yml", "docker-compose.yaml", "docker-compose.yml")
_SERVICE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")


def valid_service_name(name: str) -> bool:
    """A compose service name (``[a-zA-Z0-9][a-zA-Z0-9_.-]*``). Service names are put on
    docker command lines where options are parsed (``up -d <service>``, ``exec <service>``):
    one starting with ``-`` would be read as an option, so such names are never used."""
    return _SERVICE_NAME.fullmatch(name) is not None


class ComposeError(ValueError):
    """Output of the docker CLI that could not be understood."""


@dataclass(frozen=True, slots=True)
class BindMount:
    source: str  # the host path as compose reports it (Windows path, or a Linux path in WSL)
    target: str  # absolute path inside the container
    read_only: bool = False


@dataclass(frozen=True, slots=True)
class PortBinding:
    target: int  # container port
    published: str  # host port ("" = random / not published)
    protocol: str = "tcp"
    host_ip: str = ""  # "" = all host interfaces


@dataclass(frozen=True, slots=True)
class ComposeService:
    name: str
    image: str = ""
    build: bool = False  # the service has a build section (rebuild makes sense)
    working_dir: str = ""
    command: tuple[str, ...] = ()
    entrypoint: tuple[str, ...] = ()
    binds: tuple[BindMount, ...] = ()
    ports: tuple[PortBinding, ...] = ()
    profiles: tuple[str, ...] = ()
    # container paths of named volumes (no host side: code there cannot be mapped / debugged)
    volume_targets: tuple[str, ...] = ()
    network_mode: str = ""  # "host": the container shares this computer's network


@dataclass(frozen=True, slots=True)
class ComposeProject:
    name: str
    services: tuple[ComposeService, ...] = ()

    def service(self, name: str) -> ComposeService | None:
        return next((s for s in self.services if s.name == name), None)

    @property
    def service_names(self) -> list[str]:
        return [s.name for s in self.services]


@dataclass(frozen=True, slots=True)
class ContainerState:
    service: str
    name: str  # container name
    state: str  # running / exited / restarting / paused / created / dead
    status: str = ""  # human text, e.g. "Up 3 minutes (healthy)"
    health: str = ""  # healthy / unhealthy / starting / ""
    exit_code: int | None = None
    container_id: str = ""
    image: str = ""
    ports: tuple[PortBinding, ...] = ()

    @property
    def running(self) -> bool:
        return self.state == "running"


# ------------------------------------------------------------------------------- parsing
def _str_list(value: Any) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        return (value,)
    if isinstance(value, list):
        return tuple(str(v) for v in value)
    return ()


def _ports(raw: Any) -> tuple[PortBinding, ...]:
    out: list[PortBinding] = []
    for p in raw or ():
        if not isinstance(p, dict):
            continue
        try:
            target = int(p.get("target") or p.get("TargetPort") or 0)
        except TypeError, ValueError:
            continue
        published = p.get("published", p.get("PublishedPort", ""))
        out.append(
            PortBinding(
                target=target,
                published="" if published in (None, 0) else str(published),
                protocol=str(p.get("protocol") or p.get("Protocol") or "tcp"),
                host_ip=str(p.get("host_ip") or p.get("URL") or ""),
            )
        )
    return tuple(out)


def parse_compose_config(text: str | bytes) -> ComposeProject:
    """``docker compose config --format json`` → :class:`ComposeProject` (services sorted by
    name)."""
    try:
        data = json.loads(text)
    except ValueError as e:
        raise ComposeError(f"docker compose config: not JSON ({e})") from None
    if not isinstance(data, dict):
        raise ComposeError("docker compose config: expected an object")
    services: list[ComposeService] = []
    for name, svc in sorted((data.get("services") or {}).items()):
        if not isinstance(svc, dict) or not valid_service_name(str(name)):
            continue
        binds: list[BindMount] = []
        volumes: list[str] = []
        for v in svc.get("volumes") or ():
            if isinstance(v, dict) and v.get("type") == "bind" and v.get("source"):
                binds.append(
                    BindMount(
                        str(v["source"]), str(v.get("target") or ""), bool(v.get("read_only"))
                    )
                )
            elif isinstance(v, dict) and v.get("type") == "volume" and v.get("target"):
                volumes.append(str(v["target"]))
        services.append(
            ComposeService(
                name=str(name),
                image=str(svc.get("image") or ""),
                build=bool(svc.get("build")),
                working_dir=str(svc.get("working_dir") or ""),
                command=_str_list(svc.get("command")),
                entrypoint=_str_list(svc.get("entrypoint")),
                binds=tuple(binds),
                ports=_ports(svc.get("ports")),
                profiles=_str_list(svc.get("profiles")),
                volume_targets=tuple(volumes),
                network_mode=str(svc.get("network_mode") or ""),
            )
        )
    return ComposeProject(str(data.get("name") or ""), tuple(services))


def parse_ps(text: str | bytes) -> list[ContainerState]:
    """``docker compose ps --all --format json``: one object per line (Compose ≥ 2.21) or one
    JSON array (older). Empty output = no containers."""
    if isinstance(text, bytes):
        text = text.decode("utf-8", "replace")
    text = text.strip()
    if not text:
        return []
    items: list[Any]
    if text.startswith("["):
        try:
            items = json.loads(text)
        except ValueError as e:
            raise ComposeError(f"docker compose ps: not JSON ({e})") from None
    else:
        items = []
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                items.append(json.loads(line))
            except ValueError as e:
                raise ComposeError(f"docker compose ps: not JSON ({e})") from None
    out: list[ContainerState] = []
    for it in items:
        if not isinstance(it, dict):
            continue
        code = it.get("ExitCode")
        out.append(
            ContainerState(
                service=str(it.get("Service") or ""),
                name=str(it.get("Name") or it.get("Names") or ""),
                state=str(it.get("State") or "").lower(),
                status=str(it.get("Status") or ""),
                health=str(it.get("Health") or "").lower(),
                exit_code=int(code) if isinstance(code, int) else None,
                container_id=str(it.get("ID") or ""),
                image=str(it.get("Image") or ""),
                ports=_ports(it.get("Publishers")),
            )
        )
    return sorted(out, key=lambda c: (c.service, c.name))


def find_compose_file(root: str | os.PathLike[str]) -> Path | None:
    """The compose file docker compose would pick in ``root`` (``compose.yaml`` first)."""
    for name in COMPOSE_FILES:
        p = Path(root) / name
        if p.is_file():
            return p
    return None


#: ``docker compose events`` actions after which ``ps`` shows something new.
STATE_ACTIONS = frozenset(
    {
        "create",
        "start",
        "restart",
        "die",
        "kill",
        "stop",
        "pause",
        "unpause",
        "destroy",
        "health_status",
        "oom",
        "rename",
        "update",
    }
)


@dataclass(frozen=True, slots=True)
class ComposeEvent:
    """One line of ``docker compose events --json`` (measured, Compose v2.39)::

    {"action": "kill", "attributes": {"image": "shop-web", "name": "shop-web-1", …},
     "id": "e522…", "service": "web", "time": "2026-11-28T22:39:06.83+01:00",
     "type": "container"}

    Health changes arrive as ``"action": "health_status: healthy"``."""

    type: str
    action: str
    service: str = ""
    container: str = ""  # container name (attributes.name)
    id: str = ""
    time: str = ""

    @property
    def verb(self) -> str:
        """The action without its detail (``"health_status: healthy"`` → ``health_status``)."""
        return self.action.split(":", 1)[0].strip()

    @property
    def detail(self) -> str:
        return self.action.split(":", 1)[1].strip() if ":" in self.action else ""

    @property
    def changes_state(self) -> bool:
        """Whether ``docker compose ps`` may show something new after this event."""
        return self.type == "container" and self.verb in STATE_ACTIONS


def parse_event(line: str | bytes) -> ComposeEvent | None:
    """One line of ``docker compose events --json``; ``None`` for anything else (warnings
    the CLI prints, blank lines)."""
    if isinstance(line, bytes):
        line = line.decode("utf-8", "replace")
    line = line.strip()
    if not line.startswith("{"):
        return None
    try:
        data = json.loads(line)
    except ValueError:
        return None
    if not isinstance(data, dict) or not data.get("action"):
        return None
    attrs = data.get("attributes")
    attrs = attrs if isinstance(attrs, dict) else {}
    return ComposeEvent(
        type=str(data.get("type") or ""),
        action=str(data.get("action") or ""),
        service=str(data.get("service") or ""),
        container=str(attrs.get("name") or ""),
        id=str(data.get("id") or ""),
        time=str(data.get("time") or ""),
    )


# ------------------------------------------------------------------------ project.json
@dataclass(frozen=True, slots=True)
class ProjectDocker:
    """The ``"docker"`` object of a project's ``.untitled/project.json``::

    "docker": {"service": "web", "compose_files": ["compose.yaml", "compose.dev.yaml"],
               "profiles": ["dev"], "test_command": "pytest -q"}

    ``service`` is the project's default service (shell, tests, debugging);
    ``compose_files`` replace compose's own choice of file — relative to the project,
    absolute or ``~/…``, so they may live outside it (a separate deployment repository);
    ``project_directory`` (``--project-directory``), ``env_files`` (``--env-file``) and
    ``project_name`` (``-p``) are passed to every compose command when set; ``profiles``
    are compose profiles to enable; ``test_command`` is what "Docker: Run Tests" runs
    (empty = ``pytest``). Paths are kept as written: :func:`compose_options` resolves
    them for where docker runs."""

    service: str = ""
    compose_files: tuple[str, ...] = ()
    profiles: tuple[str, ...] = ()
    test_command: str = ""
    project_directory: str = ""
    env_files: tuple[str, ...] = ()
    project_name: str = ""


#: the keys of project.json "docker" (the template and the user guide list them all)
PROJECT_DOCKER_KEYS = (
    "service",
    "test_command",
    "compose_files",
    "project_directory",
    "env_files",
    "project_name",
    "profiles",
)


def read_project_docker(root: Path) -> tuple[dict[str, Any], ProjectDocker]:
    """The project's ``.untitled/project.json`` (raw object) and its ``"docker"`` section
    (blocking: reads the file; run it off the GUI thread)."""
    from untitled3000.core.project import CONFIG_DIR, CONFIG_FILE, load_project_config

    cfg, _err = load_project_config(root / CONFIG_DIR / CONFIG_FILE)
    return cfg.raw, project_docker(cfg.raw)


def project_docker(project: Any) -> ProjectDocker:
    """``ProjectDocker`` from a project.json object (``ProjectConfig.raw``); anything
    malformed is ignored."""
    section = project.get("docker") if isinstance(project, dict) else None
    if not isinstance(section, dict):
        return ProjectDocker()

    def strs(v: Any) -> tuple[str, ...]:
        if isinstance(v, str):
            return (v.strip(),) if v.strip() else ()
        if isinstance(v, list):
            return tuple(x.strip() for x in v if isinstance(x, str) and x.strip())
        return ()

    def text(key: str) -> str:
        v = section.get(key)
        return v.strip() if isinstance(v, str) else ""

    return ProjectDocker(
        service=text("service"),
        compose_files=strs(section.get("compose_files")),
        profiles=strs(section.get("profiles")),
        test_command=text("test_command"),
        project_directory=text("project_directory"),
        env_files=strs(section.get("env_files")),
        project_name=text("project_name"),
    )


@dataclass(frozen=True, slots=True)
class ComposeOptions:
    """The compose flags of a project, with every path as the docker CLI sees it (absolute;
    Linux paths for a project inside WSL): ``-f`` files, ``--project-directory``,
    ``--env-file``, ``-p`` and ``--profile``. ``problems``: paths that could not be resolved
    (left out, shown to the user)."""

    files: tuple[str, ...] = ()
    project_directory: str = ""
    env_files: tuple[str, ...] = ()
    project_name: str = ""
    profiles: tuple[str, ...] = ()
    problems: tuple[str, ...] = ()

    def args(self) -> list[str]:
        """The flags after ``docker compose`` (none when nothing is configured: compose
        then picks ``compose.yaml`` / ``docker-compose.yml`` in the project itself)."""
        out: list[str] = []
        for f in self.files:
            out += ["-f", f]
        if self.project_directory:
            out += ["--project-directory", self.project_directory]
        for e in self.env_files:
            out += ["--env-file", e]
        if self.project_name:
            out += ["-p", self.project_name]
        for p in self.profiles:
            out += ["--profile", p]
        return out

    def with_files(self, files: Sequence[str]) -> ComposeOptions:
        return ComposeOptions(
            tuple(files),
            self.project_directory,
            self.env_files,
            self.project_name,
            self.profiles,
            self.problems,
        )


def wsl_home(linux_path: str) -> str | None:
    """The home folder a Linux path lies in (``/home/me/projects/x`` → ``/home/me``,
    ``/root/x`` → ``/root``), ``None`` elsewhere — ``~`` of a project inside WSL without
    asking the distribution for ``$HOME``."""
    parts = posixpath.normpath(linux_path).split("/")
    if len(parts) >= 3 and parts[1] == "home" and parts[2]:
        return f"/home/{parts[2]}"
    if len(parts) >= 2 and parts[1] == "root":
        return "/root"
    return None


def cli_path(path: str, place: DockerPlace, *, home: str | None = None) -> str:
    """A project.json path (relative to the project, absolute, ``~/…``) as the docker CLI
    at ``place`` sees it: absolute and normalised. For a project inside WSL a UNC path of
    the same distribution or ``C:\\…`` becomes the Linux path (``/mnt/c/…``) and ``~`` is
    the home folder the project lies in. ``home`` overrides the host's home folder (tests).
    Raises :class:`ValueError` with a readable reason. Pure string work."""
    p = path.strip()
    if not p:
        raise ValueError("empty path")
    if place.distro is not None:
        if p == "~" or p.startswith(("~/", "~\\")):
            base = wsl_home(place.cwd)
            if base is None:
                raise ValueError(
                    f"{p}: ~ is unknown for a project outside /home/<user> — use an absolute path"
                )
            return posixpath.normpath(base + "/" + p[2:].replace("\\", "/"))
        if wsl_parts(p) is not None or is_windows_path(p):
            try:
                return place.host_mapper.to_target(p)
            except PathNotMappable as e:
                raise ValueError(str(e)) from None
        p = p.replace("\\", "/")
        if p.startswith("/"):
            return posixpath.normpath(p)
        return posixpath.normpath(posixpath.join(place.cwd or "/", p))
    if p == "~" or p.startswith(("~/", "~\\")):
        base = home if home is not None else os.path.expanduser("~")
        return os.path.normpath(os.path.join(base, p[2:]))
    if os.path.isabs(p):
        return os.path.normpath(p)
    return os.path.normpath(os.path.join(place.cwd, p))


def editor_path(cli: str, place: DockerPlace) -> Path:
    """The editor's spelling of a path the docker CLI uses (UNC for a project inside WSL)."""
    if place.distro is None:
        return Path(cli)
    return place.host_mapper.to_host(cli)


def compose_options(
    config: ProjectDocker, place: DockerPlace, *, home: str | None = None
) -> ComposeOptions:
    """:class:`ComposeOptions` of a project's ``"docker"`` object at ``place`` (pure)."""
    problems: list[str] = []

    def resolve(p: str, what: str) -> str | None:
        try:
            return cli_path(p, place, home=home)
        except ValueError as e:
            problems.append(f'"docker": {what}: {e}')
            return None

    files = tuple(r for f in config.compose_files if (r := resolve(f, "compose_files")))
    envs = tuple(r for f in config.env_files if (r := resolve(f, "env_files")))
    directory = (
        resolve(config.project_directory, "project_directory") or ""
        if config.project_directory
        else ""
    )
    return ComposeOptions(
        files, directory, envs, config.project_name, config.profiles, tuple(problems)
    )


def missing_compose_files(
    root: str | os.PathLike[str], config: ProjectDocker, *, home: str | None = None
) -> list[str]:
    """The configured ``compose_files`` that do not exist (editor spelling), plus the paths
    that could not be resolved. Reads the file system."""
    place = docker_place(root)
    opts = compose_options(config, place, home=home)
    out = list(opts.problems)
    for f in opts.files:
        try:
            if not editor_path(f, place).is_file():
                out.append(str(editor_path(f, place)))
        except (OSError, PathNotMappable) as e:
            out.append(f"{f}: {e}")
    return out


def compose_file_present(
    root: str | os.PathLike[str],
    config: ProjectDocker | None = None,
    environ: Mapping[str, str] | None = None,
) -> bool:
    """Whether the project at ``root`` is a compose project: one of ``config``'s
    ``compose_files`` exists (they may lie outside the project), ``COMPOSE_FILE`` is set
    (host projects only — it does not reach a WSL distribution), or :func:`find_compose_file`
    finds one. Reads the file system: not on the GUI thread for UNC paths."""
    if config is not None and config.compose_files:
        place = docker_place(root)
        for f in compose_options(config, place).files:
            try:
                if editor_path(f, place).is_file():
                    return True
            except OSError, PathNotMappable:
                continue
        return False
    if environ is not None and environ.get("COMPOSE_FILE") and wsl_parts(root) is None:
        return True
    return find_compose_file(root) is not None


def _dotenv_value(root: Path, key: str) -> str | None:
    """``key`` from the project's ``.env`` (compose reads ``COMPOSE_FILE`` there too)."""
    try:
        text = (root / ".env").read_text(encoding="utf-8-sig")
    except OSError, UnicodeDecodeError:
        return None
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("export "):
            line = line[7:].lstrip()
        name, sep, value = line.partition("=")
        if sep and name.strip() == key:
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
                value = value[1:-1]
            return value
    return None


def default_compose_files(
    root: str | os.PathLike[str],
    *,
    env: dict[str, str] | None = None,
    separator: str | None = None,
) -> list[str]:
    """The files ``docker compose`` loads in ``root`` when no ``-f`` is given, as ``-f``
    arguments (relative to ``root`` unless configured as absolute paths).

    Adding an own ``-f`` (e.g. a generated override) switches compose's discovery off, so
    the caller passes these first: ``COMPOSE_FILE`` (environment, else the project's
    ``.env``; separated by ``COMPOSE_PATH_SEPARATOR``, default ``;`` on Windows and ``:``
    elsewhere — ``separator`` overrides it) wins; else the first of :data:`COMPOSE_FILES`
    plus its ``*.override.*`` file when one exists. Empty when there is no compose file.

    A project inside WSL (a ``wsl.localhost`` path): the CLI runs in the distribution, so
    the editor's own (Windows) environment does not apply — only the project's ``.env`` —
    and the default separator is ``:``."""
    base = Path(root)
    in_wsl = wsl_parts(root) is not None
    environ = ({} if in_wsl else os.environ) if env is None else env
    listed = environ.get("COMPOSE_FILE") or _dotenv_value(base, "COMPOSE_FILE")
    if listed:
        sep = (
            separator
            or environ.get("COMPOSE_PATH_SEPARATOR")
            or _dotenv_value(base, "COMPOSE_PATH_SEPARATOR")
            or (";" if os.name == "nt" and not in_wsl else ":")
        )
        return [f for f in (p.strip() for p in listed.split(sep)) if f]
    found = find_compose_file(base)
    if found is None:
        return []
    out = [found.name]
    stem = found.name.rsplit(".", 1)[0]
    for ext in ("yaml", "yml"):
        override = f"{stem}.override.{ext}"
        if (base / override).is_file():
            out.append(override)
            break
    return out


# --------------------------------------------------------------------------- placement
@dataclass(frozen=True, slots=True)
class DockerPlace:
    """Where the docker CLI runs for a project: the host, or a WSL distribution."""

    distro: str | None = None  # None = the host
    cwd: str = ""  # host path (host) or Linux path (WSL)

    @property
    def in_wsl(self) -> bool:
        return self.distro is not None

    @property
    def host_mapper(self) -> PathMapper:
        """Editor path ↔ the path the docker CLI (and compose ``source``) uses."""
        return PathMapper(self.distro)


def docker_place(project_root: str | os.PathLike[str]) -> DockerPlace:
    r"""``\\wsl.localhost\<distro>\…`` → inside that distribution; anything else → the host."""
    parts = wsl_parts(project_root)
    if parts is not None:
        return DockerPlace(parts[0], parts[1])
    return DockerPlace(None, os.fspath(project_root))


def docker_argv(
    place: DockerPlace,
    args: Sequence[str],
    *,
    docker: Sequence[str] = ("docker",),
    wsl_exe: str = "wsl.exe",
    env: dict[str, str] | None = None,
) -> tuple[list[str], str | None]:
    """``(argv, cwd)`` that runs ``docker <args>`` for ``place``; ``cwd`` is None for WSL
    (``wsl_command`` changes directory inside the distribution). ``docker`` is the command
    prefix on the host (tests use ``[python, fake_docker.py]``); inside WSL it is always the
    distribution's ``docker``."""
    if place.distro is None:
        return [*docker, *args], place.cwd or None
    return wsl_command(wsl_exe, place.distro, place.cwd, ["docker", *args], env=env), None


# ------------------------------------------------------------------------------ mapping
def _split_under(path: str, root: str) -> str | None:
    """``path`` relative to ``root`` ("" = the root itself) in the CLI's spelling, ``None``
    when ``path`` is not inside ``root``. Windows paths compare case-insensitively."""
    return rel_under(path, root, windows=is_windows_path(root))


@dataclass(frozen=True, slots=True)
class PathMapping:
    local_root: str  # editor path (as the editor shows it)
    remote_root: str  # container path
    source: str = ""  # the same folder as the docker CLI sees it (compose's bind source)

    def as_debugpy(self) -> dict[str, str]:
        return {"localRoot": self.local_root, "remoteRoot": self.remote_root}


@dataclass(frozen=True, slots=True)
class ContainerMapper:
    """Editor path ↔ container path for one service, from its bind mounts.

    ``host_mapper`` turns an editor path into the path the docker CLI uses (compose's bind
    ``source``): the identity on Windows / Linux / macOS, UNC (any spelling) → Linux for a
    project inside WSL. The most specific mount wins."""

    mappings: tuple[PathMapping, ...] = ()
    host_mapper: PathMapper = field(default_factory=PathMapper)

    @classmethod
    def for_service(cls, service: ComposeService, place: DockerPlace) -> ContainerMapper:
        host = place.host_mapper
        out: list[PathMapping] = []
        for b in service.binds:
            if not b.target.startswith("/"):
                continue
            try:
                local = str(host.to_host(b.source))
            except PathNotMappable:
                continue
            out.append(PathMapping(local, posixpath.normpath(b.target), b.source))
        out.sort(key=lambda m: len(m.source), reverse=True)
        return cls(tuple(out), host)

    @property
    def empty(self) -> bool:
        return not self.mappings

    def path_mappings(self) -> list[dict[str, str]]:
        """debugpy's ``pathMappings`` (most specific first)."""
        return [m.as_debugpy() for m in self.mappings]

    def to_container(self, path: str | os.PathLike[str]) -> str | None:
        """The container path of an editor path; ``None`` when no bind mount covers it."""
        try:
            cli_path = self.host_mapper.to_target(path)
        except PathNotMappable:
            return None
        for m in self.mappings:
            rest = _split_under(cli_path, m.source)
            if rest is not None:
                return posixpath.join(m.remote_root, rest) if rest else m.remote_root
        return None

    def to_editor(self, container_path: str) -> Path | None:
        r"""The editor path of a container path; ``None`` outside every bind mount, and for a
        name the editor's system would read as another place (``\\host\share``, ``C:``,
        a Windows device name: :func:`~untitled3000.core.paths.safe_join`)."""
        p = posixpath.normpath(container_path)
        for m in sorted(self.mappings, key=lambda m: len(m.remote_root), reverse=True):
            rest = _split_under(p, m.remote_root)
            if rest is not None:
                return safe_join(m.local_root, rest)
        return None
