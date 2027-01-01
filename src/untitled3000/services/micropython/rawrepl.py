"""The MicroPython raw REPL protocol over a byte link (blocking; runs on a session's device
thread, never on the GUI thread or the asyncio loop).

Protocol (``ports/*/pyexec.c``, same as mpremote's ``SerialTransport``):

* Ctrl+C (``\\x03``) interrupts a running program; ``\\r\\x01`` (Ctrl+A) enters the raw
  REPL: the board prints ``raw REPL; CTRL-B to exit\\r\\n`` and a ``>`` prompt.
* **raw-paste** (preferred): ``\\x05A\\x01`` → ``R\\x01`` + 16-bit window size; the host
  sends at most a window of source, the board sends ``\\x01`` per window it consumed;
  ``\\x04`` ends the source, the board acknowledges with ``\\x04``. Old firmware answers
  ``R\\x00`` (or ignores it) → **classic** raw mode: source, ``\\x04``, board answers
  ``OK``.
* The board then runs the code and prints ``stdout \\x04 stderr \\x04`` and the next ``>``.
* ``\\x04`` at an empty prompt = soft reset (``OK\\r\\nMPY: soft reboot\\r\\n``); ``\\r\\x02``
  (Ctrl+B) returns to the friendly REPL (banner + ``>>> ``).

Differences to mpremote: reads are chunked (everything available at once, not one byte per
call), every wait checks a cancel flag and an idle timeout, nothing is printed, output is
streamed to callbacks, and errors are exceptions from :mod:`.errors`.
"""

from __future__ import annotations

import ast
import struct
import threading
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, Protocol

from untitled3000.services.micropython.errors import (
    DeviceDisconnected,
    DeviceTimeout,
    OperationCancelled,
    ProtocolError,
    remote_error,
)
from untitled3000.services.micropython.models import ExecResult

if TYPE_CHECKING:
    from untitled3000.services.micropython.mount import MountServer

RAW_BANNER = b"raw REPL; CTRL-B to exit\r\n"
SOFT_REBOOT = b"soft reboot\r\n"
FRIENDLY_PROMPT = b">>> "

POLL = 0.01  # s: longest single wait for bytes (cancel / stop latency)
DEFAULT_TIMEOUT = 10.0  # s without any byte from the board → DeviceTimeout
ENTER_TIMEOUT = 2.0  # s for the raw banner after Ctrl+C Ctrl+A (doubled for the retry)
STOP_GRACE = 3.0  # s for a program to stop after Ctrl+C before a second Ctrl+C / giving up
CLASSIC_CHUNK = 256  # classic raw mode: bytes per write, with a pause (UART input buffers)
CLASSIC_PAUSE = 0.01
# a board that never stops printing must not keep a wait alive (or the buffer growing) forever:
WAIT_LIMIT_FACTOR = 3  # a wait ends after max(FACTOR * idle timeout, idle timeout + EXTRA)
WAIT_LIMIT_EXTRA = 2.0  # s
MAX_SEARCH_BUFFER = 1 << 20  # bytes kept while looking for a marker (the oldest are dropped)


def wait_limit(timeout: float) -> float:
    """The absolute limit of a wait whose idle ``timeout`` restarts with every byte."""
    return max(timeout * WAIT_LIMIT_FACTOR, timeout + WAIT_LIMIT_EXTRA)


class Link(Protocol):
    """A byte connection to a board (serial port, TCP socket, fake)."""

    def read_some(self, timeout: float) -> bytes:
        """Everything available now; waits at most ``timeout`` s for the first byte; ``b""``
        on timeout. Raises ``OSError`` (``serial.SerialException`` is one) when the
        connection is gone."""
        ...

    def write(self, data: bytes, /) -> Any: ...

    def close(self) -> None: ...


class RawRepl:
    """Raw REPL client over a :class:`Link`. Not thread-safe: one owner thread.

    ``cancel``: when set, waits raise :class:`OperationCancelled` (``follow`` treats it as
    a stop request instead). The session swaps it per operation.
    """

    def __init__(self, link: Link, *, use_raw_paste: bool = True) -> None:
        self.link = link
        self.buf = bytearray()
        self.in_raw = False
        self.use_raw_paste = use_raw_paste
        self.cancel: threading.Event | None = None
        self.bytes_in = 0
        self.bytes_out = 0
        # a mounted folder (mount.py): its requests are taken out of everything read from the
        # board and answered on the spot; ``intercept`` is off while code is being sent (the
        # raw-paste window bytes are not requests)
        self.mount: MountServer | None = None
        self.intercept = True

    # ---------------------------------------------------------------- byte level

    def write(self, data: bytes) -> None:
        try:
            self.link.write(data)
        except OSError as e:
            raise DeviceDisconnected(f"connection lost: {e}") from e
        self.bytes_out += len(data)

    def fill(self, timeout: float) -> bool:
        """Read what is available (waiting ≤ ``timeout``) into :attr:`buf`."""
        try:
            data = self.link.read_some(timeout)
        except OSError as e:
            raise DeviceDisconnected(f"connection lost: {e}") from e
        if data:
            self.bytes_in += len(data)
            if self.mount is not None and self.intercept:
                data = self.mount.filter(data)
            self.buf += data
            return True
        return False

    def take(self) -> bytes:
        """Empty the buffer."""
        data = bytes(self.buf)
        self.buf.clear()
        return data

    def _check_cancel(self) -> None:
        c = self.cancel
        if c is not None and c.is_set():
            raise OperationCancelled("cancelled")

    def read_until(self, marker: bytes, *, timeout: float = DEFAULT_TIMEOUT) -> bytes:
        """Bytes up to and including ``marker`` (removed from the buffer). ``timeout`` is
        an idle timeout: it restarts whenever bytes arrive, but the whole wait ends after
        :func:`wait_limit` (a board that keeps printing). Only the last
        :data:`MAX_SEARCH_BUFFER` bytes before the marker are kept."""
        start = 0
        now = time.monotonic()
        deadline = now + timeout
        limit = now + wait_limit(timeout)
        while True:
            i = self.buf.find(marker, start)
            if i >= 0:
                end = i + len(marker)
                out = bytes(self.buf[:end])
                del self.buf[:end]
                return out
            if len(self.buf) > MAX_SEARCH_BUFFER:
                del self.buf[: len(self.buf) - MAX_SEARCH_BUFFER]
            start = max(0, len(self.buf) - len(marker) + 1)
            self._check_cancel()
            now = time.monotonic()
            left = min(deadline, limit) - now
            if left <= 0:
                why = "" if now < limit else " (the board kept sending other output)"
                raise DeviceTimeout(f"no {marker!r} from the board within {timeout:g} s{why}")
            if self.fill(min(POLL, left)):
                deadline = time.monotonic() + timeout

    def read_exact(self, n: int, *, timeout: float = DEFAULT_TIMEOUT) -> bytes:
        now = time.monotonic()
        deadline = now + timeout
        limit = now + wait_limit(timeout)
        while len(self.buf) < n:
            self._check_cancel()
            left = min(deadline, limit) - time.monotonic()
            if left <= 0:
                raise DeviceTimeout(f"the board did not answer within {timeout:g} s")
            if self.fill(min(POLL, left)):
                deadline = time.monotonic() + timeout
        out = bytes(self.buf[:n])
        del self.buf[:n]
        return out

    # ---------------------------------------------------------------- modes

    def enter(self, *, soft_reset: bool = False, timeout: float | None = None) -> bytes:
        """Interrupt whatever runs and enter the raw REPL (optionally soft-resetting it:
        clean interpreter, ``main.py`` not run). Returns the bytes the board printed before
        the raw banner (output of an interrupted program, prompts)."""
        if timeout is None:
            timeout = ENTER_TIMEOUT
        skipped = bytearray()
        if self.mount is not None:
            self.mount.interrupting = True
        try:
            return self._enter(soft_reset, timeout, skipped)
        finally:
            if self.mount is not None:
                self.mount.interrupting = False

    def _enter(self, soft_reset: bool, timeout: float, skipped: bytearray) -> bytes:
        for attempt in range(2):
            self.write(b"\x03" if attempt == 0 else b"\x03\x03")
            self.write(b"\r\x01")
            try:
                got = self.read_until(RAW_BANNER, timeout=timeout if attempt == 0 else 2 * timeout)
            except DeviceTimeout:
                skipped += self.take()
                if attempt:
                    raise DeviceTimeout(
                        "could not enter the raw REPL: the board does not answer Ctrl+C "
                        "(not MicroPython, wrong port or baud rate, or a program that "
                        "disables interrupts — try a hard reset)"
                    ) from None
                continue
            skipped += got[: -len(RAW_BANNER)]
            break
        self.in_raw = True
        if soft_reset:
            self.soft_reset_raw()
        return bytes(skipped)

    def soft_reset_raw(self, *, timeout: float = DEFAULT_TIMEOUT) -> None:
        """Soft reset from the raw REPL; the board comes back in the raw REPL."""
        self.read_until(b">", timeout=timeout)
        self.write(b"\x04")
        self.read_until(SOFT_REBOOT, timeout=timeout)
        self.read_until(RAW_BANNER, timeout=timeout)
        self.in_raw = True

    def exit(self, *, timeout: float = 2.0) -> bytes:
        """Back to the friendly REPL. Returns what the board printed (banner + ``>>> ``)."""
        self.write(b"\r\x02")
        self.in_raw = False
        try:
            out = self.read_until(FRIENDLY_PROMPT, timeout=timeout)
        except DeviceTimeout:
            out = self.take()
        return out[1:] if out.startswith(b">") else out

    # ---------------------------------------------------------------- execution

    def send(self, code: bytes, *, timeout: float = DEFAULT_TIMEOUT) -> None:
        """Send ``code`` for execution (the raw ``>`` prompt must be next).

        Cancellation is honoured only before the transfer starts: abandoning a transfer
        half-way would leave the board waiting for the rest (timeouts still apply)."""
        self.read_until(b">", timeout=timeout)
        saved, self.cancel = self.cancel, None
        self.intercept = False
        try:
            self._send(code, timeout)
        finally:
            self.cancel = saved
            self.intercept = True
        if self.mount is not None and self.buf:
            # the program may already have started and asked for a file
            rest = self.mount.filter(bytes(self.buf))
            self.buf.clear()
            self.buf += rest

    def _send(self, code: bytes, timeout: float) -> None:
        if self.use_raw_paste:
            self.write(b"\x05A\x01")
            resp = self.read_exact(2, timeout=timeout)
            if resp == b"R\x01":
                self._raw_paste_write(code, timeout)
                return
            if resp != b"R\x00":
                # Firmware without raw-paste: it took \x01 as "reset raw REPL".
                self.read_until(b"w REPL; CTRL-B to exit\r\n>", timeout=timeout)
            self.use_raw_paste = False
        for i in range(0, len(code), CLASSIC_CHUNK):
            self.write(code[i : i + CLASSIC_CHUNK])
            if len(code) > CLASSIC_CHUNK:
                time.sleep(CLASSIC_PAUSE)
        self.write(b"\x04")
        resp = self.read_exact(2, timeout=timeout)
        if resp != b"OK":
            raise ProtocolError(f"could not execute code (board answered {resp!r})")

    def _raw_paste_write(self, code: bytes, timeout: float) -> None:
        window = struct.unpack("<H", self.read_exact(2, timeout=timeout))[0]
        remain = window
        i = 0
        while i < len(code):
            if remain == 0:
                deadline = time.monotonic() + timeout
                while not self.buf:
                    self._check_cancel()
                    if time.monotonic() > deadline:
                        raise DeviceTimeout("the board stopped accepting code (raw paste)")
                    self.fill(POLL)
            elif not self.buf:
                self.fill(0)
            while self.buf:
                b = self.buf[0]
                del self.buf[0]
                if b == 0x01:
                    remain += window
                elif b == 0x04:  # the board ended the transfer (error): acknowledge
                    self.write(b"\x04")
                    return
                else:
                    raise ProtocolError(f"unexpected byte {b:#04x} during raw paste")
            if remain:
                chunk = code[i : i + remain]
                self.write(chunk)
                remain -= len(chunk)
                i += len(chunk)
        self.write(b"\x04")
        self.read_until(b"\x04", timeout=timeout)

    def follow(
        self,
        *,
        on_stdout: Callable[[bytes], None] | None = None,
        on_stderr: Callable[[bytes], None] | None = None,
        idle_timeout: float | None = DEFAULT_TIMEOUT,
        deadline: float | None = None,
        stop: Callable[[], bool] | None = None,
        stdin: Callable[[], bytes] | None = None,
        keep_stdout: int | None = None,
    ) -> ExecResult:
        """Read the output of the code just sent: ``stdout \\x04 stderr \\x04``.

        ``stop()`` true / ``deadline`` (``time.monotonic()``) passed / :attr:`cancel` set →
        Ctrl+C is sent and the output is read until the board finishes (KeyboardInterrupt
        traceback); a second Ctrl+C after :data:`STOP_GRACE` s, then
        :class:`DeviceTimeout`. ``stdin()`` returns bytes to forward to the program.
        ``keep_stdout`` caps the stdout kept in the result (the tail).
        """
        try:
            return self._follow(
                on_stdout, on_stderr, idle_timeout, deadline, stop, stdin, keep_stdout
            )
        finally:
            if self.mount is not None:
                self.mount.interrupting = False

    def _follow(
        self,
        on_stdout: Callable[[bytes], None] | None,
        on_stderr: Callable[[bytes], None] | None,
        idle_timeout: float | None,
        deadline: float | None,
        stop: Callable[[], bool] | None,
        stdin: Callable[[], bytes] | None,
        keep_stdout: int | None,
    ) -> ExecResult:
        out = bytearray()
        err = bytearray()
        phase = 0
        interrupted = timed_out = False
        second = False
        grace_until = 0.0
        last_data = time.monotonic()
        cancel = self.cancel
        while True:
            while self.buf and phase < 2:
                i = self.buf.find(b"\x04")
                cut = i if i >= 0 else len(self.buf)
                chunk = bytes(self.buf[:cut])
                del self.buf[: cut + 1 if i >= 0 else cut]
                if chunk:
                    if phase == 0:
                        out += chunk
                        if keep_stdout is not None and len(out) > 2 * keep_stdout:
                            del out[:-keep_stdout]
                        if on_stdout is not None:
                            on_stdout(chunk)
                    else:
                        err += chunk
                        if on_stderr is not None:
                            on_stderr(chunk)
                if i < 0:
                    break
                phase += 1
            if phase >= 2:
                if keep_stdout is not None and len(out) > keep_stdout:
                    del out[:-keep_stdout]
                return ExecResult(bytes(out), bytes(err), interrupted, timed_out)
            now = time.monotonic()
            if not interrupted:
                want_stop = (stop is not None and stop()) or (
                    cancel is not None and cancel.is_set()
                )
                if want_stop or (deadline is not None and now >= deadline):
                    timed_out = not want_stop
                    interrupted = True
                    self._interrupt()
                    grace_until = now + STOP_GRACE
            elif now >= grace_until:
                if second:
                    raise DeviceTimeout("the program did not stop after Ctrl+C")
                second = True
                self._interrupt()
                grace_until = now + STOP_GRACE
            if idle_timeout is not None and not interrupted and now - last_data > idle_timeout:
                raise DeviceTimeout(f"no output from the board within {idle_timeout:g} s")
            if stdin is not None:
                data = stdin()
                if data:
                    self.write(data)
            if self.fill(POLL):
                last_data = time.monotonic()

    def _interrupt(self) -> None:
        """Ctrl+C. With a mounted folder the board ignores it in the middle of a request, so
        the server refuses requests until the interrupted program is gone."""
        if self.mount is not None:
            self.mount.interrupting = True
        self.write(b"\x03")

    def exec_raw(self, code: bytes | str, **follow_kw: Any) -> ExecResult:
        data = code.encode("utf-8") if isinstance(code, str) else code
        self.send(data)
        return self.follow(**follow_kw)

    def exec(
        self,
        code: bytes | str,
        *,
        context: str = "",
        on_stdout: Callable[[bytes], None] | None = None,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> bytes:
        """Execute and return stdout; raises :class:`RemoteError` / :class:`RemoteOSError`
        when the code raised on the board, :class:`OperationCancelled` when cancelled."""
        r = self.exec_raw(code, on_stdout=on_stdout, idle_timeout=timeout)
        if r.interrupted:
            raise OperationCancelled("cancelled")
        if r.stderr:
            raise remote_error(r.stderr, context=context)
        return r.stdout

    def eval(self, expr: str, *, context: str = "") -> Any:
        """``ast.literal_eval`` of ``repr(expr)`` evaluated on the board."""
        out = self.exec(f"print(repr({expr}))", context=context)
        return ast.literal_eval(out.decode("utf-8").strip())

    def exec_no_follow(self, code: bytes | str) -> None:
        """Send code without waiting for its output (``machine.reset()``)."""
        self.send(code.encode("utf-8") if isinstance(code, str) else code)


def literal_lines(data: bytes) -> list[Any]:
    """``ast.literal_eval`` of every non-empty output line (scripts print ``repr(...)``)."""
    out: list[Any] = []
    for line in data.decode("utf-8", "replace").splitlines():
        line = line.strip()
        if line:
            out.append(ast.literal_eval(line))
    return out
