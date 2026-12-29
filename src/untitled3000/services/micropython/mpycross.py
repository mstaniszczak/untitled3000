"""mpy-cross for the sync: a managed environment, a check against the board, and the build.

* :class:`MpyCrossEnv` — a private virtual environment with the ``mpy-cross`` wheel of the
  board's firmware line (``X.Y.*``, the newest) under ``<user cache>/mpy-tools/mpy-cross/X.Y/``,
  built with the bundled uv exactly like the esptool one (``flash/env.py``). It is only ever
  *run* (``python -m mpy_cross``) as a separate program, never imported. Nothing is installed
  system-wide and the project's environment is untouched.
* :func:`make_compiler` — asks first (:class:`ToolNeeded`) when the environment has to be
  downloaded, then checks ``--version`` and a probe compile against the board's ``.mpy``
  format: a mismatch is an error before anything is uploaded.
* :class:`SyncCompiler` — compiles the plan's ``.py`` files into a cache keyed by the source's
  SHA-256 + the tool version + the optimisation level
  (``<user cache>/mpy-build/``, never inside the project); a source error blocks that file.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from untitled3000.core import mpy_compile, mpy_paths
from untitled3000.core.mpy_compile import MpyCompileOptions
from untitled3000.core.mpy_probe import decode_mpy
from untitled3000.core.mpy_sync import CompileProblem, LocalFile
from untitled3000.core.paths import cache_dir
from untitled3000.core.plugin_env import EnvSpec
from untitled3000.services import process
from untitled3000.services.micropython.models import DeviceInfo
from untitled3000.services.micropython.tool_env import ManagedToolEnv
from untitled3000.services.plugin_env import UvLocator

log = logging.getLogger(__name__)

PACKAGE = "mpy-cross"  # the ONE package this module ever installs
TOOLS_DIR = "mpy-tools"
BUILD_DIR = "mpy-build"
ENV_NAME = "mpy-cross"
COMPILE_TIMEOUT = 60.0  # s per file
CACHE_MAX_AGE_S = 30 * 24 * 3600.0  # a compiled file not used for 30 days is dropped
CACHE_MAX_BYTES = 256 * 2**20  # the folder is trimmed (least recently used first) to this
CACHE_MIN_AGE_S = 3600.0  # never touch anything younger: it may belong to a running compile
_DROP_ENV = ("VIRTUAL_ENV", "PYTHONHOME", "PYTHONPATH", "PYTHONSTARTUP", "UV_PROJECT_ENVIRONMENT")
_PROBE_SOURCE = b"x = 1\n"


class MpyCrossError(Exception):
    """mpy-cross cannot be used (no environment, wrong ``.mpy`` format ...); ``str()`` is a
    readable reason."""


def requirement_for(version: tuple[int, ...]) -> str:
    """``mpy-cross>=1.24.0,<1.25.0`` for firmware 1.24.x: the newest wheel of that line
    (``.postN`` fixes included, pre-releases not)."""
    major, minor = (*version, 0, 0)[:2]
    return f"{PACKAGE}>={major}.{minor}.0,<{major}.{minor + 1}.0"


def build_root() -> Path:
    return cache_dir() / BUILD_DIR


def prune_build_cache(
    root: Path,
    *,
    now: float | None = None,
    max_age: float = CACHE_MAX_AGE_S,
    max_bytes: int = CACHE_MAX_BYTES,
    min_age: float = CACHE_MIN_AGE_S,
) -> int:
    """Bound the compiled-file cache (blocking; run it in a thread): delete files whose last
    use (mtime; a cache hit refreshes it) is older than ``max_age``, then the least recently
    used ones until the total is within ``max_bytes``. Files younger than ``min_age`` are never
    deleted, so a compile running now (its ``.tmp``, a fresh result) is safe. Returns the
    number of files deleted; unreadable entries are skipped."""
    import time

    now = time.time() if now is None else now
    entries: list[tuple[float, int, Path]] = []
    try:
        with os.scandir(root) as it:
            for e in it:
                if not e.is_file(follow_symlinks=False):
                    continue
                try:
                    st = e.stat(follow_symlinks=False)
                except OSError:
                    continue
                entries.append((st.st_mtime, st.st_size, Path(e.path)))
    except OSError:
        return 0
    entries.sort(key=lambda t: t[0])  # oldest first
    total = sum(size for _, size, _ in entries)
    deleted = 0
    for mtime, size, path in entries:
        if now - mtime < min_age:
            break  # sorted: everything after is younger
        if now - mtime <= max_age and total <= max_bytes:
            break
        try:
            path.unlink()
        except OSError:
            continue
        total -= size
        deleted += 1
    return deleted


class ToolEnv(Protocol):
    """What :func:`make_compiler` needs of an environment (tests: a stub)."""

    requirement: str

    @property
    def ready(self) -> bool: ...

    async def ensure(self, progress: Callable[[str], None] | None = None) -> list[str]: ...


class MpyCrossEnv(ManagedToolEnv):
    """The environment of one firmware line under ``root`` (default
    ``<cache>/mpy-tools/mpy-cross/<X.Y>``). ``uv`` / ``python`` / ``env`` as for
    :class:`~untitled3000.services.plugin_env.PluginEnvs` (tests: a fake uv)."""

    env_name = ENV_NAME
    module = "mpy_cross"

    def __init__(
        self,
        version: tuple[int, ...],
        root: Path | None = None,
        *,
        uv: UvLocator | None = None,
        python: str | None = None,
        env: Mapping[str, str] | None = None,
    ) -> None:
        major, minor = (*version, 0, 0)[:2]
        self.line = f"{major}.{minor}"
        self.requirement = requirement_for(version)
        # binary wheels only: never build mpy-cross from source on the user's machine
        super().__init__(
            root
            if root is not None
            else cache_dir() / TOOLS_DIR / "mpy-cross" / f"{major}.{minor}",
            uv=uv,
            python=python,
            env={**(env or {}), "UV_NO_BUILD": "1"},
        )

    @property
    def spec(self) -> EnvSpec:
        return EnvSpec((self.requirement,))

    async def ensure(self, progress: Callable[[str], None] | None = None) -> list[str]:
        """Build the environment when needed; the argv prefix ``[<python>, "-m", "mpy_cross"]``.
        Raises :class:`MpyCrossError`; cancelling kills uv and removes the half-built folder."""
        no_python = "The mpy-cross environment has no interpreter."

        def fail(reason: str) -> MpyCrossError:
            if reason == no_python:
                return MpyCrossError(no_python)
            return MpyCrossError(explain_env_failure(reason, self.line, self.requirement))

        return await self._build(
            progress,
            preparing=f"Preparing {self.requirement} (first use)…",
            fail=fail,
            no_python=no_python,
        )


def explain_env_failure(text: str, line: str, requirement: str) -> str:
    """A readable reason for a failed ``uv`` build of the mpy-cross environment: the network,
    a platform without a binary wheel, or a firmware line mpy-cross does not exist for."""
    low = text.lower()
    if any(w in low for w in ("failed to fetch", "dns error", "connect", "timed out", "network")):
        return f"Could not prepare {requirement}: {text}. Check the connection and try again."
    if "wheel" in low and any(w in low for w in ("platform", "tag", "compatible", "binary")):
        return (
            f"There is no mpy-cross build for this platform (no binary wheel of "
            f"mpy-cross {line}.*). Turn micropython.mpy_compile off to sync .py files."
        )
    if any(w in low for w in ("no solution", "not found in the package registry", "no version")):
        return (
            f"No mpy-cross exists for MicroPython {line} yet. Syncing .py files needs "
            "micropython.mpy_compile off until it is released."
        )
    return f"Could not prepare {requirement}: {text}. Check the connection and try again."


def _run_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in _DROP_ENV}
    env.update(PYTHONUTF8="1", PYTHONIOENCODING="utf-8", NO_COLOR="1")
    return env


@dataclass(frozen=True, slots=True)
class ToolNeeded:
    """The environment must be downloaded first: ask the user, then call again with
    ``allow_download=True``."""

    requirement: str


@dataclass(slots=True)
class BuildResult:
    local: dict[str, LocalFile]
    superseded: dict[str, str] = field(default_factory=dict)
    blocked: dict[str, str] = field(default_factory=dict)
    problems: list[CompileProblem] = field(default_factory=list)
    compiled: int = 0  # files compiled now (the rest came from the cache)
    cached: int = 0


class SyncCompiler:
    """Compiles the ``.py`` files of a sync with the mpy-cross at ``argv``."""

    def __init__(
        self,
        argv: list[str],
        options: MpyCompileOptions,
        board_mpy_version: int | None,
        tool_version: str,
        cache: Path | None = None,
        board_mpy_sub: int | None = None,
    ) -> None:
        self.argv = argv
        self.options = options
        self.board_mpy_version = board_mpy_version
        self.board_mpy_sub = board_mpy_sub
        self.tool_version = tool_version
        self.cache = cache if cache is not None else build_root()

    async def run_tool(self, args: list[str]) -> process.CompletedProcess:
        try:
            return await process.run(
                [*self.argv, *args], env=_run_env(), timeout=COMPILE_TIMEOUT, cwd=self.cache
            )
        except (OSError, TimeoutError) as e:
            raise MpyCrossError(f"mpy-cross could not run: {e}") from None

    async def compile_one(
        self, rel: str, src: Path, out: Path, name: str | None = None
    ) -> CompileProblem | None:
        """Compile ``src`` to ``out`` (atomically); ``name`` is the source name stored in the
        file (the board path, so tracebacks map back). A source error is returned, an
        unusable result raises."""
        tmp = out.with_suffix(f".{os.getpid()}.tmp")
        args = ["-s", name or rel, "-o", str(tmp)]
        if self.options.opt_level is not None:
            args.append(f"-O{self.options.opt_level}")
        done = await self.run_tool([*args, str(src)])
        if done.returncode != 0:
            with contextlib.suppress(OSError):
                tmp.unlink()
            line, message = mpy_compile.parse_error(done.stderr.decode("utf-8", "replace"))
            width = await asyncio.to_thread(_line_width, src, line)
            return CompileProblem(rel, src, line, message, width)
        try:
            data = await asyncio.to_thread(tmp.read_bytes)
        except OSError:
            raise MpyCrossError("mpy-cross produced no output file") from None
        problem = mpy_compile.check_header(data, self.board_mpy_version, self.board_mpy_sub)
        if problem is not None:
            with contextlib.suppress(OSError):
                tmp.unlink()
            raise MpyCrossError(problem)
        await asyncio.to_thread(os.replace, tmp, out)
        return None

    async def build(
        self,
        local: Mapping[str, LocalFile],
        device_root: str = "/",
        is_excluded: Callable[[str], bool] | None = None,
    ) -> BuildResult:
        """The listing with compiled files in place of their sources (see
        :func:`~untitled3000.core.mpy_compile.graft`); a source with an error stays in the
        listing as it is and is ``blocked``."""
        await asyncio.to_thread(self.cache.mkdir, parents=True, exist_ok=True)
        await asyncio.to_thread(prune_build_cache, self.cache)  # before this build's own files
        result = BuildResult(dict(local))
        built: dict[str, Path] = {}
        for rel in mpy_compile.select_sources(local, self.options, is_excluded):
            lf = local[rel]
            try:
                data = await asyncio.to_thread(lf.path.read_bytes)
            except OSError as e:
                result.blocked[rel] = f"cannot read: {e}"
                continue
            name = mpy_paths.join(device_root, rel)
            out = self.cache / mpy_compile.cache_name(
                data, self.tool_version, self.options.opt_level, name
            )
            if out.is_file():
                head = await asyncio.to_thread(_read_head, out)
                if (
                    mpy_compile.check_header(head, self.board_mpy_version, self.board_mpy_sub)
                    is None
                ):
                    try:
                        await asyncio.to_thread(os.utime, out)  # used now: keeps it cached
                    except FileNotFoundError:
                        pass  # pruned by another instance just now: a miss, compile it
                    except OSError:
                        built[rel] = out
                        result.cached += 1
                        continue
                    else:
                        built[rel] = out
                        result.cached += 1
                        continue
            failure = await self.compile_one(rel, lf.path, out, name)
            if failure is not None:
                result.problems.append(failure)
                result.blocked[rel] = failure.reason()
                continue
            built[rel] = out
            result.compiled += 1
        result.local, result.superseded = mpy_compile.graft(local, built)
        return result


def _line_width(path: Path, line: int | None) -> int:
    """UTF-8 byte width of line ``line`` (1-based) of ``path``; 0 when unknown."""
    if not line:
        return 0
    try:
        with path.open("rb") as f:
            for n, raw in enumerate(f, 1):
                if n == line:
                    return len(raw.rstrip(b"\r\n"))
    except OSError:
        pass
    return 0


def _read_head(path: Path) -> bytes:
    with path.open("rb") as f:
        return f.read(8)


_VERSION_LINE = re.compile(r"\S")


async def make_compiler(
    info: DeviceInfo | None,
    options: MpyCompileOptions,
    *,
    allow_download: bool = False,
    progress: Callable[[str], None] | None = None,
    env: ToolEnv | None = None,
    cache: Path | None = None,
) -> SyncCompiler | ToolNeeded:
    """A ready :class:`SyncCompiler` for the connected board, or :class:`ToolNeeded` when the
    tool must be downloaded and ``allow_download`` is false. Raises :class:`MpyCrossError`
    (no board facts, wrong ``.mpy`` format, tool does not run)."""
    if info is None:
        raise MpyCrossError(
            "Connect to the board first: its firmware decides the mpy-cross version."
        )
    board_mpy, board_sub, *_ = decode_mpy(info.mpy)
    if board_mpy is None:
        raise MpyCrossError(
            f"The board (MicroPython {info.version_str}) does not tell which .mpy format it "
            "loads, so nothing is compiled for it."
        )
    tool_env = env if env is not None else MpyCrossEnv(info.version)
    if not allow_download and not await asyncio.to_thread(lambda: tool_env.ready):
        return ToolNeeded(tool_env.requirement)
    argv = await tool_env.ensure(progress)
    compiler = SyncCompiler(argv, options, board_mpy, "", cache, board_sub)
    await asyncio.to_thread(compiler.cache.mkdir, parents=True, exist_ok=True)
    version = await compiler.run_tool(["--version"])
    text = (
        version.stdout.decode("utf-8", "replace").strip()
        or version.stderr.decode("utf-8", "replace").strip()
    )
    if version.returncode != 0 or not _VERSION_LINE.search(text):
        raise MpyCrossError(f"mpy-cross --version failed: {text or version.returncode}")
    compiler.tool_version = text.splitlines()[0].strip()
    probe_src = compiler.cache / f".probe-{os.getpid()}.py"
    probe_out = compiler.cache / f".probe-{os.getpid()}.mpy"
    try:
        await asyncio.to_thread(probe_src.write_bytes, _PROBE_SOURCE)
        failure = await compiler.compile_one("probe.py", probe_src, probe_out)
        if failure is not None:
            raise MpyCrossError(f"mpy-cross does not work: {failure.message}")
    except MpyCrossError as e:
        raise MpyCrossError(
            f"{e}. (mpy-cross: {compiler.tool_version}; board firmware "
            f"{info.version_str}, .mpy format {board_mpy})"
        ) from None
    finally:
        for p in (probe_src, probe_out):
            with contextlib.suppress(OSError):
                p.unlink()
    return compiler
