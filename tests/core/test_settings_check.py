"""Settings validation (core/settings_check.py)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from untitled3000.core import jsonc
from untitled3000.core.settings import flatten
from untitled3000.core.settings_check import (
    ERROR,
    INFO,
    Schema,
    build_schema,
    check_settings_text,
    default_tree_from_text,
    resolve_theme_name,
    summary,
)
from untitled3000.core.syntax import all_syntaxes

DATA = Path(__file__).resolve().parents[2] / "src" / "untitled3000" / "data"
DEFAULT_TEXT = (DATA / "default_settings.jsonc").read_text(encoding="utf-8")
THEMES = {"untitled-dark", "untitled-light"}


@pytest.fixture(scope="module")
def schema() -> Schema:
    return build_schema(
        default_tree_from_text(DEFAULT_TEXT),
        plugin_tree={"line_tools": {"case_sensitive": True}},
        open_namespaces=["disabled_plugin"],
        syntaxes=[s.id for s in all_syntaxes()],
    )


def messages(text: str, schema: Schema, **kw: object) -> list[str]:
    return [p.message for p in check_settings_text(text, schema, theme_names=THEMES, **kw)]  # type: ignore[arg-type]


# -- no false positives -------------------------------------------------------------------------
def test_the_default_file_has_no_problems(schema: Schema) -> None:
    problems = check_settings_text(DEFAULT_TEXT, schema, theme_names=THEMES)
    # the only thing allowed: a namespace written twice (being merged in another change)
    assert [p for p in problems if p.code != "duplicate"] == []
    assert {p.key for p in problems} <= {"docker"}


def test_a_duplicated_namespace_still_counts_for_the_schema(schema: Schema) -> None:
    """Both "docker" blocks of the default file are known keys, whatever json.loads keeps."""
    assert schema.node(["docker", "docker_path"]) is not None
    assert schema.node(["docker", "python_packages_keep"]) is not None


def test_every_default_as_a_dotted_top_level_key(schema: Schema) -> None:
    tree = default_tree_from_text(DEFAULT_TEXT)
    syntax = tree.pop("syntax")
    flat = flatten(tree)
    assert len(flat) > 200
    text = json.dumps({**flat, "syntax": syntax}, indent=1)
    assert messages(text, schema) == []


def test_every_default_inside_a_syntax_section_and_a_syntax_file(schema: Schema) -> None:
    tree = default_tree_from_text(DEFAULT_TEXT)
    tree.pop("syntax")
    assert messages(json.dumps({"syntax": {"python": tree}}), schema) == []
    assert messages(json.dumps(tree), schema, kind="syntax") == []
    assert messages(json.dumps(flatten(tree)), schema, kind="syntax") == []


def test_open_sections_take_any_names(schema: Schema) -> None:
    text = """{
      "files": {"associations": {"*.mpy.txt": "python", "Jenkinsfile": "groovy"}},
      "lsp": {"servers": {"pylsp": {"command": ["pylsp"], "languages": ["python"],
                                    "settings": {"pylsp": {"plugins": {"x": 1}}},
                                    "initialization_options": {"a": [1]},
                                    "env": {"PYTHONPATH": "src"}}}},
      "terminal": {"profiles": {"py": {"name": "Python", "command": "python",
                                       "args": "-q", "env": {"A": "1"}, "service": "web"}}},
      "files.watch.force_polling": ["X:\\\\*"],
      "line_tools": {"case_sensitive": false},
      "disabled_plugin": {"anything": {"goes": 1}},
      "projects": {"pinned_roots": ["D:/p", {"path": "//wsl.localhost/U/srv", "name": "srv"}]},
      "editor.rulers": [80, 100],
      "theme": "light",
    }"""
    assert messages(text, schema) == []


def test_project_file_config_keys_are_not_settings(schema: Schema) -> None:
    text = """{
      "name": "demo", "exclude": ["node_modules"], "python": ".venv",
      "micropython": {"port": "COM7"}, "docker": {"service": "web"},
      "terminal": {"default_profile": "wsl"}, "my_plugin_section": {"x": 1},
      "claude": {"config_dir": "~/.claude-cp"},
      "review": {"critical_paths": ["src/auth/**"], "sensitive_calls": ["send_email"]},
      "settings": {"editor": {"tab_size": 2}, "lsp.clangd.query_driver": ["**/gcc"]},
      "syntax": {"python": {"editor": {"rulers": [88]}}},
    }"""
    assert messages(text, schema, kind="project") == []


def test_project_file_review_rules(schema: Schema) -> None:
    ok = '{"review": {"critical_paths": ["a/**"], "sensitive_calls": [], "test_paths": ["t"]}}'
    assert messages(ok, schema, kind="project") == []
    bad = """{"review": {"critical_paths": "a/**", "sensitive_calls": ["x", 3], "test_path": []}}"""
    problems = check_settings_text(bad, schema, kind="project")
    assert [(p.key, p.code) for p in problems] == [
        ("review.critical_paths", "type"),
        ("review.sensitive_calls", "type"),
        ("review.test_path", "unknown"),
    ]
    assert "did you mean `test_paths`" in problems[2].message
    problems = check_settings_text('{"review": []}', schema, kind="project")
    assert [(p.key, p.code) for p in problems] == [("review", "type")]


# -- Marcin's settings --------------------------------------------------------------------------
MARCIN = """{ "theme": "light",
  "lsp": {"enabled": true},
  "editor": { "rulers": [80, 100],
              "markdown": {"preview": {"layout": "side_by_side"}},
              "claude": { "prompt_presets": [ {"name": "Explain", "template": "…"} ],
                          "ask_template": "About {target}: ", "focus_terminal": false } } }"""


def test_misplaced_sections_point_to_the_right_place(schema: Schema) -> None:
    problems = check_settings_text(MARCIN, schema, theme_names=THEMES)
    assert [(p.line, p.col, p.code, p.key) for p in problems] == [
        (3, 14, "moved", "editor.markdown"),
        (4, 14, "moved", "editor.claude"),
    ]
    assert problems[0].message == (
        "`editor.markdown` is not a setting — did you mean the top-level `markdown` section? "
        "(`editor.markdown.preview.layout` → `markdown.preview.layout`)"
    )
    assert problems[1].message.startswith(
        "`editor.claude` is not a setting — did you mean the top-level `claude` section? "
        "(`editor.claude.prompt_presets` → `claude.prompt_presets`, "
    )
    assert "`editor.claude.focus_terminal` → `claude.focus_terminal`" in problems[1].message
    # the key is underlined: "markdown" with its quotes
    p = problems[0]
    assert MARCIN[p.start : p.end] == '"markdown"'


def test_a_missing_theme_is_reported_with_the_available_ones(schema: Schema) -> None:
    problems = check_settings_text(MARCIN, schema, theme_names={"untitled-dark"})
    (msg,) = [p.message for p in problems if p.code == "theme"]
    assert msg == (
        "theme `light` not found — did you mean `untitled-dark`? Available: untitled-dark "
        '("dark" / "light" work too); using untitled-dark'
    )
    assert messages('{"theme": "solarized"}', schema) == [
        "theme `solarized` not found. Available: untitled-dark, untitled-light "
        '("dark" / "light" work too); using untitled-dark'
    ]
    assert messages('{"theme": "Dark"}', schema) == []
    assert check_settings_text('{"theme": "x"}', schema, theme_names=None) == []


def test_theme_aliases() -> None:
    assert resolve_theme_name("light") == "untitled-light"
    assert resolve_theme_name(" Dark ") == "untitled-dark"
    assert resolve_theme_name("monokai") == "monokai"


# -- other findings -----------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("text", "want"),
    [
        (
            '{"editor": {"font_sise": 12}}',
            "`editor.font_sise` is not a setting — did you mean `editor.font_size`?",
        ),
        (
            '{"edtior.font_sise": 12}',
            "`edtior.font_sise` is not a setting — did you mean `editor.font_size`?",
        ),
        (
            '{"font_size": 13}',
            "`font_size` is not a setting here — did you mean `editor.font_size`?",
        ),
        ('{"editor": {"zzz": 1}}', "`editor.zzz` is not a setting (no such key in `editor`)"),
        ('{"zzz": 1}', "`zzz` is not a setting"),
        (
            '{"editor": {"font_size": "12"}}',
            "`editor.font_size` should be a number (default: 11), not a string",
        ),
        (
            '{"editor": {"word_wrap": "true"}}',
            "`editor.word_wrap` should be a boolean (default: false), not a string",
        ),
        (
            '{"git": 3}',
            '`git` is a section: it takes an object {"…": …}, not a number',
        ),
        (
            '{"syntax": {"pyhton": {}}}',
            "`syntax.pyhton`: `pyhton` is not a syntax id — did you mean `python`?",
        ),
        (
            '{"syntax": {"python": {"editor": {"tabsize": 2}}}}',
            "`syntax.python.editor.tabsize` is not a setting — did you mean "
            "`syntax.python.editor.tab_size`?",
        ),
        (
            '{"lsp": {"servers": {"mine": {"comand": ["x"]}}}}',
            "`lsp.servers.mine.comand` is not a setting — did you mean `lsp.servers.mine.command`?",
        ),
        (
            '{"editor": {"markdown.preview": {"layout": "tabs"}}}',
            "`editor.markdown.preview` is not a setting — did you mean the top-level "
            "`markdown.preview` section? (`editor.markdown.preview.layout` → "
            "`markdown.preview.layout`)",
        ),
        (
            '{"editor.rulers": [80], "editor.rulers": [100]}',
            "`editor.rulers` is set twice in this object — only the later one is read",
        ),
    ],
)
def test_findings(schema: Schema, text: str, want: str) -> None:
    assert messages(text, schema) == [want]


def test_claude_enabled_takes_auto_true_or_false(schema: Schema) -> None:
    for value in ('"auto"', "true", "false"):
        assert messages(f'{{"claude": {{"enabled": {value}}}}}', schema) == []
        assert messages(f'{{"claude.enabled": {value}}}', schema) == []
    assert messages('{"claude": {"enabled": "yes"}}', schema) == [
        '`claude.enabled` should be "auto", true or false, not "yes"'
    ]
    assert messages('{"claude": {"enabled": 1}}', schema) == [
        '`claude.enabled` should be a string (default: "auto"), not a number'
    ]


def test_null_and_numbers_are_lenient(schema: Schema) -> None:
    assert messages('{"editor": {"font_size": 10.5, "rulers": null}}', schema) == []


def test_a_nested_section_in_the_wrong_place_prefers_the_matching_one(schema: Schema) -> None:
    """terminal.claude and the top-level claude section both exist: the keys decide."""
    (msg,) = messages('{"editor": {"claude": {"quiet_ms": 500}}}', schema)
    assert "did you mean `terminal.claude`?" in msg
    (msg,) = messages('{"terminal": {"claude": {"focus_terminal": true}}}', schema)
    assert msg.startswith("`terminal.claude.focus_terminal` is not a setting here")
    assert "`claude.focus_terminal`" in msg


def test_project_file_findings(schema: Schema) -> None:
    text = """{
      "editor": {"tab_size": 2},
      "settings": {"editor": {"tab_sise": 2}, "syntax": {"json": {}}},
      "syntax": {"json": {"editor.tab_sise": 4}},
    }"""
    problems = check_settings_text(text, schema, kind="project")
    assert [(p.line, p.code, p.severity == INFO) for p in problems] == [
        (1, "moved", True),
        (2, "misspelled", False),
        (2, "moved", False),
        (3, "misspelled", False),
    ]
    assert problems[0].message == (
        "`editor` at the top of project.json is not a setting — did you mean "
        '`settings.editor` (inside the "settings" object)?'
    )
    assert problems[3].message == (
        "`syntax.json.editor.tab_sise` is not a setting — did you mean "
        "`syntax.json.editor.tab_size`?"
    )


def test_project_file_claude_takes_only_config_dir(schema: Schema) -> None:
    text = """{
      "claude": {"config_dir": "~/.claude-cp", "prompt_presets": []},
      "files": {"associations": {"*.u3kb": "json"}},
    }"""
    problems = check_settings_text(text, schema, kind="project")
    assert [(p.line, p.code, p.severity == INFO) for p in problems] == [
        (1, "moved", False),
        (2, "moved", True),
    ]
    assert problems[0].message == (
        "`claude.prompt_presets` at the top of project.json is not read — only `config_dir` "
        'is; did you mean `settings.claude.prompt_presets` (inside the "settings" object)?'
    )
    assert problems[1].message == (
        "`files` at the top of project.json is not a setting — did you mean "
        '`settings.files` (inside the "settings" object)?'
    )


def test_a_syntax_file(schema: Schema) -> None:
    assert (
        messages('{"editor": {"tab_size": 2}, "editor.word_wrap": true}', schema, kind="syntax")
        == []
    )
    assert messages('{"syntax": {}}', schema, kind="syntax") == ["`syntax` is not a setting"]


def test_a_parse_error_is_one_error_at_its_position(schema: Schema) -> None:
    (p,) = check_settings_text('{\n  "editor": {\n', schema)
    assert p.code == "parse" and p.severity == ERROR
    assert p.line == 2


def test_columns_are_utf8_bytes(schema: Schema) -> None:
    text = '{"editor": {"font_face": "Zażółć", "zzz": 1}}'
    (p,) = check_settings_text(text, schema)
    assert text[p.start : p.end] == '"zzz"'
    assert p.col == len(text[: p.start].encode("utf-8"))
    assert p.end_col - p.col == 5


def test_empty_and_comment_only_files(schema: Schema) -> None:
    assert check_settings_text("", schema) == []
    assert check_settings_text("// nothing yet\n{\n}\n", schema) == []
    assert check_settings_text("\ufeff{}", schema) == []


def test_default_tree_from_text_merges_duplicate_objects() -> None:
    tree = default_tree_from_text('{"a": {"x": 1}, "b": 2, "a": {"y": 2}}')
    assert tree == {"a": {"x": 1, "y": 2}, "b": 2}
    assert jsonc.loads('{"a": {"x": 1}, "a": {"y": 2}}') == {"a": {"y": 2}}  # what loads does


def test_summary() -> None:
    assert summary(1) == "settings: 1 problem — click to see"
    assert summary(3) == "settings: 3 problems — click to see"


def test_untrusted_project_reports_ignored_machine_settings(schema: Schema) -> None:
    text = """{
  "python": ".venv",
  "claude": {"config_dir": "~/.claude-x"},
  "settings": {
    "search.rg_path": "rg2",
    "git": {"path": "g", "gutter": false},
    "lsp.servers.md": {"command": ["x"], "languages": ["markdown"]}
  },
  "syntax": {"python": {"lsp.servers.ruff.env": {"A": "1"}}}
}"""
    trusted = check_settings_text(text, schema, kind="project", theme_names=THEMES)
    assert [p for p in trusted if p.code == "untrusted"] == []
    found = check_settings_text(text, schema, kind="project", theme_names=THEMES, trusted=False)
    ignored = [p for p in found if p.code == "untrusted"]
    assert sorted(p.key for p in ignored) == [
        "claude.config_dir",
        "git.path",
        "lsp.servers.md.command",
        "python",
        "search.rg_path",
        "syntax.python.lsp.servers.ruff.env",
    ]
    assert all("not trusted" in p.message and "Trust This Folder" in p.message for p in ignored)
    rg = next(p for p in ignored if p.key == "search.rg_path")
    assert text[rg.start : rg.end] == '"search.rg_path"'


def test_untrusted_project_reports_a_plugins_machine_setting(schema: Schema) -> None:
    from untitled3000.core.settings_scope import set_plugin_machine_keys

    text = '{"settings": {"line_tools.case_sensitive": false}}'
    quiet = check_settings_text(text, schema, kind="project", theme_names=THEMES, trusted=False)
    assert [p for p in quiet if p.code == "untrusted"] == []
    set_plugin_machine_keys("line_tools", ["line_tools.case_sensitive"])
    found = check_settings_text(text, schema, kind="project", theme_names=THEMES, trusted=False)
    ignored = [p for p in found if p.code == "untrusted"]
    assert [p.key for p in ignored] == ["line_tools.case_sensitive"]
    assert "is ignored" in ignored[0].message and "Trust This Folder" in ignored[0].message
    trusted = check_settings_text(text, schema, kind="project", theme_names=THEMES)
    assert [p for p in trusted if p.code == "untrusted"] == []


def test_the_turn_warning_limits_are_whole_numbers_from_zero(schema: Schema) -> None:
    for ok in ("0", "1000", "20.0"):
        assert messages(f'{{"review": {{"turn_warn_lines": {ok}}}}}', schema) == []
    for bad in ("-1", "2.5", "1e999", "1e12"):
        msgs = messages(f'{{"review": {{"turn_warn_files": {bad}}}}}', schema)
        assert len(msgs) == 1 and "whole number" in msgs[0], (bad, msgs)


def test_the_complexity_limits_are_whole_numbers_from_zero(schema: Schema) -> None:
    for key in ("complexity_min_increase", "complexity_warn"):
        assert messages(f'{{"review": {{"{key}": 3}}}}', schema) == []
        for bad in ("-1", "2.5", "1e12"):
            msgs = messages(f'{{"review": {{"{key}": {bad}}}}}', schema)
            assert len(msgs) == 1 and "whole number" in msgs[0], (key, bad, msgs)
