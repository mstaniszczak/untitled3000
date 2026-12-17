r"""The window's Claude Code bridge service (``frame.ext.get("claude_bridge")``).

* **Lifecycle** — listens to the window's ``TargetRegistry``: the first Claude Code target
  of a project starts that project's :class:`~untitled3000.services.claude_bridge.server.
  Bridge` (one per workspace, shared by its terminals), an endpoint per target environment
  (placement: ``services/claude_bridge/placement.py``); the target is completed with
  ``with_bridge`` (synchronously inside ``add`` when the placement is known — Windows /
  Linux / macOS, a WSL distribution probed before — else as soon as the WSL probe is
  done). The terminal spawns ``claude`` once ``registry.get(id).bridge`` is set. The last
  target of a project gone → its bridge stops (connections closed, lock files removed).
* **Tools** — answered from the editor by :class:`~untitled3000.ui.bridge.tools.EditorTools`
  and the diff tabs (:mod:`untitled3000.ui.bridge.diff`).
* **Notifications** — ``selection_changed`` for the project shown (polled every
  :data:`SELECTION_POLL` s while a client is connected, sent once it is stable), and
  :meth:`ClaudeBridgeService.at_mention` (queued until the target's ``claude`` connected).
* **Status** — a "Claude: connected / waiting" field (added on the first bridge).

Heavy modules (the server, websockets, the diff tab) are imported on first use only.
"""

from __future__ import annotations

import logging
import os
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from untitled3000.core.claude_target import ClaudeTarget, TargetRegistry
from untitled3000.core.paths import path_key

if TYPE_CHECKING:
    from untitled3000.core.claude_hooks import HookEvent
    from untitled3000.services.claude_bridge.placement import Placer
    from untitled3000.services.claude_bridge.server import (
        Bridge,
        ClientInfo,
        Endpoint,
        ToolCall,
        ToolReply,
    )
    from untitled3000.services.review.guides import StoredGuide
    from untitled3000.ui.bridge.diff import DiffController, DiffPage
    from untitled3000.ui.bridge.tools import EditorTools
    from untitled3000.ui.editor.view import EditorView
    from untitled3000.ui.main_frame import MainFrame

log = logging.getLogger(__name__)

CLI_HOOKS_SETTING = "agent_changes.cli_hooks"

STATUS_FIELD = "claude"
SELECTION_POLL = 0.15  # seconds between selection checks while a client is connected
MENTION_TTL = 60.0  # seconds a queued at-mention waits for its claude to connect
MAX_SELECTION_TEXT = 1_000_000  # characters of selected text sent with selection_changed

FIREWALL_HINT = """\
Claude Code in WSL ({distro}) cannot reach the bridge at {host}:{port}: the Windows firewall
drops the connection (WSL NAT networking). Fix one of these ways:
  - allow Untitled 3000 in the Windows firewall prompt (tick public networks too), or add an
    inbound rule for the program (docs: Claude Code → Projects inside WSL);
  - or switch WSL to mirrored networking (.wslconfig: [wsl2] networkingMode=mirrored, then
    wsl --shutdown).
Then run Claude: Restart Bridge."""

type MentionStatus = Literal["sent", "queued", "no_bridge"]


@dataclass
class _Mention:
    path: Path
    line_start: int | None
    line_end: int | None
    queued_at: float = field(default_factory=time.monotonic)


@dataclass(frozen=True, slots=True)
class HostSelection:
    """A selection in the editor (host paths; mapped per endpoint when sent)."""

    path: Path | None  # None: an untitled buffer (``name`` is its tab title)
    name: str
    text: str
    start: tuple[int, int]  # (line, UTF-16 character)
    end: tuple[int, int]


class ClaudeBridgeService:
    def __init__(self, frame: MainFrame, registry: TargetRegistry) -> None:
        self.frame = frame
        self.registry = registry
        self.bridges: dict[str, Bridge] = {}
        self.failures: dict[str, str] = {}  # terminal id → why its claude cannot connect
        self._placer: Placer | None = None
        self._tools: EditorTools | None = None
        self._diffs: DiffController | None = None
        self._status_field: Any = None
        self._timer: Any = None
        self._last_seen: tuple[Any, ...] | None = None
        self._last_sent: dict[str, tuple[Any, ...]] = {}  # bridge key → selection state sent
        self.latest: dict[str, HostSelection] = {}  # bridge key → last selection sent
        self._mentions: dict[tuple[str, str], list[_Mention]] = {}  # (bridge, endpoint)
        self._checked: set[tuple[str, str]] = set()  # endpoints checked from their distro
        self.blocked: dict[tuple[str, str], str] = {}  # (bridge, endpoint) → how to fix
        self._closed = False
        self._sub = registry.on_change(self._targets_changed)
        self._active_sub = registry.on_active_change(self._active_changed)
        #: ``review.enabled`` and ``review.agent_guide`` as of the last change, taken on the
        #: GUI thread: the endpoint's loop thread reads this, never the settings
        self._guide_on = self._read_guide_setting()
        self._settings_sub = frame.app.settings.subscribe(self._guide_setting_changed)
        self._waiting: dict[str, list[Callable[[], None]]] = {}  # terminal id → proceed()
        self._hooked = False
        #: ``fn(project_root, path, old_bytes, as_of_ms)`` when Claude Code proposes a change
        #: with ``openDiff``, before it is shown (so before Claude Code can write the file):
        #: the file's bytes then (None = it does not exist). GUI thread; the agent changes
        #: review records them as the file's pre-image.
        self.open_diff_listeners: list[Callable[[Path, Path, bytes | None, int], None]] = []
        #: ``fn(project_root)`` when a Claude Code client of that project connected or left
        self.client_listeners: list[Callable[[Path], None]] = []
        #: ``fn(project_root, stored_guide)`` when an agent's review guide was kept (GUI thread);
        #: ``None`` for a terminal's guides dropped
        self.guide_listeners: list[Callable[[Path, StoredGuide | None], None]] = []
        #: ``fn(terminal_id, project_root, event, done)``: a Claude Code hook event of a
        #: terminal's ``claude`` (``core/claude_hooks.py``); ``done()`` (once) answers it.
        #: Set by the agent changes review while it is enabled.
        self.on_hook: Callable[[str, Path, HookEvent, Callable[[], None]], None] | None = None
        # after every subsystem is installed: the terminal may come after us
        frame.app.dispatcher.post(self.hook_terminal)

    def hook_terminal(self) -> None:
        """Register :meth:`launch_hook` with the terminal (``frame.ext.get("terminal")``),
        so a Claude Code spawn waits until its target has a bridge (WSL: the detection)."""
        if self._hooked or self._closed or not self.frame or not self.frame.ext.has("terminal"):
            return
        add = getattr(self.frame.ext.get("terminal"), "add_launch_hook", None)
        if add is not None:
            add(self.launch_hook)
            self._hooked = True

    def launch_hook(self, target: ClaudeTarget, proceed: Callable[[], None]) -> None:
        """The terminal is about to spawn ``claude`` for ``target``: ``proceed()`` once
        the target has its bridge (``registry.update`` done) or cannot get one."""
        current = self.registry.get(target.terminal_id)
        if self._closed or current is None or current.bridge is not None:
            proceed()
            return
        if target.terminal_id in self.failures:
            proceed()
            return
        self._waiting.setdefault(target.terminal_id, []).append(proceed)

    def _release_waiting(self, terminal_id: str) -> None:
        for proceed in self._waiting.pop(terminal_id, []):
            try:
                proceed()
            except Exception:
                log.exception("terminal launch hook proceed() failed")

    # -- configuration ------------------------------------------------------------------
    @property
    def placer(self) -> Placer:
        """Where endpoints listen / announce themselves (replaceable: WSL detection)."""
        if self._placer is None:
            from untitled3000.services.claude_bridge.placement import DefaultPlacer

            self._placer = DefaultPlacer()
        return self._placer

    @placer.setter
    def placer(self, placer: Placer) -> None:
        self._placer = placer

    @property
    def tools(self) -> EditorTools:
        if self._tools is None:
            from untitled3000.ui.bridge.tools import EditorTools

            self._tools = EditorTools(self.frame, self)
        return self._tools

    @property
    def diffs(self) -> DiffController:
        if self._diffs is None:
            from untitled3000.ui.bridge.diff import DiffController

            self._diffs = DiffController(self.frame, self)
        return self._diffs

    # -- targets ------------------------------------------------------------------------
    def _targets_changed(self, old: ClaudeTarget | None, new: ClaudeTarget | None) -> None:
        if self._closed:
            return
        if new is None:
            if old is not None:
                self._target_removed(old)
            return
        if new.bridge is None and (old is None or old.bridge is None):
            self._place(new)

    def _place(self, target: ClaudeTarget) -> None:
        from untitled3000.services.claude_bridge.placement import PlacementError

        try:
            placement = self.placer.place_now(target)
        except PlacementError as e:
            self._placement_failed(target, e)
            return
        if placement is not None:
            self._attach(target, placement)
            return
        from untitled3000.core.async_bridge import run_async

        app = self.frame.app

        def placed(p: Any) -> None:
            current = self.registry.get(target.terminal_id)
            if self._closed or current is None or current.bridge is not None:
                return
            self._attach(current, p)

        run_async(
            app.runtime,
            app.dispatcher,
            self.placer.place(target),
            on_done=placed,
            on_error=lambda e: self._placement_failed(target, e),
        )

    def _placement_failed(self, target: ClaudeTarget, exc: BaseException) -> None:
        if self.registry.get(target.terminal_id) is None:
            return
        reason = str(exc) or type(exc).__name__
        self.failures[target.terminal_id] = reason
        log.warning("Claude Code bridge for %s: %s", target.project_root, reason)
        if self.frame:
            self.frame.set_status_message(f"Claude Code cannot reach the editor: {reason}", 10)
        self._update_status()
        self._release_waiting(target.terminal_id)  # claude starts without the bridge

    def _attach(self, target: ClaudeTarget, placement: Any) -> None:
        import dataclasses

        key = path_key(target.project_root)
        bridge = self.bridges.get(key)
        if bridge is None:
            bridge = self._new_bridge(target.project_root)
            self.bridges[key] = bridge
        # one endpoint (port + lock file) per Claude Code terminal: its connection then says
        # which terminal it is — selections and at-mentions go to the active one only
        placement = dataclasses.replace(placement, key=f"{placement.key}/{target.terminal_id}")
        try:
            ep = bridge.open_endpoint(
                placement, target, hooks=self.cli_hooks_wanted(), guide=self.guide_wanted()
            )
        except OSError as e:
            self._placement_failed(target, e)
            return
        self.failures.pop(target.terminal_id, None)
        new_endpoint = (key, ep.key) not in self._checked
        self.registry.update(target.with_bridge(bridge.bridge_endpoint(ep), ep.lock_path))
        self._ensure_status_field()
        self._update_status()
        self._release_waiting(target.terminal_id)
        if placement.check_from and new_endpoint:
            self._checked.add((key, ep.key))
            self._check_reachable(bridge, ep, placement.check_from)

    def _check_reachable(self, bridge: Bridge, ep: Endpoint, distro: str) -> None:
        """NAT-mode WSL: connect to the bound address from inside the distribution; a
        timeout means the Windows firewall drops the connections — tell the user how to
        allow the editor (never change the firewall or .wslconfig ourselves)."""
        from untitled3000.core.async_bridge import run_async
        from untitled3000.services.wsl_env import ENVIRONMENT

        host, port = ep.placement.bind_host, ep.port
        key = (self.bridge_key(bridge), ep.key)

        def done(result: str) -> None:
            if self._closed or not self.frame:
                return
            if result == "timeout":
                self.blocked[key] = FIREWALL_HINT.format(host=host, port=port, distro=distro)
                self.frame.set_status_message(
                    f"Claude Code in {distro} cannot reach the editor: the Windows firewall "
                    "blocks it — see Claude: Show Bridge Status",
                    30,
                )
            else:
                self.blocked.pop(key, None)
            self._update_status()

        run_async(
            self.frame.app.runtime,
            self.frame.app.dispatcher,
            ENVIRONMENT.probe_from_distro(distro, host, port),
            on_done=done,
        )

    def cli_hooks_wanted(self) -> bool:
        """New Claude Code terminals get the hooks of the agent changes review
        (``agent_changes.enabled`` and ``agent_changes.cli_hooks``)."""
        settings = self.frame.app.settings
        return bool(settings.get("agent_changes.enabled", True)) and bool(
            settings.get(CLI_HOOKS_SETTING, True)
        )

    def guide_wanted(self) -> bool:
        """New Claude Code terminals get the review guide's MCP server, and the endpoint
        answers (``review.enabled`` and ``review.agent_guide``)."""
        return self._guide_on

    def _read_guide_setting(self) -> bool:
        from untitled3000.ui.review_assist import agent_guide_wanted

        return agent_guide_wanted(self.frame.app.settings)

    def _guide_setting_changed(self, keys: set[str]) -> None:
        if any(k == "review" or k.startswith("review.") for k in keys):
            self._guide_on = self._read_guide_setting()

    def guide_received(self, bridge: Bridge, stored: StoredGuide) -> None:
        """BridgeHost: an agent's review guide was kept (GUI thread): the open diff tabs
        show its notes, the Agent changes pane its tour."""
        if self._closed or not self.frame:
            return
        from untitled3000.ui.review_assist import guide_changed

        guide_changed(self.frame.app)
        for fn in list(self.guide_listeners):
            try:
                fn(bridge.project_root, stored)
            except Exception:
                log.exception("a review guide listener failed")

    def _scope(self) -> str:
        from untitled3000.ui.review_assist import ask_scope

        return ask_scope(self.frame)

    def question_answered(self, bridge: Bridge, question: Any) -> None:
        """BridgeHost: the agent answered a question about a hunk (GUI thread): the open
        diff tabs show the answer."""
        if self._closed or not self.frame:
            return
        from untitled3000.ui.review_assist import ask_changed

        ask_changed(self.frame.app)

    def hook_event(
        self,
        bridge: Bridge,
        terminal_id: str,
        root: Path,
        event: HookEvent,
        done: Callable[[], None],
    ) -> None:
        """BridgeHost: a Claude Code hook event (GUI thread) → :attr:`on_hook`; ``done()``
        lets the listener answer the request."""
        handler = self.on_hook
        if self._closed or handler is None:
            done()
            return
        handler(terminal_id, root, event, done)

    def _new_bridge(
        self, root: Path, *, token: str | None = None, hooks_token: str | None = None
    ) -> Bridge:
        from untitled3000 import __version__
        from untitled3000.platform import pid_alive
        from untitled3000.services.claude_bridge.server import Bridge
        from untitled3000.ui.review_assist import ask_scope

        app = self.frame.app

        async def checkpoint_ids(project: Path) -> list[str]:
            # on the runtime's loop: never create the store here (a guide may name a turn
            # before anything used the review: then there is no checkpoint to match)
            store = app.agent_changes_if_used
            return [cp.id for cp in await store.checkpoints(project)] if store else []

        return Bridge(
            app.runtime,
            app.dispatcher,
            self,
            project_root=root,
            editor_pid=os.getpid(),
            server_version=__version__,
            token=token,
            hooks_token=hooks_token,
            alive=pid_alive,
            guides=app.review_guides,
            guide_turns=checkpoint_ids,
            guide_enabled=self.guide_wanted,
            questions=app.review_questions,
            question_scope=ask_scope(self.frame),
            threads=app.review_threads,
        )

    def thread_replied(self, bridge: Bridge, thread: Any) -> None:
        """BridgeHost: the agent replied in a review thread (GUI thread): the open diff tabs
        show the reply."""
        if self._closed or not self.frame:
            return
        from untitled3000.ui.review_assist import threads_changed

        threads_changed(self.frame.app)

    def _target_removed(self, target: ClaudeTarget) -> None:
        self.frame.app.review_threads.drop_terminal(
            target.terminal_id, target.project_root, scope=self._scope()
        )
        if self.frame.app.review_questions.drop_terminal(
            target.terminal_id, target.project_root, scope=self._scope()
        ):
            from untitled3000.ui.review_assist import ask_changed

            ask_changed(self.frame.app)
        if self.frame.app.review_guides.drop_terminal(
            target.terminal_id, target.project_root, scope=self._scope()
        ):
            from untitled3000.ui.review_assist import guide_changed

            guide_changed(self.frame.app)
            for fn in list(self.guide_listeners):
                fn(target.project_root, None)
        self.failures.pop(target.terminal_id, None)
        self._release_waiting(target.terminal_id)
        key = path_key(target.project_root)
        bridge = self.bridges.get(key)
        if bridge is None:
            return
        for ep_key in bridge.release(target.terminal_id):
            self._mentions.pop((key, ep_key), None)
            self._checked.discard((key, ep_key))
            self.blocked.pop((key, ep_key), None)
        if not bridge.endpoints:
            self.bridges.pop(key, None)
            bridge.stop()
            self.latest.pop(key, None)
            self._last_sent.pop(key, None)
            if self._diffs is not None:
                self._diffs.bridge_stopped(bridge)
        self._update_status()
        self._sync_timer()

    # -- BridgeHost (GUI thread) --------------------------------------------------------
    def call_tool(self, bridge: Bridge, call: ToolCall, reply: ToolReply) -> None:
        if self._closed or not self.frame:
            from untitled3000.services.claude_bridge.protocol import ToolError

            reply(ToolError("the editor window is closing"))
            return
        self.tools.dispatch(bridge, call, reply)

    def clients_changed(self, bridge: Bridge) -> None:
        self._flush_mentions(bridge)
        self._update_status()
        self._sync_timer()
        for fn in list(self.client_listeners):
            try:
                fn(bridge.project_root)
            except Exception:
                log.exception("client listener failed")

    def client_gone(self, bridge: Bridge, client: ClientInfo) -> None:
        if self._diffs is not None:
            self._diffs.client_gone(bridge, client)

    # -- queries ------------------------------------------------------------------------
    def bridge_of(self, root: Path | None) -> Bridge | None:
        return self.bridges.get(path_key(root)) if root is not None else None

    def current_bridge(self) -> Bridge | None:
        return self.bridge_of(self.frame.project_root)

    def bridge_key(self, bridge: Bridge) -> str:
        return path_key(bridge.project_root)

    def is_shown(self, bridge: Bridge) -> bool:
        return self.current_bridge() is bridge

    def connected_here(self) -> bool:
        bridge = self.current_bridge()
        return bridge is not None and bridge.connected

    def active_diff(self) -> DiffPage | None:
        if self._diffs is None:
            return None
        return self._diffs.active_page()

    # -- at-mentions --------------------------------------------------------------------
    def at_mention(
        self,
        target: ClaudeTarget,
        path: str | os.PathLike[str],
        line_start: int | None = None,
        line_end: int | None = None,
    ) -> MentionStatus:
        """Add ``path`` (0-based lines ``line_start``..``line_end``, the last one included;
        none = the whole file) to the context of ``target``'s Claude Code — shown as
        ``@path#L…`` in its prompt; the user still sends the prompt. ``queued`` until that
        ``claude`` has connected (dropped after :data:`MENTION_TTL` s); ``no_bridge`` when
        the target has no bridge (not a Claude Code target, or it cannot reach us)."""
        bridge = self.bridge_of(target.project_root)
        current = self.registry.get(target.terminal_id) or target
        if bridge is None or current.bridge is None:
            return "no_bridge"
        ep = next((e for e in bridge.endpoints.values() if target.terminal_id in e.targets), None)
        if ep is None:
            return "no_bridge"
        m = _Mention(Path(path), line_start, line_end)
        if any(c.endpoint == ep.key and c.initialized for c in bridge.clients()):
            self._send_mentions(bridge, ep, [m])
            return "sent"
        self._mentions.setdefault((self.bridge_key(bridge), ep.key), []).append(m)
        return "queued"

    def _flush_mentions(self, bridge: Bridge) -> None:
        key = self.bridge_key(bridge)
        now = time.monotonic()
        for ep in bridge.endpoints.values():
            queued = self._mentions.get((key, ep.key))
            if not queued:
                continue
            if not any(c.endpoint == ep.key and c.initialized for c in bridge.clients()):
                continue
            del self._mentions[(key, ep.key)]
            fresh = [m for m in queued if now - m.queued_at <= MENTION_TTL]
            self._send_mentions(bridge, ep, fresh)

    def _send_mentions(self, bridge: Bridge, ep: Endpoint, mentions: list[_Mention]) -> None:
        from untitled3000.core.paths import PathNotMappable
        from untitled3000.services.claude_bridge import protocol as P

        def build(e: Endpoint, m: _Mention) -> str | None:
            if e is not ep:
                return None
            try:
                return P.at_mentioned(e.mapper.to_target(m.path), m.line_start, m.line_end)
            except PathNotMappable:
                return None

        for m in mentions:
            bridge.broadcast(lambda e, m=m: build(e, m))

    # -- selection tracking -------------------------------------------------------------
    def _sync_timer(self) -> None:
        want = not self._closed and any(b.connected for b in self.bridges.values())
        if want and self._timer is None:
            import wx

            self._timer = wx.Timer()
            self._timer.Bind(wx.EVT_TIMER, lambda e: self.poll_selection())
            self._timer.Start(int(SELECTION_POLL * 1000))
        elif not want and self._timer is not None:
            self._timer.Stop()
            self._timer = None
            self._last_seen = None

    def current_selection(self, view: EditorView | None = None) -> HostSelection | None:
        """The active editor's selection (or caret) as Claude Code sees selections."""
        from untitled3000.core.positions import from_utf8

        view = view if view is not None else self.frame.active_view()
        if view is None:
            return None
        a, b = view.GetSelectionStart(), view.GetSelectionEnd()

        def lc(pos: int) -> tuple[int, int]:
            line = view.LineFromPosition(pos)
            start = view.PositionFromLine(line)
            text = view.GetTextRange(start, view.GetLineEndPosition(line))
            return line, from_utf8(text, pos - start, "utf-16")

        text = view.GetTextRange(a, b) if b > a else ""
        if len(text) > MAX_SELECTION_TEXT:
            text = text[:MAX_SELECTION_TEXT]
        return HostSelection(view.buffer.path, view.buffer.display_name, text, lc(a), lc(b))

    def poll_selection(self) -> None:
        """Timer tick: send ``selection_changed`` once the selection stopped changing."""
        frame = self.frame
        if self._closed or not frame:
            return
        bridge = self.current_bridge()
        if bridge is None or not bridge.connected:
            self._last_seen = None
            return
        view = frame.active_view()
        if view is None or view.buffer.path is None:
            return
        state = (
            view.buffer.id,
            view.buffer.path,
            view.GetSelectionStart(),
            view.GetSelectionEnd(),
            view.change_counter,
        )
        seen, self._last_seen = self._last_seen, state
        key = self.bridge_key(bridge)
        if state != seen or self._last_sent.get(key) == state:
            return  # still changing (wait for the next tick) or already sent
        sel = self.current_selection(view)
        if sel is None:
            return
        self._last_sent[key] = state
        self.send_selection(bridge, sel)

    def send_selection(self, bridge: Bridge, sel: HostSelection) -> None:
        from untitled3000.core.paths import PathNotMappable
        from untitled3000.services.claude_bridge import protocol as P

        self.latest[self.bridge_key(bridge)] = sel
        only = self.selection_receivers(bridge)

        def build(ep: Endpoint) -> str | None:
            if only is not None and not (ep.targets & only):
                return None
            try:
                payload = self.selection_payload(ep.mapper.to_target, sel)
            except PathNotMappable:
                return None
            return P.selection_changed(payload)

        bridge.broadcast(build)

    def selection_receivers(self, bridge: Bridge) -> set[str] | None:
        """The terminal ids whose Claude Code gets the editor's selection: the project's
        active target only (``None`` = every one: ``claude.broadcast_selection``)."""
        if bool(self.frame.app.settings.get("claude.broadcast_selection", False)):
            return None
        active = self.registry.active_for(bridge.project_root)
        return {active.terminal_id} if active is not None else set()

    def _active_changed(self, root: Path) -> None:
        """Another Claude Code became the project's active one: it gets the current
        selection at the next poll."""
        if self._closed:
            return
        self._last_sent.pop(path_key(root), None)

    @staticmethod
    def selection_payload(to_target: Callable[[Path], str], sel: HostSelection) -> dict[str, Any]:
        from untitled3000.services.claude_bridge import protocol as P

        path = to_target(sel.path) if sel.path is not None else sel.name
        return P.selection_payload(text=sel.text, file_path=path, start=sel.start, end=sel.end)

    # -- commands -----------------------------------------------------------------------
    def status_text(self) -> str:
        from untitled3000.ui.bridge.presence import claude_shown

        if not claude_shown(self.frame):
            return ""
        bridge = self.current_bridge()
        root = self.frame.project_root
        if bridge is None:
            if root is not None and any(
                path_key(t.project_root) == path_key(root) and t.terminal_id in self.failures
                for t in self.registry.all()
            ):
                return "Claude: unreachable"
            return ""
        clients = [c for c in bridge.clients() if c.initialized or c.name]
        if not clients:
            key = self.bridge_key(bridge)
            if any(k[0] == key for k in self.blocked):
                return "Claude: blocked"
            return "Claude: waiting"
        return "Claude: connected" if len(clients) == 1 else f"Claude: {len(clients)} connected"

    def _ensure_status_field(self) -> None:
        if self._status_field is not None or not self.frame:
            return
        from untitled3000.ui.extensions import StatusField

        self._status_field = self.frame.ext.add_status_field(
            StatusField(
                STATUS_FIELD,
                150,
                order=40,
                collapse_when_empty=True,
                menu=lambda: [
                    ("Bridge Status…", "claude.show_status"),
                    ("Restart Bridge", "claude.restart_bridge"),
                    ("Close All Diff Tabs", "claude.close_all_diffs"),
                ],
            )
        )

    def _update_status(self) -> None:
        if self._status_field is None or not self.frame or self._closed:
            return
        self.frame.ext.status.set(STATUS_FIELD, self.status_text())

    def update_status(self) -> None:
        """Refresh the status field (the window's Claude integration was shown / hidden)."""
        self._update_status()

    def workspace_shown(self) -> None:
        self._last_seen = None
        self._update_status()

    def status_report(self) -> str:
        """The text of ``claude.show_status``."""
        lines: list[str] = []
        if not self.bridges:
            lines.append("No Claude Code bridge is running in this window.")
            lines.append("It starts with the first Claude Code terminal of a project.")
        for bridge in self.bridges.values():
            lines.append(f"Project: {bridge.project_root}")
            for ep in bridge.endpoints.values():
                p = ep.placement
                lines.append(f"  {p.key}: listening on {p.bind_host}:{ep.port}")
                if p.connect_host != p.bind_host:
                    lines.append(f"    Claude Code connects to {p.connect_host}")
                lines.append(f"    lock file: {ep.lock_path}")
                from untitled3000.core.claude_target import config_dir_label

                for tid in sorted(ep.targets):
                    target = self.registry.get(tid)
                    if target is not None:
                        lines.append(
                            f"    terminal {tid}: Claude Code · {config_dir_label(target)}"
                        )
                clients = [c for c in bridge.clients() if c.endpoint == ep.key]
                if not clients:
                    lines.append("    no Claude Code connected (waiting)")
                for c in clients:
                    who = f"{c.name or 'client'} {c.version}".strip()
                    pid = f", pid {c.pid}" if c.pid is not None else ""
                    lines.append(f"    connected: {who}{pid}")
            lines.append("")
        for hint in self.blocked.values():
            lines.append(hint)
        for tid, reason in self.failures.items():
            lines.append(f"Terminal {tid}: Claude Code cannot reach the editor — {reason}")
        return "\n".join(lines).rstrip() + "\n"

    def show_status(self) -> None:
        import wx

        wx.MessageBox(
            self.status_report(), "Claude Code Bridge", wx.OK | wx.ICON_INFORMATION, self.frame
        )

    def restart_bridge(self) -> None:
        """Rebind the current project's endpoints on their ports (same token), rewrite the
        lock files; connected sessions are dropped and reconnect."""
        bridge = self.current_bridge()
        if bridge is None:
            self.frame.set_status_message("No Claude Code bridge runs for this project")
            return
        from untitled3000.core.async_bridge import run_async

        key = self.bridge_key(bridge)
        old = {
            k: (
                ep.placement,
                ep.port,
                set(ep.targets),
                ep.hooks.port if ep.hooks else None,
                ep.hooks_events,
                ep.guide,
            )
            for k, ep in bridge.endpoints.items()
        }
        app = self.frame.app

        def reopen(_: Any) -> None:
            if self._closed or self.bridges.get(key) is not bridge:
                return
            # the running claude processes keep their hook URL and token
            fresh = self._new_bridge(
                bridge.project_root, token=bridge.token, hooks_token=bridge.hooks_token
            )
            self.bridges[key] = fresh
            if self._diffs is not None:
                self._diffs.bridge_stopped(bridge)
            for placement, port, tids, hooks_port, events, guide in old.values():
                targets = [t for tid in tids if (t := self.registry.get(tid)) is not None]
                if not targets:
                    continue
                try:
                    ep = fresh.open_endpoint(
                        placement,
                        targets[0],
                        port=port,
                        hooks=hooks_port is not None and events,
                        hooks_port=hooks_port or 0,
                        guide=guide,
                    )
                except OSError as e:
                    self._placement_failed(targets[0], e)
                    continue
                for t in targets:
                    ep.targets.add(t.terminal_id)
                    self.registry.update(t.with_bridge(fresh.bridge_endpoint(ep), ep.lock_path))
                self.blocked.pop((key, ep.key), None)
                if placement.check_from:  # the user may have allowed the editor meanwhile
                    self._check_reachable(fresh, ep, placement.check_from)
            if not fresh.endpoints:
                self.bridges.pop(key, None)
            self._update_status()
            self.frame.set_status_message("Claude Code bridge restarted")

        async def stopped() -> None:
            import asyncio

            await asyncio.wrap_future(bridge.stop())

        run_async(app.runtime, app.dispatcher, stopped(), on_done=reopen, on_error=reopen)

    def accept_active_diff(self) -> None:
        page = self.active_diff()
        if page is not None:
            self.diffs.accept(page.session)

    def reject_active_diff(self) -> None:
        page = self.active_diff()
        if page is not None:
            self.diffs.reject(page.session)

    def close_all_diffs(self) -> None:
        if self._diffs is None:
            return
        n = self._diffs.close_all(None)
        self.frame.set_status_message(f"Closed {n} Claude Code diff tab{'s' if n != 1 else ''}")

    def apply_theme(self, theme: Any) -> None:
        if self._diffs is not None:
            self._diffs.apply_theme(theme)

    def close(self) -> None:
        """The window is closing: reject open diffs, stop every bridge."""
        if self._closed:
            return
        if self._diffs is not None:
            self._diffs.close_all(None, destroying=True)
        self._closed = True
        self._sub.dispose()
        self._active_sub.dispose()
        self._settings_sub.dispose()
        for tid in list(self._waiting):
            self._release_waiting(tid)
        if self._timer is not None:
            self._timer.Stop()
            self._timer = None
        for bridge in list(self.bridges.values()):
            bridge.stop()
        self.bridges.clear()
