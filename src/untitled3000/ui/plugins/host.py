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
  registered, then ``activate(ctx)`` runs with a :class:`~.wx_runtime.PluginRuntime`.
* **Isolation** — an exception anywhere in plugin code is caught, written to the Plugins
  log with its traceback and reported once in the status bar; a plugin whose
  ``activate`` raised is marked *failed* (its commands say so) until it is reloaded.
* **Disposal** — disable / reload / uninstall / exit: the module's optional
  ``deactivate()`` runs, then everything in ``ctx.subscriptions`` is disposed, background
  tasks are cancelled, decorations removed and the modules dropped from ``sys.modules``.
* **Environments** — a plugin with ``requires`` (``env: "plugin"``) whose private Python
  environment is not ready is *environment missing* (``ui/plugins/envs.py``): contributed
  but never activated until the environment is created; a ready environment's
  site-packages is on ``sys.path`` while the plugin is active.
"""

from __future__ import annotations

import logging
import sys
from collections.abc import Iterable
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

from untitled3000 import __version__
from untitled3000.api import _deprecation
from untitled3000.core.disposable import Disposable
from untitled3000.core.plugin_api_warnings import PluginApiWarnings
from untitled3000.core.plugin_store import InstalledPlugin, PluginStore
from untitled3000.ui.plugins.api_warnings import ApiDeprecationSink
from untitled3000.ui.plugins.contributions import PluginContributions
from untitled3000.ui.plugins.event_hub import PluginEvents
from untitled3000.ui.plugins.facade import expose
from untitled3000.ui.plugins.formatters import PluginFormatters
from untitled3000.ui.plugins.hooks import PluginHooks
from untitled3000.ui.plugins.host_commands import PluginCommands
from untitled3000.ui.plugins.languages import PluginLanguages
from untitled3000.ui.plugins.loader import PluginLoader
from untitled3000.ui.plugins.log import PluginLog
from untitled3000.ui.plugins.provider_hub import PluginProviders
from untitled3000.ui.plugins.records import BUILTIN_PACKAGE as BUILTIN_PACKAGE
from untitled3000.ui.plugins.records import CONTRIBUTING as CONTRIBUTING
from untitled3000.ui.plugins.records import USER_PACKAGE as USER_PACKAGE
from untitled3000.ui.plugins.records import PluginRecord as PluginRecord
from untitled3000.ui.plugins.records import State as State
from untitled3000.ui.plugins.records import builtin_plugins_dir as builtin_plugins_dir
from untitled3000.ui.plugins.save_hub import PluginSaves

if TYPE_CHECKING:
    from untitled3000.core.watch import WatchEvent
    from untitled3000.services.plugin_storage import PluginStorages
    from untitled3000.services.secrets import SecretService
    from untitled3000.services.settings_writer import SettingsWriter
    from untitled3000.ui.app import Application
    from untitled3000.ui.main_frame import MainFrame
    from untitled3000.ui.plugins.backends import PluginBackendsUI
    from untitled3000.ui.plugins.debug import PluginDebug
    from untitled3000.ui.plugins.diagnostics import PluginDiagnostics
    from untitled3000.ui.plugins.envs import PluginEnvsUI
    from untitled3000.ui.plugins.manager import PluginManagerUI
    from untitled3000.ui.plugins.pack_offers import PackOffers
    from untitled3000.ui.plugins.watch import PluginWatches

log = logging.getLogger(__name__)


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
        self.log = PluginLog(post=app.dispatcher.post)
        # retired Plugin API names (API 1.11.0): the plugins' hits, and where they are told
        self.api_warnings = PluginApiWarnings()
        self._api_sink = ApiDeprecationSink(self)
        _deprecation.set_sink(self._api_sink, strict_for=self._api_sink.strict_for)
        self.event_hub = PluginEvents(self)  # ctx.events handlers, the editor's bus
        self._bus: list[Disposable] = []
        self.loader = PluginLoader(self)  # discovery, manifests, modules
        self.commands = PluginCommands(self)  # manifest stubs, ctx.commands.register
        self.contributions = PluginContributions(self)  # layers, menus, declared panes
        self.saves = PluginSaves(self)  # save participants (API 1.1.0)
        self.languages = PluginLanguages(self)  # language packs (API 1.8.0)
        self.formatters = PluginFormatters(self)  # format.formatters (API 1.8.0)
        self.hooks = PluginHooks(self)  # Python hooks of language packs (API 1.8.0)
        self.started = False
        self._manager: PluginManagerUI | None = None
        self._pack_offers: PackOffers | None = None
        self._envs: PluginEnvsUI | None = None
        self._backends: PluginBackendsUI | None = None
        self._secrets: SecretService | None = None
        self._resume: set[str] = set()  # were running before their environment went missing
        self.provider_hub = PluginProviders(self)  # hover / definition (API 1.2.0)
        self._storages: PluginStorages | None = None  # ctx.storage (API 1.3.0)
        self._settings_writer: SettingsWriter | None = None  # ctx.settings.set (API 1.3.0)
        self._diagnostics: PluginDiagnostics | None = None  # ctx.diagnostics (API 1.3.0)
        self._watches: PluginWatches | None = None  # ctx.watch (API 1.3.0)
        self._debug: PluginDebug | None = None  # ctx.debug (API 1.3.0)
        from untitled3000.ui.plugins.plugin_ui import PluginUI

        self.ui = PluginUI(self)  # context keys etc. in every window (API 1.1.0)

    @property
    def manager(self) -> PluginManagerUI:
        """Install / update / uninstall (created on first use)."""
        if self._manager is None:
            from untitled3000.ui.plugins.manager import PluginManagerUI

            self._manager = PluginManagerUI(self)
        return self._manager

    @property
    def pack_offers(self) -> PackOffers:
        """Offering language packs (created on first use)."""
        if self._pack_offers is None:
            from untitled3000.ui.plugins.pack_offers import PackOffers

            self._pack_offers = PackOffers(self)
        return self._pack_offers

    @property
    def envs(self) -> PluginEnvsUI:
        """The plugins' Python environments (created on first use)."""
        if self._envs is None:
            from untitled3000.ui.plugins.envs import PluginEnvsUI

            self._envs = PluginEnvsUI(self)
        return self._envs

    @property
    def backends(self) -> PluginBackendsUI:
        """The plugins' backend processes (API 1.2.0; created on first use)."""
        if self._backends is None:
            from untitled3000.ui.plugins.backends import PluginBackendsUI

            self._backends = PluginBackendsUI(self)
        return self._backends

    @property
    def diagnostics(self) -> PluginDiagnostics:
        """The plugins' diagnostics, one store shown in every window (API 1.3.0; created
        with the first collection)."""
        if self._diagnostics is None:
            from untitled3000.ui.plugins.diagnostics import PluginDiagnostics

            self._diagnostics = PluginDiagnostics(self)
        return self._diagnostics

    @property
    def watches(self) -> PluginWatches:
        """The plugins' file watches (API 1.3.0; created with the first watch)."""
        if self._watches is None:
            from untitled3000.ui.plugins.watch import PluginWatches

            self._watches = PluginWatches(self)
        return self._watches

    @property
    def debug(self) -> PluginDebug:
        """The plugins' view of the debug sessions in every window (API 1.3.0; created
        when a plugin first touches ``ctx.debug``)."""
        if self._debug is None:
            from untitled3000.ui.plugins.debug import PluginDebug

            self._debug = PluginDebug(self)
        return self._debug

    def disk_event(self, ev: WatchEvent) -> None:
        """The app's file watcher reported a change (GUI thread): the plugins' file watches."""
        if self._watches is not None:
            self._watches.disk_event(ev)

    def attach_window(self, frame: MainFrame) -> None:
        """A new window shows what the plugins made app-wide (``ui/plugins/subsystem.py``)."""
        if self._diagnostics is not None:
            self._diagnostics.attach_window(frame)
        if self._debug is not None:
            self._debug.attach_window(frame)  # its debug sessions (API 1.3.0)

    @property
    def secrets(self) -> SecretService:
        """The plugins' secrets in the OS credential store (``ctx.secrets``, API 1.2.0;
        created on first use)."""
        if self._secrets is None:
            from untitled3000.ui.plugins.secrets import make_service

            self._secrets = make_service(self)
        return self._secrets

    @property
    def storages(self) -> PluginStorages:
        """The plugins' persistent storage (``ctx.storage``, API 1.3.0; created on first
        use): files in the data folder (per project: in a trusted project's
        ``.untitled/local/``), written in the background."""
        if self._storages is None:
            from untitled3000.services.plugin_storage import PluginStorages

            app = self.app
            self._storages = PluginStorages(
                app.paths.data_dir,
                app.paths.sessions_dir,
                submit=app.runtime.run_blocking,
                local=getattr(app, "local_state", None),
            )
        return self._storages

    @property
    def settings_writer(self) -> SettingsWriter:
        """Writes plugins' settings into the settings files (``ctx.settings.set``, API
        1.3.0; created on first use)."""
        if self._settings_writer is None:
            from untitled3000.services.settings_writer import SettingsWriter

            self._settings_writer = SettingsWriter(self.app.runtime)
        return self._settings_writer

    # == startup =================================================================================
    def start(self, *, defer: bool = True) -> None:
        """Discover plugins and register their contributions; ``on_startup`` plugins are
        activated after the window is up (``defer``) or right away."""
        if self.started:
            return
        self.started = True
        self.store.load()
        for rec in self.loader.discover():
            self.records[rec.name] = rec
            if rec.state in CONTRIBUTING:
                self.commands.contribute(rec)
        self.contributions.rebuild_layers()
        self._bus = self.event_hub.subscribe(self.app.bus)
        if defer:
            self.app.dispatcher.call_later(0.2, self._after_startup)
        else:
            self._activate_startup()

    def _after_startup(self) -> None:
        self._activate_startup()
        for rec in list(self.records.values()):  # e.g. installed while offline: try again
            if rec.state == "env_missing":
                self.envs.ensure(rec.name, quiet=True)
        if bool(self.app.settings.get("plugins.restore_missing", True)):
            self.manager.restore_missing()  # in plugins.json, but the folder is gone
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
                self.event_hub.activate_syntax(view.buffer.syntax)

    def shutdown(self) -> None:
        _deprecation.clear_sink(self._api_sink)
        if self._manager is not None:
            self._manager.stop_periodic()
        if self._envs is not None:
            self._envs.cancel_all()
        for rec in list(self.records.values()):
            if rec.state == "active":
                self.deactivate(rec.name)
        if self._backends is not None:
            self._backends.shutdown()  # their processes are gone before the loop stops
        if self._watches is not None:
            self._watches.close()
        if self._debug is not None:
            self._debug.close()
        if self._storages is not None:
            self._storages.flush()  # the last changes reach the disk before the loop stops
        for d in self._bus:
            d.dispose()
        self._bus = []
        if self._diagnostics is not None:
            self._diagnostics.close()
        # last, so a failure cannot skip the steps above: the process-wide registries
        # (languages, lexers, servers, formatters) are left clean, also by data-only packs
        for rec in self.records.values():
            if rec.contributed:
                try:
                    self.commands.uncontribute(rec)
                except Exception:
                    log.exception("disposing the contributions of %s failed", rec.name)

    # == contributions ===========================================================================
    def declared_panes(self) -> list[tuple[str, str]]:
        """``(key, title)`` of the panes and tree views the manifests declare."""
        return self.contributions.declared_panes()

    # == activation ==============================================================================
    def activate(self, name: str, reason: str = "api") -> bool:
        rec = self.records.get(name)
        if rec is None:
            return False
        if rec.state == "active":
            return True
        if rec.state != "inactive" or rec.manifest is None or rec.manifest.data_only:
            return False  # a data-only plugin (API 1.8.0) has no code to start
        from untitled3000.api import COMMAND_ATTR  # the API loads with the first plugin
        from untitled3000.ui.plugins.wx_runtime import PluginRuntime

        rt = PluginRuntime(self, rec)
        rec.runtime = rt
        rec.state = "active"
        try:
            rt.add_site_packages(self.envs.environment(rec, None))
            module = self.loader.import_entry(rec)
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
            entry(expose(rt))  # a facade: only the names of api.PluginContext (F1)
            if rec.manifest.panes:  # declared panes it did not make itself
                self.ui.web.create_declared(rt)
            if rec.manifest.tree_views:  # declared tree views: made in activate
                self.ui.trees.check_declared(rt)
        except (Exception, SystemExit) as e:  # sys.exit() while importing / activating
            for err in rt.dispose():
                log.debug("dispose after failed activation: %s", err)
            rec.runtime = None
            rec.impls.clear()
            rec.state = "failed"
            rec.error = f"{type(e).__name__}: {e}"
            self.loader.purge_modules(rec)
            self.report(rec, "activation failed", e)
            self.hooks.activation_failed(rec)
            return False
        self.hooks.activated(rec)  # a language pack's hooks (API 1.8.0)
        self.log.write(name, "info", f"activated {rec.version} ({reason})")
        if rec.env_spec is not None and rec.env_spec.env == "project":
            frame = self.app.active_window()
            self.envs.check_project(name, frame.project_root if frame else None)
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
        self._forget_api_warnings(rec)
        if rec.state == "active":
            rec.state = "inactive"
        self.hooks.deactivated(rec)
        self.loader.purge_modules(rec)
        self.log.write(name, "info", "deactivated")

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

    def pack_available(self, name: str) -> bool:
        """Is plugin ``name`` there and enabled (installed, or built in)? Read from the
        store and the folders, so it is right while the plugins are still being discovered."""
        if not self.store.is_enabled(name):
            return False
        if name in self.store:
            return True
        return (self.builtin_dir / name / "plugin.json").is_file()

    def missing_packs(self, names: Iterable[str]) -> list[str]:
        return [n for n in names if not self.pack_available(n)]

    def retry_blocked(self) -> None:
        """A plugin that waited for a language pack (``requires_packs``) is loaded again
        once the pack is there."""
        for rec in list(self.records.values()):
            m = rec.manifest
            if (
                rec.state == "invalid"
                and rec.waits_for_packs
                and m is not None
                and not self.missing_packs(m.requires_packs)
                and self.store.is_enabled(rec.name)
            ):
                self._unload(rec)
                self._load(rec)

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
        self.retry_blocked()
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
        self.contributions.rebuild_layers()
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

    def _forget_api_warnings(self, rec: PluginRecord) -> None:
        """A plugin stopped or is reloaded: what it did wrong is forgotten, so a fixed call
        site disappears and one that is not fixed is reported again (API 1.11.0)."""
        _deprecation.forget(str(rec.path))
        self.api_warnings.clear(rec.name)
        self._api_sink.invalidate()

    def _unload(self, rec: PluginRecord) -> None:
        if rec.state == "active":
            self.deactivate(rec.name)
        self._forget_api_warnings(rec)
        if rec.contributed:
            self.commands.uncontribute(rec)

    def _load(self, rec: PluginRecord, *, activate: bool = False) -> None:
        rec.reported = False
        self.loader.read_manifest(rec)
        if rec.state in CONTRIBUTING:
            self.commands.contribute(rec)
        self.contributions.rebuild_layers()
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
            self._api_sink.invalidate()  # a new plugin folder: files may belong to it now
        if entry.enabled:
            self._load(rec, activate=was_active)
            if rec.state == "env_missing" and was_active:
                self._resume.add(rec.name)
        else:
            rec.state = "disabled"
        self.retry_blocked()
        return rec

    def env_ready(self, name: str) -> None:
        """Its environment was created / synced: an *environment missing* plugin is loaded
        again and started (when it was running before, or on startup / its syntax)."""
        rec = self.records.get(name)
        if rec is None or rec.state != "env_missing":
            return
        resume = name in self._resume
        self._resume.discard(name)
        self._unload(rec)
        self._load(rec, activate=resume)

    def env_failed(self, name: str, message: str) -> None:
        rec = self.records.get(name)
        if rec is not None and rec.state == "env_missing":
            rec.error = message

    def remove_user_plugin(self, name: str) -> None:
        rec = self.records.get(name)
        if rec is not None:
            self._unload(rec)  # while it is still known: deactivate(name) looks it up
            self.records.pop(name, None)
            self.contributions.rebuild_layers()
        self.store.remove(name)
        self.store.save()
        self.forget_view_state(name)
        self.storages.remove_plugin(name)  # ctx.storage / ctx.project_storage (API 1.3.0)
        self.log.write(name, "info", "uninstalled")

    # == per-tab state (View.set_state, API 1.2.0) ===============================================
    def knows_plugin(self, name: str) -> bool:
        """Whether a tab keeps ``name``'s state when a session is restored: an installed
        plugin, enabled or not (anything while the plugins are not discovered yet)."""
        return not self.started or name in self.records

    def forget_view_state(self, name: str) -> None:
        """An uninstalled plugin's state goes from every open tab (built or not, parked
        projects too); sessions on disk lose it when they are restored."""
        for frame in list(getattr(self.app, "windows", ())):
            if frame:
                self._forget_in(frame, name)

    def _forget_in(self, frame: MainFrame, name: str) -> None:
        for ed in frame.all_views():
            ed.buffer.plugin_state.pop(name, None)
        for ph in frame.lazy.all_placeholders():
            ph.state.plugin_state.pop(name, None)
            if ph.buffer is not None:
                ph.buffer.plugin_state.pop(name, None)
