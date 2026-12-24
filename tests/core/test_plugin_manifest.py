from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from untitled3000.core.plugin_manifest import (
    ActivationEvent,
    ManifestError,
    check_compatible,
    entry_file,
    load_manifest,
    parse_activation,
    parse_manifest,
    validate_plugin_dir,
)


def good(**over: Any) -> dict[str, Any]:
    m: dict[str, Any] = {
        "name": "demo",
        "version": "1.2.0",
        "entry": "main:activate",
        "min_editor_version": "0.0.1",
        "activation": ["on_startup", "on_command:demo.go", "on_syntax:python"],
        "contributes": {
            "commands": [
                {"id": "demo.go", "title": "Demo: Go", "kind": "text", "description": "Go."},
                {"id": "demo.hidden"},
            ],
            "keymap": [{"keys": ["Ctrl+Alt+G"], "command": "demo.go", "when": "editor_focus"}],
            "settings": {
                "colour": {"default": "red", "description": "a colour"},
                "deep.flag": {"default": True},
            },
            "menu": [{"menu": "&Edit", "command": "demo.go", "caption": "Go!"}],
        },
    }
    m.update(over)
    return m


def test_parse_full_manifest() -> None:
    m = parse_manifest(good())
    assert (m.name, m.version, m.entry_module, m.entry_function) == (
        "demo",
        "1.2.0",
        "main",
        "activate",
    )
    assert m.activation == (
        ActivationEvent("on_startup"),
        ActivationEvent("on_command", "demo.go"),
        ActivationEvent("on_syntax", "python"),
    )
    assert [c.id for c in m.commands] == ["demo.go", "demo.hidden"]
    assert m.commands[0].kind == "text" and m.commands[1].title is None
    assert m.keymap[0].keys == ("ctrl+alt+g",)
    assert m.menu[0].menu == "Edit" and m.menu[0].caption == "Go!"
    assert m.setting_defaults() == {"demo": {"colour": "red", "deep": {"flag": True}}}
    assert m.warnings == ()


def test_activation_matching() -> None:
    m = parse_manifest(good(activation=["on_syntax:markdown"]))
    assert m.activates_on("on_syntax", "markdown")
    assert not m.activates_on("on_syntax", "python")
    assert m.activates_on("on_command", "demo.hidden")  # contributed commands always do
    assert not m.activates_on("on_command", "other.cmd")
    assert not m.activates_on_startup()
    assert parse_manifest(good()).activates_on_startup()


@pytest.mark.parametrize("bad", ["on_tuesday", "on_command:", "on_syntax", "startup"])
def test_bad_activation_event(bad: str) -> None:
    with pytest.raises(ValueError):
        parse_activation(bad)


def test_every_problem_is_reported_at_once() -> None:
    obj = good(name="Bad Name", version="one", entry="nope", activation=["x"])
    obj["contributes"]["commands"].append({"id": "NoDot", "kind": "weird"})
    obj["contributes"]["keymap"].append({"keys": ["hyper+x"], "command": "demo.go"})
    obj["contributes"]["settings"]["Bad Key"] = {"default": 1}
    obj["contributes"]["settings"]["nodefault"] = {"description": "x"}
    obj["contributes"]["menu"].append({"command": "demo.go"})
    with pytest.raises(ManifestError) as e:
        parse_manifest(obj)
    text = " | ".join(e.value.problems)
    for fragment in (
        '"name"',
        '"version"',
        '"entry"',
        "unknown activation event",
        "NoDot",
        '"kind"',
        "hyper",
        "Bad Key",
        "nodefault",
        'needs "menu"',
    ):
        assert fragment in text, fragment


@pytest.mark.parametrize("order", [("a", "a.b"), ("a.b", "a")])
def test_a_setting_cannot_also_be_a_group(order: tuple[str, str]) -> None:
    obj = good()
    obj["contributes"]["settings"] = {k: {"default": 1} for k in order}
    with pytest.raises(ManifestError) as e:
        parse_manifest(obj)
    assert 'settings["a"]: is also the group of "a.b"' in " | ".join(e.value.problems)


@pytest.mark.parametrize("order", [("a", "a.b"), ("a.b", "a")])
def test_setting_defaults_never_raises_on_a_value_and_group_clash(
    order: tuple[str, str],
) -> None:
    import dataclasses

    from untitled3000.core.plugin_manifest import SettingContribution

    m = parse_manifest(good())
    m = dataclasses.replace(m, settings=tuple(SettingContribution(k, 1, "") for k in order))
    assert m.setting_defaults() == {"demo": {"a": {"b": 1}}}  # the group is kept


def test_duplicate_commands_and_bad_when() -> None:
    obj = good()
    obj["contributes"]["commands"].append({"id": "demo.go"})
    obj["contributes"]["keymap"][0]["when"] = "editor_focus &&"
    with pytest.raises(ManifestError) as e:
        parse_manifest(obj)
    assert any("duplicate" in p for p in e.value.problems)
    assert any("keymap[0]" in p for p in e.value.problems)


def test_unknown_keys_are_warnings() -> None:
    obj = good(homepage="https://x")
    obj["contributes"]["themes"] = []
    m = parse_manifest(obj)
    assert any("homepage" in w for w in m.warnings)
    assert any("themes" in w for w in m.warnings)


def test_not_an_object() -> None:
    with pytest.raises(ManifestError):
        parse_manifest([1, 2])


def test_compatibility() -> None:
    m = parse_manifest(good(min_editor_version="2.0.0"))
    assert check_compatible(m, "0.0.1") is not None
    assert check_compatible(m, "2.0.0") is None


def test_load_and_validate_dir(tmp_path: Path) -> None:
    d = tmp_path / "demo"
    d.mkdir()
    (d / "plugin.json").write_text(
        '// comments are fine\n{"name": "demo", "version": "1.0.0", "entry": "pkg.mod:run",}',
        encoding="utf-8",
    )
    m = load_manifest(d)
    assert entry_file(d, m) is None
    with pytest.raises(ManifestError, match="entry module"):
        validate_plugin_dir(d, editor_version="0.0.1")
    (d / "pkg" / "mod").mkdir(parents=True)
    (d / "pkg" / "mod" / "__init__.py").write_text("")
    assert entry_file(d, m) == d / "pkg" / "mod" / "__init__.py"
    assert validate_plugin_dir(d, editor_version="0.0.1").name == "demo"
    with pytest.raises(ManifestError, match='expected "other"'):
        validate_plugin_dir(d, editor_version="0.0.1", expected_name="other")


def test_missing_and_broken_manifest(tmp_path: Path) -> None:
    with pytest.raises(ManifestError, match=r"no plugin\.json"):
        load_manifest(tmp_path)
    (tmp_path / "plugin.json").write_text("{ nope", encoding="utf-8")
    with pytest.raises(ManifestError):
        load_manifest(tmp_path)


def test_setting_scope() -> None:
    obj = good()
    obj["contributes"]["settings"]["vice"] = {"default": "", "scope": "machine"}
    obj["contributes"]["settings"]["deep.prog"] = {"default": "", "scope": "project"}
    m = parse_manifest(obj)
    assert {s.key: s.scope for s in m.settings} == {
        "colour": "project",
        "deep.flag": "project",
        "vice": "machine",
        "deep.prog": "project",
    }
    assert m.machine_setting_keys() == ["demo.vice"]


@pytest.mark.parametrize("scope", ["global", "", 1, None])
def test_setting_scope_unknown_value_is_a_problem(scope: Any) -> None:
    obj = good()
    obj["contributes"]["settings"]["vice"] = {"default": "", "scope": scope}
    with pytest.raises(ManifestError) as e:
        parse_manifest(obj)
    assert 'settings["vice"]: "scope" must be "machine" or "project"' in " | ".join(
        e.value.problems
    )


# -- permissions (API 1.6.0) -------------------------------------------------------------------
def test_permissions_are_optional_and_parsed() -> None:
    assert parse_manifest(good()).permissions == ()
    m = parse_manifest(good(permissions=["settings.write_any"]))
    assert m.permissions == ("settings.write_any",)
    assert not m.warnings  # a known top-level key


@pytest.mark.parametrize(
    ("raw", "problem"),
    [
        ("settings.write_any", '"permissions" must be a list of strings, not "settings.write_any"'),
        ([1], "permissions[0]: must be a string, not 1"),
        (
            ["files.read_any"],
            'permissions[0]: "files.read_any" is not a permission (valid: "settings.write_any")',
        ),
        (
            ["settings.write_any", "settings.write_any"],
            'permissions[1]: "settings.write_any" is listed twice',
        ),
    ],
)
def test_bad_permissions_refuse_the_manifest(raw: Any, problem: str) -> None:
    with pytest.raises(ManifestError) as e:
        parse_manifest(good(permissions=raw))
    assert e.value.problems == [problem]


@pytest.mark.parametrize("name", ["git", "lsp", "terminal", "editor", "forge", "theme"])
def test_a_name_that_is_an_editor_settings_section_is_refused(name: str) -> None:
    with pytest.raises(ManifestError) as e:
        parse_manifest(good(name=name))
    assert "section of the editor's settings" in str(e.value)
    # a built-in plugin ships with the editor: no check (none is named like a section today)
    assert parse_manifest(good(name=name), builtin=True).name == name
    assert parse_manifest(good(name="demo")).name == "demo"


def test_manifest_is_read_as_plain_json_first_and_jsonc_still_works(tmp_path: Path) -> None:
    from untitled3000.core import jsonc

    plain = '{"name": "demo", "version": "1.0.0", "entry": "main:run"}'
    assert jsonc.loads_json_first(plain) == jsonc.loads(plain)
    commented = '\ufeff// c\n{"name": "demo", /* x */ "version": "1.0.0", "entry": "main:run",}'
    assert jsonc.loads_json_first(commented) == jsonc.loads(commented)
    assert jsonc.loads_json_first("") is None
    with pytest.raises(jsonc.JsoncError, match="NaN is not valid JSON"):
        jsonc.loads_json_first('{"a": NaN}')  # json.loads would accept it: refused as before
    with pytest.raises(jsonc.JsoncError):
        jsonc.loads_json_first("{ nope")
    (tmp_path / "plugin.json").write_text(commented, encoding="utf-8")
    assert load_manifest(tmp_path).name == "demo"


def test_a_large_language_pack_manifest_is_read_quickly(tmp_path: Path) -> None:
    """Startup reads every plugin.json: a pack with 300 languages and their tools (~200 KB)
    must stay cheap (plain JSON first). The bound is generous: a measurement, not a bench."""
    import json
    import time

    langs = [
        {"id": f"lang{i}", "name": f"Language {i}", "extensions": [f"x{i}", f"y{i}"],
         "line_comment": "#", "shebangs": [f"run{i}"]}
        for i in range(300)
    ]  # fmt: skip
    servers = [
        {"name": f"ls{i}", "command": ["${node}", f"${{plugin_dir}}/s{i}.js", "--stdio"],
         "languages": [f"lang{i}"], "settings": {f"k{j}": j for j in range(20)}}
        for i in range(300)
    ]  # fmt: skip
    obj = {
        "name": "big_pack",
        "version": "1.0.0",
        "min_editor_version": "0.10.0",
        "contributes": {"languages": langs, "lsp_servers": servers},
    }
    d = tmp_path / "big_pack"
    d.mkdir()
    (d / "plugin.json").write_text(json.dumps(obj, indent=2), encoding="utf-8")
    t0 = time.perf_counter()
    m = load_manifest(d)
    took = time.perf_counter() - t0
    assert len(m.pack.languages) == 300 and len(m.pack.servers) == 300
    assert took < 2.0, f"reading a 300-language pack manifest took {took:.3f} s"


def test_a_data_only_plugin_is_told_what_cannot_work_without_code() -> None:
    from untitled3000.core.plugin_manifest import parse_manifest

    m = parse_manifest({"name": "typo", "version": "1.0.0", "entyr": "main:activate"})
    assert any("the plugin does nothing" in w for w in m.warnings)
    m = parse_manifest(
        {
            "name": "toy",
            "version": "1.0.0",
            "min_editor_version": "0.10.0",
            "web": {"wasm": True},
            "contributes": {
                "languages": [{"id": "toy", "name": "Toy", "extensions": ["toy"]}],
                "panes": [{"id": "p", "title": "P"}],
                "keymap": [{"keys": ["ctrl+alt+t"], "command": "toy.run"},
                           {"keys": ["ctrl+alt+u"], "command": "edit.undo"}],
            },
        }
    )  # fmt: skip
    text = " | ".join(m.warnings)
    assert "does nothing" not in text
    assert '"contributes.panes" needs code' in text and '"web" needs code' in text
    assert '"toy.run" would be a command of this plugin' in text
    assert "edit.undo" not in text  # an editor command works without code


def test_pack_dependencies_are_parsed() -> None:
    m = parse_manifest(good(requires_packs=["cpp"], recommends_packs=["css", "php"]))
    assert m.requires_packs == ("cpp",)
    assert m.recommends_packs == ("css", "php")
    assert not any("requires_packs" in w for w in m.warnings)
    assert parse_manifest(good()).requires_packs == ()


def test_a_pack_in_both_lists_is_required_only() -> None:
    m = parse_manifest(good(requires_packs=["cpp"], recommends_packs=["cpp", "css"]))
    assert m.requires_packs == ("cpp",)
    assert m.recommends_packs == ("css",)
    assert any("both" in w or "requires_packs and recommends_packs" in w for w in m.warnings)


@pytest.mark.parametrize(
    "key, value, text",
    [
        ("requires_packs", "cpp", "must be a list"),
        ("requires_packs", ["Bad Name"], "not a plugin name"),
        ("recommends_packs", [3], "not a plugin name"),
        ("requires_packs", ["demo"], "cannot need itself"),
        ("recommends_packs", ["cpp", "cpp"], "listed twice"),
    ],
)
def test_bad_pack_dependencies(key: str, value: Any, text: str) -> None:
    with pytest.raises(ManifestError) as e:
        parse_manifest(good(**{key: value}))
    assert any(text in p for p in e.value.problems)


# == the "api" key: the Plugin API major the plugin is written for (API 1.11.0) =================
def test_api_defaults_to_1_and_accepts_1_and_2() -> None:
    assert parse_manifest(good()).api_major == 1
    assert parse_manifest(good(api=1)).api_major == 1
    m = parse_manifest(good(api=2))
    assert m.api_major == 2 and not m.warnings
    assert check_compatible(m, "0.11.0") is None


@pytest.mark.parametrize("bad", [0, -1, "two", 2.0, True, None, [2]])
def test_api_must_be_a_whole_number_from_1(bad: Any) -> None:
    with pytest.raises(ManifestError) as e:
        parse_manifest(good(api=bad))
    assert any('"api"' in p and "whole number" in p for p in e.value.problems)


def test_a_version_string_is_read_by_its_major() -> None:
    assert parse_manifest(good(api="1.8")).api_major == 1  # early packs wrote it so
    assert parse_manifest(good(api="2.0.0")).api_major == 2


def test_a_newer_api_major_is_refused_with_a_clear_message() -> None:
    m = parse_manifest(good(api=3))  # it parses; the editor refuses to run it
    assert m.api_major == 3
    why = check_compatible(m, "0.11.0")
    assert why is not None and '"api": 3' in why and "newer Untitled 3000" in why


def test_api_does_not_warn_as_an_unknown_key() -> None:
    assert not any("unknown key" in w for w in parse_manifest(good(api=2)).warnings)
