"""Unreviewed hunks in the editor: a dot in the gutter and a bar on the minimap at the
first line of each hunk of the file (working tree ↔ HEAD) that is not marked reviewed.

It rides on the git bridge (``ui/git/bridge.py``): it runs after the change gutter was
painted, when the repository status changed, on save, when a mark changed
(``registry.changed("reviewed")``) and when ``review.enabled`` / ``review.editor_marks``
change — never on the keystroke path. The hunks come from ``git diff HEAD`` of the saved
file, so a tab with unsaved edits shows none (the lines would not match the disk); the keys
of the hunks are the ones the diff tab and the commit warning use
(``services/review/reviewed.py``, one implementation). The gutter dot is a cell of the plugin
margin (owner ``("untitled3000", "review")``, ``ui/plugins/margins.py``), the minimap bar an
indicator (``ui/editor/review_decor.py``). A result that arrives after the file changed again
is dropped. A file with no change against HEAD, outside a repository, untracked or large costs
nothing.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any

from untitled3000.core.async_bridge import run_async
from untitled3000.core.document import live_view
from untitled3000.core.plugin_marks import MarginMark
from untitled3000.ui.editor import review_decor
from untitled3000.ui.plugins import margins

if TYPE_CHECKING:
    from pathlib import Path

    from untitled3000.ui.editor.view import EditorView
    from untitled3000.ui.git.bridge import GitBridge, GitDoc

log = logging.getLogger(__name__)

OWNER: margins.Owner = ("untitled3000", "review")
DOT = "●"
TIP = "Not reviewed — Ctrl+K Ctrl+M in the diff tab"
#: statuses of a file that has no diff against HEAD worth marking
SKIPPED_KINDS = ("untracked", "ignored", "unmerged")


def enabled(settings: Any) -> bool:
    """The editor marks are on: ``review.enabled`` and ``review.editor_marks``."""
    return bool(settings.get("review.enabled", True)) and bool(
        settings.get("review.editor_marks", True)
    )


async def _read(path: Path) -> bytes | None:
    def read() -> bytes | None:
        try:
            return path.read_bytes()
        except OSError:
            return None

    return await asyncio.to_thread(read)


class EditorReviewMarks:
    """One per window's :class:`~untitled3000.ui.git.bridge.GitBridge`."""

    def __init__(self, bridge: GitBridge) -> None:
        self.bridge = bridge
        self.app = bridge.app
        self._providers_sub: Any = None
        self._settings_sub = self.app.settings.subscribe(self._on_settings)
        self._on = enabled(self.app.settings)

    # -- lifetime ---------------------------------------------------------------------------
    def close(self) -> None:
        self._settings_sub.dispose()
        if self._providers_sub is not None:
            self._providers_sub.dispose()
            self._providers_sub = None

    def _on_settings(self, changed: set[str]) -> None:
        if not changed & {"review.enabled", "review.editor_marks"}:
            return
        self._on = enabled(self.app.settings)
        self.refresh_all(force=True)

    def _on_marks_changed(self, pid: str | None) -> None:
        if pid in (None, "reviewed"):
            self.refresh_all(force=True)

    def _listen(self) -> None:
        """Follow the marks (the diff tabs' provider registry); made on first use."""
        if self._providers_sub is None:
            self._providers_sub = self.app.review_providers.subscribe(self._on_marks_changed)

    # -- what to show -----------------------------------------------------------------------
    def refresh_all(self, *, force: bool = False) -> None:
        bridge = self.bridge
        if bridge.closed or not bridge.started:
            return
        for view in bridge.frame.views():
            doc: GitDoc | None = view.git_doc
            if doc is not None:
                self.refresh(view, doc, force=force)

    def refresh(self, view: EditorView, doc: GitDoc, *, force: bool = False) -> None:
        """Bring ``view``'s marks up to date (a job off the GUI thread when needed)."""
        bridge = self.bridge
        if bridge.closed or not view:
            return
        if not self._on:
            self.hide(view, doc)
            return
        st = doc.state
        if view.dirty or view.is_large() or st.status is None:  # cheap: while typing, no lookup
            self.hide(view, doc)
            return
        entry = bridge.entry(st, doc.rel)
        if entry is None or entry.kind in SKIPPED_KINDS:
            self.hide(view, doc)
            return
        key = (view.change_counter, bridge.base_key(st, doc.rel), st.status.branch.oid)
        if not force and key == doc.review_key:
            return
        doc.review_key = key
        doc.review_gen += 1
        gen = doc.review_gen
        counter = view.change_counter
        self._listen()
        service = self.app.review_state  # made on the GUI thread
        fallback = str(self.app.settings.get("files.fallback_encoding", "system") or "system")
        repo, rel = st.repo, doc.rel

        async def work() -> list[int]:
            from untitled3000.services.review.reviewed import unreviewed_hunks

            diffs = await repo.diff(rel, rev="HEAD")
            fd = diffs[0] if diffs else None
            if fd is None:
                return []
            path = repo.abspath(fd.path)
            unreviewed = await unreviewed_hunks(
                service, fd, repo.root, read=lambda _p: _read(path), fallback=fallback
            )
            if not unreviewed:
                return []
            return sorted({fd.hunks[i].first_change_line() - 1 for i in unreviewed})

        def done(lines: list[int]) -> None:
            nonlocal view
            view = live_view(view) or view  # the tab may have moved to another window
            if (
                not view
                or view.git_doc is not doc
                or doc.review_gen != gen
                or view.change_counter != counter
                or view.dirty
                or not self._on
            ):
                return  # stale: a newer refresh (or the edit that caused it) follows
            self.show(view, doc, lines)

        def failed(exc: BaseException) -> None:
            log.debug("editor review marks: %s", exc)
            if doc.review_gen == gen:
                doc.review_key = None
                if view and view.git_doc is doc:
                    self.hide(view, doc)

        run_async(self.app.runtime, self.app.dispatcher, work(), on_done=done, on_error=failed)

    # -- painting ---------------------------------------------------------------------------
    def show(self, view: EditorView, doc: GitDoc, lines: list[int]) -> None:
        last = view.GetLineCount() - 1
        lines = [ln for ln in lines if 0 <= ln <= last]
        if not lines:
            self.hide(view, doc)
            return
        colour = review_decor.colour(self.app.theme)
        mark = MarginMark(DOT, color=colour, tooltip=TIP)
        margins.set_marks(view, self.app, OWNER, {ln: mark for ln in lines})
        review_decor.show(view, lines)
        doc.review_shown = True

    def hide(self, view: EditorView, doc: GitDoc) -> None:
        """Remove the marks (and forget what a running job will bring)."""
        doc.review_gen += 1
        if not doc.review_shown:
            return
        doc.review_shown = False
        doc.review_key = None
        if view:
            margins.clear(view, OWNER[0], OWNER[1])
            review_decor.clear(view)

    def detach(self, view: EditorView, doc: GitDoc) -> None:
        self.hide(view, doc)
        doc.review_key = None
