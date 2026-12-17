"""The byte pipe between a client and one peer (loop thread only, not thread-safe).

:class:`StreamTransport` owns the I/O of a message-based client and nothing of its
protocol:

* **process** — :meth:`~StreamTransport.spawn` starts the peer with
  :func:`untitled3000.services.process.spawn` (stdin / stdout / stderr piped, no console
  window, job object on Windows / own session on POSIX); :meth:`~StreamTransport.open_process`
  then starts the stdout read loop and the stderr drain (each line logged at debug level as
  ``"<name> stderr: <line>"``, the last ``stderr_tail`` lines kept for crash messages);
* **socket** — :meth:`~StreamTransport.open_socket` reads an already connected stream pair
  (connecting, retries included, is the client's business: only DAP does it);
* **reading** — every chunk goes to the sans-IO connection (:class:`Codec`), each decoded
  message to ``dispatch``, then whatever the handlers queued is flushed. When the stream
  ends (EOF, a reader failure) the transport is *at EOF* (writes are dropped), waits up to
  2 s for the process to be reaped and awaits ``on_eof`` once — the client fails its pending
  requests and reports the exit there;
* **writing** — :meth:`~StreamTransport.flush` writes the connection's queued bytes to the
  socket / stdin without awaiting (no back-pressure: messages are small and the peer reads
  continuously); a closing stream or a write error (debug log) drops them;
* **stopping** — :meth:`~StreamTransport.kill` kills the process tree;
  :meth:`~StreamTransport.close` closes the socket and lets the reader tasks finish (≤ 1 s
  each) before cancelling them. The graceful part (LSP ``shutdown`` / ``exit``, waiting for a
  debug adapter to leave) is the client's.

Two per-client choices are parameters, not unified (they differ today):
``kill_on_reader_error`` (a failing reader kills the process tree at once — LSP) and
``quiet_connection_errors`` (a ``ConnectionError`` from the reader is a debug-level
"connection lost", not a logged failure — DAP).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from collections import deque
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from typing import Protocol

from untitled3000.services import process

STDERR_TAIL = 20
EOF_REAP_WAIT = 2.0  # s to wait for the process to be reaped before on_eof
TASK_GRACE = 1.0  # s a reader task / the socket may take to finish on close()


class Codec[E](Protocol):
    """The sans-IO side of a connection (``jsonrpc.Connection``, ``DapConnection``)."""

    def receive(self, data: bytes) -> Iterable[E]: ...

    def data_to_send(self) -> bytes: ...


class StreamTransport[E]:
    def __init__(
        self,
        name: str,
        conn: Codec[E],
        dispatch: Callable[[E], None],
        on_eof: Callable[[], Awaitable[None]],
        *,
        logger: logging.Logger,
        task_prefix: str,
        kill_on_reader_error: bool = False,
        quiet_connection_errors: bool = False,
        stderr_tail: int = STDERR_TAIL,
    ) -> None:
        self.name = name
        self.proc: process.Process | None = None
        self.at_eof = False  # the peer's end is gone (EOF / reader failure): writes dropped
        self._conn = conn
        self._dispatch = dispatch
        self._on_eof = on_eof
        self._log = logger
        self._task_prefix = task_prefix
        self._kill_on_reader_error = kill_on_reader_error
        self._quiet_connection_errors = quiet_connection_errors
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._tasks: list[asyncio.Task[None]] = []
        self._stderr: deque[str] = deque(maxlen=stderr_tail)

    # -- state -----------------------------------------------------------------------------
    @property
    def opened(self) -> bool:
        """Reading started (:meth:`open_process` / :meth:`open_socket` ran)."""
        return self._reader is not None

    @property
    def stderr_tail(self) -> list[str]:
        return list(self._stderr)

    # -- opening ---------------------------------------------------------------------------
    async def spawn(
        self,
        argv: Sequence[str],
        *,
        cwd: str | os.PathLike[str] | None = None,
        env: Mapping[str, str] | None = None,
    ) -> process.Process:
        """Start the peer process (all three pipes); :attr:`proc` is set, nothing is read
        until :meth:`open_process`. ``OSError`` if it cannot be started."""
        self.proc = await process.spawn(
            argv, cwd=cwd, env=env, stdin=True, stdout=True, stderr=True
        )
        return self.proc

    async def spawn_server(
        self,
        argv: Sequence[str],
        *,
        cwd: str | os.PathLike[str] | None = None,
        env: Mapping[str, str] | None = None,
    ) -> process.Process:
        """Start a peer that listens on a socket (a TCP debug adapter): :attr:`proc` is set
        (killed by :meth:`kill`), its stderr drained into the tail, its stdout ignored;
        connect to it and :meth:`open_socket`. ``OSError`` if it cannot be started."""
        self.proc = proc = await process.spawn(
            argv, cwd=cwd, env=env, stdin=False, stdout=False, stderr=True
        )
        assert proc.stderr is not None
        name = f"{self._task_prefix}-{self.name}-stderr"
        self._tasks.append(asyncio.create_task(self._drain_stderr(proc.stderr), name=name))
        return proc

    def open_process(self) -> None:
        """Start reading the spawned process: stdout read loop + stderr drain."""
        proc = self.proc
        assert proc is not None and proc.stdout is not None and proc.stderr is not None
        self._reader = proc.stdout
        prefix = f"{self._task_prefix}-{self.name}"
        self._tasks = [
            asyncio.create_task(self._read_loop(proc.stdout), name=f"{prefix}-stdout"),
            asyncio.create_task(self._drain_stderr(proc.stderr), name=f"{prefix}-stderr"),
        ]

    def open_socket(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Start reading a connected stream pair (written through ``writer``)."""
        self._reader, self._writer = reader, writer
        name = f"{self._task_prefix}-{self.name}-tcp"
        self._tasks = [*self._tasks, asyncio.create_task(self._read_loop(reader), name=name)]

    # -- writing ---------------------------------------------------------------------------
    def flush(self) -> None:
        """Write what the connection queued (dropped at EOF / when there is no stream)."""
        data = self._conn.data_to_send()
        if not data or self.at_eof:
            return
        stream = (
            self._writer
            if self._writer is not None
            else (self.proc.stdin if self.proc is not None else None)
        )
        if stream is None:
            return
        try:
            if stream.is_closing():
                return
            stream.write(data)
        except (OSError, RuntimeError) as e:
            self._log.debug("%s: write failed: %r", self.name, e)

    # -- reading ---------------------------------------------------------------------------
    async def _read_loop(self, reader: asyncio.StreamReader) -> None:
        try:
            while True:
                data = await reader.read(process.CHUNK_SIZE)
                if not data:
                    break
                for msg in self._conn.receive(data):
                    self._dispatch(msg)
                self.flush()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            if self._quiet_connection_errors and isinstance(e, ConnectionError):
                self._log.debug("%s: connection lost: %r", self.name, e)
            else:
                self._log.exception("%s: reader failed", self.name)
                if self._kill_on_reader_error and self.proc is not None:
                    # treated as the end of the peer: the process must go too, or it
                    # lingers next to a successor
                    with contextlib.suppress(Exception):
                        await process.kill_tree(self.proc)
        await self._at_eof()

    async def _at_eof(self) -> None:
        self.at_eof = True
        proc = self.proc
        if proc is not None:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(asyncio.shield(proc.wait()), EOF_REAP_WAIT)
        await self._on_eof()

    async def _drain_stderr(self, stderr: asyncio.StreamReader) -> None:
        try:
            async for batch in process.iter_lines(stderr):
                for raw in batch:
                    line = raw.decode("utf-8", "replace")
                    self._stderr.append(line)
                    self._log.debug("%s stderr: %s", self.name, line)
        except OSError, ValueError:
            pass

    # -- stopping --------------------------------------------------------------------------
    async def kill(self) -> None:
        """Kill the process tree (and reap it); nothing for a socket. Never raises."""
        if self.proc is not None:
            await process.kill_tree(self.proc)

    async def close(self) -> None:
        """Close the socket (≤ 1 s) and let the reader tasks end (≤ 1 s each, then they are
        cancelled). Call after :meth:`kill` for a process."""
        if self._writer is not None:
            self._writer.close()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self._writer.wait_closed(), TASK_GRACE)
        for t in self._tasks:
            if not t.done():
                with contextlib.suppress(TimeoutError, asyncio.CancelledError):
                    await asyncio.wait_for(asyncio.shield(t), TASK_GRACE)
            if not t.done():
                t.cancel()
