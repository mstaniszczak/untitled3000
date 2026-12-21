"""App-level owner of the code review state (``Application.forge``): one ``ForgeService``
(created on first use, sharing the git runner's command log so "Git: Show Git Commands"
lists gh / glab calls too) and one :class:`ForgeState` per git repository.

A state opens its ``ForgeRepo`` lazily (provider detection, CLI + login check) and keeps
the **current branch's** pull / merge request with its review threads, the viewer's
pending review and the changed paths — what the status bar and the editor show. Windows
listen (:attr:`ForgeHub.listeners`); every callback runs on the GUI thread.
"""

from __future__ import annotations

import concurrent.futures
import logging
import time
from collections.abc import Callable, Coroutine, Sequence
from typing import TYPE_CHECKING, Any

from untitled3000.core.async_bridge import run_async
from untitled3000.core.hub_ops import ReloadGate, run_operation
from untitled3000.ui.forge import LazyModule

if TYPE_CHECKING:
    from untitled3000.services.forge import (
        ChangeRequest,
        ForgeRepo,
        ForgeService,
        ForgeSettings,
        PendingReview,
        ReviewThread,
    )
    from untitled3000.ui.app import Application
    from untitled3000.ui.forge import model
    from untitled3000.ui.forge.inbox import InboxController
    from untitled3000.ui.forge.model import ForgeStatus, Problem
    from untitled3000.ui.forge.problems import ReviewProblems
    from untitled3000.ui.git.hub import RepoState

else:
    model = LazyModule("untitled3000.ui.forge.model")

log = logging.getLogger(__name__)

Listener = Callable[["ForgeState"], None]


class ForgeState:
    """Code review state of one git repository (worktree)."""

    def __init__(self, hub: ForgeHub, git_state: RepoState) -> None:
        self.hub = hub
        self.git_state = git_state
        self.key = git_state.key
        self.repo: ForgeRepo | None = None
        self.status: ForgeStatus = "idle"
        self.problem: Problem | None = None  # why it is not "ok"
        self.error = ""  # the last refresh failed (data below is older)
        self.current: ChangeRequest | None = None  # the checked-out branch's PR / MR
        self.threads: list[ReviewThread] = []  # of ``current``
        self.pending: PendingReview | None = None  # the viewer's pending review on it
        self.files: frozenset[str] = frozenset()  # changed paths (new and old) of ``current``
        self.branch_key: tuple[str | None, str | None] | None = None  # (head, oid) loaded for
        self.version = 0  # grows when anything above changed
        self.busy: str | None = None
        self.reload = ReloadGate()  # the load: one at a time, one more if asked
        self.last_load = 0.0  # time.monotonic() of the last finished load

    def __repr__(self) -> str:
        return f"ForgeState({self.git_state.name!r}, {self.status}, v{self.version})"

    @property
    def loading(self) -> bool:
        return self.reload.running

    @property
    def kind(self) -> str | None:
        return self.repo.kind if self.repo is not None else None

    @property
    def noun(self) -> str:
        return model.noun(self.kind)

    @property
    def ok(self) -> bool:
        return self.status == "ok" and self.repo is not None

    def git_branch_key(self) -> tuple[str | None, str | None] | None:
        status = self.git_state.status
        if status is None:
            return None
        return status.branch.head, status.branch.oid


class ForgeHub:
    def __init__(self, app: Application) -> None:
        self.app = app
        self.states: dict[str, ForgeState] = {}
        self.listeners: list[Listener] = []
        self._service: ForgeService | None = None
        self._inbox: InboxController | None = None
        self._problems: ReviewProblems | None = None
        self.refresh_requested: set[str] = set()  # states whose next good load clears entries
        # tests: the fake gh / glab (tests/fake_forge.py) instead of the real CLIs
        self.gh_argv: Sequence[str] | None = None
        self.glab_argv: Sequence[str] | None = None
        self.closed = False

    # -- settings / service -----------------------------------------------------------------
    def settings(self) -> ForgeSettings:
        from untitled3000.services.forge import settings_from

        return settings_from(self.app.settings.get)

    def enabled(self) -> bool:
        return (
            not self.closed
            and bool(self.app.settings.get("forge.enabled", True))
            and self.app.git.enabled()
        )

    @property
    def service(self) -> ForgeService:
        if self._service is None:
            from untitled3000.services.forge import ForgeService

            self._service = ForgeService(
                self.settings(),
                log=self.app.git.runner.log,
                gh_argv=self.gh_argv,
                glab_argv=self.glab_argv,
                on_notice=lambda msg: self.app.dispatcher.post(lambda: self.app.show_error(msg)),
            )
            self._apply_trust(self._service)
        return self._service

    def _apply_trust(self, service: ForgeService) -> None:
        """gh / glab in a folder that is not trusted: the git they start gets the safe
        overrides (``services/forge/runner.py``); the configuration comes from the git
        runner's listing."""
        git = self.app.git
        if getattr(getattr(self.app, "trust", None), "store", None) is None:
            return  # tests' stand-ins: everything trusted

        async def config_of(cwd: str) -> Any:
            return await git.runner.config_of(cwd)

        for cli in (service.gh, service.glab):
            cli.set_trust(git.trusted_root, config_of)

    def trust_changed(self) -> None:
        """A folder was trusted or no longer is (nothing cached here depends on it; the
        git runner forgets its configuration listings in ``RepoHub.trust_changed``)."""

    @property
    def problems(self) -> ReviewProblems:
        """Failed operations as Problems pane entries (``ui/forge/problems.py``)."""
        if self._problems is None:
            from untitled3000.ui.forge.problems import ReviewProblems

            self._problems = ReviewProblems()
        return self._problems

    @property
    def inbox(self) -> InboxController:
        """Review requests waiting for me, across repositories (``ui/forge/inbox.py``)."""
        if self._inbox is None:
            from untitled3000.ui.forge.inbox import InboxController

            self._inbox = InboxController(self)
        return self._inbox

    def use_cli(
        self, *, gh_argv: Sequence[str] | None = None, glab_argv: Sequence[str] | None = None
    ) -> None:
        """Replace the CLIs (tests: the fakes); forgets every opened repository."""
        self.gh_argv, self.glab_argv = gh_argv, glab_argv
        self._service = None
        if self._inbox is not None:
            self._inbox.service_reset()
        for fs in self.states.values():
            self._reset(fs)

    def _reset(self, fs: ForgeState) -> None:
        fs.repo = None
        fs.status = "idle"
        fs.problem = None
        fs.current = None
        fs.threads = []
        fs.pending = None
        fs.files = frozenset()
        fs.branch_key = None
        fs.version += 1

    def settings_changed(self, keys: set[str] | frozenset[str]) -> None:
        if not any(k == "forge" or k.startswith("forge.") for k in keys):
            return
        if self._service is not None:
            self._service.update_settings(self.settings())
        if self._inbox is not None:
            self._inbox.settings_changed()
        for fs in self.states.values():
            if fs.status != "ok" or not self.enabled():
                self._reset(fs)
                self._notify(fs)

    # -- states -----------------------------------------------------------------------------
    def state_for(self, git_state: RepoState) -> ForgeState:
        fs = self.states.get(git_state.key)
        if fs is None or fs.git_state is not git_state:
            fs = ForgeState(self, git_state)
            self.states[git_state.key] = fs
        return fs

    def _notify(self, fs: ForgeState) -> None:
        for cb in list(self.listeners):
            try:
                cb(fs)
            except Exception:
                log.exception("forge listener failed")

    def notify(self, fs: ForgeState) -> None:
        self._notify(fs)

    # -- loading ----------------------------------------------------------------------------
    def load(self, fs: ForgeState, *, on_done: Callable[[ForgeState], None] | None = None) -> None:
        """Open the repository if needed, then (re)load the current branch's change request,
        its threads, the pending review and the changed paths — in the background."""
        if self.closed:
            return
        if not self.enabled():
            if fs.status != "disabled":
                self._reset(fs)
                fs.status = "disabled"
                fs.problem = model.Problem("disabled", "Code review is turned off (forge.enabled).")
                self._notify(fs)
            return
        if not fs.reload.request():
            return
        fs.reload.start()
        if fs.status == "idle":
            fs.status = "opening"
            self._notify(fs)
        service = self.service
        git_repo = fs.git_state.repo
        key = fs.git_branch_key()
        repo0 = fs.repo

        async def work() -> tuple[Any, ...]:
            repo = repo0
            if repo is None:
                from untitled3000.services.forge import ForgeNotLoggedIn

                repo = await service.open(git_repo, check_auth=False)
                auth = await repo.auth_status()  # not cached: a new login is noticed
                if not auth.logged_in:
                    raise ForgeNotLoggedIn(repo.cli.tool, repo.host, auth.detail)
            cr = await repo.current()
            threads: list[ReviewThread] = []
            pending = None
            files: set[str] = set()
            if cr is not None:
                threads = await repo.threads(cr)
                if cr.is_open:
                    pending = await repo.pending_review(cr)
                for f in await repo.cached_files(cr):
                    files.add(f.path)
                    if f.old_path:
                        files.add(f.old_path)
            return repo, cr, threads, pending, frozenset(files)

        def done(result: tuple[Any, ...]) -> None:
            repo, cr, threads, pending, files = result
            fs.reload.end()
            fs.last_load = time.monotonic()
            fs.repo = repo
            fs.status = "ok"
            fs.problem = None
            fs.error = ""
            if self._problems is not None:
                self._problems.load_ok(fs.key, user_refresh=fs.key in self.refresh_requested)
            self.refresh_requested.discard(fs.key)
            fs.branch_key = key
            changed = (cr, threads, pending, files) != (
                fs.current,
                fs.threads,
                fs.pending,
                fs.files,
            )
            fs.current, fs.threads, fs.pending, fs.files = cr, threads, pending, files
            if changed or repo0 is None:
                fs.version += 1
            self._notify(fs)
            if repo0 is None and self._inbox is not None:
                # e.g. logged in since the inbox found no host, or a repository inside a WSL
                # distribution whose glab the inbox has not looked for yet
                root = fs.git_state.repo.root if fs.git_state else None
                self._inbox.logged_in(str(root) if root is not None else None)
            if on_done is not None:
                on_done(fs)
            self._again_check(fs)

        def failed(exc: BaseException) -> None:
            fs.reload.end()
            fs.last_load = time.monotonic()
            fs.branch_key = key
            problem = model.classify_error(exc)
            if fs.repo is None or problem.status == "not_logged_in":
                fs.repo = None
                fs.status = problem.status
                fs.problem = problem
                fs.current, fs.threads, fs.pending, fs.files = None, [], None, frozenset()
                fs.version += 1
            else:
                fs.error = problem.message  # keep what we had; say it is stale
            if fs.repo is not None:  # a state that worked before: "cannot load", one entry
                self.problems.load_failed(fs.key, problem.message, problem.hint)
            self.refresh_requested.discard(fs.key)
            log.info("forge load failed: %s", exc)
            self._notify(fs)
            self._again_check(fs)

        run_async(self.app.runtime, self.app.dispatcher, work(), on_done=done, on_error=failed)

    def _again_check(self, fs: ForgeState) -> None:
        if fs.reload.take_again():
            self.load(fs)

    # -- operations -------------------------------------------------------------------------
    def run[T](
        self,
        fs: ForgeState,
        coro: Coroutine[Any, Any, T],
        *,
        label: str = "",
        on_done: Callable[[T], None] | None = None,
        on_error: Callable[[BaseException], None] | None = None,
        reload: bool = True,
        what: str = "",
        cr: ChangeRequest | None = None,
    ) -> concurrent.futures.Future[T] | None:
        """Run a forge operation (``label`` shown meanwhile); afterwards reload the current
        branch's change request (``reload=False`` for reads). Errors: ``on_error``, else
        :meth:`report`. ``what`` names the operation (and ``cr`` the change request it is
        about): a failure becomes a Problems entry, a success clears the same kind's."""
        if self.closed:
            coro.close()
            return None

        def finish() -> None:
            if label:
                fs.busy = None
                self._notify(fs)
            if reload:
                self.load(fs)

        def done(result: T) -> None:
            if what and self._problems is not None:
                self._problems.operation_ok(fs.key, what, cr)
            if on_done is not None:
                on_done(result)

        if label:
            fs.busy = label
            self._notify(fs)
        fut, _finish = run_operation(
            self.app.runtime,
            self.app.dispatcher,
            coro,
            finish=finish,
            on_done=done,
            on_error=on_error or (lambda e: self.report(fs, e, what=what, cr=cr)),
        )
        return fut

    def report(
        self,
        fs: ForgeState | None,
        exc: BaseException,
        *,
        what: str = "",
        cr: ChangeRequest | None = None,
    ) -> None:
        """Show a failed operation: a short status-bar message ending with a pointer, and an
        entry in the Problems pane (message, hint, the change request) that stays."""
        problem = model.classify_error(exc)
        noun = fs.noun if fs is not None else "code review"
        self.problems.operation_failed(fs.key if fs is not None else "", what, problem, cr)
        self.app.show_error(
            self.problems.status_text(f"{noun[:1].upper() + noun[1:]}: {problem.message}")
        )
        if fs is not None and problem.status == "not_logged_in":
            self._reset(fs)
            fs.status = "not_logged_in"
            fs.problem = problem
            self._notify(fs)

    def shutdown(self) -> None:
        self.closed = True
        self.listeners.clear()
        if self._inbox is not None:
            self._inbox.shutdown()
