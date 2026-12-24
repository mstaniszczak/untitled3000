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
        self.listeners: list[Callable[[str], None]] = []  # called with the plugin's name

    def record(self, plugin: str, dep: Deprecation, site: ApiWarningSite) -> None:
        with self._lock:
            entry = self._by_plugin.setdefault(plugin, {}).setdefault(dep.id, ApiWarningEntry(dep))
            if len(entry.sites) < MAX_SITES and site not in entry.sites:
                entry.sites.append(site)
        for fn in list(self.listeners):
            fn(plugin)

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
            else:
                self._by_plugin.pop(plugin, None)
        for fn in list(self.listeners):
            fn(plugin or "")

    def text(self, plugins: list[str] | None = None) -> str:
        """The report of *Plugins: Show API Warnings*: per plugin, per deprecation, the call
        sites, what to use instead, when it goes and where the guide is."""
        names = plugins if plugins is not None else self.plugins()
        names = [n for n in names if self.count(n)]
        if not names:
            return "No plugin used a deprecated Plugin API name in this session.\n"
        lines: list[str] = []
        for name in names:
            lines += [name, "=" * len(name)]
            for e in self.entries(name):
                d = e.dep
                lines += [
                    f"{d.label}: deprecated since {d.since}, removed in {d.removed_in}",
                    f"  use: {d.replacement}",
                    *(f"  at {s.where}:{s.line}" for s in e.sites),
                    f"  guide: {GUIDE}#{d.guide}",
                    "",
                ]
        return "\n".join(lines)
