"""Comment and review operations: replies, resolve, edit, delete, suggestions, pending reviews."""

from __future__ import annotations

from collections.abc import Callable, Coroutine
from typing import TYPE_CHECKING, Any

import wx.stc as stc

from untitled3000.ui.forge import LazyModule
from untitled3000.ui.forge.host import (
    ForgeHost,
    PatchTab,
    ThreadItem,
    _short,
)

if TYPE_CHECKING:
    from untitled3000.core.patch_lines import PatchRange
    from untitled3000.services.forge import (
        ChangedFile,
        ChangeRequest,
        Comment,
        DiffPosition,
        ForgeRepo,
        LineEdit,
        PendingReview,
        ReviewThread,
    )
    from untitled3000.ui.editor.view import EditorView
    from untitled3000.ui.forge import dialogs, model
    from untitled3000.ui.forge.hub import ForgeState
else:
    dialogs = LazyModule("untitled3000.ui.forge.dialogs")
    model = LazyModule("untitled3000.ui.forge.model")


class CommentsMixin(ForgeHost):
    # -- threads: reply / resolve / edit / delete -------------------------------------------
    def reply(self, fs: ForgeState, cr: ChangeRequest, thread: ReviewThread) -> None:
        repo = fs.repo
        if repo is None:
            return
        if not thread.viewer_can_reply:
            self.frame.set_status_message("You cannot reply to this thread")
            return
        pending = fs.pending if fs.current is not None and fs.current.number == cr.number else None
        first = thread.first
        context = f"{first.author}: {_short(first.body, 80)}" if first is not None else ""
        answer = dialogs.ask_comment(
            self.frame,
            f"Reply — {model.thread_label(thread, width=40)}",
            context=context,
            pending=pending.comments_count if pending is not None else None,
            allow_review=cr.is_open,
        )
        if answer is None:
            return

        self._post_with_review(
            fs,
            repo,
            cr,
            answer,
            pending,
            lambda review: repo.reply(cr, thread, answer.body, review=review),
            label="Replying…",
            in_review="Reply added to your review",
            alone="Reply posted",
        )

    def _post_with_review(
        self,
        fs: ForgeState,
        repo: ForgeRepo,
        cr: ChangeRequest,
        answer: Any,
        pending: PendingReview | None,
        send: Callable[[PendingReview | None], Coroutine[Any, Any, Comment]],
        *,
        label: str,
        in_review: str,
        alone: str,
    ) -> None:
        """Post what the comment dialog returned: into the viewer's pending review
        (``answer.mode == "review"``; one is started when there is none) or on its own.
        ``repo`` is the one read before the dialog: the post still goes ahead (and reports
        its error) when a reload dropped ``fs.repo`` while the dialog was open."""

        async def op() -> Comment:
            review = None
            if answer.mode == "review":
                review = pending or await repo.start_review(cr)
            return await send(review)

        msg = in_review if answer.mode == "review" else alone
        self.run(fs, op(), label=label, done=msg, cr=cr)

    def set_resolved(
        self, fs: ForgeState, cr: ChangeRequest, thread: ReviewThread, resolved: bool
    ) -> None:
        repo = fs.repo
        if repo is None:
            return
        word = "Resolved" if resolved else "Unresolved"
        self.run(
            fs,
            repo.set_resolved(cr, thread, resolved),
            label=f"{word[:-1]}ing…",
            done=f"{word} the thread",
            cr=cr,
            what="Changing the thread's resolved state",
        )

    def edit(self, fs: ForgeState, cr: ChangeRequest, comment: Comment) -> None:
        repo = fs.repo
        if repo is None:
            return
        body = dialogs.ask_text(self.frame, "Edit Comment", initial=comment.body)
        if body is None or body == comment.body:
            return
        self.run(
            fs, repo.edit_comment(cr, comment, body), label="Saving…", done="Comment edited", cr=cr
        )

    def delete(self, fs: ForgeState, cr: ChangeRequest, comment: Comment) -> None:
        repo = fs.repo
        if repo is None:
            return
        if not dialogs.confirm(
            self.frame, f"Delete your comment?\n\n{_short(comment.body, 200)}", action="Delete"
        ):
            return
        self.run(
            fs, repo.delete_comment(cr, comment), label="Deleting…", done="Comment deleted", cr=cr
        )

    def own_comments(self, thread: ReviewThread) -> list[Comment]:
        return [c for c in thread.comments if c.viewer_can_edit]

    def general_comment(self, fs: ForgeState, cr: ChangeRequest) -> None:
        repo = fs.repo
        if repo is None:
            return
        body = dialogs.ask_text(self.frame, f"Comment on {cr.ref}", f"{cr.ref} {cr.title}")
        if body is None:
            return
        self.run(
            fs,
            repo.add_general_comment(cr, body),
            label="Commenting…",
            done="Comment posted",
            cr=cr,
        )

    # -- suggestions ------------------------------------------------------------------------
    def apply_suggestion(
        self, view: EditorView, item: ThreadItem, comment: Comment | None = None
    ) -> None:
        tab = self.patch_tab(view)
        if tab is not None:
            self._apply_from_patch(tab, item, comment)
            return
        fs = self.fs
        cr = fs.current if fs is not None else None
        repo = fs.repo if fs is not None else None
        if fs is None or cr is None or repo is None:
            return
        comments = [c for c in item.thread.comments if c.suggestions]
        if comment is None:
            if not comments:
                self.frame.set_status_message("This thread has no suggested change")
                return
            comment = comments[-1]
        text = view.GetText()
        counter = view.change_counter
        thread = item.thread
        c = comment

        def ready(edit: LineEdit) -> None:
            if not view:
                return
            if view.change_counter != counter:
                self.frame.set_status_message("The file changed meanwhile — try again")
                return
            if not edit.exact and not dialogs.confirm(
                self.frame,
                "The commented code changed since the suggestion was made (or the comment "
                f"is outdated).\n\nReplace lines {edit.start}-{edit.end} anyway?",
                action="Apply",
            ):
                return
            self.apply_edit(view, edit)
            self.frame.set_status_message(
                f"Applied {c.author}'s suggestion (lines {edit.start}-{edit.end}) — "
                "review and commit it"
            )
            self.remap(view)

        self.hub.run(
            fs, repo.suggestion_edit(cr, thread, c, text=text), on_done=ready, reload=False
        )

    def _apply_from_patch(self, tab: PatchTab, item: ThreadItem, comment: Comment | None) -> None:
        """Apply Suggestion in a diff tab: to the working-tree file (opened for it), which
        only exists for the checked-out change request; new side only."""
        thread = item.thread
        if not self.is_current(tab):
            self.frame.set_status_message(
                f"Check out {tab.cr.ref} to apply its suggestions to your files"
            )
            return
        if thread.side != "new" or thread.path is None:
            self.frame.set_status_message("Suggestions apply to the new side only")
            return
        path = tab.fs.git_state.repo.abspath(thread.path)
        if not path.exists():
            self.frame.show_error(f"{thread.path} does not exist in the working tree")
            return

        def arrived(v: EditorView) -> None:
            self.apply_suggestion(v, ThreadItem(thread, item.loc), comment)

        self.frame.open_file(path, then=arrived)

    def apply_edit(self, view: EditorView, edit: LineEdit) -> None:
        """Replace lines ``edit.start..edit.end`` (1-based) as one undo step, with the
        buffer's line endings."""
        eol = {stc.STC_EOL_CRLF: "\r\n", stc.STC_EOL_CR: "\r"}.get(view.GetEOLMode(), "\n")
        count = view.GetLineCount()
        start = view.PositionFromLine(max(0, edit.start - 1))
        if edit.end < count:
            end = view.PositionFromLine(edit.end)
            repl = "".join(ln + eol for ln in edit.lines)
        else:  # the last line has no line end
            end = view.GetLength()
            repl = eol.join(edit.lines)
        with view.undo_group():
            view.SetTargetRange(start, end)
            view.ReplaceTarget(repl)
        view.GotoPos(start)

    # -- new comments -----------------------------------------------------------------------
    def add_comment(self, view: EditorView | None) -> None:
        if view is None:
            return
        tab = self.patch_tab(view)
        if tab is not None:
            self._comment_in_patch(view, tab)
            return
        found = self.need_current()
        if found is None:
            return
        fs, cr = found
        repo = fs.repo
        path = view.buffer.path
        rel = fs.git_state.relpath(path) if path is not None else None
        if repo is None or rel is None:
            self.frame.set_status_message("This file is not in the repository")
            return
        a = view.GetSelectionNAnchor(view.GetMainSelection())
        c = view.GetSelectionNCaret(view.GetMainSelection())

        def lc(pos: int) -> tuple[int, int]:
            line = view.LineFromPosition(pos)
            return line, pos - view.PositionFromLine(line)

        line, start = model.comment_lines(lc(a), lc(c))
        text = view.GetText()

        async def find() -> tuple[DiffPosition, PendingReview | None]:
            pos = await repo.position_for(cr, rel, line, start_line=start, text=text)
            return pos, await repo.pending_review(cr)

        def found_pos(result: tuple[DiffPosition, PendingReview | None]) -> None:
            pos, pending = result
            self._ask_new_comment(fs, cr, rel, line, start, pos, pending)

        def failed(exc: BaseException) -> None:
            from untitled3000.services.forge import NotInDiff

            if isinstance(exc, NotInDiff):
                self.frame.show_error(
                    f"Cannot comment on {model.lines_label(line, start)}: {exc.reason}"
                )
                return
            self.hub.report(fs, exc)

        self.hub.run(fs, find(), on_done=found_pos, on_error=failed, reload=False)

    def _ask_new_comment(
        self,
        fs: ForgeState,
        cr: ChangeRequest,
        rel: str,
        line: int,
        start: int | None,
        pos: DiffPosition,
        pending: PendingReview | None,
    ) -> None:
        repo = fs.repo
        if repo is None:
            return
        where = f"{rel} — {model.lines_label(line, start)}"
        if not pos.in_diff:
            where += " (outside the diff)"
        answer = dialogs.ask_comment(
            self.frame,
            f"Comment on {cr.ref}",
            context=where,
            pending=pending.comments_count if pending is not None else None,
        )
        if answer is None:
            return

        self._post_with_review(
            fs,
            repo,
            cr,
            answer,
            pending,
            lambda review: repo.add_comment(cr, pos, answer.body, review=review),
            label="Commenting…",
            in_review="Comment added to your review",
            alone="Comment posted",
        )

    def _comment_in_patch(self, view: EditorView, tab: PatchTab) -> None:
        """A new comment on the caret's row / the selected rows of a diff tab, on the rows'
        own sides. The change request's head is checked first: when it moved since the diff
        was read, nothing is posted and a refresh is offered."""
        from untitled3000.core.patch_lines import RangeError
        from untitled3000.services.forge import position_from_patch

        fs = tab.fs
        repo = fs.repo
        cr = tab.cr
        if not fs.ok or repo is None:
            self.need_repo()
            return
        if not cr.is_open:
            self.frame.set_status_message(f"{cr.ref} is {cr.state}")
            return
        sel = view.GetMainSelection()

        def lc(pos: int) -> tuple[int, int]:
            line = view.LineFromPosition(pos)
            return line, pos - view.PositionFromLine(line)

        line, start = model.comment_lines(
            lc(view.GetSelectionNAnchor(sel)), lc(view.GetSelectionNCaret(sel))
        )
        try:
            rng = tab.pmap.selection((start or line) - 1, line - 1)
        except RangeError as e:
            self.frame.show_error(f"Cannot comment here: {e.message}")
            return
        f = tab.files[rng.end.file]
        pos = position_from_patch(cr, f, rng)
        current = self.is_current(tab)

        async def check() -> tuple[ChangeRequest, PendingReview | None]:
            fresh = await repo.get(cr.number)
            return fresh, (await repo.pending_review(fresh) if current else None)

        def checked(result: tuple[ChangeRequest, PendingReview | None]) -> None:
            fresh, pending = result
            if fresh.head_sha != cr.head_sha:
                if dialogs.confirm(
                    self.frame,
                    f"{cr.ref} has new commits since this diff was opened, so the line may "
                    "not be where it was. Nothing was posted.\n\nRefresh the diff now (then "
                    "comment again)?",
                    action="Refresh Diff",
                ):
                    self.refresh_patch(tab)
                else:
                    self.frame.set_status_message("Not posted: the diff is out of date")
                return
            self._ask_patch_comment(tab, f, rng, pos, pending if current else None, current)

        self.hub.run(fs, check(), on_done=checked, reload=False)

    def _ask_patch_comment(
        self,
        tab: PatchTab,
        f: ChangedFile,
        rng: PatchRange,
        pos: DiffPosition,
        pending: PendingReview | None,
        current: bool,
    ) -> None:
        from untitled3000.services.forge import parse_suggestions
        from untitled3000.services.forge.patch import suggestion_allowed

        fs, cr, repo = tab.fs, tab.cr, tab.fs.repo
        if repo is None:
            return
        allowed = suggestion_allowed(rng)
        where = f"{f.path} — {model.patch_range_label(rng)}"
        if not current:
            where += f"\n(a single comment: {cr.ref} is not checked out, so no pending review)"
        answer = dialogs.ask_comment(
            self.frame,
            f"Comment on {cr.ref}",
            context=where,
            pending=pending.comments_count if pending is not None else None,
            allow_review=current,
            suggestions=allowed,
        )
        if answer is None:
            return
        if not allowed and parse_suggestions(answer.body):
            self.frame.show_error(
                "Not posted: a suggested change replaces lines of the new version — comment "
                "on added or unchanged lines for it"
            )
            return

        self._post_with_review(
            fs,
            repo,
            cr,
            answer,
            pending,
            lambda review: repo.add_comment(cr, pos, answer.body, review=review),
            label="Commenting…",
            in_review="Comment added to your review",
            alone="Comment posted",
        )

    # -- reviews ----------------------------------------------------------------------------
    def start_review(self) -> None:
        found = self.need_current()
        if found is None:
            return
        fs, cr = found
        repo = fs.repo
        assert repo is not None
        if fs.pending is not None:
            n = fs.pending.comments_count
            self.frame.set_status_message(f"A review is already pending ({n} comments)")
            return
        self.run(
            fs,
            repo.start_review(cr),
            label="Starting a review…",
            done="Review started: new comments and replies are added to it until you submit",
            cr=cr,
        )

    def submit_review(self) -> None:
        """Review the pane's selected change request (pane shown), else the current
        branch's. Only the current one has its pending review loaded: for another one it
        is asked for first."""
        found = self.target()
        if found is None:
            return
        fs, cr = found
        repo = fs.repo
        assert repo is not None
        if not cr.is_open:
            self.frame.set_status_message(f"{cr.ref} is {cr.state}")
            return
        if fs.current is not None and fs.current.number == cr.number:
            self._submit_review(fs, cr, fs.pending)
            return
        self.run(
            fs,
            repo.pending_review(cr),
            label=f"Loading your pending review of {cr.ref}…",
            done=lambda pending: self._submit_review(fs, cr, pending),
            reload=False,
            cr=cr,
            what="Loading your pending review",
        )

    def _submit_review(
        self, fs: ForgeState, cr: ChangeRequest, pending: PendingReview | None
    ) -> None:
        repo = fs.repo
        if repo is None:
            return
        note = ""
        if not repo.can_request_changes:
            note = "GitLab: Request changes is not available through its API."
        from untitled3000.services.forge.approval import approval_blocker

        answer = dialogs.ask_submit(
            self.frame,
            noun=f"{cr.ref} {cr.title}",
            pending=pending.comments_count if pending is not None else 0,
            can_request_changes=repo.can_request_changes,
            note=note,
            approve_blocked=approval_blocker(cr),
        )
        if answer is None:
            return

        def done(warnings: tuple[str, ...]) -> None:
            word = {"approve": "Approved", "request_changes": "Requested changes on"}.get(
                answer.verdict, "Reviewed"
            )
            msg = f"{word} {cr.ref}"
            if warnings:
                self.frame.show_error(f"{msg} — {'; '.join(warnings)}")
            else:
                self.frame.set_status_message(msg)

        self.run(
            fs,
            repo.submit_review(cr, pending, answer.verdict, answer.body),
            label="Submitting the review…",
            done=done,
            cr=cr,
        )

    def discard_review(self) -> None:
        found = self.need_current()
        if found is None:
            return
        fs, cr = found
        repo = fs.repo
        assert repo is not None
        pending = fs.pending
        if pending is None:
            self.frame.set_status_message("No pending review")
            return
        n = pending.comments_count
        if not dialogs.confirm(
            self.frame,
            f"Discard your pending review on {cr.ref} and its {n} comment(s)?",
            action="Discard",
        ):
            return
        self.run(
            fs,
            repo.discard_review(cr, pending),
            label="Discarding…",
            done="Review discarded",
            cr=cr,
        )

    def unapprove(self) -> None:
        found = self.target()
        if found is None:
            return
        fs, cr = found
        repo = fs.repo
        assert repo is not None
        if not repo.can_unapprove:
            self.frame.set_status_message(
                "GitHub has no un-approve (dismissing needs admin rights)"
            )
            return
        self.run(
            fs, repo.unapprove(cr), label="Revoking…", done=f"Approval of {cr.ref} revoked", cr=cr
        )
