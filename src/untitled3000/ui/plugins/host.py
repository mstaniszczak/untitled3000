"""The plugin host: discovery, contributions, lazy activation, isolation (ARCHITECTURE §10).

* **Discovery** — built-in plugins: ``untitled3000/plugins/<name>/plugin.json``; user
  plugins: the entries of ``<user data>/plugins.json`` whose folder
  ``<user data>/plugins/<name>/`` exists. Disabled plugins are not even read.
* **Contributions without code** — a valid manifest's commands are registered at once with
  their titles (palette, menus, docs) as *stubs*; key bindings go into the keymap's
  ``plugins`` layer, setting defaults into the settings' ``plugins`` layer, menu entries
  into the menu bar. Nothing is imported at startup unless the plugin asks for
  ``on_startup`` (and even then only after the window is up).
* **Activation** — on the first run of a contributed command, on an ``on_syntax:<name>``
  file being opened / activated, or ``on_startup``: the entry module is imported (user
  plugins as the package ``u3k_plugins.<name>``, built-ins as
  ``untitled3000.plugins.<name>``), ``@api.command`` functions of the entry module are
  registered, then ``activate(ctx)`` runs with a :class:`~.wx_api.PluginRuntime`.
* **Isolation** — an exception anywhere in plugin code is caught, written to the Plugins
  log with its traceback and reported once in the status bar; a plugin whose
  ``activate`` raised is marked *failed* (its commands say so) until it is reloaded.
* **Disposal** — disable / reload / uninstall / exit: the module's optional
  ``deactivate()`` runs, then everything in ``ctx.subscriptions`` is disposed, background
  tasks are cancelled, decorations removed and the modules dropped from ``sys.modules``.
"""

from __future__ import annotations

import importlib
import importlib.util
import inspect
import itertools
import logging
import sys
import types
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from untitled3000 import __version__
from untitled3000.core.commands import CommandArgsError, CommandContext, CommandInfo
from untitled3000.core.disposable import Disposable, DisposableGroup
from untitled3000.core.events import (
    ActiveViewChanged,
    BufferClosed,
    BufferOpened,
    BufferSaved,
    SettingsChanged,
)
from untitled3000.core.keymap import Binding
from untitled3000.core.plugin_manifest import (
    Manifest,
    ManifestError,
    MenuContribution,
    check_compatible,
    entry_file,
    load_manifest,
    merge_menu,
)
from untitled3000.core.plugin_store import InstalledPlugin, PluginStore
from untitled3000.core.settings import LayerData, deep_merge
from untitled3000.ui.plugins.log import PluginLog

if TYPE_CHECKING:
    from untitled3000 import api
    from untitled3000.api import SaveReason
    from untitled3000.core.save_participants import SaveLimits
    from untitled3000.ui.app import Application
    from untitled3000.ui.editor.view import EditorView
    from untitled3000.ui.plugins.manager import PluginManagerUI
    from untitled3000.ui.plugins.save_run import SaveRun, Skipped, WillSaveEntry
    from untitled3000.ui.plugins.wx_api import PluginRuntime

log = logging.getLogger(__name__)

USER_PACKAGE = "u3k_plugins"
BUILTIN_PACKAGE = "untitled3000.plugins"

type State = Literal["inactive", "active", "failed", "disabled", "invalid"]


def builtin_plugins_dir() -> Path:
    return Path(__file__).resolve().parents[2] / "plugins"


@dataclass(eq=False)
class PluginRecord:
    name: str
    path: Path
    builtin: bool
    manifest: Manifest | None = None
    state: State = "inactive"
    error: str = ""  # why it is invalid / failed
    runtime: PluginRuntime | None = None
    contributions: DisposableGroup = field(default_factory=DisposableGroup)
    impls: dict[str, Callable[..., Any]] = field(default_factory=dict)
    reported: bool = False  # an error was shown in the status bar already
    contributed: bool = False

    @property
    def title(self) -> str:
        return self.manifest.title if self.manifest else self.name

    @property
    def version(self) -> str:
        return self.manifest.version if self.manifest else ""

    @property
    def package(self) -> str:
        return f"{BUILTIN_PACKAGE if self.builtin else USER_PACKAGE}.{self.name}"

    @property
    def owner(self) -> str:
        return f"plugin:{self.name}"


class PluginHost:
    def __init__(
        self,
        app: Application,
        *,
        builtin_dir: Path | None = None,
        editor_version: str = __version__,
    ) -> None:
        self.app = app
        self.builtin_dir = builtin_dir if builtin_dir is not None else builtin_plugins_dir()
        self.editor_version = editor_version
        self.store = PluginStore(app.paths.data_dir / "plugins.json")
        self.records: dict[str, PluginRecord] = {}
        self.log = PluginLog()
        self._handlers: dict[str, list[tuple[PluginRuntime, Callable[[api.Event], None]]]] = {}
        self._bus: list[Disposable] = []
        self._will_save: list[WillSaveEntry] = []
        self._will_save_seq = itertools.count()
        self.started = False
        self._manager: PluginManagerUI | None = None

    @property
    def manager(self) -> PluginManagerUI:
        """Install / update / uninstall (created on first use)."""
        if self._manager is None:
            from untitled3000.ui.plugins.manager import PluginManagerUI

            self._manager = PluginManagerUI(self)
        return self._manager

    # == startup =================================================================================
    def start(self, *, defer: bool = True) -> None:
        """Discover plugins and register their contributions; ``on_startup`` plugins are
        activated after the window is up (``defer``) or right away."""
        if self.started:
            return
        self.started = True
        self.store.load()
        for rec in self._discover():
            self.records[rec.name] = rec
            if rec.state == "inactive":
                self._contribute(rec)
        self._rebuild_layers()
        bus = self.app.bus
        self._bus = [
            bus.on(BufferOpened, self._on_opened, owner="plugins"),
            bus.on(BufferSaved, self._on_saved, owner="plugins"),
            bus.on(BufferClosed, self._on_closed, owner="plugins"),
            bus.on(ActiveViewChanged, self._on_activated, owner="plugins"),
            bus.on(SettingsChanged, self._on_settings, owner="plugins"),
        ]
        if defer:
            self.app.dispatcher.call_later(0.2, self._after_startup)
        else:
            self._activate_startup()

    def _after_startup(self) -> None:
        self._activate_startup()
        self.manager.start_periodic()  # plugins.check_interval_hours while the editor runs
        if bool(self.app.settings.get("plugins.check_updates", True)):
            delay = float(self.app.settings.get("plugins.check_updates_delay_s", 20))
            self.app.dispatcher.call_later(max(0.0, delay), self._background_check)

    def _background_check(self) -> None:
        if any(p.repo_url for p in self.store.user_plugins()):
            self.manager.check_updates(quiet=True)

    def _activate_startup(self) -> None:
        for rec in list(self.records.values()):
            if rec.state == "inactive" and rec.manifest and rec.manifest.activates_on_startup():
                self.activate(rec.name, "on_startup")
        for frame in self.app.windows:
            view = frame.active_view() if frame else None
            if view is not None:
                self._activate_syntax(view.buffer.syntax)

    def shutdown(self) -> None:
        if self._manager is not None:
            self._manager.stop_periodic()
        for rec in list(self.records.values()):
            if rec.state == "active":
                self.deactivate(rec.name)
        for d in self._bus:
            d.dispose()
        self._bus = []

    # == discovery ===============================================================================
    def _discover(self) -> list[PluginRecord]:
        out: list[PluginRecord] = []
        builtin_names: set[str] = set()
        if self.builtin_dir.is_dir():
            for d in sorted(self.builtin_dir.iterdir()):
                if d.is_dir() and (d / "plugin.json").is_file():
                    builtin_names.add(d.name)
                    rec = PluginRecord(d.name, d, builtin=True)
                    if not self.store.is_enabled(d.name):
                        rec.state = "disabled"
                    else:
                        self._read_manifest(rec)
                    out.append(rec)
        for entry in self.store.user_plugins():
            rec = PluginRecord(entry.name, self.app.paths.plugins_dir / entry.name, builtin=False)
            if entry.name in builtin_names:
                rec.state, rec.error = "invalid", "a built-in plugin has the same name"
            elif not entry.enabled:
                rec.state = "disabled"
            else:
                self._read_manifest(rec)
            out.append(rec)
        return out

    def _read_manifest(self, rec: PluginRecord) -> None:
        rec.state, rec.error, rec.manifest = "inactive", "", None
        if not rec.path.is_dir():
            rec.state, rec.error = "invalid", f"folder not found: {rec.path}"
            return
        try:
            m = load_manifest(rec.path)
        except ManifestError as e:
            rec.state, rec.error = "invalid", "; ".join(e.problems)
            self.log.write(rec.name, "error", f"invalid plugin.json: {rec.error}")
            return
        rec.manifest = m
        problems = []
        if m.name != rec.name:
            problems.append(f"plugin.json names it {m.name!r}, its folder is {rec.name!r}")
        why = check_compatible(m, self.editor_version)
        if why:
            problems.append(why)
        if m.settings and m.name in self.app.settings.layer("default").general:
            problems.append(f"its name {m.name!r} clashes with the editor's settings")
        if entry_file(rec.path, m) is None:
            problems.append(f"entry module {m.entry_module!r} not found")
        for w in m.warnings:
            self.log.write(rec.name, "warning", f"plugin.json: {w}")
        if problems:
            rec.state, rec.error = "invalid", "; ".join(problems)
            self.log.write(rec.name, "error", rec.error)

    # == contributions ===========================================================================
    def _contribute(self, rec: PluginRecord) -> None:
        assert rec.manifest is not None
        reg = self.app.registry
        group = DisposableGroup()
        for c in rec.manifest.commands:
            if c.id in reg:
                self.log.write(rec.name, "error", f"command {c.id} already exists — skipped")
                continue
            group.add(
                reg.register(
                    CommandInfo(
                        c.id,
                        self._stub(rec.name, c.id),
                        c.title,
                        c.kind,
                        c.when,
                        owner=rec.owner,
                        description=c.description,
                    )
                )
            )
        rec.contributions = group
        rec.contributed = True

    def _uncontribute(self, rec: PluginRecord) -> None:
        rec.contributions.dispose()
        rec.contributions = DisposableGroup()
        rec.contributed = False

    def _stub(self, name: str, command_id: str) -> Callable[..., None]:
        def run_plugin_command(ctx: CommandContext, **args: Any) -> None:
            self._run_contributed(name, command_id, ctx, args)

        return run_plugin_command

    def _rebuild_layers(self) -> None:
        """Keymap and settings ``plugins`` layers + menus from every contributing plugin."""
        bindings: list[Binding] = []
        tree: dict[str, Any] = {}
        for rec in self.records.values():
            if not rec.contributed or rec.manifest is None:
                continue
            for k in rec.manifest.keymap:
                bindings.append(Binding(k.keys, k.command, dict(k.args), k.when, rec.owner))
            deep_merge(tree, rec.manifest.setting_defaults())
        self.app.keymap.set_layer("plugins", bindings)
        self.app.settings.set_layer("plugins", LayerData(general=tree))
        for w in self.app.windows:
            if w:
                w.rebuild_menus()

    def menu_contributions(self) -> list[MenuContribution]:
        out: list[MenuContribution] = []
        for rec in self.records.values():
            if rec.contributed and rec.manifest is not None:
                out.extend(rec.manifest.menu)
        return out

    def extend_menu(self, spec: list[Any]) -> list[Any]:
        """``default_menu.jsonc`` spec plus the plugins' menu entries: appended (after a
        separator) to the top-level menu with that caption, or in a new menu before Help."""
        return merge_menu(spec, self.menu_contributions())

    # == activation ==============================================================================
    def activate(self, name: str, reason: str = "api") -> bool:
        rec = self.records.get(name)
        if rec is None:
            return False
        if rec.state == "active":
            return True
        if rec.state != "inactive" or rec.manifest is None:
            return False
        from untitled3000.api import COMMAND_ATTR  # the API loads with the first plugin
        from untitled3000.ui.plugins.wx_api import PluginRuntime

        rt = PluginRuntime(self, rec)
        rec.runtime = rt
        rec.state = "active"
        try:
            module = self._import(rec)
            entry = getattr(module, rec.manifest.entry_function, None)
            if not callable(entry):
                raise AttributeError(
                    f"{rec.manifest.entry_module} has no function {rec.manifest.entry_function!r}"
                )
            for obj in list(vars(module).values()):
                mark = getattr(obj, COMMAND_ATTR, None)
                if mark is not None and callable(obj):
                    rt.commands.register(
                        mark.command_id,
                        obj,
                        title=mark.title,
                        kind=mark.kind,
                        when=mark.when,
                        description=mark.description,
                    )
            entry(rt)
        except Exception as e:
            for err in rt.dispose():
                log.debug("dispose after failed activation: %s", err)
            rec.runtime = None
            rec.impls.clear()
            rec.state = "failed"
            rec.error = f"{type(e).__name__}: {e}"
            self._purge_modules(rec)
            self.report(rec, "activation failed", e)
            return False
        self.log.write(name, "info", f"activated {rec.version} ({reason})")
        return True

    def deactivate(self, name: str) -> None:
        rec = self.records.get(name)
        if rec is None or rec.runtime is None:
            return
        rt = rec.runtime
        module = (
            sys.modules.get(f"{rec.package}.{rec.manifest.entry_module}") if rec.manifest else None
        )
        hook = getattr(module, "deactivate", None) if module is not None else None
        if callable(hook):
            rt.guard("deactivate", hook)
        for err in rt.dispose():
            self.log.write(name, "error", "disposing a subscription failed", err)
        rec.runtime = None
        rec.impls.clear()
        if rec.state == "active":
            rec.state = "inactive"
        self._purge_modules(rec)
        self.log.write(name, "info", "deactivated")

    def _import(self, rec: PluginRecord) -> types.ModuleType:
        assert rec.manifest is not None
        importlib.invalidate_caches()
        if not rec.builtin:
            from untitled3000.core.plugin_imports import scan_plugin  # ast: only when needed

            for f in scan_plugin(rec.path):
                self.log.write(
                    rec.name,
                    "warning",
                    f"{f} — v1 plugins may import only the standard library and "
                    "untitled3000.api (this may break with a future editor version)",
                )
            if USER_PACKAGE not in sys.modules:
                root = types.ModuleType(USER_PACKAGE)
                root.__path__ = []
                sys.modules[USER_PACKAGE] = root
            init = rec.path / "__init__.py"
            if init.is_file():
                spec = importlib.util.spec_from_file_location(
                    rec.package, init, submodule_search_locations=[str(rec.path)]
                )
                assert spec is not None and spec.loader is not None
                pkg = importlib.util.module_from_spec(spec)
                sys.modules[rec.package] = pkg
                try:
                    spec.loader.exec_module(pkg)
                except BaseException:
                    sys.modules.pop(rec.package, None)
                    raise
            else:
                pkg = types.ModuleType(rec.package)
                pkg.__path__ = [str(rec.path)]
                pkg.__package__ = rec.package
                sys.modules[rec.package] = pkg
        return importlib.import_module(f"{rec.package}.{rec.manifest.entry_module}")

    def _purge_modules(self, rec: PluginRecord) -> None:
        prefix = rec.package
        for mod in [m for m in sys.modules if m == prefix or m.startswith(prefix + ".")]:
            if rec.builtin and mod == prefix:
                continue  # the built-in package itself is ordinary editor code
            del sys.modules[mod]

    # == commands ================================================================================
    def _run_contributed(
        self, name: str, command_id: str, ctx: CommandContext, args: dict[str, Any]
    ) -> None:
        rec = self.records.get(name)
        if rec is None:
            return
        if rec.state != "active":
            if rec.state == "failed":
                self._notice(f"Plugin {rec.title} failed to start — see Plugins: Show Log")
                return
            if not self.activate(name, f"on_command:{command_id}"):
                return
        fn = rec.impls.get(command_id)
        if fn is None:
            self.report(rec, f"{command_id}: the plugin did not register this command")
            return
        self._call_command(rec, command_id, fn, ctx, args)

    def _call_command(
        self,
        rec: PluginRecord,
        command_id: str,
        fn: Callable[..., Any],
        ctx: CommandContext,
        args: dict[str, Any],
    ) -> None:
        rt = rec.runtime
        if rt is None:
            self._notice(f"Plugin {rec.title} is not running")
            return
        api_ctx = rt.command_context(ctx)
        try:
            bound = inspect.signature(fn).bind(api_ctx, **args)
        except TypeError as e:
            raise CommandArgsError(f"{command_id}: {e}") from None
        rt.guard(f"command {command_id}", lambda: fn(*bound.args, **bound.kwargs))

    def register_command(
        self,
        rec: PluginRecord,
        command_id: str,
        fn: Callable[..., Any],
        *,
        title: str | None,
        kind: api.CommandKind,
        when: str | None,
        description: str | None,
    ) -> Disposable:
        """``ctx.commands.register``: a manifest command gets its implementation, any other
        id becomes a new command owned by the plugin."""
        if not callable(fn):
            raise TypeError("a command must be a function")
        if rec.manifest is not None and any(c.id == command_id for c in rec.manifest.commands):
            rec.impls[command_id] = fn

            def drop() -> None:
                if rec.impls.get(command_id) is fn:
                    del rec.impls[command_id]

            return Disposable(drop)
        if command_id in self.app.registry:
            raise ValueError(f"command {command_id!r} already exists")

        def run_plugin_command(ctx: CommandContext, **args: Any) -> None:
            self._call_command(rec, command_id, fn, ctx, args)

        return self.app.registry.register(
            CommandInfo(
                command_id,
                run_plugin_command,
                title,
                kind,
                when,
                owner=rec.owner,
                description=description or inspect.getdoc(fn) or None,
            )
        )

    # == events ==================================================================================
    def add_handler(
        self, rt: PluginRuntime, name: str, handler: Callable[[api.Event], None]
    ) -> Disposable:
        entry = (rt, handler)
        self._handlers.setdefault(name, []).append(entry)

        def remove() -> None:
            lst = self._handlers.get(name, [])
            if entry in lst:
                lst.remove(entry)

        return Disposable(remove)

    def _emit(
        self,
        name: str,
        ed: EditorView | None = None,
        path: Path | None = None,
        keys: frozenset[str] = frozenset(),
    ) -> None:
        handlers = list(self._handlers.get(name, []))
        if not handlers:
            return
        from untitled3000.api import Event

        for rt, handler in handlers:
            view = rt.view(ed) if ed is not None and ed else None
            rt.guard(f"{name} handler", handler, Event(name, view, path, keys))

    def find_view(self, buffer_id: int | None) -> EditorView | None:
        if buffer_id is None:
            return None
        for w in self.app.windows:
            if not w:
                continue
            for v in w.views():
                if v.buffer.id == buffer_id:
                    return v
        return None

    def _activate_syntax(self, syntax: str) -> None:
        for rec in list(self.records.values()):
            if (
                rec.state == "inactive"
                and rec.manifest is not None
                and rec.manifest.activates_on("on_syntax", syntax)
            ):
                self.activate(rec.name, f"on_syntax:{syntax}")

    def _on_opened(self, ev: BufferOpened) -> None:
        ed = self.find_view(ev.buffer_id)
        if ed is not None:
            self._activate_syntax(ed.buffer.syntax)
        self._emit("file_opened", ed, Path(ev.path) if ev.path else None)

    def _on_saved(self, ev: BufferSaved) -> None:
        self._emit("file_saved", self.find_view(ev.buffer_id), Path(ev.path))

    def _on_closed(self, ev: BufferClosed) -> None:
        self._emit("file_closed", None, Path(ev.path) if ev.path else None)

    def _on_activated(self, ev: ActiveViewChanged) -> None:
        ed = self.find_view(ev.buffer_id)
        if ed is not None:
            self._activate_syntax(ed.buffer.syntax)
        self._emit("view_activated", ed, ed.buffer.path if ed is not None else None)

    def _on_settings(self, ev: SettingsChanged) -> None:
        self._emit("settings_changed", keys=ev.keys)

    # == save participants (API 1.1.0) ===========================================================
    def add_will_save(
        self,
        rt: PluginRuntime,
        fn: Callable[[api.WillSave], Any],
        *,
        order: int,
        languages: Any,
        timeout: float | None,
    ) -> Disposable:
        """``ctx.on_will_save``: validate and register a participant."""
        if not callable(fn):
            raise TypeError("a save participant must be a function")
        if isinstance(order, bool) or not isinstance(order, int):
            raise TypeError(f"order must be an int, not {type(order).__name__}")
        langs: tuple[str, ...] | None = None
        if languages is not None:
            if isinstance(languages, str) or not all(isinstance(x, str) for x in languages):
                raise TypeError('languages must be a list of syntax ids, e.g. ["python"]')
            langs = tuple(languages)
        if timeout is not None and (
            isinstance(timeout, bool) or not isinstance(timeout, int | float) or timeout <= 0
        ):
            raise ValueError("timeout must be a positive number of seconds (or None)")
        from untitled3000.core.save_participants import ParticipantSpec
        from untitled3000.ui.plugins.save_run import WillSaveEntry

        spec = ParticipantSpec(rt.name, order, langs, next(self._will_save_seq))
        entry = WillSaveEntry(rt, fn, spec, float(timeout) if timeout is not None else None)
        self._will_save.append(entry)

        def remove() -> None:
            if entry in self._will_save:
                self._will_save.remove(entry)

        return Disposable(remove)

    def save_participants(self, syntax: str) -> list[WillSaveEntry]:
        """The participants for a file of ``syntax``, in run order (cheap when none)."""
        if not self._will_save:
            return []
        from untitled3000.core.save_participants import parse_save_order, run_order

        live = [e for e in self._will_save if e.alive]
        order = parse_save_order(self.app.settings.get("plugins.save_order"))
        return run_order(live, lambda e: e.spec, syntax, order)

    def save_limits(self) -> SaveLimits:
        from untitled3000.core.save_participants import save_limits

        get = self.app.settings.get
        return save_limits(
            get("plugins.save_participant_timeout_ms"),
            get("plugins.save_budget_ms"),
            get("plugins.save_close_budget_ms"),
        )

    def will_save(
        self,
        ed: EditorView,
        *,
        path: Path,
        reason: SaveReason,
        project_root: Path | None,
        on_done: Callable[[str], None],
        closing: bool = False,
        syntax: str | None = None,
    ) -> SaveRun | None:
        """A :class:`SaveRun` (not started) for saving ``ed`` to ``path``; None when no
        participant applies — the save then goes on exactly as without plugins.
        ``closing``: the save must finish before the editor goes on: the close budget.
        ``syntax``: the file's syntax when it differs from the view's (a first save)."""
        syntax = syntax or ed.buffer.syntax
        entries = self.save_participants(syntax)
        if not entries:
            return None
        from untitled3000.api import WillSave
        from untitled3000.ui.plugins.save_run import SaveRun

        limits = self.save_limits()

        def make_save(entry: WillSaveEntry, text: str) -> api.WillSave:
            return WillSave(entry.runtime.view(ed), path, text, syntax, reason, project_root)

        budget = min(limits.close_budget_s, limits.budget_s) if closing else limits.budget_s
        return SaveRun(
            entries,
            make_save,
            runtime=self.app.runtime,
            dispatcher=self.app.dispatcher,
            default_timeout_s=limits.timeout_s,
            budget_s=budget,
            on_done=on_done,
            on_skip=self._save_skipped,
        )

    def _save_skipped(self, entry: WillSaveEntry, skipped: Skipped) -> None:
        level = "error" if skipped.exc is not None else "warning"
        self.log.write(entry.plugin, level, f"save participant skipped: {skipped.why}", skipped.exc)

    # == errors ==================================================================================
    def report(self, rec: PluginRecord, message: str, exc: BaseException | None = None) -> None:
        """Plugins log (with traceback) + the status bar, the latter once per plugin until
        it is reloaded / re-enabled."""
        self.log.write(rec.name, "error", message, exc)
        if not rec.reported:
            rec.reported = True
            detail = f": {exc}" if exc is not None else ""
            self._error(f"Plugin {rec.title}: {message}{detail} (Plugins: Show Log)")

    def _error(self, message: str) -> None:
        frame = self.app.active_window()
        if frame is not None:
            frame.show_error(message)
        else:
            log.error(message)

    def _notice(self, message: str) -> None:
        frame = self.app.active_window()
        if frame is not None:
            frame.set_status_message(message)

    # == enable / disable / reload ===============================================================
    def enable(self, name: str) -> bool:
        rec = self.records.get(name)
        if rec is None:
            return False
        if rec.builtin:
            self.store.set_enabled(name, True, builtin=True)
        else:
            entry = self.store.get(name)
            if entry is None:
                return False
            self.store.put(replace(entry, enabled=True))
        self.store.save()
        if rec.state == "disabled":
            self._load(rec)
        return rec.state in ("inactive", "active")

    def disable(self, name: str) -> None:
        rec = self.records.get(name)
        if rec is None:
            return
        self._unload(rec)
        rec.state = "disabled"
        if rec.builtin:
            self.store.set_enabled(name, False, builtin=True)
        else:
            entry = self.store.get(name)
            if entry is not None:
                self.store.put(replace(entry, enabled=False))
        self.store.save()
        self._rebuild_layers()
        self.log.write(name, "info", "disabled")

    def reload(self, name: str) -> bool:
        """Re-read the manifest and re-import the code (for plugin authors)."""
        rec = self.records.get(name)
        if rec is None or rec.state == "disabled":
            return False
        was_active = rec.state == "active"
        self._unload(rec)
        self._load(rec, activate=was_active)
        self.log.write(name, "info", "reloaded")
        return rec.state in ("inactive", "active")

    def _unload(self, rec: PluginRecord) -> None:
        if rec.state == "active":
            self.deactivate(rec.name)
        if rec.contributed:
            self._uncontribute(rec)

    def _load(self, rec: PluginRecord, *, activate: bool = False) -> None:
        rec.reported = False
        self._read_manifest(rec)
        if rec.state == "inactive":
            self._contribute(rec)
        self._rebuild_layers()
        if rec.state != "inactive" or rec.manifest is None:
            return
        if activate or rec.manifest.activates_on_startup():
            self.activate(rec.name, "reload" if activate else "on_startup")
            return
        for frame in self.app.windows:
            view = frame.active_view() if frame else None
            if view is not None and rec.manifest.activates_on("on_syntax", view.buffer.syntax):
                self.activate(rec.name, f"on_syntax:{view.buffer.syntax}")
                return

    # == user plugins (the manager calls these) ==================================================
    def add_user_plugin(self, entry: InstalledPlugin) -> PluginRecord:
        """A plugin was installed (or updated): record it and load it."""
        self.store.put(entry)
        self.store.save()
        rec = self.records.get(entry.name)
        was_active = False
        if rec is not None:
            was_active = rec.state == "active"
            self._unload(rec)
        else:
            rec = PluginRecord(entry.name, self.app.paths.plugins_dir / entry.name, builtin=False)
            self.records[entry.name] = rec
        if entry.enabled:
            self._load(rec, activate=was_active)
        else:
            rec.state = "disabled"
        return rec

    def remove_user_plugin(self, name: str) -> None:
        rec = self.records.pop(name, None)
        if rec is not None:
            self._unload(rec)
            self._rebuild_layers()
        self.store.remove(name)
        self.store.save()
        self.log.write(name, "info", "uninstalled")
