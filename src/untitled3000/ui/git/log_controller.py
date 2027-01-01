"""The Git Log view's brain (``frame.ext.get("git_log")``): which repository and filters the
list shows, the loading of the history in portions, the details of the selected commit and
the reload when the repository changes. The widgets (``log_pane.py``) only show its state.

GUI thread only. ``git log`` runs on the AsyncRuntime (``services/git/logview.stream_history``:
rows are parsed and laid out in lanes there); every portion comes back through the
Dispatcher. A load is identified by a generation number: results of an older load (another
filter, another repository, a closed pane) are dropped, and the future of the older load is
cancelled, which kills its ``git log`` process.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import dataclasses
import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from untitled3000.core.async_bridge import Cancellable, run_async
from untitled3000.core.jsonstore import atomic_write_json, load_json
from untitled3000.core.paths import path_key
from untitled3000.services.git import log_views
from untitled3000.ui.git.log_actions import CommitActions

if TYPE_CHECKING:
    from untitled3000.services.git import ChangedFile, GraphLayout, LogRow, RefSnapshot, RowGraph
    from untitled3000.services.git.logview import LogModel
    from untitled3000.ui.git.hub import RepoState
    from untitled3000.ui.git.log_pane import GitLogPane
    from untitled3000.ui.main_frame import MainFrame

log = logging.getLogger(__name__)

PANE = "git_log"
REFRESH_DEBOUNCE = 0.3  # s after the git files changed
DETAILS_DELAY = 0.1  # s a selection rests before its message and files are read
DEFAULT_MAX_COMMITS = 200_000


@dataclass(frozen=True)
class ViewFilters:
    """What the user chose: the filter row, the ref tree and the path chips."""

    text: str = ""
    regex: bool = False
    match_case: bool = False
    author: str = ""
    since: str = ""  # free text git's --since reads ("2026-12-01", "2 weeks ago")
    until: str = ""
    paths: tuple[str, ...] = ()  # repository-relative or absolute
    follow: bool = False
    refs: tuple[str, ...] = ("HEAD",)  # selected refs (full names / "HEAD")
    all_branches: bool = False


@dataclass
class CommitDetails:
    row: LogRow
    message: str | None = None  # None until it arrived
    files: list[ChangedFile] | None = None
    error: str = ""


@dataclass
class _Load:
    gen: int
    model: LogModel
    layout: GraphLayout
    progressive: bool  # the list shows the rows as they come (else swapped in at the end)
    future: concurrent.futures.Future[int] | None = None
    delivered: int = 0
    limit: int = 0
    done: bool = False
    seen: bool = field(default=False)  # the pane got the model
    #: the filters the stream actually ran with (a hash jump streams without the text)
    filters: Any = None
    #: key of the refs snapshot taken just before the stream started
    refs_key: Any = None


class GitLogController:
    def __init__(self, frame: MainFrame, pane: GitLogPane) -> None:
        self.frame = frame
        self.app = frame.app
        self.dispatcher = frame.app.dispatcher
        self.pane = pane
        self.state: RepoState | None = None
        self.filters = ViewFilters()
        self.model: LogModel | None = None
        self.refs: RefSnapshot | None = None
        self.selected: str | None = None
        self.loading = False
        self.error = ""
        self.closed = False
        self._gen = 0
        self._load: _Load | None = None
        self._details_gen = 0
        self._details_timer: Cancellable | None = None
        self._details_future: concurrent.futures.Future[Any] | None = None
        self._current: CommitDetails | None = None  # the selected commit's details
        self._open_when_ready: str | None = None  # Enter before the files arrived
        self._open_token = 0  # a show() whose repository arrives after this changed is dropped
        self._refs_key: Any = None
        self._timer: Cancellable | None = None
        self._jump: str | None = None
        self._want: str | None = None  # select this commit when the next list is complete
        self.opening = False  # ``show`` is waiting for the repository
        self.stale = False  # the pane was hidden: the list is read again when it is shown
        self._widths: dict[str, Any] | None = None
        self._pending_save: tuple[Path, str, dict[str, int], bool] | None = None
        self._saving = False
        #: favourite refs (full names) and the remembered filters of the shown project
        self.favorites: list[str] = []
        self._prefs: dict[str, Any] = {}
        self._prefs_key: str | None = None  # the project ``_prefs`` was read for
        self._prefs_token = 0
        self._restored = False  # the filters came from the file and nothing changed them yet
        self._views_dirty: dict[str, dict[str, Any]] = {}  # project key -> parts not written yet
        self._views_lock = threading.Lock()
        self._views_saving = False
        self.hub = frame.app.git
        self.actions = CommitActions(self)
        self.hub.history_listeners.append(self._repo_changed)
        self.hub.listeners.append(self._status_changed)

    # -- settings -----------------------------------------------------------------------
    def setting(self, key: str, default: Any) -> Any:
        v = self.app.settings.get(f"git.log.{key}", default)
        return default if v is None else v

    @property
    def max_commits(self) -> int:
        try:
            return max(100, int(self.setting("max_commits", DEFAULT_MAX_COMMITS)))
        except TypeError, ValueError:
            return DEFAULT_MAX_COMMITS

    @property
    def order(self) -> Literal["topo", "date"]:
        return "date" if self.setting("order", "topo") == "date" else "topo"

    @property
    def max_lanes(self) -> int:
        try:
            return max(1, min(64, int(self.setting("max_lanes", 24))))
        except TypeError, ValueError:
            return 24

    # -- opening ------------------------------------------------------------------------
    def open(self, state: RepoState, paths: tuple[str, ...] = (), *, follow: bool = False) -> None:
        """Show the history of ``state``'s repository (a repository other than the shown one
        starts with default filters); ``paths`` narrow it to those files / folders and reset
        the text, author and ref filters (a Show History starts from the whole history of
        that path)."""
        same = state is self.state
        key = self._project_key()
        if not same and self._prefs_key != key:
            # what this project remembers (filters, favourites) is read first, off the GUI thread
            self._prefs_token += 1
            token = self._prefs_token
            self.stop()

            def loaded(entry: dict[str, Any]) -> None:
                if token != self._prefs_token or self.closed:
                    return  # another open, another project or a closed window
                self._prefs, self._prefs_key = entry, key
                self.open(state, paths, follow=follow)

            self._read_views(key, loaded)
            return
        self.stale = False
        self.state = state
        if not same:
            self.favorites = list(self._prefs.get("favorites", []))
            saved = self._prefs.get("filters")
            self.filters = _filters_from(saved) if saved else ViewFilters()
            self._restored = bool(saved)  # its refs are checked against the repository
            self.selected = None
            self._want = None
            self._refs_key = None
            self.refs = None
            self._widths = None
        if paths:  # Show History: that path's history, not narrowed by an earlier search
            self.filters = ViewFilters(paths=tuple(paths), follow=follow)
        elif not same:
            self.filters = dataclasses.replace(self.filters, paths=(), follow=False)
        self.pane.filters_changed()
        self.pane.operation_changed()
        self.reload()

    def workspace_left(self) -> None:
        """Another project is shown (or none): stop everything and forget the repository."""
        self.stop()
        self._open_token += 1  # a repository still being looked up belongs to the old project
        self._prefs_token += 1  # ... and so does a read of what the old project remembers
        self._prefs_key = None
        self._prefs = {}
        self.favorites = []
        self.opening = False
        self.state = None
        self.model = None
        self.refs = None
        self.selected = None
        self._want = None
        self.filters = ViewFilters()
        self.pane.reset()
        self.pane.operation_changed()

    def stop(self) -> None:
        """Cancel the running ``git log`` and the pending refresh."""
        self._gen += 1
        self._cancel_details()
        load, self._load = self._load, None
        if load is not None and load.future is not None:
            load.future.cancel()
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        self.loading = False
        self._jump = None

    def _cancel_details(self) -> None:
        self._details_gen += 1
        if self._details_timer is not None:
            self._details_timer.cancel()
            self._details_timer = None
        if self._details_future is not None:
            self._details_future.cancel()
            self._details_future = None

    def pane_hidden(self) -> None:
        """The pane was closed: no ``git log`` keeps running; the list is read again (the
        selection kept) when the pane is shown next."""
        if self.state is not None and not self.stale:
            self.stale = True
            self.stop()

    def pane_shown(self) -> None:
        if self.stale and self.state is not None:
            self.stale = False
            self.reload(keep=True)

    def close(self) -> None:
        self.closed = True
        self._open_token += 1
        self.opening = False
        self.stop()
        self.flush_widths()
        self.flush_views()
        if self._repo_changed in self.hub.history_listeners:
            self.hub.history_listeners.remove(self._repo_changed)
        if self._status_changed in self.hub.listeners:
            self.hub.listeners.remove(self._status_changed)

    # -- showing it ---------------------------------------------------------------------
    def show(self, path: Path | None = None) -> None:
        """``git.show_log`` / ``git.show_history``: show the pane for the repository of
        ``path`` (a file or folder: the list is narrowed to it) or, without one, of the active
        tab, else of the project. Several repositories: the one of the active tab wins; there is
        no picker yet."""
        frame = self.frame
        self._open_token += 1
        token = self._open_token
        self.opening = True
        frame.panes.show(PANE, True)
        frame.after_layout_change()

        def got(st: RepoState | None, is_file: bool = False) -> None:
            if token != self._open_token:
                return  # another show(), another project or a closed window: not ours any more
            self.opening = False
            if st is None or self.closed:
                if not self.closed:
                    frame.set_status_message("No git repository here")
                return
            paths: tuple[str, ...] = ()
            if path is not None:
                rel = st.relpath(path)
                if rel and rel != ".":
                    paths = (rel,)
            self.open(st, paths, follow=is_file and bool(paths))

        self.resolve(path, got)

    def show_default(self) -> None:
        """Load the history of the active tab's (else the project's) repository, without
        showing the pane (it is shown already)."""
        self._open_token += 1
        token = self._open_token
        self.opening = True

        def got(st: RepoState | None, is_file: bool = False) -> None:
            if token != self._open_token:
                return
            self.opening = False
            if st is not None and not self.closed and self.state is None:
                self.open(st)
            elif st is None:
                self.pane.status_changed()

        self.resolve(None, got)

    def resolve(self, path: Path | None, got: Callable[..., None]) -> None:
        """The repository for ``path`` (None: the active tab's / the project's) →
        ``got(state, is_file)`` on the GUI thread."""
        hub, bridge = self.hub, self.frame.git
        if path is None:
            st = bridge.current_state() if bridge.started else None
            if st is not None:
                got(st)
                return
            root = self.frame.project_root
            if root is None:
                got(None)
                return
            hub.locate(root, lambda s: got(s), folder=True)
            return

        def found(st: RepoState | None) -> None:
            if st is None:
                hub.locate(path, lambda s: kind(s), folder=True)
            else:
                kind(st)

        def kind(st: RepoState | None) -> None:
            if st is None:
                got(None)
                return
            run_async(
                self.app.runtime,
                self.dispatcher,
                asyncio.to_thread(path.is_file),
                on_done=lambda f: got(st, f),
                on_error=lambda e: got(st, False),
            )

        known = hub.state_of(path)
        if known is not None:
            kind(known)
        else:
            hub.locate(path, found)

    # -- filters ------------------------------------------------------------------------
    def set_filters(self, filters: ViewFilters) -> str | None:
        """Apply new filters and reload; returns an error text (a bad date …) and keeps the
        old list then."""
        try:
            self._log_filters(filters)
        except ValueError as e:
            return str(e)
        self.filters = filters
        self._restored = False
        self._save_views(filters=_filters_json(filters))
        self.reload()
        return None

    def _log_filters(self, f: ViewFilters, text: str | None = None) -> Any:
        from untitled3000.services.git import LogFilters

        refs = () if f.all_branches else (f.refs or ("HEAD",))
        return LogFilters(
            text=f.text if text is None else text,
            regex=f.regex,
            match_case=f.match_case,
            author=f.author,
            since=f.since,
            until=f.until,
            refs=refs,
            paths=f.paths,
            follow=f.follow and len(f.paths) == 1,
        )

    # -- loading ------------------------------------------------------------------------
    def reload(self, *, keep: bool = False) -> None:
        """Read the history again. ``keep``: the list stays on screen until the new one is
        complete, then replaces it with the selected commit and the scroll position kept (a
        refresh); else the new rows show as they arrive."""
        st = self.state
        self.stop()
        if st is None or not self.app.runtime.running:
            return
        from untitled3000.services.git import GraphLayout
        from untitled3000.services.git.history import log_args
        from untitled3000.services.git.logview import LogModel

        try:
            lf = self._log_filters(self.filters)
        except ValueError as e:
            self.pane.show_filter_error(str(e))
            return
        self.error = ""
        hint = log_args(lf).hash_hint
        gen = self._gen
        load = _Load(gen, LogModel(), GraphLayout(self.max_lanes), not keep or self.model is None)
        self._load = load
        self.loading = True
        if load.progressive:
            self.model = load.model
            self.selected = None
            self.pane.show_details(None)
            self.pane.model_replaced(None)
        self.pane.status_changed()
        repo = st.repo
        if hint:
            run_async(
                self.app.runtime,
                self.dispatcher,
                repo.resolve_commit(hint),
                on_done=lambda oid: self._hint_resolved(gen, load, oid),
                on_error=lambda e: self._begin(gen, load, lf, 0),
            )
        else:
            self._begin(gen, load, lf, 0)

    def _hint_resolved(self, gen: int, load: _Load, oid: str | None) -> None:
        if gen != self._gen or self.closed:
            return
        lf = self._log_filters(self.filters, text="" if oid else None)
        if oid:
            self._jump = oid
        self._begin(gen, load, lf, 0)

    def _begin(self, gen: int, load: _Load, lf: Any, skip: int) -> None:
        if gen != self._gen or self.state is None or self.closed:
            return
        from untitled3000.services.git.logview import stream_history

        repo = self.state.repo
        limit = self.max_commits
        load.limit = limit
        load.filters = lf
        dispatcher = self.dispatcher

        def deliver(rows: list[LogRow], graphs: list[RowGraph]) -> None:
            dispatcher.post(lambda: self._portion(load, rows, graphs))

        async def run() -> int:
            stream_lf = lf
            if skip == 0:
                # the refs first: the key of this snapshot is what the list is compared
                # with later (a ref that moves after the stream began must trigger a reload)
                try:
                    snap = await repo.refs()
                except Exception as e:  # the list matters more than the tree
                    log.warning("git log: refs failed: %s", e)
                else:
                    dispatcher.post(lambda: self._refs_loaded(load, snap))
                    stream_lf = self._without_missing(lf, snap, load)
            return await stream_history(
                repo,
                stream_lf,
                load.layout,
                deliver,
                order=self.order,
                limit=limit,
                skip=skip,
            )

        load.future = run_async(
            self.app.runtime,
            dispatcher,
            run(),
            on_done=lambda n: self._finished(load, n),
            on_error=lambda e: self._failed(load, e),
        )

    def _without_missing(self, lf: Any, snap: RefSnapshot, load: _Load) -> Any:
        """Refs remembered from an earlier session that this repository no longer has are left
        out of the first stream (only those; ``HEAD`` when none is left) instead of failing
        it. The view and the stream follow; nothing is saved until the user changes a filter.
        Runs on the loop's thread; reads only what ``_restored`` says."""
        if not self._restored or not lf.refs:
            return lf
        have = {r.full for r in snap.refs}
        keep = tuple(r for r in lf.refs if r == "HEAD" or r in have)
        if keep == lf.refs:
            return lf
        keep = keep or ("HEAD",)
        lf = dataclasses.replace(lf, refs=keep)
        load.filters = lf
        self.dispatcher.post(lambda: self._refs_pruned(load, keep))
        return lf

    def _refs_pruned(self, load: _Load, refs: tuple[str, ...]) -> None:
        if load.gen != self._gen or self.closed:
            return
        self._restored = False
        self.filters = dataclasses.replace(self.filters, refs=refs)
        self.pane.filters_changed()

    def _portion(self, load: _Load, rows: list[LogRow], graphs: list[RowGraph]) -> None:
        if load.gen != self._gen or self.closed:
            return
        load.model.extend(rows, graphs)
        load.delivered += len(rows)
        if load.progressive:
            self.pane.rows_added()
            self._try_jump(load.model)
            self._try_want(load.model)
        self.pane.status_changed()

    def _finished(self, load: _Load, n: int) -> None:
        if load.gen != self._gen or self.closed:
            return
        load.done = True
        self.loading = False
        load.model.complete = True
        load.model.truncated = load.limit > 0 and load.delivered >= load.limit
        if load is self._load and not load.progressive:
            self.model = load.model
            load.progressive = True
            self.pane.model_replaced(self.selected, keep_scroll=True)
        else:
            self.pane.rows_added()
        if self._jump is not None:
            self._try_jump(load.model, final=True)
        self._try_want(load.model, final=True)
        self.pane.status_changed()

    def _failed(self, load: _Load, exc: BaseException) -> None:
        if load.gen != self._gen or self.closed:
            return
        self.loading = False
        self.error = _error_text(exc)
        if not load.progressive:
            self.model = load.model
            load.progressive = True
            self.pane.model_replaced(self.selected)
        self.pane.status_changed()

    def load_more(self) -> None:
        """Continue a list cut at ``git.log.max_commits`` (the same lanes go on)."""
        load, st = self._load, self.state
        model = self.model
        if st is None or model is None or not model.truncated or self.loading or load is None:
            return
        lf = load.filters  # the filters the first stream ran with (not the typed hash)
        if lf is None:
            return
        model.truncated = False
        load.done = False
        load.limit = self.max_commits
        load.delivered = 0
        self.loading = True
        gen = self._gen
        self.pane.rows_added()
        self.pane.status_changed()
        self._begin(gen, load, lf, len(model))

    # -- jumping to a commit ------------------------------------------------------------
    def jump_to(self, oid: str) -> None:
        """Select commit ``oid``: when it is not loaded yet, read on until it is (or the
        history ends: it is hidden by a filter then)."""
        self._jump = oid
        if self.model is not None:
            self._try_jump(self.model, final=self.model.complete)

    def _try_jump(self, model: LogModel, *, final: bool = False) -> None:
        oid = self._jump
        if oid is None:
            return
        if model.index_of(oid) is not None:
            self._jump = None
            self.pane.select_commit(oid)
        elif final:
            if model.truncated:
                self.load_more()
            else:
                self._jump = None
                self.frame.set_status_message(
                    f"Commit {oid[:7]} is not in the list (a filter or ref selection hides it)"
                )

    def select_after_reload(self, oid: str | None) -> None:
        """Select commit ``oid`` (a new one a commit action made) once the list read after
        the action has it; the wish dies with that list."""
        self._want = oid

    def _try_want(self, model: LogModel, *, final: bool = False) -> None:
        oid = self._want
        if oid is None:
            return
        if model.index_of(oid) is not None:
            self._want = None
            self.pane.select_commit(oid)
        elif final:
            self._want = None

    # -- refs -----------------------------------------------------------------------------
    def _refs_loaded(self, load: _Load, snap: RefSnapshot) -> None:
        """The snapshot taken just before ``load``'s stream: the tree and the key."""
        if load.gen != self._gen or self.closed:
            return
        key = _refs_key(snap)
        load.refs_key = key
        changed = key != self._refs_key or self.refs is None
        self.refs, self._refs_key = snap, key
        if changed:
            self.pane.refs_changed()

    def _repo_changed(self, st: RepoState) -> None:
        """The git files of the shown repository changed: look at the refs shortly."""
        if st is not self.state or self.closed or not self.pane.active:
            return
        if self._timer is None:
            self._timer = self.dispatcher.call_later(REFRESH_DEBOUNCE, self.refresh_now)

    def _status_changed(self, st: RepoState) -> None:
        """The status of a repository changed: the banner of a cherry-pick / revert in
        progress follows."""
        if st is self.state and not self.closed:
            self.pane.operation_changed()

    def refresh_now(self) -> None:
        """Reload when HEAD or a ref moved (cheap check first: ``for-each-ref``)."""
        self._timer = None
        st = self.state
        if st is None or self.closed or not self.app.runtime.running:
            return

        def done(snap: RefSnapshot) -> None:
            if st is not self.state or self.closed:
                return
            key = _refs_key(snap)
            if key == self._refs_key:
                return
            self.reload(keep=True)  # the load's own snapshot sets the tree and the key

        run_async(
            self.app.runtime,
            self.dispatcher,
            st.repo.refs(),
            on_done=done,
            on_error=lambda e: log.warning("git log: refresh failed: %s", e),
        )

    # -- details --------------------------------------------------------------------------
    def select(self, oid: str | None) -> None:
        """A commit was selected in the list: its row shows at once; the message and the
        changed files (two git processes) are read when the selection rests for
        ``DETAILS_DELAY`` (holding an arrow key must not start a process per row)."""
        self.selected = oid
        self._current = None
        self._open_when_ready = None
        self._cancel_details()
        st = self.state
        model = self.model
        row = model.row_for(oid) if model is not None and oid else None
        if st is None or row is None:
            self.pane.show_details(None)
            return
        details = CommitDetails(row)
        self._current = details
        self.pane.show_details(details)
        gen = self._details_gen
        repo = st.repo

        async def fetch() -> tuple[str, list[ChangedFile]]:
            return await asyncio.gather(repo.commit_message(row.oid), repo.commit_files(row.oid))  # type: ignore[return-value]

        def done(res: tuple[str, list[ChangedFile]]) -> None:
            if gen != self._details_gen or self.closed:
                return
            details.message, details.files = res
            self.pane.show_details(details, fresh=False)
            if self._open_when_ready == row.oid:
                self._open_when_ready = None
                self._open_first_file(details)

        def failed(exc: BaseException) -> None:
            if gen != self._details_gen or self.closed:
                return
            details.error = _error_text(exc)
            details.message = details.message or ""
            details.files = details.files or []
            self._open_when_ready = None
            self.pane.show_details(details, fresh=False)

        def start() -> None:
            self._details_timer = None
            if gen != self._details_gen or self.closed:
                return
            self._details_future = run_async(
                self.app.runtime, self.dispatcher, fetch(), on_done=done, on_error=failed
            )

        self._details_timer = self.dispatcher.call_later(DETAILS_DELAY, start)

    def open_commit_diff(self) -> None:
        """Enter on a commit: the DIFF tab of the first changed file of the selected commit
        (there is no combined diff of a whole commit). The files are read a moment after the
        selection; an Enter before they arrived opens the diff as soon as they do."""
        d = self._current
        if d is None:
            self.frame.set_status_message("Git Log: no commit selected")
        elif d.files is None:
            self._open_when_ready = d.row.oid
        else:
            self._open_first_file(d)

    def _open_first_file(self, d: CommitDetails) -> None:
        if d.files:
            self.open_file_diff(d.row.oid, d.files[0].path)
        else:
            self.frame.set_status_message("Git Log: this commit changes no files")

    def open_file_diff(self, oid: str, path: str) -> None:
        """The DIFF tab of ``path`` in commit ``oid``."""
        st = self.state
        if st is None:
            return
        from untitled3000.ui import diffview
        from untitled3000.ui.diffview.sources import CommitFile

        diffview.open_source(self.frame, CommitFile(st.repo, oid, path), st)

    def copy_hash(self, oid: str, *, short: bool = False) -> None:
        from untitled3000.ui.sidebar import copy_text

        copy_text(oid[:7] if short else oid)
        self.frame.set_status_message(f"Copied {oid[:7] if short else oid}")

    # -- favourites and remembered filters ------------------------------------------------
    def is_favorite(self, full: str) -> bool:
        return full in self.favorites

    def toggle_favorite(self, full: str | None = None) -> bool | None:
        """Star or unstar a branch / tag (``full``: its full name; None: the one ref selected
        in the tree). Returns whether it is a favourite now, None when there was no ref."""
        if full is None:
            full = self.pane.single_selected_ref()
        if not full or not full.startswith(log_views.REF_PREFIXES):
            self.frame.set_status_message("Git Log: select a branch or a tag first")
            return None
        if full in self.favorites:
            self.favorites.remove(full)
        else:
            self.favorites.append(full)
        self._save_views(favorites=list(self.favorites))
        self.pane.refs_changed()
        return full in self.favorites

    def _read_views(self, key: str, done: Callable[[dict[str, Any]], None]) -> None:
        path = self._views_file()
        if not self.app.runtime.running:
            done({})
            return

        def failed(e: BaseException) -> None:
            log.warning("git log: reading the remembered filters failed: %s", e)
            done({})

        run_async(
            self.app.runtime,
            self.dispatcher,
            asyncio.to_thread(log_views.read_entry, path, key),
            on_done=done,
            on_error=failed,
        )

    def _views_file(self) -> Path:
        return self.app.paths.data_dir / log_views.FILE_NAME

    def _save_views(self, **parts: Any) -> None:
        """Remember ``filters`` and / or ``favorites`` of this project (also in ``_prefs``, so
        the next repository of the project opens with them). The newest state of every project
        waits in ``_views_dirty``; one write runs at a time and writes whatever is newest when
        it gets the lock."""
        key = self._prefs_key
        if not key or len(key) > log_views.MAX_KEY:  # no project folder: nothing to attach to
            return
        self._prefs.update(parts)
        with self._views_lock:
            self._views_dirty.setdefault(key, {}).update(parts)
        if not self._views_saving:
            self._start_views_save()

    def _write_dirty(self) -> None:
        """Write the newest state (worker thread, or the GUI thread on close). The lock is held
        while writing, so a write that started earlier can never land after a newer one."""
        with self._views_lock:
            dirty, self._views_dirty = self._views_dirty, {}
            path = self._views_file()
            for key, parts in dirty.items():
                log_views.write_entry(path, key, parts)

    def _start_views_save(self) -> None:
        if not self._views_dirty or not self.app.runtime.running:
            self._views_saving = False
            return
        self._views_saving = True

        def finished(*_a: object) -> None:
            self._start_views_save()

        def failed(e: BaseException) -> None:
            log.warning("git log: saving the filters failed: %s", e)
            finished()

        run_async(
            self.app.runtime,
            self.dispatcher,
            asyncio.to_thread(self._write_dirty),
            on_done=finished,
            on_error=failed,
        )

    def flush_views(self) -> None:
        """Write what is still waiting (the window closes)."""
        try:
            self._write_dirty()
        except OSError as e:
            log.warning("git log: saving the filters failed: %s", e)

    # -- remembered columns -----------------------------------------------------------------
    def _columns_file(self) -> Path:
        return self.app.paths.data_dir / "git-log-columns.json"

    def _project_key(self) -> str:
        root = self.frame.project_root
        return path_key(root) if root is not None else ""

    def load_widths(self) -> tuple[dict[str, int], bool] | None:
        """The remembered columns of this project (reads the file: not for the GUI thread
        unless it is tiny; the pane uses :meth:`load_widths_async`)."""
        return _read_widths(self._columns_file(), self._project_key())

    def load_widths_async(self, apply: Callable[[tuple[dict[str, int], bool]], None]) -> None:
        """Read the remembered columns off the GUI thread; ``apply(widths, subject_auto)``
        runs on it when they arrive (not at all when there are none, or the project
        changed meanwhile)."""
        if not self.app.runtime.running:
            return
        path, key = self._columns_file(), self._project_key()

        def done(saved: tuple[dict[str, int], bool] | None) -> None:
            if saved is not None and not self.closed and key == self._project_key():
                apply(saved)

        run_async(
            self.app.runtime,
            self.dispatcher,
            asyncio.to_thread(_read_widths, path, key),
            on_done=done,
            on_error=lambda e: log.warning("git log: reading the columns failed: %s", e),
        )

    def save_widths(self, widths: dict[str, int], subject_auto: bool) -> None:
        """Remember the columns of this project. One write runs at a time; while it runs the
        newest request waits (the last one wins)."""
        self._pending_save = (self._columns_file(), self._project_key(), widths, subject_auto)
        if not self._saving:
            self._start_save()

    def _start_save(self) -> None:
        pending, self._pending_save = self._pending_save, None
        if pending is None or not self.app.runtime.running:
            self._saving = False
            return
        self._saving = True

        def finished(*_a: object) -> None:
            self._start_save()

        def failed(e: BaseException) -> None:
            log.warning("git log: saving the columns failed: %s", e)
            finished()

        run_async(
            self.app.runtime,
            self.dispatcher,
            asyncio.to_thread(_write_widths, *pending),
            on_done=finished,
            on_error=failed,
        )

    def flush_widths(self) -> None:
        """Write a request that is still waiting (the window closes)."""
        pending, self._pending_save = self._pending_save, None
        if pending is not None:
            try:
                _write_widths(*pending)
            except OSError as e:
                log.warning("git log: saving the columns failed: %s", e)


def _read_widths(path: Path, key: str) -> tuple[dict[str, int], bool] | None:
    data = load_json(path, max_bytes=1_000_000, max_depth=6)
    entry = (data or {}).get("projects", {}).get(key) if data else None
    if not isinstance(entry, dict):
        return None
    widths = {
        k: int(v)
        for k, v in entry.get("widths", {}).items()
        if k in ("graph", "subject", "author", "date")
        and isinstance(v, int)
        and not isinstance(v, bool)
        and 20 <= v <= 4000
    }
    return widths, bool(entry.get("subject_auto", True))


def _write_widths(path: Path, key: str, widths: dict[str, int], subject_auto: bool) -> None:
    data = load_json(path, max_bytes=1_000_000, max_depth=6)
    projects = data.get("projects") if isinstance(data, dict) else None
    projects = dict(projects) if isinstance(projects, dict) else {}
    projects.pop(key, None)  # the newest entry goes last
    projects[key] = {"widths": widths, "subject_auto": subject_auto}
    if len(projects) > 200:  # keep the file small: forget the oldest entries
        for k in list(projects)[: len(projects) - 200]:
            del projects[k]
    atomic_write_json(path, {"projects": projects})


def _filters_json(f: ViewFilters) -> dict[str, Any]:
    """What is remembered of the filters (no paths: Show History starts from its own)."""
    return {
        "text": f.text,
        "regex": f.regex,
        "match_case": f.match_case,
        "author": f.author,
        "since": f.since,
        "until": f.until,
        "refs": list(f.refs),
        "all_branches": f.all_branches,
    }


def _filters_from(data: dict[str, Any]) -> ViewFilters:
    return ViewFilters(
        text=data.get("text", ""),
        regex=data.get("regex", False),
        match_case=data.get("match_case", False),
        author=data.get("author", ""),
        since=data.get("since", ""),
        until=data.get("until", ""),
        refs=tuple(data.get("refs") or ("HEAD",)),
        all_branches=data.get("all_branches", False),
    )


def _refs_key(snap: RefSnapshot) -> tuple[Any, ...]:
    return (
        snap.head_oid,
        snap.head_branch,
        snap.detached,
        tuple(sorted((r.full, r.oid) for r in snap.refs)),
    )


def _error_text(exc: BaseException) -> str:
    stderr = getattr(exc, "stderr", "")
    text = (stderr or str(exc)).strip().splitlines()
    return text[0] if text else type(exc).__name__


__all__ = [
    "PANE",
    "CommitDetails",
    "GitLogController",
    "ViewFilters",
]
