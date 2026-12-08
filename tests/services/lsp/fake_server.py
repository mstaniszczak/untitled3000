"""A scriptable fake language server (stdio), run as ``python fake_server.py <config.json>``.

Deliberately independent of the client code (own framing, own position arithmetic), so
tests compare two implementations. Config keys (all optional):

* ``encoding``: position encoding to choose if the client offers it (default "utf-16");
  ``"none"`` → do not announce one (the client must assume utf-16).
* ``sync``: 1 (full) or 2 (incremental, default); ``save``: ``{"includeText": bool}``.
* ``capabilities``: dict merged over the default capabilities.
* ``log``: path of a JSONL file receiving every message the server reads.
* ``crash_on_start``: path of a counter file; while its number > 0 the server decrements it
  and exits with code 3 before answering ``initialize``.
* ``init_delay``: seconds to sleep before answering ``initialize``.
* ``stderr_noise``: lines to write to stderr at start.
* ``pull``: announce ``diagnosticProvider`` and answer ``textDocument/diagnostic`` (``full``, or
  ``unchanged`` when ``previousResultId`` is the current ``v<version>``) instead of publishing;
  ``push_too`` publishes as well; ``pull_error`` answers the pull with an error; a document
  containing the word ``hang`` never gets its pull answered (only cancelled), one containing
  ``late`` gets it after 0.5 s; ``pull_errors``: error objects answering the next pulls, one
  each; ``pull_result``: answers every pull with this literal result (a malformed report).
* ``switch_source_header``: answer clangd's ``textDocument/switchSourceHeader`` (``x.cpp`` /
  ``x.c`` → ``x.h``, anything else → null); without it the method is unknown.

Behaviour: every word ``error`` in an open document is published as a diagnostic (ranges in
the server's encoding). Hover answers ``"<word>@<line>:<character>"`` with the word's range;
hovering the word ``slow`` takes 5 s unless cancelled. ``workspace/executeCommand`` runs the
``fake.*`` commands below.
"""

from __future__ import annotations

import json
import os
import queue
import re
import sys
import threading
import time
from typing import Any

CONFIG: dict[str, Any] = {}
DOCS: dict[str, dict[str, Any]] = {}  # uri → {"text", "version", "language"}
ENCODING = "utf-16"
OUT_LOCK = threading.Lock()
SERVER_REQUESTS: dict[str, Any] = {}  # our request id → callback(result, error)
SLOW: dict[Any, float] = {}  # client request id → deadline
HANG: set[Any] = set()  # pull requests waiting for a cancel
_seq = 0


def send(msg: dict[str, Any]) -> None:
    msg = {"jsonrpc": "2.0", **msg}
    body = json.dumps(msg).encode("utf-8")
    with OUT_LOCK:
        sys.stdout.buffer.write(b"Content-Length: %d\r\n\r\n" % len(body) + body)
        sys.stdout.buffer.flush()


def respond(rid: Any, result: Any = None, error: dict[str, Any] | None = None) -> None:
    send({"id": rid, "error": error} if error else {"id": rid, "result": result})


def notify(method: str, params: Any) -> None:
    send({"method": method, "params": params})


def server_request(method: str, params: Any, callback: Any) -> None:
    global _seq
    _seq += 1
    sid = f"srv{_seq}"
    SERVER_REQUESTS[sid] = callback
    send({"id": sid, "method": method, "params": params})


def reader(q: queue.Queue[Any]) -> None:
    stdin = sys.stdin.buffer
    while True:
        length = None
        while True:
            line = stdin.readline()
            if not line:
                q.put(None)
                return
            line = line.strip()
            if not line:
                break
            name, _, value = line.partition(b":")
            if name.strip().lower() == b"content-length":
                length = int(value)
        if length is None:
            continue
        q.put(json.loads(stdin.read(length)))


# -- positions (independent implementation) ---------------------------------------------------
def lines_of(text: str) -> list[str]:
    return re.split(r"\r\n|\r|\n", text)


def units(s: str) -> int:
    if ENCODING == "utf-8":
        return len(s.encode("utf-8"))
    if ENCODING == "utf-32":
        return len(s)
    return sum(2 if ord(c) > 0xFFFF else 1 for c in s)


def index_of(line: str, col: int) -> int:
    n = 0
    for i, c in enumerate(line):
        if n >= col:
            return i
        n += units(c)
    return len(line)


def offset(text: str, line: int, col: int) -> int:
    pos = 0
    for _ in range(line):
        m = re.compile(r"\r\n|\r|\n").search(text, pos)
        if m is None:
            return len(text)
        pos = m.end()
    m = re.compile(r"\r\n|\r|\n").search(text, pos)
    end = m.start() if m else len(text)
    return pos + index_of(text[pos:end], col)


def word_ranges(text: str, word: str) -> list[dict[str, Any]]:
    out = []
    for ln, line in enumerate(lines_of(text)):
        for m in re.finditer(rf"\b{re.escape(word)}\b", line):
            s, e = units(line[: m.start()]), units(line[: m.end()])
            out.append({"start": {"line": ln, "character": s}, "end": {"line": ln, "character": e}})
    return out


def word_at(text: str, line: int, col: int) -> tuple[str, dict[str, Any]] | None:
    ls = lines_of(text)
    if line >= len(ls):
        return None
    ln = ls[line]
    idx = index_of(ln, col)
    for m in re.finditer(r"\w+", ln):
        if m.start() <= idx <= m.end():
            s, e = units(ln[: m.start()]), units(ln[: m.end()])
            rng = {"start": {"line": line, "character": s}, "end": {"line": line, "character": e}}
            return m.group(), rng
    return None


def diagnostics_of(doc: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {
            "range": r,
            "severity": 1,
            "message": "found error",
            "source": "fake",
            "code": "E1",
            "data": {"n": i},
        }
        for i, r in enumerate(word_ranges(doc["text"], "error"))
    ]


def publish(uri: str) -> None:
    if CONFIG.get("pull") and not CONFIG.get("push_too"):
        return
    doc = DOCS[uri]
    diags = diagnostics_of(doc)
    notify(
        "textDocument/publishDiagnostics",
        {"uri": uri, "version": doc["version"], "diagnostics": diags},
    )


# -- handlers -------------------------------------------------------------------------------
def capabilities(client_caps: dict[str, Any]) -> dict[str, Any]:
    global ENCODING
    want = CONFIG.get("encoding", "utf-16")
    offered = client_caps.get("general", {}).get("positionEncodings", ["utf-16"])
    caps: dict[str, Any] = {
        "textDocumentSync": {
            "openClose": True,
            "change": CONFIG.get("sync", 2),
            "save": CONFIG.get("save", {"includeText": False}),
        },
        "hoverProvider": True,
        "completionProvider": {"triggerCharacters": ["."], "resolveProvider": True},
        "signatureHelpProvider": {"triggerCharacters": ["("], "retriggerCharacters": [","]},
        "definitionProvider": True,
        "referencesProvider": True,
        "documentFormattingProvider": True,
        "codeActionProvider": {"resolveProvider": True},
        "renameProvider": {"prepareProvider": True},
        "documentSymbolProvider": True,
        "workspaceSymbolProvider": True,
        "executeCommandProvider": {
            "commands": [
                "fake.applyEdit",
                "fake.showMessageRequest",
                "fake.configuration",
                "fake.register",
                "fake.crash",
                "fake.progress",
                "fake.log",
                "fake.state",
                "fake.refresh",
                "fake.refresh_burst",
                "fake.unknownRequest",
            ]
        },
    }
    if want != "none" and want in offered:
        ENCODING = want
        caps["positionEncoding"] = want
    else:
        ENCODING = "utf-16"
    if CONFIG.get("pull"):
        caps["diagnosticProvider"] = {"interFileDependencies": False, "workspaceDiagnostics": False}
    caps.update(CONFIG.get("capabilities", {}))
    return caps


def apply_change(doc: dict[str, Any], change: dict[str, Any]) -> None:
    if "range" not in change:
        doc["text"] = change["text"]
        return
    r = change["range"]
    text = doc["text"]
    s = offset(text, r["start"]["line"], r["start"]["character"])
    e = offset(text, r["end"]["line"], r["end"]["character"])
    doc["text"] = text[:s] + change["text"] + text[e:]


def execute(rid: Any, cmd: str, args: list[Any]) -> None:
    if cmd == "fake.applyEdit":
        server_request(
            "workspace/applyEdit",
            {"label": "fake", "edit": args[0]},
            lambda res, err: respond(rid, res if err is None else {"error": err}),
        )
    elif cmd == "fake.showMessageRequest":
        server_request(
            "window/showMessageRequest",
            {"type": 3, "message": "pick", "actions": [{"title": "A"}, {"title": "B"}]},
            lambda res, err: respond(rid, res),
        )
    elif cmd == "fake.configuration":
        server_request(
            "workspace/configuration",
            {"items": [{"section": s} for s in args]},
            lambda res, err: respond(rid, res),
        )
    elif cmd == "fake.unknownRequest":
        server_request("fake/unknown", {}, lambda res, err: respond(rid, {"error": err}))
    elif cmd == "fake.register":
        server_request(
            "client/registerCapability",
            {
                "registrations": [
                    {
                        "id": "w1",
                        "method": "workspace/didChangeWatchedFiles",
                        "registerOptions": {"watchers": args},
                    }
                ]
            },
            lambda res, err: respond(rid, "registered"),
        )
    elif cmd == "fake.refresh":
        server_request("workspace/diagnostic/refresh", None, lambda res, err: respond(rid, "ok"))
    elif cmd == "fake.refresh_burst":
        for _ in range(5):
            server_request("workspace/diagnostic/refresh", None, lambda res, err: None)
        respond(rid, "ok")
    elif cmd == "fake.crash":
        sys.stdout.flush()
        os._exit(3)
    elif cmd == "fake.progress":

        def after_create(res: Any, err: Any) -> None:
            notify(
                "$/progress",
                {"token": "t1", "value": {"kind": "begin", "title": "Indexing", "percentage": 0}},
            )
            notify(
                "$/progress",
                {"token": "t1", "value": {"kind": "report", "message": "half", "percentage": 50}},
            )
            notify("$/progress", {"token": "t1", "value": {"kind": "end", "message": "done"}})
            respond(rid, "progressed")

        server_request("window/workDoneProgress/create", {"token": "t1"}, after_create)
    elif cmd == "fake.log":
        notify("window/logMessage", {"type": 4, "message": "a log line"})
        notify("window/showMessage", {"type": 2, "message": "a warning"})
        respond(rid, "logged")
    elif cmd == "fake.state":
        respond(rid, {u: {"text": d["text"], "version": d["version"]} for u, d in DOCS.items()})
    else:
        respond(rid, error={"code": -32601, "message": f"unknown command {cmd}"})


def handle(msg: dict[str, Any]) -> None:
    method = msg.get("method")
    rid = msg.get("id")
    params = msg.get("params") or {}
    if method is None:  # a response to one of our requests
        cb = SERVER_REQUESTS.pop(str(rid), None)
        if cb is not None:
            cb(msg.get("result"), msg.get("error"))
        return
    if method == "initialize":
        counter = CONFIG.get("crash_on_start")
        if counter:
            with open(counter) as f:
                n = int(f.read() or 0)
            if n > 0:
                with open(counter, "w") as f:
                    f.write(str(n - 1))
                os._exit(3)
        time.sleep(CONFIG.get("init_delay", 0))
        respond(
            rid,
            {
                "capabilities": capabilities(params.get("capabilities", {})),
                "serverInfo": {"name": "fake", "version": "1.0"},
            },
        )
    elif method == "shutdown":
        respond(rid, None)
    elif method == "exit":
        sys.stdout.flush()
        os._exit(0)  # not sys.exit: the daemon stdin reader would block finalisation
    elif method == "$/cancelRequest":
        cid = params.get("id")
        if cid in HANG:
            HANG.discard(cid)
            respond(cid, error={"code": -32800, "message": "cancelled"})
        if cid in SLOW:
            del SLOW[cid]
            respond(cid, error={"code": -32800, "message": "cancelled"})
    elif method == "textDocument/didOpen":
        td = params["textDocument"]
        DOCS[td["uri"]] = {
            "text": td["text"],
            "version": td["version"],
            "language": td["languageId"],
        }
        publish(td["uri"])
    elif method == "textDocument/didChange":
        uri = params["textDocument"]["uri"]
        doc = DOCS[uri]
        for ch in params["contentChanges"]:
            apply_change(doc, ch)
        doc["version"] = params["textDocument"]["version"]
        publish(uri)
    elif method == "textDocument/didClose":
        uri = params["textDocument"]["uri"]
        DOCS.pop(uri, None)
        notify("textDocument/publishDiagnostics", {"uri": uri, "diagnostics": []})
    elif method in (
        "textDocument/didSave",
        "workspace/didChangeWatchedFiles",
        "workspace/didChangeConfiguration",
        "initialized",
    ):
        pass
    elif method == "textDocument/diagnostic":
        doc = DOCS.get(params["textDocument"]["uri"])
        result_id = f"v{doc['version']}" if doc else "none"
        errors = CONFIG.get("pull_errors")
        if errors:
            respond(rid, error=errors.pop(0))
        elif "pull_result" in CONFIG:
            respond(rid, CONFIG["pull_result"])
        elif CONFIG.get("pull_error"):
            respond(rid, error={"code": -32603, "message": "pull failed"})
        elif doc is not None and "hang" in doc["text"]:
            HANG.add(rid)
        elif doc is not None and "late" in doc["text"]:
            items = diagnostics_of(doc)
            threading.Timer(
                0.5, respond, (rid, {"kind": "full", "resultId": result_id, "items": items})
            ).start()
        elif params.get("previousResultId") == result_id:
            respond(rid, {"kind": "unchanged", "resultId": result_id})
        else:
            items = diagnostics_of(doc) if doc else []
            respond(rid, {"kind": "full", "resultId": result_id, "items": items})
    elif method == "textDocument/hover":
        doc = DOCS.get(params["textDocument"]["uri"])
        p = params["position"]
        hit = word_at(doc["text"], p["line"], p["character"]) if doc else None
        if hit is None:
            respond(rid, None)
        elif hit[0] == "slow":
            SLOW[rid] = time.monotonic() + 5
        else:
            value = f"{hit[0]}@{p['line']}:{p['character']}"
            respond(rid, {"contents": {"kind": "plaintext", "value": value}, "range": hit[1]})
    elif method == "textDocument/completion":
        doc = DOCS[params["textDocument"]["uri"]]
        hit = word_at(doc["text"], params["position"]["line"], params["position"]["character"])
        rng = hit[1] if hit else {"start": params["position"], "end": params["position"]}
        respond(
            rid,
            {
                "isIncomplete": False,
                "itemDefaults": {"editRange": rng, "data": {"d": 1}},
                "items": [{"label": "żółw"}, {"label": "zebra", "data": {"own": True}}],
            },
        )
    elif method == "completionItem/resolve":
        respond(rid, {**params, "detail": "resolved " + params["label"]})
    elif method == "textDocument/signatureHelp":
        respond(
            rid,
            {
                "signatures": [
                    {"label": "f(żółw, b)", "parameters": [{"label": [2, 6]}, {"label": "b"}]}
                ],
                "activeSignature": 0,
                "activeParameter": 0,
            },
        )
    elif method == "textDocument/definition":
        target = CONFIG.get("definition_target")
        if target:
            respond(
                rid,
                [
                    {
                        "targetUri": target["uri"],
                        "targetRange": target["range"],
                        "targetSelectionRange": target["range"],
                    }
                ],
            )
        else:
            respond(rid, None)
    elif method == "textDocument/references":
        uri = params["textDocument"]["uri"]
        respond(rid, [{"uri": uri, "range": r} for r in word_ranges(DOCS[uri]["text"], "error")])
    elif method == "textDocument/formatting":
        uri = params["textDocument"]["uri"]
        n = len(lines_of(DOCS[uri]["text"]))
        respond(
            rid,
            [
                {
                    "range": {
                        "start": {"line": n, "character": 0},
                        "end": {"line": n, "character": 0},
                    },
                    "newText": "# formatted\n",
                }
            ],
        )
    elif method == "textDocument/codeAction":
        diags = params["context"]["diagnostics"]
        respond(
            rid,
            [
                {
                    "title": f"fix {len(diags)}",
                    "kind": "quickfix",
                    "diagnostics": diags,
                    "data": {"uri": params["textDocument"]["uri"]},
                },
                {"title": "cmd", "command": "fake.log"},
            ],
        )
    elif method == "codeAction/resolve":
        uri = params["data"]["uri"]
        rng = (
            params["diagnostics"][0]["range"]
            if params.get("diagnostics")
            else {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 0}}
        )
        respond(rid, {**params, "edit": {"changes": {uri: [{"range": rng, "newText": "fixed"}]}}})
    elif method == "textDocument/prepareRename":
        doc = DOCS[params["textDocument"]["uri"]]
        hit = word_at(doc["text"], params["position"]["line"], params["position"]["character"])
        respond(rid, {"range": hit[1], "placeholder": hit[0]} if hit else None)
    elif method == "textDocument/rename":
        uri = params["textDocument"]["uri"]
        doc = DOCS[uri]
        hit = word_at(doc["text"], params["position"]["line"], params["position"]["character"])
        if hit is None:
            respond(rid, None)
        else:
            edits = [
                {"range": r, "newText": params["newName"]} for r in word_ranges(doc["text"], hit[0])
            ]
            respond(
                rid,
                {
                    "documentChanges": [
                        {"textDocument": {"uri": uri, "version": doc["version"]}, "edits": edits}
                    ]
                },
            )
    elif method == "textDocument/documentSymbol":
        uri = params["textDocument"]["uri"]
        rs = word_ranges(DOCS[uri]["text"], "error")
        respond(rid, [{"name": "error", "kind": 13, "range": r, "selectionRange": r} for r in rs])
    elif method == "workspace/symbol":
        respond(rid, [{"name": params["query"], "kind": 12, "location": {"uri": "file:///x"}}])
    elif method == "workspace/executeCommand":
        execute(rid, params["command"], params.get("arguments") or [])
    elif method == "textDocument/switchSourceHeader" and CONFIG.get("switch_source_header"):
        uri = params["uri"]  # clangd extension: a TextDocumentIdentifier, answers a URI
        stem, _, ext = uri.rpartition(".")
        respond(rid, f"{stem}.h" if ext in ("cpp", "c") else None)
    elif rid is not None:
        respond(rid, error={"code": -32601, "message": f"unknown method {method}"})


def main() -> None:
    if len(sys.argv) > 1:
        with open(sys.argv[1], encoding="utf-8") as f:
            CONFIG.update(json.load(f))
    for i in range(int(CONFIG.get("stderr_noise", 0))):
        print(f"noise {i} " + "x" * 200, file=sys.stderr)
    sys.stderr.flush()
    log = open(CONFIG["log"], "a", encoding="utf-8") if CONFIG.get("log") else None  # noqa: SIM115
    q: queue.Queue[Any] = queue.Queue()
    threading.Thread(target=reader, args=(q,), daemon=True).start()
    while True:
        timeout = None
        if SLOW:
            timeout = max(0.0, min(SLOW.values()) - time.monotonic())
        try:
            msg = q.get(timeout=timeout)
        except queue.Empty:
            now = time.monotonic()
            for rid, due in list(SLOW.items()):
                if due <= now:
                    del SLOW[rid]
                    respond(rid, {"contents": "slow done"})
            continue
        if msg is None:
            return
        if log is not None:
            log.write(json.dumps(msg) + "\n")
            log.flush()
        handle(msg)


if __name__ == "__main__":
    main()
