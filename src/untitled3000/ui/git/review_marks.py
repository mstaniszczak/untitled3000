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

Bounded work: at most :data:`MAX_JOBS` ``git diff`` jobs of a window run at once (a gate in
the job), each document has one job (a newer refresh cancels it) and bursts are coalesced
per document (``dispatcher.post_latest``). Each document caches the keys and first lines of
its hunks for the version it was computed for (:class:`HunkCache`); a mark change only asks
the review state which cached keys are unmarked — no ``git diff``, no hashing. The diff
runs again only when the document's key (change counter, the file's status, HEAD) changed.

Known edge: the diff is against HEAD, the diff tab's *working* diff against the index. A
staged hunk next to an unstaged one can merge into one HEAD hunk whose key matches neither
tab's hunks; it then shows as unreviewed.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from untitled3000.core.async_bridge import run_async
from untitled3000.core.document import live_view
from untitled3000.core.plugin_marks import MarginMark
from untitled3000.ui.editor import review_decor
from untitled3000.ui.editor.styling import MARGIN_PLUGIN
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
MAX_JOBS = 4  # ``git diff`` jobs of one window running at once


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


@dataclass(frozen=True, slots=True)
class HunkCache:
    """What a ``git diff HEAD`` of one document gave, for ``key`` (the document's version):
    the review project, each hunk's content key (None: no changed line) and 0-based first
    line."""

    key: object
    project: str
    keys: tuple[str | None, ...]
    lines: tuple[int, ...]


class EditorReviewMarks:
    """One per window's :class:`~untitled3000.ui.git.bridge.GitBridge`."""

    def __init__(self, bridge: GitBridge) -> None:
        self.bridge = bridge
        self.app = bridge.app
        self._providers_sub: Any = None
        self._settings_sub = self.app.settings.subscribe(self._on_settings)
        self._on = enabled(self.app.settings)
        self._gate = asyncio.Semaphore(MAX_JOBS)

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
        """Bring ``view``'s marks up to date. ``force``: the marks may have changed (the
        cached hunks are asked again; a ``git diff`` runs only when the version changed)."""
        bridge = self.bridge
        if bridge.closed or not view:
            return
        if not self._on:
            self.hide(view, doc)
            return
        st = doc.state
        if view.dirty:  # cheap: while typing, no lookup; the column keeps its width
            self.hide(view, doc, keep_width=True)
            return
        if view.is_large() or st.status is None:
            self.hide(view, doc)
            return
        entry = bridge.entry(st, doc.rel)
        if entry is None or entry.kind in SKIPPED_KINDS:
            self.hide(view, doc)
            return
        key = (view.change_counter, bridge.base_key(st, doc.rel), st.status.branch.oid)
        cache: HunkCache | None = doc.review_cache
        if cache is not None and cache.key == key:
            if not force and key == doc.review_key:
                return
            service = self.app.review_state
            if service.loaded(cache.project) is not None:  # no git, no hashing, no job
                self._cancel(doc)
                doc.review_key = key
                self._show_cached(view, doc, cache)
                return
        elif not force and key == doc.review_key:
            return
        if key == doc.review_key and doc.review_job is not None:
            return  # a job for this version is on its way and asks the marks when it ends
        doc.review_key = key
        self._cancel(doc)
        doc.review_gen += 1
        gen = doc.review_gen
        self.app.dispatcher.post_latest(
            ("review-marks", id(doc)), lambda: self._start(view, doc, gen, key)
        )

    def _cancel(self, doc: GitDoc) -> None:
        job = doc.review_job
        doc.review_job = None
        if job is not None:
            job.cancel()

    def _start(self, view: EditorView, doc: GitDoc, gen: int, key: object) -> None:
        view = live_view(view) or view
        if not view or view.git_doc is not doc or doc.review_gen != gen or not self._on:
            return
        st = doc.state
        counter = view.change_counter
        self._listen()
        service = self.app.review_state  # made on the GUI thread
        fallback = str(self.app.settings.get("files.fallback_encoding", "system") or "system")
        repo, rel = st.repo, doc.rel
        known: HunkCache | None = (
            doc.review_cache if getattr(doc.review_cache, "key", None) == key else None
        )
        gate = self._gate

        async def work() -> tuple[HunkCache, list[int]]:
            from untitled3000.services.review.reviewed import (
                FileKeys,
                file_hunk_keys,
                unmarked_indices,
            )

            cache = known
            if cache is None:
                async with gate:
                    diffs = await repo.diff(rel, rev="HEAD")
                    fd = diffs[0] if diffs else None
                    f = None
                    if fd is not None:
                        path = repo.abspath(fd.path)
                        f = await file_hunk_keys(
                            service, fd, repo.root, read=lambda _p: _read(path), fallback=fallback
                        )
                if fd is None or f is None:
                    cache = HunkCache(key, "", (), ())
                else:
                    first = tuple(h.first_change_line() - 1 for h in fd.hunks)
                    cache = HunkCache(key, f.project, f.keys, first)
            if not cache.keys:
                return cache, []
            await service.state(cache.project)
            idx = unmarked_indices(service, FileKeys("", cache.project, cache.keys))
            return cache, idx

        def done(result: tuple[HunkCache, list[int]]) -> None:
            nonlocal view
            view = live_view(view) or view  # the tab may have moved to another window
            if doc.review_gen == gen:
                doc.review_job = None
            if (
                not view
                or view.git_doc is not doc
                or doc.review_gen != gen
                or view.change_counter != counter
                or view.dirty
                or not self._on
            ):
                return  # stale: a newer refresh (or the edit that caused it) follows
            cache, idx = result
            doc.review_cache = cache
            self.show(view, doc, sorted({cache.lines[i] for i in idx}))

        def failed(exc: BaseException) -> None:
            log.debug("editor review marks: %s", exc)
            if doc.review_gen == gen:
                doc.review_job = None
                doc.review_key = None
                if view and view.git_doc is doc:
                    self.hide(view, doc)

        doc.review_job = run_async(
            self.app.runtime, self.app.dispatcher, work(), on_done=done, on_error=failed
        )

    def _show_cached(self, view: EditorView, doc: GitDoc, cache: HunkCache) -> None:
        from untitled3000.services.review.reviewed import FileKeys, unmarked_indices

        idx = unmarked_indices(self.app.review_state, FileKeys("", cache.project, cache.keys))
        self.show(view, doc, sorted({cache.lines[i] for i in idx}))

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
        doc.review_held = 0

    def hide(self, view: EditorView, doc: GitDoc, *, keep_width: bool = False) -> None:
        """Remove the marks, forget what a running job will bring and the version they
        belong to (the same version computes again later). ``keep_width``: the tab has unsaved
        edits — a column that only our marks needed keeps its width, so the text does not
        jump on the first keystroke and again after the save."""
        doc.review_gen += 1
        doc.review_key = None
        self._cancel(doc)
        if doc.review_shown:
            doc.review_shown = False
            if view:
                width = view.GetMarginWidth(MARGIN_PLUGIN)
                margins.clear(view, OWNER[0], OWNER[1])
                review_decor.clear(view)
                if keep_width and width and not view.GetMarginWidth(MARGIN_PLUGIN):
                    view.SetMarginWidth(MARGIN_PLUGIN, width)
                    doc.review_held = width
                    return
        if doc.review_held and not keep_width:
            doc.review_held = 0
            st = margins.state(view) if view else None
            if view and (st is None or not st.cells):
                view.SetMarginWidth(MARGIN_PLUGIN, 0)

    def detach(self, view: EditorView, doc: GitDoc) -> None:
        self.hide(view, doc)
        doc.review_cache = None
