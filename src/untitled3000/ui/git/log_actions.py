"""What the Git Log's commit menu does (``git.checkout_commit``, ``git.create_branch_at``,
``git.create_tag_at``, ``git.cherry_pick``, ``git.revert_commit``, ``git.reset_to_commit``,
``git.compare_with_local`` and the continue / abort of a stopped cherry-pick / revert).

:class:`CommitActions` belongs to the :class:`~untitled3000.ui.git.log_controller.GitLogController`
(``controller.actions``). Every action asks what it must (a name, a confirmation), runs the git
commands through the hub (off the GUI thread, in the command log, errors shown with git's own
message) and afterwards reads the log again. A dirty tree is never stashed for the user: git
refuses and says why. The pure parts (which files a hard reset would cost, the texts of the
questions) are plain functions so tests need no window.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

from untitled3000.core.diffview import short_oid

if TYPE_CHECKING:
    from untitled3000.services.git import PickResult, RefSnapshot, Status
    from untitled3000.services.git.models import OperationKind
    from untitled3000.ui.git.hub import RepoState
    from untitled3000.ui.git.log_controller import GitLogController

log = logging.getLogger(__name__)

type Pick = Literal["cherry_pick", "revert"]
type ResetMode = Literal["soft", "mixed", "hard"]

MAX_LISTED = 12  # files named in the Reset Hard question; the rest is counted
PICK_NAMES: dict[str, str] = {"cherry_pick": "Cherry-pick", "revert": "Revert"}


def files_losing_changes(status: Status) -> list[str]:
    """Repository-relative paths whose staged / unstaged / conflicted changes a
    ``reset --hard`` throws away (tracked files only: untracked ones stay)."""
    return [e.path for e in status.entries if e.kind not in ("untracked", "ignored")]


def branches_at(snap: RefSnapshot | None, oid: str) -> list[str]:
    """Local branches (not the checked-out one) that point at ``oid``, by name."""
    if snap is None:
        return []
    return sorted(
        r.name for r in snap.refs if r.kind == "branch" and r.oid == oid and not r.current
    )


@dataclass(frozen=True)
class ResetPlan:
    """What a hard reset costs, looked at before asking: ``lost`` tracked files with changes,
    ``in_the_way`` untracked / ignored files of the working tree that files of the target
    commit overwrite, ``not_kept`` ``(path, reason)`` of those Local History will not keep,
    ``history_on`` Local History is on."""

    lost: list[str] = field(default_factory=list)
    in_the_way: list[str] = field(default_factory=list)
    not_kept: list[tuple[str, str]] = field(default_factory=list)
    history_on: bool = True


NOT_KEPT_WHY = {
    "too_big": "too big for Local History (history.max_file_kb)",
    "binary": "binary",
    "excluded": "excluded from Local History (history.exclude)",
    "unreadable": "cannot be read",
}


def _listed(paths: list[str]) -> list[str]:
    lines = [f"  {p}" for p in paths[:MAX_LISTED]]
    if len(paths) > MAX_LISTED:
        lines.append(f"  … and {len(paths) - MAX_LISTED} more")
    return lines


def reset_question(
    mode: ResetMode,
    target: str,
    subject: str,
    branch: str | None,
    plan: ResetPlan | None = None,
) -> str:
    """The text of the confirmation of a reset (``target``: the short hash; ``plan``: for
    ``hard``)."""
    where = f"branch {branch}" if branch else "the detached HEAD"
    head = f"Reset {where} to {target}" + (f" ({subject})" if subject else "") + "?"
    if mode == "soft":
        return (
            f"{head}\n\nSoft: the commits after it are undone; the index and the files stay "
            "as they are."
        )
    if mode == "mixed":
        return (
            f"{head}\n\nMixed: the commits after it are undone and the index is reset; "
            "the files keep their content (their changes show as unstaged)."
        )
    plan = plan or ResetPlan()
    lines = [head, "", "Hard: the index and the files become exactly that commit."]
    if plan.lost:
        lines += ["", f"These {len(plan.lost)} file(s) lose their changes:", *_listed(plan.lost)]
    else:
        lines += ["", "There are no uncommitted changes to lose."]
    if plan.in_the_way:
        lines += [
            "",
            f"These {len(plan.in_the_way)} untracked or ignored file(s) are in the way of "
            "files of that commit and are overwritten:",
            *_listed(plan.in_the_way),
        ]
    lines += ["", "Other untracked and ignored files are not touched."]
    if not (plan.lost or plan.in_the_way):
        return "\n".join(lines)
    if not plan.history_on:
        lines += [
            "",
            "WARNING: LOCAL HISTORY IS OFF \u2014 these changes CANNOT be restored.",
        ]
        return "\n".join(lines)
    if plan.not_kept:
        lines += [
            "",
            f"WARNING: no copy can be kept of {len(plan.not_kept)} file(s); their changes "
            "CANNOT be restored:",
            *_listed([f"{p} \u2014 {NOT_KEPT_WHY.get(why, why)}" for p, why in plan.not_kept]),
        ]
    lines += [
        "",
        "Before the reset a copy of the other files is kept in Local History (reason: Before "
        "discard), so you can restore them.",
    ]
    return "\n".join(lines)


class CommitActions:
    def __init__(self, controller: GitLogController) -> None:
        self.c = controller

    # -- plumbing -------------------------------------------------------------------------
    @property
    def frame(self) -> Any:
        return self.c.frame

    def _state(self) -> RepoState | None:
        st = self.c.state
        if st is None:
            self.frame.set_status_message("Git Log: no repository")
        return st

    def _target(self, oid: str | None) -> str | None:
        target = oid or self.c.selected
        if not target:
            self.frame.set_status_message("Git Log: no commit selected")
        return target

    def _subject(self, oid: str) -> str:
        model = self.c.model
        row = model.row_for(oid) if model is not None else None
        return row.subject if row is not None else ""

    def _run(
        self,
        st: RepoState,
        coro: Any,
        label: str,
        done: Callable[[Any], None],
        on_error: Callable[[BaseException], None] | None = None,
        *,
        select: Callable[[Any], str | None] | None = None,
    ) -> None:
        """Run ``coro`` as the labelled operation ``label``; on success ``done(result)``, the
        files on disk are looked at again and the log is read again (``select(result)``: the
        commit to select in the new list)."""
        if st.running(label):
            self.frame.set_status_message(f"{label} already running")
            coro.close()
            return
        c = self.c

        def finished(result: Any) -> None:
            c.app.watcher.poll_all_now()  # the files on disk changed
            try:
                done(result)
            finally:  # the list is read again whatever the message code did
                if st is c.state and not c.closed:  # not when another project is shown now
                    if select is not None:
                        c.select_after_reload(select(result))
                    c.reload(keep=True)

        c.hub.run(st, coro, label=label, on_done=finished, on_error=on_error)

    # -- checkout / branch / tag -----------------------------------------------------------
    def checkout(self, oid: str | None) -> None:
        """Check a commit out: a branch pointing at it (chosen first) or a detached HEAD."""
        from untitled3000.ui.git import dialogs

        st, target = self._state(), self._target(oid)
        if st is None or target is None:
            return
        short = short_oid(target)
        names = branches_at(self.c.refs, target)
        branch: str | None = None
        if names:
            choices = [f"Switch to branch {n}" for n in names] + [f"Detached HEAD at {short}"]
            picked = dialogs.choose(self.frame, f"Check out {short}:", choices)
            if picked is None:
                return
            branch = names[picked] if picked < len(names) else None
        repo = st.repo
        if branch is not None:
            name = branch
            self._run(
                st,
                repo.checkout(name),
                f"Checking out {name}…",
                lambda _r: self.frame.set_status_message(f"Switched to {name}"),
            )
            return
        self._run(
            st,
            repo.checkout_commit(target),
            f"Checking out {short}…",
            lambda _r: self.frame.set_status_message(
                f"HEAD is detached at {short}: commits made now belong to no branch"
            ),
        )

    def new_branch(self, oid: str | None) -> None:
        from untitled3000.ui.git import dialogs

        st, target = self._state(), self._target(oid)
        if st is None or target is None:
            return
        short = short_oid(target)
        name = dialogs.ask_text(self.frame, f"New branch at {short}:")
        if not name:
            return
        self._run(
            st,
            st.repo.create_branch(name, start=target, checkout=False),
            f"Creating {name}…",
            lambda _r: self.frame.set_status_message(
                f"Created branch {name} at {short} (Checkout… switches to it)"
            ),
        )

    def new_tag(self, oid: str | None) -> None:
        from untitled3000.ui.git import dialogs

        st, target = self._state(), self._target(oid)
        if st is None or target is None:
            return
        short = short_oid(target)
        answer = dialogs.ask_tag(self.frame, f"New tag at {short}:")
        if answer is None or not answer[0]:
            return
        name, message = answer
        self._run(
            st,
            st.repo.create_tag(name, target, message or None),
            f"Tagging {name}…",
            lambda _r: self.frame.set_status_message(
                f"Created {'annotated ' if message else ''}tag {name} at {short}"
            ),
        )

    # -- cherry-pick / revert ----------------------------------------------------------------
    def pick(self, operation: Pick, oid: str | None) -> None:
        """Cherry-pick / revert. Whether the commit is a merge is asked of git (the list's
        rows may have rewritten parents when it is filtered by a path)."""
        st, target = self._state(), self._target(oid)
        if st is None or target is None:
            return
        self.c.hub.run(
            st,
            st.repo.is_merge_commit(target),
            on_done=lambda merge: self._pick_go(operation, st, target, merge),
            refresh=False,
        )

    def _pick_go(self, operation: Pick, st: RepoState, target: str, merge: bool) -> None:
        from untitled3000.ui.git import dialogs

        name = PICK_NAMES[operation]
        short = short_oid(target)
        if merge:
            what = "cherry-picked" if operation == "cherry_pick" else "reverted"
            question = (
                f"{short} is a merge commit. It is {what} relative to its first parent "
                "(git's -m 1): the changes the merge brought into that branch.\n\n"
                f"{name} it?"
            )
            if not dialogs.confirm(self.frame, question, action=name):
                return
        repo = st.repo
        coro = repo.cherry_pick(target) if operation == "cherry_pick" else repo.revert(target)
        self._run(
            st,
            coro,
            f"{name}\u2026 {short}",
            lambda r: self._picked(st, r, short),
            select=lambda r: r.head,
        )

    def _picked(self, st: RepoState, res: PickResult, short: str) -> None:
        name = PICK_NAMES[res.operation]
        if res.state == "done":
            head = short_oid(res.head) if res.head else ""
            tail = " (merge commit: against its first parent)" if res.mainline else ""
            self.frame.set_status_message(f"{name} of {short} done: new commit {head}{tail}")
            return
        self._stopped(st, res)

    def _stopped(self, st: RepoState, res: PickResult) -> None:
        """The operation stopped: say so, and show the conflicts in the Changes pane."""
        name = PICK_NAMES[res.operation]
        if res.conflicted:
            msg = (
                f"{name} stopped: {len(res.conflicted)} file(s) in conflict. Resolve them, "
                "stage them, then Continue (or Abort) in the Git Log"
            )
            if st is self.c.state:  # not when another project is shown now
                w = self.frame
                w.panes.show("git", True)
                w.after_layout_change()
        else:
            msg = f"{name} stopped: nothing left to commit (already in HEAD). Abort to leave it"
        self.frame.set_status_message(msg, 10.0)

    def continue_operation(self, operation: Pick) -> None:
        st = self._state()
        if st is None:
            return
        name = PICK_NAMES[operation]
        self._run(
            st,
            st.repo.continue_operation(operation),
            f"{name} continuing…",
            lambda r: self._continued(st, r),
            select=lambda r: r.head,
        )

    def _continued(self, st: RepoState, res: PickResult) -> None:
        # no "merge commit" note here: the mainline is not known after a restart of the pick
        name = PICK_NAMES[res.operation]
        if res.state == "done":
            self.frame.set_status_message(
                f"{name} finished: new commit {short_oid(res.head or '')}"
            )
        else:
            self._stopped(st, res)

    def abort_operation(self, operation: Pick, *, confirm: bool = True) -> None:
        from untitled3000.ui.git import dialogs

        st = self._state()
        if st is None:
            return
        name = PICK_NAMES[operation]
        if confirm and not dialogs.confirm(
            self.frame,
            f"Abort the {name.lower()}? Everything done for it so far, conflict resolutions "
            "included, is thrown away.",
            action="Abort",
        ):
            return
        self._run(
            st,
            st.repo.abort_operation(operation),
            f"{name} aborting…",
            lambda _r: self.frame.set_status_message(f"{name} aborted"),
        )

    # -- reset -----------------------------------------------------------------------------
    def reset(self, oid: str | None, mode: ResetMode) -> None:
        if mode not in ("soft", "mixed", "hard"):
            self.frame.show_error(f"Git: unknown reset mode {mode!r}")
            return
        st, target = self._state(), self._target(oid)
        if st is None or target is None:
            return
        if mode != "hard":
            self._ask_reset(st, target, mode, None)
            return
        repo = st.repo
        recorder = self.c.app.history_recorder

        async def look() -> tuple[ResetPlan, str | None]:
            # the question lists what the reset costs and what cannot be kept: ask first
            status = await repo.status()
            lost = files_losing_changes(status)
            way = await repo.untracked_in_the_way(target)
            cp = await recorder.plan_checkpoint([repo.abspath(r) for r in [*lost, *way]])
            return ResetPlan(lost, way, list(cp.not_kept), cp.enabled), status.branch.head

        self.c.hub.run(
            st,
            look(),
            on_done=lambda r: self._ask_reset(st, target, mode, r),
            refresh=False,
        )

    def _ask_reset(
        self,
        st: RepoState,
        target: str,
        mode: ResetMode,
        looked: tuple[ResetPlan, str | None] | None,
    ) -> None:
        from untitled3000.ui.git import dialogs

        plan, branch = looked if looked is not None else (None, self._branch(st))
        question = reset_question(mode, short_oid(target), self._subject(target), branch, plan)
        if not dialogs.confirm(self.frame, question, action=f"Reset {mode}"):
            return
        self.run_reset(st, target, mode)

    def _branch(self, st: RepoState) -> str | None:
        status = st.status
        return status.branch.head if status is not None else None

    def run_reset(self, st: RepoState, target: str, mode: ResetMode) -> None:
        """Reset without asking (the question was answered). ``hard`` first keeps the files
        it would overwrite (changed tracked files, untracked / ignored files in the way) in
        Local History and does not reset when that fails. Files Local History does not keep
        (too big, binary, excluded) were named in the question; there is no other backup."""
        from untitled3000.services.local_history.recorder import CheckpointError

        repo = st.repo
        recorder = self.c.app.history_recorder
        short = short_oid(target)

        async def op() -> tuple[int, int]:
            saved = not_kept = 0
            if mode == "hard":
                lost = files_losing_changes(await repo.status())
                way = await repo.untracked_in_the_way(target)
                paths = [repo.abspath(r) for r in [*lost, *way]]
                if paths:
                    cp = await recorder.checkpoint_files(paths)
                    saved, not_kept = len(cp.saved), len(cp.not_kept)
            await repo.reset(target, mode)
            return saved, not_kept

        def done(res: tuple[int, int]) -> None:
            saved, not_kept = res
            tail = ""
            if saved or not_kept:
                tail = f"; {saved} kept in Local History, {not_kept} not kept"
            self.frame.set_status_message(
                f"Reset to {short} ({mode}){tail}", 8.0 if saved or not_kept else 4.0
            )

        def failed(exc: BaseException) -> None:
            if isinstance(exc, CheckpointError):
                self.frame.show_error(
                    f"Reset not done: Local History could not keep a copy of your changes ({exc})"
                )
            else:
                self.c.hub.report(exc)

        self._run(st, op(), f"Resetting to {short}…", done, failed)

    # -- compare with the working tree -----------------------------------------------------
    def compare_with_local(self, oid: str | None) -> None:
        """List the files that differ between the commit and the working tree (a quick panel
        like the branch switcher's: it needs no room in the details panel); choosing one opens
        its diff tab, commit version ↔ file."""
        from untitled3000.ui.palette import QuickItem

        st, target = self._state(), self._target(oid)
        if st is None or target is None:
            return
        short = short_oid(target)

        def listed(files: list[Any]) -> None:
            if not files:
                self.frame.set_status_message(
                    f"No differences between {short} and the working tree"
                )
                return
            items = [
                QuickItem(
                    f"{f.status}  {f.path}",
                    f"was {f.old_path}" if f.old_path else "",
                    f,
                )
                for f in files
            ]

            def chosen(it: QuickItem) -> None:
                self.open_local_diff(target, it.payload.path, it.payload.old_path)

            self.frame.quick_panel().show(
                items, chosen, placeholder=f"Files that differ from {short}\u2026"
            )

        self.c.hub.run(st, st.repo.files_changed_since(target), on_done=listed, refresh=False)

    def open_local_diff(self, oid: str, path: str, old_path: str | None = None) -> None:
        st = self.c.state
        if st is None:
            return
        from untitled3000.ui import diffview
        from untitled3000.ui.diffview.sources import CommitVsWorking

        diffview.open_source(self.frame, CommitVsWorking(st.repo, oid, path, old_path), st)


def operation_of(st: RepoState | None) -> OperationKind | None:
    """The operation in progress in ``st``'s repository (None: none)."""
    merge = st.merge if st is not None else None
    return merge.operation if merge is not None else None
