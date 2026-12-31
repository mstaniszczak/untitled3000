"""Run a project's MicroPython tests on the unix port, no board (wx-free; AsyncRuntime).

Two interpreters, see :mod:`untitled3000.core.mpy_unix`: ``docker`` (the ``micropython/unix``
image, **no network**, everything mounted read-only) and ``command`` (a ``micropython`` binary
or ``wsl -e micropython``). The unix port has no ``unittest``: it is fetched **host-side** with
the mip code (pure ``.py``, https only, hash-checked) once into ``<user cache>/mpy-unix/lib``
and mounted / put on ``sys.path`` from there; the runner script is copied next to it.

* :func:`discover` — the test files of ``micropython.test_glob`` (blocking, a thread).
* :func:`prepare_tools` — the tools folder: runner + ``unittest`` (the one download).
* :func:`image_present` / :func:`pull_image` — the image is pulled **only on the user's
  action**: :func:`run_tests` raises :class:`ImageMissing` and never pulls by itself.
* :func:`run_tests` — one run; every output line goes to ``emit`` as a
  :class:`~untitled3000.core.mpy_unittest.ParsedLine`; cancelling the awaiting task kills the
  process tree and, for docker, the named container (``--rm`` removes it).
* :func:`write_junit` — ``<project>/.untitled/local/mpy-tests.xml``.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import platform
import secrets
import uuid
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from untitled3000.core import mpy_unittest as ut
from untitled3000.core import mpy_unix as unix
from untitled3000.core import programs
from untitled3000.core.diagnostics import Diagnostic
from untitled3000.core.docker import cli_path
from untitled3000.core.jsonstore import atomic_write_bytes
from untitled3000.core.paths import cache_dir, package_data_dir
from untitled3000.services import process
from untitled3000.services.docker.cli import DockerCli, DockerError
from untitled3000.services.micropython.errors import MpyError
from untitled3000.services.micropython.mip import Mip

log = logging.getLogger(__name__)

TOOLS_NAME = "mpy-unix"
JUNIT_PATH = (".untitled", "local", "mpy-tests.xml")
IMAGE_SIZE_TEXT = "about 330 MB"
MAX_LINE_BYTES = 64 * 1024  # a longer output line is cut (the rest of it is dropped)
MAX_OUTPUT_BYTES = 16 * 1024 * 1024  # more output than this ends the run
COMPLETE_MARKER = ".complete"  # in lib/: unittest was fetched completely


class UnixTestError(MpyError):
    """The tests could not be run (``str(e)`` is user-presentable)."""


class ImageMissing(UnixTestError):
    """The docker image is not on this computer; the UI asks, then :func:`pull_image`."""

    def __init__(self, image: str) -> None:
        super().__init__(f"the MicroPython image {image} is not downloaded yet")
        self.image = image


@dataclass(frozen=True, slots=True)
class Request:
    project: Path
    sync_root: Path
    files: tuple[Path, ...]
    runner: str  # "docker" | "command"
    image: str
    command: str
    cli: DockerCli | None = None  # the docker route
    tools: Path | None = None  # None: the user cache
    emulated: bool | None = None  # None: from this computer's architecture
    timeout: float | None = None  # seconds for the whole run; None: no limit
    token: str = ""  # the run's marker token ("": a random one; tests fix it)


def tools_dir() -> Path:
    return cache_dir() / TOOLS_NAME


def is_arm_host() -> bool:
    return platform.machine().lower() in ("arm64", "aarch64")


# -- files -----------------------------------------------------------------------------------
def discover(project: Path, glob: str) -> list[Path]:
    """The files matching ``glob`` (relative to ``project``), sorted; a file that resolves
    outside the project (a link) is skipped. Raises :class:`UnixTestError` for a bad glob,
    no match or too many files. Blocking."""
    try:
        pattern = unix.valid_test_glob(glob)
    except unix.UnixError as e:
        raise UnixTestError(str(e)) from None
    real = Path(os.path.realpath(project))
    found: list[Path] = []
    try:
        for p in project.glob(pattern):
            if not p.is_file() or p.suffix != ".py":
                continue
            r = Path(os.path.realpath(p))
            if real not in r.parents:
                continue
            found.append(p)
    except (OSError, ValueError) as e:
        raise UnixTestError(f"micropython.test_glob {glob!r}: {e}") from None
    found.sort(key=lambda p: p.as_posix().casefold())
    if not found:
        raise UnixTestError(f"no test files match {glob} in {project.name}")
    if len(found) > unix.MAX_TEST_FILES:
        raise UnixTestError(
            f"{len(found)} files match {glob}: narrow micropython.test_glob "
            f"(at most {unix.MAX_TEST_FILES})"
        )
    return found


# -- tools -----------------------------------------------------------------------------------
def runner_source() -> bytes:
    return (package_data_dir() / "micropython" / (unix.RUNNER_FILE + ".txt")).read_bytes()


async def prepare_tools(
    mip: Mip, tools: Path | None = None, *, say: Callable[[str], None] | None = None
) -> bool:
    """Put the runner and ``lib/unittest`` into the tools folder; ``unittest`` is downloaded
    only when it is not there yet. Returns True when something was downloaded."""
    folder = tools or tools_dir()
    tell = say or (lambda _t: None)
    data = runner_source()
    target = folder / unix.RUNNER_FILE

    def write_runner() -> None:
        try:
            if target.is_file() and target.read_bytes() == data:
                return
            atomic_write_bytes(target, data, fsync=False)
        except OSError as e:
            raise UnixTestError(f"cannot write {target}: {e.strerror or e}") from None

    await asyncio.to_thread(write_runner)
    lib = folder / "lib"
    marker = lib / unix.UNITTEST_PACKAGE / COMPLETE_MARKER
    if await asyncio.to_thread(marker.is_file):
        return False
    tell(
        f"Downloading unittest (micropython-lib) once into {lib} - the tests themselves run "
        "without network access."
    )
    try:
        await mip.fetch_to(unix.UNITTEST_PACKAGE, lib, progress=tell)
    except MpyError as e:
        raise UnixTestError(f"unittest could not be downloaded: {e}") from None

    def done() -> None:  # only a complete package gets the marker: a partial one is repaired
        try:
            atomic_write_bytes(marker, b"", fsync=False)
        except OSError as e:
            raise UnixTestError(f"cannot write {marker}: {e.strerror or e}") from None

    await asyncio.to_thread(done)
    return True


# -- docker ----------------------------------------------------------------------------------
async def image_present(cli: DockerCli, image: str) -> bool:
    """Is ``image`` on this computer? :class:`UnixTestError` when docker cannot answer."""
    try:
        out = await cli.run(["image", "inspect", "--format", "{{.Id}}", image], check=False)
    except DockerError as e:
        raise UnixTestError(str(e)) from None
    if out.returncode == 0:
        return True
    err = out.stderr.decode("utf-8", "replace")
    low = err.lower()
    if "no such image" in low or "no such object" in low:
        return False
    first = next((ln.strip() for ln in err.splitlines() if ln.strip()), "")
    raise UnixTestError(first[:300] or f"docker exited with code {out.returncode}")


async def pull_image(
    cli: DockerCli, image: str, emit: Callable[[str], None], *, emulated: bool | None = None
) -> None:
    """``docker pull`` (the user confirmed); progress lines to ``emit``. ``emulated`` (None:
    this computer's architecture): the image is amd64 only, so an ARM host asks for it."""
    try:
        image = unix.check_image(image)
    except unix.UnixError as e:
        raise UnixTestError(str(e)) from None
    arm = is_arm_host() if emulated is None else emulated
    args = ["pull", *(["--platform", unix.PLATFORM] if arm else []), image]
    try:
        async for batch in cli.stream(args, merge_stderr=True, check=True):
            for line in batch:
                emit(line)
    except DockerError as e:
        raise UnixTestError(str(e)) from None


class OutputLimit(Exception):
    """The run printed more than :data:`MAX_OUTPUT_BYTES`."""


async def _merged(*streams: asyncio.StreamReader) -> AsyncIterator[str]:
    """Decoded lines of several streams in arrival order, until all ended. A line longer than
    :data:`MAX_LINE_BYTES` is cut (the rest up to its newline is dropped, so a stream without
    newlines cannot grow memory); the queue is bounded, so a slow consumer slows the process
    down instead of filling memory. More than :data:`MAX_OUTPUT_BYTES` raises
    :class:`OutputLimit`."""
    queue: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=256)

    async def pump(stream: asyncio.StreamReader) -> None:
        buf = b""
        skipping = False  # inside a line that was cut: drop it up to its newline
        try:
            while True:
                chunk = await stream.read(1 << 16)
                if not chunk:
                    break
                if skipping:
                    _, nl, chunk = chunk.partition(b"\n")
                    if not nl:
                        continue
                    skipping = False
                parts = (buf + chunk).split(b"\n")
                buf = parts.pop()
                for part in parts:
                    await queue.put(part[:MAX_LINE_BYTES].rstrip(b"\r"))
                if len(buf) > MAX_LINE_BYTES:
                    await queue.put(buf[:MAX_LINE_BYTES])
                    buf, skipping = b"", True
            if buf and not skipping:
                await queue.put(buf.rstrip(b"\r"))
        finally:
            await queue.put(None)

    tasks = [asyncio.create_task(pump(s)) for s in streams]
    total = 0
    try:
        open_streams = len(tasks)
        while open_streams:
            line = await queue.get()
            if line is None:
                open_streams -= 1
                continue
            total += len(line) + 1
            if total > MAX_OUTPUT_BYTES:
                raise OutputLimit
            yield line.decode("utf-8", "replace")
    finally:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


# -- running ---------------------------------------------------------------------------------
def container_name() -> str:
    return f"u3k-mpy-{uuid.uuid4().hex[:12]}"


async def run_tests(req: Request, emit: Callable[[ut.ParsedLine], None]) -> ut.RunReport:
    """Run the tests of ``req``; ``emit`` gets every line as it arrives. The report has the
    results, the summary and the exit code. Raises :class:`ImageMissing` /
    :class:`UnixTestError` before anything runs."""
    tools = req.tools or tools_dir()
    token = req.token or secrets.token_hex(8)  # markers without it are plain output
    list_name = f"files-{token}.txt"  # the test files, one per line (argv would be too long)
    name = ""
    cli = req.cli
    try:
        if req.runner == "docker":
            if cli is None:
                raise UnixTestError("docker is not available for this project")
            image = unix.check_image(req.image)  # before docker ever sees the name
            if not await image_present(cli, image):
                raise ImageMissing(image)
            layout = unix.container_layout(
                req.project,
                req.sync_root,
                req.files,
                tools,
                cli_path=lambda p: cli_path(p, cli.place),
                list_name=list_name,
            )
            name = container_name()
            emulated = is_arm_host() if req.emulated is None else req.emulated
            args = unix.docker_run_args(layout, image, name, emulated=emulated, token=token)
            argv, cwd = cli.argv(args)
            env = cli.process_env()
        else:
            words = unix.command_words(req.command)
            if programs.which(words[0]) is None:
                raise UnixTestError(
                    f"{words[0]} was not found: install MicroPython's unix port, set "
                    "micropython.unix_command, or use the docker runner"
                )
            layout = unix.command_layout(
                req.project, req.sync_root, req.files, tools, words=words, list_name=list_name
            )
            argv = unix.command_argv(words, layout, token=token)
            cwd, env = str(req.sync_root), None
    except (unix.UnixError, ValueError) as e:  # cli_path: a path docker cannot see
        raise UnixTestError(str(e)) from None
    parser = ut.RunParser(layout.mappers, token)
    rc: int | None = None
    list_path = tools / list_name
    try:
        await asyncio.to_thread(_write_list, list_path, layout.files)
    except OSError as e:
        raise UnixTestError(f"cannot write {list_path}: {e.strerror or e}") from None
    try:
        async with process.running(argv, cwd=cwd, env=env) as proc:
            assert proc.stdout is not None and proc.stderr is not None
            try:
                async with asyncio.timeout(req.timeout or None):
                    async for line in _merged(proc.stdout, proc.stderr):
                        emit(parser.feed(line))
                    rc = await proc.wait()
            except TimeoutError:
                parser.fatal = (
                    f"the tests did not finish within {req.timeout:g} s and were stopped "
                    "(micropython.test_timeout_s)"
                )
            except OutputLimit:
                parser.fatal = "output limit reached: the tests were stopped"
    except OSError as e:
        raise UnixTestError(f"{argv[0]} could not start: {e}") from None
    finally:
        if name and cli is not None:
            await asyncio.shield(_kill_container(cli, name))
        with contextlib.suppress(OSError):
            list_path.unlink()
    return parser.finish(rc)


def _write_list(path: Path, files: Sequence[str]) -> None:
    atomic_write_bytes(path, ("\n".join(files) + "\n").encode("utf-8"), fsync=False)


async def _kill_container(cli: DockerCli, name: str) -> None:
    """Make sure the named container is gone (a finished one is already removed: ``--rm``)."""
    with contextlib.suppress(Exception):
        await cli.run(["kill", name], timeout=10.0, check=False)


# -- Problems --------------------------------------------------------------------------------
PROBLEMS_SOURCE = "MicroPython tests"
PROBLEMS_SERVER = "micropython-tests"  # the key in the window's shared diagnostics store
MAX_PROBLEMS = 200


def problems_for(results: Sequence[ut.MpyTestResult]) -> dict[Path, list[Diagnostic]]:
    """One error per failing test, in the file (and on the line) its traceback names: the
    whole line, read from the file (blocking; a file that cannot be read gets an empty range).
    A failure without a local file has no row (it is in the output)."""
    from untitled3000.core.diagnostics import Severity
    from untitled3000.core.textpos import Pos, Span

    out: dict[Path, list[Diagnostic]] = {}
    texts: dict[Path, list[bytes]] = {}
    count = 0
    for r in results:
        if not r.failing or r.path is None:
            continue
        count += 1
        if count > MAX_PROBLEMS:
            break
        line = max(r.line, 1) - 1
        if r.path not in texts:
            try:
                texts[r.path] = r.path.read_bytes().splitlines()
            except OSError:
                texts[r.path] = []
        rows = texts[r.path]
        raw = rows[line] if line < len(rows) else b""
        width = len(raw.rstrip(b"\r\n"))
        indent = len(raw) - len(raw.lstrip())
        message = f"{r.id}: {r.message}" if r.message else r.id
        out.setdefault(r.path, []).append(
            Diagnostic(
                Span(Pos(line, min(indent, width)), Pos(line, width)),
                message,
                Severity.ERROR,
                source=PROBLEMS_SOURCE,
                code=r.outcome,
                server=PROBLEMS_SERVER,
            )
        )
    return out


# -- JUnit -----------------------------------------------------------------------------------
def junit_path(project: Path) -> Path:
    return project.joinpath(*JUNIT_PATH)


def write_junit(project: Path, results: Sequence[ut.MpyTestResult]) -> Path:
    """Write the results as ``<project>/.untitled/local/mpy-tests.xml``; blocking."""
    path = junit_path(project)
    try:
        atomic_write_bytes(path, ut.junit_xml(results), fsync=False)
    except OSError as e:
        raise UnixTestError(f"cannot write {path}: {e.strerror or e}") from None
    return path
