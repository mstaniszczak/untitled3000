"""Language-neutral test vectors (``tests/vectors/<area>/<name>.json``, schema in
``tests/vectors/README.md``): one pytest case per vector case. ``ADAPTERS`` maps
``"<area>/<name>"`` (or just ``"<area>"`` for every file of the area) to a small function
that calls the real code with the case's ``input`` and returns plain JSON values, compared
with ``expected``. The files are plain JSON, so any other tool can run them too."""

from __future__ import annotations

import json
import tempfile
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).parent
type Adapter = Callable[[dict[str, Any]], Any]


def _code(msg: str, table: Mapping[str, str]) -> str:
    """The stable error code for an exception message: the first fragment it contains."""
    for fragment, code in table.items():
        if fragment in msg:
            return code
    raise AssertionError(f"no error code for message {msg!r}")


def _write_tree(root: Path, files: Mapping[str, str]) -> None:
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(text.encode("utf-8"))


# ------------------------------------------------------------------------------ patch_lines


def _patch_line(pl: Any) -> dict[str, Any] | None:
    if pl is None:
        return None
    return {
        "file": pl.file,
        "hunk": pl.hunk,
        "kind": pl.kind,
        "side": pl.side,
        "line": pl.line,
        "old_line": pl.old_line,
        "new_line": pl.new_line,
        "text": pl.text,
    }


def patch_lines_map(inp: dict[str, Any]) -> Any:
    from untitled3000.core.patch_lines import parse_patch_text

    m = parse_patch_text(inp["text"])
    return {
        "files": [{"old_path": f.old_path, "new_path": f.new_path} for f in m.files],
        "rows": [_patch_line(pl) for pl in m.rows],
    }


def patch_lines_selection(inp: dict[str, Any]) -> Any:
    from untitled3000.core.patch_lines import RangeError, parse_patch_text

    m = parse_patch_text(inp["text"])
    try:
        r = m.selection(inp["first_row"], inp["last_row"])
    except RangeError as e:
        return {"error": e.code}
    return {
        "start_row": r.start.row,
        "end_row": r.end.row,
        "start": _patch_line(r.start),
        "end": _patch_line(r.end),
    }


def patch_lines_find(inp: dict[str, Any]) -> Any:
    from untitled3000.core.patch_lines import parse_patch_text

    pl = parse_patch_text(inp["text"]).find(inp["file"], inp["side"], inp["line"])
    return {"row": pl.row if pl is not None else None}


# ------------------------------------------------------------------------------ fuzzy


def fuzzy_match(inp: dict[str, Any]) -> Any:
    from untitled3000.core.fuzzy import fuzzy_match as match

    m = match(inp["query"], inp["candidate"], path=inp.get("path", False))
    return None if m is None else {"positions": list(m.positions)}


def fuzzy_rank(inp: dict[str, Any]) -> Any:
    from untitled3000.core.fuzzy import fuzzy_filter

    out = fuzzy_filter(
        inp["query"], inp["candidates"], path=inp.get("path", False), limit=inp.get("limit")
    )
    return [{"text": t, "positions": list(m.positions)} for t, m in out]


# ------------------------------------------------------------------------------ jsonc


def jsonc_loads(inp: dict[str, Any]) -> Any:
    from untitled3000.core import jsonc

    try:
        return {"value": jsonc.loads(inp["text"])}
    except jsonc.JsoncError as e:
        code = _code(
            e.msg, {"unterminated block comment": "unterminated_block_comment", "": "syntax"}
        )
        return {"error": code, "line": e.line, "column": e.col}


def jsonc_strip(inp: dict[str, Any]) -> Any:
    from untitled3000.core import jsonc

    return jsonc.strip_jsonc(inp["text"])


# ------------------------------------------------------------------------------ keymap

_KEY_ERRORS = {
    "empty key": "empty_key",
    "bad key": "bad_key",
    "unknown modifier": "unknown_modifier",
}
_BINDING_ERRORS = {
    "keymap must be a list": "not_a_list",
    "entry must be an object": "entry_not_an_object",
    "'keys' must be": "bad_keys",
    "'command' must be": "bad_command",
    "'args' must be": "bad_args",
    "'when' must be": "bad_when",
    **_KEY_ERRORS,
    "": "bad_when",  # a when clause that does not parse (the parser's own message)
}


def keymap_normalize(inp: dict[str, Any]) -> Any:
    from untitled3000.core.keymap import KeymapError, normalize_key

    try:
        return {"key": normalize_key(inp["key"])}
    except KeymapError as e:
        return {"error": _code(str(e), _KEY_ERRORS)}


def keymap_format(inp: dict[str, Any]) -> Any:
    from untitled3000.core.keymap import format_keys

    return format_keys(inp["keys"], mac=inp["mac"])


def _binding(b: Any) -> dict[str, Any]:
    return {"keys": list(b.keys), "command": b.command, "args": dict(b.args), "when": b.when}


def keymap_parse(inp: dict[str, Any]) -> Any:
    from untitled3000.core.keymap import KeymapError, parse_bindings

    try:
        return [_binding(b) for b in parse_bindings(inp["bindings"], source="keymap")]
    except KeymapError as e:
        return {"error": _code(str(e), _BINDING_ERRORS)}


def _keymap(layers: Mapping[str, Any]) -> Any:
    from untitled3000.core.keymap import Keymap, parse_bindings

    k = Keymap()
    for name, items in layers.items():
        k.set_layer(name, parse_bindings(items, source=name))
    return k


def keymap_resolve(inp: dict[str, Any]) -> Any:
    from untitled3000.core.keymap import KeyResolver

    r = KeyResolver(_keymap(inp["layers"]))
    out: list[dict[str, Any]] = []
    for step in inp["steps"]:
        res = r.feed(step["key"], step.get("context", {}))
        b = res.binding
        out.append(
            {
                "kind": res.kind,
                "command": b.command if b else None,
                "args": dict(b.args) if b else None,
                "layer": b.source if b else None,
                "sequence": list(res.sequence),
            }
        )
    return out


def keymap_keys_for(inp: dict[str, Any]) -> Any:
    keys = _keymap(inp["layers"]).keys_for(inp["command"], inp.get("args"))
    return None if keys is None else list(keys)


# ------------------------------------------------------------------------------ when


def when_evaluate(inp: dict[str, Any]) -> Any:
    from untitled3000.core.when import WhenError, evaluate

    try:
        return evaluate(inp["when"], inp.get("context", {}))
    except WhenError:
        return {"error": "syntax"}


# ------------------------------------------------------------------------------ selection


def _sels(state: Any) -> dict[str, Any]:
    return {
        "sels_utf8": [list(s) for s in state.sels],
        "main": state.main,
        "whole_word": state.whole_word,
    }


def selection_word_at(inp: dict[str, Any]) -> Any:
    from untitled3000.core.selection import word_at

    w = word_at(inp["text"].encode("utf-8"), inp["pos_utf8"])
    return None if w is None else list(w)


def selection_find_all(inp: dict[str, Any]) -> Any:
    from untitled3000.core.selection import find_all

    found = find_all(
        inp["text"].encode("utf-8"), inp["needle"].encode("utf-8"), whole_word=inp["whole_word"]
    )
    return [list(r) for r in found]


def selection_steps(inp: dict[str, Any]) -> Any:
    from untitled3000.core import selection as s

    text = inp["text"].encode("utf-8")
    state = s.SelectionState(
        [(a, c) for a, c in inp["sels_utf8"]], inp.get("main", 0), inp.get("whole_word", False)
    )
    ops: dict[str, Callable[[Any], Any]] = {
        "add_next": lambda st: s.add_next(text, st),
        "skip_next": lambda st: s.skip_next(text, st),
        "undo_step": s.undo_step,
        "find_all_under": lambda st: s.find_all_under(text, st),
        "add_caret_down": lambda st: s.add_caret_line(text, st, down=True),
        "add_caret_up": lambda st: s.add_caret_line(text, st, down=False),
    }
    out: list[dict[str, Any]] = []
    for op in inp["steps"]:
        state = ops[op](state)
        out.append(_sels(state))
    return out


def selection_from_changes(inp: dict[str, Any]) -> Any:
    from untitled3000.core.selection import selections_from_changes

    changes = [(c["kind"], c["pos_utf8"], c["length_utf8"]) for c in inp["changes"]]
    return [list(r) for r in selections_from_changes(changes)]


# ------------------------------------------------------------------------------ semver


def semver_parse(inp: dict[str, Any]) -> Any:
    from untitled3000.core import semver

    try:
        v = semver.parse(inp["text"])
    except semver.SemverError as e:
        return {"error": _code(str(e), {"leading zero": "leading_zero", "": "invalid"})}
    return {
        "major": v.major,
        "minor": v.minor,
        "patch": v.patch,
        "pre": list(v.pre),
        "build": list(v.build),
        "is_prerelease": v.is_prerelease,
        "is_development": v.is_development,
        "text": str(v),
    }


def semver_compare(inp: dict[str, Any]) -> Any:
    from untitled3000.core import semver

    a, b = semver.parse(inp["a"]), semver.parse(inp["b"])
    return -1 if a < b else 1 if a > b else 0


def semver_sort(inp: dict[str, Any]) -> Any:
    from untitled3000.core import semver

    return sorted(inp["versions"], key=semver.parse)


def semver_newest(inp: dict[str, Any]) -> Any:
    from untitled3000.core import semver

    return semver.newest(inp["tags"], include_prerelease=inp.get("include_prerelease", False))


def semver_is_newer(inp: dict[str, Any]) -> Any:
    from untitled3000.core import semver

    return semver.is_newer(inp["candidate"], inp["current"])


# ------------------------------------------------------------------------------ ignore


def ignore_rules(inp: dict[str, Any]) -> Any:
    """``files`` are written under a fresh directory that also gets an empty ``.git`` folder
    (the enclosing work tree: parent ignore files and ``.git/info/exclude`` apply up to it);
    ``root`` is the project root inside it (``""``: that directory itself)."""
    from untitled3000.core.ignore import IgnoreRules

    with tempfile.TemporaryDirectory() as tmp:
        top = Path(tmp)
        (top / ".git").mkdir()
        _write_tree(top, inp.get("files", {}))
        root = top / inp["root"] if inp.get("root") else top
        root.mkdir(parents=True, exist_ok=True)
        rules = IgnoreRules.for_root(
            root, inp.get("excludes", []), use_ignore_files=inp.get("use_ignore_files", True)
        )
        return [rules.is_ignored(q["path"], q["is_dir"]) for q in inp["queries"]]


def ignore_clean_excludes(inp: dict[str, Any]) -> Any:
    from untitled3000.core.ignore import clean_excludes

    return list(clean_excludes(inp["patterns"]))


def ignore_rg_globs(inp: dict[str, Any]) -> Any:
    from untitled3000.core.ignore import IgnoreRules

    with tempfile.TemporaryDirectory() as tmp:
        return IgnoreRules.for_root(tmp, inp["excludes"], use_ignore_files=False).rg_globs()


def ignore_tree_visibility(inp: dict[str, Any]) -> Any:
    from untitled3000.core.ignore import tree_ignored_mode, tree_visibility

    return {
        "mode": tree_ignored_mode(inp["mode"]),
        "visibility": tree_visibility(
            inp["mode"], always_hidden=inp["always_hidden"], ignored=inp["ignored"]
        ),
    }


# ------------------------------------------------------------------------------ positions


def positions_length(inp: dict[str, Any]) -> Any:
    from untitled3000.core import positions

    return positions.length(inp["text"], inp["encoding"])


def positions_convert(inp: dict[str, Any]) -> Any:
    from untitled3000.core import positions

    return positions.convert(inp["text"], inp["column"], inp["from"], inp["to"])


def positions_advance(inp: dict[str, Any]) -> Any:
    from untitled3000.core import positions

    line, col = positions.advance(inp["line"], inp["column"], inp["text"], inp["encoding"])
    return {"line": line, "column": col}


def positions_lines(inp: dict[str, Any]) -> Any:
    from untitled3000.core import positions

    if inp["op"] == "strip_eol":
        return positions.strip_eol(inp["text"])
    if inp["op"] == "split_lines_keepends":
        return positions.split_lines_keepends(inp["text"])
    return positions.split_lines(inp["text"])


# ------------------------------------------------------------------------------ textpos


def _pos(p: Any) -> dict[str, int]:
    return {"line": p.line, "col_utf8": p.col}


def _to_pos(d: Mapping[str, int]) -> Any:
    from untitled3000.core.textpos import Pos

    return Pos(d["line"], d["col_utf8"])


def textpos_line_index(inp: dict[str, Any]) -> Any:
    from untitled3000.core.textpos import LineIndex

    li = LineIndex(inp["text"])
    return {
        "line_count": li.line_count,
        "lines": [
            {"start_utf8": li.line_start(i), "end_utf8": li.line_end(i), "text": li.line_text(i)}
            for i in range(li.line_count)
        ],
    }


def textpos_offset(inp: dict[str, Any]) -> Any:
    from untitled3000.core.textpos import LineIndex, to_offset

    li, pos = LineIndex(inp["text"]), _to_pos(inp["pos"])
    return li.offset(pos) if inp["snap"] else to_offset(li, pos)


def textpos_position(inp: dict[str, Any]) -> Any:
    from untitled3000.core.textpos import LineIndex

    return _pos(LineIndex(inp["text"]).position(inp["offset_utf8"]))


def textpos_advance(inp: dict[str, Any]) -> Any:
    from untitled3000.core.textpos import advance

    return _pos(advance(_to_pos(inp["pos"]), inp["text"]))


def textpos_lsp(inp: dict[str, Any]) -> Any:
    from untitled3000.core.textpos import pos_from_lsp, span_from_lsp

    if "range" in inp:
        s = span_from_lsp(inp["range"])
        return {"start": _pos(s.start), "end": _pos(s.end), "empty": s.empty}
    return _pos(pos_from_lsp(inp["position"]))


def textpos_span(inp: dict[str, Any]) -> Any:
    from untitled3000.core.textpos import Span

    span = Span(_to_pos(inp["start"]), _to_pos(inp["end"]))
    if "span" in inp:
        return span.contains_span(Span(_to_pos(inp["span"]["start"]), _to_pos(inp["span"]["end"])))
    return span.contains(_to_pos(inp["pos"]), inclusive_end=inp["inclusive_end"])


# ------------------------------------------------------------------------------ plugin_manifest


def plugin_manifest_parse(inp: dict[str, Any]) -> Any:
    from untitled3000.core.plugin_manifest import ManifestError, parse_manifest

    try:
        m = parse_manifest(inp["manifest"])
    except ManifestError as e:
        return {"problems": e.problems}
    return {
        "name": m.name,
        "version": m.version,
        "entry_module": m.entry_module,
        "entry_function": m.entry_function,
        "title": m.title,
        "description": m.description,
        "author": m.author,
        "min_editor_version": m.min_editor_version,
        "activation": [str(e) for e in m.activation],
        "commands": [
            {
                "id": c.id,
                "title": c.title,
                "description": c.description,
                "kind": c.kind,
                "when": c.when,
            }
            for c in m.commands
        ],
        "keymap": [
            {"keys": list(k.keys), "command": k.command, "args": dict(k.args), "when": k.when}
            for k in m.keymap
        ],
        "setting_defaults": m.setting_defaults(),
        "menu": [
            {"menu": e.menu, "command": e.command, "args": dict(e.args), "caption": e.caption}
            for e in m.menu
        ],
        "warnings": list(m.warnings),
    }


def plugin_manifest_activation(inp: dict[str, Any]) -> Any:
    from untitled3000.core.plugin_manifest import parse_activation, parse_manifest

    if "event" in inp:
        try:
            e = parse_activation(inp["event"])
        except ValueError:
            return {"error": "unknown_activation_event"}
        return {"kind": e.kind, "arg": e.arg}
    m = parse_manifest(inp["manifest"])
    if inp["kind"] == "on_startup" and "arg" not in inp:
        return m.activates_on_startup()
    return m.activates_on(inp["kind"], inp.get("arg", ""))


def plugin_manifest_compatible(inp: dict[str, Any]) -> Any:
    from untitled3000.core.plugin_manifest import check_compatible, parse_manifest

    m = parse_manifest(
        {
            "name": "p",
            "version": "1.0.0",
            "entry": "m:f",
            "min_editor_version": inp["min_editor_version"],
        }
    )
    return check_compatible(m, inp["editor_version"])


def plugin_manifest_menu(inp: dict[str, Any]) -> Any:
    from untitled3000.core.plugin_manifest import MenuContribution, merge_menu, order_menus

    if "contributions" not in inp:
        return order_menus(inp["spec"])
    contribs = [
        MenuContribution(c["menu"], c["command"], c.get("args", {}), c.get("caption"))
        for c in inp["contributions"]
    ]
    return merge_menu(inp["spec"], contribs)


# ------------------------------------------------------------------------------ plugin_source


def plugin_source_parse(inp: dict[str, Any]) -> Any:
    from untitled3000.core.plugin_source import SpecError, parse_spec

    try:
        s = parse_spec(inp["text"])
    except SpecError as e:
        return {"error": e.code}
    return {
        "url": s.url,
        "path": s.subdir,
        "ref": s.ref,
        "kind": s.kind,
        "tag_prefix": s.tag_prefix,
    }


def plugin_source_versions(inp: dict[str, Any]) -> Any:
    from untitled3000.core.plugin_source import newest_tag, version_tags

    tags, prefix = inp["tags"], inp["prefix"]
    return {
        "tags": version_tags(tags, prefix),
        "newest": newest_tag(tags, prefix),
        "newest_pre": newest_tag(tags, prefix, include_prerelease=True),
    }


def plugin_source_is_newer(inp: dict[str, Any]) -> Any:
    from untitled3000.core.plugin_source import is_newer_tag

    return is_newer_tag(inp["candidate"], inp["current"], inp["prefix"])


def plugin_source_label(inp: dict[str, Any]) -> Any:
    from untitled3000.core.plugin_source import source_label

    return source_label(
        inp["repo_url"], inp["subdir"], inp["ref"], inp["ref_kind"], inp["tag_prefix"]
    )


def plugin_source_changelog_url(inp: dict[str, Any]) -> Any:
    from untitled3000.core.plugin_source import changelog_url

    return changelog_url(inp["repo_url"], inp["subdir"], inp["ref"])


def plugin_source_check_due(inp: dict[str, Any]) -> Any:
    from untitled3000.core.plugin_source import check_due

    return check_due(inp["last"], inp["now"], inp["interval_hours"])


# ------------------------------------------------------------------------------ find

_FIND_ERRORS = {
    "empty pattern": "empty_pattern",
    "invalid regular expression": "invalid_regex",
    "bad replacement": "bad_replacement",
}


def _query(q: Mapping[str, Any]) -> Any:
    from untitled3000.core.find import FindQuery

    return FindQuery(
        q["pattern"],
        regex=q.get("regex", False),
        case_sensitive=q.get("case_sensitive", False),
        whole_word=q.get("whole_word", False),
    )


def find_find_all(inp: dict[str, Any]) -> Any:
    from untitled3000.core.find import FindError, find_all

    try:
        ms = find_all(
            inp["text"],
            _query(inp["query"]),
            start=inp.get("start_utf8", 0),
            end=inp.get("end_utf8"),
        )
    except FindError as e:
        return {"error": _code(str(e), _FIND_ERRORS)}
    return [
        {"start_utf8": m.start, "end_utf8": m.end, "text": m.text, "groups": list(m.groups)}
        for m in ms
    ]


def find_next_match(inp: dict[str, Any]) -> Any:
    from untitled3000.core.find import Match, next_match

    ms = [Match(s, e) for s, e in inp["matches_utf8"]]
    m = next_match(ms, inp["pos_utf8"], forward=inp["forward"], wrap=inp["wrap"])
    return None if m is None else ms.index(m)


def find_replace(inp: dict[str, Any]) -> Any:
    from untitled3000.core.find import FindError, replace_all

    try:
        pairs = replace_all(
            inp["text"],
            _query(inp["query"]),
            inp["template"],
            start=inp.get("start_utf8", 0),
            end=inp.get("end_utf8"),
        )
    except FindError as e:
        return {"error": _code(str(e), _FIND_ERRORS)}
    return [{"start_utf8": m.start, "end_utf8": m.end, "replacement": r} for m, r in pairs]


# ------------------------------------------------------------------------------ settings


def settings_parse(inp: dict[str, Any]) -> Any:
    from untitled3000.core import jsonc
    from untitled3000.core.settings import parse_settings_object

    try:
        d = parse_settings_object(inp["object"])
    except jsonc.JsoncError as e:
        code = _code(
            e.msg, {"must contain an object": "not_an_object", '"syntax"': "bad_syntax_section"}
        )
        return {"error": code}
    return {"general": d.general, "syntax": d.syntax}


def settings_resolve(inp: dict[str, Any]) -> Any:
    """The layers as files (``default``, ``user``, ``user_syntax/<name>``, ``project``) read
    by the real loader; ``plugins`` is set directly, as the plugin host does."""
    from untitled3000.core.settings import Settings, SettingsLoader, parse_settings_object

    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp)
        files = {"default.jsonc": inp.get("default"), "user.jsonc": inp.get("user")}
        files |= {f"syntax/{k}.jsonc": v for k, v in inp.get("user_syntax", {}).items()}
        files["project.json"] = inp.get("project")
        _write_tree(d, {k: json.dumps(v) for k, v in files.items() if v is not None})
        (d / "syntax").mkdir(exist_ok=True)
        s = Settings()
        loader = SettingsLoader(
            s,
            default_file=d / "default.jsonc",
            user_file=d / "user.jsonc",
            user_syntax_dir=d / "syntax",
            project_file=d / "project.json" if "project" in inp else None,
        )
        loader.load_all()
        assert not loader.errors, loader.errors
        if "plugins" in inp:
            s.set_layer("plugins", parse_settings_object(inp["plugins"]))
        out: list[Any] = []
        for q in inp["queries"]:
            syntax = q.get("syntax")
            if q.get("effective"):
                out.append(s.effective(syntax=syntax))
            else:
                has = s.has(q["key"], syntax=syntax)
                out.append({"has": has, "value": s.get(q["key"], syntax=syntax)})
        return out


def settings_changed(inp: dict[str, Any]) -> Any:
    from untitled3000.core.settings import Settings, parse_settings_object

    s = Settings()
    s.set_layer("user", parse_settings_object(inp["before"]))
    return sorted(s.set_layer("user", parse_settings_object(inp["after"])))


# ------------------------------------------------------------------------------ status_layout


def status_layout_fit_widths(inp: dict[str, Any]) -> Any:
    from untitled3000.core.status_layout import fit_widths

    kw = {k: inp[k] for k in ("overhead", "min_message", "floor") if k in inp}
    return fit_widths(inp["widths"], inp["available"], **kw)


def status_layout_measure_overhead(inp: dict[str, Any]) -> Any:
    from untitled3000.core.status_layout import measure_overhead

    return measure_overhead(inp["available"], inp["widths"], inp["message_width"])


# ------------------------------------------------------------------------------ minimal_edit


def minimal_edit_edits(inp: dict[str, Any]) -> Any:
    from untitled3000.core.minimal_edit import apply_edits, minimal_edits, to_utf8

    old, new = inp["old"], inp["new"]
    edits = minimal_edits(old, new)
    assert apply_edits(old, edits) == new
    return [
        {"start": e.start, "end": e.end, "text": e.text, "start_utf8": sb, "end_utf8": eb}
        for e, (sb, eb, _) in zip(edits, to_utf8(old, edits), strict=True)
    ]


def minimal_edit_line_endings(inp: dict[str, Any]) -> Any:
    from untitled3000.core.minimal_edit import match_line_endings

    return match_line_endings(inp["original"], inp["new"])


# ------------------------------------------------------------------------------ save_participants


def save_participants_order(inp: dict[str, Any]) -> Any:
    from untitled3000.core.save_participants import ParticipantSpec, run_order

    specs = [
        ParticipantSpec(
            p["plugin"],
            p["order"],
            tuple(p["languages"]) if p["languages"] is not None else None,
            p["seq"],
        )
        for p in inp["participants"]
    ]
    return [s.seq for s in run_order(specs, lambda s: s, inp["syntax"], inp["save_order"])]


def save_participants_timeout(inp: dict[str, Any]) -> Any:
    from untitled3000.core.save_participants import participant_timeout

    return participant_timeout(inp["own_s"], inp["default_s"], inp["budget_s"], inp["elapsed_s"])


def save_participants_limits(inp: dict[str, Any]) -> Any:
    from untitled3000.core.save_participants import save_limits

    lim = save_limits(inp["timeout_ms"], inp["budget_ms"], inp["close_budget_ms"])
    return {
        "timeout_s": lim.timeout_s,
        "budget_s": lim.budget_s,
        "close_budget_s": lim.close_budget_s,
    }


def save_participants_save_order(inp: dict[str, Any]) -> Any:
    from untitled3000.core.save_participants import parse_save_order

    return list(parse_save_order(inp["value"]))


ADAPTERS: dict[str, Adapter] = {
    "patch_lines/map": patch_lines_map,
    "patch_lines/selection": patch_lines_selection,
    "patch_lines/find": patch_lines_find,
    "fuzzy/match": fuzzy_match,
    "fuzzy/rank": fuzzy_rank,
    "jsonc/loads": jsonc_loads,
    "jsonc/strip": jsonc_strip,
    "keymap/normalize": keymap_normalize,
    "keymap/format": keymap_format,
    "keymap/parse": keymap_parse,
    "keymap/resolve": keymap_resolve,
    "keymap/keys_for": keymap_keys_for,
    "when/evaluate": when_evaluate,
    "selection/word_at": selection_word_at,
    "selection/find_all": selection_find_all,
    "selection/steps": selection_steps,
    "selection/from_changes": selection_from_changes,
    "semver/parse": semver_parse,
    "semver/compare": semver_compare,
    "semver/sort": semver_sort,
    "semver/newest": semver_newest,
    "semver/is_newer": semver_is_newer,
    "ignore/rules": ignore_rules,
    "ignore/clean_excludes": ignore_clean_excludes,
    "ignore/rg_globs": ignore_rg_globs,
    "ignore/tree_visibility": ignore_tree_visibility,
    "positions/length": positions_length,
    "positions/convert": positions_convert,
    "positions/advance": positions_advance,
    "positions/lines": positions_lines,
    "textpos/line_index": textpos_line_index,
    "textpos/offset": textpos_offset,
    "textpos/position": textpos_position,
    "textpos/advance": textpos_advance,
    "textpos/lsp": textpos_lsp,
    "textpos/span": textpos_span,
    "plugin_manifest/parse": plugin_manifest_parse,
    "plugin_manifest/activation": plugin_manifest_activation,
    "plugin_manifest/compatible": plugin_manifest_compatible,
    "plugin_manifest/menu": plugin_manifest_menu,
    "plugin_source/parse": plugin_source_parse,
    "plugin_source/versions": plugin_source_versions,
    "plugin_source/is_newer": plugin_source_is_newer,
    "plugin_source/label": plugin_source_label,
    "plugin_source/changelog_url": plugin_source_changelog_url,
    "plugin_source/check_due": plugin_source_check_due,
    "find/find_all": find_find_all,
    "find/next_match": find_next_match,
    "find/replace": find_replace,
    "settings/parse": settings_parse,
    "settings/resolve": settings_resolve,
    "settings/changed": settings_changed,
    "status_layout/fit_widths": status_layout_fit_widths,
    "status_layout/measure_overhead": status_layout_measure_overhead,
    "minimal_edit/edits": minimal_edit_edits,
    "minimal_edit/line_endings": minimal_edit_line_endings,
    "save_participants/order": save_participants_order,
    "save_participants/timeout": save_participants_timeout,
    "save_participants/limits": save_participants_limits,
    "save_participants/save_order": save_participants_save_order,
}


# ------------------------------------------------------------------------------ loader


def _adapter(area: str, name: str) -> Adapter | None:
    return ADAPTERS.get(f"{area}/{name}") or ADAPTERS.get(area)


def _load() -> list[Any]:
    params: list[Any] = []
    for path in sorted(ROOT.glob("*/*.json")):
        area, name = path.parent.name, path.stem
        doc = json.loads(path.read_text(encoding="utf-8"))
        for case in doc["cases"]:
            params.append(pytest.param(area, name, case, id=f"{area}/{name}/{case['id']}"))
    return params


@pytest.mark.parametrize(("area", "name", "case"), _load())
def test_vector(area: str, name: str, case: dict[str, Any]) -> None:
    adapter = _adapter(area, name)
    assert adapter is not None, f"no adapter for {area}/{name} (tests/vectors/test_vectors.py)"
    assert adapter(case["input"]) == case["expected"]


def test_vector_files_are_well_formed() -> None:
    """Every file: the schema's keys, unique case ids, an adapter, plain JSON only."""
    files = sorted(ROOT.glob("*/*.json"))
    assert files

    def not_plain(c: str) -> Any:
        raise AssertionError(f"{c} is not plain JSON")

    for path in files:
        doc = json.loads(path.read_text(encoding="utf-8"), parse_constant=not_plain)
        assert isinstance(doc.get("description"), str) and doc["description"], path
        cases = doc.get("cases")
        assert isinstance(cases, list) and cases, path
        ids = [c.get("id") for c in cases]
        assert all(isinstance(i, str) and i for i in ids), path
        assert len(set(ids)) == len(ids), f"{path}: duplicate case ids"
        for c in cases:
            assert {"id", "input", "expected"} <= c.keys(), f"{path}: {c.get('id')}"
            assert set(c) <= {"id", "description", "input", "expected"}, f"{path}: {c['id']}"
        assert _adapter(path.parent.name, path.stem) is not None, path


def test_every_adapter_has_a_file() -> None:
    """No adapter without vectors (a renamed or deleted file would leave one behind)."""
    names = {f"{p.parent.name}/{p.stem}" for p in ROOT.glob("*/*.json")}
    areas = {n.partition("/")[0] for n in names}
    assert not [a for a in ADAPTERS if a not in names and a not in areas]
