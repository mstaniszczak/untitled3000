"""The DAP side of a bridge: requests from the editor on stdin, responses and events on
stdout (``Content-Length`` framing, :mod:`untitled3000.core.jsonrpc`).

A bridge subclasses :class:`DapServer` and defines ``async def on_<command>(self, args)`` for
each request it supports: the returned dict is the response body, a :class:`DapFailure` (or
any other exception) a failed response with its text. Requests are handled one after the
other, in the order they arrive; a handler that must not hold up the next request (a step
whose answer is the next stop) starts a task with :meth:`DapServer.spawn`.

stdout belongs to the protocol: a bridge never prints (a debuggee's output goes out as
``output`` events). stdin is read by a thread (pipes cannot be awaited on Windows) that hands
the frames to the loop.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import sys
import threading
from collections.abc import Coroutine
from typing import Any, BinaryIO, NoReturn

from untitled3000.core.jsonrpc import FrameParser, ProtocolError, encode_frame

log = logging.getLogger(__name__)


class DapFailure(Exception):
    """A request cannot be done; the text is shown to the user."""


class DapServer:
    def __init__(self, stdin: BinaryIO | None = None, stdout: BinaryIO | None = None) -> None:
        self._in = stdin if stdin is not None else sys.stdin.buffer
        self._out = stdout if stdout is not None else sys.stdout.buffer
        self._seq = 0
        self._write_lock = threading.Lock()
        self._queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        self._tasks: set[asyncio.Task[Any]] = set()
        self._done = asyncio.Event()
        self.exit_code = 0

    # -- sending ------------------------------------------------------------------------
    def _send(self, message: dict[str, Any]) -> None:
        with self._write_lock:
            self._seq += 1
            data = encode_frame({"seq": self._seq, **message})
            try:
                self._out.write(data)
                self._out.flush()
            except OSError, ValueError:  # the editor is gone
                self._done.set()

    def event(self, name: str, body: dict[str, Any] | None = None) -> None:
        self._send({"type": "event", "event": name, "body": body or {}})

    def output(self, text: str, category: str = "console") -> None:
        if text:
            self.event("output", {"category": category, "output": text})

    def spawn(self, coro: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
        """Run ``coro`` beside the request loop; a failure is logged, not lost."""
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._task_done)
        return task

    def _task_done(self, task: asyncio.Task[Any]) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            log.error("bridge task failed", exc_info=task.exception())

    def finish(self, exit_code: int = 0) -> None:
        """End :meth:`run` once the requests already read are answered."""
        self.exit_code = exit_code
        self._done.set()

    # -- receiving ----------------------------------------------------------------------
    def _read_stdin(self, loop: asyncio.AbstractEventLoop) -> None:
        parser = FrameParser()
        read = getattr(self._in, "read1", self._in.read)
        try:
            while True:
                data = read(65536)
                if not data:
                    break
                for msg in parser.feed(data):
                    if isinstance(msg, ProtocolError) or not isinstance(msg, dict):
                        continue
                    loop.call_soon_threadsafe(self._queue.put_nowait, msg)
        except OSError, ValueError:
            pass
        finally:
            with contextlib.suppress(RuntimeError):  # the loop is closed already
                loop.call_soon_threadsafe(self._queue.put_nowait, None)

    async def _handle(self, msg: dict[str, Any]) -> None:
        if msg.get("type") != "request":
            return
        command = str(msg.get("command", ""))
        base = {"type": "response", "request_seq": msg.get("seq"), "command": command}
        handler = getattr(self, f"on_{command}", None)
        if handler is None:
            self._send({**base, "success": False, "message": f"{command} is not supported"})
            return
        args = msg.get("arguments")
        try:
            body = await handler(args if isinstance(args, dict) else {})
        except DapFailure as e:
            self._send({**base, "success": False, "message": str(e)})
        except Exception as e:
            log.exception("request %s failed", command)
            self._send({**base, "success": False, "message": f"{type(e).__name__}: {e}"})
        else:
            self._send({**base, "success": True, "body": body or {}})
            after = getattr(self, f"after_{command}", None)
            if after is not None:
                after()

    async def _serve(self) -> None:
        while True:
            msg = await self._queue.get()
            if msg is None:  # stdin closed: the editor is gone
                self._done.set()
                return
            await self._handle(msg)

    async def close(self) -> None:
        """Release what the bridge holds (processes, sockets); called once at the end."""

    async def run(self) -> int:
        loop = asyncio.get_running_loop()
        threading.Thread(target=self._read_stdin, args=(loop,), daemon=True).start()
        serve = asyncio.ensure_future(self._serve())
        await self._done.wait()
        serve.cancel()
        try:
            await self.close()
        finally:
            for task in list(self._tasks):
                task.cancel()
        return self.exit_code


def main(server_type: type[DapServer]) -> NoReturn:
    """Run a bridge until the editor disconnects or closes the pipe."""
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)

    async def run() -> int:
        return await server_type().run()

    code = asyncio.run(run())
    # the stdin thread may sit in a read the interpreter cannot interrupt at shutdown
    with contextlib.suppress(OSError, ValueError):
        sys.stdout.flush()
    os._exit(code)
