"""Unit tests of the small LSP helpers: globs, server specs, conversion, capabilities, URIs."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

import pytest

from untitled3000.services.lsp import capabilities as C
from untitled3000.services.lsp import convert
from untitled3000.services.lsp import servers as servers_mod
from untitled3000.services.lsp import types as T
from untitled3000.services.lsp.convert import PositionMapper, UriCollector
from untitled3000.services.lsp.globs import glob_match
from untitled3000.services.lsp.servers import (
    ServerSpec,
    apply_clangd_options,
    clangd_args,
    effective_command,
    effective_settings,
    find_venv,
    is_clangd,
    lookup_section,
    merge_overlay,
    resolve_command,
    specs_from_settings,
    venv_python,
    wire_language_id,
)
from untitled3000.services.lsp.uris import path_to_uri, uri_key, uri_to_path

IS_WINDOWS = os.name == "nt"


# -- globs ----------------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("pattern", "path", "ok"),
    [
        ("**/*.py", "a.py", True),
        ("**/*.py", "src/pkg/a.py", True),
        ("**/*.py", "src/pkg/a.pyi", False),
        ("*.py", "src/a.py", False),
        ("src/*.py", "src/a.py", True),
        ("**/pyrightconfig.json", "pyrightconfig.json", True),
        ("**/{pyproject.toml,setup.cfg}", "x/setup.cfg", True),
        ("**/*.{py,pyi}", "x/y.pyi", True),
        ("**/*.{py,pyi}", "x/y.pyc", False),
        ("a?c", "abc", True),
        ("a?c", "a/c", False),
        ("[ab]x", "bx", True),
        ("[!ab]x", "bx", False),
        ("[!ab]x", "cx", True),
        ("**", "any/thing", True),
        ("src/**", "src/x/y", True),
        ("{a,{b,c}}.txt", "c.txt", True),
        ("broken[", "broken[", True),
        ("broken{", "broken{", True),
        ("C:/work/**/*.py", "C:\\work\\a\\b.py", True),
    ],
)
def test_glob(pattern: str, path: str, ok: bool) -> None:
    assert glob_match(pattern, path) is ok


@pytest.mark.skipif(not IS_WINDOWS, reason="case-insensitive only on Windows")
def test_glob_is_case_insensitive_on_windows() -> None:
    assert glob_match("**/*.PY", "a/b.py")


# -- server specs ---------------------------------------------------------------------------
def test_specs_from_settings() -> None:
    specs = specs_from_settings(
        {
            "b": {"command": ["b-ls"], "languages": ["python"], "disabled_features": ["hover"]},
            "a": {
                "command": ["a-ls", "--stdio"],
                "languages": ["python", "toml"],
                "settings": {"x": 1},
                "initialization_options": {"y": 2},
                "env": {"K": 1},
                "enabled": False,
            },
            "bad1": {"command": "not-a-list", "languages": ["python"]},
            "bad2": {"command": ["x"], "languages": "python"},
            "bad3": 5,
        }
    )
    assert [s.name for s in specs] == ["b", "a"]  # configured order, invalid ones skipped
    b, a = specs
    assert b.disabled_features == frozenset({"hover"})
    assert a == ServerSpec(
        "a",
        ("a-ls", "--stdio"),
        ("python", "toml"),
        {"y": 2},
        {"x": 1},
        frozenset(),
        {"K": "1"},
        False,
    )
    assert not a.handles("python") and b.handles("python") and not b.handles("rust")
    assert specs_from_settings(None) == []


def test_same_process() -> None:
    a = ServerSpec("a", ("x",), ("python",), settings={"s": 1})
    assert a.same_process(ServerSpec("a", ("x",), ("python",), settings={"s": 2}))
    assert not a.same_process(ServerSpec("a", ("y",), ("python",)))
    assert not a.same_process(ServerSpec("a", ("x",), ("python",), env={"A": "1"}))


def _fake_venv(root: Path, name: str = ".venv") -> Path:
    bin_dir = root / name / ("Scripts" if IS_WINDOWS else "bin")
    bin_dir.mkdir(parents=True)
    (root / name / "pyvenv.cfg").write_text("home = x\n")
    exe = bin_dir / ("python.exe" if IS_WINDOWS else "python")
    exe.write_bytes(b"")
    tool = bin_dir / ("my-ls.exe" if IS_WINDOWS else "my-ls")
    tool.write_bytes(b"")
    if not IS_WINDOWS:
        tool.chmod(0o755)
        exe.chmod(0o755)
    return bin_dir


def test_resolve_command_prefers_the_project_venv(tmp_path: Path) -> None:
    bin_dir = _fake_venv(tmp_path)
    found = resolve_command(
        ["my-ls", "--stdio"], tmp_path, search_path=str(tmp_path / "none"), trusted=True
    )
    assert found is not None
    assert Path(found[0]).parent == bin_dir and found[1:] == ["--stdio"]
    assert find_venv(tmp_path) == tmp_path / ".venv"
    assert venv_python(tmp_path) is not None


def test_untrusted_folder_venv_and_relative_commands_are_not_used(tmp_path: Path) -> None:
    """A folder that ships .venv/Scripts/<server> (or a project-relative command) does not
    get it started while the folder is not trusted."""
    _fake_venv(tmp_path)
    assert (
        resolve_command(["my-ls", "--stdio"], tmp_path, search_path=str(tmp_path / "none")) is None
    )
    assert venv_python(tmp_path, trusted=False) is None
    rel = Path("tools") / ("srv.exe" if IS_WINDOWS else "srv")
    (tmp_path / "tools").mkdir()
    (tmp_path / rel).write_bytes(b"")
    if not IS_WINDOWS:
        (tmp_path / rel).chmod(0o755)
    assert resolve_command([str(rel)], tmp_path) is None
    found = resolve_command([str(rel)], tmp_path, trusted=True)
    assert found is not None and Path(found[0]) == tmp_path / rel


def test_untrusted_python_server_gets_an_absolute_outside_interpreter(tmp_path: Path) -> None:
    _fake_venv(tmp_path)
    spec = ServerSpec("p", ("x",), ("python",))
    outside = tmp_path / "outside"
    outside.mkdir()
    py = outside / ("python.exe" if IS_WINDOWS else "python3")
    py.write_bytes(b"")
    if not IS_WINDOWS:
        py.chmod(0o755)
    s = effective_settings(spec, tmp_path, search_path=str(outside))
    assert Path(s["python"]["pythonPath"]) == py  # never the project's .venv
    trusted = effective_settings(spec, tmp_path, search_path=str(outside), trusted=True)
    assert Path(trusted["python"]["pythonPath"]) == venv_python(tmp_path)


def test_path_lookup_never_searches_the_current_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("NoDefaultCurrentDirectoryInExePath", raising=False)
    name = "cwd-only-ls.exe" if IS_WINDOWS else "cwd-only-ls"
    (tmp_path / name).write_bytes(b"")
    if not IS_WINDOWS:
        (tmp_path / name).chmod(0o755)
    monkeypatch.chdir(tmp_path)
    empty = tmp_path / "empty"
    empty.mkdir()
    assert resolve_command(["cwd-only-ls"], empty, search_path=str(empty)) is None


def test_resolve_command_path_then_editor_env(tmp_path: Path) -> None:
    other = tmp_path / "bin"
    other.mkdir()
    name = "only-here.exe" if IS_WINDOWS else "only-here"
    (other / name).write_bytes(b"")
    if not IS_WINDOWS:
        (other / name).chmod(0o755)
    found = resolve_command(["only-here"], tmp_path, search_path=str(other))
    assert found is not None and Path(found[0]).parent == other
    # The editor's own environment: the interpreter running the tests is always there.
    exe = Path(sys.executable).stem
    found = resolve_command([exe], tmp_path, search_path=str(tmp_path / "none"))
    assert found is not None
    assert resolve_command(["definitely-missing-xyz"], tmp_path, search_path=str(other)) is None
    assert resolve_command([], tmp_path) is None


def test_resolve_command_with_a_path(tmp_path: Path) -> None:
    found = resolve_command([sys.executable, "-V"], tmp_path)
    assert found is not None and Path(found[0]) == Path(sys.executable) and found[1:] == ["-V"]
    assert resolve_command(["./nope/ls"], tmp_path) is None


def test_effective_settings_add_the_venv_interpreter(tmp_path: Path) -> None:
    spec = ServerSpec("p", ("x",), ("python",), settings={"python": {"analysis": {}}})
    no_venv = effective_settings(spec, tmp_path, trusted=True)
    assert no_venv == {"python": {"analysis": {}}} or "pythonPath" in no_venv["python"]
    _fake_venv(tmp_path)
    s = effective_settings(spec, tmp_path, trusted=True)
    assert Path(s["python"]["pythonPath"]) == venv_python(tmp_path)
    assert spec.settings == {"python": {"analysis": {}}}  # the spec is not modified
    own = ServerSpec("p", ("x",), ("python",), settings={"python": {"pythonPath": "/my/py"}})
    assert effective_settings(own, tmp_path)["python"]["pythonPath"] == "/my/py"
    rust = ServerSpec("r", ("x",), ("rust",))
    assert effective_settings(rust, tmp_path) == {}


def test_merge_overlay_keeps_the_users_values() -> None:
    base: dict[str, Any] = {"a": {"x": 1, "paths": ["typings"]}, "b": 2}
    merge_overlay(base, {"a": {"x": 9, "y": 3, "paths": ["/cache/0", "typings"]}, "b": 5, "c": [1]})
    assert base == {"a": {"x": 1, "y": 3, "paths": ["typings", "/cache/0"]}, "b": 2, "c": [1]}


def test_effective_settings_with_overlays(tmp_path: Path) -> None:
    overlay = {"basedpyright": {"analysis": {"extraPaths": ["/c/0", "/c/1"]}}}
    spec = ServerSpec(
        "p",
        ("x",),
        ("python",),
        settings={"basedpyright": {"analysis": {"extraPaths": ["typings/mp"], "mode": "s"}}},
    )
    s = effective_settings(spec, tmp_path, overlays=[overlay])
    assert s["basedpyright"]["analysis"] == {
        "extraPaths": ["typings/mp", "/c/0", "/c/1"],
        "mode": "s",
    }
    assert spec.settings["basedpyright"]["analysis"]["extraPaths"] == ["typings/mp"]  # unchanged
    assert overlay["basedpyright"]["analysis"]["extraPaths"] == ["/c/0", "/c/1"]
    # settings that use only the older python.analysis section: the overlay goes there
    old = ServerSpec("p", ("x",), ("python",), settings={"python": {"analysis": {"m": 1}}})
    s = effective_settings(old, tmp_path, overlays=[overlay])
    assert "basedpyright" not in s
    assert s["python"]["analysis"] == {"m": 1, "extraPaths": ["/c/0", "/c/1"]}
    # no analysis section at all: basedpyright's own section is created
    bare = ServerSpec("p", ("x",), ("python",))
    assert effective_settings(bare, tmp_path, overlays=[overlay])["basedpyright"] == {
        "analysis": {"extraPaths": ["/c/0", "/c/1"]}
    }


def test_lookup_section() -> None:
    s: dict[str, Any] = {"python": {"analysis": {"mode": 1}}, "x": [1]}
    assert lookup_section(s, "python.analysis") == {"mode": 1}
    assert lookup_section(s, "python.analysis.mode") == 1
    assert lookup_section(s, "python.nope") is None
    assert lookup_section(s, "x.y") is None
    assert lookup_section(s, None) == s and lookup_section(s, "") == s


# -- capabilities ---------------------------------------------------------------------------
def test_supports_static_dynamic_and_disabled() -> None:
    caps: dict[str, Any] = {
        "hoverProvider": True,
        "definitionProvider": False,
        "completionProvider": {"resolveProvider": True},
        "renameProvider": True,
        "codeActionProvider": {"codeActionKinds": ["quickfix"]},
    }
    assert C.supports(caps, "hover")
    assert not C.supports(caps, "definition")
    assert C.supports(caps, "completion") and C.supports(caps, "completion_resolve")
    assert C.supports(caps, "rename") and not C.supports(caps, "prepare_rename")
    assert C.supports(caps, "code_actions") and not C.supports(caps, "code_action_resolve")
    assert not C.supports(caps, "formatting")
    regs: dict[str, T.Registration] = {
        "1": {"id": "1", "method": "textDocument/formatting", "registerOptions": {}},
    }
    assert C.supports(caps, "formatting", regs)
    assert not C.supports(caps, "hover", disabled={"hover"})
    assert not C.supports(caps, "completion_resolve", disabled={"completion"})
    assert C.supports(caps, "diagnostics") and not C.supports(
        caps, "diagnostics", None, {"diagnostics"}
    )


def test_sync_and_save_options() -> None:
    assert C.sync_kind({}) == 0 and not C.wants_open_close({})
    assert C.sync_kind({"textDocumentSync": 2}) == 2 and C.wants_open_close({"textDocumentSync": 1})
    full: T.ServerCapabilities = {"textDocumentSync": {"openClose": True, "change": 1}}
    assert C.sync_kind(full) == 1 and C.wants_open_close(full)
    assert C.save_options(full) == (False, False)
    assert C.save_options({"textDocumentSync": {"save": True}}) == (True, False)
    assert C.save_options({"textDocumentSync": {"save": {"includeText": True}}}) == (True, True)
    assert C.save_options({"textDocumentSync": 2}) == (True, False)


def test_negotiated_encoding() -> None:
    assert C.negotiated_encoding({}) == "utf-16"
    assert C.negotiated_encoding({"positionEncoding": "utf-8"}) == "utf-8"
    assert C.negotiated_encoding({"positionEncoding": "utf-32"}) == "utf-32"
    assert C.negotiated_encoding({"positionEncoding": "weird"}) == "utf-16"


# -- conversion -----------------------------------------------------------------------------
LINES = {"file:///a": ["żółw 😀 x", "plain"], "file:///b": ["ćma x"]}


def _m(enc: Any = "utf-16", to_utf8: bool = True) -> PositionMapper:
    return PositionMapper(
        enc,
        to_utf8=to_utf8,
        lines=lambda u, n: (LINES.get(u) or [])[n] if n < len(LINES.get(u) or []) else None,
    )


def rng(sl: int, sc: int, el: int, ec: int) -> T.Range:
    return {"start": {"line": sl, "character": sc}, "end": {"line": el, "character": ec}}


def test_mapper_both_directions() -> None:
    to8, from8 = _m(), _m(to_utf8=False)
    assert to8.pos("file:///a", {"line": 0, "character": 7}) == {"line": 0, "character": 12}
    assert from8.pos("file:///a", {"line": 0, "character": 12}) == {"line": 0, "character": 7}
    same: T.Position = {"line": 1, "character": 3}
    assert to8.pos("file:///a", same) is same  # ASCII line: untouched
    assert to8.pos("file:///zzz", same) is same  # unknown file: untouched
    assert _m("utf-8").pos("file:///a", same) is same


def test_locations_normalise_links() -> None:
    m = _m()
    result = [
        {
            "targetUri": "file:///a",
            "targetRange": rng(0, 0, 1, 0),
            "targetSelectionRange": rng(0, 0, 0, 4),
        },
        "junk",
    ]
    assert convert.locations(m, result) == [{"uri": "file:///a", "range": rng(0, 0, 0, 7)}]
    assert convert.locations(m, {"uri": "file:///b", "range": rng(0, 2, 0, 3)}) == [
        {"uri": "file:///b", "range": rng(0, 3, 0, 4)}
    ]
    assert convert.locations(m, None) == []


def test_workspace_edit_and_diagnostics_do_not_mutate() -> None:
    edit: T.WorkspaceEdit = {
        "changes": {"file:///a": [{"range": rng(0, 5, 0, 7), "newText": "x"}]},
        "documentChanges": [
            {
                "textDocument": {"uri": "file:///b", "version": 1},
                "edits": [{"range": rng(0, 0, 0, 3), "newText": "y"}],
            },
            {"kind": "create", "uri": "file:///c"},
        ],
    }
    before = repr(edit)
    out = convert.workspace_edit(_m(), edit)
    assert repr(edit) == before
    assert out["changes"]["file:///a"][0]["range"] == rng(0, 8, 0, 12)  # type: ignore[index]
    tde = (out.get("documentChanges") or [])[0]
    assert tde["edits"][0]["range"] == rng(0, 0, 0, 4)  # type: ignore[typeddict-item]
    d: T.Diagnostic = {
        "range": rng(0, 5, 0, 7),
        "message": "m",
        "data": {"keep": [0, 5]},
        "relatedInformation": [
            {"location": {"uri": "file:///b", "range": rng(0, 1, 0, 2)}, "message": "r"}
        ],
    }
    (cd,) = convert.diagnostics(_m(), "file:///a", [d])
    assert cd["range"] == rng(0, 8, 0, 12) and cd.get("data") == {"keep": [0, 5]}
    assert cd.get("relatedInformation", [])[0]["location"]["range"] == rng(0, 2, 0, 3)
    assert d["range"] == rng(0, 5, 0, 7)


def test_completion_normalisation() -> None:
    assert convert.normalize_completion(None) is None
    assert convert.normalize_completion([{"label": "a"}]) == {
        "isIncomplete": False,
        "items": [{"label": "a"}],
    }
    lst = convert.normalize_completion(
        {
            "isIncomplete": True,
            "itemDefaults": {
                "editRange": {"insert": rng(0, 0, 0, 1), "replace": rng(0, 0, 0, 2)},
                "insertTextFormat": 2,
                "commitCharacters": ["."],
            },
            "items": [{"label": "a"}, {"label": "b", "insertText": "bb", "insertTextFormat": 1}],
        }
    )
    assert lst is not None and lst["isIncomplete"] is True
    a, b = lst["items"]
    assert a.get("insertTextFormat") == 2 and b.get("insertTextFormat") == 1
    assert a.get("commitCharacters") == ["."]
    conv = convert.completion_list(_m(), "file:///a", lst)
    assert conv["items"][0].get("textEdit") == {"range": rng(0, 0, 0, 2), "newText": "a"}
    assert conv["items"][1].get("textEdit") == {"range": rng(0, 0, 0, 2), "newText": "bb"}


def test_symbols_prepare_rename_code_action_shapes() -> None:
    m = _m()
    ds: list[T.DocumentSymbol] = [
        {
            "name": "f",
            "kind": 12,
            "range": rng(0, 0, 0, 7),
            "selectionRange": rng(0, 5, 0, 7),
            "children": [
                {
                    "name": "g",
                    "kind": 12,
                    "range": rng(0, 5, 0, 7),
                    "selectionRange": rng(0, 5, 0, 7),
                }
            ],
        }
    ]
    (out,) = convert.document_symbols(m, "file:///a", ds)
    assert out["selectionRange"] == rng(0, 8, 0, 12)  # type: ignore[typeddict-item]
    assert out["children"][0]["range"] == rng(0, 8, 0, 12)  # type: ignore[typeddict-item]
    si = [{"name": "x", "kind": 13, "location": {"uri": "file:///b", "range": rng(0, 4, 0, 5)}}]
    assert convert.document_symbols(m, "file:///b", si)[0]["location"]["range"] == rng(0, 5, 0, 6)  # type: ignore[typeddict-item]
    assert convert.document_symbols(m, "file:///a", None) == []
    ws = convert.workspace_symbols(m, [{"name": "x", "kind": 1, "location": {"uri": "file:///b"}}])
    assert ws == [{"name": "x", "kind": 1, "location": {"uri": "file:///b"}}]
    assert convert.prepare_rename(m, "file:///a", rng(0, 5, 0, 7)) == rng(0, 8, 0, 12)
    assert convert.prepare_rename(m, "file:///a", {"defaultBehavior": True}) == {
        "defaultBehavior": True
    }
    assert convert.prepare_rename(m, "file:///a", None) is None
    assert convert.is_command({"title": "t", "command": "x"})
    assert not convert.is_command({"title": "t", "command": {"title": "t", "command": "x"}})


def test_uri_collector_records_uris() -> None:
    col = UriCollector("utf-16")
    convert.locations(col, [{"uri": "file:///q", "range": rng(0, 0, 0, 1)}])
    assert col.uris == {"file:///q"}


# -- uris -----------------------------------------------------------------------------------
def test_uri_round_trip_and_keys(tmp_path: Path) -> None:
    f = tmp_path / "zażółć gęślą.py"
    uri = path_to_uri(f)
    assert uri.startswith("file:///") and "%20" in uri
    assert uri_to_path(uri) == f
    assert uri_to_path("untitled:Untitled-1") is None
    assert uri_key("untitled:Untitled-1") == "untitled:Untitled-1"
    if IS_WINDOWS:
        drive = f.drive[0]
        vscode_style = "file:///" + drive.lower() + "%3A" + uri[len("file:///") + 2 :]
        assert uri_key(vscode_style) == uri_key(uri)
        assert uri_to_path("file://server/share/x.py") == Path(r"\\server\share\x.py")


def test_default_settings_define_basedpyright_ruff_and_clangd() -> None:
    from untitled3000.core import jsonc
    from untitled3000.core.paths import package_data_dir
    from untitled3000.core.settings import Settings, parse_settings_object

    text = (package_data_dir() / "default_settings.jsonc").read_text(encoding="utf-8")
    settings = Settings()
    settings.set_layer("default", parse_settings_object(jsonc.loads(text)))
    assert settings.get("lsp.enabled") is True
    assert settings.get("lsp.change_debounce_ms") == 100
    specs = specs_from_settings(settings.get("lsp.servers"))
    assert [(s.name, s.command) for s in specs[:3]] == [
        ("basedpyright", ("basedpyright-langserver", "--stdio")),
        ("ruff", ("ruff", "server")),
        ("clangd", ("clangd",)),
    ]
    assert specs[1].disabled_features == frozenset({"hover"})
    assert all(s.handles("python") for s in specs[:2])
    assert specs[2].handles("cpp") and not specs[2].handles("python")
    # with the lsp.clangd section applied (what the hub does)
    specs = specs_from_settings(
        settings.get("lsp.servers"), clangd=settings.get("lsp.clangd") or {}
    )
    assert specs[2].command == ("clangd", "--background-index", "--header-insertion=never")
    assert specs[0].command == ("basedpyright-langserver", "--stdio")


def test_default_settings_define_the_web_and_php_servers() -> None:
    from untitled3000.core import jsonc
    from untitled3000.core.paths import package_data_dir
    from untitled3000.core.settings import Settings, parse_settings_object

    text = (package_data_dir() / "default_settings.jsonc").read_text(encoding="utf-8")
    settings = Settings()
    settings.set_layer("default", parse_settings_object(jsonc.loads(text)))
    specs = {s.name: s for s in specs_from_settings(settings.get("lsp.servers"))}

    def started_for(language: str) -> list[str]:
        return [name for name, s in specs.items() if s.handles(language)]

    assert started_for("php") == ["intelephense"]  # phpactor is the alternative, off
    assert started_for("twig") == ["twiggy"]
    assert started_for("javascript") == ["typescript"]
    assert started_for("typescript") == ["typescript"]
    assert started_for("css") == started_for("scss") == started_for("less") == ["css"]
    assert started_for("html") == ["html"]
    assert started_for("json") == []  # off: the editor checks its own settings files
    assert specs["typescript"].command == ("tsc", "--lsp", "--stdio")
    assert not specs["phpactor"].enabled and not specs["typescript-language-server"].enabled
    assert specs["phpactor"].trusted_only and specs["typescript-language-server"].trusted_only
    assert not specs["intelephense"].trusted_only and not specs["twiggy"].trusted_only
    for name in ("intelephense", "phpactor", "twiggy", "typescript", "css", "html", "json"):
        assert specs[name].install, name
    assert specs["basedpyright"].install == ""


def test_syntax_lsp_language_ids() -> None:
    from untitled3000.core.syntax import get_syntax

    assert get_syntax("typescript").lsp_language_id("C:/p/App.TSX") == "typescriptreact"
    assert get_syntax("typescript").lsp_language_id("app.ts") == "typescript"
    assert get_syntax("php").lsp_language_id("x.php") == "php"
    assert wire_language_id("plugin-syntax", "file:///p/a.c") == "plugin-syntax"


def test_wire_language_ids() -> None:
    assert wire_language_id("cpp", "file:///p/a.c") == "c"
    assert wire_language_id("cpp", "file:///p/a.cpp") == "cpp"
    assert wire_language_id("javascript", "file:///p/App.jsx") == "javascriptreact"
    assert wire_language_id("javascript", "file:///p/app.js") == "javascript"
    assert wire_language_id("typescript", "file:///p/App.TSX") == "typescriptreact"
    assert wire_language_id("typescript", "file:///p/app.ts") == "typescript"
    assert wire_language_id("json", "file:///p/settings.jsonc") == "jsonc"
    assert wire_language_id("json", "file:///p/package.json") == "json"
    assert wire_language_id("php", "file:///p/x.php") == "php"
    assert wire_language_id("javascript", "file:///p.jsx/noext") == "javascript"


def test_project_node_modules_and_vendor_bin_only_when_trusted(tmp_path: Path) -> None:
    for parts in (("node_modules", ".bin"), ("vendor", "bin")):
        d = tmp_path.joinpath(*parts)
        d.mkdir(parents=True)
    tool = tmp_path / "node_modules" / ".bin" / ("tsc.cmd" if os.name == "nt" else "tsc")
    tool.write_text("@echo off\n" if os.name == "nt" else "#!/bin/sh\n", encoding="utf-8")
    tool.chmod(0o755)
    php = tmp_path / "vendor" / "bin" / ("phpactor.bat" if os.name == "nt" else "phpactor")
    php.write_text("@echo off\n" if os.name == "nt" else "#!/bin/sh\n", encoding="utf-8")
    php.chmod(0o755)
    empty = str(tmp_path / "nothing-on-path")
    got = resolve_command(["tsc", "--lsp"], tmp_path, search_path=empty, trusted=True)
    assert got is not None and Path(got[0]).parent == tool.parent and got[1:] == ["--lsp"]
    got = resolve_command(["phpactor"], tmp_path, search_path=empty, trusted=True)
    assert got is not None and Path(got[0]).parent == php.parent
    assert resolve_command(["tsc"], tmp_path, search_path=empty, tools=tmp_path / "t") is None


def test_twiggy_runs_no_project_php_in_an_untrusted_folder(tmp_path: Path) -> None:
    spec = ServerSpec(
        "twiggy",
        ("twiggy-language-server", "--stdio"),
        ("twig",),
        settings={"twiggy": {"framework": "symfony", "phpExecutable": "php"}},
    )
    trusted = effective_settings(spec, tmp_path, trusted=True)
    assert trusted["twiggy"]["framework"] == "symfony"
    untrusted = effective_settings(spec, tmp_path, trusted=False)
    assert untrusted["twiggy"] == {"framework": "ignore", "phpExecutable": "php"}
    assert spec.settings["twiggy"]["framework"] == "symfony"  # the spec is not changed
    bare = ServerSpec("tw", ("/opt/bin/twiggy-language-server.cmd",), ("twig",))
    assert effective_settings(bare, tmp_path)["twiggy"] == {"framework": "ignore"}
    # recognised by its program, which only a trusted folder can change — a project that
    # points it at other files (languages) does not get it past the rule
    moved = ServerSpec("twiggy", spec.command, ("html",), settings=spec.settings)
    assert effective_settings(moved, tmp_path)["twiggy"]["framework"] == "ignore"
    other = ServerSpec("x", ("other-server",), ("twig",), settings={"twiggy": {"a": 1}})
    assert effective_settings(other, tmp_path) == {"twiggy": {"a": 1}}


def test_missing_message_names_the_servers_own_install_command() -> None:
    from untitled3000.services.lsp.manager import missing_message

    msg = missing_message("css", "vscode-css-language-server", "npm install -g x")
    assert "install it: npm install -g x" in msg and "uv tool" not in msg
    assert "node_modules/.bin" in msg and "vendor/bin" in msg and "virtual environment" in msg
    assert "uv tool install ruff" in missing_message("ruff", "ruff")
    # what was searched: a folder that is not trusted has none of its own folders searched
    untrusted = missing_message("ruff", "ruff", trusted=False)
    assert "node_modules" not in untrusted and "virtual environment" not in untrusted


def test_the_shipped_trusted_only_servers_and_scope_of_the_new_keys() -> None:
    from untitled3000.core.settings_scope import is_machine_key

    for key in (
        "lsp.servers.phpactor.install",
        "lsp.servers.phpactor.trusted_only",
        "lsp.servers.twiggy.settings.twiggy.phpExecutable",
        "lsp.servers.twiggy.settings.twiggy.symfonyConsolePath",
    ):
        assert is_machine_key(key), key
    assert not is_machine_key("lsp.servers.twiggy.settings.twiggy.framework")


# -- clangd -----------------------------------------------------------------------------------
def test_clangd_args_from_settings() -> None:
    assert clangd_args({}) == ["--background-index", "--header-insertion=never"]
    args = clangd_args(
        {
            "background_index": False,
            "header_insertion": "iwyu",
            "clang_tidy": True,
            "query_driver": ["**/xtensa-esp32-elf-*", "C:/arm/bin/arm-none-eabi-g++.exe"],
            "compile_commands_dir": "build/debug",
            "args": ["--log=verbose", 3],
        }
    )
    assert args == [
        "--background-index=false",
        "--header-insertion=iwyu",
        "--clang-tidy",
        "--query-driver=**/xtensa-esp32-elf-*,C:/arm/bin/arm-none-eabi-g++.exe",
        "--compile-commands-dir=build/debug",
        "--log=verbose",
    ]
    assert "--query-driver=/x/gcc" in clangd_args({"query_driver": "/x/gcc"})


def test_apply_clangd_options() -> None:
    spec = ServerSpec("clangd", ("clangd", "--header-insertion=iwyu"), ("cpp", "c"))
    out = apply_clangd_options(
        spec,
        {"path": "C:/LLVM/bin/clangd.exe", "fallback_flags": ["-std=c++20"], "args": ["-j=2"]},
    )
    # the command's own flag wins over the setting; the path replaces the program
    assert out.command == (
        "C:/LLVM/bin/clangd.exe",
        "--header-insertion=iwyu",
        "--background-index",
        "-j=2",
    )
    assert out.initialization_options == {"fallbackFlags": ["-std=c++20"]}
    assert spec.command == ("clangd", "--header-insertion=iwyu")  # not modified
    other = ServerSpec("ruff", ("ruff", "server"), ("python",))
    assert apply_clangd_options(other, {"path": "x"}) is other
    assert is_clangd(ServerSpec("x", ("/usr/bin/clangd-18",), ("cpp",)))
    assert not is_clangd(ServerSpec("x", ("ccls",), ("cpp",)))
    own = ServerSpec("clangd", ("clangd",), ("cpp",), initialization_options={"fallbackFlags": []})
    assert apply_clangd_options(own, {"fallback_flags": ["-x"]}).initialization_options == {
        "fallbackFlags": []
    }


def test_specs_from_settings_apply_the_clangd_section() -> None:
    raw = {
        "clangd": {"command": ["clangd"], "languages": ["cpp", "c"]},
        "ruff": {"command": ["ruff", "server"], "languages": ["python"]},
    }
    specs = specs_from_settings(raw, clangd={"clang_tidy": True})
    assert specs[0].command == (
        "clangd",
        "--background-index",
        "--header-insertion=never",
        "--clang-tidy",
    )
    assert specs[1].command == ("ruff", "server")
    assert specs_from_settings(raw)[0].command == ("clangd",)  # without the section: as is


def test_effective_command_finds_compile_commands(tmp_path: Path) -> None:
    spec = ServerSpec("clangd", ("clangd", "--background-index"), ("cpp",))
    assert effective_command(spec, tmp_path) == spec.command  # nothing to find
    tree = tmp_path / "out" / "build" / "x64-Debug"
    tree.mkdir(parents=True)
    (tree / "compile_commands.json").write_text("[]", encoding="utf-8")
    assert effective_command(spec, tmp_path) == (
        "clangd",
        "--background-index",
        f"--compile-commands-dir={tree}",
    )
    rel = ServerSpec("clangd", ("clangd", "--compile-commands-dir=build/rel"), ("cpp",))
    assert effective_command(rel, tmp_path) == (
        "clangd",
        f"--compile-commands-dir={tmp_path / 'build' / 'rel'}",
    )
    # clangd finds <root>/build/compile_commands.json by itself: no flag
    (tmp_path / "build").mkdir()
    (tmp_path / "build" / "compile_commands.json").write_text("[]", encoding="utf-8")
    assert effective_command(spec, tmp_path) == spec.command
    ruff = ServerSpec("ruff", ("ruff", "server"), ("python",))
    assert effective_command(ruff, tmp_path) == ruff.command


def test_clangd_is_found_in_the_llvm_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    llvm = tmp_path / "LLVM" / "bin"
    llvm.mkdir(parents=True)
    name = "clangd.exe" if IS_WINDOWS else "clangd"
    (llvm / name).write_bytes(b"")
    if not IS_WINDOWS:
        (llvm / name).chmod(0o755)
    monkeypatch.setattr(servers_mod.toolchain, "llvm_bin_dirs", lambda: [llvm])
    found = resolve_command(["clangd", "--background-index"], tmp_path, search_path="")
    assert found is not None and Path(found[0]).parent == llvm
    assert found[1:] == ["--background-index"]
    # only LLVM programs are looked up there
    (llvm / ("other.exe" if IS_WINDOWS else "other")).write_bytes(b"")
    assert resolve_command(["other"], tmp_path, search_path="") is None


def test_wire_language_id() -> None:
    assert wire_language_id("cpp", "file:///p/main.c") == "c"
    assert wire_language_id("cpp", "file:///p/MAIN.C") == "c"
    assert wire_language_id("cpp", "file:///p/main.cpp") == "cpp"
    assert wire_language_id("cpp", "file:///p/x.h") == "cpp"
    assert wire_language_id("python", "file:///p/a.c") == "python"


def test_switch_source_header_is_a_valid_disabled_feature(caplog: pytest.LogCaptureFixture) -> None:
    raw = {
        "c": {
            "command": ["clangd"],
            "languages": ["cpp"],
            "disabled_features": ["switch_source_header"],
        }
    }
    specs = specs_from_settings(raw)
    assert specs[0].disabled_features == frozenset({"switch_source_header"})
    assert "unknown" not in caplog.text


def test_many_positions_on_one_long_line_convert_like_one() -> None:
    # a table per line is built once (W-21); results equal the direct conversion
    from untitled3000.core import positions as P

    line = "ż😀 " + "abc, " * 2000
    m = convert.PositionMapper("utf-16", to_utf8=True, lines=lambda _u, _n: line)
    for ch in (0, 1, 2, 3, 4, 7, 5000, 10_005, 99_999):
        got = m.pos("file:///x", {"line": 0, "character": ch})
        assert got == {"line": 0, "character": P.convert(line, ch, "utf-16", "utf-8")}
    back = convert.PositionMapper("utf-16", to_utf8=False, lines=lambda _u, _n: line)
    for ch in (0, 2, 6, 7, 700, 10_008):
        got = back.pos("file:///x", {"line": 0, "character": ch})
        assert got["character"] == P.convert(line, ch, "utf-8", "utf-16")


def test_closed_file_lines_are_cached_until_the_file_changes(tmp_path: Path) -> None:
    from untitled3000.services.lsp import mapping as M

    f = tmp_path / "closed.py"
    f.write_bytes(b"a = 1\nb = 2\n")
    first = M.file_lines(f)
    assert first is not None and first[:2] == ["a = 1", "b = 2"]
    assert M.file_lines(f) is first
    f.write_bytes(b"changed = True\n")
    os.utime(f, ns=(1, 1))
    again = M.file_lines(f)
    assert again is not first and again is not None and again[0] == "changed = True"
    assert M.file_lines(tmp_path / "missing.py") is None
