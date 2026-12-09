"""Sublime ``*.sublime-settings`` → our settings (a mapping table + converters).

:data:`SETTINGS_MAP` lists every Sublime preference we translate: the target key path in our
settings tree and a converter (value → our value, or :class:`Skip` with a reason when this
particular value has no equivalent). :data:`KNOWN_UNMAPPED` gives a specific reason for
well-known Sublime keys that have no counterpart; any other key is reported as
"no equivalent". ``color_scheme`` is handled by the caller (it becomes a converted theme).

Per-syntax files (``Python.sublime-settings``) map onto our syntax ids through
:func:`syntax_for`.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from untitled3000.core.syntax import all_syntaxes


class Skip(Exception):
    """This value cannot be imported; ``str(exc)`` is the reason shown in the preview."""


@dataclass(frozen=True)
class Rule:
    target: str  # dotted key in our settings tree
    convert: Callable[[Any], Any]
    note: str = ""  # shown in the preview / docs when the mapping is approximate


@dataclass(frozen=True)
class MappedSetting:
    source_key: str
    source_value: Any
    key: str  # ours, dotted
    value: Any
    note: str = ""


@dataclass(frozen=True)
class SkippedItem:
    what: str  # Sublime key / binding / file
    reason: str


@dataclass
class SettingsConversion:
    mapped: list[MappedSetting] = field(default_factory=list)
    skipped: list[SkippedItem] = field(default_factory=list)
    color_scheme: str | None = None  # Sublime reference to resolve, if any
    color_scheme_key: str = "color_scheme"  # which key gave it (dark_color_scheme for "auto")


# -- converters --------------------------------------------------------------------------------
def _bool(v: Any) -> bool:
    if isinstance(v, bool):
        return v
    raise Skip(f"expected true / false, got {v!r}")


def _int(lo: int, hi: int) -> Callable[[Any], int]:
    def conv(v: Any) -> int:
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            raise Skip(f"expected a number, got {v!r}")
        n = round(v)
        if not lo <= n <= hi:
            raise Skip(f"{v!r} is outside {lo}..{hi}")
        return n

    return conv


def _font_size(v: Any) -> int | float:
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not 4 <= v <= 72:
        raise Skip(f"expected a font size, got {v!r}")
    return int(v) if float(v).is_integer() else float(v)


def _str(v: Any) -> str:
    if not isinstance(v, str) or not v.strip():
        raise Skip(f"expected a name, got {v!r}")
    return v


def _font_face(v: Any) -> str:
    if v == "":
        raise Skip("empty = Sublime's default font (ours stays)")
    return _str(v)


def _rulers(v: Any) -> list[int]:
    """``[80, 120]``; Sublime 4 also allows ``[[80, "solid"], …]`` and floats."""
    if not isinstance(v, list):
        raise Skip(f"expected a list, got {v!r}")
    out: list[int] = []
    for r in v:
        col = r[0] if isinstance(r, list) and r else r
        if isinstance(col, bool) or not isinstance(col, (int, float)):
            raise Skip(f"unsupported ruler {r!r}")
        out.append(round(col))
    return out


def _word_wrap(v: Any) -> bool:
    if v == "auto":
        raise Skip(
            '"auto" (wrap in prose syntaxes) — our defaults already wrap Markdown only; '
            "set editor.word_wrap per syntax"
        )
    return _bool(v)


def _white_space(v: Any) -> bool:
    """``draw_white_space``: ``"all"`` / ``"selection"`` / ``"none"`` or (Sublime 4) a list."""
    values = v if isinstance(v, list) else [v]
    if not all(isinstance(x, str) for x in values):
        raise Skip(f"unsupported value {v!r}")
    if "all" in values:
        return True
    if values in (["none"], ["selection"], []) or set(values) <= {"none", "selection"}:
        return False
    raise Skip(f"{v!r}: only all / none are supported (whitespace is shown everywhere or not)")


def _trim(v: Any) -> bool:
    """Bool, or Sublime 4's ``"none"`` / ``"all"`` / ``"not_on_caret"``."""
    if isinstance(v, bool):
        return v
    if v == "none":
        return False
    if v in ("all", "not_on_caret"):
        return True
    raise Skip(f"unsupported value {v!r}")


def _caret_style(v: Any) -> int:
    if v == "solid":
        return 0
    raise Skip(f'{v!r}: only "solid" (no blinking → editor.caret_blink_ms 0) has an equivalent')


def _caret_width(v: Any) -> int:
    n = _int(0, 10)(v)
    return max(1, min(3, 1 + n))


def _mini_diff(v: Any) -> bool:
    if v == "auto":
        return True
    return _bool(v)


def _hot_exit(v: Any) -> bool:
    if isinstance(v, bool):
        return v
    if v == "disabled":
        return False
    if v in ("always", "only_on_quit"):
        return True
    raise Skip(f"unsupported value {v!r}")


def _font_options(v: Any) -> str:
    if not isinstance(v, list):
        raise Skip(f"expected a list, got {v!r}")
    if "gdi" in v:
        return "gdi"
    if "directwrite" in v:
        return "directwrite"
    raise Skip(f"{v!r}: only gdi / directwrite have an equivalent (editor.technology)")


def _eol(v: Any) -> str:
    if v == "unix":
        return "\n"
    if v == "windows":
        return "\r\n"
    raise Skip(f'{v!r}: choose "unix" or "windows" (we have no "system" setting)')


_SOURCE_ENCODINGS = {
    "utf-8": "utf-8",
    "utf-8 with bom": None,  # ours: new files never get a BOM
    "western (windows 1252)": "cp1252",
    "central european (windows 1250)": "cp1250",
    "cyrillic (windows 1251)": "cp1251",
    "western (iso 8859-1)": "latin-1",
    "central european (iso 8859-2)": "iso8859-2",
    "dos (cp 437)": "cp437",
}


def _encoding(v: Any) -> str:
    if not isinstance(v, str):
        raise Skip(f"expected an encoding name, got {v!r}")
    key = v.strip().lower()
    if key in _SOURCE_ENCODINGS:
        out = _SOURCE_ENCODINGS[key]
        if out is None:
            raise Skip(f"{v!r} has no equivalent")
        return out
    m = re.search(r"\((windows|iso) ?(\d{3,4})(?:-(\d+))?\)", key)
    if m:
        if m.group(1) == "windows":
            return f"cp{m.group(2)}"
        if m.group(3):
            return f"iso{m.group(2)}-{m.group(3)}"
    raise Skip(f"{v!r} is not a known encoding name")


SETTINGS_MAP: dict[str, Rule] = {
    "font_face": Rule("editor.font_face", _font_face),
    "font_size": Rule("editor.font_size", _font_size),
    "font_options": Rule("editor.technology", _font_options, "only gdi / directwrite"),
    "line_numbers": Rule("editor.line_numbers", _bool),
    "highlight_line": Rule("editor.highlight_line", _bool),
    "caret_style": Rule("editor.caret_blink_ms", _caret_style, '"solid" → no blinking'),
    "caret_extra_width": Rule("editor.caret_width", _caret_width, "1 + extra width, 1 to 3 px"),
    "draw_indent_guides": Rule("editor.indent_guides", _bool),
    "draw_white_space": Rule("editor.show_whitespace", _white_space, '"all" → on, else off'),
    "word_wrap": Rule("editor.word_wrap", _word_wrap),
    "rulers": Rule("editor.rulers", _rulers, "columns only (ruler styles are dropped)"),
    "fold_buttons": Rule("editor.folding", _bool),
    "match_brackets": Rule("editor.match_brackets", _bool),
    "tab_size": Rule("editor.tab_size", _int(1, 16)),
    "translate_tabs_to_spaces": Rule("editor.translate_tabs_to_spaces", _bool),
    "auto_indent": Rule("editor.auto_indent", _bool),
    "smart_indent": Rule("editor.smart_indent", _bool),
    "trim_trailing_white_space_on_save": Rule("editor.trim_trailing_whitespace_on_save", _trim),
    "ensure_newline_at_eof_on_save": Rule("editor.ensure_newline_at_eof_on_save", _bool),
    "default_encoding": Rule("files.default_encoding", _encoding),
    "fallback_encoding": Rule("files.fallback_encoding", _encoding),
    "default_line_ending": Rule("files.default_eol", _eol),
    "atomic_save": Rule("files.atomic_save", _bool),
    "hot_exit": Rule("session.hot_exit", _hot_exit),
    "mini_diff": Rule("git.gutter", _mini_diff, '"auto" → on (diff against git)'),
    "auto_complete": Rule(
        "lsp.auto_complete", _bool, "completion pop-ups while typing come from language servers"
    ),
}

_NO_PROJECT = 'set it per project: "exclude" in .untitled/project.json'
KNOWN_UNMAPPED: dict[str, str] = {
    "theme": "Sublime's UI theme (.sublime-theme); our window follows the colour theme",
    "ignored_packages": "Sublime packages",
    "folder_exclude_patterns": _NO_PROJECT,
    "file_exclude_patterns": _NO_PROJECT,
    "binary_file_patterns": "binary files are detected automatically",
    "index_files": "Goto Anything symbols come from language servers",
    "close_deleted_files": 'use "Tab: Close Tabs With Deleted Files"',
    "always_show_minimap_viewport": "the minimap always shows its viewport",
    "show_encoding": "the status bar always shows the encoding",
    "show_line_endings": "the status bar always shows the line endings",
    "scroll_past_end": "not supported",
    "hardware_acceleration": "rendering uses DirectWrite (editor.technology)",
    "update_check": "Sublime only",
    "allow_git_home_dir": "Sublime only (git integration always follows the open files)",
    "bold_folder_labels": "the file tree style is fixed",
    "adaptive_dividers": "the window layout style is fixed",
    "spell_check": "no spell checking yet",
    "dictionary": "no spell checking yet",
    "remember_open_files": "sessions always restore the open tabs",
    "show_git_status": "git integration: git.enabled",
    "git_diff_target": "the gutter always compares with the staged (index) version",
}


_SYNTAX_ALIASES: dict[str, str] = {
    "python": "python",
    "json": "json",
    "json (sublime)": "json",
    "markdown": "markdown",
    "multimarkdown": "markdown",
    "markdown gfm": "markdown",
    "toml": "toml",
    "yaml": "yaml",
    "ini": "ini",
    "html": "html",
    "xml": "xml",
    "css": "css",
    "scss": "scss",
    "sass": "scss",
    "less": "less",
    "javascript": "javascript",
    "javascript (babel)": "javascript",
    "javascriptreact": "javascript",
    "jsx": "javascript",
    "typescript": "typescript",
    "typescriptreact": "typescript",
    "tsx": "typescript",
    "php": "php",
    "php source": "php",
    "twig": "twig",
    "html (twig)": "twig",
    "dotenv": "dotenv",
    "c++": "cpp",
    "c": "cpp",
    "c++11": "cpp",
    "arduino": "cpp",
    "shell-unix-generic": "shell",
    "bash": "shell",
    "shellscript": "shell",
    "batch file": "batch",
    "powershell": "powershell",
    "sql": "sql",
    "makefile": "makefile",
    "makefile (gnu)": "makefile",
    "diff": "diff",
    "dockerfile": "dockerfile",
    "git ignore": "gitignore",
    "plain text": "plain",
}


def syntax_for(source_name: str) -> str | None:
    """Our syntax id for a Sublime syntax name (the stem of a per-syntax settings file)."""
    key = source_name.strip().lower()
    if key in _SYNTAX_ALIASES:
        known = {s.id for s in all_syntaxes()}
        sid = _SYNTAX_ALIASES[key]
        return sid if sid in known else None
    for s in all_syntaxes():
        if key in (s.id.lower(), s.name.lower()):
            return s.id
    return None


def convert_settings(obj: Mapping[str, Any], *, per_syntax: bool = False) -> SettingsConversion:
    """Translate one settings object. ``per_syntax``: a ``<Syntax>.sublime-settings`` file
    (``color_scheme`` there is not supported — our themes are global)."""
    out = SettingsConversion()
    for key, value in obj.items():
        if key in ("color_scheme", "dark_color_scheme", "light_color_scheme"):
            if per_syntax:
                out.skipped.append(SkippedItem(key, "a colour scheme per syntax is not supported"))
            elif key == "color_scheme":
                if value == "auto":
                    dark = obj.get("dark_color_scheme")
                    if isinstance(dark, str) and dark:
                        out.color_scheme = dark
                        out.color_scheme_key = "dark_color_scheme"
                    else:
                        out.skipped.append(
                            SkippedItem(key, '"auto" without dark_color_scheme — nothing to use')
                        )
                elif isinstance(value, str) and value:
                    out.color_scheme = value
                else:
                    out.skipped.append(SkippedItem(key, f"unsupported value {value!r}"))
            elif obj.get("color_scheme") != "auto":
                out.skipped.append(SkippedItem(key, 'used only with "color_scheme": "auto"'))
            elif key == "light_color_scheme":
                out.skipped.append(SkippedItem(key, "the dark variant is imported"))
            continue
        rule = SETTINGS_MAP.get(key)
        if rule is None:
            reason = KNOWN_UNMAPPED.get(key, "no equivalent setting")
            out.skipped.append(SkippedItem(key, reason))
            continue
        try:
            converted = rule.convert(value)
        except Skip as e:
            out.skipped.append(SkippedItem(key, str(e)))
            continue
        out.mapped.append(MappedSetting(key, value, rule.target, converted, rule.note))
    return out
