r"""Claude Code hooks for the agent changes review (pure, stdlib only; no wx).

A ``claude`` the editor starts gets four Claude Code hooks of ``"type": "http"`` through the
command-line flag ``--settings <inline JSON>`` (:func:`hooks_settings_json`) — nothing is
written to any ``.claude/settings*.json``:

* ``UserPromptSubmit`` → ``POST http://HOST:PORT/prompt`` — Claude Code waits for the answer
  before it works on the prompt, so the editor takes a ``prompt`` checkpoint first. Claude
  Code also fires it for prompts nobody typed (a background subagent reporting back, a
  scheduled task, a message of another session) and no field tells them apart;
* ``Stop`` → ``POST http://HOST:PORT/stop`` — the turn ended (a ``turn_end`` checkpoint);
* ``PreToolUse`` / ``PostToolUse`` of the file-writing tools (:data:`WRITE_TOOLS`) →
  ``POST …/pre-tool`` / ``…/post-tool`` — Claude Code (also a subagent of it) is about to
  write a file / wrote it: the editor reads the file before the write (its exact content
  before the change) and lists it afterwards, whatever git or the ignore rules say.

``HOST:PORT`` is the hook listener of the terminal's bridge endpoint
(``services/claude_bridge/hook_server.py``); the request carries
``Authorization: Bearer $U3K_HOOK_TOKEN`` — Claude Code fills the variable in from its own
environment (``allowedEnvVars``), so the token is neither on the command line nor in a file.

Verified with Claude Code 2.1.337 inside WSL: the settings document below (given as a file),
the POST reaching the Windows side at the WSL gateway address, the variable interpolation,
the JSON bodies (:func:`parse_hook`), and that Claude Code waits for the answer (a body
``{"decision": "block"}`` blocks the prompt — so the listener never sends a body).
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from untitled3000.core.paths import is_inside
from untitled3000.core.review.ask import TOOL_NAME as ASK_TOOL
from untitled3000.core.review.guide import TOOL_NAME as GUIDE_TOOL

#: the environment variable carrying the listener's token into ``claude``
HOOK_TOKEN_ENV = "U3K_HOOK_TOKEN"
#: the listener's paths per hook event
PROMPT_PATH = "/prompt"
STOP_PATH = "/stop"
PRE_TOOL_PATH = "/pre-tool"
POST_TOOL_PATH = "/post-tool"
#: Claude Code's timeout of one hook request (seconds; failing is non-blocking)
HOOK_TIMEOUT_S = 20
#: ... of a tool hook (a tool call must never wait long for the editor)
TOOL_HOOK_TIMEOUT_S = 5
#: seconds the listener holds a prompt's answer at most while its checkpoint is taken
PROMPT_ANSWER_CAP_S = 8.0
#: ... a ``PreToolUse`` answer at most while the file about to be written is read
PRE_TOOL_ANSWER_CAP_S = 3.0
#: the command-line flag our document is passed with
SETTINGS_FLAG = "--settings"
#: the MCP endpoint of the agent's review guide (``services/claude_bridge/mcp_http.py``) is
#: served by the hook listener on this path (+ ``/<terminal id>``); Claude Code gets it
#: through an inline ``--mcp-config`` naming the server :data:`MCP_SERVER`
MCP_PATH = "/mcp"
MCP_SERVER = "untitled3000"
MCP_CONFIG_FLAG = "--mcp-config"
#: the permission rules that let the guide tool and the tool that answers a reviewer's
#: question run without asking (``permissions.allow``)
GUIDE_TOOL_RULE = f"mcp__{MCP_SERVER}__{GUIDE_TOOL}"
ASK_TOOL_RULE = f"mcp__{MCP_SERVER}__{ASK_TOOL}"
#: a terminal id that may follow a hook path (``/prompt/t3``): letters, digits, ``_``, ``-``
#: only — it travels on a command line (a ``claude.cmd`` shim goes through ``cmd.exe``)
_TERMINAL_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
#: the tools whose calls write a file (``MultiEdit`` only exists in older Claude Code
#: versions). Each gets its own matcher group — an exact name: a ``|`` list would put a
#: shell metacharacter on the command line the settings travel on (a ``claude.cmd`` shim)
WRITE_TOOLS = ("Edit", "Write", "MultiEdit", "NotebookEdit")
#: the keys of ``tool_input`` naming the file such a tool writes
TOOL_PATH_KEYS = ("file_path", "notebook_path")

type HookKind = Literal["prompt", "stop", "pre_tool", "post_tool"]

#: path → (event kind, ``hook_event_name`` Claude Code sends)
EVENTS: dict[str, tuple[HookKind, str]] = {
    PROMPT_PATH: ("prompt", "UserPromptSubmit"),
    STOP_PATH: ("stop", "Stop"),
    PRE_TOOL_PATH: ("pre_tool", "PreToolUse"),
    POST_TOOL_PATH: ("post_tool", "PostToolUse"),
}
#: the kinds of the tool hooks
TOOL_KINDS: tuple[HookKind, ...] = ("pre_tool", "post_tool")
#: the kinds whose answer waits for the editor (``done()``), with the most seconds it waits
HELD: dict[HookKind, float] = {"prompt": PROMPT_ANSWER_CAP_S, "pre_tool": PRE_TOOL_ANSWER_CAP_S}


class HookPayloadError(ValueError):
    """A hook request body that is not what Claude Code sends."""


@dataclass(frozen=True, slots=True)
class HookEvent:
    """One hook call. ``prompt`` is empty except for ``prompt``; ``cwd`` is a target path (a
    Linux path for a WSL target). Tool hooks: ``tool`` (its name) and ``path`` — the file it
    writes as Claude Code names it (a target path; "" when the call names none), replaced
    by the editor's path before the event reaches the window (``Bridge._deliver_hook``);
    ``agent_id`` is set when a subagent made the call. ``background``: the tasks still
    running in the background when the turn stopped (``stop``). ``received``:
    ``time.monotonic()`` when the listener got the request (0 = unknown) — a held answer
    (:data:`HELD`) is sent that many seconds later at the latest. ``terminal``: the id of
    the terminal whose Claude Code sent it, from the request's path ("" = not named)."""

    kind: HookKind
    session_id: str = ""
    prompt: str = ""
    cwd: str = ""
    stop_hook_active: bool = False
    tool: str = ""
    path: str = ""
    agent_id: str = ""
    background: int = 0
    received: float = 0.0
    terminal: str = ""


def _url_host(host: str) -> str:
    return f"[{host}]" if ":" in host else host


def split_hook_path(path: str) -> tuple[str, str]:
    """``/prompt/t3`` → ``("/prompt", "t3")``; a path without a terminal id (or with
    something that is none) comes back unchanged with ``""``."""
    head, sep, tail = path.rpartition("/")
    if sep and head in EVENTS and _TERMINAL_ID.fullmatch(tail):
        return head, tail
    return path, ""


def split_mcp_path(path: str) -> tuple[bool, str]:
    """``/mcp/t3`` → ``(True, "t3")``; ``/mcp`` → ``(True, "")``; any other path →
    ``(False, "")`` (also ``/mcp/`` + something that is no terminal id)."""
    if path == MCP_PATH:
        return True, ""
    head, sep, tail = path.rpartition("/")
    if sep and head == MCP_PATH and _TERMINAL_ID.fullmatch(tail):
        return True, tail
    return False, ""


def hooks_settings(host: str, port: int, terminal: str = "") -> dict[str, Any]:
    """The ``--settings`` document: the HTTP hooks pointing at ``host:port`` (the tool
    hooks only for the file-writing tools, :data:`WRITE_TOOLS`). ``terminal``: the id of
    the terminal this Claude Code runs in, appended to every hook's path — one listener
    serves all Claude Code terminals of a project, and a hook's payload does not say which
    of them sent it (an id that is not plain letters / digits is left out)."""
    base = f"http://{_url_host(host)}:{int(port)}"
    suffix = f"/{terminal}" if _TERMINAL_ID.fullmatch(terminal) else ""

    def entry(path: str, kind: HookKind) -> list[dict[str, Any]]:
        tool = kind in TOOL_KINDS
        hook = {
            "type": "http",
            "url": base + path + suffix,
            "timeout": TOOL_HOOK_TIMEOUT_S if tool else HOOK_TIMEOUT_S,
            "headers": {"Authorization": f"Bearer ${HOOK_TOKEN_ENV}"},
            "allowedEnvVars": [HOOK_TOKEN_ENV],
        }
        if not tool:
            return [{"hooks": [hook]}]
        return [{"matcher": name, "hooks": [hook]} for name in WRITE_TOOLS]

    return {"hooks": {name: entry(path, kind) for path, (kind, name) in EVENTS.items()}}


def hooks_settings_json(host: str, port: int, terminal: str = "") -> str:
    """:func:`hooks_settings` as one compact line of ASCII JSON (the flag's value)."""
    doc = hooks_settings(host, port, terminal)
    return json.dumps(doc, separators=(",", ":"), ensure_ascii=True)


def mcp_config(host: str, port: int, terminal: str = "") -> dict[str, Any]:
    """The ``--mcp-config`` document: one HTTP server, the editor's endpoint of
    ``terminal``, the token from ``${U3K_HOOK_TOKEN}`` (Claude Code fills the variable in
    from its own environment, so the token is not on the command line)."""
    suffix = f"/{terminal}" if _TERMINAL_ID.fullmatch(terminal) else ""
    return {
        "mcpServers": {
            MCP_SERVER: {
                "type": "http",
                "url": f"http://{_url_host(host)}:{int(port)}{MCP_PATH}{suffix}",
                "headers": {"Authorization": f"Bearer ${{{HOOK_TOKEN_ENV}}}"},
            }
        }
    }


def _json_line(doc: Mapping[str, Any]) -> str:
    return json.dumps(doc, separators=(",", ":"), ensure_ascii=True)


def has_settings_flag(args: Sequence[str]) -> bool:
    """The profile's own arguments already pass ``--settings`` (then ours is not added:
    how Claude Code combines two of them is not known)."""
    return any(a == SETTINGS_FLAG or a.startswith(SETTINGS_FLAG + "=") for a in args)


def hook_argv(args: Sequence[str], host: str, port: int, terminal: str = "") -> list[str]:
    """``args`` (a Claude Code profile's arguments) followed by our ``--settings`` —
    unchanged when they have their own (:func:`has_settings_flag`).

    After them, not in front: a profile may start Claude Code through a launcher that takes
    the program as its first argument (``npx @anthropic-ai/claude-code``); the flag must
    reach Claude Code, not the launcher."""
    if has_settings_flag(args):
        return list(args)
    return [*args, SETTINGS_FLAG, hooks_settings_json(host, port, terminal)]


def _text(d: Mapping[str, Any], key: str, *, required: bool = False) -> str:
    v = d.get(key)
    if v is None and not required:
        return ""
    if not isinstance(v, str):
        raise HookPayloadError(f"{key!r} must be a string")
    return v


def parse_hook(path: str, body: bytes) -> HookEvent:
    """The event of a hook request to ``path`` (with or without a terminal id,
    :func:`split_hook_path`) with JSON ``body``; raises
    :class:`HookPayloadError` for an unknown path, a body that is no JSON object, a
    ``hook_event_name`` of another path or fields of the wrong type. Unknown keys are
    ignored (Claude Code adds keys between versions)."""
    path, terminal = split_hook_path(path)
    ev = EVENTS.get(path)
    if ev is None:
        raise HookPayloadError(f"unknown hook path {path!r}")
    kind, name = ev
    try:
        data = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as e:
        raise HookPayloadError(f"not JSON: {e}") from None
    if not isinstance(data, dict):
        raise HookPayloadError("not a JSON object")
    if data.get("hook_event_name") != name:
        raise HookPayloadError(f"hook_event_name is not {name!r}")
    prompt = _text(data, "prompt", required=kind == "prompt")
    active = data.get("stop_hook_active", False)
    tool = path = ""
    if kind in TOOL_KINDS:
        tool = _text(data, "tool_name", required=True)
        tool_input = data.get("tool_input")
        if isinstance(tool_input, dict):
            path = next(
                (v for k in TOOL_PATH_KEYS if isinstance(v := tool_input.get(k), str) and v), ""
            )
    tasks = data.get("background_tasks")
    return HookEvent(
        kind,
        session_id=_text(data, "session_id"),
        prompt=prompt if kind == "prompt" else "",
        cwd=_text(data, "cwd"),
        stop_hook_active=active is True,
        tool=tool,
        path=path,
        agent_id=_text(data, "agent_id"),
        background=len(tasks) if isinstance(tasks, list) else 0,
        terminal=terminal,
    )


def hook_root(
    cwd: str, to_host: Callable[[str], Path], project_root: str | os.PathLike[str]
) -> Path | None:
    """``project_root`` when the hook's ``cwd`` (a target path; ``to_host`` maps it to an
    editor path, e.g. ``PathMapper.to_host``) is that folder or inside it; ``None`` when it
    is elsewhere or cannot be mapped. An empty ``cwd`` (not sent) counts as the root: the
    listener belongs to one terminal of that project."""
    root = Path(project_root)
    if not cwd:
        return root
    try:
        host = to_host(cwd)
    except ValueError:  # PathNotMappable
        return None
    return root if is_inside(host, root) else None


def tool_file(
    event: HookEvent, to_host: Callable[..., Path], project_root: str | os.PathLike[str]
) -> Path | None:
    """The editor's path of the file a tool hook's call writes (``event.path``, a target
    path; a relative one against ``event.cwd``; ``to_host(path, cwd=…)`` maps it, e.g.
    ``PathMapper.to_host``) when it lies inside ``project_root``; None: no path, not
    mappable, or outside the project."""
    if not event.path:
        return None
    try:
        host = to_host(event.path, cwd=event.cwd or None)
    except ValueError:  # PathNotMappable
        return None
    return host if is_inside(host, Path(project_root)) else None


def claude_argv(
    args: Sequence[str],
    host: str,
    port: int,
    terminal: str = "",
    *,
    hooks: bool = True,
    guide: bool = False,
) -> list[str]:
    """``args`` followed by what the editor passes to a ``claude`` it starts: ``hooks`` →
    the HTTP hooks, ``guide`` → the MCP server of the agent's review guide
    (``--mcp-config``) and the permission for its tools. Both hooks and the permission
    travel in one ``--settings`` document — left out (the profile's own stays) when
    ``args`` have a ``--settings`` flag, and then the tool asks the user the first time.
    ``--mcp-config`` may be given several times: ours sits next to the profile's own. Never
    ``--strict-mcp-config``: the user's other MCP servers keep working. After the profile's
    arguments, like :func:`hook_argv`."""
    out = list(args)
    if not has_settings_flag(args):
        doc: dict[str, Any] = {}
        if hooks:
            doc.update(hooks_settings(host, port, terminal))
        if guide:
            doc["permissions"] = {"allow": [GUIDE_TOOL_RULE, ASK_TOOL_RULE]}
        if doc:
            out += [SETTINGS_FLAG, _json_line(doc)]
    if guide:
        out += [MCP_CONFIG_FLAG, _json_line(mcp_config(host, port, terminal))]
    return out
