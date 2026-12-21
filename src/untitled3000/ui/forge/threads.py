"""Review threads in the editor: decorations, bubbles, menus, navigation."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

import wx
import wx.stc as stc

from untitled3000.core.async_bridge import run_async
from untitled3000.ui.deferred import post_alive
from untitled3000.ui.editor.styling import MARGIN_SYMBOLS
from untitled3000.ui.forge import LazyModule
from untitled3000.ui.forge.host import (
    ForgeHost,
    PatchTab,
    ReviewDoc,
    ThreadItem,
    _goto,
    _short,
)

if TYPE_CHECKING:
    from untitled3000.services.forge import (
        ChangeRequest,
        ReviewThread,
        ThreadLocation,
    )
    from untitled3000.ui.editor.view import EditorView
    from untitled3000.ui.forge import decor, dialogs, model
    from untitled3000.ui.forge.hub import ForgeState
else:
    decor = LazyModule("untitled3000.ui.forge.decor")
    dialogs = LazyModule("untitled3000.ui.forge.dialogs")
    model = LazyModule("untitled3000.ui.forge.model")


log = logging.getLogger(__name__)


class ThreadsMixin(ForgeHost):
    def patch_tab(self, view: EditorView | None) -> PatchTab | None:
        """The change request diff shown in ``view`` (None: not a diff tab)."""
        tab = self.patches.get(id(view)) if view is not None else None
        return tab if tab is not None and tab.view is view else None

    def is_current(self, tab: PatchTab) -> bool:
        """``tab`` shows the checked-out branch's change request."""
        cur = tab.fs.current
        return cur is not None and cur.number == tab.cr.number

    def tab_threads(self, tab: PatchTab) -> list[ReviewThread]:
        if self.is_current(tab):
            return tab.fs.threads
        return tab.threads or []

    def thread_context(self, view: EditorView | None) -> tuple[ForgeState, ChangeRequest] | None:
        """The change request the threads in ``view`` belong to: a diff tab's, else the
        checked-out branch's."""
        tab = self.patch_tab(view)
        if tab is not None:
            cur = tab.fs.current
            return tab.fs, cur if cur is not None and self.is_current(tab) else tab.cr
        fs = self.fs
        if fs is None or fs.current is None:
            return None
        return fs, fs.current

    def in_change_request(self, view: EditorView) -> bool:
        """``view``'s file is one of the checked-out pull / merge request's changed files,
        or ``view`` is a change request's diff tab (comments can be added to it) — no I/O,
        safe for menus."""
        tab = self.patch_tab(view)
        if tab is not None:
            return tab.fs.ok
        fs = self.fs
        path = view.buffer.path
        if fs is None or not fs.ok or fs.current is None or path is None:
            return False
        rel = fs.git_state.relpath(path)
        return rel is not None and rel in fs.files

    def _target(self, view: EditorView) -> tuple[ForgeState, ChangeRequest, str] | None:
        fs = self.fs
        path = view.buffer.path
        if fs is None or not fs.ok or fs.current is None or path is None:
            return None
        if self.threads_mode() == "off":
            return None
        rel = fs.git_state.relpath(path)
        if rel is None or rel not in fs.files:
            return None
        return fs, fs.current, rel

    def update_view(self, view: EditorView) -> None:
        """Map and show the threads of ``view``'s file (when the state changed since)."""
        doc = self.docs.get(id(view))
        if doc is not None and doc.view is not view:
            self.docs.pop(id(view), None)
            doc = None
        tab = self.patch_tab(view)
        if tab is not None:
            self._update_patch_view(view, tab, doc)
            return
        target = self._target(view)
        if target is None:
            if doc is not None:
                self._drop(doc)
            return
        fs, cr, rel = target
        threads = [t for t in fs.threads if t.path == rel and t.comments]
        if not threads:
            if doc is not None:
                self._drop(doc)
            return
        if doc is None or doc.rel != rel:
            if doc is not None:
                self._drop(doc)
            doc = self._new_doc(view, rel)
        key = (fs.key, fs.version, cr.number)
        if doc.mapping and doc.mapping_key == key:
            return  # already being mapped for this state
        if doc.key == key and not doc.mapping:
            return
        self._map(doc, fs, cr, threads, key)

    def remap(self, view: EditorView) -> None:
        doc = self.docs.get(id(view))
        if doc is not None:
            doc.key = doc.mapping_key = None
        self.update_view(view)

    # -- diff tabs --------------------------------------------------------------------------
    def _update_patch_view(self, view: EditorView, tab: PatchTab, doc: ReviewDoc | None) -> None:
        """A diff tab: its threads on their rows (margin clicks comment on a row)."""
        fs = tab.fs
        if not fs.ok or fs.repo is None:
            if doc is not None:
                self._drop(doc)
            return
        current = self.is_current(tab)
        if not current and (tab.threads is None or tab.loaded_at < fs.last_load):
            self._load_tab_threads(tab)
        cur = fs.current
        if (
            current
            and cur is not None
            and cur.head_sha not in (tab.cr.head_sha, tab.noted_head)
            and view is self.frame.active_view()
        ):
            tab.noted_head = cur.head_sha
            self.frame.set_status_message(
                f"{cur.ref} has new commits: this diff is older (Code Review: Refresh updates it)",
                timeout=10,
            )
        if doc is None or doc.patch is not tab:
            if doc is not None:
                self._drop(doc)
            doc = self._new_doc(view, "", patch=tab)
        mode = self.threads_mode()
        version = fs.version if current else tab.version
        key = (fs.key, current, version, tab.cr.number, tab.cr.head_sha, mode == "off")
        if doc.mapping and doc.mapping_key == key:
            return
        if doc.key == key and not doc.mapping:
            return
        from untitled3000.services.forge.patch import file_index

        threads = [
            t
            for t in self.tab_threads(tab)
            if t.comments and mode != "off" and file_index(tab.files, t.path) is not None
        ]
        self._map_patch(doc, tab, threads, key)

    def _map_patch(
        self, doc: ReviewDoc, tab: PatchTab, threads: list[ReviewThread], key: tuple[Any, ...]
    ) -> None:
        from untitled3000.services.forge import ThreadLocation

        view = doc.view
        repo = tab.fs.repo
        assert repo is not None
        doc.gen += 1
        gen = doc.gen
        doc.mapping = True
        doc.mapping_key = key
        cr, pmap, files = tab.cr, tab.pmap, tab.files

        def done(placed: list[Any]) -> None:  # list[PatchThread]
            if doc.gen != gen or not view or self.docs.get(id(view)) is not doc:
                return
            doc.mapping = False
            shown = [p for p in placed if p.row is not None]
            handles = decor.set_anchors(view, [p.row for p in shown])
            doc.items = [
                ThreadItem(
                    p.thread,
                    ThreadLocation(p.thread.path or "", p.row + 1, outdated=p.thread.outdated),
                    h,
                )
                for p, h in zip(shown, handles, strict=True)
            ]
            doc.key = key
            self.paint(doc)

        def failed(exc: BaseException) -> None:
            if doc.gen == gen:
                doc.mapping = False
            log.warning("placing review threads in the diff failed: %s", exc)

        run_async(
            self.app.runtime,
            self.app.dispatcher,
            repo.threads_in_patch(cr, pmap, files, threads),
            on_done=done,
            on_error=failed,
        )

    def _load_tab_threads(self, tab: PatchTab) -> None:
        """The threads of a diff tab's change request that is not the checked-out one
        (again after every reload of the window's state)."""
        fs = tab.fs
        repo = fs.repo
        if tab.loading or repo is None:
            return
        tab.loading = True
        tab.loaded_at = fs.last_load

        def done(threads: list[ReviewThread]) -> None:
            tab.loading = False
            if threads != tab.threads:
                tab.threads = list(threads)
                tab.version += 1
            if tab.view:
                self.update_view(tab.view)

        def failed(exc: BaseException) -> None:
            tab.loading = False
            if tab.threads is None:
                tab.threads = []
            log.warning("loading the review threads of %s failed: %s", tab.cr.ref, exc)

        self.hub.run(fs, repo.threads(tab.cr), on_done=done, on_error=failed, reload=False)

    def _new_doc(self, view: EditorView, rel: str, *, patch: PatchTab | None = None) -> ReviewDoc:
        doc = ReviewDoc(view, rel, patch=patch)

        def on_margin(evt: stc.StyledTextEvent, d: ReviewDoc = doc) -> None:
            self._on_margin(d, evt)

        def on_zoom(evt: stc.StyledTextEvent, d: ReviewDoc = doc) -> None:
            evt.Skip()
            self.app.dispatcher.post(lambda: self._zoomed(d))

        doc.handler = on_margin
        doc.zoom_handler = on_zoom
        view.Bind(stc.EVT_STC_MARGINCLICK, on_margin)
        view.Bind(stc.EVT_STC_ZOOM, on_zoom)
        decor.define(view, self.app.theme)
        doc.defined = True
        self.docs[id(view)] = doc
        return doc

    def view_moved(self, old: EditorView, new: EditorView) -> None:
        """``old``'s tab moved to another window as ``new``, a view of the same document
        (``ui/editor/move.py``). A change request's diff tab and the review threads shown
        in the editor follow the new view; the anchors (markers) and the thread notes
        (annotations) are document data and stay. A mapping still running for the old view
        is dropped and done again for the new one."""
        tab = self.patches.pop(id(old), None)
        if tab is not None and tab.view is old:
            tab.view = new
            self.patches[id(new)] = tab
        doc = self.docs.pop(id(old), None)
        if doc is not None and doc.view is old:
            if old:
                if doc.handler is not None:
                    old.Unbind(stc.EVT_STC_MARGINCLICK, handler=doc.handler)
                if doc.zoom_handler is not None:
                    old.Unbind(stc.EVT_STC_ZOOM, handler=doc.zoom_handler)
            doc.view = new
            doc.margin_keep = None  # the margin width is the view's: the new one's own
            if doc.mapping:  # its result would look for the old view: map again
                doc.gen += 1
                doc.mapping = False
                doc.key = doc.mapping_key = None
            if doc.handler is not None:  # the handlers know the doc, not the view
                new.Bind(stc.EVT_STC_MARGINCLICK, doc.handler)
            if doc.zoom_handler is not None:
                new.Bind(stc.EVT_STC_ZOOM, doc.zoom_handler)
            decor.define(new, self.app.theme)
            doc.defined = True
            self.docs[id(new)] = doc
            self.paint(doc)
        self.update_view(new)

    def _zoomed(self, doc: ReviewDoc) -> None:
        """Bubbles + margin at the new zoom (Scintilla does not scale marker images)."""
        view = doc.view
        if not view or self.docs.get(id(view)) is not doc:
            return
        decor.define_marker(view, self.app.theme)
        if doc.margin_keep is not None:
            doc.margin_keep = decor.show_margin(view, doc.margin_keep)

    def _drop(self, doc: ReviewDoc) -> None:
        self.docs.pop(id(doc.view), None)
        doc.gen += 1
        view = doc.view
        if not view:
            return
        decor.clear(view)
        decor.restore_margin(view, doc.margin_keep)
        view.SetMarginSensitive(MARGIN_SYMBOLS, False)
        if doc.handler is not None:
            view.Unbind(stc.EVT_STC_MARGINCLICK, handler=doc.handler)
        if doc.zoom_handler is not None:
            view.Unbind(stc.EVT_STC_ZOOM, handler=doc.zoom_handler)

    def _map(
        self,
        doc: ReviewDoc,
        fs: ForgeState,
        cr: ChangeRequest,
        threads: list[ReviewThread],
        key: tuple[str, int, int],
    ) -> None:
        view = doc.view
        repo = fs.repo
        assert repo is not None
        doc.gen += 1
        gen = doc.gen
        doc.mapping = True
        doc.mapping_key = key
        text = view.GetText()
        counter = view.change_counter

        async def work() -> list[tuple[ReviewThread, ThreadLocation]]:
            return [(t, await repo.map_thread(cr, t, text=text)) for t in threads]

        def done(pairs: list[tuple[ReviewThread, ThreadLocation]]) -> None:
            if doc.gen != gen or not view or self.docs.get(id(view)) is not doc:
                return
            doc.mapping = False
            if view.change_counter != counter:
                self._map(doc, fs, cr, threads, key)  # typed meanwhile: map the new text
                return
            lines = [loc.line - 1 if loc.line is not None else -1 for _, loc in pairs]
            handles = decor.set_anchors(view, [ln for ln in lines if ln >= 0])
            it = iter(handles)
            doc.items = [
                ThreadItem(t, loc, next(it) if ln >= 0 else -1)
                for (t, loc), ln in zip(pairs, lines, strict=True)
            ]
            doc.key = key
            self.paint(doc)

        def failed(exc: BaseException) -> None:
            if doc.gen == gen:
                doc.mapping = False
            log.warning("mapping review threads failed: %s", exc)

        run_async(self.app.runtime, self.app.dispatcher, work(), on_done=done, on_error=failed)

    def paint(self, doc: ReviewDoc) -> None:
        view = doc.view
        if not view:
            return
        mode = self.threads_mode()
        groups: dict[int, list[list[tuple[str, int]]]] = {}
        for item in self.visible(doc):
            line = decor.anchor_line(view, item.handle)
            block = model.thread_lines(item.thread, item.loc, mode=mode) if mode != "off" else []
            groups.setdefault(line, []).append(block)
        rows = [(line, *model.annotation(blocks)) for line, blocks in sorted(groups.items())]
        decor.paint(view, rows)
        if rows or doc.patch is not None:  # a diff tab: a click in the margin comments
            doc.margin_keep = decor.show_margin(view, doc.margin_keep)
            view.SetMarginSensitive(MARGIN_SYMBOLS, True)
        else:
            decor.restore_margin(view, doc.margin_keep)
            doc.margin_keep = None
            view.SetMarginSensitive(MARGIN_SYMBOLS, False)

    def visible(self, doc: ReviewDoc) -> list[ThreadItem]:
        """Items shown in the editor (resolved ones only when asked), with a line."""
        show_resolved = self.show_resolved()
        out: list[ThreadItem] = []
        for item in doc.items:
            if item.handle < 0 or (item.thread.resolved and not show_resolved):
                continue
            if decor.anchor_line(doc.view, item.handle) >= 0:
                out.append(item)
        return out

    def threads_at(self, view: EditorView, line: int) -> list[ThreadItem]:
        doc = self.docs.get(id(view))
        if doc is None or doc.view is not view:
            return []
        return [i for i in self.visible(doc) if decor.anchor_line(view, i.handle) == line]

    def toggle_resolved(self) -> None:
        self.resolved_override = not self.show_resolved()
        for doc in list(self.docs.values()):
            self.paint(doc)
        shown = "shown" if self.resolved_override else "hidden"
        self.frame.set_status_message(f"Resolved review threads {shown}")

    def _on_margin(self, doc: ReviewDoc, evt: stc.StyledTextEvent) -> None:
        if evt.GetMargin() != MARGIN_SYMBOLS:
            evt.Skip()
            return
        view = doc.view
        line = view.LineFromPosition(evt.GetPosition())
        items = self.threads_at(view, line)
        tab = doc.patch
        if not items and tab is not None and tab.pmap.at(line) is not None:
            self.margin_comment(view, line)
            return
        if not items:  # what the margin does when it is not sensitive: select the line
            start = view.PositionFromLine(line)
            nxt = line + 1
            end = view.PositionFromLine(nxt) if nxt < view.GetLineCount() else view.GetLength()
            view.SetSelection(start, end)
            return
        self.thread_menu(view, items)

    def margin_comment(self, view: EditorView, line: int) -> None:
        """A click in a diff tab's margin on a row without a thread: comment on that row,
        or on the selection when the row is inside a selection of several rows."""
        a = view.LineFromPosition(view.GetSelectionStart())
        b = view.LineFromPosition(view.GetSelectionEnd())
        if view.GetSelectionEmpty() or not a <= line <= b or a == b:
            view.SetEmptySelection(view.PositionFromLine(line))
        self.add_comment(view)

    # -- thread menu ------------------------------------------------------------------------
    def thread_actions(
        self, item: ThreadItem, view: EditorView | None = None
    ) -> list[tuple[str, Callable[[], None]]]:
        """The actions of ``item`` shown in ``view`` (default: the active view)."""
        t = item.thread
        view = view if view is not None else self.frame.active_view()
        found = self.thread_context(view)
        if found is None:
            return []
        fs, cr = found
        tab = self.patch_tab(view)
        acts: list[tuple[str, Callable[[], None]]] = []
        if t.viewer_can_reply:
            acts.append(("Reply…", lambda: self.reply(fs, cr, t)))
        if t.resolvable and t.viewer_can_resolve:
            label = "Unresolve" if t.resolved else "Resolve"
            acts.append((label, lambda: self.set_resolved(fs, cr, t, not t.resolved)))
        suggestions = tab is None or (self.is_current(tab) and t.side == "new")
        for c in t.comments:
            if c.suggestions and view is not None and suggestions:
                acts.append(
                    (
                        f"Apply Suggestion from {c.author}",
                        lambda c=c: self.apply_suggestion(view, item, c),
                    )
                )
        for c in t.comments:
            if c.viewer_can_edit:
                acts.append(
                    (f"Edit My Comment ({_short(c.body)})…", lambda c=c: self.edit(fs, cr, c))
                )
            if c.viewer_can_delete:
                acts.append(
                    (f"Delete My Comment ({_short(c.body)})…", lambda c=c: self.delete(fs, cr, c))
                )
        url = t.first.url if t.first is not None else ""
        if url:
            acts.append(("Open in Browser", lambda: dialogs.open_url(url)))
        return acts

    def thread_menu(self, view: EditorView, items: list[ThreadItem]) -> None:
        menu = wx.Menu()

        def add(m: wx.Menu, label: str, fn: Callable[[], None]) -> None:
            mi = m.Append(wx.ID_ANY, label)
            m.Bind(wx.EVT_MENU, lambda e, f=fn: post_alive(self.app.dispatcher, self.frame, f), mi)

        def fill(m: wx.Menu, item: ThreadItem) -> None:
            for label, fn in self.thread_actions(item, view):
                add(m, label, fn)

        if len(items) == 1:
            fill(menu, items[0])
        else:
            for item in items:
                sub = wx.Menu()
                fill(sub, item)
                menu.AppendSubMenu(sub, model.thread_label(item.thread, width=40))
        if self.patch_tab(view) is not None:  # a diff tab: another thread on this row
            line = decor.anchor_line(view, items[0].handle)
            menu.AppendSeparator()
            add(menu, "New Comment on This Line…", lambda: self.margin_comment(view, line))
        view.PopupMenu(menu)
        menu.Destroy()

    def item_at_caret(self, view: EditorView | None) -> ThreadItem | None:
        if view is None:
            return None
        items = self.threads_at(view, view.GetCurrentLine())
        if not items:
            self.frame.set_status_message(
                "No review thread on this line (Code Review: Next Thread finds one)"
            )
            return None
        return items[0]

    # -- navigation -------------------------------------------------------------------------
    def next_thread(self, view: EditorView | None, forward: bool = True) -> None:
        if view is not None and self.patch_tab(view) is not None:
            self._next_in_patch(view, forward)
            return
        fs = self.fs
        if fs is None or not fs.ok or fs.current is None:
            self.frame.set_status_message("No pull / merge request for the current branch")
            return
        show_resolved = self.show_resolved()
        here_rel: str | None = None
        here_line = -1
        if view is not None and view.buffer.path is not None:
            here_rel = fs.git_state.relpath(view.buffer.path)
            here_line = view.GetCurrentLine()
        doc = self.docs.get(id(view)) if view is not None else None
        stops: list[tuple[str, int]] = []  # (rel, 0-based line)
        if doc is not None and doc.view is view:
            for item in self.visible(doc):
                stops.append((doc.rel, decor.anchor_line(doc.view, item.handle)))
        for t in fs.threads:
            if t.path is None or t.path == (doc.rel if doc is not None else None):
                continue
            if t.resolved and not show_resolved:
                continue
            ln = t.line if t.line is not None else t.original_line
            stops.append((t.path, (ln or 1) - 1))
        if not stops:
            self.frame.set_status_message("No review threads")
            return
        stops = sorted(set(stops))
        here = (here_rel or "", here_line)
        if forward:
            target = next((s for s in stops if s > here), stops[0])
        else:
            target = next((s for s in reversed(stops) if s < here), stops[-1])
        n = stops.index(target) + 1
        rel, line = target
        self.frame.set_status_message(f"Review thread {n} of {len(stops)}")
        if view is not None and rel == here_rel:
            _goto(view, line)
            return
        path = fs.git_state.repo.abspath(rel)
        self.frame.open_file(path, then=lambda v: _goto(v, line))

    def _next_in_patch(self, view: EditorView, forward: bool) -> None:
        """Next / previous thread within a diff tab (wraps around)."""
        doc = self.docs.get(id(view))
        rows = sorted(
            {decor.anchor_line(view, i.handle) for i in self.visible(doc)}
            if doc is not None and doc.view is view
            else set()
        )
        if not rows:
            self.frame.set_status_message("No review threads in this diff")
            return
        here = view.GetCurrentLine()
        if forward:
            target = next((r for r in rows if r > here), rows[0])
        else:
            target = next((r for r in reversed(rows) if r < here), rows[-1])
        self.frame.set_status_message(f"Review thread {rows.index(target) + 1} of {len(rows)}")
        _goto(view, target)
