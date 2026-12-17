"""Run the project's tests under coverage.py and keep the report (``review.run_coverage``).

The producing side of the coverage marks of the diff tabs; stream D's provider reads what
this writes, in ``<project>/.untitled/local/coverage/`` (``core/project_state.py``):

* ``coverage.json`` — ``coverage json`` output;
* ``run.json`` — ``{"started": <epoch seconds>}``, the moment the tests started (a file saved
  after it is newer than the report);
* ``.coverage`` — the data file (``COVERAGE_FILE``), and, in parallel mode, the per-process
  files ``.coverage.<…>`` that ``coverage combine`` merges.

**Steps** (:func:`run_coverage`): a probe that coverage and pytest can be imported by the
project's Python (never installed: the message says how to add them; only coverage when the
test command is not pytest), ``<python> -m coverage run -m pytest <extra arguments>`` (or the
setting ``review.coverage_test_command``, e.g. ``python manage.py test``, see
:func:`with_test_command`), ``coverage combine`` when parallel data files exist, ``coverage
json``. The report is made when the tests end with 0 (passed) or 1 (tests failed); not when
they could not start / were interrupted / collected nothing (pytest: 2 to 5), nor when the run
was cancelled. A finished report replaces the old one atomically (``coverage.json`` first,
``run.json`` last: a reader that sees the new report with the old ``started`` only errs towards
"stale"); a failed or cancelled run leaves the old one.

**Where it runs** (:class:`Target`, the seam): :class:`LocalTarget` runs the project's Python
on this machine, :class:`WslTarget` inside the distribution of a ``\\\\wsl.localhost`` project
(``core/wsl.wsl_command``: its wrapper makes killing ``wsl.exe`` end the Linux processes too).
The Docker target (``services/review/coverage_docker``) implements the same protocol; it needs
the docker CLI (async), so :func:`resolve_target` answers a project whose Python is in a
container with :class:`DockerRequired` and the caller (the window's controller) resolves it
with ``coverage_docker.resolve_docker_target``.

The Python is the one the debugger would use (``services/dap/python.resolve_interpreter``:
project.json ``"python"``, ``.venv`` / ``venv``, ``python`` on PATH) with its environment
(``debuggee_env``) — but never the Python bundled with the editor nor the editor's own.

Blocking helpers (:func:`resolve_target`, :func:`prepare`) go to an executor; :func:`run_coverage`
is a coroutine for the ``AsyncRuntime``. wx-free.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import shlex
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal, Protocol

from untitled3000.core import project_state
from untitled3000.core.docker_pane import parse_command
from untitled3000.core.paths import wsl_parts
from untitled3000.core.review import coverage_command as cc
from untitled3000.core.wsl import WSL_EXE_ENV, is_service_error, wsl_command
from untitled3000.services.dap import build
from untitled3000.services.dap.python import Interpreter, debuggee_env, resolve_interpreter

log = logging.getLogger(__name__)

SUBDIR = "coverage"
REPORT = "coverage.json"
RUN_FILE = "run.json"
DATA_FILE = ".coverage"
#: the exit codes of the tests after which a report is made: 0 = all passed, 1 = some tests
#: failed (pytest, Django's ``manage.py test`` and unittest all end with 1 then); the same rule
#: for every target and every test command
REPORT_CODES = (0, 1)
#: how much of a captured step output (the probe) is kept: its tail
CAPTURE_LIMIT = 8000
#: environment of the tests (the programs inside WSL get it through ``wsl_command``)
RUN_ENV = {"PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8"}
#: prints the names of the modules the project's Python cannot import
PROBE = (
    "import importlib.util as u;"
    "print(' '.join(m for m in ('coverage', 'pytest') if u.find_spec(m) is None))"
)
#: the same for a command that is not pytest (``python manage.py test``): only coverage
PROBE_COVERAGE = "import importlib.util as u;print('' if u.find_spec('coverage') else 'coverage')"

type Emit = build.Emit


class CoverageError(Exception):
    """The run cannot start / the report cannot be made; ``str(e)`` is for the user."""


class DockerRequired(CoverageError):
    """The project's Python is in a container: :func:`resolve_target` cannot make the target
    (the docker CLI is async); ``coverage_docker.resolve_docker_target`` does."""


@dataclass(frozen=True, slots=True)
class Outcome:
    """How a run ended. ``kind``: ``"report"`` (made; ``tests_ok`` False = some tests failed),
    ``"cancelled"``, ``"failed"`` (no report; ``message`` says why). ``message`` of a report:
    a warning (``run.json`` could not be updated)."""

    kind: Literal["report", "cancelled", "failed"]
    message: str = ""
    tests_ok: bool = True


# == where the tests run ====================================================================
class Target(Protocol):
    """Where and with which Python the commands run (see the module docstring)."""

    @property
    def where(self) -> str:
        """Readable place and interpreter, e.g. ``C:\\demo\\.venv\\Scripts\\python.exe``."""
        ...

    @property
    def python(self) -> str: ...

    @property
    def cwd(self) -> str | None:
        """The folder the process starts in (None: inherited)."""
        ...

    def launch(
        self, args: Sequence[str], env: Mapping[str, str]
    ) -> tuple[list[str], dict[str, str]]:
        """``(argv, process environment)`` that run the project's Python with ``args`` and
        the extra environment ``env`` (paths in it are those of :meth:`path`)."""
        ...

    def path(self, host: Path) -> str:
        """``host`` (a path on this machine) as the program sees it."""
        ...

    @property
    def needs_pytest(self) -> bool:
        """Does the probe check that pytest can be imported (the tests are pytest's)?"""
        ...

    def tests_args(self, extra: Sequence[str]) -> list[str]:
        """The arguments of the tests step (after the interpreter); ``extra`` = the setting
        ``review.coverage_command``."""
        ...

    def install_hint(self, modules: Sequence[str]) -> str:
        """How the user adds the missing ``modules`` (the editor installs nothing)."""
        ...

    def start_failed(self, rc: int) -> str | None:
        """A message when the exit code ``rc`` of a step means the program could not be run
        (not that it ran and failed), else None."""
        ...

    async def terminate(self) -> None:
        """After a cancel: end what the last step started, where killing the local process
        did not (inside a container). Never raises."""
        ...


class PlainTarget:
    """Defaults of :class:`Target` for a target that runs ``python -m coverage run -m pytest``
    and ends with the process tree that was killed."""

    __slots__ = ()

    @property
    def needs_pytest(self) -> bool:
        return True

    def tests_args(self, extra: Sequence[str]) -> list[str]:
        return ["-m", "coverage", "run", "-m", "pytest", *extra]

    def install_hint(self, modules: Sequence[str]) -> str:
        python = getattr(self, "python", "python")
        return f"{python} -m pip install coverage pytest   (or: uv add --dev coverage pytest)"

    def start_failed(self, rc: int) -> str | None:
        return None

    async def terminate(self) -> None:
        return None


@dataclass(frozen=True, slots=True)
class LocalTarget(PlainTarget):
    """The project's Python on this machine."""

    python: str
    cwd: str | None
    base_env: Mapping[str, str]  # the process environment with the Python's venv applied
    command: cc.CoverageCommand | None = None  # review.coverage_test_command (None = pytest)

    @property
    def where(self) -> str:
        return self.python

    @property
    def needs_pytest(self) -> bool:
        return _needs_pytest(self.command)

    def tests_args(self, extra: Sequence[str]) -> list[str]:
        return _tests_args(self.command, extra)

    def launch(
        self, args: Sequence[str], env: Mapping[str, str]
    ) -> tuple[list[str], dict[str, str]]:
        return [self.python, *args], {**self.base_env, **env}

    def path(self, host: Path) -> str:
        return str(host)


@dataclass(frozen=True, slots=True)
class WslTarget(PlainTarget):
    """The project's Python inside a WSL distribution."""

    python: str  # the path / command inside the distribution
    distro: str
    linux_root: str
    wsl_exe: str
    command: cc.CoverageCommand | None = None  # review.coverage_test_command (None = pytest)

    @property
    def cwd(self) -> None:
        return None

    @property
    def needs_pytest(self) -> bool:
        return _needs_pytest(self.command)

    def tests_args(self, extra: Sequence[str]) -> list[str]:
        return _tests_args(self.command, extra)

    @property
    def where(self) -> str:
        return f"WSL {self.distro}: {self.python}"

    def launch(
        self, args: Sequence[str], env: Mapping[str, str]
    ) -> tuple[list[str], dict[str, str]]:
        argv = wsl_command(
            self.wsl_exe, self.distro, self.linux_root, [self.python, *args], env=env
        )
        return argv, {**os.environ, **WSL_EXE_ENV}

    def start_failed(self, rc: int) -> str | None:
        if is_service_error(rc):
            return f"wsl.exe could not run the command in {self.distro}"
        return None

    def path(self, host: Path) -> str:
        parts = wsl_parts(host)
        if parts is None or parts[0].casefold() != self.distro.casefold():
            raise CoverageError(f"{host} is not inside WSL {self.distro}")
        return parts[1]


def _needs_pytest(command: cc.CoverageCommand | None) -> bool:
    return command is None or command.pytest


def _tests_args(command: cc.CoverageCommand | None, extra: Sequence[str]) -> list[str]:
    """The tests step of a local / WSL target: the interpreter is the target's own (so only the
    arguments after it are taken from ``command``); ``extra`` goes to pytest only."""
    if command is None:
        return ["-m", "coverage", "run", "-m", "pytest", *extra]
    return [*command.args, *(extra if command.pytest else ())]


def parse_test_command(value: object) -> cc.CoverageCommand:
    """The setting ``review.coverage_test_command`` (``pytest``, ``python manage.py test``,
    ``python -m unittest``...) as the coverage command, by the rules of the Docker test
    command (POSIX quoting). The ``python`` in it is only a word: it means the project's
    Python the run resolved. :class:`CoverageError` says what is possible."""
    if not isinstance(value, str):
        raise CoverageError(
            'The setting review.coverage_test_command must be a string, for example "pytest" '
            'or "python manage.py test".'
        )
    try:
        return cc.coverage_args(parse_command(value))
    except (cc.UnsupportedCommand, ValueError) as e:
        raise CoverageError(f"review.coverage_test_command ({value}): {e}") from e


def with_test_command(target: Target, value: object) -> Target:
    """``target`` running the test command ``value`` (the setting): for this machine and WSL;
    a Docker target keeps its own ``test_command``. :class:`CoverageError` for a command that
    cannot run under coverage (before anything starts)."""
    if isinstance(target, LocalTarget | WslTarget):
        return replace(target, command=parse_test_command(value))
    return target


def parse_extra_args(value: object) -> list[str]:
    """The setting ``review.coverage_command``: pytest arguments as a list of strings (the
    exact argument vector: no shell, so no quoting rules that differ between Windows, POSIX
    and WSL). A string or any other value is a :class:`CoverageError`."""
    if value is None:
        return []
    if isinstance(value, list) and all(isinstance(a, str) for a in value):  # pyright: ignore[reportUnknownVariableType]
        return list(value)  # pyright: ignore[reportUnknownVariableType, reportUnknownArgumentType]
    raise CoverageError(
        "The setting review.coverage_command must be a list of strings, one per argument, "
        'for example ["-x", "tests/unit"].'
    )


def _read_python_setting(raw: Mapping[str, object]) -> object:
    value = raw.get("python")
    if isinstance(value, dict):
        value = value.get("interpreter")  # pyright: ignore[reportUnknownMemberType]
    return value if isinstance(value, str) and value.strip() else None


def resolve_target(
    root: Path,
    *,
    wsl_exe: str | None = None,
    search_path: str | None = None,
    base_env: Mapping[str, str] | None = None,
) -> Target:
    """The :class:`Target` of the project at ``root``; :class:`CoverageError` with a readable
    message when there is none. Blocking (reads project.json, checks files): call it off the GUI
    thread. ``search_path`` / ``base_env`` replace ``PATH`` / the process environment (tests)."""
    from untitled3000.core.docker import find_compose_file, project_docker
    from untitled3000.core.launch import LaunchError
    from untitled3000.core.plugin_backend import backend_transport
    from untitled3000.services.plugin_backend_transports import read_project

    raw = read_project(root)
    configured = _read_python_setting(raw)
    parts = wsl_parts(root)
    has_venv = any(os.path.lexists(root / n) for n in (".venv", "venv"))
    where = backend_transport(
        in_wsl=parts is not None,
        python_configured=configured is not None,
        docker_service=project_docker(raw).service,
        has_venv=has_venv,
        compose_present=find_compose_file(root) is not None,
    )
    if where == "docker":
        raise DockerRequired(
            "This project's Python is in a Docker container (the window starts the tests "
            'there). Set "python" in .untitled/project.json (or create a .venv) to run them '
            "on this machine."
        )
    if parts is not None:
        return _wsl_target(parts, configured, wsl_exe)
    try:
        interp = resolve_interpreter(
            root, project_python=raw.get("python"), search_path=search_path
        )
    except LaunchError as e:
        raise CoverageError(str(e)) from e
    if interp.source in ("bundled", "editor") or (
        interp.source == "path" and _is_editors_own(interp.path)
    ):
        raise CoverageError(
            "No Python found for this project: the tests need the project's own Python with "
            'coverage and pytest (set "python" in .untitled/project.json, create a .venv, or '
            "put python on PATH). The editor's own Python is never used for this."
        )
    return _local_target(interp, root, base_env)


def _is_editors_own(exe: str) -> bool:
    """Is ``exe`` the editor's own interpreter, or inside the editor's own virtual
    environment? ``python`` on the editor's ``PATH`` can be (``uv run untitled3000`` puts its
    venv first); a project must never get that one by accident."""
    try:
        if os.path.samefile(exe, sys.executable):
            return True
    except OSError:
        pass
    if sys.prefix == sys.base_prefix:
        return False
    own = os.path.normcase(os.path.realpath(sys.prefix))
    return os.path.normcase(os.path.realpath(exe)).startswith(own + os.sep) or (
        os.path.normcase(os.path.realpath(os.path.dirname(exe))).startswith(own + os.sep)
    )


def _local_target(interp: Interpreter, root: Path, base_env: Mapping[str, str] | None) -> Target:
    env = dict(os.environ if base_env is None else base_env)
    return LocalTarget(interp.path, str(root), _apply(env, debuggee_env(interp, env)))


def _apply(env: dict[str, str], changes: Mapping[str, str | None]) -> dict[str, str]:
    for k, v in changes.items():
        for key in [e for e in env if os.path.normcase(e) == os.path.normcase(k)]:
            del env[key]
        if v is not None:
            env[k] = v
    return env


def _wsl_target(parts: tuple[str, str], configured: object, wsl_exe: str | None) -> Target:
    from untitled3000.core.paths import wsl_path
    from untitled3000.core.plugin_backend import project_python, python_candidates
    from untitled3000.services.wsl import find_wsl

    distro, linux_root = parts
    exe = wsl_exe or find_wsl()
    if exe is None:
        raise CoverageError("wsl.exe not found (the project is inside WSL)")
    files: set[str] = set()
    dirs: set[str] = set()
    for c in python_candidates(linux_root, configured, windows=False):
        p = wsl_path(distro, c)
        if p.is_dir():
            dirs.add(c)
        elif os.path.lexists(p):  # a venv's python is a symlink
            files.add(c)
    choice = project_python(linux_root, configured, files=files, dirs=dirs, windows=False)
    python = choice.path or choice.command
    if python is None:
        if choice.error == "not_found":
            raise CoverageError(f'project.json "python": not found in {distro}: {configured!r}')
        raise CoverageError(
            f'No project Python in {distro}:{linux_root} (a .venv, or "python" in '
            ".untitled/project.json; the editor never installs one)"
        )
    return WslTarget(python, distro, linux_root, exe)


# == the run ================================================================================
def prepare(root: Path) -> Path:
    """The output folder ``<root>/.untitled/local/coverage`` (made, with the self-ignoring
    ``.gitignore`` above it). Blocking. :class:`CoverageError` for a folder that cannot hold
    local state (a share, a drive root, a link) or cannot be written."""
    if not project_state.eligible(root):
        raise CoverageError(
            "The coverage report is kept in the project's .untitled/local folder, which this "
            "folder cannot have (a network share, a drive root or the home folder)."
        )
    try:
        return project_state.ensure_local_dir(root, SUBDIR) / SUBDIR
    except OSError as e:
        raise CoverageError(f"Cannot create the coverage folder: {e}") from e


def _clear_data(out: Path) -> None:
    """Remove the data files of an earlier run (the old report stays). Blocking."""
    try:
        parts = [p for p in out.iterdir() if p.name.startswith(DATA_FILE)]
    except OSError:
        return
    for p in parts:
        with contextlib.suppress(OSError):
            p.unlink()


def _has_parts(out: Path) -> bool:
    """Did a parallel run leave ``.coverage.<...>`` files? Blocking."""
    try:
        return any(p.name.startswith(DATA_FILE + ".") for p in out.iterdir())
    except OSError:
        return False


def _fresh(path: Path) -> None:
    """Make room for a file we write: whatever is there (a link included) is removed first,
    so a link planted at the name is never written through. Blocking."""
    with contextlib.suppress(FileNotFoundError):
        path.unlink()


def _write_started(path: Path, started: float) -> None:
    _fresh(path)
    with path.open("x", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps({"started": started}) + "\n")


def _replace(src: Path, dst: Path) -> None:
    """``os.replace`` with a short retry: on Windows a reader holding ``dst`` open (the
    provider, an antivirus scan) makes it fail with ``PermissionError`` for a moment.
    Blocking (up to about a second): run it in a thread."""
    for attempt in range(10):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt == 9:
                raise
            time.sleep(0.1)


def _publish(new_report: Path, new_run: Path, report: Path, run_file: Path) -> str:
    """Put the report in place, the report first and ``started`` last (a reader that sees the
    new report with the old ``started`` only errs towards "stale"). Returns "" or a warning
    when only ``run.json`` could not be replaced; ``OSError`` when the report could not."""
    _replace(new_report, report)
    try:
        _replace(new_run, run_file)
    except OSError as e:
        return (
            f"The new coverage report is in place but run.json could not be updated ({e}): "
            "the marks may look older than they are."
        )
    return ""


def _cleanup(*paths: Path) -> None:
    for p in paths:
        with contextlib.suppress(OSError):
            p.unlink()


def _tail(text: str, limit: int = CAPTURE_LIMIT) -> str:
    return text[-limit:]


def _tests_message(rc: int, *, pytest: bool = True) -> str:
    if not pytest:
        return f"the tests run ended with exit code {rc}"
    return {
        2: "pytest was interrupted before the tests ran (collection errors, or it was stopped)",
        3: "pytest hit an internal error",
        4: "pytest could not start: the command line is wrong (check review.coverage_command)",
        5: "pytest collected no tests",
    }.get(rc, f"the tests run ended with exit code {rc}")


def _command_text(target: Target, args: Sequence[str]) -> str:
    shown = [target.python, *args]
    return (
        shlex.join(shown)
        if os.name != "nt"
        else " ".join(f'"{a}"' if " " in a else a for a in shown)
    )


async def run_coverage(
    target: Target,
    out: Path,
    extra_args: Sequence[str],
    *,
    emit: Emit,
    stop: asyncio.Event,
    clock: Callable[[], float] = time.time,
) -> Outcome:
    """Run the steps of the module docstring in ``out`` (:func:`prepare`). Output goes to
    ``emit(category, text)``; ``stop`` set kills the running process tree and ends the run
    with ``Outcome("cancelled")``. Never raises for a failing step (``Outcome("failed")``)."""
    report, run_file = out / REPORT, out / RUN_FILE
    new_report, new_run = out / (REPORT + ".new"), out / (RUN_FILE + ".new")
    data = out / DATA_FILE
    env = {**RUN_ENV, "COVERAGE_FILE": target.path(data)}

    async def io[T](fn: Callable[..., T], *a: object) -> T:
        """File work in a thread: the shared loop never waits for a disk (a WSL share)."""
        return await asyncio.to_thread(fn, *a)

    async def step(
        args: Sequence[str], *, show: bool = True, capture: bool = False
    ) -> tuple[int | None, str]:
        """``(exit code | None when stopped, the tail of the output when capture)``; the
        output goes to ``emit`` when ``show``; raises ``OSError``."""
        nonlocal answer
        argv, penv = target.launch(args, env)
        kept = answer = ""

        def sink(category: str, text: str) -> None:
            nonlocal kept, answer
            if capture:
                kept = _tail(kept + text)
                if category == "stdout":
                    answer = _tail(answer + text)
            if show:
                emit(category, text)

        if show:
            emit("console", f"> {_command_text(target, args)}\n")
        try:
            rc = await build.run_build(argv, cwd=target.cwd, env=penv, emit=sink, stop=stop)
        except BaseException:
            with contextlib.suppress(BaseException):
                await asyncio.shield(target.terminate())
            raise
        if rc is None:  # cancelled: killing the local process may not end the tests
            await target.terminate()
            return rc, kept
        failed = target.start_failed(rc)
        if failed is not None:
            raise OSError(failed)
        return rc, kept

    answer = ""  # what the last captured step wrote to stdout
    if stop.is_set():
        return Outcome("cancelled")
    try:
        # 1. can the project's Python import coverage and pytest? It prints the missing
        # names on its last line of stdout (``docker compose run`` tells its progress on
        # stderr, which may arrive later).
        try:
            probe = PROBE if target.needs_pytest else PROBE_COVERAGE
            rc, text = await step(["-c", probe], show=False, capture=True)
        except OSError as e:
            return Outcome("failed", f"Cannot start {target.where}: {e}")
        if rc is None:
            return Outcome("cancelled")
        lines = answer.splitlines()
        last = lines[-1].split() if lines else None
        if rc != 0 or last is None or not set(last) <= {"coverage", "pytest"}:
            said = [ln.strip() for ln in text.splitlines() if ln.strip()] or ["(no output)"]
            more = "\n" + text.strip() if len(said) > 1 else ""
            return Outcome(  # its first line, the one of the error bar, names the cause
                "failed",
                f"{target.where} did not run the check for coverage and pytest "
                f"(exit code {rc}): {said[-1]}{more}",
            )
        if last:
            return Outcome(
                "failed",
                f"{' and '.join(last)} not available in {target.where}. Add "
                f"{'it' if len(last) == 1 else 'them'} to the project's environment yourself "
                f"(the editor installs nothing), for example:\n  {target.install_hint(last)}",
            )
        # 2. the tests
        await io(_clear_data, out)
        started = clock()
        try:
            await io(_write_started, new_run, started)
        except OSError as e:
            return Outcome("failed", f"Cannot write in the coverage folder: {e}")
        try:
            rc, _ = await step(target.tests_args(extra_args))
        except OSError as e:
            return Outcome("failed", f"Cannot start {target.where}: {e}")
        if rc is None:
            return Outcome("cancelled")
        if rc not in REPORT_CODES:
            return Outcome(
                "failed", f"No coverage report: {_tests_message(rc, pytest=target.needs_pytest)}."
            )
        tests_ok = rc == 0
        # 3. parallel mode: one data file per process
        if await io(_has_parts, out):
            rc, _ = await step(["-m", "coverage", "combine"])
            if rc is None:
                return Outcome("cancelled")
            if rc != 0:
                return Outcome("failed", "No coverage report: coverage combine failed.")
        # 4. the report (--fail-under=0: a [report] fail_under must not fail this step;
        # -i: a source file that vanished since the run must not either)
        try:
            await io(_fresh, new_report)
        except OSError as e:
            return Outcome("failed", f"Cannot write in the coverage folder: {e}")
        args = ["-m", "coverage", "json", "-i", "--fail-under=0", "-o", target.path(new_report)]
        rc, _ = await step(args)
        if rc is None:
            return Outcome("cancelled")
        if rc != 0 or not await io(new_report.is_file):
            return Outcome("failed", "No coverage report: coverage json failed (no data?).")
        # 5. put the report in place (not after a cancel that came while we were busy)
        if stop.is_set():
            return Outcome("cancelled")
        try:
            warning = await io(_publish, new_report, new_run, report, run_file)
        except OSError as e:
            return Outcome("failed", f"Cannot store the coverage report: {e}")
        return Outcome("report", warning, tests_ok=tests_ok)
    finally:
        # a thread that finishes after a cancel is fine: it only removes our own temp files
        with contextlib.suppress(BaseException):
            await asyncio.shield(asyncio.to_thread(_cleanup, new_report, new_run))
