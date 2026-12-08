"""Editor features on top of the LSP bridge: completion, signature help, hover, navigation,
rename, formatting, code actions, problem navigation, workspace symbols, applying edits.

Everything runs on the GUI thread; requests are ``concurrent.futures.Future``\\ s from the
manager, answered through ``dispatcher.post``. Results that arrive after the user moved on
(another tab, newer request) are dropped.

**Completion** (``ui/lsp/completion.py``) asks the language server and the plugins'
completion providers (API 1.3.0, ``ui/plugins/providers.py``) side by side — a
:class:`_Request` collects their answers and the popup shows what has arrived, merged
into one list (``core/plugin_completion.py``), taking later answers as they come. Typing
on filters it client-side; the request and the
list end when the caret leaves the word (another line, before its start, a character
that is neither a word character nor a trigger), another tab or Esc — a plugin's
coroutine still running is cancelled then.
"""

from __future__ import annotations

import concurrent.futures
import logging
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

import wx
import wx.stc as stc

from untitled3000.core.completion import (
    is_word_char,
    word_prefix,
)
from untitled3000.core.fuzzy import Match
from untitled3000.core.markup import signature_help_text, to_plain_text
from untitled3000.core.providers import (
    HoverPart,
    Stamp,
    is_stale,
    merge_hovers,
)
from untitled3000.core.workspace_edit import (
    Origin,
)
from untitled3000.ui.completion_popup import CompletionPopup
from untitled3000.ui.editor import tips
from untitled3000.ui.lsp.code_edits import CodeEdits
from untitled3000.ui.lsp.completion import Completion
from untitled3000.ui.lsp.edits import (
    WorkspaceEdits,
)
from untitled3000.ui.lsp.helpers import (
    _SEVERITY_GLYPH,
    _diagnostic_line,
    _pos,
    line_text,
)
from untitled3000.ui.lsp.navigation import Navigation
from untitled3000.ui.lsp.workspace_symbols import WorkspaceSymbols
from untitled3000.ui.palette import QuickItem

if TYPE_CHECKING:
    from untitled3000.ui.editor.view import EditorView
    from untitled3000.ui.lsp.bridge import LspBridge, ViewDoc
    from untitled3000.ui.lsp.hub import ProjectLsp
    from untitled3000.ui.main_frame import MainFrame
    from untitled3000.ui.plugins.providers import ProviderRun

log = logging.getLogger(__name__)


class LspFeatures:
    def __init__(self, frame: MainFrame, bridge: LspBridge) -> None:
        self.frame = frame
        self.bridge = bridge
        self._sig: tuple[EditorView, int, int] | None = None  # (view, line, start offset)
        self._sig_seq = 0  # bumped per signature help request: only the newest answer shows
        self._hover_view: EditorView | None = None
        self._hover_text = ""
        self._dwell = 0  # bumped on every dwell start/end: a late hover answer must not stick
        self._hover_run: ProviderRun | None = None  # the plugins' hover providers asked now
        self._completion = Completion(
            frame,
            bridge,
            self._doc,
            self._note_starting,
            self._report,
            self._settled,
            self._when_done,
            self.signature_help,
        )
        self._navigation = Navigation(
            frame,
            bridge,
            self._doc,
            self._note_starting,
            self._stamp,
            self._settled,
            self._plugin_run,
            self._report,
            self._when_done,
        )
        self._workspace_symbols = WorkspaceSymbols(frame, bridge, self._when_done, self._rel)
        self._edits = WorkspaceEdits(frame, self._rel)
        self._code_edits = CodeEdits(
            frame,
            self._doc,
            self._note_starting,
            self._when_done,
            self.snapshot,
            self.apply_workspace_edit,
        )

    # -- plumbing ---------------------------------------------------------------------------
    def _doc(self, view: EditorView | None) -> ViewDoc | None:
        return view.lsp_doc if view is not None else None

    def _when_done(
        self,
        fut: concurrent.futures.Future[Any],
        ok: Callable[[Any], None],
        what: str,
        *,
        quiet: bool = False,
    ) -> None:
        def done(f: concurrent.futures.Future[Any]) -> None:
            if f.cancelled():
                return
            exc = f.exception()

            def run() -> None:
                if not self.frame:
                    return
                if exc is not None:
                    if not quiet:
                        self._report(what, exc)
                    return
                try:
                    ok(f.result())
                except Exception as e:
                    # never silent: "Format" doing nothing at all was the only sign before
                    log.exception("%s: handling the result failed", what)
                    if not quiet:
                        self.frame.set_status_message(f"{what} failed: {e}")

            self.frame.app.dispatcher.post(run)

        fut.add_done_callback(done)

    def _note_starting(self, doc: ViewDoc) -> None:
        """An explicit request while the server is still starting waits for it (in the
        manager, never on the GUI thread): say so instead of looking unresponsive."""
        names = doc.project.starting()
        if names:
            self.frame.set_status_message(
                f"{', '.join(names)} is starting — the answer follows when it is ready"
            )

    def _report(self, what: str, exc: BaseException) -> None:
        if isinstance(exc, TimeoutError):
            msg = f"{what}: the language server did not answer in time"
        elif isinstance(exc, ConnectionError):
            msg = f"{what}: the language server is not running"
        else:
            msg = f"{what}: {getattr(exc, 'message', None) or exc}"
        log.info(msg)
        self.frame.set_status_message(msg)

    def view_attached(self, view: EditorView) -> None:
        self.bind_hover(view)

    def view_detached(self, view: EditorView) -> None:
        if not view:
            return
        self.unbind_hover(view)
        if self._hover_view is view:
            self.hide_hover()
        if self._completion._busy_for(view):
            self.dismiss()

    def bind_hover(self, view: EditorView) -> None:
        """Mouse dwell → :meth:`hover` (a language server's tab, or one a plugin's hover
        provider applies to); idempotent."""
        if view.hover_bound:
            return
        view.hover_bound = True
        delay = int(self.frame.app.settings.get("lsp.hover_delay_ms", 500) or 0)
        if delay:
            view.acquire_dwell("lsp", delay)
        view.Bind(stc.EVT_STC_DWELLSTART, self._on_dwell_start)
        view.Bind(stc.EVT_STC_DWELLEND, self._on_dwell_end)
        view.Bind(wx.EVT_KILL_FOCUS, self._on_kill_focus)
        view.Bind(wx.EVT_LEAVE_WINDOW, self._on_leave)

    def unbind_hover(self, view: EditorView) -> None:
        if not view or not view.hover_bound:
            return
        view.hover_bound = False
        view.release_dwell("lsp")
        view.Unbind(stc.EVT_STC_DWELLSTART, handler=self._on_dwell_start)
        view.Unbind(stc.EVT_STC_DWELLEND, handler=self._on_dwell_end)
        view.Unbind(wx.EVT_KILL_FOCUS, handler=self._on_kill_focus)
        view.Unbind(wx.EVT_LEAVE_WINDOW, handler=self._on_leave)
        if self._hover_view is view:
            self.hide_hover()

    def dismiss(self) -> None:
        """Close the completion popup and the signature tip."""
        self._completion._dismiss_completion()
        if self._sig is not None:
            view = self._sig[0]
            self._sig = None
            if view:
                tips.hide(view)

    def hide_hover(self) -> None:
        self._dwell += 1
        self._cancel_hover_run()
        view = self._hover_view
        self._hover_view = None
        if view and (self._sig is None or self._sig[0] is not view):
            tips.hide(view)

    def _on_leave(self, evt: wx.MouseEvent) -> None:
        evt.Skip()
        self.hide_hover()

    def apply_theme(self, theme: Any) -> None:
        if self._completion._popup is not None and self._completion._popup:
            self._completion._popup.apply_theme(theme)

    # -- typing -----------------------------------------------------------------------------
    def char_typed(self, view: EditorView, key: int) -> None:
        """A character typed in ``view`` (``LspBridge.char_typed``): completion and
        signature help triggers of its language server, and of the plugins' completion
        providers (API 1.3.0)."""
        if key <= 0:
            return
        doc = self._doc(view)
        entries = self.bridge.plugin_providers("completion", view)
        if doc is None and not entries:
            if self._completion._busy_for(view):
                self._completion._dismiss_completion()  # the providers went away meanwhile
            return
        ch = chr(key)
        comp_chars: frozenset[str] = frozenset()
        sig_chars: frozenset[str] = frozenset()
        if doc is not None:
            comp_chars, sig_chars = doc.manager.trigger_characters(doc.language, doc.uri)
        triggers = ch in comp_chars or any(ch in e.trigger_characters for e in entries)
        if self._completion._busy_for(view) and not is_word_char(ch) and not triggers:
            self._completion._dismiss_completion()
        if triggers:
            self._completion.complete(view, trigger=ch)
        elif (
            is_word_char(ch)
            and self._completion._comp is None
            and bool(self.frame.app.settings.get("lsp.auto_complete", True))
        ):
            line = view.LineFromPosition(view.GetCurrentPos())
            col = view.GetCurrentPos() - view.PositionFromLine(line)
            _, prefix = word_prefix(line_text(view, line), col)
            if len(prefix) == 1 and not prefix.isdigit():
                self._completion.complete(view, auto=True)
        if doc is None:
            return
        if ch in sig_chars:
            self.signature_help(view, trigger=ch)
        elif ch == ")" and self._sig is not None and self._sig[0] is view:
            self.signature_help(view, retrigger=True)

    def text_changed(self, view: EditorView) -> None:
        if self._completion._comp is not None and self._completion._comp.view is view:
            self.frame.app.dispatcher.post_latest(
                ("lsp-refilter", id(view)), self._completion._refilter
            )

    def caret_moved(self, view: EditorView) -> None:
        req = self._completion._request
        if req is not None and req.view is view:
            pos = view.pos_of(view.GetCurrentPos())
            if pos.line != req.line or pos.col < req.start_col or view.GetSelections() > 1:
                # left the word: the list and the request end
                self._completion._dismiss_completion()
            else:
                comp = self._completion._comp
                if comp is not None and comp.view is view and comp.counter != view.change_counter:
                    # typed on (also where no language server reports edits): filter again
                    self.frame.app.dispatcher.post_latest(
                        ("lsp-refilter", id(view)), self._completion._refilter
                    )
        if self._hover_view is view:
            self.hide_hover()
        if self._sig is not None and self._sig[0] is view:
            caret = view.GetCurrentPos()
            if view.LineFromPosition(caret) != self._sig[1] or caret < self._sig[2]:
                self._sig = None
                tips.hide(view)

    def _on_kill_focus(self, evt: wx.FocusEvent) -> None:
        evt.Skip()
        self.hide_hover()
        self.frame.app.dispatcher.post(self._maybe_dismiss_on_focus)

    def _maybe_dismiss_on_focus(self) -> None:
        if not self.frame:
            return
        focus = wx.Window.FindFocus()
        req = self._completion._request
        if (
            req is not None
            and focus is not req.view
            and (focus is None or focus.GetTopLevelParent() is not self._completion._popup)
        ):
            self._completion._dismiss_completion()

    # -- completion (ui/lsp/completion.py) --------------------------------------------------
    def popup(self, view: EditorView | None = None) -> CompletionPopup:
        return self._completion.popup(view)

    def completion_visible(self) -> bool:
        return self._completion.completion_visible()

    def complete(self, view: EditorView, *, trigger: str | None = None, auto: bool = False) -> None:
        self._completion.complete(view, trigger=trigger, auto=auto)

    def completion_move(self, delta: int) -> None:
        self._completion.completion_move(delta)

    def completion_accept(self) -> None:
        self._completion.completion_accept()

    def completion_cancel(self) -> None:
        self._completion.completion_cancel()

    # -- signature help ---------------------------------------------------------------------
    def signature_help(
        self, view: EditorView, *, trigger: str | None = None, retrigger: bool = False
    ) -> None:
        doc = self._doc(view)
        if doc is None:
            return
        caret_offset = view.GetCurrentPos()
        caret = view.pos_of(caret_offset)
        context: dict[str, Any] = {
            "triggerKind": 2 if trigger else 1,
            "isRetrigger": retrigger or self._sig is not None,
        }
        if trigger:
            context["triggerCharacter"] = trigger
        fut = doc.manager.signature_help(doc.uri, _pos(caret), context)
        self._sig_seq += 1
        seq = self._sig_seq

        def arrived(result: Any) -> None:
            if seq != self._sig_seq:
                return  # a newer request's answer counts (answers may come out of order)
            if not view or self.frame.active_view() is not view:
                return
            st = signature_help_text(result, max_width=100, max_lines=12) if result else None
            if st is None:
                if self._sig is not None and self._sig[0] is view:
                    self._sig = None
                    tips.hide(view)
                return
            start = self._sig[2] if self._sig is not None and self._sig[0] is view else caret_offset
            self._sig = (view, caret.line, start)
            tips.show(view, view.GetCurrentPos(), st.text, st.highlight_chars)

        self._when_done(fut, arrived, "Signature help", quiet=trigger is not None)

    # -- hover ------------------------------------------------------------------------------
    def _on_dwell_start(self, evt: stc.StyledTextEvent) -> None:
        evt.Skip()
        view: Any = evt.GetEventObject()
        pos = evt.GetPosition()
        self._dwell += 1
        if pos < 0 or self.completion_visible() or self._sig is not None:
            return
        self.hover(view, pos, mouse=True)

    def _on_dwell_end(self, evt: stc.StyledTextEvent) -> None:
        evt.Skip()
        self._dwell += 1  # the mouse moved: answers still on their way must not show
        self._cancel_hover_run()
        view: Any = evt.GetEventObject()
        if self._hover_view is view and self._sig is None:
            self._hover_view = None
            tips.hide(view)

    def _stamp(self, view: EditorView, mouse: bool) -> Stamp:
        """What an answer must still match: the tab, its text and the caret (a command) or
        the mouse (hovering)."""
        anchor = self._dwell if mouse else view.GetCurrentPos()
        return Stamp(view.buffer.id, view.change_counter, anchor)

    def _settled(
        self,
        fut: concurrent.futures.Future[Any],
        cb: Callable[[Any, BaseException | None], None],
    ) -> None:
        """``cb(result, exception)`` on the GUI thread once ``fut`` is done (not when it
        was cancelled)."""

        def done(f: concurrent.futures.Future[Any]) -> None:
            if f.cancelled():
                return
            exc = f.exception()
            result = f.result() if exc is None else None

            def run() -> None:
                if not self.frame:
                    return
                try:
                    cb(result, exc)
                except Exception:
                    log.exception("handling a language server answer failed")

            self.frame.app.dispatcher.post(run)

        fut.add_done_callback(done)

    def _plugin_run(
        self,
        entries: list[Any],
        view: EditorView,
        offset: int,
        on_done: Callable[[list[Any]], None],
    ) -> ProviderRun:
        """Ask the plugins' providers ``entries`` about byte ``offset`` (not started)."""
        from untitled3000.ui.plugins.wx_positions import to_char

        return self.frame.app.plugins.provider_hub.run(
            entries, view, to_char(view, offset), on_done
        )

    def _cancel_hover_run(self) -> None:
        run, self._hover_run = self._hover_run, None
        if run is not None:
            run.cancel()

    def hover(self, view: EditorView, offset: int | None = None, *, mouse: bool = False) -> None:
        """The hover tip at ``offset`` (default: the caret): problems there, the language
        server's hover and the plugins' hover providers (API 1.2.0), merged."""
        doc = self._doc(view)
        offset = view.GetCurrentPos() if offset is None else offset
        pos = view.pos_of(offset)
        diag_lines = [_diagnostic_line(d) for d in self.bridge.diagnostics_at(view, pos)]
        entries = self.bridge.plugin_providers("hover", view)
        native = self._native_hover_parts(view, offset)
        if doc is None and not entries:
            body = [p for p in ("\n".join(diag_lines), merge_hovers("", native)) if p]
            if body:
                self._show_hover(view, offset, "\n\n".join(body))
            elif not mouse:
                self.frame.set_status_message("No language server for this tab")
            return
        if doc is not None and not mouse:
            self._note_starting(doc)
        self._cancel_hover_run()
        stamp = self._stamp(view, mouse)
        waiting = {"lsp": doc is not None, "plugins": bool(entries)}
        got: dict[str, Any] = {"lsp": None, "exc": None, "answers": []}

        def finish() -> None:
            if any(waiting.values()) or not view or is_stale(stamp, self._stamp(view, mouse)):
                return
            if mouse and self.frame.active_view() is not view:
                return  # another tab: don't leave a stray tip behind
            result, exc = got["lsp"], got["exc"]
            lsp_text = to_plain_text(result, max_width=100, max_lines=25) if result else ""
            parts, anchor = self._hover_parts(view, got["answers"], offset)
            text = merge_hovers(lsp_text, [*native, *parts])
            body = [p for p in ("\n".join(diag_lines), text) if p]
            if exc is not None and (body or mouse):
                log.info("hover: %s", exc)
            if body:
                at = anchor if anchor is not None and not lsp_text else offset
                self._show_hover(view, at, "\n\n".join(body))
            elif not mouse:
                if exc is not None:
                    self._report("Hover", exc)
                else:
                    self.frame.set_status_message("No information at the caret")

        if doc is not None:

            def lsp_done(result: Any, exc: BaseException | None) -> None:
                waiting["lsp"] = False
                got["lsp"], got["exc"] = result, exc
                finish()

            self._settled(doc.manager.hover(doc.uri, _pos(pos)), lsp_done)
        if entries:

            def plugins_done(answers: list[Any]) -> None:
                if self._hover_run is run:
                    self._hover_run = None
                waiting["plugins"] = False
                got["answers"] = answers
                finish()

            run = self._plugin_run(entries, view, offset, plugins_done)
            self._hover_run = run
            run.start()

    def _native_hover_parts(self, view: EditorView, offset: int) -> list[HoverPart]:
        """The built-in hover sources' texts (``LspBridge.add_native_hover``), plain text."""
        out: list[HoverPart] = []
        for i, source in enumerate(self.bridge.native_hovers):
            try:
                md = source.hover_markdown(view, offset) if source.applies(view) else ""
            except Exception:
                log.exception("hover source %r failed", source)
                continue
            if md:
                text = to_plain_text({"kind": "markdown", "value": md}, max_width=100, max_lines=25)
                out.append(HoverPart("", text, source.label, i))
        return out

    def _hover_parts(
        self, view: EditorView, answers: Sequence[Any], offset: int
    ) -> tuple[list[HoverPart], int | None]:
        """The plugins' hovers as plain text, and where the tip goes: the start of the
        first ``region`` around the hovered position (byte offset; None: none given)."""
        if not answers:
            return [], None
        from untitled3000.ui.plugins.wx_positions import to_byte, to_char

        here = to_char(view, offset)
        parts: list[HoverPart] = []
        anchor: int | None = None
        for a in answers:
            hover = a.value
            text = to_plain_text(
                {"kind": "markdown", "value": hover.markdown}, max_width=100, max_lines=25
            )
            parts.append(HoverPart(a.entry.plugin, text, a.entry.label, a.entry.seq))
            r = hover.region
            if anchor is None and r is not None and text.strip() and r.begin <= here <= r.end:
                anchor = to_byte(view, r.begin)
        return parts, anchor

    def _show_hover(self, view: EditorView, offset: int, text: str) -> None:
        if self.completion_visible() or (self._sig is not None and self._sig[0] is view):
            return
        self._hover_view = view
        self._hover_text = text
        debug = getattr(self.frame, "debug", None)
        value = debug.hover_prefix(view) if debug is not None else ""
        tips.show(view, offset, f"{value}\n\n{text}" if value else text)  # debugger value first

    def hover_text_for(self, view: EditorView) -> str:
        """The language server's hover text shown in ``view`` now (debugger hover hook)."""
        return self._hover_text if self._hover_view is view else ""

    # -- navigation (ui/lsp/navigation.py) --------------------------------------------------
    def goto(self, view: EditorView, kind: str = "definition") -> None:
        self._navigation.goto(view, kind)

    def references(self, view: EditorView) -> None:
        self._navigation.references(view)

    def _rel(self, path: Path) -> str:
        return self._navigation._rel(path)

    def switch_header_source(self, view: EditorView) -> None:
        self._navigation.switch_header_source(view)

    # -- rename, formatting, code actions (ui/lsp/code_edits.py) ----------------------------
    def rename(self, view: EditorView) -> None:
        self._code_edits.rename(view)

    def format(self, view: EditorView, *, selection: bool = False) -> None:
        self._code_edits.format(view, selection=selection)

    def code_actions(self, view: EditorView) -> None:
        self._code_edits.code_actions(view)

    # -- problems ---------------------------------------------------------------------------
    def next_problem(self, view: EditorView | None, *, forward: bool = True) -> None:
        frame = self.frame
        # the language servers' problems and the extra stores' (settings, plugins), merged
        store = self.bridge.problem_store()
        if store is None:
            frame.set_status_message("No problems")
            return
        uri = self.bridge.problem_uri(view) if view is not None else None
        if view is not None and uri is not None:
            pos = view.pos_of(view.GetCurrentPos())
            if store.get(uri):
                d = store.next_after(uri, pos) if forward else store.prev_before(uri, pos)
                if d is not None and (d.start != pos or len(store.get(uri)) == 1):
                    self._select_diagnostic(view, d)
                    return
            step = store.next_in_workspace if forward else store.prev_in_workspace
            hit = step(uri, pos)
        else:
            rows = store.problems()
            hit = (rows[0].uri, rows[0].diagnostic) if rows else None
        if hit is None:
            frame.set_status_message("No problems")
            return
        uri, d = hit
        self.bridge.open_uri(uri, d.range.start, d.range.end)

    def _select_diagnostic(self, view: EditorView, d: Any) -> None:
        a, b = view.offset_of(d.range.start), view.offset_of(d.range.end)
        view.EnsureVisibleEnforcePolicy(view.LineFromPosition(a))
        view.set_selections([(a, b)])
        view.EnsureCaretVisible()
        self._hover_view = view
        tips.show(view, a, f"{_SEVERITY_GLYPH.get(int(d.severity), '?')} {d.message}")

    # -- workspace symbols (Goto Anything "#") ---------------------------------------------
    def workspace_symbol_items(
        self, query: str, refresh: Callable[[], None]
    ) -> list[tuple[QuickItem, Match | None]]:
        return self._workspace_symbols.workspace_symbol_items(query, refresh)

    def reset_workspace_symbols(self) -> None:
        self._workspace_symbols.reset_workspace_symbols()

    # -- workspace edits --------------------------------------------------------------------
    def apply_edit_request(self, proj: ProjectLsp, req: Any) -> None:
        """A server's ``workspace/applyEdit`` (it waits for the answer)."""

        def done(ok: bool, failure: str | None, _files: int) -> None:
            if not ok:
                log.info("%s: workspace edit not applied: %s", req.server, failure)
                if self.frame:
                    self.frame.set_status_message(f"{req.server}: edit not applied — {failure}")
            req.reply(ok, failure)  # always: the server waits for it

        self.apply_workspace_edit(
            req.edit,
            origin="server",
            root=proj.root,
            stamps=req.stamps,
            title=req.label or "Language server edit",
            server=req.server,
            on_done=done,
        )

    def snapshot(self) -> dict[str, tuple[int, int]]:
        """``path_key`` → (buffer id, change counter) of every open file, taken when a
        request that may answer with an edit starts: the edit is applied only to tabs that
        still hold that text."""
        return {key: (v.buffer.id, v.change_counter) for key, v in self._open_views().items()}

    def _open_views(self) -> dict[str, EditorView]:
        return self._edits.open_views()

    def apply_workspace_edit(
        self,
        edit: Any,
        *,
        origin: Origin = "user",
        root: Path | None = None,
        snapshot: dict[str, tuple[int, int]] | None = None,
        stamps: dict[str, int | None] | None = None,
        title: str = "",
        server: str | None = None,
        rerun: Callable[[], None] | None = None,
        on_done: Callable[[bool, str | None, int], None] | None = None,
    ) -> None:
        """Apply a ``WorkspaceEdit`` as a whole or not at all (see ``ui/lsp/edits.py``)."""
        self._edits.apply(
            edit,
            origin=origin,
            root=root,
            snapshot=snapshot,
            stamps=stamps,
            title=title,
            server=server,
            rerun=rerun,
            on_done=on_done,
        )
