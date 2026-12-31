"""Plugin manager, GUI side: runs :mod:`untitled3000.services.plugin_manager` on the async
runtime and applies the results on the GUI thread (record in ``plugins.json``, load /
unload through the :class:`~.host.PluginHost`, status bar, Plugins log).

Updates are **never silent**: a background check (after the start, then every
``plugins.check_interval_hours`` while the editor runs) ends in one status-bar notice
"N plugins have updates — click …"; the click opens the list of updates ``old → new`` with
each plugin's CHANGELOG (``plugins.show_updates``). Only the setting ``plugins.auto_update``
makes it install them right away, and the status bar still says so. Pinned plugins are
never checked.

After an install or an update the plugin's Python environment is created / synced
(``ui/plugins/envs.py``); an uninstall removes it. **Restore**: after startup the plugins
``plugins.json`` lists but whose folder is missing (a new machine, a copied configuration)
are installed again at their recorded version, with their environments, in the background,
ending in one summary notice.

**Changed code is asked about**: installing a recorded tag again (restore, choosing the
installed version) compares the code with the recorded commit / tree hash; when the tag was
moved or the archive replaced (:class:`~untitled3000.services.plugin_manager.CodeChanged`)
nothing is installed until the user accepts ``old → new`` in a dialog.

**Permissions are asked about** (API 1.6.0, ``core/plugin_permissions.py``): a plugin whose
``plugin.json`` asks for a permission the user has not accepted for it
(:class:`~untitled3000.services.plugin_manager.PermissionsNeeded`) is installed — or updated
— only after the user accepted it in a dialog (:meth:`PluginManagerUI.ask_permissions`); the
install is then made again with exactly the code that was looked at (a tag's commit / tree
hash), and ``plugins.json`` records the accepted permissions. Also with
``plugins.auto_update``: an update that adds a permission waits for the answer.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable, Coroutine
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

import wx.stc as stc

from untitled3000.core.async_bridge import run_async
from untitled3000.core.plugin_source import (
    DEFAULT_CHECK_INTERVAL_HOURS,
    check_due,
    is_newer_tag,
    short_tag,
)
from untitled3000.core.plugin_store import InstalledPlugin, RefKind
from untitled3000.core.textpos import Pos
from untitled3000.services.plugin_manager import (
    CodeChanged,
    InstallResult,
    PermissionsNeeded,
    PluginManager,
    UpdateInfo,
    recorded,
    short_digest,
)

if TYPE_CHECKING:
    from untitled3000.core.async_bridge import Cancellable
    from untitled3000.ui.editor.view import EditorView
    from untitled3000.ui.main_frame import MainFrame
    from untitled3000.ui.plugins.host import PluginHost
    from untitled3000.ui.plugins.log import LogEntry

log = logging.getLogger(__name__)

MANAGER = "plugin-manager"  # "plugin" name of the manager's own Plugins log entries
LOG_TITLE = "Plugins Log"
API_WARNINGS_TITLE = "Plugin API Warnings"
_SITE_ROW = re.compile(r"\s+at (?P<plugin>[^/\s]+)/(?P<inside>.+):(?P<line>\d+)$")
TICK_S = 600.0  # the periodic update check looks this often whether a check is due
NOTICE_TIMEOUT_S = 300.0  # the clickable update notice stays this long (or until replaced)


NEEDS_PERMISSION = "needs the permission"  # prefix of a restore failure to grant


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
        on_error: Callable[[BaseException], bool] | None = None,
    ) -> bool:
        """Run ``coro`` on the runtime (one operation per ``key``); ``on_done`` on the GUI
        thread. ``on_error`` may handle a failure (True) instead of the error message."""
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
            if on_error is not None:
                try:
                    if on_error(exc):
                        return
                except Exception:
                    log.exception("%s: handling the failure failed", what)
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
        permissions: tuple[str, ...] = (),
        expect: tuple[str, str] | None = None,
        on_fail: Callable[[], None] | None = None,
    ) -> bool:
        """Install; ``then`` runs after it succeeded, ``on_fail`` when it did not (an error,
        or a permission the user refused)."""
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
            elif rec.state == "env_missing":
                self._status(
                    f"Installed {rec.title} {rec.version} ({pinned}) — creating its Python "
                    f"environment…{note}",
                    timeout=0,
                )
            else:
                self._error(f"Installed {rec.title}, but it cannot run: {rec.error}")
            self.host.envs.ensure(rec.name)
            self.host.pack_offers.after_install(rec)  # its required / recommended packs
            if then is not None:
                then(result)

        def asked(exc: BaseException) -> bool:
            if not isinstance(exc, PermissionsNeeded):
                if on_fail is not None:
                    on_fail()
                return False
            if self.ask_permissions(exc):
                self.install(
                    url,
                    ref=ref,
                    kind=kind,
                    subdir=subdir,
                    tag_prefix=tag_prefix,
                    then=then,
                    permissions=(*permissions, *exc.permissions),
                    expect=exc.expect,
                    on_fail=on_fail,
                )
            else:
                self._status(f"Install of {exc.name} cancelled: its permission was not given", 8)
                if on_fail is not None:
                    on_fail()
            return True

        coro = self.service.install(
            url,
            ref=ref,
            kind=kind,
            subdir=subdir,
            tag_prefix=tag_prefix,
            expect=expect,
            permissions=permissions,
        )
        return self._run(where, coro, done, "Plugin install", on_error=asked)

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
        expect: tuple[str, str] | None = None,
        permissions: tuple[str, ...] | None = None,
        restore: Callable[[], None] | None = None,
    ) -> bool:
        """``restore``: turns the old version of a language pack back on (it was turned off
        for the update); called when the update does not happen, also after a retry."""
        name = entry.name
        retried = False

        def changed(exc: BaseException) -> bool:
            nonlocal retried
            if isinstance(exc, PermissionsNeeded):
                if self.ask_permissions(exc, update_from=entry.version or "?"):
                    had = entry.permissions if permissions is None else permissions
                    retried = True
                    self._move(
                        entry,
                        to_ref,
                        kind,
                        pinned=pinned,
                        then=then,
                        expect=exc.expect or expect,
                        permissions=(*had, *exc.permissions),
                        restore=restore,
                    )
                else:
                    self._status(f"Update of {name} cancelled: its new permission was not given", 8)
                return True
            if not isinstance(exc, CodeChanged):
                return False
            if self.ask_code_changed(name, exc):
                accepted = (exc.ref, exc.new)
                retried = True
                self._move(
                    entry,
                    to_ref,
                    kind,
                    pinned=pinned,
                    then=then,
                    expect=accepted,
                    permissions=permissions,
                    restore=restore,
                )
            else:
                self._status(f"Update of {name} cancelled: its code changed", 8)
            return True

        def done(result: InstallResult) -> None:
            self.updates.pop(name, None)
            rec = self.host.add_user_plugin(result.entry)
            for w in result.warnings:
                self.host.log.write(name, "warning", w)
            new = result.entry
            self.host.log.write(name, "info", f"installed {_ref_code(entry)} → {_ref_code(new)}")
            shown = short_tag(new.ref, new.tag_prefix) if new.ref else rec.version
            pin = " (pinned)" if new.pinned else ""
            older = new.ref_kind == "tag" and is_newer_tag(entry.ref, new.ref, new.tag_prefix)
            verb = "Downgraded" if older else "Updated"
            self._status(f"{verb} {rec.title} to {shown}{pin}", 8)
            self.host.envs.ensure(name)  # re-synced only when requires / the lock changed
            if then is not None:
                then(name)

        def changed_or_restore(exc: BaseException) -> bool:
            handled = changed(exc)
            if not retried and restore is not None:
                restore()
            return handled

        coro = self.service.update(
            entry, to_ref, kind=kind, pinned=pinned, expect=expect, permissions=permissions
        )
        rec = self.host.records.get(name)
        if rec is None or not rec.contributed or not self.host.languages.runs_processes(rec):
            ok = self._run(name, coro, done, f"Update of {name}", on_error=changed_or_restore)
            if not ok and restore is not None:
                restore()
            return ok
        if name in self.busy:
            coro.close()
            self._status(f"Update of {name}: already running for {name}")
            return False
        # a language pack whose programs run from its folder: off while the folder is
        # swapped — its servers / debug sessions / formatter runs end first; the old
        # version comes back when the update does not happen
        self.host._unload(rec)
        self.host.contributions.rebuild_layers()

        def restore_old() -> None:
            if self.host.records.get(name) is rec and not rec.contributed:
                current = self.host.store.get(name)
                if current is not None and current.enabled:
                    self.host._load(rec)

        restore = restore_old

        def go() -> None:
            self.busy.discard(name)
            if not self._run(name, coro, done, f"Update of {name}", on_error=changed_or_restore):
                restore()

        self.busy.add(name)
        self.host.languages.quiesce(rec, go)
        return True

    def ask_code_changed(self, name: str, exc: CodeChanged) -> bool:
        """Ask whether to install the changed code of plugin ``name`` (GUI thread); the
        answer is logged. No window: no."""
        self.host.log.write(name, "warning", str(exc))
        frame = self._frame()
        if frame is None:
            return False
        from untitled3000.ui import dialogs

        what = f"Its tag {exc.ref}" if exc.ref else "Its archive"
        ok = dialogs.confirm(
            frame,
            f"The plugin {name} has changed since it was installed.\n\n"
            f"{what} now holds different code:\n"
            f"    installed: {short_digest(exc.old)}\n"
            f"    now:       {short_digest(exc.new)}\n\n"
            "The author may have re-released the version — or someone else changed it. "
            "Plugins run with the editor's full rights, and installing also installs the "
            "Python packages the plugin lists.\n\nInstall the changed code?",
            action="Install",
        )
        self.host.log.write(name, "info", "changed code accepted" if ok else "changed code refused")
        return ok

    def ask_permissions(self, exc: PermissionsNeeded, *, update_from: str | None = None) -> bool:
        """Ask whether plugin ``exc.name`` may have the permissions it asks for, before it is
        installed (``update_from`` None) or updated from ``update_from`` (GUI thread); the
        answer is logged. No window: no."""
        from untitled3000.core.plugin_permissions import consent_text

        perms = ", ".join(exc.permissions)
        self.host.log.write(exc.name, "warning", f"{exc.version} asks for the permission {perms}")
        frame = self._frame()
        if frame is None:
            return False
        from untitled3000.ui import dialogs

        rec = self.host.records.get(exc.name)
        title = rec.title if rec is not None else exc.name
        ok = dialogs.confirm(
            frame,
            consent_text(title, exc.version, exc.permissions, update_from=update_from),
            action="Update" if update_from is not None else "Install",
        )
        verdict = "accepted" if ok else "refused"
        self.host.log.write(exc.name, "info", f"permission {perms} {verdict}")
        return ok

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
        if name in self.busy:
            self._status(f"Uninstall of {name}: another operation is running for it")
            return False
        self.host.envs.cancel(name)
        self.host._unload(rec)  # deactivate first: nothing of it runs while it is deleted
        rec.state, rec.error = "disabled", "being uninstalled"  # never activated meanwhile
        self.host.contributions.rebuild_layers()
        from untitled3000.core import fileops

        path = rec.path
        to_trash = fileops.move_to_trash if fileops.has_recycle_bin(path) else None

        def done(_: None) -> None:
            self.updates.pop(name, None)
            self.host.remove_user_plugin(name)
            self.host.envs.remove(name)  # its environments are a cache
            where = "to the Recycle Bin" if to_trash else "deleted"
            self._status(f"Uninstalled {rec.title} (folder {where})")
            if then is not None:
                then()

        def failed(exc: BaseException) -> bool:
            # the folder may be half deleted: read it again (a broken rest shows as invalid)
            entry = self.host.store.get(name)
            if self.host.records.get(name) is rec:
                rec.error = ""
                if entry is not None and entry.enabled:
                    self.host._load(rec)
            self._error(f"Uninstall of {name} failed: {exc}")
            return True

        def remove() -> None:
            self.busy.discard(name)
            self._run(
                name,
                self.service.remove(name, to_trash=to_trash),
                done,
                f"Uninstall of {name}",
                on_error=failed,
            )

        # a language pack's servers / debug sessions / formatter runs end first
        self.busy.add(name)
        self.host.languages.quiesce(rec, remove)
        return True

    # -- restore -------------------------------------------------------------------------------
    def missing_on_disk(self) -> list[InstalledPlugin]:
        """Plugins ``plugins.json`` lists with a source URL whose folder does not exist."""
        root = self.app.paths.plugins_dir
        return [
            e
            for e in self.host.store.user_plugins()
            if e.repo_url and e.source != "local" and not (root / e.name).is_dir()
        ]

    def restore_missing(self, *, then: Callable[[int, list[str]], None] | None = None) -> bool:
        """Install the plugins ``plugins.json`` lists but whose folder is missing — at their
        recorded tag / branch (pinned and disabled ones too, keeping those flags), one after
        the other in the background, each with its Python environment; one summary notice
        at the end. ``then(restored, failed names)`` on the GUI thread."""
        entries = self.missing_on_disk()
        if not entries:
            return False
        n = len(entries)
        self.host.log.write(
            MANAGER, "info", f"restoring {n} plugin(s): {', '.join(e.name for e in entries)}"
        )
        self._status(f"Restoring {n} plugin{'s' if n != 1 else ''} listed in plugins.json…", 0)
        dispatcher = self.app.dispatcher
        service = self.service

        def progress(i: int, e: InstalledPlugin) -> None:
            self._status(f"Restoring plugins ({i}/{n}): {e.name} {e.ref or ''}…", 0)

        async def work() -> list[tuple[InstalledPlugin, InstallResult | str | CodeChanged]]:
            out: list[tuple[InstalledPlugin, InstallResult | str | CodeChanged]] = []
            for i, e in enumerate(entries, 1):
                dispatcher.post(lambda i=i, e=e: progress(i, e))
                try:
                    result = await service.install(
                        e.repo_url,
                        ref=e.ref or None,
                        kind=e.ref_kind or None,
                        subdir=e.subdir,
                        tag_prefix=e.tag_prefix,
                        expected_name=e.name,
                        expect=recorded(e),
                        permissions=e.permissions,
                    )
                except CodeChanged as exc:
                    out.append((e, exc))
                except PermissionsNeeded as exc:
                    out.append((e, f"{NEEDS_PERMISSION} {', '.join(exc.permissions)}: {exc}"))
                except Exception as exc:
                    out.append((e, str(exc) or type(exc).__name__))
                else:
                    out.append((e, result))
            return out

        def done(results: list[tuple[InstalledPlugin, InstallResult | str | CodeChanged]]) -> None:
            restored = 0
            failed: list[str] = []
            changed: list[tuple[InstalledPlugin, CodeChanged]] = []
            for e, r in results:
                if isinstance(r, CodeChanged):
                    failed.append(e.name)
                    changed.append((e, r))
                    continue
                if isinstance(r, str):
                    needs = r.startswith(NEEDS_PERMISSION)
                    failed.append(f"{e.name}: needs a permission" if needs else e.name)
                    how = (
                        " — reinstall it or use Manage Installed Plugins to grant it"
                        if needs
                        else ""
                    )
                    self.host.log.write(e.name, "error", f"restoring from {e.repo_url}: {r}{how}")
                    continue
                self._restored(e, r)
                restored += 1
            self._restore_notice(restored, failed)
            for e, exc in changed:  # asked one by one, after the summary
                if self.ask_code_changed(e.name, exc):
                    self._restore_one(e, (exc.ref, exc.new))
            if then is not None:
                then(restored, failed)

        return self._run("<restore>", work(), done, "Restoring plugins")

    def _restored(self, e: InstalledPlugin, r: InstallResult) -> None:
        """Record a restored plugin with its recorded flags (GUI thread)."""
        entry = replace(r.entry, enabled=e.enabled, pinned=e.pinned)
        rec = self.host.add_user_plugin(entry)
        for w in r.warnings:
            self.host.log.write(e.name, "warning", w)
        self.host.log.write(e.name, "info", f"restored {_ref_code(entry)}")
        if rec.state != "disabled":
            self.host.envs.ensure(e.name, quiet=True)

    def _restore_one(self, e: InstalledPlugin, expect: tuple[str, str]) -> bool:
        """Restore ``e`` accepting the code ``expect`` (after the user said yes)."""
        coro = self.service.install(
            e.repo_url,
            ref=e.ref or None,
            kind=e.ref_kind or None,
            subdir=e.subdir,
            tag_prefix=e.tag_prefix,
            expected_name=e.name,
            expect=expect,
            permissions=e.permissions,
        )

        def done(r: InstallResult) -> None:
            self._restored(e, r)
            self._status(f"Restored {e.name} {r.entry.ref or r.entry.version}", 8)

        def changed(exc: BaseException) -> bool:
            if not isinstance(exc, CodeChanged):
                return False
            if self.ask_code_changed(e.name, exc):  # it changed once more meanwhile
                self._restore_one(e, (exc.ref, exc.new))
            return True

        return self._run(e.name, coro, done, f"Restoring {e.name}", on_error=changed)

    def _restore_notice(self, restored: int, failed: list[str]) -> None:
        frame = self._frame()
        if frame is None:
            return
        parts = []
        if restored:
            parts.append(f"Restored {restored} plugin{'s' if restored != 1 else ''}")
        if failed:
            parts.append(f"{len(failed)} could not be restored ({', '.join(failed)})")
        envs = [n for n in self.host.envs.jobs]
        if envs:
            parts.append(f"creating the Python environment of {', '.join(envs)}")
        text = "; ".join(parts) + " — click for the Plugins log"
        frame.set_status_action(
            text, lambda: self.show_log(frame), timeout=NOTICE_TIMEOUT_S if failed else 15
        )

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
        view.buffer.transient = True  # generated text: never in the session or Save All
        _set_log_text(view, self.host.log.text())
        frame._update_tab(view)
        listeners = self.host.log.batch_listeners

        def follow(entries: list[LogEntry]) -> None:
            if not view:
                if follow in listeners:
                    listeners.remove(follow)
                return
            _append_log(view, "".join(e.format() + "\n" for e in entries))

        listeners.append(follow)
        return view

    # -- the Plugin API warnings tab (API 1.11.0) --------------------------------------------
    def show_api_warnings(self, frame: MainFrame) -> EditorView:
        """The read-only report of what plugins used that the Plugin API is retiring. Opens
        once per window; follows new hits while it is open; never saved (a transient tab)."""
        store = self.host.api_warnings
        for v in frame.views():
            if getattr(v, "is_api_warnings", False):
                _set_report_text(v, store.text())
                frame.focus_view(v)
                return v
        view = frame.new_file()
        view.is_api_warnings = True  # type: ignore[attr-defined]
        view.buffer.title = API_WARNINGS_TITLE
        view.buffer.transient = True
        _set_report_text(view, store.text())
        frame._update_tab(view)
        post_latest = self.app.dispatcher.post_latest
        key = ("api_warnings", id(view))

        def changed(_plugin: str) -> None:  # any thread may record: refresh on the GUI thread
            post_latest(key, refresh)

        def refresh() -> None:
            if not view:
                if changed in store.listeners:
                    store.listeners.remove(changed)
                return
            _set_report_text(view, store.text(), keep_place=True)

        store.listeners.append(changed)
        view.Bind(stc.EVT_STC_DOUBLECLICK, lambda evt: self._open_site(frame, view, evt))
        return view

    def _open_site(self, frame: MainFrame, view: EditorView, evt: Any) -> None:
        """A double click on an ``at <plugin>/<file>:<line>`` row opens that line."""
        evt.Skip()
        path = self.api_warning_site(view.GetLine(view.LineFromPosition(evt.GetPosition())))
        if path is not None:
            frame.open_at(path[0], Pos(path[1], 0))

    def api_warning_site(self, row: str) -> tuple[Path, int] | None:
        """The file and 0-based line of an ``  at <plugin>/<file>:<line>`` row of the report."""
        m = _SITE_ROW.match(row.rstrip("\r\n"))
        if m is None:
            return None
        rec = self.host.records.get(m["plugin"])
        if rec is None:
            return None
        target = (Path(rec.path) / m["inside"]).resolve()
        if not target.is_file() or not target.is_relative_to(Path(rec.path).resolve()):
            return None
        return target, max(0, int(m["line"]) - 1)


def _ref_code(e: InstalledPlugin) -> str:
    """``v1.2.0 (0123456789)`` — the ref and the code it held (Plugins log)."""
    digest = e.commit or e.tree
    ref = e.ref or e.version or "?"
    return f"{ref} ({short_digest(digest)})" if digest else ref


def _short_latest(u: UpdateInfo) -> str:
    return short_tag(u.latest, u.tag_prefix) if u.kind == "tag" else u.latest


def _set_log_text(view: EditorView, text: str) -> None:
    view.SetReadOnly(False)
    view.log_is_placeholder = not text  # type: ignore[attr-defined]
    view.SetText(text or "(nothing logged yet)\n")
    view.EmptyUndoBuffer()
    view.SetSavePoint()
    view.SetReadOnly(True)
    view.GotoPos(view.GetLength())


def _set_report_text(view: EditorView, text: str, *, keep_place: bool = False) -> None:
    """Replace a read-only report tab's text; ``keep_place``: the first visible line and the
    selection stay (a refresh while the user reads), else the view starts at the top."""
    first = view.GetFirstVisibleLine()
    sels = view.selections()
    view.SetReadOnly(False)
    view.SetText(text)
    view.EmptyUndoBuffer()
    view.SetSavePoint()
    view.SetReadOnly(True)
    if keep_place:
        n = view.GetLength()
        view.set_selections([(min(a, n), min(b, n)) for a, b in sels])
        view.SetFirstVisibleLine(first)
    else:
        view.GotoPos(0)


def _append_log(view: EditorView, text: str) -> None:
    if getattr(view, "log_is_placeholder", False):  # no GetText() of the whole log per entry
        _set_log_text(view, text)
        return
    view.SetReadOnly(False)
    view.AppendText(text)
    view.EmptyUndoBuffer()
    view.SetSavePoint()
    view.SetReadOnly(True)
