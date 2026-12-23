"""The bridge server against a fake Claude Code client (no wx): handshake and auth, MCP
initialize / tools/list / tools/call routed to the host with mapped paths, blocking calls,
notifications, lock files, endpoints per environment (a WSL target with a fake distro)."""

from __future__ import annotations

import json
import os
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from tests.fake_claude import FakeClaude, ThreadDispatcher, json_of, text_of

from untitled3000.core.async_bridge import AsyncRuntime
from untitled3000.core.claude_target import ClaudeTarget, make_target
from untitled3000.core.paths import PathMapper
from untitled3000.platform import IS_WINDOWS
from untitled3000.services.claude_bridge import lockfile
from untitled3000.services.claude_bridge import protocol as P
from untitled3000.services.claude_bridge import server as S
from untitled3000.services.claude_bridge.placement import DefaultPlacer, Placement
from untitled3000.services.claude_bridge.server import Bridge, ClientInfo, ToolCall


class Host:
    """A BridgeHost answering from a script: ``answers[name]`` = result, ToolError, or
    ``"hold"`` (keep the reply for the test)."""

    def __init__(self) -> None:
        self.calls: list[ToolCall] = []
        self.held: list[Any] = []
        self.answers: dict[str, Any] = {}
        self.changes = 0
        self.gone: list[ClientInfo] = []
        self.event = threading.Event()

    def call_tool(self, bridge: Bridge, call: ToolCall, reply: Any) -> None:
        self.calls.append(call)
        a = self.answers.get(call.name, P.text_result("ok"))
        if a == "hold":
            self.held.append(reply)
        else:
            reply(a)

    def clients_changed(self, bridge: Bridge) -> None:
        self.changes += 1
        self.event.set()

    def client_gone(self, bridge: Bridge, client: ClientInfo) -> None:
        self.gone.append(client)


@pytest.fixture
def env(tmp_path: Path) -> Iterator[tuple[AsyncRuntime, ThreadDispatcher, Host]]:
    rt = AsyncRuntime("test-bridge").start()
    disp = ThreadDispatcher()
    host = Host()
    yield rt, disp, host
    rt.shutdown()
    disp.close()


def wait(cond: Any, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return True
        time.sleep(0.01)
    return cond()


def local_target(tmp_path: Path, tid: str = "t1") -> ClaudeTarget:
    root = tmp_path / "proj"
    root.mkdir(exist_ok=True)
    return make_target(root, tid)


def start(
    env: Any, tmp_path: Path, target: ClaudeTarget | None = None, **kw: Any
) -> tuple[Bridge, S.Endpoint]:
    rt, disp, host = env
    target = target or local_target(tmp_path)
    bridge = Bridge(rt, disp, host, project_root=target.project_root, editor_pid=os.getpid(), **kw)
    placement = DefaultPlacer(home=tmp_path / "home", environ={}).place_now(target)
    assert placement is not None
    ep = disp.run(lambda: bridge.open_endpoint(placement, target))
    assert wait(ep.lock_path.exists)
    return bridge, ep


def test_handshake_lock_file_and_tools_list(env: Any, tmp_path: Path) -> None:
    bridge, ep = start(env, tmp_path)
    assert ep.lock_path == tmp_path / "home" / ".claude" / "ide" / f"{ep.port}.lock"
    lock = json.loads(ep.lock_path.read_text(encoding="utf-8"))
    assert lock == {
        "pid": os.getpid(),
        "workspaceFolders": [str(tmp_path / "proj")],
        "ideName": "Untitled 3000",
        "transport": "ws",
        "authToken": bridge.token,
    }
    assert len(bridge.token) == 32 and int(bridge.token, 16) >= 0
    if not IS_WINDOWS:
        assert ep.lock_path.stat().st_mode & 0o777 == 0o600
    c = FakeClaude()
    try:
        c.connect(ep.port, bridge.token)
        r = c.initialize()
        assert r["result"]["serverInfo"]["name"] == "untitled3000"
        assert r["result"]["protocolVersion"] == "2025-11-25"
        assert c.ws.subprotocol == "mcp"
        tools = c.rpc("tools/list")["result"]["tools"]
        assert "openDiff" in [t["name"] for t in tools]
        assert c.rpc("prompts/list")["result"] == {"prompts": []}
        assert c.rpc("ping")["result"] == {}
        assert c.rpc("nope")["error"]["code"] == P.METHOD_NOT_FOUND
        assert wait(lambda: any(x.pid == 4242 and x.initialized for x in bridge.clients()))
        (info,) = bridge.clients()
        assert (info.name, info.version) == ("claude-code", "2.1.332")
    finally:
        c.close()
    assert wait(lambda: not bridge.clients())
    env[1].run(bridge.stop).result(5)
    assert not ep.lock_path.exists()


@pytest.mark.parametrize("token", [None, "0" * 32, ""])
def test_wrong_or_missing_token_is_refused(env: Any, tmp_path: Path, token: str | None) -> None:
    from websockets.exceptions import InvalidStatus

    bridge, ep = start(env, tmp_path)
    c = FakeClaude()
    try:
        with pytest.raises(InvalidStatus) as e:
            c.connect(ep.port, token)
        assert e.value.response.status_code == 401
    finally:
        c.close()
    assert not bridge.clients()
    env[1].run(bridge.stop).result(5)


def test_client_without_subprotocol_is_accepted(env: Any, tmp_path: Path) -> None:
    bridge, ep = start(env, tmp_path)
    c = FakeClaude()
    try:
        c.connect(ep.port, bridge.token, subprotocol=None)
        assert c.initialize()["result"]["serverInfo"]["name"] == "untitled3000"
    finally:
        c.close()
    env[1].run(bridge.stop).result(5)


def test_lock_file_is_recreated_when_deleted(
    env: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(S, "LOCK_CHECK", 0.05)
    bridge, ep = start(env, tmp_path)
    assert wait(lambda: ep.keeper is not None)
    ep.lock_path.unlink()  # what a claude that thinks the lock is stale does
    assert wait(ep.lock_path.exists)
    assert json.loads(ep.lock_path.read_text(encoding="utf-8"))["authToken"] == bridge.token
    env[1].run(bridge.stop).result(5)
    time.sleep(0.2)
    assert not ep.lock_path.exists()


def test_tool_calls_reach_the_host_with_mapped_paths(env: Any, tmp_path: Path) -> None:
    _rt, disp, host = env
    bridge, ep = start(env, tmp_path)
    host.answers["checkDocumentDirty"] = P.json_result({"success": True, "isDirty": False})
    host.answers["saveDocument"] = P.ToolError("disk full", data="x")
    c = FakeClaude()
    try:
        c.connect(ep.port, bridge.token)
        c.initialize()
        r = c.call("checkDocumentDirty", {"filePath": "a/b.py"})
        assert json_of(r) == {"success": True, "isDirty": False}
        call = host.calls[-1]
        assert call.client.endpoint == ("windows" if IS_WINDOWS else "posix")
        assert call.host_path(call.arguments["filePath"]) == tmp_path / "proj" / "a" / "b.py"
        assert call.host_path(P.file_uri(str(tmp_path / "x.py"))) == tmp_path / "x.py"
        err = c.call("saveDocument", {"filePath": "/x"})["error"]
        assert err == {"code": P.TOOL_ERROR, "message": "disk full", "data": "x"}
        bad = c.call("openFile", {})["error"]
        assert bad["code"] == P.INVALID_PARAMS
        assert c.call("executeCode", {"code": "1"})["error"]["code"] == P.METHOD_NOT_FOUND
        c.send_raw("{oops")
        assert wait(
            lambda: any(m.get("error", {}).get("code") == P.PARSE_ERROR for m in c.received)
        )
    finally:
        c.close()
    disp.run(bridge.stop).result(5)


def test_blocking_call_waits_and_others_still_answer(env: Any, tmp_path: Path) -> None:
    _rt, disp, host = env
    bridge, ep = start(env, tmp_path)
    host.answers["openDiff"] = "hold"
    c = FakeClaude()
    try:
        c.connect(ep.port, bridge.token)
        c.initialize()
        args = {
            "old_file_path": "/a",
            "new_file_path": "/a",
            "new_file_contents": "x",
            "tab_name": "t",
        }
        pending = c.call_async("openDiff", args)
        assert wait(lambda: host.held)
        # the diff waits for the user; another call on the same connection is answered
        assert text_of(c.call("getOpenEditors")) == "ok"
        assert not pending.done()
        host.held[0](P.diff_saved("x"))
        assert text_of(pending.result(5), 1) == "x"
    finally:
        c.close()
    disp.run(bridge.stop).result(5)


def test_non_blocking_call_times_out(env: Any, tmp_path: Path, monkeypatch: Any) -> None:
    _rt, disp, host = env
    monkeypatch.setattr(S, "TOOL_TIMEOUT", 0.2)
    bridge, ep = start(env, tmp_path)
    host.answers["getOpenEditors"] = "hold"
    c = FakeClaude()
    try:
        c.connect(ep.port, bridge.token)
        c.initialize()
        err = c.call("getOpenEditors")["error"]
        assert "did not answer" in err["message"]
    finally:
        c.close()
    disp.run(bridge.stop).result(5)


def test_disconnect_cancels_and_reports(env: Any, tmp_path: Path) -> None:
    _rt, disp, host = env
    bridge, ep = start(env, tmp_path)
    host.answers["openDiff"] = "hold"
    c = FakeClaude()
    c.connect(ep.port, bridge.token)
    c.initialize()
    c.call_async(
        "openDiff",
        {"old_file_path": "/a", "new_file_path": "/a", "new_file_contents": "", "tab_name": "t"},
    )
    assert wait(lambda: host.held)
    c.close()
    assert wait(lambda: host.gone)
    assert host.gone[0].name == "claude-code"
    host.held[0](P.diff_rejected("t"))  # a late reply is harmless
    disp.run(bridge.stop).result(5)


def test_broadcast_reaches_initialized_clients(env: Any, tmp_path: Path) -> None:
    _rt, disp, _host = env
    bridge, ep = start(env, tmp_path)
    a, b = FakeClaude(), FakeClaude()
    try:
        a.connect(ep.port, bridge.token)
        a.initialize()
        b.connect(ep.port, bridge.token)
        b.initialize()
        assert wait(lambda: len([c for c in bridge.clients() if c.initialized]) == 2)
        disp.run(
            lambda: bridge.broadcast(
                lambda e: P.at_mentioned(e.mapper.to_target(tmp_path / "proj" / "x.py"), 1, 2)
            )
        )
        for c in (a, b):
            m = c.next_notification("at_mentioned")
            assert m["params"] == {
                "filePath": str(tmp_path / "proj" / "x.py"),
                "lineStart": 1,
                "lineEnd": 2,
            }
    finally:
        a.close()
        b.close()
    disp.run(bridge.stop).result(5)


def test_release_closes_the_unused_endpoint_and_its_lock(env: Any, tmp_path: Path) -> None:
    _rt, disp, _host = env
    t1 = local_target(tmp_path, "t1")
    bridge, ep = start(env, tmp_path, t1)
    t2 = make_target(t1.project_root, "t2")
    placement = DefaultPlacer(home=tmp_path / "home", environ={}).place_now(t2)
    assert placement is not None
    assert disp.run(lambda: bridge.open_endpoint(placement, t2)) is ep  # shared
    assert disp.run(lambda: bridge.release("t1")) == []
    assert ep.lock_path.exists()
    assert disp.run(lambda: bridge.release("t2")) == [ep.key]
    assert wait(lambda: not ep.lock_path.exists())
    assert not bridge.endpoints


def test_same_port_on_restart_when_free(env: Any, tmp_path: Path) -> None:
    rt, disp, host = env
    bridge, ep = start(env, tmp_path)
    port = ep.port
    disp.run(bridge.stop).result(5)
    fresh = Bridge(rt, disp, host, project_root=tmp_path / "proj", editor_pid=1, token=bridge.token)
    target = local_target(tmp_path)
    placement = DefaultPlacer(home=tmp_path / "home", environ={}).place_now(target)
    assert placement is not None
    ep2 = disp.run(lambda: fresh.open_endpoint(placement, target, port=port))
    assert ep2.port == port
    disp.run(fresh.stop).result(5)


@pytest.mark.skipif(not IS_WINDOWS, reason="WSL: \\\\wsl.localhost paths exist on Windows only")
def test_wsl_endpoint_maps_paths_and_writes_linux_folders(env: Any, tmp_path: Path) -> None:
    rt, disp, host = env
    root = "\\\\wsl.localhost\\FakeDistro\\home\\me\\proj"
    target = make_target(root, "w1", is_windows=True)
    # what the WSL probe would find: mirrored networking, $HOME=/home/me (lock dir faked)
    placement = Placement(
        "wsl:FakeDistro",
        "127.0.0.1",
        "127.0.0.1",
        tmp_path / "distro-ide",
        target.mapper,
        lock_extra={"note": "test"},
    )
    bridge = Bridge(rt, disp, host, project_root=target.project_root, editor_pid=99)
    ep = disp.run(lambda: bridge.open_endpoint(placement, target))
    assert wait(ep.lock_path.exists)
    lock = json.loads(ep.lock_path.read_text(encoding="utf-8"))
    assert lock["workspaceFolders"] == ["/home/me/proj"]
    assert lock["note"] == "test"
    assert lock["runningInWindows"] is True  # claude in WSL keeps a lock with a Windows pid
    assert ep.cwd == "/home/me/proj"
    c = FakeClaude()
    try:
        c.connect(ep.port, bridge.token)
        c.initialize()
        c.call("checkDocumentDirty", {"filePath": "/home/me/proj/src/a.py"})
        call = host.calls[-1]
        host_path = call.host_path("/home/me/proj/src/a.py")
        assert str(host_path) == "\\\\wsl.localhost\\FakeDistro\\home\\me\\proj\\src\\a.py"
        assert call.host_path("src/b.py").name == "b.py"
        assert call.host_path("/mnt/c/Work/x.py") == Path("C:\\Work\\x.py")
        assert call.target_path(host_path) == "/home/me/proj/src/a.py"
    finally:
        c.close()
    disp.run(bridge.stop).result(5)


def test_never_listens_on_all_interfaces(env: Any, tmp_path: Path) -> None:
    rt, disp, host = env
    target = local_target(tmp_path)
    bridge = Bridge(rt, disp, host, project_root=target.project_root, editor_pid=1)
    bad = Placement("posix", "0.0.0.0", "0.0.0.0", tmp_path, PathMapper())
    with pytest.raises(ValueError):
        disp.run(lambda: bridge.open_endpoint(bad, target))


def test_stale_own_locks_are_removed(env: Any, tmp_path: Path) -> None:
    d = tmp_path / "home" / ".claude" / "ide"
    d.mkdir(parents=True)
    (d / "1.lock").write_text(json.dumps({"pid": 999999, "ideName": "Untitled 3000"}))
    (d / "2.lock").write_text(json.dumps({"pid": 999999, "ideName": "Visual Studio Code"}))
    (d / "3.lock").write_text(json.dumps({"pid": os.getpid(), "ideName": "Untitled 3000"}))
    rt, disp, host = env
    target = local_target(tmp_path)
    bridge = Bridge(
        rt,
        disp,
        host,
        project_root=target.project_root,
        editor_pid=os.getpid(),
        alive=lambda pid: pid == os.getpid(),
    )
    placement = DefaultPlacer(home=tmp_path / "home", environ={}).place_now(target)
    assert placement is not None
    ep = disp.run(lambda: bridge.open_endpoint(placement, target))
    assert wait(lambda: not (d / "1.lock").exists())
    assert (d / "2.lock").exists() and (d / "3.lock").exists() and ep.lock_path.exists()
    disp.run(bridge.stop).result(5)


def test_lock_file_helpers(tmp_path: Path) -> None:
    p = tmp_path / "a" / "b" / "5.lock"
    lockfile.write_lock(p, '{"x": 1}')
    assert lockfile.read_lock(p) == {"x": 1}
    lockfile.write_lock(p, '{"x": 2}')  # replaced atomically
    assert lockfile.read_lock(p) == {"x": 2}
    assert not [x for x in p.parent.iterdir() if x.name.endswith(".tmp")]
    assert lockfile.remove_lock(p) and not lockfile.remove_lock(p)
    lockfile.track(p)
    lockfile.write_lock(p, "{}")
    lockfile._remove_all()  # what atexit runs
    assert not p.exists()


def test_read_lock_ignores_hostile_content(tmp_path: Path) -> None:
    p = tmp_path / "7.lock"
    p.write_text("[" * 200_000, encoding="utf-8")
    assert lockfile.read_lock(p) is None
    p.write_text("9" * 5000, encoding="utf-8")
    assert lockfile.read_lock(p) is None
