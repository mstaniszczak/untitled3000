"""Typing prompts into Claude Code (docs/dev/terminal.md): the :class:`PromptSink` logic of
the terminal manager.

* :meth:`PromptQueue.send_when_idle` types a prompt at once when Claude Code is idle at its
  prompt, else queues it (at most **one** per terminal; a new one replaces it; it expires)
  or refuses; listeners of :meth:`PromptQueue.on_prompt_event` see what happens to it;
* :meth:`PromptQueue.type_prompt` is the typing itself: clear keys, one bracketed paste,
  Enter as its own keystroke, the before-prompt gate (``TerminalManager.before_prompt``);
* the end of a turn (:meth:`PromptQueue.on_turn_end`): a heuristic,
  ``services/terminal/prompt.TurnWatch``.

:class:`~untitled3000.ui.terminal.manager.TerminalManager` keeps the public methods and
delegates here; the state of one terminal (``waiting``, ``gating``, ``turn``) stays on its
:class:`~untitled3000.ui.terminal.model.Terminal`.

GUI thread only.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from untitled3000.core.async_bridge import Cancellable
from untitled3000.core.claude_target import (
    ClaudeTarget,
    InputMode,
    PromptEvent,
    PromptEventKind,
    SendResult,
    WaitingPrompt,
)
from untitled3000.core.disposable import Disposable
from untitled3000.ui.terminal.model import Terminal, Waiting

if TYPE_CHECKING:
    from untitled3000.ui.terminal.manager import TerminalManager

log = logging.getLogger(__name__)

PUMP_INTERVAL = 0.25  # s between checks while prompts are queued


class PromptQueue:
    """The waiting prompts and turn watchers of the terminals of manager ``m``."""

    def __init__(self, manager: TerminalManager) -> None:
        self.m = manager
        self._pump_timer: Cancellable | None = None
        self._last_report_request: dict[str, float] = {}
        self._prompt_listeners: list[Callable[[PromptEvent], None]] = []
        self._turn_listeners: list[Callable[[str, Path | None], None]] = []
        self._turn_timer: Cancellable | None = None

    def shutdown(self) -> None:
        """The window closes: stop the timers."""
        if self._pump_timer is not None:
            self._pump_timer.cancel()
        if self._turn_timer is not None:
            self._turn_timer.cancel()
            self._turn_timer = None

    def send_when_idle(
        self,
        target: ClaudeTarget,
        text: str,
        *,
        queue: bool = True,
        if_input: InputMode = "refuse",
    ) -> SendResult:
        """Type ``text`` into the Claude Code terminal of ``target`` as one bracketed paste
        (a trailing line break = press Enter after it) when it is idle at its prompt with an
        empty input. While it is busy the prompt waits (``queue``; one per terminal, a new
        one replaces it, it expires); a non-empty input answers ``input`` (``if_input``
        ``replace`` clears it first, ``append`` adds to it); a dialog, "not logged in" or the
        user typing there refuse it (services/terminal/prompt.py)."""
        t = self.m.terminals.get(target.terminal_id)
        if t is None or not t.is_claude:
            return SendResult("refused", "no Claude Code terminal for this target")
        if not t.alive:
            return SendResult("refused", "Claude Code is not running any more")
        if t.state != "running" or t.idle is None or t.process is None:
            if queue:
                return self.enqueue(t, text, if_input, "Claude Code is starting")
            return SendResult("refused", "Claude Code is starting")
        if t.gating:  # the last prompt waits for its checkpoint: this one after it
            if queue:
                return self.enqueue(t, text, if_input, "the editor is taking a checkpoint")
            return SendResult("refused", "the editor is taking a checkpoint")
        st = t.idle.state(self.m.clock())
        if st.kind == "idle":
            replaced = self.drop_waiting(t, "dropped", "a newer prompt was sent")
            self.type_prompt(t, text)
            return SendResult("sent", replaced=replaced)
        if st.kind == "input":
            if if_input == "refuse":
                return SendResult("input", st.reason, draft=st.draft)
            replaced = self.drop_waiting(t, "dropped", "a newer prompt was sent")
            self.type_prompt(t, text, if_input=if_input)
            return SendResult("sent", replaced=replaced)
        if st.kind in ("typing", "blocked") or not queue:
            return SendResult("refused", st.reason or "Claude Code is busy")
        self._request_report(t)
        return self.enqueue(t, text, if_input, st.reason)

    def enqueue(self, t: Terminal, text: str, if_input: InputMode, reason: str) -> SendResult:
        replaced = self.drop_waiting(t, "dropped", "a newer prompt replaced it")
        now = self.m.clock()
        timeout = max(1.0, float(self.m.setting("claude.queue_timeout_s", 300)))
        rep = t.idle.report if t.idle is not None else None
        draft = t.idle.find_prompt(rep) if t.idle is not None and rep is not None else None
        t.waiting = Waiting(WaitingPrompt(t.id, text, now, now + timeout), if_input, draft)
        self.emit(PromptEvent("queued", t.id, reason))
        self._schedule_pump()
        return SendResult("queued", reason, replaced=replaced)

    def waiting_prompts(self) -> list[WaitingPrompt]:
        """The prompts waiting for a busy Claude Code (at most one per terminal)."""
        return [t.waiting.prompt for t in self.m.terminals.values() if t.waiting is not None]

    def cancel_waiting(self, terminal_id: str | None = None) -> int:
        """Drop the waiting prompt of one terminal (``None``: of every terminal); how many."""
        n = 0
        for t in list(self.m.terminals.values()):
            if terminal_id is not None and t.id != terminal_id:
                continue
            if self.drop_waiting(t, "cancelled", "cancelled"):
                n += 1
        return n

    def on_prompt_event(self, listener: Callable[[PromptEvent], None]) -> Disposable:
        """``listener(PromptEvent)`` for every waiting prompt: queued, sent, expired,
        cancelled, dropped."""
        self._prompt_listeners.append(listener)

        def remove() -> None:
            if listener in self._prompt_listeners:
                self._prompt_listeners.remove(listener)

        return Disposable(remove)

    def emit(self, event: PromptEvent) -> None:
        for fn in list(self._prompt_listeners):
            try:
                fn(event)
            except Exception:
                log.exception("terminal: prompt listener failed")

    def drop_waiting(self, t: Terminal, kind: PromptEventKind, reason: str) -> bool:
        if t.waiting is None:
            return False
        t.waiting = None
        self.emit(PromptEvent(kind, t.id, reason))
        return True

    def type_prompt(self, t: Terminal, text: str, *, if_input: InputMode = "refuse") -> None:
        proc = t.process
        if proc is None:
            return
        from untitled3000.services.terminal.prompt import (
            CLEAR_INPUT,
            CLEAR_KEY_DELAY,
            CLEAR_VERIFY_MAX,
            SUBMIT_SETTLE,
            SUBMIT_SETTLE_MAX,
            paste_payload,
        )

        keys: list[str] = []
        if if_input == "replace":
            raw = self.m.setting("claude.clear_input_keys", list(CLEAR_INPUT))
            keys = [raw] if isinstance(raw, str) else [str(k) for k in raw if isinstance(k, str)]
        elif if_input == "append":
            text = " " + text.lstrip()
        data, submit = paste_payload(text, bracketed=t.modes.bracketed_paste)
        delay = float(self.m.setting("claude.submit_delay_ms", 150)) / 1000.0

        def alive() -> bool:
            return t.state == "running" and t.process is proc

        def busy() -> None:  # the next prompt waits until Claude Code settles
            if t.idle is not None:
                t.idle.typed(self.m.clock())

        def enter(waited: float = 0.0) -> None:
            if not alive():
                return
            # the paste has settled: Claude Code's echo of it has stopped
            quiet = time.monotonic() - t.echo_at
            if quiet < SUBMIT_SETTLE and waited < SUBMIT_SETTLE_MAX:
                self.m.dispatcher.call_later(0.05, lambda: enter(waited + 0.05))
                return
            proc.write("\r")  # Enter as its own keystroke: a paste with line breaks stays text
            busy()
            self.arm_turn(t)

        def paste() -> None:
            if not alive():
                return
            if data:
                proc.write(data)
            busy()
            if submit:
                self.m.dispatcher.call_later(delay, enter)

        def failed(reason: str) -> None:
            log.info("terminal %s: prompt not typed: %s", t.id, reason)
            self.emit(PromptEvent("failed", t.id, reason))

        def cleared(seq: int, waited: float = 0.0, asked: int = -1) -> None:
            """Paste only once a screen report taken after the clear keys shows the empty
            input (a dialog instead — Rewind — is closed again; text that stayed is never
            mixed with the prompt)."""
            if not alive():
                return
            idle = t.idle
            if idle is None:
                paste()
                return
            rep = idle.report
            settled = time.monotonic() - t.echo_at >= SUBMIT_SETTLE
            if idle.output_seq > seq and rep is not None and rep.seen >= idle.output_seq:
                found = idle.find_prompt(rep)
                if found == "":
                    paste()
                elif found is None:
                    proc.write("\x1b")  # close what the Escapes opened
                    failed("Claude Code showed a dialog instead of clearing its input")
                elif settled and waited >= CLEAR_KEY_DELAY:
                    failed("Claude Code's input could not be cleared")
                else:  # the redraw may still be on its way
                    self.m.dispatcher.call_later(0.05, lambda: cleared(seq, waited + 0.05, asked))
                return
            if waited >= CLEAR_VERIFY_MAX:
                failed("Claude Code did not show its cleared input")
                return
            if (
                idle.output_seq > seq
                and idle.output_seq > asked
                and settled
                and self.m.view is not None
            ):
                asked = idle.output_seq  # the page reports by itself, but later (quiet_ms)
                self.m.view.call("report", t.id)
            self.m.dispatcher.call_later(0.05, lambda: cleared(seq, waited + 0.05, asked))

        def press(i: int) -> None:
            if not alive():
                return
            if i >= len(keys):
                paste()
                return
            seq = t.idle.output_seq if t.idle is not None else 0  # output before this key
            proc.write(keys[i])
            busy()
            if i + 1 < len(keys):
                self.m.dispatcher.call_later(CLEAR_KEY_DELAY, lambda: press(i + 1))
            elif t.idle is not None:
                self.m.dispatcher.call_later(0.05, lambda: cleared(seq))
            else:
                self.m.dispatcher.call_later(CLEAR_KEY_DELAY, paste)

        busy()
        gate = self.m.before_prompt
        if gate is None:
            press(0)
            return
        t.gate_id += 1
        token = t.gate_id
        t.gating = True
        used = False
        opened = self.m.clock()

        def proceed() -> None:
            # one-shot, and only for this gate: a timer or a late answer of an older gate
            # must neither type its prompt again nor release a newer gate
            nonlocal used
            if used:
                return
            used = True
            if t.gate_id != token or not t.gating:
                return
            t.gating = False
            idle = t.idle
            if alive() and idle is not None and idle.last_input > opened and if_input != "append":
                # the user typed into Claude Code while the gate was open: the input was
                # checked before it, so never paste into (refuse) or wipe (replace) that text
                failed("you typed in Claude Code while the prompt waited for its checkpoint")
            elif alive():
                busy()
                press(0)
            if t.waiting is not None:
                self._schedule_pump()

        try:
            gate(t.id, t.root, text, proceed)
        except Exception:
            log.exception("terminal %s: the before-prompt gate failed", t.id)
            proceed()

    # -- the end of a turn (a heuristic: services/terminal/prompt.TurnWatch) -----------------
    def on_turn_end(self, listener: Callable[[str, Path | None], None]) -> Disposable:
        """``listener(terminal_id, root)`` when Claude Code looks idle again after a prompt
        the editor submitted (:class:`~untitled3000.services.terminal.prompt.TurnWatch`)."""
        self._turn_listeners.append(listener)

        def remove() -> None:
            if listener in self._turn_listeners:
                self._turn_listeners.remove(listener)

        return Disposable(remove)

    def turn_pending(self, root: Path | None) -> bool:
        """A prompt the editor sent to a Claude Code of ``root`` is still being worked on
        (or waits to be typed)."""
        return any(
            t.alive and (t.turn is not None or t.gating or t.waiting is not None)
            for t in self.m.of_project(root)
        )

    def arm_turn(self, t: Terminal) -> None:
        if t.idle is None or not self._turn_listeners:
            return
        from untitled3000.services.terminal.prompt import TurnWatch

        t.turn = TurnWatch(t.idle.output_seq, self.m.clock())
        if self._turn_timer is None and not self.m.closed:
            self._turn_timer = self.m.dispatcher.call_later(PUMP_INTERVAL, self._turn_tick)

    def _turn_tick(self) -> None:
        self._turn_timer = None
        if self.m.closed:
            return
        now = self.m.clock()
        armed = False
        for t in list(self.m.terminals.values()):
            w = t.turn
            if w is None:
                continue
            if not t.alive or t.idle is None:
                t.turn = None
                continue
            st = t.idle.state(now)
            if w.finished(st.kind, t.idle.output_seq, now):
                t.turn = None
                for fn in list(self._turn_listeners):
                    try:
                        fn(t.id, t.root)
                    except Exception:
                        log.exception("terminal: turn listener failed")
                continue
            if st.reason == "waiting for the terminal screen":
                self._request_report(t)
            armed = True
        if armed:
            self._turn_timer = self.m.dispatcher.call_later(PUMP_INTERVAL, self._turn_tick)

    def _schedule_pump(self) -> None:
        if self._pump_timer is None and not self.m.closed:
            self._pump_timer = self.m.dispatcher.call_later(PUMP_INTERVAL, self._pump_tick)

    def _pump_tick(self) -> None:
        self._pump_timer = None
        self.pump()

    def pump(self) -> None:
        if self.m.closed:
            return
        waiting = False
        now = self.m.clock()
        for t in list(self.m.terminals.values()):
            w = t.waiting
            if w is None:
                continue
            if not t.alive:
                self.drop_waiting(t, "dropped", "Claude Code ended")
                continue
            if now >= w.prompt.expires_at:
                self.drop_waiting(t, "expired", "Claude Code stayed busy too long")
                continue
            if t.state != "running" or t.idle is None or t.gating:
                waiting = True
                continue
            st = t.idle.state(now)
            takes_input = w.if_input == "append" or (
                w.if_input == "replace" and w.draft is not None and st.draft == w.draft
            )
            if st.kind == "idle" or (st.kind == "input" and takes_input):
                t.waiting = None
                self.type_prompt(t, w.prompt.text, if_input=w.if_input)
                self.emit(PromptEvent("sent", t.id))
                continue
            if st.kind == "input":
                # the user typed into Claude Code meanwhile (``replace`` only replaces the
                # text that was there when the prompt was queued): never mix our prompt
                # into it, never wipe it out
                self.drop_waiting(t, "dropped", "Claude Code's input is not empty")
                continue
            if st.reason == "waiting for the terminal screen":
                self._request_report(t)
            waiting = True  # busy, a dialog, the user typing: keep waiting (it expires)
        if waiting:
            self._schedule_pump()

    def _request_report(self, t: Terminal) -> None:
        now = self.m.clock()
        if self.m.view is None or now - self._last_report_request.get(t.id, -1e9) < 0.5:
            return
        if t.idle is not None and now - t.idle.last_output < t.idle.quiet:
            return  # the page reports by itself once the output settles
        self._last_report_request[t.id] = now
        self.m.view.call("report", t.id)
