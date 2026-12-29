"""Per-window LSP bridge: editor views ↔ the project's ``LspManager`` (via ``LspHub``).

* ``attach(view)`` opens the document on the project's servers when a server handles its
  syntax (not for untitled tabs, large files or with ``lsp.enabled`` off) and forwards every
  modification (``EditorView.on_text_changed`` → ``manager.change``; a batch from Undo /
  Redo or Replace All → one ``manager.change_many``); ``detach`` closes it.
  The frame calls these on open / restore / save / syntax change / close / workspace free.
* Diagnostics from the project's ``DiagnosticStore`` become squiggles + gutter markers
  (``ui/editor/decorations.py``), repainted per view shortly after a change. *Extra* stores
  (:meth:`LspBridge.watch_store`: the settings problems, ``ui/settings_problems.py``; the
  plugins' diagnostics, ``ui/plugins/diagnostics.py``) are painted the same way on any view
  of their files — with or without a language server, untitled tabs too
  (:func:`view_uri`: ``untitled:<buffer id>``) — their ranges follow the view's edits until
  the next check, the mouse shows them in a tab without a server, F8 / Shift+F8 walk them
  with the server's (:meth:`LspBridge.problem_store`) and the plugins' are counted in the
  status field.
* The status bar field ``SB_LSP`` shows the active project's servers through their start
  (starting → initializing → ``$/progress`` → ready, ``ui/lsp/status.py``); clicking it
  offers the server details (``show_details``), Problems and a restart.
* Plugins' hover / definition providers (API 1.2.0, ``ui/plugins/providers.py``) and
  completion providers (API 1.3.0) are asked next to the servers (``features.py``
  merges); a tab without a server watches the mouse only while a hover provider applies
  to it (:meth:`LspBridge.sync_plugin_hover`). Every tab reports its typed characters
  (:meth:`LspBridge.char_typed`), so a completion provider works without a server too.
* Servers start when the first document of their language is attached — after the first
  paint, never blocking: requests wait for a starting server inside the manager, the
  Outline uses the editor's own parser until the server is ready.

Positions to and from the manager are UTF-8 ``(line, byte column)`` (docs/dev/lsp.md).
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from untitled3000.core.async_bridge import run_async
from untitled3000.core.disposable import Disposable
from untitled3000.core.document import live_view
from untitled3000.core.fileops import is_inside
from untitled3000.core.paths import find_project_folder, is_broad_folder, path_key
from untitled3000.core.textpos import Pos
from untitled3000.services.lsp.uris import path_to_uri, uri_key, uri_to_path
from untitled3000.ui.editor import decorations, tips

if TYPE_CHECKING:
    from untitled3000.core.diagnostics import Diagnostic, DiagnosticStore
    from untitled3000.ui.editor.view import EditorView, TextEdit
    from untitled3000.ui.lsp.features import LspFeatures
    from untitled3000.ui.lsp.hub import LspHub, ProjectLsp
    from untitled3000.ui.main_frame import MainFrame

log = logging.getLogger(__name__)

UNTITLED = "untitled:"  # URI of an untitled tab in the extra stores: untitled:<buffer id>


def view_uri(view: EditorView) -> str:
    """The URI of ``view``'s text in the extra stores: its file, or ``untitled:<id>``."""
    path = view.buffer.path
    return path_to_uri(path) if path is not None else f"{UNTITLED}{view.buffer.id}"


@dataclass
class ViewDoc:
    """LSP state of one attached view (``EditorView.lsp_doc``)."""

    project: ProjectLsp
    uri: str
    language: str
    path: Path

    @property
    def manager(self) -> Any:
        return self.project.manager


class LspBridge:
    def __init__(self, frame: MainFrame) -> None:
        self.frame = frame
        self.hub: LspHub = frame.app.lsp
        self._store_subs: dict[int, Disposable] = {}  # id(project) → subscription
        self.extra_stores: list[DiagnosticStore] = []  # not per project (settings, plugins)
        self.counted_stores: list[DiagnosticStore] = []  # extra stores in the status counts
        self._extra_subs: list[Disposable] = []
        self.native_hovers: list[Any] = []  # in-process hover sources (see add_native_hover)
        self.native_actions: list[Any] = []  # in-process code-action sources
        self.hub.listeners.append(self._on_project_state)
        self._features: LspFeatures | None = None
        self._status_timer: Any = None  # re-render of the status field (dots, "ready")
        self._tick = 0
        self._starting: dict[int, bool] = {}  # id(project) → had servers starting
        # outside files: folder key → the project folder it lies in (None: none of its own),
        # and the views waiting while a folder is looked at (``root_for``)
        self._own_roots: dict[str, Path | None] = {}
        self._finding: dict[str, list[EditorView]] = {}
        #: its own threads: a marker look-up on a slow share must not queue behind (or
        #: starve with) the editor's other background jobs in the default pool
        self._lookups = concurrent.futures.ThreadPoolExecutor(2, thread_name_prefix="u3k-own-root")
        frame.symbols.lsp = self.document_symbols  # Outline pane + Goto "@"
        from untitled3000.ui.lsp.hub import warm_up

        app = frame.app

        def warm() -> None:
            if app.runtime.running and self.frame:  # not after shutdown (short test runs)
                app.runtime.run_blocking(warm_up)  # import the LSP stack off the GUI thread

        app.dispatcher.call_later(1.0, warm)

    @property
    def features(self) -> LspFeatures:
        """Completion, hover, navigation … (created on first use: keeps startup lean)."""
        if self._features is None:
            from untitled3000.ui.lsp.features import LspFeatures

            self._features = LspFeatures(self.frame, self)
        return self._features

    def completion_visible(self) -> bool:
        return self._features is not None and self._features.completion_visible()

    def dismiss(self) -> None:
        if self._features is not None:
            self._features.dismiss()

    def caret_moved(self, view: EditorView) -> None:
        if self._features is not None:
            self._features.caret_moved(view)

    def char_typed(self, view: EditorView, key: int) -> None:
        """A character typed in any tab (``EditorView.on_char_typed``): the triggers of its
        language server and of the plugins' completion providers (``features.py``)."""
        if (
            self._features is None
            and view.lsp_doc is None
            and not self.plugin_providers("completion", view)
        ):
            return  # nothing completes here: keep the features unloaded
        self.features.char_typed(view, key)

    def hide_popups(self) -> None:
        """Completion list, signature and hover tips (project switch, window deactivated)."""
        if self._features is not None:
            self._features.dismiss()
            self._features.hide_hover()

    # -- documents --------------------------------------------------------------------------
    def root_for(self, path: Path) -> tuple[Path, bool] | None:
        """``(root, loose)`` of the servers a file talks to (``hub.servers_root``): the
        window's project's — also for a file from outside it (a search result, a file next
        to the project) unless that file lies in a project of its own (its own ``.venv``,
        ``pyproject.toml`` …: that folder's servers) — and without a project the file's own
        folder. None while the outside file's folder is still being looked at (off the GUI
        thread, once per folder): :meth:`attach` runs again when that is known."""
        from untitled3000.ui.lsp.hub import servers_root

        project = self.frame.project_root
        own: Path | None = None
        if project is not None and not is_inside(path, project):
            key = path_key(path.parent)
            if key not in self._own_roots:
                return None
            own = self._own_roots[key]
        return servers_root(path, project, own)

    def _find_own_root(self, view: EditorView, folder: Path) -> None:
        """Look for the project folder of ``folder`` in the background (marker files: one
        ``stat`` each, slow on WSL / network shares), then attach ``view`` (and every other
        view that waited for the same folder)."""
        key = path_key(folder)
        waiting = self._finding.get(key)
        if waiting is not None:
            if view not in waiting:
                waiting.append(view)
            return
        self._finding[key] = [view]
        app = self.frame.app

        async def work() -> Path | None:
            loop = asyncio.get_running_loop()
            return await loop.run_in_executor(self._lookups, find_project_folder, folder)

        def finish(own: Path | None) -> None:
            self._own_roots[key] = own
            views = self._finding.pop(key, [])
            if not self.frame:
                return
            for waited in views:
                v = live_view(waited)  # the tab may have moved to another window meanwhile
                if v is not None and v.lsp_doc is None:
                    self.attach(v)

        def failed(exc: BaseException) -> None:
            log.warning("looking for the project of %s failed: %s", folder, exc)
            finish(None)

        run_async(app.runtime, app.dispatcher, work(), on_done=finish, on_error=failed)

    def single_file(self, path: Path) -> bool:
        """A file without a project whose folder is too broad to be a workspace (the home
        folder, a drive root …): its servers start without one (review W-20: they indexed
        the whole home folder)."""
        return self.frame.project_root is None and is_broad_folder(path.parent)

    def wants(self, view: EditorView) -> bool:
        path = view.buffer.path
        return (
            path is not None
            and self.hub.enabled()
            and self.hub.handles(view.buffer.syntax, path)
            and not view.is_large()
        )

    def attach(self, view: EditorView) -> None:
        """Open ``view``'s document on its project's servers (idempotent; re-opens when the
        path or syntax changed)."""
        doc: ViewDoc | None = view.lsp_doc
        path = view.buffer.path
        if doc is not None and (doc.path != path or doc.language != view.buffer.syntax):
            self.detach(view)
            doc = None
        if doc is not None or not self.wants(view):
            if doc is None:
                self.repaint(view)  # an extra store's diagnostics (settings files)
                self.sync_plugin_hover(view)
            return
        assert path is not None
        where = self.root_for(path)
        if where is None:  # an outside file: its folder's project is looked for first
            self._find_own_root(view, path.parent)
            self.repaint(view)
            self.sync_plugin_hover(view)
            return
        root, loose = where
        proj = self.hub.project(root, loose=loose, single_file=self.single_file(path))
        uri = path_to_uri(path)
        doc = ViewDoc(proj, uri, view.buffer.syntax, path)
        view.lsp_doc = doc
        self.hub.doc_opened(proj, uri, view)
        proj.manager.open(uri, doc.language, view.GetText(), stamp=view.change_counter)
        view.on_text_changed = self._on_text_changed
        self.features.view_attached(view)
        self._watch_store(proj)
        decorations.define(view, self.frame.app.theme)
        tips.define(view, self.frame.app.theme)
        self.repaint(view)
        self.sync_problems()
        self.update_status()
        self._review_changed((uri,))  # a diff tab's "not checked" label

    def detach(self, view: EditorView) -> None:
        doc: ViewDoc | None = getattr(view, "lsp_doc", None)
        if doc is None:
            return
        view.lsp_doc = None
        view.on_text_changed = None
        self.features.view_detached(view)
        if view:
            decorations.clear(view)
            self.repaint(view)
            self.sync_plugin_hover(view)  # plugins' hovers go on without the server
        self.hub.doc_closed(doc.project, doc.uri, view)  # closes it on the servers if last
        self.sync_problems()
        self.update_status()
        self._review_changed((doc.uri,))

    def view_moved(self, old: EditorView, new: EditorView) -> None:
        """``old``'s tab moved to another window as ``new``, a view of the same document
        (``ui/editor/move.py``; ``lsp_doc`` is the document's). The document stays open on
        its servers - no didClose / didOpen; the edit hook, the hover and the indicator
        styles follow the new view. Diagnostics are indicators: document data, still
        painted."""
        if old:
            old.on_text_changed = None
            if self._features is not None:
                self._features.view_detached(old)
        doc: ViewDoc | None = new.lsp_doc
        theme = self.frame.app.theme
        if doc is None:
            if new.extra_marks:
                decorations.define(new, theme)
                tips.define(new, theme)
            self.attach(new)  # an extra store's diagnostics, plugins' hover, a late root
            return
        self.hub.doc_moved(doc.project, doc.uri, old, new)
        new.on_text_changed = self._on_text_changed
        self.features.view_attached(new)
        decorations.define(new, theme)
        tips.define(new, theme)
        self.repaint(new)
        self.update_status()

    # -- plugin providers (API 1.2.0) -------------------------------------------------------
    def plugin_providers(self, kind: str, view: EditorView) -> list[Any]:
        """The plugins' hover / definition providers for ``view`` (``[]`` at once when no
        plugin registered one) — ``ui/plugins/providers.ProviderEntry``."""
        host = getattr(self.frame.app, "plugins", None)
        if host is None:
            return []
        return host.provider_hub.entries(kind, view, self.frame.project_root)

    def sync_plugin_hover(self, view: EditorView) -> None:
        """A tab without a language server watches the mouse only while a plugin's hover
        provider applies to it or it shows an extra store's diagnostics (no dwell events
        otherwise)."""
        if not view or view.lsp_doc is not None:
            return
        if (
            self.plugin_providers("hover", view)
            or self._extra_diagnostics(view)
            or self.native_hover_applies(view)
        ):
            self.features.bind_hover(view)
        elif view.hover_bound and self._features is not None:
            self._features.unbind_hover(view)

    def add_native_hover(self, source: Any) -> Disposable:
        """Register an in-process hover source (a built-in feature, not a plugin): an object
        with ``applies(view) -> bool`` and ``hover_markdown(view, byte_offset) -> str`` ("" =
        nothing), both cheap and called on the GUI thread. Its text joins the language
        server's and the plugins' hovers, under the header ``source.label``."""
        self.native_hovers.append(source)
        if hasattr(self.frame, "workspace"):  # not while the window is being built
            self.plugin_hover_changed()

        def remove() -> None:
            if source in self.native_hovers:
                self.native_hovers.remove(source)
                self.plugin_hover_changed()

        return Disposable(remove)

    def add_native_actions(self, source: Any) -> Disposable:
        """Register an in-process code-action source (a built-in feature): an object with
        ``code_actions(view, start, end) -> list[(title, run)]`` (byte offsets of the
        selection; cheap, GUI thread). Its actions are listed first in *Code Actions…*, also
        in a tab without a language server."""
        self.native_actions.append(source)

        def remove() -> None:
            if source in self.native_actions:
                self.native_actions.remove(source)

        return Disposable(remove)

    def native_code_actions(
        self, view: EditorView, start: int, end: int
    ) -> list[tuple[str, Callable[[], None]]]:
        out: list[tuple[str, Callable[[], None]]] = []
        for source in list(self.native_actions):
            try:
                out.extend(source.code_actions(view, start, end))
            except Exception:
                log.exception("code-action source failed")
        return out

    def native_hover_applies(self, view: EditorView) -> bool:
        return any(s.applies(view) for s in self.native_hovers)

    def plugin_hover_changed(self) -> None:
        """Hover providers were registered or removed: every tab decides again."""
        if not self.frame:
            return
        for view in self.frame.all_views():
            self.sync_plugin_hover(view)

    def saved(self, view: EditorView) -> None:
        doc: ViewDoc | None = view.lsp_doc
        if doc is not None and doc.path == view.buffer.path and doc.language == view.buffer.syntax:
            doc.manager.save(doc.uri)
        else:
            self.attach(view)

    def reconfigured(self, view: EditorView) -> None:
        """Settings / theme / syntax re-applied: re-define styles, re-open on syntax change."""
        if view.lsp_doc is not None and not self.wants(view):  # lsp.enabled off, large …
            self.detach(view)
            return
        if view.lsp_doc is not None or view.extra_marks:
            decorations.define(view, self.frame.app.theme)
            tips.define(view, self.frame.app.theme)
        self.attach(view)

    def settings_changed(self) -> None:
        for view in self.frame.all_views():
            if view.lsp_doc is not None and not self.wants(view):
                self.detach(view)
            else:
                self.attach(view)

    def _on_text_changed(self, view: EditorView, edits: list[TextEdit]) -> None:
        doc: ViewDoc | None = view.lsp_doc
        if doc is not None:
            if len(edits) == 1:
                doc.manager.change(doc.uri, *edits[0], stamp=view.change_counter)
            else:  # Undo / Redo, Replace All: one thread hop for all of them
                doc.manager.change_many(doc.uri, edits, stamp=view.change_counter)
            self.features.text_changed(view)
        uri = self._extra_uri(view)
        if uri is not None:
            for store in self.extra_stores:
                if store.get(uri):
                    for line, col, d, i in edits:  # squiggles stay on their keys
                        store.shift(uri, Pos(line, col), d, i)

    def document_symbols(self, view: EditorView) -> concurrent.futures.Future[Any] | None:
        """Future of ``core.symbols.Symbol`` objects from the server, or None (no server)."""
        doc: ViewDoc | None = view.lsp_doc
        if doc is None or doc.project.starting():
            return None  # still starting: the Outline uses the editor's own parser meanwhile
        from untitled3000.core.symbols import from_document_symbols

        out: concurrent.futures.Future[Any] = concurrent.futures.Future()
        raw = doc.manager.document_symbols(doc.uri)

        def done(f: concurrent.futures.Future[Any]) -> None:
            if f.cancelled():
                out.cancel()
            elif f.exception() is not None:
                out.set_exception(f.exception())  # type: ignore[arg-type]
            else:
                try:
                    out.set_result(from_document_symbols(f.result()))
                except Exception as e:
                    out.set_exception(e)

        raw.add_done_callback(done)
        return out

    # -- diagnostics ------------------------------------------------------------------------
    def _watch_store(self, proj: ProjectLsp) -> None:
        if id(proj) in self._store_subs:
            return
        self._store_subs[id(proj)] = proj.store.subscribe(
            lambda uris, p=proj: self._diagnostics_changed(p, uris)
        )

    def _diagnostics_changed(self, proj: ProjectLsp, uris: frozenset[str]) -> None:
        keys = {uri_key(u) for u in uris}
        for view in self.frame.all_views():
            doc: ViewDoc | None = view.lsp_doc
            if doc is not None and doc.project is proj and uri_key(doc.uri) in keys:
                self._repaint_soon(view)
        self._status_soon()
        self._review_changed(uris)

    def _review_changed(self, uris: Iterable[str]) -> None:
        """Tell the diff tabs' diagnostics (``ui/review_diagnostics.py``; None until a diff
        tab asked) that these files (URIs: it keys them like the stores) changed — called on
        every shifting edit, a lookup there."""
        source = getattr(self.frame.app, "_review_diagnostics", None)
        if source is not None:
            source.stores_changed(uris)

    def _repaint_soon(self, view: EditorView) -> None:
        """Repaint ``view``'s diagnostics once per GUI turn - in the view that shows its
        document then (a tab moved meanwhile: ui/editor/move.py), never a retired one."""
        key = ("lsp-diag", id(getattr(view, "owner", view)))
        self.frame.app.dispatcher.post_latest(key, lambda: self.repaint(live_view(view) or view))

    def _status_soon(self) -> None:
        """Update the status field once per GUI turn: a server publishes the diagnostics of
        a whole workspace file by file (review W-10)."""
        self.frame.app.dispatcher.post_latest(("lsp-status", id(self)), self.update_status)

    # -- extra stores (settings problems) ---------------------------------------------------
    def watch_store(self, store: DiagnosticStore, *, counted: bool = False) -> None:
        """Paint ``store``'s diagnostics on the views of its files (any view, attached to a
        language server or not); ``counted``: its errors / warnings join the status field's
        counts (the plugins' diagnostics)."""
        if any(s is store for s in self.extra_stores):
            return
        self.extra_stores.append(store)
        if counted:
            self.counted_stores.append(store)
        self._extra_subs.append(store.subscribe(self._extra_changed))

        def paint() -> None:  # a turn later: also called while the window is being built
            if self.frame and hasattr(self.frame, "workspace"):
                for view in self.frame.all_views():
                    self.repaint(view)

        self.frame.app.dispatcher.post(paint)

    def _extra_uri(self, view: EditorView) -> str | None:
        if not self.extra_stores:
            return None
        doc: ViewDoc | None = view.lsp_doc
        return doc.uri if doc is not None else view_uri(view)

    def _extra_diagnostics(self, view: EditorView) -> list[Diagnostic]:
        uri = self._extra_uri(view)
        if uri is None:
            return []
        return [d for store in self.extra_stores for d in store.get(uri)]

    def _extra_changed(self, uris: frozenset[str]) -> None:
        keys = {uri_key(u) for u in uris}
        self._review_changed(uris)
        for view in self.frame.all_views():
            uri = self._extra_uri(view)
            if uri is not None and uri_key(uri) in keys:
                if view.on_text_changed is None:
                    view.on_text_changed = self._on_text_changed  # edits move them from now
                self._repaint_soon(view)
        if self.counted_stores:
            self._status_soon()

    def repaint(self, view: EditorView) -> None:
        if not view:
            return
        doc: ViewDoc | None = view.lsp_doc
        diags = list(doc.project.store.get(doc.uri)) if doc is not None else []
        extra = self._extra_diagnostics(view)
        if doc is None:
            if not extra and not view.extra_marks:
                return  # nothing painted, nothing to paint
            if extra and not view.extra_marks:
                decorations.define(view, self.frame.app.theme)
                tips.define(view, self.frame.app.theme)
            if view.extra_marks != bool(extra):
                view.extra_marks = bool(extra)
                self.sync_plugin_hover(view)  # the mouse shows them (or stops)
            if extra and view.on_text_changed is None:
                view.on_text_changed = self._on_text_changed  # edits move the squiggles
        marks = [
            (
                view.offset_of(d.range.start),
                view.offset_of(d.range.end),
                int(d.severity),
                d.unnecessary,
            )
            for d in (*diags, *extra)
        ]
        decorations.show(view, marks)

    def diagnostics_at(self, view: EditorView, pos: Pos) -> list[Any]:
        doc: ViewDoc | None = view.lsp_doc
        out: list[Any] = doc.project.store.at(doc.uri, pos) if doc is not None else []
        uri = self._extra_uri(view)
        if uri is not None:
            for store in self.extra_stores:
                out += store.at(uri, pos)
        return out

    def problem_store(self) -> DiagnosticStore | None:
        """What F8 / Shift+F8 walk: the active project's diagnostics and the extra stores'
        (one merged snapshot when there are several); None: no store at all."""
        from untitled3000.core.diagnostics import DiagnosticStore

        proj = self.active_project()
        stores = [proj.store] if proj is not None else []
        stores += [s for s in self.extra_stores if len(s)]
        if not stores:
            return None
        return stores[0] if len(stores) == 1 else DiagnosticStore.merged(stores)

    def problem_uri(self, view: EditorView) -> str | None:
        """``view``'s URI in :meth:`problem_store` (None: it can have no problems)."""
        doc: ViewDoc | None = view.lsp_doc
        if doc is not None:
            return doc.uri
        return self._extra_uri(view)

    def open_uri(self, uri: str, start: Pos, end: Pos | None = None, *, focus: bool = True) -> None:
        """Show a problem's place: a file (opened when needed) or an untitled tab."""
        if not uri.startswith(UNTITLED):
            path = uri_to_path(uri)
            if path is not None:
                self.frame.open_at(path, start, end, focus=focus)
            return
        view = self.untitled_view(uri)
        if view is None:
            return
        if focus:
            self.frame.focus_view(view)
        else:
            self.frame.select_view(view)
        a = view.offset_of(start)
        b = view.offset_of(end) if end is not None else a
        view.EnsureVisibleEnforcePolicy(view.LineFromPosition(a))
        view.set_selections([(a, b)])
        view.VerticalCentreCaret()

    def untitled_view(self, uri: str) -> EditorView | None:
        """This window's untitled tab of ``untitled:<buffer id>``."""
        for view in self.frame.all_views():
            if view.buffer.path is None and view_uri(view) == uri:
                return view
        return None

    def active_project(self) -> ProjectLsp | None:
        view = self.frame.active_view()
        if view is not None and view.lsp_doc is not None:
            return view.lsp_doc.project
        return self.hub.project_of(self.frame.project_root)

    def sync_problems(self) -> None:
        proj = self.active_project()
        pane = self.frame.problems
        if proj is None:
            if pane.store is not None and self.frame.project_root is None:
                pane.set_store(None)
            return
        if pane.store is not proj.store:
            pane.set_store(proj.store, str(proj.root))

    # -- status -----------------------------------------------------------------------------
    def _on_project_state(self, proj: ProjectLsp) -> None:
        if self.frame:
            starting = bool(proj.starting())
            if self._starting.get(id(proj)) and not starting:
                self._servers_ready(proj)
            self._starting[id(proj)] = starting
            self.update_status()
            if not proj.docs:  # released: forget its store subscription
                self._starting.pop(id(proj), None)
                sub = self._store_subs.pop(id(proj), None)
                if sub is not None:
                    sub.dispose()

    def _servers_ready(self, proj: ProjectLsp) -> None:
        """Every server of ``proj`` is up: the Outline switches to the server's symbols."""
        view = self.frame.active_view()
        if view is not None and view.lsp_doc is not None and view.lsp_doc.project is proj:
            self.frame.symbols.forget(view)
            self.frame.outline.refresh()

    def update_status(self) -> None:
        frame = self.frame
        if not frame or frame.IsBeingDeleted():
            return
        proj = self.active_project()
        st = proj.status(tick=self._tick) if proj is not None else None
        text = st.text if st is not None else ""
        counts = [proj.store.counts()] if proj is not None else []
        counts += [s.counts() for s in self.counted_stores]
        if counts:
            c = sum(counts[1:], counts[0])
            if c.errors or c.warnings:
                text = f"✕ {c.errors}  ⚠ {c.warnings}   {text}".rstrip()
        frame.set_lsp_status(text)
        if self._status_timer is not None:
            self._status_timer.cancel()
            self._status_timer = None
        if st is not None and st.refresh_in is not None:

            def again() -> None:
                self._status_timer = None
                self._tick += 1
                self.update_status()

            self._status_timer = frame.app.dispatcher.call_later(st.refresh_in, again)

    def status_menu(self) -> list[tuple[str, str]]:
        """Click on the LSP status field: (label, command id)."""
        entries = [
            ("Language Servers…", "lsp.show_servers"),
            ("Problems", "view.show_problems"),
            ("Restart Language Servers", "lsp.restart_servers"),
        ]
        proj = self.active_project()
        root = proj.root if proj is not None else self.frame.project_root
        if root is not None:
            entries += self.hub.extra_menu(root)
        return entries

    def show_details(self) -> None:
        """The active project's servers (state, pid, command, version, log, stderr) in a
        read-only tab — what to look at when a server does not start or misbehaves."""
        frame = self.frame
        proj = self.active_project()
        if proj is None:
            frame.set_status_message("No language server runs for this project (yet)")
            return
        from untitled3000.ui.lsp.status import details_text

        def arrived(f: concurrent.futures.Future[Any]) -> None:
            def show() -> None:
                if not frame:
                    return
                try:
                    servers = f.result()
                except Exception as e:
                    frame.show_error(f"Language server details: {e}")
                    return
                text = details_text(
                    str(proj.root),
                    servers,
                    progress=list(proj.progress.values()),
                    logs=proj.logs,
                    messages={k: v.message for k, v in proj.states.items()},
                    extra=self.hub.extra_details(proj.root),
                )
                view = frame.new_file()
                view.buffer.title = "Language Servers"
                view.SetText(text)
                view.SetSavePoint()
                view.EmptyUndoBuffer()
                view.SetReadOnly(True)
                frame._update_tab(view)

            frame.app.dispatcher.post(show)

        proj.manager.describe().add_done_callback(arrived)

    def active_changed(self) -> None:
        self.hide_popups()
        self.sync_problems()
        self.update_status()

    def close(self) -> None:
        self._lookups.shutdown(wait=False, cancel_futures=True)
        if self._status_timer is not None:
            self._status_timer.cancel()
            self._status_timer = None
        for sub in (*self._store_subs.values(), *self._extra_subs):
            sub.dispose()
        self._store_subs.clear()
        self._extra_subs.clear()
        if self._on_project_state in self.hub.listeners:
            self.hub.listeners.remove(self._on_project_state)
