"""Pure pieces of the debugger service: models, interpreter lookup, debugpy arguments, settings."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from untitled3000.core.launch import LaunchConfig, LaunchError, LaunchVariables, resolve
from untitled3000.services.dap import models as M
from untitled3000.services.dap.adapters import (
    AdapterCommand,
    AdapterSocket,
    ProjectContext,
    PythonAdapter,
    get_adapter,
    known_types,
)
from untitled3000.services.dap.config import DebugSettings, settings_from
from untitled3000.services.dap.python import (
    Interpreter,
    debuggee_env,
    resolve_interpreter,
    venv_of,
)
from untitled3000.services.dap.session import initialize_arguments

IS_WINDOWS = os.name == "nt"
BIN = "Scripts" if IS_WINDOWS else "bin"
EXE = "python.exe" if IS_WINDOWS else "python"


def make_venv(root: Path, name: str = ".venv") -> Path:
    d = root / name
    (d / BIN).mkdir(parents=True)
    (d / "pyvenv.cfg").write_text("home = x\n", encoding="utf-8")
    exe = d / BIN / EXE
    exe.write_bytes(b"")
    if not IS_WINDOWS:
        exe.chmod(0o755)
    return exe


# == models ===================================================================================
def test_frame_and_variable_conversion_is_zero_based_and_tolerant() -> None:
    f = M.frame_from_dap(
        {
            "id": 3,
            "name": "f",
            "line": 10,
            "column": 5,
            "endLine": 11,
            "endColumn": 1,
            "source": {"path": "C:/a.py", "name": "a.py"},
            "presentationHint": "subtle",
        }
    )
    assert (f.line, f.column, f.end_line, f.end_column) == (9, 4, 10, 0)
    assert f.path == "C:/a.py" and f.presentation_hint == "subtle"
    native = M.frame_from_dap({"id": 1, "name": "<native>", "line": 0, "column": 0})
    assert native.line == -1 and native.source is None
    v = M.variable_from_dap(
        {
            "name": "x",
            "value": "[1]",
            "variablesReference": 7,
            "indexedVariables": 1,
            "presentationHint": {"kind": "data", "attributes": ["readOnly", 3], "lazy": True},
        }
    )
    assert v.expandable and v.indexed_variables == 1 and v.attributes == ("readOnly",)
    assert v.kind == "data" and v.lazy and v.evaluate_name is None and v.type == ""
    page = M.stack_page_from_dap({"stackFrames": [{"id": 1}, "junk"]}, 5)
    assert page.start == 5 and page.total is None and len(page.frames) == 1
    assert M.evaluate_from_dap(None) == M.EvaluateResult("")
    c = M.completion_from_dap({"label": "print", "start": 1, "length": 2})
    assert c.start == 0 and c.length == 2


def test_exception_filters_and_info() -> None:
    caps = {
        "exceptionBreakpointFilters": [
            {"filter": "raised", "label": "Raised", "supportsCondition": True},
            {"filter": "uncaught", "label": "Uncaught", "default": True},
            {"label": "no id"},
        ]
    }
    fs = M.exception_filters_from_caps(caps)
    assert [(f.filter, f.default, f.supports_condition) for f in fs] == [
        ("raised", False, True),
        ("uncaught", True, False),
    ]
    info = M.exception_info_from_dap(
        {
            "exceptionId": "ValueError",
            "breakMode": "always",
            "details": {"fullTypeName": "builtins.ValueError", "message": "bad"},
        }
    )
    assert info.type_name == "builtins.ValueError" and info.message == "bad"


def test_initialize_arguments_are_honest() -> None:
    a = dict(initialize_arguments("debugpy"))
    assert a["linesStartAt1"] and a["columnsStartAt1"] and a["pathFormat"] == "path"
    assert a["supportsVariableType"] and a["supportsVariablePaging"]
    assert not a["supportsRunInTerminalRequest"] and not a["supportsStartDebuggingRequest"]
    assert not a["supportsMemoryReferences"]


# == interpreter ==============================================================================
def test_interpreter_order(tmp_path: Path) -> None:
    root = tmp_path / "proj"
    root.mkdir()
    empty_path = str(tmp_path / "nothing")
    editor = resolve_interpreter(root, search_path=empty_path)
    assert editor == Interpreter(sys.executable, "editor", venv_of(sys.executable))

    path_dir = tmp_path / "pathbin"
    path_dir.mkdir()
    on_path = path_dir / EXE
    on_path.write_bytes(b"")
    if not IS_WINDOWS:
        on_path.chmod(0o755)
    found = resolve_interpreter(root, search_path=str(path_dir))
    assert found.source == "path" and Path(found.path) == on_path

    vexe = make_venv(root)
    v = resolve_interpreter(root, search_path=str(path_dir))
    assert v.source == "venv" and Path(v.path) == vexe and v.venv == str(root / ".venv")

    other = make_venv(tmp_path, "other")
    p = resolve_interpreter(root, project_python={"interpreter": str(other)})
    assert p.source == "project" and Path(p.path) == other
    c = resolve_interpreter(root, configured="../other", project_python=str(vexe))
    assert c.source == "config" and Path(c.path) == other  # a venv folder, relative to root
    with pytest.raises(LaunchError, match="not found"):
        resolve_interpreter(root, configured=str(tmp_path / "missing" / EXE))
    with pytest.raises(LaunchError, match=r"project\.json"):
        resolve_interpreter(root, project_python="nope/python")


@pytest.mark.skipif(not IS_WINDOWS, reason="Windows Store alias")
def test_windows_store_alias_is_skipped(tmp_path: Path) -> None:
    alias = tmp_path / "Microsoft" / "WindowsApps"
    alias.mkdir(parents=True)
    (alias / "python.exe").write_bytes(b"")
    got = resolve_interpreter(None, search_path=str(alias))
    assert got.source == "editor"


def test_debuggee_env_swaps_the_editor_venv_for_the_project_one(tmp_path: Path) -> None:
    editor_venv = str(tmp_path / "editor-venv")
    project = make_venv(tmp_path, "proj-venv")
    base = {
        "PATH": os.pathsep.join([os.path.join(editor_venv, BIN), "C:/tools"]),
        "VIRTUAL_ENV": editor_venv,
    }
    interp = Interpreter(str(project), "venv", str(tmp_path / "proj-venv"))
    env = debuggee_env(interp, base, editor_venv=editor_venv)
    assert env["VIRTUAL_ENV"] == str(tmp_path / "proj-venv")
    assert env["PATH"] == os.pathsep.join([str(tmp_path / "proj-venv" / BIN), "C:/tools"])
    plain = Interpreter("C:/Python312/python.exe", "path", None)
    env2 = debuggee_env(plain, base, editor_venv=editor_venv)
    assert env2 == {"VIRTUAL_ENV": None, "PATH": "C:/tools"}
    assert debuggee_env(plain, {"PATH": "C:/tools"}, editor_venv=None) == {}


# == debugpy arguments ========================================================================
def _vars(tmp_path: Path, **kw: object) -> LaunchVariables:
    return LaunchVariables(workspace_folder=str(tmp_path), env={}, **kw)  # type: ignore[arg-type]


def test_python_adapter_launch_arguments(tmp_path: Path) -> None:
    make_venv(tmp_path)
    cfg = resolve(
        LaunchConfig(
            "run",
            program="${workspaceFolder}/app.py",
            args=("--x", "${env:HOME_X}"),
            env={"A": "1", "B": None},
            extra={"pathMappings": [{"localRoot": "${workspaceFolder}"}], "subProcess": True},
        ),
        LaunchVariables(workspace_folder=str(tmp_path), env={"HOME_X": "hx"}),
    )
    a = PythonAdapter()
    prep = a.prepare(cfg, DebugSettings(), ProjectContext(tmp_path))
    assert prep.command == AdapterCommand((sys.executable, "-m", "debugpy.adapter"))
    args = prep.arguments
    assert prep.request == "launch" and args["request"] == "launch"
    assert args["program"] == str(tmp_path / "app.py") and "module" not in args
    assert args["python"] == [str(tmp_path / ".venv" / BIN / EXE)]
    assert args["args"] == ["--x", "hx"] and args["cwd"] == str(tmp_path)
    assert args["env"]["A"] == "1" and args["env"]["B"] is None
    assert args["env"]["VIRTUAL_ENV"] == str(tmp_path / ".venv")
    assert args["console"] == "internalConsole" and args["redirectOutput"] is True
    assert args["justMyCode"] is True and args["stopOnEntry"] is False
    assert args["showReturnValue"] is True
    assert args["subProcess"] is True  # extra keys win
    assert args["pathMappings"] == [{"localRoot": str(tmp_path)}]
    assert prep.interpreter is not None and prep.interpreter.source == "venv"


def test_python_adapter_overrides_pytest_django_attach(tmp_path: Path) -> None:
    a = PythonAdapter()
    s = DebugSettings(just_my_code=True, stop_on_entry=True, show_return_values=False)
    ctx = ProjectContext(tmp_path, search_path=str(tmp_path / "none"))
    t = a.prepare(
        resolve(LaunchConfig("t", pytest=True, args=("-x",), just_my_code=False), _vars(tmp_path)),
        s,
        ctx,
    ).arguments
    assert t["module"] == "pytest" and t["args"] == ["-x"] and t["justMyCode"] is False
    assert t["stopOnEntry"] is True and t["showReturnValue"] is False
    d = a.prepare(
        resolve(
            LaunchConfig("d", program="manage.py", args=("runserver", "--noreload"), django=True),
            _vars(tmp_path),
        ),
        s,
        ctx,
    ).arguments
    assert d["django"] is True and d["program"] == str(tmp_path / "manage.py")
    m = a.prepare(resolve(LaunchConfig("m", module="pkg.main"), _vars(tmp_path)), s, ctx)
    assert m.arguments["module"] == "pkg.main" and "program" not in m.arguments
    att = a.prepare(LaunchConfig("a", request="attach", host="127.0.0.1", port=5679), s, ctx)
    assert att.request == "attach" and att.interpreter is None
    assert att.command == AdapterSocket("127.0.0.1", 5679)  # talk to debugpy --listen
    assert att.arguments["connect"] == {"host": "127.0.0.1", "port": 5679}
    assert "python" not in att.arguments and "program" not in att.arguments


def test_python_attach_tells_debugpy_the_client_os_and_normalizes_mappings(
    tmp_path: Path,
) -> None:
    """A debuggee in a Linux container reads a Windows client's paths only with
    ``clientOS: windows`` (else every breakpoint is "in a file that does not exist");
    ``${workspaceFolder}/src`` must not keep mixed separators."""
    a = PythonAdapter()
    maps = [{"localRoot": "${workspaceFolder}/src", "remoteRoot": "/app/src"}, "junk"]
    cfg = LaunchConfig("a", request="attach", port=5678, extra={"pathMappings": maps})
    args = a.prepare(resolve(cfg, _vars(tmp_path)), DebugSettings(), ProjectContext()).arguments
    assert args["clientOS"] == ("windows" if IS_WINDOWS else "unix")
    assert args["pathMappings"] == [
        {"localRoot": str(tmp_path / "src"), "remoteRoot": "/app/src"},
        "junk",
    ]
    own = LaunchConfig("b", request="attach", port=5678, extra={"clientOS": "unix"})
    assert a.prepare(own, DebugSettings(), ProjectContext()).arguments["clientOS"] == "unix"


def test_adapter_registry() -> None:
    assert known_types()[:1] == ("python",)
    assert isinstance(get_adapter("python"), PythonAdapter)
    assert get_adapter("lldb-dap") is None and get_adapter("gdb") is None  # the cpp pack's
    assert get_adapter("cppdbg") is None


# == settings =================================================================================
def test_settings_from() -> None:
    values = {
        "debug.just_my_code": False,
        "debug.adapter_timeout_s": 5,
        "debug.console_max_lines": -1,
        "debug.stop_on_entry": "yes",
        "debug.request_timeout_s": "slow",
    }
    s = settings_from(lambda k, d: values.get(k, d))
    assert s.just_my_code is False and s.adapter_timeout_s == 5.0
    assert s.console_max_lines == DebugSettings().console_max_lines  # invalid → default
    assert s.stop_on_entry is False
    assert s.request_timeout_s == DebugSettings().request_timeout_s


def test_settings_defaults_match_default_settings_file() -> None:
    from dataclasses import asdict

    from untitled3000.core import jsonc
    from untitled3000.core.paths import package_data_dir

    section = jsonc.load(package_data_dir() / "default_settings.jsonc")["debug"]
    service = asdict(DebugSettings())
    assert {k: v for k, v in section.items() if k in service} == service
    # the rest belongs to the debugger UI (ui/debug/bridge.py reads them directly)
    ui_keys = {
        "save_before_start",
        "open_panes_on_start",
        "hide_panes_on_end",
        "focus_on_stop",
        "breakpoint_margin",
    }
    # debugging in a container (ui/docker_debug/controller.py reads them directly)
    docker_keys = {"docker_port", "docker_start_timeout_s", "docker_after_stop"}
    assert set(section) - set(service) == ui_keys | docker_keys | {"hover"}


def test_bare_venv_folder_name_in_project_json(tmp_path: Path) -> None:
    """``"python": ".venv"`` (a folder name without a slash) is the project's venv, not a
    command looked up on PATH."""
    root = tmp_path / "proj"
    root.mkdir()
    vexe = make_venv(root)  # root/.venv
    p = resolve_interpreter(root, project_python=".venv", search_path=str(tmp_path / "nothing"))
    assert p.source == "project" and Path(p.path) == vexe
    named = make_venv(root, "venv-3.12")
    q = resolve_interpreter(root, project_python="venv-3.12", search_path=str(tmp_path / "nothing"))
    assert Path(q.path) == named


def test_installed_build_keeps_bytecode_out_of_the_bundle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from untitled3000.services.dap.adapters import bundle_pycache_env

    monkeypatch.setenv("U3K_HOME", str(tmp_path / "home"))
    assert bundle_pycache_env({"A": "1"}, frozen=False) is None  # a source run: the editor's
    env = bundle_pycache_env({"A": "1"}, frozen=True)
    assert env == {"A": "1", "PYTHONPYCACHEPREFIX": str(tmp_path / "home" / "cache" / "pycache")}
    mine = bundle_pycache_env({"PYTHONPYCACHEPREFIX": "/mine"}, frozen=True)
    assert mine == {"PYTHONPYCACHEPREFIX": "/mine"}  # the user's own prefix wins
    # a source run (these tests): the adapter gets the editor's environment unchanged
    assert PythonAdapter().command().env is None


def test_dap_client_kills_the_adapter_on_a_reader_failure_but_not_a_plain_disconnect() -> None:
    from untitled3000.services.dap.client import DebugAdapterClient

    client = DebugAdapterClient("x", AdapterSocket("127.0.0.1", 1), object())  # type: ignore[arg-type]
    io = client._io
    assert io._kill_on_reader_error is True
    assert io._quiet_connection_errors is True  # ConnectionError takes the quiet branch
