"""Operations behind the git commands: stage, discard, diff tabs, commit, branches, remotes."""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import Callable, Collection
from typing import TYPE_CHECKING

from untitled3000.ui.git import dialogs
from untitled3000.ui.git.host import (
    REVIEW_CHECK_S,
    GitHost,
    _first,
    _names,
)
from untitled3000.ui.git.model import (
    hunk_at,
    worktree_to_index_line,
)

if TYPE_CHECKING:
    from untitled3000.core.gitdiff import FileDiff
    from untitled3000.services.git import Progress
    from untitled3000.ui.editor.view import EditorView
    from untitled3000.ui.git.hub import RepoState

log = logging.getLogger(__name__)


class OperationsMixin(GitHost):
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
