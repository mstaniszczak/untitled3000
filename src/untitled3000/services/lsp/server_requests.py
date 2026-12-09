"""Requests language servers send to the editor (``workspace/applyEdit``,
``window/showMessageRequest``, ``workspace/diagnostic/refresh``),
see :class:`~untitled3000.services.lsp.manager.LspManager`. The first two are answered by
the UI through the event sink (a reply callback in the event); a refresh asks the server
again for its diagnostics (:mod:`~untitled3000.services.lsp.pull`)."""

from __future__ import annotations

import asyncio
import functools
import logging
from collections.abc import Callable
from typing import Any, cast

from untitled3000.core.jsonrpc import ErrorCode, ResponseError
from untitled3000.services.lsp import convert
from untitled3000.services.lsp import types as T
from untitled3000.services.lsp.client import LanguageClient
from untitled3000.services.lsp.events import ApplyEditRequest, LspEvent, ShowMessageRequest, once
from untitled3000.services.lsp.mapping import Positions
from untitled3000.services.lsp.state import Doc, Server
from untitled3000.services.lsp.uris import uri_to_path

log = logging.getLogger(__name__)


class ServerRequests:
    """Answers the server-initiated requests of one project's manager: ``doc`` looks an open
    document up by URI, ``emit`` hands an event to the sink, ``pos`` converts positions,
    ``refresh_diagnostics`` asks a server again for the diagnostics of its open documents
    (a no-op for servers whose diagnostics are not pulled)."""

    def __init__(
        self,
        *,
        loop: asyncio.AbstractEventLoop,
        emit: Callable[[LspEvent], None],
        doc: Callable[[str], Doc | None],
        pos: Positions,
        refresh_diagnostics: Callable[[Server, LanguageClient], None] = lambda srv, c: None,
    ) -> None:
        self._loop = loop
        self._emit = emit
        self._doc = doc
        self._pos = pos
        self._refresh_diagnostics = refresh_diagnostics

    async def handle(self, srv: Server, client: LanguageClient, method: str, params: Any) -> Any:
        """Answer a request ``client`` (the running client of ``srv``) sent to us."""
        if method == "workspace/diagnostic/refresh":
            self._refresh_diagnostics(srv, client)
            return None
        if method == "workspace/applyEdit":
            return await self._apply_edit(srv, client, cast(T.ApplyWorkspaceEditParams, params))
        if method == "window/showMessageRequest":
            smr = cast(T.ShowMessageRequestParams, params)
            fut: asyncio.Future[Any] = self._loop.create_future()
            reply = once(functools.partial(self._reply_threadsafe, fut))
            self._emit(
                ShowMessageRequest(
                    srv.name,
                    smr.get("type", 3),
                    smr.get("message", ""),
                    list(smr.get("actions") or []),
                    _reply=lambda action: reply(action),
                )
            )
            return await fut
        raise ResponseError(ErrorCode.METHOD_NOT_FOUND, f"unsupported request: {method}")

    async def _apply_edit(
        self, srv: Server, client: LanguageClient, params: T.ApplyWorkspaceEditParams
    ) -> T.ApplyWorkspaceEditResult:
        raw = params.get("edit") or {}
        stale = self.stale(raw)
        if stale is not None:  # computed for text the server no longer has: never shown
            log.info("LSP %s: workspace/applyEdit refused: %s", srv.name, stale)
            return {"applied": False, "failureReason": stale}
        edit = await self._pos.to_utf8(client, lambda m: convert.workspace_edit(m, raw))
        stale = self.stale(raw)  # typing went on while files were read for the conversion
        if stale is not None:
            return {"applied": False, "failureReason": stale}
        stamps: dict[str, int | None] = {}
        for uri in _edit_uris(raw):
            doc = self._doc(uri)
            if doc is not None:  # the text the server has (typing not yet sent is newer)
                stamps[self._pos.ui_uri(uri)] = doc.synced_stamp
        fut: asyncio.Future[Any] = self._loop.create_future()
        reply = once(functools.partial(self._reply_threadsafe, fut))

        def answer(applied: bool, failure: str | None = None) -> None:
            res: T.ApplyWorkspaceEditResult = {"applied": bool(applied)}
            if failure:
                res["failureReason"] = failure
            reply(res)

        self._emit(
            ApplyEditRequest(srv.name, edit, params.get("label"), stamps=stamps, _reply=answer)
        )
        return await fut

    def raise_if_stale(self, edit: Any) -> None:
        reason = self.stale(edit)
        if reason is not None:
            raise StaleEditError(reason)

    def stale(self, edit: Any) -> str | None:
        """Why ``edit`` (as the server sent it) does not fit the open documents' text: a
        ``TextDocumentEdit`` for a version other than the document's current one (or with
        edits not yet sent to the server), or a document out of sync. None: it fits (or
        names no versions)."""
        if not isinstance(edit, dict):
            return None
        for uri in _edit_uris(edit):
            doc = self._doc(uri)
            if doc is not None and doc.desynced:
                return f"{_name(uri)}: the language server's copy is out of sync — run it again"
        for ch in edit.get("documentChanges") or []:
            if not isinstance(ch, dict) or "kind" in ch:
                continue
            td = ch.get("textDocument") or {}
            version = td.get("version")
            doc = self._doc(str(td.get("uri", "")))
            if doc is None or not isinstance(version, int) or isinstance(version, bool):
                continue  # not open (the file on disk is meant) or no version given
            if version != doc.version:
                return f"{_name(doc.uri)}: the file changed — run it again"
        return None

    def _reply_threadsafe(self, fut: asyncio.Future[Any], value: Any) -> None:
        def settle() -> None:
            if not fut.done():
                fut.set_result(value)

        try:
            self._loop.call_soon_threadsafe(settle)
        except RuntimeError:
            log.debug("LSP reply after loop shutdown dropped")


def _edit_uris(edit: Any) -> list[str]:
    """The documents a raw ``WorkspaceEdit`` changes with text edits."""
    if not isinstance(edit, dict):
        return []
    out = [str(u) for u in (edit.get("changes") or {})]
    for ch in edit.get("documentChanges") or []:
        if isinstance(ch, dict) and "kind" not in ch:
            out.append(str((ch.get("textDocument") or {}).get("uri", "")))
    return out


def _name(uri: str) -> str:
    path = uri_to_path(uri)
    return path.name if path is not None and path.name else uri


class StaleEditError(Exception):
    """A server's edit was computed for another version of a document than the one open
    now (``TextDocumentEdit.version``): applying it would damage the text."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.message = reason
