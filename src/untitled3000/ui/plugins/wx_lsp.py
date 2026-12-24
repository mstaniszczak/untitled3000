"""``ctx.lsp`` (Plugin API 1.8.0): a plugin's requests to the language servers of a view's
file, through the view's LSP manager (``LspManager.custom_request``)."""

from __future__ import annotations

import concurrent.futures
import threading
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, cast

from untitled3000 import api
from untitled3000.core.jsonrpc import ResponseError
from untitled3000.core.pack_tools import PACK_SERVERS
from untitled3000.ui.plugins.facade import expose
from untitled3000.ui.plugins.wx_positions import to_byte

if TYPE_CHECKING:
    from untitled3000.ui.editor.view import EditorView
    from untitled3000.ui.plugins.wx_runtime import PluginRuntime

#: requests the editor owns (document sync, lifecycle): never sent for a plugin
_OWN_METHODS = frozenset({"initialize", "initialized", "shutdown", "exit"})


def refused_method(method: Any) -> str | None:
    """Why ``method`` cannot be sent by a plugin, or None. Refused: lifecycle requests
    (``initialize``, ``shutdown``, ``exit``) and ``$/`` methods, which belong to the editor,
    and any method whose last segment starts with ``did`` or ``will`` — the document /
    workspace notifications the editor sends itself and the requests tied to them
    (``willSaveWaitUntil``, ``willRenameFiles`` …), which would act on text or files behind
    the editor's back."""
    if not isinstance(method, str) or not method:
        return "the method must be a non-empty string"
    if method in _OWN_METHODS or method.startswith("$/"):
        return f"{method} belongs to the editor"
    last = method.rsplit("/", 1)[-1]
    if last.startswith(("did", "will")):
        return f"{method} is a notification or request the editor handles itself"
    return None


def _gui_only(what: str) -> None:
    if threading.current_thread() is not threading.main_thread():
        raise RuntimeError(f"ctx.lsp.{what} is called on the GUI thread only")


class WxLsp(api.Lsp):
    def __init__(self, rt: PluginRuntime) -> None:
        self._rt = rt

    @staticmethod
    def _editor(view: api.View) -> EditorView | None:
        ed = getattr(view, "_ed", None)
        return cast("EditorView | None", ed) if ed else None

    def servers(self, view: api.View) -> list[api.LspServerInfo]:
        _gui_only("servers")
        ed = self._editor(view)
        doc = ed.lsp_doc if ed is not None and view.is_alive else None
        if doc is None:
            return []
        return [
            api.LspServerInfo(name, tuple(sorted(off)))
            for name, off in doc.manager.running_servers(doc.language, doc.uri)
        ]

    def uri(self, view: api.View, server: str | None = None) -> str:
        _gui_only("uri")
        ed = self._editor(view)
        doc = ed.lsp_doc if ed is not None and view.is_alive else None
        if doc is None:
            raise api.LspError("the file is not open in a language server")
        if server is not None and server not in {
            name for name, _off in doc.manager.running_servers(doc.language, doc.uri)
        }:
            raise api.LspError(f"the language server {server} does not serve this file")
        return doc.uri  # no server runs behind a path mapping: every one sees this URI

    def request(
        self,
        view: api.View,
        method: str,
        params: Mapping[str, Any] | None = None,
        *,
        server: str | None = None,
        position: int | None = None,
        timeout: float | None = None,
        text_document: bool = True,
    ) -> api.Pending[api.LspResponse]:
        from untitled3000.ui.plugins.host_services import PendingResult

        _gui_only("request")
        why = refused_method(method)
        if why is not None:
            raise ValueError(f"ctx.lsp.request: {why}")
        if params is not None and not isinstance(params, Mapping):
            raise ValueError("ctx.lsp.request: params must be a JSON object")
        if position is not None and not text_document:
            raise ValueError("ctx.lsp.request: position needs text_document=True")
        pending: PendingResult[api.LspResponse] = PendingResult(self._rt, f"LSP {method}")
        ed = self._editor(view)
        doc = ed.lsp_doc if ed is not None and view.is_alive else None
        if ed is None or doc is None:
            pending.set_exception(api.LspError("the file is not open in a language server"))
            return expose(pending)
        pos = None
        if position is not None:
            byte = to_byte(ed, position)
            line = ed.LineFromPosition(byte)
            pos = {"line": line, "character": byte - ed.PositionFromLine(line)}
        owned = [
            name
            for name, o in PACK_SERVERS.snapshot().items()
            if o.value.plugin == self._rt.record.name
        ]
        fut = doc.manager.custom_request(
            doc.uri,
            method,
            dict(params) if params is not None else None,
            server=server,
            owned=owned,
            position=pos,
            timeout=timeout,
            text_document=text_document,
        )

        def done(f: concurrent.futures.Future[tuple[str, Any, str]]) -> None:
            if f.cancelled():
                pending.set_exception(api.LspError("the request was cancelled"))
                return
            exc = f.exception()
            if exc is None:
                name, raw, enc = f.result()
                enc = enc if enc in ("utf-8", "utf-16", "utf-32") else "utf-16"
                pending.set_result(api.LspResponse(name, raw, cast(api.PositionEncoding, enc)))
            elif isinstance(exc, ResponseError):
                pending.set_exception(api.LspError(exc.message, exc.code))
            elif isinstance(exc, TimeoutError):
                pending.set_exception(api.LspError(f"{method}: no answer in time"))
            else:
                pending.set_exception(api.LspError(str(exc) or type(exc).__name__))

        fut.add_done_callback(done)
        return expose(pending)
