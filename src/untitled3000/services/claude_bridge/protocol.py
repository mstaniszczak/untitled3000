r"""Every message shape of the Claude Code IDE protocol, in one module (no I/O, no wx).

Claude Code talks to an editor over a local WebSocket: JSON-RPC 2.0 messages carrying a
WebSocket variant of MCP (``initialize`` / ``tools/list`` / ``tools/call`` plus a few
notifications of its own). The protocol is not documented for third-party editors; this
module follows the open-source re-implementation **coder/claudecode.nvim**, ``PROTOCOL.md``
and its tool modules at commit :data:`REFERENCE_COMMIT` (2026-11-10); the handshake (``/``,
subprotocol ``mcp``, the auth header), ``initialize`` (``2025-11-25``),
``notifications/initialized``, ``ide_connected`` and ``tools/list`` were checked against
Claude Code :data:`CHECKED_CLI_VERSION`. When Claude Code changes the protocol, this is
the one file to patch (``docs/dev/claude-bridge.md``).

* JSON-RPC framing: :func:`parse_message`, :func:`response`, :func:`error_response`,
  :func:`notification`, the :class:`ToolError` raised by tool implementations;
* MCP: :func:`initialize_result`, :data:`TOOLS` (name, description, input schema;
  ``close_tab`` is callable but not listed, like claudecode.nvim), :func:`tools_list`,
  :func:`validate_arguments`;
* tool results: :func:`text_result`, :func:`json_result` (JSON as the text of one content
  item — the shape every tool except ``openDiff`` answers with), the ``openDiff`` /
  ``close_tab`` / ``closeAllDiffTabs`` answers;
* editor → Claude notifications: :func:`selection_changed`, :func:`at_mentioned`;
* positions (:func:`position`) and ``file://`` URIs of *target* paths (:func:`file_uri`,
  :func:`uri_path`): paths here are always as the ``claude`` process sees them (Linux paths
  for a WSL target) — the caller maps them with the target's ``PathMapper``.

Positions: ``line`` is 0-based, ``character`` counts UTF-16 code units like VS Code (the
official integration; claudecode.nvim counts UTF-8 bytes). Claude Code 2.1.x reads only
the lines of a selection, so the unit is informational.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote, unquote

#: The claudecode.nvim commit whose PROTOCOL.md / tool schemas this module follows.
REFERENCE = "https://github.com/coder/claudecode.nvim/blob/{commit}/PROTOCOL.md"
REFERENCE_COMMIT = "c9fcdcd973571e6c53e5b44346da91dc4c954963"
#: The Claude Code version the handshake and the lock file were checked against
#: (``core/claude_target.VERIFIED_CLAUDE_VERSION``, ``docs/dev/wsl-networking.md``).
CHECKED_CLI_VERSION = "2.1.332"

#: MCP protocol versions we answer ``initialize`` with (the client's if listed, else the
#: first). Claude Code 2.1.332 asks for 2025-11-25; claudecode.nvim answers 2024-11-05.
MCP_VERSIONS: tuple[str, ...] = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
SERVER_NAME = "untitled3000"

# -- JSON-RPC error codes -----------------------------------------------------------------
PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603
#: Tool execution failed (claudecode.nvim's default for tool errors).
TOOL_ERROR = -32000
#: getDiagnostics for a file that is not open.
FILE_NOT_OPEN = -32001

# -- methods ----------------------------------------------------------------------------
INITIALIZE = "initialize"
INITIALIZED = "notifications/initialized"
TOOLS_LIST = "tools/list"
TOOLS_CALL = "tools/call"
PROMPTS_LIST = "prompts/list"
RESOURCES_LIST = "resources/list"
PING = "ping"
#: Claude → editor after ``initialize``: ``{"pid": <claude's process id>}``.
IDE_CONNECTED = "ide_connected"
SELECTION_CHANGED = "selection_changed"
AT_MENTIONED = "at_mentioned"

# -- openDiff / close answers -----------------------------------------------------------
FILE_SAVED = "FILE_SAVED"
DIFF_REJECTED = "DIFF_REJECTED"
TAB_CLOSED = "TAB_CLOSED"


class ProtocolError(ValueError):
    """A message that is not JSON-RPC 2.0 (answered with ``code`` when it had an id)."""

    def __init__(self, code: int, message: str, msg_id: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.msg_id = msg_id


class ToolError(Exception):
    """A tool call that failed: answered as a JSON-RPC error (``code``, ``message``,
    ``data``)."""

    def __init__(self, message: str, *, code: int = TOOL_ERROR, data: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data

    def to_json(self) -> dict[str, Any]:
        err: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.data is not None:
            err["data"] = self.data
        return err


# == JSON-RPC ================================================================================
@dataclass(frozen=True, slots=True)
class Request:
    id: Any
    method: str
    params: dict[str, Any]


@dataclass(frozen=True, slots=True)
class Notification:
    method: str
    params: dict[str, Any]


@dataclass(frozen=True, slots=True)
class Response:
    """A response to a request *we* sent (the bridge sends none today; parsed and dropped)."""

    id: Any
    result: Any = None
    error: Any = None


type Message = Request | Notification | Response


def parse_message(text: str | bytes) -> Message:
    """One received WebSocket text frame → a message; :class:`ProtocolError` otherwise."""
    try:
        data = json.loads(text)
    except (ValueError, RecursionError) as e:  # bad UTF-8, JSON, a huge integer
        raise ProtocolError(PARSE_ERROR, f"Parse error: {e}") from None
    if not isinstance(data, dict) or data.get("jsonrpc") != "2.0":
        msg_id = data.get("id") if isinstance(data, dict) else None
        raise ProtocolError(INVALID_REQUEST, "Not a JSON-RPC 2.0 message", msg_id)
    msg_id = data.get("id")
    method = data.get("method")
    if method is None:
        if "result" in data or "error" in data:
            return Response(msg_id, data.get("result"), data.get("error"))
        raise ProtocolError(INVALID_REQUEST, "Neither a request nor a response", msg_id)
    if not isinstance(method, str):
        raise ProtocolError(INVALID_REQUEST, "method must be a string", msg_id)
    params = data.get("params")
    if params is None:
        params = {}
    if not isinstance(params, dict):
        raise ProtocolError(INVALID_PARAMS, "params must be an object", msg_id)
    if "id" in data and msg_id is not None:
        return Request(msg_id, method, params)
    return Notification(method, params)


def _dump(obj: Mapping[str, Any]) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def response(msg_id: Any, result: Any) -> str:
    return _dump({"jsonrpc": "2.0", "id": msg_id, "result": result})


def error_response(msg_id: Any, code: int, message: str, data: Any = None) -> str:
    err: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return _dump({"jsonrpc": "2.0", "id": msg_id, "error": err})


def notification(method: str, params: Mapping[str, Any]) -> str:
    return _dump({"jsonrpc": "2.0", "method": method, "params": dict(params)})


# == MCP =====================================================================================
def initialize_result(params: Mapping[str, Any], server_version: str) -> dict[str, Any]:
    """Answer to ``initialize``: the client's protocol version when we know it."""
    asked = params.get("protocolVersion")
    version = asked if isinstance(asked, str) and asked in MCP_VERSIONS else MCP_VERSIONS[0]
    return {
        "protocolVersion": version,
        "capabilities": {
            "logging": {},
            "prompts": {"listChanged": True},
            "tools": {"listChanged": True},
        },
        "serverInfo": {"name": SERVER_NAME, "version": server_version},
    }


def client_info(params: Mapping[str, Any]) -> tuple[str, str]:
    """``(name, version)`` from ``initialize`` params (``claude-code``, ``2.1.332``)."""
    info = params.get("clientInfo")
    if not isinstance(info, dict):
        return "", ""
    return str(info.get("name") or ""), str(info.get("version") or "")


_SCHEMA = "http://json-schema.org/draft-07/schema#"


def _object(properties: Mapping[str, Any] | None = None, required: Sequence[str] = ()) -> dict:
    out: dict[str, Any] = {"type": "object"}
    if properties:
        out["properties"] = dict(properties)
    if required:
        out["required"] = list(required)
    out["additionalProperties"] = False
    out["$schema"] = _SCHEMA
    return out


def _s(description: str) -> dict[str, Any]:
    return {"type": "string", "description": description}


def _b(description: str, default: bool) -> dict[str, Any]:
    return {"type": "boolean", "description": description, "default": default}


@dataclass(frozen=True, slots=True)
class ToolSpec:
    name: str
    description: str
    input_schema: dict[str, Any] = field(default_factory=lambda: _object())
    #: listed in ``tools/list`` (``close_tab`` is called by Claude Code but not listed)
    listed: bool = True
    #: the answer waits for the user (openDiff): no time limit
    blocking: bool = False

    def to_json(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "inputSchema": self.input_schema,
        }


OPEN_FILE = "openFile"
OPEN_DIFF = "openDiff"
GET_CURRENT_SELECTION = "getCurrentSelection"
GET_LATEST_SELECTION = "getLatestSelection"
GET_OPEN_EDITORS = "getOpenEditors"
GET_WORKSPACE_FOLDERS = "getWorkspaceFolders"
GET_DIAGNOSTICS = "getDiagnostics"
CHECK_DOCUMENT_DIRTY = "checkDocumentDirty"
SAVE_DOCUMENT = "saveDocument"
CLOSE_TAB = "close_tab"
CLOSE_ALL_DIFF_TABS = "closeAllDiffTabs"

TOOLS: tuple[ToolSpec, ...] = (
    ToolSpec(
        OPEN_FILE,
        "Open a file in the editor and optionally select a range of text",
        _object(
            {
                "filePath": _s("Path to the file to open"),
                "preview": _b("Whether to open the file in preview mode", False),
                "startLine": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "Optional: Line number to start selection",
                },
                "endLine": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "Optional: Line number to end selection",
                },
                "startText": _s(
                    "Text pattern to find the start of the selection range. Selects from "
                    "the beginning of this match."
                ),
                "endText": _s(
                    "Text pattern to find the end of the selection range. Selects up to the "
                    "end of this match. If not provided, only the startText match will be "
                    "selected."
                ),
                "selectToEndOfLine": _b(
                    "If true, selection will extend to the end of the line containing the "
                    "endText match.",
                    False,
                ),
                "makeFrontmost": _b(
                    "Whether to make the file the active editor tab. If false, the file will "
                    "be opened in the background without changing focus.",
                    True,
                ),
            },
            ["filePath"],
        ),
    ),
    ToolSpec(
        OPEN_DIFF,
        "Open a diff view comparing old file content with new file content",
        _object(
            {
                "old_file_path": _s("Path to the old file to compare"),
                "new_file_path": _s("Path to the new file to compare"),
                "new_file_contents": _s("Contents for the new file version"),
                "tab_name": _s("Name for the diff tab/view"),
            },
            ["old_file_path", "new_file_path", "new_file_contents", "tab_name"],
        ),
        blocking=True,
    ),
    ToolSpec(GET_CURRENT_SELECTION, "Get the current text selection in the active editor"),
    ToolSpec(
        GET_LATEST_SELECTION,
        "Get the most recent text selection (even if not in the active editor)",
    ),
    ToolSpec(GET_OPEN_EDITORS, "Get list of currently open files"),
    ToolSpec(GET_WORKSPACE_FOLDERS, "Get all workspace folders currently open in the IDE"),
    ToolSpec(
        GET_DIAGNOSTICS,
        "Get language diagnostics (errors, warnings) from the editor",
        _object(
            {
                "uri": _s(
                    "Optional file URI to get diagnostics for. If not provided, gets "
                    "diagnostics for all open files."
                )
            }
        ),
    ),
    ToolSpec(
        CHECK_DOCUMENT_DIRTY,
        "Check if a document has unsaved changes (is dirty)",
        _object({"filePath": _s("Path to the file to check")}, ["filePath"]),
    ),
    ToolSpec(
        SAVE_DOCUMENT,
        "Save a document with unsaved changes",
        _object({"filePath": _s("Path to the file to save")}, ["filePath"]),
    ),
    ToolSpec(
        CLOSE_TAB,
        "Close a diff tab by name",
        _object({"tab_name": _s("The tab_name of the diff to close")}, ["tab_name"]),
        listed=False,
    ),
    ToolSpec(CLOSE_ALL_DIFF_TABS, "Close all diff tabs in the editor"),
)

TOOLS_BY_NAME: dict[str, ToolSpec] = {t.name: t for t in TOOLS}


def tools_list() -> dict[str, Any]:
    return {"tools": [t.to_json() for t in TOOLS if t.listed]}


_JSON_TYPES: dict[str, tuple[type, ...]] = {
    "string": (str,),
    "boolean": (bool,),
    "integer": (int,),
    "object": (dict,),
}


def validate_arguments(spec: ToolSpec, args: Any) -> dict[str, Any]:
    """The tool's ``arguments`` checked against its schema (required fields, simple types,
    integer minimums); unknown fields are ignored (Claude Code may add some).
    :class:`ToolError` ``INVALID_PARAMS`` otherwise."""
    if args is None:
        args = {}
    if not isinstance(args, dict):
        raise ToolError("Invalid params", code=INVALID_PARAMS, data="arguments must be an object")
    props: dict[str, Any] = spec.input_schema.get("properties", {})
    for name in spec.input_schema.get("required", ()):
        if args.get(name) is None:
            raise ToolError(
                "Invalid params", code=INVALID_PARAMS, data=f"Missing required parameter: {name}"
            )
    out: dict[str, Any] = {}
    for name, schema in props.items():
        value = args.get(name)
        if value is None:
            if "default" in schema:
                out[name] = schema["default"]
            continue
        types = _JSON_TYPES.get(schema.get("type", ""), (object,))
        bad = not isinstance(value, types) or (
            schema.get("type") == "integer" and isinstance(value, bool)
        )
        if bad:
            raise ToolError(
                "Invalid params",
                code=INVALID_PARAMS,
                data=f"{name} must be of type {schema.get('type')}",
            )
        minimum = schema.get("minimum")
        if minimum is not None and value < minimum:
            raise ToolError(
                "Invalid params", code=INVALID_PARAMS, data=f"{name} must be >= {minimum}"
            )
        out[name] = value
    return out


# == tool results ============================================================================
def text_result(*texts: str) -> dict[str, Any]:
    """MCP ``CallToolResult``: one text content item per argument."""
    return {"content": [{"type": "text", "text": t} for t in texts]}


def json_result(obj: Any) -> dict[str, Any]:
    """JSON-stringified data as the text of one content item (the tools' answer shape)."""
    return text_result(json.dumps(obj, ensure_ascii=False))


def failure(message: str) -> dict[str, Any]:
    """``{"success": false, "message": …}`` — a tool's "nothing to report" answer."""
    return json_result({"success": False, "message": message})


def diff_saved(final_content: str) -> dict[str, Any]:
    """openDiff accepted: ``FILE_SAVED`` + the content Claude Code then writes to the file."""
    return text_result(FILE_SAVED, final_content)


def diff_rejected(tab_name: str) -> dict[str, Any]:
    return text_result(DIFF_REJECTED, tab_name)


def tab_closed() -> dict[str, Any]:
    return text_result(TAB_CLOSED)


def closed_all_diffs(count: int) -> dict[str, Any]:
    return text_result(f"CLOSED_{count}_DIFF_TABS")


def opened_file(path: str, message: str | None = None) -> dict[str, Any]:
    """openFile with ``makeFrontmost`` (the default): a plain message."""
    return text_result(message or f"Opened file: {path}")


def opened_file_details(path: str, language_id: str, line_count: int) -> dict[str, Any]:
    """openFile with ``makeFrontmost: false``: JSON details."""
    return json_result(
        {"success": True, "filePath": path, "languageId": language_id, "lineCount": line_count}
    )


# == positions, selections, URIs =============================================================
def position(line: int, character: int) -> dict[str, int]:
    return {"line": line, "character": character}


def selection_payload(
    *,
    text: str,
    file_path: str,
    start: tuple[int, int],
    end: tuple[int, int],
) -> dict[str, Any]:
    """The selection object of ``selection_changed`` / ``getCurrentSelection`` /
    ``getLatestSelection``: ``start`` / ``end`` are ``(line, character)``, ``end`` exclusive;
    an empty selection is the caret (``isEmpty``)."""
    empty = start == end
    return {
        "text": "" if empty else text,
        "filePath": file_path,
        "fileUrl": file_uri(file_path),
        "selection": {
            "start": position(*start),
            "end": position(*end),
            "isEmpty": empty,
        },
    }


def selection_changed(payload: Mapping[str, Any]) -> str:
    return notification(SELECTION_CHANGED, payload)


def selection_result(payload: Mapping[str, Any] | None, *, none_message: str) -> dict[str, Any]:
    if payload is None:
        return failure(none_message)
    return json_result({"success": True, **payload})


def at_mentioned(file_path: str, line_start: int | None, line_end: int | None) -> str:
    """``at_mentioned``: ``lineStart`` / ``lineEnd`` 0-based, ``lineEnd`` the last line (both
    left out for a whole file); ``filePath`` absolute (as the target sees it)."""
    params: dict[str, Any] = {"filePath": file_path}
    if line_start is not None:
        params["lineStart"] = line_start
        params["lineEnd"] = line_start if line_end is None else max(line_start, line_end)
    return notification(AT_MENTIONED, params)


_DRIVE = re.compile(r"^([A-Za-z]):[\\/]")
_SAFE = "/!$&'()*+,;=@~:"


def file_uri(path: str) -> str:
    r"""``file://`` URI of a target path: ``/home/me/a b.py`` → ``file:///home/me/a%20b.py``;
    ``C:\Work\x.py`` → ``file:///C:/Work/x.py``; UNC ``\\srv\share\x`` → ``file://srv/share/x``."""
    s = path.replace("\\", "/") if _DRIVE.match(path) or path.startswith("\\\\") else path
    if s.startswith("//"):
        host, _, rest = s[2:].partition("/")
        return f"file://{quote(host, safe='')}/{quote(rest, safe=_SAFE)}"
    if _DRIVE.match(s):
        return "file:///" + s[0].upper() + quote(s[1:], safe=_SAFE)
    return "file://" + quote(s if s.startswith("/") else "/" + s, safe=_SAFE)


def uri_path(uri_or_path: str) -> str:
    r"""The target path of a ``file://`` URI (``file:///C:/x`` / ``file:///c%3A/x`` →
    ``C:/x``; ``file:///home/x`` → ``/home/x``); anything else is returned unchanged."""
    if uri_or_path[:5].lower() != "file:":
        return uri_or_path
    rest = uri_or_path[5:].split("#", 1)[0].split("?", 1)[0]
    host = ""
    if rest.startswith("//"):
        host, slash, rest = rest[2:].partition("/")
        rest = slash + rest
    p = unquote(rest)
    if host and host.lower() != "localhost":
        return "//" + unquote(host) + p
    m = re.match(r"^/([A-Za-z]):(/|$)", p)
    if m:
        return m.group(1).upper() + p[2:]
    return p
