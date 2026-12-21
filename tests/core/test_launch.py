"""launch.json: parsing, validation with positions, defaults, variables, resolution."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from untitled3000.core.launch import (
    LaunchConfig,
    LaunchError,
    LaunchVariables,
    MissingInput,
    default_configs,
    load_launch_file,
    parse_launch,
    resolve,
    starter_text,
    substitute,
)

GOOD = """// comment
{
  "configurations": [
    {
      "name": "App",
      "type": "python",
      "request": "launch",
      "program": "${workspaceFolder}/app.py",
      "args": ["--port", "8000"],
      "env": {"A": "1", "B": null},
      "justMyCode": false,
      "pathMappings": [],  // passed through
    },
    {"name": "Mod", "module": "${input:mod}"},
    {"name": "Attach", "request": "attach", "connect": {"host": "127.0.0.1", "port": 5679}},
    {"name": "Tests", "pytest": true},
  ],
  "inputs": [{"id": "mod", "description": "Which module?", "default": "app"}],
}
"""


def test_parse_good_file() -> None:
    lf = parse_launch(GOOD, source="launch.json", known_types=("python",))
    assert lf.errors == ()
    app, mod, att, tests = lf.configs
    assert app.name == "App" and app.args == ("--port", "8000")
    assert app.env == {"A": "1", "B": None} and app.just_my_code is False
    assert app.extra == {"pathMappings": []} and app.line == 4
    assert mod.inputs[0].description == "Which module?" and mod.inputs[0].default == "app"
    assert att.request == "attach" and (att.host, att.port) == ("127.0.0.1", 5679)
    assert att.summary() == "attach to 127.0.0.1:5679"
    assert tests.pytest and tests.summary() == "-m pytest"
    assert app.summary() == "${workspaceFolder}/app.py --port 8000"
    assert lf.get("Mod") is mod and lf.get("nope") is None
    assert not app.needs_file and LaunchConfig("x", program="${file}").needs_file


@pytest.mark.parametrize(
    ("config", "message", "line"),
    [
        ('{"type": "python"}', 'non-empty "name"', 3),
        ('{"name": "x", "type": "cobol", "program": "a"}', "unknown debugger type", 3),
        ('{"name": "x", "request": "run", "program": "a"}', '"request" must be', 3),
        ('{"name": "x"}', 'needs "program" or "module"', 3),
        ('{"name": "x", "program": "a", "module": "b"}', "not both", 3),
        ('{"name": "x", "program": "a", "args": "--x"}', "list of strings", 3),
        ('{"name": "x", "program": "a", "env": {"A": 1}}', '"env"', 3),
        ('{"name": "x", "program": 3}', '"program" must be a string', 3),
        ('{"name": "x", "program": "a", "justMyCode": "no"}', "true or false", 3),
        ('{"name": "x", "request": "attach"}', '"connect"', 3),
        ('{"name": "x", "request": "attach", "connect": {"port": 0}}', "invalid port", 3),
        ('{"name": "x", "program": "a", "build": 3}', '"build" must be', 3),
        ('{"name": "x", "program": "a", "build": []}', '"build" must be', 3),
        ('{"name": "x", "program": "a", "build": ["make", 1]}', '"build" must be', 3),
        ("3", "must be an object", 3),
    ],
)
def test_validation_errors_are_readable(config: str, message: str, line: int) -> None:
    text = (
        '{\n  "configurations": [\n    ' + config + ',\n    {"name": "ok", "program": "a"},\n  ]\n}'
    )
    lf = parse_launch(text, source="l.json", known_types=("python",))
    assert [c.name for c in lf.configs] == ["ok"]
    (err,) = lf.errors
    assert message in err.message
    assert err.line == line and err.col is not None
    assert str(err).startswith(f"l.json:{line}:")


def test_error_position_points_at_the_key() -> None:
    text = '{"configurations": [\n  {"name": "a",\n   "args": "x",\n   "program": "p"}\n]}'
    (err,) = parse_launch(text).errors
    assert (err.line, err.col) == (3, 4) and err.config == "a"


def test_duplicates_syntax_errors_and_top_level_problems() -> None:
    dup = parse_launch(
        '{"configurations": [{"name": "a", "program": "x"}, {"name": "a", "program": "y"}]}'
    )
    assert len(dup.configs) == 1 and "duplicate" in dup.errors[0].message
    bad = parse_launch('{"configurations": [}', source="f")
    assert bad.configs == () and bad.errors[0].line == 1
    assert parse_launch("[]").errors[0].message == "must contain an object"
    assert "missing" in parse_launch("{}").errors[0].message
    assert parse_launch('{"configurations": 1}').errors[0].message.endswith("must be a list")
    assert parse_launch("   ").configs == ()
    assert parse_launch('{"configurations": [], "inputs": [{"x": 1}]}').errors[0].message


def test_load_missing_file_gives_defaults(tmp_path: Path) -> None:
    lf = load_launch_file(tmp_path / ".untitled" / "launch.json", root=tmp_path)
    assert not lf.exists and lf.errors == ()
    names = [c.name for c in lf.configs]
    assert names == [
        "Python: Current File",
        "Python: Module",
        "pytest: Current File",
        "pytest: All Tests",
        "Attach (localhost:5678)",
    ]
    assert all(c.builtin for c in lf.configs)
    (tmp_path / "manage.py").write_text("", encoding="utf-8")
    dj = [c for c in default_configs(tmp_path) if c.django]
    assert dj[0].args == ("runserver", "--noreload")
    mod = lf.configs[1]
    assert [i.id for i in mod.inputs] == ["module"] and mod.inputs[0].description
    p = tmp_path / "launch.json"
    p.write_text(GOOD, encoding="utf-8-sig")
    assert len(load_launch_file(p).configs) == 4


def test_starter_text_parses_to_the_defaults(tmp_path: Path) -> None:
    (tmp_path / "manage.py").write_text("", encoding="utf-8")
    lf = parse_launch(starter_text(tmp_path), known_types=("python",))
    assert lf.errors == ()
    assert [c.name for c in lf.configs] == [c.name for c in default_configs(tmp_path)]
    assert "Django" not in starter_text(None)


def test_substitution() -> None:
    ws = os.path.abspath("work")
    f = os.path.join(ws, "pkg", "mod.py")
    v = LaunchVariables(ws, f, env={"HOME": "/h"}, inputs={"m": "pkg.mod"})
    assert substitute("${file}", v) == f
    assert substitute("${fileDirname}|${fileBasename}|${fileBasenameNoExtension}", v) == (
        f"{os.path.dirname(f)}|mod.py|mod"
    )
    assert substitute("${fileExtname} ${relativeFile}", v) == f".py {os.path.join('pkg', 'mod.py')}"
    assert substitute("${workspaceFolderBasename}${pathSeparator}", v) == "work" + os.sep
    assert substitute("${env:HOME}${env:NOPE}", v) == "/h"
    assert substitute("-m ${input:m}", v) == "-m pkg.mod"
    with pytest.raises(MissingInput) as ei:
        substitute("${input:other}", v, config="c")
    assert ei.value.input_id == "other" and ei.value.config == "c"
    with pytest.raises(LaunchError, match="unknown variable"):
        substitute("${command:pick}", v)
    with pytest.raises(LaunchError, match="active file"):
        substitute("${file}", LaunchVariables(ws, None))
    with pytest.raises(LaunchError, match="open folder"):
        substitute("${workspaceFolder}", LaunchVariables(None, f))


def test_resolve_defaults_cwd_and_absolutises(tmp_path: Path) -> None:
    ws = str(tmp_path)
    cfg = LaunchConfig(
        "x",
        program="src/app.py",
        cwd="sub",
        python=".venv/Scripts/python.exe",
        env={"P": "${workspaceFolder}"},
        extra={"k": ["${env:E}"]},
    )
    r = resolve(cfg, LaunchVariables(ws, None, env={"E": "e"}))
    assert r.cwd == os.path.join(ws, "sub")
    assert r.program == os.path.normpath(os.path.join(ws, "sub", "src", "app.py"))
    assert r.python == os.path.normpath(os.path.join(ws, ".venv/Scripts/python.exe"))
    assert r.env == {"P": ws} and r.extra == {"k": ["e"]}
    # no folder: the file's directory is the default cwd
    f = str(tmp_path / "d" / "f.py")
    r2 = resolve(LaunchConfig("y", program="${file}"), LaunchVariables(None, f))
    assert r2.cwd == str(tmp_path / "d") and r2.program == f
    # a bare interpreter name stays a command
    assert resolve(
        LaunchConfig("z", module="m", python="python3.12"), LaunchVariables(ws)
    ).python == ("python3.12")


def test_an_attach_needs_connect_or_a_pack_type() -> None:
    """A Python attach needs "connect" (or "processId"); "lldb-dap" / "gdb" are the cpp
    pack's types since 0.10.0, unknown without it."""
    bad = parse_launch(
        '{"configurations": [{"name": "x", "request": "attach", "pid": 3}]}',
        known_types=("python",),
    )
    assert bad.configs == () and '"connect"' in bad.errors[0].message
    native = parse_launch(
        '{"configurations": [{"name": "y", "type": "lldb-dap", "request": "attach", "pid": 3}]}',
        known_types=("python",),
    )
    assert native.configs == () and native.errors


def test_defaults_and_starter_without_a_pack(tmp_path: Path) -> None:
    (tmp_path / "CMakeLists.txt").write_text("project(x)\n", encoding="utf-8")
    assert default_configs(tmp_path)[0].name == "Python: Current File"
    assert "lldb-dap" not in starter_text(tmp_path)


def test_env_variables_ignore_case_on_windows() -> None:
    """Review: ``${env:Path}`` was empty on Windows (os.environ's keys are upper case)."""
    from untitled3000.core.launch import env_value

    env = {"PATH": r"C:\bin", "Home": "x"}
    assert env_value(env, "Path", case_insensitive=True) == r"C:\bin"
    assert env_value(env, "HOME", case_insensitive=True) == "x"
    assert env_value(env, "Path", case_insensitive=False) == ""
    assert env_value(env, "PATH", case_insensitive=False) == r"C:\bin"
    assert env_value(env, "missing", case_insensitive=True) == ""
    variables = LaunchVariables(env=env)
    expect = r"C:\bin" if os.name == "nt" else ""
    assert substitute("${env:Path}", variables) == expect
