"""A scriptable fake debug adapter (stdio), run as ``python fake_adapter.py <config.json>``.

Deliberately independent of the client code (own framing). It "runs" a fake program of
``lines`` lines (1-based), one line per step, in a single thread (id 1):

* breakpoints are verified unless their line is in ``unverified``; ``move`` maps a requested
  line to the line it is bound to; a breakpoint with ``condition`` ``"False"`` never stops; a
  ``logMessage`` emits a ``console`` output event instead of stopping;
* after ``configurationDone`` the program starts at line 1 (``stopped: entry`` with
  ``stop_on_entry``) and runs to the first breakpoint; ``continue`` runs to the next one, then
  ``exited`` (``exit_code``) + ``terminated``; ``next`` = one line, ``stepIn`` pushes a frame,
  ``stepOut`` pops one; ``pause`` stops with reason ``pause``;
* ``stackTrace``: ``depth`` synthetic frames below the current one (paged by
  ``startFrame``/``levels``, ``totalFrames`` set); ``scopes``: ``Locals`` (ref 1000);
  ``variables``: ``a`` (int), ``text`` (Polish str), ``big`` (ref 2000, 250 indexed children
  paged by ``start``/``count``); ``evaluate``: Python ``eval`` over the locals (errors become
  failed responses with a formatted ``body.error``); ``setVariable`` changes a local.

Config keys (all optional): ``lines`` (20), ``depth`` (30), ``exit_code`` (0),
``capabilities`` (merged), ``unverified``, ``move``, ``stop_on_entry``, ``launch_first``
(answer ``launch`` at once instead of after ``configurationDone``), ``no_initialized``,
``launch_error`` (fail the launch with a formatted error), ``crash_on`` (command → exit 5
when received, after writing ``crash`` to stderr), ``slow`` ({command: seconds}),
``reverse_request`` (send ``runInTerminal`` after ``configurationDone``), ``log`` (JSONL of
received messages, and of responses to our reverse requests).
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from typing import Any

CONFIG: dict[str, Any] = {}
OUT_LOCK = threading.Lock()
_seq = 0
STATE: dict[str, Any] = {
    "bps": {},  # path → {line: bp dict}
    "line": 1,
    "frames": 1,
    "running": False,
    "locals": {"a": 1, "text": "zażółć gęślą jaźń"},
    "launch_seq": None,
    "configured": False,
    "terminated": False,
    "next_bp_id": 100,
}


def send(msg: dict[str, Any]) -> None:
    global _seq
    with OUT_LOCK:
        _seq += 1
        msg = {"seq": _seq, **msg}
        body = json.dumps(msg).encode("utf-8")
        sys.stdout.buffer.write(b"Content-Length: %d\r\n\r\n" % len(body) + body)
        sys.stdout.buffer.flush()


def respond(req: dict[str, Any], body: Any = None, error: str | None = None, **extra: Any) -> None:
    msg: dict[str, Any] = {
        "type": "response",
        "request_seq": req["seq"],
        "command": req["command"],
        "success": error is None,
    }
    if error is not None:
        msg["message"] = error
    if body is not None:
        msg["body"] = body
    msg.update(extra)
    send(msg)


def event(name: str, body: Any = None) -> None:
    msg: dict[str, Any] = {"type": "event", "event": name}
    if body is not None:
        msg["body"] = body
    send(msg)


def log(entry: Any) -> None:
    path = CONFIG.get("log")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")


def read_messages() -> Any:
    stdin = sys.stdin.buffer
    while True:
        headers: dict[str, str] = {}
        while True:
            line = stdin.readline()
            if not line:
                return
            line = line.strip()
            if not line:
                break
            k, _, v = line.decode("ascii").partition(":")
            headers[k.strip().lower()] = v.strip()
        n = int(headers["content-length"])
        yield json.loads(stdin.read(n).decode("utf-8"))


# == fake program =============================================================================
def all_bps() -> dict[int, dict[str, Any]]:
    out: dict[int, dict[str, Any]] = {}
    for per_file in STATE["bps"].values():
        out.update(per_file)
    return out


def stop(reason: str, **extra: Any) -> None:
    STATE["running"] = False
    event("stopped", {"reason": reason, "threadId": 1, "allThreadsStopped": True, **extra})


def finish() -> None:
    STATE["running"] = False
    if STATE["terminated"]:
        return
    STATE["terminated"] = True
    event("thread", {"reason": "exited", "threadId": 1})
    event("exited", {"exitCode": CONFIG.get("exit_code", 0)})
    event("terminated")


def run_from(line: int) -> None:
    """Run from ``line`` (inclusive) to the next breakpoint, or finish."""
    STATE["running"] = True
    n = CONFIG.get("lines", 20)
    for ln in range(line, n + 1):
        bp = all_bps().get(ln)
        if bp is None or not bp["verified"]:
            continue
        if bp.get("condition") == "False":
            continue
        if bp.get("logMessage"):
            event("output", {"category": "console", "output": bp["logMessage"] + "\n"})
            continue
        STATE["line"] = ln
        stop("breakpoint", hitBreakpointIds=[bp["id"]])
        return
    finish()


def start_program() -> None:
    event("process", {"name": "fake-program", "systemProcessId": os.getpid()})
    event("thread", {"reason": "started", "threadId": 1})
    event("output", {"category": "stdout", "output": "hello from fake\n"})
    event("output", {"category": "telemetry", "output": "ignored"})
    if CONFIG.get("stop_on_entry"):
        STATE["line"] = 1
        stop("entry")
        return
    run_from(1)


# == requests ================================================================================
def caps() -> dict[str, Any]:
    c: dict[str, Any] = {
        "supportsConfigurationDoneRequest": True,
        "supportsTerminateRequest": True,
        "supportsSetVariable": True,
        "supportsConditionalBreakpoints": True,
        "supportsLogPoints": True,
        "supportsFunctionBreakpoints": True,
        "supportsExceptionInfoRequest": True,
        "supportsCancelRequest": True,
        "supportTerminateDebuggee": True,
        "exceptionBreakpointFilters": [
            {"filter": "raised", "label": "Raised Exceptions", "default": False},
            {"filter": "uncaught", "label": "Uncaught Exceptions", "default": True},
        ],
    }
    c.update(CONFIG.get("capabilities", {}))
    return c


def variables(args: dict[str, Any]) -> list[dict[str, Any]]:
    ref = args["variablesReference"]
    if ref == 1000:
        loc = STATE["locals"]
        return [
            {
                "name": "a",
                "value": repr(loc["a"]),
                "type": "int",
                "variablesReference": 0,
                "evaluateName": "a",
            },
            {
                "name": "text",
                "value": repr(loc["text"]),
                "type": "str",
                "variablesReference": 0,
                "evaluateName": "text",
                "presentationHint": {"attributes": ["rawString"]},
            },
            {
                "name": "big",
                "value": "[0, 1, …]",
                "type": "list",
                "variablesReference": 2000,
                "indexedVariables": 250,
                "evaluateName": "big",
            },
        ]
    if ref == 2000:
        start = args.get("start", 0)
        count = args.get("count") or 250 - start
        return [
            {"name": f"[{i}]", "value": str(i), "type": "int", "variablesReference": 0}
            for i in range(start, min(250, start + count))
        ]
    return []


def handle(req: dict[str, Any]) -> None:
    cmd = req["command"]
    args = req.get("arguments") or {}
    if cmd == CONFIG.get("crash_on"):
        sys.stderr.write("crash\n")
        sys.stderr.flush()
        os._exit(5)
    delay = CONFIG.get("slow", {}).get(cmd)
    if delay:
        deadline = time.monotonic() + delay
        while time.monotonic() < deadline:
            if req["seq"] in CANCELLED:
                respond(req, error="cancelled")
                return
            time.sleep(0.02)
    if cmd == "initialize":
        respond(req, caps())
    elif cmd in ("launch", "attach"):
        if CONFIG.get("launch_error"):
            respond(
                req,
                {
                    "error": {
                        "id": 7,
                        "format": "File {path} not found",
                        "variables": {"path": "x.py"},
                        "showUser": True,
                    }
                },
                error="launch failed",
            )
            return
        STATE["launch_seq"] = req
        if CONFIG.get("launch_first"):
            respond(req)
        if not CONFIG.get("no_initialized"):
            event("initialized")
    elif cmd == "setBreakpoints":
        path = args["source"]["path"]
        out = []
        per_file: dict[int, dict[str, Any]] = {}
        for sb in args.get("breakpoints", []):
            line = sb["line"]
            if line in CONFIG.get("unverified", []):
                out.append({"verified": False, "message": "no code on this line"})
                continue
            bound = CONFIG.get("move", {}).get(str(line), line)
            STATE["next_bp_id"] += 1
            bp = {"id": STATE["next_bp_id"], "verified": True, "line": bound, **sb}
            bp["line"] = bound
            per_file[bound] = bp
            out.append({"id": bp["id"], "verified": True, "line": bound, "source": {"path": path}})
        STATE["bps"][path] = per_file
        respond(req, {"breakpoints": out})
    elif cmd == "setExceptionBreakpoints":
        respond(req, {})
    elif cmd == "setFunctionBreakpoints":
        respond(req, {"breakpoints": [{"verified": True} for _ in args.get("breakpoints", [])]})
    elif cmd == "configurationDone":
        respond(req)
        STATE["configured"] = True
        if not CONFIG.get("launch_first") and STATE["launch_seq"] is not None:
            respond(STATE["launch_seq"])
        if CONFIG.get("reverse_request"):
            send(
                {
                    "type": "request",
                    "command": "runInTerminal",
                    "arguments": {"kind": "integrated", "args": ["x"], "cwd": "."},
                }
            )
        start_program()
    elif cmd == "threads":
        respond(req, {"threads": [{"id": 1, "name": "MainThread"}]})
    elif cmd == "stackTrace":
        depth = CONFIG.get("depth", 30)
        total = depth + STATE["frames"]
        frames = []
        for i in range(total):
            line = STATE["line"] if i == 0 else 100 + i
            frames.append(
                {
                    "id": i + 1,
                    "name": f"frame{i}",
                    "line": line,
                    "column": 1,
                    "source": {"path": "fake.py", "name": "fake.py"},
                }
            )
        start = args.get("startFrame", 0)
        levels = args.get("levels") or total
        respond(req, {"stackFrames": frames[start : start + levels], "totalFrames": total})
    elif cmd == "scopes":
        respond(
            req,
            {
                "scopes": [
                    {
                        "name": "Locals",
                        "variablesReference": 1000,
                        "expensive": False,
                        "presentationHint": "locals",
                    }
                ]
            },
        )
    elif cmd == "variables":
        respond(req, {"variables": variables(args)})
    elif cmd == "evaluate":
        if args["expression"] == "big":  # a watch with children (the paged list of the locals)
            respond(
                req,
                {
                    "result": "[0, 1, …]",
                    "type": "list",
                    "variablesReference": 2000,
                    "indexedVariables": 250,
                },
            )
            return
        try:
            value = eval(args["expression"], {}, dict(STATE["locals"]))
        except Exception as e:
            respond(
                req,
                {
                    "error": {
                        "id": 1,
                        "format": "{kind}: {msg}",
                        "variables": {"kind": type(e).__name__, "msg": str(e)},
                    }
                },
                error="evaluate failed",
            )
            return
        respond(req, {"result": repr(value), "type": type(value).__name__, "variablesReference": 0})
    elif cmd == "setVariable":
        STATE["locals"][args["name"]] = eval(args["value"])
        respond(req, {"value": args["value"], "type": "int"})
    elif cmd == "exceptionInfo":
        respond(
            req,
            {
                "exceptionId": "ValueError",
                "description": "bad value",
                "breakMode": "always",
                "details": {"typeName": "ValueError", "message": "bad value"},
            },
        )
    elif cmd == "continue":
        respond(req, {"allThreadsContinued": True})
        event("continued", {"threadId": 1, "allThreadsContinued": True})
        run_from(STATE["line"] + 1)
    elif cmd in ("next", "stepIn", "stepOut"):
        respond(req)
        if cmd == "stepIn":
            STATE["frames"] += 1
        elif cmd == "stepOut" and STATE["frames"] > 1:
            STATE["frames"] -= 1
        STATE["line"] += 1
        if STATE["line"] > CONFIG.get("lines", 20):
            finish()
        else:
            stop("step")
    elif cmd == "pause":
        respond(req)
        stop("pause")
    elif cmd == "terminate":
        respond(req)
        event("output", {"category": "console", "output": "terminating\n"})
        finish()
    elif cmd == "disconnect":
        respond(req)
        sys.stdout.flush()
        os._exit(0)
    elif cmd == "cancel":
        CANCELLED.add(int(args.get("requestId", 0)))
        respond(req)
    else:
        respond(req, error=f"unknown command {cmd}")


CANCELLED: set[int] = set()


def main() -> None:
    with open(sys.argv[1], encoding="utf-8") as f:
        CONFIG.update(json.load(f))
    for msg in read_messages():
        log(msg)
        if msg.get("type") == "request":
            if msg["command"] == "cancel" or msg["command"] in CONFIG.get("slow", {}):
                # answer slow requests on a thread so "cancel" can overtake them
                threading.Thread(target=handle, args=(msg,), daemon=True).start()
            else:
                handle(msg)


if __name__ == "__main__":
    main()
