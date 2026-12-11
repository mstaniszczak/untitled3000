"""The Claude Code hooks of the agent changes review (``docs/dev/agent-changes.md``).

Each hook is a few lines handing a fact to the store (``app.agent_changes``, created on
first use); none blocks the GUI thread (store calls run on the ``AsyncRuntime``, results
come back through the Dispatcher):

* **prompt** — ``TerminalManager.before_prompt``: right before the editor types a prompt
  into Claude Code (sent at once or later from the queue) a ``prompt`` checkpoint is taken
  and awaited; the prompt is typed after it (or after :data:`GATE_TIMEOUT_S`, or a failure:
  a prompt is never lost because of the review);
* **openDiff** — ``ClaudeBridgeService.open_diff_listeners``: the file's bytes when Claude
  Code proposes a change, before it can write it → ``record_pre_image(..., "source")``;
* **watcher** — a subscriber of the project index's tree events (the one tree watch of the
  project, already filtered by the index's ignore rules: ``exclude`` + ``.gitignore``):
  file changes while a Claude Code session of this project is connected and the project
  has a checkpoint → ``note_changed``; a ``Rescan`` only refreshes the pane;
* **turn end** — ``TerminalManager.on_turn_end`` (a heuristic, ``TurnWatch``): Claude Code
  looks idle again after a prompt the editor submitted → a ``turn_end`` checkpoint;
* **Claude Code hooks** — ``ClaudeBridgeService.on_hook`` (``core/claude_hooks.py``, HTTP
  hooks of the ``claude`` the editor started): ``UserPromptSubmit`` — also a prompt typed
  straight into Claude Code — → a ``prompt`` checkpoint before Claude Code works on it (its
  answer waits for the checkpoint); ``Stop`` → the turn end; ``PreToolUse`` / ``PostToolUse``
  of the file-writing tools → the file's content before the write is kept
  (``capture_before_write``: exact, whatever git or the ignore rules say — also for a
  subagent's call) and the file is noted and the pane refreshed. The prompt the editor's gate
  already took a checkpoint for is not taken twice (the gate's marks per terminal, matched
  by :func:`~untitled3000.core.agent_review.prompt_key` within :data:`GATE_MATCH_S`; no
  match → a checkpoint). Once a terminal's ``claude`` sent a hook event its ``Stop`` is the
  turn end; the heuristic's end is then dropped after a Stop and otherwise deferred
  :data:`STOP_GRACE_S` s (a hook event cancels it). The state of a terminal is dropped when
  its Claude Code session disconnects, its target is removed (process ended, terminal
  closed) or ``agent_changes.cli_hooks`` is turned off.

A project whose tree is not watched (WSL, a share, ``files.watch.force_polling``, a failed
native watch: no tree events) is **scanned** instead (:meth:`AgentHooks.unwatched_scan`,
``services/agent_changes/scan.py``): before the turn-end checkpoint and the prompt hook's
checkpoint (scan and checkpoint are one unit in the project's checkpoint order:
``work.checkpoint_after_scan``) and when the pane lists the changes; the files modified
since the newest checkpoint are noted under the watcher's rule (``should_note``, the
index's ignore rule, the store's exclusions).

``agent_changes.enabled`` false turns all of them off (``agent_changes.cli_hooks`` false:
the Claude Code hooks only).
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import time
from collections import deque
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from untitled3000.core.agent_changes import MAX_FILES
from untitled3000.core.agent_review import (
    TOOL_WAIT_S,
    prompt_key,
    prompt_label,
    should_note,
    tree_note_paths,
)
from untitled3000.core.agent_scan import needs_scan
from untitled3000.core.async_bridge import run_async
from untitled3000.core.claude_hooks import HELD
from untitled3000.core.paths import path_key
from untitled3000.core.watch import Rescan
from untitled3000.ui.agent_changes import work

if TYPE_CHECKING:
    from untitled3000.core.agent_changes import Checkpoint, Origin
    from untitled3000.core.claude_hooks import HookEvent
    from untitled3000.core.watch import TreeEvent
    from untitled3000.services.agent_changes.scan import ScanResult
    from untitled3000.ui.main_frame import MainFrame

log = logging.getLogger(__name__)

ENABLED_SETTING = "agent_changes.enabled"
CLI_HOOKS_SETTING = "agent_changes.cli_hooks"
#: seconds a prompt waits for its checkpoint at most (then it is typed anyway)
GATE_TIMEOUT_S = 20.0
#: tree events of one burst above which the filtering runs off the GUI thread
BIG_BURST = 500
#: seconds a gated prompt's mark waits for its ``UserPromptSubmit`` hook (marks are matched
#: by text, so the window can be generous: the scale of ``terminal.claude.queue_timeout_s``)
GATE_MATCH_S = 300.0
#: marks kept per terminal at most (the oldest go first)
GATE_MARKS_MAX = 8
#: seconds a heuristic turn end of a terminal with hooks waits for its ``Stop`` hook (or
#: its next prompt hook) before it counts — Stop may not fire after an Esc interrupt
STOP_GRACE_S = 10.0


class AgentHooks:
    """The hooks of one window. ``changed(root, new_checkpoint)`` asks the pane to refresh."""

    def __init__(self, frame: MainFrame, changed: Callable[[Path, bool], None]) -> None:
        self.frame = frame
        self.app = frame.app
        self.changed = changed
        self.known: dict[str, bool] = {}  # root key -> the project has a checkpoint
        self._asking: set[str] = set()
        self._indexes: dict[str, tuple[Any, Callable[[TreeEvent], None]]] = {}
        self._events: dict[str, list[TreeEvent]] = {}
        self._subs: list[Any] = []
        self._wanted: dict[str, Path] = {}  # root key -> root: projects whose index to watch
        self._terminal: Any = None
        self._bridge: Any = None
        self._turn_sub: Any = None
        self._settings_sub: Any = None
        self.attached = False  # the hooks are in place (agent_changes.enabled)
        self.closed = False
        #: checkpoints whose range a scan could not cover completely (the pane says so)
        self.scan_cut: set[str] = set()
        self.clock: Callable[[], float] = time.monotonic
        #: terminal id -> marks (prompt_key(text), when the gate opened) of the prompts the
        #: editor's gate took a checkpoint for: their prompt hooks take none
        self._gates: dict[str, deque[tuple[str, float]]] = {}
        #: terminal id -> root: its claude sends hook events (Stop ends its turns)
        self._hooked: dict[str, Path] = {}
        #: terminals with hooks whose turn runs (a prompt hook came, no Stop yet)
        self._turn_open: set[str] = set()
        #: terminal id -> the deferred heuristic turn end (cancelled by a hook event)
        self._deferred: dict[str, Any] = {}
        #: root key -> terminal ids with a connected Claude Code session last time
        self._served_before: dict[str, set[str]] = {}
        #: terminal id -> the session tag of its checkpoints (``Checkpoint.session``): one
        #: per ``claude`` process of the terminal, from its first prompt until it ends
        self._sessions: dict[str, str] = {}
        #: ``on_attention(terminal_id, why)``: that terminal's Claude Code wants the user
        #: (``"done"``: its turn ended; ``"waiting"``: a file tool was announced and did not
        #: finish — a permission question, probably) or works again (``""``). The review
        #: marks the terminal's *Console* tab while the list covers the console.
        self.on_attention: Callable[[str, str], None] | None = None
        #: terminal id -> the timer of an announced file tool that has not finished
        self._tool_wait: dict[str, Any] = {}
        self._targets_sub: Any = None

    # -- set-up -------------------------------------------------------------------------------
    def enabled(self) -> bool:
        return bool(self.app.settings.get(ENABLED_SETTING, True))

    def hook(self) -> None:
        """After every subsystem is installed (the terminal and the bridge are others).
        The hooks are attached only while ``agent_changes.enabled`` is true; off, the
        terminal, the bridge and the watcher run exactly as without the review."""
        ext = self.frame.ext
        if ext.has("terminal") and hasattr(ext.get("terminal"), "on_turn_end"):
            self._terminal = ext.get("terminal")
        if ext.has("claude_bridge") and hasattr(ext.get("claude_bridge"), "open_diff_listeners"):
            self._bridge = ext.get("claude_bridge")
        self._settings_sub = self.app.settings.subscribe(self._settings_changed)
        # the project index is created after the workspace is shown (and again after it was
        # pruned); a Claude Code session may connect to a project not watched yet
        listeners = getattr(self.app, "index_listeners", None)
        if listeners is not None:
            listeners.append(self._index_created)
        if self._bridge is not None and hasattr(self._bridge, "client_listeners"):
            self._bridge.client_listeners.append(self._client_changed)
        registry = getattr(self._terminal, "targets", None)
        if registry is not None and hasattr(registry, "on_change"):
            self._targets_sub = registry.on_change(self._target_changed)
        self.sync_enabled()

    def _index_created(self, root: Path, _index: Any) -> None:
        if path_key(root) in self._wanted:
            self.watch(root)

    def _client_changed(self, root: Path) -> None:
        if self.connected(root):
            self.watch(root)
        # a terminal whose Claude Code session left: the next claude there may come without
        # working hooks (an untrusted folder, an old version) — the heuristic is back. Only
        # the terminals that were connected and are no longer: another one connecting (or a
        # claude whose hooks came before its connection) changes nothing.
        key = path_key(root)
        now = self._served(root)
        if now is None:  # the bridge cannot say per terminal
            if not self.connected(root):
                self._forget_hooks([t for t, r in self._hooked.items() if path_key(r) == key])
            return
        self._forget_hooks(self._served_before.get(key, set()) - now)
        self._served_before[key] = now

    def _served(self, root: Path) -> set[str] | None:
        """Terminal ids of ``root`` with a connected Claude Code session (None = unknown)."""
        b = self._bridge.bridge_of(root) if self._bridge is not None else None
        if b is None:
            return set()
        clients, endpoints = getattr(b, "clients", None), getattr(b, "endpoints", None)
        if clients is None or endpoints is None:
            return None
        if not b.connected:
            return set()
        return {tid for c in clients() if (ep := endpoints.get(c.endpoint)) for tid in ep.targets}

    def _target_changed(self, old: Any, new: Any) -> None:
        """The terminal's Claude Code target registry: a target removed = its process
        ended or the terminal closed (also without ever connecting)."""
        if new is None and old is not None:
            self._forget_hooks([old.terminal_id])
            self._sessions.pop(old.terminal_id, None)  # the next claude there: a new session

    def session_of(self, terminal_id: str) -> str:
        """The session tag of ``terminal_id``'s checkpoints: the same from the first prompt
        of its ``claude`` until that process ends (its target leaves the registry) — not
        Claude Code's own session id, which ``/clear`` replaces: the review is about the
        files, and a tag that changed mid-work would hide the earlier changes from the
        default list."""
        tag = self._sessions.get(terminal_id)
        if tag is None:
            safe = "".join(c for c in terminal_id if c.isalnum() or c in "._-")[:32] or "t"
            tag = self._sessions[terminal_id] = f"{safe}-{secrets.token_hex(4)}"
        return tag

    def _attention(self, terminal_id: str, why: str) -> None:
        if not why or why == "done":
            self._tool_done(terminal_id)
        if self.on_attention is not None:
            self.on_attention(terminal_id, why)

    def _tool_done(self, terminal_id: str) -> None:
        timer = self._tool_wait.pop(terminal_id, None)
        if timer is not None:
            timer.cancel()

    def _tool_announced(self, terminal_id: str) -> None:
        """A file tool's ``PreToolUse`` was answered: Claude Code writes now — unless it asks
        the user first. No ``PostToolUse`` within :data:`~core.agent_review.TOOL_WAIT_S`:
        say that the console waits."""
        self._tool_done(terminal_id)

        def waits() -> None:
            if self._tool_wait.pop(terminal_id, None) is not None and not self.closed:
                self._attention(terminal_id, "waiting")

        self._tool_wait[terminal_id] = self.app.dispatcher.call_later(TOOL_WAIT_S, waits)

    def _forget_hooks(self, terminal_ids: Iterable[str] | None = None) -> None:
        """Drop the hook state of ``terminal_ids`` (None: of every terminal)."""
        tids = (
            set(self._gates)
            | set(self._hooked)
            | self._turn_open
            | set(self._deferred)
            | set(self._tool_wait)
            if terminal_ids is None
            else set(terminal_ids)
        )
        for tid in tids:
            self._gates.pop(tid, None)
            self._hooked.pop(tid, None)
            self._turn_open.discard(tid)
            timer = self._deferred.pop(tid, None)
            if timer is not None:
                timer.cancel()
            self._tool_done(tid)
        if terminal_ids is None:
            self._served_before.clear()

    def cli_hooks_on(self) -> bool:
        return bool(self.app.settings.get(CLI_HOOKS_SETTING, True))

    def _settings_changed(self, keys: set[str]) -> None:
        def hit(name: str) -> bool:
            return name in keys or any(name.startswith(k + ".") for k in keys)

        if hit(ENABLED_SETTING):
            self.sync_enabled()
        if hit(CLI_HOOKS_SETTING) and not self.cli_hooks_on():
            self._forget_hooks()  # running claudes may still call: their events are ignored

    def sync_enabled(self) -> None:
        """Attach or detach the hooks to follow the setting."""
        on = self.enabled() and not self.closed
        if on == self.attached:
            return
        self.attached = on
        term, bridge = self._terminal, self._bridge
        if on:
            if term is not None:
                term.before_prompt = self.before_prompt
                self._turn_sub = term.on_turn_end(self.turn_ended)
            if bridge is not None:
                bridge.open_diff_listeners.append(self.open_diff)
                if hasattr(bridge, "on_hook"):
                    bridge.on_hook = self.hook_event
            for root in list(self._wanted.values()):
                self.watch(root)
            return
        if term is not None and term.before_prompt == self.before_prompt:
            term.before_prompt = None
        if self._turn_sub is not None:
            self._turn_sub.dispose()
            self._turn_sub = None
        if bridge is not None and self.open_diff in bridge.open_diff_listeners:
            bridge.open_diff_listeners.remove(self.open_diff)
        if bridge is not None and getattr(bridge, "on_hook", None) == self.hook_event:
            bridge.on_hook = None
        self._forget_hooks()
        for idx, fn in self._indexes.values():
            if fn in idx.listeners:
                idx.listeners.remove(fn)
        self._indexes.clear()
        self._events.clear()

    def close(self) -> None:
        self.closed = True
        self.sync_enabled()
        listeners = getattr(self.app, "index_listeners", None)
        if listeners is not None and self._index_created in listeners:
            listeners.remove(self._index_created)
        bridge = self._bridge
        if bridge is not None and self._client_changed in getattr(bridge, "client_listeners", []):
            bridge.client_listeners.remove(self._client_changed)
        if self._settings_sub is not None:
            self._settings_sub.dispose()
            self._settings_sub = None
        if self._targets_sub is not None:
            self._targets_sub.dispose()
            self._targets_sub = None
        for sub in self._subs:
            sub.dispose()
        self._subs.clear()

    # -- checkpoints ------------------------------------------------------------------------
    def new_checkpoint(
        self,
        root: Path,
        origin: Origin,
        label: str = "",
        then: Callable[[Checkpoint | None], None] | None = None,
        scan: work.Scan | None = None,
        session: str = "",
    ) -> None:
        """Take a checkpoint on the runtime; ``then(cp or None)`` on the GUI thread.
        ``scan`` (an unwatched project): look for changed files first and note them against
        the checkpoint that is the newest until then (:func:`work.checkpoint_after_scan`:
        scan and checkpoint are one unit in the project's checkpoint order — a checkpoint
        asked for meanwhile, e.g. the next prompt right after ``Stop``, comes after it).
        ``session``: the agent session it belongs to (:meth:`session_of`)."""
        svc = self.app.agent_changes

        def done(cp: Checkpoint) -> None:
            self.known[path_key(root)] = True
            try:  # before the agent gets its prompt: whatever happens, it must not hold it back
                from untitled3000.ui import review_assist

                review_assist.checkpoint_taken(self.app, cp, root)
            except Exception:
                log.exception("agent changes: the diagnostics of a checkpoint were not kept")
            if not self.closed:
                self.watch(root)
                self.changed(root, True)
            if then is not None:
                then(cp)

        def failed(exc: BaseException) -> None:
            log.warning("agent changes: no checkpoint for %s: %s", root, exc)
            if then is not None:
                then(None)

        if scan is None:
            run_async(
                self.app.runtime,
                self.app.dispatcher,
                svc.new_checkpoint(root, label=label, origin=origin, session=session),
                on_done=done,
                on_error=failed,
            )
            return

        def scanned(result: tuple[Checkpoint, work.ScanOutcome]) -> None:
            self.scanned(result[1])
            done(result[0])

        run_async(
            self.app.runtime,
            self.app.dispatcher,
            work.checkpoint_after_scan(
                svc, root, scan, label=label, origin=origin, session=session
            ),
            on_done=scanned,
            on_error=failed,
        )

    def before_prompt(
        self, _terminal_id: str, root: Path | None, text: str, proceed: Callable[[], None]
    ) -> None:
        """The prompt hook: a ``prompt`` checkpoint, awaited, then the prompt is typed."""
        if root is None or not self.enabled():
            proceed()
            return
        self._mark_gate(_terminal_id, text)  # its prompt hook is not a new prompt
        self._attention(_terminal_id, "")
        log.info("agent changes: the editor sends a prompt to %s: checkpoint first", _terminal_id)
        timer = self.app.dispatcher.call_later(GATE_TIMEOUT_S, proceed)

        def then(_cp: Checkpoint | None) -> None:
            timer.cancel()
            proceed()

        try:
            self.new_checkpoint(
                root, "prompt", prompt_label(text), then, session=self.session_of(_terminal_id)
            )
        except Exception:
            timer.cancel()  # the manager types the prompt itself
            raise

    def _mark_gate(self, terminal_id: str, text: str) -> None:
        marks = self._gates.setdefault(terminal_id, deque(maxlen=GATE_MARKS_MAX))
        marks.append((prompt_key(text), self.clock()))

    def _take_gate(self, terminal_id: str, prompt: str) -> bool:
        """The prompt hook's prompt is one the gate took a checkpoint for (by
        :func:`prompt_key`, within :data:`GATE_MATCH_S`): consume that mark."""
        marks = self._gates.get(terminal_id)
        if not marks:
            return False
        now, key = self.clock(), prompt_key(prompt)
        while marks and now - marks[0][1] > GATE_MATCH_S:
            marks.popleft()  # never matched: a slash command, a prompt that was not sent
        for i, (k, _at) in enumerate(marks):
            if k == key:
                del marks[i]
                return True
        return False

    def turn_ended(self, terminal_id: str, root: Path | None) -> None:
        """The turn-end hook (heuristic): a ``turn_end`` checkpoint — in a project whose
        tree is not watched after a scan for what the turn changed. For a terminal whose
        ``claude`` sends hook events: dropped when its Stop already ended the turn, else
        deferred :data:`STOP_GRACE_S` s — a Stop or a prompt hook meanwhile cancels it."""
        if root is None or not self.enabled() or self.closed:
            return
        session = self.session_of(terminal_id)
        if terminal_id not in self._hooked or not self.cli_hooks_on():
            log.info("agent changes: %s looks idle (no hooks): turn end", terminal_id)
            self._attention(terminal_id, "done")
            self.new_checkpoint(root, "turn_end", scan=self.unwatched_scan(root), session=session)
            return
        if terminal_id not in self._turn_open or terminal_id in self._deferred:
            log.debug("agent changes: turn end of %s came from its Stop hook", terminal_id)
            return

        def fire() -> None:
            if self._deferred.pop(terminal_id, None) is None:
                return
            if self.closed or not self.enabled() or terminal_id not in self._turn_open:
                return
            self._turn_open.discard(terminal_id)  # no Stop came (an interrupt?): end it here
            log.info("agent changes: %s looks idle and sent no Stop: turn end", terminal_id)
            self._attention(terminal_id, "done")
            self.new_checkpoint(root, "turn_end", scan=self.unwatched_scan(root), session=session)

        self._deferred[terminal_id] = self.app.dispatcher.call_later(STOP_GRACE_S, fire)

    def _cancel_deferred(self, terminal_id: str) -> None:
        timer = self._deferred.pop(terminal_id, None)
        if timer is not None:
            timer.cancel()

    def hook_event(
        self, terminal_id: str, root: Path, event: HookEvent, done: Callable[[], None]
    ) -> None:
        """A Claude Code hook of ``terminal_id``'s ``claude`` (``core/claude_hooks.py``):
        ``prompt`` → a ``prompt`` checkpoint (in an unwatched project after a scan), then
        ``done()`` — unless it is the prompt the editor's gate took one for; ``stop`` →
        ``done()`` at once, then the turn end; ``pre_tool`` → the content of the file about
        to be written is kept, then ``done()``; ``post_tool`` → ``done()`` at once, the file
        is noted and the pane refreshed."""
        if self.closed or not self.enabled() or not self.cli_hooks_on():
            done()
            return
        self._hooked[terminal_id] = root
        self._cancel_deferred(terminal_id)  # the hook decides this turn's end
        if event.kind in ("pre_tool", "post_tool"):
            self._tool_event(terminal_id, root, event, done)
            return
        session = self.session_of(terminal_id)
        if event.kind == "stop":
            done()
            self._turn_open.discard(terminal_id)
            self._attention(terminal_id, "done")
            log.info(
                "agent changes: Stop hook of %s: turn end%s",
                terminal_id,
                f" ({event.background} background tasks still run)" if event.background else "",
            )
            self.new_checkpoint(root, "turn_end", scan=self.unwatched_scan(root), session=session)
            return
        self._turn_open.add(terminal_id)
        self._attention(terminal_id, "")
        if self._take_gate(terminal_id, event.prompt):
            log.info(
                "agent changes: prompt hook of %s: the editor's own prompt (its checkpoint"
                " is taken)",
                terminal_id,
            )
            done()  # the editor's prompt: its checkpoint was taken by the gate
            return
        log.info("agent changes: prompt hook of %s: checkpoint first", terminal_id)
        try:
            self.new_checkpoint(
                root,
                "prompt",
                prompt_label(event.prompt),
                lambda _cp: done(),
                scan=self.unwatched_scan(root),
                session=session,
            )
        except Exception:
            done()
            raise

    def _tool_event(
        self, terminal_id: str, root: Path, event: HookEvent, done: Callable[[], None]
    ) -> None:
        """A file-writing tool of ``terminal_id``'s ``claude`` (or of a subagent of it):
        ``event.path`` is the file, an editor path inside the project. Before the call its
        content is kept as the file's content at the newest checkpoint and the file noted
        (:meth:`AgentChanges.capture_before_write`; ``done()`` once that is stored, so the
        write cannot come first); after it the file is noted and the pane refreshed. This
        is the exact source of "the agent changed this file": no git state, ignore rule,
        file event or scan is involved."""
        if not event.path:
            done()
            return
        path = Path(event.path)
        who = f"{terminal_id}, subagent {event.agent_id}" if event.agent_id else terminal_id
        store = self.app.agent_changes
        self._attention(terminal_id, "")  # it works (this also ends an older wait)
        if event.kind == "post_tool":
            done()
            log.info("agent changes: %s wrote %s (%s)", event.tool, path, who)
            store.note_changed(root, path)
            self.changed(root, False)
            return
        if not event.agent_id:
            self._turn_open.add(terminal_id)  # the main agent works: its turn is open
        log.info("agent changes: %s is about to write %s (%s)", event.tool, path, who)

        def answered() -> None:
            done()
            if not self.closed:
                self._tool_announced(terminal_id)

        def failed(exc: BaseException) -> None:
            log.warning("agent changes: content of %s before the write not kept: %s", path, exc)
            answered()

        try:
            run_async(
                self.app.runtime,
                self.app.dispatcher,
                store.capture_before_write(
                    root,
                    path,
                    # Claude Code writes once the listener answered: at the latest then
                    deadline=event.received + HELD["pre_tool"] if event.received else None,
                ),
                on_done=lambda _kept: answered(),
                on_error=failed,
            )
        except Exception:
            done()
            raise

    # -- projects without tree events --------------------------------------------------------
    def unwatched_scan(self, root: Path) -> work.Scan | None:
        """The scan for files modified since a time, for a project whose tree watch is set
        up but not native (WSL, a network share, ``force_polling``, a failed watch). None —
        nothing to scan: a watched project (its events are the source), a watch not set up
        yet, no index, the hooks off, or nothing would be noted (``should_note``: no Claude
        Code session of this project connected; the checkpoint is the scan's own start)."""
        if not self.attached or self.closed:
            return None
        idx = self.app.index_of(root)
        if idx is None or not needs_scan(
            watch_started=bool(getattr(idx, "watch_started", False)),
            tree_watched=bool(getattr(idx, "tree_watched", True)),
        ):
            return None
        if not should_note(
            enabled=self.enabled(), connected=self.connected(root), has_checkpoint=True
        ):
            return None
        store = self.app.agent_changes
        rules = getattr(idx, "rules", None)
        patterns = (*getattr(rules, "excludes", ()), *getattr(store, "history_exclude", ()))
        max_files = int(getattr(store, "max_files", MAX_FILES))
        ignored = idx.is_ignored

        async def scan(since_ms: int) -> ScanResult:
            from untitled3000.services.agent_changes.scan import modified_since

            return await modified_since(
                root, since_ms, ignored=ignored, patterns=patterns, max_files=max_files
            )

        return scan

    def scanned(self, outcome: work.ScanOutcome) -> None:
        """Remember whether the range of the scanned checkpoint was covered (GUI thread)."""
        if outcome.checkpoint_id is None:
            return
        if outcome.complete:
            self.scan_cut.discard(outcome.checkpoint_id)
        else:
            self.scan_cut.add(outcome.checkpoint_id)

    # -- openDiff ---------------------------------------------------------------------------
    def open_diff(self, root: Path, path: Path, data: bytes | None, as_of_ms: int) -> None:
        """The openDiff hook: the file's bytes before Claude Code's proposed change."""
        if not self.enabled():
            return
        run_async(
            self.app.runtime,
            self.app.dispatcher,
            self.app.agent_changes.record_pre_image(root, path, data, "source", as_of_ms=as_of_ms),
            on_error=lambda e: log.warning("agent changes: pre-image not recorded: %s", e),
        )

    # -- the watcher ------------------------------------------------------------------------
    def watch(self, root: Path) -> None:
        """Subscribe to the tree events of ``root``'s project index (once per index; only
        while the review is enabled — the project is remembered for later)."""
        key = path_key(root)
        self._wanted[key] = root
        if not self.attached:
            return
        idx = self.app.index_of(root)
        old = self._indexes.get(key)
        if idx is None or (old is not None and old[0] is idx):
            return
        if old is not None and old[1] in old[0].listeners:
            old[0].listeners.remove(old[1])

        def listener(ev: TreeEvent) -> None:
            if not self.connected(root):  # nothing will be noted: no work per event
                if isinstance(ev, Rescan):
                    self.changed(root, False)
                return
            queue = self._events.setdefault(key, [])
            queue.append(ev)
            if len(queue) == 1:
                self.app.dispatcher.post(lambda: self._drain(root, idx))

        idx.listeners.append(listener)
        self._indexes[key] = (idx, listener)

    def connected(self, root: Path) -> bool:
        bridge = self._bridge
        b = bridge.bridge_of(root) if bridge is not None else None
        return b is not None and bool(b.connected)

    def _drain(self, root: Path, idx: Any) -> None:
        key = path_key(root)
        events = self._events.pop(key, [])
        if self.closed or not events:
            return
        if not (self.enabled() and self.connected(root)):
            if any(isinstance(ev, Rescan) for ev in events):
                self.changed(root, False)
            return
        if len(events) > BIG_BURST:  # a checkout / install: filter off the GUI thread

            async def work() -> tuple[list[Path], bool]:
                return await asyncio.to_thread(tree_note_paths, events, idx.is_ignored)

            run_async(
                self.app.runtime,
                self.app.dispatcher,
                work(),
                on_done=lambda r: self._filtered(root, *r) if not self.closed else None,
                on_error=lambda e: log.warning("agent changes: filtering events failed: %s", e),
            )
            return
        self._filtered(root, *tree_note_paths(events, idx.is_ignored))

    def _filtered(self, root: Path, paths: list[Path], rescan: bool) -> None:
        key = path_key(root)
        enabled, connected = self.enabled(), self.connected(root)
        if paths and enabled and connected and key not in self.known:
            self._ask_known(root, paths)  # after a restart: does it have a checkpoint?
            paths = []
        known = self.known.get(key, False)
        if paths and should_note(enabled=enabled, connected=connected, has_checkpoint=known):
            self.app.agent_changes.note_changed(root, *paths)
            self.changed(root, False)
        if rescan:
            self.changed(root, False)

    def _ask_known(self, root: Path, paths: list[Path]) -> None:
        key = path_key(root)
        if key in self._asking:
            return
        self._asking.add(key)

        def done(cps: list[Checkpoint]) -> None:
            self._asking.discard(key)
            self.known[key] = self.known.get(key, False) or bool(cps)
            if self.known[key] and not self.closed and self.connected(root):
                self.app.agent_changes.note_changed(root, *paths)
                self.changed(root, False)

        def failed(_exc: BaseException) -> None:
            self._asking.discard(key)

        run_async(
            self.app.runtime,
            self.app.dispatcher,
            self.app.agent_changes.checkpoints(root),
            on_done=done,
            on_error=failed,
        )
