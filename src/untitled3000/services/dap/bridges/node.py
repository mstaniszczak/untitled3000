"""Node.js debugging: a DAP adapter for the V8 inspector
(``python -m untitled3000.services.dap.bridges.node``).

Node speaks the Chrome DevTools Protocol over a WebSocket. The bridge either starts
``node --inspect-brk=127.0.0.1:0 program`` (``launch``: the script waits until the breakpoints
are set) or connects to a process started with ``--inspect`` (``attach``: ``address`` /
``port``, 9229). The arguments are built by :class:`untitled3000.services.dap.web.NodeAdapter`.

One thread (the main one): worker threads and child processes are not followed. Files are
matched by their path, so code is debugged as Node runs it — TypeScript that Node runs
itself (type stripping keeps the lines) works, output of a bundler or ``tsc`` shows the
generated JavaScript (source maps are not read).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import urllib.request
from typing import Any
from urllib.parse import quote, unquote, urlsplit

import websockets
from websockets.asyncio.client import ClientConnection

from untitled3000.services.dap.bridges.server import DapFailure, DapServer, main

THREAD_ID = 1
DEFAULT_PORT = 9229
CONNECT_TIMEOUT_S = 10.0
#: lines Node prints about the inspector itself, kept out of the program's output
_INSPECTOR_NOISE = re.compile(
    r"^(Debugger listening on ws://\S+|For help, see: https://nodejs\.org/\S+"
    r"|Debugger attached\.|Waiting for the debugger to disconnect\.\.\.|Debugger ending on ws://\S+)\r?\n",
    re.MULTILINE,
)
_LISTENING = re.compile(r"Debugger listening on (ws://\S+)")
_LOG_EXPR = re.compile(r"\{([^{}]+)\}")
_SCOPE_NAMES = {
    "local": "Local",
    "closure": "Closure",
    "block": "Block",
    "module": "Module",
    "script": "Script",
    "global": "Global",
    "catch": "Catch",
    "with": "With",
    "eval": "Eval",
}


class CdpError(Exception):
    """An error response from the inspector."""


def file_url(path: str) -> str:
    """The URL Node gives a script at ``path``."""
    p = path.replace("\\", "/")
    if re.match(r"^[A-Za-z]:/", p):
        return "file:///" + p[:2] + quote(p[2:])
    if p.startswith("//"):  # UNC
        return "file:" + quote(p)
    return "file://" + quote(p) if p.startswith("/") else path


def url_pattern(path: str) -> str:
    """A regex for :func:`file_url` — a Windows path matches whatever the case of the
    letters (Node keeps the case the script was started with)."""
    url = file_url(path)
    if re.match(r"^file:///[A-Za-z]:", url):
        return (
            "^"
            + "".join(f"[{c.lower()}{c.upper()}]" if c.isalpha() else re.escape(c) for c in url)
            + "$"
        )
    return "^" + re.escape(url) + "$"


def url_to_path(url: str) -> str | None:
    """The file of a script URL (``None``: Node's own modules, ``eval`` …)."""
    parts = urlsplit(url)
    if parts.scheme != "file":
        return url if os.path.isabs(url) else None
    path = unquote(parts.path)
    if re.match(r"^/[A-Za-z]:", path):
        return path[1:].replace("/", "\\")
    return path


def describe(obj: dict[str, Any]) -> str:
    """A ``RemoteObject`` as one line."""
    kind = obj.get("type")
    if "unserializableValue" in obj:
        return str(obj["unserializableValue"])
    if kind == "undefined":
        return "undefined"
    if kind == "string":
        return json.dumps(obj.get("value", ""), ensure_ascii=False)
    if kind in ("number", "boolean"):
        return json.dumps(obj.get("value"))
    if obj.get("subtype") == "null":
        return "null"
    text = str(obj.get("description") or kind or "")
    if kind == "function":
        return text.split("\n", 1)[0][:120]
    preview = obj.get("preview")
    if isinstance(preview, dict) and obj.get("subtype") not in ("error", "date", "regexp"):
        props = [
            (
                p.get("value", "")
                if preview.get("subtype") == "array"
                else f"{p.get('name')}: {p.get('value', '')}"
            )
            for p in preview.get("properties", [])
        ]
        more = ", …" if preview.get("overflow") else ""
        body = ", ".join(props) + more
        if preview.get("subtype") == "array":
            return f"{text} [{body}]"
        return f"{text} {{{body}}}" if text != "Object" else f"{{{body}}}"
    return text


def type_of(obj: dict[str, Any]) -> str:
    return str(obj.get("className") or obj.get("subtype") or obj.get("type") or "")


class NodeBridge(DapServer):
    def __init__(self, *a: Any, **kw: Any) -> None:
        super().__init__(*a, **kw)
        self.args: dict[str, Any] = {}
        self.process: asyncio.subprocess.Process | None = None
        self.ws: ClientConnection | None = None
        self._next = 0
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._ws_url: asyncio.Future[str] | None = None
        self.scripts: dict[str, str] = {}  # scriptId → url
        self.breakpoints: dict[str, list[str]] = {}  # path → CDP breakpoint ids
        self.dap_ids: dict[str, int] = {}  # CDP breakpoint id → DAP id
        self._ids = 0
        self.frames: list[dict[str, Any]] = []  # callFrames of the current stop
        self._refs: dict[int, tuple[str, dict[str, Any] | None]] = {}  # objectId, this
        self.exception: dict[str, Any] | None = None
        self._expect = "entry"  # why the next pause happens: entry | step | pause | ""
        self._running = False  # configurationDone was sent
        self._terminated = False
        self._attached = False

    # -- the inspector ------------------------------------------------------------------
    async def cdp(self, method: str, **params: Any) -> dict[str, Any]:
        if self.ws is None:
            raise DapFailure("not connected to Node")
        self._next += 1
        fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[self._next] = fut
        try:
            await self.ws.send(json.dumps({"id": self._next, "method": method, "params": params}))
        except websockets.ConnectionClosed:
            self._pending.pop(self._next, None)
            raise DapFailure("Node has ended") from None
        return await fut

    async def _receive(self, ws: ClientConnection) -> None:
        try:
            async for raw in ws:
                msg = json.loads(raw)
                if "id" in msg:
                    fut = self._pending.pop(msg["id"], None)
                    if fut is None or fut.done():
                        continue
                    if "error" in msg:
                        fut.set_exception(CdpError(str(msg["error"].get("message", "error"))))
                    else:
                        fut.set_result(msg.get("result") or {})
                else:
                    handler = getattr(
                        self, "cdp_" + str(msg.get("method", "")).replace(".", "_"), None
                    )
                    if handler is not None:
                        handler(msg.get("params") or {})
        except websockets.ConnectionClosed:
            pass
        finally:
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(DapFailure("Node has ended"))
            self._pending.clear()
            self.ws = None
            if self.process is None:  # attached: the connection was the session
                self._terminate()

    async def _connect(self, url: str) -> None:
        try:
            self.ws = await websockets.connect(url, max_size=None, open_timeout=CONNECT_TIMEOUT_S)
        except (OSError, TimeoutError, websockets.WebSocketException) as e:
            raise DapFailure(f"cannot connect to the Node inspector at {url}: {e}") from None
        self.spawn(self._receive(self.ws))
        await self.cdp("Runtime.enable")
        await self.cdp("Debugger.enable")
        await self.cdp("Debugger.setAsyncCallStackDepth", maxDepth=0)
        with contextlib.suppress(CdpError):
            await self.cdp("Debugger.setBlackboxPatterns", patterns=["^node:"])

    # -- lifecycle ----------------------------------------------------------------------
    async def on_initialize(self, args: dict[str, Any]) -> dict[str, Any]:
        return {
            "supportsConfigurationDoneRequest": True,
            "supportsConditionalBreakpoints": True,
            "supportsLogPoints": True,
            "supportsEvaluateForHovers": True,
            "supportsExceptionInfoRequest": True,
            "supportsTerminateRequest": True,
            "exceptionBreakpointFilters": [
                {"filter": "uncaught", "label": "Uncaught exceptions", "default": True},
                {"filter": "all", "label": "Caught exceptions", "default": False},
            ],
        }

    async def on_launch(self, args: dict[str, Any]) -> dict[str, Any]:
        self.args = args
        program = args.get("program")
        if not program:
            raise DapFailure('the configuration has no "program"')
        argv = [
            str(args.get("runtimeExecutable") or "node"),
            "--inspect-brk=127.0.0.1:0",
            *[str(x) for x in args.get("runtimeArgs") or []],
            str(program),
            *[str(x) for x in args.get("args") or []],
        ]
        env = dict(os.environ)
        for k, v in (args.get("env") or {}).items():
            if v is None:
                env.pop(k, None)
            else:
                env[k] = str(v)
        self._ws_url = asyncio.get_running_loop().create_future()
        try:
            self.process = await asyncio.create_subprocess_exec(
                *argv,
                cwd=args.get("cwd") or None,
                env=env,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError as e:
            raise DapFailure(f"cannot start {argv[0]}: {e.strerror or e}") from None
        self.event("process", {"name": str(program), "systemProcessId": self.process.pid})
        self.spawn(self._watch_process(self.process))
        try:
            url = await asyncio.wait_for(self._ws_url, CONNECT_TIMEOUT_S)
        except TimeoutError:
            raise DapFailure("Node did not open its inspector (is it a Node.js 8+?)") from None
        await self._connect(url)
        return {}

    def after_launch(self) -> None:
        self.event("initialized")

    async def on_attach(self, args: dict[str, Any]) -> dict[str, Any]:
        self.args = args
        self._attached = True
        self._expect = ""
        host = str(args.get("address") or args.get("host") or "127.0.0.1")
        port = args.get("port") if isinstance(args.get("port"), int) else DEFAULT_PORT
        url = args.get("websocketAddress")
        if not url:
            listing = f"http://{host}:{port}/json/list"

            def fetch() -> Any:
                # no proxy: the inspector is on this machine or one named by the user
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                with opener.open(listing, timeout=CONNECT_TIMEOUT_S) as resp:
                    return json.load(resp)

            try:
                targets = await asyncio.get_running_loop().run_in_executor(None, fetch)
                url = targets[0]["webSocketDebuggerUrl"]
            except (OSError, ValueError, LookupError, TypeError) as e:
                raise DapFailure(
                    f"no Node inspector at {host}:{port} ({e}): start the program with "
                    f"node --inspect={port}"
                ) from None
        await self._connect(str(url))
        return {}

    after_attach = after_launch

    async def on_configurationDone(self, args: dict[str, Any]) -> dict[str, Any]:
        self._running = True
        await self.cdp("Runtime.runIfWaitingForDebugger")
        return {}

    async def _pump(self, stream: asyncio.StreamReader | None, category: str) -> None:
        pending = ""
        while stream is not None:
            data = await stream.read(8192)
            if not data:
                break
            text = pending + data.decode("utf-8", "replace")
            if category == "stderr":
                m = _LISTENING.search(text)
                if m and self._ws_url is not None and not self._ws_url.done():
                    self._ws_url.set_result(m.group(1))
                # hold back an unfinished line: it may be one of the inspector's
                cut = text.rfind("\n") + 1
                text, pending = _INSPECTOR_NOISE.sub("", text[:cut]), text[cut:]
            self.output(text, category)
        self.output(pending, category)

    async def _watch_process(self, process: asyncio.subprocess.Process) -> None:
        await asyncio.gather(
            self._pump(process.stdout, "stdout"), self._pump(process.stderr, "stderr")
        )
        code = await process.wait()
        self.event("exited", {"exitCode": code})
        self._terminate()

    def _terminate(self) -> None:
        if not self._terminated:
            self._terminated = True
            self.event("terminated")

    async def _stop_debuggee(self) -> None:
        ws, self.ws = self.ws, None
        if ws is not None:
            with contextlib.suppress(Exception):
                await ws.close()  # an attached program runs on without the debugger
        if self.process is not None and self.process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                self.process.kill()

    async def on_terminate(self, args: dict[str, Any]) -> dict[str, Any]:
        await self._stop_debuggee()
        if self.process is None:
            self._terminate()
        return {}

    async def on_disconnect(self, args: dict[str, Any]) -> dict[str, Any]:
        await self._stop_debuggee()
        return {}

    def after_disconnect(self) -> None:
        self.finish()

    async def close(self) -> None:
        await self._stop_debuggee()

    # -- events from Node ---------------------------------------------------------------
    def cdp_Debugger_scriptParsed(self, p: dict[str, Any]) -> None:
        self.scripts[str(p.get("scriptId"))] = str(p.get("url") or "")

    def cdp_Debugger_breakpointResolved(self, p: dict[str, Any]) -> None:
        dap_id = self.dap_ids.get(str(p.get("breakpointId")))
        if dap_id is not None:
            line = int((p.get("location") or {}).get("lineNumber", 0)) + 1
            self.event(
                "breakpoint",
                {"reason": "changed", "breakpoint": {"id": dap_id, "verified": True, "line": line}},
            )

    def cdp_Debugger_paused(self, p: dict[str, Any]) -> None:
        expect, self._expect = self._expect, ""
        if expect == "entry" and not self.args.get("stopOnEntry"):
            self.spawn(self._quiet(self.cdp("Debugger.resume")))  # the --inspect-brk stop
            return
        self.frames = list(p.get("callFrames") or [])
        self._refs.clear()
        self.exception = None
        reason = str(p.get("reason") or "")
        body: dict[str, Any] = {"threadId": THREAD_ID, "allThreadsStopped": True}
        if reason in ("exception", "promiseRejection"):
            raw = p.get("data")
            data: dict[str, Any] = raw if isinstance(raw, dict) else {}
            self.exception = data
            body["reason"] = "exception"
            body["text"] = str(data.get("className") or "exception")
            body["description"] = str(data.get("description") or "").split("\n", 1)[0]
        elif p.get("hitBreakpoints"):
            body["reason"] = "breakpoint"
            body["hitBreakpointIds"] = [
                self.dap_ids[b] for b in p["hitBreakpoints"] if b in self.dap_ids
            ]
        elif expect:
            body["reason"] = expect
        else:
            body["reason"] = "breakpoint"  # a ``debugger`` statement
        self.event("stopped", body)

    def cdp_Debugger_resumed(self, p: dict[str, Any]) -> None:
        self.frames = []
        self._refs.clear()
        self.event("continued", {"threadId": THREAD_ID, "allThreadsContinued": True})

    def cdp_Runtime_consoleAPICalled(self, p: dict[str, Any]) -> None:
        if self.process is not None:
            return  # a launched program's console is its stdout / stderr, already shown
        text = " ".join(
            str(a["value"]) if a.get("type") == "string" else describe(a)
            for a in p.get("args") or []
        )
        kind = "stderr" if p.get("type") in ("error", "warning", "assert", "trace") else "stdout"
        self.output(text + "\n", kind)

    def cdp_Runtime_executionContextDestroyed(self, p: dict[str, Any]) -> None:
        # the program is over; Node waits for the debugger to leave before it exits
        if self.ws is not None:
            self.spawn(self._quiet(self.ws.close()))

    async def _quiet(self, coro: Any) -> None:
        with contextlib.suppress(CdpError, DapFailure, websockets.WebSocketException):
            await coro

    # -- breakpoints --------------------------------------------------------------------
    async def on_setBreakpoints(self, args: dict[str, Any]) -> dict[str, Any]:
        path = str((args.get("source") or {}).get("path") or "")
        for old in self.breakpoints.pop(path, []):
            self.dap_ids.pop(old, None)
            with contextlib.suppress(CdpError):
                await self.cdp("Debugger.removeBreakpoint", breakpointId=old)
        out: list[dict[str, Any]] = []
        ids = self.breakpoints.setdefault(path, [])
        for bp in args.get("breakpoints") or []:
            self._ids += 1
            line = int(bp.get("line", 1))
            condition = str(bp.get("condition") or "")
            if bp.get("logMessage"):
                log = _log_expression(str(bp["logMessage"]))
                condition = f"({condition}) && {log}" if condition else log
            try:
                resp = await self.cdp(
                    "Debugger.setBreakpointByUrl",
                    lineNumber=line - 1,
                    urlRegex=url_pattern(path),
                    columnNumber=max(0, int(bp.get("column") or 1) - 1),
                    condition=condition,
                )
            except CdpError as e:
                out.append({"id": self._ids, "verified": False, "message": str(e)})
                continue
            cdp_id = str(resp.get("breakpointId"))
            ids.append(cdp_id)
            self.dap_ids[cdp_id] = self._ids
            locations = resp.get("locations") or []
            if locations:
                line = int(locations[0].get("lineNumber", line - 1)) + 1
            # a file Node has not loaded yet is bound when it is (breakpointResolved)
            out.append(
                {"id": self._ids, "verified": bool(locations) or not self._running, "line": line}
            )
        return {"breakpoints": out}

    async def on_setExceptionBreakpoints(self, args: dict[str, Any]) -> dict[str, Any]:
        filters = args.get("filters") or []
        state = "all" if "all" in filters else "uncaught" if "uncaught" in filters else "none"
        await self.cdp("Debugger.setPauseOnExceptions", state=state)
        return {}

    # -- running ------------------------------------------------------------------------
    async def _go(self, method: str, expect: str) -> dict[str, Any]:
        if self.ws is None:
            raise DapFailure("not connected to Node")
        self._expect = expect
        # not awaited: Node's "resumed" / "paused" events can come before its answer, and
        # the editor must have this request's response before the events it leads to
        self.spawn(self._quiet(self.cdp(method)))
        return {"allThreadsContinued": True}

    async def on_continue(self, args: dict[str, Any]) -> dict[str, Any]:
        return await self._go("Debugger.resume", "")

    async def on_next(self, args: dict[str, Any]) -> dict[str, Any]:
        return await self._go("Debugger.stepOver", "step")

    async def on_stepIn(self, args: dict[str, Any]) -> dict[str, Any]:
        return await self._go("Debugger.stepInto", "step")

    async def on_stepOut(self, args: dict[str, Any]) -> dict[str, Any]:
        return await self._go("Debugger.stepOut", "step")

    async def on_pause(self, args: dict[str, Any]) -> dict[str, Any]:
        return await self._go("Debugger.pause", "pause")

    # -- inspection ---------------------------------------------------------------------
    async def on_threads(self, args: dict[str, Any]) -> dict[str, Any]:
        return {"threads": [{"id": THREAD_ID, "name": "Node"}]}

    def _source(self, frame: dict[str, Any]) -> dict[str, Any]:
        script = str((frame.get("location") or {}).get("scriptId", ""))
        url = str(frame.get("url") or self.scripts.get(script, ""))
        path = url_to_path(url)
        if path is not None:
            return {"name": os.path.basename(path), "path": path}
        out: dict[str, Any] = {"name": url or f"VM{script}", "presentationHint": "deemphasize"}
        if script.isdigit():
            out["sourceReference"] = int(script)
        return out

    async def on_stackTrace(self, args: dict[str, Any]) -> dict[str, Any]:
        frames = [
            {
                "id": i + 1,
                "name": f.get("functionName") or "(anonymous)",
                "line": int((f.get("location") or {}).get("lineNumber", 0)) + 1,
                "column": int((f.get("location") or {}).get("columnNumber", 0)) + 1,
                "source": self._source(f),
            }
            for i, f in enumerate(self.frames)
        ]
        start = int(args.get("startFrame") or 0)
        levels = int(args.get("levels") or 0)
        page = frames[start : start + levels] if levels else frames[start:]
        return {"stackFrames": page, "totalFrames": len(frames)}

    async def on_source(self, args: dict[str, Any]) -> dict[str, Any]:
        ref = args.get("sourceReference") or (args.get("source") or {}).get("sourceReference")
        try:
            resp = await self.cdp("Debugger.getScriptSource", scriptId=str(ref))
        except CdpError as e:
            raise DapFailure(str(e)) from None
        return {"content": resp.get("scriptSource", ""), "mimeType": "text/javascript"}

    def _frame(self, frame_id: object) -> dict[str, Any]:
        if not isinstance(frame_id, int) or not 1 <= frame_id <= len(self.frames):
            raise DapFailure("no longer available: the program has moved on")
        return self.frames[frame_id - 1]

    def _ref(self, object_id: str, this: dict[str, Any] | None = None) -> int:
        self._ids += 1
        self._refs[self._ids] = (object_id, this)
        return self._ids

    async def on_scopes(self, args: dict[str, Any]) -> dict[str, Any]:
        frame = self._frame(args.get("frameId"))
        scopes: list[dict[str, Any]] = []
        for scope in frame.get("scopeChain") or []:
            kind = str(scope.get("type"))
            object_id = (scope.get("object") or {}).get("objectId")
            if not object_id:
                continue
            this = frame.get("this") if kind == "local" else None
            label = _SCOPE_NAMES.get(kind, kind)
            entry: dict[str, Any] = {
                "name": f"{label}: {scope['name']}" if scope.get("name") else label,
                "variablesReference": self._ref(object_id, this),
                "expensive": kind == "global",
            }
            if kind == "local":
                entry["presentationHint"] = "locals"
            scopes.append(entry)
        return {"scopes": scopes}

    def _variable(self, name: str, obj: dict[str, Any], parent: str = "") -> dict[str, Any]:
        object_id = obj.get("objectId")
        expandable = bool(object_id) and obj.get("type") in ("object", "function")
        out: dict[str, Any] = {
            "name": name,
            "value": describe(obj),
            "type": type_of(obj),
            "variablesReference": self._ref(str(object_id)) if expandable else 0,
        }
        return out

    async def on_variables(self, args: dict[str, Any]) -> dict[str, Any]:
        ref = self._refs.get(args.get("variablesReference", 0))
        if ref is None:
            raise DapFailure("no longer available: the program has moved on")
        object_id, this = ref
        try:
            resp = await self.cdp(
                "Runtime.getProperties",
                objectId=object_id,
                ownProperties=True,
                generatePreview=True,
            )
        except CdpError as e:
            raise DapFailure(str(e)) from None
        out: list[dict[str, Any]] = []
        if this and this.get("type") != "undefined":
            out.append(self._variable("this", this))
        for prop in resp.get("result") or []:
            if "value" in prop:
                out.append(self._variable(str(prop.get("name")), prop["value"]))
            elif "get" in prop:
                out.append(
                    {"name": str(prop.get("name")), "value": "(getter)", "variablesReference": 0}
                )
        for prop in resp.get("internalProperties") or []:
            if prop.get("name") == "[[Prototype]]" and "value" in prop and this is None:
                out.append(self._variable("[[Prototype]]", prop["value"]))
        return {"variables": out}

    async def on_evaluate(self, args: dict[str, Any]) -> dict[str, Any]:
        expression = str(args.get("expression") or "")
        hover = args.get("context") == "hover"
        common: dict[str, Any] = {
            "expression": expression,
            "generatePreview": True,
            "silent": True,
            "throwOnSideEffect": hover,
        }
        try:
            if args.get("frameId") is not None:
                frame = self._frame(args.get("frameId"))
                resp = await self.cdp(
                    "Debugger.evaluateOnCallFrame", callFrameId=frame["callFrameId"], **common
                )
            else:
                resp = await self.cdp("Runtime.evaluate", **common, replMode=not hover)
        except CdpError as e:
            raise DapFailure(str(e)) from None
        details = resp.get("exceptionDetails")
        if details:
            exc = details.get("exception") or {}
            text = str(exc.get("description") or details.get("text") or "error")
            raise DapFailure(text.split("\n", 1)[0])
        result = resp.get("result") or {}
        var = self._variable("", result)
        return {
            "result": var["value"],
            "type": var["type"],
            "variablesReference": var["variablesReference"],
        }

    async def on_exceptionInfo(self, args: dict[str, Any]) -> dict[str, Any]:
        if self.exception is None:
            raise DapFailure("not stopped on an exception")
        text = str(self.exception.get("description") or describe(self.exception))
        return {
            "exceptionId": str(self.exception.get("className") or "exception"),
            "description": text.split("\n", 1)[0],
            "breakMode": "unhandled" if self.exception.get("uncaught") else "always",
            "details": {"stackTrace": text},
        }


def _log_expression(message: str) -> str:
    """A logpoint as a breakpoint condition: prints and never stops."""
    parts: list[str] = []
    pos = 0
    for m in _LOG_EXPR.finditer(message):
        parts.append(json.dumps(message[pos : m.start()]))
        parts.append(f"String({m.group(1)})")
        pos = m.end()
    parts.append(json.dumps(message[pos:]))
    return f"(console.log({' + '.join(parts)}), false)"


if __name__ == "__main__":
    main(NodeBridge)
