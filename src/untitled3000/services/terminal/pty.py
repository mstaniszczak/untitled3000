r"""Pseudo-terminals for the integrated terminal (no wx).

:func:`spawn_pty` starts ``argv`` attached to a new pseudo-terminal and returns a
:class:`PtyBackend`:

* **Windows** — ConPTY through pywinpty (:class:`WindowsPty`). The child is put into a job
  object with ``KILL_ON_JOB_CLOSE`` (``platform/winjob.py``), so :meth:`~PtyBackend.kill`
  ends the whole tree at once, and so does closing the editor — even a crash. A ``.cmd`` /
  ``.bat`` program (an npm shim) runs through ``cmd.exe /d /v:off /s /c`` with every
  argument quoted for ``cmd.exe`` (:func:`windows_command`).
* **Linux / macOS** — ``os.openpty`` + a child in its own session with the slave as its
  controlling terminal (:class:`PosixPty`); kill = ``SIGHUP`` to the process group and the
  rest of its session (background jobs; Linux), then ``SIGKILL`` after a grace period.

Every method except :meth:`~PtyBackend.read` returns quickly; ``read`` blocks and belongs on
a reader thread (:mod:`untitled3000.services.terminal.session`). Output is text: ConPTY
hands out decoded text, POSIX bytes go through an incremental UTF-8 decoder (a character
split across two reads stays whole).
"""

from __future__ import annotations

import codecs
import contextlib
import errno
import logging
import os
import select
import signal
import subprocess
import threading
import time
from collections.abc import Mapping, Sequence
from typing import Any, Protocol

from untitled3000.core import programs
from untitled3000.core.cmd_quote import batch_program, cmd_arg
from untitled3000.platform import IS_WINDOWS

log = logging.getLogger(__name__)

READ_SIZE = 1 << 16
KILL_GRACE = 0.5  # s between SIGHUP and SIGKILL (POSIX)
POLL_INTERVAL = 0.25  # s: POSIX reads check whether the program ended meanwhile


class PtyBackend(Protocol):
    """One process on a pseudo-terminal."""

    pid: int | None

    def read(self) -> str | None:
        """Next output (blocking); ``None`` at the end (the terminal was closed)."""
        ...

    def write(self, data: str) -> None: ...

    def resize(self, cols: int, rows: int) -> None: ...

    def alive(self) -> bool: ...

    def exit_code(self) -> int | None:
        """The exit code once the process ended (``None`` while running / unknown)."""
        ...

    def kill(self) -> None:
        """End the process and everything it started (never raises)."""
        ...

    def close(self) -> None:
        """Release the terminal (after the end of :meth:`read`)."""
        ...


def find_program(name: str, env: Mapping[str, str]) -> str | None:
    """``name`` looked up like a shell would (``PATH`` of ``env``; ``PATHEXT`` on Windows);
    an existing path is returned as it is."""
    if os.path.dirname(name):
        return name if os.path.isfile(name) else programs.which(name)
    return programs.which(name, path=env.get("PATH") or env.get("Path") or os.environ.get("PATH"))


def spawn_pty(
    argv: Sequence[str],
    *,
    env: Mapping[str, str],
    cwd: str | None,
    cols: int = 80,
    rows: int = 24,
) -> PtyBackend:
    """Start ``argv`` on a new pseudo-terminal (blocking for a few milliseconds: call it off
    the GUI thread). Raises ``FileNotFoundError`` when the program does not exist, ``OSError``
    when it cannot be started."""
    if not argv:
        raise ValueError("empty command")
    cols, rows = max(2, int(cols)), max(1, int(rows))
    if IS_WINDOWS:
        return WindowsPty(argv, env=env, cwd=cwd, cols=cols, rows=rows)
    return PosixPty(argv, env=env, cwd=cwd, cols=cols, rows=rows)


# == Windows: ConPTY (pywinpty) ==============================================================
def windows_command(exe: str, args: Sequence[str], env: Mapping[str, str]) -> tuple[str, str]:
    """``(application, arguments)`` for ``CreateProcess``: batch files (npm shims such as
    ``claude.cmd``) need ``cmd.exe``, everything else starts directly. ``arguments`` follow
    the program name (pywinpty prepends it).

    A batch file's command line is parsed by ``cmd.exe`` (and its ``%*`` once more), so the
    program path is escaped (``batch_program``: a folder with ``&`` / ``^`` goes by its short
    name or is refused) and every argument quoted for it (``core/cmd_quote.py``): ``&``, ``|``,
    ``%PATH%``, ``^``, ``"`` reach the program unchanged and never start a second command;
    a line break or NUL in an argument raises ``ValueError``."""
    if exe.lower().endswith((".cmd", ".bat")):
        comspec = env.get("COMSPEC") or os.environ.get("COMSPEC") or r"C:\Windows\System32\cmd.exe"
        # /d: no AutoRun commands; /v:off: "!" is text even when delayed expansion is on by
        # default; /s: strip exactly the outer quotes, the line inside stays as it is
        from untitled3000.platform.winshort import short_path

        line = " ".join([batch_program(exe, short_path), *(cmd_arg(a) for a in args)])
        return comspec, ' /d /v:off /s /c "' + line + '"'
    return exe, (" " + subprocess.list2cmdline(list(args))) if args else ""


def env_block(env: Mapping[str, str]) -> str:
    """The ``NAME=value\\0…\\0`` environment block ConPTY's ``CreateProcess`` takes."""
    return "\0".join(f"{k}={v}" for k, v in env.items() if k and "=" not in k[1:]) + "\0"


class WindowsPty:
    def __init__(
        self, argv: Sequence[str], *, env: Mapping[str, str], cwd: str | None, cols: int, rows: int
    ) -> None:
        from winpty import PTY

        exe = find_program(argv[0], env)
        if exe is None:
            raise FileNotFoundError(f"{argv[0]}: program not found")
        app, cmdline = windows_command(exe, argv[1:], env)
        self._pty: Any = PTY(cols, rows)
        ok = self._pty.spawn(app, cmdline=cmdline or None, cwd=cwd, env=env_block(env))
        if not ok:
            raise OSError(f"could not start {argv[0]}")
        self.pid: int | None = self._pty.pid
        self._job: Any = None
        if self.pid:
            try:
                from untitled3000.platform.winjob import ProcessJob

                self._job = ProcessJob(self.pid, kill_on_close=True)
            except OSError:
                log.debug("could not put pid %s into a job object", self.pid, exc_info=True)
        self._lock = threading.Lock()

    def read(self) -> str | None:
        pty = self._pty
        while pty is not None:
            try:
                data = pty.read(blocking=True)
            except Exception:  # WinptyError at the end of the stream
                return None
            if data:
                return data
            if pty.iseof():
                return None
            time.sleep(0.001)
        return None

    def write(self, data: str) -> None:
        if self._pty is not None and data:
            self._pty.write(data)

    def resize(self, cols: int, rows: int) -> None:
        if self._pty is not None:
            self._pty.set_size(max(2, cols), max(1, rows))

    def alive(self) -> bool:
        return self._pty is not None and bool(self._pty.isalive())

    def exit_code(self) -> int | None:
        if self._pty is None:
            return None
        code = self._pty.get_exitstatus()
        return None if code is None else int(code)

    def kill(self) -> None:
        with self._lock:
            job = self._job
            try:
                if job is not None and job.terminate(1):
                    return
                if self.pid and self.alive():
                    os.kill(self.pid, signal.SIGTERM)  # TerminateProcess
            except OSError:
                log.debug("kill failed for pid %s", self.pid, exc_info=True)

    def close(self) -> None:
        with self._lock:
            pty, self._pty = self._pty, None
            job, self._job = self._job, None
        if pty is not None:
            with contextlib.suppress(Exception):
                pty.cancel_io()
        if job is not None:
            job.close()  # KILL_ON_JOB_CLOSE: whatever is left of the tree goes now
        del pty  # ClosePseudoConsole when the last reference is gone


# == POSIX: openpty ==========================================================================
class PosixPty:
    def __init__(
        self, argv: Sequence[str], *, env: Mapping[str, str], cwd: str | None, cols: int, rows: int
    ) -> None:
        from untitled3000.platform import posixpty

        exe = find_program(argv[0], env)
        if exe is None:
            raise FileNotFoundError(f"{argv[0]}: program not found")
        master, slave = posixpty.open_pty(cols, rows)
        try:
            self._proc = subprocess.Popen(
                [exe, *argv[1:]],
                stdin=slave,
                stdout=slave,
                stderr=slave,
                cwd=cwd,
                env=dict(env),
                start_new_session=True,
                preexec_fn=posixpty.make_controlling_tty,  # runs after setsid
                close_fds=True,
            )
        except BaseException:
            os.close(master)
            raise
        finally:
            os.close(slave)
        self._fd: int | None = master
        self.pid: int | None = self._proc.pid
        self._decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self._eof = False

    def read(self) -> str | None:
        while not self._eof and self._fd is not None:
            fd = self._fd
            try:
                ready, _, _ = select.select([fd], [], [], POLL_INTERVAL)
            except OSError, ValueError:
                ready = [fd]
            if not ready:
                # A background job (``sleep 60 &``) can keep the slave open after the
                # program itself ended: then there is no EOF — stop when the program is gone.
                if self._proc.poll() is None:
                    continue
                data = b""
            else:
                try:
                    data = os.read(fd, READ_SIZE)
                except InterruptedError:
                    continue
                except OSError as e:  # EIO: the last slave descriptor closed (Linux)
                    if e.errno not in (errno.EIO, errno.EBADF):
                        log.debug("pty read failed", exc_info=True)
                    data = b""
            if not data:
                self._eof = True
                tail = self._decoder.decode(b"", final=True)
                return tail or None
            text = self._decoder.decode(data)
            if text:
                return text
        return None

    def write(self, data: str) -> None:
        fd = self._fd
        if fd is None or not data:
            return
        view = memoryview(data.encode("utf-8"))
        while view:
            try:
                n = os.write(fd, view)
            except InterruptedError:
                continue
            except OSError:
                return
            view = view[n:]

    def resize(self, cols: int, rows: int) -> None:
        from untitled3000.platform import posixpty

        if self._fd is not None:
            with contextlib.suppress(OSError):
                posixpty.set_winsize(self._fd, cols, rows)

    def alive(self) -> bool:
        return self._proc.poll() is None

    def exit_code(self) -> int | None:
        try:
            code = self._proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            return None
        return 128 - code if code < 0 else code  # killed by a signal: 128 + signal number

    def kill(self) -> None:
        from untitled3000.platform import posixpty

        sid = self._proc.pid  # session leader: session id = process group id = pid

        def send(sig: int) -> None:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(sid, sig)  # pyright: ignore[reportAttributeAccessIssue]
            # background jobs have process groups of their own, in the same session
            for pid in posixpty.session_members(sid):
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.kill(pid, sig)

        send(signal.SIGHUP)  # pyright: ignore[reportAttributeAccessIssue]
        t = threading.Timer(KILL_GRACE, send, args=(signal.SIGKILL,))  # pyright: ignore[reportAttributeAccessIssue]
        t.daemon = True
        t.start()

    def close(self) -> None:
        fd, self._fd = self._fd, None
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)
