"""Language-neutral test vectors (``tests/vectors/<area>/<name>.json``, schema in
``tests/vectors/README.md``): one pytest case per vector case. ``ADAPTERS`` maps
``"<area>/<name>"`` (or just ``"<area>"`` for every file of the area) to a small function
that calls the real code with the case's ``input`` and returns plain JSON values, compared
with ``expected``. The files are plain JSON, so any other tool can run them too."""

from __future__ import annotations

import contextlib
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


# ------------------------------------------------------------------------------ language_packs


def _tool(c: Any) -> dict[str, Any]:
    return {"argv": {k: list(v) for k, v in c.argv.items()}, "project_dirs": list(c.project_dirs)}


def _pack_registries(inp: dict[str, Any]) -> tuple[Any, Any, list[Any]]:
    """Fresh registries with the input's packs registered (ranked by ``pack_order``)."""
    from untitled3000.core.language_packs import pack_rank, parse_pack
    from untitled3000.core.owned_registry import OwnedRegistry
    from untitled3000.core.syntax import SYNTAXES, SyntaxRegistry

    syntaxes = SyntaxRegistry(SYNTAXES)
    servers: OwnedRegistry[str] = OwnedRegistry("server name")
    handles: list[Any] = []
    for pack in inp["packs"]:
        problems: list[str] = []
        parsed = parse_pack(pack["contributes"], problems, [], private_env=False)
        assert not problems, problems
        rank = pack_rank(pack["name"], inp.get("pack_order"))
        handles += [syntaxes.register(d, pack["name"], rank) for d in parsed.languages]
        handles += [servers.register(s.name, s.name, pack["name"], rank) for s in parsed.servers]
    return syntaxes, servers, handles


def language_packs_detect(inp: dict[str, Any]) -> Any:
    syntaxes, _, _ = _pack_registries(inp)
    return [
        syntaxes.detect(f["path"], f.get("associations"), f.get("first_line")) for f in inp["files"]
    ]


def language_packs_precedence(inp: dict[str, Any]) -> Any:
    syntaxes, servers, _ = _pack_registries(inp)
    conflicts = [[c.kind, c.key, c.winner, c.loser] for c in syntaxes.conflicts()]
    conflicts += [[c.kind, c.key, c.winner, c.loser] for c in servers.conflicts()]
    return {
        "owners": {i: syntaxes.owner(i) for i in inp["ids"]},
        "names": {i: syntaxes.get(i).name if syntaxes.known(i) else None for i in inp["ids"]},
        "servers": {n: servers.owner(n) for n in inp.get("servers", [])},
        "conflicts": sorted(conflicts),
    }


def language_packs_placeholders(inp: dict[str, Any]) -> Any:
    from untitled3000.core.language_packs import (
        ToolPaths,
        ToolUnavailable,
        _Ctx,
        fill_run_variables,
        parse_tool,
        substitute_tool,
    )

    problems: list[str] = []
    from untitled3000.core.language_packs import (
        FILE_PLACEHOLDERS,
        PORT_PLACEHOLDER,
        TOOL_PLACEHOLDERS,
    )

    allowed = TOOL_PLACEHOLDERS | FILE_PLACEHOLDERS | {PORT_PLACEHOLDER}
    cmd = parse_tool(inp["command"], "t: ", _Ctx(problems, [], True), allowed)
    if cmd is None:
        return {"problems": problems}
    try:
        argv = substitute_tool(
            cmd, inp["os"], ToolPaths(**inp["paths"]), keep=frozenset(inp.get("keep", []))
        )
    except ToolUnavailable as e:
        return {"unavailable": str(e)}
    if "run" in inp:
        try:
            argv = fill_run_variables(argv, inp["run"])
        except ValueError as e:
            return {"refused": str(e)}
    return {"argv": list(argv)}


def language_packs_parse(inp: dict[str, Any]) -> Any:
    from untitled3000.core.plugin_manifest import ManifestError, parse_manifest

    base = {"name": "p", "version": "1.0.0", "min_editor_version": "0.10.0"}
    try:
        m = parse_manifest({**base, **inp["manifest"]})
    except ManifestError as e:
        return {"problems": e.problems}
    pk = m.pack
    return {
        "languages": [
            {
                "id": s.id,
                "name": s.name,
                "extensions": list(s.extensions),
                "filenames": list(s.filenames),
                "patterns": list(s.patterns),
                "shebangs": list(s.shebangs),
                "first_line_prefixes": list(s.first_line_prefixes),
                "line_comment": s.line_comment,
                "block_comment": list(s.block_comment) if s.block_comment else None,
                "brackets": [list(b) for b in s.brackets],
                "word_chars": s.word_chars,
                "extends": s.extends,
                "lsp_ids": dict(s.lsp_ids),
            }
            for s in pk.languages
        ],
        "lexers": [
            {
                "language": x.language,
                "lexer": x.lexer,
                "keywords": list(x.keywords),
                "styles": dict(x.styles),
                "properties": dict(x.properties),
            }
            for x in pk.lexers
        ],
        "servers": [
            {
                "name": s.name,
                "command": _tool(s.command),
                "languages": list(s.languages),
                "settings": dict(s.settings),
                "initialization_options": s.initialization_options,
                "env": dict(s.env),
                "disabled_features": list(s.disabled_features),
                "enabled": s.enabled,
                "install_hint": s.install_hint,
                "replaces": list(s.replaces),
                "trusted_only": s.trusted_only,
            }
            for s in pk.servers
        ],
        "debuggers": [
            {
                "type": d.type,
                "label": d.label,
                "command": _tool(d.command),
                "transport": d.transport,
                "languages": list(d.languages),
                "adapter_id": d.adapter_id,
                "launch_templates": [dict(t) for t in d.launch_templates],
                "inputs": [dict(i) for i in d.inputs],
                "default_arguments": {k: dict(v) for k, v in d.default_arguments.items()},
                "install_hint": d.install_hint,
            }
            for d in pk.debuggers
        ],
        "formatters": [
            {
                "name": f.name,
                "title": f.title,
                "languages": list(f.languages),
                "command": _tool(f.command),
                "mode": f.mode,
                "exit_codes": list(f.exit_codes),
                "cwd": f.cwd,
                "env": dict(f.env),
                "on_save": f.on_save,
                "order": f.order,
                "timeout_ms": f.timeout_ms,
                "enabled": f.enabled,
                "install_hint": f.install_hint,
                "trusted_only": f.trusted_only,
            }
            for f in pk.formatters
        ],
        "warnings": list(m.warnings),
    }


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


def plugin_manifest_environment(inp: dict[str, Any]) -> Any:
    from untitled3000.core.plugin_manifest import ManifestError, parse_manifest

    try:
        m = parse_manifest({"name": "p", "version": "1.0.0", "entry": "m:f", **inp["manifest"]})
    except ManifestError as e:
        return {"problems": e.problems}
    return {"requires": list(m.requires), "env": m.env}


def plugin_manifest_web(inp: dict[str, Any]) -> Any:
    from untitled3000.core.plugin_manifest import ManifestError, parse_manifest

    try:
        m = parse_manifest({"name": "p", "version": "1.0.0", "entry": "m:f", **inp["manifest"]})
    except ManifestError as e:
        return {"problems": e.problems}
    return {"wasm": m.web_wasm, "warnings": list(m.warnings)}


def plugin_manifest_backends(inp: dict[str, Any]) -> Any:
    from untitled3000.core.plugin_manifest import ManifestError, parse_manifest

    try:
        m = parse_manifest({"name": "p", "version": "1.0.0", "entry": "m:f", **inp["manifest"]})
    except ManifestError as e:
        return {"problems": e.problems}
    return {
        "backends": [
            {"name": b.name, "module": b.module, "envs": list(b.envs), "package": b.package}
            for b in m.backends
        ],
        "warnings": list(m.warnings),
    }


def plugin_manifest_panes(inp: dict[str, Any]) -> Any:
    from untitled3000.core.plugin_manifest import ManifestError, parse_manifest

    try:
        m = parse_manifest({"name": "p", "version": "1.0.0", "entry": "m:f", **inp["manifest"]})
    except ManifestError as e:
        return {"problems": e.problems}
    return {
        "panes": [
            {"id": p.id, "title": p.title, "entry": p.entry, "placement": p.placement}
            for p in m.panes
        ],
        "warnings": list(m.warnings),
    }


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


# ------------------------------------------------------------------------------ plugin_env


def plugin_env_requirement(inp: dict[str, Any]) -> Any:
    from untitled3000.core.plugin_env import parse_requirement

    r = parse_requirement(inp["text"])
    if r is None:
        return None
    return {
        "name": r.name,
        "key": r.key,
        "module": r.module,
        "extras": list(r.extras),
        "specifier": r.specifier,
        "url": r.url,
        "marker": r.marker,
    }


def _env_spec(inp: dict[str, Any]) -> Any:
    from untitled3000.core.plugin_env import EnvSpec

    return EnvSpec(
        tuple(inp["requires"]), inp.get("env", "plugin"), inp["lock_sha"], inp["pyproject_sha"]
    )


def plugin_env_key(inp: dict[str, Any]) -> Any:
    from untitled3000.core.plugin_env import env_key

    spec = _env_spec(inp)
    return {"mode": spec.mode, "key": env_key(spec, inp["python"]) if spec.needed else None}


def plugin_env_plan(inp: dict[str, Any]) -> Any:
    from untitled3000.core.plugin_env import plan_env

    p = plan_env(_env_spec(inp), inp["python"], inp["existing"], private=inp["private"])
    return {"action": p.action, "key": p.key, "mode": p.mode, "remove": list(p.remove)}


def plugin_env_layout(inp: dict[str, Any]) -> Any:
    from untitled3000.core.plugin_env import venv_layout

    lay = venv_layout(windows=inp["windows"], python=inp["python"])
    return {"python": lay.python, "bin_dir": lay.bin_dir, "site_packages": lay.site_packages}


def plugin_env_missing(inp: dict[str, Any]) -> Any:
    from untitled3000.core.plugin_env import missing_packages

    return missing_packages(inp["requires"], inp["installed"])


def plugin_env_modules(inp: dict[str, Any]) -> Any:
    from untitled3000.core.plugin_env import importable_names, requirement_modules

    if "requires" in inp:
        return sorted(requirement_modules(inp["requires"]))
    return sorted(importable_names(inp["entries"]))


def plugin_env_choice(inp: dict[str, Any]) -> Any:
    from untitled3000.core.plugin_env import remembered_choice

    return remembered_choice(inp["record"], inp["requires"])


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
            # layering only: the scopes of a folder that is not trusted are tested in
            # tests/core/test_settings_scope.py
            is_trusted=lambda _root: True,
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


# ------------------------------------------------------------------------------ claude_presence


def claude_presence_visible(inp: dict[str, Any]) -> Any:
    from untitled3000.core.claude_presence import is_visible

    return is_visible(inp["enabled"], inp["found"], inp["running"])


def claude_presence_parse_enabled(inp: dict[str, Any]) -> Any:
    from untitled3000.core.claude_presence import parse_enabled

    return parse_enabled(inp["value"])


def claude_presence_site(inp: dict[str, Any]) -> Any:
    from pathlib import Path

    from untitled3000.core.claude_presence import claude_site
    from untitled3000.core.terminal_profiles import parse_profiles

    profiles, _errors = parse_profiles(inp["profiles"])
    site = claude_site(
        profiles,
        project_root=Path("/home/me/proj"),
        project=inp["project"],
        user_profile=inp["user_profile"],
        env=inp["env"],
        home=Path("/home/me"),
        platform=inp["platform"],
        is_windows=False,
    )
    return {
        "kind": site.kind,
        "programs": list(site.programs),
        "distro": site.distro,
        "profile_id": site.profile_id,
    }


# ------------------------------------------------------------------------------ plugin_context


def plugin_context_check(inp: dict[str, Any]) -> Any:
    from untitled3000.core.plugin_context import check_key, check_value

    code = check_key(inp["plugin"], inp["key"]) or check_value(inp["value"])
    return None if code is None else {"error": code}


def plugin_context_keys(inp: dict[str, Any]) -> Any:
    from untitled3000.core.plugin_context import ContextKeyError, ContextStore

    store = ContextStore()
    for op in inp["ops"]:
        if "drop_plugin" in op:
            store.drop_plugin(op["drop_plugin"])
        elif "drop_view" in op:
            store.drop_view(op["drop_view"])
        else:
            with contextlib.suppress(ContextKeyError):
                store.set(op["plugin"], op["key"], op["value"], op["view"])
    return store.keys(inp["view"])


# ------------------------------------------------------------------------------ view_scroll


def view_scroll_first_row(inp: dict[str, Any]) -> Any:
    from untitled3000.core.view_scroll import first_row_for

    try:
        return first_row_for(inp["row"], inp["rows"], inp["page"], inp["at"])
    except ValueError:
        return {"error": "bad_at"}


def view_scroll_clamp_line(inp: dict[str, Any]) -> Any:
    from untitled3000.core.view_scroll import clamp_line

    return clamp_line(inp["line"], inp["count"])


# ------------------------------------------------------------------------------ providers


def providers_selector(inp: dict[str, Any]) -> Any:
    from untitled3000.core.providers import make_selector, selector_matches

    try:
        sel = make_selector(inp["syntaxes"], inp["globs"])
    except TypeError:
        return {"error": "type"}
    except ValueError:
        return {"error": "value"}
    return selector_matches(
        sel,
        syntax=inp["syntax"],
        path=inp["path"],
        root=inp["root"],
        case_sensitive=inp["case_sensitive"],
    )


def providers_hover(inp: dict[str, Any]) -> Any:
    from untitled3000.core.providers import HoverPart, merge_hovers

    parts = [HoverPart(p["plugin"], p["text"], p["label"], p["seq"]) for p in inp["parts"]]
    return merge_hovers(inp["lsp"], parts)


def providers_targets(inp: dict[str, Any]) -> Any:
    from untitled3000.core.providers import Target, merge_targets

    def target(d: Mapping[str, Any]) -> Target:
        return Target(d["path"], d["line"], d["column"], d["title"], d["plugin"], d["seq"])

    merged = merge_targets(
        [target(t) for t in inp["lsp"]],
        [target(t) for t in inp["plugins"]],
        case_sensitive=inp["case_sensitive"],
    )
    return [
        {
            "path": t.path,
            "line": t.line,
            "column": t.column,
            "title": t.title,
            "plugin": t.plugin,
            "seq": t.seq,
        }
        for t in merged
    ]


def providers_stale(inp: dict[str, Any]) -> Any:
    from untitled3000.core.providers import Stamp, is_stale

    return is_stale(Stamp(**inp["start"]), Stamp(**inp["now"]))


def providers_timeout(inp: dict[str, Any]) -> Any:
    from untitled3000.core.providers import check_timeout

    try:
        return check_timeout(inp["value"])
    except ValueError:
        return {"error": "value"}


# ------------------------------------------------------------------------------ previews


def _preview_state(d: Mapping[str, Any]) -> Any:
    from untitled3000.core.previews import PreviewState

    return PreviewState(**d)


def _preview_json(s: Any) -> dict[str, Any]:
    return {
        "provider": s.provider,
        "layout": s.layout,
        "shown": s.shown,
        "sash": s.sash,
        "collapsed": s.collapsed,
        "state": s.state,
    }


def previews_transitions(inp: dict[str, Any]) -> Any:
    from untitled3000.core import previews

    state = _preview_state(inp["state"])
    mode, default = inp["mode"], inp["default"]
    op = inp["op"]
    if op == "parts":
        editor, preview = previews.parts(state, mode, default)
        layout = previews.effective_layout(state, mode, default)
        return {"editor": editor, "preview": preview, "layout": layout}
    if op == "show":
        new = previews.show(state, inp["shown"], layout=inp["layout"], mode=mode)
    else:
        new = getattr(previews, op)(state, mode, default)
    return None if new is None else _preview_json(new)


def previews_state(inp: dict[str, Any]) -> Any:
    from untitled3000.core.previews import parse_state, state_to_json

    if inp["op"] == "parse":
        state = parse_state(inp["raw"])
        return None if state is None else _preview_json(state)
    return state_to_json(_preview_state(inp["state"]))


def previews_sash(inp: dict[str, Any]) -> Any:
    from untitled3000.core.previews import sash_position, sash_ratio

    if inp["op"] == "ratio":
        return sash_ratio(inp["position"], inp["total"])
    return sash_position(inp["ratio"], inp["total"], default=inp["default"], minimum=inp["minimum"])


def previews_choose(inp: dict[str, Any]) -> Any:
    from untitled3000.core.previews import Candidate, choose_provider, order_providers

    cands = [Candidate(c["key"], c["plugin"], c["seq"]) for c in inp["candidates"]]
    return {
        "chosen": choose_provider(cands, inp["remembered"]),
        "order": order_providers(cands),
    }


def previews_arguments(inp: dict[str, Any]) -> Any:
    from untitled3000.core import previews

    check = inp["check"]
    if check not in (
        "valid_provider_id",
        "check_debounce",
        "check_placement",
        "check_mode",
        "check_layout",
        "valid_provider_key",
    ):
        raise AssertionError(f"unknown check {check}")
    try:
        return getattr(previews, check)(inp["value"])
    except TypeError:
        return {"error": "type"}
    except ValueError:
        return {"error": "value"}


def previews_layout_info(inp: dict[str, Any]) -> Any:
    from untitled3000.core.previews import layout_info

    state = _preview_state(inp["state"])
    return layout_info(state, inp["mode"], inp["default"], only=inp["only"])


def previews_content(inp: dict[str, Any]) -> Any:
    from untitled3000.core import previews

    op = inp["op"]
    if op == "check":
        try:
            previews.check_content(inp["value"])
        except TypeError:
            return {"error": "type"}
        except ValueError:
            return {"error": "value"}
        return True
    limit = inp["limit"] if inp["limit"] is not None else previews.CONTENT_SCAN_BYTES
    head = previews.head_text(inp["text"].encode("utf-8"), limit)
    if op == "head":
        return head
    pattern = previews.check_content(inp["pattern"])
    return previews.content_matches(pattern, head)


# ------------------------------------------------------------------------------ webview


def webview_page_message(inp: dict[str, Any]) -> Any:
    from untitled3000.core.webview import WebMessageError, parse_page_message

    kw = {"max_bytes": inp["max_bytes"]} if "max_bytes" in inp else {}
    try:
        m = parse_page_message(inp["text"], **kw)
    except WebMessageError as e:
        return {"error": e.code}
    return {"type": m.type, "data": m.data, "key": m.key}


def webview_encode_json(inp: dict[str, Any]) -> Any:
    from untitled3000.core.webview import encode_json

    try:
        return encode_json(inp["value"], max_bytes=inp["max_bytes"])
    except TypeError:
        return {"error": "not_json"}
    except ValueError:
        return {"error": "too_large"}


def _webview_call(name: str) -> Adapter:
    def adapter(inp: dict[str, Any]) -> Any:
        from untitled3000.core import webview

        return getattr(webview, name)(**inp)

    return adapter


def webview_editor_keys(inp: dict[str, Any]) -> Any:
    from untitled3000.core.webview import editor_keys

    return editor_keys(inp["bound"], always=inp["always"])


def pane_layout_parts(inp: dict[str, Any]) -> Any:
    from untitled3000.core.pane_layout import pane_parts

    return pane_parts(inp["text"])


def pane_layout_with_parts(inp: dict[str, Any]) -> Any:
    from untitled3000.core.pane_layout import with_parts

    return with_parts(inp["text"], inp["parts"])


def pane_layout_shown(inp: dict[str, Any]) -> Any:
    from untitled3000.core.pane_layout import part_shown

    return part_shown(inp["part"])


# ------------------------------------------------------------------------------ view_state

_VIEW_STATE_ERRORS = {
    "must be a dict": "not_an_object",
    "larger than": "too_large",
    "not a plugin name": "not_a_plugin_name",
}


def view_state_check(inp: dict[str, Any]) -> Any:
    from untitled3000.core.view_state import MAX_STATE_BYTES, check_state

    limit = inp["max_bytes"] if inp["max_bytes"] is not None else MAX_STATE_BYTES
    try:
        return {"state": check_state(inp["obj"], max_bytes=limit)}
    except (TypeError, ValueError) as e:
        return {"error": _code(str(e), _VIEW_STATE_ERRORS)}


def view_state_set(inp: dict[str, Any]) -> Any:
    from untitled3000.core.view_state import set_state

    try:
        return {"states": set_state(inp["states"], inp["plugin"], inp["obj"])}
    except (TypeError, ValueError) as e:
        return {"error": _code(str(e), _VIEW_STATE_ERRORS)}


def view_state_parse(inp: dict[str, Any]) -> Any:
    from untitled3000.core.view_state import parse_states

    return parse_states(inp["raw"])


# ------------------------------------------------------------------------------ group_nav


def group_nav_pick(inp: dict[str, Any]) -> Any:
    from untitled3000.core.group_nav import pick_group

    ref = inp["ref"]
    try:
        return pick_group(
            [tuple(r) for r in inp["rects"]],
            inp["current"],
            inp["target"],
            ref=tuple(ref) if ref is not None else None,
            recent=inp["recent"],
        )
    except ValueError as e:
        return {
            "error": _code(str(e), {"unknown direction": "unknown_direction", "": "no_such_group"})
        }


# ------------------------------------------------------------------------------ jsonrpc

_JSONRPC_ERRORS = {
    "header block too long": "header_too_long",
    "Content-Length": "bad_content_length",
    "invalid JSON": "invalid_json",
    "empty batch": "empty_batch",
    "request with invalid id": "invalid_id",
    "error response without id": "error_without_id",
    "response for unknown id": "unknown_id",
    "not a JSON-RPC message": "not_jsonrpc",
}


def jsonrpc_frames(inp: dict[str, Any]) -> Any:
    from untitled3000.core.jsonrpc import FrameParser, ProtocolError

    parser = FrameParser()
    out: list[Any] = []
    for chunk in inp["chunks"]:
        for body in parser.feed(chunk.encode("utf-8")):
            if isinstance(body, ProtocolError):
                out.append({"error": _code(body.message, _JSONRPC_ERRORS)})
            else:
                out.append(body)
    return out


def _jsonrpc_event(ev: Any) -> dict[str, Any]:
    from untitled3000.core import jsonrpc as J

    match ev:
        case J.Request():
            return {"type": "request", "id": ev.id, "method": ev.method, "params": ev.params}
        case J.Notification():
            return {"type": "notification", "method": ev.method, "params": ev.params}
        case J.Response():
            return {"type": "response", "id": ev.id, "method": ev.method, "result": ev.result}
        case J.ErrorResponse():
            e = ev.error
            return {
                "type": "error",
                "id": ev.id,
                "method": ev.method,
                "code": e.code,
                "message": e.message,
                "data": e.data,
            }
        case _:
            return {"type": "protocol_error", "error": _code(ev.message, _JSONRPC_ERRORS)}


def jsonrpc_session(inp: dict[str, Any]) -> Any:
    from untitled3000.core import jsonrpc as J

    conn = J.Connection()

    def sent() -> list[Any]:
        out = J.FrameParser().feed(conn.data_to_send())
        assert not any(isinstance(x, J.ProtocolError) for x in out)
        return out

    results: list[Any] = []
    for step in inp["steps"]:
        op = step["op"]
        if op == "request":
            rid = conn.send_request(step["method"], step.get("params"))
            results.append({"id": rid, "sent": sent()})
        elif op == "notify":
            conn.send_notification(step["method"], step.get("params"))
            results.append({"sent": sent()})
        elif op == "respond":
            conn.send_response(step["id"], step["result"])
            results.append({"sent": sent()})
        elif op == "error":
            conn.send_error(step["id"], step["code"], step["message"], step.get("data"))
            results.append({"sent": sent()})
        elif op == "cancel":
            conn.cancel(step["id"])
            results.append({"sent": sent()})
        elif op == "receive":
            data = b"".join(J.encode_frame(m) for m in step["messages"])
            events = [_jsonrpc_event(e) for e in conn.receive(data)]
            results.append({"events": events, "sent": sent()})
        elif op == "pending":
            results.append({"pending": [[k, v] for k, v in conn.pending_requests.items()]})
        else:
            raise AssertionError(f"unknown op {op!r}")
    return results


# ------------------------------------------------------------------------------ plugin_backend


def plugin_backend_after_crash(inp: dict[str, Any]) -> Any:
    from untitled3000.core.plugin_backend import after_crash

    extra = {k: inp[k] for k in ("max_crashes", "window", "backoff") if k in inp}
    d = after_crash(inp["crashes"], inp["now"], **extra)
    return {"crashes": list(d.crashes), "delay": d.delay}


def plugin_backend_argv(inp: dict[str, Any]) -> Any:
    from untitled3000.core.plugin_backend import runner_argv

    return runner_argv(
        inp["python"],
        inp["runner"],
        plugin_dir=inp["plugin_dir"],
        module=inp["module"],
        name=inp["name"],
        args=inp.get("args", []),
    )


_BACKEND_ARGS_ERRORS = {
    "backend name": "bad_name",
    "env must be": "bad_env",
    "args must be": "bad_args",
    "restart must be": "bad_restart",
    "give module": "module_required",
    "must be a module name": "bad_module",
    "declares module": "module_mismatch",
    "allows env": "env_not_allowed",
}


def plugin_backend_check(inp: dict[str, Any]) -> Any:
    from untitled3000.core.plugin_backend import check_backend
    from untitled3000.core.plugin_manifest import BackendContribution

    declared = [
        BackendContribution(d["name"], d["module"], tuple(d["envs"])) for d in inp["declared"]
    ]
    try:
        r = check_backend(
            inp["name"], inp["module"], inp["env"], inp["args"], inp["restart"], declared
        )
    except (ValueError, TypeError) as e:
        return {"error": _code(str(e), _BACKEND_ARGS_ERRORS)}
    return {
        "name": r.name,
        "module": r.module,
        "env": r.env,
        "args": list(r.args),
        "restart": r.restart,
    }


def plugin_backend_project_python(inp: dict[str, Any]) -> Any:
    from untitled3000.core.plugin_backend import project_python, python_candidates

    c = project_python(
        inp["root"],
        inp["configured"],
        files=set(inp["files"]),
        dirs=set(inp["dirs"]),
        windows=inp["windows"],
    )
    return {
        "path": c.path,
        "command": c.command,
        "source": c.source,
        "error": c.error,
        "candidates": python_candidates(inp["root"], inp["configured"], windows=inp["windows"]),
    }


def plugin_backend_transport(inp: dict[str, Any]) -> Any:
    from untitled3000.core.plugin_backend import backend_transport

    return backend_transport(**inp)


def plugin_backend_copy(inp: dict[str, Any]) -> Any:
    from untitled3000.core.plugin_backend import content_hash, copy_target

    return copy_target(inp["plugin"], content_hash((p, d) for p, d in inp["files"]))


# ------------------------------------------------------------------------------ secrets


def secrets_naming(inp: dict[str, Any]) -> Any:
    from untitled3000.core.secrets_naming import SecretNameError, secret_name

    try:
        n = secret_name(inp["plugin"], inp["key"])
    except SecretNameError as e:
        return {"error": e.code}
    return {
        "windows_target": n.target,
        "windows_user": n.windows_user,
        "macos_service": n.service,
        "macos_account": n.account,
        "linux_schema": "org.untitled3000.Secret",
        "linux_attributes": n.attributes,
        "label": n.label,
    }


def secrets_value(inp: dict[str, Any]) -> Any:
    from untitled3000.core.secrets_naming import check_value

    rep = inp.get("repeat")
    value = rep["text"] * rep["times"] if rep is not None else inp["value"]
    code = check_value(value)
    return None if code is None else {"error": code}


def secrets_index(inp: dict[str, Any]) -> Any:
    from untitled3000.core import secrets_naming as sn

    index = sn.parse_index(inp["file"])
    for op in inp["ops"]:
        if "add" in op:
            index = sn.index_add(index, sn.secret_name(*op["add"]))
        elif "remove" in op:
            index = sn.index_remove(index, sn.secret_name(*op["remove"]))
        else:
            index = sn.index_drop_plugin(index, op["drop"])
    return sn.dump_index(index)


# ------------------------------------------------------------------------------ plugin_host


def plugin_host_setting_key(inp: dict[str, Any]) -> Any:
    from untitled3000.core.plugin_host import SettingKeyError, setting_path

    try:
        return {"path": setting_path(inp["plugin"], inp["key"])}
    except TypeError:
        return {"error": "not_a_string"}
    except SettingKeyError as e:
        return {"error": e.code}


def plugin_host_setting_edit(inp: dict[str, Any]) -> Any:
    from untitled3000.core.jsonc import JsoncError
    from untitled3000.core.plugin_host import edit_setting

    try:
        text = edit_setting(
            inp["text"], inp["path"], inp["value"], scope=inp["scope"], remove=inp["remove"]
        )
    except JsoncError:
        return {"error": "not_jsonc"}
    return {"text": text}


def plugin_host_storage(inp: dict[str, Any]) -> Any:
    from untitled3000.core import plugin_host as ph

    op, arg = inp["op"], inp["arg"]
    try:
        if op == "key":
            return {"key": ph.check_storage_key(arg)}
        if op == "encode":
            return {"text": ph.encode_store(arg).decode("utf-8")}
        return {"items": ph.decode_store(arg.encode("utf-8") if arg is not None else None)}
    except TypeError:
        return {"error": "type"}
    except ValueError:
        return {"error": "value"}


def plugin_host_file_dialog(inp: dict[str, Any]) -> Any:
    from untitled3000.core import plugin_host as ph

    if inp["op"] == "filters":
        try:
            return {"wildcard": ph.file_wildcard(ph.check_filters(inp["filters"]))}
        except TypeError:
            return {"error": "type"}
        except ValueError:
            return {"error": "value"}
    if inp["op"] == "extension":
        return ph.with_extension(inp["name"], inp["globs"])
    w = inp["windows"]
    target = ph.dialog_target(inp["default_path"], inp["project_root"], home=inp["home"], windows=w)
    start = ph.split_target(target, is_dir=inp["is_dir"], windows=w)
    return {"target": target, "start": list(start)}


def webview_blob(inp: dict[str, Any]) -> Any:
    import base64

    from untitled3000.core.webview import BlobAssembler, WebMessageError

    assembler = BlobAssembler()
    out: list[Any] = []
    for chunk in inp["chunks"]:
        try:
            got = assembler.feed(chunk)
        except WebMessageError as e:
            out.append({"error": e.code})
            continue
        out.append(
            None if got is None else {"name": got[0], "base64": base64.b64encode(got[1]).decode()}
        )
    return out


# ------------------------------------------------------------------------------ plugin_marks


def _pm_error(e: Exception) -> dict[str, str]:
    return {"error": "type" if isinstance(e, TypeError) else "value"}


def plugin_marks_check(inp: dict[str, Any]) -> Any:
    import dataclasses

    from untitled3000.core import plugin_marks as pm

    kind, a = inp["kind"], inp["args"]
    try:
        if kind == "name":
            return pm.check_collection_name(a["name"])
        if kind == "color":
            return pm.check_color(a["color"])
        if kind == "diagnostic":
            region = tuple(a["region"]) if a.get("region") is not None else None
            out = pm.check_diagnostic(
                a["message"],
                a.get("severity", "error"),
                region,  # pyright: ignore[reportArgumentType]
                a.get("line"),
                a.get("source"),
                a.get("code"),
            )
        elif kind == "margin":
            out = pm.check_margin_marker(
                a.get("text"),
                a.get("icon"),
                a.get("color"),
                a.get("tooltip"),
                a.get("command"),
                a.get("args"),
            )
        else:
            out = pm.check_region_marker(
                a["start_line"],
                a["end_line"],
                a.get("style", "band"),
                a.get("color"),
                a.get("label"),
            )
    except (TypeError, ValueError) as e:
        return _pm_error(e)
    d = dataclasses.asdict(out)
    return {k: list(v) if isinstance(v, tuple) else v for k, v in d.items()}


def plugin_marks_spans(inp: dict[str, Any]) -> Any:
    from untitled3000.core.plugin_marks import DiagItem, diagnostic_spans

    items = [
        DiagItem(
            "m", 1, tuple(it["region"]) if it.get("region") is not None else None, it.get("line")
        )
        for it in inp["items"]
    ]
    try:
        return [list(s) for s in diagnostic_spans(inp["text"], items)]
    except ValueError as e:
        return _pm_error(e)


def _pm_edit(e: dict[str, Any]) -> Any:
    from untitled3000.core.plugin_marks import LineEdit

    return LineEdit(e["kind"], e["line"], e["col"], e["lines"])


def plugin_marks_shift_line(inp: dict[str, Any]) -> Any:
    from untitled3000.core.plugin_marks import shift_line

    return [shift_line(m, _pm_edit(inp["edit"])) for m in inp["lines"]]


def plugin_marks_shift_region(inp: dict[str, Any]) -> Any:
    from untitled3000.core.plugin_marks import shift_region

    out = shift_region(inp["start"], inp["end"], _pm_edit(inp["edit"]))
    return list(out) if out is not None else None


def _pm_regions(rows: list[dict[str, Any]]) -> dict[str, list[Any]]:
    from untitled3000.core.plugin_marks import RegionMark

    out: dict[str, list[Any]] = {}
    for r in rows:
        out.setdefault(r["owner"], []).append(
            RegionMark(r["start"], r["end"], r["style"], r.get("color"), r.get("label"))
        )
    return out


def plugin_backend_paths(inp: dict[str, Any]) -> Any:
    from untitled3000.core.plugin_backend import BackendPaths

    spec = inp["paths"]
    paths = BackendPaths(
        spec["kind"],
        cwd=spec.get("cwd"),
        windows=spec.get("windows", False),
        distro=spec.get("distro"),
        mounts=tuple((a, b) for a, b in spec.get("mounts", [])),
    )
    if inp["direction"] == "to_local":
        return paths.to_local(inp["path"])
    return paths.to_remote(inp["path"])


def plugin_marks_cells(inp: dict[str, Any]) -> Any:
    from untitled3000.core.plugin_marks import MarginMark, margin_cells

    marks: dict[str, dict[int, MarginMark]] = {}
    for m in inp["marks"]:
        marks.setdefault(m["owner"], {})[m["line"]] = MarginMark(
            m["text"], m.get("color"), m.get("tooltip")
        )
    regions = _pm_regions(inp["regions"])
    bound = max(
        [m["line"] for m in inp["marks"]] + [r.end for rs in regions.values() for r in rs] + [0]
    )
    cells = margin_cells(marks, regions, order=inp["order"], last_line=bound)
    return [
        {
            "line": line,
            "text": c.text,
            "color": c.marks[0].color if c.marks else None,
            "band": c.band,
            "tooltip": c.tooltip,
        }
        for line, c in cells.items()
    ]


def plugin_marks_rules(inp: dict[str, Any]) -> Any:
    from untitled3000.core.plugin_marks import separator_rows

    rows = separator_rows(_pm_regions(inp["regions"]), order=inp["order"])
    return [[line, r.label, r.color] for line, rs in rows.items() for r in rs]


ADAPTERS: dict[str, Adapter] = {
    "plugin_backend/transport": plugin_backend_transport,
    "plugin_backend/copy": plugin_backend_copy,
    "plugin_backend/after_crash": plugin_backend_after_crash,
    "plugin_backend/argv": plugin_backend_argv,
    "plugin_backend/check": plugin_backend_check,
    "plugin_backend/project_python": plugin_backend_project_python,
    "plugin_backend/paths": plugin_backend_paths,
    "plugin_host/setting_key": plugin_host_setting_key,
    "plugin_host/setting_edit": plugin_host_setting_edit,
    "plugin_host/storage": plugin_host_storage,
    "plugin_host/file_dialog": plugin_host_file_dialog,
    "jsonrpc/frames": jsonrpc_frames,
    "jsonrpc/session": jsonrpc_session,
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
    "language_packs/parse": language_packs_parse,
    "language_packs/detect": language_packs_detect,
    "language_packs/precedence": language_packs_precedence,
    "language_packs/placeholders": language_packs_placeholders,
    "plugin_manifest/activation": plugin_manifest_activation,
    "plugin_manifest/compatible": plugin_manifest_compatible,
    "plugin_manifest/menu": plugin_manifest_menu,
    "plugin_manifest/environment": plugin_manifest_environment,
    "plugin_manifest/web": plugin_manifest_web,
    "plugin_manifest/backends": plugin_manifest_backends,
    "plugin_manifest/panes": plugin_manifest_panes,
    "plugin_env/requirement": plugin_env_requirement,
    "plugin_env/key": plugin_env_key,
    "plugin_env/plan": plugin_env_plan,
    "plugin_env/layout": plugin_env_layout,
    "plugin_env/missing": plugin_env_missing,
    "plugin_env/choice": plugin_env_choice,
    "plugin_env/modules": plugin_env_modules,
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
    "claude_presence/visible": claude_presence_visible,
    "claude_presence/parse_enabled": claude_presence_parse_enabled,
    "claude_presence/site": claude_presence_site,
    "plugin_context/check": plugin_context_check,
    "plugin_context/keys": plugin_context_keys,
    "view_scroll/first_row": view_scroll_first_row,
    "view_scroll/clamp_line": view_scroll_clamp_line,
    "providers/selector": providers_selector,
    "providers/hover": providers_hover,
    "providers/targets": providers_targets,
    "providers/stale": providers_stale,
    "providers/timeout": providers_timeout,
    "previews/transitions": previews_transitions,
    "previews/state": previews_state,
    "previews/sash": previews_sash,
    "previews/choose": previews_choose,
    "previews/arguments": previews_arguments,
    "previews/layout_info": previews_layout_info,
    "previews/content": previews_content,
    "webview/asset_path": _webview_call("asset_path"),
    "webview/entry_path": _webview_call("entry_path"),
    "webview/uri_path": _webview_call("uri_path"),
    "webview/mime_type": _webview_call("mime_type"),
    "webview/host_label": _webview_call("host_label"),
    "webview/page_url": _webview_call("page_url"),
    "webview/csp": _webview_call("build_csp"),
    "webview/inject_head": _webview_call("inject_head"),
    "webview/theme_vars": _webview_call("theme_vars"),
    "webview/page_owns_key": _webview_call("page_owns_key"),
    "webview/page_message": webview_page_message,
    "webview/encode_json": webview_encode_json,
    "webview/editor_keys": webview_editor_keys,
    "webview/blob": webview_blob,
    "pane_layout/parts": pane_layout_parts,
    "pane_layout/with_parts": pane_layout_with_parts,
    "pane_layout/shown": pane_layout_shown,
    "view_state/check": view_state_check,
    "view_state/set": view_state_set,
    "view_state/parse": view_state_parse,
    "group_nav/pick": group_nav_pick,
    "secrets/naming": secrets_naming,
    "secrets/value": secrets_value,
    "secrets/index": secrets_index,
    "plugin_marks/check": plugin_marks_check,
    "plugin_marks/spans": plugin_marks_spans,
    "plugin_marks/shift_line": plugin_marks_shift_line,
    "plugin_marks/shift_region": plugin_marks_shift_region,
    "plugin_marks/cells": plugin_marks_cells,
    "plugin_marks/rules": plugin_marks_rules,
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
