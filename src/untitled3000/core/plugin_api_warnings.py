"""What the plugins did that the Plugin API is retiring (API 1.11.0): the session's hits, per
plugin, per deprecation, per call site.

The editor's sink (``ui/plugins/api_warnings.py``) records every hit here (once per call site:
``api/_deprecation.py`` dedups before it asks the sink). The plugin manager shows
:meth:`PluginApiWarnings.count` as one line; *Plugins: Show API Warnings* shows :meth:`text`.
Kept in memory only: the hits restart with the editor. Pure logic, no ``wx``; any thread may
record, the listeners run on the thread that recorded.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass, field

from untitled3000.api._deprecation import Deprecation
from untitled3000.core.plugin_api_lint import HEURISTIC_NOTE, LintHit

GUIDE = "docs/dev/plugin-api-2.md"
MAX_SITES = 200  # per plugin and deprecation; a loop cannot grow the list without bound


@dataclass(frozen=True, slots=True)
class ApiWarningSite:
    """Where a plugin used a retired name: ``where`` is ``<plugin>/<file>`` as the plugin
    folder sees it (``vim/main.py``)."""

    where: str
    line: int
    label: str  # as written there: "PluginContext.host", "Window.open_file(then=)"


@dataclass(slots=True)
class ApiWarningEntry:
    """One deprecation a plugin used, with its call sites (oldest first)."""

    dep: Deprecation
    sites: list[ApiWarningSite] = field(default_factory=list[ApiWarningSite])


class PluginApiWarnings:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._by_plugin: dict[str, dict[str, ApiWarningEntry]] = {}
        self._static: dict[str, dict[str, ApiWarningEntry]] = {}  # found by reading the code
        self.listeners: list[Callable[[str], None]] = []  # called with the plugin's name

    def record(self, plugin: str, dep: Deprecation, site: ApiWarningSite) -> None:
        with self._lock:
            entry = self._by_plugin.setdefault(plugin, {}).setdefault(dep.id, ApiWarningEntry(dep))
            if len(entry.sites) < MAX_SITES and site not in entry.sites:
                entry.sites.append(site)
        for fn in list(self.listeners):
            fn(plugin)

    def set_static(self, plugin: str, hits: list[LintHit]) -> None:
        """Replace what reading the plugin's code found (``core/plugin_api_lint.py``; a
        heuristic, kept apart from the runtime hits). A hit at a place the runtime already
        reported is not repeated in :meth:`text`."""
        entries: dict[str, ApiWarningEntry] = {}
        for h in hits:
            entry = entries.setdefault(h.dep.id, ApiWarningEntry(h.dep))
            site = ApiWarningSite(f"{plugin}/{h.file}", h.line, h.label)
            if len(entry.sites) < MAX_SITES and site not in entry.sites:
                entry.sites.append(site)
        with self._lock:
            if not entries and plugin not in self._static:
                return
            if entries:
                self._static[plugin] = entries
            else:
                del self._static[plugin]
        for fn in list(self.listeners):
            fn(plugin)

    def static_entries(self, plugin: str) -> list[ApiWarningEntry]:
        """What reading the code found for the plugin, minus the places already reported at
        runtime."""
        with self._lock:
            seen = {
                (e.dep.id, s.where, s.line)
                for e in self._by_plugin.get(plugin, {}).values()
                for s in e.sites
            }
            out: list[ApiWarningEntry] = []
            for e in self._static.get(plugin, {}).values():
                sites = [s for s in e.sites if (e.dep.id, s.where, s.line) not in seen]
                if sites:
                    out.append(ApiWarningEntry(e.dep, sites))
            return out

    def plugins(self) -> list[str]:
        """The plugins with at least one hit, by name."""
        with self._lock:
            return sorted(self._by_plugin)

    def count(self, plugin: str) -> int:
        """How many different deprecated names the plugin used (the manager's line)."""
        with self._lock:
            return len(self._by_plugin.get(plugin, ()))

    def entries(self, plugin: str) -> list[ApiWarningEntry]:
        """A snapshot of the plugin's entries, in the order they first happened."""
        with self._lock:
            return [
                ApiWarningEntry(e.dep, list(e.sites))
                for e in self._by_plugin.get(plugin, {}).values()
            ]

    def clear(self, plugin: str | None = None) -> None:
        """Forget one plugin's hits (it was reloaded), or all of them."""
        with self._lock:
            if plugin is None:
                self._by_plugin.clear()
                self._static.clear()
            else:
                self._by_plugin.pop(plugin, None)
                self._static.pop(plugin, None)
        for fn in list(self.listeners):
            fn(plugin or "")

    def text(self, plugins: list[str] | None = None) -> str:
        """The report of *Plugins: Show API Warnings*: per plugin, per deprecation, the call
        sites, what to use instead, when it goes and where the guide is; then, apart, what
        reading the code found."""
        with self._lock:
            known = set(self._by_plugin) | set(self._static)
        names = sorted(known) if plugins is None else [n for n in plugins if n in known]
        sections = [(n, self.entries(n), self.static_entries(n)) for n in names]
        sections = [t for t in sections if t[1] or t[2]]
        if not sections:
            return "No plugin used a deprecated Plugin API name in this session.\n"
        lines: list[str] = []
        for name, runtime, static in sections:
            lines += [name, "=" * len(name)]
            for e in runtime:
                lines += self._entry_lines(e)
            if static:
                lines += [f"-- {HEURISTIC_NOTE} --", ""]
                for e in static:
                    lines += self._entry_lines(e)
        return "\n".join(lines)

    @staticmethod
    def _entry_lines(e: ApiWarningEntry) -> list[str]:
        d = e.dep
        return [
            f"{d.label}: deprecated since {d.since}, removed in {d.removed_in}",
            f"  use: {d.replacement}",
            *(f"  at {s.where}:{s.line}" for s in e.sites),
            f"  guide: {GUIDE}#{d.guide}",
            "",
        ]
