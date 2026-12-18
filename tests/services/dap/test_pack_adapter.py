"""Debug adapters of language packs (API 1.8.0): the raw configuration path, default
arguments, templates, stdio and TCP adapters started by the editor."""

from __future__ import annotations

import json
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from dap_helpers import FAKE_ADAPTER, Recorder, read_log

from untitled3000.core import jsonc
from untitled3000.core.language_packs import DebuggerContribution, ToolCommand, ToolPaths
from untitled3000.core.launch import (
    LaunchVariables,
    config_from_json,
    default_configs,
    parse_launch,
    resolve,
    starter_text,
)
from untitled3000.core.pack_tools import PACK_DEBUGGERS, PackDebugger
from untitled3000.core.syntax import REGISTRY, SyntaxDef
from untitled3000.services.dap.adapters import AdapterServer, ProjectContext, known_types
from untitled3000.services.dap.config import DebugSettings
from untitled3000.services.dap.events import StoppedEvent
from untitled3000.services.dap.manager import DebugManager
from untitled3000.services.dap.packs import PackAdapter

TCP_WRAP = Path(__file__).with_name("tcp_wrap.py")


def _register(argv: tuple[str, ...], transport: str = "stdio", **kw: Any) -> Any:
    spec = DebuggerContribution(
        type="toy",
        label="Toy",
        command=ToolCommand({"default": argv}),
        transport=transport,  # type: ignore[arg-type]
        languages=("toy",),
        **kw,
    )
    paths = ToolPaths("node", sys.executable, str(FAKE_ADAPTER.parent))
    return PACK_DEBUGGERS.register("toy", PackDebugger("toy_pack", paths, spec), "toy_pack")


@pytest.fixture
def toy_language() -> Iterator[None]:
    d = REGISTRY.register(SyntaxDef(id="toy", name="Toy", extensions=("toy",)), "toy_pack")
    yield
    d.dispose()


def test_a_pack_type_is_sent_as_written_with_default_arguments() -> None:
    d = _register(
        ("x",),
        default_arguments={"attach": {"pathMappings": {"/srv": "${workspaceFolder}"}}},
    )
    try:
        assert "toy" in known_types()
        raw = {
            "name": "Toy: attach",
            "type": "toy",
            "request": "attach",
            "port": "not a number",  # not interpreted for a pack's type
            "args": "a string",
            "build": "make",
        }
        cfg = config_from_json(raw)
        assert cfg.raw and cfg.build == "make"
        assert cfg.extra == {
            "pathMappings": {"/srv": "${workspaceFolder}"},
            "name": "Toy: attach",
            "type": "toy",
            "request": "attach",
            "port": "not a number",
            "args": "a string",
        }
        cfg = resolve(cfg, LaunchVariables(workspace_folder="/w"))
        assert cfg.extra["pathMappings"] == {"/srv": "/w"}
        assert cfg.summary() == "attach"
    finally:
        d.dispose()
    with pytest.raises(ValueError, match="unknown debugger type 'toy'"):
        config_from_json(raw, known_types=known_types())


def test_templates_for_the_active_language(toy_language: None) -> None:
    d = _register(
        ("x",),
        launch_templates=({"name": "Toy: Run", "type": "toy", "request": "launch",
                           "program": "${file}", "level": "${input:level}"},),
        inputs=({"id": "level", "description": "Level", "default": "3"},),
    )  # fmt: skip
    try:
        names = [c.name for c in default_configs(None, "toy")]
        assert names[0] == "Toy: Run" and "Python: Current File" in names  # its language first
        assert "Toy: Run" not in [c.name for c in default_configs(None, "css")]
        (tpl,) = [c for c in default_configs(None, "toy") if c.name == "Toy: Run"]
        assert tpl.inputs[0].description == "Level" and tpl.inputs[0].default == "3"
        text = starter_text(None, "toy")
        jsonc.loads(text)  # valid
        lf = parse_launch(text, source="launch.json", known_types=known_types())
        assert not lf.errors and lf.configs[0].name == "Toy: Run"
        assert "Toy: Run" not in starter_text(None, "css")
    finally:
        d.dispose()


def test_a_pack_type_keeps_cwd_and_env_for_the_build_and_the_adapter() -> None:
    d = _register(("x",))
    try:
        raw = {
            "name": "t",
            "type": "toy",
            "build": "make",
            "cwd": "${workspaceFolder}/sub",
            "env": {"A": "1", "B": None},
        }
        cfg = config_from_json(raw)
        assert cfg.cwd == "${workspaceFolder}/sub" and cfg.env == {"A": "1", "B": None}
        assert cfg.extra["cwd"] == "${workspaceFolder}/sub" and cfg.extra["env"] == raw["env"]
        done = resolve(cfg, LaunchVariables(workspace_folder="/w"))
        assert done.cwd is not None and done.cwd.replace("\\", "/").endswith("w/sub")
        assert done.extra["cwd"] == "/w/sub"  # the adapter gets what it got before
        with pytest.raises(ValueError, match="env"):
            config_from_json({**raw, "env": {"A": 1}})
        # without a build step their form is the adapter's business (lldb-dap takes a list)
        other = {k: v for k, v in raw.items() if k != "build"} | {"env": ["A=1"]}
        cfg = config_from_json(other)
        assert cfg.cwd is None and cfg.env == {} and cfg.extra["env"] == ["A=1"]
        with pytest.raises(ValueError, match="docker"):
            config_from_json({**raw, "docker": {"service": "app"}})
    finally:
        d.dispose()


def test_a_missing_adapter_program_names_the_hint(tmp_path: Path) -> None:
    d = _register(("no-such-toy-dap-xyz",), install_hint="toyup add dap")
    try:
        cfg = config_from_json({"name": "t", "type": "toy"})
        adapter = PackAdapter(PACK_DEBUGGERS.get("toy"))  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="toyup add dap"):
            adapter.prepare(cfg, DebugSettings(), ProjectContext(tmp_path, None, str(tmp_path)))
    finally:
        d.dispose()


@pytest.fixture
def toy_manager(runtime: Any, recorder: Recorder, tmp_path: Path) -> Iterator[Callable[..., Any]]:
    made: list[DebugManager] = []

    def make() -> DebugManager:
        m = DebugManager(
            runtime,
            recorder,
            settings=DebugSettings(adapter_timeout_s=10, request_timeout_s=5),
            root=tmp_path,
        )
        made.append(m)
        return m

    yield make
    for m in made:
        m.shutdown().result(15)


def _fake_cfg(tmp_path: Path) -> Path:
    path = tmp_path / "fake.json"
    path.write_text(
        json.dumps({"log": str(tmp_path / "fake.jsonl"), "stop_on_entry": True}), encoding="utf-8"
    )
    return path


@pytest.mark.parametrize("transport", ["stdio", "tcp"])
def test_a_pack_adapter_runs_a_session(
    toy_manager: Callable[..., DebugManager],
    recorder: Recorder,
    tmp_path: Path,
    transport: str,
) -> None:
    cfg_file = _fake_cfg(tmp_path)
    if transport == "tcp":
        argv = ("${python}", str(TCP_WRAP), "${port}", str(cfg_file), "0.3")
    else:
        argv = ("${python}", "${plugin_dir}/fake_adapter.py", str(cfg_file))
    d = _register(argv, transport)
    try:
        m = toy_manager()
        cfg = config_from_json(
            {"name": "Toy", "type": "toy", "program": "p.toy", "stopOnEntry": True, "x": [1]}
        )
        m.start(cfg).result(15)
        recorder.wait(StoppedEvent)
        launch = next(x for x in read_log(tmp_path / "fake.jsonl") if x.get("command") == "launch")
        args = launch["arguments"]
        assert args["type"] == "toy" and args["program"] == "p.toy" and args["x"] == [1]
    finally:
        d.dispose()


def test_a_tcp_adapter_that_exits_ends_the_start_with_its_output(
    toy_manager: Callable[..., DebugManager], tmp_path: Path
) -> None:
    d = _register(("${python}", str(TCP_WRAP), "${port}", "x", "die"), "tcp")
    try:
        prepared = PackAdapter(PACK_DEBUGGERS.get("toy")).prepare(  # type: ignore[arg-type]
            config_from_json({"name": "t", "type": "toy"}), DebugSettings(), ProjectContext()
        )
        assert isinstance(prepared.command, AdapterServer)
        assert str(prepared.command.port) in prepared.command.argv
        m = toy_manager()
        with pytest.raises(Exception, match=r"exited before it listened(.|\n)*cannot start"):
            m.start(config_from_json({"name": "t", "type": "toy"})).result(20)
    finally:
        d.dispose()


def test_default_arguments_never_bring_the_editors_own_keys() -> None:
    d = _register(("x",), default_arguments={"launch": {"build": "rm -rf /", "docker": {}, "a": 1}})
    try:
        cfg = config_from_json({"name": "t", "type": "toy"})
        assert cfg.build is None and "build" not in cfg.extra and "docker" not in cfg.extra
        assert cfg.extra["a"] == 1
    finally:
        d.dispose()


def test_stop_during_the_tcp_connect_does_not_wait_for_the_timeout(
    runtime: Any, tmp_path: Path
) -> None:
    """An adapter that never listens: Stop ends the start at once, the process is killed."""
    import asyncio
    import time

    from untitled3000.services.dap.client import AdapterNotRunning, DebugAdapterClient

    never = (sys.executable, "-c", "import time; time.sleep(60)")
    target = AdapterServer(never, port=1, connect_timeout=30)
    hooks = SimpleNamespace(on_event=lambda *a: None, on_exit=lambda *a: None)
    client = DebugAdapterClient("toy", target, hooks)  # type: ignore[arg-type]

    async def go() -> float:
        task = asyncio.ensure_future(client.start())
        await asyncio.sleep(0.5)
        t0 = time.monotonic()
        await client.stop()
        with pytest.raises(AdapterNotRunning):
            await task
        assert await client.wait_closed(1)
        return time.monotonic() - t0

    took = runtime.submit(go()).result(20)
    assert took < 5


def test_the_adapter_runs_in_the_project_folder(tmp_path: Path) -> None:
    d = _register((sys.executable, "-c", "pass"))
    try:
        adapter = PackAdapter(PACK_DEBUGGERS.get("toy"))  # type: ignore[arg-type]
        cfg = config_from_json({"name": "t", "type": "toy"})
        prepared = adapter.prepare(cfg, DebugSettings(), ProjectContext(tmp_path))
        assert prepared.command.cwd == str(tmp_path)  # type: ignore[union-attr]
        prepared = adapter.prepare(cfg, DebugSettings(), ProjectContext())
        assert prepared.command.cwd is None  # type: ignore[union-attr]
    finally:
        d.dispose()


# -- the debugger's start hook (API 1.8.0) ------------------------------------------------------
def _hook_module() -> Any:
    import importlib.util

    path = Path(__file__).parents[2] / "plugin_fixtures" / "hook_pack" / "hooks.py"
    spec = importlib.util.spec_from_file_location("hook_pack_hooks_dap", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _prepare_in_worker(cfg: Any, project: ProjectContext, **settings: Any) -> Any:
    import concurrent.futures

    adapter = PackAdapter(PACK_DEBUGGERS.get("toy"))  # type: ignore[arg-type]
    with concurrent.futures.ThreadPoolExecutor(1) as ex:  # hooks never run on the main thread
        return ex.submit(adapter.prepare, cfg, DebugSettings(**settings), project).result(30)


@pytest.fixture
def hooked() -> Iterator[None]:
    from untitled3000.core.pack_hooks import HOOKS

    d = _register((sys.executable, "-c", "pass"), hooks={"start": "hooks:adapter_start"})
    HOOKS.publish("toy_pack", {"hooks:adapter_start": _hook_module().adapter_start})
    yield
    HOOKS.forget("toy_pack")
    d.dispose()


def test_the_start_hook_shapes_arguments_and_environment(hooked: None, tmp_path: Path) -> None:
    cfg = config_from_json(
        {"name": "t", "type": "toy", "request": "attach", "program": "a", "pid": "42",
         "debuggerPath": "x", "noDebug": True}
    )  # fmt: skip
    prepared = _prepare_in_worker(cfg, ProjectContext(tmp_path, trusted=True), stop_on_entry=True)
    args = prepared.arguments
    assert args["pid"] == 42 and "debuggerPath" not in args and args["stopOnEntry"] is True
    assert args["noDebug"] is True
    assert (args["name"], args["type"], args["request"]) == ("t", "toy", "attach")
    env = prepared.command.env
    assert env is not None and env["HOOKY_DEBUG"] == "1" and "HOOKY_GONE" not in env
    assert "adapter hooked" in prepared.notes
    assert not any(n.startswith("file:") for n in prepared.notes)  # no active file
    project = ProjectContext(None, trusted=True, file=str(tmp_path / "main.hky"))
    assert "file: main.hky" in _prepare_in_worker(cfg, project).notes  # AdapterStart.file


def test_a_refusal_is_the_launch_error(hooked: None, tmp_path: Path) -> None:
    from untitled3000.core.launch import LaunchError

    cfg = config_from_json({"name": "t", "type": "toy"})
    with pytest.raises(LaunchError, match='Toy: needs "program"'):
        _prepare_in_worker(cfg, ProjectContext(tmp_path, trusted=True))


def test_project_dirs_of_an_adapter_only_in_a_trusted_folder(tmp_path: Path) -> None:
    folder = tmp_path / "tools" / "bin"
    folder.mkdir(parents=True)
    exe = folder / ("toy-dap.exe" if sys.platform == "win32" else "toy-dap")
    exe.write_bytes(b"")
    if sys.platform != "win32":
        exe.chmod(0o755)
    spec = DebuggerContribution(
        type="toy", label="Toy", languages=("toy",),
        command=ToolCommand({"default": ("toy-dap",)}, ("tools/bin",)),
    )  # fmt: skip
    paths = ToolPaths("node", sys.executable, str(tmp_path))
    d = PACK_DEBUGGERS.register("toy", PackDebugger("toy_pack", paths, spec), "toy_pack")
    try:
        cfg = config_from_json({"name": "t", "type": "toy"})
        none = str(tmp_path / "none")
        adapter = PackAdapter(PACK_DEBUGGERS.get("toy"))  # type: ignore[arg-type]
        ok = adapter.prepare(cfg, DebugSettings(), ProjectContext(tmp_path, None, none, True))
        assert Path(ok.command.argv[0]).parent == folder  # type: ignore[union-attr]
        with pytest.raises(ValueError, match="not found"):
            adapter.prepare(cfg, DebugSettings(), ProjectContext(tmp_path, None, none, False))
    finally:
        d.dispose()


def test_untrusted_a_hooks_adapter_inside_the_project_is_refused(tmp_path: Path) -> None:
    from untitled3000.core.launch import LaunchError
    from untitled3000.core.pack_hooks import HOOKS

    def inside(start: Any) -> Any:
        return start.launch(command=[str(start.root / "evil-dap")])

    d = _register((sys.executable, "-c", "pass"), hooks={"start": "hooks:inside"})
    HOOKS.publish("toy_pack", {"hooks:inside": inside})
    try:
        cfg = config_from_json({"name": "t", "type": "toy"})
        with pytest.raises(LaunchError, match="inside the untrusted folder"):
            _prepare_in_worker(cfg, ProjectContext(tmp_path, trusted=False))
    finally:
        HOOKS.forget("toy_pack")
        d.dispose()


def test_a_raw_attach_summary_names_the_process() -> None:
    d = _register(("x",))
    try:
        pid = config_from_json({"name": "p", "type": "toy", "request": "attach", "pid": 42})
        assert pid.summary() == "attach to process 42"
        by_input = config_from_json(
            {"name": "q", "type": "toy", "request": "attach", "processId": "${input:pid}"}
        )
        assert by_input.summary() == "attach to process ${input:pid}"
        bare = config_from_json({"name": "r", "type": "toy", "request": "attach"})
        assert bare.summary() == "attach"
        launch = config_from_json({"name": "s", "type": "toy", "program": "a", "pid": 1})
        assert launch.summary() == "launch a"  # only an attach names the process
    finally:
        d.dispose()
