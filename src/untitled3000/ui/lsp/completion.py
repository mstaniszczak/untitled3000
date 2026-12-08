"""Completion of the editor-side LSP features: the session (a :class:`_Request` asking the
language server and the plugins' completion providers side by side), the popup, client-side
filtering and accepting an item (``ui/lsp/features.py`` keeps the public entry points)."""

from __future__ import annotations

import concurrent.futures
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from untitled3000.core.async_bridge import Cancellable
from untitled3000.core.completion import (
    CompletionFilter,
    CompletionItem,
    CompletionList,
    completion_edit,
    completion_item_from_lsp,
    completion_list_from_lsp,
    word_prefix,
)
from untitled3000.core.plugin_completion import (
    merge_completions,
    plugin_completion,
    plugin_completion_edit,
    replace_columns,
)
from untitled3000.core.text_edits import TextEdit, to_replacements
from untitled3000.core.textpos import Pos
from untitled3000.ui.completion_popup import CompletionPopup, PopupRow
from untitled3000.ui.lsp.helpers import _pos, line_text

if TYPE_CHECKING:
    from untitled3000.ui.editor.view import EditorView
    from untitled3000.ui.lsp.bridge import LspBridge, ViewDoc
    from untitled3000.ui.main_frame import MainFrame
    from untitled3000.ui.plugins.providers import ProviderRun

log = logging.getLogger(__name__)

MAX_ROWS = 50
DOC_DELAY = 0.08


@dataclass(eq=False)
class _Request:
    """One ask for completions on ``line`` (from ``start_col``: the word's start or the
    trigger): the language server's and the plugins' answers so far."""

    view: EditorView
    line: int
    start_col: int  # the caret must stay at or after this byte column
    trigger: str | None
    explicit: bool  # the command: say so when nothing came
    lsp: CompletionList = field(default_factory=CompletionList)
    lsp_waiting: bool = False
    lsp_exc: BaseException | None = None
    # (view change counter, caret column) of the last ask: an incomplete list is asked
    # for again only when typing changed them (else every answer re-asked, forever)
    lsp_asked: tuple[int, int] | None = None
    lsp_line_len: int | None = None  # the caret line's UTF-8 length when ``lsp`` was asked
    # provider seq → (plugin name, its items)
    plugins: dict[int, tuple[str, tuple[CompletionItem, ...]]] = field(default_factory=dict)
    run: ProviderRun | None = None  # the plugins' providers, while they work

    @property
    def waiting(self) -> bool:
        return self.lsp_waiting or self.run is not None

    def merged(self) -> CompletionList:
        """The server's items, then each provider's (plugin name, registration order)."""
        order = sorted(self.plugins.items(), key=lambda kv: (kv[1][0], kv[0]))
        return merge_completions(self.lsp, [items for _seq, (_name, items) in order])


@dataclass
class _Completion:
    """The list shown (hidden while nothing matches and answers are on their way)."""

    view: EditorView
    clist: CompletionList
    filter: CompletionFilter
    line: int
    start_col: int  # caret must stay at or after this byte column
    request: _Request
    counter: int = -1  # the view's change counter when last filtered


class Completion:
    def __init__(
        self,
        frame: MainFrame,
        bridge: LspBridge,
        doc: Callable[[EditorView | None], ViewDoc | None],
        note_starting: Callable[[ViewDoc], None],
        report: Callable[[str, BaseException], None],
        settled: Callable[..., None],
        when_done: Callable[..., None],
        signature_help: Callable[..., None],
    ) -> None:
        self.frame = frame
        self.bridge = bridge
        self._doc = doc
        self._note_starting = note_starting
        self._report = report
        self._settled = settled
        self._when_done = when_done
        self.signature_help = signature_help
        self._popup: CompletionPopup | None = None
        self._comp: _Completion | None = None
        self._request: _Request | None = None
        self._comp_future: concurrent.futures.Future[Any] | None = None
        self._generation = 0
        self._doc_timer: Cancellable | None = None
        self._doc_future: concurrent.futures.Future[Any] | None = None

    # -- completion -------------------------------------------------------------------------
    def popup(self, view: EditorView | None = None) -> CompletionPopup:
        """The completion list; with ``view``, owned by the window showing it (a floating
        window's list must not open behind it), re-created when that window changed."""
        host = view.GetTopLevelParent() if view else None
        if self._popup is not None and self._popup and host and self._popup.GetParent() is not host:
            self._popup.Destroy()
            self._popup = None
        if self._popup is None or not self._popup:
            self._popup = CompletionPopup(host or self.frame, self.frame.app.theme)
            self._popup.on_accept = self._accept
            self._popup.on_selection_changed = self._selection_changed
        return self._popup

    def completion_visible(self) -> bool:
        return self._popup is not None and bool(self._popup) and self._popup.visible

    def _busy_for(self, view: EditorView) -> bool:
        """A completion request (and maybe its list) of ``view`` is alive."""
        return self._request is not None and self._request.view is view

    def complete(self, view: EditorView, *, trigger: str | None = None, auto: bool = False) -> None:
        """Ask for completions at the caret: the language server and the plugins'
        completion providers for this tab — after a ``trigger`` character only those that
        declared it. ``auto``: typing started a word (quiet when nothing comes). While the
        language server's list is incomplete only the server is asked again (the plugins'
        items stay)."""
        doc = self._doc(view)
        entries = self.bridge.plugin_providers("completion", view)
        if trigger is not None:
            ask_lsp = (
                doc is not None
                and trigger in doc.manager.trigger_characters(doc.language, doc.uri)[0]
            )
            entries = [e for e in entries if trigger in e.trigger_characters]
        else:
            ask_lsp = doc is not None
        if not ask_lsp and not entries:
            if not auto and trigger is None:
                self.frame.set_status_message("No language server for this tab")
            return
        if doc is not None and ask_lsp and not auto and trigger is None:
            self._note_starting(doc)
        caret = view.pos_of(view.GetCurrentPos())
        old, comp = self._request, self._comp
        rerequest = (
            trigger is None
            and ask_lsp
            and old is not None
            and old.view is view
            and comp is not None
            and comp.request is old
            and old.lsp.is_incomplete
        )
        if rerequest:
            assert old is not None
            req = old
            entries = []  # the plugins' lists are complete: only filtered
        else:
            self._dismiss_completion()
            start_col, _ = word_prefix(line_text(view, caret.line), caret.col)
            if trigger:
                start_col = max(start_col, caret.col)
            req = _Request(view, caret.line, start_col, trigger, not auto and trigger is None)
            self._request = req
        if doc is not None and ask_lsp:
            self._ask_lsp(req, doc, caret, trigger, incomplete=rerequest)
        if entries:
            self._ask_plugins(req, entries)

    def _ask_lsp(
        self, req: _Request, doc: ViewDoc, caret: Pos, trigger: str | None, *, incomplete: bool
    ) -> None:
        if self._comp_future is not None:
            self._comp_future.cancel()
        self._generation += 1
        gen = self._generation
        context: dict[str, Any] = (
            {"triggerKind": 2, "triggerCharacter": trigger} if trigger else {"triggerKind": 1}
        )
        if incomplete:
            context = {"triggerKind": 3}
        view = req.view
        line_len = len(line_text(view, caret.line).encode("utf-8"))
        req.lsp_asked = (view.change_counter, caret.col)
        fut = doc.manager.completion(doc.uri, _pos(caret), context)
        self._comp_future = fut
        req.lsp_waiting = True

        def arrived(result: Any, exc: BaseException | None) -> None:
            if gen != self._generation or self._request is not req:
                return
            self._comp_future = None
            req.lsp_waiting = False
            req.lsp_exc = exc
            req.lsp = completion_list_from_lsp(result) if exc is None else CompletionList()
            req.lsp_line_len = line_len  # the items' ranges refer to that line
            self._update(req)

        self._settled(fut, arrived)

    def _ask_plugins(self, req: _Request, entries: list[Any]) -> None:
        """Run the plugins' providers ``entries`` for ``req``; each answer joins the list
        as it arrives."""
        from untitled3000.ui.plugins.wx_positions import to_char

        view = req.view
        offset = view.GetCurrentPos()
        here = to_char(view, offset)
        line = view.LineFromPosition(offset)
        text = line_text(view, line)
        line_start = to_char(view, view.PositionFromLine(line))
        host = self.frame.app.plugins

        def answered(answer: Any) -> None:
            if self._request is not req:
                return
            entry = answer.entry
            items: list[CompletionItem] = []
            for it in answer.value:
                columns = None
                r = it.replace
                if r is not None:
                    columns = replace_columns(
                        r.begin, r.end, pos=here, line_start=line_start, line_text=text
                    )
                    if columns is None:
                        host.provider_hub.note(
                            entry,
                            "replace",
                            f"{it.label!r}: replace {r!r} is not on the caret's line around "
                            f"{here} — the word before the caret is replaced instead (logged "
                            "once)",
                        )
                items.append(
                    plugin_completion(
                        label=it.label,
                        kind=it.kind,
                        detail=it.detail,
                        documentation=it.documentation,
                        insert_text=it.insert_text,
                        sort_text=it.sort_text,
                        filter_text=it.filter_text,
                        line=line,
                        columns=columns,
                        source=entry.label or entry.plugin,
                    )
                )
            req.plugins[entry.seq] = (entry.plugin, tuple(items))
            self._update(req)

        def finished(_answers: list[Any]) -> None:
            if self._request is not req or req.run is not run:
                return
            req.run = None
            self._update(req)

        run = host.provider_hub.run(entries, view, here, finished, answered)
        req.run = run
        run.start()

    def _update(self, req: _Request) -> None:
        """An answer for ``req`` arrived: show the merged list, or say there is none once
        every source answered."""
        if self._request is not req:
            return
        view = req.view
        if not view or self.frame.active_view() is not view:
            return
        clist = req.merged()
        comp = self._comp
        if comp is not None and comp.request is req:
            comp.clist, comp.filter = clist, CompletionFilter(clist)
            self._refilter()
            return
        if not clist.items:
            if req.waiting:
                return
            if req.explicit:
                if req.lsp_exc is not None:
                    self._report("Completion", req.lsp_exc)
                else:
                    self.frame.set_status_message("No completions")
            self._dismiss_completion()
            return
        if req.lsp_exc is not None:
            log.info("completion: %s", req.lsp_exc)
        self._comp = _Completion(view, clist, CompletionFilter(clist), req.line, req.start_col, req)
        self._refilter()

    def _refilter(self) -> None:
        comp = self._comp
        if comp is None:
            return
        view = comp.view
        if not view or self.frame.active_view() is not view:
            self._dismiss_completion()
            return
        caret = view.pos_of(view.GetCurrentPos())
        if caret.line != comp.line or caret.col < comp.start_col:
            self._dismiss_completion()
            return
        comp.counter = view.change_counter
        text = line_text(view, caret.line)
        res = comp.filter.filter(text, caret, limit=MAX_ROWS)
        if (
            res.rerequest
            and caret.col > comp.start_col
            and comp.request.lsp_asked != (view.change_counter, caret.col)
        ):
            # incomplete list, typed on since it was asked for: ask again with what was
            # typed so far (keeps the popup open)
            self.complete(view, auto=True)
        if not res.matches:
            if not res.rerequest and not comp.request.waiting:
                self._dismiss_completion(keep_session=False)
            else:
                self.popup().dismiss()  # more is on its way: keep the request
            return
        rows = [
            PopupRow(
                label=m.item.label,
                detail=m.item.label_detail or m.item.detail,
                kind=m.item.kind_label,
                positions=tuple(m.positions),
                deprecated=m.item.deprecated,
                payload=m.item,
            )
            for m in res.matches
        ]
        anchor = view.PositionFromLine(caret.line) + comp.start_col
        self.popup(view).show_rows(view, anchor, rows, selected=res.selected)

    def _dismiss_completion(self, *, keep_session: bool = False) -> None:
        if self._popup is not None and self._popup:
            self._popup.dismiss()
        if not keep_session:
            self._comp = None
            if self._comp_future is not None:
                self._comp_future.cancel()
                self._comp_future = None
            self._generation += 1
            req, self._request = self._request, None
            if req is not None and req.run is not None:
                run, req.run = req.run, None
                run.cancel()  # a provider's coroutine still running is cancelled

    def completion_move(self, delta: int) -> None:
        if self.completion_visible():
            p = self.popup()
            if abs(delta) > 1:
                p.page(1 if delta > 0 else -1)
            else:
                p.move(delta)

    def completion_accept(self) -> None:
        if self.completion_visible():
            self.popup().accept()

    def completion_cancel(self) -> None:
        self._dismiss_completion()

    def _accept(self, row: PopupRow) -> None:
        comp = self._comp
        item: CompletionItem = row.payload
        if comp is None:
            return
        view = comp.view
        self._dismiss_completion()
        if not view:
            return
        caret = view.pos_of(view.GetCurrentPos())
        if item.source:  # a plugin's: its whole replace region
            edit = plugin_completion_edit(item, line_text(view, caret.line), caret)
        else:  # the range refers to the line as it was asked for: typing since moved its end
            edit = completion_edit(
                item,
                line_text(view, caret.line),
                caret,
                asked_line_len=comp.request.lsp_line_len,
            )
        main = TextEdit(edit.range, edit.text)
        try:
            reps = to_replacements(view, [main, *edit.additional_edits])
        except ValueError:  # overlapping additional edits: apply just the completion
            reps = to_replacements(view, [main])
        main_start = view.offset_of(edit.range.start)
        shift = sum(len(t.encode()) - (e - s) for s, e, t in reps if s < main_start)
        with view.undo_group():
            for s, e, t in reps:
                view.SetTargetRange(s, e)
                view.ReplaceTarget(t)
        base = main_start + shift
        if edit.selection is not None:
            view.set_selections([(base + edit.selection[0], base + edit.selection[1])])
        else:
            view.set_selections([(base + edit.caret, base + edit.caret)])
        view.EnsureCaretVisible()
        doc = self._doc(view)
        raw = item.raw if isinstance(item.raw, dict) and not item.source else {}
        command = raw.get("command")
        if doc is not None and isinstance(command, dict) and command.get("command"):
            fut = doc.manager.execute_command(command["command"], command.get("arguments"))
            self._when_done(fut, lambda _: None, "Completion command", quiet=True)
        if edit.text.endswith("(") or edit.text.endswith("()"):
            self.signature_help(view)

    def _selection_changed(self, row: PopupRow | None) -> None:
        if self._doc_timer is not None:
            self._doc_timer.cancel()
        if row is None:
            return
        self._doc_timer = self.frame.app.dispatcher.call_later(
            DOC_DELAY, lambda: self._show_doc(row)
        )

    def _show_doc(self, row: PopupRow) -> None:
        self._doc_timer = None
        comp = self._comp
        if comp is None or not self.completion_visible():
            return
        item: CompletionItem = row.payload
        text = self._doc_text(item)
        self.popup().set_doc(text)
        doc = self._doc(comp.view)
        raw = item.raw
        if doc is None or item.source or not isinstance(raw, dict) or raw.get("documentation"):
            return  # a plugin's item is complete; the server resolves only its own
        if self._doc_future is not None:
            self._doc_future.cancel()
        fut = doc.manager.completion_resolve(raw)
        self._doc_future = fut

        def resolved(result: Any) -> None:
            if (
                not result
                or not self.completion_visible()
                or self.popup().selected_row() is not row
            ):
                return
            full = completion_item_from_lsp(result, item.index)
            self.popup().set_doc(self._doc_text(full))

        self._when_done(fut, resolved, "Completion details", quiet=True)

    @staticmethod
    def _doc_text(item: CompletionItem) -> str:
        parts = []
        if item.detail and item.detail != item.label:
            parts.append(item.detail)
        body = item.documentation_text(max_width=90, max_lines=12)
        if body:
            parts.append(body)
        if item.source:
            parts.append(f"— {item.source}")  # the plugin that offered it
        return "\n".join(parts)
