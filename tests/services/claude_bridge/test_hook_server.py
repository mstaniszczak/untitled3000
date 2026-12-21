"""The Claude Code hook listener on real loopback sockets (no wx): POST to the fixed paths
with the bearer token, empty answers only, the caps (header, body, read time), and the
bridge's hook endpoint routing events to its host with the project and the terminal."""

from __future__ import annotations

import asyncio
import json
import os
import socket
import threading
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest
from tests.services.claude_bridge.test_bridge_server import Host, env, local_target, wait

from untitled3000.core.claude_hooks import HookEvent, hooks_settings
from untitled3000.services.claude_bridge import hook_server as HS
from untitled3000.services.claude_bridge.hook_server import HookServer
from untitled3000.services.claude_bridge.placement import DefaultPlacer
from untitled3000.services.claude_bridge.server import Bridge

__all__ = ["env"]  # the fixture

TOKEN = "ab" * 16
PROMPT = {"hook_event_name": "UserPromptSubmit", "prompt": "hi", "cwd": "", "session_id": "s"}
STOP = {"hook_event_name": "Stop", "cwd": "", "session_id": "s", "stop_hook_active": False}


def request(
    path: str = "/prompt",
    body: bytes | None = None,
    *,
    method: str = "POST",
    token: str | None = TOKEN,
    headers: str = "",
) -> bytes:
    body = json.dumps(PROMPT).encode() if body is None else body
    auth = f"Authorization: Bearer {token}\r\n" if token is not None else ""
    return (
        f"{method} {path} HTTP/1.1\r\nContent-Type: application/json\r\n{auth}"
        f"Content-Length: {len(body)}\r\n{headers}\r\n"
    ).encode() + body


async def exchange(port: int, data: bytes, *, then: bytes = b"") -> bytes:
    r, w = await asyncio.open_connection("127.0.0.1", port)
    w.write(data)
    await w.drain()
    if then:
        await asyncio.sleep(0.05)
        w.write(then)
    answer = await asyncio.wait_for(r.read(), 10)
    w.close()
    return answer


def serve(
    test: Callable[[int, list[HookEvent]], Awaitable[None]],
    handle: Callable[[HookEvent], Awaitable[None]] | None = None,
) -> list[HookEvent]:
    events: list[HookEvent] = []

    async def record(ev: HookEvent) -> None:
        events.append(ev)
        if handle is not None:
            await handle(ev)

    async def main() -> None:
        sock = socket.create_server(("127.0.0.1", 0))
        sock.setblocking(False)
        server = HookServer(sock, TOKEN, record)
        await server.start()
        try:
            await test(server.port, events)
        finally:
            await server.close()

    asyncio.run(main())
    return events


def status(answer: bytes) -> int:
    return int(answer.split(b" ", 2)[1])


def test_a_hook_request_is_handled_and_answered_empty() -> None:
    async def t(port: int, events: list[HookEvent]) -> None:
        answer = await exchange(port, request())
        assert answer.startswith(b"HTTP/1.1 200 OK\r\n")
        assert answer.endswith(b"\r\n\r\n") and b"Content-Length: 0" in answer  # no body
        assert events == [HookEvent("prompt", session_id="s", prompt="hi")]
        answer = await exchange(port, request("/stop", json.dumps(STOP).encode()))
        assert status(answer) == 200 and events[-1].kind == "stop"

    assert len(serve(t)) == 2


@pytest.mark.parametrize(
    ("data", "code"),
    [
        (request(token="0" * 32), 401),
        (request(token=None), 401),
        (request(token=TOKEN.upper()), 401),
        (request("/other"), 404),
        (request(method="GET", body=b""), 405),
        (request(method="PUT"), 405),
        (b"POST /prompt HTTP/1.1\r\nAuthorization: Bearer " + TOKEN.encode() + b"\r\n\r\n", 411),
        (b"garbage\r\n\r\n", 400),
        (b"POST /prompt HTTP/1.1\r\nbroken header\r\n\r\n", 400),
    ],
)
def test_refused_requests_never_reach_the_handler(data: bytes, code: int) -> None:
    async def t(port: int, events: list[HookEvent]) -> None:
        assert status(await exchange(port, data)) == code

    assert serve(t) == []


def test_a_client_refused_while_it_still_sends_its_body_gets_the_answer() -> None:
    # refused on the header while most of the body is still unread (the listener stops
    # reading past a few header sizes): a socket closed with unread bytes is reset (at once
    # on Windows) and the client lost its 401 — a flake on CI with a small body
    data = request(body=b"x" * 600_000, token="0" * 32)

    async def t(port: int, events: list[HookEvent]) -> None:
        r, w = await asyncio.open_connection("127.0.0.1", port)
        w.write(data)
        answer = await asyncio.wait_for(r.read(), 10)
        w.close()
        assert status(answer) == 401

    assert serve(t) == []


def test_unauthenticated_connections_do_not_hold_the_slots_of_a_real_hook() -> None:
    # a client without the token is answered 401 and drained only briefly, and while it
    # lingers it holds no connection slot: 3 x MAX_CONNECTIONS of them (kept open, still
    # sending) neither fill the limit nor delay the authenticated hook
    async def t(port: int, events: list[HookEvent]) -> None:
        held: list[asyncio.StreamWriter] = []
        for _ in range(3 * HS.MAX_CONNECTIONS):
            r, w = await asyncio.open_connection("127.0.0.1", port)
            w.write(request(body=b"x" * 1000, token="0" * 32)[:-900])  # the body unfinished
            await w.drain()
            assert status(await asyncio.wait_for(r.read(64), 5)) == 401
            held.append(w)
        began = asyncio.get_running_loop().time()
        answer = await exchange(port, request())
        took = asyncio.get_running_loop().time() - began
        assert status(answer) == 200
        assert took < HS.LINGER_S
        for w in held:
            w.close()

    assert len(serve(t)) == 1


def test_oversize_body_and_header_are_refused_before_reading_them() -> None:
    async def t(port: int, events: list[HookEvent]) -> None:
        big = request(headers=f"X-Pad: {'x' * 10}\r\n").replace(
            b"Content-Length: ", b"Content-Length: 9" + b"0" * 7 + b"\r\nX-Old: "
        )
        assert status(await exchange(port, big)) == 413
        huge_header = request(headers=f"X-Pad: {'x' * (HS.MAX_HEADER + 10)}\r\n")
        assert status(await exchange(port, huge_header)) == 413

    assert serve(t) == []


def test_a_long_prompt_up_to_the_cap_is_accepted() -> None:
    long = "x" * (HS.MAX_BODY - 200)

    async def t(port: int, events: list[HookEvent]) -> None:
        body = json.dumps({**PROMPT, "prompt": long}).encode()
        assert len(body) <= HS.MAX_BODY
        assert status(await exchange(port, request(body=body))) == 200

    assert serve(t)[0].prompt == long


def test_chunked_body_and_a_bad_payload() -> None:
    async def t(port: int, events: list[HookEvent]) -> None:
        body = json.dumps(PROMPT).encode()
        chunked = (
            b"POST /prompt HTTP/1.1\r\nAuthorization: Bearer " + TOKEN.encode() + b"\r\n"
            b"Transfer-Encoding: chunked\r\n\r\n"
            + f"{len(body[:5]):x}\r\n".encode()
            + body[:5]
            + b"\r\n"
            + f"{len(body[5:]):x}\r\n".encode()
            + body[5:]
            + b"\r\n0\r\n\r\n"
        )
        assert status(await exchange(port, chunked)) == 200
        # a body it cannot use: 200 all the same (never disturb Claude Code), not handled
        assert status(await exchange(port, request(body=b"{nope"))) == 200

    assert len(serve(t)) == 1


def test_a_slow_client_is_dropped_and_others_are_served(monkeypatch: Any) -> None:
    monkeypatch.setattr(HS, "READ_TIMEOUT_S", 0.3)

    async def t(port: int, events: list[HookEvent]) -> None:
        r, w = await asyncio.open_connection("127.0.0.1", port)
        w.write(request()[:20])  # never completes its request
        await w.drain()
        assert status(await exchange(port, request())) == 200  # not blocked by it
        assert await asyncio.wait_for(r.read(), 5) == b""  # closed without an answer
        w.close()

    assert len(serve(t)) == 1


def test_a_failing_handler_still_answers() -> None:
    async def boom(_ev: HookEvent) -> None:
        raise RuntimeError("x")

    async def t(port: int, events: list[HookEvent]) -> None:
        assert status(await exchange(port, request())) == 200
        assert status(await exchange(port, request())) == 200

    assert len(serve(t, boom)) == 2


# == the bridge's hook endpoint ===================================================================
class HookHost(Host):
    def __init__(self) -> None:
        super().__init__()
        self.hooks: list[tuple[str, Path, HookEvent, Any]] = []
        self.hold = False

    def hook_event(self, bridge: Bridge, tid: str, root: Path, ev: HookEvent, done: Any) -> None:
        self.hooks.append((tid, root, ev, done))
        if not self.hold:
            done()


def post(port: int, data: bytes, timeout: float = 10) -> tuple[int, float]:
    import time

    t0 = time.monotonic()
    with socket.create_connection(("127.0.0.1", port), timeout=timeout) as s:
        s.sendall(data)
        out = b""
        while chunk := s.recv(4096):
            out += chunk
    return status(out), time.monotonic() - t0


def test_bridge_routes_hook_events_and_holds_a_prompt_until_done(env: Any, tmp_path: Path) -> None:
    rt, disp, _host = env
    host = HookHost()
    target = local_target(tmp_path)
    bridge = Bridge(rt, disp, host, project_root=target.project_root, editor_pid=os.getpid())
    placement = DefaultPlacer(home=tmp_path / "home", environ={}).place_now(target)
    assert placement is not None
    ep = disp.run(lambda: bridge.open_endpoint(placement, target, hooks=True))
    be = bridge.bridge_endpoint(ep)
    assert be.hooks_port and be.hooks_port != be.port and be.hooks_token == bridge.hooks_token
    assert be.hooks_token != bridge.token
    assert wait(ep.lock_path.exists)
    port, tok = be.hooks_port, bridge.hooks_token
    url = hooks_settings("127.0.0.1", port)["hooks"]["UserPromptSubmit"][0]["hooks"][0]["url"]
    assert url == f"http://127.0.0.1:{port}/prompt"
    prompt = {**PROMPT, "cwd": str(target.project_root / "sub")}

    # the answer waits for done()
    host.hold = True
    result: list[tuple[int, float]] = []
    th = threading.Thread(
        target=lambda: result.append(
            post(port, request(body=json.dumps(prompt).encode(), token=tok))
        )
    )
    th.start()
    assert wait(lambda: len(host.hooks) == 1)
    tid, root, ev, done = host.hooks[0]
    assert (tid, root, ev.prompt) == ("t1", target.project_root, "hi")
    assert not result  # still waiting
    done()
    th.join(5)
    assert result and result[0][0] == 200

    # a stop is answered at once; a prompt not done within the cap is answered anyway
    stop = json.dumps({**STOP, "cwd": str(target.project_root)}).encode()
    assert post(port, request("/stop", stop, token=tok))[0] == 200
    bridge.hook_answer_cap = 0.3
    code, took = post(port, request(body=json.dumps(prompt).encode(), token=tok))
    assert code == 200 and took < 5
    assert [h[2].kind for h in host.hooks] == ["prompt", "stop", "prompt"]

    # a cwd outside the project: answered, not delivered
    other = json.dumps({**PROMPT, "cwd": str(tmp_path / "elsewhere")}).encode()
    assert post(port, request(body=other, token=tok))[0] == 200
    assert len(host.hooks) == 3
    assert post(port, request(token=bridge.token))[0] == 401  # never the WebSocket token

    disp.run(lambda: bridge.stop()).result(10)
    with pytest.raises(OSError):
        post(port, request(token=tok), timeout=2)


def test_a_hook_counts_for_the_terminal_its_path_names(env: Any, tmp_path: Path) -> None:
    """Two Claude Code terminals of a project share the listener: the path says which of
    them sent a hook (it was always taken for the first one)."""
    rt, disp, _host = env
    host = HookHost()
    first, second = local_target(tmp_path, "t1"), local_target(tmp_path, "t2")
    bridge = Bridge(rt, disp, host, project_root=first.project_root, editor_pid=os.getpid())
    placement = DefaultPlacer(home=tmp_path / "home", environ={}).place_now(first)
    assert placement is not None
    ep = disp.run(lambda: bridge.open_endpoint(placement, first, hooks=True))
    assert disp.run(lambda: bridge.open_endpoint(placement, second, hooks=True)) is ep
    port, tok = bridge.bridge_endpoint(ep).hooks_port, bridge.hooks_token
    assert port
    body = json.dumps({**STOP, "cwd": str(first.project_root)}).encode()

    def sent(path: str) -> str:
        n = len(host.hooks)
        assert post(port, request(path, body, token=tok))[0] == 200
        assert wait(lambda: len(host.hooks) == n + 1)
        return host.hooks[-1][0]

    url = hooks_settings("127.0.0.1", port, "t2")["hooks"]["Stop"][0]["hooks"][0]["url"]
    assert url == f"http://127.0.0.1:{port}/stop/t2"
    assert sent("/stop/t2") == "t2"
    assert sent("/stop/t1") == "t1"
    assert sent("/stop") == "t1"  # not named: the first one, as before
    assert sent("/stop/t9") == "t1"  # a terminal this endpoint does not serve
    assert post(port, request("/stop/t 2", body, token=tok))[0] in (400, 404)
    assert post(port, request("/nothing/t2", body, token=tok))[0] == 404
    disp.run(lambda: bridge.release("t1"))
    assert sent("/stop/t2") == "t2" and sent("/stop") == "t2"
    disp.run(lambda: bridge.stop()).result(10)


def test_without_hooks_no_listener_and_no_hook_fields(env: Any, tmp_path: Path) -> None:
    rt, disp, host = env
    target = local_target(tmp_path)
    bridge = Bridge(rt, disp, host, project_root=target.project_root, editor_pid=os.getpid())
    placement = DefaultPlacer(home=tmp_path / "home", environ={}).place_now(target)
    assert placement is not None
    ep = disp.run(lambda: bridge.open_endpoint(placement, target))
    be = bridge.bridge_endpoint(ep)
    assert ep.hooks is None and be.hooks_port is None and be.hooks_token == ""
    disp.run(lambda: bridge.stop()).result(10)


def _hooked_bridge(env: Any, tmp_path: Path, host: Any) -> tuple[Bridge, Any]:
    rt, disp, _host = env
    target = local_target(tmp_path)
    bridge = Bridge(rt, disp, host, project_root=target.project_root, editor_pid=os.getpid())
    placement = DefaultPlacer(home=tmp_path / "home", environ={}).place_now(target)
    assert placement is not None
    ep = disp.run(lambda: bridge.open_endpoint(placement, target, hooks=True))
    return bridge, ep


def _tool_body(name: str, root: Path, file: Path | str) -> bytes:
    return json.dumps(
        {
            "hook_event_name": name,
            "cwd": str(root),
            "session_id": "s",
            "tool_name": "Write",
            "tool_input": {"file_path": str(file), "content": "x"},
        }
    ).encode()


def test_tool_hooks_reach_the_host_with_the_editors_path(
    env: Any, tmp_path: Path, monkeypatch: Any
) -> None:
    from untitled3000.core import claude_hooks

    host = HookHost()
    bridge, ep = _hooked_bridge(env, tmp_path, host)
    assert wait(ep.lock_path.exists)
    port, tok, root = ep.hooks.port, bridge.hooks_token, bridge.project_root
    file = root / ".planning" / "notes.md"

    # before the write: the answer waits for done() (the editor reads the file first)
    host.hold = True
    result: list[tuple[int, float]] = []
    th = threading.Thread(
        target=lambda: result.append(
            post(port, request("/pre-tool", _tool_body("PreToolUse", root, file), token=tok))
        )
    )
    th.start()
    assert wait(lambda: len(host.hooks) == 1)
    tid, got_root, ev, done = host.hooks[0]
    assert (tid, got_root, ev.kind, ev.tool) == ("t1", root, "pre_tool", "Write")
    assert Path(ev.path) == file
    assert not result  # still waiting
    done()
    th.join(5)
    assert result and result[0][0] == 200

    # ... but never long: an editor that does not answer does not hold the tool call
    monkeypatch.setitem(claude_hooks.HELD, "pre_tool", 0.3)
    code, took = post(port, request("/pre-tool", _tool_body("PreToolUse", root, file), token=tok))
    assert code == 200 and took < 3

    # after the write: answered at once; a relative path counts from the hook's cwd
    code, took = post(
        port, request("/post-tool", _tool_body("PostToolUse", root, "src/a.py"), token=tok)
    )
    assert code == 200 and took < 3
    assert wait(lambda: len(host.hooks) == 3)  # the answer does not wait for the delivery
    assert host.hooks[-1][2].kind == "post_tool"
    assert Path(host.hooks[-1][2].path) == root / "src" / "a.py"
    assert len(host.hooks) == 3

    # a file outside the project, or a call naming none: answered, not delivered
    outside = _tool_body("PreToolUse", root, tmp_path / "elsewhere" / "x.py")
    assert post(port, request("/pre-tool", outside, token=tok))[0] == 200
    nameless = json.loads(_tool_body("PostToolUse", root, "x"))
    nameless["tool_input"] = {}
    assert post(port, request("/post-tool", json.dumps(nameless).encode(), token=tok))[0] == 200
    assert len(host.hooks) == 3
    env[1].run(lambda: bridge.stop()).result(10)


def test_a_listener_that_cannot_start_closes_its_port(
    env: Any, tmp_path: Path, monkeypatch: Any
) -> None:
    async def broken(_self: Any) -> None:
        raise OSError("no")

    monkeypatch.setattr(HookServer, "start", broken)
    bridge, ep = _hooked_bridge(env, tmp_path, HookHost())
    port = ep.hooks.port  # already handed to the launch
    assert wait(lambda: ep.hooks is None)
    assert wait(ep.lock_path.exists)  # the WebSocket side is not affected
    with pytest.raises(OSError):  # refused: a fast, non-blocking hook error for Claude Code
        post(port, request(token=bridge.hooks_token), timeout=5)
    env[1].run(lambda: bridge.stop()).result(10)


def test_a_cwd_outside_the_project_is_warned_once_per_endpoint(
    env: Any, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    host = HookHost()
    bridge, ep = _hooked_bridge(env, tmp_path, host)
    assert wait(ep.lock_path.exists)
    caplog.set_level("INFO")
    other = json.dumps({**PROMPT, "cwd": str(tmp_path / "elsewhere")}).encode()
    for _ in range(3):
        assert post(ep.hooks.port, request(body=other, token=bridge.hooks_token))[0] == 200
    warned = [r for r in caplog.records if "is not in the project" in r.getMessage()]
    assert len(warned) == 1 and warned[0].levelname == "WARNING"
    assert str(tmp_path / "elsewhere") in warned[0].getMessage()
    assert str(bridge.project_root) in warned[0].getMessage()
    assert host.hooks == []
    env[1].run(lambda: bridge.stop()).result(10)
