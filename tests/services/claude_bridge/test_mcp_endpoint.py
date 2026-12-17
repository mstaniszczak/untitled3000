"""The agent's review guide over MCP, against the real endpoint with a real local HTTP client
(no Claude Code, no wx): the handshake in the order Claude Code 2.1.339 does it, the tool
call, authentication, the caps, unknown / malformed requests, a flood of connections, the
setting that switches it off — and that the hooks keep working on the same listener."""

from __future__ import annotations

import http.client
import json
import os
import socket
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from tests.services.claude_bridge.test_bridge_server import Host, env, local_target, wait

from untitled3000.core.claude_hooks import MCP_PATH
from untitled3000.core.paths import path_key
from untitled3000.core.review import threads as T
from untitled3000.core.review.ask import Question
from untitled3000.services.claude_bridge import hook_server as HS
from untitled3000.services.claude_bridge import mcp_http
from untitled3000.services.claude_bridge.placement import DefaultPlacer
from untitled3000.services.claude_bridge.server import Bridge
from untitled3000.services.review.guides import GuideStore, StoredGuide
from untitled3000.services.review.questions import QuestionStore
from untitled3000.services.review.thread_store import ThreadStore

__all__ = ["env"]  # the fixture


class GuideHost(Host):
    def __init__(self) -> None:
        super().__init__()
        self.received: list[StoredGuide] = []
        self.answered: list[Question] = []
        self.replied: list[Any] = []

    def guide_received(self, bridge: Bridge, stored: StoredGuide) -> None:
        self.received.append(stored)

    def question_answered(self, bridge: Bridge, question: Question) -> None:
        self.answered.append(question)

    def thread_replied(self, bridge: Bridge, thread: Any) -> None:
        self.replied.append(thread)


class Setup:
    def __init__(self, env: Any, tmp_path: Path, **kw: Any) -> None:
        rt, self.disp, _ = env
        self.host = GuideHost()
        self.on = True
        self.store = GuideStore()
        self.questions = QuestionStore()
        self.threads = ThreadStore(None, tmp_path / "threads")
        target = local_target(tmp_path)
        self.root = target.project_root
        (self.root / "src").mkdir()
        (self.root / "src" / "app.py").write_text("".join(f"l{i}\n" for i in range(1, 30)))
        self.bridge = Bridge(
            rt,
            self.disp,
            self.host,
            project_root=self.root,
            editor_pid=os.getpid(),
            guides=self.store,
            guide_enabled=lambda: self.on,
            questions=self.questions,
            threads=self.threads,
        )
        placement = DefaultPlacer(home=tmp_path / "home", environ={}).place_now(target)
        assert placement is not None
        self.ep = self.disp.run(lambda: self.bridge.open_endpoint(placement, target, **kw))
        be = self.bridge.bridge_endpoint(self.ep)
        assert be.hooks_port is not None
        self.port, self.token = be.hooks_port, self.bridge.hooks_token
        assert wait(self.ep.lock_path.exists)

    def send(
        self,
        method: str = "POST",
        path: str = MCP_PATH + "/t1",
        body: object = None,
        *,
        token: str | None = "",
        headers: dict[str, str] | None = None,
        raw: bytes | None = None,
    ) -> tuple[int, dict[str, str], Any]:
        h = {"Content-Type": "application/json", **(headers or {})}
        if token is not None:
            h["Authorization"] = f"Bearer {token or self.token}"
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            c.request(method, path, body=data, headers=h)
            r = c.getresponse()
            text = r.read()
            return (
                r.status,
                {k.lower(): v for k, v in r.getheaders()},
                (json.loads(text) if text else None),
            )
        finally:
            c.close()

    def rpc(self, method: str, params: object = None, id: int = 1, **kw: Any) -> Any:
        msg: dict[str, Any] = {"jsonrpc": "2.0", "id": id, "method": method}
        if params is not None:
            msg["params"] = params
        status, _h, doc = self.send(body=msg, **kw)
        assert status == 200, (status, doc)
        return doc

    def call(self, arguments: object) -> dict[str, Any]:
        doc = self.rpc("tools/call", {"name": "submit_review_guide", "arguments": arguments})
        return doc["result"]


@pytest.fixture
def mcp(env: Any, tmp_path: Path) -> Setup:
    return Setup(env, tmp_path, hooks=True, guide=True)


GOOD = {
    "summary": "Added a retry.",
    "order": [{"path": "src/app.py", "start": 3, "end": 9, "why": "start here"}],
    "notes": [{"path": "src/app.py", "start": 5, "text": "Retries 3 times."}],
    "attention": ["Not tested on Windows."],
}


# -- the handshake -----------------------------------------------------------------------------
def test_the_handshake_of_claude_code_in_its_order(mcp: Setup) -> None:
    # 1. the draft protocol's probe: a JSON-RPC error, the client falls back
    doc = mcp.rpc("server/discover", id=0)
    assert doc["error"]["code"] == -32601 and "result" not in doc
    # 2. initialize: the client's version is echoed, a session id is issued
    status, headers, doc = mcp.send(
        body={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-11-25",
                "capabilities": {"roots": {}, "elicitation": {}},
                "clientInfo": {"name": "claude-code", "version": "2.1.339"},
            },
        }
    )
    assert status == 200 and headers["content-type"] == "application/json"
    assert len(headers["mcp-session-id"]) >= 16
    r = doc["result"]
    assert r["protocolVersion"] == "2025-11-25" and doc["id"] == 1
    assert "tools" in r["capabilities"] and r["serverInfo"]["name"] == "untitled3000"
    sid = {"Mcp-Session-Id": headers["mcp-session-id"]}
    # 3. notifications/initialized -> 202, no body
    status, _h, doc = mcp.send(
        body={"jsonrpc": "2.0", "method": "notifications/initialized"}, headers=sid
    )
    assert (status, doc) == (202, None)
    # 4. GET (the optional SSE channel) -> 405: Claude Code goes on without it
    status, headers, _doc = mcp.send("GET", headers=sid)
    assert status == 405 and "POST" in headers["allow"]
    # 5. tools/list, 6. tools/call
    tools = mcp.rpc("tools/list", headers=sid, id=2)["result"]["tools"]
    assert [t["name"] for t in tools] == [
        "submit_review_guide",
        "answer_review_question",
        "reply_review_thread",
    ]
    assert "end of a turn that changed files" in tools[0]["description"]
    assert tools[0]["inputSchema"]["type"] == "object"
    assert "question id" in tools[1]["description"]
    assert tools[1]["inputSchema"]["required"] == ["question_id", "answer"]
    result = mcp.call(GOOD)
    assert result["isError"] is False
    assert result["content"] == [
        {"type": "text", "text": "Review guide received: 1 note on 1 file."}
    ]
    # the end of the session
    assert mcp.send("DELETE", headers=sid)[0] == 200


def test_the_protocol_version_is_negotiated(mcp: Setup) -> None:
    for asked, answered in [
        ("2025-06-18", "2025-06-18"),
        ("2024-11-05", "2024-11-05"),
        ("2099-01-01", mcp_http.PROTOCOL_VERSIONS[0]),
        (None, mcp_http.PROTOCOL_VERSIONS[0]),
    ]:
        params = {"protocolVersion": asked} if asked else {}
        assert mcp.rpc("initialize", params)["result"]["protocolVersion"] == answered


def test_ping_and_unknown_methods(mcp: Setup) -> None:
    assert mcp.rpc("ping")["result"] == {}
    for method in ("resources/list", "prompts/list", "tools/nope", "x"):
        assert mcp.rpc(method)["error"]["code"] == -32601
    err = mcp.rpc("tools/call", {"name": "other", "arguments": {}})["error"]
    assert err["code"] == -32602
    assert mcp.rpc("tools/call", {"name": "submit_review_guide", "arguments": [1]})["error"]


# -- the tool ----------------------------------------------------------------------------------
def test_a_guide_reaches_the_store_and_the_host_with_its_terminal(mcp: Setup) -> None:
    assert mcp.call(GOOD)["isError"] is False
    assert wait(lambda: len(mcp.host.received) == 1)
    stored = mcp.host.received[0]
    assert stored.terminal == "t1" and stored.guide.summary == "Added a retry."
    assert mcp.store.newest(mcp.root) is stored
    assert stored.guide.notes[0].digest  # anchored on the file as it was read


def test_a_bad_guide_is_a_tool_error_the_model_can_act_on(mcp: Setup) -> None:
    r = mcp.call({"summary": "s", "notes": [{"path": "../../etc/passwd", "start": 1, "text": "t"}]})
    assert r["isError"] is True
    text = r["content"][0]["text"]
    assert "notes[0].path" in text and "outside the project" in text and "passwd" in text
    assert len(text) < 400
    assert mcp.store.guides() == [] and mcp.host.received == []
    assert mcp.call({"notes": []})["isError"] is True


def test_the_terminal_of_the_path_decides_who_submitted(mcp: Setup) -> None:
    mcp.ep.targets.add("t2")
    mcp.rpc("tools/call", {"name": "submit_review_guide", "arguments": GOOD}, id=3)
    assert wait(lambda: len(mcp.host.received) == 1)
    status, _h, doc = mcp.send(
        path="/mcp/t2",
        body={
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "submit_review_guide", "arguments": GOOD},
        },
    )
    assert status == 200 and doc["result"]["isError"] is False
    assert wait(lambda: len(mcp.host.received) == 2)
    assert [s.terminal for s in mcp.host.received] == ["t1", "t2"]


# -- authentication ----------------------------------------------------------------------------
def test_requests_without_the_hooks_token_are_refused(mcp: Setup) -> None:
    msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    assert mcp.send(body=msg, token=None)[0] == 401
    assert mcp.send(body=msg, token="wrong")[0] == 401
    assert mcp.send(body=msg, token=mcp.bridge.token)[0] == 401  # the WebSocket token is another
    assert mcp.send("GET", token="wrong")[0] == 401
    assert mcp.send("DELETE", token=None)[0] == 401
    assert mcp.send(body=msg, headers={"Authorization": "Basic abc"}, token=None)[0] == 401
    assert mcp.store.guides() == []


def test_a_request_with_an_origin_is_refused(mcp: Setup) -> None:
    msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    assert mcp.send(body=msg, headers={"Origin": "http://evil.example"})[0] == 403


def test_other_paths_are_not_found(mcp: Setup) -> None:
    for path in ("/mcpx", "/mcp/t%201", "/mcp/a/b", "/other"):
        assert mcp.send(path=path, body={"id": 1})[0] == 404, path
    assert mcp.send(path="/mcp", body={"jsonrpc": "2.0", "id": 1, "method": "ping"})[0] == 200


# -- malformed input ---------------------------------------------------------------------------
def test_malformed_requests_get_json_rpc_errors(mcp: Setup) -> None:
    status, _h, doc = mcp.send(raw=b"{not json")
    assert status == 400 and doc["error"]["code"] == -32700
    status, _h, doc = mcp.send(raw=b"\xff\xfe")
    assert status == 400 and doc["error"]["code"] == -32700
    for body in (
        [{"jsonrpc": "2.0", "id": 1, "method": "ping"}],
        "text",
        5,
        {"id": 1},
        {"id": [1], "method": "ping"},
    ):
        status, _h, doc = mcp.send(body=body)
        assert status == 400 and doc["error"]["code"] == -32600, body
    # a response of the client and a notification: accepted, nothing done
    assert mcp.send(body={"jsonrpc": "2.0", "id": 1, "result": {}})[0] == 202
    assert mcp.send(body={"jsonrpc": "2.0", "method": "notifications/cancelled"})[0] == 202
    assert mcp.rpc("ping")["result"] == {}  # still serving
    deep = "[" * 100_000
    assert mcp.send(raw=deep.encode())[0] == 400  # RecursionError is not a crash


def test_garbage_on_the_socket_does_not_hurt_the_listener(mcp: Setup) -> None:
    for junk in (b"\x00\x01\x02", b"GET\r\n\r\n", b"POST /mcp HTTP/1.1\r\nbroken\r\n\r\n"):
        with socket.create_connection(("127.0.0.1", mcp.port), timeout=5) as s:
            s.sendall(junk)
            s.shutdown(socket.SHUT_WR)
            s.recv(4096)
    assert mcp.rpc("ping")["result"] == {}


# -- caps --------------------------------------------------------------------------------------
def test_body_header_and_time_caps_are_the_hooks(
    mcp: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    auth = f"POST /mcp/t1 HTTP/1.1\r\nAuthorization: Bearer {mcp.token}\r\n"

    def first_line(raw: str) -> bytes:
        with socket.create_connection(("127.0.0.1", mcp.port), timeout=5) as s:
            s.sendall(raw.encode())
            return s.recv(100)

    too_long = f"Content-Length: {HS.MAX_BODY + 1}\r\n\r\n"
    assert first_line(auth + too_long).startswith(b"HTTP/1.1 413")
    big_header = f"X: {'a' * HS.MAX_HEADER}\r\nContent-Length: 2\r\n\r\n{{}}"
    assert first_line(auth + big_header).startswith(b"HTTP/1.1 413")
    # chunked bodies are capped as well
    chunked = f"Transfer-Encoding: chunked\r\n\r\n{HS.MAX_BODY + 1:x}\r\n"
    assert first_line(auth + chunked).startswith(b"HTTP/1.1 413")
    # a client that never finishes its request is dropped after the read time
    monkeypatch.setattr(HS, "READ_TIMEOUT_S", 0.3)
    assert first_line(auth + "Content-Length: 50\r\n\r\n{") == b""  # closed, no answer
    assert mcp.rpc("ping")["result"] == {}


def test_a_flood_of_connections_is_capped_and_the_listener_recovers(mcp: Setup) -> None:
    held = [
        socket.create_connection(("127.0.0.1", mcp.port), timeout=5)
        for _ in range(HS.MAX_CONNECTIONS)
    ]
    try:
        time.sleep(0.2)  # the listener has taken the held ones
        extra = [socket.create_connection(("127.0.0.1", mcp.port), timeout=5) for _ in range(8)]
        closed = 0
        for s in extra:
            s.settimeout(3)
            try:
                if s.recv(10) == b"":
                    closed += 1
            except OSError:
                closed += 1
            s.close()
        assert closed == 8  # refused at once, not queued
    finally:
        for s in held:
            s.close()
    assert wait(lambda: mcp.send(body={"jsonrpc": "2.0", "id": 1, "method": "ping"})[0] == 200, 10)


def test_concurrent_calls_all_answer(mcp: Setup) -> None:
    results: list[str] = []

    def one(i: int) -> None:
        r = mcp.call({**GOOD, "summary": f"guide {i}"})
        results.append(r["content"][0]["text"])

    threads = [threading.Thread(target=one, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(15)
    assert len(results) == 8 and all(t.startswith("Review guide received") for t in results)


# -- the setting and the hooks next to it ------------------------------------------------------
def test_the_setting_off_closes_the_endpoint_at_once(mcp: Setup) -> None:
    msg = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
    assert mcp.send(body=msg)[0] == 200
    mcp.on = False
    assert mcp.send(body=msg)[0] == 404
    mcp.on = True
    assert mcp.send(body=msg)[0] == 200


def test_the_hooks_keep_working_on_the_same_listener(mcp: Setup) -> None:
    prompt = {"hook_event_name": "UserPromptSubmit", "prompt": "hi", "cwd": "", "session_id": "s"}
    assert mcp.send(path="/prompt/t1", body=prompt)[0] == 200
    assert mcp.send("GET", path="/prompt/t1")[0] == 405


def test_a_guide_only_listener_answers_no_hooks(env: Any, tmp_path: Path) -> None:
    only = Setup(env, tmp_path, hooks=False, guide=True)
    be = only.bridge.bridge_endpoint(only.ep)
    assert be.guide and not be.hooks_events
    prompt = {"hook_event_name": "UserPromptSubmit", "prompt": "hi", "cwd": "", "session_id": "s"}
    assert only.send(path="/prompt/t1", body=prompt)[0] == 404
    assert only.rpc("ping")["result"] == {}


def test_without_the_guide_the_listener_has_no_mcp(env: Any, tmp_path: Path) -> None:
    plain = Setup(env, tmp_path, hooks=True)
    assert not plain.bridge.bridge_endpoint(plain.ep).guide
    assert plain.send(body={"jsonrpc": "2.0", "id": 1, "method": "ping"})[0] == 404


def test_the_endpoint_flags_reach_the_launch(mcp: Setup) -> None:
    be = mcp.bridge.bridge_endpoint(mcp.ep)
    assert be.guide and be.hooks_events and be.hooks_port == mcp.port


# -- defence in depth ----------------------------------------------------------------------------
def test_an_unauthenticated_client_learns_nothing_about_the_paths(mcp: Setup) -> None:
    for path in ("/mcp/t1", "/prompt/t1", "/nothing", "/mcpx"):
        assert mcp.send(path=path, body={"id": 1}, token=None)[0] == 401, path
        assert mcp.send(path=path, body={"id": 1}, token="wrong")[0] == 401, path


def test_the_host_header_must_name_this_listener(mcp: Setup) -> None:
    ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
    good = [f"127.0.0.1:{mcp.port}", f"localhost:{mcp.port}", f"[::1]:{mcp.port}"]
    for host in good:
        assert mcp.send(body=ping, headers={"Host": host})[0] == 200, host
    for host in ("evil.example", f"evil.example:{mcp.port}", "127.0.0.1:1", "127.0.0.1"):
        assert mcp.send(body=ping, headers={"Host": host})[0] == 403, host
    prompt = {"hook_event_name": "UserPromptSubmit", "prompt": "hi", "cwd": "", "session_id": "s"}
    assert mcp.send(path="/prompt/t1", body=prompt, headers={"Host": "evil.example"})[0] == 403


def test_an_oversized_guide_is_refused(mcp: Setup) -> None:
    big = {"summary": "s", "notes": [{"path": "src/app.py", "start": 1, "text": "x" * 3900}] * 60}
    r = mcp.call(big)
    assert r["isError"] is True and "too large" in r["content"][0]["text"]


# -- ask the agent -------------------------------------------------------------------------------
def asked(mcp: Setup, terminal: str = "t1", qid: str = "q1a2b3c") -> Question:
    q = Question(
        qid, terminal, path_key(mcp.root), path_key(mcp.root / "src" / "app.py"),
        "src/app.py", "new", 5, 5, None, mcp.questions.now(),
    )  # fmt: skip
    mcp.questions.add(q)
    return q


def answer(mcp: Setup, arguments: object, id: int = 5) -> dict[str, Any]:
    doc = mcp.rpc("tools/call", {"name": "answer_review_question", "arguments": arguments}, id=id)
    return doc["result"]


def test_an_answer_reaches_the_store_and_the_host_with_its_terminal(mcp: Setup) -> None:
    q = asked(mcp)
    r = answer(mcp, {"question_id": q.id, "answer": "Because it retries."})
    assert r["isError"] is False
    assert r["content"] == [{"type": "text", "text": f"Answer received for question {q.id}."}]
    assert wait(lambda: len(mcp.host.answered) == 1)
    got = mcp.host.answered[0]
    assert (got.id, got.terminal, got.answer) == (q.id, "t1", "Because it retries.")
    assert mcp.questions.questions()[0].answer == "Because it retries."
    assert mcp.store.guides() == []  # the guide's store is not touched


def test_an_unknown_question_is_a_tool_error_the_model_can_read(mcp: Setup) -> None:
    r = answer(mcp, {"question_id": "qffffff", "answer": "x"})
    assert r["isError"] is True and "Unknown or expired" in r["content"][0]["text"]
    bad = answer(mcp, {"question_id": "q1", "answer": "x", "path": "../../etc/passwd", "start": 1})
    assert bad["isError"] is True and "outside the project" in bad["content"][0]["text"]
    assert mcp.host.answered == []


def test_the_terminal_of_the_path_decides_who_answered(mcp: Setup) -> None:
    mcp.ep.targets.add("t2")
    q = asked(mcp, terminal="t2", qid="qaaaaaa")
    assert answer(mcp, {"question_id": q.id, "answer": "x"})["isError"] is True  # path /mcp/t1
    status, _h, doc = mcp.send(
        path="/mcp/t2",
        body={
            "jsonrpc": "2.0",
            "id": 6,
            "method": "tools/call",
            "params": {
                "name": "answer_review_question",
                "arguments": {"question_id": q.id, "answer": "x"},
            },
        },
    )
    assert status == 200 and doc["result"]["isError"] is False
    assert wait(lambda: len(mcp.host.answered) == 1)


def test_the_ask_tool_follows_the_setting_and_the_token(mcp: Setup) -> None:
    q = asked(mcp)
    msg = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {
            "name": "answer_review_question",
            "arguments": {"question_id": q.id, "answer": "x"},
        },
    }
    assert mcp.send(body=msg, token="wrong")[0] == 401
    mcp.on = False
    assert mcp.send(body=msg)[0] == 404
    assert mcp.questions.questions()[0].answer is None


# -- review threads -----------------------------------------------------------------------------
def a_thread(mcp: Setup, terminal: str = "t1", tid: str = "tabc00001") -> T.Thread:
    th = T.make_thread(
        tid, "comment", "src/app.py", T.Scope("file"), "new", 5, ["l5"],
        T.Message("m00001", "user", 1_700_000_000, "why?"),
    )  # fmt: skip
    mcp.threads.create(mcp.root, th)
    mcp.threads.arm(tid, terminal)
    return th


def reply(mcp: Setup, arguments: object, name: str = "reply_review_thread") -> dict[str, Any]:
    return mcp.rpc("tools/call", {"name": name, "arguments": arguments}, id=7)["result"]


def test_a_reply_reaches_the_thread_and_the_host(mcp: Setup) -> None:
    th = a_thread(mcp)
    r = reply(
        mcp, {"thread_id": th.id, "text": "Because it retries.", "path": "src/app.py", "start": 7}
    )
    assert r["isError"] is False
    assert r["content"] == [{"type": "text", "text": f"Reply added to thread {th.id}."}]
    assert wait(lambda: len(mcp.host.replied) == 1)
    got = mcp.threads.get(th.id)
    assert got is not None and got.messages[-1].author == "agent"
    assert got.messages[-1].about == ("src/app.py", 7, 7)
    assert mcp.host.replied[0].id == th.id


def test_three_replies_then_a_readable_refusal(mcp: Setup) -> None:
    th = a_thread(mcp)
    for _ in range(3):
        assert reply(mcp, {"thread_id": th.id, "text": "x"})["isError"] is False
    r = reply(mcp, {"thread_id": th.id, "text": "x"})
    assert r["isError"] is True and "reply in the terminal instead" in r["content"][0]["text"]


def test_foreign_terminal_resolved_and_bad_arguments(mcp: Setup) -> None:
    mcp.ep.targets.add("t2")
    th = a_thread(mcp, terminal="t2")
    assert reply(mcp, {"thread_id": th.id, "text": "x"})["isError"] is True  # path /mcp/t1
    bad = reply(mcp, {"thread_id": th.id, "text": "x", "path": "../../etc/passwd", "start": 1})
    assert bad["isError"] is True and "outside the project" in bad["content"][0]["text"]
    assert reply(mcp, {"thread_id": "tnone0001", "text": "x"})["isError"] is True
    assert mcp.host.replied == []


def test_answer_review_question_also_answers_a_thread(mcp: Setup) -> None:
    th = a_thread(mcp, tid="q5a5a5a")
    r = reply(mcp, {"question_id": th.id, "answer": "Because."}, name="answer_review_question")
    assert r["isError"] is False and "Reply added to thread q5a5a5a" in r["content"][0]["text"]
    got = mcp.threads.get(th.id)
    assert got is not None and got.messages[-1].text == "Because."


def test_the_thread_tool_follows_the_setting_and_the_token(mcp: Setup) -> None:
    th = a_thread(mcp)
    msg = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "reply_review_thread", "arguments": {"thread_id": th.id, "text": "x"}},
    }
    assert mcp.send(body=msg, token="wrong")[0] == 401
    mcp.on = False
    assert mcp.send(body=msg)[0] == 404
    got = mcp.threads.get(th.id)
    assert got is not None and len(got.messages) == 1
