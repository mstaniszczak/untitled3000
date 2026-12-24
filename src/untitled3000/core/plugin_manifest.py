"""Plugin manifests (``plugin.json``): parsing, validation, activation events.

A plugin is a folder with a ``plugin.json`` (JSONC tolerated) at its root — reference:
``docs/dev/plugins.md``. Everything the editor shows before the plugin's code runs (command
titles in the palette, key bindings, menu entries, setting defaults) comes from the
manifest, so it is parsed and checked here without importing anything.

:func:`parse_manifest` returns a :class:`Manifest` or raises :class:`ManifestError` with
*every* problem found (an author fixes them in one go), one per wrong value; unknown keys are
only warnings (:attr:`Manifest.warnings`) so a newer manifest still loads in an older editor.
Messages show keys and values as they are written in JSON (``"name": "Bad Name"``, ``true``).
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from untitled3000.api._deprecation import OLDEST_API_MAJOR, STRICT_API_MAJOR
from untitled3000.core import jsonc, semver
from untitled3000.core import language_packs as packs
from untitled3000.core import webview as web_rules
from untitled3000.core import when as when_mod
from untitled3000.core.keymap import KeymapError, normalize_key
from untitled3000.core.pane_layout import check_pane_width
from untitled3000.core.paths import package_data_dir
from untitled3000.core.plugin_env import ENV_KINDS, EnvKind, parse_requirement
from untitled3000.core.plugin_permissions import PERMISSIONS, valid_list
from untitled3000.core.settings_schema import editor_sections

_q = jsonc.quote

MANIFEST_FILE = "plugin.json"

NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_ENTRY_RE = re.compile(r"^(?P<module>[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*):(?P<func>[A-Za-z_]\w*)$")
_API_VERSION_RE = re.compile(r"^(\d+)(?:\.\d+){0,2}$")
_COMMAND_RE = re.compile(r"^[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)+$")
_SETTING_RE = re.compile(r"^[a-z_][a-z0-9_]*(?:\.[a-z_][a-z0-9_]*)*$")
_MODULE_RE = re.compile(r"^[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*$")
SETTING_SCOPES = ("machine", "project")
_BACKEND_KEYS = {"module", "envs"}
_KINDS = ("application", "window", "text")
_TOP_KEYS = {
    "name",
    "version",
    "display_name",
    "description",
    "author",
    "entry",
    "min_editor_version",
    "api",
    "activation",
    "contributes",
    "requires",
    "requires_packs",
    "recommends_packs",
    "env",
    "web",
    "backends",
    "permissions",
    "$schema",
}
_WEB_KEYS = {"wasm"}
_CONTRIB_KEYS = {
    "commands", "keymap", "settings", "menu", "panes", "tree_views", "menus",
    *packs.CONTRIB_KEYS,  # language packs (API 1.8.0, core/language_packs.py)
}  # fmt: skip
_PANE_KEYS = {"id", "title", "entry", "placement", "width"}
PANE_PLACEMENTS = ("right", "left", "bottom")
_TREE_VIEW_KEYS = {"id", "title", "placement", "width"}
_CONTEXT_MENU_KEYS = {"command", "caption", "args", "when", "group"}
_TREE_MENU_RE = re.compile(r"^tree/[a-z][a-z0-9_]{0,63}\.[a-z][a-z0-9_]{0,63}$")

type CommandKind = Literal["application", "window", "text"]
type ActivationKind = Literal["on_startup", "on_command", "on_syntax"]


class ManifestError(ValueError):
    def __init__(self, source: str, problems: list[str]) -> None:
        self.source = source
        self.problems = problems
        super().__init__(f"{source}: " + "; ".join(problems))


@dataclass(frozen=True, slots=True)
class CommandContribution:
    id: str
    title: str | None
    description: str | None = None
    kind: CommandKind = "window"
    when: str | None = None
    # API 1.8.0: ids of editor commands this one replaces (used while the editor has none)
    aliases: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class KeyContribution:
    keys: tuple[str, ...]
    command: str
    args: Mapping[str, Any] = field(default_factory=dict)
    when: str | None = None


@dataclass(frozen=True, slots=True)
class SettingContribution:
    key: str  # relative to the plugin's namespace (``<plugin name>.<key>``)
    default: Any
    description: str = ""
    scope: str = "project"  # "machine": names a program / arguments / interpreter (trusted
    # folders only, see core.settings_scope); "project": any layer may set it
    aliases: tuple[str, ...] = ()  # API 1.8.0: retired editor keys read as this setting


@dataclass(frozen=True, slots=True)
class MenuContribution:
    menu: str  # top-level menu caption without "&" ("Edit", "Tools" …)
    command: str
    args: Mapping[str, Any] = field(default_factory=dict)
    caption: str | None = None
    # API 1.8.0: next to the entry of this command in the menu (its submenus included)
    after: str | None = None
    before: str | None = None


@dataclass(frozen=True, slots=True)
class PaneContribution:
    """A web pane declared in ``contributes.panes`` (API 1.2.0): its *View* menu entry and
    ``plugins.toggle_pane`` work before the plugin runs; showing it starts the plugin."""

    id: str  # the pane id; its key is "<plugin name>.<id>"
    title: str
    entry: str = "web/index.html"  # relative to the plugin folder, inside web/
    placement: Literal["right", "left", "bottom"] = "right"
    width: int | None = None  # DIP, a side pane's first width (API 1.10.0)


@dataclass(frozen=True, slots=True)
class TreeViewContribution:
    """A tree view declared in ``contributes.tree_views`` (API 1.3.0): like a declared web
    pane, its *View* menu entry and ``plugins.toggle_pane`` work before the plugin runs."""

    id: str  # the view id; its key is "<plugin name>.<id>"
    title: str
    placement: Literal["right", "left", "bottom"] = "left"
    width: int | None = None  # DIP, a side pane's first width (API 1.10.0)


@dataclass(frozen=True, slots=True)
class ContextMenuEntry:
    """An entry of ``contributes.menus`` (API 1.3.0): ``command`` (with ``args``) in the
    context menu at ``location`` — ``"tree/<plugin>.<view id>"``, a plugin tree view's
    items — when its ``when`` clause holds; entries of one ``group`` stand together
    (separators between groups, in the order the groups first appear)."""

    location: str
    command: str
    caption: str | None = None
    args: Mapping[str, Any] = field(default_factory=dict)
    when: str | None = None
    group: str = ""


@dataclass(frozen=True, slots=True)
class BackendContribution:
    """A plugin backend declared in ``plugin.json`` ``backends`` (API 1.2.0): a module of
    the plugin run in its own Python process (``docs/dev/plugin-backends.md``)."""

    name: str
    module: str  # dotted, relative to the plugin folder ("backend.server")
    envs: tuple[EnvKind, ...] = ("plugin",)  # where it may run

    @property
    def package(self) -> str:
        """The top-level package (or module) of :attr:`module` — the backend's code
        (``backend`` for ``backend.server``): copied into a container, skipped by the
        in-process import check."""
        return self.module.split(".", 1)[0]


@dataclass(frozen=True, slots=True)
class ActivationEvent:
    kind: ActivationKind
    arg: str = ""

    def __str__(self) -> str:
        return self.kind if not self.arg else f"{self.kind}:{self.arg}"


@dataclass(frozen=True)
class Manifest:
    name: str
    version: str
    entry_module: str  # "" with entry_function "": a data-only plugin (API 1.8.0)
    entry_function: str
    display_name: str = ""
    description: str = ""
    author: str = ""
    min_editor_version: str = "0.0.0"
    api_major: int = 1  # the Plugin API major it is written for ("api"; 2 = strict, 1.11.0)
    activation: tuple[ActivationEvent, ...] = ()
    commands: tuple[CommandContribution, ...] = ()
    keymap: tuple[KeyContribution, ...] = ()
    settings: tuple[SettingContribution, ...] = ()
    menu: tuple[MenuContribution, ...] = ()
    panes: tuple[PaneContribution, ...] = ()  # declared web panes (API 1.2.0)
    tree_views: tuple[TreeViewContribution, ...] = ()  # declared tree views (API 1.3.0)
    menus: tuple[ContextMenuEntry, ...] = ()  # context menu entries (API 1.3.0)
    requires: tuple[str, ...] = ()  # PEP 508 requirements (core/plugin_env.py)
    # language packs this one needs / suggests (plugin names; API 1.8.0, language-packs.md)
    requires_packs: tuple[str, ...] = ()
    recommends_packs: tuple[str, ...] = ()
    env: EnvKind = "plugin"  # where they come from: a private venv, or the project's
    web_wasm: bool = False  # "web": {"wasm": true} — its pages may compile WebAssembly
    backends: tuple[BackendContribution, ...] = ()  # out-of-process backends (API 1.2.0)
    # what it asks the user for (API 1.6.0, core.plugin_permissions): granted only when
    # accepted at install / update
    permissions: tuple[str, ...] = ()
    # languages, lexers, servers, debuggers, formatters (API 1.8.0, core/language_packs.py)
    pack: packs.LanguagePack = field(default_factory=packs.LanguagePack)
    warnings: tuple[str, ...] = ()

    @property
    def title(self) -> str:
        return self.display_name or self.name

    @property
    def entry(self) -> str:
        return f"{self.entry_module}:{self.entry_function}" if self.entry_module else ""

    @property
    def data_only(self) -> bool:
        """No ``entry``: never activated, only its manifest's contributions (API 1.8.0)."""
        return not self.entry_module

    def pane(self, pane_id: str) -> PaneContribution | None:
        """The pane declared as ``pane_id`` in ``contributes.panes`` (None: not declared)."""
        return next((p for p in self.panes if p.id == pane_id), None)

    def tree_view(self, view_id: str) -> TreeViewContribution | None:
        """The tree view declared as ``view_id`` in ``contributes.tree_views``."""
        return next((t for t in self.tree_views if t.id == view_id), None)

    def context_menu(self, location: str) -> list[ContextMenuEntry]:
        """The ``contributes.menus`` entries of ``location`` (``"tree/<plugin>.<id>"``)."""
        return [e for e in self.menus if e.location == location]

    def backend(self, name: str) -> BackendContribution | None:
        """The backend declared as ``name`` in ``backends`` (None: not declared)."""
        return next((b for b in self.backends if b.name == name), None)

    def machine_setting_keys(self) -> list[str]:
        """The contributed settings of scope ``"machine"``, with the plugin's namespace."""
        return [f"{self.name}.{s.key}" for s in self.settings if s.scope == "machine"]

    def setting_aliases(self) -> dict[str, str]:
        """API 1.8.0: retired editor key → the plugin's setting (with its namespace). An
        alias inside the plugin's own namespace is never one."""
        return {
            a: f"{self.name}.{s.key}"
            for s in self.settings
            for a in s.aliases
            if a.split(".", 1)[0] != self.name
        }

    def setting_defaults(self) -> dict[str, Any]:
        """The contributed settings as a tree under the plugin's namespace. A key that is
        also the group of another (refused by validation) is skipped, never raised on."""
        out: dict[str, Any] = {}
        for s in sorted(self.settings, key=lambda c: -c.key.count(".")):  # groups first
            node = out.setdefault(self.name, {})
            *parents, last = s.key.split(".")
            for p in parents:
                child = node.setdefault(p, {})
                if not isinstance(child, dict):
                    break
                node = child
            else:
                if not isinstance(node.get(last), dict):
                    node[last] = s.default
        return out

    def activates_on_startup(self) -> bool:
        return any(e.kind == "on_startup" for e in self.activation)

    def activates_on(self, kind: ActivationKind, arg: str = "") -> bool:
        """Whether an editor event activates this plugin. Contributed commands always
        activate it on their first run (an implicit ``on_command`` event)."""
        if kind == "on_command" and any(c.id == arg for c in self.commands):
            return True
        # a language pack's hooks (API 1.8.0) need its code for files of their languages
        if kind == "on_syntax" and self.entry_module and arg in self.pack.hook_languages():
            return True
        return any(
            e.kind == kind and (e.kind == "on_startup" or e.arg == arg) for e in self.activation
        )


def parse_activation(text: str) -> ActivationEvent:
    if text == "on_startup":
        return ActivationEvent("on_startup")
    kind, sep, arg = text.partition(":")
    if sep and arg and kind in ("on_command", "on_syntax"):
        return ActivationEvent(kind, arg)  # type: ignore[arg-type]
    raise ValueError(
        f"unknown activation event {_q(text)} (on_startup, on_command:<id>, on_syntax:<name>)"
    )


def _str(obj: Mapping[str, Any], key: str, problems: list[str], *, where: str = "") -> str | None:
    """``obj[key]`` ("" when missing); None (and a problem) when it is not a string, so the
    caller skips its own checks of the value — one problem per wrong value."""
    v = obj.get(key, "")
    if not isinstance(v, str):
        problems.append(f"{where}{_q(key)} must be a string, not {_q(v)}")
        return None
    return v


def _default_file() -> Path:
    return package_data_dir() / "default_settings.jsonc"


def parse_manifest(obj: Any, *, source: str = MANIFEST_FILE, builtin: bool = False) -> Manifest:
    problems: list[str] = []
    warnings: list[str] = []
    if not isinstance(obj, dict):
        raise ManifestError(source, ["the manifest must be a JSON object"])
    for k in obj:
        if k not in _TOP_KEYS:
            warnings.append(f"unknown key {_q(k)} ignored")

    name = _str(obj, "name", problems)
    if name is not None and not NAME_RE.match(name):
        problems.append(
            f'"name": {_q(name)} must be lower case letters, digits and _ (starting with a letter)'
        )
    elif name is not None and not builtin and name in editor_sections(_default_file()):
        problems.append(
            f"\"name\": {_q(name)} is a section of the editor's settings (a plugin's "
            "namespace would be the editor's own); choose another name"
        )
    version = _str(obj, "version", problems)
    if version is not None and not semver.is_valid(version):
        problems.append(f'"version": {_q(version)} is not a semantic version (x.y.z)')
    entry = _str(obj, "entry", problems)
    m = _ENTRY_RE.match(entry) if entry else None
    if entry and m is None:
        problems.append(f'"entry": {_q(entry)} must look like "module:function"')
    min_ver = obj.get("min_editor_version", "0.0.0")
    if not isinstance(min_ver, str) or not semver.is_valid(min_ver):
        problems.append(f'"min_editor_version": {_q(min_ver)} is not a semantic version')
        min_ver = "0.0.0"
    api_major = obj.get("api", OLDEST_API_MAJOR)
    if isinstance(api_major, str) and (vm := _API_VERSION_RE.match(api_major)):
        api_major = int(vm.group(1))  # packs written before the key had a meaning: "1.8"
    if isinstance(api_major, bool) or not isinstance(api_major, int) or api_major < 1:
        problems.append(
            f'"api": {_q(api_major)} must be a whole number, the Plugin API major the plugin is '
            "written for (1, or 2 once it is migrated)"
        )
        api_major = OLDEST_API_MAJOR

    activation: list[ActivationEvent] = []
    act = obj.get("activation", [])
    if not isinstance(act, list):
        problems.append('"activation" must be a list of strings')
        act = []
    for a in act:
        if not isinstance(a, str):
            problems.append(f"activation event {_q(a)} must be a string")
            continue
        try:
            activation.append(parse_activation(a))
        except ValueError as e:
            problems.append(str(e))

    contrib = obj.get("contributes", {})
    if not isinstance(contrib, dict):
        problems.append('"contributes" must be an object')
        contrib = {}
    for k in contrib:
        if k not in _CONTRIB_KEYS:
            warnings.append(f"unknown contribution {_q(k)} ignored")
    commands = _commands(contrib.get("commands", []), problems)
    keymap = _keymap(contrib.get("keymap", []), problems)
    settings = _settings(contrib.get("settings", {}), problems)
    menu = _menu(contrib.get("menu", []), problems)
    panes = _panes(contrib.get("panes", []), problems, warnings)
    tree_views = _tree_views(contrib.get("tree_views", []), problems, warnings)
    for t in tree_views:
        if any(p.id == t.id for p in panes):
            problems.append(f"tree_views: {_q(t.id)} is the id of a pane too (one id each)")
    menus = _context_menus(contrib.get("menus", {}), problems, warnings)
    requires = _requires(obj.get("requires", []), problems)
    requires_packs = _pack_names(obj, "requires_packs", name, problems)
    recommends_packs = _pack_names(obj, "recommends_packs", name, problems)
    both = set(requires_packs) & set(recommends_packs)
    if both:
        warnings.append(f"{_q(sorted(both)[0])} is in requires_packs and recommends_packs")
    env = obj.get("env", "plugin")
    if env not in ENV_KINDS:
        problems.append(f'"env": {_q(env)} must be "plugin" or "project"')
        env = "plugin"
    web_wasm = _web(obj.get("web", {}), problems, warnings)
    backends = _backends(obj.get("backends", {}), problems, warnings)
    permissions = _permissions(obj.get("permissions", []), problems)
    private_env = bool(requires) and env == "plugin"
    pack = packs.parse_pack(contrib, problems, warnings, private_env=private_env)
    if packs.has_pack_keys(contrib) and semver.parse(min_ver) < semver.parse(
        packs.MIN_EDITOR_VERSION
    ):
        problems.append(
            f'"min_editor_version": {_q(min_ver)} — languages, lexers, language servers, '
            f"debuggers and formatters need {_q(packs.MIN_EDITOR_VERSION)} or newer (older "
            "editors would load the plugin without them)"
        )
    if entry == "":
        for i, srv in enumerate(pack.servers):
            if srv.hooks:
                problems.append(f'lsp_servers[{i}]: "hooks" needs the pack\'s code: add "entry"')
        for i, dbg in enumerate(pack.debuggers):
            if dbg.hooks:
                problems.append(f'debuggers[{i}]: "hooks" needs the pack\'s code: add "entry"')
        for key, present in (
            ('"contributes.commands"', bool(contrib.get("commands"))),
            ('"activation"', bool(act)),
            ('"backends"', bool(obj.get("backends"))),
        ):
            if present:
                problems.append(
                    f'{key} needs an "entry" ("module:function"): without one the plugin '
                    "has no code to run"
                )
        # a data-only plugin (API 1.8.0): say what cannot work without code
        if pack.empty and not (settings or keymap or menu):
            warnings.append(
                'no "entry" and no language contributions: the plugin does nothing '
                '(a misspelt "entry"?)'
            )
        for key, present in (
            ('"contributes.panes"', bool(panes)),
            ('"contributes.tree_views"', bool(tree_views)),
            ('"contributes.menus"', bool(menus)),
            ('"web"', "web" in obj),
            ('"permissions"', bool(permissions)),
        ):
            if present:
                warnings.append(f'{key} needs code (an "entry"): ignored without one')
        own = f"{name}." if name else None
        for c in (*(k.command for k in keymap), *(x.command for x in menu)):
            if own is not None and c.startswith(own):
                warnings.append(
                    f'{_q(c)} would be a command of this plugin, but it has no "entry" (no '
                    "code) to provide it"
                )

    if problems:
        raise ManifestError(source, problems)
    assert name is not None and version is not None
    return Manifest(
        name=name,
        version=version,
        entry_module=m.group("module") if m else "",
        entry_function=m.group("func") if m else "",
        display_name=_str(obj, "display_name", warnings) or "",
        description=_str(obj, "description", warnings) or "",
        author=_str(obj, "author", warnings) or "",
        min_editor_version=min_ver,
        api_major=api_major,
        activation=tuple(activation),
        commands=tuple(commands),
        keymap=tuple(keymap),
        settings=tuple(settings),
        menu=tuple(menu),
        panes=tuple(panes),
        tree_views=tuple(tree_views),
        menus=tuple(menus),
        requires=tuple(requires),
        requires_packs=tuple(requires_packs),
        recommends_packs=tuple(x for x in recommends_packs if x not in both),
        env=env,
        web_wasm=web_wasm,
        backends=tuple(backends),
        permissions=tuple(permissions),
        pack=pack,
        warnings=tuple(warnings),
    )


def _permissions(raw: Any, problems: list[str]) -> list[str]:
    """``permissions`` (API 1.6.0): ``["settings.write_any"]`` — each a known permission
    (:data:`~untitled3000.core.plugin_permissions.PERMISSIONS`), listed once. An unknown one
    refuses the manifest: this editor could not grant it."""
    if not isinstance(raw, list):
        problems.append(f'"permissions" must be a list of strings, not {_q(raw)}')
        return []
    out: list[str] = []
    for i, p in enumerate(raw):
        where = f"permissions[{i}]: "
        if not isinstance(p, str):
            problems.append(f"{where}must be a string, not {_q(p)}")
        elif p not in PERMISSIONS:
            problems.append(f"{where}{_q(p)} is not a permission (valid: {valid_list()})")
        elif p in out:
            problems.append(f"{where}{_q(p)} is listed twice")
        else:
            out.append(p)
    return out


def _web(raw: Any, problems: list[str], warnings: list[str]) -> bool:
    """``web``: options of the plugin's web pages (API 1.2.0); ``wasm`` (default false) adds
    ``'wasm-unsafe-eval'`` to their CSP — compiling WebAssembly, never JavaScript ``eval``."""
    if not isinstance(raw, dict):
        problems.append(f'"web" must be an object, not {_q(raw)}')
        return False
    for k in raw:
        if k not in _WEB_KEYS:
            warnings.append(f"unknown key {_q('web.' + str(k))} ignored")
    wasm = raw.get("wasm", False)
    if not isinstance(wasm, bool):
        problems.append(f'"web.wasm" must be true or false, not {_q(wasm)}')
        return False
    return wasm


def _width(obj: dict[str, Any], where: str, problems: list[str]) -> tuple[bool, int | None]:
    """``(ok, width)``: the ``"width"`` of a declared pane (DIP, clamped; None: not given);
    a problem is recorded when it is not a positive whole number."""
    try:
        if "width" in obj and obj["width"] is None:
            raise TypeError("width is null")
        return True, check_pane_width(obj.get("width"))
    except TypeError, ValueError:
        problems.append(f'{where}"width": {_q(obj.get("width"))} must be a positive whole number')
        return False, None


def _panes(raw: Any, problems: list[str], warnings: list[str]) -> list[PaneContribution]:
    """``contributes.panes``: ``[{"id": "results", "title": "Results", "entry":
    "web/results.html", "placement": "bottom"}]`` — web panes known before the plugin runs."""
    if not isinstance(raw, list):
        problems.append(f'"contributes.panes" must be a list, not {_q(raw)}')
        return []
    out: list[PaneContribution] = []
    seen: set[str] = set()
    for i, p in enumerate(raw):
        where = f"panes[{i}]: "
        if not isinstance(p, dict):
            problems.append(f"{where}must be an object")
            continue
        for k in p:
            if k not in _PANE_KEYS:
                warnings.append(f"{where}unknown key {_q(k)} ignored")
        ok = True
        pane_id = p.get("id")
        if not isinstance(pane_id, str) or not web_rules.valid_pane_id(pane_id):
            problems.append(
                f'{where}"id": {_q(pane_id)} must be lower case letters, digits and _ '
                "(starting with a letter)"
            )
            ok = False
        elif pane_id in seen:
            problems.append(f"{where}duplicate pane id {_q(pane_id)}")
            ok = False
        else:
            seen.add(pane_id)
        title = p.get("title")
        if not isinstance(title, str) or not title.strip():
            problems.append(f'{where}"title" must be a non-empty string, not {_q(title)}')
            ok = False
        entry = p.get("entry", "web/index.html")
        if not isinstance(entry, str) or web_rules.entry_path(entry) is None:
            problems.append(
                f'{where}"entry": {_q(entry)} must be a file in the folder web/ of the plugin '
                '(e.g. "web/index.html")'
            )
            ok = False
        placement = p.get("placement", "right")
        if placement not in PANE_PLACEMENTS:
            problems.append(
                f'{where}"placement": {_q(placement)} must be "right", "left" or "bottom"'
            )
            ok = False
        width_ok, width = _width(p, where, problems)
        if ok and width_ok:
            assert isinstance(pane_id, str) and isinstance(title, str)
            out.append(PaneContribution(pane_id, title.strip(), entry, placement, width))
    return out


def _tree_views(raw: Any, problems: list[str], warnings: list[str]) -> list[TreeViewContribution]:
    """``contributes.tree_views``: ``[{"id": "databases", "title": "Databases",
    "placement": "left"}]`` — tree views known before the plugin runs (API 1.3.0)."""
    if not isinstance(raw, list):
        problems.append(f'"contributes.tree_views" must be a list, not {_q(raw)}')
        return []
    out: list[TreeViewContribution] = []
    seen: set[str] = set()
    for i, t in enumerate(raw):
        where = f"tree_views[{i}]: "
        if not isinstance(t, dict):
            problems.append(f"{where}must be an object")
            continue
        for k in t:
            if k not in _TREE_VIEW_KEYS:
                warnings.append(f"{where}unknown key {_q(k)} ignored")
        ok = True
        view_id = t.get("id")
        if not isinstance(view_id, str) or not web_rules.valid_pane_id(view_id):
            problems.append(
                f'{where}"id": {_q(view_id)} must be lower case letters, digits and _ '
                "(starting with a letter)"
            )
            ok = False
        elif view_id in seen:
            problems.append(f"{where}duplicate tree view id {_q(view_id)}")
            ok = False
        else:
            seen.add(view_id)
        title = t.get("title")
        if not isinstance(title, str) or not title.strip():
            problems.append(f'{where}"title" must be a non-empty string, not {_q(title)}')
            ok = False
        placement = t.get("placement", "left")
        if placement not in PANE_PLACEMENTS:
            problems.append(
                f'{where}"placement": {_q(placement)} must be "left", "right" or "bottom"'
            )
            ok = False
        width_ok, width = _width(t, where, problems)
        if ok and width_ok:
            assert isinstance(view_id, str) and isinstance(title, str)
            out.append(TreeViewContribution(view_id, title.strip(), placement, width))
    return out


def _context_menus(raw: Any, problems: list[str], warnings: list[str]) -> list[ContextMenuEntry]:
    """``contributes.menus``: ``{"tree/<plugin>.<view id>": [{"command": "sql.drop_table",
    "caption": "Drop Table…", "when": "tree_item_context == 'table'", "group": "edit"}]}``
    (API 1.3.0). Other locations are warnings (a newer editor's menus)."""
    if not isinstance(raw, dict):
        problems.append(f'"contributes.menus" must be an object, not {_q(raw)}')
        return []
    out: list[ContextMenuEntry] = []
    for location, entries in raw.items():
        if _TREE_MENU_RE.match(location) is None:
            if location.startswith("tree/"):
                problems.append(
                    f'menus: {_q(location)} must look like "tree/<plugin name>.<view id>"'
                )
            else:
                warnings.append(f"menus: unknown menu {_q(location)} ignored")
            continue
        if not isinstance(entries, list):
            problems.append(f"menus[{_q(location)}] must be a list, not {_q(entries)}")
            continue
        for i, e in enumerate(entries):
            where = f"menus[{_q(location)}][{i}]: "
            if not isinstance(e, dict):
                problems.append(f"{where}must be an object")
                continue
            for k in e:
                if k not in _CONTEXT_MENU_KEYS:
                    warnings.append(f"{where}unknown key {_q(k)} ignored")
            command = _str(e, "command", problems, where=where)
            if command == "":
                problems.append(f'{where}"command" is missing')
            caption = e.get("caption")
            if caption is not None and not isinstance(caption, str):
                problems.append(f'{where}"caption" must be a string, not {_q(caption)}')
                caption = None
            args = e.get("args", {})
            if not isinstance(args, dict):
                problems.append(f'{where}"args" must be an object, not {_q(args)}')
                args = {}
            group = e.get("group", "")
            if not isinstance(group, str):
                problems.append(f'{where}"group" must be a string, not {_q(group)}')
                group = ""
            when = _when(e, where, problems)
            if command:
                out.append(ContextMenuEntry(location, command, caption, args, when, group))
    return out


def _pack_names(
    obj: Mapping[str, Any], key: str, own: str | None, problems: list[str]
) -> list[str]:
    """``requires_packs`` / ``recommends_packs``: plugin names, each once, not its own."""
    raw = obj.get(key, [])
    if not isinstance(raw, list):
        problems.append(f'"{key}" must be a list of plugin names, not {_q(raw)}')
        return []
    out: list[str] = []
    for i, item in enumerate(raw):
        where = f"{key}[{i}]: "
        if not isinstance(item, str) or not NAME_RE.match(item):
            problems.append(f"{where}{_q(item)} is not a plugin name")
        elif item == own:
            problems.append(f"{where}a plugin cannot need itself")
        elif item in out:
            problems.append(f"{where}{_q(item)} is listed twice")
        else:
            out.append(item)
    return out


def _requires(raw: Any, problems: list[str]) -> list[str]:
    """``requires``: package requirements (``"requests>=2.31"``), each named once."""
    if not isinstance(raw, list):
        problems.append(f'"requires" must be a list of strings, not {_q(raw)}')
        return []
    out: list[str] = []
    seen: set[str] = set()
    for i, item in enumerate(raw):
        where = f"requires[{i}]: "
        if not isinstance(item, str):
            problems.append(f"{where}must be a string, not {_q(item)}")
            continue
        req = parse_requirement(item)
        if req is None:
            problems.append(
                f'{where}{_q(item)} is not a package requirement (e.g. "requests>=2.31")'
            )
            continue
        if req.key in seen:
            problems.append(f"{where}package {_q(req.name)} is listed twice")
            continue
        seen.add(req.key)
        out.append(req.text)
    return out


def _backends(raw: Any, problems: list[str], warnings: list[str]) -> list[BackendContribution]:
    """``backends``: ``{"<name>": {"module": "backend.server", "envs": ["plugin"]}}``."""
    if not isinstance(raw, dict):
        problems.append(f'"backends" must be an object, not {_q(raw)}')
        return []
    out: list[BackendContribution] = []
    for name, spec in raw.items():
        where = f"backends[{_q(name)}]: "
        if not NAME_RE.match(name):
            problems.append(
                f"{where}the name must be lower case letters, digits and _ (starting with a letter)"
            )
            continue
        if not isinstance(spec, dict) or "module" not in spec:
            problems.append(f'{where}must be an object with a "module"')
            continue
        for k in spec:
            if k not in _BACKEND_KEYS:
                warnings.append(f"{where}unknown key {_q(k)} ignored")
        module = spec["module"]
        if not isinstance(module, str) or not _MODULE_RE.match(module):
            problems.append(
                f'{where}"module": {_q(module)} must be a module name like "backend.server"'
            )
            continue
        envs = spec.get("envs", ["plugin"])
        if (
            not isinstance(envs, list)
            or not envs
            or not all(isinstance(e, str) and e in ENV_KINDS for e in envs)
            or len(set(envs)) != len(envs)
        ):
            problems.append(
                f'{where}"envs" must be a non-empty list of "plugin" and / or "project", '
                f"not {_q(envs)}"
            )
            continue
        out.append(BackendContribution(name, module, tuple(envs)))
    return out


def _commands(raw: Any, problems: list[str]) -> list[CommandContribution]:
    if not isinstance(raw, list):
        problems.append('"contributes.commands" must be a list')
        return []
    out: list[CommandContribution] = []
    seen: set[str] = set()
    for i, c in enumerate(raw):
        where = f"commands[{i}]: "
        if not isinstance(c, dict):
            problems.append(f"{where}must be an object")
            continue
        cid = _str(c, "id", problems, where=where)
        if cid is None:
            cid = ""
        elif not _COMMAND_RE.match(cid):
            problems.append(f'{where}"id": {_q(cid)} must look like "area.verb_object"')
        elif cid in seen:
            problems.append(f"{where}duplicate command id {_q(cid)}")
        seen.add(cid)
        title = c.get("title")
        if title is not None and not isinstance(title, str):
            problems.append(f'{where}"title" must be a string, not {_q(title)}')
            title = None
        desc = c.get("description")
        if desc is not None and not isinstance(desc, str):
            problems.append(f'{where}"description" must be a string, not {_q(desc)}')
            desc = None
        kind = c.get("kind", "window")
        if kind not in _KINDS:
            problems.append(f'{where}"kind": {_q(kind)} must be one of {", ".join(_KINDS)}')
            kind = "window"
        when = _when(c, where, problems)
        aliases = _aliases(c, where, _COMMAND_RE, '"area.verb_object"', problems)
        out.append(CommandContribution(cid, title, desc, kind, when, aliases))
    return out


def _aliases(
    spec: Mapping[str, Any], where: str, pattern: re.Pattern[str], shape: str, problems: list[str]
) -> tuple[str, ...]:
    """``"aliases"`` (API 1.8.0): a list of editor ids / keys (dotted)."""
    raw = spec.get("aliases", [])
    if not isinstance(raw, list):
        problems.append(f'{where}"aliases" must be a list, not {_q(raw)}')
        return ()
    out: list[str] = []
    for a in raw:
        if not isinstance(a, str) or "." not in a or not pattern.match(a):
            problems.append(f'{where}"aliases": {_q(a)} must look like {shape}')
        elif a not in out:
            out.append(a)
    return tuple(out)


def _when(obj: Mapping[str, Any], where: str, problems: list[str]) -> str | None:
    when = obj.get("when")
    if when is None:
        return None
    if not isinstance(when, str):
        problems.append(f'{where}"when" must be a string, not {_q(when)}')
        return None
    try:
        when_mod.compile_when(when)
    except when_mod.WhenError as e:
        problems.append(f"{where}{e}")
        return None
    return when


def _keymap(raw: Any, problems: list[str]) -> list[KeyContribution]:
    if not isinstance(raw, list):
        problems.append('"contributes.keymap" must be a list')
        return []
    out: list[KeyContribution] = []
    for i, b in enumerate(raw):
        where = f"keymap[{i}]: "
        if not isinstance(b, dict):
            problems.append(f"{where}must be an object")
            continue
        keys = b.get("keys")
        if not isinstance(keys, list) or not keys or not all(isinstance(k, str) for k in keys):
            problems.append(f'{where}"keys" must be a non-empty list of strings')
            continue
        try:
            norm = tuple(normalize_key(k) for k in keys)
        except KeymapError as e:
            problems.append(f"{where}{e}")
            continue
        command = _str(b, "command", problems, where=where)
        if command == "":
            problems.append(f'{where}"command" is missing')
        args = b.get("args", {})
        if not isinstance(args, dict):
            problems.append(f'{where}"args" must be an object, not {_q(args)}')
            args = {}
        when = _when(b, where, problems)
        out.append(KeyContribution(norm, command or "", args, when))
    return out


def _settings(raw: Any, problems: list[str]) -> list[SettingContribution]:
    if not isinstance(raw, dict):
        problems.append('"contributes.settings" must be an object')
        return []
    out: list[SettingContribution] = []
    for key, spec in raw.items():
        where = f"settings[{_q(key)}]: "
        if not _SETTING_RE.match(key):
            problems.append(f"{where}key must be lower case words separated by dots")
            continue
        if not isinstance(spec, dict) or "default" not in spec:
            problems.append(f'{where}must be an object with a "default" (and a "description")')
            continue
        desc = spec.get("description", "")
        if not isinstance(desc, str):
            problems.append(f'{where}"description" must be a string, not {_q(desc)}')
            desc = ""
        scope = spec.get("scope", "project")
        if scope not in SETTING_SCOPES:
            problems.append(f'{where}"scope" must be "machine" or "project", not {_q(scope)}')
            scope = "project"
        aliases = _aliases(spec, where, _SETTING_RE, '"section.key"', problems)
        out.append(SettingContribution(key, spec["default"], desc, scope, aliases))
    # "a" and "a.b" cannot both be settings: "a" would be a value and a group at once
    keys = {c.key for c in out}
    clashes = sorted(k for k in keys if any(o.startswith(k + ".") for o in keys))
    for k in clashes:
        inner = sorted(o for o in keys if o.startswith(k + "."))
        problems.append(
            f"settings[{_q(k)}]: is also the group of {', '.join(map(_q, inner))} — a "
            "setting cannot be both a value and a group"
        )
    return [c for c in out if c.key not in clashes] if clashes else out


def _menu(raw: Any, problems: list[str]) -> list[MenuContribution]:
    if not isinstance(raw, list):
        problems.append('"contributes.menu" must be a list')
        return []
    out: list[MenuContribution] = []
    for i, e in enumerate(raw):
        where = f"menu[{i}]: "
        if not isinstance(e, dict):
            problems.append(f"{where}must be an object")
            continue
        raw_menu = _str(e, "menu", problems, where=where)
        command = _str(e, "command", problems, where=where)
        if raw_menu is None or command is None:  # reported: not a string
            continue
        menu = raw_menu.replace("&", "").strip()
        if not menu or not command:
            problems.append(f'{where}needs "menu" (e.g. "Edit") and "command"')
            continue
        args = e.get("args", {})
        if not isinstance(args, dict):
            problems.append(f'{where}"args" must be an object, not {_q(args)}')
            args = {}
        caption = e.get("caption")
        if caption is not None and not isinstance(caption, str):
            problems.append(f'{where}"caption" must be a string, not {_q(caption)}')
            caption = None
        anchors: dict[str, str | None] = {}
        for k in ("after", "before"):
            v = e.get(k)
            if v is not None and (not isinstance(v, str) or not _COMMAND_RE.match(v)):
                problems.append(f'{where}"{k}" must be a command id, not {_q(v)}')
                v = None
            anchors[k] = v
        if anchors["after"] and anchors["before"]:
            problems.append(f'{where}"after" and "before" cannot both be given')
        out.append(MenuContribution(menu, command, args, caption, **anchors))
    return out


#: Top-level menus that always close the menu bar, in this order (captions without ``&``,
#: case ignored): menus added by subsystems and plugins go before them.
TAIL_MENUS = ("preferences", "help")


def _menu_key(top: Any) -> str:
    return str(top.get("caption", "")).replace("&", "").casefold() if isinstance(top, dict) else ""


def order_menus(spec: list[Any]) -> list[Any]:
    """``spec`` with the :data:`TAIL_MENUS` moved to the end (Preferences second to last,
    Help last); every other menu keeps its relative order. A new list; ``spec`` itself is
    not modified."""
    tail = [next((t for t in spec if _menu_key(t) == key), None) for key in TAIL_MENUS]
    head = [t for t in spec if _menu_key(t) not in TAIL_MENUS]
    return head + [t for t in tail if t is not None]


def merge_menu(
    spec: list[Any],
    contribs: Iterable[MenuContribution],
    resolve: Callable[[str], str] | None = None,
) -> list[Any]:
    """A menu spec (``default_menu.jsonc`` shape) plus contributed entries: appended (after
    one separator) to the top-level menu with that caption (``&`` and case ignored), or to a
    new menu before Preferences and Help (:func:`order_menus`). ``spec`` itself is not
    modified. An entry with ``after`` / ``before`` (API 1.8.0) goes right next to the entry
    of that command in the menu or one of its submenus, without a separator; appended as
    above when the menu has no such entry; ``resolve`` (the command registry's: an alias →
    its command) applies to both sides. Used for plugin manifests and for the window's
    subsystems (``ui/extensions.py``)."""
    contribs = list(contribs)
    if not contribs:
        return spec
    spec = [dict(top, children=list(top.get("children", []))) for top in spec]

    def find(caption: str) -> dict[str, Any] | None:
        key = caption.replace("&", "").casefold()
        for top in spec:
            if _menu_key(top) == key:
                return top
        return None

    def res(cid: str) -> str:
        return resolve(cid) if resolve is not None else cid

    def place(children: list[Any], c: MenuContribution, item: dict[str, Any]) -> bool:
        """Next to the anchor's entry in ``children`` or a submenu (copied on the way)."""
        anchor = res(c.after or c.before or "")
        for i, child in enumerate(children):
            if not isinstance(child, dict):
                continue
            if isinstance(child.get("command"), str) and res(child["command"]) == anchor:
                children.insert(i + 1 if c.after else i, item)
                return True
            if isinstance(child.get("children"), list):
                sub = dict(child, children=list(child["children"]))
                if place(sub["children"], c, item):
                    children[i] = sub
                    return True
        return False

    separated: set[int] = set()
    for c in contribs:
        item: dict[str, Any] = {"command": c.command}
        if c.args:
            item["args"] = dict(c.args)
        if c.caption:
            item["caption"] = c.caption
        top = find(c.menu)
        if top is not None and (c.after or c.before) and place(top["children"], c, item):
            continue  # API 1.8.0: next to an editor entry, no separator
        if top is None:
            top = {"caption": c.menu, "children": []}
            tail_at = next((i for i, t in enumerate(spec) if _menu_key(t) in TAIL_MENUS), None)
            spec.insert(len(spec) if tail_at is None else tail_at, top)
            separated.add(id(top))
        if id(top) not in separated:
            top["children"].append("-")
            separated.add(id(top))
        top["children"].append(item)
    return spec


def load_manifest(plugin_dir: Path, *, builtin: bool = False) -> Manifest:
    """Read and parse ``<plugin_dir>/plugin.json`` (blocking file I/O)."""
    path = plugin_dir / MANIFEST_FILE
    try:
        obj = jsonc.load(path, json_first=True)  # usually plain JSON: fast
    except FileNotFoundError:
        raise ManifestError(str(path), [f"no {MANIFEST_FILE} in {plugin_dir}"]) from None
    except (OSError, UnicodeDecodeError, jsonc.JsoncError) as e:
        raise ManifestError(str(path), [str(e)]) from None
    manifest = parse_manifest(obj, source=str(path), builtin=builtin)
    problems = packs.starter_file_problems(manifest.pack, plugin_dir)  # API 1.8.0
    if problems:
        raise ManifestError(str(path), problems)
    return manifest


def entry_file(plugin_dir: Path, manifest: Manifest) -> Path | None:
    """The file of the entry module (``mod.py`` or ``mod/__init__.py``), None if missing
    (or the plugin has no entry: :attr:`Manifest.data_only`)."""
    if manifest.data_only:
        return None
    rel = Path(*manifest.entry_module.split("."))
    for candidate in (plugin_dir / rel.with_suffix(".py"), plugin_dir / rel / "__init__.py"):
        if candidate.is_file():
            return candidate
    return None


def check_compatible(manifest: Manifest, editor_version: str) -> str | None:
    """Why this editor cannot run the plugin (``min_editor_version``, or a newer Plugin API
    major in ``"api"``), else None. Both
    versions are shown as written (``0.2.0.dev0``, ``v1.0.0``), not normalised.

    A **development build** counts as the release it leads to (``0.3.0.dev0`` runs plugins
    that need ``0.3.0``): plugins are written against the editor's ``main`` before the
    release is tagged, and only a source checkout is a development build."""
    need = semver.parse(manifest.min_editor_version)
    have = semver.parse(editor_version)
    if have.is_development:
        have = semver.Version(have.major, have.minor, have.patch)
    if have < need:
        return (
            f"needs Untitled 3000 {manifest.min_editor_version} or newer (this is {editor_version})"
        )
    if manifest.api_major > STRICT_API_MAJOR:
        return (
            f'needs a newer Untitled 3000: plugin.json says "api": {manifest.api_major}, this '
            f"editor runs Plugin API {STRICT_API_MAJOR} and older (this is {editor_version})"
        )
    return None


def validate_plugin_dir(
    plugin_dir: Path, *, editor_version: str, expected_name: str | None = None
) -> Manifest:
    """Everything an install checks before enabling: the manifest parses, its name is the
    expected one, the editor is new enough and the entry module exists."""
    manifest = load_manifest(plugin_dir)
    problems: list[str] = []
    if expected_name is not None and manifest.name != expected_name:
        problems.append(f"the manifest's name is {_q(manifest.name)}, expected {_q(expected_name)}")
    why = check_compatible(manifest, editor_version)
    if why:
        problems.append(why)
    if not manifest.data_only and entry_file(plugin_dir, manifest) is None:
        problems.append(f"entry module {_q(manifest.entry_module)} not found")
    if problems:
        raise ManifestError(str(plugin_dir / MANIFEST_FILE), problems)
    return manifest
