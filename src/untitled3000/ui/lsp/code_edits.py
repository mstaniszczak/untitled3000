"""Rename, formatting and code actions: the requests whose answer is an edit
(``ui/lsp/features.py`` keeps the public entry points; applying lives in ``edits.py``)."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

import wx

from untitled3000.core.text_edits import text_edits_from_lsp, to_replacements
from untitled3000.core.textpos import span_from_lsp
from untitled3000.core.workspace_edit import DECLINED, STALE
from untitled3000.ui.lsp.edits import apply_replacements
from untitled3000.ui.lsp.helpers import _pos, _range
from untitled3000.ui.palette import QuickItem

if TYPE_CHECKING:
    from untitled3000.ui.editor.view import EditorView
    from untitled3000.ui.lsp.bridge import ViewDoc
    from untitled3000.ui.main_frame import MainFrame


type NativeAction = tuple[str, Callable[[], None]]  # (title, run) of an in-process source


class CodeEdits:
    def __init__(
        self,
        frame: MainFrame,
        doc: Callable[[EditorView | None], ViewDoc | None],
        note_starting: Callable[[ViewDoc], None],
        when_done: Callable[..., None],
        snapshot: Callable[[], dict[str, tuple[int, int]]],
        apply_workspace_edit: Callable[..., None],
        native: Callable[[EditorView, int, int], list[NativeAction]] | None = None,
    ) -> None:
        self.native = native
        self.frame = frame
        self._doc = doc
        self._note_starting = note_starting
        self._when_done = when_done
        self.snapshot = snapshot
        self.apply_workspace_edit = apply_workspace_edit

    # -- rename -----------------------------------------------------------------------------
    def rename(self, view: EditorView) -> None:
        doc = self._doc(view)
        if doc is None:
            self.frame.set_status_message("No language server for this tab")
            return
        self._note_starting(doc)
        snapshot = self.snapshot()  # the edit must fit the text as it is now
        caret = view.GetCurrentPos()
        pos = view.pos_of(caret)
        fut = doc.manager.prepare_rename(doc.uri, _pos(pos))

        def prepared(result: Any) -> None:
            if not view:
                return
            if result is None:
                self.frame.set_status_message("Nothing to rename here")
                return
            placeholder = ""
            if isinstance(result, dict) and "placeholder" in result:
                placeholder = str(result["placeholder"])
            elif isinstance(result, dict) and "start" in result:
                span = span_from_lsp(result)
                placeholder = view.GetTextRange(
                    view.offset_of(span.start), view.offset_of(span.end)
                )
            if not placeholder:
                start = view.WordStartPosition(caret, True)
                end = view.WordEndPosition(caret, True)
                placeholder = view.GetTextRange(start, end)
            with wx.TextEntryDialog(self.frame, "New name:", "Rename Symbol", placeholder) as dlg:
                if dlg.ShowModal() != wx.ID_OK:
                    return
                new_name = dlg.GetValue().strip()
            if not new_name or new_name == placeholder:
                return
            fut2 = doc.manager.rename(doc.uri, _pos(pos), new_name)

            def renamed(edit: Any) -> None:
                if not edit:
                    self.frame.set_status_message("The language server made no changes")
                    return

                def done(ok: bool, failure: str | None, files: int) -> None:
                    if ok and self.frame:
                        self.frame.set_status_message(f"Renamed to {new_name} in {files} file(s)")
                    else:
                        self._edit_failed("Rename", failure)

                self.apply_workspace_edit(
                    edit,
                    root=doc.project.root,
                    snapshot=snapshot,
                    title=f"Rename {placeholder} \u2192 {new_name}" if placeholder else "Rename",
                    rerun=lambda: self.rename(view) if view else None,
                    on_done=done,
                )

            self._when_done(fut2, renamed, "Rename")

        self._when_done(fut, prepared, "Rename")

    # -- formatting -------------------------------------------------------------------------
    def format(self, view: EditorView, *, selection: bool = False) -> None:
        doc = self._doc(view)
        if doc is None:
            self.frame.set_status_message("No language server for this tab")
            return
        self._note_starting(doc)
        options = {"tabSize": view.GetTabWidth(), "insertSpaces": not view.GetUseTabs()}
        counter = view.change_counter
        if selection and view.GetSelectionStart() != view.GetSelectionEnd():
            rng = _range(view.pos_of(view.GetSelectionStart()), view.pos_of(view.GetSelectionEnd()))
            fut = doc.manager.range_formatting(doc.uri, rng, options)
        else:
            fut = doc.manager.formatting(doc.uri, options)

        def arrived(edits: Any) -> None:
            if not view:
                return
            if view.change_counter != counter:
                self.frame.set_status_message("Formatting skipped: the text changed meanwhile")
                return
            if not edits:
                self.frame.set_status_message("Already formatted")
                return
            apply_replacements(view, to_replacements(view, text_edits_from_lsp(edits)))
            self.frame.set_status_message("Formatted")

        self._when_done(fut, arrived, "Format")

    # -- code actions -----------------------------------------------------------------------
    def code_actions(self, view: EditorView) -> None:
        a, b = view.GetSelectionStart(), view.GetSelectionEnd()
        native = self.native(view, a, b) if self.native is not None else []
        native_items = [QuickItem(title, "quick fix", ("native", run)) for title, run in native]
        doc = self._doc(view)
        if doc is None:
            if not native_items:
                self.frame.set_status_message("No language server for this tab")
                return
            self._show(native_items, None, {})
            return
        self._note_starting(doc)
        snapshot = self.snapshot()  # the chosen action's edit must fit the text as it is now
        rng = _range(view.pos_of(a), view.pos_of(b))
        fut = doc.manager.code_actions(doc.uri, rng, None)

        def arrived(actions: Any) -> None:
            if not actions and not native_items:
                self.frame.set_status_message("No code actions here")
                return
            have = {it.text for it in native_items}  # a built-in action is not listed twice
            items = [
                QuickItem(
                    str(act.get("title", "?")),
                    str(act.get("kind", "") or ("command" if "command" in act else "")),
                    ("action", act),
                )
                for act in actions or []
                if str(act.get("title", "?")) not in have
            ]
            preferred = [i for i, it in enumerate(items) if it.payload[1].get("isPreferred")]
            if preferred:
                items.insert(0, items.pop(preferred[0]))
            self._show(native_items + items, doc, snapshot)

        def failed(f: Any) -> None:  # the server could not answer: the built-in actions still do
            if native_items and not f.cancelled() and f.exception() is not None:

                def show() -> None:
                    if self.frame:
                        self._show(native_items, None, {})

                self.frame.app.dispatcher.post(show)

        fut.add_done_callback(failed)
        self._when_done(fut, arrived, "Code actions", quiet=bool(native_items))

    def _show(
        self, items: list[QuickItem], doc: ViewDoc | None, snapshot: dict[str, tuple[int, int]]
    ) -> None:
        def chosen(it: QuickItem) -> None:
            kind, payload = it.payload
            if kind == "native":
                payload()
            elif doc is not None:
                self._run_action(doc, payload, snapshot)

        self.frame.quick_panel().show(items, chosen, placeholder="Code action")

    def _run_action(
        self, doc: ViewDoc, action: dict[str, Any], snapshot: dict[str, tuple[int, int]]
    ) -> None:
        if isinstance(action.get("command"), str):  # a bare Command
            fut = doc.manager.execute_command(action["command"], action.get("arguments"))
            self._when_done(fut, lambda _: None, "Command")
            return
        if "edit" not in action and "command" not in action and "data" in action:
            fut = doc.manager.code_action_resolve(action)
            self._when_done(
                fut, lambda resolved: self._perform_action(doc, resolved, snapshot), "Action"
            )
            return
        self._perform_action(doc, action, snapshot)

    def _perform_action(
        self, doc: ViewDoc, action: dict[str, Any], snapshot: dict[str, tuple[int, int]]
    ) -> None:
        def run_command() -> None:
            command = action.get("command")
            if isinstance(command, dict) and command.get("command"):
                fut = doc.manager.execute_command(command["command"], command.get("arguments"))
                self._when_done(fut, lambda _: None, "Command")

        edit = action.get("edit")
        if not edit:
            run_command()
            return

        def done(ok: bool, failure: str | None, _files: int) -> None:
            if ok and self.frame:
                run_command()  # the spec: the edit first, then the command
            else:
                self._edit_failed(str(action.get("title", "Code action")), failure)

        self.apply_workspace_edit(
            edit,
            root=doc.project.root,
            snapshot=snapshot,
            title=str(action.get("title", "")),
            rerun=self._rerun_code_actions,
            on_done=done,
        )

    def _rerun_code_actions(self) -> None:
        view = self.frame.active_view()
        if view is not None:
            self.code_actions(view)

    def _edit_failed(self, what: str, failure: str | None) -> None:
        """A stale edit is a status message (just run it again); anything else a dialog."""
        if not self.frame:
            return
        if failure == DECLINED:
            self.frame.set_status_message(f"{what}: not applied")
        elif failure is not None and failure.endswith(STALE):
            self.frame.set_status_message(f"{what}: {failure}")
        else:
            self.frame.show_error(f"{what} failed: {failure}")
