"""The settings schema (``core.settings_schema``) behind ``Settings.schema()`` of the plugin
API 1.6.0: one entry per setting in file order, JSON types, sections, machine scope, the
maps (``lsp.servers``, ``terminal.profiles``) as one entry with ``docs``, plugin settings."""

from __future__ import annotations

from typing import Any

import pytest

from untitled3000.core import jsonc
from untitled3000.core.paths import package_data_dir
from untitled3000.core.plugin_manifest import parse_manifest
from untitled3000.core.settings import flatten, parse_settings_object
from untitled3000.core.settings_schema import (
    SettingSpec,
    core_settings,
    default_file_settings,
    doc_path,
    escape_segment,
    json_type,
    plugin_settings,
)

TEXT = """{
  // --- appearance ---
  "theme": "dark", // colour theme
  "editor": {
    "font_size": 11, // size in points
    "line_height": 1.0, // a multiple of the font size
    "rulers": [], // columns
    "inline": {"a": 1}, // an object on one line
  },
  "files": {
    // --- editing --- (a note after the heading)
    "associations": {}, // globs to syntaxes
    "watch": {
      "poll_ms": 100, // how often
    },
  },
  "git": {
    "path": "", // the git program
  },
  "lsp": {
    // --- language servers ---
    "servers": { // the servers by name
      "py": {
        "command": ["pyls"], // its command line
        "settings": { // its own settings
          "x": 1, // deep
        },
        "nothing": null,
      },
    },
    "timeout": null, // no limit
  },
  "syntax": {
    "python": { "editor": { "font_size": 4 } },
  },
}
"""


def _by_key(specs: list[SettingSpec]) -> dict[str, SettingSpec]:
    return {s.key: s for s in specs}


def test_settings_in_file_order_with_types_sections_and_descriptions() -> None:
    specs = core_settings(TEXT)
    assert [s.key for s in specs] == [
        "theme",
        "editor.font_size",
        "editor.line_height",
        "editor.rulers",
        "editor.inline",
        "files.associations",
        "files.watch.poll_ms",
        "git.path",
        "lsp.servers",
        "lsp.timeout",
    ]
    by = _by_key(specs)
    assert by["theme"] == SettingSpec(
        "theme", "dark", "string", "colour theme", "appearance", "any", "core", {}
    )
    assert [by[k].type for k in by] == [
        "string",
        "integer",
        "number",
        "array",
        "object",
        "object",
        "integer",
        "string",
        "object",
        "null",
    ]
    assert by["editor.inline"].default == {"a": 1}  # inline object: one setting
    assert by["files.associations"].section == "editing"  # the note after it is dropped
    assert by["files.watch.poll_ms"].description == "how often"
    assert all(s.source == "core" for s in specs)


def test_a_map_is_one_setting_with_the_comments_inside_as_docs() -> None:
    servers = _by_key(core_settings(TEXT))["lsp.servers"]
    assert servers.default == {"py": {"command": ["pyls"], "settings": {"x": 1}, "nothing": None}}
    assert servers.description == "the servers by name"
    assert servers.section == "language servers"
    assert servers.docs == {
        "py.command": "its command line",
        "py.settings": "its own settings",
        "py.settings.x": "deep",
    }  # lines without a comment are left out
    assert servers.scope == "machine"  # lsp.servers.*.command lies inside


def test_machine_scope_follows_settings_scope() -> None:
    by = _by_key(core_settings(TEXT))
    assert by["git.path"].scope == "machine"
    assert by["editor.font_size"].scope == "any"
    assert by["lsp.timeout"].scope == "any"


def test_the_syntax_block_is_not_listed() -> None:
    assert not any(s.key.startswith("syntax") for s in core_settings(TEXT))


@pytest.mark.parametrize(
    ("value", "kind"),
    [
        (True, "boolean"),
        (0, "integer"),
        (1.5, "number"),
        ("", "string"),
        ([], "array"),
        ({}, "object"),
        (None, "null"),
    ],
)
def test_json_type(value: Any, kind: str) -> None:
    assert json_type(value) == kind


def test_doc_path_escapes_dots_and_backslashes() -> None:
    assert escape_segment("*.mpy.txt") == "*\\.mpy\\.txt"
    assert escape_segment("a\\b") == "a\\\\b"
    assert doc_path(["basedpyright", "settings"]) == "basedpyright.settings"
    assert doc_path(["files", "*.py", "x\\.y"]) == "files.*\\.py.x\\\\\\.y"


def test_plugin_settings_from_the_manifest() -> None:
    m = parse_manifest(
        {
            "name": "sql_client",
            "version": "1.0.0",
            "entry": "main:activate",
            "contributes": {
                "settings": {
                    "connections": {"default": [], "description": "saved connections"},
                    "psql": {"default": "psql", "description": "the program", "scope": "machine"},
                    "limits.rows": {"default": 500, "description": "rows per page"},
                }
            },
        }
    )
    specs = plugin_settings(m.name, m.settings)
    assert specs == [
        SettingSpec(
            "sql_client.connections", [], "array", "saved connections", "", "any", "sql_client"
        ),
        SettingSpec(
            "sql_client.psql", "psql", "string", "the program", "", "machine", "sql_client"
        ),
        SettingSpec(
            "sql_client.limits.rows", 500, "integer", "rows per page", "", "any", "sql_client"
        ),
    ]
    assert all(s.docs == {} for s in specs)


# -- the real default settings ------------------------------------------------------------------
def _default() -> tuple[SettingSpec, ...]:
    return default_file_settings(package_data_dir() / "default_settings.jsonc")


def test_every_default_setting_is_listed_once_with_a_description() -> None:
    specs = _default()
    keys = [s.key for s in specs]
    assert len(keys) == len(set(keys))
    assert [s.key for s in specs if not s.description] == []
    text = (package_data_dir() / "default_settings.jsonc").read_text(encoding="utf-8")
    leaves = flatten(parse_settings_object(jsonc.loads(text)).general)
    # every leaf of the defaults is a setting or lies inside one (a map)
    for leaf in leaves:
        assert any(leaf == k or leaf.startswith(k + ".") for k in keys), leaf


def test_the_named_entry_maps_of_the_defaults() -> None:
    by = _by_key(list(_default()))
    for key in ("lsp.servers", "terminal.profiles"):
        assert by[key].type == "object" and by[key].scope == "machine" and by[key].docs
        assert not any(k.startswith(key + ".") for k in by)  # one entry, nothing inside
    assert by["lsp.servers"].docs["basedpyright.settings"].startswith("the server's own")
    assert by["terminal.profiles"].docs["powershell.command"].startswith("the program")
    assert by["files.associations"].type == "object" and not by["files.associations"].docs
    assert by["editor.font_size"].scope == "any" and by["git.path"].scope == "machine"
    assert by["format.on_save"].section == "external formatters"  # the note after it dropped


def test_the_default_file_is_parsed_once() -> None:
    assert _default() is _default()
