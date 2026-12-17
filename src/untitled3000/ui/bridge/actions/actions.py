"""The Claude actions of one window (``frame.ext.get("claude_actions")``).

From the editor to the running Claude Code: work out the code at the caret
(:func:`~untitled3000.ui.bridge.actions.model.make_scope` over the window's document
symbols — LSP ``documentSymbol``, else our own outline), compose the prompt (a preset or
the prompt box), then — **one action, one prompt**:

1. the prompt starts with Claude Code's own file reference ``@path#L12-30``
   (:func:`~untitled3000.core.claude_target.mention_ref`, setting ``claude.reference``), so
   Claude Code attaches those lines exactly as for an at-mention, and ends with a line
   break: it is submitted;
2. ``PromptSink.send_when_idle(target, text)`` — the terminal types it into that Claude Code
   when it is idle at its prompt with an empty input; while it works the prompt waits (one
   per terminal, it expires, the status bar shows it — click to cancel); text already in
   Claude Code's input is replaced (``claude.confirm_replace_input``: the user is asked
   first — replace it, append to it, or cancel); the IDE context chip (``[⧉ In x.py]``) is
   not text;
3. the result in the status bar, the terminal brought to the front.

**Which Claude Code** (several in one project): the registry's active target — the Claude
Code terminal focused or used last. The first action in a project with several asks which
one (the active one first) and makes it active; the status bar then shows
"→ Claude Code in t2" (click: choose another).

The other subsystems are found by name through ``frame.ext`` and may be missing (the UI
then says what to do): ``claude_targets`` (a ``TargetRegistry``), ``terminal`` (a
``PromptSink``; optional ``reveal(terminal_id, focus=…)``, ``waiting_prompts()``,
``cancel_waiting(terminal_id)``, ``on_prompt_event(listener)``), ``claude_bridge``
(``at_mention``, for *Mention Selection* only). Everything runs on the GUI thread; finding
symbols may wait for the language server (callback, never blocking).
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

import wx

from untitled3000.core.claude_target import (
    ClaudeTarget,
    InputMode,
    PromptEvent,
    PromptSink,
    RefusingPromptSink,
    SendResult,
    TargetRegistry,
    mention_ref,
)
from untitled3000.core.paths import PathNotMappable, path_key
from untitled3000.core.textpos import Span
from untitled3000.ui.bridge.actions.model import (
    ActionScope,
    PromptHistory,
    PromptPreset,
    fill_template,
    find_preset,
    make_scope,
    parse_presets,
    relative_display,
    target_label,
)
from untitled3000.ui.bridge.actions.prompt_bar import PromptBar
from untitled3000.ui.bridge.presence import claude_shown
from untitled3000.ui.editor_menu import Entry

if TYPE_CHECKING:
    from untitled3000.core.disposable import Disposable
    from untitled3000.core.review.ask import HunkSpan, Question
    from untitled3000.core.review.threads import ThreadPrompt
    from untitled3000.core.symbols import Symbol
    from untitled3000.ui.editor.view import EditorView
    from untitled3000.ui.main_frame import MainFrame

log = logging.getLogger(__name__)

# names of the services other subsystems provide (frame.ext.provide)
TARGETS_SERVICE = "claude_targets"
TERMINAL_SERVICE = "terminal"
BRIDGE_SERVICE = "claude_bridge"
NEW_CLAUDE_COMMAND = "terminal.new_claude"
STATUS_FIELD = "claude_prompt"

NO_TARGET = "Start Claude Code in the terminal first"
DEFAULT_ASK = "About {target} in {path} (lines {lines}): "


class ClaudeActions:
    def __init__(self, frame: MainFrame) -> None:
        self.frame = frame
        self.history = PromptHistory()
        self.bar = PromptBar(frame.center, frame.app.theme, history=self.history)
        self.bar.Hide()
        sizer = frame.center.GetSizer()
        if sizer is not None:  # below the editor area and the find panel
            sizer.Add(self.bar, 0, wx.EXPAND)
        #: terminal id -> (the question of the last prompt of "ask the agent" sent there,
        #: whether it still waits for a busy Claude Code)
        self._tracked: dict[str, tuple[Question, bool]] = {}
        #: terminal id -> (the thread of the last thread prompt sent there, still waiting)
        self._tracked_threads: dict[str, tuple[str, bool]] = {}
        self.confirmed: set[str] = set()  # projects whose target was asked for once
        self._subs: list[Disposable] = []
        self._hooked_terminal = False
        self._hooked_registry = False

    # -- the other subsystems --------------------------------------------------------------
    def _service(self, name: str) -> Any:
        ext = self.frame.ext
        return ext.get(name) if ext.has(name) else None

    @property
    def registry(self) -> TargetRegistry | None:
        return self._service(TARGETS_SERVICE)

    @property
    def bridge(self) -> Any:
        return self._service(BRIDGE_SERVICE)

    def sink(self) -> PromptSink:
        term = self._service(TERMINAL_SERVICE)
        if term is not None and callable(getattr(term, "send_when_idle", None)):
            return term
        sink = getattr(term, "prompt_sink", None)
        if sink is not None:
            return sink
        return RefusingPromptSink("the terminal cannot send prompts to Claude Code")

    def targets(self) -> list[ClaudeTarget]:
        """The Claude Code processes of the current project, oldest first."""
        reg = self.registry
        return reg.for_project(self.frame.project_root) if reg is not None else []

    def available(self) -> bool:
        reg = self.registry
        return reg is not None and bool(reg.for_project(self.frame.project_root))

    def hook(self) -> None:
        """Follow the registry (targets, the active one) and the terminal's waiting prompts
        for the status field (after every subsystem is installed; called again when
        services appear later)."""
        reg = self.registry
        if reg is not None and not self._hooked_registry:
            self._hooked_registry = True
            self._subs.append(reg.on_change(lambda old, new: self.update_status()))
            self._subs.append(reg.on_active_change(lambda root: self.update_status()))
        term = self._service(TERMINAL_SERVICE)
        listen: Any = getattr(term, "on_prompt_event", None)
        if listen is not None and not self._hooked_terminal:
            self._hooked_terminal = True
            self._subs.append(listen(self._prompt_event))
        self.update_status()

    def close(self) -> None:
        for sub in self._subs:
            sub.dispose()
        self._subs.clear()

    # -- settings --------------------------------------------------------------------------
    def _setting(self, view: EditorView | None, key: str, default: Any) -> Any:
        if view is not None:
            return view.setting(key, default)
        return self.frame.app.settings.get(key, default)

    def presets(self, view: EditorView | None) -> list[PromptPreset]:
        return parse_presets(self._setting(view, "claude.prompt_presets", []))

    # -- scope -----------------------------------------------------------------------------
    def scope_of(self, view: EditorView, symbols: list[Symbol]) -> ActionScope:
        """The scope at the view's caret / main selection for these document symbols."""
        a, b = view.GetSelectionStart(), view.GetSelectionEnd()
        selection = Span(view.pos_of(a), view.pos_of(b)) if a != b else None

        def lines_text(first: int, last: int) -> str:
            start = view.PositionFromLine(first)
            end = view.GetLineEndPosition(last)
            return view.GetTextRange(start, end)

        return make_scope(
            path=view.buffer.path,
            project_root=self.frame.project_root,
            language=view.buffer.syntax,
            symbols=symbols,
            caret=view.pos_of(view.GetCurrentPos()),
            selection=selection,
            selected_text=view.GetSelectedText() if selection is not None else "",
            lines_text=lines_text,
        )

    def with_scope(self, view: EditorView, then: Callable[[ActionScope], None]) -> None:
        """``then(scope)`` once the document symbols are known (at once when cached)."""

        def got(v: EditorView, symbols: list[Symbol]) -> None:
            if v:  # not closed meanwhile
                then(self.scope_of(v, symbols))

        self.frame.symbols.request(view, got)

    # -- target ----------------------------------------------------------------------------
    def with_target(self, then: Callable[[ClaudeTarget], None]) -> None:
        """``then(target)`` with the project's Claude Code: the only one; with several the
        active one — asked for the first time (the active one listed first); without any,
        the hint how to start one."""
        targets = self.targets()
        reg = self.registry
        key = path_key(self.frame.project_root) if self.frame.project_root else ""
        if not targets or reg is None:
            self.hint_no_target()
            return
        if len(targets) == 1:
            self.confirmed.discard(key)
            then(targets[0])
            return
        active = reg.active_for(self.frame.project_root)
        if key in self.confirmed and active is not None:
            then(active)
            return
        self.choose_target(then, prompt="Send to which Claude Code?")

    def choose_target(
        self, then: Callable[[ClaudeTarget], None] | None = None, *, prompt: str = ""
    ) -> None:
        """Pick the project's active Claude Code from a list (the active one first)."""
        targets = self.targets()
        reg = self.registry
        if not targets or reg is None:
            self.hint_no_target()
            return
        from untitled3000.ui.palette import QuickItem

        active = reg.active_for(self.frame.project_root)
        ordered = sorted(reversed(targets), key=lambda t: t is not active)
        items = [
            QuickItem(
                target_label(t), hint=("active · " if t is active else "") + str(t.cwd), payload=t
            )
            for t in ordered
        ]
        root = self.frame.project_root

        def chosen(item: QuickItem) -> None:
            target: ClaudeTarget = item.payload
            if reg.get(target.terminal_id) is None:
                self.frame.show_error("That Claude Code is no longer running")
                return
            reg.set_active(target.terminal_id)
            if root is not None:
                self.confirmed.add(path_key(root))
            self.update_status()
            if then is not None:
                then(target)
            else:
                self.frame.set_status_message(f"Claude actions go to {target_label(target)}")

        self.frame.quick_panel().show(
            items, chosen, placeholder=prompt or "Which Claude Code gets the editor's context?"
        )

    def hint_no_target(self) -> None:
        frame = self.frame
        if NEW_CLAUDE_COMMAND in frame.app.registry:
            frame.set_status_action(
                f"{NO_TARGET} — click here to start it",
                lambda: frame.run_command(NEW_CLAUDE_COMMAND, None, "menu"),
                timeout=15,
            )
        else:
            frame.set_status_message(f"{NO_TARGET} (Claude Code runs in the terminal)", 10)

    def _alive(self, target: ClaudeTarget) -> ClaudeTarget | None:
        reg = self.registry
        return reg.get(target.terminal_id) if reg is not None else None

    # -- actions ---------------------------------------------------------------------------
    def ask(self, view: EditorView, text: str | None = None) -> None:
        """Open the prompt box about the code at the caret (prefilled with ``text``, else
        ``claude.ask_template``)."""

        def with_target(target: ClaudeTarget) -> None:
            self.with_scope(view, lambda scope: self._open_bar(view, scope, target, text))

        self.with_target(with_target)

    def _open_bar(
        self, view: EditorView, scope: ActionScope, target: ClaudeTarget, text: str | None
    ) -> None:
        if text is None:
            template = str(self._setting(view, "claude.ask_template", DEFAULT_ASK))
            text = fill_template(template, scope)

        def submit(prompt: str) -> bool:
            result = self.send(scope, target, prompt, view=view)
            if result.status == "refused":
                self.bar.set_info(f"Not sent: {result.reason}", error=True)
                return False
            return True

        self.bar.open(f"{scope.summary} → {target_label(target)}", text, submit, return_focus=view)

    def ask_review(self, path: Path, span: HunkSpan, digest: str, focus: wx.Window | None) -> None:
        """Open the prompt box about a changed hunk of ``path`` (``span``: its changed lines,
        ``digest``: its content) of a diff tab: prefilled with a question id the agent
        answers through its ``answer_review_question`` tool. Sent like any prompt; the
        question is kept when it went out (the diff then shows "Asked ..." on the hunk).
        Without a Claude Code in the project the status bar says so."""
        from untitled3000.core.review.ask import Question, prompt_text
        from untitled3000.ui.review_assist import ask_changed, ask_scope

        root = self.frame.project_root
        if root is None or not self.frame.app.settings.get("review.enabled", True):
            return

        def with_target(target: ClaudeTarget) -> None:
            app = self.frame.app
            store = app.review_questions
            qid = store.new_id()
            rel = relative_display(path, root)
            text = prompt_text(qid, rel, span)
            # a changed line of the file as it is now: the reference Claude Code attaches; a
            # pure deletion has none (its lines are of the old version)
            scope = ActionScope(
                "line",
                path if span.side == "new" else None,
                rel,
                "",
                span.start - 1,
                span.end - 1,
            )

            question = Question(
                qid,
                target.terminal_id,
                path_key(root),
                path_key(path),
                rel,
                span.side,
                span.start,
                span.end,
                digest,
                store.now(),
                scope=ask_scope(self.frame),
            )

            def delivered(result: SendResult) -> None:
                # kept only now that the prompt went out (or waits for a busy Claude Code:
                # then it goes when the waiting prompt is replaced or cancelled)
                store.add(question)
                self._tracked[target.terminal_id] = (question, result.status == "queued")
                ask_changed(app)

            def submit(prompt: str) -> bool:
                if prompt.strip() == text.strip():
                    self.bar.set_info("Type your question after the id first", error=True)
                    return False
                linked = qid in prompt
                result = self.send(
                    scope, target, prompt, on_delivered=delivered if linked else None
                )
                if result.status == "refused":
                    self.bar.set_info(f"Not sent: {result.reason}", error=True)
                    return False
                if not linked and result.status != "input":
                    self.frame.set_status_message(
                        "The question id was removed from the prompt: the answer cannot be "
                        "linked to the hunk",
                        8,
                    )
                return True

            where = f"{rel}:{span.lines}" if span.side == "new" else f"{rel} (removed lines)"
            self.bar.open(
                f"Ask the agent about {where} → {target_label(target)}",
                text,
                submit,
                return_focus=focus,
            )

        self.with_target(with_target)

    def review_thread(
        self,
        path: Path,
        draft: ThreadPrompt,
        body: str,
        focus: wx.Window | None,
        delivered: Callable[[str, str, str], None],
    ) -> None:
        """Open the prompt box of a review thread (``draft``: new or existing) with the
        thread id, the lines and the thread so far, and ``body`` (the composer's text) after
        ``My message:``. Sent like any prompt; ``delivered(typed, terminal id, window scope)``
        is called when it went out (or waits for a busy Claude Code: if that prompt is then
        dropped the message is taken back)."""
        from untitled3000.core.review.threads import typed_part
        from untitled3000.ui.review_assist import ask_scope, threads_changed

        def with_target(target: ClaudeTarget) -> None:
            text = draft.text() + body
            scope = ActionScope(
                "line",
                path if draft.side == "new" else None,
                draft.rel,
                "",
                draft.start - 1,
                draft.end - 1,
            )
            window = ask_scope(self.frame)

            def sent(result: SendResult, typed: str) -> None:
                self._tracked_threads[target.terminal_id] = (
                    draft.thread_id,
                    result.status == "queued",
                )
                delivered(typed, target.terminal_id, window)
                threads_changed(self.frame.app)

            def submit(prompt: str) -> bool:
                typed = typed_part(prompt)
                if not typed:
                    self.bar.set_info('Type your message after "My message:"', error=True)
                    return False
                linked = draft.thread_id in prompt
                result = self.send(
                    scope,
                    target,
                    prompt,
                    on_delivered=(lambda r: sent(r, typed)) if linked else None,
                )
                if result.status == "refused":
                    self.bar.set_info(f"Not sent: {result.reason}", error=True)
                    return False
                if not linked and result.status != "input":
                    self.frame.set_status_message(
                        "The thread id was removed from the prompt: the reply cannot be "
                        "linked to the thread",
                        8,
                    )
                return True

            where = f"{draft.rel}:{draft.span}" if draft.side == "new" else f"{draft.rel} (removed)"
            self.bar.open(
                f"Review thread on {where} → {target_label(target)}",
                text,
                submit,
                return_focus=focus,
            )

        self.with_target(with_target)

    def run_preset(self, view: EditorView, name: str | None = None) -> None:
        """Send the preset ``name`` about the code at the caret (no name: pick one)."""
        presets = self.presets(view)
        if not presets:
            self.frame.show_error("No prompt presets (setting claude.prompt_presets)")
            return
        if name is None:
            from untitled3000.ui.palette import QuickItem

            items = [QuickItem(p.name, hint=p.template[:60], payload=p) for p in presets]
            self.frame.quick_panel().show(
                items, lambda it: self._run(view, it.payload), placeholder="Ask Claude Code to…"
            )
            return
        preset = find_preset(presets, name)
        if preset is None:
            known = ", ".join(p.name for p in presets)
            self.frame.show_error(f"No prompt preset {name!r} (claude.prompt_presets: {known})")
            return
        self._run(view, preset)

    def _run(self, view: EditorView, preset: PromptPreset) -> None:
        def with_target(target: ClaudeTarget) -> None:
            def go(scope: ActionScope) -> None:
                self.send(scope, target, fill_template(preset.template, scope), view=view)

            self.with_scope(view, go)

        if view:
            self.with_target(with_target)

    def mention(self, view: EditorView) -> None:
        """Only the at-mention: the selection (else the symbol / line at the caret) becomes
        context in Claude Code's prompt, nothing is typed."""
        if self.bridge is None:
            self.frame.show_error("Claude Code is not connected to the editor (no IDE bridge)")
            return

        def with_target(target: ClaudeTarget) -> None:
            def go(scope: ActionScope) -> None:
                if scope.path is None:
                    self.frame.show_error(
                        "Save the file first: Claude Code refers to files by path"
                    )
                elif self._mention(target, scope):
                    self.frame.set_status_message(
                        f"Mentioned {scope.display_path}:{scope.lines} in {target_label(target)}"
                    )
                    self._made_active(target)
                    self.reveal(target, view=view)

            self.with_scope(view, go)

        self.with_target(with_target)

    # -- sending ---------------------------------------------------------------------------
    def _mention(self, target: ClaudeTarget, scope: ActionScope) -> bool:
        bridge = self.bridge
        if bridge is None or scope.path is None:
            return False
        try:
            status = bridge.at_mention(target, scope.path, scope.line_start, scope.line_end)
        except Exception as e:
            log.exception("at_mention failed")
            self.frame.show_error(f"Could not mention the code in Claude Code: {e}")
            return False
        if status == "no_bridge":  # the bridge service's MentionStatus ("sent" / "queued")
            self.frame.show_error("Claude Code is not connected to the editor (no IDE bridge)")
            return False
        return True

    def compose(
        self, scope: ActionScope, target: ClaudeTarget, text: str, *, view: EditorView | None
    ) -> str:
        """The one text typed for an action: ``@path#L…`` (``claude.reference``) + the
        prompt + a line break (= submit: the terminal presses Enter after the paste;
        ``claude.auto_submit`` false = paste only)."""
        text = text.strip()
        ref = ""
        if scope.path is not None and bool(self._setting(view, "claude.reference", True)):
            try:
                ref = mention_ref(target, scope.path, scope.line_start, scope.line_end)
            except PathNotMappable:
                ref = ""
        body = f"{ref} {text}" if ref else text
        return body + "\n" if self.auto_submit(view) else body

    def auto_submit(self, view: EditorView | None) -> bool:
        return bool(self._setting(view, "claude.auto_submit", True))

    def send(
        self,
        scope: ActionScope,
        target: ClaudeTarget,
        text: str,
        *,
        view: EditorView | None = None,
        if_input: InputMode | None = None,
        on_delivered: Callable[[SendResult], None] | None = None,
    ) -> SendResult:
        """Type the prompt (``compose``) into the target's Claude Code and submit it; report
        the result in the status bar. Text in Claude Code's input is replaced
        (``if_input`` ``None`` = ``replace``, or ``refuse`` with
        ``claude.confirm_replace_input``: then the user is asked first). ``on_delivered(result)``:
        called once the prompt went out (``sent``) or waits (``queued``) — also after the
        user chose in the "input is not empty" question; never when nothing was sent."""
        if if_input is None:
            confirm = bool(self._setting(view, "claude.confirm_replace_input", False))
            if_input = "refuse" if confirm else "replace"
        live = self._alive(target)
        if live is None:
            result = SendResult("refused", "that Claude Code is no longer running")
        else:
            target = live
            payload = self.compose(scope, target, text, view=view)
            result = self._deliver(target, payload, if_input)
            if result.status == "input":
                self._ask_about_input(
                    target, payload, result.draft, view=view, on_delivered=on_delivered
                )
                return result
        self._report(target, result, view=view)
        if on_delivered is not None and result.status in ("sent", "queued"):
            on_delivered(result)
        return result

    def _deliver(self, target: ClaudeTarget, payload: str, if_input: InputMode) -> SendResult:
        try:
            return self.sink().send_when_idle(target, payload, queue=True, if_input=if_input)
        except Exception as e:
            log.exception("send_when_idle failed")
            return SendResult("refused", str(e) or type(e).__name__)

    def _report(self, target: ClaudeTarget, result: SendResult, *, view: EditorView | None) -> None:
        label = target_label(target)
        if result.status == "sent":
            extra = " (it replaced the prompt that was waiting)" if result.replaced else ""
            if self.auto_submit(view):
                self.frame.set_status_message(f"Sent to {label}{extra}")
            else:
                self.frame.set_status_message(
                    f"Pasted into {label} — edit it there and press Enter "
                    f"(claude.auto_submit is off){extra}",
                    8,
                )
        elif result.status == "queued":
            extra = "; it replaced the one waiting before" if result.replaced else ""
            self.frame.set_status_message(
                f"Waiting for {label}: it is busy — the prompt is sent when it is idle "
                f"(click the status bar to cancel){extra}",
                8,
            )
        else:
            self.frame.show_error(f"Not sent to {label}: {result.reason or 'refused'}")
        if result.status != "refused":
            self._made_active(target)
            self.reveal(target, view=view)
        self.update_status()

    def _made_active(self, target: ClaudeTarget) -> None:
        reg = self.registry
        if reg is not None:
            reg.set_active(target.terminal_id)

    def _ask_about_input(
        self,
        target: ClaudeTarget,
        payload: str,
        draft: str,
        *,
        view: EditorView | None,
        on_delivered: Callable[[SendResult], None] | None = None,
    ) -> None:
        """Claude Code's input is not empty: replace / append / cancel."""
        from untitled3000.ui.palette import QuickItem

        shown = draft if len(draft) <= 60 else draft[:59] + "…"
        choices: list[tuple[str, InputMode | None, str]] = [
            ("Replace it", "replace", "clear Claude Code's input, then send the prompt"),
            ("Append to it", "append", "add the prompt after the text and send both"),
            ("Cancel", None, "keep Claude Code's input as it is, send nothing"),
        ]
        items = [QuickItem(label, hint=hint, payload=mode) for label, mode, hint in choices]

        def chosen(item: QuickItem) -> None:
            mode: InputMode | None = item.payload
            if mode is None:
                self.frame.set_status_message("Not sent: Claude Code's input was left as it is")
                return
            live = self._alive(target)
            if live is None:
                self.frame.show_error("Not sent: that Claude Code is no longer running")
                return
            result = self._deliver(live, payload, mode)
            if result.status == "input":  # it changed meanwhile: never loop
                result = SendResult("refused", "Claude Code's input is not empty")
            self._report(live, result, view=view)
            if on_delivered is not None and result.status in ("sent", "queued"):
                on_delivered(result)

        self.frame.quick_panel().show(
            items, chosen, placeholder=f"Claude Code's input is not empty: “{shown}”"
        )

    def reveal(self, target: ClaudeTarget, *, view: EditorView | None = None) -> None:
        """Bring the target's terminal to the front (``claude.focus_terminal``: and give it
        the keyboard focus)."""
        term = self._service(TERMINAL_SERVICE)
        fn = getattr(term, "reveal", None)
        if not callable(fn):
            return
        focus = bool(self._setting(view, "claude.focus_terminal", True))
        try:
            fn(target.terminal_id, focus=focus)
        except Exception:
            log.exception("terminal.reveal failed")

    # -- waiting prompts, the status field -------------------------------------------------
    def waiting(self) -> list[Any]:
        term = self._service(TERMINAL_SERVICE)
        fn: Any = getattr(term, "waiting_prompts", None)
        return list(fn()) if fn is not None else []

    def cancel_waiting(self) -> int:
        """Drop every prompt waiting for a busy Claude Code of this window."""
        term = self._service(TERMINAL_SERVICE)
        fn: Any = getattr(term, "cancel_waiting", None)
        n = int(fn(None)) if fn is not None else 0
        self.frame.set_status_message(
            "Cancelled the prompt waiting for Claude Code"
            if n == 1
            else f"Cancelled {n} prompts waiting for Claude Code"
            if n
            else "No prompt is waiting for Claude Code"
        )
        self.update_status()
        return n

    def status_text(self) -> str:
        if not claude_shown(self.frame):
            return ""
        n = len(self.waiting())
        if n:
            what = "1 prompt" if n == 1 else f"{n} prompts"
            return f"{what} waiting for Claude Code — click to cancel"
        targets = self.targets()
        reg = self.registry
        if len(targets) > 1 and reg is not None:
            active = reg.active_for(self.frame.project_root)
            if active is not None:
                return f"→ Claude Code in {active.terminal_id}"
        return ""

    def update_status(self) -> None:
        frame = self.frame
        if not frame:
            return
        try:
            frame.ext.status.set(STATUS_FIELD, self.status_text())
        except Exception:  # the field is not registered (tests without it)
            log.debug("claude_prompt status field missing", exc_info=True)

    def status_clicked(self) -> None:
        if self.waiting():
            self.cancel_waiting()
        elif len(self.targets()) > 1:
            self.choose_target()

    def _forget_thread(self, event: PromptEvent) -> None:
        """A waiting thread prompt that never went out (replaced, cancelled, expired) or one
        that failed: its message is taken back, so no thread waits for a reply nobody was asked
        for."""
        tracked = self._tracked_threads.get(event.terminal_id)
        if tracked is None:
            return
        thread_id, waiting = tracked
        if event.kind == "sent":
            self._tracked_threads[event.terminal_id] = (thread_id, False)
        elif event.kind == "failed" or (
            waiting and event.kind in ("dropped", "cancelled", "expired")
        ):
            del self._tracked_threads[event.terminal_id]
            self.frame.app.review_threads.retract_last_user(thread_id)
            from untitled3000.ui.review_assist import threads_changed

            threads_changed(self.frame.app)

    def _forget_question(self, event: PromptEvent) -> None:
        """A waiting prompt of "ask the agent" that never went out (replaced, cancelled,
        expired) or one that was not typed after all: its question is dropped, so the hunk
        does not wait for an answer nobody was asked for."""
        tracked = self._tracked.get(event.terminal_id)
        if tracked is None:
            return
        question, waiting = tracked
        if event.kind == "sent":
            self._tracked[event.terminal_id] = (question, False)
        elif event.kind == "failed" or (
            waiting and event.kind in ("dropped", "cancelled", "expired")
        ):
            del self._tracked[event.terminal_id]
            self.frame.app.review_questions.remove(question.id, scope=question.scope)
            from untitled3000.ui.review_assist import ask_changed

            ask_changed(self.frame.app)

    def _prompt_event(self, event: PromptEvent) -> None:
        self._forget_question(event)
        self._forget_thread(event)
        reg = self.registry
        target = reg.get(event.terminal_id) if reg is not None else None
        label = target_label(target) if target is not None else "Claude Code"
        if event.kind == "sent":
            self.frame.set_status_message(f"Sent the waiting prompt to {label}")
        elif event.kind == "expired":
            self.frame.show_error(f"The prompt waiting for {label} expired: {event.reason}")
        elif event.kind == "dropped" and event.reason == "Claude Code's input is not empty":
            self.frame.show_error(
                f"The waiting prompt was not sent to {label}: its input is not empty any more"
            )
        elif event.kind == "failed":
            self.frame.show_error(f"Not sent to {label}: {event.reason}")
        self.update_status()

    # -- the editor's right-click menu -----------------------------------------------------
    def menu_group(self, view: EditorView) -> list[Entry | None] | None:
        """The *Claude* submenu: the presets, Ask Claude…, Mention in Claude Code (for a
        file on disk — Claude Code refers to files by path); none while the window hides the
        Claude integration (``ui/bridge/presence.py``)."""
        if view.buffer.path is None or not claude_shown(self.frame):
            return None
        children: list[Entry | None] = [
            Entry("claude.run_preset", args={"name": p.name}, label=p.name)
            for p in self.presets(view)
        ]
        children += [None, Entry("claude.ask"), Entry("claude.mention_selection")]
        return [Entry.submenu("Claude", children)]
