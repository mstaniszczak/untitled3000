"""Per-window git bridge: editor views ↔ the app's :class:`~.hub.RepoHub`.

* ``attach(view)`` finds the view's repository (in the background) and keeps a
  :class:`GitDoc` on ``view.git_doc``: the index version of the file (``show("", path)``,
  decoded with the buffer's encoding) and the changes / conflict blocks of the *buffer* text,
  recomputed off the GUI thread 300 ms after the last edit and when the index changes.
  Untracked / ignored files get no gutter (like VS Code); the file tree marks them instead.
* Inline blame of the caret line (``blame --contents`` of the buffer), cached per text
  version, requested only after the typing stopped; only the active tab shows it.
* File tree colours (``Sidebar.decorate``), the status bar branch field, the Changes pane.
* The operations behind the ``git.*`` commands and the pane (stage / unstage / discard per
  file, hunk or lines; commit; branches; fetch / pull / push; diff tabs; conflicts).

The service is imported only after the window is up (``start``), never on the startup path.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Coroutine
from pathlib import Path
from typing import TYPE_CHECKING, Any

import wx
import wx.stc as stc

from untitled3000.core.async_bridge import run_async
from untitled3000.core.document import live_view
from untitled3000.ui.editor import git_decor
from untitled3000.ui.editor.styling import colour
from untitled3000.ui.git.blame import BlameMixin
from untitled3000.ui.git.gutter import GutterMixin
from untitled3000.ui.git.host import (
    BLAME_IDLE,
    GUTTER_DELAY,
    POLL_TICK,
    START_DELAY,
    TREE_COLOURS,
    GitHost,
    _import_service,
    _in_thread,
)
from untitled3000.ui.git.host import TEXT_CONFLICTS as TEXT_CONFLICTS  # re-exported
from untitled3000.ui.git.host import GitDoc as GitDoc
from untitled3000.ui.git.host import has_conflict_markers as has_conflict_markers
from untitled3000.ui.git.model import (
    TreeMarks,
    branch_text,
    gutter_marks,
    path_key,
)
from untitled3000.ui.git.operations import OperationsMixin

if TYPE_CHECKING:
    from untitled3000.core.watch import TreeEvent
    from untitled3000.services.git import StatusEntry
    from untitled3000.ui.editor.view import EditorView
    from untitled3000.ui.git.hub import RepoState
    from untitled3000.ui.git.pane import GitPane
    from untitled3000.ui.main_frame import MainFrame

log = logging.getLogger(__name__)


class GitBridge(GutterMixin, BlameMixin, OperationsMixin, GitHost):
    def __init__(self, frame: MainFrame, pane: GitPane) -> None:
        super().__init__(frame, pane)
        self.hub.listeners.append(self._on_repo_changed)
        self.app.dispatcher.call_later(START_DELAY, self.start)

    # -- lifetime ---------------------------------------------------------------------------
    def start(self) -> None:
        """Import the service off the GUI thread, then attach what is open."""
        if self.closed or not self.frame or self.started:
            return
        app = self.app

        def ready(_: object = None) -> None:
            if self.closed or not self.frame:
                return
            self.started = True
            from untitled3000.ui.git.review_marks import EditorReviewMarks

            self.review = EditorReviewMarks(self)
            self.apply_theme()
            self.project_changed()
            for view in self.frame.views():
                self.attach(view)
            self._poll_timer = app.dispatcher.call_later(POLL_TICK, self._poll)

        if not app.runtime.running:
            return
        run_async(
            app.runtime,
            app.dispatcher,
            _in_thread(_import_service),
            on_done=ready,
            on_error=lambda e: log.warning("git service import failed: %s", e),
        )

    def close(self) -> None:
        self.closed = True
        if self._on_repo_changed in self.hub.listeners:
            self.hub.listeners.remove(self._on_repo_changed)
        for idx in self._indexes:
            if self._on_tree_event in idx.listeners:
                idx.listeners.remove(self._on_tree_event)
        self._indexes.clear()
        if self._poll_timer is not None:
            self._poll_timer.cancel()
            self._poll_timer = None
        if self.review is not None:
            self.review.close()

    def enabled(self) -> bool:
        return self.started and self.hub.enabled()

    def gutter_on(self) -> bool:
        return bool(self.app.settings.get("git.gutter", True))

    def blame_on(self) -> bool:
        if self.blame_override is not None:
            return self.blame_override
        return bool(self.app.settings.get("git.blame_inline", True))

    # -- views ------------------------------------------------------------------------------
    def attach(self, view: EditorView) -> None:
        """Start tracking ``view`` (idempotent; re-attaches after Save As)."""
        if not self.enabled():
            return
        path = view.buffer.path
        doc: GitDoc | None = view.git_doc
        if doc is not None:
            if doc.path == path:
                return
            self.detach(view)
        if path is None:
            return
        self.hub.locate(path, lambda st: self._located(view, path, st))

    def _located(self, view: EditorView, path: Path, st: RepoState | None) -> None:
        view = live_view(view) or view  # the tab may have moved meanwhile
        if st is None or not view or self.closed or view.buffer.path != path:
            return
        if view.git_doc is not None:
            return
        rel = st.relpath(path)
        if rel is None or rel == ".":
            return
        doc = GitDoc(st, path, rel)
        self._bind_edits(view, doc)
        view.git_doc = doc
        doc.had_markers = has_conflict_markers(view.GetText())
        git_decor.define(view, self.app.theme)
        if st.status is not None:
            self._load_base(view, doc)
        self._schedule_gutter(view, doc, 0.0)
        if view is self.frame.active_view():
            self.update_status()
            self.caret_moved(view)
            self.pane.sync()

    def _bind_edits(self, view: EditorView, doc: GitDoc) -> None:
        def on_modified(evt: stc.StyledTextEvent, v: EditorView = view) -> None:
            evt.Skip()
            self._on_modified(v, evt)

        doc.handler = on_modified
        view.Bind(stc.EVT_STC_MODIFIED, on_modified)

    def view_moved(self, old: EditorView, new: EditorView) -> None:
        """``old``'s tab moved to another window as ``new``, a view of the same document
        (``ui/editor/move.py``; ``git_doc`` is the document's). The edit handler and the
        marker / blame styles follow the new view; the gutter marks, the conflict
        highlights and the blame note are document data and stay. Timers and git results
        still on their way find the new view through the document owner (``live_view``)."""
        if self._blame_view is old:
            self._blame_view = new
        doc: GitDoc | None = new.git_doc
        if doc is None:
            self.attach(new)  # a repository lookup still running found the old view gone
            return
        if old and doc.handler is not None:
            old.Unbind(stc.EVT_STC_MODIFIED, handler=doc.handler)
        self._bind_edits(new, doc)
        self.reconfigured(new)

    def detach(self, view: EditorView) -> None:
        doc: GitDoc | None = getattr(view, "git_doc", None)
        if doc is None:
            return
        view.git_doc = None
        for t in (doc.gutter_timer, doc.blame_timer):
            if t is not None:
                t.cancel()
        if view:
            if doc.handler is not None:
                view.Unbind(stc.EVT_STC_MODIFIED, handler=doc.handler)
            git_decor.clear_gutter(view)
            doc.painted = None
            git_decor.show_conflicts(view, ())
            self._set_blame(view, doc, None)
            if self.review is not None:
                self.review.detach(view, doc)
        if self._blame_view is view:
            self._blame_view = None

    def reconfigured(self, view: EditorView) -> None:
        """Settings / theme re-applied to ``view`` (StyleClearAll reset the blame style)."""
        doc: GitDoc | None = view.git_doc
        if doc is None:
            return
        git_decor.define(view, self.app.theme)
        doc.painted = git_decor.show_gutter(
            view, gutter_marks(doc.changes), visible=self._gutter_visible(view, doc)
        )
        git_decor.show_conflicts(view, doc.conflicts)

    def saved(self, view: EditorView) -> None:
        doc: GitDoc | None = view.git_doc
        if doc is None or doc.path != view.buffer.path:
            self.attach(view)
            return
        st = doc.state
        self.hub.refresh(st)
        if self.review is not None:
            self.review.refresh(view, doc)
        entry = self.entry(st, doc.rel)
        if not doc.had_markers and has_conflict_markers(view.GetText()):
            doc.had_markers = True
        if (
            entry is not None
            and entry.conflicted
            and entry.conflict in TEXT_CONFLICTS
            and doc.had_markers
            and bool(self.app.settings.get("git.stage_resolved_on_save", True))
            and not has_conflict_markers(view.GetText())
        ):
            name = doc.path.name
            self.hub.run(
                st,
                st.repo.stage(doc.rel),
                on_done=lambda _: self.frame.set_status_message(
                    f"{name}: conflicts resolved — staged"
                ),
            )

    def views_of(self, st: RepoState) -> list[EditorView]:
        return [v for v in self.frame.views() if v.git_doc is not None and v.git_doc.state is st]

    def _on_modified(self, view: EditorView, evt: stc.StyledTextEvent) -> None:
        doc: GitDoc | None = view.git_doc
        if doc is None:
            return
        doc.edit_time = time.monotonic()
        self._schedule_gutter(view, doc, GUTTER_DELAY)
        if evt.GetLinesAdded():
            doc.painted = None  # the gutter marks moved with their lines
        shown = doc.blame_line
        if shown is not None:
            added = evt.GetLinesAdded()
            if added:  # the annotation moved with its line
                at = view.LineFromPosition(evt.GetPosition())
                if at < shown:
                    doc.blame_line = max(at, shown + added)
            if not doc.blame_stale:
                doc.blame_stale = True
                # not inside Scintilla's modification notification
                self.app.dispatcher.post(lambda: self._clear_stale_blame(view))
        if view is self._blame_view:
            self._schedule_blame(view, doc, BLAME_IDLE)

    # -- repository changes -----------------------------------------------------------------
    def _on_repo_changed(self, st: RepoState) -> None:
        if self.closed or not self.frame:
            return
        if self._seen.get(st.key) == st.version:  # only busy / progress changed
            self.update_status()
            self.pane.repo_changed(st)
            return
        self._seen[st.key] = st.version
        for view in self.views_of(st):
            doc: GitDoc = view.git_doc
            self._load_base(view, doc)
            if self.review is not None:
                self.review.refresh(view, doc)
            head = st.status.branch.oid if st.status is not None else None
            if doc.blame is not None and doc.blame_head != head:
                doc.blame = None  # a commit / checkout changed what the lines belong to
                if view is self._blame_view and doc.blame_line is not None:
                    self._set_blame(view, doc, None)
                    self.caret_moved(view)
        self._marks = None
        self.refresh_tree()
        self.update_status()
        self.pane.repo_changed(st)

    def revalidate(self) -> None:
        """After a workspace switch: catch up with changes made while it was parked."""
        for view in self.frame.views():
            doc: GitDoc | None = view.git_doc
            if doc is not None:
                self._load_base(view, doc)
            else:
                self.attach(view)

    def states(self) -> list[RepoState]:
        """Repositories of this window's tabs and project (the shown workspace)."""
        out: dict[int, RepoState] = {}
        if self.project_state is not None:
            out[id(self.project_state)] = self.project_state
        for v in self.frame.views():
            if v.git_doc is not None:
                out.setdefault(id(v.git_doc.state), v.git_doc.state)
        from untitled3000.ui import diffview

        for tab in diffview.tabs(self.frame):
            if tab.state is not None:
                out.setdefault(id(tab.state), tab.state)
        return list(out.values())

    def current_state(self) -> RepoState | None:
        """The repository of the active tab (an editor or a diff tab), else the project's."""
        view = self.frame.active_view()
        if view is not None and view.git_doc is not None:
            return view.git_doc.state
        from untitled3000.ui import diffview

        tab = diffview.active_tab(self.frame)
        if tab is not None and tab.state is not None:
            return tab.state
        return self.project_state

    def entry(self, st: RepoState, rel: str) -> StatusEntry | None:
        status = st.status
        if status is None:
            return None
        e = status.get(rel)
        if e is None:
            folded = rel.casefold()
            e = next((x for x in status.entries if x.path.casefold() == folded), None)
        return e

    # -- window events ----------------------------------------------------------------------
    def _poll(self) -> None:
        self._poll_timer = None
        if self.closed or not self.frame:
            return
        self._poll_timer = self.app.dispatcher.call_later(POLL_TICK, self._poll)
        interval = float(self.app.settings.get("git.status_poll_seconds", 5) or 0)
        if not self.enabled() or not self.frame.is_active():
            return
        self._look_again()
        if interval > 0:
            self.hub.poll(self.states(), interval, self._tree_watched())

    def _tree_watched(self) -> frozenset[str]:
        """The project's repository when the project's native tree watch covers its whole
        work tree (its changes refresh the status as tree events: the poll may skip it)."""
        from untitled3000.core.fileops import is_inside

        st, root = self.project_state, self.frame.project_root
        pindex = self.frame.project_index
        if (
            st is None
            or root is None
            or not getattr(pindex, "tree_watched", False)
            or not is_inside(st.root, root)
        ):
            return frozenset()
        return frozenset({st.key})

    def activated(self, active: bool) -> None:
        if active and self.enabled():
            self._look_again()
            for st in self.states():
                self.hub.refresh(st)

    def _look_again(self) -> None:
        """The project or a tab found outside a repository a while ago: look again (a
        ``git init`` or clone since then makes the Changes pane and the gutter appear)."""
        root = self.frame.project_root
        if (
            root is not None
            and self.project_state is None
            and self.hub.missing_expired(root, folder=True)
        ):
            self._locate_project(root)
        for view in self.frame.views():
            # attach() asks the hub's cache: cheap, and it also catches a tab whose folder
            # became known as a repository through the project (same folder)
            if view.git_doc is None and view.buffer.path is not None:
                self.attach(view)

    def active_changed(self) -> None:
        """Another tab became active (or another workspace was shown)."""
        view = self.frame.active_view()
        if self._blame_view is not None and self._blame_view is not view:
            self._hide_blame(self._blame_view)
            self._blame_view = None
        if view is not None and view.git_doc is not None:
            self.caret_moved(view)
        self.update_status()
        self.pane.sync()

    def project_changed(self) -> None:
        """The window shows another project (or none)."""
        self.project_state = None
        self._marks = None
        if not self.enabled():
            return
        root = self.frame.project_root
        pindex = self.frame.project_index
        if pindex is not None and pindex not in self._indexes and hasattr(pindex, "listeners"):
            pindex.listeners.append(self._on_tree_event)
            self._indexes.append(pindex)
        sidebar = self.frame.sidebar
        if sidebar is not None:
            sidebar.decorate = self._decorate
        if root is None:
            self.update_status()
            self.pane.sync()
            return
        self._locate_project(root)
        self.revalidate()

    def _locate_project(self, root: Path) -> None:
        def found(st: RepoState | None) -> None:
            if self.frame.project_root != root:
                return
            self.project_state = st
            self._marks = None
            self.refresh_tree()
            self.update_status()
            self.pane.sync()

        self.hub.locate(root, found, folder=True)

    def _on_tree_event(self, ev: TreeEvent) -> None:
        if self.enabled():
            self.hub.refresh_path(ev.path)

    def paths_changed(self, *paths: Path) -> None:
        """Files were created / renamed / deleted by the editor: refresh their repositories'
        status (WSL / network folders send no tree events)."""
        if self.enabled():
            for p in paths:
                self.hub.refresh_path(p)

    def settings_changed(self) -> None:
        if not self.started:
            return
        if not self.hub.enabled():
            for view in self.frame.all_views():
                self.detach(view)
            self.project_state = None
            self._marks = None
            self.refresh_tree()
            self.update_status()
            return
        if not self.blame_on() and self._blame_view is not None:
            self._hide_blame(self._blame_view)
        for view in self.frame.views():
            if view.git_doc is None:
                self.attach(view)
            else:
                self._schedule_gutter(view, view.git_doc, 0.0)
        if self.project_state is None:
            self.project_changed()

    # -- theme / file tree ------------------------------------------------------------------
    def apply_theme(self) -> None:
        theme = self.app.theme
        self._colours = {
            k: colour(theme.color(key, dflt)) for k, (key, dflt) in TREE_COLOURS.items()
        }
        self.pane.apply_theme(theme)
        for view in self.frame.views():
            if view.git_doc is not None:
                self.reconfigured(view)
        self.refresh_tree()

    def tree_colour(self, kind: str) -> wx.Colour | None:
        if not self._colours:
            theme = self.app.theme
            self._colours = {
                k: colour(theme.color(key, dflt)) for k, (key, dflt) in TREE_COLOURS.items()
            }
        return self._colours.get(kind)

    def marks(self) -> TreeMarks:
        """Marks of every repository overlapping the shown project."""
        if self._marks is None:
            marks = TreeMarks()
            root = self.frame.project_root
            rkey = path_key(root) if root is not None else None
            for st in self.hub.repos.values():
                if rkey is None or st.key.startswith(rkey) or rkey.startswith(st.key):
                    marks.update(st.marks)
            self._marks = marks
        return self._marks

    def _decorate(self, path: Path, is_dir: bool) -> wx.Colour | None:
        if not self.enabled():
            return None
        kind = self.marks().kind_of(path, is_dir)
        return self.tree_colour(kind) if kind is not None else None

    def refresh_tree(self) -> None:
        sidebar = self.frame.sidebar
        if sidebar is not None:
            sidebar.decorate = self._decorate
            sidebar.refresh_decorations()

    # -- status bar -------------------------------------------------------------------------
    def update_status(self) -> None:
        frame = self.frame
        if self.closed or not frame or frame.IsBeingDeleted():
            return
        st = self.current_state() if self.enabled() else None
        text = branch_text(st.status, st.merge) if st is not None else ""
        frame.set_git_status(text)
        busy = ""
        if st is not None and st.busy:
            busy = f"{st.busy} {st.progress}".rstrip()
        if busy != self._busy_shown:
            if busy:
                frame.set_status_message(busy, timeout=0)
            elif self._busy_shown and frame.status.GetStatusText(0) == self._busy_shown:
                frame.set_status_message("")
            self._busy_shown = busy

    def show_output(self, text: str, *, error: bool = False) -> None:
        self.pane.show_output(text, error=error)

    # -- helpers for commands ---------------------------------------------------------------
    def file_of(self, view: EditorView | None) -> tuple[RepoState, str] | None:
        """(repository, path) of a tab in a repository; else a status message and None."""
        if not self.enabled():
            self.frame.set_status_message("Git is not available")
            return None
        doc: GitDoc | None = view.git_doc if view is not None else None
        if doc is None:
            self.frame.set_status_message("This file is not in a git repository")
            return None
        return doc.state, doc.rel

    def need_state(self) -> RepoState | None:
        st = self.current_state() if self.enabled() else None
        if st is None:
            self.frame.set_status_message("No git repository here")
        return st

    def run(
        self,
        st: RepoState,
        coro: Coroutine[Any, Any, Any],
        *,
        label: str = "",
        done: str | Callable[[Any], None] | None = None,
        cancellable: bool = False,
        on_error: Callable[[BaseException], None] | None = None,
    ) -> None:
        def ok(result: Any) -> None:
            if callable(done):
                done(result)
            elif done:
                self.frame.set_status_message(done)
            self.app.watcher.poll_all_now()  # discard / checkout changed files on disk

        self.hub.run(st, coro, label=label, on_done=ok, cancellable=cancellable, on_error=on_error)
