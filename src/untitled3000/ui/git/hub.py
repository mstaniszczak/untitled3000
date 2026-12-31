"""App-level owner of the git repositories (``Application.git``): one :class:`RepoState`
(``GitRepo`` + cached status) per repository, one shared ``GitRunner``.

* Repositories are found with ``discover`` for open files and project roots (cached per
  folder, negative results too) — always in the background, after the window is up.
* Status (``status --porcelain=v2`` incl. ignored folders + merge state) is refreshed in the
  background, debounced by ``git.status_debounce_ms``: after our own git operations, file
  saves, project file-tree events, window activation and a light poll of the repositories
  shown in an active window (``git.status_poll_seconds``). Listeners hear about real
  changes only (``RepoState.version`` grows).
* :meth:`RepoHub.run` runs an operation (stage, commit, push …) with a busy label, error
  reporting and a status refresh afterwards.
* ``git.enabled = false`` → nothing runs; git missing → one message, then everything is off.
* Trusted folders (``app.trust``, :mod:`untitled3000.core.trust`): the runner runs git in a
  folder that is not trusted with safe overrides (:mod:`untitled3000.core.git_safety`), and
  the scheduled fetch (``git.fetch_interval_minutes``) skips its repositories — fetching
  there is always a click. :meth:`RepoHub.trust_changed` after the user trusts / stops
  trusting a folder.

Every callback here runs on the GUI thread (``run_async`` delivers through the Dispatcher).
"""

from __future__ import annotations

import concurrent.futures
import logging
import os
import time
from collections.abc import Callable, Coroutine
from pathlib import Path
from typing import TYPE_CHECKING, Any

from untitled3000.core.async_bridge import Cancellable, run_async
from untitled3000.core.hub_ops import ReloadGate, run_operation
from untitled3000.ui.git.model import TreeMarks, path_key, tree_marks

if TYPE_CHECKING:
    from untitled3000.services.git import GitRepo, GitRunner, GitSettings, MergeState, Status
    from untitled3000.ui.app import Application

log = logging.getLogger(__name__)

Listener = Callable[["RepoState"], None]

#: s a "no repository here" answer is trusted; after that the folder is looked at again
#: (``git init`` in a terminal, a clone into the project folder)
NEGATIVE_TTL = 10.0
#: s between full status polls of a repository whose work tree is tree-watched (in between,
#: a poll only compares the git files' fingerprint; ignored files send no tree events)
WATCHED_FULL_POLL = 60.0


class RepoState:
    """One repository (worktree) and what the UI knows about it."""

    def __init__(self, hub: RepoHub, repo: GitRepo) -> None:
        self.hub = hub
        self.repo = repo
        self.root: Path = repo.root
        self.key = path_key(repo.root)
        self.status: Status | None = None
        self.merge: MergeState | None = None
        self.marks = TreeMarks()
        self.version = 0  # grows whenever status / merge state changed
        # running labelled operations, oldest first: (label, future or None, finish);
        # several can run at once (a fetch and a commit), each clears only its own entry
        self.ops: list[RunningOp] = []
        self.progress: str = ""  # last progress line of a network operation
        self.last_refresh = 0.0  # time.monotonic() of the last finished refresh
        self.last_status = 0.0  # time.monotonic() of the last status that really ran
        # GitRepo.fingerprint() taken before the last status (None: none yet), and a poll's
        # check of it running
        self.fingerprint: tuple[Any, ...] | None = None
        self._checking = False
        # grows whenever a refresh found other git files (index, HEAD, refs …) than before;
        # ``fp_seen`` is what the history listeners heard of
        self.fp_version = 0
        self.fp_seen = 0
        self._timer: Cancellable | None = None
        self.reload = ReloadGate()  # the status refresh: one at a time, one more if asked
        self.closed = False

    def __repr__(self) -> str:
        return f"RepoState({str(self.root)!r}, v{self.version})"

    @property
    def _inflight(self) -> bool:
        """A status refresh is running (the name tests and ``poll`` know)."""
        return self.reload.running

    @property
    def busy(self) -> str | None:
        """Label of the newest running operation ("Pushing…"), None when idle."""
        return self.ops[-1].label if self.ops else None

    def running(self, label: str) -> bool:
        return any(op.label == label for op in self.ops)

    def _cancellable(self) -> RunningOp | None:
        return next((op for op in reversed(self.ops) if op.future is not None), None)

    @property
    def op_future(self) -> concurrent.futures.Future[Any] | None:
        """The newest running cancellable operation (fetch / pull / push)."""
        op = self._cancellable()
        return op.future if op is not None else None

    @property
    def op_finish(self) -> Callable[[], None] | None:
        op = self._cancellable()
        return op.finish if op is not None else None

    @property
    def name(self) -> str:
        return self.root.name or str(self.root)

    def relpath(self, path: Path) -> str | None:
        try:
            return self.repo.relpath(path)
        except ValueError:
            return None


class RunningOp:
    """One labelled operation of :meth:`RepoHub.run` while it runs."""

    __slots__ = ("finish", "future", "label")

    def __init__(
        self,
        label: str,
        future: concurrent.futures.Future[Any] | None,
        finish: Callable[[], None],
    ) -> None:
        self.label = label
        self.future = future
        self.finish = finish


class RepoHub:
    def __init__(self, app: Application) -> None:
        self.app = app
        self.repos: dict[str, RepoState] = {}  # path_key(root) → state
        self._dirs: dict[str, str | None] = {}  # path_key(folder) → repo key (None = none)
        self._missed: dict[str, float] = {}  # path_key(folder) → monotonic time of a None
        self._pending: dict[str, list[Callable[[RepoState | None], None]]] = {}
        self.listeners: list[Listener] = []
        #: called after a refresh that saw the git files change (a commit, a branch, a tag,
        #: a fetch — also when the status did not): the Git Log view reloads then
        self.history_listeners: list[Listener] = []
        self._runner: GitRunner | None = None
        self.missing = False  # git executable not found: everything off
        self._fetch_timer: Cancellable | None = None
        self._fetch_minutes = 0
        self.closed = False

    # -- settings ---------------------------------------------------------------------------
    def settings(self) -> GitSettings:
        from untitled3000.services.git import settings_from

        return settings_from(self.app.settings.get)

    def enabled(self) -> bool:
        return (
            not self.missing
            and not self.closed
            and bool(self.app.settings.get("git.enabled", True))
        )

    @property
    def runner(self) -> GitRunner:
        if self._runner is None:
            from untitled3000.core.wsl import parse_wsl_mode
            from untitled3000.services.git import GitRunner

            s = self.settings()
            self._runner = GitRunner(
                s.path or None,
                log_size=s.command_log_size,
                wsl_mode=parse_wsl_mode(s.wsl_mode),
                on_notice=self._notice,
                trust=self.trusted_root,
            )
            self._apply_wsl_settings()
        return self._runner

    def trusted_root(self, path: str) -> str | None:
        """The trusted folder containing ``path``, None = not trusted (any thread). An
        application without trusted folders (tests' stand-ins) trusts everything."""
        trust = getattr(self.app, "trust", None)
        if trust is None:
            return path
        return trust.trusted_root(path)

    def is_trusted(self, state: RepoState) -> bool:
        return self.trusted_root(str(state.root)) is not None

    def trust_changed(self) -> None:
        """A folder was trusted or no longer is: the runner lists configurations again
        and the shown repositories are refreshed."""
        if self._runner is not None:
            self._runner.forget_trust()
        for st in list(self.repos.values()):
            if not st.closed:
                self.refresh(st)

    def _apply_wsl_settings(self) -> None:
        from untitled3000.core import wsl

        s = self.settings()
        wsl.TRUST_WSL_REPOSITORIES = s.trust_wsl_repositories
        if self._runner is not None:
            self._runner.set_wsl_mode(wsl.parse_wsl_mode(s.wsl_mode))

    def _notice(self, message: str) -> None:
        """A one-time notice of the runner (git inside WSL unusable → Git for Windows);
        called on the loop thread."""
        self.app.dispatcher.post(lambda: self.app.show_error(message))

    def debounce(self) -> float:
        return max(0, int(self.app.settings.get("git.status_debounce_ms", 300) or 0)) / 1000.0

    def settings_changed(self, keys: set[str] | frozenset[str]) -> None:
        if not any(k == "git" or k.startswith("git.") for k in keys):
            return
        self._apply_wsl_settings()
        if self._runner is not None and ("git.path" in keys or "git" in keys):
            self._runner.set_git_path(self.settings().path or None)
            self.missing = False
            self._dirs.clear()
        self._schedule_fetch()
        if self.enabled():
            for st in self.repos.values():
                self.refresh(st, delay=0)

    # -- discovery --------------------------------------------------------------------------
    def locate(
        self, path: Path, callback: Callable[[RepoState | None], None], *, folder: bool = False
    ) -> None:
        """Find the repository containing ``path`` (a file, or a folder with ``folder``) and
        call ``callback`` with it (None outside a repository / git disabled). Cached per
        folder — "no repository" only for :data:`NEGATIVE_TTL`, then a cheap look for a
        ``.git`` above the folder decides whether git runs again; no file-system access
        on the GUI thread."""
        if not self.enabled():
            callback(None)
            return
        where = path if folder else path.parent
        dkey = path_key(where)
        recheck = False
        if dkey in self._dirs:
            rkey = self._dirs[dkey]
            if rkey is not None:
                callback(self.repos.get(rkey))
                return
            if time.monotonic() - self._missed.get(dkey, 0.0) < NEGATIVE_TTL:
                callback(None)
                return
            recheck = True
        waiting = self._pending.get(dkey)
        if waiting is not None:
            waiting.append(callback)
            return
        self._pending[dkey] = [callback]
        runner = self.runner

        async def find() -> Any:
            import asyncio

            from untitled3000.services.git import discover

            if recheck and not await asyncio.to_thread(_dotgit_above, where):
                return None
            return await discover(where, runner)

        def done(loc: Any) -> None:
            state: RepoState | None = None
            if loc is not None and not self.closed:
                state = self._state_for(loc)
            self._dirs[dkey] = state.key if state is not None else None
            if state is None:
                self._missed[dkey] = time.monotonic()
            for cb in self._pending.pop(dkey, []):
                try:
                    cb(state)
                except Exception:
                    log.exception("git locate callback failed")

        def failed(exc: BaseException) -> None:
            self._handle_error(exc, quiet=True)
            for cb in self._pending.pop(dkey, []):
                cb(None)

        run_async(self.app.runtime, self.app.dispatcher, find(), on_done=done, on_error=failed)

    def missing_expired(self, path: Path, *, folder: bool = False) -> bool:
        """``path``'s folder was found outside a repository longer than
        :data:`NEGATIVE_TTL` ago (:meth:`locate` would look again)."""
        dkey = path_key(path if folder else path.parent)
        if dkey not in self._dirs or self._dirs[dkey] is not None or dkey in self._pending:
            return False
        return time.monotonic() - self._missed.get(dkey, 0.0) >= NEGATIVE_TTL

    def _state_for(self, loc: Any) -> RepoState:
        key = path_key(loc.root)
        st = self.repos.get(key)
        if st is None:
            from untitled3000.services.git import GitRepo

            st = RepoState(self, GitRepo(self.runner, loc.root, loc.git_dir, loc.common_dir))
            self.repos[key] = st
            self.refresh(st, delay=0)
            self._schedule_fetch()
        return st

    def state_of(self, path: Path | None) -> RepoState | None:
        """The known repository containing ``path`` (deepest root), without discovering."""
        if path is None:
            return None
        key = path_key(path)
        best: RepoState | None = None
        for st in self.repos.values():
            inside = key == st.key or key.startswith(st.key.rstrip(os.sep) + os.sep)
            if inside and (best is None or len(st.key) > len(best.key)):
                best = st
        return best

    # -- status -----------------------------------------------------------------------------
    def refresh(self, state: RepoState, *, delay: float | None = None) -> None:
        """Refresh ``state``'s status after ``delay`` s (default: ``git.status_debounce_ms``);
        calls within the delay coalesce, a refresh running meanwhile is followed by one more."""
        if state.closed or not self.enabled():
            return
        if not state.reload.request():
            return
        d = self.debounce() if delay is None else delay
        if state._timer is not None:
            if delay is None or delay > 0:
                return  # already scheduled
            state._timer.cancel()
        state._timer = self.app.dispatcher.call_later(
            max(0.001, d), lambda: self._run_refresh(state)
        )

    def refresh_path(self, path: Path, *, delay: float | None = None) -> None:
        st = self.state_of(path)
        if st is not None:
            self.refresh(st, delay=delay)

    def _run_refresh(self, state: RepoState) -> None:
        state._timer = None
        if state.closed or not self.enabled() or self.closed:
            return
        state.reload.start()
        repo = state.repo

        root = state.root

        async def work() -> tuple[Status, MergeState, TreeMarks | None]:
            import asyncio

            # before the status: a change made while it runs shows in the next fingerprint
            fingerprint = await asyncio.to_thread(repo.fingerprint)
            status = await repo.status(ignored=True)
            if state.fingerprint != fingerprint:
                state.fp_version += 1
            state.fingerprint = fingerprint
            state.last_status = time.monotonic()
            merge = await repo.merge_state()
            # the file tree's marks walk every entry (100 000 entries: ~0.8 s): in a
            # worker, and only for a status that changed (the poll mostly finds none)
            marks = None
            if status != state.status:
                marks = await asyncio.to_thread(tree_marks, status, root)
            return status, merge, marks

        def done(result: tuple[Status, MergeState, TreeMarks | None]) -> None:
            from untitled3000.core import startup_trace as trace

            trace.mark("git_first_status")
            state.reload.end()
            state.last_refresh = time.monotonic()
            status, merge, marks = result
            if status != state.status or merge != state.merge:
                if status != state.status:
                    state.marks = marks if marks is not None else tree_marks(status, root)
                state.status, state.merge = status, merge
                state.version += 1
                self._notify(state)
            if state.fp_version != state.fp_seen:
                state.fp_seen = state.fp_version
                for cb in list(self.history_listeners):
                    try:
                        cb(state)
                    except Exception:
                        log.exception("git history listener failed")
            if state.reload.take_again():
                self.refresh(state)

        def failed(exc: BaseException) -> None:
            state.reload.end()
            state.last_refresh = time.monotonic()
            self._handle_error(exc, quiet=True)
            if state.reload.take_again():
                self.refresh(state)

        run_async(self.app.runtime, self.app.dispatcher, work(), on_done=done, on_error=failed)

    def poll(
        self, states: list[RepoState], interval: float, watched: frozenset[str] = frozenset()
    ) -> None:
        """Light polling: refresh the repositories not refreshed for ``interval`` s.
        ``watched``: keys of repositories whose work tree changes arrive as tree events
        (the project's native tree watch): for them a full status (``--ignored``, every
        untracked file: seconds in a big work tree) runs only when the git files changed
        (:meth:`GitRepo.fingerprint`) or ``WATCHED_FULL_POLL`` s passed (W-16)."""
        now = time.monotonic()
        for st in states:
            if (
                now - st.last_refresh < interval
                or st._timer is not None
                or st._inflight
                or st._checking
            ):
                continue
            if (
                st.key in watched
                and st.fingerprint is not None
                and now - st.last_status < max(WATCHED_FULL_POLL, interval)
            ):
                self._check_fingerprint(st)
            else:
                self.refresh(st, delay=0)

    def _check_fingerprint(self, state: RepoState) -> None:
        state._checking = True

        async def work() -> tuple[Any, ...]:
            import asyncio

            return await asyncio.to_thread(state.repo.fingerprint)

        def done(fingerprint: tuple[Any, ...]) -> None:
            state._checking = False
            if fingerprint != state.fingerprint:
                self.refresh(state, delay=0)
            else:
                state.last_refresh = time.monotonic()

        def failed(exc: BaseException) -> None:
            state._checking = False
            self.refresh(state, delay=0)

        run_async(self.app.runtime, self.app.dispatcher, work(), on_done=done, on_error=failed)

    def _notify(self, state: RepoState) -> None:
        for cb in list(self.listeners):
            try:
                cb(state)
            except Exception:
                log.exception("git listener failed")

    def notify(self, state: RepoState) -> None:
        """Tell listeners about a change of ``busy`` / ``progress`` (no status change)."""
        self._notify(state)

    # -- operations -------------------------------------------------------------------------
    def run[T](
        self,
        state: RepoState,
        coro: Coroutine[Any, Any, T],
        *,
        label: str = "",
        on_done: Callable[[T], None] | None = None,
        on_error: Callable[[BaseException], None] | None = None,
        cancellable: bool = False,
        refresh: bool = True,
    ) -> concurrent.futures.Future[T] | None:
        """Run a git operation on ``state``'s repository; afterwards refresh its status
        (``refresh=False`` for read-only commands: diff, branches …).

        ``on_error`` (default: :meth:`report`) gets the exception. ``label`` is shown while it
        runs (status bar, Changes pane)."""
        if not self.enabled():
            coro.close()
            return None
        entry: list[RunningOp] = []

        def finish() -> None:
            if entry and entry[0] in state.ops:
                state.ops.remove(entry[0])
                if not state.ops:
                    state.progress = ""
            if refresh:
                self.refresh(state, delay=0)
            if label:
                self._notify(state)

        fut, finish_once = run_operation(
            self.app.runtime,
            self.app.dispatcher,
            coro,
            finish=finish,
            on_done=on_done,
            on_error=on_error or self.report,
        )
        if label or cancellable:
            entry.append(RunningOp(label, fut if cancellable else None, finish_once))
            state.ops.append(entry[0])
            state.progress = ""
        if label:
            self._notify(state)  # results arrive through the dispatcher: always after this
        return fut

    def cancel(self, state: RepoState) -> None:
        """Cancel the running fetch / pull / push (kills git's process tree)."""
        op = state._cancellable()
        if op is not None and op.future is not None and op.future.cancel():
            label = (op.label or "git").rstrip("…")
            op.finish()  # run_async is silent about cancellation
            self.app.flash(f"{label} cancelled")

    def report(self, exc: BaseException) -> None:
        """Show a failed git command readably (status bar + every window's Changes pane)."""
        self._handle_error(exc, quiet=False)

    def _handle_error(self, exc: BaseException, *, quiet: bool) -> None:
        from untitled3000.services.git import GitError, GitNotFound

        if isinstance(exc, GitNotFound):
            if not self.missing:
                self.missing = True
                self.app.show_error(f"{exc} — git features are off (setting git.path)")
            return
        if quiet:
            log.warning("git: %s", exc)
            return
        summary = exc.summary if isinstance(exc, GitError) else str(exc)
        self.app.show_error(f"git: {summary}")
        for w in list(self.app.windows):
            bridge = getattr(w, "git", None)
            if bridge is not None:
                bridge.show_output(str(exc), error=True)

    # -- periodic fetch ---------------------------------------------------------------------
    def _schedule_fetch(self) -> None:
        minutes = int(self.app.settings.get("git.fetch_interval_minutes", 0) or 0)
        if minutes == self._fetch_minutes and (self._fetch_timer is not None or minutes <= 0):
            return
        self._fetch_minutes = minutes
        if self._fetch_timer is not None:
            self._fetch_timer.cancel()
            self._fetch_timer = None
        if minutes > 0 and self.repos and self.enabled():
            self._fetch_timer = self.app.dispatcher.call_later(minutes * 60.0, self._fetch_all)

    def _fetch_all(self) -> None:
        self._fetch_timer = None
        if not self.enabled():
            return
        for st in list(self.repos.values()):
            # never on its own in a folder that is not trusted (its remotes and
            # configuration came with the folder): there fetching is always a click
            if st.busy is None and self.is_trusted(st):
                self.run(st, st.repo.fetch(), on_error=lambda e: self._handle_error(e, quiet=True))
        self._fetch_minutes = 0  # re-arm
        self._schedule_fetch()

    # -- lifetime ---------------------------------------------------------------------------
    def shutdown(self) -> None:
        self.closed = True
        if self._fetch_timer is not None:
            self._fetch_timer.cancel()
            self._fetch_timer = None
        for st in self.repos.values():
            st.closed = True
            if st._timer is not None:
                st._timer.cancel()
            if st.op_future is not None:
                st.op_future.cancel()


def _dotgit_above(folder: Path) -> bool:
    """A ``.git`` (folder or file) in ``folder`` or one of its parents (blocking)."""
    p = Path(os.path.abspath(folder))
    while True:
        if os.path.lexists(p / ".git"):
            return True
        if p.parent == p:
            return False
        p = p.parent
