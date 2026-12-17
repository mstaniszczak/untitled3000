"""App-level owner of the language servers: one ``LspManager`` + ``DiagnosticStore`` per
project root (``Application.lsp``).

Projects follow ``projects.keep_warm`` (ARCHITECTURE §7): a project's servers live while one
of its documents is open in some window (shown or parked workspace); when its last document
closes — e.g. its workspace fell out of the warm set — the servers are stopped and come back
on the next open. Events from the managers arrive on the GUI thread (``dispatcher.post``).

Other features add to a project's servers without knowing the LSP stack:
:meth:`LspHub.set_overlay` (settings for the project's servers, kept across server
restarts and applied when the project's manager is created later), ``detail_providers``
(lines for the *Language Servers* tab) and ``menu_providers`` (entries of the LSP status
field menu) — Docker support's container packages use all three.
"""

from __future__ import annotations

import concurrent.futures
import logging
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from untitled3000.core.fileops import is_inside
from untitled3000.services.lsp.uris import path_to_uri, uri_key

if TYPE_CHECKING:
    from untitled3000.core.diagnostics import DiagnosticStore
    from untitled3000.core.watch import TreeEvent
    from untitled3000.services.lsp import events as E
    from untitled3000.services.lsp.manager import LspManager
    from untitled3000.services.lsp.servers import ServerSpec
    from untitled3000.ui.app import Application
    from untitled3000.ui.editor.view import EditorView

log = logging.getLogger(__name__)

STOP_TIMEOUT = 3.0  # s for all servers together at app exit
FS_EVENTS_DELAY = 0.3  # s — file changes on disk are sent to the servers in batches
LOG_LINES = 30  # recent log / message lines kept per server (details view)
LOOSE_RELEASE_S = 45.0  # s the servers of a file opened without a project outlive its tab
# The LSP stack is imported on first use (~150 ms): not on the startup path. ``warm_up``
# imports it in a background thread shortly after the window is shown.
_LAZY_MODULES = (
    "untitled3000.services.lsp.manager",
    "untitled3000.core.diagnostics",
    "untitled3000.ui.lsp.features",
)


def warm_up() -> None:
    import importlib

    from untitled3000.core import startup_trace as trace

    trace.mark("lsp_warm_up_start")
    for name in _LAZY_MODULES:
        try:
            with trace.span("lsp_warm_up_import"):
                importlib.import_module(name)
        except Exception:
            log.debug("warm-up import of %s failed", name, exc_info=True)
    trace.mark("lsp_warm_up_done")


def project_key(root: Path, *, single_file: bool = False) -> str:
    """Key of a root's servers in ``LspHub.projects`` (single-file servers apart)."""
    key = str(root).casefold()
    return key + "\0single-file" if single_file else key


def servers_root(path: Path, project: Path | None, own: Path | None) -> tuple[Path, bool]:
    """``(root, loose)`` of the servers the file ``path`` talks to. ``project``: the
    window's project; ``own``: the project folder ``path`` itself lies in
    (``core.paths.find_project_folder`` of its folder; only asked for outside files).

    * no project open: the file's folder, loose (released a while after its last file);
    * a file of the window's project, or an outside file without a project of its own (a
      search result, a file next to the project): the window project's servers;
    * an outside file in another project (its own ``.venv``, ``pyproject.toml`` …): that
      folder's servers, loose — not checked against the window project's environment. A
      folder holding the window's project (an outer repository) is not "another project".
    """
    if project is None:
        return path.parent, True
    if own is None or is_inside(path, project) or is_inside(project, own):
        return project, False
    return own, True


def _new_store() -> DiagnosticStore:
    from untitled3000.core.diagnostics import DiagnosticStore

    return DiagnosticStore()


@dataclass
class ProjectLsp:
    root: Path
    manager: LspManager
    store: DiagnosticStore = field(default_factory=_new_store)
    docs: dict[str, EditorView] = field(default_factory=dict)  # uri_key → (latest) view
    # uri_key → every view showing that document (two tabs of one file: it stays open on
    # the servers until the last one closes)
    views: dict[str, list[EditorView]] = field(default_factory=dict)
    states: dict[str, E.ServerStateEvent] = field(default_factory=dict)
    progress: dict[tuple[str, int | str], E.ProgressEvent] = field(default_factory=dict)
    ready_at: float | None = None  # monotonic time every server was up ("LSP: ready")
    logs: dict[str, deque[str]] = field(default_factory=dict)  # server → recent lines
    # files changed on disk, not yet sent (workspace/didChangeWatchedFiles), and the timer
    fs_pending: list[tuple[str, int]] = field(default_factory=list)
    fs_timer: Any = None
    # the folder of a file opened without a project (not a project): its servers stay
    # LOOSE_RELEASE_S after the last document closes (browsing loose files one by one
    # started and killed a whole set of servers per file)
    loose: bool = False
    release_timer: Any = None
    # loose files in a folder too broad to index (the home folder, a drive root): servers
    # without a workspace (single-file mode), kept apart from a project opened there
    single_file: bool = False

    @property
    def key(self) -> str:
        """Its key in ``LspHub.projects``."""
        return project_key(self.root, single_file=self.single_file)

    def status(self, now: float | None = None, tick: int = 0) -> Any:
        """``ui.lsp.status.StatusText`` for the status bar field."""
        from untitled3000.ui.lsp import status

        return status.status(
            self.states,
            list(self.progress.values()),
            ready_at=self.ready_at,
            now=time.monotonic() if now is None else now,
            tick=tick,
        )

    def status_text(self) -> str:
        """Short status bar text: start phases, progress, ready, running servers, crashes."""
        return self.status().text

    def starting(self) -> list[str]:
        """Servers still starting / initializing."""
        from untitled3000.ui.lsp.status import starting_servers

        return starting_servers(self.states)

    def log(self, server: str, line: str) -> None:
        self.logs.setdefault(server, deque(maxlen=LOG_LINES)).append(line)


class LspHub:
    def __init__(self, app: Application) -> None:
        self.app = app
        self.projects: dict[str, ProjectLsp] = {}  # casefolded root → project
        self.listeners: list[Callable[[ProjectLsp], None]] = []  # state / progress changes
        self._specs_cache: list[ServerSpec] | None = None
        # casefolded root → overlay name → (language, settings): LspManager.set_overlay
        self._overlays: dict[str, dict[str, tuple[str, dict[str, Any]]]] = {}
        #: ``provider(root)`` → extra lines for the Language Servers tab of that project
        self.detail_providers: list[Callable[[Path], list[str]]] = []
        #: ``provider(root)`` → extra (label, command id) entries of the LSP status menu
        self.menu_providers: list[Callable[[Path], list[tuple[str, str]]]] = []

    @property
    def _specs(self) -> list[ServerSpec]:
        if self._specs_cache is None:
            self._specs_cache = self._load_specs()
        return self._specs_cache

    # -- settings ---------------------------------------------------------------------------
    def enabled(self) -> bool:
        return bool(self.app.settings.get("lsp.enabled", True))

    def _load_specs(self) -> list[ServerSpec]:
        from untitled3000.services.lsp.servers import specs_from_settings

        try:
            get = self.app.settings.get
            specs = specs_from_settings(get("lsp.servers") or {}, clangd=get("lsp.clangd") or {})
        except Exception as e:  # bad user settings must not break the editor
            log.warning("invalid lsp.servers: %s", e)
            self.app.show_error(f"Invalid lsp.servers setting: {e}")
            return []
        return [self._with_hook(s) for s in specs]

    def _with_hook(self, spec: ServerSpec) -> ServerSpec:
        """A language pack's server with a start hook (API 1.8.0) carries the hook and the
        pack's settings: a change of them restarts it."""
        from dataclasses import replace

        from untitled3000.core.pack_tools import server_meta

        meta = server_meta(spec.name)
        hook = meta.spec.hooks.get("start", "") if meta is not None else ""
        if meta is None or not hook:
            return spec
        plugins = getattr(self.app, "plugins", None)
        values = plugins.hooks.settings_of(meta.plugin) if plugins is not None else {}
        return replace(spec, hook=hook, pack_settings=values)

    def _hooked_plugins(self) -> set[str]:
        from untitled3000.core.pack_tools import PACK_SERVERS

        return {o.value.plugin for o in PACK_SERVERS.snapshot().values() if o.value.spec.hooks}

    def handles(self, language: str, path: Path | None = None) -> bool:
        """Some enabled server is for this file (``path``: matched by the file, so a
        ``["typescript"]`` server does not claim a ``.js`` file); without a file the syntax
        alone decides (a server for any file of the syntax counts)."""
        if path is not None:
            uri = path_to_uri(path)
            return any(s.handles(language, uri) for s in self._specs)
        return any(s.serves_syntax(language) for s in self._specs)

    def servers_for(self, language: str) -> list[str]:
        """Names of the enabled servers configured for some file of the syntax ``language``
        (no file is known here: only the self-test and status code ask this way)."""
        return [s.name for s in self._specs if s.serves_syntax(language)]

    def _timing(self) -> tuple[float, float]:
        """(change debounce, request timeout) in seconds."""
        get = self.app.settings.get
        return (
            float(get("lsp.change_debounce_ms", 100) or 0) / 1000.0,
            float(get("lsp.request_timeout_s", 10) or 10),
        )

    def settings_changed(self, keys: set[str] | frozenset[str]) -> None:
        hooked = self._hooked_plugins()  # their settings reach their servers' start hooks
        if not any(
            k == "lsp" or k.startswith("lsp.") or k.split(".", 1)[0] in hooked for k in keys
        ):
            return
        self._specs_cache = None
        for proj in self.projects.values():
            proj.manager.update_specs(self._specs)
            debounce, timeout = self._timing()
            proj.manager.configure(change_debounce=debounce, request_timeout=timeout)

    # -- projects ---------------------------------------------------------------------------
    def project(self, root: Path, *, loose: bool = False, single_file: bool = False) -> ProjectLsp:
        """The servers of ``root`` (created on first use). ``loose``: ``root`` is the
        folder of a file opened without a project (delayed release); ``single_file``: start
        them without a workspace (``root`` too broad to index, e.g. the home folder)."""
        key = project_key(root, single_file=single_file)
        proj = self.projects.get(key)
        if proj is not None and not loose:
            proj.loose = False  # opened as a project now: released at once again
        if proj is None:
            from untitled3000.services.lsp.manager import LspManager

            holder: list[ProjectLsp] = []
            dispatcher = self.app.dispatcher

            def sink(ev: E.LspEvent) -> None:  # loop thread
                dispatcher.post(lambda: self._on_event(holder[0], ev))

            debounce, timeout = self._timing()
            manager = LspManager(
                self.app.runtime,
                root,
                self._specs,
                sink,
                change_debounce=debounce,
                request_timeout=timeout,
                trusted=self.app.trust.is_trusted(root),
                single_file=single_file,
            )
            proj = ProjectLsp(root, manager, loose=loose, single_file=single_file)
            holder.append(proj)
            self.projects[key] = proj
            for name, (language, tree) in self._overlays.get(str(root).casefold(), {}).items():
                manager.set_overlay(name, tree, language=language)
        return proj

    def trust_changed(self) -> None:
        """A folder was trusted / is no longer: servers of the projects whose trust changed
        start again (a no-op for the others)."""
        for proj in self.projects.values():
            proj.manager.set_trusted(self.app.trust.is_trusted(proj.root))

    def set_overlay(
        self,
        root: Path,
        name: str,
        settings: dict[str, Any] | None,
        *,
        language: str = "python",
    ) -> None:
        """Settings added to the servers of ``language`` in the project ``root`` (``None``
        removes them); see ``LspManager.set_overlay``. Remembered for the project, so a
        manager created later (first Python file opened) starts with them."""
        key = str(root).casefold()
        overlays = self._overlays.setdefault(key, {})
        if settings is None:
            overlays.pop(name, None)
            if not overlays:
                self._overlays.pop(key, None)
        else:
            overlays[name] = (language, settings)
        proj = self.projects.get(key)
        if proj is not None:
            proj.manager.set_overlay(name, settings, language=language)

    def overlay(self, root: Path, name: str) -> dict[str, Any] | None:
        entry = self._overlays.get(str(root).casefold(), {}).get(name)
        return entry[1] if entry is not None else None

    def extra_details(self, root: Path) -> list[str]:
        lines: list[str] = []
        for provider in list(self.detail_providers):
            try:
                lines += provider(root)
            except Exception:
                log.exception("language server details provider failed")
        return lines

    def extra_menu(self, root: Path) -> list[tuple[str, str]]:
        entries: list[tuple[str, str]] = []
        for provider in list(self.menu_providers):
            try:
                entries += provider(root)
            except Exception:
                log.exception("LSP status menu provider failed")
        return entries

    def project_of(self, root: Path | None) -> ProjectLsp | None:
        return self.projects.get(str(root).casefold()) if root is not None else None

    def tree_event(self, root: Path, ev: TreeEvent) -> None:
        """The project ``root``'s file watcher saw ``ev`` (``ui/project_index.py``, GUI
        thread): its servers hear of it as ``workspace/didChangeWatchedFiles`` — batched,
        and only the files their registered watchers ask for (``LspManager.files_changed``)."""
        proj = self.project_of(root)
        if proj is None:
            return  # no server runs for that project
        from untitled3000.services.lsp.watched import file_changes

        changes = file_changes(ev)
        if not changes:
            return
        proj.fs_pending.extend(changes)
        if proj.fs_timer is None:
            proj.fs_timer = self.app.dispatcher.call_later(
                FS_EVENTS_DELAY, lambda: self._send_file_changes(proj)
            )

    def _send_file_changes(self, proj: ProjectLsp) -> None:
        from untitled3000.services.lsp.watched import coalesce

        proj.fs_timer = None
        changes, proj.fs_pending = coalesce(proj.fs_pending), []
        if changes and self.projects.get(proj.key) is proj:
            proj.manager.files_changed(changes)

    def doc_opened(self, proj: ProjectLsp, uri: str, view: EditorView) -> None:
        if proj.release_timer is not None:
            proj.release_timer.cancel()
            proj.release_timer = None
        key = uri_key(uri)
        views = proj.views.setdefault(key, [])
        if view not in views:
            views.append(view)
        proj.docs[key] = view

    def doc_moved(self, proj: ProjectLsp, uri: str, old: EditorView, new: EditorView) -> None:
        """``old`` was replaced by ``new``, a view of the same document (a tab moved to
        another window): the document stays open on the servers."""
        key = uri_key(uri)
        views = [new if v is old else v for v in proj.views.get(key, [])]
        if not any(v is new for v in views):
            views.append(new)
        proj.views[key] = views
        if proj.docs.get(key) is old or key not in proj.docs:
            proj.docs[key] = new

    def doc_closed(self, proj: ProjectLsp, uri: str, view: EditorView | None = None) -> None:
        """``view`` no longer shows ``uri``: the document closes on the servers when no
        other view shows it, the servers stop with the project's last document."""
        key = uri_key(uri)
        others = [v for v in proj.views.get(key, []) if v is not view and v]
        if others:
            proj.views[key] = others
            proj.docs[key] = others[-1]
            return
        proj.views.pop(key, None)
        proj.docs.pop(key, None)
        proj.manager.close(uri)
        if not proj.docs:
            # last document of the project closed (or its workspace was freed): stop servers
            if proj.loose:
                if proj.release_timer is None:
                    proj.release_timer = self.app.dispatcher.call_later(
                        LOOSE_RELEASE_S, lambda: self._release_idle(proj)
                    )
            else:
                self.release(proj)

    def _release_idle(self, proj: ProjectLsp) -> None:
        proj.release_timer = None
        if not proj.docs and self.projects.get(proj.key) is proj:
            self.release(proj)

    def release(self, proj: ProjectLsp) -> None:
        if proj.release_timer is not None:
            proj.release_timer.cancel()
            proj.release_timer = None
        key = proj.key
        if self.projects.get(key) is proj:
            del self.projects[key]
        if proj.fs_timer is not None:
            proj.fs_timer.cancel()
            proj.fs_timer = None
        proj.store.clear()
        try:
            proj.manager.stop()
        except Exception:
            log.exception("stopping language servers of %s failed", proj.root)
        self._notify(proj)

    def shutdown(self) -> None:
        futures: list[concurrent.futures.Future[Any]] = []
        for proj in list(self.projects.values()):
            try:
                futures.append(proj.manager.stop())
            except Exception:
                log.exception("stopping language servers failed")
        self.projects.clear()
        if futures:
            concurrent.futures.wait(futures, timeout=STOP_TIMEOUT)

    # -- events (GUI thread) ----------------------------------------------------------------
    def _on_event(self, proj: ProjectLsp, ev: E.LspEvent) -> None:
        from untitled3000.services.lsp import events as E

        if self.projects.get(proj.key) is not proj:
            if isinstance(ev, E.ApplyEditRequest | E.ShowMessageRequest):
                ev.reply(None) if isinstance(ev, E.ShowMessageRequest) else ev.reply(False)
            return  # released meanwhile
        if isinstance(ev, E.DiagnosticsEvent):
            proj.store.set(ev.uri, ev.server, ev.diagnostics, ev.version)
        elif isinstance(ev, E.ServerStateEvent):
            proj.states[ev.server] = ev
            from untitled3000.core import startup_trace as trace

            trace.mark(f"lsp_{ev.state}_{ev.server}")
            first_line = (ev.message or "").strip().splitlines()[:1]
            proj.log(ev.server, f"[{ev.state}] {first_line[0] if first_line else ''}".rstrip())
            if ev.state == "running" and not proj.starting():
                proj.ready_at = time.monotonic()  # "LSP: ready" for a moment
            if ev.state == "crashed":
                more = " (restarting)" if ev.will_restart else ""
                first = (ev.message or "").strip().splitlines()[-1:] or [""]
                self.app.flash(f"Language server {ev.server} crashed{more}. {first[0]}")
            elif ev.state == "missing":
                self.app.flash(f"Language server {ev.server}: {ev.message}")
            if ev.state in ("crashed", "stopped", "missing"):
                for w in self.app.windows:  # an edit it asked for can no longer be answered
                    pane = getattr(w, "edit_preview", None)
                    if pane:
                        pane.server_stopped(ev.server, proj.root)
                for k in [k for k in proj.progress if k[0] == ev.server]:
                    del proj.progress[k]
            self._notify(proj)
        elif isinstance(ev, E.ProgressEvent):
            key = (ev.server, ev.token)
            if ev.kind == "end":
                proj.progress.pop(key, None)
            else:
                old = proj.progress.get(key)
                if old is not None and ev.title is None:  # "report" carries no title
                    ev = E.ProgressEvent(
                        ev.server, ev.token, ev.kind, old.title, ev.message, ev.percentage
                    )
                proj.progress[key] = ev
            self._notify(proj)
        elif isinstance(ev, E.ShowMessageEvent):
            proj.log(ev.server, ev.message.strip())
            if ev.type <= 2:  # error / warning
                self.app.flash(f"{ev.server}: {ev.message}")
            else:
                log.info("%s: %s", ev.server, ev.message)
        elif isinstance(ev, E.LogMessageEvent):
            log.debug("%s: %s", ev.server, ev.message)
            for line in ev.message.strip().splitlines()[-3:]:
                proj.log(ev.server, line)
        elif isinstance(ev, E.ResyncNeededEvent):
            view = proj.docs.get(uri_key(ev.uri))
            if view:
                log.info("resync %s: %s", ev.uri, ev.reason)
                proj.manager.resync(ev.uri, view.GetText(), stamp=view.change_counter)
        elif isinstance(ev, E.ApplyEditRequest):
            frame = self._window_for(proj)
            if frame is not None:
                frame.lsp.features.apply_edit_request(proj, ev)
            else:
                ev.reply(False, "no window to apply the edit")
        elif isinstance(ev, E.ShowMessageRequest):
            self._ask(ev)

    def _window_for(self, proj: ProjectLsp) -> Any:
        """A live window for a server request of ``proj``: one showing its documents, else
        the active one (None: no window is left)."""
        from untitled3000.ui.editor_area import area_of

        for view in proj.docs.values():
            if not view:
                continue
            area = area_of(view)  # a floating window's tab: its main window
            frame = area.frame if area is not None else view.GetTopLevelParent()
            if frame and getattr(frame, "lsp", None) is not None:
                return frame
        return self.app.active_window()

    def _ask(self, ev: E.ShowMessageRequest) -> None:
        import wx

        titles = [a.get("title", "") for a in ev.actions]
        if not titles:
            self.app.flash(f"{ev.server}: {ev.message}")
            ev.reply(None)
            return
        parent = self.app.active_window()
        choice = wx.GetSingleChoice(ev.message, f"{ev.server}", titles, parent=parent)
        ev.reply(next((a for a in ev.actions if a.get("title") == choice), None))

    def _notify(self, proj: ProjectLsp) -> None:
        for cb in list(self.listeners):
            try:
                cb(proj)
            except Exception:
                log.exception("lsp listener failed")
