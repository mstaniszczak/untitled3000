from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from untitled3000.core import jsonc
from untitled3000.core.importers import keymap_import as km
from untitled3000.core.importers.keymap_import import Unsupported, convert_context, convert_key
from untitled3000.core.keymap import Binding, parse_bindings
from untitled3000.core.when import compile_when

ROOT_REF = Path(__file__).resolve().parents[2] / "docs" / "user" / "reference" / "commands.md"


@pytest.mark.parametrize(
    ("key", "expected"),
    [
        ("ctrl+shift+p", "ctrl+shift+p"),
        ("shift+ctrl+P", "ctrl+shift+p"),
        ("ctrl+keypad_enter", "ctrl+enter"),
        ("keypad5", "5"),
        ("ctrl+keypad_plus", "ctrl++"),
        ("ctrl++", "ctrl++"),
        ("ctrl+equals", "ctrl+="),
        ("ctrl+?", "ctrl+shift+/"),
        ("alt+:", "alt+shift+;"),
        ("ctrl+shift+{", "ctrl+shift+["),
        ("primary+s", "ctrl+s"),
        ("context_menu", "contextmenu"),
        ("f12", "f12"),
        ("super+alt+up", "alt+super+up"),
    ],
)
def test_keys(key: str, expected: str) -> None:
    assert convert_key(key) == expected


def test_primary_on_macos_is_super() -> None:
    assert convert_key("primary+s", platform="OSX") == "super+s"


@pytest.mark.parametrize("key", ["ctrl+break", "browser_back", "hyper+x", ""])
def test_unsupported_keys(key: str) -> None:
    with pytest.raises(Unsupported):
        convert_key(key)


@pytest.mark.parametrize(
    ("context", "when"),
    [
        (None, None),
        ([], None),
        ([{"key": "selection_empty", "operand": True, "match_all": True}], "!has_selection"),
        ([{"key": "selection_empty", "operator": "equal", "operand": False}], "has_selection"),
        ([{"key": "selection_empty", "operator": "not_equal", "operand": True}], "has_selection"),
        (
            [{"key": "num_selections", "operator": "equal", "operand": 1}],
            "!has_multiple_selections",
        ),
        (
            [{"key": "num_selections", "operator": "not_equal", "operand": 1}],
            "has_multiple_selections",
        ),
        (
            [{"key": "num_selections", "operator": "greater_than", "operand": 1}],
            "has_multiple_selections",
        ),
        ([{"key": "overlay_visible"}], "palette_visible"),
        ([{"key": "overlay_visible", "operand": False}], "!palette_visible"),
        ([{"key": "panel_visible", "operand": True}], "find_panel_visible"),
        ([{"key": "panel", "operand": "find"}], "find_panel_visible"),
        ([{"key": "panel_has_focus"}], "find_panel_focus"),
        ([{"key": "auto_complete_visible"}], "completion_visible"),
        ([{"key": "selector", "operand": "source.python"}], "syntax == 'python'"),
        ([{"key": "selector", "operand": "source.python.django"}], "syntax == 'python'"),
        ([{"key": "selector", "operand": "source.js, source.jsx"}], "syntax == 'javascript'"),
        (
            [{"key": "selector", "operand": "source.js, source.ts"}],
            "(syntax == 'javascript' || syntax == 'typescript')",
        ),
        ([{"key": "selector", "operand": "text.html.twig"}], "syntax == 'twig'"),
        (
            [{"key": "selector", "operand": "source.python | text.html.markdown"}],
            "(syntax == 'python' || syntax == 'markdown')",
        ),
        (
            [{"key": "selector", "operator": "not_equal", "operand": "source.python, source.json"}],
            "(syntax != 'python' && syntax != 'json')",
        ),
        (
            [
                {"key": "selection_empty", "operand": False},
                {"key": "selector", "operand": "source.c++"},
            ],
            "has_selection && syntax == 'cpp'",
        ),
    ],
)
def test_contexts(context: Any, when: str | None) -> None:
    assert convert_context(context) == when
    if when:
        compile_when(when)  # valid in our language


@pytest.mark.parametrize(
    ("context", "reason"),
    [
        ([{"key": "preceding_text", "operator": "regex_contains", "operand": "x$"}], "operator"),
        ([{"key": "following_text", "operand": "x"}], "no equivalent"),
        ([{"key": "setting.auto_match_enabled"}], "Sublime setting"),
        ([{"key": "selector", "operand": "source.python string"}], "more than a syntax"),
        ([{"key": "selector", "operand": "source.haskell"}], "not a syntax we know"),
        ([{"key": "panel", "operand": "console"}], "panel"),
        ([{"operand": 1}], "bad context"),
        ({"key": "x"}, "bad context"),
    ],
)
def test_unsupported_contexts(context: Any, reason: str) -> None:
    with pytest.raises(Unsupported, match=reason):
        convert_context(context)


def test_every_target_command_exists() -> None:
    text = ROOT_REF.read_text(encoding="utf-8")
    for rule in km.COMMANDS:
        assert f"`{rule.command}`" in text, rule.command


def b(item: dict[str, Any], **kw: Any) -> km.KeymapConversion:
    return km.convert_keymap([item], **kw)


@pytest.mark.parametrize(
    ("item", "entry"),
    [
        (
            {"keys": ["ctrl+alt+d"], "command": "find_under_expand"},
            {
                "keys": ["ctrl+alt+d"],
                "command": "editor.add_next_occurrence",
                "when": "editor_focus",
            },
        ),
        (
            {"keys": ["alt+1"], "command": "select_by_index", "args": {"index": 3}},
            {"keys": ["alt+1"], "command": "view.select_tab", "args": {"index": 3}},
        ),
        (
            {
                "keys": ["ctrl+r"],
                "command": "show_overlay",
                "args": {"overlay": "goto", "text": "@"},
            },
            {"keys": ["ctrl+r"], "command": "goto.anything", "args": {"initial": "@"}},
        ),
        (
            {
                "keys": ["ctrl+p"],
                "command": "show_overlay",
                "args": {"overlay": "goto", "show_files": True},
            },
            {"keys": ["ctrl+p"], "command": "goto.anything"},
        ),
        (
            {"keys": ["ctrl+/"], "command": "toggle_comment", "args": {"block": True}},
            {"keys": ["ctrl+/"], "command": "editor.toggle_block_comment", "when": "editor_focus"},
        ),
        (
            {"keys": ["ctrl+s"], "command": "save", "args": {"async": True}},
            {"keys": ["ctrl+s"], "command": "file.save"},
        ),
        (
            {
                "keys": ["alt+shift+2"],
                "command": "set_layout",
                "args": {
                    "cols": [0.0, 0.5, 1.0],
                    "rows": [0.0, 1.0],
                    "cells": [[0, 0, 1, 1], [1, 0, 2, 1]],
                },
            },
            {"keys": ["alt+shift+2"], "command": "view.split_right"},
        ),
        (
            {
                "keys": ["ctrl+k", "ctrl+u"],
                "command": "upper_case",
                "context": [{"key": "selection_empty", "operand": False}],
            },
            {
                "keys": ["ctrl+k", "ctrl+u"],
                "command": "editor.upper_case",
                "when": "editor_focus && has_selection",
            },
        ),
        (
            {
                "keys": ["f12"],
                "command": "lsp_symbol_definition",
                "context": [{"key": "selector", "operand": "source.python"}],
            },
            {
                "keys": ["f12"],
                "command": "lsp.goto_definition",
                "when": "editor_focus && syntax == 'python'",
            },
        ),
        (
            {
                "keys": ["ctrl+,"],
                "command": "edit_settings",
                "args": {"base_file": "${packages}/Default/Preferences.sublime-settings"},
            },
            {"keys": ["ctrl+,"], "command": "preferences.open_user_settings"},
        ),
    ],
)
def test_bindings(item: dict[str, Any], entry: dict[str, Any]) -> None:
    conv = b(item)
    assert [x.entry for x in conv.bindings] == [entry], conv.skipped
    parse_bindings([entry], source="test")  # a valid binding of ours


@pytest.mark.parametrize(
    ("item", "reason"),
    [
        ({"keys": ["ctrl+b"], "command": "build"}, "no equivalent for the command 'build'"),
        (
            {"keys": ["ctrl+pagedown"], "command": "next_view", "args": {"extend": True}},
            "with these args",
        ),
        (
            {"keys": ["f12"], "command": "goto_definition", "args": {"side_by_side": True}},
            "with these args",
        ),
        ({"keys": ["ctrl+break"], "command": "save"}, "not supported"),
        (
            {
                "keys": ["tab"],
                "command": "indent",
                "context": [{"key": "text", "operator": "regex_contains", "operand": "x"}],
            },
            "operator",
        ),
        ({"keys": "ctrl+x", "command": "cut"}, "needs keys"),
        ({"keys": ["ctrl+x"], "command": "cut", "args": [1]}, "args must be an object"),
    ],
)
def test_skipped_bindings(item: dict[str, Any], reason: str) -> None:
    conv = b(item)
    assert conv.bindings == []
    assert reason in conv.skipped[0].reason


def test_existing_bindings_are_not_imported_twice_and_replacements_are_named() -> None:
    existing = [
        Binding(("ctrl+d",), "editor.add_next_occurrence", {}, "editor_focus", "default"),
        Binding(("ctrl+k", "ctrl+w"), "file.close", {}, None, "user"),
    ]
    conv = km.convert_keymap(
        [
            {"keys": ["ctrl+d"], "command": "find_under_expand"},
            {"keys": ["ctrl+k", "ctrl+w"], "command": "close_all"},
            {"keys": ["ctrl+k", "ctrl+w"], "command": "close_all"},
        ],
        existing=existing,
    )
    assert "default keymap" in conv.skipped[0].reason
    assert [x.replaces for x in conv.bindings] == ["file.close"]
    assert "duplicate" in conv.skipped[1].reason


def test_unknown_target_commands_are_skipped() -> None:
    conv = b({"keys": ["ctrl+x"], "command": "cut"}, known_commands=["editor.copy"])
    assert "not available" in conv.skipped[0].reason


def test_keymap_must_be_a_list() -> None:
    assert km.convert_keymap({"keys": []}).skipped[0].reason == "the file must contain a list"
    assert km.convert_keymap(None).bindings == []
    assert "not a binding" in km.convert_keymap([1]).skipped[0].reason


def test_format_entry_round_trips() -> None:
    entry = {"keys": ["ctrl+k", "ctrl+w"], "command": "x.y", "args": {"a": "ü"}, "when": "a && b"}
    line = km.format_entry(entry)
    expected = (
        '{ "keys": ["ctrl+k", "ctrl+w"], "command": "x.y", "args": {"a": "ü"}, "when": "a && b" }'
    )
    assert line == expected
    assert jsonc.loads(line) == entry


def test_user_guide_lists_every_mapped_command() -> None:
    guide = (ROOT_REF.parents[1] / "importing-settings.md").read_text(encoding="utf-8")
    missing = sorted({r.source for r in km.COMMANDS if f"`{r.source}`" not in guide})
    assert missing == [], "add these to docs/user/importing-settings.md"
