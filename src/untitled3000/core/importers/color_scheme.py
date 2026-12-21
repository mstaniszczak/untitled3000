"""Sublime colour schemes (``.sublime-color-scheme``, ``.tmTheme``) → our theme JSONC.

Pipeline:

1. :func:`parse_color_scheme` / :func:`parse_tmtheme` — both give the
   ``.sublime-color-scheme`` shape: ``{"name", "variables", "globals", "rules": [{"scope",
   "foreground", "background", "font_style"}]}`` (tmTheme's camelCase globals become
   snake_case: ``lineHighlight`` → ``line_highlight``).
2. :func:`merge_override` — Sublime merges ``Packages/User/<same name>`` over a scheme
   (variables and globals updated, rules appended); so do we.
3. :func:`convert` — globals → our ``ui`` keys (:data:`GLOBALS_MAP`); every ``ui`` key of
   the base theme the scheme does not define is *derived* from its background / foreground
   / selection (chrome, palette, popups …) or, for semantic colours (git, diagnostics,
   debugger), taken from the base theme. Each of our syntax scopes gets the style of a
   representative Sublime scope stack (:data:`SCOPE_TARGETS`), resolved per property
   (foreground, background, font style) by the best-scoring rule, as Sublime does.
"""

from __future__ import annotations

import json
import plistlib
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from untitled3000.core.importers import selector
from untitled3000.core.importers.colors import BLACK, Color, ColorError, ColorParser, mix
from untitled3000.core.importers.resources import loads


class SchemeError(ValueError):
    pass


# -- parsing -----------------------------------------------------------------------------------
def parse_color_scheme(text: str, *, source: str = "<scheme>") -> dict[str, Any]:
    obj = loads(text, source=source)
    if not isinstance(obj, dict):
        raise SchemeError(f"{source}: a colour scheme must be an object")
    for key, kind in (("variables", dict), ("globals", dict), ("rules", list)):
        if key in obj and not isinstance(obj[key], kind):
            raise SchemeError(f"{source}: {key!r} has the wrong type")
    return obj


def _snake(name: str) -> str:
    return re.sub(r"(?<!^)(?=[A-Z])", "_", name).lower()


def parse_tmtheme(data: bytes, *, source: str = "<tmTheme>") -> dict[str, Any]:
    """A TextMate theme (XML plist) in the shape of a ``.sublime-color-scheme``."""
    try:
        plist = plistlib.loads(data)
    except Exception as e:  # plistlib raises several kinds (ExpatError, ValueError, …)
        raise SchemeError(f"{source}: not a valid plist: {e}") from None
    if not isinstance(plist, dict) or not isinstance(plist.get("settings"), list):
        raise SchemeError(f"{source}: no 'settings' list")
    globals_: dict[str, str] = {}
    rules: list[dict[str, Any]] = []
    for item in plist["settings"]:
        if not isinstance(item, dict) or not isinstance(item.get("settings"), dict):
            continue
        s = item["settings"]
        if "scope" not in item:
            if not globals_:
                globals_ = {_snake(k): v for k, v in s.items() if isinstance(v, str)}
            continue
        rule: dict[str, Any] = {"scope": str(item["scope"])}
        if "name" in item:
            rule["name"] = str(item["name"])
        for ours, theirs in (("foreground", "foreground"), ("background", "background")):
            if isinstance(s.get(theirs), str):
                rule[ours] = s[theirs]
        if isinstance(s.get("fontStyle"), str):
            rule["font_style"] = s["fontStyle"]
        rules.append(rule)
    return {"name": str(plist.get("name", "")), "globals": globals_, "rules": rules}


def merge_override(base: Mapping[str, Any], override: Mapping[str, Any]) -> dict[str, Any]:
    """Sublime's user override of a scheme: variables / globals updated, rules appended."""
    out = dict(base)
    out["variables"] = {**base.get("variables", {}), **override.get("variables", {})}
    out["globals"] = {**base.get("globals", {}), **override.get("globals", {})}
    out["rules"] = [*base.get("rules", []), *override.get("rules", [])]
    if override.get("name"):
        out["name"] = override["name"]
    return out


# -- mapping tables ----------------------------------------------------------------------------
GLOBALS_MAP: dict[str, tuple[str, ...]] = {
    "background": ("background",),
    "foreground": ("foreground",),
    "caret": ("caret",),
    "selection": ("selection",),
    "inactive_selection": ("selection_inactive",),
    "selection_foreground": ("selection_foreground",),
    "line_highlight": ("line_highlight",),
    "gutter": ("gutter_background", "fold_margin"),
    "gutter_foreground": ("gutter_foreground",),
    "gutter_foreground_highlight": ("gutter_active_foreground",),
    "invisibles": ("whitespace",),
    "guide": ("indent_guide",),
    "rulers": ("ruler",),
    "find_highlight": ("find_highlight",),
    "brackets_foreground": ("brace_match_fg",),
    "fold_marker": ("fold_marker",),
    "accent": ("palette_match", "popup_match"),
    "line_diff_added": ("git_added",),
    "line_diff_modified": ("git_modified",),
    "line_diff_deleted": ("git_deleted",),
}
# globals that are not colours or have no counterpart (not reported as unmapped colours)
IGNORED_GLOBALS = frozenset(
    {
        "selection_corner_style",
        "selection_corner_radius",
        "selection_border_width",
        "line_diff_width",
        "brackets_options",
        "bracket_contents_options",
        "tags_options",
        "block_caret_corner_style",
        "block_caret_corner_radius",
        "popup_css",
        "phantom_css",
        "sheet_css",
        "shadow_width",
        "font_style",
    }
)

# our scope → a representative Sublime scope stack (outermost first)
SCOPE_TARGETS: dict[str, str] = {
    "comment": "source.python comment.line.number-sign.python",
    "docstring": "source.python comment.block.documentation.python",
    "string": "source.python meta.string.python string.quoted.double.python",
    "fstring": "source.python meta.string.interpolated.python string.quoted.double.python",
    "number": "source.python constant.numeric.integer.decimal.python",
    "keyword": "source.python keyword.control.flow.python",
    "keyword2": "source.c++ storage.type.c++",
    "builtin": "source.python support.function.builtin.python",
    "class": "source.python meta.class.python entity.name.class.python",
    "function": "source.python meta.function.python entity.name.function.python",
    "decorator": "source.python meta.annotation.python variable.annotation.python",
    "operator": "source.python keyword.operator.arithmetic.python",
    "identifier": "source.python meta.generic-name.python",
    "tag": "text.html.basic meta.tag.block.any.html entity.name.tag.block.any.html",
    "attribute": "text.html.basic meta.tag.block.any.html entity.other.attribute-name.html",
    "heading": "text.html.markdown markup.heading.1.markdown",
    "emphasis": "text.html.markdown markup.italic.markdown",
    "strong": "text.html.markdown markup.bold.markdown",
    "link": "text.html.markdown meta.link.inline.markdown markup.underline.link.markdown",
    "code": "text.html.markdown markup.raw.inline.markdown",
    "preprocessor": "source.c++ meta.preprocessor.include.c++ keyword.control.import.include.c++",
    "regex": "source.js string.regexp.js",
    "invalid": "source.python invalid.illegal.python",
    "inserted": "source.diff markup.inserted.diff",
    "deleted": "source.diff markup.deleted.diff",
    "changed": "source.diff markup.changed.diff",
}

# ui keys that mean something (state, severity) — kept from the base theme unless the scheme
# sets them; they read well on dark and light backgrounds alike
_SEMANTIC_PREFIXES = ("diagnostic_", "git_", "debug_")
# ui keys whose absence means something (selected text keeps its syntax colours without
# ``selection_foreground``, as in Sublime): only set when the scheme sets them
_OPTIONAL_UI = frozenset({"selection_foreground"})


@dataclass
class ThemeConversion:
    theme: dict[str, Any]  # our theme object (name, dark, ui, scopes)
    mapped_globals: list[str] = field(default_factory=list)
    unmapped_globals: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def _derived(ui: dict[str, Color], accent: Color | None) -> dict[str, Color]:
    """ui colours computed from the scheme's own background / foreground / selection."""
    bg, fg = ui["background"], ui["foreground"]
    sel = ui.get("selection", mix(fg, bg, 0.25))
    chrome = mix(fg, bg, 0.06)
    muted = mix(fg, bg, 0.6)
    match = accent or ui.get("find_highlight") or mix(fg, bg, 0.8)
    d: dict[str, Color] = {
        "caret": fg,
        "selection": sel,
        "selection_inactive": mix(sel, bg, 0.6),
        "additional_selection": mix(sel, bg, 0.8),
        "line_highlight": mix(fg, bg, 0.06),
        "gutter_background": bg,
        "gutter_foreground": mix(fg, bg, 0.45),
        "gutter_active_foreground": mix(fg, bg, 0.85),
        "fold_margin": ui.get("gutter_background", bg),
        "fold_marker": mix(fg, bg, 0.5),
        "indent_guide": mix(fg, bg, 0.15),
        "whitespace": mix(fg, bg, 0.2),
        "brace_match_fg": match,
        "brace_match_bg": mix(sel, bg, 0.6),
        "brace_bad": Color(241, 76, 76),
        "ruler": mix(fg, bg, 0.12),
        "minimap_viewport": mix(fg, bg, 0.25),
        "find_highlight": mix(Color(215, 167, 59), bg, 0.85),
        "conflict_background": mix(Color(215, 167, 59), bg, 0.3),
        "conflict_foreground": fg,
        "info_background": mix(Color(56, 121, 217), bg, 0.3),
        "info_foreground": fg,
        "chrome_background": chrome,
        "chrome_foreground": mix(fg, bg, 0.8),
        "tab_active_background": bg,
        "tab_inactive_background": chrome,
        "tab_active_foreground": fg,
        "tab_inactive_foreground": muted,
        "palette_background": chrome,
        "palette_foreground": fg,
        "palette_selected": sel,
        "palette_match": match,
        "palette_hint": mix(fg, bg, 0.5),
        "status_background": chrome,
        "status_foreground": muted,
        "popup_background": mix(fg, bg, 0.04),
        "popup_foreground": fg,
        "popup_border": mix(fg, bg, 0.2),
        "popup_selected": sel,
        "popup_match": match,
        "popup_detail": mix(fg, bg, 0.55),
        "popup_highlight": ui.get("brace_match_fg", match),
        "git_conflict_ours": mix(Color(46, 160, 67), bg, 0.22),
        "git_conflict_theirs": mix(Color(31, 111, 235), bg, 0.22),
        "git_conflict_base": mix(fg, bg, 0.08),
        "git_conflict_marker": mix(fg, bg, 0.15),
        "git_blame": mix(fg, bg, 0.45),
        "git_tree_ignored": mix(fg, bg, 0.45),
        "tree_ignored": mix(fg, bg, 0.45),
        "debug_console_info": mix(fg, bg, 0.55),
        "diagnostic_hint": mix(fg, bg, 0.55),
        "diagnostic_unnecessary": mix(fg, bg, 0.5),
    }
    return d


def _font_style(value: Any) -> dict[str, bool]:
    words = set(str(value).split()) if value else set()
    out: dict[str, bool] = {}
    if "bold" in words:
        out["bold"] = True
    if "italic" in words:
        out["italic"] = True
    if words & {"underline", "stippled_underline", "squiggly_underline"}:
        out["underline"] = True
    return out


def _best(rules: list[dict[str, Any]], prop: str, stack: str, warnings: list[str]) -> Any:
    best: tuple[selector.Score, int] | None = None
    value: Any = None
    for i, rule in enumerate(rules):
        if prop not in rule:
            continue
        sel = rule.get("scope")
        if not isinstance(sel, str):
            continue
        try:
            sc = selector.score(sel, stack)
        except selector.SelectorError as e:
            msg = f"rule {rule.get('name') or sel!r}: {e}"
            if msg not in warnings:
                warnings.append(msg)
            continue
        if sc is None:
            continue
        if best is None or (sc, i) >= best:
            best = (sc, i)
            value = rule[prop]
    return value


def convert(
    scheme: Mapping[str, Any], *, name: str, base_theme: Mapping[str, Any]
) -> ThemeConversion:
    """Our theme object for ``scheme``; ``base_theme`` (a parsed theme JSONC object) supplies
    the ui keys to produce and the semantic colours a scheme does not define."""
    variables = scheme.get("variables") or {}
    globals_ = dict(scheme.get("globals") or {})
    rules = [r for r in scheme.get("rules") or [] if isinstance(r, dict)]
    parser = ColorParser({str(k): str(v) for k, v in variables.items()})
    warnings = parser.warnings
    conv = ThemeConversion(theme={})

    def color(value: Any, what: str, over: Color | None) -> Color | None:
        if isinstance(value, list) and value and isinstance(value[0], str):
            value = value[0]  # a Sublime 4 gradient (hashed colours): its first colour
        if not isinstance(value, str):
            warnings.append(f"{what}: not a colour: {value!r}")
            return None
        try:
            c = parser.parse(value)
        except ColorError as e:
            warnings.append(f"{what}: {e}")
            return None
        return c.over(over) if over is not None else c

    base_ui = {k: v for k, v in (base_theme.get("ui") or {}).items() if isinstance(v, str)}
    bg = color(globals_.get("background", "#1e1f22"), "globals.background", BLACK)
    fg = color(globals_.get("foreground", "#d4d4d4"), "globals.foreground", bg)
    if bg is None or fg is None:
        raise SchemeError("the scheme's background / foreground colour cannot be read")
    ui: dict[str, Color] = {"background": bg, "foreground": fg}
    accent: Color | None = None
    for key, value in globals_.items():
        if key in ("background", "foreground"):
            conv.mapped_globals.append(key)
            continue
        if key in IGNORED_GLOBALS:
            continue
        targets = GLOBALS_MAP.get(key)
        if targets is None:
            conv.unmapped_globals.append(key)
            continue
        c = color(value, f"globals.{key}", bg)
        if c is None:
            continue
        conv.mapped_globals.append(key)
        if key == "accent":
            accent = c
        for t in targets:
            ui[t] = c
    derived = _derived(ui, accent)
    out_ui: dict[str, str] = {}
    keys = list(dict.fromkeys([*base_ui, *derived, *ui]))
    for k in keys:
        if k in ui:
            out_ui[k] = ui[k].hex()
        elif k in derived:
            out_ui[k] = derived[k].hex()
        elif k in _OPTIONAL_UI:
            continue
        elif k.startswith(_SEMANTIC_PREFIXES) and k in base_ui:
            out_ui[k] = base_ui[k]
        elif k in base_ui:
            # an unknown chrome key (newer base theme): neutral, from the scheme's colours
            out_ui[k] = mix(fg, bg, 0.5).hex()
    scopes: dict[str, dict[str, Any]] = {"default": {"fg": fg.hex()}}
    for ours, stack in SCOPE_TARGETS.items():
        style: dict[str, Any] = {}
        fore = _best(rules, "foreground", stack, warnings)
        c = color(fore, f"{ours} foreground", bg) if fore is not None else None
        style["fg"] = (c or fg).hex()
        back = _best(rules, "background", stack, warnings)
        if back is not None:
            cb = color(back, f"{ours} background", bg)
            if cb is not None and cb.hex() != bg.hex():
                style["bg"] = cb.hex()
        style.update(_font_style(_best(rules, "font_style", stack, warnings)))
        scopes[ours] = style
    conv.theme = {
        "name": name,
        "dark": bg.luminance() < 0.3,
        "ui": out_ui,
        "scopes": scopes,
    }
    conv.warnings = list(dict.fromkeys(warnings))
    return conv


def theme_slug(name: str) -> str:
    """File name (without ``.jsonc``) for an imported scheme: ``sublime-<name>``."""
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "scheme"
    return f"sublime-{slug}"


def render_theme(theme: Mapping[str, Any], *, origin: str) -> str:
    """JSONC text of a converted theme (a header comment names its origin)."""
    lines = [
        f"// {theme['name']} — converted from a Sublime Text colour scheme by",
        '// "Preferences: Import Colour Scheme from Sublime Text". Origin:',
        f"//   {origin}",
        "// Edit freely; importing the scheme again replaces this file (the old one is backed up).",
        "{",
        f'  "name": {json.dumps(theme["name"], ensure_ascii=False)},',
        f'  "dark": {json.dumps(bool(theme["dark"]))},',
        '  "ui": {',
    ]
    ui = theme["ui"]
    lines += [f'    {json.dumps(k)}: "{v}",' for k, v in ui.items()]
    lines.append("  },")
    lines.append('  "scopes": {')
    for k, style in theme["scopes"].items():
        lines.append(f"    {json.dumps(k)}: {json.dumps(style)},")
    lines.append("  },")
    lines.append("}")
    return "\n".join(lines) + "\n"
