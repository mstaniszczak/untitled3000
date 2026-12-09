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

import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any

from untitled3000.core import agent_review as ar
from untitled3000.core import agent_turns as at
from untitled3000.core import history_ui
from untitled3000.core.async_bridge import run_async
from untitled3000.core.paths import path_key
from untitled3000.ui.agent_changes import work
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
        #: the last listing was for the label only: list again when the list is shown
        self._unscanned = False
        self._retiring = False  # hiding the pane of its own is on its way
        self.changeset: ChangeSet | None = None
        self.by_key: dict[str, Change] = {}
        self._timer: Any = None
        self._gen = 0
        self._dirty = True
        #: the agent's review guide shown as the tour: its id and the current step
        self._tour_guide = 0
        self.tour_index: int | None = None
        #: the "by risk" grouping of the list (``risk.py``)
        self.risk = RiskView(self)
        #: review per turn: the counting job's generation, the turns already warned about
        #: in the status bar, and a ``review.show_last_turn`` waiting for the first listing
        self._count_gen = 0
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
        self._dirty = True
        if self.is_shown() or self.label_shown():
            self.push()
            self.request_refresh(0)

    def refresh_now(self) -> None:
        self._timer = None
        if not self.frame:
            return
        root = self.frame.project_root
        self.model.root = str(root) if root is not None else None
        self.model.enabled = self.hooks.enabled()
        if root is None:
            self.push()
            return
        self._gen += 1
        gen = self._gen
        store, chosen, fallback = self.store, self.model.selected_cp, self.fallback()
        turn = self.model.selected_turn
        # a project without tree events: look for changed files first (noted before listing)
        # — not for the number in the tab's label alone: when the list itself is shown
        full = self.is_shown()
        self._unscanned = not full
        scan = self.hooks.unwatched_scan(root) if full else None

        async def listing() -> tuple[work.ScanOutcome | None, Any]:
            outcome: work.ScanOutcome | None = None
            if scan is not None:
                try:
                    outcome = await work.scan_and_note(store, root, scan)
                except Exception:
                    log.exception("agent changes: looking for changed files failed")
            return outcome, await work.list_rows(store, root, chosen, fallback, turn)

        def listed(result: Any) -> None:
            outcome, (cps, cs, rows) = result
            if outcome is not None:
                self.hooks.scanned(outcome)
            if gen != self._gen or not self.frame:
                return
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

        run_async(
            self.app.runtime,
            self.app.dispatcher,
            listing(),
            on_done=listed,
            on_error=self._failed("listing the changes"),
        )

    def push(self) -> None:
        if not self.frame:
            return
        from untitled3000.core.review.guide import tour_wire

        src = self.tour_source()
        if src is not None and src.id != self._tour_guide:
            self._tour_guide, self.tour_index = src.id, None
        self.model.tour = tour_wire(src.guide, self.tour_index) if src is not None else None
        self.model.warn_lines, self.model.warn_files = self.turn_limits()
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
            if getattr(tab.controller.source, "kind", "") == "agent":
                tab.controller.refresh(keep=True)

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
        for tab in diffview.tabs(frame):
            other: Any = tab.controller.source
            if other.key == source.key and isinstance(other, AgentDiff):
                other.sync_buffer()
        reveal = (reveal_side, reveal_line) if reveal_line else None
        diffview.open_source(frame, source, None, reveal=reveal)

    async def _ask_async(self, question: str) -> bool:
        """A yes / no question from the runtime (the diff source), answered on the GUI."""
        import asyncio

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
        on_disk: list[work.Planned] = []
        for p in planned:
            path = p.target.change.path
            if p.plan.action == "none":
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
            self._reverted(written, deleted, skipped, failures, in_tabs)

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
    ) -> None:
        self.model.busy = ""
        if not self.frame:
            return
        self.model.set_turn_stats(None, None)
        for path, why in failures.items():
            self.model.failures[path_key(path)] = why
        log.info(
            "agent changes: revert: %d reverted (%d in open tabs), %d deleted, %d skipped, "
            "%d not reverted%s",
            written,
            in_tabs,
            deleted,
            skipped,
            len(failures),
            "".join(f"; {path}: {why}" for path, why in failures.items()),
        )
        self.frame.set_status_message(
            ar.revert_status(written, deleted, skipped, failures, in_tabs=in_tabs), 8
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
        """After a listing: the counter has the numbers of the turn it is about, or they are
        counted (off the GUI thread); a ``review.show_last_turn`` waiting for turns answers."""
        if self._want_turn:
            self._want_turn = False
            if not self.model.turns:
                self.frame.set_status_message(at.NO_TURN)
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
        known = self.model.stats_for if self.model.stats_current() else None
        self._count_gen += 1
        gen = self._count_gen
        store, fallback = self.store, self.fallback()

        async def job() -> tuple[at.Turn | None, at.TurnStats | None]:
            turn = at.pick(at.pair_turns(await store.checkpoints(root)), which)
            if turn is not None and known == (turn.start.id, turn.end.id):
                return turn, None  # counted already
            return await work.turn_stats(store, root, which, fallback)

        def done(result: tuple[at.Turn | None, at.TurnStats | None]) -> None:
            turn, stats = result
            if gen != self._count_gen or not self.frame or turn is None:
                return
            if stats is not None:
                self.model.set_turn_stats(turn, stats)
                if which == "last":
                    self._warn(turn, stats)
            self.push()

        run_async(
            self.app.runtime,
            self.app.dispatcher,
            job(),
            on_done=done,
            on_error=self._failed("counting the turn"),
        )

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
