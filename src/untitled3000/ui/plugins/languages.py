"""Language packs in the plugin host (API 1.8.0, ``docs/dev/language-packs.md``):
``host.languages``.

* :meth:`PluginLanguages.check` — the checks of a pack that need wx (``STC_LEX_*`` names),
  run when the manifest is read;
* :meth:`PluginLanguages.contribute` — registers a contributing plugin's languages, lexers,
  servers, debuggers and formatters (each a ``Disposable`` in the record's contributions,
  undone by ``uncontribute``), ranked by ``plugins.pack_order`` then by name;
* :meth:`PluginLanguages.settings_layer` — the ``lsp.servers`` / ``format.formatters``
  entries of the winning packs for the host's ``plugins`` settings layer (plus their
  machine keys);
* :meth:`PluginLanguages.after_change` — conflicts between packs become notes of the
  plugins (Plugins log, Manage Installed Plugins), and open tabs are detected again and
  restyled when the languages or lexers changed.
"""

from __future__ import annotations

import logging
import sys
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from untitled3000.core import bundled
from untitled3000.core.disposable import DisposableGroup
from untitled3000.core.language_packs import ToolPaths, ToolUnavailable, substitute_tool
from untitled3000.core.owned_registry import Rank
from untitled3000.core.pack_tools import (
    PACK_DEBUGGERS,
    PACK_FORMATTERS,
    PACK_SERVERS,
    PackDebugger,
    PackFormatter,
    PackServer,
    os_key,
)
from untitled3000.core.syntax import REGISTRY, detect_syntax, first_line_of, is_known
from untitled3000.ui.editor import lexers

if TYPE_CHECKING:
    from untitled3000.ui.plugins.host import PluginHost
    from untitled3000.ui.plugins.records import PluginRecord

log = logging.getLogger(__name__)

#: run-time placeholders of formatters, kept in their settings' commands
_FORMATTER_RUN_VARS = frozenset({"file", "fileDirname", "fileBasename", "workspaceFolder"})


class PluginLanguages:
    def __init__(self, host: PluginHost) -> None:
        self.host = host
        self._seen = (REGISTRY.generation, lexers.PACK_LEXERS.generation)
        self._noted: set[str] = set()  # conflict notes already logged

    # -- reading a manifest -----------------------------------------------------------------
    def check(self, rec: PluginRecord) -> list[str]:
        """Problems of the pack that need wx (an unknown ``STC_LEX_*``); warnings (unknown
        style constants) go to the Plugins log."""
        assert rec.manifest is not None
        problems: list[str] = []
        for c in rec.manifest.pack.lexers:
            _, bad, warnings = lexers.check_contribution(c)
            problems += bad
            for w in warnings:
                self.host.log.write(rec.name, "warning", f"plugin.json: {w}")
        return problems

    # -- registering ------------------------------------------------------------------------
    def rank(self, name: str) -> Rank:
        """``plugins.pack_order`` first (in that order), then by plugin name."""
        order = self.host.app.settings.get("plugins.pack_order") or []
        names = [n for n in order if isinstance(n, str)] if isinstance(order, list) else []
        return (names.index(name), name) if name in names else (len(names), name)

    def paths(self, rec: PluginRecord) -> ToolPaths:
        node = bundled.program("node")
        python = bundled.program("python")
        plugin_python = plugin_bin = None
        spec = rec.env_spec
        if spec is not None and spec.needed and spec.env == "plugin":
            info = self.host.envs.environment(rec, None)
            if info.ready and info.python is not None and info.bin_dir is not None:
                plugin_python, plugin_bin = str(info.python), str(info.bin_dir)
        return ToolPaths(
            node=node[0] if node else "node",
            python=python[0] if python else sys.executable,
            plugin_dir=str(rec.path),
            plugin_python=plugin_python,
            plugin_bin=plugin_bin,
        )

    def contribute(self, rec: PluginRecord, group: DisposableGroup) -> None:
        manifest = rec.manifest
        if manifest is None or manifest.pack.empty:
            return
        pack, rank = manifest.pack, self.rank(rec.name)
        for d in pack.languages:
            group.add(REGISTRY.register(d, rec.name, rank))
        for c in pack.lexers:
            ldef, _, _ = lexers.check_contribution(c)
            if ldef is not None:
                group.add(lexers.PACK_LEXERS.register(c.language, ldef, rec.name, rank))
        paths = self.paths(rec)
        for s in pack.servers:
            group.add(PACK_SERVERS.register(s.name, PackServer(rec.name, paths, s), rec.name, rank))
        for d in pack.debuggers:
            group.add(
                PACK_DEBUGGERS.register(d.type, PackDebugger(rec.name, paths, d), rec.name, rank)
            )
        for f in pack.formatters:
            group.add(
                PACK_FORMATTERS.register(f.name, PackFormatter(rec.name, paths, f), rec.name, rank)
            )

    # -- settings ---------------------------------------------------------------------------
    def settings_layer(self) -> tuple[dict[str, Any], dict[str, list[str]]]:
        """``(tree, machine keys by plugin)`` of the winning packs' servers and formatters."""
        tree: dict[str, Any] = {}
        machine: dict[str, list[str]] = {}
        here = os_key()
        servers: dict[str, Any] = {}
        for name, owned in PACK_SERVERS.snapshot().items():
            ps = owned.value
            s = ps.spec
            try:
                argv = substitute_tool(s.command, here, ps.paths)
            except ToolUnavailable as e:
                log.debug("pack server %s skipped: %s", name, e)
                continue
            servers[name] = {
                "command": list(argv),
                "languages": list(s.languages),
                "enabled": s.enabled,
                "disabled_features": list(s.disabled_features),
                "settings": dict(s.settings),
                "initialization_options": s.initialization_options,
                "env": dict(s.env),
            }
            for r in s.replaces:
                if r not in servers and PACK_SERVERS.get(r) is None:
                    servers[r] = {"enabled": False}
            # an untrusted project must not steer a pack's server (command / env: core keys)
            machine.setdefault(ps.plugin, []).extend(
                [f"lsp.servers.{name}.settings", f"lsp.servers.{name}.initialization_options"]
            )
        formatters: dict[str, Any] = {}
        for name, owned in PACK_FORMATTERS.snapshot().items():
            pf = owned.value
            f = pf.spec
            try:
                argv = substitute_tool(f.command, here, pf.paths, keep=_FORMATTER_RUN_VARS)
            except ToolUnavailable as e:
                log.debug("pack formatter %s skipped: %s", name, e)
                continue
            formatters[name] = {
                "command": list(argv),
                "languages": list(f.languages),
                "title": f.title,
                "mode": f.mode,
                "exit_codes": list(f.exit_codes),
                "cwd": f.cwd,
                "env": dict(f.env),
                "on_save": f.on_save,
                "order": f.order,
                "timeout_ms": f.timeout_ms,
                "enabled": f.enabled,
                "trusted_only": f.trusted_only,
            }
        if servers:
            tree["lsp"] = {"servers": servers}
        if formatters:
            tree["format"] = {"formatters": formatters}
        return tree, machine

    # -- before a pack's folder changes (R7) ------------------------------------------------
    @staticmethod
    def runs_processes(rec: PluginRecord) -> bool:
        """The plugin is a language pack that starts programs (servers, debuggers,
        formatters)."""
        pack = rec.manifest.pack if rec.manifest is not None else None
        return pack is not None and bool(pack.servers or pack.debuggers or pack.formatters)

    def quiesce(self, rec: PluginRecord, then: Callable[[], None], timeout: float = 5.0) -> None:
        """Call after ``rec``'s contributions were removed (its servers left the settings):
        wait — the GUI keeps running — until the pack's language servers (every project),
        debug sessions and formatter runs have ended, at most ``timeout`` seconds; stop what
        is left (formatter runs are cancelled at once; servers end by killing their process
        trees, a debug session is asked to stop; what still runs after ``timeout`` is named
        in the Plugins log); then ``then()`` touches the folder."""
        pack = rec.manifest.pack if rec.manifest is not None else None
        if pack is None or not self.runs_processes(rec):
            then()
            return
        app = self.host.app
        servers = {s.name for s in pack.servers}
        types = {d.type for d in pack.debuggers}
        waits = [p.manager.wait_stopped(servers, timeout) for p in app.lsp.projects.values()]

        def debugging() -> list[Any]:
            out = []
            for frame in list(app.windows):
                debug = getattr(frame, "debug", None)
                manager = debug.manager_if_started if debug is not None else None
                if frame and manager is not None and manager.types_running() & types:
                    out.append(frame)
            return out

        for frame in debugging():
            frame.debug.stop()
        self.host.formatters.cancel(rec.name)  # kills their process trees
        deadline = time.monotonic() + timeout

        def busy() -> list[str]:
            out = []
            if any(not f.done() for f in waits):
                out.append("language servers")
            if debugging():
                out.append("a debug session")
            if self.host.formatters.running.get(rec.name):
                out.append("a formatter")
            return out

        def poll() -> None:
            left = busy()
            if left and time.monotonic() < deadline:
                app.dispatcher.call_later(0.1, poll)
                return
            if left:
                self.host.log.write(
                    rec.name,
                    "warning",
                    f"still running after {timeout:g} s: {', '.join(left)}; the folder is "
                    "changed anyway",
                )
            then()

        poll()

    # -- after a change ---------------------------------------------------------------------
    def conflicts(self) -> list[tuple[str, str, str, str]]:
        """``(kind, key, winner, loser)`` of every registry."""
        out = [(c.kind, c.key, c.winner, c.loser) for c in REGISTRY.conflicts()]
        for reg in (lexers.PACK_LEXERS, PACK_SERVERS, PACK_DEBUGGERS, PACK_FORMATTERS):
            out += [(c.kind, c.key, c.winner, c.loser) for c in reg.conflicts()]
        return out

    def after_change(self) -> None:
        notes: dict[str, list[str]] = {}
        for kind, key, winner, loser in self.conflicts():
            text = f"{kind} {key!r}: {winner}'s is used, {loser}'s is skipped"
            notes.setdefault(winner, []).append(text)
            notes.setdefault(loser, []).append(text)
            if text not in self._noted and kind in (
                "language",
                "lexer",
                "server name",
                "debugger type",
                "formatter name",
            ):
                self._noted.add(text)
                self.host.log.write(loser, "warning", f"conflict: {text}")
        for rec in self.host.records.values():
            rec.notes = notes.get(rec.name, [])
        seen = (REGISTRY.generation, lexers.PACK_LEXERS.generation)
        if seen != self._seen:
            self._seen = seen
            self.redetect()

    def redetect(self) -> None:
        """Open tabs follow the new languages: a tab whose language came from detection
        (or whose language is gone) is detected again; every tab is restyled."""
        for frame in list(self.host.app.windows):
            if not frame:
                continue
            assoc = self.host.app.settings.get("files.associations") or {}
            for view in frame.all_views():
                b = view.buffer
                if b.path is not None and (not b.syntax_chosen or not is_known(b.syntax)):
                    first = view.GetLine(0) if view.GetLineCount() > 0 else ""
                    new = detect_syntax(b.path, assoc, first_line_of(first))
                    if new != b.syntax:
                        view.set_syntax(new, chosen=False)
                        continue
                frame.configure_view(view)
