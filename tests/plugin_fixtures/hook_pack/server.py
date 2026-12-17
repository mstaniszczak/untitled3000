"""The hook pack's language server (stdio, LSP), for the tests: writes what it got (argv,
the HOOK_PACK variable, initializationOptions) to the --log=PATH file, answers
textDocument/switchSourceHeader (``.hky`` ↔ ``.hkh``) and ``hooky/echo``; positions in the
--encoding=… it announces (default utf-16). No dependencies."""

import json
import os
import sys

out = sys.stdout.buffer
inp = sys.stdin.buffer
log = next((a.split("=", 1)[1] for a in sys.argv if a.startswith("--log=")), "")
encoding = next((a.split("=", 1)[1] for a in sys.argv if a.startswith("--encoding=")), "utf-16")


def send(msg: dict) -> None:
    body = json.dumps({"jsonrpc": "2.0", **msg}).encode("utf-8")
    out.write(b"Content-Length: %d\r\n\r\n" % len(body) + body)
    out.flush()


def read() -> dict | None:
    length = 0
    while True:
        line = inp.readline()
        if not line:
            return None
        if line in (b"\r\n", b"\n"):
            break
        if line.lower().startswith(b"content-length:"):
            length = int(line.split(b":")[1])
    return json.loads(inp.read(length))


while (msg := read()) is not None:
    method, mid = msg.get("method"), msg.get("id")
    params = msg.get("params") or {}
    if method == "initialize":
        if log:
            seen = {
                "argv": sys.argv[1:],
                "env": os.environ.get("HOOK_PACK"),
                "init": params.get("initializationOptions"),
            }
            with open(log, "w", encoding="utf-8") as f:
                json.dump(seen, f)
        caps = {"textDocumentSync": 1, "positionEncoding": encoding}
        send({"id": mid, "result": {"capabilities": caps}})
    elif method == "shutdown":
        send({"id": mid, "result": None})
    elif method == "exit":
        break
    elif method == "textDocument/switchSourceHeader":
        uri = params["uri"]  # clangd's shape: a TextDocumentIdentifier as the params
        other = uri[:-4] + (".hkh" if uri.endswith(".hky") else ".hky")
        send({"id": mid, "result": other})
    elif method in ("hooky/echo", "textDocument/hookyEcho"):
        send({"id": mid, "result": params})
    elif mid is not None:
        send({"id": mid, "error": {"code": -32601, "message": f"unknown {method}"}})
