"""Asyncio subprocess helpers: no console windows, chunked line streaming, tree kill.

* :func:`spawn` starts a process with pipes. On Windows it passes ``CREATE_NO_WINDOW`` (a GUI
  app must never flash console windows); on POSIX the child gets its own session so the whole
  process group can be killed.
* :func:`iter_lines` reads a stream in large chunks and yields *batches* of complete lines
  (``bytes`` without the trailing ``\\n``/``\\r\\n``). Unlike ``StreamReader.readline`` it has
  no line-length limit (minified files produce multi-MB ``rg --json`` lines) and costs one
  ``await`` per chunk instead of one per line.
* :func:`kill_tree` / :func:`running` guarantee the child (and its children) die when the
  awaiting task is cancelled, times out or fails.
* :func:`run` is the simple "run to completion, collect output, with timeout" helper.
* A bare program name (``"docker"``) is looked up on ``PATH`` by
  :func:`untitled3000.core.programs.which` before the process starts — never in the current
  directory, where Windows' ``CreateProcess`` would look first.

Must be used on a loop that supports subprocesses (the default Proactor loop on Windows,
which is what :class:`~untitled3000.core.async_bridge.AsyncRuntime` creates).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import signal
import subprocess
import sys
import weakref
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from untitled3000.core import programs
from untitled3000.core.cmd_quote import batch_program, cmd_arg

log = logging.getLogger(__name__)

IS_WINDOWS = sys.platform == "win32"
CHUNK_SIZE = 1 << 16
_REAP_GRACE = 0.05  # s to wait for an already-exited child to be reaped before killing

Process = asyncio.subprocess.Process


def _creation_kwargs() -> dict[str, object]:
    if IS_WINDOWS:
        return {"creationflags": subprocess.CREATE_NO_WINDOW}
    return {"start_new_session": True}


def popen_kwargs() -> dict[str, object]:
    """Keyword args for *synchronous* ``subprocess`` calls with the same guarantees."""
    return _creation_kwargs()


async def spawn(
    argv: Sequence[str],
    *,
    cwd: str | os.PathLike[str] | None = None,
    env: Mapping[str, str] | None = None,
    stdin: bool = False,
    stdout: bool = True,
    stderr: bool = True,
) -> Process:
    """Start ``argv`` with the requested pipes (others go to ``DEVNULL``).

    On Windows the child is put into a job object so :func:`kill_tree` can kill its whole
    tree instantly (``taskkill /T`` is the slow fallback, ~1.8 s). A program that is a batch
    file (``.cmd`` / ``.bat``: npm and Composer shims) runs through ``cmd.exe``, which parses
    the command line itself: every argument is quoted for it (:func:`batch_line`), so ``&``,
    ``|``, ``%`` or quotes in an argument (a file name) never start a second command.
    """
    pipe, null = asyncio.subprocess.PIPE, asyncio.subprocess.DEVNULL
    args = absolute_argv(argv, env)
    common: dict[str, Any] = {
        "cwd": cwd,
        "env": dict(env) if env is not None else None,
        "stdin": pipe if stdin else null,
        "stdout": pipe if stdout else null,
        "stderr": pipe if stderr else null,
        **_creation_kwargs(),
    }
    if IS_WINDOWS and is_batch(args[0]):
        # a relative program is made absolute against the child's cwd (the line starts with
        # its path; the short-path lookup runs in our own cwd)
        args[0] = os.path.abspath(os.path.join(os.fspath(cwd) if cwd else os.getcwd(), args[0]))
        # subprocess runs `%ComSpec% /c "<line>"`; cmd.exe drops exactly the outer quotes
        proc = await asyncio.create_subprocess_shell(batch_line(args, _short_path), **common)
    else:
        proc = await asyncio.create_subprocess_exec(*args, **common)
    if IS_WINDOWS:
        _attach_job(proc)
    return proc


def _short_path(path: str) -> str | None:
    from untitled3000.platform.winshort import short_path

    return short_path(path)


def is_batch(program: str) -> bool:
    """A Windows batch file, run through ``cmd.exe``."""
    return program.lower().endswith((".cmd", ".bat"))


#: an argument made only of these reaches a batch file the same with or without quotes
_BATCH_PLAIN = re.compile(r"[A-Za-z0-9_\-.:/\\=+,@#~\[\]{}]+")


def batch_line(argv: Sequence[str], short_path: Callable[[str], str | None] | None = None) -> str:
    """The command line of a batch file for ``cmd.exe /c``: the program written bare with
    its special characters escaped (``batch_program``: the batch file sees its real folder in
    ``%~dp0``) and every argument that is not plain text quoted for ``cmd``
    (``core/cmd_quote.py``) — a plain argument stays bare, as ``subprocess`` writes it, so a
    batch file reading ``%1`` sees ``--version``, not ``"--version"``. A program folder with
    ``&``, ``^``, ``|``, ``<`` or ``>`` (a batch file parses its own folder again, npm shims
    do ``SET dp0=%~dp0``) is replaced by its ``short_path``; ``ValueError`` (readable) when
    there is none, and for a line break or NUL."""
    head, *rest = argv
    return " ".join(
        [
            batch_program(head, short_path),
            *(a if _BATCH_PLAIN.fullmatch(a) else cmd_arg(a) for a in rest),
        ]
    )


def absolute_argv(argv: Sequence[str], env: Mapping[str, str] | None = None) -> list[str]:
    """``argv`` with a bare program name replaced by its absolute path on ``PATH`` (of
    ``env`` when given). Raises ``FileNotFoundError`` when it is not there."""
    out = list(argv)
    if out and not os.path.dirname(out[0]):
        search = None
        if env is not None:
            search = env.get("PATH") or env.get("Path")
        found = programs.which(out[0], path=search) or (
            programs.which(out[0]) if search is not None else None
        )
        if found is None:
            raise FileNotFoundError(2, f"{out[0]}: program not found on PATH", out[0])
        out[0] = found
    return out


def system_program(name: str) -> str:
    """Windows: the program ``name`` (``taskkill.exe``, ``explorer.exe`` …) in the Windows
    folder (``System32``, then the folder itself) when it exists, else ``name``."""
    root = os.environ.get("SYSTEMROOT") or r"C:\Windows"
    for sub in ("System32", ""):
        p = os.path.join(root, sub, name) if sub else os.path.join(root, name)
        if os.path.isfile(p):
            return p
    return name


async def spawn_shell(
    command: str,
    *,
    cwd: str | os.PathLike[str] | None = None,
    env: Mapping[str, str] | None = None,
) -> Process:
    """Like :func:`spawn` (stdout + stderr piped, no stdin) for a shell command line:
    ``cmd.exe /c`` on Windows (the line is passed verbatim), ``/bin/sh -c`` elsewhere."""
    pipe = asyncio.subprocess.PIPE
    proc = await asyncio.create_subprocess_shell(
        command,
        cwd=cwd,
        env=dict(env) if env is not None else None,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=pipe,
        stderr=pipe,
        **_creation_kwargs(),  # pyright: ignore[reportArgumentType]
    )
    if IS_WINDOWS:
        _attach_job(proc)
    return proc


_jobs: weakref.WeakKeyDictionary[Process, Any] = weakref.WeakKeyDictionary()


def _attach_job(proc: Process) -> None:
    try:
        from untitled3000.platform.winjob import ProcessJob

        _jobs[proc] = ProcessJob(proc.pid)
    except OSError:
        log.debug("could not assign pid %s to a job object", proc.pid, exc_info=True)


async def iter_lines(
    stream: asyncio.StreamReader, *, chunk_size: int = CHUNK_SIZE
) -> AsyncIterator[list[bytes]]:
    """Yield batches of complete lines (terminators stripped); a final partial line too."""
    pending: list[bytes] = []  # pieces of an unfinished line (joined once: no O(n^2) copies)
    while True:
        chunk = await stream.read(chunk_size)
        if not chunk:
            break
        if b"\n" not in chunk:
            pending.append(chunk)
            continue
        if pending:
            pending.append(chunk)
            chunk = b"".join(pending)
            pending = []
        lines = chunk.split(b"\n")
        tail = lines.pop()
        if tail:
            pending.append(tail)
        yield [ln[:-1] if ln.endswith(b"\r") else ln for ln in lines]
    if pending:
        tail = b"".join(pending)
        yield [tail[:-1] if tail.endswith(b"\r") else tail]


async def read_capped(stream: asyncio.StreamReader, limit: int) -> bytes:
    """Read ``stream`` to its end and return the first ``limit`` bytes.

    For a pipe the process may write more to than we want to keep (stderr): reading only
    ``limit`` bytes and stopping leaves the pipe full, and the process blocks on its next
    write forever."""
    kept = bytearray()
    while chunk := await stream.read(CHUNK_SIZE):
        if len(kept) < limit:
            kept += chunk[: limit - len(kept)]
    return bytes(kept)


async def kill_tree(proc: Process, *, tree: bool = True) -> None:
    """Kill ``proc`` (and, with ``tree``, its descendants) and reap it. Never raises."""
    if proc.returncode is not None:
        # Exited by itself (e.g. a language server after "exit", a plugin backend after
        # $/shutdown): still end what is left of its tree — POSIX: its process group, which
        # outlives the leader while a member lives (and keeps the id from being reused);
        # Windows: the job, whose handle is released now too (a job object left to the
        # garbage collector at interpreter exit fails in ProcessJob.__del__).
        if not IS_WINDOWS:
            if tree:
                with contextlib.suppress(OSError):
                    os.killpg(proc.pid, signal.SIGKILL)  # pyright: ignore[reportAttributeAccessIssue]
            return
        job = _jobs.pop(proc, None)
        if job is not None:
            with contextlib.suppress(OSError):
                if tree:
                    job.terminate()
                job.close()
        return
    try:
        if IS_WINDOWS:
            job = _jobs.pop(proc, None)
            if tree and not (job is not None and job.terminate()):
                await _taskkill(proc.pid)
            if proc.returncode is None:
                proc.kill()
        elif tree:
            try:
                os.killpg(proc.pid, signal.SIGKILL)  # pyright: ignore[reportAttributeAccessIssue]
            except ProcessLookupError, PermissionError:
                proc.kill()
        else:
            proc.kill()
    except ProcessLookupError:
        pass
    except OSError:
        log.debug("kill failed for pid %s", proc.pid, exc_info=True)
    # Since 3.12 Process.wait() also waits for the pipes to close. A pipe whose reader stopped
    # reading (cancelled consumer, full StreamReader buffer → reading paused) never sees EOF,
    # so wait() would hang forever: close the transport (drops unread output) first.
    transport = getattr(proc, "_transport", None)
    if transport is not None:
        with contextlib.suppress(Exception):
            transport.close()
    with contextlib.suppress(Exception):
        await asyncio.wait_for(asyncio.shield(proc.wait()), 10.0)


async def _taskkill(pid: int) -> None:
    try:
        tk = await asyncio.create_subprocess_exec(
            system_program("taskkill.exe"),
            "/F",
            "/T",
            "/PID",
            str(pid),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            **_creation_kwargs(),  # pyright: ignore[reportArgumentType]
        )
        await asyncio.wait_for(asyncio.shield(tk.wait()), 5.0)
    except OSError, TimeoutError:
        log.debug("taskkill failed for pid %s", pid, exc_info=True)


@contextlib.asynccontextmanager
async def running(
    argv: Sequence[str],
    *,
    cwd: str | os.PathLike[str] | None = None,
    env: Mapping[str, str] | None = None,
    stdin: bool = False,
    stderr: bool = True,
    tree: bool = True,
) -> AsyncIterator[Process]:
    """``async with running(argv) as proc:`` — the process is killed if still alive on exit
    (normal exit included: leaving the block early means "I'm done with it")."""
    proc = await spawn(argv, cwd=cwd, env=env, stdin=stdin, stderr=stderr)
    try:
        yield proc
    except BaseException:
        # shield: the kill must complete even when we are being cancelled
        await asyncio.shield(kill_tree(proc, tree=tree))
        raise
    if proc.returncode is None:
        # The process may have exited without asyncio having noticed yet (stdout at EOF):
        # give it a moment before resorting to a kill.
        try:
            await asyncio.wait_for(asyncio.shield(proc.wait()), _REAP_GRACE)
        except BaseException as e:
            await asyncio.shield(kill_tree(proc, tree=tree))
            if not isinstance(e, TimeoutError):
                raise


@dataclass(frozen=True, slots=True)
class CompletedProcess:
    argv: tuple[str, ...]
    returncode: int
    stdout: bytes
    stderr: bytes


async def run(
    argv: Sequence[str],
    *,
    cwd: str | os.PathLike[str] | None = None,
    env: Mapping[str, str] | None = None,
    input: bytes | None = None,
    timeout: float | None = None,
    tree: bool = True,
) -> CompletedProcess:
    """Run to completion and collect output. Raises ``TimeoutError`` (process tree killed)."""
    async with running(argv, cwd=cwd, env=env, stdin=input is not None, tree=tree) as proc:
        out, err = await asyncio.wait_for(proc.communicate(input), timeout)
        rc = proc.returncode if proc.returncode is not None else await proc.wait()
    return CompletedProcess(tuple(argv), rc, out or b"", err or b"")
