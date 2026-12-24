"""The host's sink for retired Plugin API names (API 1.11.0; ``api/_deprecation.py``).

A hit is blamed on a plugin by the file of the call site (the longest plugin folder that
contains it). For a plugin it is a ``warning`` in the Plugins log (mirrored to the editor's log
file under ``untitled3000.plugins.<name>``) and an entry of ``host.api_warnings``; nothing
reaches the status bar, a notification or a dialog. A hit from an editor file (not a plugin)
goes to the editor log at ``debug``. A plugin declaring ``"api": 2`` is strict: its hits raise
at the call site (``strict_for``), where the plugin's ``guard`` logs them as errors.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import TYPE_CHECKING

from untitled3000.api._deprecation import STRICT_API_MAJOR, Hit, normalize_path
from untitled3000.core.plugin_api_warnings import ApiWarningSite

if TYPE_CHECKING:
    from untitled3000.ui.plugins.host import PluginHost

log = logging.getLogger(__name__)


def _norm(path: str | Path) -> str:
    return normalize_path(str(path))


class ApiDeprecationSink:
    def __init__(self, host: PluginHost) -> None:
        self.host = host
        self._owner: dict[str, tuple[str, str]] = {}  # file -> (plugin, path inside it)

    def invalidate(self) -> None:
        """The set of plugin folders changed (reload, uninstall): forget the cached owners."""
        self._owner.clear()

    def plugin_of(self, filename: str) -> tuple[str, str] | None:
        """``(plugin name, path inside its folder)`` for a file of a plugin, else None.
        Cached per file (only the files of plugins; ``invalidate`` empties it)."""
        cached = self._owner.get(filename)
        if cached is not None and cached[0] in self.host.records:
            return cached
        found = self._find(filename)
        if found is not None and len(self._owner) < 4096:
            self._owner[filename] = found
        return found

    def _find(self, filename: str) -> tuple[str, str] | None:
        target = _norm(filename)
        best: tuple[int, str, str] | None = None
        for rec in list(self.host.records.values()):
            root = _norm(rec.path)
            if target.startswith(root + os.sep) and (best is None or len(root) > best[0]):
                best = (len(root), rec.name, target[len(root) + 1 :].replace(os.sep, "/"))
        return None if best is None else (best[1], best[2])

    def strict_for(self, filename: str) -> bool:
        found = self.plugin_of(filename)
        if found is None:
            return False
        rec = self.host.records.get(found[0])
        return (
            rec is not None
            and rec.manifest is not None
            and (rec.manifest.api_major >= STRICT_API_MAJOR)
        )

    def __call__(self, hit: Hit) -> None:
        found = self.plugin_of(hit.filename)
        if found is None:
            log.debug("%s", hit.message())
            return
        plugin, inside = found
        where = f"{plugin}/{inside}:{hit.lineno}"
        self.host.log.write(plugin, "warning", hit.message(where))
        self.host.api_warnings.record(
            plugin, hit.dep, ApiWarningSite(f"{plugin}/{inside}", hit.lineno, hit.label)
        )
