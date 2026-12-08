r"""Plugin backends with ``env: "project"``: where the project's Python is — on this
machine, inside a WSL distribution, or in a container of the project's Docker setup — and
the :class:`~untitled3000.services.plugin_backend.Launch` that runs the backend there.

:func:`project_launch` decides (``core/plugin_backend.backend_transport``):
``project.json`` ``"python"`` → this machine / the distribution; ``"docker": {"service"}``
→ the container; a ``.venv`` / ``venv`` → this machine / the distribution; a compose file →
the container; else "no project Python".

* **WSL** (``\\wsl.localhost\<distro>\…``): ``wsl.exe -d <distro> … python <runner> …``
  through :func:`~untitled3000.core.wsl.wsl_command` (its wrapper turns ``wsl.exe`` being
  killed into SIGTERM / SIGKILL for the whole process group). The interpreter is the
  project's inside the distribution (a Linux path). The runner and the plugin folder are
  used through ``/mnt/<drive>/…`` when a probe finds them there, else they are copied into
  the distribution.
* **Docker**: ``docker exec -i <container> <python> <runner> …`` (the project's docker CLI:
  on the host, or inside the WSL distribution of a WSL project); the runner and the
  backend's package are copied into the container.

Copies (:func:`ensure_copy`) hold ``backend_runtime/`` (the runner) and ``plugin/<package>``
(the backend's top-level package or module — never the rest of the plugin), plus
``.complete``. They are made and checked inside the distribution / container by
:data:`~untitled3000.core.plugin_backend.COPY_SCRIPT`, as the user the backend runs as: a
tar stream on stdin (files 0644, folders 0755) into ``$HOME/.cache/u3k-plugins/<plugin>/
<hash>/`` (``/tmp/u3k-plugins-<uid>`` without a home), a private folder of that user. A
copy is reused only when its files still belong to the user, nobody else may write them
and their content hashes to the folder's name; otherwise it is made again. Everything
blocking runs in the executor; wx-free.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import os
import tarfile
from collections.abc import Awaitable, Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from untitled3000.core.docker import (
    ContainerMapper,
    find_compose_file,
    project_docker,
)
from untitled3000.core.paths import PathMapper, PathNotMappable, wsl_parts, wsl_path
from untitled3000.core.plugin_backend import (
    COPY_SCRIPT,
    BackendPaths,
    BackendRequest,
    backend_transport,
    content_hash,
    parse_copy_answer,
    project_python,
    python_candidates,
    runner_argv,
    verify_copy,
)
from untitled3000.core.wsl import wsl_command
from untitled3000.services import process
from untitled3000.services.plugin_backend import (
    Launch,
    StartError,
    local_launch,
    project_interpreter,
    runner_dir,
)

RUNNER = "backend_runtime"
PLUGIN = "plugin"
PROBE_TIMEOUT = 30.0
DOCKER_TIMEOUT = 60.0
#: what a backend process inside WSL / a container gets besides its own environment
REMOTE_ENV = {"PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1"}
PYTHON_PROBE = "command -v python3 || command -v python"
NOT_PRIVATE = 3  # COPY_SCRIPT's exit code: the copies' folder is not the user's alone

type Kind = Callable[[str], str | None]  # a path → "file" / "dir" / None
#: runs ``argv`` inside the distribution / container with ``input`` on stdin →
#: ``(exit code, stdout, stderr)``
type Remote = Callable[[Sequence[str], bytes | None], Awaitable[tuple[int, bytes, bytes]]]


# -- what gets copied ----------------------------------------------------------------------------
def copy_files(plugin_dir: Path, module: str, runner: Path | None = None) -> list[tuple[str, Path]]:
    """``(relative POSIX path in the copy, source file)`` of the runner and the backend's
    top-level package (or module) — blocking; ``__pycache__`` and hidden files are left
    out. :class:`StartError` when the package is not there."""
    out: list[tuple[str, Path]] = []
    rdir = runner or runner_dir()
    for f in sorted(rdir.glob("*.py")):
        out.append((f"{RUNNER}/{f.name}", f))
    package = module.split(".", 1)[0]
    pkg_dir, pkg_file = plugin_dir / package, plugin_dir / f"{package}.py"
    if pkg_dir.is_dir():
        for f in sorted(pkg_dir.rglob("*")):
            rel = f.relative_to(plugin_dir).parts
            if not f.is_file() or any(p.startswith(".") or p == "__pycache__" for p in rel):
                continue
            out.append(("/".join((PLUGIN, *rel)), f))
    elif pkg_file.is_file():
        out.append((f"{PLUGIN}/{pkg_file.name}", pkg_file))
    else:
        raise StartError(
            f"the backend's code is missing: {package}/ or {package}.py in {plugin_dir}"
        )
    return out


def files_hash(files: Sequence[tuple[str, Path]]) -> str:
    """:func:`~untitled3000.core.plugin_backend.content_hash` of the files (blocking)."""
    return content_hash((rel, hashlib.sha256(src.read_bytes()).hexdigest()) for rel, src in files)


def tar_bytes(files: Sequence[tuple[str, Path]]) -> bytes:
    """A tar archive of the files for :data:`COPY_SCRIPT` (blocking): its folders 0755,
    files 0644, owner 0 / no names — whoever unpacks it owns it (``tar -o``); the
    completion marker is added by the script after unpacking."""
    buf = io.BytesIO()
    dirs: set[str] = set()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for rel, src in files:
            parts = rel.split("/")
            for i in range(1, len(parts)):
                d = "/".join(parts[:i])
                if d not in dirs:
                    dirs.add(d)
                    tar.addfile(_tar_info(d, tarfile.DIRTYPE, 0o755))
            data = src.read_bytes()
            info = _tar_info(rel, tarfile.REGTYPE, 0o644)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _tar_info(name: str, kind: bytes, mode: int) -> tarfile.TarInfo:
    info = tarfile.TarInfo(name)
    info.type, info.mode = kind, mode
    info.uid = info.gid = 0
    info.uname = info.gname = ""
    return info


async def ensure_copy(
    remote: Remote, plugin: str, files: Sequence[tuple[str, Path]], where: str
) -> str:
    """The folder of a verified copy of ``files`` inside the distribution / container
    ``remote`` runs in (made when missing or not trustworthy); :class:`StartError` when
    no private folder can be had there."""
    loop = asyncio.get_running_loop()
    digest = await loop.run_in_executor(None, files_hash, files)

    def script(mode: str) -> list[str]:
        return ["sh", "-c", COPY_SCRIPT, "u3k", plugin, digest, mode]

    def failed(err: bytes) -> StartError:
        text = err.decode("utf-8", "replace").strip() or "no message"
        return StartError(f"copying the backend into {where} failed: {text}")

    rc, out, err = await remote(script("check"), None)
    if rc == NOT_PRIVATE:
        raise failed(err)
    dest, listing = parse_copy_answer(out.decode("utf-8", "replace"))
    if rc == 0 and dest and verify_copy(listing, digest):
        return dest
    data = await loop.run_in_executor(None, tar_bytes, files)
    rc, out, err = await remote(script("install"), data)
    dest, _ = parse_copy_answer(out.decode("utf-8", "replace"))
    if rc != 0 or not dest:
        raise failed(err)
    return dest


# -- the decision --------------------------------------------------------------------------------
def read_project(root: Path) -> dict[str, Any]:
    """``.untitled/project.json`` of ``root`` (blocking; missing / broken → ``{}``)."""
    from untitled3000.core.project import CONFIG_DIR, CONFIG_FILE, load_project_config

    cfg, _err = load_project_config(root / CONFIG_DIR / CONFIG_FILE)
    return cfg.raw


def _configured_python(raw: Mapping[str, Any]) -> Any:
    value = raw.get("python")
    if isinstance(value, dict):
        value = value.get("interpreter")  # pyright: ignore[reportUnknownMemberType]
    return value if isinstance(value, str) and value.strip() else None


def _has_venv(root: Path) -> bool:
    return any(os.path.lexists(root / name) for name in (".venv", "venv"))


async def project_launch(
    root: Path | None,
    plugin_dir: Path,
    plugin: str,
    req: BackendRequest,
    *,
    wsl_exe: str | None = None,
    docker: Sequence[str] | None = None,
) -> Launch:
    """The :class:`Launch` of an ``env: "project"`` backend of ``plugin`` for the project at
    ``root`` (raises :class:`StartError`). ``docker``: the host's docker command (the
    setting ``docker.docker_path``; the fake in tests)."""
    if root is None:
        raise StartError('no project is open (env "project" runs in the project\'s Python)')
    loop = asyncio.get_running_loop()
    raw = await loop.run_in_executor(None, read_project, root)
    configured = _configured_python(raw)
    service = project_docker(raw).service
    has_venv, compose = await loop.run_in_executor(
        None, lambda: (_has_venv(root), find_compose_file(root) is not None)
    )
    parts = wsl_parts(root)
    where = backend_transport(
        in_wsl=parts is not None,
        python_configured=configured is not None,
        docker_service=service,
        has_venv=has_venv,
        compose_present=compose,
    )
    if where == "docker":
        return await docker_launch(root, plugin_dir, plugin, req, raw=raw, docker=docker)
    if where == "wsl" and parts is not None:
        from untitled3000.services.wsl import find_wsl

        exe = wsl_exe or find_wsl()
        if exe is None:
            raise StartError("wsl.exe not found (the project is inside WSL)")
        return await wsl_launch(
            parts[0], parts[1], plugin_dir, plugin, req, configured, wsl_exe=exe
        )
    if parts is not None:
        raise StartError(
            f'no project Python in {root}: set "python" in .untitled/project.json (a Linux '
            "path) or create a .venv (the editor never installs one)"
        )
    exe = await loop.run_in_executor(None, project_interpreter, root, configured)
    return local_launch(exe, plugin_dir, req, cwd=root)


# -- WSL ------------------------------------------------------------------------------------------
def _unc_kind(distro: str) -> Kind:
    def kind(linux_path: str) -> str | None:
        p = wsl_path(distro, linux_path)
        if p.is_dir():
            return "dir"
        return "file" if os.path.lexists(p) else None  # a venv's python is a symlink

    return kind


async def wsl_launch(
    distro: str,
    linux_root: str,
    plugin_dir: Path,
    plugin: str,
    req: BackendRequest,
    configured: Any,
    *,
    wsl_exe: str,
    kind: Kind | None = None,
    remote: Remote | None = None,
    runner: Path | None = None,
) -> Launch:
    """Run the backend inside WSL ``distro`` with the project's interpreter there.
    ``kind`` (the ``\\wsl.localhost`` share) / ``remote`` (``wsl.exe`` running a command)
    are replaced in tests."""
    loop = asyncio.get_running_loop()
    look = kind or _unc_kind(distro)

    def find_python() -> str:
        files: set[str] = set()
        dirs: set[str] = set()
        for c in python_candidates(linux_root, configured, windows=False):
            k = look(c)
            if k == "dir":
                dirs.add(c)
            elif k == "file":
                files.add(c)
        choice = project_python(linux_root, configured, files=files, dirs=dirs, windows=False)
        if choice.path is not None:
            return choice.path
        if choice.command is not None:
            return choice.command  # found on the distribution's PATH when it runs
        if choice.error == "not_found":
            raise StartError(f'project.json "python": not found in {distro}: {configured!r}')
        raise StartError(
            f'no project Python in {distro}:{linux_root} (a .venv, or "python" in '
            ".untitled/project.json; the editor never installs one)"
        )

    python = await loop.run_in_executor(None, find_python)
    rdir = runner or runner_dir()
    mapper = PathMapper(distro)
    mapped: tuple[str, str] | None
    try:
        mapped = (mapper.to_target(rdir), mapper.to_target(plugin_dir))
    except PathNotMappable:
        mapped = None
    if mapped is not None and await _wsl_reachable(wsl_exe, distro, *mapped):
        runner_path, plugin_path = mapped
    else:
        files = await loop.run_in_executor(None, copy_files, plugin_dir, req.module, rdir)
        run_in = remote or _wsl_remote(wsl_exe, distro)
        target = await ensure_copy(run_in, plugin, files, f"WSL {distro}")
        runner_path, plugin_path = f"{target}/{RUNNER}", f"{target}/{PLUGIN}"
    inner = runner_argv(
        [python], runner_path, plugin_dir=plugin_path, module=req.module, name=req.name,
        args=req.args,
    )  # fmt: skip
    argv = wsl_command(wsl_exe, distro, linux_root, inner, env=REMOTE_ENV)
    paths = BackendPaths("wsl", cwd=linux_root, windows=True, distro=distro)
    return Launch(tuple(argv), where=f"WSL {distro}: {python}", paths=paths)


def _wsl_remote(wsl_exe: str, distro: str) -> Remote:
    async def remote(argv: Sequence[str], data: bytes | None) -> tuple[int, bytes, bytes]:
        full = [wsl_exe, "-d", distro, "--cd", "/", "--exec", *argv]
        try:
            out = await process.run(full, input=data, timeout=DOCKER_TIMEOUT)
        except (OSError, TimeoutError) as e:
            return -1, b"", str(e).encode()
        return out.returncode, out.stdout, out.stderr

    return remote


async def _wsl_reachable(wsl_exe: str, distro: str, runner: str, plugin_dir: str) -> bool:
    """Whether the distribution sees the runner and the plugin folder at these paths
    (Windows' drives mounted under ``/mnt``)."""
    script = 'test -f "$1/__main__.py" && test -d "$2"'
    argv = [
        wsl_exe,
        "-d",
        distro,
        "--cd",
        "/",
        "--exec",
        "sh",
        "-c",
        script,
        "u3k",
        runner,
        plugin_dir,
    ]
    try:
        out = await process.run(argv, timeout=PROBE_TIMEOUT)
    except OSError, TimeoutError:
        return False
    return out.returncode == 0


# -- Docker ---------------------------------------------------------------------------------------
async def docker_launch(
    root: Path,
    plugin_dir: Path,
    plugin: str,
    req: BackendRequest,
    *,
    raw: Mapping[str, Any] | None = None,
    docker: Sequence[str] | None = None,
    runner: Path | None = None,
) -> Launch:
    """Run the backend in the container of the project's service (``project.json``
    ``"docker": {"service": …}``, else the compose setup's only service)."""
    from untitled3000.services.docker.cli import DockerCli, DockerError

    cli = DockerCli.for_project(root, project_docker(dict(raw or {})), docker=docker)
    loop = asyncio.get_running_loop()
    try:
        config = await cli.config()
        service = project_docker(dict(raw or {})).service
        if not service:
            names = config.service_names
            if len(names) != 1:
                raise StartError(
                    'set "docker": {"service": …} in .untitled/project.json: which container '
                    f"runs the backend ({', '.join(names) or 'no services'})"
                )
            service = names[0]
        ps = await cli.compose("ps", "-q", service, timeout=DOCKER_TIMEOUT)
        ids = ps.stdout.decode("utf-8", "replace").split()
        if not ids:
            raise StartError(f"the Docker service {service!r} is not running (Docker: Up)")
        container = ids[0]
        files = await loop.run_in_executor(None, copy_files, plugin_dir, req.module, runner)

        async def remote(argv: Sequence[str], data: bytes | None) -> tuple[int, bytes, bytes]:
            out = await cli.run(
                ["exec", "-i", container, *argv], input=data, check=False, timeout=DOCKER_TIMEOUT
            )
            return out.returncode, out.stdout, out.stderr

        target = await ensure_copy(remote, plugin, files, f"the container of {service!r}")
        probe = await cli.run(["exec", container, "sh", "-c", PYTHON_PROBE], check=False)
        found = probe.stdout.decode("utf-8", "replace").split()
        if probe.returncode != 0 or not found:
            raise StartError(f"no python3 / python in the container of {service!r}")
        python = found[0]
    except DockerError as e:
        raise StartError(str(e)) from None
    svc = config.service(service)
    workdir = None
    mounts: tuple[tuple[str, str], ...] = ()
    if svc is not None:
        mapper = ContainerMapper.for_service(svc, cli.place)
        workdir = mapper.to_container(root)
        mounts = tuple((m.local_root, m.remote_root) for m in mapper.mappings)
    args = ["exec", "-i"]
    if workdir:
        args += ["-w", workdir]
    for k, v in REMOTE_ENV.items():
        args += ["-e", f"{k}={v}"]
    args += [
        container,
        *runner_argv(
            [python], f"{target}/{RUNNER}", plugin_dir=f"{target}/{PLUGIN}",
            module=req.module, name=req.name, args=req.args,
        ),
    ]  # fmt: skip
    argv, cwd = cli.argv(args)
    env = {**os.environ, **cli.env} if cli.env and not cli.place.in_wsl else None
    paths = BackendPaths("docker", cwd=workdir, windows=os.name == "nt", mounts=mounts)
    return Launch(tuple(argv), cwd=cwd, env=env, where=f"Docker {service}: {python}", paths=paths)
