"""The listener of Claude Code's HTTP hooks (``core/claude_hooks.py``; asyncio, no wx).

A deliberately tiny HTTP/1.1 server: one request per connection, ``POST`` to the fixed
paths of :data:`~untitled3000.core.claude_hooks.EVENTS` only, the bearer token compared with
:func:`secrets.compare_digest`, hard caps on the header (:data:`MAX_HEADER`), the body
(:data:`MAX_BODY` — prompts can be long) and the time a client may take to send its request
(:data:`READ_TIMEOUT_S`). Answers are always empty: ``200`` (accepted — also for a body it
cannot use: a hook failing is no reason to disturb Claude Code), ``400`` (no HTTP),
``401`` (token), ``404`` (path), ``405`` (method), ``411`` (no length), ``413`` (too big).
An answer body could be put into Claude Code's context or block the prompt, so none is ever
sent. Nothing raises into the event loop.

``handle(event)`` runs on the loop thread and returns an awaitable: the ``200`` is sent once
it is done (the caller bounds the wait — Claude Code waits for the answer before it goes on).

The same listener (same port, host, token, caps and connection limit) also serves the MCP
endpoint of the agent's review guide on ``/mcp`` and ``/mcp/<terminal id>``
(:class:`~untitled3000.services.claude_bridge.mcp_http.McpServer`, given as ``mcp``): the
hooks' bearer token (checked before anything else: a client without it learns nothing about
the paths; then ``Host`` must be an address of this listener, else ``403``), a request with an
``Origin`` header refused (``403``: a browser page has no business here), then the protocol
decides (``GET`` → ``405``, ``DELETE`` → ``200``,
``POST`` → a JSON body). ``events=False``: the hook paths answer ``404`` (only the guide is
on); ``mcp=None`` or ``mcp_enabled()`` false: ``/mcp`` answers ``404``.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import secrets
import socket
from collections.abc import Awaitable, Callable, Collection
from dataclasses import dataclass

from untitled3000.core.claude_hooks import (
    EVENTS,
    HookEvent,
    HookPayloadError,
    parse_hook,
    split_hook_path,
    split_mcp_path,
)
from untitled3000.services.claude_bridge.mcp_http import McpServer

log = logging.getLogger(__name__)

#: bytes of the request line + headers at most
MAX_HEADER = 16 * 1024
#: bytes of a request body at most
MAX_BODY = 1024 * 1024
#: seconds a client has to send its complete request
READ_TIMEOUT_S = 10.0
#: connections served at the same time at most (more are closed at once)
MAX_CONNECTIONS = 16
#: seconds a refused client has to finish sending what it was sending (see :func:`_linger`)
LINGER_S = 1.0
#: the same for a client that did not prove itself (bad / missing token, refused ``Host`` /
#: ``Origin``, no HTTP): a short time to drain, and its connection slot is free again at once, so
#: such a client cannot keep :data:`MAX_CONNECTIONS` busy
QUICK_LINGER_S = 0.2
QUICK_DRAIN = MAX_BODY

_REASONS = {
    200: "OK",
    202: "Accepted",
    400: "Bad Request",
    401: "Unauthorized",
    403: "Forbidden",
    404: "Not Found",
    405: "Method Not Allowed",
    411: "Length Required",
    413: "Content Too Large",
    500: "Internal Server Error",
}

type HookHandler = Callable[[HookEvent], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class _Request:
    method: str
    path: str
    body: bytes
    mcp: bool = False
    terminal: str = ""


class _Reject(Exception):
    """``quick``: the client is not authenticated (see :data:`QUICK_LINGER_S`)."""

    def __init__(self, status: int, *, quick: bool = False) -> None:
        super().__init__(status)
        self.status = status
        self.quick = quick


class HookServer:
    """Serves hook requests on an already bound, listening ``sock`` (see the module
    docstring). :meth:`start` / :meth:`close` run on the loop thread."""

    def __init__(
        self,
        sock: socket.socket,
        token: str,
        handle: HookHandler,
        *,
        events: bool = True,
        mcp: McpServer | None = None,
        mcp_enabled: Callable[[], bool] = lambda: True,
        hosts: Collection[str] = (),
    ) -> None:
        self.sock = sock
        self.events = events
        self.mcp = mcp
        self._mcp_enabled = mcp_enabled
        self.port = int(sock.getsockname()[1])
        bound = str(sock.getsockname()[0])
        names = {"127.0.0.1", "localhost", "[::1]", _bracket(bound), *map(_bracket, hosts)}
        #: the ``Host`` values a client may use: where this listener is bound and the
        #: addresses ``claude`` is given for it (anything else, e.g. a rebinding page, is refused)
        self.allowed_hosts = frozenset(f"{n}:{self.port}".lower() for n in names if n)
        self._token = f"Bearer {token}".encode()
        self._handle = handle
        self._server: asyncio.Server | None = None
        self._active = 0
        self.closed = False

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._serve, sock=self.sock, limit=MAX_HEADER)

    async def close(self) -> None:
        self.closed = True
        server = self._server
        if server is None:
            with contextlib.suppress(OSError):
                self.sock.close()
            return
        server.close()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(server.wait_closed(), 5)

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if self._active >= MAX_CONNECTIONS or self.closed:
            writer.close()
            return
        self._active += 1
        held = True
        try:
            try:
                req = await asyncio.wait_for(self._read(reader), READ_TIMEOUT_S)
            except _Reject as r:
                await _answer(writer, r.status)
                if r.quick:
                    self._active -= 1  # an unauthenticated client holds no slot while it lingers
                    held = False
                    await _linger(reader, writer, QUICK_LINGER_S, QUICK_DRAIN)
                else:
                    await _linger(reader, writer)
                return
            except TimeoutError, asyncio.IncompleteReadError, ConnectionError:
                return
            except asyncio.LimitOverrunError, ValueError:  # header over the limit (no token yet)
                await _answer(writer, 413)
                self._active -= 1
                held = False
                await _linger(reader, writer, QUICK_LINGER_S, QUICK_DRAIN)
                return
            if req.mcp:
                await self._mcp(writer, req)
                return
            path = req.path
            try:
                event = parse_hook(path, req.body)
            except HookPayloadError as e:
                log.warning("Claude Code hook %s: ignored a request: %s", path, e)
                await _answer(writer, 200)
                return
            try:
                await self._handle(event)
            except Exception:
                log.exception("Claude Code hook %s failed", path)
            await _answer(writer, 200)
        except Exception:
            log.exception("Claude Code hook listener: a request failed")
        finally:
            if held:
                self._active -= 1
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()

    async def _mcp(self, writer: asyncio.StreamWriter, req: _Request) -> None:
        mcp = self.mcp
        if mcp is None:  # cannot happen: _read refused it
            await _answer(writer, 404)
            return
        reply = await mcp.handle(req.method, req.terminal, req.body)
        await _answer(writer, reply.status, reply.body, reply.headers)

    async def _read(self, reader: asyncio.StreamReader) -> _Request:
        head = await reader.readuntil(b"\r\n\r\n")
        try:
            lines = head.decode("latin-1").split("\r\n")
            method, target, version = lines[0].split(" ")
        except ValueError:
            raise _Reject(400, quick=True) from None
        if not version.startswith("HTTP/1."):
            raise _Reject(400, quick=True)
        headers: dict[str, str] = {}
        for line in lines[1:]:
            if not line:
                continue
            name, sep, value = line.partition(":")
            if not sep:
                raise _Reject(400, quick=True)
            headers[name.strip().lower()] = value.strip()
        path = target.split("?", 1)[0]
        # the token first: a client without it learns nothing about the paths
        given = headers.get("authorization", "").encode("latin-1")
        if not secrets.compare_digest(given, self._token):
            log.warning("Claude Code hook listener: refused a request without the right token")
            raise _Reject(401, quick=True)
        host = headers.get("host")
        if host is not None and host.lower() not in self.allowed_hosts:
            log.warning("Claude Code hook listener: refused a request for host %r", host[:60])
            raise _Reject(403, quick=True)
        is_mcp, terminal = split_mcp_path(path)
        if is_mcp:
            if self.mcp is None or self.closed or not self._mcp_enabled():
                raise _Reject(404)
            if "origin" in headers:
                raise _Reject(403, quick=True)
        elif not self.events or split_hook_path(path)[0] not in EVENTS:
            raise _Reject(404)
        elif method != "POST":
            raise _Reject(405)
        body = await _read_body(reader, headers, required=not is_mcp)
        return _Request(method, path, body, is_mcp, terminal)


def _bracket(host: str) -> str:
    return f"[{host}]" if ":" in host and not host.startswith("[") else host


async def _read_body(
    reader: asyncio.StreamReader, headers: dict[str, str], *, required: bool
) -> bytes:
    """The request body: chunked, or ``Content-Length`` bytes (absent: ``411`` when
    ``required``, else no body); over :data:`MAX_BODY` → ``413``."""
    if "chunked" in headers.get("transfer-encoding", "").lower():
        return await _read_chunked(reader)
    length = headers.get("content-length")
    if length is None:
        if required:
            raise _Reject(411)
        return b""
    if not length.isdigit():
        raise _Reject(400)
    if int(length) > MAX_BODY:
        raise _Reject(413)
    return await reader.readexactly(int(length))


async def _read_chunked(reader: asyncio.StreamReader) -> bytes:
    body = bytearray()
    while True:
        size_line = (await reader.readuntil(b"\r\n")).split(b";", 1)[0].strip()
        try:
            size = int(size_line, 16)
        except ValueError:
            raise _Reject(400) from None
        if size < 0 or len(body) + size > MAX_BODY:
            raise _Reject(413)
        if size == 0:
            while (await reader.readuntil(b"\r\n")) != b"\r\n":  # trailers
                pass
            return bytes(body)
        body += await reader.readexactly(size)
        if await reader.readexactly(2) != b"\r\n":
            raise _Reject(400)


async def _linger(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    seconds: float = LINGER_S,
    limit: int = MAX_BODY,
) -> None:
    """After an answer sent before the whole request was read: end the sending side and
    read what the client still sends (at most ``limit`` bytes, for ``seconds``: by default
    :data:`MAX_BODY` / :data:`LINGER_S`; an unauthenticated client gets the quick values).

    Closing a socket with unread bytes resets the connection (at once on Windows), and the
    client loses the answer already on its way: a refused client got a connection error
    instead of its ``401``."""
    with contextlib.suppress(Exception):
        if writer.can_write_eof():
            writer.write_eof()
        async with asyncio.timeout(seconds):
            left = limit
            while left > 0 and (chunk := await reader.read(min(left, 64 * 1024))):
                left -= len(chunk)


async def _answer(
    writer: asyncio.StreamWriter,
    status: int,
    body: bytes = b"",
    headers: tuple[tuple[str, str], ...] = (),
) -> None:
    lines = [f"HTTP/1.1 {status} {_REASONS[status]}"]
    if body:
        lines.append("Content-Type: application/json")
    lines += [f"{k}: {v}" for k, v in headers]
    lines += [f"Content-Length: {len(body)}", "Connection: close", "", ""]
    with contextlib.suppress(Exception):
        writer.write("\r\n".join(lines).encode("ascii") + body)
        await writer.drain()
