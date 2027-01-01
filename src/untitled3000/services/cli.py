r"""The one place that runs a command-line program to completion (``docs/dev/cli-runner.md``).

git (:mod:`untitled3000.services.git.runner`), gh / glab
(:mod:`untitled3000.services.forge.runner`) and docker (:mod:`untitled3000.services.docker.cli`)
all go through :meth:`CliRunner.run`. What differs between them — the environment, the
``wsl.exe`` wrapping of the argv, the fall-back to the Windows program, which error type a
failure becomes — stays with the caller, who hands over a ready :class:`Launch`. What is
the same lives here:

* the process comes from :mod:`untitled3000.services.process` (no console window, job
  object, the whole tree killed on timeout, cancellation or an early exit of the block);
* ``timeout`` (None = no limit), ``input`` on stdin, optional ``max_output`` (stdout is cut
  and the program stopped) or a custom ``communicate`` (git's progress parsing);
* a record in a :class:`~untitled3000.services.git.commandlog.CommandLog` (start, end, state
  ``ok`` / ``failed`` / ``timeout`` / ``cancelled``) with credentials removed
  (:func:`redact`): ``https://user:secret@host``, ``--token x``, ``Authorization: Bearer x``,
  well-known token prefixes;
* :meth:`CliRunner.stream`: the same for a program whose stdout is read while it runs
  (``git log`` of a large history), cancellable by closing the iterator;
* typed failures the caller maps to its own errors: :class:`CliTimeout`, :class:`CliNotFound`
  (``FileNotFoundError``), :class:`CliStartError` (any other ``OSError``);
* :func:`wsl_failure`: did ``wsl.exe`` itself fail (the program never started)?

Runs on the AsyncRuntime loop (any asyncio loop that supports subprocesses).
"""

from __future__ import annotations

import asyncio
import contextlib
import re
import time
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from untitled3000.core.wsl import decode_wsl_output, is_service_error
from untitled3000.services import process

if TYPE_CHECKING:  # the log is only handed in: importing it here would loop through git/__init__
    from untitled3000.services.git.commandlog import CommandLog, CommandRecord, CommandState

REDACTED = "***"

# Every pattern is anchored at a word boundary and bounded, and the text is cut before it
# is searched (MAX_ARG / MAX_STDERR): a long run of word characters must stay linear.
_URL_CREDENTIALS_RE = re.compile(
    r"(?<![A-Za-z0-9+.-])(?P<scheme>[A-Za-z][A-Za-z0-9+.-]{0,31}://)[^/\s@:]{0,256}:[^/\s@]{0,256}@"
)
_SECRET_FLAG_RE = re.compile(
    r"(?<![A-Za-z0-9_.-])(?P<key>(?:--)?(?:[A-Za-z0-9]{1,24}_){0,3}"
    r"(?:token|password|passwd|secret)[=:][ \t]{0,8})(?P<value>\S+)",
    re.IGNORECASE,
)
_AUTH_HEADER_RE = re.compile(
    r"(?P<key>authorization:[ \t]{0,8}(?:(?:bearer|basic|token)[ \t]{1,8})?)(?P<value>\S+)",
    re.IGNORECASE,
)
_TOKEN_RE = re.compile(
    r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|glpat-[A-Za-z0-9_-]{16,})"
)
_SECRET_OPTIONS = frozenset({"--token", "--password", "--with-token"})
MAX_ARG = 4096  # characters of one logged argument (the rest is cut, marked "…")
MAX_STDERR = 4000  # characters of stderr looked at (the log keeps fewer)
STREAM_STDERR_BYTES = 1 << 20  # bytes of stderr kept while a program is streamed


def redact(text: str) -> str:
    """``text`` with credentials replaced by ``***`` (for logs, never for running). Callers
    cut long texts first (:func:`redact_argv`, the stderr tail)."""
    text = _URL_CREDENTIALS_RE.sub(lambda m: m.group("scheme") + REDACTED + "@", text)
    text = _AUTH_HEADER_RE.sub(lambda m: m.group("key") + REDACTED, text)
    text = _SECRET_FLAG_RE.sub(lambda m: m.group("key") + REDACTED, text)
    return _TOKEN_RE.sub(REDACTED, text)


def _redact_arg(arg: object) -> str:
    text = str(arg)
    if len(text) > MAX_ARG:
        text = text[:MAX_ARG] + "…"
    return redact(text)


def redact_argv(argv: Sequence[str]) -> tuple[str, ...]:
    """:func:`redact` on every argument (each cut at :data:`MAX_ARG` characters); the
    argument after ``--token`` / ``--password`` … is replaced as a whole."""
    out: list[str] = []
    hide = False
    for a in argv:
        out.append(REDACTED if hide else _redact_arg(a))
        hide = a in _SECRET_OPTIONS
    return tuple(out)


class CliError(Exception):
    """Base of the failures :meth:`CliRunner.run` raises (callers map them)."""


class CliTimeout(CliError):
    def __init__(self, timeout: float) -> None:
        self.timeout = timeout
        super().__init__(f"timed out after {timeout:g} s")


class CliNotFound(CliError):
    """``FileNotFoundError`` while starting (the program or, for ``wsl.exe``, the launcher)."""

    def __init__(self, cause: OSError) -> None:
        self.cause = cause
        super().__init__(str(cause))


class CliStartError(CliError):
    """Any other ``OSError`` while starting or talking to the process, or an argument no
    process can get (``ValueError``: a line break or NUL in a batch file's argument)."""

    def __init__(self, cause: OSError | ValueError) -> None:
        self.cause = cause
        super().__init__(str(cause))


class CliExit(CliError):
    """A streamed program ended with a non-zero exit code (:meth:`CliRunner.stream`)."""

    def __init__(self, returncode: int, stderr: bytes) -> None:
        self.returncode = returncode
        self.stderr = stderr
        super().__init__(f"exit code {returncode}")


@dataclass(frozen=True, slots=True)
class Launch:
    """One process to start."""

    argv: Sequence[str]
    cwd: str | None  # None: the current folder (wsl.exe: the Windows cwd does not matter)
    env: Mapping[str, str] | None  # None: inherit
    # the log: ``log_cwd`` is what the user asked for (also when ``cwd`` is None)
    log_cwd: str
    display: Sequence[str] | None = None  # the command as typed (non-git, WSL)
    wsl: tuple[str, str] | None = None  # (distro, Linux cwd) of a command run inside WSL


@dataclass(frozen=True, slots=True)
class CliResult:
    returncode: int
    stdout: bytes
    stderr: bytes
    duration: float  # seconds
    cut: bool = False  # ``max_output`` was exceeded: stdout holds the first bytes only


#: ``(process, input) -> (stdout, stderr, cut)``; replaces ``communicate`` (git: progress).
type Communicate = Callable[[process.Process, bytes | None], Awaitable[tuple[bytes, bytes, bool]]]


async def feed(proc: process.Process, input: bytes | None) -> None:
    """Write ``input`` to the process and close its stdin."""
    if proc.stdin is None:
        return
    with contextlib.suppress(BrokenPipeError, ConnectionResetError):
        if input:
            proc.stdin.write(input)
            await proc.stdin.drain()
        proc.stdin.close()


async def communicate_capped(
    proc: process.Process, input: bytes | None, limit: int
) -> tuple[bytes, bytes, bool]:
    """Like ``communicate``, but at most ``limit`` bytes of stdout: ``(stdout, stderr,
    cut)``; cut, the process may still run (the caller ends it)."""
    assert proc.stdout is not None and proc.stderr is not None
    writer = asyncio.ensure_future(feed(proc, input))
    err = asyncio.ensure_future(proc.stderr.read())
    buf = bytearray()
    try:
        while chunk := await proc.stdout.read(process.CHUNK_SIZE):
            buf += chunk
            if len(buf) > limit:
                return bytes(buf[:limit]), b"", True
        await writer
        return bytes(buf), await err, False
    finally:
        for side in (writer, err):  # still running only when cut or cancelled
            side.cancel()


def wsl_failure(result: CliResult) -> str | None:
    """Why ``wsl.exe`` itself failed (distribution unregistered, service broken …: the
    program never started), None when the exit code is the program's own."""
    if not is_service_error(result.returncode):
        return None
    out, err = decode_wsl_output(result.stdout).strip(), decode_wsl_output(result.stderr).strip()
    lines = (out or err).splitlines()
    return lines[0] if lines else f"wsl.exe exit code {result.returncode:#x}"


class CliRunner:
    """Runs programs for one tool family; ``log`` None = nothing is recorded."""

    def __init__(self, log: CommandLog | None = None) -> None:
        self.log = log

    def _start(self, launch: Launch, write: bool, input: bytes | None) -> CommandRecord | None:
        if self.log is None:
            return None
        return self.log.start(
            redact_argv(launch.argv),
            launch.log_cwd,
            write=write,
            stdin_size=len(input or b""),
            display=redact_argv(launch.display) if launch.display is not None else None,
            wsl=launch.wsl,
        )

    def _finish(
        self,
        rec: CommandRecord | None,
        state: CommandState,
        t0: float,
        *,
        returncode: int | None = None,
        stderr: str = "",
    ) -> None:
        if self.log is not None and rec is not None:
            self.log.finish(
                rec,
                state,
                duration=time.perf_counter() - t0,
                returncode=returncode,
                stderr=redact(stderr[-MAX_STDERR:]),
            )

    async def run(
        self,
        launch: Launch,
        *,
        input: bytes | None = None,
        write: bool = False,
        timeout: float | None = None,
        max_output: int | None = None,
        communicate: Communicate | None = None,
    ) -> CliResult:
        """Run ``launch`` to completion. Raises :class:`CliTimeout` (process tree killed),
        :class:`CliNotFound`, :class:`CliStartError`; cancelling the awaiting task kills the
        tree and re-raises. For a ``launch.wsl`` run that :func:`wsl_failure` explains, the
        record carries that reason (the caller then falls back to the Windows program)."""
        rec = self._start(launch, write, input)
        t0 = time.perf_counter()
        cut = False
        try:
            async with asyncio.timeout(timeout):
                async with process.running(
                    launch.argv, cwd=launch.cwd, env=launch.env, stdin=input is not None
                ) as proc:
                    if communicate is not None:
                        out, err, cut = await communicate(proc, input)
                    elif max_output is not None:
                        out, err, cut = await communicate_capped(proc, input, max_output)
                    else:
                        out, err = await proc.communicate(input)
                    if cut:  # leaving the block kills it
                        rc = 0
                    else:
                        rc = proc.returncode if proc.returncode is not None else await proc.wait()
        except TimeoutError:
            self._finish(rec, "timeout", t0)
            raise CliTimeout(timeout or 0.0) from None
        except asyncio.CancelledError:
            self._finish(rec, "cancelled", t0)
            raise
        except FileNotFoundError as e:
            self._finish(rec, "failed", t0, stderr=str(e))
            raise CliNotFound(e) from e
        except OSError as e:
            self._finish(rec, "failed", t0, stderr=str(e))
            raise CliStartError(e) from e
        except ValueError as e:  # an argument a batch file cannot take (``batch_line``)
            self._finish(rec, "failed", t0, stderr=str(e))
            raise CliStartError(e) from e
        result = CliResult(rc, out or b"", err or b"", time.perf_counter() - t0, cut)
        reason = wsl_failure(result) if launch.wsl is not None else None
        if reason is not None:  # the program never started: the caller may run it elsewhere
            self._finish(rec, "failed", t0, returncode=rc, stderr=reason)
        else:
            self._finish(
                rec,
                "ok" if rc == 0 else "failed",
                t0,
                returncode=rc,
                stderr=err.decode("utf-8", "replace"),
            )
        return result

    async def stream(self, launch: Launch, *, write: bool = False) -> AsyncGenerator[bytes]:
        """Run ``launch`` and yield its stdout in chunks as they arrive. At the end a
        non-zero exit raises :class:`CliExit` (with the stderr kept so far, at most
        :data:`STREAM_STDERR_BYTES`); a start failure raises :class:`CliNotFound` /
        :class:`CliStartError`. Closing the iterator early (``aclose()``, leaving
        ``contextlib.aclosing``) or cancelling the consuming task kills the process tree
        and records ``cancelled``; any other exception thrown into it ends the record as ``failed``.
        There is no timeout here: the caller owns it (wrap the consuming code in
        ``asyncio.timeout`` if it needs one).
        Callers that stop early must close the iterator (use ``contextlib.aclosing``)."""
        rec = self._start(launch, write, None)
        t0 = time.perf_counter()
        rc = 0
        err = b""
        try:
            async with process.running(launch.argv, cwd=launch.cwd, env=launch.env) as proc:
                assert proc.stdout is not None and proc.stderr is not None
                err_task = asyncio.ensure_future(
                    process.read_capped(proc.stderr, STREAM_STDERR_BYTES)
                )
                try:
                    while chunk := await proc.stdout.read(process.CHUNK_SIZE):
                        yield chunk
                    rc = proc.returncode if proc.returncode is not None else await proc.wait()
                    err = await err_task
                finally:
                    err_task.cancel()
        except asyncio.CancelledError, GeneratorExit:
            self._finish(rec, "cancelled", t0)
            raise
        except FileNotFoundError as e:
            self._finish(rec, "failed", t0, stderr=str(e))
            raise CliNotFound(e) from e
        except OSError as e:
            self._finish(rec, "failed", t0, stderr=str(e))
            raise CliStartError(e) from e
        except ValueError as e:
            self._finish(rec, "failed", t0, stderr=str(e))
            raise CliStartError(e) from e
        except BaseException as e:  # anything thrown into the generator: the record ends too
            with contextlib.suppress(Exception):
                self._finish(rec, "failed", t0, stderr=f"{type(e).__name__}: {e}")
            raise
        reason = wsl_failure(CliResult(rc, b"", err, 0.0)) if launch.wsl is not None else None
        text = err.decode("utf-8", "replace")
        self._finish(
            rec,
            "ok" if rc == 0 and reason is None else "failed",
            t0,
            returncode=rc,
            stderr=reason or text,
        )
        if rc != 0:
            raise CliExit(rc, err)
