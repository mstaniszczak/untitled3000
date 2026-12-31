"""Application object (long-lived services) and the wx Dispatcher implementation."""

from __future__ import annotations

import contextlib
import logging
import threading
from collections.abc import Callable, Hashable
from pathlib import Path
from typing import TYPE_CHECKING, Any

import wx

from untitled3000.core import keymap as keymap_mod
from untitled3000.core.async_bridge import AsyncRuntime, Callback, Cancellable, DispatchQueue
from untitled3000.core.commands import CommandContext, CommandRegistry
from untitled3000.core.events import EventBus, ProjectConfigChanged, SettingsChanged
from untitled3000.core.keymap import Keymap, KeymapError
from untitled3000.core.paths import AppPaths, package_data_dir, path_key
from untitled3000.core.project import RecentProjects
from untitled3000.core.session import (
    GlobalState,
    NullSessionStore,
    SessionStore,
    WindowGeometry,
)
from untitled3000.core.settings import Settings, SettingsLoader
from untitled3000.core.theme import (
    DEFAULT_THEME,
    Theme,
    ThemeError,
    find_theme,
    load_theme,
    parse_theme,
    resolve_theme_name,
)
from untitled3000.core.watch import FileWatcher, WatchEvent
from untitled3000.core.wsl import Distro

if TYPE_CHECKING:
    from untitled3000.services.agent_changes import AgentChanges
    from untitled3000.services.local_history.recorder import HistoryRecorder
    from untitled3000.services.review import ProviderRegistry
    from untitled3000.services.review.guides import GuideStore
    from untitled3000.services.review.state_store import ReviewService
    from untitled3000.services.review.thread_store import ThreadStore
    from untitled3000.services.secrets import SecretService
    from untitled3000.ui.main_frame import MainFrame

log = logging.getLogger(__name__)

#: at exit: the longest wait for local history versions still being recorded (the last
#: save); a slow or broken store never holds the exit longer
HISTORY_DRAIN_S = 2.0
#: seconds the agent changes store may take at exit to write its last notes
AGENT_CHANGES_DRAIN_S = 2.0

USER_SETTINGS_TEMPLATE = """// Untitled 3000 — user settings.
// See "Preferences: Open Default Settings" for all keys. Example:
//   "editor": { "font_size": 13, "rulers": [100] },
//   "syntax": { "python": { "editor": { "tab_size": 4 } } },
{
}
"""
USER_KEYMAP_TEMPLATE = """// Untitled 3000 — user key bindings (later entries win).
// Example: { "keys": ["ctrl+k", "ctrl+w"], "command": "file.close_all" },
[
]
"""


def native_appearance(mode: str, theme_dark: bool) -> str:
    """``"dark"`` / ``"light"`` for the native controls (setting ``ui.dark_mode``: ``auto``
    follows the editor theme, ``on`` / ``off`` force it) — explicit on every OS, so native
    widgets never mix with the theme (a light macOS with a dark theme, …)."""
    if mode == "on":
        return "dark"
    if mode == "off":
        return "light"
    return "dark" if theme_dark else "light"


def apply_native_appearance(wx_app: wx.App, appearance: str, *, live: bool = False) -> None:
    """Dark / light native controls (scroll bars, buttons, fields, menus, dialogs).

    Before the first window (``live=False``): ``MSWEnableDarkMode`` on Windows (light is the
    default there), ``SetAppearance`` on macOS and GTK (on Linux it needs a GTK theme with a
    dark variant — Adwaita, Yaru, …).

    After a theme / ``ui.dark_mode`` change (``live=True``): on Windows wx only themes new
    windows, so the switch of wx's own mode (custom-drawn menu bar, system colours, windows
    created later) is followed by :func:`platform.set_native_dark_mode` for every existing
    window. Light re-enables wx's "follow the system" mode — wx cannot be told "force light",
    so on a dark Windows desktop the menu bar stays dark while the rest turns light. macOS
    and GTK apply ``SetAppearance`` to the open windows themselves."""
    dark = appearance == "dark"
    if wx.Platform == "__WXMSW__":
        if live:
            wx_app.MSWEnableDarkMode(wx.App.DarkMode_Always if dark else wx.App.DarkMode_Auto)
            from untitled3000 import platform

            platform.set_native_dark_mode(dark)
        elif dark:
            wx_app.MSWEnableDarkMode(wx.App.DarkMode_Always)
        return
    want = wx.App.Appearance.Dark if dark else wx.App.Appearance.Light
    try:
        result = wx_app.SetAppearance(want)
    except Exception:  # an older wx without it
        log.warning("SetAppearance is not available", exc_info=True)
        return
    if result != wx.App.AppearanceResult.Ok:
        log.info("native %s appearance not applied: %s", appearance, result)


def configure_wx(*, debug: bool = False) -> None:
    """Process-wide wx settings; call right after creating the wx.App."""
    # Menu state is refreshed on EVT_MENU_OPEN; global idle UPDATE_UI processing only re-parses
    # every menu label (and logs about our display-only shortcut text) on each idle.
    wx.UpdateUIEvent.SetMode(wx.UPDATE_UI_PROCESS_SPECIFIED)
    if not debug:
        # wx debug-level noise: "Unrecognized accel key", statusbar SB_GETRECT (wx 3.3)
        wx.Log.SetLogLevel(wx.LOG_Info)


class _WxTimer:
    __slots__ = ("_t",)

    def __init__(self, t: wx.CallLater) -> None:
        self._t = t

    def cancel(self) -> None:
        if self._t.IsRunning():
            self._t.Stop()


class WxDispatcher:
    """Dispatcher on top of ``wx.CallAfter`` (coalesced, time-sliced) and ``wx.CallLater``."""

    def __init__(self) -> None:
        self._gui_thread = threading.get_ident()
        self.queue = DispatchQueue(self._wake)

    def _wake(self) -> None:
        wx.CallAfter(self.queue.drain)  # raw wx.CallAfter: the dispatcher's own wake-up

    def post(self, fn: Callback) -> None:
        self.queue.post(fn)

    def post_latest(self, key: Hashable, fn: Callback) -> None:
        self.queue.post_latest(key, fn)

    def call_later(self, delay: float, fn: Callback) -> Cancellable:
        # raw wx.CallLater: the dispatcher's own timer
        return _WxTimer(wx.CallLater(max(1, int(delay * 1000)), fn))

    def is_gui_thread(self) -> bool:
        return threading.get_ident() == self._gui_thread

    def run_pending(self) -> None:
        """Run the queued callbacks now (GUI thread): for code that must wait for a
        background result without returning to the event loop (a save while closing)."""
        while self.queue.drain():
            pass


class Application:
    def __init__(self, paths: AppPaths, *, separate: bool = False) -> None:
        self.paths = paths.ensure()
        # a separate editor (--new-instance, or the running one did not answer): no session,
        # no hot exit, the app-wide state (last project, window) is left to the other one
        self.separate_instance = separate
        self.data_dir = package_data_dir()
        self.dispatcher = WxDispatcher()
        self.runtime = AsyncRuntime().start()
        self.bus = EventBus(scheduler=self.dispatcher, on_error=self._report_error)
        self.registry = CommandRegistry(on_error=self._report_error)
        self.settings = Settings()
        from untitled3000.ui.trust import WorkspaceTrust

        # trusted folders: may a project's own files choose the programs the editor runs
        self.trust = WorkspaceTrust(self, self.paths.data_dir)
        self.settings_loader = SettingsLoader(
            self.settings,
            default_file=self.data_dir / "default_settings.jsonc",
            user_file=self.paths.user_settings,
            user_syntax_dir=self.paths.syntax_settings_dir,
            is_trusted=self.trust.is_trusted,
        )
        self.keymap = Keymap()
        self.keymap_errors: list[str] = []
        self.theme: Theme = parse_theme({"name": "fallback", "ui": {}, "scopes": {}})
        self.windows: list[MainFrame] = []
        self._history_recorder: HistoryRecorder | None = None
        self._agent_changes: AgentChanges | None = None
        self._review_providers: ProviderRegistry | None = None
        self._review_state: ReviewService | None = None
        self._review_guides: GuideStore | None = None
        self._review_threads: ThreadStore | None = None
        #: the open project roots for the history's threads (made on the GUI thread)
        self._history_roots_snapshot: tuple[Path, ...] = ()
        self.recent_commands: list[str] = []
        self.wsl_distros: list[Distro] = []  # last WSL discovery (Open Folder picker cache)
        self.error_sink: Callable[[str], None] | None = None
        self.applied_appearance: str | None = None  # native controls: dark / light

        self.settings.subscribe(self._on_settings_changed)
        from untitled3000.ui.settings_problems import SettingsProblems

        # unknown keys, wrong types, missing themes → diagnostics (checked after startup)
        self.settings_problems = SettingsProblems(self)
        self.registry.on_executed(self._remember_command)
        self.load_settings()
        self.load_keymap()
        self.load_theme()
        self.indexes: dict[str, Any] = {}  # path_key(project root) -> ProjectIndex
        #: ``fn(root, index)`` after a ProjectIndex was created (GUI thread)
        self.index_listeners: list[Callable[[Path, Any], None]] = []
        from untitled3000.ui.lsp.hub import LspHub

        self.lsp = LspHub(self)  # language servers + diagnostics per project
        from untitled3000.ui.git.hub import RepoHub

        self.git = RepoHub(self)  # git repositories (status, operations) of open files
        from untitled3000.ui.forge.hub import ForgeHub

        self.forge = ForgeHub(self)  # pull / merge requests (gh / glab) of those repositories
        from untitled3000.ui.plugins.host import PluginHost

        # plugins: contributions registered by start() (after the built-in commands)
        self.plugins = PluginHost(self)
        #: the board secrets' service (ui/micropython/bridge.py creates it on first use)
        self.board_secret_service: SecretService | None = None
        from untitled3000.ui.editor.preview_registry import PreviewRegistry

        # preview providers (Markdown built in, plugins') and tab toolbars (plugins')
        self.previews = PreviewRegistry(self)
        from untitled3000.ui.editor.toolbar_registry import TabToolbars

        self.tab_toolbars = TabToolbars(self)
        from untitled3000.ui.updates import UpdateNotifier

        self.updates = UpdateNotifier(self)  # update check + What's new (after startup)
        from untitled3000.core.project_state import LocalState

        # a project's session and plugin storage live in its .untitled/local/ when it can
        # hold them (core/project_state.py); hot-exit buffers stay in the data folder
        self.local_state = LocalState(self.paths.data_dir, is_trusted=self.trust.is_trusted)
        store = NullSessionStore if separate else SessionStore
        self.sessions = store(self.paths.sessions_dir, local=self.local_state)
        self.state = GlobalState.load(self.paths.state_file)
        self.recent_projects = RecentProjects(self.paths.data_dir / "recent_projects.json").load()
        # sessions saved under a \\wsl$ spelling are now keyed by \\wsl.localhost (core.paths)
        self.sessions.adopt_legacy_keys(
            [
                *self.recent_projects.stored_spellings(),
                *self.state.open_projects,
                *([self.state.last_active_project] if self.state.last_active_project else []),
            ]
        )
        self.recent_commands = list(self.state.palette_mru.get("commands", []))
        # the first start with trusted folders: the projects known so far are trusted once
        self.trust.migrate(
            [
                *self.recent_projects.items(),
                *self.state.open_projects,
                *([self.state.last_active_project] if self.state.last_active_project else []),
            ]
        )
        self._project_configs: dict[str, list[Any]] = {}  # project.json key → [root, refs]
        self.watcher = FileWatcher(
            self.runtime,
            # sink runs on the async loop thread → hop to the GUI thread
            lambda ev: self.dispatcher.post(lambda: self._on_disk_event(ev)),
            **self._watch_options(),
        )

    # -- file watching ----------------------------------------------------------------------
    def _watch_options(self) -> dict[str, Any]:
        fp = self.settings.get("files.watch.force_polling", False)
        return {
            "poll_active_s": float(self.settings.get("files.watch.poll_active_ms", 1000)) / 1000,
            "poll_background_s": float(self.settings.get("files.watch.poll_background_ms", 5000))
            / 1000,
            "force_polling": fp if isinstance(fp, bool) else [str(g) for g in fp],
        }

    def _on_disk_event(self, ev: WatchEvent) -> None:
        watched = self._project_configs.get(path_key(ev.path))
        if watched is not None:
            self.project_config_changed(watched[0])
        for w in list(self.windows):
            w.handle_disk_event(ev)
        if self._review_providers is not None:
            from untitled3000.ui.review_assist import coverage_disk_event

            coverage_disk_event(self, ev.path)
        plugins = getattr(self, "plugins", None)
        if plugins is not None:
            plugins.disk_event(ev)  # files the plugins watch (ctx.watch, API 1.3.0)

    # -- .untitled/project.json --------------------------------------------------------------
    def watch_project_config(self, root: Path) -> None:
        """Watch ``root``'s ``.untitled/project.json`` (reference counted per window that has
        the project open; the file need not exist yet)."""
        from untitled3000.core.project import CONFIG_DIR, CONFIG_FILE

        file = root / CONFIG_DIR / CONFIG_FILE
        key = path_key(file)
        entry = self._project_configs.get(key)
        if entry is not None:
            entry[1] += 1
            return
        self._project_configs[key] = [root, 1]
        try:
            self.watcher.watch_file(file)
        except Exception:  # a closed watcher at shutdown
            log.debug("watching %s failed", file, exc_info=True)

    def unwatch_project_config(self, root: Path) -> None:
        from untitled3000.core.project import CONFIG_DIR, CONFIG_FILE

        file = root / CONFIG_DIR / CONFIG_FILE
        key = path_key(file)
        entry = self._project_configs.get(key)
        if entry is None:
            return
        entry[1] -= 1
        if entry[1] <= 0:
            del self._project_configs[key]
            with contextlib.suppress(Exception):
                self.watcher.unwatch_file(file)

    def project_config_changed(self, root: Path) -> None:
        """``root``'s project.json was saved, created, changed or deleted: the project
        settings layer and every feature with its own section (Docker …) read it again."""
        for w in list(self.windows):
            if w:
                w.opener.config_changed(root)
        self.bus.emit(ProjectConfigChanged(root))

    # -- errors -----------------------------------------------------------------------------
    def _report_error(self, who: str, exc: BaseException) -> None:
        self.show_error(f"{who}: {exc}")

    def show_error(self, message: str) -> None:
        log.error(message)
        if self.error_sink is not None:
            self.error_sink(message)

    # -- settings / keymap / theme ----------------------------------------------------------
    def load_settings(self) -> None:
        self.settings_loader.load_all()
        for err in self.settings_loader.errors:
            self.show_error(f"Settings error: {err.message}")

    def load_keymap(self) -> None:
        self.keymap_errors.clear()
        for layer, path in (
            ("default", self.data_dir / "default_keymap.jsonc"),
            ("user", self.paths.user_keymap),
        ):
            try:
                self.keymap.set_layer(layer, keymap_mod.load_bindings(path, source=layer))
            except KeymapError as e:
                self.keymap_errors.append(str(e))
                self.show_error(f"Keymap error: {e}")

    def theme_dirs(self) -> list[Path]:
        return [self.paths.config_dir / "themes", self.data_dir / "themes"]

    def load_theme(self) -> None:
        """The theme named by ``theme`` ("light" / "dark" = the built-in ones); a name that is
        not found falls back to the default theme (the settings check reports it)."""
        name = resolve_theme_name(str(self.settings.get("theme", DEFAULT_THEME)))
        path = find_theme(name, self.theme_dirs())
        if path is None:
            log.warning("theme %r not found, using %s", name, DEFAULT_THEME)
            path = find_theme(DEFAULT_THEME, self.theme_dirs())
        if path is None:
            self.show_error("No theme found")
            return
        try:
            self.theme = load_theme(path)
        except (ThemeError, OSError, ValueError) as e:
            self.show_error(f"Theme error: {e}")

    def wanted_appearance(self) -> str:
        """``"dark"`` / ``"light"``: what the native controls should look like now."""
        mode = str(self.settings.get("ui.dark_mode", "auto"))
        return native_appearance(mode, self.theme.dark)

    def sync_native_appearance(self, *, live: bool = True) -> None:
        """Make the native controls match :meth:`wanted_appearance` — at startup before the
        first window (``live=False``), later whenever the theme or ``ui.dark_mode`` changes
        it (every open window switches at once)."""
        appearance = self.wanted_appearance()
        if live and appearance == self.applied_appearance:
            return
        wx_app = wx.GetApp()
        if not isinstance(wx_app, wx.App):
            return
        self.applied_appearance = appearance
        apply_native_appearance(wx_app, appearance, live=live)

    def _on_settings_changed(self, keys: set[str]) -> None:
        if "theme" in keys:
            self.load_theme()
        if keys & {"theme", "ui.dark_mode"} and self.applied_appearance is not None:
            self.sync_native_appearance()
        if any(k.startswith("files.watch.") for k in keys) and hasattr(self, "watcher"):
            self.watcher.configure(**self._watch_options())
        if hasattr(self, "plugins"):
            self.plugins.hooks.settings_changed(keys)  # before the servers read them
        if hasattr(self, "lsp"):
            self.lsp.settings_changed(keys)
        if hasattr(self, "git"):
            self.git.settings_changed(keys)
        if hasattr(self, "forge"):
            self.forge.settings_changed(keys)
        self.bus.emit(SettingsChanged(frozenset(keys)))

    def on_file_saved(self, path: Path) -> None:
        """Hot reload: settings, keymap and theme files take effect when saved; a saved
        ``.untitled/project.json`` reaches every feature at once (own saves are not
        reported by the file watcher)."""
        from untitled3000.core.project import CONFIG_DIR, CONFIG_FILE

        if path.name == CONFIG_FILE and path.parent.name == CONFIG_DIR:
            watched = self._project_configs.get(path_key(path))
            self.project_config_changed(watched[0] if watched else path.parent.parent)
        resolved = path.resolve()
        changed = self.settings_loader.reload_for(path)
        if changed is not None:
            for err in self.settings_loader.errors:
                self.show_error(f"Settings error: {err.message}")
            if not self.settings_loader.errors:
                self.flash("Settings reloaded")
            self.settings_problems.file_saved()  # "settings: 2 problems — click to see"
            return
        if resolved == self.paths.user_keymap.resolve():
            self.load_keymap()
            for w in self.windows:
                w.rebuild_menus()  # shortcut hints in menus
            if not self.keymap_errors:
                self.flash("Keymap reloaded")
            return
        if any(resolved.parent == d.resolve() for d in self.theme_dirs()):
            self.load_theme()
            if self.applied_appearance is not None:
                self.sync_native_appearance()  # e.g. "dark": true → false
            self.bus.emit(SettingsChanged(frozenset({"theme"})))

    def flash(self, message: str) -> None:
        for w in self.windows:
            w.set_status_message(message)

    def ensure_user_file(self, path: Path, template: str) -> Path:
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(template, encoding="utf-8")
        return path

    # -- commands ---------------------------------------------------------------------------
    def _remember_command(
        self, command_id: str, _args: dict[str, Any], ctx: CommandContext
    ) -> None:
        if ctx.source != "palette":
            return
        if command_id in self.recent_commands:
            self.recent_commands.remove(command_id)
        self.recent_commands.insert(0, command_id)
        del self.recent_commands[50:]

    @property
    def history_recorder(self) -> HistoryRecorder:
        """The local history's recorder (``docs/dev/local-history.md``), created on first
        use: nothing is opened and no thread started until something is recorded or shown.
        On the GUI thread it also refreshes the project roots the history routes by (every
        save, reload, discard and history command passes here first)."""
        if wx.IsMainThread():
            self.refresh_history_roots()
        rec = self._history_recorder
        if rec is None:
            from untitled3000.services.local_history import LocalHistory
            from untitled3000.services.local_history.recorder import HistoryRecorder

            history = LocalHistory.from_settings(
                self.settings,
                roots=self._history_roots,
                local_state=self.local_state,
                on_corrupt=self._history_corrupt_found,
            )
            rec = self._history_recorder = HistoryRecorder(history, self.runtime.submit)
        return rec

    @property
    def agent_changes(self) -> AgentChanges:
        """The agent changes review store (``docs/dev/agent-changes.md``), created on first
        use (a checkpoint, a note, the pane): nothing is read and no thread started for a
        user who never uses it. Its pre-images go to the local history."""
        svc = self._agent_changes
        if svc is None:
            from untitled3000.services.agent_changes import AgentChanges

            git_runner = None
            try:
                git_runner = self.git.runner
            except Exception:
                log.exception("agent changes: no git runner")
            svc = self._agent_changes = AgentChanges.from_settings(
                self.settings,
                self.history_recorder.history,
                local_state=self.local_state,
                git_runner=git_runner,
            )
            svc.on_pruned = self._checkpoints_pruned
        return svc

    def load_review_threads(self, root: Path | str, done: Callable[[], None] | None = None) -> None:
        """Read ``root``'s review thread files once, off the GUI thread, reconciled with the
        agent changes checkpoints that exist (threads of trimmed ones are detached / dropped);
        ``done()`` on the GUI thread. Nothing is read twice (``ThreadStore.ensure_loaded``)."""
        import asyncio

        from untitled3000.core.async_bridge import run_async

        store = self.review_threads
        project = Path(root)
        if store.is_loaded(project):
            if done is not None:
                done()
            return
        changes = self.agent_changes_if_used  # a plain diff never creates the review store

        async def work() -> None:
            live: set[str] | None = None
            if changes is not None:
                try:
                    found = {cp.id for cp in await changes.checkpoints(project)}
                    live = found or None  # no checkpoint known: do not detach anything
                except Exception:
                    log.exception("review threads: listing the checkpoints failed")
            await asyncio.to_thread(store.ensure_loaded, project, live)

        def finished(_: object) -> None:
            if done is not None:
                done()

        run_async(self.runtime, self.dispatcher, work(), on_done=finished)

    def _checkpoints_pruned(self, root: str, ids: set[str]) -> None:
        """Checkpoints were dropped (writer thread): open review threads of them are detached,
        resolved ones deleted. Threads not loaded yet are reconciled when they load."""
        store = self._review_threads
        if store is not None and store.checkpoints_pruned(root, ids):
            from untitled3000.ui.review_assist import threads_changed

            self.dispatcher.post(lambda: threads_changed(self))

    @property
    def agent_changes_if_used(self) -> AgentChanges | None:
        """The agent changes store when something has made it already, else None — for code
        on the runtime's loop thread, which must not create it (it is made on the GUI thread)."""
        return self._agent_changes

    @property
    def review_guides(self) -> GuideStore:
        """The agent's review guides received (``docs/dev/review-assist.md``), in memory and
        bounded; made on first use (a guide arrives, or the first diff tab)."""
        store = self._review_guides
        if store is None:
            from untitled3000.services.review.guides import GuideStore

            store = self._review_guides = GuideStore()
        return store

    @property
    def review_threads(self) -> ThreadStore:
        """The agent review threads (``docs/dev/review-assist.md``): kept per project in
        ``.untitled/local/review-threads/`` (or the data folder); made on first use. Dropped
        checkpoints of the agent changes store prune it."""
        store = self._review_threads
        if store is None:
            from untitled3000.services.review.thread_store import ThreadStore

            store = self._review_threads = ThreadStore(
                self.local_state, self.paths.data_dir / "review-threads"
            )
        return store

    @property
    def review_providers(self) -> ProviderRegistry:
        """The review assist's annotation providers (``docs/dev/review-assist.md``), made
        when the first diff tab asks: nothing of it is imported at startup."""
        reg = self._review_providers
        if reg is None:
            from untitled3000.services.review import ProviderRegistry
            from untitled3000.ui.review_assist import install_providers

            reg = self._review_providers = ProviderRegistry()
            install_providers(self, reg)
        return reg

    @property
    def review_state(self) -> ReviewService:
        """The reviewed state of hunks (``docs/dev/review-assist.md``), made on first use:
        ``<user data>/review/<project-id>.json``, loaded and saved off the GUI thread. A
        change in it makes every open diff tab ask the ``reviewed`` provider again."""
        svc = self._review_state
        if svc is None:
            from untitled3000.services.review.state_store import ReviewService, ReviewStore

            if wx.IsMainThread():
                self.refresh_history_roots()

            def changed() -> None:
                self.dispatcher.post(lambda: self.review_providers.changed("reviewed"))

            svc = self._review_state = ReviewService(
                ReviewStore(self.paths.data_dir / "review"), self._history_roots, changed=changed
            )
        return svc

    def _history_corrupt_found(self, root: str, index: Path) -> None:
        """A project's own history index is damaged (any thread): ask on the GUI thread."""
        self.dispatcher.post(lambda: self._ask_history_corrupt(root, index))

    def _ask_history_corrupt(self, root: str, index: Path) -> None:
        """GUI thread, once per project and session (``docs/dev/local-history.md``)."""
        rec = self._history_recorder
        if rec is None:
            return
        from untitled3000.ui import dialogs

        history = rec.history
        history.corrupt_asked(root)
        replace = dialogs.ask_replace_history(
            self.active_window(), index, "index.db.corrupt-<time>"
        )
        try:
            self.runtime.submit(history.resolve_corrupt(root, replace=replace))
        except RuntimeError:  # shutting down
            log.debug("history question answered after shutdown")

    def _history_roots(self) -> tuple[Path, ...]:
        """The open project roots, shown and parked, for the history's worker threads: the
        snapshot :meth:`refresh_history_roots` made on the GUI thread (one atomic read —
        walking the windows from a worker could meet them half-changed, and a failure there
        sent the version to the no-project store)."""
        return self._history_roots_snapshot

    def refresh_history_roots(self) -> None:
        """GUI thread: snapshot the open project roots (shown and parked) for the history."""
        roots: list[Path] = []
        for w in self.windows:
            if not w:  # destroyed meanwhile
                continue
            if w.project_root is not None:
                roots.append(w.project_root)
            roots += [ws.root for ws in w.workspace.warm.values() if ws.root is not None]
        self._history_roots_snapshot = tuple(roots)

    def active_window(self) -> MainFrame | None:
        for w in self.windows:
            if w.is_active():  # the window or one of its floating windows
                return w
        return self.windows[0] if self.windows else None

    def project_index(self, root: Path, excludes: list[str], rules: Any = None) -> Any:
        """The (cached) ProjectIndex for ``root``; built in the background on first use.
        ``rules``: its IgnoreRules when already built off the GUI thread (they are built
        here otherwise, reading the ignore files). A cached index whose project
        ``exclude`` list differs takes the new rules and rebuilds."""
        from untitled3000.core.ignore import IgnoreRules, clean_excludes
        from untitled3000.ui.project_index import ProjectIndex

        key = path_key(root)
        idx = self.indexes.get(key)
        if idx is None:
            idx = self.indexes[key] = ProjectIndex(self, root, excludes, rules)
            for fn in list(self.index_listeners):
                try:
                    fn(root, idx)
                except Exception:
                    log.exception("index listener failed")
        elif idx.rules.excludes != clean_excludes(excludes):
            if rules is None or rules.excludes != clean_excludes(excludes):
                rules = IgnoreRules.for_root(root, excludes)
            idx.set_rules(rules)
        return idx

    def index_of(self, root: Path | None) -> Any:
        """The cached ProjectIndex of ``root`` (None: no project / not built)."""
        return None if root is None else self.indexes.get(path_key(root))

    def prune_indexes(self) -> None:
        """Close the indexes (and their tree watches) of projects no window has open any
        more, shown or parked."""
        self.refresh_history_roots()  # a project closed / switched: route by the new set
        used: set[str] = set()
        for w in self.windows:
            if not w:
                continue
            if w.project_root is not None:
                used.add(path_key(w.project_root))
            for ws in w.workspace.warm.values():
                if ws.root is not None:
                    used.add(path_key(ws.root))
        for key in [k for k in self.indexes if k not in used]:
            idx = self.indexes.pop(key)
            try:
                idx.close()
            except Exception:
                log.exception("index close failed")

    def remember_window(self, frame: MainFrame) -> None:
        """Persist global state when a window closes: project, geometry, palette MRU."""
        st = self.state
        st.last_active_project = frame.project_root
        if frame.project_root is not None:
            st.open_projects = [frame.project_root]
        if not frame.IsIconized():
            rect = frame.GetRect()
            st.window = WindowGeometry(rect.x, rect.y, rect.width, rect.height, frame.IsMaximized())
        st.palette_mru["commands"] = list(self.recent_commands)
        st.recently_closed = list(reversed(frame.closed_paths))[:50]
        if self.separate_instance:
            return  # the editor owning the instance keeps the app-wide state
        try:
            st.save(self.paths.state_file)
            self.recent_projects.save()
        except OSError as e:
            log.warning("could not save global state: %s", e)

    def shutdown(self) -> None:
        try:
            self.plugins.shutdown()  # deactivate(): plugins may still want the services
        except Exception:
            log.exception("stopping plugins failed")
        self.forge.shutdown()
        self.git.shutdown()
        source = getattr(self, "_review_diagnostics", None)
        if source is not None:
            source.close()  # its debounce timer
        try:
            self.lsp.shutdown()  # shutdown/exit every server, kill what doesn't stop
        except Exception:
            log.exception("stopping language servers failed")
        for idx in self.indexes.values():
            try:
                idx.close()
            except Exception:
                log.exception("index close failed")
        try:
            self.watcher.close()
        except Exception:
            log.exception("watcher close failed")
        if self._agent_changes is not None:  # its last notes, before the history drains
            self._agent_changes.wait_idle(AGENT_CHANGES_DRAIN_S)
        if self._history_recorder is not None:  # before the runtime cancels its tasks
            self._history_recorder.drain(HISTORY_DRAIN_S)
        self.runtime.shutdown()
        if self._review_threads is not None:  # after the runtime: no late reply queues a save
            try:
                self._review_threads.close()
            except Exception:
                log.exception("closing the review threads failed")
        if self._review_state is not None:
            self._review_state.shutdown()  # the last marks reach the disk
        if self._agent_changes is not None:
            self._agent_changes.shutdown()
        if self._history_recorder is not None:
            self._history_recorder.history.shutdown()
