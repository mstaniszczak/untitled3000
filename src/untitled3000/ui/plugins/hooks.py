"""The Python hooks of language packs in the plugin host (API 1.8.0; ``docs/dev/language-packs.md``,
"Python hooks"): ``host.hooks``.

* After a pack with hooks is activated, its hook functions are imported from its package
  and published to :data:`untitled3000.core.pack_hooks.HOOKS` (a missing module or function
  is logged; that hook then fails when called). A failed activation, a missing environment or
  a disabled pack is published as the reason its hooks are not available.
* A hook needed before the pack is active asks for its activation from a worker thread
  (:meth:`PluginHooks.request_activation`): it runs on the GUI thread through the dispatcher.
* The packs' own settings (by declared key) are kept in ``HOOKS`` for the hooks; a change of
  them restarts the pack's hooked servers (the LSP hub reads :meth:`PluginHooks.settings_of`).
"""

from __future__ import annotations

import importlib
from collections.abc import Callable, Iterable
from typing import TYPE_CHECKING, Any

from untitled3000.core.pack_hooks import HOOKS

if TYPE_CHECKING:
    from untitled3000.ui.plugins.host import PluginHost
    from untitled3000.ui.plugins.records import PluginRecord


class PluginHooks:
    def __init__(self, host: PluginHost) -> None:
        self.host = host
        HOOKS.activator = self.request_activation
        HOOKS.reporter = self._report

    # -- which plugins ------------------------------------------------------------------------
    @staticmethod
    def has_hooks(rec: PluginRecord | None) -> bool:
        return rec is not None and rec.manifest is not None and rec.manifest.pack.has_hooks

    def settings_of(self, plugin: str) -> dict[str, Any]:
        """The pack's settings by declared key, resolved now (GUI thread)."""
        rec = self.host.records.get(plugin)
        if rec is None or rec.manifest is None:
            return {}
        get = self.host.app.settings.get
        return {s.key: get(f"{plugin}.{s.key}", s.default) for s in rec.manifest.settings}

    def refresh_settings(self, plugins: Iterable[str] | None = None) -> None:
        """Copy the settings of the hooked packs (or of ``plugins``) into ``HOOKS``."""
        names = plugins if plugins is not None else list(self.host.records)
        for name in names:
            rec = self.host.records.get(name)
            if self.has_hooks(rec) and rec is not None and rec.contributed:
                HOOKS.set_settings(name, self.settings_of(name))

    def settings_changed(self, keys: Iterable[str]) -> None:
        touched = {k.split(".", 1)[0] for k in keys}
        self.refresh_settings([n for n in touched if n in self.host.records])

    # -- lifecycle (GUI thread) -------------------------------------------------------------
    def contributed(self, rec: PluginRecord) -> None:
        if self.has_hooks(rec):
            HOOKS.retract(rec.name)
            HOOKS.set_settings(rec.name, self.settings_of(rec.name))

    def uncontributed(self, rec: PluginRecord) -> None:
        HOOKS.forget(rec.name)

    def activated(self, rec: PluginRecord) -> None:
        """``rec`` was activated: import and publish its hooks."""
        if not self.has_hooks(rec) or rec.manifest is None:
            return
        found: dict[str, Callable[..., Any]] = {}
        refs = {ref for x in (*rec.manifest.pack.servers, *rec.manifest.pack.debuggers)
                for ref in x.hooks.values()}  # fmt: skip
        for ref in sorted(refs):
            module, _, func = ref.partition(":")
            try:
                mod = importlib.import_module(f"{rec.package}.{module}")
                fn = getattr(mod, func, None)
                if not callable(fn):
                    raise AttributeError(f"{module} has no function {func!r}")
            except (Exception, SystemExit) as e:
                self.host.log.write(rec.name, "error", f"hook {ref} cannot be loaded", e)
                continue
            found[ref] = fn
        HOOKS.publish(rec.name, found)
        self._retry_servers(rec)

    def _retry_servers(self, rec: PluginRecord) -> None:
        """Servers of ``rec`` that failed while its hooks were missing start again."""
        assert rec.manifest is not None
        names = [s.name for s in rec.manifest.pack.servers if s.hooks]
        hub = getattr(self.host.app, "lsp", None)
        if not names or hub is None:
            return
        for proj in list(getattr(hub, "projects", {}).values()):
            proj.manager.retry_servers(names)

    def activation_failed(self, rec: PluginRecord) -> None:
        if self.has_hooks(rec):
            HOOKS.fail(rec.name, rec.error or "its activation failed")

    def deactivated(self, rec: PluginRecord) -> None:
        if self.has_hooks(rec):
            HOOKS.retract(rec.name)

    # -- on demand ----------------------------------------------------------------------------
    def request_activation(self, plugin: str) -> None:
        """Any thread: activate ``plugin`` on the GUI thread for a hook call."""
        self.host.app.dispatcher.post(lambda: self._activate(plugin))

    def _activate(self, plugin: str) -> None:
        host = self.host
        rec = host.records.get(plugin)
        if rec is None or not self.has_hooks(rec) or not rec.contributed:
            HOOKS.fail(plugin, "it is not installed or not enabled")
            return
        if rec.state == "active":
            if not HOOKS.is_ready(plugin):
                self.activated(rec)
            return
        if rec.state == "env_missing":
            HOOKS.fail(plugin, "its Python environment is not ready yet")
            return
        if rec.state == "failed":
            HOOKS.fail(plugin, rec.error or "its activation failed")
            return
        if not host.activate(plugin, "hook") and not HOOKS.is_ready(plugin):
            HOOKS.fail(plugin, rec.error or f"it cannot be activated ({rec.state})")

    def _report(self, plugin: str, message: str, exc: BaseException | None) -> None:
        """Any thread: a hook's failure in the Plugins log (with its traceback)."""
        self.host.log.write(plugin, "error", message, exc)
