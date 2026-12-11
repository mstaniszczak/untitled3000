"""A minimal MCP server over plain HTTP, JSON responses only (asyncio, no wx).

It answers the requests the hook listener hands it (``hook_server.HookServer`` does the HTTP:
the bearer token, the caps, the connection limit; this module is the protocol on top). The
subset, as Claude Code 2.1.339 uses it (the handshake order it was checked against):

* ``POST`` with one JSON-RPC message:

  * ``initialize`` → the protocol version (the client's when we support it, else our newest,
    :data:`PROTOCOL_VERSIONS`), ``tools`` capability, our name; the header ``Mcp-Session-Id``
    (issued, not enforced: no state hangs on it);
  * a notification (no ``id``) or a response of the client → ``202``, empty;
  * ``tools/list``, ``tools/call``, ``ping``;
  * any other method (``server/discover`` — the draft protocol's first probe, the client
    falls back —, ``resources/list`` …) → the JSON-RPC error ``-32601``;
  * not JSON → ``400`` with ``-32700``; not a single JSON-RPC message (a batch, a scalar) →
    ``400`` with ``-32600``;

* ``GET`` → ``405`` (no server-initiated event channel: SSE is not offered, and Claude Code
  accepts that);
* ``DELETE`` → ``200`` (the session ends; nothing to free).

A ``tools/call`` hands ``(terminal, tool name, arguments)`` to the ``call`` the owner gave and
shows the model its ``(text, is_error)``: a failure of the tool is a tool result with
``isError`` (the model may retry), never an HTTP or protocol error. The call is bounded
(:data:`CALL_TIMEOUT_S`). Nothing raises out of :meth:`McpServer.handle`.
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

log = logging.getLogger(__name__)

#: newest first: what we speak
PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
#: seconds one tool call may take
CALL_TIMEOUT_S = 30.0
SESSION_HEADER = "Mcp-Session-Id"

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603

#: ``call(terminal id, tool name, arguments) -> (text, is_error)``
type ToolCaller = Callable[[str, str, dict[str, Any]], Awaitable[tuple[str, bool]]]


@dataclass(frozen=True, slots=True)
class McpReply:
    """An HTTP answer: status, JSON body (may be empty) and extra headers."""

    status: int
    body: bytes = b""
    headers: tuple[tuple[str, str], ...] = ()


def _dump(doc: Mapping[str, Any]) -> bytes:
    return json.dumps(doc, separators=(",", ":"), ensure_ascii=True).encode("ascii")


def _error(msg_id: object, code: int, message: str, status: int = 200) -> McpReply:
    doc = {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}
    return McpReply(status, _dump(doc))


def _result(msg_id: object, result: Mapping[str, Any], *headers: tuple[str, str]) -> McpReply:
    return McpReply(200, _dump({"jsonrpc": "2.0", "id": msg_id, "result": result}), headers)


class McpServer:
    """The protocol side of one endpoint. ``tools``: the tool definitions ``tools/list``
    shows (name, description, ``inputSchema``)."""

    def __init__(
        self,
        tools: Sequence[Mapping[str, Any]],
        call: ToolCaller,
        *,
        name: str = "untitled3000",
        version: str = "0",
    ) -> None:
        self.tools = [dict(t) for t in tools]
        self._names = {str(t["name"]) for t in self.tools}
        self._call = call
        self.name = name
        self.version = version

    async def handle(self, method: str, terminal: str, body: bytes) -> McpReply:
        """The answer to an HTTP ``method`` request of ``terminal``'s ``claude`` with
        ``body`` (already authorised and capped by the listener)."""
        try:
            if method == "GET":
                return McpReply(405, headers=(("Allow", "POST, DELETE"),))
            if method == "DELETE":
                return McpReply(200)
            if method != "POST":
                return McpReply(405, headers=(("Allow", "POST, DELETE"),))
            return await self._post(terminal, body)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("MCP request of %s failed", terminal or "?")
            return _error(None, INTERNAL_ERROR, "Internal error", 500)

    async def _post(self, terminal: str, body: bytes) -> McpReply:
        try:
            msg = json.loads(body.decode("utf-8"))
        except UnicodeDecodeError, ValueError, RecursionError:
            return _error(None, PARSE_ERROR, "Parse error", 400)
        if not isinstance(msg, dict):
            return _error(None, INVALID_REQUEST, "Send one JSON-RPC message per request", 400)
        method = msg.get("method")
        if not isinstance(method, str):
            if "result" in msg or "error" in msg:  # an answer of the client to a request of ours
                return McpReply(202)
            return _error(msg.get("id"), INVALID_REQUEST, "Invalid request", 400)
        if "id" not in msg:  # a notification
            return McpReply(202)
        msg_id = msg["id"]
        if isinstance(msg_id, bool) or not isinstance(msg_id, (int, str)):
            return _error(None, INVALID_REQUEST, "Invalid request id", 400)
        params = msg.get("params")
        if params is None:
            params = {}
        if not isinstance(params, dict):
            return _error(msg_id, INVALID_PARAMS, "params must be an object")
        if method == "initialize":
            wanted = params.get("protocolVersion")
            version = wanted if wanted in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0]
            return _result(
                msg_id,
                {
                    "protocolVersion": version,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": self.name, "version": self.version},
                },
                (SESSION_HEADER, secrets.token_hex(16)),
            )
        if method == "ping":
            return _result(msg_id, {})
        if method == "tools/list":
            return _result(msg_id, {"tools": self.tools})
        if method == "tools/call":
            return await self._tools_call(msg_id, terminal, params)
        return _error(msg_id, METHOD_NOT_FOUND, "Method not found")

    async def _tools_call(self, msg_id: object, terminal: str, params: dict[str, Any]) -> McpReply:
        name = params.get("name")
        if not isinstance(name, str) or name not in self._names:
            return _error(msg_id, INVALID_PARAMS, "Unknown tool")
        arguments = params.get("arguments")
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            return _error(msg_id, INVALID_PARAMS, "arguments must be an object")
        try:
            text, is_error = await asyncio.wait_for(
                self._call(terminal, name, arguments), CALL_TIMEOUT_S
            )
        except TimeoutError:
            text, is_error = "The editor did not answer in time.", True
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("MCP tool %s of %s failed", name, terminal or "?")
            text, is_error = "The editor failed to handle the call.", True
        return _result(
            msg_id, {"content": [{"type": "text", "text": text}], "isError": bool(is_error)}
        )
