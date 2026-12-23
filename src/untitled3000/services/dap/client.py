"""One debug adapter connection: process (stdio) or socket, request futures, events, exit.

:class:`DebugAdapterClient` runs on the async loop only (not thread-safe; a
:class:`~untitled3000.services.dap.session.DebugSession` is its only user). Two transports:

* :class:`~untitled3000.services.dap.adapters.AdapterCommand` — spawn the adapter with
  :func:`untitled3000.services.process.spawn` (no console window, job object: the adapter's
  tree — debugpy's launcher and the debuggee — dies with it) and speak DAP over its
  stdin/stdout; stderr is drained into the log (a short tail is kept for crash messages);
* :class:`~untitled3000.services.dap.adapters.AdapterSocket` — connect over TCP to an adapter
  that is already listening (``debugpy --listen``), retrying while it starts up.

The process / socket I/O (read loop, stderr drain, writes, kill, close) is a
:class:`~untitled3000.services.rpc.StreamTransport`, the requests waiting for an answer a
:class:`~untitled3000.services.rpc.PendingRequests` (shared with the LSP client). Bytes go
through :class:`~untitled3000.services.dap.protocol.DapConnection`; events and reverse
requests go to :class:`AdapterHooks`.

Requests: :meth:`DebugAdapterClient.request` returns the response ``body``; a failed response
raises :class:`~untitled3000.services.dap.protocol.DapError`, a timeout ``TimeoutError``, a
dead adapter :class:`AdapterNotRunning`. Cancelling the awaiting task (or the timeout) forgets
the request and, when the adapter supports it, sends DAP ``cancel``.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from typing import Any, Protocol

from untitled3000.services import process
from untitled3000.services.dap import protocol
from untitled3000.services.dap.adapters import AdapterCommand, AdapterServer, AdapterSocket
from untitled3000.services.rpc import PendingRequests, StreamTransport

log = logging.getLogger(__name__)

STDERR_TAIL = 20
CONNECT_RETRY = 0.1  # s between TCP connection attempts


class AdapterHooks(Protocol):
    def on_event(self, event: str, body: Any) -> None: ...

    async def on_reverse_request(self, command: str, arguments: Any) -> Any:
        """Answer a reverse request (its response body) or raise ``protocol.DapError``."""
        ...

    def on_exit(self, returncode: int | None, message: str) -> None:
        """The connection ended (EOF) without :meth:`DebugAdapterClient.stop`."""
        ...


class AdapterNotRunning(ConnectionError):
    pass


class DebugAdapterClient:
    def __init__(
        self, name: str, target: AdapterCommand | AdapterSocket | AdapterServer, hooks: AdapterHooks
    ) -> None:
        self.name = name
        self.target = target
        self.hooks = hooks
        self.supports_cancel = False  # set from the adapter's capabilities
        self.pid: int | None = None  # adapter process (None for a socket)
        self.returncode: int | None = None
        self._conn = protocol.DapConnection()
        self._io = StreamTransport[protocol.Message](
            self.name,
            self._conn,
            self._dispatch,
            self._on_eof,
            logger=log,
            task_prefix="dap",
            kill_on_reader_error=True,  # a failed reader must not leave the debuggee running
            quiet_connection_errors=True,  # a plain connection loss is not a reader failure
            stderr_tail=STDERR_TAIL,
        )
        self._pending = PendingRequests[int]()
        self._incoming: set[asyncio.Task[None]] = set()
        self._stopping = False
        self._eof: asyncio.Event | None = None

    @property
    def running(self) -> bool:
        return self._io.opened and not self._exited

    @property
    def stderr_tail(self) -> list[str]:
        return self._io.stderr_tail

    @property
    def _proc(self) -> process.Process | None:
        return self._io.proc

    @property
    def _exited(self) -> bool:
        return self._io.at_eof

    # -- lifecycle -------------------------------------------------------------------------
    async def start(self) -> None:
        """Spawn / connect. Raises ``OSError`` if the adapter cannot be reached, ``ValueError``
        (``BatchFolderError``: a ``.cmd`` adapter in a folder cmd.exe would run) when it cannot be
        started at all — the session shows ``str(e)`` — and
        :class:`AdapterNotRunning` when :meth:`stop` came while it was being spawned /
        connected (the new process is killed at once: Stop during start must not leave a
        debuggee without a debugger)."""
        self._eof = asyncio.Event()
        if isinstance(self.target, AdapterServer):
            await self._start_server(self.target)
            return
        if isinstance(self.target, AdapterSocket):
            reader, writer = await _connect(self.target)
            if self._stopping:
                writer.close()
                raise AdapterNotRunning(f"{self.name}: stopped while connecting")
            self._io.open_socket(reader, writer)
            return
        proc = await self._io.spawn(self.target.argv, cwd=self.target.cwd, env=self.target.env)
        if self._stopping:
            await self._io.kill()
            self.returncode = proc.returncode
            self._eof.set()
            raise AdapterNotRunning(f"{self.name}: stopped while starting")
        self.pid = proc.pid
        self._io.open_process()

    async def _start_server(self, t: AdapterServer) -> None:
        """Spawn a listening adapter, connect while it lives (``OSError`` with its stderr
        tail when it exits or never listens; it is killed then)."""
        proc = await self._io.spawn_server(t.argv, cwd=t.cwd, env=t.env)
        self.pid = proc.pid
        target = AdapterSocket(t.host, t.port, t.connect_timeout)
        try:
            reader, writer = await _connect(
                target,
                alive=lambda: proc.returncode is None,
                stopping=lambda: self._stopping,
                name=self.name,
            )
        except BaseException as e:
            await self._io.kill()
            self.returncode = proc.returncode
            assert self._eof is not None
            self._eof.set()
            if isinstance(e, OSError) and not isinstance(e, AdapterNotRunning):
                tail = "\n".join(self._io.stderr_tail)
                raise OSError(f"{e}" + (f"\n{tail}" if tail else "")) from e
            raise
        if self._stopping:
            writer.close()
            await self._io.kill()
            self.returncode = proc.returncode
            assert self._eof is not None
            self._eof.set()
            raise AdapterNotRunning(f"{self.name}: stopped while connecting")
        self._io.open_socket(reader, writer)

    async def wait_closed(self, timeout: float | None = None) -> bool:
        """Wait until the adapter closed its end (it exited). True if it did in time."""
        if self._eof is None:
            return True
        try:
            async with asyncio.timeout(timeout):
                await self._eof.wait()
        except TimeoutError:
            return False
        return True

    async def stop(self, timeout: float = 2.0) -> None:
        """Wait up to ``timeout`` for the adapter to close by itself, then kill its tree
        (process) or close the connection (socket)."""
        self._stopping = True
        if not self._io.opened:
            return
        if not self._exited:
            await self.wait_closed(timeout)
        proc = self._io.proc
        if proc is not None:
            await self._io.kill()
            self.returncode = proc.returncode
        await self._io.close()
        for t in list(self._incoming):
            t.cancel()

    # -- requests --------------------------------------------------------------------------
    async def request(self, command: str, arguments: Any = None, *, timeout: float | None) -> Any:
        if self._exited or not self._io.opened:
            raise AdapterNotRunning(f"{self.name}: debug adapter is not running")
        seq = self._conn.send_request(command, arguments)
        fut = self._pending.add(seq)
        self._io.flush()

        def abandon() -> None:  # timeout / the awaiting task was cancelled
            self._conn.forget(seq)
            if self.supports_cancel and not self._exited and command != "cancel":
                cseq = self._conn.send_request("cancel", {"requestId": seq})
                self._conn.forget(cseq)  # fire and forget
            self._io.flush()

        return await self._pending.wait(seq, fut, timeout, abandon)

    # -- receiving (the transport's read loop calls these) ---------------------------------
    async def _on_eof(self) -> None:
        proc = self._io.proc
        if proc is not None:
            self.returncode = proc.returncode
        if proc is not None and proc.returncode is not None:
            what = f"exited (code {self.returncode})"
        elif isinstance(self.target, AdapterServer):  # a TCP adapter we started
            what = "closed the connection"
        elif proc is not None:  # stdout closed, the process is not reaped yet
            what = "exited"
        else:
            what = "closed the connection"
        err = AdapterNotRunning(f"{self.name}: debug adapter {what}")
        self._pending.fail_all(err)
        if self._eof is not None:
            self._eof.set()
        if not self._stopping:
            tail = "\n".join(self._io.stderr_tail)
            message = f"debug adapter {what}" + (f"\n{tail}" if tail else "")
            try:
                self.hooks.on_exit(self.returncode, message)
            except Exception:
                log.exception("%s: on_exit hook failed", self.name)

    def _dispatch(self, msg: protocol.Message) -> None:
        match msg:
            case protocol.Response(request_seq=seq, body=body):
                self._pending.resolve(seq, body)
            case protocol.ErrorResponse(request_seq=seq, error=error):
                self._pending.reject(seq, error)
            case protocol.Event(event=event, body=body):
                try:
                    self.hooks.on_event(event, body)
                except Exception:
                    log.exception("%s: handling event %s failed", self.name, event)
            case protocol.ReverseRequest():
                task = asyncio.create_task(self._answer(msg))
                self._incoming.add(task)
                task.add_done_callback(self._incoming.discard)
            case protocol.ProtocolError(message=message):
                log.warning("%s: protocol error: %s", self.name, message)

    async def _answer(self, req: protocol.ReverseRequest) -> None:
        try:
            body = await self.hooks.on_reverse_request(req.command, req.arguments)
        except protocol.DapError as e:
            self._conn.respond(req, error=e.message)
        except asyncio.CancelledError:
            if not self._exited:
                self._conn.respond(req, error="cancelled")
                self._io.flush()
            raise
        except Exception as e:
            log.exception("%s: answering %s failed", self.name, req.command)
            self._conn.respond(req, error=str(e) or type(e).__name__)
        else:
            self._conn.respond(req, body)
        self._io.flush()


async def _connect(
    target: AdapterSocket,
    *,
    alive: Callable[[], bool] | None = None,
    stopping: Callable[[], bool] | None = None,
    name: str = "",
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    """``open_connection`` with retries for ``target.connect_timeout`` seconds; with
    ``alive`` (the adapter process we started) only while it runs; ``stopping``: a Stop
    meanwhile ends the attempts at once (:class:`AdapterNotRunning`)."""
    deadline = time.monotonic() + target.connect_timeout
    while True:
        try:
            return await asyncio.open_connection(target.host, target.port, limit=1 << 20)
        except OSError as e:
            if stopping is not None and stopping():
                raise AdapterNotRunning(f"{name}: stopped while connecting") from e
            if alive is not None and not alive():
                raise OSError(
                    f"the debug adapter exited before it listened on port {target.port}"
                ) from e
            if time.monotonic() >= deadline:
                raise OSError(
                    f"cannot connect to the debug adapter at {target.host}:{target.port}: {e}"
                ) from e
            await asyncio.sleep(CONNECT_RETRY)
