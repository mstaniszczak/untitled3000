"""Diff tabs of a change request: opening, mapping rows, refresh, jump to a thread."""

from __future__ import annotations

from typing import TYPE_CHECKING

from untitled3000.ui.forge import LazyModule
from untitled3000.ui.forge.host import (
    ForgeHost,
    PatchTab,
    _first_changed_line,
    _goto,
)

if TYPE_CHECKING:
    from untitled3000.services.forge import (
        ChangedFile,
        ChangeRequest,
        ReviewThread,
        ThreadLocation,
    )
    from untitled3000.ui.editor.view import EditorView
    from untitled3000.ui.forge import decor
    from untitled3000.ui.forge.hub import ForgeState
else:
    decor = LazyModule("untitled3000.ui.forge.decor")


class PatchesMixin(ForgeHost):
    def open_changed_file(self, fs: ForgeState, cr: ChangeRequest, f: ChangedFile) -> None:
        """Open a changed file of the checked-out change request at its first review thread
        (else at its first changed line); threads show inline as annotations."""
        path = fs.git_state.repo.abspath(f.path)
        first = sorted(
            (t.line or t.original_line or 1)
            for t in (fs.threads if fs.current is not None else [])
            if t.path == f.path and not t.resolved
        )
        line = first[0] if first else _first_changed_line(f)

        def arrived(v: EditorView) -> None:
            _goto(v, line - 1)

        self.frame.open_file(path, then=arrived)

    def show_diff(
        self,
        cr: ChangeRequest,
        f: ChangedFile,
        *,
        threads: list[ReviewThread] | None = None,
    ) -> None:
        """The file's diff in the change request in the diff view (``ui/diffview``, with
        its review threads, comments, suggestions, the review bar and *Viewed*); without
        the diff view (``diff.web_view`` off, no web view engine) the text tab of
        :meth:`show_patch`."""
        from untitled3000.ui import diffview

        fs = self.fs
        if fs is None or fs.repo is None or not diffview.enabled(self.app):
            self.show_patch(cr, f, threads=threads)
            return
        diffview.open_change_request(self.frame, fs, cr, f)

    def show_patch(
        self,
        cr: ChangeRequest,
        f: ChangedFile,
        *,
        threads: list[ReviewThread] | None = None,
    ) -> EditorView:
        """The file's diff in the change request (as the forge shows it) in a read-only tab
        — with its review threads on their rows, and new comments on any row (also removed
        lines). ``cr`` must be the version ``f`` was read at; ``threads`` = the change
        request's threads when the caller has them (else they are loaded). The same file of
        the same change request again: its tab, brought up to date."""
        from untitled3000.core.patch_lines import parse_patch_text
        from untitled3000.services.forge.patch import patch_text

        fs = self.fs
        for tab in self.patches.values():
            same = tab.fs is fs and tab.cr.number == cr.number
            if tab.view and same and [x.path for x in tab.files] == [f.path]:
                self.frame.focus_view(tab.view)
                if cr.head_sha != tab.cr.head_sha:
                    self._set_patch(tab, cr, (f,))
                self.update_view(tab.view)
                return tab.view
        text = patch_text([f])
        name = f.path.rsplit("/", 1)[-1]
        view = self.frame.git.open_text_tab(f"{name} ({cr.ref})", text, syntax="diff")
        if fs is None:
            return view
        tab = PatchTab(view, fs, cr, (f,), parse_patch_text(text))
        if threads is not None:
            tab.threads, tab.loaded_at = list(threads), fs.last_load
        self.patches[id(view)] = tab
        self.update_view(view)
        return view

    def _set_patch(self, tab: PatchTab, cr: ChangeRequest, files: tuple[ChangedFile, ...]) -> None:
        """Show ``files`` of ``cr`` in ``tab`` (a newer version of the same diff)."""
        from untitled3000.core.patch_lines import parse_patch_text
        from untitled3000.services.forge.patch import patch_text

        view = tab.view
        text = patch_text(files)
        top, line = view.GetFirstVisibleLine(), view.GetCurrentLine()
        view.SetReadOnly(False)
        view.SetText(text)
        view.EmptyUndoBuffer()
        view.SetSavePoint()
        view.SetReadOnly(True)
        view.GotoLine(min(line, view.GetLineCount() - 1))
        view.SetFirstVisibleLine(top)
        tab.cr, tab.files, tab.pmap = cr, files, parse_patch_text(text)
        tab.version += 1
        tab.loaded_at = -1.0  # threads again (not the checked-out one)
        tab.noted_head = ""

    def refresh_patch(self, tab: PatchTab) -> None:
        """Read the diff tab's change request and files again (the head moved)."""
        fs = tab.fs
        repo = fs.repo
        if repo is None:
            return
        number = tab.cr.number
        paths = [f.path for f in tab.files]

        async def work() -> tuple[ChangeRequest, list[ChangedFile]]:
            fresh = await repo.get(number)
            return fresh, list(await repo.cached_files(fresh))

        def done(result: tuple[ChangeRequest, list[ChangedFile]]) -> None:
            fresh, files = result
            if not tab.view:
                return
            by_path = {f.path: f for f in files}
            kept = tuple(by_path[p] for p in paths if p in by_path)
            if not kept:
                self.frame.show_error(f"{', '.join(paths)}: no longer changed in {fresh.ref}")
                return
            if fresh.head_sha == tab.cr.head_sha and kept == tab.files:
                return  # up to date
            self._set_patch(tab, fresh, kept)
            self.update_view(tab.view)
            self.frame.set_status_message(f"Diff updated to the head of {fresh.ref}")

        self.hub.run(fs, work(), label="Reading the diff…", on_done=done, reload=False)

    def open_thread(self, fs: ForgeState, cr: ChangeRequest, thread: ReviewThread) -> None:
        """Open a thread's file at its line; outdated ones at the line they were made on,
        with a note."""
        repo = fs.repo
        if repo is None or thread.path is None:
            return
        path = fs.git_state.repo.abspath(thread.path)
        if not path.exists():
            self.frame.show_error(f"{thread.path} does not exist in the working tree")
            return
        is_current = fs.current is not None and fs.current.number == cr.number
        view = self.frame.find_view(path)
        if is_current and view is not None:
            doc = self.docs.get(id(view))
            item = next((i for i in (doc.items if doc else []) if i.thread.id == thread.id), None)
            if item is not None and item.handle >= 0:
                self.frame.focus_view(view)
                _goto(view, decor.anchor_line(view, item.handle))
                self._note(thread, item.loc)
                return
        text = view.GetText() if view is not None else None

        def located(loc: ThreadLocation) -> None:
            line = loc.line or thread.original_line or thread.line or 1

            def arrived(v: EditorView) -> None:
                _goto(v, line - 1)
                # after open_file's own status message
                self.app.dispatcher.post(lambda: self._note(thread, loc))

            self.frame.open_file(path, then=arrived)

        self.hub.run(fs, repo.map_thread(cr, thread, text=text), on_done=located, reload=False)

    def _note(self, thread: ReviewThread, loc: ThreadLocation) -> None:
        if loc.line is None:
            line = thread.original_line or thread.line
            self.frame.set_status_message(
                f"Shown at line {line} of the version it was made on: {loc.reason}", timeout=10
            )
        elif thread.outdated:
            self.frame.set_status_message(
                f"Outdated comment: made on line {thread.original_line} of an older version "
                f"— shown at line {loc.line} now",
                timeout=10,
            )
        elif not loc.exact:
            self.frame.set_status_message(
                "The commented line changed since — shown at the nearest line", timeout=8
            )
