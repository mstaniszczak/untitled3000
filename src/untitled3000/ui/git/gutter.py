"""Change gutter and conflict blocks of the buffer text."""

from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING

from untitled3000.core.async_bridge import run_async
from untitled3000.core.document import live_view
from untitled3000.ui.editor import git_decor
from untitled3000.ui.git.host import (
    GUTTER_DELAY,
    GitDoc,
    GitHost,
    _compute,
    _in_thread,
)
from untitled3000.ui.git.model import (
    block_replacement,
    decode_blob,
    gutter_marks,
    next_change_line,
)

if TYPE_CHECKING:
    from untitled3000.core.conflicts import Choice, Conflict
    from untitled3000.core.line_changes import LineChange
    from untitled3000.ui.editor.view import EditorView
    from untitled3000.ui.git.hub import RepoState

log = logging.getLogger(__name__)


class GutterMixin(GitHost):
    # -- gutter -----------------------------------------------------------------------------
    def _gutter_visible(self, view: EditorView, doc: GitDoc) -> bool:
        return self.gutter_on() and doc.base is not None and not view.is_large()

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
