"""Sublime ``*.sublime-keymap`` → our keymap entries.

Three tables do the work:

* :func:`convert_key` — Sublime key names (``keypad_enter``, ``primary``, ``ctrl+?`` …) →
  our normalised keys;
* :data:`COMMANDS` — Sublime command + args → our command id + args, in order (the first
  matching rule wins, so specific ``args`` come before general ones);
* :func:`convert_context` — a binding's ``context`` → our ``when`` clause, where an
  equivalent context key exists. A binding with any context we cannot express is skipped
  (importing it without the condition would make the key fire where it should not).

Bindings for text commands get ``editor_focus`` (like our defaults), so text fields and the
file tree keep their native keys.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from untitled3000.core.importers.settings_import import SkippedItem
from untitled3000.core.keymap import Binding, KeymapError, normalize_key


class Unsupported(Exception):
    """``str(exc)`` is the reason the binding is skipped."""


# -- keys --------------------------------------------------------------------------------------
_KEY_NAMES = {
    "keypad_enter": "enter",
    "keypad_period": ".",
    "keypad_divide": "/",
    "keypad_multiply": "*",
    "keypad_minus": "-",
    "keypad_plus": "+",
    "context_menu": "contextmenu",
    "forward_slash": "/",
    "backquote": "`",
    "equals": "=",
    **{f"keypad{i}": str(i) for i in range(10)},
}
_UNSUPPORTED_KEYS = {"break", "clear", "sysreq", "pause_break", "insert_mode"}
# US layout: a shifted symbol is the unshifted key + shift (that is what the key hook sees)
_SHIFTED = {
    "~": "`",
    "!": "1",
    "@": "2",
    "#": "3",
    "$": "4",
    "%": "5",
    "^": "6",
    "&": "7",
    "(": "9",
    ")": "0",
    "_": "-",
    "{": "[",
    "}": "]",
    "|": "\\",
    ":": ";",
    '"': "'",
    "<": ",",
    ">": ".",
    "?": "/",
}


def convert_key(key: str, *, platform: str = "Windows") -> str:
    """One Sublime key (``ctrl+shift+keypad_enter``) → ours (``ctrl+shift+enter``)."""
    s = key.strip()
    if not s:
        raise Unsupported("empty key")
    if s == "+":
        parts = ["+"]
    elif s.endswith("++"):
        parts = [*s[:-2].split("+"), "+"]
    else:
        parts = s.split("+")
    *mods, main = parts
    out_mods: list[str] = []
    for m in mods:
        m = m.lower()
        if m == "primary":
            m = "super" if platform == "OSX" else "ctrl"
        elif m == "command":
            m = "super"
        out_mods.append(m)
    low = main if len(main) == 1 else main.lower()
    if low in _UNSUPPORTED_KEYS or low.startswith("browser_"):
        raise Unsupported(f"key {main!r} is not supported")
    if low in _KEY_NAMES:
        low = _KEY_NAMES[low]
    elif len(low) == 1 and low in _SHIFTED:
        low = _SHIFTED[low]
        out_mods.append("shift")
    elif len(low) == 1 and low.isalpha() and low.isupper():
        low = low.lower()
        out_mods.append("shift")
    try:
        return normalize_key("+".join([*dict.fromkeys(out_mods), low]))
    except KeymapError as e:
        raise Unsupported(str(e)) from None


# -- context → when -----------------------------------------------------------------------------
SCOPE_SYNTAX: dict[str, str] = {
    "source.python": "python",
    "source.json": "json",
    "text.html.markdown": "markdown",
    "source.toml": "toml",
    "source.yaml": "yaml",
    "source.ini": "ini",
    "text.html.basic": "html",
    "text.html": "html",
    "text.xml": "xml",
    "source.css": "css",
    "source.scss": "scss",
    "source.less": "less",
    "source.js": "javascript",
    "source.jsx": "javascript",
    "source.ts": "typescript",
    "source.tsx": "typescript",
    "embedding.php": "php",
    "source.php": "php",
    "text.html.twig": "twig",
    "source.c++": "cpp",
    "source.c": "cpp",
    "source.shell": "shell",
    "source.dosbatch": "batch",
    "source.powershell": "powershell",
    "source.sql": "sql",
    "source.makefile": "makefile",
    "source.diff": "diff",
    "text.git.ignore": "gitignore",
    "text.plain": "plain",
}


def _scope_syntax(scope: str) -> str | None:
    """Syntax for a base scope (``source.python``, also ``source.python.django``)."""
    best: tuple[int, str] | None = None
    for prefix, sid in SCOPE_SYNTAX.items():
        matches = scope == prefix or scope.startswith(prefix + ".")
        if matches and (best is None or len(prefix) > best[0]):
            best = (len(prefix), sid)
    return best[1] if best else None


def _selector_when(operand: Any, negate: bool) -> str:
    if not isinstance(operand, str) or not operand.strip():
        raise Unsupported(f"selector {operand!r}")
    syntaxes: list[str] = []
    for alt in re.split(r"[,|]", operand):
        alt = alt.strip()
        if not re.fullmatch(r"[\w.+-]+", alt):
            raise Unsupported(f"selector {operand!r} is more than a syntax (scope inside a file)")
        sid = _scope_syntax(alt)
        if sid is None:
            raise Unsupported(f"selector {alt!r} is not a syntax we know")
        if sid not in syntaxes:
            syntaxes.append(sid)
    op = "!=" if negate else "=="
    join = " && " if negate else " || "
    parts = [f"syntax {op} '{s}'" for s in syntaxes]
    return parts[0] if len(parts) == 1 else "(" + join.join(parts) + ")"


def _flag(name: str, value: bool) -> str:
    return name if value else f"!{name}"


_BOOL_KEYS = {
    "overlay_visible": "palette_visible",
    "overlay_has_focus": "palette_visible",
    "panel_visible": "find_panel_visible",
    "panel_has_focus": "find_panel_focus",
    "auto_complete_visible": "completion_visible",
}
_FIND_PANELS = {"find", "replace", "incremental_find"}


def _one_context(c: Any) -> str:
    if not isinstance(c, dict) or "key" not in c:
        raise Unsupported(f"bad context entry {c!r}")
    key = c["key"]
    op = c.get("operator", "equal")
    operand = c.get("operand", True)
    if op not in ("equal", "not_equal"):
        if key == "num_selections" and op == "greater_than" and operand == 1:
            return "has_multiple_selections"
        raise Unsupported(f"context {key!r} with operator {op!r}")
    neg = op == "not_equal"
    if key == "selector":
        return _selector_when(operand, neg)
    if key == "selection_empty" and isinstance(operand, bool):
        return _flag("has_selection", not (operand ^ neg))
    if key == "num_selections" and operand == 1:
        return _flag("has_multiple_selections", neg)
    if key in _BOOL_KEYS and isinstance(operand, bool):
        return _flag(_BOOL_KEYS[key], operand ^ neg)
    if key == "panel" and isinstance(operand, str):
        name = operand.removeprefix("output.")
        if name in _FIND_PANELS:
            return _flag("find_panel_visible", not neg)
        raise Unsupported(f"context panel == {operand!r}")
    if isinstance(key, str) and key.startswith("setting."):
        raise Unsupported(f"context {key!r} (a Sublime setting)")
    raise Unsupported(f"context {key!r} has no equivalent")


def convert_context(context: Any) -> str | None:
    """Sublime ``context`` list → ``when`` clause (``None`` = no condition)."""
    if context is None:
        return None
    if not isinstance(context, list):
        raise Unsupported(f"bad context {context!r}")
    parts = [_one_context(c) for c in context]
    parts = list(dict.fromkeys(parts))
    return " && ".join(parts) if parts else None


# -- commands ----------------------------------------------------------------------------------
Args = dict[str, Any]


@dataclass(frozen=True)
class CommandRule:
    source: str
    command: str
    match: Args = field(default_factory=dict)  # these Sublime args must be equal
    args: Args | Callable[[Args], Args] = field(default_factory=dict)
    editor: bool = False  # a text command: add editor_focus
    note: str = ""
    test: Callable[[Args], bool] | None = None  # extra condition on the Sublime args
    free: frozenset[str] = frozenset()  # other args allowed with any value
    defaults: Args = field(default_factory=dict)  # other args allowed with exactly this value

    def applies(self, args: Args) -> bool:
        if any(args.get(k) != v for k, v in self.match.items()):
            return False
        for k, v in args.items():
            if k in self.match or k in self.free:
                continue
            if k in self.defaults and self.defaults[k] == v:
                continue
            return False  # an argument that changes what the command does
        return self.test is None or self.test(args)

    def our_args(self, args: Args) -> Args:
        return self.args(args) if callable(self.args) else dict(self.args)


_MACRO = "res://Packages/Default/{}.sublime-macro"


def _layout(cols: int, rows: int) -> Callable[[Args], bool]:
    def test(a: Args) -> bool:
        return len(a.get("cols", [])) == cols + 1 and len(a.get("rows", [])) == rows + 1

    return test


def _index(a: Args) -> Args:
    return {"index": a.get("index", 0)}


def _R(  # table helper
    source: str, command: str, match: Args | None = None, *, free: Iterable[str] = (), **kw: Any
) -> CommandRule:
    return CommandRule(source, command, match or {}, free=frozenset(free), **kw)


COMMANDS: tuple[CommandRule, ...] = (
    # window / files
    _R("show_overlay", "palette.show_commands", {"overlay": "command_palette"}),
    *(
        _R(
            "show_overlay",
            "goto.anything",
            {"overlay": "goto", "text": c},
            args={"initial": c},
            free=("show_files",),
        )
        for c in "@:#"
    ),
    _R(
        "show_overlay",
        "goto.anything",
        {"overlay": "goto"},
        free=("show_files", "text"),
        test=lambda a: not a.get("text"),
    ),
    _R("goto_symbol_in_project", "goto.anything", args={"initial": "#"}),
    _R("new_file", "file.new"),
    _R("prompt_open_file", "file.open"),
    _R("prompt_open", "file.open"),
    _R("save", "file.save", free=("async",)),
    _R("prompt_save_as", "file.save_as"),
    _R("save_all", "file.save_all"),
    _R("close", "file.close"),
    _R("close_file", "file.close"),
    _R("close_all", "file.close_all"),
    _R("reopen_last_file", "file.reopen_closed", free=("source",)),
    _R("exit", "app.exit"),
    _R("prompt_open_folder", "project.open_folder"),
    _R("prompt_add_folder", "project.open_folder", note="opens the folder as the project"),
    _R("prompt_select_workspace", "project.switch"),
    _R("prompt_open_project_or_workspace", "project.switch"),
    _R("next_view", "view.next_tab"),
    _R("next_view_in_stack", "view.next_tab", note="tab order, not most-recently-used"),
    _R("prev_view", "view.prev_tab"),
    _R("prev_view_in_stack", "view.prev_tab", note="tab order, not most-recently-used"),
    _R("select_by_index", "view.select_tab", args=_index, free=("index",)),
    _R("select_last_tab", "view.select_tab", args={"index": -1}),
    _R("toggle_full_screen", "view.toggle_fullscreen"),
    _R("toggle_side_bar", "view.toggle_sidebar"),
    _R("toggle_minimap", "view.toggle_minimap"),
    _R("focus_side_bar", "sidebar.focus"),
    _R("increase_font_size", "view.font_bigger"),
    _R("decrease_font_size", "view.font_smaller"),
    _R("reset_font_size", "view.font_reset"),
    *(
        _R("set_layout", cmd, test=_layout(c, r), free=("cols", "rows", "cells"))
        for cmd, c, r in (
            ("view.unsplit_all", 1, 1),
            ("view.split_right", 2, 1),
            ("view.split_down", 1, 2),
        )
    ),
    _R("toggle_setting", "view.toggle_word_wrap", {"setting": "word_wrap"}),
    _R("toggle_setting", "view.toggle_line_numbers", {"setting": "line_numbers"}),
    _R("toggle_setting", "view.toggle_indent_guides", {"setting": "draw_indent_guides"}),
    _R(
        "edit_settings",
        "preferences.open_user_keymap",
        free=("base_file", "user_file", "default"),
        test=lambda a: "keymap" in str(a.get("base_file", "")),
    ),
    _R(
        "edit_settings",
        "preferences.open_user_settings",
        free=("base_file", "user_file", "default"),
        test=lambda a: str(a.get("base_file", "")).endswith("Preferences.sublime-settings"),
    ),
    # editing
    _R("undo", "editor.undo", editor=True),
    _R("redo", "editor.redo", editor=True),
    _R("redo_or_repeat", "editor.redo", editor=True),
    _R("cut", "editor.cut", editor=True),
    _R("copy", "editor.copy", editor=True),
    _R("paste", "editor.paste", editor=True),
    _R("select_all", "editor.select_all", editor=True),
    _R("find_all_under", "editor.find_all_under", editor=True),
    _R("find_under_expand", "editor.add_next_occurrence", editor=True),
    _R("find_under_expand_skip", "editor.skip_occurrence", editor=True),
    _R("soft_undo", "editor.undo_selection", editor=True),
    _R("select_lines", "editor.add_caret_above", {"forward": False}, editor=True),
    _R("select_lines", "editor.add_caret_below", {"forward": True}, editor=True),
    _R("single_selection", "editor.single_selection", editor=True),
    _R("toggle_comment", "editor.toggle_block_comment", {"block": True}, editor=True),
    _R("toggle_comment", "editor.toggle_comment", editor=True, defaults={"block": False}),
    _R("indent", "editor.indent", editor=True),
    _R("unindent", "editor.unindent", editor=True),
    _R("duplicate_line", "editor.duplicate_line", editor=True),
    _R("run_macro_file", "editor.delete_line", {"file": _MACRO.format("Delete Line")}, editor=True),
    _R(
        "run_macro_file",
        "editor.insert_line_after",
        {"file": _MACRO.format("Add Line")},
        editor=True,
    ),
    _R(
        "run_macro_file",
        "editor.insert_line_before",
        {"file": _MACRO.format("Add Line Before")},
        editor=True,
    ),
    _R("expand_selection", "editor.expand_selection_to_line", {"to": "line"}, editor=True),
    _R("swap_line_up", "editor.move_line_up", editor=True),
    _R("swap_line_down", "editor.move_line_down", editor=True),
    _R("join_lines", "editor.join_lines", editor=True),
    _R("upper_case", "editor.upper_case", editor=True),
    _R("lower_case", "editor.lower_case", editor=True),
    _R("fold", "editor.fold", editor=True),
    _R("unfold", "editor.unfold", editor=True),
    _R("unfold_all", "editor.unfold_all", editor=True),
    _R("fold_by_level", "editor.fold_all", {"level": 1}, editor=True, note="level 1 only"),
    # find
    _R("show_panel", "find.show", {"panel": "find"}, defaults={"reverse": False}),
    _R(
        "show_panel",
        "find.show",
        {"panel": "incremental_find"},
        defaults={"reverse": False},
        note="our find is incremental",
    ),
    _R("show_panel", "find.show_replace", {"panel": "replace"}, defaults={"reverse": False}),
    _R("show_panel", "find.in_files", {"panel": "find_in_files"}),
    _R("hide_panel", "find.close", free=("cancel",), note="closes the find panel"),
    _R("find_next", "find.next"),
    _R("find_prev", "find.prev"),
    _R("find_under", "find.find_under", editor=True),
    _R("find_under_prev", "find.find_under_prev", editor=True),
    _R("next_result", "find.next_result"),
    _R("prev_result", "find.prev_result"),
    # code intelligence (Sublime's own and the LSP package)
    _R("goto_definition", "lsp.goto_definition", editor=True),
    _R("goto_reference", "lsp.find_references", editor=True),
    _R("auto_complete", "lsp.complete", editor=True, test=lambda a: not a),
    _R("lsp_symbol_definition", "lsp.goto_definition", editor=True),
    _R("lsp_symbol_declaration", "lsp.goto_declaration", editor=True),
    _R("lsp_symbol_type_definition", "lsp.goto_type_definition", editor=True),
    _R("lsp_symbol_implementation", "lsp.goto_implementation", editor=True),
    _R("lsp_symbol_references", "lsp.find_references", editor=True),
    _R("lsp_symbol_rename", "lsp.rename", editor=True),
    _R("lsp_format_document", "lsp.format_document", editor=True),
    _R("lsp_format_document_range", "lsp.format_selection", editor=True),
    _R("lsp_hover", "lsp.hover", editor=True),
    _R("lsp_code_actions", "lsp.code_actions", editor=True),
    _R("lsp_signature_help_show", "lsp.signature_help", editor=True),
    _R("lsp_restart_server", "lsp.restart_servers"),
    # git (Sublime's incremental diff)
    _R("next_modification", "git.next_change"),
    _R("prev_modification", "git.prev_change"),
    _R("revert_hunk", "git.discard_hunk", editor=True),
)


def find_rule(command: str, args: Args) -> CommandRule | None:
    for rule in COMMANDS:
        if rule.source == command and rule.applies(args):
            return rule
    return None


def mapped_source_commands() -> list[str]:
    return sorted({r.source for r in COMMANDS})


# -- whole keymaps -----------------------------------------------------------------------------
@dataclass(frozen=True)
class ConvertedBinding:
    source: str  # short description of the Sublime binding
    entry: dict[str, Any]  # our keymap entry
    note: str = ""
    replaces: str | None = None  # command currently bound to the same keys + when


@dataclass
class KeymapConversion:
    bindings: list[ConvertedBinding] = field(default_factory=list)
    skipped: list[SkippedItem] = field(default_factory=list)


def describe(entry: Mapping[str, Any]) -> str:
    keys = entry.get("keys")
    keys_s = ", ".join(str(k) for k in keys) if isinstance(keys, list) else repr(keys)
    out = f"{keys_s} → {entry.get('command')}"
    if entry.get("args"):
        out += f" {entry['args']}"
    if entry.get("context"):
        out += " (with context)"
    return out


def _with_editor_focus(when: str | None) -> str:
    if not when:
        return "editor_focus"
    if "editor_focus" in when.split():
        return when
    return f"editor_focus && {when}"


def convert_keymap(
    obj: Any,
    *,
    existing: Iterable[Binding] = (),
    known_commands: Iterable[str] | None = None,
    platform: str = "Windows",
) -> KeymapConversion:
    """Translate a keymap list. ``existing`` (default + user bindings, lowest priority first)
    drops imports that are already bound the same way and names what a new one replaces;
    ``known_commands`` (registered ids) drops rules whose target command is not available."""
    out = KeymapConversion()
    if obj is None:
        return out
    if not isinstance(obj, list):
        out.skipped.append(SkippedItem("keymap", "the file must contain a list"))
        return out
    existing = list(existing)
    known = set(known_commands) if known_commands is not None else None
    seen: set[tuple[tuple[str, ...], str, str, str | None]] = set()
    for item in obj:
        if not isinstance(item, dict):
            out.skipped.append(SkippedItem(repr(item)[:60], "not a binding object"))
            continue
        what = describe(item)
        keys = item.get("keys")
        command = item.get("command")
        args = item.get("args") or {}
        if not isinstance(keys, list) or not keys or not isinstance(command, str):
            out.skipped.append(SkippedItem(what, "needs keys and a command"))
            continue
        if not isinstance(args, dict):
            out.skipped.append(SkippedItem(what, "args must be an object"))
            continue
        rule = find_rule(command, args)
        if rule is None:
            if any(r.source == command for r in COMMANDS):
                reason = f"no equivalent for {command!r} with these args"
            else:
                reason = f"no equivalent for the command {command!r}"
            out.skipped.append(SkippedItem(what, reason))
            continue
        if known is not None and rule.command not in known:
            out.skipped.append(SkippedItem(what, f"{rule.command} is not available"))
            continue
        try:
            our_keys = tuple(convert_key(str(k), platform=platform) for k in keys)
            when = convert_context(item.get("context"))
        except Unsupported as e:
            out.skipped.append(SkippedItem(what, str(e)))
            continue
        if rule.editor:
            when = _with_editor_focus(when)
        our_args = rule.our_args(args)
        sig = (our_keys, rule.command, repr(sorted(our_args.items())), when)
        if sig in seen:
            out.skipped.append(SkippedItem(what, "duplicate of an earlier binding in the file"))
            continue
        seen.add(sig)
        same_keys = [b for b in existing if b.keys == our_keys and b.when == when]
        current = same_keys[-1] if same_keys else None
        if current is not None and current.matches_command(rule.command, our_args):
            where = "your keymap" if current.source == "user" else "the default keymap"
            out.skipped.append(SkippedItem(what, f"already bound like this in {where}"))
            continue
        entry: dict[str, Any] = {"keys": list(our_keys), "command": rule.command}
        if our_args:
            entry["args"] = our_args
        if when:
            entry["when"] = when
        out.bindings.append(
            ConvertedBinding(what, entry, rule.note, current.command if current else None)
        )
    return out


def format_entry(entry: Mapping[str, Any]) -> str:
    """One-line keymap entry in the style of our default keymap."""
    parts = [f'"keys": {json.dumps(entry["keys"], ensure_ascii=False)}']
    parts.append(f'"command": {json.dumps(entry["command"])}')
    if entry.get("args"):
        parts.append(f'"args": {json.dumps(entry["args"], ensure_ascii=False)}')
    if entry.get("when"):
        parts.append(f'"when": {json.dumps(entry["when"], ensure_ascii=False)}')
    return "{ " + ", ".join(parts) + " }"


def keymap_files(platform: str) -> Sequence[str]:
    """User keymap file names Sublime reads on ``platform``, in load order."""
    return ("Default.sublime-keymap", f"Default ({platform}).sublime-keymap")
