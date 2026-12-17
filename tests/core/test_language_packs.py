"""Language packs (API 1.8.0): tool commands and their placeholders (the manifest checks
are the vectors ``tests/vectors/language_packs/``)."""

from __future__ import annotations

import pytest

from untitled3000.core.language_packs import (
    ToolCommand,
    ToolPaths,
    ToolUnavailable,
    fill_run_variables,
    substitute_tool,
)

PATHS = ToolPaths(node="/b/node", python="/b/python", plugin_dir="/p/toy")


def test_per_os_argv_and_placeholders() -> None:
    cmd = ToolCommand(
        {"windows": ("${node}", "${plugin_dir}/ls.js"), "default": ("toy-ls", "${python}")}
    )
    assert substitute_tool(cmd, "windows", PATHS) == ("/b/node", "/p/toy/ls.js")
    assert substitute_tool(cmd, "linux", PATHS) == ("toy-ls", "/b/python")


def test_no_argv_for_this_os() -> None:
    cmd = ToolCommand({"windows": ("x.exe",)})
    with pytest.raises(ToolUnavailable, match="not available on macOS"):
        substitute_tool(cmd, "macos", PATHS)


def test_the_environment_placeholders_need_a_ready_environment() -> None:
    cmd = ToolCommand({"default": ("${plugin_python}", "-m", "toy")})
    with pytest.raises(ToolUnavailable, match="environment is not ready"):
        substitute_tool(cmd, "linux", PATHS)
    ready = ToolPaths("/n", "/py", "/p", plugin_python="/env/bin/python", plugin_bin="/env/bin")
    assert substitute_tool(cmd, "linux", ready) == ("/env/bin/python", "-m", "toy")


def test_run_variables_are_kept_then_filled() -> None:
    cmd = ToolCommand({"default": ("fmt", "--stdin-filepath=${file}", "${file}", "${port}")})
    argv = substitute_tool(cmd, "linux", PATHS, keep=frozenset({"file", "port"}))
    assert argv == ("fmt", "--stdin-filepath=${file}", "${file}", "${port}")
    assert fill_run_variables(argv, {"file": "a&calc&.php", "port": "4711"}) == (
        "fmt",
        "--stdin-filepath=a&calc&.php",
        "a&calc&.php",
        "4711",
    )


def test_a_whole_argument_variable_must_not_look_like_an_option() -> None:
    argv = ("fmt", "${fileBasename}")
    with pytest.raises(ValueError, match="read as an option"):
        fill_run_variables(argv, {"fileBasename": "-x.php"})
    # inside a longer argument it is harmless
    assert fill_run_variables(("--path=${fileBasename}",), {"fileBasename": "-x.php"}) == (
        "--path=-x.php",
    )


@pytest.mark.parametrize(
    "folder", ["\\tools", "/tools", "C:tools", "C:\\tools", "c:/tools", "//srv/x", "a/../b", ""]
)
def test_project_dirs_must_be_relative_folders(folder: str) -> None:
    from untitled3000.core.language_packs import parse_pack

    problems: list[str] = []
    contrib = {"lsp_servers": [{"name": "toy_ls", "languages": ["toy"],
               "command": {"default": ["toy-ls"], "project_dirs": [folder]}}]}  # fmt: skip
    parse_pack(contrib, problems, [], private_env=False)
    assert any("must be a folder relative to the project" in p for p in problems), problems


def test_project_dirs_of_a_debugger_are_a_warning() -> None:
    from untitled3000.core.language_packs import parse_pack

    problems: list[str] = []
    warnings: list[str] = []
    contrib = {"debuggers": [{"type": "toy", "label": "Toy",
               "command": {"default": ["toy-dap"], "project_dirs": ["vendor/bin"]}}]}  # fmt: skip
    pack = parse_pack(contrib, problems, warnings, private_env=False)
    assert problems == [] and len(pack.debuggers) == 1
    assert any('"project_dirs" is not searched for debug adapters' in w for w in warnings)


def test_an_install_hint_is_one_short_line() -> None:
    from untitled3000.core.language_packs import MAX_HINT, parse_pack

    for hint, ok in (("x" * MAX_HINT, True), ("x" * (MAX_HINT + 1), False), ("a\nb", False)):
        problems: list[str] = []
        contrib = {"lsp_servers": [{"name": "toy_ls", "languages": ["toy"],
                   "command": ["toy-ls"], "install_hint": hint}]}  # fmt: skip
        parse_pack(contrib, problems, [], private_env=False)
        assert (problems == []) is ok, problems
