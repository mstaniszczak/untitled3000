"""Per-window code review bridge: the window's project repository ↔ the app's
:class:`~.hub.ForgeHub`.

* Follows the git bridge's project repository (else the active tab's) with a light 1 s
  tick: opens its forge state when ``forge.status_bar`` is on or the Code Review pane is
  shown, reloads it when the checked-out branch changes and every ``forge.refresh_seconds``
  while the window is active. Nothing runs at startup; the service is imported on first
  use, every call runs on the AsyncRuntime loop.
* **Review threads in the editor** (``ui/forge/decor.py``): for tabs whose file is part of
  the current branch's pull / merge request, every thread is mapped onto the *buffer* text
  (``ForgeRepo.map_thread(text=…)``) and shown as an annotation below its line with a
  bubble in the symbols margin (click → the thread's actions). Anchor markers keep the
  lines right while typing. Resolved threads are hidden unless shown
  (``forge.show_resolved_threads`` / ``forge.toggle_resolved_threads``).
* **The diff tab** of a pull / merge request (``show_patch``, *Files changed* → *diff*;
  any one, checked out or not): a :class:`PatchTab` remembers the change request (at the
  head the diff was read at), its files and the row map (``core/patch_lines``). New
  comments go on the rows' own sides — removed lines on the old side — and existing
  threads are shown on the rows that still show their line, with the same bubbles and
  actions as in a file tab. Posting first checks that the head has not moved (else:
  refresh the diff instead).
* The operations behind the ``forge.*`` commands and the pane: create (with the "Push and
  create?" question), checkout, ready / draft, merge, new comments on a line or a
  selection, replies, resolve, edit / delete, suggestions (one undo step), pending reviews
  (start / submit with a verdict / discard), GitLab un-approve.
* The status bar: the current branch's pull / merge request after the git branch
  (``MainFrame.set_review_status``), and the review requests waiting for me (``inbox``,
  ``ui/forge/inbox.py``: a counter of its own, the pane's waiting rows).
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from untitled3000.core.async_bridge import Cancellable
from untitled3000.ui.forge import LazyModule
from untitled3000.ui.forge.comments import CommentsMixin
from untitled3000.ui.forge.host import (
    MODES,
    START_DELAY,
    TICK,
    ForgeHost,
)
from untitled3000.ui.forge.host import PatchTab as PatchTab  # re-exported
from untitled3000.ui.forge.host import ReviewDoc as ReviewDoc
from untitled3000.ui.forge.host import ThreadItem as ThreadItem
from untitled3000.ui.forge.patches import PatchesMixin
from untitled3000.ui.forge.requests import RequestsMixin
from untitled3000.ui.forge.threads import ThreadsMixin

if TYPE_CHECKING:
    from untitled3000.services.forge import (
        ChangeRequest,
    )
    from untitled3000.ui.editor.view import EditorView
    from untitled3000.ui.forge import decor, model
    from untitled3000.ui.forge.hub import ForgeState
    from untitled3000.ui.forge.pane import ReviewPane
    from untitled3000.ui.main_frame import MainFrame
else:
    decor = LazyModule("untitled3000.ui.forge.decor")
    model = LazyModule("untitled3000.ui.forge.model")


log = logging.getLogger(__name__)


class ForgeBridge(ThreadsMixin, CommentsMixin, PatchesMixin, RequestsMixin, ForgeHost):
    def __init__(self, frame: MainFrame, pane: ReviewPane) -> None:
        super().__init__(frame, pane)
        self._timer: Cancellable | None = self.app.dispatcher.call_later(START_DELAY, self._tick)
        self.hub.listeners.append(self._on_state)
        self._register_problems()
        from untitled3000.ui.forge.inbox import InboxView

        self.inbox = InboxView(frame, self)  # review requests waiting for me (counter, pane)

    # -- settings ---------------------------------------------------------------------------
    def threads_mode(self) -> model.ThreadsMode:
        mode = str(self.app.settings.get("forge.threads_in_editor", "full"))
        for m in MODES:
            if m == mode:
                return m
        return "full"

    def show_resolved(self) -> bool:
        if self.resolved_override is not None:
            return self.resolved_override
        return bool(self.app.settings.get("forge.show_resolved_threads", False))

    def wanted(self) -> bool:
        """Load the repository's state without being asked (status bar / pane shown)."""
        return bool(self.app.settings.get("forge.status_bar", True)) or self.pane_shown()

    def pane_shown(self) -> bool:
        return self.frame.panes.is_shown("review")

    # -- lifetime ---------------------------------------------------------------------------
    def close(self) -> None:
        self.closed = True
        if self._on_state in self.hub.listeners:
            self.hub.listeners.remove(self._on_state)
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        self.inbox.close()
        problems = self.hub.problems
        if self.frame:  # the store is the app's: a closed window must not stay subscribed
            self.frame.problems.remove_store(problems.window_store(id(self)))
        problems.release(id(self))  # a repository nobody shows any more loses its entries

    def _tick(self) -> None:
        self._timer = None
        if self.closed or not self.frame:
            return
        self._timer = self.app.dispatcher.call_later(TICK, self._tick)
        self.hub.inbox.start()  # the first poll follows a few seconds later (once per app)
        self.sync_repo()
        fs = self.fs
        if fs is None or fs.loading:
            return
        if fs.status == "idle":
            if self.wanted():
                self.hub.load(fs)
            return
        every = float(self.app.settings.get("forge.refresh_seconds", 120) or 0)
        due = every > 0 and self.frame.is_active() and time.monotonic() - fs.last_load >= every
        if not fs.ok:
            if fs.status == "error" and due:
                self.hub.load(fs)  # e.g. offline when the project opened: try again
            return
        key = fs.git_branch_key()
        if key is not None and key != fs.branch_key:
            self.hub.load(fs)  # checkout / commit / pull: another change request or head
            return
        if due:
            self.hub.load(fs)

    def sync_repo(self) -> None:
        """Follow the window's repository (project, else the active tab's)."""
        git = self.frame.git
        st = None
        if git.started and self.hub.enabled():
            st = git.project_state or git.current_state()
        fs = self.hub.state_for(st) if st is not None else None
        if fs is not self.fs:
            self.fs = fs
            self.hub.problems.follow(id(self), fs.key if fs is not None else None)
            self._changed()
            if fs is not None and fs.status == "idle" and self.wanted():
                self.hub.load(fs)

    def ensure_loaded(self, *, retry: bool = False) -> ForgeState | None:
        """The window's state, loading it now if nobody asked yet (the pane); ``retry``
        also tries again after a problem (commands: the CLI may be installed by now)."""
        self.sync_repo()
        fs = self.fs
        if fs is None:
            if self.frame.git.started and self.hub.enabled():
                self.frame.set_status_message("No git repository here")
            elif not self.hub.enabled():
                self.frame.set_status_message("Code review is turned off (forge.enabled)")
            return None
        if fs.status == "idle" or (retry and not fs.ok and not fs.loading):
            self.hub.load(fs)
        return fs

    def _on_state(self, fs: ForgeState) -> None:
        if fs is self.fs and not self.closed and self.frame:
            self._changed()

    def _changed(self) -> None:
        self.update_status()
        self.pane.state_changed()
        self.refresh_views()

    def activated(self, active: bool) -> None:
        fs = self.fs
        if active and fs is not None and fs.ok and not fs.loading:
            every = float(self.app.settings.get("forge.refresh_seconds", 120) or 0)
            if every > 0 and time.monotonic() - fs.last_load >= every:
                self.hub.load(fs)

    def settings_changed(self) -> None:
        self.sync_repo()
        self.inbox.update_status()
        for doc in list(self.docs.values()):
            if doc.view:
                self.paint(doc)
        self.refresh_views()
        self.update_status()

    def apply_theme(self) -> None:
        self.pane.apply_theme(self.app.theme)
        for doc in list(self.docs.values()):
            if doc.view:
                decor.define(doc.view, self.app.theme)
                self.paint(doc)

    def reconfigured(self, view: EditorView) -> None:
        doc = self.docs.get(id(view))
        if doc is not None and doc.view is view and doc.defined:
            decor.define(view, self.app.theme)  # StyleClearAll reset the extended styles

    def after_layout_change(self) -> None:
        if self.pane_shown():
            self.pane.ensure_built()
            self.pane.update_caption()
            fs = self.ensure_loaded()
            if fs is not None:
                self.pane.sync()

    def active_changed(self) -> None:
        view = self.frame.active_view()
        if view is not None:
            self.update_view(view)

    # -- status bar -------------------------------------------------------------------------
    def status_text(self) -> str:
        fs = self.fs
        if fs is None or not self.hub.enabled():
            return ""
        if fs.busy:
            return fs.busy
        if not fs.ok or not bool(self.app.settings.get("forge.status_bar", True)):
            return ""
        pending = fs.pending.comments_count if fs.pending is not None else 0
        return model.status_text(fs.current, fs.threads, pending)

    def update_status(self) -> None:
        frame = self.frame
        if self.closed or not frame or frame.IsBeingDeleted():
            return
        text = self.status_text()
        if text != self._status:
            self._status = text
            frame.set_review_status(text)

    # -- editor threads ---------------------------------------------------------------------
    def refresh_views(self) -> None:
        for key, tab in list(self.patches.items()):
            if not tab.view:
                del self.patches[key]
        active = self.frame.active_view()
        for view in self.frame.views():
            if view is active or id(view) in self.docs or id(view) in self.patches:
                self.update_view(view)
        for key, doc in list(self.docs.items()):
            if not doc.view:
                del self.docs[key]

    # -- helpers ----------------------------------------------------------------------------
    def need_repo(self) -> ForgeState | None:
        fs = self.ensure_loaded(retry=True)
        if fs is None:
            return None
        if not fs.ok:
            if fs.loading or fs.status == "opening":
                self.frame.set_status_message("Code review: still loading…")
            elif fs.problem is not None:
                hint = f" — {fs.problem.hint}" if fs.problem.hint else ""
                self.frame.show_error(f"{fs.problem.message}{hint}")
            return None
        return fs

    def need_current(self, *, open_only: bool = True) -> tuple[ForgeState, ChangeRequest] | None:
        """The current branch's change request (the one checked out), else a message."""
        fs = self.need_repo()
        if fs is None:
            return None
        cr = fs.current
        if cr is None:
            if fs.loading:
                self.frame.set_status_message("Code review: still loading…")
            else:
                self.frame.set_status_message(
                    f"The current branch has no {fs.noun} (check one out, or create one)"
                )
            return None
        if open_only and not cr.is_open:
            self.frame.set_status_message(f"{cr.ref} is {cr.state}")
            return None
        return fs, cr

    def target(self) -> tuple[ForgeState, ChangeRequest] | None:
        """The pane's selected change request (pane shown), else the current branch's."""
        fs = self.need_repo()
        if fs is None:
            return None
        sel = self.pane.selection_for(fs) if self.pane_shown() else None
        if sel is not None:
            return fs, sel
        return self.need_current(open_only=False)

    def run(
        self,
        fs: ForgeState,
        coro: Any,
        *,
        label: str = "",
        done: str | Callable[[Any], None] | None = None,
        on_error: Callable[[BaseException], None] | None = None,
        reload: bool = True,
        cr: ChangeRequest | None = None,
        what: str | None = None,
    ) -> None:
        """Run a user-started operation: ``label`` names it (a failure becomes a Problems
        entry, a success clears the same kind's for ``cr``); ``what`` is the entry's kind
        when the label has a variable part (default: the label)."""

        def ok(result: Any) -> None:
            if callable(done):
                done(result)
            elif done:
                self.frame.set_status_message(done)
            self.pane.after_operation()

        self.hub.run(
            fs,
            coro,
            label=label,
            on_done=ok,
            on_error=on_error,
            reload=reload,
            what=label if what is None else what,
            cr=cr,
        )

    # -- pane -------------------------------------------------------------------------------
    def show_pane(self, *, select: ChangeRequest | None = None, current: bool = False) -> None:
        frame = self.frame
        frame.panes.show("review", True)
        frame.after_layout_change()
        if select is not None:
            self.pane.select_number(select.number, reload=True)
        elif current and self.fs is not None and self.fs.current is not None:
            self.pane.select_number(self.fs.current.number)

    def toggle_pane(self) -> None:
        self.frame.panes.toggle("review")
        self.frame.after_layout_change()

    def show_in_pane(self, number: int) -> None:
        """Show the pane with ``number`` of the window's repository selected."""
        self.frame.panes.show("review", True)
        self.frame.after_layout_change()
        self.pane.select_number(number, reload=True)

    def show_waiting(self) -> None:
        """Show the pane filtered to the ones waiting for my review."""
        self.frame.panes.show("review", True)
        self.frame.after_layout_change()
        self.pane.set_filter("waiting", shortcut=True)  # shown, not saved for the project

    def report(
        self, exc: BaseException, *, what: str = "", cr: ChangeRequest | None = None
    ) -> None:
        self.hub.report(self.fs, exc, what=what, cr=cr)

    # -- Problems pane ----------------------------------------------------------------------
    def _register_problems(self) -> None:
        """List the failed operations in this window's Problems pane; activating a row shows
        the Code Review pane (``show_problem``)."""
        from untitled3000.core import review_problems as rp
        from untitled3000.ui.problems import PseudoSource

        problems = self.hub.problems
        self.frame.problems.add_store(problems.window_store(id(self)))

        def label(row: Any) -> str:
            e = problems.entry_for_uri(row.uri)
            return (e.subject if e is not None else "") or "Code Review"

        def open_row(row: Any) -> None:
            e = problems.entry_for_uri(row.uri)
            if e is not None:
                self.show_problem(e)

        self.frame.problems.add_pseudo(PseudoSource(rp.SCHEME, label, open_row))

    def show_problem(self, entry: Any) -> None:
        """Activate a Problems entry: the Code Review pane, with the change request the
        operation was about selected (when it belongs to this window's repository)."""
        fs = self.fs
        if fs is None or fs.key != entry.repo:
            return  # another repository's entry: nothing to show in this window
        if entry.number is not None and fs.ok:
            self.show_in_pane(entry.number)
        else:
            self.frame.panes.show("review", True)
            self.frame.after_layout_change()
