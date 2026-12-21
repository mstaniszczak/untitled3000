"""Layered settings (JSONC files, nested namespaces).

Settings are a tree of namespaces: ``{"editor": {"font_size": 11}}``. Keys are addressed with
dotted paths: ``get("editor.font_size")``. In files, a *top-level* dotted key
(``"editor.font_size": 11``) is accepted too and merged into the tree, so both styles mix.
Dotted keys *inside* objects are not split (``files.associations = {"*.mpy.txt": "python"}``
has one key ``*.mpy.txt``).

Objects merge across layers, key by key and recursively: ``get("files.associations")`` is
the deep merge of every layer's object, exactly the value at that key in :meth:`effective`;
``get("files")`` is the merged namespace. Any other value (a list, a string, ``null``) of a
higher layer replaces the lower layers' value as a whole, and replaces an object too.

Resolution chain for ``get(key, syntax=s)``, lowest to highest priority:

    default  →  plugins  →  user  →  default[syntax]  →  user[syntax]  →  project  →
    project[syntax]

A language pack's language that ``extends`` another (API 1.8.0) reads the parent's section
just below its own in each layer: ``default[parent] → default[syntax] → user[parent] → …``.

The ``plugins`` layer holds the setting defaults plugins contribute in their manifests
(``contributes.settings``, set by the plugin host — never loaded from a file).

File formats
------------
* ``data/default_settings.jsonc`` and ``<config>/settings.jsonc``: the settings tree plus an
  optional ``"syntax": {"python": {...}}`` object (same tree format per syntax).
* ``<config>/syntax/<name>.jsonc``: settings tree for that syntax (merged over the user
  file's ``syntax.<name>`` section).
* ``<project>/.untitled/project.json``: project config; its ``"settings"`` object and
  ``"syntax"`` object are the project layer. Other keys are project config, not settings.

Setting scopes
--------------
Settings of the scope ``"machine"`` (:mod:`untitled3000.core.settings_scope`: they name a
program, its arguments or environment, or an interpreter) apply from the project layer only
when the project folder is trusted (:mod:`untitled3000.core.trust`). ``SettingsLoader``
applies the project layer without them otherwise and keeps their keys in
:attr:`SettingsLoader.held_back` (reported in the Settings Problems pane);
:meth:`SettingsLoader.reapply_project` applies the layer again when the folder's trust
changes.
"""

from __future__ import annotations

import copy
import logging
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from untitled3000.core import jsonc
from untitled3000.core.disposable import Disposable
from untitled3000.core.project import exclude_patterns
from untitled3000.core.settings_scope import split_tree
from untitled3000.core.syntax import REGISTRY

log = logging.getLogger(__name__)

LAYERS = ("default", "plugins", "user", "project")
_MISSING = object()
_SHADOWED = object()


Tree = dict[str, Any]


def lookup(tree: Tree, key: str) -> Any:
    """Value at dotted ``key`` in ``tree`` or ``_MISSING``."""
    node: Any = tree
    for part in key.split("."):
        if not isinstance(node, dict) or part not in node:
            return _MISSING
        node = node[part]
    return node


def _lookup_parts(tree: Tree, parts: list[str]) -> Any:
    """Like :func:`lookup`; ``_SHADOWED`` when a proper prefix of the path holds a value
    that is not an object."""
    node: Any = tree
    for part in parts:
        if not isinstance(node, dict):
            return _SHADOWED
        if part not in node:
            return _MISSING
        node = node[part]
    return node


def _set_path(tree: Tree, parts: list[str], value: Any) -> None:
    node = tree
    for part in parts[:-1]:
        nxt = node.get(part)
        if not isinstance(nxt, dict):
            nxt = {}
            node[part] = nxt
        node = nxt
    last = parts[-1]
    if isinstance(value, dict) and isinstance(node.get(last), dict):
        deep_merge(node[last], value)
    else:
        node[last] = value


def deep_merge(dst: Tree, src: Tree) -> Tree:
    """Merge ``src`` into ``dst`` recursively (in place); returns ``dst``."""
    for k, v in src.items():
        if isinstance(v, dict) and isinstance(dst.get(k), dict):
            deep_merge(dst[k], v)
        else:
            dst[k] = _copy(v)
    return dst


def _copy(v: Any) -> Any:
    return deep_merge({}, v) if isinstance(v, dict) else v


def normalize_tree(obj: Tree) -> Tree:
    """Turn top-level dotted keys into nested namespaces, merging with nested objects."""
    out: Tree = {}
    for k, v in obj.items():
        _set_path(out, k.split(".") if "." in k else [k], _copy(v))
    return out


def flatten(tree: Tree, prefix: str = "") -> dict[str, Any]:
    """Leaf paths → values (objects are expanded; used for change detection)."""
    out: dict[str, Any] = {}
    for k, v in tree.items():
        path = f"{prefix}{k}"
        if isinstance(v, dict) and v:
            out.update(flatten(v, path + "."))
        else:
            out[path] = v
    return out


@dataclass
class LayerData:
    general: Tree = field(default_factory=dict)  # nested settings tree
    syntax: dict[str, Tree] = field(default_factory=dict)

    def keys(self) -> set[str]:
        out = set(flatten(self.general))
        for d in self.syntax.values():
            out.update(flatten(d))
        return out


def _diff(old: Tree, new: Tree) -> set[str]:
    o, n = flatten(old), flatten(new)
    return {k for k in o.keys() | n.keys() if o.get(k, _MISSING) != n.get(k, _MISSING)}


def _changed_keys(old: LayerData, new: LayerData) -> set[str]:
    changed = _diff(old.general, new.general)
    for s in old.syntax.keys() | new.syntax.keys():
        changed |= _diff(old.syntax.get(s, {}), new.syntax.get(s, {}))
    return changed


def _aliased_tree(tree: Tree, aliases: Mapping[str, str]) -> Tree:
    """``tree`` with each alias's value copied to its target where the tree sets the alias
    but not the target (the same tree when nothing applies; else a copy)."""
    out = tree
    for alias, target in aliases.items():
        v = lookup(tree, alias)
        if v is _MISSING or v is _SHADOWED or lookup(out, target) is not _MISSING:
            continue
        if out is tree:
            out = copy.deepcopy(tree)
        _set_path(out, target.split("."), copy.deepcopy(v))
    return out


def pick_aliases(
    claims: Iterable[tuple[str, Mapping[str, str]]], editor_defaults: Tree
) -> tuple[dict[str, str], list[tuple[str, str]]]:
    """The setting aliases in force from the plugins' ``(plugin, {alias: target})`` in
    plugin order, and ``(plugin, warning)`` for the refused ones: an alias of a key the
    editor still has (a plugin cannot take over an editor setting), or one an earlier
    plugin claimed (the first wins)."""
    out: dict[str, str] = {}
    owner: dict[str, str] = {}
    warnings: list[tuple[str, str]] = []
    for plugin, aliases in claims:
        for alias, target in aliases.items():
            if lookup(editor_defaults, alias) is not _MISSING:
                warnings.append(
                    (plugin, f"setting alias {alias} ignored: the editor has that setting")
                )
            elif alias in out:
                warnings.append(
                    (plugin, f"setting alias {alias} ignored: the plugin {owner[alias]} has it")
                )
            else:
                out[alias], owner[alias] = target, plugin
    return out, warnings


def apply_aliases(data: LayerData, aliases: Mapping[str, str]) -> LayerData:
    """One layer with setting aliases (old key → new key, Plugin API 1.8.0) applied to its
    general tree and every per-syntax section separately: an alias the layer sets gives the
    new key the layer does not set its value. The alias stays (nothing reads it)."""
    if not aliases:
        return data
    return LayerData(
        general=_aliased_tree(data.general, aliases),
        syntax={s: _aliased_tree(t, aliases) for s, t in data.syntax.items()},
    )


def _resolve_chain(chain: list[Tree], parts: list[str]) -> Any:
    """The value at the key path ``parts`` seen through ``chain`` (lowest priority first),
    ``_MISSING`` when no layer has it."""
    # Highest layer first; stop at the first value that is not an object (it replaces
    # everything below) or at a layer whose value at a prefix of the path is not an object
    # (it replaces the whole namespace there, as in :meth:`effective`).
    found: list[Tree] = []
    for layer in reversed(chain):
        v = _lookup_parts(layer, parts)
        if v is _MISSING:
            continue
        if v is _SHADOWED:
            break
        if not isinstance(v, dict):
            if not found:
                return v
            break
        found.append(v)
    if not found:
        return _MISSING
    out: Tree = {}
    for v in reversed(found):
        deep_merge(out, v)
    return out


class Settings:
    def __init__(self) -> None:
        self._layers: dict[str, LayerData] = {name: LayerData() for name in LAYERS}
        self._raw: dict[str, LayerData] = dict(self._layers)  # as set, before the aliases
        self._aliases: dict[str, str] = {}
        self._listeners: list[Callable[[set[str]], None]] = []

    # -- reading ---------------------------------------------------------------------------
    def _chain(self, syntax: str | None) -> list[dict[str, Any]]:
        d, pl, u, p = (self._layers[n] for n in LAYERS)
        if syntax is None:
            return [d.general, pl.general, u.general, p.general]
        ids = REGISTRY.family(syntax)[::-1]  # the parent (if any) below the syntax itself
        return [
            d.general,
            pl.general,
            u.general,
            *(d.syntax.get(s, {}) for s in ids),
            *(u.syntax.get(s, {}) for s in ids),
            p.general,
            *(p.syntax.get(s, {}) for s in ids),
        ]

    def get(self, key: str, default: Any = None, *, syntax: str | None = None) -> Any:
        """The value at ``key`` in :meth:`effective` (``default`` when missing): objects are
        deep-merged over the layers, any other value is the highest layer's. Lists and objects
        are deep copies, so a caller can mutate the result without changing the setting."""
        v = self._resolve(key, syntax)
        if v is _MISSING:
            return default
        return copy.deepcopy(v) if isinstance(v, list | dict) else v

    def has(self, key: str, *, syntax: str | None = None) -> bool:
        return self._resolve(key, syntax) is not _MISSING

    def _resolve(self, key: str, syntax: str | None) -> Any:
        return _resolve_chain(self._chain(syntax), key.split("."))

    def layer_values(self, key: str) -> dict[str, Any]:
        """``key`` layer by layer, without the syntax sections (Plugin API
        ``Settings.inspect``): ``"default"`` — the defaults merged with the plugins'
        defaults, what :meth:`get` returns when no file sets the key —, ``"user"`` and
        ``"project"`` — that layer's own value, not merged with the layers below. A layer
        that does not set the key is left out (also when a prefix of the key holds a value
        that is not an object there); a key set to ``null`` is there as None. Deep copies."""
        parts = key.split(".")
        d, pl, u, p = (self._layers[n] for n in LAYERS)
        out: dict[str, Any] = {}
        default = _resolve_chain([d.general, pl.general], parts)
        if default is not _MISSING:
            out["default"] = copy.deepcopy(default)
        for name, layer in (("user", u), ("project", p)):
            v = _lookup_parts(layer.general, parts)
            if v is not _MISSING and v is not _SHADOWED:
                out[name] = copy.deepcopy(v)
        return out

    def effective(self, *, syntax: str | None = None) -> Tree:
        """Deep-merged settings tree as seen through the chain."""
        out: Tree = {}
        for layer in self._chain(syntax):
            deep_merge(out, layer)
        return out

    def layer(self, name: str) -> LayerData:
        """A layer as the settings read it (setting aliases applied)."""
        return self._layers[name]

    @property
    def aliases(self) -> dict[str, str]:
        return dict(self._aliases)

    # -- writing ---------------------------------------------------------------------------
    def set_layer(self, name: str, data: LayerData) -> set[str]:
        if name not in self._layers:
            raise KeyError(name)
        self._raw[name] = data
        new = apply_aliases(data, self._aliases)
        changed = _changed_keys(self._layers[name], new)
        self._layers[name] = new
        if changed:
            self._notify(changed)
        return changed

    def set_aliases(
        self, aliases: Mapping[str, str], *, layers: Mapping[str, LayerData] | None = None
    ) -> set[str]:
        """Setting aliases (old key → new key, a language pack's ``aliases``, API 1.8.0),
        replacing the earlier ones, and ``layers`` replaced with them; every layer is read
        again, listeners hear one notification. Returns the changed keys."""
        aliases = dict(aliases)
        for name in layers or {}:
            if name not in self._layers:
                raise KeyError(name)
        if aliases == self._aliases and not layers:
            return set()
        self._aliases = aliases
        self._raw.update(layers or {})
        changed: set[str] = set()
        for name, raw in self._raw.items():
            new = apply_aliases(raw, aliases)
            changed |= _changed_keys(self._layers[name], new)
            self._layers[name] = new
        if changed:
            self._notify(changed)
        return changed

    def subscribe(self, fn: Callable[[set[str]], None]) -> Disposable:
        self._listeners.append(fn)
        return Disposable(lambda: self._listeners.remove(fn))

    def _notify(self, changed: set[str]) -> None:
        for fn in list(self._listeners):
            try:
                fn(changed)
            except Exception:
                log.exception("settings listener failed")


# -- loading from files ----------------------------------------------------------------------
def parse_settings_object(obj: Any, *, source: str = "<settings>") -> LayerData:
    if obj is None:
        return LayerData()
    if not isinstance(obj, dict):
        raise jsonc.JsoncError("settings file must contain an object", 1, 1, source)
    general = _normalize({k: v for k, v in obj.items() if k != "syntax"}, source)
    syntax_obj = obj.get("syntax", {})
    if not isinstance(syntax_obj, dict) or not all(
        isinstance(v, dict) for v in syntax_obj.values()
    ):
        raise jsonc.JsoncError('"syntax" must map syntax names to objects', 1, 1, source)
    return LayerData(
        general=general, syntax={k: _normalize(v, source) for k, v in syntax_obj.items()}
    )


def _normalize(obj: Tree, source: str) -> Tree:
    """:func:`normalize_tree`, reporting a too deeply nested file as a settings error."""
    try:
        return normalize_tree(obj)
    except RecursionError:
        raise jsonc.JsoncError("settings nested too deeply", 1, 1, source) from None


@dataclass
class SettingsError:
    path: Path
    message: str


class SettingsLoader:
    """Knows which files make up each layer, (re)loads them into a :class:`Settings`.

    A file that fails to parse keeps the layer's previous values and is reported in
    :attr:`errors` (the editor shows them; it never falls back to defaults silently).
    """

    def __init__(
        self,
        settings: Settings,
        *,
        default_file: Path,
        user_file: Path,
        user_syntax_dir: Path,
        project_file: Path | None = None,
        is_trusted: Callable[[Path], bool] | None = None,
    ) -> None:
        self.settings = settings
        self.default_file = default_file
        self.user_file = user_file
        self.user_syntax_dir = user_syntax_dir
        self.project_file = project_file
        self.errors: list[SettingsError] = []
        # project root → may its project.json set machine settings? None: never (safe default)
        self.is_trusted = is_trusted
        self.held_back: list[str] = []  # machine settings of the project layer not applied
        self._project_data: LayerData | None = None  # the project layer as read (unfiltered)

    def files(self) -> list[Path]:
        out = [self.default_file, self.user_file]
        if self.user_syntax_dir.is_dir():
            out.extend(sorted(self.user_syntax_dir.glob("*.jsonc")))
        if self.project_file is not None:
            out.append(self.project_file)
        return out

    def is_settings_file(self, path: Path) -> bool:
        p = path.resolve()
        if p.parent == self.user_syntax_dir.resolve() and p.suffix == ".jsonc":
            return True
        return any(p == f.resolve() for f in self._fixed_files())

    def _fixed_files(self) -> Iterable[Path]:
        yield self.default_file
        yield self.user_file
        if self.project_file is not None:
            yield self.project_file

    def load_all(self) -> set[str]:
        self.errors.clear()
        changed: set[str] = set()
        for name in LAYERS:
            if name == "plugins":  # set by the plugin host, not from a file
                continue
            data = self._load_layer(name)
            if data is not None:
                if name == "project":
                    changed |= self._apply_project(data)
                else:
                    changed |= self.settings.set_layer(name, data)
        return changed

    def reload_for(self, path: Path) -> set[str] | None:
        """Reload the layer that ``path`` belongs to; None if it is not a settings file."""
        if not self.is_settings_file(path):
            return None
        return self.load_all()

    def set_project_file(self, project_file: Path | None) -> set[str]:
        self.project_file = project_file
        data = self._load_layer("project")
        return self._apply_project(data)

    def set_project_layer(self, layer: ProjectLayer | None) -> set[str]:
        """Like :meth:`set_project_file` with a file already read (:func:`read_project_layer`
        off the GUI thread); None = no project."""
        self.project_file = layer.file if layer is not None else None
        if layer is not None:
            self.errors.extend(layer.errors)
        data = layer.data if layer is not None else None
        return self._apply_project(data)

    def project_trusted(self) -> bool:
        """The current project folder may set machine settings (no project: True)."""
        if self.project_file is None:
            return True
        return self.is_trusted is not None and self.is_trusted(self.project_file.parent.parent)

    def reapply_project(self) -> set[str]:
        """Apply the project layer read last again (the folder's trust changed)."""
        return self._apply_project(self._project_data)

    def _apply_project(self, data: LayerData | None) -> set[str]:
        """Set the project layer to ``data`` — without its machine settings unless the
        folder is trusted (:attr:`held_back` lists them)."""
        data = data or LayerData()
        self._project_data = data
        if self.project_trusted():
            self.held_back = []
            return self.settings.set_layer("project", data)
        kept, held = split_tree(data.general)
        syntax: dict[str, Tree] = {}
        for name, tree in data.syntax.items():
            k, h = split_tree(tree)
            syntax[name] = k
            held += [f"syntax.{name}.{key}" for key in h]
        self.held_back = sorted(held)
        if held:
            log.info("project %s is not trusted: ignoring %s", self.project_file, held)
        return self.settings.set_layer("project", LayerData(general=kept, syntax=syntax))

    def read_user_layer(self) -> tuple[LayerData | None, list[SettingsError]]:
        """The user layer read from its files (the settings file and ``syntax/*.jsonc``)
        and its errors, without touching this loader's state — safe in a worker thread;
        the GUI applies it with :meth:`set_user_layer`. None: a file is broken (the layer
        keeps its values)."""
        errors: list[SettingsError] = []
        return self._load_layer("user", errors), errors

    def set_user_layer(self, data: LayerData | None, errors: list[SettingsError]) -> set[str]:
        """Apply what :meth:`read_user_layer` read: the user files' earlier errors are
        replaced by ``errors``; ``data`` None keeps the layer as it was."""
        self.errors = [e for e in self.errors if not self._user_file(e.path)] + list(errors)
        return self.settings.set_layer("user", data) if data is not None else set()

    def _user_file(self, path: Path) -> bool:
        return path == self.user_file or path.parent == self.user_syntax_dir

    def _read(self, path: Path, errors: list[SettingsError]) -> Any:
        try:
            return jsonc.load(path)
        except FileNotFoundError:
            return None
        except (jsonc.JsoncError, OSError, UnicodeDecodeError) as e:
            errors.append(SettingsError(path, str(e)))
            log.warning("settings: %s", e)
            raise _LoadFailed from None

    def _load_layer(self, name: str, errors: list[SettingsError] | None = None) -> LayerData | None:
        errors = self.errors if errors is None else errors
        try:
            if name == "default":
                return parse_settings_object(
                    self._read(self.default_file, errors), source=str(self.default_file)
                )
            if name == "user":
                data = parse_settings_object(
                    self._read(self.user_file, errors), source=str(self.user_file)
                )
                if self.user_syntax_dir.is_dir():
                    for f in sorted(self.user_syntax_dir.glob("*.jsonc")):
                        obj = self._read(f, errors)
                        if obj is None:
                            continue
                        if not isinstance(obj, dict):
                            errors.append(SettingsError(f, "must contain an object"))
                            raise _LoadFailed
                        deep_merge(data.syntax.setdefault(f.stem, {}), _normalize(obj, str(f)))
                return data
            # project
            if self.project_file is None:
                return LayerData()
            layer = read_project_layer(self.project_file)
            errors.extend(layer.errors)
            return layer.data
        except _LoadFailed:
            return None
        except jsonc.JsoncError as e:
            path = Path(e.source) if e.source else Path("?")
            errors.append(SettingsError(path, str(e)))
            return None


@dataclass
class ProjectLayer:
    """A project's ``.untitled/project.json`` as read by :func:`read_project_layer`."""

    file: Path
    data: LayerData | None  # None: unreadable / invalid (see errors) — keep no project layer
    errors: list[SettingsError]
    raw: Any = None  # the parsed object (other keys, e.g. "exclude"); None if missing / bad

    @property
    def excludes(self) -> list[str]:
        """``exclude`` patterns (names or globs) of the project file."""
        return exclude_patterns(self.raw.get("exclude") if isinstance(self.raw, dict) else None)


def read_project_layer(project_file: Path) -> ProjectLayer:
    """Read and parse a project file; touches no shared state (safe in a worker thread —
    the GUI applies the result with :meth:`SettingsLoader.set_project_layer`)."""
    try:
        obj = jsonc.load(project_file)
    except FileNotFoundError:
        return ProjectLayer(project_file, LayerData(), [])
    except (jsonc.JsoncError, OSError, UnicodeDecodeError) as e:
        log.warning("settings: %s", e)
        return ProjectLayer(project_file, None, [SettingsError(project_file, str(e))])
    if not isinstance(obj, dict):
        return ProjectLayer(
            project_file, None, [SettingsError(project_file, "must contain an object")], obj
        )
    settings = obj.get("settings", {})
    if not isinstance(settings, dict):
        msg = f'"settings" must be an object, not {jsonc.quote(settings)}'
        return ProjectLayer(project_file, None, [SettingsError(project_file, msg)], obj)
    try:
        data = parse_settings_object(
            {**settings, "syntax": obj.get("syntax", {})}, source=str(project_file)
        )
    except jsonc.JsoncError as e:
        path = Path(e.source) if e.source else Path("?")
        return ProjectLayer(project_file, None, [SettingsError(path, str(e))], obj)
    return ProjectLayer(project_file, data, [], obj)


class _LoadFailed(Exception):
    pass
