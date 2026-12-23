"""Language packs (API 1.8.0): tool commands and their placeholders (the manifest checks
are the vectors ``tests/vectors/language_packs/``)."""

from __future__ import annotations

from typing import Any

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


def test_project_dirs_of_a_debugger_are_read() -> None:
    from untitled3000.core.language_packs import parse_pack

    problems: list[str] = []
    warnings: list[str] = []
    contrib = {"debuggers": [{"type": "toy", "label": "Toy",
               "command": {"default": ["toy-dap"], "project_dirs": ["vendor/bin"]}}]}  # fmt: skip
    pack = parse_pack(contrib, problems, warnings, private_env=False)
    assert problems == [] and warnings == []
    assert pack.debuggers[0].command.project_dirs == ("vendor/bin",)


def _parse(contrib: dict[str, Any], entry: str | None = "main:activate") -> Any:
    from untitled3000.core.plugin_manifest import parse_manifest

    obj: dict[str, Any] = {"name": "p", "version": "1.0.0", "min_editor_version": "0.10.0"}
    if entry is not None:
        obj["entry"] = entry
    return parse_manifest({**obj, "contributes": contrib})


def test_hooks_are_read_and_checked() -> None:
    from untitled3000.core.plugin_manifest import ManifestError

    m = _parse({
        "lsp_servers": [{"name": "s", "command": ["s"], "languages": ["toy"],
                         "hooks": {"start": "hooks:server_start", "later": "x:y"}}],
        "debuggers": [{"type": "d", "label": "D", "command": ["d"], "languages": ["toy2"],
                       "hooks": {"start": "pkg.hooks:start", "templates": "hooks:tpl"},
                       "project_markers": ["CMakeLists.txt", "src/*.cpp"],
                       "starter_file": "debug/starter.jsonc"}],
    })  # fmt: skip
    assert m.pack.servers[0].hooks == {"start": "hooks:server_start"}
    assert any('unknown call point "later"' in w for w in m.warnings)
    d = m.pack.debuggers[0]
    assert d.hooks == {"start": "pkg.hooks:start", "templates": "hooks:tpl"}
    assert d.project_markers == ("CMakeLists.txt", "src/*.cpp")
    assert d.starter_file == "debug/starter.jsonc"
    assert m.pack.hook_languages() == ("toy", "toy2")
    assert m.activates_on("on_syntax", "toy2") and not m.activates_on("on_syntax", "other")
    for bad in ("hooks", "hooks:", "a b:c", ":f"):
        with pytest.raises(ManifestError, match="must look like"):
            _parse({"lsp_servers": [{"name": "s", "command": ["s"], "languages": ["t"],
                                     "hooks": {"start": bad}}]})  # fmt: skip
    for bad_path in ("../x.jsonc", "/abs.jsonc", "C:/x.jsonc", "a/../b"):
        with pytest.raises(ManifestError):
            _parse({"debuggers": [{"type": "d", "label": "D", "command": ["d"],
                                   "project_markers": [bad_path]}]})  # fmt: skip
        with pytest.raises(ManifestError, match="starter_file"):
            _parse({"debuggers": [{"type": "d", "label": "D", "command": ["d"],
                                   "starter_file": bad_path}]})  # fmt: skip
    with pytest.raises(ManifestError, match="at most 32"):
        _parse({"debuggers": [{"type": "d", "label": "D", "command": ["d"],
                               "project_markers": [f"f{i}" for i in range(33)]}]})  # fmt: skip


def test_hooks_need_an_entry() -> None:
    from untitled3000.core.plugin_manifest import ManifestError

    with pytest.raises(ManifestError, match=r'lsp_servers\[0\]: "hooks" needs the pack\'s code'):
        _parse({"lsp_servers": [{"name": "s", "command": ["s"], "languages": ["t"],
                                 "hooks": {"start": "h:f"}}]}, entry=None)  # fmt: skip
    with pytest.raises(ManifestError, match=r'debuggers\[0\]: "hooks" needs'):
        _parse({"debuggers": [{"type": "d", "label": "D", "command": ["d"],
                               "hooks": {"start": "h:f"}}]}, entry=None)  # fmt: skip
    m = _parse({"lsp_servers": [{"name": "s", "command": ["s"], "languages": ["t"]}]},
               entry=None)  # fmt: skip
    assert not m.activates_on("on_syntax", "t")


def test_diff_ignores_indentation_of_a_pack_language() -> None:
    from untitled3000.core.plugin_manifest import ManifestError
    from untitled3000.core.semantic_diff.registry import _LOOSE, _STRICT, analyzer_for
    from untitled3000.core.syntax import REGISTRY

    m = _parse({"languages": [
        {"id": "loose", "name": "Loose", "extensions": ["lo"], "diff_ignores_indentation": True},
        {"id": "strict_kid", "name": "Kid", "extensions": ["sk"], "extends": "javascript",
         "diff_ignores_indentation": False},
        {"id": "js_kid", "name": "JsKid", "extensions": ["jk"], "extends": "javascript"},
    ]}, entry=None)  # fmt: skip
    with pytest.raises(ManifestError, match="diff_ignores_indentation"):
        _parse({"languages": [{"id": "x", "name": "X", "diff_ignores_indentation": 1}]})
    regs = [REGISTRY.register(d, "p", (0, "p")) for d in m.pack.languages]
    try:
        assert analyzer_for("loose") is _LOOSE
        assert analyzer_for("strict_kid") is _STRICT  # its own word beats the parent's
        assert analyzer_for("js_kid") is _LOOSE  # javascript is in the editor's table
        assert analyzer_for("cpp") is _STRICT  # C++ is the cpp pack's: unknown without it
    finally:
        for r in regs:
            r.dispose()


def test_an_install_hint_is_one_short_line() -> None:
    from untitled3000.core.language_packs import MAX_HINT, parse_pack

    for hint, ok in (("x" * MAX_HINT, True), ("x" * (MAX_HINT + 1), False), ("a\nb", False)):
        problems: list[str] = []
        contrib = {"lsp_servers": [{"name": "toy_ls", "languages": ["toy"],
                   "command": ["toy-ls"], "install_hint": hint}]}  # fmt: skip
        parse_pack(contrib, problems, [], private_env=False)
        assert (problems == []) is ok, problems


def test_debugger_can_pause_is_read_and_checked() -> None:
    from untitled3000.core.plugin_manifest import ManifestError

    def one(**extra: Any) -> Any:
        return _parse({"debuggers": [{"type": "d", "label": "D", "command": ["d"], **extra}]})

    assert one().pack.debuggers[0].can_pause is True  # the default
    assert one(can_pause=False).pack.debuggers[0].can_pause is False
    for bad in ("no", 0, None):
        with pytest.raises(ManifestError, match="can_pause"):
            one(can_pause=bad)
    assert not any("can_pause" in w for w in one(can_pause=False).warnings)  # a known key


def test_can_pause_type_follows_the_registered_pack() -> None:
    from untitled3000.core.language_packs import DebuggerContribution, ToolCommand, ToolPaths
    from untitled3000.core.launch import can_pause_type
    from untitled3000.core.pack_tools import PACK_DEBUGGERS, PackDebugger

    def reg(name: str, can_pause: bool) -> Any:
        spec = DebuggerContribution(
            name, "X", ToolCommand({"default": ("x",)}), can_pause=can_pause
        )
        return PACK_DEBUGGERS.register(name, PackDebugger("p", ToolPaths("n", "p", "d"), spec), "p")

    assert can_pause_type(None) and can_pause_type("python") and can_pause_type("nope")
    a, b = reg("nopause", False), reg("pauses", True)
    try:
        assert not can_pause_type("nopause") and can_pause_type("pauses")
    finally:
        a.dispose()
        b.dispose()
    assert can_pause_type("nopause")
