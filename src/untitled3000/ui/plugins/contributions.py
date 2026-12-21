"""What the plugins' manifests contribute besides commands (``host.contributions``): the
keymap's and the settings' ``plugins`` layers (with the ``"scope": "machine"`` keys), the
menu entries (and a *View* entry per declared pane), the context menus of tree views, and
starting a plugin whose declared pane a restored layout shows. Commands are
``ui/plugins/host_commands.py``."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from untitled3000.core.keymap import Binding
from untitled3000.core.plugin_manifest import ContextMenuEntry, MenuContribution, merge_menu
from untitled3000.core.settings import LayerData, deep_merge, pick_aliases
from untitled3000.core.settings_scope import plugin_machine_keys, set_plugin_machine_keys

if TYPE_CHECKING:
    from untitled3000.ui.main_frame import MainFrame
    from untitled3000.ui.plugins.host import PluginHost

log = logging.getLogger("untitled3000.ui.plugins.host")  # the host's logger, as before


class PluginContributions:
    """Layers and menus from every contributing plugin (one per host)."""

    def __init__(self, host: PluginHost) -> None:
        self.host = host
        self._alias_warned: set[str] = set()

    def rebuild_layers(self) -> None:
        """Keymap and settings ``plugins`` layers + menus from every contributing plugin."""
        bindings: list[Binding] = []
        tree: dict[str, Any] = {}
        machine: dict[str, list[str]] = {}
        claims: list[tuple[str, dict[str, str]]] = []
        for rec in self.host.records.values():
            if not rec.contributed or rec.manifest is None:
                continue
            try:  # one broken manifest must not keep the editor from starting
                own = [
                    Binding(k.keys, k.command, dict(k.args), k.when, rec.owner)
                    for k in rec.manifest.keymap
                ]
                defaults = rec.manifest.setting_defaults()
                machine[rec.name] = rec.manifest.machine_setting_keys()
                claims.append((rec.name, rec.manifest.setting_aliases()))
            except Exception as e:
                log.exception("plugin %s: its key bindings / settings were skipped", rec.name)
                self.host.log.write(rec.name, "error", f"key bindings and settings skipped: {e}")
                continue
            bindings += own
            deep_merge(tree, defaults)
        # language packs (API 1.8.0): their servers / formatters as lsp.servers /
        # format.formatters defaults, their settings and initialization options machine keys
        pack_tree, pack_machine = self.host.languages.settings_layer()
        deep_merge(tree, pack_tree)
        for name, keys in pack_machine.items():
            machine[name] = [*machine.get(name, []), *keys]
        self.host.app.keymap.set_layer("plugins", bindings)
        aliases = self.pick_aliases(claims, machine)
        # machine keys first (an untrusted project's alias of one is held back before any
        # alias applies), then the aliases and the plugins layer in one notification
        self.update_machine_keys(machine)
        self.host.app.settings.set_aliases(aliases, layers={"plugins": LayerData(general=tree)})
        self.host.languages.after_change()
        for w in self.host.app.windows:
            if w:
                w.rebuild_menus()

    def pick_aliases(
        self, claims: list[tuple[str, dict[str, str]]], machine: dict[str, list[str]]
    ) -> dict[str, str]:
        """The plugins' setting aliases in force (API 1.8.0); an alias of a machine setting
        becomes a machine key of the plugin too (added to ``machine``: the stricter scope
        wins; a retired editor machine key stays one in ``MACHINE_SCOPE`` anyway)."""
        settings = self.host.app.settings
        aliases, warnings = pick_aliases(claims, settings.layer("default").general)
        for plugin, text in warnings:
            if text not in self._alias_warned:
                self._alias_warned.add(text)
                self.host.log.write(plugin, "warning", text)
        for plugin, own in claims:
            stricter = [
                a for a, t in own.items() if aliases.get(a) == t and t in machine.get(plugin, ())
            ]
            if stricter:
                machine[plugin] = [*machine[plugin], *stricter]
        return aliases

    def update_machine_keys(self, machine: dict[str, list[str]]) -> None:
        """Settings the plugins declare ``"scope": "machine"``: a plugin that is gone or
        no longer contributes loses its keys; the project layer is applied again so an
        untrusted folder's values for them are held back (or applied again)."""
        changed = False
        for name in set(plugin_machine_keys()) - machine.keys():
            changed |= set_plugin_machine_keys(name, ())
        for name, keys in machine.items():
            changed |= set_plugin_machine_keys(name, keys)
        if not changed:
            return
        loader = getattr(self.host.app, "settings_loader", None)
        if loader is None:
            return
        before = list(loader.held_back)
        loader.reapply_project()
        problems = getattr(self.host.app, "settings_problems", None)
        if problems is not None and loader.held_back != before:
            problems.project_changed()  # the ignored keys of an untrusted folder

    def menu_contributions(self) -> list[MenuContribution]:
        """The manifests' menu entries, plus a *View* entry per declared web pane (API
        1.2.0: it works before the plugin runs)."""
        out: list[MenuContribution] = []
        for rec in self.host.records.values():
            if rec.contributed and rec.manifest is not None:
                out.extend(rec.manifest.menu)
        for key, title in self.declared_panes():
            out.append(MenuContribution("View", "plugins.toggle_pane", {"pane": key}, title))
        return out

    def declared_panes(self) -> list[tuple[str, str]]:
        """``(key, title)`` of the web panes and tree views the contributing plugins'
        manifests declare (``contributes.panes``, ``contributes.tree_views``), key
        ``<plugin>.<id>``."""
        return [
            (f"{rec.name}.{p.id}", p.title)
            for rec in self.host.records.values()
            if rec.contributed and rec.manifest is not None
            for p in (*rec.manifest.panes, *rec.manifest.tree_views)
        ]

    def tree_menu(self, key: str) -> list[ContextMenuEntry]:
        """The context menu entries of tree view ``key`` (``contributes.menus`` →
        ``"tree/<key>"`` of every contributing plugin, in load order; API 1.3.0)."""
        location = f"tree/{key}"
        return [
            e
            for rec in self.host.records.values()
            if rec.contributed and rec.manifest is not None
            for e in rec.manifest.context_menu(location)
        ]

    def restore_declared_panes(self, frame: MainFrame) -> None:
        """``frame``'s layout was just loaded: a plugin whose declared pane it shows starts,
        so the pane is back where it was (other panes come with their plugins anyway)."""
        if not frame:
            return
        for rec in list(self.host.records.values()):
            if rec.state != "inactive" or rec.manifest is None:
                continue
            for p in (*rec.manifest.panes, *rec.manifest.tree_views):
                key = f"{rec.name}.{p.id}"
                if frame.panes.absent_shown(f"plugin.{key}"):
                    self.host.activate(rec.name, f"on_pane:{key}")
                    break

    def extend_menu(self, spec: list[Any]) -> list[Any]:
        """``default_menu.jsonc`` spec plus the plugins' menu entries: appended (after a
        separator) to the top-level menu with that caption, or in a new menu before Help."""
        return merge_menu(spec, self.menu_contributions(), self.host.app.registry.resolve)
