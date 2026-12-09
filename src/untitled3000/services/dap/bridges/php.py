"""PHP debugging: a DAP adapter for Xdebug 3 (``python -m untitled3000.services.dap.bridges.php``).

Xdebug connects *to the IDE*: the bridge listens on a TCP port and every connection — one
PHP script run or web request — is a DAP thread. Two ways to use it (the ``launch``
arguments, built by :class:`untitled3000.services.dap.web.PhpAdapter`):

* ``program`` given: the bridge starts ``php`` on it with Xdebug told to connect to the
  bridge's port (a free one unless ``port`` is given); the session ends with the script.
* no ``program`` ("Listen for Xdebug"): it listens on ``port`` (9003) until the session is
  stopped — for a web server, ``symfony server:start``, a container (``pathMappings``) …

Xdebug obeys commands only while a script is stopped, so breakpoints changed while it runs
reach it at its next stop (new connections get them at once), and there is no pause.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from typing import Any

from untitled3000.services.dap.bridges import dbgp
from untitled3000.services.dap.bridges.dbgp import DbgpError, PathMap, Property
from untitled3000.services.dap.bridges.server import DapFailure, DapServer, main

DEFAULT_PORT = 9003
MAX_CHILDREN = 100  # per page
MAX_PAGES = 20
#: what Xdebug can break on besides lines (``breakpoint_set -t exception -x <name>``)
EXCEPTION_FILTERS = (
    ("Error", "Errors", True),
    ("Exception", "Exceptions (also caught ones)", False),
    ("Warning", "Warnings", False),
    ("Notice", "Notices", False),
    ("Deprecated", "Deprecations", False),
    ("*", "Everything", False),
)
_STEP = {"next": "step_over", "stepIn": "step_into", "stepOut": "step_out"}
_HIT = re.compile(r"^\s*(>=|==|%)?\s*(\d+)\s*$")
_LOG_EXPR = re.compile(r"\{([^{}]+)\}")
#: an expression that only names a value: ``$a``, ``$a["k"][0]``, ``$this->items``, ``A::$b``
_VARIABLE = re.compile(
    r"""^(?:[\\\w]+::)?\$\w+(?:\[(?:\d+|"[^"\\]*"|'[^'\\]*')\]|->\w+|::\$?\w+)*$"""
)


@dataclass(frozen=True, slots=True)
class LineBreakpoint:
    id: int
    line: int  # 1-based
    condition: str = ""
    hit_condition: str = ""
    log_message: str = ""


@dataclass(eq=False)
class Connection:
    """One Xdebug connection (a script run or a web request) = one DAP thread."""

    id: int
    reader: asyncio.StreamReader
    writer: asyncio.StreamWriter
    name: str = ""
    state: str = "starting"  # starting | running | break | ended
    entry: bool = False  # the first stop is "entry"
    transaction: int = 0
    pending: dict[int, asyncio.Future[ET.Element]] = field(default_factory=dict)
    applied: dict[str, tuple[tuple[LineBreakpoint, ...], list[str]]] = field(default_factory=dict)
    applied_filters: dict[str, str] = field(default_factory=dict)  # filter → Xdebug id
    dap_ids: dict[str, int] = field(default_factory=dict)  # Xdebug breakpoint id → DAP id
    exception: tuple[str, str] | None = None  # (class / kind, message) of the current stop
    sync_lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    async def send(
        self, name: str, args: dict[str, object] | None = None, data: str = ""
    ) -> ET.Element:
        if self.state == "ended":
            raise DapFailure("the script has ended")
        self.transaction += 1
        fut: asyncio.Future[ET.Element] = asyncio.get_running_loop().create_future()
        self.pending[self.transaction] = fut
        self.writer.write(dbgp.command(name, self.transaction, args, data))
        return dbgp.check(await fut)

    def fail_pending(self) -> None:
        for fut in self.pending.values():
            if not fut.done():
                fut.set_exception(DapFailure("the script has ended"))
        self.pending.clear()


class PhpBridge(DapServer):
    def __init__(self, *a: Any, **kw: Any) -> None:
        super().__init__(*a, **kw)
        self.args: dict[str, Any] = {}
        self.paths = PathMap()
        self.server: asyncio.Server | None = None
        self.port = 0
        self.process: asyncio.subprocess.Process | None = None
        self.connections: dict[int, Connection] = {}
        self.ever_connected = False
        self.breakpoints: dict[str, tuple[LineBreakpoint, ...]] = {}  # local path → list
        self.filters: tuple[str, ...] = ()
        self._ids = 0
        self._handles: dict[int, tuple[Any, ...]] = {}
        self._terminated = False

    # -- handles (frames, scopes, values), valid until the thread runs again --------------
    def _ref(self, *value: Any) -> int:
        self._ids += 1
        self._handles[self._ids] = value
        return self._ids

    def _drop_handles(self, conn: Connection) -> None:
        for key in [k for k, v in self._handles.items() if v[1] is conn]:
            del self._handles[key]

    def _lookup(self, handle: object, kind: str | None = None) -> tuple[Any, ...]:
        value = self._handles.get(handle) if isinstance(handle, int) else None
        if value is None or (kind is not None and value[0] != kind):
            raise DapFailure("no longer available: the script has moved on")
        return value

    def _conn(self, thread_id: object) -> Connection:
        conn = self.connections.get(thread_id) if isinstance(thread_id, int) else None
        if conn is None and len(self.connections) == 1:
            conn = next(iter(self.connections.values()))
        if conn is None:
            raise DapFailure("no such PHP request (it has ended)")
        return conn

    # -- lifecycle ----------------------------------------------------------------------
    async def on_initialize(self, args: dict[str, Any]) -> dict[str, Any]:
        return {
            "supportsConfigurationDoneRequest": True,
            "supportsConditionalBreakpoints": True,
            "supportsHitConditionalBreakpoints": True,
            "supportsLogPoints": True,
            "supportsEvaluateForHovers": True,
            "supportsExceptionInfoRequest": True,
            "supportsTerminateRequest": True,
            "exceptionBreakpointFilters": [
                {"filter": f, "label": label, "default": default}
                for f, label, default in EXCEPTION_FILTERS
            ],
        }

    def after_initialize(self) -> None:
        self.event("initialized")

    def _roots(self) -> tuple[str, ...]:
        """The folders whose files a stack frame may open: the project, the working
        folder and the script's folder (next to the mapped ones, ``pathMappings``)."""
        program = self.args.get("program")
        return tuple(
            str(r)
            for r in (
                self.args.get("projectRoot"),
                self.args.get("cwd"),
                os.path.dirname(program) if isinstance(program, str) and program else None,
            )
            if r
        )

    async def on_launch(self, args: dict[str, Any]) -> dict[str, Any]:
        self.args = args
        self.paths = PathMap.from_launch(args.get("pathMappings"))
        program = args.get("program")
        host = str(args.get("hostname") or "127.0.0.1")
        port = args.get("port")
        if not isinstance(port, int) or isinstance(port, bool):
            port = 0 if program else DEFAULT_PORT
        try:
            self.server = await asyncio.start_server(self._connected, host, port)
        except OSError as e:
            raise DapFailure(
                f"cannot listen for Xdebug on {host}:{port}: {e.strerror or e} — is another "
                'debug session (or editor) using the port? Set "port" in the configuration'
            ) from None
        self.port = self.server.sockets[0].getsockname()[1]
        if not program:
            self.output(
                f"Listening for Xdebug on {host}:{self.port}. Start the PHP request with "
                "xdebug.mode=debug and xdebug.start_with_request=yes (or the XDEBUG_SESSION "
                f"cookie / XDEBUG_TRIGGER), xdebug.client_port={self.port}.\n"
            )
        return {}

    on_attach = on_launch

    async def on_configurationDone(self, args: dict[str, Any]) -> dict[str, Any]:
        if self.args.get("program"):
            await self._start_php()
        return {}

    async def _start_php(self) -> None:
        a = self.args
        argv = [
            str(a.get("runtimeExecutable") or "php"),
            *[str(x) for x in a.get("runtimeArgs") or []],
            "-dxdebug.mode=debug",
            "-dxdebug.start_with_request=yes",
            "-dxdebug.client_host=127.0.0.1",
            f"-dxdebug.client_port={self.port}",
            str(a["program"]),
            *[str(x) for x in a.get("args") or []],
        ]
        env = dict(os.environ)
        env["XDEBUG_MODE"] = "debug"  # an XDEBUG_MODE=off in the environment would win over -d
        for k, v in (a.get("env") or {}).items():
            if v is None:
                env.pop(k, None)
            else:
                env[k] = str(v)
        try:
            self.process = await asyncio.create_subprocess_exec(
                *argv,
                cwd=a.get("cwd") or None,
                env=env,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError as e:
            raise DapFailure(f"cannot start {argv[0]}: {e.strerror or e}") from None
        self.event("process", {"name": str(a["program"]), "systemProcessId": self.process.pid})
        self.spawn(self._watch_process(self.process))

    async def _pump(self, stream: asyncio.StreamReader | None, category: str) -> None:
        while stream is not None:
            data = await stream.read(8192)
            if not data:
                return
            self.output(data.decode("utf-8", "replace"), category)

    async def _watch_process(self, process: asyncio.subprocess.Process) -> None:
        await asyncio.gather(
            self._pump(process.stdout, "stdout"), self._pump(process.stderr, "stderr")
        )
        code = await process.wait()
        if not self.ever_connected and not self._terminated:
            self.output(
                "Xdebug did not connect: the script ran without the debugger. Is the Xdebug "
                'extension installed for this PHP ("php -v" says "with Xdebug")?\n',
                "important",
            )
        self.event("exited", {"exitCode": code})
        self._terminate()

    def _terminate(self) -> None:
        if not self._terminated:
            self._terminated = True
            self.event("terminated")

    async def on_terminate(self, args: dict[str, Any]) -> dict[str, Any]:
        await self._stop_debuggee()
        self._terminate()
        return {}

    async def on_disconnect(self, args: dict[str, Any]) -> dict[str, Any]:
        await self._stop_debuggee()
        return {}

    def after_disconnect(self) -> None:
        self.finish()

    async def _stop_debuggee(self) -> None:
        self._terminated = True if self.process is None else self._terminated
        if self.server is not None:
            self.server.close()
            self.server = None
        launched = self.process is not None
        for conn in list(self.connections.values()):
            # a launched script is killed below; a web request goes on without the debugger
            with contextlib.suppress(Exception):
                conn.writer.write(dbgp.command("stop" if launched else "detach", 0))
                conn.writer.close()
        if self.process is not None and self.process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                self.process.kill()

    async def close(self) -> None:
        await self._stop_debuggee()

    # -- Xdebug connections -------------------------------------------------------------
    async def _connected(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._ids += 1
        conn = Connection(self._ids, reader, writer)
        parser = dbgp.PacketParser()
        try:
            while conn.state != "ended":
                data = await reader.read(65536)
                if not data:
                    break
                for packet in parser.feed(data):
                    self._packet(conn, packet)
        except dbgp.PacketTooLarge as e:
            self.output(f"Xdebug connection dropped: {e}\n")
        except ConnectionError, OSError:
            pass
        finally:
            self._ended(conn)

    def _packet(self, conn: Connection, packet: ET.Element) -> None:
        if packet.tag == "init":
            conn.name = os.path.basename(dbgp.uri_to_path(packet.get("fileuri", ""))) or "PHP"
            self.connections[conn.id] = conn
            self.ever_connected = True
            self.spawn(self._begin(conn))
        elif packet.tag == "response":
            with contextlib.suppress(ValueError):
                fut = conn.pending.pop(int(packet.get("transaction_id", "0")), None)
                if fut is not None and not fut.done():
                    fut.set_result(packet)
        elif packet.tag == "stream":
            kind = "stderr" if packet.get("type") == "stderr" else "stdout"
            self.output(dbgp.text_of(packet), kind)
        elif packet.tag == "notify" and packet.get("name") == "breakpoint_resolved":
            bp = packet.find("breakpoint")
            dap_id = conn.dap_ids.get(bp.get("id", "")) if bp is not None else None
            if bp is not None and dap_id is not None and bp.get("lineno"):
                self.event(
                    "breakpoint",
                    {
                        "reason": "changed",
                        "breakpoint": {
                            "id": dap_id,
                            "verified": True,
                            "line": int(bp.get("lineno", "0")),
                        },
                    },
                )

    def _ended(self, conn: Connection) -> None:
        if conn.state == "ended":
            return
        conn.state = "ended"
        conn.fail_pending()
        with contextlib.suppress(Exception):
            conn.writer.close()
        self._drop_handles(conn)
        if self.connections.pop(conn.id, None) is not None:
            self.event("thread", {"reason": "exited", "threadId": conn.id})

    async def _begin(self, conn: Connection) -> None:
        settings = {"max_children": MAX_CHILDREN, "max_data": 8192, "max_depth": 1}
        custom = self.args.get("xdebugSettings")
        if isinstance(custom, dict):
            settings.update(custom)
        for name, value in {**settings, "resolved_breakpoints": 1, "notify_ok": 1}.items():
            with contextlib.suppress(DbgpError):  # an older Xdebug without the feature
                await conn.send("feature_set", {"n": name, "v": value})
        self.event("thread", {"reason": "started", "threadId": conn.id})
        await self._sync(conn)
        if self.args.get("stopOnEntry"):
            conn.entry = True
            self._resume(conn, "step_into")
        else:
            self._resume(conn, "run")

    # -- breakpoints --------------------------------------------------------------------
    async def on_setBreakpoints(self, args: dict[str, Any]) -> dict[str, Any]:
        path = str((args.get("source") or {}).get("path") or "")
        wanted: list[LineBreakpoint] = []
        for bp in args.get("breakpoints") or []:
            self._ids += 1
            wanted.append(
                LineBreakpoint(
                    self._ids,
                    int(bp.get("line", 0)),
                    str(bp.get("condition") or ""),
                    str(bp.get("hitCondition") or ""),
                    str(bp.get("logMessage") or ""),
                )
            )
        for bp in wanted:
            if bp.hit_condition and not _HIT.match(bp.hit_condition):
                raise DapFailure(
                    f'hit count {bp.hit_condition!r}: use a number, ">= N", "== N" or "% N"'
                )
        self.breakpoints[path] = tuple(wanted)
        for conn in self.connections.values():
            if conn.state == "break":
                self.spawn(self._sync(conn))
        return {"breakpoints": [{"id": bp.id, "verified": True, "line": bp.line} for bp in wanted]}

    async def on_setExceptionBreakpoints(self, args: dict[str, Any]) -> dict[str, Any]:
        self.filters = tuple(str(f) for f in args.get("filters") or [])
        for conn in self.connections.values():
            if conn.state == "break":
                self.spawn(self._sync(conn))
        return {}

    async def _sync(self, conn: Connection) -> None:
        """Bring the connection's breakpoints in line with the editor's (only while the
        script is stopped: Xdebug reads no commands while it runs)."""
        async with conn.sync_lock:
            for path, wanted in list(self.breakpoints.items()):
                have = conn.applied.get(path)
                if have is not None and have[0] is wanted:
                    continue
                for xid in have[1] if have else ():
                    conn.dap_ids.pop(xid, None)
                    with contextlib.suppress(DbgpError, DapFailure):
                        await conn.send("breakpoint_remove", {"d": xid})
                ids: list[str] = []
                uri = dbgp.path_to_uri(self.paths.to_remote(path))
                for bp in wanted:
                    hit = _HIT.match(bp.hit_condition) if bp.hit_condition else None
                    flags: dict[str, object] = {
                        "t": "conditional" if bp.condition else "line",
                        "f": uri,
                        "n": bp.line,
                        "h": hit.group(2) if hit else None,
                        "o": (hit.group(1) or ">=") if hit else None,
                    }
                    try:
                        resp = await conn.send("breakpoint_set", flags, bp.condition)
                    except DbgpError as e:
                        self.event(
                            "breakpoint",
                            {
                                "reason": "changed",
                                "breakpoint": {"id": bp.id, "verified": False, "message": str(e)},
                            },
                        )
                        continue
                    xid = resp.get("id", "")
                    ids.append(xid)
                    conn.dap_ids[xid] = bp.id
                conn.applied[path] = (wanted, ids)
            for name in [f for f in conn.applied_filters if f not in self.filters]:
                with contextlib.suppress(DbgpError, DapFailure):
                    await conn.send("breakpoint_remove", {"d": conn.applied_filters.pop(name)})
            for name in self.filters:
                if name not in conn.applied_filters:
                    with contextlib.suppress(DbgpError):
                        resp = await conn.send("breakpoint_set", {"t": "exception", "x": name})
                        conn.applied_filters[name] = resp.get("id", "")

    # -- running ------------------------------------------------------------------------
    def _resume(self, conn: Connection, command: str) -> None:
        conn.state = "running"
        conn.exception = None
        self._drop_handles(conn)
        self.spawn(self._run(conn, command))

    async def _run(self, conn: Connection, command: str) -> None:
        try:
            resp = await conn.send(command)
        except DbgpError, DapFailure:
            self._ended(conn)
            return
        status = resp.get("status")
        if status != "break":  # "stopping" / "stopped": the script is over
            with contextlib.suppress(Exception):
                conn.writer.write(dbgp.command("stop", 0))
            self._ended(conn)
            return
        conn.state = "break"
        message = resp.find("message")
        await self._sync(conn)
        reason, text = "breakpoint", ""
        if message is not None and message.get("exception"):
            reason = "exception"
            conn.exception = (message.get("exception", ""), (message.text or "").strip())
            text = conn.exception[0]
        elif conn.entry:
            reason = "entry"
        elif command != "run":
            reason = "step"
        elif message is not None and await self._logpoint(conn, message):
            self._resume(conn, "run")
            return
        conn.entry = False
        body: dict[str, Any] = {"reason": reason, "threadId": conn.id, "allThreadsStopped": False}
        if text:
            body["text"] = text
            body["description"] = f"{text}: {conn.exception[1]}" if conn.exception else text
        self.event("stopped", body)

    async def _logpoint(self, conn: Connection, message: ET.Element) -> bool:
        """The stop is at a logpoint: print its message (``{expression}`` evaluated)."""
        local = self.paths.to_local(dbgp.uri_to_path(message.get("filename", "")))
        line = int(message.get("lineno", "0") or 0)
        for path, bps in self.breakpoints.items():
            if os.path.normcase(os.path.normpath(path)) != os.path.normcase(
                os.path.normpath(local)
            ):
                continue
            for bp in bps:
                if bp.line == line and bp.log_message:
                    parts: list[str] = []
                    pos = 0
                    for m in _LOG_EXPR.finditer(bp.log_message):
                        parts.append(bp.log_message[pos : m.start()])
                        try:
                            parts.append(_plain(await self._eval(conn, m.group(1), 0)))
                        except (DbgpError, DapFailure) as e:
                            parts.append(f"<{e}>")
                        pos = m.end()
                    parts.append(bp.log_message[pos:])
                    self.output("".join(parts) + "\n", "console")
                    return True
        return False

    async def _resume_request(self, args: dict[str, Any], command: str) -> dict[str, Any]:
        conn = self._conn(args.get("threadId"))
        if conn.state != "break":
            raise DapFailure("the script is running")
        await self._sync(conn)
        self._resume(conn, command)
        return {"allThreadsContinued": False}

    async def on_continue(self, args: dict[str, Any]) -> dict[str, Any]:
        return await self._resume_request(args, "run")

    async def on_next(self, args: dict[str, Any]) -> dict[str, Any]:
        return await self._resume_request(args, "step_over")

    async def on_stepIn(self, args: dict[str, Any]) -> dict[str, Any]:
        return await self._resume_request(args, "step_into")

    async def on_stepOut(self, args: dict[str, Any]) -> dict[str, Any]:
        return await self._resume_request(args, "step_out")

    async def on_pause(self, args: dict[str, Any]) -> dict[str, Any]:
        raise DapFailure(
            "Xdebug cannot pause a running script: set a breakpoint where it should stop"
        )

    # -- inspection ---------------------------------------------------------------------
    async def on_threads(self, args: dict[str, Any]) -> dict[str, Any]:
        return {
            "threads": [
                {"id": c.id, "name": f"{c.name} (#{c.id})"} for c in self.connections.values()
            ]
        }

    async def on_stackTrace(self, args: dict[str, Any]) -> dict[str, Any]:
        conn = self._conn(args.get("threadId"))
        if conn.state != "break":
            return {"stackFrames": [], "totalFrames": 0}
        resp = await conn.send("stack_get")
        frames: list[dict[str, Any]] = []
        for el in resp.findall("stack"):
            level = int(el.get("level", "0"))
            remote = dbgp.uri_to_path(el.get("filename", ""))
            frame: dict[str, Any] = {
                "id": self._ref("frame", conn, level),
                "name": el.get("where") or "{main}",
                "line": int(el.get("lineno", "0") or 0),
                "column": 1,
            }
            if "://" in remote:  # eval'd code (dbgp://…): no file to open
                frame["source"] = {"name": remote, "presentationHint": "deemphasize"}
            else:
                local = self.paths.to_local(remote)
                if self.paths.is_local(local, self._roots()):
                    frame["source"] = {"name": os.path.basename(local), "path": local}
                else:  # outside the project and the mapped folders: named, never opened
                    frame["source"] = {"name": remote, "presentationHint": "deemphasize"}
            frames.append(frame)
        start = int(args.get("startFrame") or 0)
        levels = int(args.get("levels") or 0)
        page = frames[start : start + levels] if levels else frames[start:]
        return {"stackFrames": page, "totalFrames": len(frames)}

    async def on_scopes(self, args: dict[str, Any]) -> dict[str, Any]:
        _, conn, level = self._lookup(args.get("frameId"), "frame")
        resp = await conn.send("context_names", {"d": level})
        scopes: list[dict[str, Any]] = []
        for el in resp.findall("context"):
            cid = int(el.get("id", "0"))
            scopes.append(
                {
                    "name": el.get("name", f"Context {cid}"),
                    "presentationHint": "locals" if cid == 0 else None,
                    "variablesReference": self._ref("context", conn, level, cid),
                    "expensive": cid != 0,
                }
            )
        for scope in scopes:
            if scope["presentationHint"] is None:
                del scope["presentationHint"]
        return {"scopes": scopes}

    def _variable(self, conn: Connection, level: int, cid: int, prop: Property) -> dict[str, Any]:
        ref = self._ref("property", conn, level, cid, prop) if prop.children else 0
        out: dict[str, Any] = {
            "name": prop.name,
            "value": prop.value,
            "type": prop.type,
            "variablesReference": ref,
        }
        if prop.fullname.startswith("$") or "::" in prop.fullname:
            out["evaluateName"] = prop.fullname
        return out

    async def on_variables(self, args: dict[str, Any]) -> dict[str, Any]:
        handle = self._lookup(args.get("variablesReference"))
        kind, conn, level, cid = handle[:4]
        if kind == "context":
            resp = await conn.send("context_get", {"d": level, "c": cid})
            props = [dbgp.parse_property(el) for el in resp.findall("property")]
        elif kind == "property":
            props = await self._children(conn, level, cid, handle[4])
        else:
            raise DapFailure("not a value with members")
        return {"variables": [self._variable(conn, level, cid, p) for p in props]}

    async def _children(
        self, conn: Connection, level: int, cid: int, prop: Property
    ) -> list[Property]:
        if len(prop.inline) >= prop.children or cid < 0:  # cid < 0: an eval result
            return list(prop.inline)
        out: list[Property] = []
        for page in range(MAX_PAGES):
            resp = await conn.send(
                "property_get", {"n": prop.fullname, "d": level, "c": cid, "p": page}
            )
            el = resp.find("property")
            got = [dbgp.parse_property(c) for c in el.findall("property")] if el is not None else []
            out += got
            if not got or len(out) >= prop.children:
                break
        return out

    async def _eval(self, conn: Connection, expression: str, level: int) -> Property:
        if conn.state != "break":
            raise DapFailure("the script is running")
        if _VARIABLE.match(expression):
            # a variable is read where the frame is; eval runs in the innermost frame only
            # (Xdebug ignores a depth for it)
            with contextlib.suppress(DbgpError):
                resp = await conn.send("property_get", {"n": expression, "d": level})
                el = resp.find("property")
                if el is not None:
                    return dbgp.parse_property(el)
        resp = await conn.send("eval", None, expression)
        el = resp.find("property")
        if el is None:
            raise DapFailure("no value")
        return dbgp.parse_property(el)

    async def on_evaluate(self, args: dict[str, Any]) -> dict[str, Any]:
        expression = str(args.get("expression") or "").strip()
        if args.get("frameId") is not None:
            _, conn, level = self._lookup(args.get("frameId"), "frame")
        else:
            stopped = [c for c in self.connections.values() if c.state == "break"]
            if not stopped:
                raise DapFailure("nothing is stopped: there is no PHP to ask")
            conn, level = stopped[0], 0
        if expression.endswith(";"):
            expression = expression[:-1]
        if args.get("context") == "hover" and not _VARIABLE.match(expression):
            raise DapFailure("not a variable")  # a hover must not run code
        try:
            prop = await self._eval(conn, expression, level)
        except DbgpError as e:
            raise DapFailure(str(e)) from None
        # a named value can be paged like a variable; an eval result has what came with it
        cid = 0 if _VARIABLE.match(expression) else -1
        expandable = prop.children if cid == 0 else len(prop.inline)
        ref = self._ref("property", conn, level, cid, prop) if expandable else 0
        return {"result": prop.value, "type": prop.type, "variablesReference": ref}

    async def on_exceptionInfo(self, args: dict[str, Any]) -> dict[str, Any]:
        conn = self._conn(args.get("threadId"))
        if conn.exception is None:
            raise DapFailure("not stopped on an exception")
        name, text = conn.exception
        return {"exceptionId": name, "description": text, "breakMode": "always"}


def _plain(prop: Property) -> str:
    """A value for a log message: strings without their quotes."""
    if prop.type == "string" and len(prop.value) >= 2:
        return prop.value[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    return prop.value


if __name__ == "__main__":
    main(PhpBridge)
