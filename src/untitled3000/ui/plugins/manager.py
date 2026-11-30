"""Plugin manager, GUI side: runs :mod:`untitled3000.services.plugin_manager` on the async
runtime and applies the results on the GUI thread (record in ``plugins.json``, load /
unload through the :class:`~.host.PluginHost`, status bar, Plugins log).

Updates are **never silent**: a background check (after the start, then every
``plugins.check_interval_hours`` while the editor runs) ends in one status-bar notice
"N plugins have updates — click …"; the click opens the list of updates ``old → new`` with
each plugin's CHANGELOG (``plugins.show_updates``). Only the setting ``plugins.auto_update``
makes it install them right away, and the status bar still says so. Pinned plugins are
never checked.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Coroutine
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from untitled3000.core.async_bridge import run_async
from untitled3000.core.plugin_source import (
    DEFAULT_CHECK_INTERVAL_HOURS,
    check_due,
    is_newer_tag,
    short_tag,
)
from untitled3000.core.plugin_store import InstalledPlugin, RefKind
from untitled3000.services.plugin_manager import InstallResult, PluginManager, UpdateInfo

if TYPE_CHECKING:
    from untitled3000.core.async_bridge import Cancellable
    from untitled3000.ui.editor.view import EditorView
    from untitled3000.ui.main_frame import MainFrame
    from untitled3000.ui.plugins.host import PluginHost
    from untitled3000.ui.plugins.log import LogEntry

log = logging.getLogger(__name__)

MANAGER = "plugin-manager"  # "plugin" name of the manager's own Plugins log entries
LOG_TITLE = "Plugins Log"
TICK_S = 600.0  # the periodic update check looks this often whether a check is due
NOTICE_TIMEOUT_S = 300.0  # the clickable update notice stays this long (or until replaced)


class PluginManagerUI:
    def __init__(self, host: PluginHost) -> None:
        self.host = host
        self.app = host.app
        self.updates: dict[str, UpdateInfo] = {}
        self.busy: set[str] = set()  # plugin names (or URLs) with an operation running
        self._service: PluginManager | None = None
        self.last_check: float | None = None  # time.time() of the last update check
        self._notified: set[tuple[str, str]] = set()  # (name, latest) announced already
        self._ticker: Cancellable | None = None

    @property
    def service(self) -> PluginManager:
        if self._service is None:
            self._service = PluginManager(
                self.app.paths.plugins_dir,
                self.app.git.runner,
                editor_version=self.host.editor_version,
            )
        return self._service

    # -- helpers -------------------------------------------------------------------------
    def _frame(self) -> MainFrame | None:
        return self.app.active_window()

    def _status(self, text: str, timeout: float = 4.0) -> None:
        frame = self._frame()
        if frame is not None:
            frame.set_status_message(text, timeout=timeout)

    def _error(self, text: str) -> None:
        self.host.log.write(MANAGER, "error", text)
        frame = self._frame()
        if frame is not None:
            frame.show_error(text)

    def _run[T](
        self,
        key: str,
        coro: Coroutine[Any, Any, T],
        on_done: Callable[[T], None],
        what: str,
    ) -> bool:
        if key in self.busy:
            coro.close()
            self._status(f"{what}: already running for {key}")
            return False
        self.busy.add(key)

        def done(result: T) -> None:
            self.busy.discard(key)
            try:
                on_done(result)
            except Exception as e:
                log.exception("%s: applying the result failed", what)
                self._error(f"{what} failed: {e}")

        def failed(exc: BaseException) -> None:
            self.busy.discard(key)
            self._error(f"{what} failed: {exc}")

        run_async(self.app.runtime, self.app.dispatcher, coro, on_done=done, on_error=failed)
        return True

    # -- install -------------------------------------------------------------------------
    def install(
        self,
        url: str,
        *,
        ref: str | None = None,
        kind: RefKind | None = None,
        subdir: str = "",
        tag_prefix: str | None = None,
        then: Callable[[InstallResult], None] | None = None,
    ) -> bool:
        where = f"{url}#{subdir}" if subdir else url
        self._status(f"Installing a plugin from {where}…", timeout=0)

        def done(result: InstallResult) -> None:
            rec = self.host.add_user_plugin(result.entry)
            for w in result.warnings:
                self.host.log.write(result.entry.name, "warning", w)
            e = result.entry
            pinned = f"{e.ref_kind} {short_tag(e.ref, e.tag_prefix)}" if e.ref else "zip"
            note = " — warnings in Plugins: Show Log" if result.warnings else ""
            if rec.state in ("inactive", "active"):
                self._status(f"Installed {rec.title} {rec.version} ({pinned}){note}", timeout=8)
            else:
                self._error(f"Installed {rec.title}, but it cannot run: {rec.error}")
            if then is not None:
                then(result)

        coro = self.service.install(url, ref=ref, kind=kind, subdir=subdir, tag_prefix=tag_prefix)
        return self._run(where, coro, done, "Plugin install")

    # -- update ----------------------------------------------------------------------------
    def update(self, names: list[str], *, then: Callable[[], None] | None = None) -> None:
        """Update ``names`` to the version the last check found (else the newest tag / the
        branch's tip). Updating a pinned plugin by hand unpins it."""
        pending = set(names)

        def one_done(name: str) -> None:
            pending.discard(name)
            if not pending and then is not None:
                then()

        started = False
        for name in names:
            entry = self.host.store.get(name)
            if entry is None or not entry.repo_url:
                pending.discard(name)
                self._error(f"{name} has no source URL to update from")
                continue
            info = self.updates.get(name)
            to_ref = info.latest if info is not None and info.kind == "tag" else None
            if self._move(entry, to_ref, None, pinned=False, then=one_done):
                started = True
            else:
                pending.discard(name)
        if not started and then is not None:
            then()

    def update_all(self, *, then: Callable[[], None] | None = None) -> None:
        """Update every plugin with a known update; none known → check first, then update
        what was found (pinned plugins are never part of it)."""
        if self.updates:
            self.update(sorted(self.updates), then=then)
        else:
            self.check_updates(install=True, then=then)

    def set_version(
        self, name: str, tag: str, *, newest: str | None, then: Callable[[], None] | None = None
    ) -> bool:
        """Install ``tag`` of plugin ``name`` (update or downgrade). Any version but the
        ``newest`` pins the plugin there (no update notices); the newest unpins it."""
        entry = self.host.store.get(name)
        if entry is None or not entry.repo_url:
            self._error(f"{name} has no source URL to choose a version from")
            return False
        pinned = newest is None or tag != newest

        def done(_: str) -> None:
            if then is not None:
                then()

        return self._move(entry, tag, "tag", pinned=pinned, then=done)

    def _move(
        self,
        entry: InstalledPlugin,
        to_ref: str | None,
        kind: RefKind | None,
        *,
        pinned: bool | None,
        then: Callable[[str], None] | None,
    ) -> bool:
        name = entry.name

        def done(result: InstallResult) -> None:
            self.updates.pop(name, None)
            rec = self.host.add_user_plugin(result.entry)
            for w in result.warnings:
                self.host.log.write(name, "warning", w)
            new = result.entry
            self.host.log.write(name, "info", f"installed {entry.ref or '?'} → {new.ref}")
            shown = short_tag(new.ref, new.tag_prefix) if new.ref else rec.version
            pin = " (pinned)" if new.pinned else ""
            older = new.ref_kind == "tag" and is_newer_tag(entry.ref, new.ref, new.tag_prefix)
            verb = "Downgraded" if older else "Updated"
            self._status(f"{verb} {rec.title} to {shown}{pin}", 8)
            if then is not None:
                then(name)

        coro = self.service.update(entry, to_ref, kind=kind, pinned=pinned)
        return self._run(name, coro, done, f"Update of {name}")

    def versions(self, name: str, then: Callable[[list[str]], None]) -> bool:
        """The version tags of plugin ``name`` (newest first) to ``then`` (GUI thread)."""
        entry = self.host.store.get(name)
        if entry is None or not entry.repo_url:
            self._error(f"{name} has no source URL to choose a version from")
            return False
        self._status(f"Reading the versions of {name}…", timeout=0)

        def done(tags: list[str]) -> None:
            self._status("")
            then(tags)

        return self._run(name, self.service.versions(entry), done, f"Versions of {name}")

    def pin(self, name: str, pinned: bool) -> InstalledPlugin | None:
        """Hold ``name`` at its version (no update notices, skipped by Update all and
        ``plugins.auto_update``) or release it."""
        entry = self.host.store.get(name)
        if entry is None or entry.builtin:
            self._error(f"{name}: not an installed plugin")
            return None
        entry = replace(entry, pinned=pinned)
        self.host.store.put(entry)
        self.host.store.save()
        if pinned:
            self.updates.pop(name, None)
        return entry

    # -- update check ------------------------------------------------------------------------
    def check_updates(
        self,
        *,
        quiet: bool = False,
        install: bool = False,
        then: Callable[[], None] | None = None,
    ) -> None:
        """Ask the plugins' repositories for updates (pinned plugins are skipped). Found
        updates are offered with one status-bar notice; installed right away with
        ``install`` (Update all) or the setting ``plugins.auto_update``."""
        entries = [p for p in self.host.store.user_plugins() if p.repo_url and not p.pinned]
        if not entries:
            if not quiet:
                self._status("No plugins to check (installed from a URL and not pinned)")
            if then is not None:
                then()
            return
        if not quiet:
            self._status("Checking plugins for updates…", timeout=0)
        self.last_check = time.time()

        def done(result: tuple[list[UpdateInfo], list[tuple[str, str]]]) -> None:
            updates, errors = result
            self.updates = {u.name: u for u in updates}
            for name, err in errors:
                self.host.log.write(name, "warning", f"update check failed: {err}")
            for u in updates:
                self.host.log.write(u.name, "info", f"update available: {u.current} → {u.latest}")
            if updates and (install or bool(self.app.settings.get("plugins.auto_update", False))):
                names = ", ".join(f"{u.name} {_short_latest(u)}" for u in updates)
                self._status(f"Updating plugins: {names}…", timeout=0)
                self.update([u.name for u in updates], then=then)
                return
            if updates:
                self.notify_updates(force=not quiet)
            elif not quiet:
                failed = f" ({len(errors)} could not be checked)" if errors else ""
                self._status(f"All plugins are up to date{failed}")
            if then is not None:
                then()

        self._run("<check>", self.service.check_all(entries), done, "Plugin update check")

    def notify_updates(self, *, force: bool = True) -> None:
        """The one notice "N plugins have updates — click to see them"; clicking it opens
        the list of updates (``plugins.show_updates``). Without ``force`` (background
        checks) only when the check found something not announced before."""
        n = len(self.updates)
        if not n:
            return
        found = {(u.name, u.latest) for u in self.updates.values()}
        if not force and found <= self._notified:
            return
        frame = self._frame()
        if frame is None:
            return
        self._notified |= found
        what = "1 plugin has an update" if n == 1 else f"{n} plugins have updates"
        frame.set_status_action(
            f"{what} — click here to see what changed and update",
            lambda: frame.run_command("plugins.show_updates", None, "menu"),
            timeout=NOTICE_TIMEOUT_S,
        )

    # -- periodic check ----------------------------------------------------------------------
    def start_periodic(self) -> None:
        """Check for updates every ``plugins.check_interval_hours`` while the editor runs
        (a timer looks every :data:`TICK_S` seconds whether a check is due; the check itself
        runs on the async runtime)."""
        self.stop_periodic()
        self._ticker = self.app.dispatcher.call_later(TICK_S, self._on_tick)

    def stop_periodic(self) -> None:
        if self._ticker is not None:
            self._ticker.cancel()
            self._ticker = None

    def _on_tick(self) -> None:
        self.tick()

    def tick(self, now: float | None = None) -> bool:
        """One look of the periodic check (and the next one scheduled); True when a check
        was started."""
        if self._ticker is not None:
            self._ticker = self.app.dispatcher.call_later(TICK_S, self._on_tick)
        settings = self.app.settings
        if not bool(settings.get("plugins.check_updates", True)) or "<check>" in self.busy:
            return False
        if not any(p.repo_url and not p.pinned for p in self.host.store.user_plugins()):
            return False
        interval = settings.get("plugins.check_interval_hours", DEFAULT_CHECK_INTERVAL_HOURS)
        if not check_due(self.last_check, time.time() if now is None else now, interval):
            return False
        self.check_updates(quiet=True)
        return True

    # -- uninstall ---------------------------------------------------------------------------
    def uninstall(self, name: str, *, then: Callable[[], None] | None = None) -> bool:
        rec = self.host.records.get(name)
        if rec is None or rec.builtin:
            self._error(f"{name}: not a user plugin")
            return False
        self.host._unload(rec)  # deactivate first: nothing of it runs while it is deleted
        self.host._rebuild_layers()
        from untitled3000.core import fileops

        path = rec.path
        to_trash = fileops.move_to_trash if fileops.has_recycle_bin(path) else None

        def done(_: None) -> None:
            self.updates.pop(name, None)
            self.host.remove_user_plugin(name)
            where = "to the Recycle Bin" if to_trash else "deleted"
            self._status(f"Uninstalled {rec.title} (folder {where})")
            if then is not None:
                then()

        ok = self._run(
            name, self.service.remove(name, to_trash=to_trash), done, f"Uninstall of {name}"
        )
        return ok

    # -- the Plugins log tab -----------------------------------------------------------------
    def show_log(self, frame: MainFrame) -> EditorView:
        for v in frame.views():
            if getattr(v, "is_plugins_log", False):
                _set_log_text(v, self.host.log.text())
                frame.focus_view(v)
                return v
        view = frame.new_file()
        view.is_plugins_log = True  # type: ignore[attr-defined]
        view.buffer.title = LOG_TITLE
        _set_log_text(view, self.host.log.text())
        frame._update_tab(view)
        listeners = self.host.log.listeners

        def follow(entry: LogEntry) -> None:
            if not view:
                if follow in listeners:
                    listeners.remove(follow)
                return
            _append_log(view, entry.format() + "\n")

        listeners.append(follow)
        return view


def _short_latest(u: UpdateInfo) -> str:
    return short_tag(u.latest, u.tag_prefix) if u.kind == "tag" else u.latest


def _set_log_text(view: EditorView, text: str) -> None:
    view.SetReadOnly(False)
    view.SetText(text or "(nothing logged yet)\n")
    view.EmptyUndoBuffer()
    view.SetSavePoint()
    view.SetReadOnly(True)
    view.GotoPos(view.GetLength())


def _append_log(view: EditorView, text: str) -> None:
    if view.GetText() == "(nothing logged yet)\n":
        _set_log_text(view, text)
        return
    view.SetReadOnly(False)
    view.AppendText(text)
    view.EmptyUndoBuffer()
    view.SetSavePoint()
    view.SetReadOnly(True)
