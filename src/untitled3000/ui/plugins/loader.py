"""Reading plugins from disk for the host (``host.loader``): discovery of the built-in and
user plugins, reading and checking a manifest, importing a plugin's entry module (user
plugins as the package ``u3k_plugins.<name>``, built-ins as ``untitled3000.plugins.<name>``),
the background import check and dropping a stopped plugin's modules from ``sys.modules``.
Activation itself (the runtime, ``activate(ctx)``, error isolation) stays in the host."""

from __future__ import annotations

import contextlib
import importlib
import importlib.util
import logging
import sys
import types
from typing import TYPE_CHECKING, Any

from untitled3000.core.plugin_manifest import (
    ManifestError,
    check_compatible,
    entry_file,
    load_manifest,
)
from untitled3000.ui.plugins.records import USER_PACKAGE, PluginRecord

if TYPE_CHECKING:
    from untitled3000.ui.plugins.host import PluginHost

log = logging.getLogger("untitled3000.ui.plugins.host")  # the host's logger, as before


class PluginLoader:
    """Discovery, manifests and modules of the host's plugins."""

    def __init__(self, host: PluginHost) -> None:
        self.host = host
        self._lint_generation: dict[str, int] = {}  # plugin -> the newest API lint run

    # == discovery ===============================================================================
    def discover(self) -> list[PluginRecord]:
        host = self.host
        out: list[PluginRecord] = []
        builtin_names: set[str] = set()
        if host.builtin_dir.is_dir():
            for d in sorted(host.builtin_dir.iterdir()):
                if d.is_dir() and (d / "plugin.json").is_file():
                    builtin_names.add(d.name)
                    rec = PluginRecord(d.name, d, builtin=True)
                    if not host.store.is_enabled(d.name):
                        rec.state = "disabled"
                    else:
                        self.read_manifest(rec)
                    out.append(rec)
        for entry in host.store.user_plugins():
            rec = PluginRecord(entry.name, host.app.paths.plugins_dir / entry.name, builtin=False)
            if entry.name in builtin_names:
                rec.state, rec.error = "invalid", "a built-in plugin has the same name"
            elif not entry.enabled:
                rec.state = "disabled"
            else:
                self.read_manifest(rec)
            out.append(rec)
        return out

    def read_manifest(self, rec: PluginRecord) -> None:
        host = self.host
        rec.state, rec.error, rec.manifest, rec.env_spec = "inactive", "", None, None
        rec.waits_for_packs = False
        if not rec.path.is_dir():
            rec.state, rec.error = "invalid", f"folder not found: {rec.path}"
            return
        try:
            m = load_manifest(rec.path, builtin=rec.builtin)
        except ManifestError as e:
            rec.state, rec.error = "invalid", "; ".join(e.problems)
            host.log.write(rec.name, "error", f"invalid plugin.json: {rec.error}")
            return
        rec.manifest = m
        problems = []
        if m.name != rec.name:
            problems.append(f"plugin.json names it {m.name!r}, its folder is {rec.name!r}")
        why = check_compatible(m, host.editor_version)
        if why:
            problems.append(why)
        if m.settings and m.name in host.app.settings.layer("default").general:
            problems.append(f"its name {m.name!r} clashes with the editor's settings")
        if not m.data_only and entry_file(rec.path, m) is None:
            problems.append(f"entry module {m.entry_module!r} not found")
        problems += host.languages.check(rec)  # what needs wx (API 1.8.0)
        lacking = host.missing_packs(m.requires_packs)
        if lacking:
            rec.waits_for_packs = True
            problems.append(
                f"needs the language pack{'s' if len(lacking) > 1 else ''} "
                f"{', '.join(lacking)}: install and enable it, then enable this one"
            )
        for w in m.warnings:
            host.log.write(rec.name, "warning", f"plugin.json: {w}")
        if problems:
            rec.state, rec.error = "invalid", "; ".join(problems)
            host.log.write(rec.name, "error", rec.error)
            return
        rec.env_spec = host.envs.spec(rec)
        if host.envs.missing(rec):
            rec.state = "env_missing"
            rec.error = host.envs.errors.get(rec.name) or "its Python environment is missing"

    # == modules =================================================================================
    def import_entry(self, rec: PluginRecord) -> types.ModuleType:
        assert rec.manifest is not None
        importlib.invalidate_caches()
        if not rec.builtin:
            self._scan_imports(rec)
            self._lint_api(rec)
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

    def _scan_imports(self, rec: PluginRecord) -> None:
        """Warn (in the plugin's log) about imports outside the v1 API. Advisory, so the scan
        — reading and parsing every ``*.py`` of the folder, listing its environment — runs in
        the background and the warnings arrive a moment after the activation (W-26)."""
        from untitled3000.core.plugin_env import importable_names, requirement_modules
        from untitled3000.core.plugin_imports import scan_plugin  # ast: only when needed

        if rec.manifest is None:
            return
        host = self.host
        names = requirement_modules(rec.manifest.requires)
        sp = host.envs.environment(rec, None).site_packages
        backends = [b.package for b in rec.manifest.backends]
        path, name = rec.path, rec.name

        def work() -> list[Any]:
            own = set(names)
            if sp is not None:
                with contextlib.suppress(OSError):
                    own |= importable_names(p.name for p in sp.iterdir())
            return scan_plugin(path, own=own, skip=backends)

        def report(found: list[Any]) -> None:
            for f in found:
                host.log.write(
                    name,
                    "warning",
                    f"{f} — v1 plugins may import only the standard library and "
                    "untitled3000.api (this may break with a future editor version)",
                )

        def done(fut: Any) -> None:
            try:
                found = fut.result()
            except Exception:
                log.debug("import scan of %s failed", name, exc_info=True)
                return
            if found:
                host.app.dispatcher.post(lambda: report(found))

        host.app.runtime.run_blocking(work).add_done_callback(done)

    def _lint_api(self, rec: PluginRecord) -> None:
        """Read the plugin's code for retired Plugin API names (``core/plugin_api_lint.py``, a
        heuristic) in the background; the API warnings report shows them apart from the hits
        of the running code."""
        from untitled3000.core.plugin_api_lint import scan_plugin as lint_plugin

        if rec.manifest is None:
            return
        host = self.host
        path, name = rec.path, rec.name
        backends = [b.package for b in rec.manifest.backends]
        generation = self._lint_generation[name] = self._lint_generation.get(name, 0) + 1

        def apply(found: list[Any]) -> None:
            # a result of an older run, or of a plugin that was removed meanwhile, is dropped
            if host.records.get(name) is rec and self._lint_generation.get(name) == generation:
                host.api_warnings.set_static(name, found)

        def done(fut: Any) -> None:
            try:
                found = fut.result()
            except Exception:
                log.debug("API lint of %s failed", name, exc_info=True)
                return
            host.app.dispatcher.post(lambda: apply(found))

        host.app.runtime.run_blocking(lambda: lint_plugin(path, skip=backends)).add_done_callback(
            done
        )

    @staticmethod
    def purge_modules(rec: PluginRecord) -> None:
        prefix = rec.package
        for mod in [m for m in sys.modules if m == prefix or m.startswith(prefix + ".")]:
            if rec.builtin and mod == prefix:
                continue  # the built-in package itself is ordinary editor code
            del sys.modules[mod]
