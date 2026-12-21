"""Settings validation: unknown keys, keys in the wrong place, misspellings, wrong value types.

A settings file that loads keeps working whatever this module says — the valid keys apply —
but a key the editor does not know does *nothing*, silently. :func:`check_settings_text`
walks a file's text (``core.jsonc_edit`` span tree, so every problem has a position) and
reports what it finds:

* a key that is not a setting, with the right place when the same key exists elsewhere
  ("`editor.markdown` is not a setting — did you mean the top-level `markdown` section?")
  or a close spelling among its siblings (:mod:`difflib`);
* a value whose type does not match the default's (a string for a number, …), or that is
  not one of a setting's few values (``claude.enabled``: ``"auto"``, ``true``, ``false``);
* a theme that does not exist (``theme_names``);
* an unknown syntax id under ``"syntax"``, a key set twice in one object.

The schema (:class:`Schema`, :func:`build_schema`) is the default settings tree — read from
the default file's *text*, merging an object that appears twice — plus the defaults plugins
contribute, with the documented open parts: any object whose default is ``{}`` (e.g.
``files.associations``, ``env``), server and profile names (``lsp.servers.*``,
``terminal.profiles.*``, each checked against the union of the shipped entries' keys),
``lsp.servers.*.settings`` / ``initialization_options``, per-syntax sections (the same
schema again) and the namespaces of plugins that are installed but not loaded.

File kinds (:data:`KINDS`): ``"settings"`` (the user / default file: a tree plus
``"syntax"``), ``"syntax"`` (``<config>/syntax/<name>.jsonc``: one syntax's tree) and
``"project"`` (``.untitled/project.json``: only ``settings`` and ``syntax`` are settings; the
other top-level keys are project config — ``exclude``, ``docker`` … — and plugin sections).

In the project file of a folder that is not trusted, every setting of the scope ``"machine"``
(:mod:`untitled3000.core.settings_scope`) and the ``"python"`` / ``"claude": {"config_dir"}``
project keys are reported as ignored (code ``untrusted``), with how to trust the folder.

Pure functions, no wx, no I/O: the UI reads the files in a worker and turns the
:class:`SettingsProblem` list into diagnostics (``ui/settings_problems.py``).
"""

from __future__ import annotations

import difflib
import json
import math
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from untitled3000.core import jsonc
from untitled3000.core.jsonc_edit import Member, Node, parse
from untitled3000.core.settings_scope import is_machine_key, machine_project_keys
from untitled3000.core.theme import DEFAULT_THEME, THEME_ALIASES, resolve_theme_name

__all__ = ["DEFAULT_THEME", "THEME_ALIASES", "resolve_theme_name"]  # re-exported

type Kind = Literal["settings", "syntax", "project"]
KINDS: tuple[Kind, ...] = ("settings", "syntax", "project")

ERROR, WARNING, INFO = 1, 2, 3  # LSP DiagnosticSeverity values


#: Named entries with a common shape: the key is free, its value is checked against the union
#: of the shipped entries' keys. ``core.settings_schema`` lists each as one setting.
MAP_SETTINGS = ("lsp.servers", "terminal.profiles")
# Values that are not checked at all (server-specific objects).
_OPEN = ("lsp.servers.*.settings", "lsp.servers.*.initialization_options")
#: Types a setting accepts besides its default's (also for plugins' writes,
#: ``core.settings_access``).
ALSO_TYPES: Mapping[str, tuple[str, ...]] = {
    "files.watch.force_polling": ("list",),
    "terminal.profiles.*.command": ("string",),
    "terminal.profiles.*.args": ("string",),
    "terminal.profiles.*.platforms": ("string",),
    "claude.enabled": ("boolean",),
}
# Settings that take only these values (strings / booleans; other types: ``ALSO_TYPES``).
_CHOICES: Mapping[str, tuple[str | bool, ...]] = {
    "claude.enabled": ("auto", True, False),
    "diff.layout": ("unified", "split"),
    "review.default_grouping": ("file", "risk"),
}
# Settings that take a whole number from 0 up (0 = off): a negative, fractional or absurd
# value is read as "off" (``core.agent_turns.parse_limit``).
_WHOLE_NUMBERS = frozenset(
    {
        "review.turn_warn_lines",
        "review.turn_warn_files",
        "review.complexity_min_increase",
        "review.complexity_warn",
    }
)
_WHOLE_MAX = 10**9
# Top-level keys of .untitled/project.json that are project config, not settings.
PROJECT_KEYS = frozenset(
    {
        "name",
        "exclude",
        "python",
        "lsp",
        "micropython",
        "docker",
        "terminal",
        "review",
        "settings",
        "syntax",
    }
)
#: the lists of project.json's ``"review"`` object (``core.review.risk.RULE_KEYS``)
REVIEW_RULE_KEYS = ("critical_paths", "sensitive_calls", "test_paths")
_MAX_MOVES = 3  # "a → b" pairs listed in one message
UNTRUSTED_HINT = (
    "this folder is not trusted and the setting chooses a program to run — "
    "Project: Trust This Folder applies it"
)


# == the schema ================================================================================
@dataclass
class SchemaNode:
    """A namespace (``children`` / ``wildcard``) or a setting (``default``)."""

    children: dict[str, SchemaNode] | None = None  # None: a setting (leaf)
    wildcard: SchemaNode | None = None  # free names, each with this shape
    default: Any = None
    open: bool = False  # anything goes (no type, no keys checked)
    also: tuple[str, ...] = ()  # more accepted types (``ALSO_TYPES``)

    @property
    def is_namespace(self) -> bool:
        return self.children is not None

    def child(self, key: str) -> SchemaNode | None:
        if self.children is None:
            return None
        return self.children.get(key) or self.wildcard


@dataclass
class Schema:
    root: SchemaNode
    syntaxes: frozenset[str] = frozenset()
    #: every known path (namespaces and settings) → node, for "did you mean …" lookups
    paths: dict[tuple[str, ...], SchemaNode] = field(default_factory=dict)
    #: setting aliases of plugins (API 1.8.0): old key → the plugin's key
    aliases: dict[tuple[str, ...], str] = field(default_factory=dict)

    def node(self, path: Sequence[str]) -> SchemaNode | None:
        n: SchemaNode | None = self.root
        for part in path:
            n = n.child(part) if n is not None else None
            if n is None:
                return None
        return n


def _from_value(value: Any) -> SchemaNode:
    if isinstance(value, dict) and value:
        return SchemaNode(children={k: _from_value(v) for k, v in value.items()})
    if value is None:
        return SchemaNode(default=None, open=True)  # e.g. initialization_options: null
    if isinstance(value, dict):
        return SchemaNode(default={}, open=True)  # {} = an open map (associations, env …)
    return SchemaNode(default=value)


def _union(nodes: Iterable[SchemaNode]) -> SchemaNode:
    out = SchemaNode(children={})
    assert out.children is not None
    for n in nodes:
        for k, c in (n.children or {}).items():
            out.children.setdefault(k, c)
    return out


def _at(root: SchemaNode, pattern: str) -> list[SchemaNode]:
    """Nodes matching a dotted ``pattern`` (``*`` = the wildcard entry)."""
    found = [root]
    for part in pattern.split("."):
        nxt: list[SchemaNode] = []
        for n in found:
            if part == "*":
                if n.wildcard is not None:
                    nxt.append(n.wildcard)
            elif n.children is not None and part in n.children:
                nxt.append(n.children[part])
        found = nxt
    return found


def build_schema(
    default_tree: Mapping[str, Any],
    *,
    plugin_tree: Mapping[str, Any] | None = None,
    open_namespaces: Iterable[str] = (),
    syntaxes: Iterable[str] = (),
    aliases: Mapping[str, str] | None = None,
) -> Schema:
    """The schema of the default settings tree (without its ``"syntax"`` section) plus the
    plugins' setting defaults (``{plugin: {key: default}}``); ``open_namespaces``: top-level
    names whose content is not checked (installed plugins that are not loaded)."""
    tree = {k: v for k, v in default_tree.items() if k != "syntax"}
    root = _from_value(dict(tree))
    assert root.children is not None
    for k, v in (plugin_tree or {}).items():
        root.children.setdefault(k, _from_value(v))
    for name in open_namespaces:
        root.children.setdefault(name, SchemaNode(default={}, open=True))
    for pattern in MAP_SETTINGS:
        for n in _at(root, pattern):
            if n.children:
                n.wildcard = _union(n.children.values())
                n.children = {}
    for pattern in _OPEN:
        for n in _at(root, pattern):
            n.children, n.wildcard, n.open = None, None, True
    for pattern, types in ALSO_TYPES.items():
        for n in _at(root, pattern):
            n.also = types
    schema = Schema(root, frozenset(syntaxes))
    schema.aliases = {tuple(a.split(".")): t for a, t in (aliases or {}).items()}

    def index(n: SchemaNode, path: tuple[str, ...]) -> None:
        if path:
            schema.paths[path] = n
        for k, c in (n.children or {}).items():
            index(c, (*path, k))

    index(root, ())
    return schema


def default_tree_from_text(text: str) -> dict[str, Any]:
    """The default settings tree from the default file's text; an object that appears twice
    in the same object is merged (not "the last one wins" as in :mod:`json`)."""
    node = parse(text)
    value = _value(text, node, merge=True) if node is not None else {}
    return value if isinstance(value, dict) else {}


# == values from the span tree =================================================================
def _value(text: str, node: Node, *, merge: bool = False) -> Any:
    if node.kind == "object":
        out: dict[str, Any] = {}
        for m in node.members:
            v = _value(text, m.value, merge=merge)
            if merge and isinstance(v, dict) and isinstance(out.get(m.key), dict):
                _merge(out[m.key], v)
            else:
                out[m.key] = v
        return out
    if node.kind == "array":
        return [_value(text, i.value, merge=merge) for i in node.items]
    return json.loads(text[node.start : node.end], strict=False)


def _merge(dst: dict[str, Any], src: Mapping[str, Any]) -> None:
    for k, v in src.items():
        if isinstance(v, dict) and isinstance(dst.get(k), dict):
            _merge(dst[k], v)
        else:
            dst[k] = v


# == problems ==================================================================================
@dataclass(frozen=True, slots=True)
class SettingsProblem:
    """One finding at ``text[start:end]`` (character offsets of the key, or of the value);
    ``line`` / ``col`` / ``end_line`` / ``end_col``: 0-based, columns in UTF-8 bytes (like
    ``core.textpos.Pos``)."""

    message: str
    key: str  # dotted path as written, "" for the file itself
    start: int
    end: int
    line: int
    col: int
    end_line: int
    end_col: int
    severity: int = WARNING
    # unknown | moved | misspelled | type | theme | syntax | duplicate | parse | untrusted
    code: str = "unknown"


class _Lines:
    def __init__(self, text: str) -> None:
        self.text = text
        self.starts = [0]
        for i, c in enumerate(text):
            if c == "\n":
                self.starts.append(i + 1)

    def pos(self, offset: int) -> tuple[int, int]:
        import bisect

        line = bisect.bisect_right(self.starts, offset) - 1
        start = self.starts[line]
        return line, len(self.text[start:offset].encode("utf-8"))


def _type_name(v: Any) -> str:
    if isinstance(v, bool):
        return "boolean"
    if isinstance(v, int | float):
        return "number"
    if isinstance(v, str):
        return "string"
    if isinstance(v, list):
        return "list"
    if isinstance(v, dict):
        return "object"
    return "null"


def _article(type_name: str) -> str:
    return "an" if type_name[0] in "aeiou" else "a"


def _fmt(path: Sequence[str]) -> str:
    return "`" + ".".join(path) + "`"


def _leaves(v: Any, prefix: tuple[str, ...] = ()) -> list[tuple[tuple[str, ...], Any]]:
    """(path, value) of the settings inside a value (dicts expanded)."""
    if isinstance(v, dict) and v:
        out: list[tuple[tuple[str, ...], Any]] = []
        for k, c in v.items():
            out.extend(_leaves(c, (*prefix, k)))
        return out
    return [(prefix, v)]


class _Checker:
    def __init__(
        self,
        text: str,
        schema: Schema,
        *,
        theme_names: Collection[str] | None,
        default_theme: str,
    ) -> None:
        self.text = text
        self.schema = schema
        self.theme_names = theme_names
        self.default_theme = default_theme
        self.lines = _Lines(text)
        self.problems: list[SettingsProblem] = []

    # -- reporting -------------------------------------------------------------------------
    def report(
        self,
        message: str,
        key: Sequence[str],
        start: int,
        end: int,
        *,
        code: str,
        severity: int = WARNING,
    ) -> None:
        line, col = self.lines.pos(start)
        end_line, end_col = self.lines.pos(end)
        self.problems.append(
            SettingsProblem(
                message, ".".join(key), start, end, line, col, end_line, end_col, severity, code
            )
        )

    def key_span(self, m: Member) -> tuple[int, int]:
        """The key's quoted text."""
        t, i = self.text, m.key_start + 1
        while i < len(t) and t[i] != '"':
            i += 2 if t[i] == "\\" else 1
        return m.key_start, min(i + 1, len(t))

    # -- walking ---------------------------------------------------------------------------
    def check_tree(self, node: Node, prefix: tuple[str, ...], *, split_top: bool) -> None:
        """An object of settings (the top of a file or of a per-syntax section)."""
        if node.kind != "object":
            self.report("settings must be an object", prefix, node.start, node.end, code="type")
            return
        self.duplicates(node, prefix)
        for m in node.members:
            path = tuple(m.key.split(".")) if split_top and "." in m.key else (m.key,)
            self.member(m, path, self.schema.root, (), shown=(*prefix, *path))

    def duplicates(self, node: Node, prefix: tuple[str, ...]) -> None:
        seen: dict[str, Member] = {}
        for m in node.members:
            first = seen.get(m.key)
            if first is None:
                seen[m.key] = m
                continue
            s, e = self.key_span(m)
            self.report(
                f"{_fmt((*prefix, m.key))} is set twice in this object — only the later one "
                "is read",
                (*prefix, m.key),
                s,
                e,
                code="duplicate",
            )

    def member(
        self,
        m: Member,
        path: tuple[str, ...],
        parent: SchemaNode,
        parent_path: tuple[str, ...],
        *,
        shown: tuple[str, ...],
    ) -> None:
        """Check ``m`` whose key adds ``path`` (one part, several for a dotted top-level key)
        below ``parent``."""
        node: SchemaNode | None = parent
        here = parent_path
        for i, part in enumerate(path):
            assert node is not None
            if node.open:
                return
            nxt = node.child(part) if node.is_namespace else None
            if nxt is None:
                rest = path[i + 1 :]
                if not self.aliased(m, (*here, part, *rest), shown):
                    self.unknown(m, (*here, part), rest, node, shown=shown)
                return
            node, here = nxt, (*here, part)
        assert node is not None
        self.value(m.value, node, here, shown)

    def value(
        self, v: Node, node: SchemaNode, path: tuple[str, ...], shown: tuple[str, ...]
    ) -> None:
        if node.open and node.default is None:
            return  # any value
        if node.is_namespace:
            if v.kind != "object":
                self.report(
                    f"{_fmt(shown)} is a section: it takes an object "
                    f'{{"…": …}}, not {_article(_type_name(_value(self.text, v)))} '
                    f"{_type_name(_value(self.text, v))}",
                    shown,
                    v.start,
                    v.end,
                    code="type",
                )
                return
            self.duplicates(v, shown)
            for m in v.members:
                self.member(m, (m.key,), node, path, shown=(*shown, m.key))
            return
        self.leaf_type(v, node, path, shown)

    def leaf_type(
        self, v: Node, node: SchemaNode, path: tuple[str, ...], shown: tuple[str, ...]
    ) -> None:
        value = _value(self.text, v)
        if value is None:
            return  # null: "unset" for many readers — not obviously wrong
        want = _type_name(node.default)
        got = _type_name(value)
        if got != want and got not in node.also:
            example = json.dumps(node.default, ensure_ascii=False)
            if len(example) > 40:
                example = example[:37] + "…"
            self.report(
                f"{_fmt(shown)} should be {_article(want)} {want} (default: {example}), "
                f"not {_article(got)} {got}",
                shown,
                v.start,
                v.end,
                code="type",
            )
            return
        if path == ("theme",) and isinstance(value, str):
            self.theme(v, value, shown)
        if ".".join(path) in _WHOLE_NUMBERS and isinstance(value, int | float):
            whole = (
                not isinstance(value, bool)
                and math.isfinite(value)
                and value == int(value)
                and 0 <= value <= _WHOLE_MAX
            )
            if not whole:
                self.report(
                    f"{_fmt(shown)} should be a whole number from 0 to {_WHOLE_MAX} "
                    f"(0 = off), not {json.dumps(value)}; it is read as off",
                    shown,
                    v.start,
                    v.end,
                    code="type",
                )
                return
        choices = _CHOICES.get(".".join(path))
        if choices is not None and not any(type(value) is type(c) and value == c for c in choices):
            listed = [json.dumps(c) for c in choices]
            allowed = ", ".join(listed[:-1]) + " or " + listed[-1]
            self.report(
                f"{_fmt(shown)} should be {allowed}, not {json.dumps(value, ensure_ascii=False)}",
                shown,
                v.start,
                v.end,
                code="type",
            )

    def theme(self, v: Node, name: str, shown: tuple[str, ...]) -> None:
        names = self.theme_names
        if names is None:
            return
        resolved = resolve_theme_name(name)
        if resolved in names:
            return
        available = ", ".join(sorted(names))
        aliases = " / ".join(f'"{a}"' for a in THEME_ALIASES)
        close = difflib.get_close_matches(resolved, list(names), n=1, cutoff=0.6)
        hint = f" — did you mean `{close[0]}`?" if close else "."
        self.report(
            f"theme `{name}` not found{hint} Available: {available} ({aliases} work too); "
            f"using {self.default_theme}",
            shown,
            v.start,
            v.end,
            code="theme",
        )

    # -- unknown keys ----------------------------------------------------------------------
    def aliased(self, m: Member, full: tuple[str, ...], shown: tuple[str, ...]) -> bool:
        """``full`` is a plugin's setting alias (a note), or an object holding only aliases
        (each a note): True when reported."""
        aliases = self.schema.aliases
        target = aliases.get(full)
        if target is not None:
            s, e = self.key_span(m)
            plugin = target.split(".", 1)[0]
            self.report(
                f"{_fmt(shown)} is now {_fmt(tuple(target.split('.')))} (plugin {plugin})",
                shown,
                s,
                e,
                code="alias",
                severity=INFO,
            )
            return True
        n = len(full)
        if m.value.kind != "object" or not any(a[:n] == full for a in aliases):
            return False
        for inner in m.value.members:
            if not self.aliased(inner, (*full, inner.key), (*shown, inner.key)):
                s, e = self.key_span(inner)
                self.report(
                    f"{_fmt((*shown, inner.key))} is not a setting", (*shown, inner.key), s, e,
                    code="unknown",
                )  # fmt: skip
        return True

    def unknown(
        self,
        m: Member,
        path: tuple[str, ...],
        rest: tuple[str, ...],
        parent: SchemaNode,
        *,
        shown: tuple[str, ...],
    ) -> None:
        """``path`` (schema path) is not a setting; ``rest`` = more parts of a dotted key."""
        s, e = self.key_span(m)
        value = _value(self.text, m.value)
        # the value as written below the unknown part ({"preview": {"layout": …}} for
        # "editor.markdown"; a dotted inner key such as "markdown.preview" counts as a path)
        parts = (*path[-1].split("."), *rest)
        for p in reversed(rest):
            value = {p: value}
        where = self.relocate(path[:-1], parts, value)
        name = _fmt(shown)
        if where is not None:
            target, moves = where
            if len(target) == len(parts) and target == parts:
                section = (
                    f"the top-level {_fmt(target)} section"
                    if self.schema.paths[target].is_namespace
                    else f"the top-level {_fmt(target)}"
                )
                msg = f"{name} is not a setting — did you mean {section}?"
            else:
                msg = f"{name} is not a setting here — did you mean {_fmt(target)}?"
            if moves:
                listed = ", ".join(f"{_fmt(a)} → {_fmt(b)}" for a, b in moves[:_MAX_MOVES])
                more = ", …" if len(moves) > _MAX_MOVES else ""
                msg += f" ({listed}{more})"
            self.report(msg, shown, s, e, code="moved")
            return
        spelled = self._spell(parent, (path[-1], *rest))
        if spelled is not None:
            fixed = (*shown[: len(shown) - len(rest) - 1], *spelled)
            self.report(
                f"{name} is not a setting — did you mean {_fmt(fixed)}?",
                shown,
                s,
                e,
                code="misspelled",
            )
            return
        inside = f" (no such key in {_fmt(path[:-1])})" if path[:-1] else ""
        self.report(f"{name} is not a setting{inside}", shown, s, e, code="unknown")

    @staticmethod
    def _spell(node: SchemaNode, parts: Sequence[str]) -> tuple[str, ...] | None:
        """``parts`` below ``node`` with misspelled names corrected (the first one must be
        misspelled); None when one has no close match."""
        out: list[str] = []
        n: SchemaNode | None = node
        for i, part in enumerate(parts):
            if n is None or n.open or not n.is_namespace:
                return (*out, *parts[i:]) if out else None
            nxt = n.child(part)
            if nxt is None or i == 0:
                names = list((n.children or {}).keys())
                close = difflib.get_close_matches(part, names, n=1, cutoff=0.75)
                if not close:
                    return None
                part = close[0]
                nxt = n.child(part)
            out.append(part)
            n = nxt
        return tuple(out)

    def relocate(
        self, here: tuple[str, ...], parts: tuple[str, ...], value: Any
    ) -> tuple[tuple[str, ...], list[tuple[tuple[str, ...], tuple[str, ...]]]] | None:
        """Where ``parts`` (with ``value``) is a setting / section: (path, leaf moves)."""
        n = len(parts)
        best: tuple[int, int, tuple[str, ...]] | None = None
        for q, node in self.schema.paths.items():
            if len(q) < n or q[-n:] != parts or q[: len(q) - n] == here:
                continue
            score = self._fit(node, value)
            if score <= 0:
                continue
            rank = (score, -len(q), q)
            if best is None or rank[:2] > best[:2]:
                best = rank
        if best is None:
            return None
        target = best[2]
        moves: list[tuple[tuple[str, ...], tuple[str, ...]]] = []
        if isinstance(value, dict) and value:
            base = (*here, *parts)
            for leaf, _v in _leaves(value):
                if self.schema.node((*target, *leaf)) is not None:
                    moves.append(((*base, *leaf), (*target, *leaf)))
        return target, moves

    def _fit(self, node: SchemaNode, value: Any) -> int:
        """How many of ``value``'s settings are valid below ``node`` (1 for a fitting leaf)."""
        if node.is_namespace:
            if not isinstance(value, dict):
                return 0
            ok = 0
            for leaf, v in _leaves(value):
                n: SchemaNode | None = node
                for part in leaf:
                    if n is None or n.open:
                        break
                    n = n.child(part)
                if n is not None and (n.open or not n.is_namespace) and self._type_ok(n, v):
                    ok += 1
            return ok
        return 1 if self._type_ok(node, value) else 0

    @staticmethod
    def _type_ok(node: SchemaNode, value: Any) -> bool:
        if node.open or value is None:
            return True
        got = _type_name(value)
        return got == _type_name(node.default) or got in node.also

    # -- file kinds ------------------------------------------------------------------------
    def settings_file(self, root: Node) -> None:
        if root.kind != "object":
            self.report(
                "a settings file must contain an object", (), root.start, root.end, code="type"
            )
            return
        self.duplicates(root, ())
        for m in root.members:
            if m.key == "syntax":
                self.syntax_map(m, ("syntax",))
                continue
            path = tuple(m.key.split(".")) if "." in m.key else (m.key,)
            self.member(m, path, self.schema.root, (), shown=path)

    def syntax_map(self, m: Member, shown: tuple[str, ...]) -> None:
        v = m.value
        if v.kind != "object":
            self.report(
                f'{_fmt(shown)} maps syntax names to settings, e.g. {{"python": {{…}}}}',
                shown,
                v.start,
                v.end,
                code="type",
            )
            return
        self.duplicates(v, shown)
        for sm in v.members:
            here = (*shown, sm.key)
            if self.schema.syntaxes and sm.key not in self.schema.syntaxes:
                s, e = self.key_span(sm)
                close = difflib.get_close_matches(sm.key, sorted(self.schema.syntaxes), n=1)
                hint = f" — did you mean `{close[0]}`?" if close else ""
                self.report(
                    f"{_fmt(here)}: `{sm.key}` is not a syntax id{hint}",
                    here,
                    s,
                    e,
                    code="syntax",
                )
                continue
            self.check_tree(sm.value, here, split_top=True)

    def untrusted(self, root: Node) -> None:
        """The machine settings and project keys of an untrusted folder's project file."""
        for m in root.members:
            if m.key == "settings" and m.value.kind == "object":
                for sm in m.value.members:
                    if sm.key != "syntax":
                        path = tuple(sm.key.split(".")) if "." in sm.key else (sm.key,)
                        self._machine(sm, path, path)
            elif m.key == "syntax" and m.value.kind == "object":
                for sm in m.value.members:
                    if sm.value.kind != "object":
                        continue
                    for tm in sm.value.members:
                        path = tuple(tm.key.split(".")) if "." in tm.key else (tm.key,)
                        self._machine(tm, path, ("syntax", sm.key, *path))
        raw: dict[str, Any] = {}
        for m in root.members:
            if m.key == "python" or (m.key == "claude" and m.value.kind == "object"):
                try:
                    raw[m.key] = _value(self.text, m.value)
                except ValueError:
                    continue
        found = machine_project_keys(raw)
        for m in root.members:
            if m.key == "python" and "python" in found:
                s, e = self.key_span(m)
                self.report(
                    f'"python" is ignored: {UNTRUSTED_HINT}', ("python",), s, e, code="untrusted"
                )
            elif m.key == "claude" and "claude.config_dir" in found:
                for sm in m.value.members:
                    if sm.key == "config_dir":
                        s, e = self.key_span(sm)
                        self.report(
                            f"`claude.config_dir` is ignored: {UNTRUSTED_HINT}",
                            ("claude", "config_dir"),
                            s,
                            e,
                            code="untrusted",
                        )

    def _machine(self, m: Member, path: tuple[str, ...], shown: tuple[str, ...]) -> None:
        if is_machine_key(path):
            s, e = self.key_span(m)
            self.report(
                f"`{'.'.join(shown)}` is ignored: {UNTRUSTED_HINT}",
                shown,
                s,
                e,
                code="untrusted",
            )
            return
        if m.value.kind == "object":
            for sm in m.value.members:
                self._machine(sm, (*path, sm.key), (*shown, sm.key))

    def review_rules(self, m: Member) -> None:
        """project.json ``"review": {"critical_paths": […], "sensitive_calls": […],
        "test_paths": […]}``: lists of strings (the risk triage rules; they only raise)."""
        if m.value.kind != "object":
            self.report(
                '"review" must be an object with the lists '
                + ", ".join(f'"{k}"' for k in REVIEW_RULE_KEYS),
                ("review",),
                m.value.start,
                m.value.end,
                code="type",
            )
            return
        for sm in m.value.members:
            s, e = self.key_span(sm)
            if sm.key not in REVIEW_RULE_KEYS:
                near = difflib.get_close_matches(sm.key, REVIEW_RULE_KEYS, n=1)
                hint = f" — did you mean `{near[0]}`?" if near else ""
                self.report(
                    f"`review.{sm.key}` is not read; the project rules are "
                    + ", ".join(f"`{k}`" for k in REVIEW_RULE_KEYS)
                    + hint,
                    ("review", sm.key),
                    s,
                    e,
                    code="unknown",
                )
                continue
            v = sm.value
            items = v.items if v.kind == "array" else []
            if v.kind != "array" or any(
                self.text[i.value.start : i.value.start + 1] != '"' for i in items
            ):
                self.report(
                    f"`review.{sm.key}` must be a list of strings",
                    ("review", sm.key),
                    v.start,
                    v.end,
                    code="type",
                )

    def project_file(self, root: Node) -> None:
        if root.kind != "object":
            return  # reported by the loader
        for m in root.members:
            if m.key == "settings":
                if m.value.kind != "object":
                    self.check_tree(m.value, ("settings",), split_top=True)
                    continue
                for sm in m.value.members:
                    if sm.key == "syntax":
                        s, e = self.key_span(sm)
                        self.report(
                            "`settings.syntax` is not read — per-syntax project settings go "
                            'into the top-level "syntax" object of project.json',
                            ("settings", "syntax"),
                            s,
                            e,
                            code="moved",
                        )
                rest = Node("object", m.value.start, m.value.end)
                rest.members = [sm for sm in m.value.members if sm.key != "syntax"]
                self.check_tree(rest, ("settings",), split_top=True)
            elif m.key == "syntax":
                self.syntax_map(m, ("syntax",))
            elif m.key == "claude" and m.value.kind == "object":
                # project config: "claude": {"config_dir": …} (the Claude Code terminals of
                # this project); the claude.* settings (presets …) go into "settings"
                for sm in m.value.members:
                    if sm.key == "config_dir":
                        continue
                    s, e = self.key_span(sm)
                    self.report(
                        f"`claude.{sm.key}` at the top of project.json is not read — only "
                        f"`config_dir` is; did you mean `settings.claude.{sm.key}` (inside the "
                        '"settings" object)?',
                        ("claude", sm.key),
                        s,
                        e,
                        code="moved",
                    )
            elif m.key == "review":
                self.review_rules(m)
            elif m.key not in PROJECT_KEYS and m.key in (self.schema.root.children or {}):
                node = self.schema.root.children[m.key] if self.schema.root.children else None
                if node is not None and node.open:
                    continue  # a plugin's own section
                s, e = self.key_span(m)
                self.report(
                    f"`{m.key}` at the top of project.json is not a setting — did you mean "
                    f'`settings.{m.key}` (inside the "settings" object)?',
                    (m.key,),
                    s,
                    e,
                    code="moved",
                    severity=INFO,
                )


def check_settings_text(
    text: str,
    schema: Schema,
    *,
    kind: Kind = "settings",
    theme_names: Collection[str] | None = None,
    default_theme: str = DEFAULT_THEME,
    trusted: bool = True,
) -> list[SettingsProblem]:
    """Problems of one settings file (see the module docs); a syntax error is one ``parse``
    problem (``severity`` error). ``theme_names``: the themes that exist (None = don't check
    ``"theme"``). ``trusted`` False (a project file): its machine settings are reported as
    ignored."""
    if text.startswith("\ufeff"):
        text = " " + text[1:]  # keep the offsets
    checker = _Checker(text, schema, theme_names=theme_names, default_theme=default_theme)
    try:
        root = parse(text)
    except jsonc.JsoncError as e:
        offset = _offset_of(text, e.line, e.col)
        checker.report(e.msg, (), offset, offset, code="parse", severity=ERROR)
        return checker.problems
    if root is None:
        return []
    if kind == "settings":
        checker.settings_file(root)
    elif kind == "syntax":
        checker.check_tree(root, (), split_top=True)
    else:
        checker.project_file(root)
        if not trusted and root.kind == "object":
            checker.untrusted(root)
    return sorted(checker.problems, key=lambda p: p.start)


def _offset_of(text: str, line: int, col: int) -> int:
    """Character offset of a 1-based (line, column)."""
    pos = 0
    for _ in range(max(0, line - 1)):
        nl = text.find("\n", pos)
        if nl < 0:
            return len(text)
        pos = nl + 1
    return min(len(text), pos + max(0, col - 1))


def summary(count: int) -> str:
    """Status-bar text: "settings: 3 problems — click to see"."""
    return f"settings: {count} problem{'s' if count != 1 else ''} — click to see"
