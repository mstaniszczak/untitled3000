"""Pull / merge request operations: open, refresh, draft, checkout, merge, create."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from untitled3000.ui.forge import LazyModule
from untitled3000.ui.forge.host import ForgeHost

if TYPE_CHECKING:
    from untitled3000.services.forge import (
        ChangeRequest,
        CreateResult,
        ForgeRepo,
    )
    from untitled3000.ui.forge import dialogs, model
    from untitled3000.ui.forge.hub import ForgeState
else:
    dialogs = LazyModule("untitled3000.ui.forge.dialogs")
    model = LazyModule("untitled3000.ui.forge.model")


class RequestsMixin(ForgeHost):
    # -- change requests --------------------------------------------------------------------
    def open_in_browser(self, cr: ChangeRequest | None = None) -> None:
        if cr is None:
            found = self.target()
            if found is None:
                return
            cr = found[1]
        if cr.url:
            dialogs.open_url(cr.url)
            self.frame.set_status_message(f"Opened {cr.ref} in the browser")

    def refresh(self) -> None:
        fs = self.ensure_loaded()
        if fs is None:
            return
        self.hub.refresh_requested.add(fs.key)  # a good load clears this repository's entries
        if not fs.loading:
            self.hub.load(fs)
        self.pane.reload()
        for tab in list(self.patches.values()):
            if tab.view and tab.fs is fs:
                self.refresh_patch(tab)
        from untitled3000.ui import diffview

        for dt in diffview.tabs(self.frame):  # pull / merge request diffs: the newest head
            if dt.review is not None and dt.state is fs.git_state:
                dt.controller.refresh(keep=True)
        self.frame.set_status_message("Code review: refreshing…")

    def set_draft(self, cr: ChangeRequest | None, draft: bool) -> None:
        if cr is None:
            found = self.target()
            if found is None:
                return
            fs, cr = found
        else:
            fs = self.need_repo()
            if fs is None:
                return
        repo = fs.repo
        assert repo is not None
        if not cr.is_open:
            self.frame.set_status_message(f"{cr.ref} is {cr.state}")
            return
        if cr.draft == draft:
            self.frame.set_status_message(f"{cr.ref} is {'a draft' if draft else 'ready'} already")
            return
        what = "draft" if draft else "ready for review"
        self.run(
            fs,
            repo.set_draft(cr, draft),
            label="Updating…",
            done=f"{cr.ref} is {what}",
            cr=cr,
            what="Changing the draft state",
        )

    def checkout(self, cr: ChangeRequest | None = None) -> None:
        fs = self.need_repo()
        if fs is None:
            return
        repo = fs.repo
        assert repo is not None
        if cr is None:
            sel = self.pane.selected if self.pane_shown() else None
            if sel is not None:
                cr = sel
            else:
                self._pick_and_checkout(fs, repo)
                return
        status = fs.git_state.status
        dirty = [
            e.path
            for e in (status.entries if status else ())
            if e.kind not in ("untracked", "ignored")
        ]
        if dirty:
            names = ", ".join(p.rsplit("/", 1)[-1] for p in dirty[:5])
            more = f" and {len(dirty) - 5} more" if len(dirty) > 5 else ""
            if not dialogs.confirm(
                self.frame,
                f"The working tree has uncommitted changes ({names}{more}).\n\n"
                f"Check out {cr.ref} anyway? git keeps the changes if they do not conflict, "
                "otherwise it refuses.",
                action="Check Out",
            ):
                return
        git_state = fs.git_state

        def done(branch: str) -> None:
            self.frame.set_status_message(f"Checked out {cr.ref} as {branch}")
            self.app.git.refresh(git_state, delay=0)
            self.app.watcher.poll_all_now()

        self.run(fs, repo.checkout(cr), label=f"Checking out {cr.ref}…", done=done, cr=cr)

    def _pick_and_checkout(self, fs: ForgeState, repo: ForgeRepo) -> None:
        from untitled3000.ui.palette import QuickItem

        def show(page: Any) -> None:
            items = [
                QuickItem(f"{c.ref} {c.title}", f"{c.author} · {c.source_branch}", c)
                for c in page.items
            ]
            if not items:
                self.frame.set_status_message(f"No open {fs.noun}s")
                return
            self.frame.quick_panel().show(
                items, lambda it: self.checkout(it.payload), placeholder=f"Check out a {fs.noun}…"
            )

        self.hub.run(fs, repo.list_change_requests("open"), on_done=show, reload=False)

    def merge(self, cr: ChangeRequest | None = None) -> None:
        if cr is None:
            found = self.target()
            if found is None:
                return
            fs, cr = found
        else:
            fs = self.need_repo()
            if fs is None:
                return
        repo = fs.repo
        assert repo is not None
        if not cr.is_open:
            self.frame.set_status_message(f"{cr.ref} is {cr.state}")
            return
        c = cr

        def ask(full: ChangeRequest) -> None:
            warn = []
            if full.draft:
                warn.append(
                    f"It is a draft — mark it ready first ({fs.noun}s in draft cannot be merged)."
                )
            if full.mergeable == "conflicting":
                warn.append("It has merge conflicts with the target branch.")
            if full.checks.state in ("failure", "pending"):
                warn.append(f"Checks: {full.checks.state}.")
            if full.review_decision in ("changes_requested", "review_required"):
                warn.append(f"Review: {full.review_decision.replace('_', ' ')}.")
            methods = (
                ["merge", "squash", "rebase"] if repo.kind == "github" else ["merge", "squash"]
            )
            answer = dialogs.ask_merge(
                self.frame,
                f"{full.ref} {full.title} ({full.source_branch} → {full.target_branch})",
                methods,
                warning="\n".join(warn),
            )
            if answer is None:
                return
            self.run(
                fs,
                repo.merge(full, answer.method, delete_branch=answer.delete_branch),  # type: ignore[arg-type]
                label=f"Merging {full.ref}…",
                done=f"Merged {full.ref}",
                cr=full,
            )

        self.hub.run(
            fs, repo.get(c.number), on_done=ask, reload=False, what="Preparing the merge", cr=c
        )

    def create(self) -> None:
        fs = self.need_repo()
        if fs is None:
            return
        repo = fs.repo
        assert repo is not None
        status = fs.git_state.status
        branch = status.branch.head if status is not None else None
        if branch is None:
            self.frame.show_error(f"Create {fs.noun}: HEAD is detached — check out a branch first")
            return
        git_repo = fs.git_state.repo
        b = branch

        async def prepare() -> tuple[str, str | None, list[str]]:
            base = await repo.default_branch()
            message = await git_repo.head_message()
            branches = await git_repo.branches()
            remote = repo.ref.remote or "origin"
            names = [
                x.name.split("/", 1)[1]
                for x in branches
                if x.is_remote and x.name.startswith(remote + "/") and not x.symref
            ]
            return base, message, names

        def ask(result: tuple[str, str | None, list[str]]) -> None:
            base, message, names = result
            subject, body = model.split_message(message)
            defaults = dialogs.CreateDefaults(
                noun=fs.noun,
                branch=b,
                base=base,
                bases=tuple(n for n in names if n != b),
                title=model.default_title(b, subject),
                body=body,
            )
            answer = dialogs.ask_create(self.frame, defaults)
            if answer is not None:
                self._do_create(fs, answer, push=False)

        self.hub.run(fs, prepare(), on_done=ask, reload=False)

    def _do_create(self, fs: ForgeState, inp: dialogs.CreateInput, *, push: bool) -> None:
        from untitled3000.services.forge import BranchNotPushed

        repo = fs.repo
        assert repo is not None

        def created(res: CreateResult) -> None:
            cr = res.change_request
            msg = f"Created {cr.ref}{' (draft)' if cr.draft else ''}"
            if res.pushed:
                msg += " — the branch was pushed first"
            if res.warnings:
                self.frame.show_error(f"{msg}; {'; '.join(res.warnings)}")
            else:
                self.frame.set_status_message(msg)
            self.app.git.refresh(fs.git_state, delay=0)
            self.show_pane(select=cr)
            if cr.url and dialogs.confirm(
                self.frame, f"{msg}.\n\nOpen {cr.ref} in the browser?", action="Open"
            ):
                dialogs.open_url(cr.url)

        def failed(exc: BaseException) -> None:
            if isinstance(exc, BranchNotPushed):
                if exc.reason == "ahead":
                    why = f"The branch {exc.branch} has {exc.ahead} commit(s) that are not pushed."
                else:
                    why = f"The branch {exc.branch} is not on the remote yet."
                if dialogs.confirm(
                    self.frame,
                    f"{why}\n\nPush it and create the {fs.noun}?",
                    action="Push and Create",
                ):
                    self._do_create(fs, inp, push=True)
                return
            self.hub.report(fs, exc, what="Creating")

        self.run(
            fs,
            repo.create(
                inp.title,
                inp.body,
                base=inp.base or None,
                draft=inp.draft,
                reviewers=model.parse_names(inp.reviewers),
                labels=model.parse_labels(inp.labels),
                push=push,
            ),
            label="Pushing and creating…" if push else f"Creating the {fs.noun}…",
            done=created,
            on_error=failed,
        )
