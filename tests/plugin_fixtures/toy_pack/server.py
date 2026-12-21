"""The toy pack's language server (stdio, LSP): every word "error" in an open document is
a diagnostic. Enough for the editor's tests; no dependencies."""

import json
import re
import sys

out = sys.stdout.buffer
inp = sys.stdin.buffer


def send(msg: dict) -> None:
    body = json.dumps({"jsonrpc": "2.0", **msg}).encode("utf-8")
    out.write(b"Content-Length: %d\r\n\r\n" % len(body) + body)
    out.flush()


def publish(uri: str, text: str) -> None:
    diags = []
    for n, line in enumerate(text.split("\n")):
        for m in re.finditer(r"\berror\b", line):
            rng = {
                "start": {"line": n, "character": m.start()},
                "end": {"line": n, "character": m.end()},
            }
            diags.append({"range": rng, "message": "toy error", "severity": 1, "source": "toy"})
    send(
        {"method": "textDocument/publishDiagnostics", "params": {"uri": uri, "diagnostics": diags}}
    )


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
        send({"id": mid, "result": {"capabilities": {"textDocumentSync": 1}}})
    elif method == "shutdown":
        send({"id": mid, "result": None})
    elif method == "exit":
        break
    elif method == "textDocument/didOpen":
        doc = params["textDocument"]
        publish(doc["uri"], doc["text"])
    elif method == "textDocument/didChange":
        publish(params["textDocument"]["uri"], params["contentChanges"][-1]["text"])
    elif mid is not None:
        send({"id": mid, "error": {"code": -32601, "message": f"unknown {method}"}})
