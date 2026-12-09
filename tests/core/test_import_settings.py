from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from untitled3000.core import jsonc
from untitled3000.core.importers.settings_import import (
    KNOWN_UNMAPPED,
    SETTINGS_MAP,
    convert_settings,
    syntax_for,
)
from untitled3000.core.paths import package_data_dir
from untitled3000.core.settings import flatten, parse_settings_object


def mapped(obj: dict[str, Any], **kw: Any) -> dict[str, Any]:
    return {m.key: m.value for m in convert_settings(obj, **kw).mapped}


def skipped(obj: dict[str, Any], **kw: Any) -> dict[str, str]:
    return {s.what: s.reason for s in convert_settings(obj, **kw).skipped}


def test_every_target_is_a_real_setting() -> None:
    text = (package_data_dir() / "default_settings.jsonc").read_text(encoding="utf-8")
    ours = set(flatten(parse_settings_object(jsonc.loads(text)).general))
    assert {r.target for r in SETTINGS_MAP.values()} <= ours
    assert not set(SETTINGS_MAP) & set(KNOWN_UNMAPPED)


@pytest.mark.parametrize(
    ("key", "value", "ours", "expected"),
    [
        ("font_size", 13, "editor.font_size", 13),
        ("font_size", 10.5, "editor.font_size", 10.5),
        ("font_face", "Fira Code", "editor.font_face", "Fira Code"),
        ("tab_size", 2, "editor.tab_size", 2),
        ("translate_tabs_to_spaces", False, "editor.translate_tabs_to_spaces", False),
        ("word_wrap", True, "editor.word_wrap", True),
        ("rulers", [80, 120], "editor.rulers", [80, 120]),
        ("rulers", [[80, "dotted"], 100.0], "editor.rulers", [80, 100]),
        ("draw_white_space", "all", "editor.show_whitespace", True),
        ("draw_white_space", "none", "editor.show_whitespace", False),
        ("draw_white_space", ["selection"], "editor.show_whitespace", False),
        ("draw_white_space", ["all", "trailing"], "editor.show_whitespace", True),
        (
            "trim_trailing_white_space_on_save",
            True,
            "editor.trim_trailing_whitespace_on_save",
            True,
        ),
        (
            "trim_trailing_white_space_on_save",
            "none",
            "editor.trim_trailing_whitespace_on_save",
            False,
        ),
        (
            "trim_trailing_white_space_on_save",
            "not_on_caret",
            "editor.trim_trailing_whitespace_on_save",
            True,
        ),
        ("ensure_newline_at_eof_on_save", True, "editor.ensure_newline_at_eof_on_save", True),
        ("highlight_line", True, "editor.highlight_line", True),
        ("line_numbers", False, "editor.line_numbers", False),
        ("caret_style", "solid", "editor.caret_blink_ms", 0),
        ("caret_extra_width", 1, "editor.caret_width", 2),
        ("caret_extra_width", 9, "editor.caret_width", 3),
        ("fold_buttons", False, "editor.folding", False),
        ("draw_indent_guides", False, "editor.indent_guides", False),
        ("font_options", ["gdi", "no_bold"], "editor.technology", "gdi"),
        ("default_line_ending", "windows", "files.default_eol", "\r\n"),
        ("default_line_ending", "unix", "files.default_eol", "\n"),
        (
            "fallback_encoding",
            "Central European (Windows 1250)",
            "files.fallback_encoding",
            "cp1250",
        ),
        ("fallback_encoding", "Western (Windows 1252)", "files.fallback_encoding", "cp1252"),
        ("fallback_encoding", "Baltic (ISO 8859-13)", "files.fallback_encoding", "iso8859-13"),
        ("default_encoding", "UTF-8", "files.default_encoding", "utf-8"),
        ("mini_diff", "auto", "git.gutter", True),
        ("mini_diff", False, "git.gutter", False),
        ("hot_exit", "disabled", "session.hot_exit", False),
        ("hot_exit", "always", "session.hot_exit", True),
        ("atomic_save", False, "files.atomic_save", False),
        ("auto_complete", False, "lsp.auto_complete", False),
    ],
)
def test_mapping(key: str, value: Any, ours: str, expected: Any) -> None:
    assert mapped({key: value}) == {ours: expected}


@pytest.mark.parametrize(
    ("key", "value", "reason"),
    [
        ("word_wrap", "auto", "auto"),
        ("caret_style", "phase", "solid"),
        ("font_size", "big", "font size"),
        ("tab_size", 0, "outside"),
        ("draw_white_space", ["isolated"], "only all / none"),
        ("default_line_ending", "system", "system"),
        ("default_encoding", "UTF-8 with BOM", "no equivalent"),
        ("fallback_encoding", "Klingon", "not a known encoding"),
        ("rulers", "80", "list"),
        ("font_options", ["no_bold"], "gdi"),
        ("translate_tabs_to_spaces", "yes", "true / false"),
        ("ignored_packages", ["Vintage"], "Sublime packages"),
        ("folder_exclude_patterns", [".git"], "project"),
        ("some_plugin_option", 1, "no equivalent setting"),
    ],
)
def test_skipped_with_reason(key: str, value: Any, reason: str) -> None:
    result = convert_settings({key: value})
    assert result.mapped == []
    assert reason in skipped({key: value})[key]


def test_color_scheme_is_handed_to_the_caller() -> None:
    conv = convert_settings({"color_scheme": "Packages/X/Y.sublime-color-scheme"})
    assert conv.color_scheme == "Packages/X/Y.sublime-color-scheme"
    assert conv.mapped == [] and conv.skipped == []


def test_color_scheme_auto_uses_the_dark_variant() -> None:
    conv = convert_settings(
        {
            "color_scheme": "auto",
            "dark_color_scheme": "Mariana.sublime-color-scheme",
            "light_color_scheme": "Breakers.sublime-color-scheme",
        }
    )
    assert conv.color_scheme == "Mariana.sublime-color-scheme"
    assert conv.color_scheme_key == "dark_color_scheme"
    assert [s.what for s in conv.skipped] == ["light_color_scheme"]
    auto_only = convert_settings({"color_scheme": "auto"})
    assert auto_only.color_scheme is None and auto_only.skipped
    lone = convert_settings({"dark_color_scheme": "X"})
    assert "auto" in lone.skipped[0].reason


def test_per_syntax_color_scheme_is_skipped() -> None:
    conv = convert_settings({"color_scheme": "X", "tab_size": 2}, per_syntax=True)
    assert conv.color_scheme is None
    assert mapped({"tab_size": 2}, per_syntax=True) == {"editor.tab_size": 2}
    assert "per syntax" in conv.skipped[0].reason


@pytest.mark.parametrize(
    ("name", "sid"),
    [
        ("Python", "python"),
        ("JavaScript", "javascript"),
        ("TypeScriptReact", "typescript"),
        ("SCSS", "scss"),
        ("PHP", "php"),
        ("Twig", "twig"),
        ("C++", "cpp"),
        ("Markdown", "markdown"),
        ("MultiMarkdown", "markdown"),
        ("Batch File", "batch"),
        ("Shell-Unix-Generic", "shell"),
        ("Makefile", "makefile"),
        ("YAML", "yaml"),
        ("Plain text", "plain"),
        ("PowerShell", "powershell"),
        ("LSP", None),
        ("Package Control", None),
    ],
)
def test_syntax_names(name: str, sid: str | None) -> None:
    assert syntax_for(name) == sid


def test_user_guide_lists_every_mapping() -> None:
    guide = Path(__file__).resolve().parents[2] / "docs" / "user" / "importing-settings.md"
    text = guide.read_text(encoding="utf-8")
    missing = [k for k in [*SETTINGS_MAP, *KNOWN_UNMAPPED] if f"`{k}`" not in text]
    missing += [r.target for r in SETTINGS_MAP.values() if f"`{r.target}`" not in text]
    assert missing == [], "add these to docs/user/importing-settings.md"
