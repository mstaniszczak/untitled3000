r"""The Claude Code tools, answered from the editor (GUI thread).

Every path ``claude`` sends goes through the call's ``PathMapper`` (``ToolCall.host_path``)
and every path we send back through ``ToolCall.target_path`` — Linux paths for a WSL
target. The answers follow ``services/claude_bridge/protocol.py``.

The tools act on the bridge's workspace: the one shown, or a parked one (its tabs are
still open, so the read-only tools answer from them; opening a file there is refused
politely and the user is told).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from untitled3000.core.async_bridge import run_async
from untitled3000.core.events import BufferSaved
from untitled3000.core.paths import PathNotMappable, normalize_path, path_key
from untitled3000.services.claude_bridge import protocol as P

if TYPE_CHECKING:
    from untitled3000.services.claude_bridge.server import Bridge, ToolCall, ToolReply
    from untitled3000.ui.bridge.service import ClaudeBridgeService
    from untitled3000.ui.editor.view import EditorView
    from untitled3000.ui.main_frame import MainFrame

log = logging.getLogger(__name__)

OPEN_TIMEOUT = 20.0  # seconds for a file to open (read + tab)
SAVE_TIMEOUT = 15.0

type Handler = Callable[["Bridge", "ToolCall", "ToolReply"], None]


class EditorTools:
    def __init__(self, frame: MainFrame, service: ClaudeBridgeService) -> None:
        self.frame = frame
        self.service = service
        self._handlers: dict[str, Handler] = {
            P.OPEN_FILE: self.open_file,
            P.OPEN_DIFF: self.open_diff,
            P.GET_CURRENT_SELECTION: self.get_current_selection,
            P.GET_LATEST_SELECTION: self.get_latest_selection,
            P.GET_OPEN_EDITORS: self.get_open_editors,
            P.GET_WORKSPACE_FOLDERS: self.get_workspace_folders,
            P.GET_DIAGNOSTICS: self.get_diagnostics,
            P.CHECK_DOCUMENT_DIRTY: self.check_document_dirty,
            P.SAVE_DOCUMENT: self.save_document,
            P.CLOSE_TAB: self.close_tab,
            P.CLOSE_ALL_DIFF_TABS: self.close_all_diff_tabs,
        }

    def dispatch(self, bridge: Bridge, call: ToolCall, reply: ToolReply) -> None:
        handler = self._handlers.get(call.name)
        if handler is None:
            reply(P.ToolError(f"Tool not found: {call.name}", code=P.METHOD_NOT_FOUND))
            return
        try:
            handler(bridge, call, reply)
        except PathNotMappable as e:
            reply(P.ToolError(f"Path not reachable from the editor: {e}"))

    # -- the workspace of a bridge ----------------------------------------------------------
    def shown(self, bridge: Bridge) -> bool:
        return self.service.is_shown(bridge)

    def views(self, bridge: Bridge) -> list[EditorView]:
        """Editor tabs of the bridge's workspace (shown or parked)."""
        frame = self.frame
        if self.shown(bridge):
            return frame.views()
        ws = frame.workspace.warm.get(_session_key(bridge.project_root))
        if ws is None or ws.notebook is None:
            return []
        nb = ws.notebook
        out = []
        for i in range(nb.GetPageCount()):
            view = getattr(nb.GetPage(i), "view", None)
            if view is not None:
                out.append(view)
        return out

    def find_view(self, bridge: Bridge, path: Path) -> EditorView | None:
        key = path_key(normalize_path(path))
        return next(
            (v for v in self.views(bridge) if v.buffer.path and path_key(v.buffer.path) == key),
            None,
        )

    def _background(self, bridge: Bridge, what: str) -> None:
        self.frame.set_status_message(
            f"Claude Code in {bridge.project_root.name} {what} — switch to that project", 10
        )

    # -- openFile ---------------------------------------------------------------------------
    def open_file(self, bridge: Bridge, call: ToolCall, reply: ToolReply) -> None:
        args = call.arguments
        path = call.host_path(args["filePath"])
        shown_path = call.target_path(path)
        front = bool(args.get("makeFrontmost", True))
        if not self.shown(bridge):
            self._background(bridge, f"opened {path.name}")
            reply(P.opened_file(shown_path, f"Opened file in the background: {shown_path}"))
            return
        done = [False]

        def arrived(view: EditorView) -> None:
            if done[0]:
                return
            done[0] = True
            message = _select(view, args)
            if front:
                reply(P.opened_file(shown_path, message))
            else:
                reply(P.opened_file_details(shown_path, view.buffer.syntax, view.GetLineCount()))

        frame = self.frame
        # select (show) the tab, but leave the keyboard focus in the terminal Claude runs in
        if frame.find_view(path) is not None or frame.lazy.find(normalize_path(path)) is not None:
            frame.open_file(path, focus=False, select=front, then=arrived)
            return

        def checked(kind: str) -> None:
            if kind != "file":
                done[0] = True
                what = "a folder" if kind == "dir" else "not found"
                reply(P.ToolError(f"File {what}: {shown_path}"))
                return
            frame.open_file(path, focus=False, select=front, then=arrived)

            def too_late() -> None:
                if not done[0]:
                    done[0] = True
                    reply(P.ToolError(f"Could not open {shown_path}"))

            self.frame.app.dispatcher.call_later(OPEN_TIMEOUT, too_late)

        self._stat(path, checked)

    def _stat(self, path: Path, then: Callable[[str], None]) -> None:
        def kind() -> str:
            if path.is_file():
                return "file"
            return "dir" if path.is_dir() else "missing"

        async def work() -> str:
            return await asyncio.get_running_loop().run_in_executor(None, kind)

        app = self.frame.app
        run_async(
            app.runtime, app.dispatcher, work(), on_done=then, on_error=lambda e: then("missing")
        )

    # -- openDiff and the diff tabs ---------------------------------------------------------
    def open_diff(self, bridge: Bridge, call: ToolCall, reply: ToolReply) -> None:
        self.service.diffs.open(bridge, call, reply)

    def close_tab(self, bridge: Bridge, call: ToolCall, reply: ToolReply) -> None:
        self.service.diffs.close_tab(bridge, str(call.arguments["tab_name"]))
        reply(P.tab_closed())

    def close_all_diff_tabs(self, bridge: Bridge, call: ToolCall, reply: ToolReply) -> None:
        reply(P.closed_all_diffs(self.service.diffs.close_all(bridge)))

    # -- selections -------------------------------------------------------------------------
    def get_current_selection(self, bridge: Bridge, call: ToolCall, reply: ToolReply) -> None:
        sel = self.service.current_selection() if self.shown(bridge) else None
        if sel is None:
            sel = self.service.latest.get(self.service.bridge_key(bridge))
        payload = self.service.selection_payload(call.target_path, sel) if sel else None
        reply(P.selection_result(payload, none_message="No active editor found"))

    def get_latest_selection(self, bridge: Bridge, call: ToolCall, reply: ToolReply) -> None:
        sel = self.service.latest.get(self.service.bridge_key(bridge))
        payload = self.service.selection_payload(call.target_path, sel) if sel else None
        reply(P.selection_result(payload, none_message="No selection available"))

    # -- editors / workspace ----------------------------------------------------------------
    def get_open_editors(self, bridge: Bridge, call: ToolCall, reply: ToolReply) -> None:
        frame = self.frame
        active = frame.active_view() if self.shown(bridge) else None
        tabs: list[dict[str, Any]] = []
        for view in self.views(bridge):
            b = view.buffer
            if b.path is None:
                continue
            try:
                target = call.target_path(b.path)
            except PathNotMappable:
                continue
            tab: dict[str, Any] = {
                "uri": P.file_uri(target),
                "isActive": view is active,
                "isPinned": False,
                "isPreview": bool(getattr(view, "is_preview", False)),
                "isDirty": bool(view.dirty),
                "label": b.path.name,
                "groupIndex": 0,
                "viewColumn": 1,
                "isGroupActive": True,
                "fileName": target,
                "languageId": b.syntax,
                "lineCount": view.GetLineCount(),
                "isUntitled": False,
            }
            if view is active:
                sel = self.service.current_selection(view)
                if sel is not None:
                    tab["selection"] = {
                        "start": P.position(*sel.start),
                        "end": P.position(*sel.end),
                        "isReversed": view.GetCurrentPos() < view.GetAnchor(),
                    }
            tabs.append(tab)
        if self.shown(bridge):  # restored tabs not built yet are open editors too
            for ph in frame.lazy.placeholders():
                p = ph.state.path
                if p is None:
                    continue
                try:
                    target = call.target_path(p)
                except PathNotMappable:
                    continue
                tabs.append(
                    {
                        "uri": P.file_uri(target),
                        "isActive": False,
                        "isPinned": False,
                        "isPreview": False,
                        "isDirty": bool(ph.dirty),
                        "label": Path(p).name,
                        "groupIndex": 0,
                        "viewColumn": 1,
                        "isGroupActive": True,
                        "fileName": target,
                        "languageId": ph.state.syntax,
                        "isUntitled": False,
                    }
                )
        reply(P.json_result({"tabs": tabs}))

    def get_workspace_folders(self, bridge: Bridge, call: ToolCall, reply: ToolReply) -> None:
        root = bridge.project_root
        target = call.target_path(root)
        folder = {"name": root.name, "uri": P.file_uri(target), "path": target}
        reply(P.json_result({"success": True, "folders": [folder], "rootPath": target}))

    # -- diagnostics ------------------------------------------------------------------------
    def get_diagnostics(self, bridge: Bridge, call: ToolCall, reply: ToolReply) -> None:
        from untitled3000.core.uris import is_file_uri, uri_to_path

        store = None
        lsp = getattr(self.frame, "lsp", None)
        if lsp is not None:
            proj = lsp.hub.project_of(bridge.project_root)
            store = proj.store if proj is not None else None
        wanted: str | None = None
        uri = call.arguments.get("uri")
        if uri:
            wanted = path_key(call.host_path(str(uri)))
        files: list[dict[str, Any]] = []
        by_path = {  # one pass over the tabs, not one per diagnosed file (W-28)
            path_key(v.buffer.path): v for v in self.views(bridge) if v.buffer.path
        }
        for u in store.uris() if store is not None else []:
            if not is_file_uri(u):
                continue
            host = normalize_path(uri_to_path(u))
            if wanted is not None and path_key(host) != wanted:
                continue
            try:
                target = call.target_path(host)
            except PathNotMappable:
                continue
            assert store is not None
            view = by_path.get(path_key(normalize_path(host)))
            items = [_diagnostic(d, view) for d in store.get(u)]
            if items:
                files.append({"uri": P.file_uri(target), "diagnostics": items})
        reply(P.json_result(files))

    # -- dirty / save -----------------------------------------------------------------------
    def check_document_dirty(self, bridge: Bridge, call: ToolCall, reply: ToolReply) -> None:
        given = str(call.arguments["filePath"])
        view = self.find_view(bridge, call.host_path(given))
        if view is None:
            reply(P.failure(f"Document not open: {given}"))
            return
        reply(
            P.json_result(
                {
                    "success": True,
                    "filePath": call.target_path(view.buffer.path or given),
                    "isDirty": bool(view.dirty),
                    "isUntitled": False,
                }
            )
        )

    def save_document(self, bridge: Bridge, call: ToolCall, reply: ToolReply) -> None:
        given = str(call.arguments["filePath"])
        view = self.find_view(bridge, call.host_path(given))
        if view is None:
            reply(P.failure(f"Document not open: {given}"))
            return
        shown_path = call.target_path(view.buffer.path or given)
        if not view.dirty:
            reply(
                P.json_result(
                    {
                        "success": True,
                        "filePath": shown_path,
                        "saved": False,
                        "message": "Document has no unsaved changes",
                    }
                )
            )
            return
        app = self.frame.app
        buffer_id = view.buffer.id
        state: dict[str, Any] = {"done": False}

        def finish(ok: bool) -> None:
            if state["done"]:
                return
            state["done"] = True
            state["sub"].dispose()
            if ok:
                reply(
                    P.json_result(
                        {
                            "success": True,
                            "filePath": shown_path,
                            "saved": True,
                            "message": "Document saved successfully",
                        }
                    )
                )
            else:
                reply(P.failure(f"Could not save {shown_path}"))

        def saved(ev: BufferSaved) -> None:
            if ev.buffer_id == buffer_id:
                finish(True)

        state["sub"] = app.bus.on(BufferSaved, saved, owner="claude-bridge")
        if not self.frame.save_view(view, reason="auto"):
            finish(False)
            return
        app.dispatcher.call_later(SAVE_TIMEOUT, lambda: finish(False))


# == helpers ===================================================================================
def _session_key(root: Path) -> str:
    from untitled3000.core.session import session_key

    return session_key(root)


def _byte_offset(text: str, index: int) -> int:
    return len(text[:index].encode("utf-8"))


def _select(view: EditorView, args: dict[str, Any]) -> str | None:
    """Apply openFile's selection arguments; the answer's message (None = default)."""
    start_line = args.get("startLine")
    end_line = args.get("endLine")
    start_text = args.get("startText")
    end_text = args.get("endText")
    to_eol = bool(args.get("selectToEndOfLine"))
    a = b = None
    message: str | None = None
    if start_line is not None or end_line is not None:
        first = int(start_line or 1) - 1
        last = int(end_line or start_line or 1) - 1
        last_line = view.GetLineCount() - 1
        first = min(first, last_line)
        last = max(first, min(last, last_line))
        a = view.PositionFromLine(first)
        b = view.GetLineEndPosition(last) if end_line is not None else a
        message = (
            f"Opened file and selected lines {first + 1} to {last + 1}"
            if end_line is not None
            else f"Opened file and positioned at line {first + 1}"
        )
    elif start_text:
        text = view.GetText()
        i = text.find(start_text)
        if i < 0:
            return f'Opened file, but text "{start_text}" not found'
        a = _byte_offset(text, i)
        b = a + len(start_text.encode("utf-8"))
        message = f'Opened file and selected text "{start_text}"'
        if end_text:
            j = text.find(end_text, i + len(start_text))
            if j >= 0:
                b = _byte_offset(text, j + len(end_text))
                message = f'Opened file and selected text from "{start_text}" to "{end_text}"'
            else:
                message = f'Opened file and positioned at "{start_text}" (end text not found)'
        if to_eol:
            b = view.GetLineEndPosition(view.LineFromPosition(b))
    if a is None or b is None:
        return message
    view.EnsureVisibleEnforcePolicy(view.LineFromPosition(a))
    view.set_selections([(a, b)])
    view.VerticalCentreCaret()
    return message


_SEVERITY = {1: "Error", 2: "Warning", 3: "Info", 4: "Hint"}


def _diagnostic(d: Any, view: EditorView | None) -> dict[str, Any]:
    """A diagnostic as Claude Code expects it (``character`` in UTF-16 units when the file
    is open in the editor, else the store's UTF-8 byte columns)."""
    from untitled3000.core.positions import from_utf8

    def pos(p: Any) -> dict[str, int]:
        col = p.col
        if view is not None and p.line < view.GetLineCount():
            start = view.PositionFromLine(p.line)
            text = view.GetTextRange(start, view.GetLineEndPosition(p.line))
            col = from_utf8(text, p.col, "utf-16")
        return P.position(p.line, col)

    out: dict[str, Any] = {
        "message": d.message,
        "severity": _SEVERITY.get(int(d.severity), "Info"),
        "range": {"start": pos(d.range.start), "end": pos(d.range.end)},
    }
    if d.source:
        out["source"] = d.source
    code = d.code_text
    if code:
        out["code"] = code
    return out
