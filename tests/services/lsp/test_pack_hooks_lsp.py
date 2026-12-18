"""A language pack's server ``start`` hook (API 1.8.0) in the LSP service: what the server
gets (command, environment, initializationOptions), refusals and failures as the server's
state, the trust the hook sees, and ``find_program`` / ``search_dirs``. Uses the fixture
pack ``tests/plugin_fixtures/hook_pack`` (its hooks are published as the host would)."""

from __future__ import annotations

import importlib.util
import json
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from lsp_helpers import Recorder, wait_until

from untitled3000.core.async_bridge import AsyncRuntime
from untitled3000.core.language_packs import ServerContribution, ToolCommand, ToolPaths
from untitled3000.core.pack_hooks import HOOKS
from untitled3000.core.pack_tools import PACK_SERVERS, PackServer
from untitled3000.core.syntax import REGISTRY, SyntaxDef
from untitled3000.services.lsp.events import ServerStateEvent
from untitled3000.services.lsp.manager import LspManager
from untitled3000.services.lsp.servers import ServerSpec, find_program, resolve_command
from untitled3000.services.lsp.uris import path_to_uri

PACK = Path(__file__).parents[2] / "plugin_fixtures" / "hook_pack"
IS_WINDOWS = sys.platform == "win32"


def _hooks_module() -> Any:
    spec = importlib.util.spec_from_file_location("hook_pack_hooks_lsp", PACK / "hooks.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def hook_pack() -> Iterator[None]:
    contribution = ServerContribution(
        name="hook_ls",
        command=ToolCommand({"default": (sys.executable, str(PACK / "server.py"))}),
        languages=("hooky",),
        trusted_only=False,
        hooks={"start": "hooks:server_start"},
    )
    paths = ToolPaths("node", sys.executable, str(PACK))
    regs = [
        REGISTRY.register(SyntaxDef("hooky", "Hooky", ("hky", "hkh")), "hook_pack"),
        PACK_SERVERS.register("hook_ls", PackServer("hook_pack", paths, contribution), "hook_pack"),
    ]
    HOOKS.publish("hook_pack", {"hooks:server_start": _hooks_module().server_start})
    yield
    HOOKS.forget("hook_pack")
    for r in regs:
        r.dispose()


def _spec(**pack_settings: Any) -> ServerSpec:
    return ServerSpec(
        name="hook_ls",
        command=(sys.executable, str(PACK / "server.py")),
        languages=("hooky",),
        hook="hooks:server_start",
        pack_settings=pack_settings,
    )


def _run(tmp_path: Path, spec: ServerSpec, *, trusted: bool = True) -> tuple[Recorder, Any]:
    rt = AsyncRuntime("hook-ls").start()
    rec = Recorder()
    m = LspManager(rt, tmp_path, [spec], rec, trusted=trusted)
    m.open(path_to_uri(tmp_path / "a.hky"), "hooky", "x\n")
    return rec, (m, rt)


def _stop(handle: Any) -> None:
    m, rt = handle
    m.stop().result(20)
    rt.shutdown()


def test_the_start_hook_shapes_the_server(hook_pack: None, tmp_path: Path) -> None:
    log = tmp_path / "seen.json"
    rec, handle = _run(tmp_path, _spec(**{"server.flag": "x1", "server.log": str(log)}))
    try:
        rec.wait(ServerStateEvent, lambda e: e.state == "running", 20)
        wait_until(log.is_file)
        seen = json.loads(log.read_text(encoding="utf-8"))
        assert seen["argv"][-2:] == ["--flag=x1", f"--log={log}"]
        assert seen["env"] == "on"
        assert seen["init"] == {"fromHook": True, "trusted": True}
        details = handle[0].describe().result(10)
        assert details[0].notes == (f"root: {tmp_path.name}",)
    finally:
        _stop(handle)


def test_a_refusal_is_the_servers_state(hook_pack: None, tmp_path: Path) -> None:
    rec, handle = _run(tmp_path, _spec(**{"server.flag": "refuse"}))
    try:
        ev = rec.wait(ServerStateEvent, lambda e: e.state == "missing", 20)
        assert ev.message == "hook_ls: hook_ls refuses: server.flag is refuse"
    finally:
        _stop(handle)


def test_an_exception_is_reported_and_the_server_not_started(
    hook_pack: None, tmp_path: Path
) -> None:
    reported: list[tuple[str, str]] = []
    HOOKS.reporter = lambda p, m, e: reported.append((p, m))
    try:
        rec, handle = _run(tmp_path, _spec(**{"server.flag": "boom"}))
        try:
            ev = rec.wait(ServerStateEvent, lambda e: e.state == "missing", 20)
            assert "the hook start of the plugin hook_pack failed: ValueError: boom" in ev.message
            assert reported == [("hook_pack", "hook start (hooks:server_start) failed")]
        finally:
            _stop(handle)
    finally:
        HOOKS.reporter = None


def test_the_hook_sees_an_untrusted_folder(hook_pack: None, tmp_path: Path) -> None:
    log = tmp_path / "seen.json"
    rec, handle = _run(tmp_path, _spec(**{"server.log": str(log)}), trusted=False)
    try:
        rec.wait(ServerStateEvent, lambda e: e.state == "running", 20)
        wait_until(log.is_file)
        assert json.loads(log.read_text(encoding="utf-8"))["init"]["trusted"] is False
    finally:
        _stop(handle)


def test_a_changed_pack_setting_restarts_a_hooked_server() -> None:
    a, b = _spec(**{"server.flag": "1"}), _spec(**{"server.flag": "2"})
    assert not a.same_process(b)
    assert a.same_process(_spec(**{"server.flag": "1"}))
    import dataclasses

    plain = dataclasses.replace(a, hook="")
    assert plain.same_process(dataclasses.replace(plain, settings={"x": 1}))
    assert not a.same_process(dataclasses.replace(a, settings={"x": 1}))


def _program(folder: Path, name: str) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    exe = folder / (f"{name}.exe" if IS_WINDOWS else name)
    exe.write_bytes(b"")
    if not IS_WINDOWS:
        exe.chmod(0o755)
    return exe


def test_search_dirs_come_last_and_not_from_an_untrusted_project(tmp_path: Path) -> None:
    none = str(tmp_path / "none")
    outside = _program(tmp_path / "toolchain" / "bin", "demo-ls")
    project = tmp_path / "proj"
    inside = _program(project / "tools", "demo-tool")
    found = resolve_command(["demo-ls"], project, search_path=none, extra_dirs=(outside.parent,))
    assert found is not None and Path(found[0]).parent == outside.parent
    args: dict[str, Any] = {"search_path": none, "extra_dirs": (inside.parent,)}
    assert resolve_command(["demo-tool"], project, trusted=False, **args) is None
    assert resolve_command(["demo-tool"], project, trusted=True, **args) is not None
    hit = find_program(
        ("nothing-here", "demo-ls"), project, trusted=False,
        extra_dirs=[str(outside.parent)], search_path=none,
    )  # fmt: skip
    assert hit is not None and Path(hit).parent == outside.parent


def test_a_plugins_request_reaches_its_server(hook_pack: None, tmp_path: Path) -> None:
    from untitled3000.core.jsonrpc import ResponseError

    _rec, handle = _run(tmp_path, _spec())
    m = handle[0]
    uri = path_to_uri(tmp_path / "a.hky")
    try:
        # clangd's shape: {"uri": …} only, nothing added by the editor
        name, result, enc = m.custom_request(
            uri,
            "textDocument/switchSourceHeader",
            {"uri": uri},
            owned=["hook_ls"],
            text_document=False,
        ).result(20)
        assert name == "hook_ls" and enc == "utf-16"
        assert result == path_to_uri(tmp_path / "a.hkh")
        _, echo, _ = m.custom_request(
            uri, "textDocument/hookyEcho", {"uri": uri}, server="hook_ls", text_document=False
        ).result(20)
        assert echo == {"uri": uri}
        _, echo, _ = m.custom_request(
            uri, "hooky/echo", {"x": 1}, server="hook_ls", position={"line": 0, "character": 1}
        ).result(20)
        assert echo == {"x": 1, "position": {"line": 0, "character": 1}}  # not textDocument/
        _, echo, _ = m.custom_request(uri, "textDocument/hookyEcho", server="hook_ls").result(20)
        assert echo == {"textDocument": {"uri": uri}}
        with pytest.raises(ResponseError) as e:
            m.custom_request(uri, "hooky/unknown", server="hook_ls").result(20)
        assert e.value.code == -32601
        with pytest.raises(LookupError, match="no language server of this plugin"):
            m.custom_request(uri, "hooky/echo", owned=["other"]).result(20)
        with pytest.raises(LookupError, match="not open"):
            m.custom_request(path_to_uri(tmp_path / "b.hky"), "hooky/echo").result(20)
        assert m.running_servers("hooky", uri) == [("hook_ls", frozenset())]
    finally:
        _stop(handle)


@pytest.mark.parametrize(
    ("method", "ok"),
    [
        ("textDocument/switchSourceHeader", True),
        ("rust-analyzer/expandMacro", True),
        ("workspace/executeCommand", True),
        ("initialize", False),
        ("shutdown", False),
        ("$/cancelRequest", False),
        ("textDocument/didOpen", False),
        ("textDocument/willSaveWaitUntil", False),
        ("workspace/didChangeConfiguration", False),
        ("", False),
    ],
)
def test_which_methods_a_plugin_may_send(method: str, ok: bool) -> None:
    from untitled3000.ui.plugins.wx_lsp import refused_method

    assert (refused_method(method) is None) is ok


def test_untrusted_a_hooks_program_inside_the_project_is_refused(
    hook_pack: None, tmp_path: Path
) -> None:
    rec, handle = _run(tmp_path, _spec(**{"server.flag": "inside"}), trusted=False)
    try:
        ev = rec.wait(ServerStateEvent, lambda e: e.state == "missing", 20)
        assert "inside the untrusted folder" in ev.message
    finally:
        _stop(handle)


def test_untrusted_path_entries_into_the_project_are_dropped(
    hook_pack: None, tmp_path: Path
) -> None:
    rec, handle = _run(tmp_path, _spec(**{"server.flag": "path"}), trusted=False)
    try:
        rec.wait(ServerStateEvent, lambda e: e.state == "running", 20)
        notes = handle[0].describe().result(10)[0].notes
        assert any("PYTHONPATH" in n and "lib" in n and "dropped" in n for n in notes)
        assert any(n.startswith("PYTHONPATH: rel dropped") for n in notes)
    finally:
        _stop(handle)


def test_confine_hook_launch(tmp_path: Path) -> None:
    import os

    from untitled3000.services.lsp.servers import confine_hook_launch

    inside, outside = str(tmp_path / "bin" / "x"), str(Path(sys.executable).parent)
    refusal, _, _ = confine_hook_launch([inside], {}, tmp_path, trusted=False)
    assert refusal is not None and "untrusted" in refusal
    assert confine_hook_launch([inside], {}, tmp_path, trusted=True)[0] is None
    assert confine_hook_launch(["clangd"], {}, tmp_path, trusted=False)[0] is None
    env = {"PATH": os.pathsep.join([inside, outside]), "LD_PRELOAD": inside, "X": inside}
    refusal, out, notes = confine_hook_launch(["clangd"], env, tmp_path, trusted=False)
    assert refusal is None and out["PATH"] == outside and out["X"] == inside
    assert "LD_PRELOAD" not in out and len(notes) == 2
    assert confine_hook_launch([inside], env, None, trusted=False) == (None, env, ())


def _encoded_spec(encoding: str, **kw: Any) -> ServerSpec:
    return ServerSpec(
        name="hook_ls",
        command=(sys.executable, str(PACK / "server.py"), f"--encoding={encoding}"),
        languages=("hooky",),
        hook="hooks:server_start",
        **kw,
    )


@pytest.mark.parametrize(("encoding", "column"), [("utf-8", 6), ("utf-16", 3), ("utf-32", 2)])
def test_a_position_reaches_the_server_in_its_encoding(
    hook_pack: None, tmp_path: Path, encoding: str, column: int
) -> None:
    rt = AsyncRuntime("hook-ls").start()
    m = LspManager(rt, tmp_path, [_encoded_spec(encoding)], Recorder(), trusted=True)
    uri = path_to_uri(tmp_path / "a.hky")
    m.open(uri, "hooky", "\u00e4\U0001f600x\n")  # 2 + 4 UTF-8 bytes before "x"
    try:
        _name, echo, enc = m.custom_request(
            uri, "hooky/echo", server="hook_ls", position={"line": 0, "character": 6}
        ).result(20)
        assert enc == encoding and echo["position"] == {"line": 0, "character": column}
    finally:
        _stop((m, rt))


def test_disabled_features_switch_requests_off(hook_pack: None, tmp_path: Path) -> None:
    spec = _encoded_spec("utf-16", disabled_features=frozenset({"switch_source_header"}))
    rt = AsyncRuntime("hook-ls").start()
    m = LspManager(rt, tmp_path, [spec], Recorder(), trusted=True)
    uri = path_to_uri(tmp_path / "a.hky")
    m.open(uri, "hooky", "x\n")
    try:
        with pytest.raises(LookupError, match="disabled_features: switch_source_header"):
            m.custom_request(uri, "textDocument/switchSourceHeader", server="hook_ls").result(20)
        assert m.custom_request(uri, "hooky/echo", server="hook_ls").result(20)[0] == "hook_ls"
        assert m.running_servers("hooky", uri) == [("hook_ls", spec.disabled_features)]
    finally:
        _stop((m, rt))


def test_the_timeout_bounds_the_whole_call(hook_pack: None, tmp_path: Path) -> None:
    rt = AsyncRuntime("hook-ls").start()
    m = LspManager(rt, tmp_path, [_encoded_spec("utf-16")], Recorder(), trusted=True)
    uri = path_to_uri(tmp_path / "a.hky")
    m.open(uri, "hooky", "x\n")
    try:
        with pytest.raises(TimeoutError):  # 0 is no time at all, not the default
            m.custom_request(uri, "hooky/echo", server="hook_ls", timeout=0).result(20)
        assert m.custom_request(uri, "hooky/echo", server="hook_ls").result(20)[0] == "hook_ls"
    finally:
        _stop((m, rt))


@pytest.mark.parametrize(
    ("method", "disabled", "off"),
    [
        ("textDocument/switchSourceHeader", {"switch_source_header"}, "switch_source_header"),
        ("textDocument/hover", {"hover"}, "hover"),
        ("completionItem/resolve", {"completion"}, "completion"),
        ("textDocument/prepareRename", {"prepare_rename"}, "prepare_rename"),
        ("rust-analyzer/expandMacro", {"rust-analyzer/expandMacro"}, "rust-analyzer/expandMacro"),
        ("textDocument/hover", {"completion"}, None),
    ],
)
def test_method_disabled(method: str, disabled: set[str], off: str | None) -> None:
    from untitled3000.services.lsp.capabilities import method_disabled

    assert method_disabled(method, disabled) == off


def test_ctx_lsp_is_gui_thread_only() -> None:
    import concurrent.futures

    from untitled3000.ui.plugins.wx_lsp import WxLsp

    lsp = WxLsp(None)  # type: ignore[arg-type]
    with concurrent.futures.ThreadPoolExecutor(1) as ex:
        for call in (
            lambda: lsp.servers(None),  # type: ignore[arg-type]
            lambda: lsp.uri(None),  # type: ignore[arg-type]
            lambda: lsp.request(None, "x/y"),  # type: ignore[arg-type]
        ):
            with pytest.raises(RuntimeError, match="GUI thread only"):
                ex.submit(call).result(5)


def test_a_server_retried_when_its_packs_hooks_come_back(hook_pack: None, tmp_path: Path) -> None:
    HOOKS.fail("hook_pack", "its activation failed")
    rec, handle = _run(tmp_path, _spec())
    try:
        rec.wait(ServerStateEvent, lambda e: e.state == "missing", 20)
        HOOKS.publish("hook_pack", {"hooks:server_start": _hooks_module().server_start})
        handle[0].retry_servers(["hook_ls"])
        rec.wait(ServerStateEvent, lambda e: e.state == "running", 20)
    finally:
        _stop(handle)


def test_a_position_needs_the_text_document() -> None:
    from untitled3000.ui.plugins.wx_lsp import WxLsp

    lsp = WxLsp(None)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="position needs text_document"):
        lsp.request(None, "x/y", position=1, text_document=False)  # type: ignore[arg-type]


def test_a_server_removed_during_its_start_hook_is_not_started(
    hook_pack: None, tmp_path: Path
) -> None:
    import dataclasses
    import threading

    entered, release = threading.Event(), threading.Event()
    real = _hooks_module().server_start

    def slow(start: Any) -> Any:
        entered.set()
        release.wait(20)
        return real(start)

    HOOKS.publish("hook_pack", {"hooks:slow": slow})
    spec = dataclasses.replace(_spec(), hook="hooks:slow")
    rec, handle = _run(tmp_path, spec)
    m, _rt = handle
    try:
        assert entered.wait(20)
        m.update_specs([])  # the pack was disabled / uninstalled meanwhile
        assert m.wait_stopped(["hook_ls"], 0.5).result(10) is False  # the hook still runs
        release.set()
        assert m.wait_stopped(["hook_ls"], 20).result(25) is True
        assert not any(
            isinstance(e, ServerStateEvent) and e.state in ("starting", "running")
            for e in rec.events
        )
    finally:
        release.set()
        _stop(handle)
