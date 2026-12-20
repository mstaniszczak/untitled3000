"""The window's agent changes review: the controller of the "Agent changes" list, the diff
tabs and the whole-file Accept / Revert (``docs/dev/agent-changes.md``, "The UI").

The list has two places showing the same model (``pane.py``): the *Agent changes* tab of a
Claude Code terminal (:meth:`AgentReview.embed`: a ``TabView`` of the Terminal pane, its
label carries the number of files, a dot on *Console* says that Claude Code wants the
user) and the AUI pane of its own. ``agent.show_changes`` goes to the first when the
project has a Claude Code terminal; while the Terminal pane shows such a terminal the pane
of its own is hidden (never both on screen).

GUI thread only; store calls and file I/O run on the ``AsyncRuntime`` (``work.py``) and
come back through the Dispatcher (``run_async``). The list does nothing while neither a
place of it nor its tab's label is on screen (a refresh asked meanwhile runs when one is
shown); refreshes are debounced. While only the label is on screen (the console of a Claude
Code terminal is looked at) the listing keeps the number in the label current but leaves
out the search for changed files of a project without file events — that runs when the
list itself is shown.

Revert (file / all): every file goes through ``revert_plan`` (``work.plan_reverts``);
history pre-images that may be stale (``stale_risk``) are asked about once and planned
again; files the agent created ("delete") are asked about once; a file open in a tab is
changed through its buffer (one undo step, not saved), any other file is written / deleted
on disk with the replaced content kept in the local history (the same rule for *Revert hunk
/ lines* of a diff tab: ``ui/diffview/agent.py``). While Claude Code is still
working on a prompt the editor sent, a revert asks first. Results go to the status bar,
failures to the pane (one line per file, no dialog per file).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from untitled3000.core import agent_review as ar
from untitled3000.core import agent_turns as at
from untitled3000.core import history_ui
from untitled3000.core.async_bridge import run_async
from untitled3000.core.paths import path_key
from untitled3000.ui.agent_changes import work
from untitled3000.ui.agent_changes.flight import Cancellable, SingleFlight
from untitled3000.ui.agent_changes.pane import PANE, AgentChangesPane
from untitled3000.ui.agent_changes.risk import RiskView

if TYPE_CHECKING:
    from untitled3000.core.agent_changes import Change, ChangeSet, Checkpoint
    from untitled3000.core.events import BufferSaved
    from untitled3000.ui.agent_changes.hooks import AgentHooks
    from untitled3000.ui.diffview.agent import AgentDiff
    from untitled3000.ui.main_frame import MainFrame

log = logging.getLogger(__name__)

REFRESH_DELAY = 0.4  # s: a burst of notes → one listing


class AgentReview:
    def __init__(self, frame: MainFrame, hooks: AgentHooks) -> None:
        self.frame = frame
        self.app = frame.app
        self.hooks = hooks
        self.model = ar.PaneModel()
        #: the AUI pane of its own (hidden by default)
        self.pane = AgentChangesPane(
            frame, frame, self.page_command, visible=lambda: frame.panes.is_shown(PANE)
        )
        #: the list inside a Claude Code terminal's tab (:meth:`embed`; None: no terminals)
        self.tab: AgentChangesPane | None = None
        self.terminals: Any = None  # the window's TerminalManager, once embedded
        #: terminal ids whose console wants the user while their tab shows the list
        self._marks: set[str] = set()
        self._tab_files = 0  # the number in the tab's label
        self._threads_off: Callable[[], None] | None = None
        self._closed = False
        self._threads_loading = ""
        #: the last listing was for the label only: list again when the list is shown
        self._unscanned = False
        self._retiring = False  # hiding the pane of its own is on its way
        self.changeset: ChangeSet | None = None
        self.by_key: dict[str, Change] = {}
        #: path_key -> the text a revert put into that open tab (or found there): the row is
        #: "in the tab" while the tab is open, unsaved and still has exactly this text
        self._in_tab: dict[str, str] = {}
        self._timer: Any = None
        #: the one listing job (``flight.py``): scan, rows at once, then the counts in batches
        self._listing = SingleFlight()
        #: line counts by content, shared by the listing and the turn counter (``work``)
        self.count_cache = work.CountCache()
        self._counted_fallback = ""  # the fallback encoding the shown counts were made with
        self._dirty = True
        #: the agent's review guide shown as the tour: its id and the current step
        self._tour_guide = 0
        self.tour_index: int | None = None
        #: the "by risk" grouping of the list (``risk.py``)
        self.risk = RiskView(self)
        #: review per turn: the counting job (single-flight), the turns already warned
        #: about in the status bar, and a ``review.show_last_turn`` waiting for the first listing
        self._counting = SingleFlight()
        self._warned: set[str] = set()
        self._want_turn = False

    # -- the agent's review guide (the tour) ---------------------------------------------------
    def tour_source(self) -> Any:
        """The guide the tour follows: the newest of this project (that of the listed
        checkpoint's turn when there is one); None when there is none or it is switched off."""
        from untitled3000.ui.review_assist import agent_guide_wanted, ask_scope

        root = self.frame.project_root
        if root is None or not agent_guide_wanted(self.app.settings):
            return None
        term = self.claude_terminal()
        if term is None:
            return None
        cp = self.model.checkpoint
        return self.app.review_guides.for_terminal(
            root, term.id, turn=cp.id if cp is not None else None, scope=ask_scope(self.frame)
        )

    def guide_received(self, root: Path, _stored: Any) -> None:
        """A guide was kept (GUI thread): the tour starts over from its first step."""
        current = self.frame.project_root
        if current is not None and path_key(current) == path_key(root):
            self.tour_index = None
            self.push()

    def tour_go(self, index: int) -> None:
        from untitled3000.core.review.guide import tour_steps

        src = self.tour_source()
        steps = tour_steps(src.guide) if src is not None else ()
        if not 0 <= index < len(steps):
            return
        self.tour_index = index
        self.push()
        step = steps[index]
        if path_key(step.path) not in self.by_key:
            self.frame.set_status_message(
                f"Step {index + 1}: {step.rel} has no change in this checkpoint"
            )
            return
        self.open_diff(step.path, reveal_line=step.line)

    def tour_step(self, delta: int) -> None:
        """``review.next_tour_step`` / ``review.prev_tour_step``."""
        from untitled3000.core.review.guide import tour_steps

        src = self.tour_source()
        n = len(tour_steps(src.guide)) if src is not None else 0
        if not n:
            self.frame.set_status_message("No review guide with files to read first")
            return
        i = (0 if delta > 0 else n - 1) if self.tour_index is None else self.tour_index + delta
        if not 0 <= i < n:
            self.frame.set_status_message("Review guide: no more steps that way")
            return
        self.tour_go(i)

    @property
    def store(self) -> Any:
        return self.app.agent_changes

    def fallback(self) -> str:
        return str(self.app.settings.get("files.fallback_encoding", "system") or "system")

    # -- refresh ----------------------------------------------------------------------------
    def changed(self, root: Path, new_checkpoint: bool) -> None:
        """The hooks changed something of ``root`` (a note, a new checkpoint)."""
        current = self.frame.project_root
        if current is None or path_key(current) != path_key(root):
            return
        if new_checkpoint:
            self.model.selected_cp = None  # follow the newest
            self.count_turn()  # a turn may have ended: its size, also while the list is hidden
        self.request_refresh()
        self._refresh_diffs()

    # -- the two places ---------------------------------------------------------------------
    def views(self) -> list[AgentChangesPane]:
        return [self.pane] if self.tab is None else [self.tab, self.pane]

    def is_shown(self) -> bool:
        """A place of the list is on screen."""
        return any(v.shown() for v in self.views())

    def embed(self, terminals: Any) -> None:
        """Offer the list in the tabs of ``terminals``' Claude Code terminals (the window's
        ``TerminalManager``): *Console* | *Agent changes* at the bottom of the Terminal pane."""
        from untitled3000.ui.terminal.manager import TabView

        if self.tab is not None or not self.frame:
            return
        self.terminals = terminals
        self.tab = AgentChangesPane(
            terminals.pane,
            self.frame,
            self.page_command,
            visible=lambda: terminals.tab_view_visible(ar.TAB_VIEW),
            label="agent-changes-tab",
        )
        tab = self.tab
        terminals.add_tab_view(
            TabView(
                ar.TAB_VIEW,
                lambda: ar.tab_title(self._tab_files),
                tab,
                lambda t: t.is_claude,
                shown=self.pane_shown,
                focus=lambda: tab.page.focus_page() if tab else None,
                console_mark=lambda tid: tid in self._marks,
                left=self._marks.discard,
            )
        )

    def attention(self, terminal_id: str, why: str) -> None:
        """From the hooks: ``terminal_id``'s Claude Code wants the user (``why``: its turn
        ended, it seems to ask for permission) or works again (``""``). While that
        terminal's tab shows the list — the console is covered — its *Console* tab gets a dot."""
        mgr = self.terminals
        if mgr is None:
            return
        covered = mgr.view_key(mgr.terminals.get(terminal_id)) == ar.TAB_VIEW
        marked = terminal_id in self._marks
        now = ar.console_marked(why, covered)
        if now == marked:
            return
        if now:
            self._marks.add(terminal_id)
        else:
            self._marks.discard(terminal_id)
        mgr.refresh_tab_views()

    def claude_terminal(self) -> Any:
        """The Claude Code terminal of the project whose tab shows the list: the current
        tab when it is one, else the newest running one, else the newest (None: none)."""
        mgr = self.terminals
        if mgr is None or self.tab is None:
            return None
        cur = mgr.current()
        if cur is not None and cur.is_claude:
            return cur
        mine = [t for t in mgr.of_project(self.frame.project_root) if t.is_claude]
        alive = [t for t in mine if t.alive]
        return (alive or mine or [None])[-1]

    def apply_theme(self, theme: Any = None) -> None:
        for view in self.views():
            view.apply_theme(theme)

    def label_shown(self) -> bool:
        """The list's tab is on screen — its label counts the files — whether or not the
        list is: the Terminal pane shows a Claude Code terminal."""
        mgr = self.terminals
        if mgr is None or self.tab is None or not mgr.pane_shown():
            return False
        return any(v.key == ar.TAB_VIEW for v in mgr.views_of(mgr.current()))

    def request_refresh(self, delay: float = REFRESH_DELAY) -> None:
        if not (self.is_shown() or self.label_shown()):
            self._dirty = True
            return
        if self._timer is not None:
            self._timer.cancel()
        self._timer = self.app.dispatcher.call_later(delay, self.refresh_now)

    def pane_shown(self) -> None:
        """After every layout change while a place of the list, or its tab's label, is
        visible."""
        if self.pane.shown() and self.label_shown() and not self._retiring:
            # the list has its tab on screen: the pane of its own (a saved layout, or shown
            # before Claude Code was started) would only be a second, smaller copy
            self._retiring = True
            self.app.dispatcher.post(self._retire_pane)  # not inside a layout change
        listed = False
        for view in self.views():
            if view.shown():
                view.ensure_built()
                listed = True
        if self._dirty or (listed and self._unscanned):
            self._dirty = False
            self.refresh_now()

    def file_saved(self, ev: BufferSaved) -> None:
        """A tab was saved. When its file is listed, list again: a revert made in the tab is
        on disk now, and nothing else says so in a project that sends no file events (WSL,
        a network share) or while no Claude Code is connected."""
        if self.frame and path_key(ev.path) in self.by_key:
            self.request_refresh()

    def tabs_changed(self) -> None:
        """A tab was closed / saved / its dirty state or the active tab changed: a row that is
        "reverted in the open tab" may not be any more (typing is seen at the next event or
        listing; a revert checks the tab's text again)."""
        if self.frame and self._in_tab and self._in_tab_keys() != self.model.in_tab:
            self.push()

    def _in_tab_keys(self) -> set[str]:
        """The listed rows whose open tab has the text a revert gave it, not saved."""
        if not self._in_tab:
            return set()
        from untitled3000.ui.history.actions import find_open_view

        listed = {path_key(r.path): r.path for r in self.model.rows}
        keys: set[str] = set()
        for key, text in list(self._in_tab.items()):
            path = listed.get(key)
            view = find_open_view(self.frame, Path(path)) if path else None
            if view is not None and view.dirty and view.get_text() == text:
                keys.add(key)
            elif path is None or view is None or not view.dirty:
                del self._in_tab[key]  # closed / saved (or not listed any more): over for good
        return keys

    def save_reverted(self, path: str) -> None:
        """A row's Save button: save the open tab a revert gave the checkpoint's text (a
        revert of that file, which saves such a tab). The page may be behind the tab — typing
        is seen only at the next event — so a tab that does not have that text any more is
        not touched: the row is shown again as it is now."""
        if path_key(path) in self._in_tab_keys():
            self.run_action("revert_file", path)
            return
        self.frame.set_status_message(
            f"Agent changes: {Path(path).name} changed in its tab since the revert: not saved", 8
        )
        self.push()

    def _retire_pane(self) -> None:
        """Hide the pane of its own while the Terminal pane shows a Claude Code terminal
        (the list is in its tab)."""
        self._retiring = False
        if not self.frame or not (self.pane.shown() and self.label_shown()):
            return
        log.info(
            "agent changes: the list is in the Claude Code terminal's tab: its own pane hidden"
        )
        self.frame.panes.show(PANE, False)
        self.frame.after_layout_change()

    def workspace_shown(self, root: Path | None) -> None:
        self.model = ar.PaneModel(root=str(root) if root is not None else None)
        self.changeset, self.by_key = None, {}
        self.risk.reset()
        self._listing.cancel()
        self._counting.cancel()
        self._dirty = True
        if self.is_shown() or self.label_shown():
            self.push()
            self.request_refresh(0)

    def close(self) -> None:
        """The window closes: let go of the app-wide thread store (it would keep this object)."""
        self._closed = True
        off, self._threads_off = self._threads_off, None
        if off is not None:
            off()

    def refresh_now(self) -> None:
        """List again. One listing runs at a time (``flight.py``): a refresh asked while it
        runs for the same question — project, checkpoint choice, turn — runs once after it;
        another question cancels it and starts at once."""
        self._timer = None
        if not self.frame:
            return
        root = self.frame.project_root
        self.model.root = str(root) if root is not None else None
        self.model.enabled = self.hooks.enabled()
        if root is None:
            self._listing.cancel()
            self.push()
            return
        # a project without tree events: look for changed files first (noted before listing)
        # — not for the number in the tab's label alone: when the list itself is shown
        full = self.is_shown()
        self._unscanned = not full
        key = (*self._question(), full)
        self._listing.ask(key, lambda token: self._launch_listing(token, root, key, full))

    def _question(self) -> tuple[str | None, str | None, str | None]:
        """What the list is asked now: the project, the chosen checkpoint, the chosen turn."""
        root = self.frame.project_root if self.frame else None
        return (
            path_key(root) if root is not None else None,
            self.model.selected_cp,
            self.model.selected_turn,
        )

    def _launch_listing(
        self, token: int, root: Path, key: tuple[Any, ...], full: bool
    ) -> Cancellable:
        store, fallback, cache = self.store, self.fallback(), self.count_cache
        chosen, turn = key[1], key[2]
        scan = self.hooks.unwatched_scan(root) if full else None
        post = self.app.dispatcher.post

        async def listing() -> None:
            if scan is not None:
                try:
                    outcome = await work.scan_and_note(store, root, scan)
                except Exception:
                    log.exception("agent changes: looking for changed files failed")
                else:
                    # applied whatever happens to the listing: it names its checkpoint
                    post(lambda: self.hooks.scanned(outcome))
            cps, cs, rows = await work.list_changes(
                store, root, chosen, turn, fallback=fallback, cache=cache
            )
            post(lambda: self._listed(token, key, cps, cs, rows, fallback))
            todo = [c for c, r in zip(cs.changes if cs else (), rows, strict=False) if r.pending]
            if todo:
                text = str(root)
                await work.count_changes(
                    store,
                    todo,
                    fallback,
                    cache,
                    on_batch=lambda done: post(lambda: self._counted(token, text, done)),
                )

        return run_async(
            self.app.runtime,
            self.app.dispatcher,
            self._ending(listing, lambda: self._listing_ended(token, None)),
            on_done=lambda _none: self._listing_ended(token, None),
            on_error=lambda exc: self._listing_ended(token, exc),
        )

    async def _ending[T](self, job: Callable[[], Awaitable[T]], cancelled: Callable[[], None]) -> T:
        """``job()``, with ``cancelled`` called (GUI thread) when it is cancelled: ``run_async``
        calls nothing back then, and a job cancelled by anything but its own
        ``SingleFlight`` (which drops the call) would count as running for ever."""
        try:
            return await job()
        except asyncio.CancelledError:
            self.app.dispatcher.post(cancelled)
            raise

    def _listing_ended(self, token: int, exc: BaseException | None) -> None:
        live, again = self._listing.finish(token)
        if not live or not self.frame:
            return
        if exc is not None:
            self._failed("listing the changes")(exc)
        if again:
            self.refresh_now()  # the next listing counts the turn when it ends
        else:
            self._count_if_needed()

    def _listed(
        self,
        token: int,
        key: tuple[Any, ...],
        cps: list[Checkpoint],
        cs: ChangeSet | None,
        rows: list[ar.FileRow],
        fallback: str,
    ) -> None:
        """The rows of a listing (GUI thread): shown when it answers what is asked now."""
        if not self.frame or not self._listing.live(token):
            return
        if key[:3] != self._question():
            # the choice moved without a refresh: this one is for the old question
            self._listing.cancel()
            self.request_refresh(0)
            return
        root = self.frame.project_root
        assert root is not None
        rows = self._carry_over(rows, cs, fallback)
        self._counted_fallback = fallback
        chosen = key[1]
        self.model.set_checkpoints(cps)
        self.model.set_rows(
            rows,
            truncated=bool(cs and cs.truncated),
            history_enabled=cs.history_enabled if cs else self.store.history_enabled,
        )
        cp = self.model.checkpoint
        until = self.model.until
        self.model.scan_incomplete = cp is not None and ar.scan_incomplete(
            cps, cp.id, self.hooks.scan_cut, until.id if until is not None else None
        )
        self.changeset = cs
        self.by_key = {path_key(c.path): c for c in (cs.changes if cs else ())}
        if cps:
            self.hooks.known[path_key(root)] = True
        log.info(
            "agent changes: the pane shows %d files since %s (%d checkpoints%s)",
            len(rows),
            cp.id if cp is not None else "no checkpoint",
            len(cps),
            "" if chosen else ", the default start",
        )
        self.push()
        self.risk.refresh()
        self._turn_listed()

    def _carry_over(
        self, rows: list[ar.FileRow], cs: ChangeSet | None, fallback: str
    ) -> list[ar.FileRow]:
        """A pending row of a file that did not change since the list on screen was made
        keeps the counts that list had (no "..." again for a file nothing happened to)."""
        if cs is None or fallback != self._counted_fallback:
            return rows
        old = {path_key(r.path): r for r in self.model.rows if not r.pending}
        if not old:
            return rows
        out: list[ar.FileRow] = []
        for row, change in zip(rows, cs.changes, strict=True):
            key = path_key(row.path)
            if row.pending and key in old and self.by_key.get(key) == change:
                row = old[key]
            out.append(row)
        return out

    def _counted(self, token: int, root: str, done: list[tuple[Change, work.Counted]]) -> None:
        """A batch of counts arrived (GUI thread): the rows get them, nothing else moves."""
        if not self.frame or not self._listing.live(token):
            return
        rows = {path_key(c.path): work.counted_row(c, root, counted) for c, counted in done}
        if self.model.update_rows(rows):
            self.push()

    def push(self) -> None:
        if not self.frame:
            return
        from untitled3000.core.review.guide import tour_wire

        src = self.tour_source()
        if src is not None and src.id != self._tour_guide:
            self._tour_guide, self.tour_index = src.id, None
        self.model.tour = tour_wire(src.guide, self.tour_index) if src is not None else None
        self.model.warn_lines, self.model.warn_files = self.turn_limits()
        root = self.frame.project_root
        store = getattr(self.app, "_review_threads", None)  # none before the first thread
        if root is not None and self._threads_loading != str(root):
            self._threads_loading = str(root)  # the first counts: read the files, then push again
            self.app.load_review_threads(root, self.push)
            store = getattr(self.app, "_review_threads", None)
        self.model.threads = store.open_counts(root) if store is not None and root else {}
        if store is not None and self._threads_off is None and not self._closed:
            self._threads_off = store.subscribe(self.push)
        self.model.in_tab = self._in_tab_keys()
        state = self.model.wire()
        self.risk.decorate(state)
        for view in self.views():
            view.show_state(state)
        files = len(self.model.rows)
        if files != self._tab_files:
            self._tab_files = files
            if self.terminals is not None:
                self.terminals.refresh_tab_views()  # the tab's label carries the number

    def _failed(self, what: str) -> Any:
        def failed(exc: BaseException) -> None:
            log.warning("agent changes: %s failed: %s", what, exc)
            self.model.busy = ""
            if self.frame:
                self.frame.set_status_message(f"Agent changes: {what} failed ({exc})")
                self.push()

        return failed

    def _refresh_diffs(self) -> None:
        from untitled3000.ui import diffview

        for tab in diffview.tabs(self.frame):
            src: Any = tab.controller.source
            if getattr(src, "kind", "") == "agent":
                self.sync_listed(src)
                tab.controller.refresh(keep=True)

    def sync_listed(self, source: AgentDiff) -> None:
        """Give an agent diff tab the changes of the listing it belongs to (the other files
        of its range: code moved across files), so it asks the store for its own file only.
        None when the list shows another range."""
        cs = self.changeset
        same = (
            cs is not None
            and cs.checkpoint is not None
            and cs.checkpoint.id == source.checkpoint.id
            and (cs.until.id if cs.until is not None else None)
            == (source.until.id if source.until is not None else None)
        )
        source.listed = tuple(cs.changes) if same and cs is not None else ()

    # -- the page ---------------------------------------------------------------------------
    def page_command(self, data: Any, view: AgentChangesPane | None = None) -> None:
        """A message from the page of ``view`` (None: the pane of its own)."""
        cmd = ar.parse_command(data, {k: c.path for k, c in self.by_key.items()})
        if cmd is None:
            log.warning("agent changes: message from the page refused: %r", data)
            return
        if cmd.type == "select":
            self.model.selected = path_key(cmd.path) if cmd.path else None
            self.push()  # Accept file / Revert file follow the selected row
        elif cmd.type == "open" and cmd.path:
            self.open_diff(cmd.path)
        elif cmd.type == "tour":
            self.tour_go(cmd.index)
        elif cmd.type == "group" and cmd.value:
            self.risk.set_mode(cmd.value)
        elif cmd.type == "risk":
            self.risk.open(cmd.index, cmd.gen)
        elif cmd.type == "checkpoint" and cmd.value:
            log.info("agent changes: the pane lists %s (chosen)", cmd.value)
            self.model.choose(cmd.value)
            # the old list is not this checkpoint's: show "Loading…" until the new one came
            self.model.rows, self.model.loaded = [], False
            self.changeset, self.by_key = None, {}
            self.risk.reset()
            self.push()
            self.refresh_now()
        elif cmd.type == "action" and cmd.value:
            self.run_action(cmd.value, cmd.path)
        elif cmd.type == "save" and cmd.path:
            self.save_reverted(cmd.path)
        elif cmd.type == "menu":
            if cmd.path:
                self.model.selected = path_key(cmd.path)
            (view or self.pane).popup(self.menu_items(), cmd.x, cmd.y)

    def menu_items(self) -> list[tuple[str, Any]]:
        on = self.model.enabled_actions()
        row = self.model.row(None)

        def act(name: str) -> Any:
            return (lambda: self.run_action(name)) if on.get(name) else None

        return [
            ("Open Diff", (lambda: self.open_diff(row.path)) if row is not None else None),
            ("Accept File", act("accept_file")),
            ("Revert File…", act("revert_file")),
            ("-", None),
            ("Accept All", act("accept_all")),
            ("Revert All…", act("revert_all")),
            ("-", None),
            ("New Checkpoint", act("new_checkpoint")),
            ("Refresh", act("refresh")),
        ]

    def refuse_busy(self) -> bool:
        """True (and a status message) while an accept / revert runs."""
        if self.model.busy:
            self.frame.set_status_message(f"Agent changes: {self.model.busy} - wait for it")
            return True
        return False

    def run_action(self, name: str, path: str | None = None) -> None:
        if self.refuse_busy():
            return
        if name == "accept_file":
            self.accept_file(path)
        elif name == "revert_file":
            self.revert_file(path)
        elif name == "accept_all":
            self.accept(list(self.by_key.values()))
        elif name == "revert_all":
            self.revert([c for c in self.by_key.values() if c.revertible])
        elif name == "new_checkpoint":
            self.new_checkpoint()
        elif name == "refresh":
            self._listing.cancel()  # start over, whatever the running one waits for
            self.model.loaded = False
            self.model.set_turn_stats(None, None)  # count the turn again too
            self.refresh_now()

    # -- targets ----------------------------------------------------------------------------
    def active_source(self) -> AgentDiff | None:
        from untitled3000.ui import diffview

        tab = diffview.active_tab(self.frame)
        src = tab.controller.source if tab is not None else None
        return src if getattr(src, "kind", "") == "agent" else None  # type: ignore[return-value]

    def change_for(self, path: str | None = None) -> Change | None:
        """The listed change of ``path``, else of the selected row, else of the active
        agent diff tab."""
        if path is not None:
            return self.by_key.get(path_key(path))
        if self.is_shown() and self.model.selected is not None:
            change = self.by_key.get(self.model.selected)
            if change is not None:
                return change
        src = self.active_source()
        if src is not None:
            # a tab of another range than the list shows (a turn's, or a checkpoint's the
            # chooser left): its change is not one of the list's — never act on it from here
            if self.tab_mismatch(src):
                return None
            return self.by_key.get(path_key(src.file)) or src.change
        if self.model.selected is not None:
            return self.by_key.get(self.model.selected)
        return None

    # -- open --------------------------------------------------------------------------------
    def open_diff(
        self, path: str | None = None, reveal_line: int | None = None, reveal_side: str = "new"
    ) -> None:
        from untitled3000.ui import diffview
        from untitled3000.ui.diffview.agent import AgentDiff
        from untitled3000.ui.history.actions import find_open_view

        change = self.change_for(path)
        cp, until = self.listed_range()
        if change is None or cp is None:
            self.frame.set_status_message("Select a changed file in the Agent changes pane first")
            return
        source = AgentDiff(self.store, change, cp, until)
        source.fallback = self.fallback()
        file = Path(change.path)
        frame = self.frame

        def provider() -> Any:
            v = find_open_view(frame, file) if frame else None
            if v is None or v.buffer.preview_only is not None:
                return None
            return v.get_text(), v.buffer.fmt

        source.buffer_provider = provider
        source.confirm = self._ask_async
        source.history = self.app.history_recorder.history
        # at once: a revert from the list right after a hunk's must not meet the old list
        source.on_changed = lambda: self.app.dispatcher.post(
            lambda: self.request_refresh(0) if self.frame else None
        )
        source.sync_buffer()
        self.sync_listed(source)
        for tab in diffview.tabs(frame):
            other: Any = tab.controller.source
            if other.key == source.key and isinstance(other, AgentDiff):
                other.sync_buffer()
                self.sync_listed(other)
        reveal = (reveal_side, reveal_line) if reveal_line else None
        diffview.open_source(frame, source, None, reveal=reveal)

    async def _ask_async(self, question: str) -> bool:
        """A yes / no question from the runtime (the diff source), answered on the GUI."""
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[bool] = loop.create_future()

        def ask() -> None:
            from untitled3000.ui import dialogs

            answer = bool(self.frame) and dialogs.confirm(self.frame, question, action="Revert")
            loop.call_soon_threadsafe(lambda: fut.done() or fut.set_result(answer))

        self.app.dispatcher.post(ask)
        return await fut

    # -- checkpoints ------------------------------------------------------------------------
    def new_checkpoint(self) -> None:
        root = self.frame.project_root
        if root is None:
            self.frame.set_status_message("Open a project folder first")
            return

        def done(cp: Any) -> None:
            if self.frame:
                self.frame.set_status_message(
                    "Agent changes: new checkpoint" if cp else "Agent changes: no checkpoint"
                )

        self.hooks.new_checkpoint(root, "manual", "", done)

    # -- accept -----------------------------------------------------------------------------
    def no_target(self, path: str | None) -> None:
        """The status message when there is no change to act on."""
        other = path is None and self.tab_mismatch()
        self.frame.set_status_message(
            ar.TAB_OTHER_RANGE if other else "Select a changed file in the Agent changes pane first"
        )

    def accept_file(self, path: str | None = None) -> None:
        change = self.change_for(path)
        if change is None:
            self.no_target(path)
            return
        self.accept([change])

    def accept(self, changes: list[Change]) -> None:
        if self.refuse_busy() or self.refuse_turn():
            return
        listed = self.changeset.checkpoint if self.changeset is not None else None
        cp, why = ar.accept_target(listed, self.model.checkpoint, changes)
        if cp is None:
            self.frame.set_status_message(f"Agent changes: {why}")
            return
        self.model.busy = "Accepting…"
        self.push()

        def done(failed: list[tuple[str, str]]) -> None:
            self.model.busy = ""
            if not self.frame:
                return
            for p, why in failed:
                self.model.failures[path_key(p)] = why
            self.model.set_turn_stats(None, None)  # a baseline moved: count the turn again
            n = len(changes) - len(failed)
            extra = f", {len(failed)} not (see the pane)" if failed else ""
            self.frame.set_status_message(f"Agent changes: {n} accepted{extra}")
            self.refresh_now()
            self._refresh_diffs()

        run_async(
            self.app.runtime,
            self.app.dispatcher,
            work.accept_files(self.store, cp, changes),
            on_done=done,
            on_error=self._failed("accepting"),
        )

    # -- revert -----------------------------------------------------------------------------
    def claude_working(self, root: Path | None) -> bool:
        ext = self.frame.ext
        term = ext.get("terminal") if ext.has("terminal") else None
        pending = getattr(term, "turn_pending", None)
        return root is not None and self.hooks.connected(root) and bool(pending and pending(root))

    def revert_file(self, path: str | None = None) -> None:
        change = self.change_for(path)
        if change is None:
            self.no_target(path)
            return
        if self.refuse_turn():
            return
        if not change.revertible:
            self.frame.set_status_message(
                f"Agent changes: {Path(change.path).name} cannot be reverted "
                f"({change.pre_image.reason or 'unknown content'})"
            )
            return
        self.revert([change])

    def _target(self, change: Change) -> work.Target:
        """``change`` with the text of its open tab, when it has one."""
        from untitled3000.ui.history.actions import find_open_view

        if change.kind == "deleted":
            return work.Target(change)  # the disk is replaced (a tab may show the old text)
        view = find_open_view(self.frame, Path(change.path))
        if view is None or view.buffer.preview_only is not None:
            return work.Target(change)
        return work.Target(change, (view.get_text(), view.buffer.fmt), bool(view.dirty))

    def revert(self, changes: list[Change]) -> None:
        from untitled3000.ui import dialogs

        if self.refuse_busy() or self.refuse_turn():
            return
        if not changes:
            self.frame.set_status_message("Agent changes: nothing to revert")
            return
        if self.claude_working(self.frame.project_root) and not dialogs.confirm(
            self.frame, ar.WORKING_QUESTION, action="Revert"
        ):
            return
        targets = [self._target(c) for c in changes]
        self.model.busy = "Reverting…"
        self.push()
        self._plan(targets, [], asked=False)

    def _plan(self, targets: list[work.Target], kept: list[work.Planned], *, asked: bool) -> None:
        listed = self.changeset.checkpoint if self.changeset is not None else None
        run_async(
            self.app.runtime,
            self.app.dispatcher,
            work.plan_reverts(self.store, targets, listed),
            on_done=lambda planned: self._planned(kept + planned, asked) if self.frame else None,
            on_error=self._abort,
        )

    def _abort(self, exc: BaseException) -> None:
        """An unexpected error in a revert: never leave the pane busy, show what is now."""
        log.error("agent changes: reverting failed", exc_info=exc)
        self.model.busy = ""
        if not self.frame:
            return
        self.frame.set_status_message(f"Agent changes: reverting failed ({exc})")
        self.refresh_now()
        self._refresh_diffs()

    def _planned(self, planned: list[work.Planned], asked: bool) -> None:
        try:
            self._act(planned, asked)
        except Exception as e:
            self._abort(e)

    def _act(self, planned: list[work.Planned], asked: bool) -> None:
        from untitled3000.ui import dialogs

        skipped = 0
        stale = [p for p in planned if p.plan.stale_risk and p.plan.action == "write"]
        if stale and not asked:
            rest = [p for p in planned if p not in stale]
            n = len(stale)
            question = f"{n} file{'s' if n != 1 else ''}: {ar.STALE_QUESTION}"
            if dialogs.confirm(self.frame, question, action="Revert"):
                # plan them again: a file may have changed while the question was open
                self._plan([p.target for p in stale], rest, asked=True)
                return
            planned, skipped = rest, n
        deletes = [p for p in planned if p.plan.action == "delete"]
        if deletes and not dialogs.confirm(
            self.frame, ar.delete_question(len(deletes)), action="Delete"
        ):
            planned = [p for p in planned if p.plan.action != "delete"]
            skipped += len(deletes)
        failures: dict[str, str] = {}
        written = 0
        in_tabs = 0
        saved = 0
        on_disk: list[work.Planned] = []
        for p in planned:
            path = p.target.change.path
            if p.plan.action == "none" and p.plan.reason == ar.TAB_AT_CHECKPOINT:
                # the tab already has the checkpoint's text: only saving it is missing
                try:
                    why = self._save_tab(p)
                except Exception as e:
                    log.exception("agent changes: saving the tab of %s failed", path)
                    why = str(e) or type(e).__name__
                if why:
                    failures[path] = why
                else:
                    saved += 1
            elif p.plan.action == "none":
                failures[path] = ar.none_reason(p.plan.reason, dirty_tab=self._dirty_tab(path))
            elif p.plan.action == "write" and p.target.buffer is not None:
                try:
                    why = self._revert_buffer(p)
                except Exception as e:  # this file fails, the others go on
                    log.exception("agent changes: reverting %s in its tab failed", path)
                    why = str(e) or type(e).__name__
                if why:
                    failures[path] = why
                else:
                    written += 1
                    in_tabs += 1
            else:
                on_disk.append(p)
        history = self.app.history_recorder.history
        deleted = 0

        def done(results: list[tuple[work.Planned, str | None]], asked_backup: bool) -> None:
            try:
                settle(results, asked_backup)
            except Exception as e:
                self._abort(e)

        def settle(results: list[tuple[work.Planned, str | None]], asked_backup: bool) -> None:
            nonlocal written, deleted, skipped
            no_backup = [p for p, why in results if why == work.NO_BACKUP]
            for p, why in results:
                if why == work.NO_BACKUP:
                    continue
                if why:
                    failures[p.target.change.path] = why
                elif p.plan.action == "delete":
                    deleted += 1
                else:
                    written += 1
            if no_backup and not asked_backup and self.frame:
                if dialogs.confirm(
                    self.frame, ar.no_backup_question(len(no_backup)), action="Revert"
                ):
                    run(no_backup, True)
                    return
                skipped += len(no_backup)
            self._reverted(written, deleted, skipped, failures, in_tabs, saved)

        def run(todo: list[work.Planned], without_backup: bool) -> None:
            run_async(
                self.app.runtime,
                self.app.dispatcher,
                work.apply_all(todo, history, without_backup=without_backup),
                on_done=lambda results: done(results, without_backup),
                on_error=self._abort,
            )

        run(on_disk, False)

    def _revert_buffer(self, p: work.Planned) -> str | None:
        """Put ``plan.data`` into the file's open tab (one undo step, not saved)."""
        from untitled3000.ui.history.actions import find_open_view

        assert p.target.buffer is not None and p.plan.data is not None
        text, fmt = p.target.buffer
        view = find_open_view(self.frame, Path(p.target.change.path))
        if view is None:
            return ar.CHANGED_WHILE_PLANNED
        why = ar.buffer_refusal(
            read_only=bool(view.GetReadOnly()), planned_text=text, text_now=view.get_text()
        )
        if why:
            return why
        new = history_ui.text_for_buffer(ar.decode(p.plan.data, fmt), text)
        view.replace_all_text(new)
        if view.get_text() != new:
            return "the tab did not take the text (is it read-only?)"
        key = path_key(p.target.change.path)
        self._in_tab[key] = new
        self.model.failures.pop(key, None)
        return None

    def _save_tab(self, p: work.Planned) -> str | None:
        """Save the open tab of ``p`` (it has the checkpoint's text): the normal save, so the
        plugins' save participants run. The write is asynchronous: its end is the
        ``BufferSaved`` event, which lists again (a write that fails is told by the save
        itself). Returns why it was not started (None: started)."""
        from untitled3000.ui.history.actions import find_open_view

        assert p.target.buffer is not None
        view = find_open_view(self.frame, Path(p.target.change.path))
        if view is None or view.get_text() != p.target.buffer[0]:
            return ar.CHANGED_WHILE_PLANNED
        if view.GetReadOnly():
            return "its open tab is read-only: cannot save it"
        if not self.frame.save_view(view):
            return "the tab was not saved"
        self.model.failures.pop(path_key(p.target.change.path), None)
        return None

    def _dirty_tab(self, path: str) -> bool:
        from untitled3000.ui.history.actions import find_open_view

        view = find_open_view(self.frame, Path(path))
        return view is not None and bool(view.dirty)

    def _reverted(
        self,
        written: int,
        deleted: int,
        skipped: int,
        failures: dict[str, str],
        in_tabs: int = 0,
        saved: int = 0,
    ) -> None:
        self.model.busy = ""
        if not self.frame:
            return
        self.model.set_turn_stats(None, None)
        for path, why in failures.items():
            self.model.failures[path_key(path)] = why
        log.info(
            "agent changes: revert: %d reverted (%d in open tabs), %d saved from open tabs, "
            "%d deleted, %d skipped, %d not reverted%s",
            written,
            in_tabs,
            saved,
            deleted,
            skipped,
            len(failures),
            "".join(f"; {path}: {why}" for path, why in failures.items()),
        )
        self.frame.set_status_message(
            ar.revert_status(written, deleted, skipped, failures, in_tabs=in_tabs, saved=saved), 8
        )
        self.refresh_now()
        self._refresh_diffs()

    # -- review per turn --------------------------------------------------------------------
    def listed_range(self) -> tuple[Checkpoint | None, Checkpoint | None]:
        """``(since, until)`` of what the list shows now: a turn's two checkpoints, else the
        chosen / default checkpoint and None (up to now)."""
        cs = self.changeset
        if cs is not None and cs.until is not None:
            return cs.checkpoint, cs.until
        return self.model.checkpoint, None

    def tab_mismatch(self, src: Any = None) -> bool:
        """The active agent diff tab (``src``) was opened for another range — start and end
        checkpoint — than the one the list shows now."""
        src = src if src is not None else self.active_source()
        if src is None:
            return False
        since, until = self.listed_range()
        src_until = src.until.id if src.until is not None else None
        return (
            since is None
            or src.checkpoint.id != since.id
            or src_until != (until.id if until is not None else None)
        )

    def ranged(self) -> bool:
        """The list shows a turn (a range between two checkpoints), not "since a checkpoint"."""
        cs = self.changeset
        return self.model.turn is not None or (cs is not None and cs.until is not None)

    def refuse_turn(self) -> bool:
        """True (and a status message) while the list shows a turn: Accept and Revert work on
        "since a checkpoint" only — an accept would move the baseline at the turn's start, a
        revert would put the content from before the turn over everything after it."""
        if self.ranged():
            self.frame.set_status_message(ar.TURN_READ_ONLY)
            return True
        return False

    def turn_limits(self) -> tuple[int, int]:
        """``(review.turn_warn_lines, review.turn_warn_files)``; 0 = off."""
        get = self.app.settings.get
        return (
            at.parse_limit(get("review.turn_warn_lines", 0)),
            at.parse_limit(get("review.turn_warn_files", 0)),
        )

    def _turn_listed(self) -> None:
        """After a listing: a ``review.show_last_turn`` waiting for turns answers."""
        if self._want_turn:
            self._want_turn = False
            if not self.model.turns:
                self.frame.set_status_message(at.NO_TURN)

    def _count_if_needed(self) -> None:
        """After a listing has ended (its counts came, the cache is warm): the counter has
        the numbers of the turn it is about, or they are counted (off the GUI thread)."""
        if self.model.turns and not self.model.stats_current():
            self.count_turn()

    def count_turn(self) -> None:
        """Count what the counted turn (the chosen one, else the last complete one)
        changed — files and +/- lines — on the runtime, then show it (the pane's counter)
        and, for the last turn over a limit, say so in the status bar once. Nothing runs
        while the project has no checkpoints; a turn already counted is not counted again
        (accept / revert / *Refresh* forget the numbers)."""
        root = self.frame.project_root
        if root is None or not self.hooks.enabled():
            return
        lines, files = self.turn_limits()
        if not (lines or files or self.is_shown() or self.label_shown()):
            return  # nothing to say and nobody looking
        which = self.model.selected_turn or "last"
        key = (path_key(root), which)
        self._counting.ask(key, lambda token: self._launch_count(token, root, which))

    def _launch_count(self, token: int, root: Path, which: str) -> Cancellable:
        known = self.model.stats_for if self.model.stats_current() else None
        store, fallback, cache = self.store, self.fallback(), self.count_cache

        async def job() -> tuple[at.Turn | None, at.TurnStats | None]:
            turn = at.pick(at.pair_turns(await store.checkpoints(root)), which)
            if turn is not None and known == (turn.start.id, turn.end.id):
                return turn, None  # counted already
            return await work.turn_stats(store, root, which, fallback, cache)

        return run_async(
            self.app.runtime,
            self.app.dispatcher,
            self._ending(job, lambda: self._counted_turn(token, which, (None, None))),
            on_done=lambda result: self._counted_turn(token, which, result),
            on_error=lambda exc: self._count_failed(token, exc),
        )

    def _counted_turn(
        self, token: int, which: str, result: tuple[at.Turn | None, at.TurnStats | None]
    ) -> None:
        live, again = self._counting.finish(token)
        if not live or not self.frame:
            return
        turn, stats = result
        current = self.model.selected_turn or "last"
        if turn is not None and current == which:
            if stats is not None:
                self.model.set_turn_stats(turn, stats)
                if which == "last":
                    self._warn(turn, stats)
            self.push()
        if again or current != which:
            self.count_turn()

    def _count_failed(self, token: int, exc: BaseException) -> None:
        live, again = self._counting.finish(token)
        if not live or not self.frame:
            return
        self._failed("counting the turn")(exc)
        if again:
            self.count_turn()

    def _warn(self, turn: at.Turn, stats: at.TurnStats) -> None:
        """The status bar's hint for a last turn over a limit — once per turn."""
        lines, files = self.turn_limits()
        key = f"{turn.start.id}/{turn.end.id}"
        if key in self._warned or not at.over_limits(stats, lines, files):
            return
        self._warned.add(key)
        text = at.counter_text(stats, label="The last turn")
        self.frame.set_status_message(f"Agent changes: {text[:-1]} - {at.TOO_BIG}", 10)

    def show_last_turn(self) -> None:
        """``review.show_last_turn``: show the list on the last complete turn."""
        self.model.selected_turn, self.model.selected_cp = "last", None
        self.model.rows, self.model.loaded = [], False
        self.changeset, self.by_key = None, {}
        self._want_turn = True
        self.toggle(only_show=True)
        self.push()
        self.refresh_now()

    # -- context keys -----------------------------------------------------------------------
    def context(self, focus: Any) -> dict[str, Any]:
        return {
            "agent_changes_pane": any(v.has_focus(focus) for v in self.views()),
            "agent_diff": self.active_source() is not None,
            "agent_has_changes": bool(self.model.rows),
        }

    def toggle(self, *, only_show: bool = False) -> None:
        """Show and focus the list — in the tab of the project's Claude Code terminal when
        it has one (back to its console when the list has the focus), else in the pane of
        its own (hidden again when it has the focus). ``only_show``: never hide it."""
        import wx

        from untitled3000.core.terminal_views import CONSOLE

        term = self.claude_terminal()
        if term is not None and self.tab is not None:
            mgr = self.terminals
            here = mgr.current() is term and mgr.tab_view_visible(ar.TAB_VIEW)
            if here and not only_show and self.tab.has_focus(wx.Window.FindFocus()):
                mgr.show_tab_view(term.id, CONSOLE)
                return
            self._dirty = True
            mgr.reveal(term.id)
            mgr.show_tab_view(term.id, ar.TAB_VIEW)
            return
        panes = self.frame.panes
        if not only_show and panes.is_shown(PANE) and self.pane.has_focus(wx.Window.FindFocus()):
            panes.show(PANE, False)
        else:
            panes.show(PANE, True)
            self._dirty = True
        self.frame.after_layout_change()
        if panes.is_shown(PANE):
            self.pane.page.focus_page()
