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

import asyncio
import logging
import threading
import time
from collections.abc import Callable, Collection, Coroutine
from pathlib import Path
from typing import TYPE_CHECKING, Any

import wx
import wx.stc as stc

from untitled3000.core.async_bridge import Cancellable, run_async
from untitled3000.core.document import live_view
from untitled3000.ui.editor import git_decor
from untitled3000.ui.editor.styling import colour
from untitled3000.ui.git import dialogs
from untitled3000.ui.git.model import (
    TreeMarks,
    blame_text,
    blame_window,
    block_replacement,
    branch_text,
    decode_blob,
    encode_text,
    git_lines,
    gutter_marks,
    hunk_at,
    next_change_line,
    path_key,
    worktree_to_index_line,
)

if TYPE_CHECKING:
    from untitled3000.core.conflicts import Choice, Conflict
    from untitled3000.core.gitdiff import FileDiff
    from untitled3000.core.line_changes import LineChange
    from untitled3000.core.watch import TreeEvent
    from untitled3000.services.git import BlameLine, Progress, StatusEntry
    from untitled3000.ui.editor.view import EditorView
    from untitled3000.ui.git.hub import RepoHub, RepoState
    from untitled3000.ui.git.model import MarkerRuns
    from untitled3000.ui.git.pane import GitPane
    from untitled3000.ui.git.review_marks import EditorReviewMarks
    from untitled3000.ui.main_frame import MainFrame

log = logging.getLogger(__name__)

START_DELAY = 0.6  # s after the window is created: discover repositories, import the service
GUTTER_DELAY = 0.3  # s after the last edit
BLAME_IDLE = 0.6  # s without typing before the buffer is blamed again
BLAME_CARET_DELAY = 0.15  # s after the caret moved to another line (blame not cached yet)
BLAME_PAD = "    "
REVIEW_CHECK_S = 5.0  # s: the longest the commit waits for the unreviewed-hunks count
POLL_TICK = 1.0  # s between checks of the poll timer (refresh interval: git.status_poll_seconds)

TREE_COLOURS = {  # theme key → default (VS Code's git decoration colours)
    "conflicted": ("git_tree_conflicted", "#e4676b"),
    "modified": ("git_tree_modified", "#e2c08d"),
    "deleted": ("git_tree_deleted", "#c74e39"),
    "renamed": ("git_tree_renamed", "#73c991"),
    "added": ("git_tree_added", "#81b88b"),
    "untracked": ("git_tree_untracked", "#73c991"),
    "ignored": ("git_tree_ignored", "#6e7681"),
}
_UNSET = object()


class GitDoc:
    """Git state of one attached view (``EditorView.git_doc``)."""

    def __init__(self, state: RepoState, path: Path, rel: str) -> None:
        self.state = state
        self.path = path
        self.rel = rel
        self.handler: Callable[[stc.StyledTextEvent], None] | None = None
        self.base: str | None = None  # index version of the file (None: not in the index)
        self.base_key: object = _UNSET  # status fingerprint the base was loaded for
        self.base_gen = 0
        self.changes: list[LineChange] = []
        self.conflicts: list[Conflict] = []
        # the buffer had conflict markers while open: removing them all and saving means
        # "resolved" (a binary or modify/delete conflict never has markers)
        self.had_markers = False
        self.computed = -1  # view.change_counter the changes belong to
        # the gutter marks painted now (git_decor.show_gutter); None after a line was added or
        # removed (the marks moved with their lines): the next paint starts over
        self.painted: MarkerRuns | None = None
        self.computing = False
        self.recompute = False
        self.edit_time = 0.0
        self.gutter_timer: Cancellable | None = None
        self.blame: dict[int, BlameLine] | None = None
        self.blame_range: tuple[int, int] | None = None  # lines in blame (None: all of them)
        self.blame_counter = -1
        self.blame_head: str | None = None
        self.blame_timer: Cancellable | None = None
        self.blame_running = False
        self.blame_line: int | None = None  # line showing the annotation
        self.blame_stale = False  # the text changed: the annotation goes away
        # unreviewed-hunk marks (ui/git/review_marks.py)
        self.review_key: object = None  # what the marks shown / being computed belong to
        self.review_gen = 0
        self.review_shown = False
        self.review_cache: Any = None  # HunkCache of the last git diff HEAD
        self.review_job: Any = None  # its running job (a Future)
        self.review_held = 0  # px of the plugin column kept while the tab has unsaved edits


async def _in_thread[T](fn: Callable[..., T], *args: Any) -> T:
    return await asyncio.get_running_loop().run_in_executor(None, fn, *args)


def _compute(base: str | None, text: str, gutter: bool) -> tuple[list[LineChange], list[Conflict]]:
    from untitled3000.core.conflicts import find_conflicts
    from untitled3000.core.line_changes import line_changes

    changes = line_changes(base, text) if gutter and base is not None else []
    conflicts = find_conflicts(text) if "<<<<<<<" in text else []
    return changes, conflicts


class GitBridge:
    def __init__(self, frame: MainFrame, pane: GitPane) -> None:
        self.frame = frame
        self.app = frame.app
        self.hub: RepoHub = frame.app.git
        self.pane = pane
        self.started = False
        self.blame_override: bool | None = None  # git.blame_toggle (this window)
        self.project_state: RepoState | None = None
        self._blame_view: EditorView | None = None
        self._indexes: list[Any] = []  # ProjectIndex objects we listen to
        self._poll_timer: Cancellable | None = None
        self._seen: dict[str, int] = {}  # repository key -> status version handled
        self._marks: TreeMarks | None = None
        self._colours: dict[str, wx.Colour] = {}
        self._busy_shown = ""
        self.review: EditorReviewMarks | None = None  # made in start(), off the startup path
        self.closed = False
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

    # -- gutter -----------------------------------------------------------------------------
    def _gutter_visible(self, view: EditorView, doc: GitDoc) -> bool:
        return self.gutter_on() and doc.base is not None and not view.is_large()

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

    def _clear_stale_blame(self, view: EditorView) -> None:
        view = live_view(view) or view
        doc: GitDoc | None = view.git_doc if view else None
        if doc is not None and doc.blame_stale:
            self._set_blame(view, doc, None)

    def _set_blame(self, view: EditorView, doc: GitDoc, line: int | None, text: str = "") -> None:
        """Show ``text`` at the end of ``line`` (None: no annotation). Touches only the lines
        involved: clearing every line's annotation costs ~a notification per line."""
        old = doc.blame_line
        if old is not None and old != line:
            git_decor.set_blame_line(view, old, "")
        if line is not None and text:
            git_decor.set_blame_line(view, line, text)
            doc.blame_line = line
        else:
            if line is not None:
                git_decor.set_blame_line(view, line, "")
            doc.blame_line = None
        doc.blame_stale = False

    def _schedule_gutter(self, view: EditorView, doc: GitDoc, delay: float) -> None:
        if doc.gutter_timer is None:
            doc.gutter_timer = self.app.dispatcher.call_later(
                delay, lambda: self._gutter_tick(view, doc)
            )

    def _gutter_tick(self, view: EditorView, doc: GitDoc) -> None:
        doc.gutter_timer = None
        view = live_view(view) or view  # the tab may have moved to another window
        if not view or view.git_doc is not doc or self.closed:
            return
        idle = time.monotonic() - doc.edit_time
        if idle < GUTTER_DELAY:
            self._schedule_gutter(view, doc, GUTTER_DELAY - idle)
            return
        if doc.computing:
            doc.recompute = True
            return
        if view.is_large():
            doc.changes, doc.conflicts = [], []
            git_decor.clear_gutter(view)
            doc.painted = None
            if self.review is not None:
                self.review.hide(view, doc)
            return
        text = view.GetText()
        counter = view.change_counter
        base = doc.base
        doc.computing = True

        def done(result: tuple[list[LineChange], list[Conflict]]) -> None:
            nonlocal view
            doc.computing = False
            view = live_view(view) or view
            if not view or view.git_doc is not doc:
                return
            if view.change_counter != counter or doc.base is not base or doc.recompute:
                doc.recompute = False
                self._schedule_gutter(view, doc, 0.0)
                return
            changes, conflicts = result
            doc.changes = changes
            doc.computed = counter
            doc.painted = git_decor.show_gutter(
                view,
                gutter_marks(changes),
                visible=self._gutter_visible(view, doc),
                painted=doc.painted,
            )
            if conflicts != doc.conflicts:
                doc.conflicts = conflicts
                git_decor.show_conflicts(view, conflicts)
            if conflicts:
                doc.had_markers = True
            if self.review is not None:
                self.review.refresh(view, doc)

        def failed(exc: BaseException) -> None:
            doc.computing = False
            log.exception("git gutter failed", exc_info=exc)

        run_async(
            self.app.runtime,
            self.app.dispatcher,
            _in_thread(_compute, base, text, self.gutter_on()),
            on_done=done,
            on_error=failed,
        )

    def base_key(self, st: RepoState, rel: str) -> object:
        """What the file's status says about it (the index version / HEAD it differs from)."""
        return self._base_key(st, rel)

    def _base_key(self, st: RepoState, rel: str) -> object:
        status = st.status
        if status is None:
            return None
        e = self.entry(st, rel)
        if e is None:
            return ("clean", status.branch.oid)
        return (e.kind, e.index, e.worktree, e.oid_index, e.oid_head if e.index != "." else None)

    def _load_base(self, view: EditorView, doc: GitDoc) -> None:
        st = doc.state
        key = self._base_key(st, doc.rel)
        if key == doc.base_key:
            return
        doc.base_key = key
        doc.base_gen += 1
        gen = doc.base_gen
        e = self.entry(st, doc.rel)
        if e is not None and e.kind in ("untracked", "ignored", "unmerged"):
            doc.base = None
            doc.computed = -1
            self._schedule_gutter(view, doc, 0.0)
            return
        rel = e.path if e is not None else doc.rel
        encoding = view.buffer.fmt.encoding

        def done(data: bytes | None) -> None:
            nonlocal view
            view = live_view(view) or view
            if not view or view.git_doc is not doc or doc.base_gen != gen:
                return
            doc.base = decode_blob(data, encoding) if data is not None else None
            doc.computed = -1  # the changes shown belong to the old base
            self._schedule_gutter(view, doc, 0.0)

        run_async(
            self.app.runtime,
            self.app.dispatcher,
            st.repo.show("", rel),
            on_done=done,
            on_error=lambda e: log.warning("git show failed: %s", e),
        )

    # -- blame ------------------------------------------------------------------------------
    def caret_moved(self, view: EditorView) -> None:
        doc: GitDoc | None = view.git_doc
        if doc is None or view is not self.frame.active_view():
            return
        if self._blame_view is not None and self._blame_view is not view:
            self._hide_blame(self._blame_view)
        self._blame_view = view
        if not self.blame_on():
            return
        line = view.GetCurrentLine()
        if line == doc.blame_line and not doc.blame_stale:
            return
        if doc.blame_line is not None:
            self._set_blame(view, doc, None)
        if self._has_blame(view, doc, line):
            self._show_blame(view, doc)
        else:
            self._schedule_blame(view, doc, BLAME_CARET_DELAY)

    @staticmethod
    def _has_blame(view: EditorView, doc: GitDoc, line: int) -> bool:
        """The blame of ``line`` in the current text is known."""
        if doc.blame is None or doc.blame_counter != view.change_counter:
            return False
        rng = doc.blame_range
        return rng is None or rng[0] <= line <= rng[1]

    def _hide_blame(self, view: EditorView) -> None:
        doc: GitDoc | None = view.git_doc if view else None
        if doc is not None:
            if doc.blame_timer is not None:
                doc.blame_timer.cancel()
                doc.blame_timer = None
            if doc.blame_line is not None:
                self._set_blame(view, doc, None)

    def _schedule_blame(self, view: EditorView, doc: GitDoc, delay: float) -> None:
        if doc.blame_timer is None:
            doc.blame_timer = self.app.dispatcher.call_later(
                delay, lambda: self._blame_tick(view, doc)
            )

    def _blame_tick(self, view: EditorView, doc: GitDoc) -> None:
        doc.blame_timer = None
        view = live_view(view) or view
        if not view or view.git_doc is not doc or self.closed or not self.blame_on():
            return
        if view is not self.frame.active_view() or view.is_large():
            return
        caret = view.GetCurrentLine()
        if self._has_blame(view, doc, caret):
            self._show_blame(view, doc)
            return
        idle = time.monotonic() - doc.edit_time
        if idle < BLAME_IDLE:
            self._schedule_blame(view, doc, BLAME_IDLE - idle)
            return
        if doc.blame_running:
            return  # its completion re-checks the version
        e = self.entry(doc.state, doc.rel)
        if e is not None and e.kind in ("untracked", "ignored"):
            doc.blame, doc.blame_range, doc.blame_counter = {}, None, view.change_counter
            return
        text = view.GetText()
        fmt = view.buffer.fmt
        contents = encode_text(("\ufeff" if fmt.bom else "") + text, fmt.encoding)
        counter = view.change_counter
        # long files: only the lines around the caret (W-17); moving out of them asks again
        window = blame_window(text, caret)
        doc.blame_running = True
        head = doc.state.status.branch.oid if doc.state.status is not None else None

        def done(lines: list[BlameLine]) -> None:
            nonlocal view
            doc.blame_running = False
            view = live_view(view) or view
            if not view or view.git_doc is not doc:
                return
            doc.blame = {bl.line: bl for bl in lines}
            doc.blame_range = window
            doc.blame_counter = counter
            doc.blame_head = head
            if self._has_blame(view, doc, view.GetCurrentLine()):
                self._show_blame(view, doc)
            else:
                delay = BLAME_IDLE if counter != view.change_counter else BLAME_CARET_DELAY
                self._schedule_blame(view, doc, delay)

        def failed(exc: BaseException) -> None:
            doc.blame_running = False
            # don't retry until the text changes
            doc.blame, doc.blame_range, doc.blame_counter = {}, None, counter
            log.info("git blame failed: %s", exc)

        run_async(
            self.app.runtime,
            self.app.dispatcher,
            doc.state.repo.blame(doc.rel, contents=contents, lines=git_lines(window, text)),
            on_done=done,
            on_error=failed,
        )

    def _show_blame(self, view: EditorView, doc: GitDoc) -> None:
        if view is not self.frame.active_view() or not self.blame_on() or doc.blame is None:
            return
        line = view.GetCurrentLine()
        text = blame_text(doc.blame.get(line))
        self._set_blame(view, doc, line, BLAME_PAD + text if text else "")

    def toggle_blame(self) -> None:
        self.blame_override = not self.blame_on()
        view = self.frame.active_view()
        if view is None:
            return
        if self.blame_override:
            self.caret_moved(view)
        else:
            self._hide_blame(view)
        self.frame.set_status_message(f"Inline blame {'on' if self.blame_override else 'off'}")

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

    # -- file operations --------------------------------------------------------------------
    def stage(self, st: RepoState, rels: list[str]) -> None:
        self.run(st, st.repo.stage(rels), done=f"Staged {_names(rels)}")

    def unstage(self, st: RepoState, rels: list[str]) -> None:
        self.run(st, st.repo.unstage(rels), done=f"Unstaged {_names(rels)}")

    def discard(self, st: RepoState, rels: list[str], *, confirm: bool = True) -> None:
        """Throw away worktree changes of ``rels`` (untracked ones are deleted)."""
        untracked = [
            r for r in rels if (e := self.entry(st, r)) is not None and e.kind == "untracked"
        ]
        tracked = [r for r in rels if r not in untracked]
        if confirm:
            parts = []
            if tracked:
                parts.append(f"Discard the changes in {_names(tracked)}? This cannot be undone.")
            if untracked:
                parts.append(f"DELETE the untracked file(s) {_names(untracked)} from disk?")
            if not dialogs.confirm(self.frame, "\n\n".join(parts), action="Discard"):
                return
        repo = st.repo
        recorder = self.app.history_recorder

        async def op() -> None:
            for rel in rels:  # local history: the content about to be thrown away (revert)
                await recorder.snapshot_before_revert(repo.abspath(rel))
            if tracked:
                await repo.discard(tracked)
            if untracked:
                await repo.discard(untracked, untracked=True)

        self.run(st, op(), done=f"Discarded {_names(rels)}")

    def apply_selection(
        self,
        st: RepoState,
        fd: FileDiff,
        selection: dict[int, Collection[int] | None],
        action: str,
        *,
        confirm: bool = True,
    ) -> None:
        """Stage / unstage / discard hunks (``None``) or lines of ``fd`` in one patch.

        ``fd`` must come from ``diff()`` (stage, discard) or ``diff(staged=True)`` (unstage)."""
        from untitled3000.core.gitdiff import build_patch

        reverse = action != "stage"
        try:
            patch = build_patch(fd, selection, reverse=reverse)
        except ValueError as e:
            self.frame.show_error(str(e))
            return
        if patch is None:
            self.frame.set_status_message("Nothing to do")
            return
        what = "lines" if any(v is not None for v in selection.values()) else "hunk"
        if action == "discard" and confirm:
            msg = f"Discard the selected {what} in {fd.path}? This cannot be undone."
            if not dialogs.confirm(self.frame, msg, action="Discard"):
                return
        past = {"stage": "Staged", "unstage": "Unstaged", "discard": "Discarded"}[action]
        repo = st.repo
        name = fd.path.rsplit("/", 1)[-1]
        recorder = self.app.history_recorder

        async def op() -> bool:
            # the diff shown may be older than the file (the tree is rebuilt only when the
            # status changes): never stage / discard hunks that are not there any more;
            # the patch is built from the current diff (other hunks may have moved)
            fresh = await repo.current_selection(fd, selection, staged=action == "unstage")
            if fresh is None:
                return False
            now_fd, now_sel = fresh
            now_patch = build_patch(now_fd, now_sel, reverse=reverse)
            if now_patch is not None:
                if action == "discard":  # local history: the file as it is before the hunk goes
                    await recorder.snapshot_before_revert(repo.abspath(fd.path))
                await repo.apply(now_patch, cached=action != "discard")
            return True

        def done(applied: bool) -> None:
            if applied:
                self.frame.set_status_message(f"{past} {what} in {name}")
                return
            self.frame.set_status_message(
                f"{name} changed since its changes were shown: nothing was {past.lower()}; "
                "the list was refreshed, select again"
            )
            self.pane.reload_file(fd.path)

        self.run(st, op(), done=done)

    def hunk_at_caret(self, view: EditorView, action: str, *, confirm: bool = True) -> None:
        """``git.stage_hunk`` / ``unstage_hunk`` / ``discard_hunk``: the hunk at the caret."""
        found = self.file_of(view)
        if found is None:
            return
        st, rel = found
        if view.dirty:
            self.frame.set_status_message("Save the file first: hunks come from the file on disk")
            return
        line = view.GetCurrentLine() + 1
        repo = st.repo

        async def find() -> tuple[FileDiff | None, int | None]:
            unstaged = _first(await repo.diff(rel))
            if action != "unstage":
                return unstaged, hunk_at(unstaged, line) if unstaged is not None else None
            staged = _first(await repo.diff(rel, staged=True))
            if staged is None:
                return None, None
            return staged, hunk_at(staged, worktree_to_index_line(unstaged, line))

        def found_hunk(result: tuple[FileDiff | None, int | None]) -> None:
            fd, idx = result
            if fd is None or idx is None:
                what = "staged change" if action == "unstage" else "change"
                self.frame.set_status_message(f"No {what} at the caret")
                return
            self.apply_selection(st, fd, {idx: None}, action, confirm=confirm)

        self.hub.run(st, find(), on_done=found_hunk, refresh=False)

    def next_change(self, view: EditorView, forward: bool) -> None:
        doc: GitDoc | None = view.git_doc
        target = next_change_line(doc.changes, view.GetCurrentLine(), forward) if doc else None
        if target is None:
            self.frame.set_status_message("No changes")
            return
        target = min(target, view.GetLineCount() - 1)
        view.GotoLine(target)
        view.EnsureVisibleEnforcePolicy(target)
        view.VerticalCentreCaret()

    # -- conflicts --------------------------------------------------------------------------
    def conflicts_of(self, view: EditorView) -> list[Conflict]:
        from untitled3000.core.conflicts import find_conflicts

        return find_conflicts(view.GetText())

    def next_conflict(self, view: EditorView, forward: bool = True) -> None:
        conflicts = self.conflicts_of(view)
        if not conflicts:
            self.frame.set_status_message("No merge conflicts in this file")
            return
        line = view.GetCurrentLine()
        starts = [c.start for c in conflicts]
        if forward:
            target = next((s for s in starts if s > line), starts[0])
        else:
            target = next((s for s in reversed(starts) if s < line), starts[-1])
        view.GotoLine(target)
        view.EnsureVisibleEnforcePolicy(target)
        view.VerticalCentreCaret()
        n = starts.index(target) + 1
        self.frame.set_status_message(f"Conflict {n} of {len(starts)}")

    def accept(self, view: EditorView, choice: Choice) -> bool:
        """Resolve the conflict at the caret with ``choice`` (one undo step)."""
        from untitled3000.core.conflicts import find_conflicts, resolve

        text = view.GetText()
        line = view.GetCurrentLine()
        conflict = next((c for c in find_conflicts(text) if c.start <= line <= c.end), None)
        if conflict is None:
            self.frame.set_status_message("The caret is not inside a merge conflict")
            return False
        if choice == "base" and conflict.base is None:
            self.frame.set_status_message("This conflict has no base section (diff3 style)")
            return False
        replacement = block_replacement(text, conflict, resolve(text, conflict, choice))
        start = view.PositionFromLine(conflict.start)
        end = (
            view.PositionFromLine(conflict.end + 1)
            if conflict.end + 1 < view.GetLineCount()
            else view.GetLength()
        )
        with view.undo_group():
            view.SetTargetRange(start, end)
            view.ReplaceTarget(replacement)
        view.GotoPos(start)
        left = len(find_conflicts(view.GetText()))
        self.frame.set_status_message(
            f"{left} conflict(s) left"
            if left
            else "All conflicts resolved — save to stage the file"
        )
        doc: GitDoc | None = view.git_doc
        if doc is not None:
            self._schedule_gutter(view, doc, 0.0)
        else:
            git_decor.show_conflicts(view, find_conflicts(view.GetText()))
        return True

    # -- diff tabs --------------------------------------------------------------------------
    def diff_file(self, view: EditorView, *, staged: bool = False) -> None:
        found = self.file_of(view)
        if found is None:
            return
        st, rel = found
        e = self.entry(st, rel)
        line = view.GetCurrentLine() + 1 if not staged else None
        self.open_diff(
            st, rel, staged=staged, untracked=e is not None and e.kind == "untracked", line=line
        )
        if view.dirty and not staged:
            self.frame.set_status_message("Diff of the saved file (unsaved changes not included)")

    def open_diff(
        self,
        st: RepoState,
        rel: str,
        *,
        staged: bool,
        untracked: bool = False,
        line: int | None = None,
    ) -> None:
        """The diff of ``rel`` (worktree vs index, or ``staged``: index vs HEAD) in a diff tab
        (``ui/diffview``; ``line``: the cursor goes there), or as text without the diff view
        (``diff.web_view``, no web view engine)."""
        from untitled3000.ui import diffview

        if diffview.enabled(self.app):
            kind = "staged" if staged else "untracked" if untracked else "working"
            diffview.open_git(self.frame, st, rel, kind, line=line)
            return
        self.open_text_diff(st, rel, staged=staged, untracked=untracked)

    def open_text_diff(
        self, st: RepoState, rel: str, *, staged: bool, untracked: bool = False
    ) -> None:
        """Unified diff of ``rel`` in a new read-only tab with the diff syntax."""
        repo = st.repo
        name = rel.rsplit("/", 1)[-1]

        async def text() -> str:
            base = ["--no-color", "--no-ext-diff", "--src-prefix=a/", "--dst-prefix=b/"]
            if untracked:
                out = await repo.git("diff", *base, "--no-index", "--", "/dev/null", rel, ok=(0, 1))
            else:
                extra = ["--cached"] if staged else []
                out = await repo.git("diff", *base, *extra, "--", ":(literal)" + rel)
            return out.stdout.decode("utf-8", "replace")

        def show(diff: str) -> None:
            if not self.frame:
                return
            title = f"{name} ({'staged' if staged else 'diff'})"
            empty = "(no staged changes)\n" if staged else "(no unstaged changes)\n"
            self.open_text_tab(title, diff or empty, syntax="diff")

        self.hub.run(st, text(), on_done=show, refresh=False)

    def open_text_tab(self, title: str, text: str, *, syntax: str = "plain") -> EditorView:
        frame = self.frame
        view = frame.new_file()
        view.buffer.title = title
        view.SetText(text)
        if view.buffer.syntax != syntax:
            view.set_syntax(syntax)
        view.EmptyUndoBuffer()
        view.SetSavePoint()
        view.SetReadOnly(True)
        view.GotoPos(0)
        frame._update_tab(view)
        return view

    # -- commit / branches / remotes --------------------------------------------------------
    def commit(
        self,
        st: RepoState,
        message: str,
        *,
        amend: bool = False,
        on_done: Callable[[str], None] | None = None,
    ) -> None:
        msg = message.strip()
        if not msg and not amend:
            self.show_output("Type a commit message first.", error=True)
            self.frame.set_status_message("Commit: the message is empty")
            return
        if st.running("Committing…"):
            self.frame.set_status_message("Commit: already committing")
            return
        status = st.status
        merging = st.merge is not None and st.merge.operation == "merge" and not st.merge.conflicted
        # concluding a merge whose result equals HEAD (all "theirs" changes dropped) is a
        # real commit: it records the merged branch
        if not amend and status is not None and not status.staged and not merging:
            self.show_output("Nothing is staged: stage files or hunks first.", error=True)
            self.frame.set_status_message("Commit: nothing staged")
            return

        unreviewed: list[int | None] = []  # the staged hunks not marked reviewed (None: skipped)
        warn = bool(
            self.app.settings.get("review.enabled", True)
            and self.app.settings.get("review.warn_on_commit", True)
        )

        async def op() -> str:
            if warn:  # before the commit empties the index; never holds the commit back long
                cancel = threading.Event()
                try:
                    unreviewed.append(
                        await asyncio.wait_for(self._unreviewed_staged(st, cancel), REVIEW_CHECK_S)
                    )
                except Exception:
                    cancel.set()  # stops the hashing thread
                    log.debug("commit: counting the unreviewed staged hunks failed", exc_info=True)
            return await st.repo.commit(msg or None, amend=amend)

        def done(oid: str) -> None:
            self.pane.show_output("")
            text = f"{'Amended' if amend else 'Committed'} {oid[:7]}"
            n = unreviewed[0] if unreviewed else 0
            if n is None:  # not a warning about a hunk: the check was skipped
                text += " — staged diff too large to check for unreviewed hunks"
            elif n:  # a warning: the commit is made anyway
                text += f" — {n} unreviewed hunk{'s' if n != 1 else ''}"
            self.frame.set_status_message(text, 8.0 if n is None or n else 4.0)
            if on_done is not None:
                on_done(oid)

        self.run(st, op(), label="Committing…", done=done)

    async def _unreviewed_staged(self, st: RepoState, cancel: threading.Event) -> int | None:
        """How many staged hunks are not marked reviewed (``review.*``); None: the staged
        diff is too large to check. Runs off the GUI thread, with the state of the project
        loaded on demand."""
        from untitled3000.services.review.reviewed import unreviewed_staged

        diffs = await st.repo.diff(staged=True)
        fallback = str(self.app.settings.get("files.fallback_encoding", "system") or "system")
        counts = await unreviewed_staged(
            self.app.review_state,
            diffs,
            st.repo.root,
            read_index=lambda path: st.repo.show("", path),
            fallback=fallback,
            cancel=cancel,
        )
        return None if counts is None else counts[0]

    def head_message(self, st: RepoState, then: Callable[[str | None], None]) -> None:
        self.hub.run(st, st.repo.head_message(), on_done=then, refresh=False)

    def checkout(self, st: RepoState, name: str) -> None:
        """Switch to branch ``name``; a remote-tracking ``origin/x`` checks out the local
        ``x`` (created to track it when missing)."""
        repo = st.repo

        async def op() -> str:
            branches = await repo.branches()
            local = {b.name for b in branches if not b.is_remote}
            if name in local:
                await repo.checkout(name)
                return name
            remote = next((b for b in branches if b.is_remote and b.name == name), None)
            if remote is not None:
                short = name.split("/", 1)[1] if "/" in name else name
                if short in local:
                    await repo.checkout(short)
                else:
                    await repo.checkout(name, track=True)
                return short
            await repo.checkout(name)  # a tag / commit: git explains what it cannot do
            return name

        self.run(st, op(), label=f"Checking out {name}…", done=lambda b: self._switched(b))

    def _switched(self, branch: str) -> None:
        self.frame.set_status_message(f"Switched to {branch}")

    def create_branch(self, st: RepoState, name: str) -> None:
        self.run(
            st,
            st.repo.create_branch(name),
            label=f"Creating {name}…",
            done=f"Created and switched to {name}",
        )

    def _progress(self, st: RepoState) -> Callable[[Progress], None]:
        dispatcher = self.app.dispatcher
        hub = self.hub

        def on_progress(p: Progress) -> None:  # loop thread
            text = p.phase + (f" {p.percent}%" if p.percent is not None else "")

            def show() -> None:
                if st.busy:
                    st.progress = text
                    hub.notify(st)

            dispatcher.post_latest(("git-progress", st.key), show)

        return on_progress

    def fetch(self, st: RepoState) -> None:
        self.run(
            st,
            st.repo.fetch(all_remotes=True, progress=self._progress(st)),
            label="Fetching…",
            done="Fetched",
            cancellable=True,
        )

    def pull(self, st: RepoState) -> None:
        self.run(
            st,
            st.repo.pull(progress=self._progress(st)),
            label="Pulling…",
            done=lambda out: self._remote_done("Pulled", out),
            cancellable=True,
        )

    def push(self, st: RepoState) -> None:
        status = st.status
        branch = status.branch if status is not None else None
        if branch is not None and branch.head is None:
            self.frame.show_error("Push: HEAD is detached — check out a branch first")
            return
        set_upstream = branch is not None and branch.upstream is None
        coro = st.repo.push(
            branch=branch.head if set_upstream and branch is not None else None,
            set_upstream=set_upstream,
            progress=self._progress(st),
        )
        self.run(st, coro, label="Pushing…", done="Pushed", cancellable=True)

    def _remote_done(self, what: str, output: str) -> None:
        line = next((s.strip() for s in output.splitlines() if s.strip()), "")
        self.frame.set_status_message(f"{what}: {line}" if line else what)

    def cancel(self) -> None:
        st = self.current_state()
        if st is not None:
            self.hub.cancel(st)


def _import_service() -> None:
    import untitled3000.core.conflicts
    import untitled3000.core.line_changes
    import untitled3000.services.git  # noqa: F401  (warm the imports off the GUI thread)


#: conflicts whose file holds conflict markers (modify/delete, added-by-one-side and
#: both-deleted conflicts have none; neither have binary files)
TEXT_CONFLICTS = frozenset({"both_modified", "both_added"})


def has_conflict_markers(text: str) -> bool:
    """Conflict blocks (``<<<<<<<`` to ``>>>>>>>``) in ``text``."""
    from untitled3000.core.conflicts import find_conflicts

    return "<<<<<<<" in text and bool(find_conflicts(text))


def _first(fds: list[FileDiff]) -> FileDiff | None:
    return fds[0] if fds else None


def _names(rels: list[str]) -> str:
    names = [r.rsplit("/", 1)[-1] for r in rels]
    if len(names) <= 3:
        return ", ".join(names)
    return f"{', '.join(names[:2])} and {len(names) - 2} more"
