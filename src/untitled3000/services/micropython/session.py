"""``DeviceSession``: one connection to a MicroPython board, its REPL and its operations.

Threading
---------
pyserial is blocking, and a serial port must have exactly one reader. Each connected
session therefore owns a **device thread** that owns the port:

* idle: it pumps the **friendly REPL** — bytes typed by the user (:meth:`repl_write`, any
  thread, never blocks) go out, board output comes back as :class:`OutputEvent` (``repl``)
  within ~10 ms;
* operations (``listdir``, ``run``, ``plan_sync`` …) are queued and executed one at a time
  by that thread — **serialised by construction**, REPL and file operations never fight
  over the port. Policy per operation: emit ``BusyEvent(busy=True)``, Ctrl+C (stops a
  program started from the REPL / ``main.py``), enter the raw REPL, do the work, return to
  the friendly REPL (consecutive queued operations stay in the raw REPL), print a fresh
  ``>>> `` if the REPL had output, ``BusyEvent(busy=False)``. Text typed meanwhile is held
  back and sent afterwards (during :meth:`run` it goes to the program's stdin).

The public API is coroutines for the AsyncRuntime loop (the UI calls them with
``run_async``) plus the thread-safe, non-blocking :meth:`repl_write`, :meth:`interrupt`,
:meth:`cancel_operation`. Cancelling an awaiting task interrupts its operation on the
board (Ctrl+C) and restores the REPL. Events go to ``sink`` on the loop thread.

Disconnects (cable pulled, board crashed) fail the running and queued operations with
:class:`DeviceDisconnected` and emit ``ConnectionStateEvent("disconnected",
unexpected=True)``; :meth:`connect` again reconnects. :meth:`hard_reset` reconnects by
itself.
"""

from __future__ import annotations

import asyncio
import codecs
import collections
import concurrent.futures
import contextlib
import hashlib
import logging
import os
import queue
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from untitled3000.core import mpy_budget, mpy_paths, mpy_sync
from untitled3000.core.mpy_paths import DevicePathMapper
from untitled3000.core.mpy_sync import RemoteFile, SyncPlan
from untitled3000.core.mpy_traceback import map_traceback, parse_traceback
from untitled3000.services.micropython import mount as mountlib
from untitled3000.services.micropython import ops, ports
from untitled3000.services.micropython.errors import (
    DeviceDisconnected,
    DeviceTimeout,
    MpyError,
    NotConnected,
    OperationCancelled,
    PortError,
    ProtocolError,
    RemoteError,
    RemoteOSError,
)
from untitled3000.services.micropython.events import (
    BusyEvent,
    ConnectionState,
    ConnectionStateEvent,
    MountStateEvent,
    MpyEvent,
    OutputEvent,
    OutputStream,
    TransferProgressEvent,
)
from untitled3000.services.micropython.models import (
    DeviceInfo,
    ExecResult,
    RemoteEntry,
    RunResult,
    SyncFailure,
    SyncResult,
)
from untitled3000.services.micropython.rawrepl import POLL, Link, RawRepl

if TYPE_CHECKING:
    from untitled3000.services.micropython.mpycross import SyncCompiler

log = logging.getLogger(__name__)

RUN_OUTPUT_KEEP = 256 * 1024  # characters of a run's stdout kept in RunResult
PROGRESS_INTERVAL = 0.05  # s between TransferProgressEvents of one file
RESET_SETTLE = 0.5  # s after machine.reset() before trying to reopen the port

type LinkFactory = Callable[[], Link]
type Sink = Callable[[MpyEvent], None]


@dataclass(eq=False)
class _Mount:
    """The folder mounted on the board (see :meth:`DeviceSession.mount`)."""

    root: Path
    writable: bool
    point: str  # the board path the hook mounts at
    secrets: tuple[str, ...] = ()  # root-relative files never shown to the board
    excluded: Callable[[str, bool], bool] | None = None  # the sync's ignore rules
    server: mountlib.MountServer | None = None


@dataclass(eq=False)
class _Op:
    name: str
    fn: Callable[[], Any]
    fut: concurrent.futures.Future[Any] = field(default_factory=concurrent.futures.Future)
    cancel: threading.Event = field(default_factory=threading.Event)


_UMOUNT = "import os\ntry:\n os.chdir('/')\n os.umount(%r)\nexcept OSError:\n pass\n"
_PROMPT_NOISE = ("\r\n", "\n", ">>> ", "... ", "=== ", ">")


def _clean_skipped(text: str) -> str:
    """Output printed before the raw banner, without the prompts our Ctrl+C / Ctrl+A
    produced (what remains is output of an interrupted program)."""
    changed = True
    while changed and text:
        changed = False
        for noise in _PROMPT_NOISE:
            if text.endswith(noise):
                text = text[: -len(noise)]
                changed = True
    while text.startswith(("\r\n", ">>> ")):
        text = text[2:] if text.startswith("\r\n") else text[4:]
    return text


class DeviceSession:
    """A board on ``port`` (see :mod:`.ports` for port names; ``"auto"`` resolves at
    connect time).

    ``link_factory`` replaces opening the port (tests: ``board.open``).
    ``interrupt_on_connect``: probe the board on connect (stops a running program, fills
    :attr:`info`, shows the banner in the REPL); False = attach silently to the REPL.
    ``reconnect_timeout``: how long :meth:`hard_reset` waits for the board to come back.
    """

    def __init__(
        self,
        port: str = "auto",
        *,
        sink: Sink | None = None,
        baudrate: int = 115200,
        link_factory: LinkFactory | None = None,
        interrupt_on_connect: bool = True,
        reconnect_timeout: float = 10.0,
    ) -> None:
        self.port = port
        self.baudrate = baudrate
        self.sink = sink
        self.interrupt_on_connect = interrupt_on_connect
        self.reconnect_timeout = reconnect_timeout
        self._link_factory = link_factory
        self._resolved_port = port
        self._loop: asyncio.AbstractEventLoop | None = None
        self._state: ConnectionState = "disconnected"
        self.info: DeviceInfo | None = None

        self._lock = threading.Lock()
        # connect / disconnect one at a time (a reconnect attempt and a click must not open
        # the port twice, nor a disconnect slip in while a connect is half done)
        self._conn_lock = asyncio.Lock()
        self._ops: queue.Queue[_Op] = queue.Queue()
        self._input: collections.deque[bytes] = collections.deque()
        self._thread: threading.Thread | None = None
        self._dead = True
        self._closing = False
        self._link: Link | None = None
        self._repl: RawRepl | None = None
        self._current: _Op | None = None
        self._run_active = False
        self._raw_entered = False
        self._stop_run = threading.Event()
        self._repl_decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self._repl_dirty = True
        self._show_banner = False
        self._at_line_start = True
        self._mount: _Mount | None = None
        self._intr_until = 0.0  # the interrupt flag of the mount server stays up until then
        self._reset_seen: tuple[float, bool] | None = None  # (when, soft) a reset we did not do
        self._tail = ""  # the last REPL output (is the board at a prompt?)

    # ------------------------------------------------------------------ properties

    @property
    def state(self) -> ConnectionState:
        return self._state

    @property
    def connected(self) -> bool:
        return not self._dead and not self._closing

    @property
    def busy(self) -> bool:
        """An operation holds the board (the REPL is paused)."""
        return self._current is not None

    @property
    def raw_entered(self) -> bool:
        """The raw REPL was entered since the port was opened (so whatever ran on the board
        was interrupted at least once). False after a silent attach."""
        return self._raw_entered

    @property
    def resolved_port(self) -> str:
        """The port actually opened (``"auto"`` resolved)."""
        return self._resolved_port

    @property
    def mount_root(self) -> Path | None:
        """The local folder mounted on the board, None when nothing is mounted."""
        m = self._mount
        return m.root if m is not None else None

    @property
    def mount_writable(self) -> bool:
        m = self._mount
        return m is not None and m.writable

    @property
    def mount_point(self) -> str:
        """The board path of the mounted folder (``""`` when nothing is mounted)."""
        m = self._mount
        return m.point if m is not None else ""

    # ------------------------------------------------------------------ events

    def _emit(self, ev: MpyEvent) -> None:
        loop = self._loop
        if loop is None or self.sink is None:
            return
        if isinstance(ev, OutputEvent) and ev.text:
            self._at_line_start = ev.text.endswith("\n")
        with contextlib.suppress(RuntimeError):  # loop closed (shutdown)
            loop.call_soon_threadsafe(self._deliver, ev)

    def _deliver(self, ev: MpyEvent) -> None:
        sink = self.sink
        if sink is None:
            return
        try:
            sink(ev)
        except Exception:
            log.exception("micropython event sink failed")

    def _set_state(
        self,
        state: ConnectionState,
        *,
        info: DeviceInfo | None = None,
        message: str = "",
        unexpected: bool = False,
    ) -> None:
        self._state = state
        self._emit(ConnectionStateEvent(self.port, state, info, message, unexpected))

    def _output(self, text: str, stream: OutputStream) -> None:
        if text:
            self._emit(OutputEvent(self.port, text, stream))

    # ------------------------------------------------------------------ lifecycle

    def _open_link(self) -> Link:
        if self._link_factory is not None:
            try:
                return self._link_factory()
            except OSError as e:
                raise PortError(self.port, str(e)) from e
        port = ports.resolve_port(self.port)
        if port is None:
            raise PortError(self.port, "no MicroPython board found (is it plugged in?)")
        self._resolved_port = port
        return ports.open_link(port, baudrate=self.baudrate)

    async def connect(self) -> DeviceInfo | None:
        """Open the port and start the device thread; probe the board when
        ``interrupt_on_connect``. Raises :class:`PortError` / :class:`DeviceTimeout`
        (not a MicroPython board / wrong port). Connected already → the current info; a
        connect already under way is waited for (one port, one device thread)."""
        async with self._conn_lock:
            return await self._connect()

    async def _connect(self) -> DeviceInfo | None:
        if self.connected:
            return self.info
        self._loop = asyncio.get_running_loop()
        self._set_state("connecting")
        try:
            link = await asyncio.to_thread(self._open_link)
        except MpyError as e:
            self._set_state("disconnected", message=str(e))
            raise
        self._link = link
        self._raw_entered = False
        self._repl = RawRepl(link)
        self._repl_decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self._input.clear()
        self._repl_dirty = True
        self._closing = False
        with self._lock:
            self._dead = False
        self._thread = threading.Thread(
            target=self._thread_main, name=f"u3k-mpy-{self.port}", daemon=True
        )
        self._thread.start()
        if self.interrupt_on_connect:
            try:
                await self._submit("connect", self._op_connect_probe)
            except BaseException:
                await self._disconnect()
                raise
        self._set_state("connected", info=self.info)
        return self.info

    async def disconnect(self) -> None:
        """Stop the running operation (Ctrl+C), leave the board in its friendly REPL and
        close the port. Idempotent; waits for a connect under way first."""
        async with self._conn_lock:
            await self._disconnect()

    async def _disconnect(self) -> None:
        thread = self._thread
        if thread is None:
            return
        self._closing = True
        cur = self._current
        if cur is not None:
            cur.cancel.set()
        self._stop_run.set()
        if thread.is_alive():
            await asyncio.to_thread(thread.join, 10.0)
        self._thread = None

    # ------------------------------------------------------------------ REPL (thread-safe)

    def repl_write(self, data: str | bytes) -> None:
        """Send keystrokes / text to the board's REPL (``"\\x03"`` Ctrl+C, ``"\\x04"``
        Ctrl+D soft reset, ``"\\x05"`` Ctrl+E paste mode, ``"\\r"`` Enter). Never blocks;
        held back while an operation runs (during :meth:`run`: the program's stdin, and a
        lone Ctrl+C stops it). Ignored when not connected."""
        raw = data.encode("utf-8") if isinstance(data, str) else bytes(data)
        if not raw or self._dead:
            return
        if self._run_active and raw == b"\x03":
            self._stop_run.set()
            return
        if b"\x03" in raw and self._mount is not None and self._mount.server is not None:
            # a board in a loop of file requests ignores Ctrl+C: see MountServer.interrupting
            self._mount.server.interrupting = True
            self._intr_until = time.monotonic() + 2.0
        with self._lock:
            self._input.append(raw)

    def interrupt(self) -> None:
        """Ctrl+C: stop :meth:`run`, or the program running in the REPL."""
        if self._run_active:
            self._stop_run.set()
        elif self._current is None:
            self.repl_write(b"\x03")

    def cancel_operation(self) -> None:
        """Ask the running operation to stop (a sync then returns a partial
        ``SyncResult(cancelled=True)``; others raise :class:`OperationCancelled`)."""
        cur = self._current
        if cur is not None:
            cur.cancel.set()
        if self._run_active:
            self._stop_run.set()

    def _take_input(self) -> bytes:
        with self._lock:
            if not self._input:
                return b""
            data = b"".join(self._input)
            self._input.clear()
        return data

    # ------------------------------------------------------------------ device thread

    def _thread_main(self) -> None:
        reason = ""
        unexpected = False
        try:
            while not self._closing:
                try:
                    op = self._ops.get_nowait()
                except queue.Empty:
                    self._pump()
                    self._check_reset()
                    continue
                self._run_op(op)
            self._shutdown_board()
        except DeviceDisconnected as e:
            reason, unexpected = str(e), True
        except Exception as e:  # pragma: no cover - defensive
            log.exception("micropython device thread failed")
            reason, unexpected = f"internal error: {e}", True
        finally:
            self._teardown(reason, unexpected)

    def _pump(self) -> None:
        repl = self._repl
        assert repl is not None
        m = self._mount
        if (
            m is not None
            and m.server is not None
            and m.server.interrupting
            and not self._run_active
            and time.monotonic() > self._intr_until
        ):
            m.server.interrupting = False
        data = self._take_input()
        if data:
            repl.write(data)
            self._repl_dirty = True
        if repl.buf or repl.fill(POLL):
            self._repl_out(repl.take())

    def _repl_out(self, data: bytes) -> None:
        text = self._repl_decoder.decode(data)
        if text:
            self._repl_dirty = True
            self._output(text, "repl")
            if self._mount is not None:
                self._tail = (self._tail + text)[-16:]
                if "soft reboot" in text:
                    self._reset_seen = (time.monotonic(), True)
                elif "MicroPython v" in text:
                    self._reset_seen = (time.monotonic(), False)

    def _run_op(self, op: _Op) -> None:
        if not op.fut.set_running_or_notify_cancel():
            return
        repl = self._repl
        assert repl is not None
        self._current = op
        repl.cancel = op.cancel
        self._emit(BusyEvent(self.port, True, op.name))
        result: Any = None
        error: BaseException | None = None
        try:
            result = op.fn()
        except DeviceDisconnected as e:
            self._fail_disconnected(op, e)
            raise
        except (OperationCancelled, DeviceTimeout, ProtocolError) as e:
            error = e
            try:
                self._recover()
            except DeviceDisconnected as lost:  # the link died while recovering
                self._fail_disconnected(op, lost)
                raise
        except BaseException as e:
            error = e
        repl.cancel = None
        try:
            if self._ops.empty() or self._closing:
                self._leave_raw()
        except DeviceDisconnected as e:
            self._fail_disconnected(op, e if error is None else error)
            raise
        except MpyError:
            log.debug("could not return to the friendly REPL", exc_info=True)
        self._current = None
        # BusyEvent first: the awaiting task resumes after the events queued before it
        self._emit(BusyEvent(self.port, False, op.name))
        if error is not None:
            op.fut.set_exception(error)
        else:
            op.fut.set_result(result)

    def _fail_disconnected(self, op: _Op, error: BaseException) -> None:
        # Mark the session dead *before* the awaiting task resumes: it must see
        # ``connected == False`` and new operations must fail fast.
        with self._lock:
            self._dead = True
        self._current = None
        self._emit(BusyEvent(self.port, False, op.name))
        op.fut.set_exception(error)

    def _recover(self) -> None:
        """After a cancelled / timed-out operation: interrupt and re-enter the raw REPL
        (bounded: :meth:`RawRepl.enter` gives up on a board that keeps printing). Raises
        :class:`DeviceDisconnected` when the link is gone."""
        repl = self._repl
        assert repl is not None
        repl.cancel = None
        try:
            repl.take()
            repl.enter(timeout=0.5)
        except DeviceTimeout:
            log.warning("board not responding after an interrupted operation")
            repl.in_raw = False

    def _enter_raw(self, *, soft_reset: bool = False) -> None:
        repl = self._repl
        assert repl is not None
        if repl.in_raw and not soft_reset:
            return
        if repl.in_raw:
            repl.soft_reset_raw()
            self._remount()
            return
        # bytes already read but not yet shown belong to the REPL
        if repl.buf:
            self._repl_out(repl.take())
        skipped = repl.enter(soft_reset=soft_reset)
        self._raw_entered = True
        text = _clean_skipped(self._repl_decoder.decode(skipped))
        if text:
            self._repl_dirty = True
            self._output(text, "repl")
        if soft_reset:
            self._remount()

    def _leave_raw(self) -> None:
        repl = self._repl
        assert repl is not None
        if not repl.in_raw:
            return
        out = repl.exit().decode("utf-8", "replace")
        if self._show_banner:
            self._show_banner = False
            self._output(out.lstrip("\r\n"), "repl")
        elif self._repl_dirty:
            prompt = out.rsplit("\n", 1)[-1] or ">>> "
            self._output(prompt if self._at_line_start else "\r\n" + prompt, "repl")
        self._repl_dirty = False

    def _shutdown_board(self) -> None:
        """Leave the board in its friendly REPL on disconnect."""
        repl = self._repl
        if repl is not None and self._mount is not None:
            # the board would keep a dead mount (and a current directory in it)
            with contextlib.suppress(MpyError):
                self._enter_raw()
                repl.exec(_UMOUNT % self._mount.point, context="unmount")
        if repl is not None and repl.in_raw:
            with contextlib.suppress(MpyError):
                repl.exit()

    def _teardown(self, reason: str, unexpected: bool) -> None:
        with self._lock:
            self._dead = True
        link, self._link = self._link, None
        if link is not None:
            with contextlib.suppress(Exception):
                link.close()
        err = DeviceDisconnected(reason or "disconnected")
        while True:
            try:
                op = self._ops.get_nowait()
            except queue.Empty:
                break
            if op.fut.set_running_or_notify_cancel():
                op.fut.set_exception(err if unexpected else NotConnected())
        tail = self._repl_decoder.decode(b"", final=True)
        self._output(tail, "repl")
        self._drop_mount("the board was disconnected")
        self._current = None
        self._run_active = False
        self._set_state("disconnected", message=reason, unexpected=unexpected)

    async def _submit[T](self, name: str, fn: Callable[[], T]) -> T:
        op = _Op(name, fn)
        with self._lock:
            if self._dead or self._closing:
                raise NotConnected()
            self._ops.put(op)
        try:
            return await asyncio.wrap_future(op.fut)
        except asyncio.CancelledError:
            op.cancel.set()
            raise

    def _r(self) -> RawRepl:
        repl = self._repl
        assert repl is not None
        return repl

    def _cancel_check(self) -> Callable[[], None]:
        return ops.check_cancel(self._r())

    # ------------------------------------------------------------------ operations

    def _op_connect_probe(self) -> DeviceInfo:
        self._enter_raw()
        self.info = ops.probe(self._r())
        self._show_banner = True
        return self.info

    async def probe(self) -> DeviceInfo:
        """Re-read :attr:`info` from the board."""

        def op() -> DeviceInfo:
            self._enter_raw()
            self.info = ops.probe(self._r())
            return self.info

        return await self._submit("probe", op)

    async def exec(
        self,
        code: str | bytes,
        *,
        timeout: float = 10.0,
        max_output: int | None = None,
        total_timeout: float | None = None,
    ) -> ExecResult:
        """Execute code in the raw REPL and return its raw output (no streaming).

        ``timeout``: seconds without any byte from the board. ``max_output`` / ``total_timeout``
        bound a board that keeps printing: beyond ``max_output`` bytes of stdout (kept: the
        first ``max_output``) or ``total_timeout`` s the program is stopped with Ctrl+C and
        the result says ``interrupted``."""
        data = code.encode("utf-8") if isinstance(code, str) else code

        def op() -> ExecResult:
            self._enter_raw()
            repl = self._r()
            if max_output is None and total_timeout is None:
                return repl.exec_raw(data, idle_timeout=timeout)
            head = bytearray()
            over = False

            def on_stdout(chunk: bytes) -> None:
                nonlocal over
                if max_output is None:
                    return
                room = max_output - len(head)
                if room > 0:
                    head.extend(chunk[:room])
                if len(chunk) > room:
                    over = True

            deadline = None if total_timeout is None else time.monotonic() + total_timeout
            r = repl.exec_raw(
                data,
                on_stdout=on_stdout,
                idle_timeout=timeout,
                deadline=deadline,
                stop=lambda: over,
                keep_stdout=max_output or None,
            )
            if max_output is None:
                return r
            return ExecResult(bytes(head), r.stderr, r.interrupted, r.timed_out)

        return await self._submit("exec", op)

    async def eval(self, expr: str) -> Any:
        """Evaluate ``expr`` on the board; its ``repr`` must be a Python literal."""

        def op() -> Any:
            self._enter_raw()
            return self._r().eval(expr, context="eval")

        return await self._submit("eval", op)

    async def run(
        self,
        source: str | bytes,
        *,
        local_path: str | os.PathLike[str] | None = None,
        mapper: DevicePathMapper | None = None,
        timeout: float | None = None,
        soft_reset: bool = False,
    ) -> RunResult:
        """Run ``source`` on the board without copying it (like ``mpremote run``).

        Output streams as ``OutputEvent(stream="stdout"/"stderr")``; :meth:`interrupt`
        (or Ctrl+C typed into the REPL, or cancelling the task) stops it; ``timeout`` s →
        stopped with ``timed_out``. ``soft_reset``: fresh interpreter first. The traceback
        is mapped with ``mapper`` (``<stdin>`` → ``local_path``).
        """
        data = source.encode("utf-8") if isinstance(source, str) else bytes(source)
        data = data.removeprefix(b"\xef\xbb\xbf").replace(b"\r\n", b"\n")
        lp = Path(local_path) if local_path is not None else None
        name = f"run {lp.name}" if lp is not None else "run"

        def op() -> tuple[ExecResult, float]:
            repl = self._r()
            self._stop_run.clear()
            self._enter_raw(soft_reset=soft_reset)
            out_dec = codecs.getincrementaldecoder("utf-8")("replace")
            err_dec = codecs.getincrementaldecoder("utf-8")("replace")
            t0 = time.monotonic()
            self._run_active = True
            try:
                repl.send(data)
                result = repl.follow(
                    on_stdout=lambda b: self._output(out_dec.decode(b), "stdout"),
                    on_stderr=lambda b: self._output(err_dec.decode(b), "stderr"),
                    idle_timeout=None,
                    deadline=None if not timeout else t0 + timeout,
                    stop=self._stop_run.is_set,
                    stdin=self._take_input,
                    keep_stdout=RUN_OUTPUT_KEEP,
                )
            finally:
                self._run_active = False
            self._output(out_dec.decode(b"", final=True), "stdout")
            self._output(err_dec.decode(b"", final=True), "stderr")
            self._repl_dirty = True
            return result, time.monotonic() - t0

        r, duration = await self._submit(name, op)
        stderr = r.stderr.decode("utf-8", "replace")
        tb = parse_traceback(stderr)
        if tb is not None:
            tb = map_traceback(tb, (mapper or DevicePathMapper()).with_stdin(lp))
        interrupted = r.interrupted or (tb is not None and tb.exc_type == "KeyboardInterrupt")
        return RunResult(
            stdout=r.stdout.decode("utf-8", "replace"),
            stderr=stderr,
            interrupted=interrupted,
            timed_out=r.timed_out,
            duration=duration,
            traceback=tb,
            local_path=lp,
        )

    # filesystem --------------------------------------------------------------------------

    async def listdir(self, path: str = "/") -> list[RemoteEntry]:
        """Directory entries (directories first, then by name)."""

        def op() -> list[RemoteEntry]:
            self._enter_raw()
            entries = ops.listdir(self._r(), path)
            point = mountlib.mount_point()
            return [e for e in entries if e.path != point]

        return await self._submit(f"ls {path}", op)

    async def walk(self, path: str = "/") -> list[RemoteEntry]:
        """Everything below ``path`` (sorted by path)."""

        def op() -> list[RemoteEntry]:
            self._enter_raw()
            return ops.walk(self._r(), path, skip=mountlib.mount_point())

        return await self._submit(f"walk {path}", op)

    async def stat(self, path: str) -> RemoteEntry | None:
        """None when ``path`` does not exist."""

        def op() -> RemoteEntry | None:
            self._enter_raw()
            return ops.stat(self._r(), path)

        return await self._submit(f"stat {path}", op)

    def _progress(
        self,
        operation: Any,
        path: str,
        *,
        index: int = 0,
        count: int = 1,
        base: int = 0,
        overall: int = 0,
    ) -> Callable[[int, int], None]:
        last = [0.0]

        def cb(done: int, total: int) -> None:
            now = time.monotonic()
            if done < total and done and now - last[0] < PROGRESS_INTERVAL:
                return
            last[0] = now
            self._emit(
                TransferProgressEvent(
                    self.port,
                    operation,
                    path,
                    done,
                    total,
                    index,
                    count,
                    base + done,
                    overall or total,
                )
            )

        return cb

    async def read_file(self, path: str) -> bytes:
        """Download a board file into memory (progress events)."""
        p = mpy_paths.normpath(path)

        def op() -> bytes:
            self._enter_raw()
            return ops.read_file(self._r(), p, progress=self._progress("download", p))

        return await self._submit(f"download {p}", op)

    async def write_file(self, path: str, data: bytes, *, make_dirs: bool = True) -> None:
        """Upload bytes to a board file (overwrites; parent directories created)."""
        p = mpy_paths.normpath(path)

        def op() -> None:
            self._enter_raw()
            repl = self._r()
            parent = mpy_paths.parent(p)
            if make_dirs and parent != "/":
                ops.mkdir(repl, parent, parents=True)
            ops.write_file(
                repl,
                p,
                bytes(data),
                progress=self._progress("upload", p),
                cancel_check=self._cancel_check(),
            )

        await self._submit(f"upload {p}", op)

    async def download(self, path: str, local: str | os.PathLike[str]) -> Path:
        """Download to a local file (written atomically)."""
        data = await self.read_file(path)
        target = Path(local)

        def write() -> None:
            tmp = target.with_name(target.name + ".u3k-tmp")
            tmp.write_bytes(data)
            os.replace(tmp, target)

        await asyncio.to_thread(write)
        return target

    async def upload(self, local: str | os.PathLike[str], path: str) -> None:
        data = await asyncio.to_thread(Path(local).read_bytes)
        await self.write_file(path, data)

    async def mkdir(self, path: str, *, parents: bool = False) -> None:
        def op() -> None:
            self._enter_raw()
            ops.mkdir(self._r(), path, parents=parents)

        await self._submit(f"mkdir {path}", op)

    async def remove(self, path: str, *, recursive: bool = False) -> None:
        """Delete a file or directory (``recursive`` for a non-empty one)."""

        def op() -> None:
            self._enter_raw()
            ops.remove(self._r(), path, recursive=recursive, skip=mountlib.mount_point())

        await self._submit(f"rm {path}", op)

    async def rename(self, src: str, dst: str) -> None:
        def op() -> None:
            self._enter_raw()
            ops.rename(self._r(), src, dst)

        await self._submit(f"rename {src}", op)

    async def hash_files(self, paths: Sequence[str]) -> dict[str, bytes | None] | None:
        """SHA-256 of board files computed on the board; None when it has no hashlib."""

        def op() -> dict[str, bytes | None] | None:
            self._enter_raw()
            if self.info is None:
                self.info = ops.probe(self._r())
            if not self.info.has_hashlib:
                return None
            return ops.hash_files(self._r(), list(paths), cancel_check=self._cancel_check())

        return await self._submit("hash", op)

    # sync --------------------------------------------------------------------------------

    async def plan_sync(
        self,
        local_root: str | os.PathLike[str],
        *,
        device_root: str = "/",
        excludes: Sequence[str] = (),
        delete_remote: bool = False,
        force: bool = False,
        use_ignore_files: bool = True,
        compiler: SyncCompiler | None = None,
        generated: mpy_sync.GeneratedFile | None = None,
        protect: str | None = None,
        scan_secrets: bool = False,
        notes: Sequence[str] = (),
        withhold: str | None = None,
    ) -> SyncPlan:
        """Compare ``local_root`` with ``device_root`` on the board (dry run: nothing is
        changed). ``excludes``: project ``exclude`` + ``micropython.sync_exclude``.
        ``compiler``: compile the ``.py`` files first (``.mpy`` files take their place in the
        plan; a source with an error is listed as a conflict, see ``plan.problems``).
        ``generated``: a file built in memory (the board secrets) that is uploaded in place of
        a local file of the same name (the plan says so); ``protect``: a board path (relative
        to the device root) that is never deleted when it is not local (the secrets file when
        no secrets are defined); ``scan_secrets``: look for passwords in the local ``.py``
        files (``plan.secret_files``); ``notes``: lines the plan shows as they are;
        ``withhold``: a local file of that name is not uploaded (the secrets
        could not be read, so the board's copy stays)."""
        root = Path(local_root)
        dev_root = mpy_paths.normpath(device_root)
        rules = mpy_sync.make_rules(root, excludes, use_ignore_files=use_ignore_files)
        local = await asyncio.to_thread(mpy_sync.scan_local, root, rules)
        plan_notes: list[str] = list(notes)
        secret_files: tuple[mpy_sync.SecretFile, ...] = ()
        if scan_secrets:
            from untitled3000.services.micropython.secrets import scan_files

            report = await asyncio.to_thread(scan_files, local)
            secret_files = report.files
            plan_notes.extend(
                f"{f.rel} looks like it holds a password; use MicroPython: Edit Secrets"
                for f in secret_files
            )
            plan_notes.extend(
                f"{rel} was not checked for passwords ({why})" for rel, why in report.unchecked
            )
        if withhold is not None and local.pop(withhold, None) is not None:
            plan_notes.append(f"{withhold}: the local file is not uploaded either (see above)")
        if generated is not None and local.pop(generated.rel, None) is not None:
            plan_notes.append(
                f"{generated.rel}: the generated secrets file replaces the local file of that name"
            )
        built = (
            await compiler.build(local, dev_root, lambda rel: rules.is_ignored(rel, False))
            if compiler is not None
            else None
        )
        if built is not None:
            local = built.local
        local_hashes: dict[str, bytes] = {}
        if generated is not None:
            local[generated.rel] = mpy_sync.LocalFile(
                generated.rel,
                Path(generated.rel),
                len(generated.data),
                data=generated.data,
                generated=generated.label,
            )
            local_hashes[generated.rel] = hashlib.sha256(generated.data).digest()
            local = dict(sorted(local.items()))

        def op() -> SyncPlan:
            self._cancel_check()()
            self._enter_raw()
            repl = self._r()
            if self.info is None:
                self.info = ops.probe(repl)
            root_exists = True
            try:
                entries = ops.walk(repl, dev_root, skip=mountlib.mount_point())
            except RemoteOSError as e:
                if not e.not_found:
                    raise
                entries, root_exists = [], False
            remote: dict[str, RemoteFile] = {}
            dirs: set[str] = set()
            for e in entries:
                rel = mpy_paths.relative_to(e.path, dev_root)
                if not rel:
                    continue
                if e.is_dir:
                    dirs.add(rel)
                else:
                    remote[rel] = RemoteFile(rel, e.size)
            remote_hashes: dict[str, bytes | None] | None = None
            if self.info.has_hashlib:
                cands = [] if force else mpy_sync.files_to_hash(local, remote)
                by_dev = ops.hash_files(
                    repl,
                    [mpy_paths.join(dev_root, r) for r in cands],
                    cancel_check=self._cancel_check(),
                )
                remote_hashes = {}
                for dev, digest in by_dev.items():
                    rel = mpy_paths.relative_to(dev, dev_root)
                    if rel:
                        remote_hashes[rel] = digest
            self._cancel_check()()
            budget = mpy_budget.flash_facts(ops.board_facts(repl))
            return mpy_sync.make_plan(
                local,
                remote,
                local_root=root,
                device_root=dev_root,
                remote_dirs=dirs,
                remote_hashes=remote_hashes,
                local_hashes=local_hashes,
                delete_remote=delete_remote,
                is_excluded=lambda rel: rel == protect or rules.is_ignored(rel, False),
                force=force,
                root_exists=root_exists,
                budget=budget,
                superseded=built.superseded if built else None,
                blocked=built.blocked if built else None,
                problems=built.problems if built else (),
                notes=plan_notes,
                secret_files=secret_files,
            )

        return await self._submit("sync plan", op)

    async def apply_sync(self, plan: SyncPlan) -> SyncResult:
        """Execute a plan: create directories, upload, then delete. Per-file errors are
        collected in ``failed``; :meth:`cancel_operation` stops after the current chunk
        (``cancelled=True``, the rest in ``skipped``)."""

        def op() -> SyncResult:
            t0 = time.monotonic()
            self._enter_raw()
            repl = self._r()
            cancel = repl.cancel
            uploaded: list[str] = []
            deleted: list[str] = []
            created: list[str] = []
            failed: list[SyncFailure] = []
            skipped: list[str] = []
            sent = 0
            cancelled = False
            uploads = plan.uploads
            total = plan.upload_bytes
            for d in plan.mkdirs:
                try:
                    ops.mkdir(repl, d, parents=True)
                    created.append(d)
                except RemoteError as e:
                    failed.append(SyncFailure(d, str(e)))
            for idx, item in enumerate(uploads):
                if cancel is not None and cancel.is_set():
                    cancelled = True
                    skipped.extend(i.rel for i in uploads[idx:])
                    break
                if item.data is not None:  # built at sync (the board secrets)
                    data = item.data
                else:
                    assert item.local_path is not None
                    try:
                        data = item.local_path.read_bytes()
                    except OSError as e:
                        failed.append(SyncFailure(item.rel, f"cannot read: {e}"))
                        continue
                try:
                    ops.write_file(
                        repl,
                        item.device_path,
                        data,
                        progress=self._progress(
                            "sync",
                            item.device_path,
                            index=idx,
                            count=len(uploads),
                            base=sent,
                            overall=total,
                        ),
                        cancel_check=self._cancel_check(),
                    )
                except OperationCancelled:
                    cancelled = True
                    skipped.extend(i.rel for i in uploads[idx:])
                    break
                except RemoteError as e:
                    failed.append(SyncFailure(item.rel, str(e)))
                    continue
                uploaded.append(item.rel)
                sent += len(data)
            if not cancelled:
                present = set(uploaded) | {i.rel for i in plan.unchanged}
                for item in plan.deletes:
                    if item.replaced_by is not None and item.replaced_by not in present:
                        skipped.append(item.rel)  # its compiled replacement is not there
                        continue
                    try:
                        ops.remove(repl, item.device_path)
                        deleted.append(item.rel)
                    except RemoteError as e:
                        failed.append(SyncFailure(item.rel, str(e)))
            else:
                skipped.extend(i.rel for i in plan.deletes)
            return SyncResult(
                tuple(uploaded),
                tuple(deleted),
                tuple(created),
                tuple(failed),
                cancelled,
                sent,
                time.monotonic() - t0,
                tuple(skipped),
            )

        return await self._submit("sync", op)

    # mounted folder ----------------------------------------------------------------------

    async def mount(
        self,
        root: str | os.PathLike[str],
        *,
        writable: bool = False,
        secrets: Sequence[str] = (),
        excludes: Sequence[str] = (),
    ) -> str:
        """Mount the local folder ``root`` on the board (like ``mpremote mount``): its files
        appear at the returned board path (``/remote``), which becomes the current directory,
        so ``import`` finds the project's modules on the PC. Read-only unless ``writable``
        (then the board may change files inside ``root`` only). Stays mounted over soft
        resets (re-attached); a hard reset or a disconnect ends it (:class:`MountStateEvent`).
        Mounting again replaces the folder. The board never sees version-control and project
        settings folders, ``.env``, the ``secrets`` files (root-relative) or what the sync's
        ignore rules (``excludes``, ``.gitignore``) exclude. Not possible over a link that
        cannot carry the protocol (WebREPL): :class:`MpyError`."""
        folder = Path(root)
        if self.port.startswith(("ws://", "wss://")) or not getattr(
            self._link, "supports_mount", True
        ):
            raise MpyError(
                "mounting a folder needs a serial or socket connection, not WebREPL (Wi-Fi)"
            )
        if not await asyncio.to_thread(folder.is_dir):
            raise MpyError(f"cannot mount {folder}: it is not a folder")

        rules = await asyncio.to_thread(mpy_sync.make_rules, folder, list(excludes))

        def op() -> str:
            self._enter_raw()
            if self._mount is not None:
                self._unmount_now()
            point = mountlib.mount_point()
            self._mount = _Mount(folder, writable, point, tuple(secrets), rules.is_ignored)
            try:
                self._install_mount()
            except BaseException:
                self._mount = None
                raise
            self._emit(MountStateEvent(self.port, True, str(folder), writable, point))
            return point

        return await self._submit("mount", op)

    async def unmount(self) -> None:
        """End the mount: the board's ``/remote`` is gone and its current directory is ``/``
        again. Does nothing when nothing is mounted."""

        def op() -> None:
            if self._mount is None:
                return
            self._enter_raw()
            self._unmount_now()

        await self._submit("unmount", op)

    def _install_mount(self) -> None:
        """Put the hook on the board, mount it and start answering its requests (raw REPL)."""
        m = self._mount
        repl = self._r()
        link = self._link
        assert m is not None and link is not None
        proto = mountlib.hook_protocol()
        # a mount left by an earlier connection (no reset in between) would make os.mount fail
        with contextlib.suppress(RemoteError):
            repl.exec(_UMOUNT % m.point, context="mount")
        if not repl.eval('"RemoteFS" in globals()', context="mount"):
            repl.exec(proto.code, context="mount", timeout=20.0)
        m.server = mountlib.MountServer(
            m.root,
            writable=m.writable,
            pull=link.read_some,
            send=repl.write,
            notify=self._mount_note,
            stopped=lambda: self._closing,
            secrets=m.secrets,
            excluded=m.excluded,
        )
        try:
            repl.mount = m.server
            repl.exec("__mount()", context="mount")
        except BaseException:
            repl.mount = None
            m.server.close()
            m.server = None
            raise

    def _remount(self, *, announce: bool = False) -> None:
        """After a soft reset (the board forgot the hook): mount again. Raw REPL, fresh
        interpreter. ``announce``: say so in the REPL."""
        m = self._mount
        if m is None:
            return
        repl = self._r()
        repl.mount = None
        if m.server is not None:
            m.server.close()
            m.server = None
        try:
            self._install_mount()
        except (MpyError, OSError) as e:
            self._drop_mount(f"could not mount it again after the reset ({e})")
            return
        if announce:
            self._mount_note(f"{m.root} is mounted at {m.point} again")

    def _check_reset(self) -> None:
        """The board rebooted without us asking (``machine.soft_reset()`` / ``machine.reset()``
        typed in the REPL, a watchdog): once it shows its prompt, mount again after a soft
        reset, forget the mount after anything else. A banner alone (Ctrl+B) changes nothing:
        the hook is still there."""
        seen = self._reset_seen
        if seen is None:
            return
        at, soft = seen
        if self._mount is None:
            self._reset_seen = None
            return
        if not self._tail.endswith(">>> ") and time.monotonic() - at < 3.0:
            return
        self._reset_seen = None
        self._tail = ""
        repl = self._r()
        try:
            self._enter_raw()
            if not repl.eval('"RemoteFS" in globals()', context="mount"):
                if soft:
                    self._remount(announce=True)
                else:
                    self._drop_mount("the board was reset")
                self._repl_dirty = True
        except DeviceDisconnected:
            raise
        except MpyError as e:
            log.debug("mount check after a reset failed: %s", e)
        with contextlib.suppress(MpyError):
            self._leave_raw()

    def _remount_after_reboot(self) -> None:
        """Ctrl+D in the friendly REPL rebooted the board (``boot.py`` / ``main.py`` ran
        without the mount): wait for its prompt, then stop whatever still runs and mount
        again."""
        repl = self._r()
        with contextlib.suppress(DeviceTimeout):
            text = self._repl_decoder.decode(repl.read_until(b">>> ", timeout=3.0))
            self._output(text, "repl")
        self._enter_raw()
        self._remount(announce=True)
        self._repl_dirty = True

    def _unmount_now(self) -> None:
        m = self._mount
        repl = self._r()
        assert m is not None
        try:
            repl.exec(f"import os\nos.chdir('/')\nos.umount({m.point!r})", context="unmount")
        finally:
            self._drop_mount("")

    def _drop_mount(self, why: str) -> None:
        """Forget the mount (it is gone on the board, or we are leaving)."""
        m = self._mount
        if m is None:
            return
        self._mount = None
        repl = self._repl
        if repl is not None:
            repl.mount = None
        if m.server is not None:
            m.server.close()
        self._emit(MountStateEvent(self.port, False, str(m.root), m.writable, m.point, why))

    def _mount_note(self, text: str) -> None:
        lead = "" if self._at_line_start else "\r\n"
        self._repl_dirty = True
        self._output(f"{lead}[mount] {text}\r\n", "repl")

    # resets ------------------------------------------------------------------------------

    async def soft_reset(self, *, run_main: bool = True) -> None:
        """Soft reset. ``run_main``: like Ctrl+D in the REPL — ``boot.py`` / ``main.py``
        run and their output appears in the REPL; False: a clean interpreter (raw REPL
        reset, ``main.py`` not run)."""

        def op() -> None:
            repl = self._r()
            if not run_main:
                self._enter_raw(soft_reset=True)
                return
            if repl.in_raw:
                repl.exit()
            if repl.buf:
                self._repl_out(repl.take())
            repl.write(b"\x03")
            with contextlib.suppress(DeviceTimeout):
                skipped = repl.read_until(b">>> ", timeout=3.0)
                text = _clean_skipped(self._repl_decoder.decode(skipped))
                if text:
                    self._output(text, "repl")
            repl.write(b"\x04")
            self._repl_dirty = False
            if self._mount is not None:
                self._remount_after_reboot()

        await self._submit("soft reset", op)

    async def hard_reset(self) -> DeviceInfo | None:
        """``machine.reset()``, then wait (``reconnect_timeout``) for the board to come
        back and reopen the port (``resetting`` → ``connected``). Raises
        :class:`DeviceDisconnected` if it does not come back."""

        def op() -> DeviceInfo | None:
            repl = self._r()
            self._enter_raw()
            repl.exec_no_follow(ops.HARD_RESET)
            repl.in_raw = False
            self._drop_mount("the board was reset")
            old = self._link
            self._set_state("resetting", info=self.info)
            time.sleep(0.15)
            if old is not None:
                with contextlib.suppress(Exception):
                    old.close()
            deadline = time.monotonic() + self.reconnect_timeout
            time.sleep(RESET_SETTLE)
            last = "timeout"
            while True:
                if repl.cancel is not None and repl.cancel.is_set():
                    raise DeviceDisconnected("hard reset: reconnect cancelled")
                try:
                    link = self._open_link()
                    first = link.read_some(0.1)  # a socket bridge accepts, then drops
                except (MpyError, OSError) as e:
                    last = str(e)
                    if time.monotonic() > deadline:
                        raise DeviceDisconnected(
                            f"the board did not come back within {self.reconnect_timeout:g} s "
                            f"after the reset ({last})"
                        ) from None
                    time.sleep(0.25)
                    continue
                break
            self._link = link
            new = RawRepl(link)
            new.buf += first
            self._repl = new
            self._repl_decoder = codecs.getincrementaldecoder("utf-8")("replace")
            self._repl_dirty = False
            self._set_state("connected", info=self.info)
            return self.info

        return await self._submit("hard reset", op)
