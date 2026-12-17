"""The settings schema: every setting with its default, JSON type and description.

**The description walker** (:func:`walk_default_settings`) reads ``default_settings.jsonc``
line by line — the one place the trailing ``// description`` comments are parsed. Line
rules: ``"key": {`` (an object over several lines) opens an object, ``}`` closes it,
``// --- x ---`` starts a section, and the text after ``//`` on a key's line is its
comment. The top-level ``"syntax"`` block (per-syntax defaults) is skipped. Every key line
gives a :class:`DocLine` (also the lines that open an object: their comment describes the
object). The generated settings reference (``tools/gen_docs.py``) takes its rows from
:func:`settings_rows`.

**The schema** (:func:`core_settings`, :func:`plugin_settings`; the plugin API's
``Settings.schema()``) lists every setting as one :class:`SettingSpec`, in file order:

* **What is one setting.** A key whose value is written on one line is a setting
  (scalars, lists, ``{}``, an object written inline) — the rows of the reference. A key that
  opens an object over several lines is a *namespace* (``editor``, ``files.watch``) and
  its keys are the settings — except the **maps** of :data:`MAP_SETTINGS`
  (``lsp.servers``, ``terminal.profiles``): their keys are names the user chooses (a server,
  a profile), so each map is **one** setting of type ``object``.
* ``docs`` of a map: the comments of the lines inside it, keyed by the path below the
  setting, its segments joined with ``.`` — a segment's own ``.`` written ``\\.`` and its
  ``\\`` written ``\\\\`` (:func:`doc_path`): ``lsp.servers`` has
  ``"basedpyright.settings"`` → "the server's own settings …".
* ``type``: the JSON type of the default (:func:`json_type`; ``integer`` for an int,
  ``number`` for a float). ``scope``: ``"machine"`` when an untrusted project's value of
  it is held back, at least in part (:func:`~untitled3000.core.settings_scope.touches_machine`),
  else ``"any"``. ``section``: the ``// --- x ---`` heading above it (``x``, without a
  note after it: ``// --- external formatters --- (Format: …)`` is ``external formatters``).

Pure functions, no wx; :func:`default_file_settings` reads the default file once (cached).
"""

from __future__ import annotations

import functools
import re
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Protocol

from untitled3000.core import jsonc
from untitled3000.core.settings import parse_settings_object
from untitled3000.core.settings_check import MAP_SETTINGS
from untitled3000.core.settings_scope import touches_machine

type JsonType = Literal["boolean", "integer", "number", "string", "array", "object", "null"]
type SchemaScope = Literal["machine", "any"]
JSON_TYPES: tuple[JsonType, ...] = (
    "boolean",
    "integer",
    "number",
    "string",
    "array",
    "object",
    "null",
)

_KEY_LINE = re.compile(r'^\s*"(?P<key>[^"]+)"\s*:\s*(?P<rest>.*)$')


@dataclass(frozen=True, slots=True)
class DocLine:
    """A key line of the default settings file."""

    path: tuple[str, ...]  # the key's segments (``("lsp", "servers", "ruff", "command")``)
    comment: str  # the trailing ``// …`` text ("" without one)
    section: str  # the ``// --- x ---`` heading above it ("" before the first one)
    opens: bool  # the line opens an object written over several lines (``"key": {``)

    @property
    def key(self) -> str:
        return ".".join(self.path)


def walk_default_settings(text: str) -> list[DocLine]:
    """Every key line of the default settings file ``text``, in file order (see the module
    docs for the line rules)."""
    stack: list[str] = []
    out: list[DocLine] = []
    section = ""
    skip_depth = 0  # >0 while inside the "syntax" block
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("// ---"):
            section = line.strip("/ -")
            continue
        m = _KEY_LINE.match(raw)
        if m:
            key, rest = m.group("key"), m.group("rest")
            opens = rest.startswith("{") and not rest.split("//")[0].rstrip(", ").endswith("}")
            if skip_depth or (not stack and key == "syntax"):
                if opens:
                    skip_depth += 1
                continue
            comment = rest.split("//", 1)[1].strip() if "//" in rest else ""
            out.append(DocLine((*stack, key), comment, section, opens))
            if opens:
                stack.append(key)
            continue
        if line.startswith("}"):
            if skip_depth:
                skip_depth -= 1
            elif stack:
                stack.pop()
    return out


def settings_rows(text: str, values: Collection[str]) -> list[tuple[str, str, str]]:
    """``(dotted key, comment, section)`` for every setting of the settings reference, in
    file order: the key lines that do not open an object and name a key of ``values`` (the
    flattened default tree's keys) or an object above some of them."""
    rows: list[tuple[str, str, str]] = []
    for d in walk_default_settings(text):
        if d.opens:
            continue
        full = d.key
        if full in values or any(v.startswith(full + ".") for v in values):
            rows.append((full, d.comment, d.section))
    return rows


# == the schema =================================================================================
@dataclass(frozen=True, slots=True)
class SettingSpec:
    """One setting of the schema (the plugin API's ``SettingInfo`` is made from it)."""

    key: str  # dotted: "editor.font_size", "<plugin>.<key>"
    default: Any  # JSON data — shared by the cache: copy it before handing it out
    type: JsonType
    description: str
    section: str
    scope: SchemaScope
    source: str  # "core" or the contributing plugin's name
    docs: Mapping[str, str] = field(default_factory=dict)  # maps only (see the module docs)


class Contribution(Protocol):
    """What :func:`plugin_settings` reads of a contributed setting
    (``core.plugin_manifest.SettingContribution``)."""

    @property
    def key(self) -> str: ...
    @property
    def default(self) -> Any: ...
    @property
    def description(self) -> str: ...
    @property
    def scope(self) -> str: ...


def json_type(value: Any) -> JsonType:
    """The JSON type name of ``value`` (``bool`` before ``int``: ``True`` is a boolean)."""
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list | tuple):
        return "array"
    if isinstance(value, dict):
        return "object"
    return "null"


def escape_segment(segment: str) -> str:
    """A key segment for a dotted path: ``\\`` → ``\\\\``, ``.`` → ``\\.``."""
    return segment.replace("\\", "\\\\").replace(".", "\\.")


def doc_path(parts: Iterable[str]) -> str:
    """The key of ``docs``: the segments, each escaped (:func:`escape_segment`), joined
    with ``.``."""
    return ".".join(escape_segment(p) for p in parts)


_MISSING = object()


def _lookup(tree: Mapping[str, Any], path: tuple[str, ...]) -> Any:
    node: Any = tree
    for part in path:
        if not isinstance(node, dict) or part not in node:
            return _MISSING
        node = node[part]
    return node


def core_settings(text: str) -> list[SettingSpec]:
    """The settings of the default settings file ``text``, in file order (see the module
    docs for what one setting is). Keys the file's lines name but its parsed tree has not
    (a line inside a list) are skipped; a key listed twice counts once. Raises
    :class:`~untitled3000.core.jsonc.JsoncError` for a broken file."""
    tree = parse_settings_object(jsonc.loads(text)).general
    maps = {tuple(m.split(".")) for m in MAP_SETTINGS}
    out: list[SettingSpec] = []
    seen: set[tuple[str, ...]] = set()
    inside: tuple[str, ...] | None = None  # the map whose lines follow
    docs: dict[str, str] = {}
    for d in walk_default_settings(text):
        if inside is not None and len(d.path) > len(inside) and d.path[: len(inside)] == inside:
            if d.comment and _lookup(tree, d.path) is not _MISSING:
                docs[doc_path(d.path[len(inside) :])] = d.comment
            continue
        inside = None
        value = _lookup(tree, d.path)
        if value is _MISSING or d.path in seen or (d.opens and d.path not in maps):
            continue  # not in the tree, listed before, or a namespace
        seen.add(d.path)
        docs = {}
        if d.opens:
            inside = d.path
        scope: SchemaScope = "machine" if touches_machine(d.path) else "any"
        section = d.section.split(" --- ", 1)[0]  # without a note after the heading
        out.append(
            SettingSpec(d.key, value, json_type(value), d.comment, section, scope, "core", docs)
        )  # a map's docs are filled while its lines follow
    return out


def plugin_settings(plugin: str, contributions: Iterable[Contribution]) -> list[SettingSpec]:
    """The settings plugin ``plugin`` contributes (``contributes.settings`` of its manifest,
    in its order): key ``<plugin>.<key>``, the manifest's description, no section and no
    ``docs``; ``scope`` ``"machine"`` when the manifest says so."""
    return [
        SettingSpec(
            f"{plugin}.{c.key}",
            c.default,
            json_type(c.default),
            c.description,
            "",
            "machine" if c.scope == "machine" else "any",
            plugin,
        )
        for c in contributions
    ]


@functools.cache
def editor_sections(path: Path) -> frozenset[str]:
    """The top-level keys of the default settings file at ``path`` (``editor``, ``git``,
    ``lsp``, ``theme`` …, also ``syntax``): the editor's own namespaces. A plugin may not
    be named like one (``core.plugin_manifest``) and never writes one as its own
    (``core.settings_access``)."""
    return frozenset(jsonc.loads(path.read_text(encoding="utf-8")))


@functools.cache
def default_file_settings(path: Path) -> tuple[SettingSpec, ...]:
    """:func:`core_settings` of the default settings file at ``path`` — read and parsed
    once (about 2 ms), then cached for the process. The values are shared: copy them."""
    return tuple(core_settings(path.read_text(encoding="utf-8")))
