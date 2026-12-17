"""The requests the editor sends to language servers (completion, hover, definition,
rename, …), see :class:`~untitled3000.services.lsp.manager.LspManager`.

Each one picks the capable servers of the document's language (waiting for servers that are
still starting, flushing pending ``didChange``\\ s first), asks them, converts positions to
UTF-8 and combines the answers (:mod:`~untitled3000.services.lsp.routing`). Objects handed to
the UI remember which server produced them (``resolve`` requests, code action diagnostics).
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import Callable, Collection, Mapping, Sequence
from typing import Any, cast

from untitled3000.core.jsonrpc import ErrorCode, ResponseError
from untitled3000.services.lsp import capabilities as caps_mod
from untitled3000.services.lsp import convert
from untitled3000.services.lsp import types as T
from untitled3000.services.lsp.client import LanguageClient
from untitled3000.services.lsp.convert import PositionMapper
from untitled3000.services.lsp.mapping import Positions
from untitled3000.services.lsp.routing import first, gather
from untitled3000.services.lsp.servers import SWITCH_SOURCE_HEADER
from untitled3000.services.lsp.state import Doc, Origin, Server
from untitled3000.services.lsp.uris import uri_key

ORIGINS_LIMIT = 5000


class Requests:
    """The requests of one project's manager. Everything it needs of the manager is handed
    in: the open documents (``docs``, shared), lookups (``doc``, ``servers_for``,
    ``servers``), ``flush`` (send a document's pending changes), the stale-edit check, and
    ``timeout`` (read per request: it can be reconfigured)."""

    def __init__(
        self,
        *,
        docs: Mapping[str, Doc],
        doc: Callable[[str], Doc | None],
        servers_for: Callable[[str, str | None], list[Server]],
        servers: Callable[[], Mapping[str, Server]],
        flush: Callable[[Doc], None],
        pos: Positions,
        raise_if_stale: Callable[[Any], None],
        timeout: Callable[[], float],
    ) -> None:
        self._docs = docs
        self._doc = doc
        self._servers_for = servers_for
        self._get_servers = servers
        self._flush = flush
        self._pos = pos
        self._raise_if_stale = raise_if_stale
        self._get_timeout = timeout
        self._origins: OrderedDict[int, tuple[Any, Origin]] = OrderedDict()

    @property
    def _servers(self) -> Mapping[str, Server]:
        return self._get_servers()

    @property
    def _timeout(self) -> float:
        return self._get_timeout()

    async def _capable(self, uri: str | None, feature: str) -> list[tuple[Server, LanguageClient]]:
        """Servers for ``uri``'s language (all servers for workspace requests) that are ready
        and offer ``feature``; waits for servers that are still starting. Flushes pending
        changes (of ``uri``, or of all documents) last."""
        doc = self._doc(uri) if uri is not None else None
        if doc is not None:
            await self._settle(self._servers_for(doc.language_id, doc.uri))
            candidates = self._servers_for(doc.language_id, doc.uri)
        else:
            await self._settle(list(self._servers.values()))
            candidates = [s for s in self._servers.values() if s.client is not None]
        clients = [(s, s.client) for s in candidates if s.client is not None]
        ready = await asyncio.gather(*(self._wait_ready(c) for _s, c in clients))
        out = [
            (s, c)
            for (s, c), ok in zip(clients, ready, strict=True)
            if ok and s.client is c and c.supports(feature)
        ]
        self._flush_for(doc)
        return out

    async def _settle(self, servers: list[Server]) -> None:
        """Wait (at most ``request_timeout``) while the programs of ``servers`` are being
        looked up before their start (``Server.preparing``)."""
        loop = asyncio.get_running_loop()
        end = loop.time() + self._timeout
        while True:
            pending = [
                s.preparing for s in servers if s.preparing is not None and not s.preparing.done()
            ]
            left = end - loop.time()
            if not pending or left <= 0:
                return
            await asyncio.wait(pending, timeout=left)

    async def _wait_ready(self, client: LanguageClient) -> bool:
        """A starting server delays a request by at most ``request_timeout``."""
        try:
            return await asyncio.wait_for(client.wait_ready(), self._timeout)
        except TimeoutError:
            return False

    def _flush_for(self, doc: Doc | None) -> None:
        """Before a request: flush ``doc``, or every document for workspace requests."""
        for d in [doc] if doc is not None else list(self._docs.values()):
            self._flush(d)

    def _remember(self, converted: Any, origin: Origin) -> None:
        self._origins[id(converted)] = (converted, origin)
        while len(self._origins) > ORIGINS_LIMIT:
            self._origins.popitem(last=False)

    def _origin(self, obj: Any) -> Origin | None:
        hit = self._origins.get(id(obj))
        if hit is None or hit[0] is not obj:
            return None
        return hit[1]

    def _tdp(self, c: LanguageClient, uri: str, pos: T.Position) -> T.TextDocumentPositionParams:
        return {"textDocument": {"uri": uri}, "position": self._pos.from_utf8(c).pos(uri, pos)}

    # == request implementations ============================================================
    async def completion(
        self, uri: str, pos: T.Position, context: T.CompletionContext | None
    ) -> T.CompletionList | None:
        async def ask(srv: Server, c: LanguageClient) -> T.CompletionList | None:
            params = cast(T.CompletionParams, self._tdp(c, uri, pos))
            if context is not None:
                params["context"] = context
            raw = await c.request("textDocument/completion", params, timeout=self._timeout)
            lst = convert.normalize_completion(raw)
            if lst is None:
                return None
            out = await self._pos.to_utf8(c, lambda m: convert.completion_list(m, uri, lst))
            for conv, orig in zip(out["items"], lst["items"], strict=True):
                self._remember(conv, Origin(srv.name, c, uri, orig))
            return out

        servers = await self._capable(uri, "completion")
        return await first(servers, ask, lambda r: not r["items"], None)

    async def completion_resolve(self, item: T.CompletionItem) -> T.CompletionItem:
        origin = self._origin(item)
        if (
            origin is None
            or not origin.client.running
            or not origin.client.supports("completion_resolve")
        ):
            return item
        c = origin.client
        raw = await c.request("completionItem/resolve", origin.raw, timeout=self._timeout)
        if not isinstance(raw, dict):
            return item
        resolved = cast(T.CompletionItem, raw)
        out = await self._pos.to_utf8(c, lambda m: convert.completion_item(m, origin.uri, resolved))
        self._remember(out, Origin(origin.server, c, origin.uri, resolved))
        return out

    async def hover(self, uri: str, pos: T.Position) -> T.Hover | None:
        async def ask(srv: Server, c: LanguageClient) -> T.Hover | None:
            raw = await c.request(
                "textDocument/hover", self._tdp(c, uri, pos), timeout=self._timeout
            )
            if not isinstance(raw, dict) or "contents" not in raw:
                return None
            h = cast(T.Hover, raw)
            return await self._pos.to_utf8(c, lambda m: convert.hover(m, uri, h))

        servers = await self._capable(uri, "hover")
        return await first(servers, ask, _hover_empty, None)

    async def signature_help(
        self, uri: str, pos: T.Position, context: T.SignatureHelpContext | None
    ) -> T.SignatureHelp | None:
        async def ask(srv: Server, c: LanguageClient) -> T.SignatureHelp | None:
            params = cast(T.SignatureHelpParams, self._tdp(c, uri, pos))
            if context is not None:
                params["context"] = context
            raw = await c.request("textDocument/signatureHelp", params, timeout=self._timeout)
            if not isinstance(raw, dict):
                return None
            sh = cast(T.SignatureHelp, raw)
            return convert.signature_help(self._label_mapper(c, to_utf8=True), sh)

        servers = await self._capable(uri, "signature_help")
        return await first(servers, ask, lambda r: not r.get("signatures"), None)

    @staticmethod
    def _label_mapper(c: LanguageClient, *, to_utf8: bool) -> PositionMapper:
        return PositionMapper(c.encoding, to_utf8=to_utf8, lines=lambda _u, _n: None)

    async def locations(
        self,
        feature: str,
        method: str,
        uri: str,
        pos: T.Position,
        extra: dict[str, Any] | None = None,
    ) -> list[T.Location]:
        async def ask(srv: Server, c: LanguageClient) -> list[T.Location]:
            params: dict[str, Any] = {**self._tdp(c, uri, pos), **(extra or {})}
            raw = await c.request(method, params, timeout=self._timeout)
            return await self._pos.to_utf8(c, lambda m: convert.locations(m, raw))

        servers = await self._capable(uri, feature)
        return await first(servers, ask, lambda r: not r, [])

    async def prepare_rename(self, uri: str, pos: T.Position) -> T.PrepareRenameResult | None:
        async def ask(srv: Server, c: LanguageClient) -> T.PrepareRenameResult | None:
            if not c.supports("prepare_rename"):
                return {"defaultBehavior": True}
            raw = await c.request(
                "textDocument/prepareRename", self._tdp(c, uri, pos), timeout=self._timeout
            )
            return await self._pos.to_utf8(c, lambda m: convert.prepare_rename(m, uri, raw))

        servers = await self._capable(uri, "rename")
        return await first(servers, ask, lambda r: False, None)

    async def rename(self, uri: str, pos: T.Position, new_name: str) -> T.WorkspaceEdit | None:
        async def ask(srv: Server, c: LanguageClient) -> T.WorkspaceEdit | None:
            params = {**self._tdp(c, uri, pos), "newName": new_name}
            raw = await c.request("textDocument/rename", params, timeout=self._timeout)
            if not isinstance(raw, dict):
                return None
            edit = cast(T.WorkspaceEdit, raw)
            self._raise_if_stale(edit)
            return await self._pos.to_utf8(c, lambda m: convert.workspace_edit(m, edit))

        servers = await self._capable(uri, "rename")
        return await first(
            servers, ask, lambda r: not (r.get("changes") or r.get("documentChanges")), None
        )

    async def formatting(
        self, uri: str, rng: T.Range | None, options: T.FormattingOptions
    ) -> list[T.TextEdit]:
        feature = "formatting" if rng is None else "range_formatting"

        async def ask(srv: Server, c: LanguageClient) -> list[T.TextEdit] | None:
            params: dict[str, Any] = {"textDocument": {"uri": uri}, "options": options}
            method = "textDocument/formatting"
            if rng is not None:
                params["range"] = convert.range_(self._pos.from_utf8(c), uri, rng)
                method = "textDocument/rangeFormatting"
            raw = await c.request(method, params, timeout=self._timeout)
            if raw is None:
                return None
            return await self._pos.to_utf8(c, lambda m: convert.text_edits(m, uri, raw))

        servers = await self._capable(uri, feature)
        return await first(servers, ask, lambda r: not r, [])

    async def code_actions(
        self,
        uri: str,
        rng: T.Range,
        diagnostics: list[T.Diagnostic] | None,
        only: Sequence[str] | None,
        trigger_kind: int | None,
    ) -> list[T.CodeAction | T.Command]:
        key = uri_key(uri)

        async def ask(srv: Server, c: LanguageClient) -> list[T.CodeAction | T.Command]:
            m = self._pos.from_utf8(c)
            r = convert.range_(m, uri, rng)
            if diagnostics is None:
                diags = [d for d in srv.raw_diagnostics.get(key, []) if _overlaps(d["range"], r)]
            else:
                origins = srv.diag_origin.get(key, {})
                foreign = {
                    id(d)
                    for s in self._servers.values()
                    if s is not srv
                    for d, _raw in s.diag_origin.get(key, {}).values()
                }
                diags = []
                for d in diagnostics:
                    hit = origins.get(id(d))
                    if hit is not None and hit[0] is d:
                        diags.append(hit[1])
                    elif id(d) not in foreign:
                        diags.append(convert.diagnostic(m, uri, d))
            ctx: T.CodeActionContext = {"diagnostics": diags}
            if only:
                ctx["only"] = list(only)
            if trigger_kind is not None:
                ctx["triggerKind"] = trigger_kind
            params: T.CodeActionParams = {"textDocument": {"uri": uri}, "range": r, "context": ctx}
            raw = await c.request("textDocument/codeAction", params, timeout=self._timeout)
            out: list[T.CodeAction | T.Command] = []
            for item in raw if isinstance(raw, list) else []:
                if convert.is_command(item):
                    out.append(cast(T.Command, item))
                    self._remember(item, Origin(srv.name, c, uri, item))
                    continue
                action = cast(T.CodeAction, item)
                conv = await self._pos.to_utf8(
                    c, lambda mm, a=action: convert.code_action(mm, uri, a)
                )
                self._remember(conv, Origin(srv.name, c, uri, action))
                out.append(conv)
            return out

        servers = await self._capable(uri, "code_actions")
        return await gather(servers, ask)

    async def code_action_resolve(self, action: T.CodeAction) -> T.CodeAction:
        origin = self._origin(action)
        if (
            origin is None
            or not origin.client.running
            or not origin.client.supports("code_action_resolve")
        ):
            return action
        c = origin.client
        raw = await c.request("codeAction/resolve", origin.raw, timeout=self._timeout)
        if not isinstance(raw, dict):
            return action
        resolved = cast(T.CodeAction, raw)
        self._raise_if_stale(resolved.get("edit"))
        out = await self._pos.to_utf8(c, lambda m: convert.code_action(m, origin.uri, resolved))
        self._remember(out, Origin(origin.server, c, origin.uri, resolved))
        return out

    async def execute_command(self, command: str, arguments: list[Any] | None) -> Any:
        target: LanguageClient | None = None
        await self._settle(list(self._servers.values()))
        for srv in self._servers.values():
            c = srv.client
            if c is None or not await self._wait_ready(c) or not c.supports("execute_command"):
                continue
            if command in _commands_of(c):
                target = c
                break
        if target is None:
            raise ResponseError(ErrorCode.METHOD_NOT_FOUND, f"no server provides {command!r}")
        self._flush_for(None)  # commands usually act on documents
        params: T.ExecuteCommandParams = {"command": command}
        if arguments is not None:
            params["arguments"] = arguments
        return await target.request("workspace/executeCommand", params, timeout=self._timeout)

    async def document_symbols(
        self, uri: str
    ) -> list[T.DocumentSymbol] | list[T.SymbolInformation]:
        async def ask(
            srv: Server, c: LanguageClient
        ) -> list[T.DocumentSymbol] | list[T.SymbolInformation]:
            params: T.DocumentSymbolParams = {"textDocument": {"uri": uri}}
            raw = await c.request("textDocument/documentSymbol", params, timeout=self._timeout)
            return await self._pos.to_utf8(c, lambda m: convert.document_symbols(m, uri, raw))

        servers = await self._capable(uri, "document_symbols")
        empty: list[T.DocumentSymbol] = []
        return await first(servers, ask, lambda r: not r, empty)

    async def workspace_symbols(self, query: str) -> list[T.SymbolInformation | T.WorkspaceSymbol]:
        async def ask(
            srv: Server, c: LanguageClient
        ) -> list[T.SymbolInformation | T.WorkspaceSymbol]:
            params: T.WorkspaceSymbolParams = {"query": query}
            raw = await c.request("workspace/symbol", params, timeout=self._timeout)
            return await self._pos.to_utf8(c, lambda m: convert.workspace_symbols(m, raw))

        servers = await self._capable(None, "workspace_symbols")
        return await gather(servers, ask)

    async def switch_source_header(self, uri: str) -> str | None:
        doc = self._doc(uri)
        if doc is None:
            return None
        await self._settle(self._servers_for(doc.language_id, doc.uri))
        clients = [
            (s, s.client)
            for s in self._servers_for(doc.language_id, doc.uri)
            if s.client is not None and SWITCH_SOURCE_HEADER not in s.spec.disabled_features
        ]
        ready = await asyncio.gather(*(self._wait_ready(c) for _s, c in clients))
        servers = [
            (s, c) for (s, c), ok in zip(clients, ready, strict=True) if ok and s.client is c
        ]
        self._flush_for(doc)

        async def ask(srv: Server, c: LanguageClient) -> str | None:
            try:
                raw = await c.request(
                    "textDocument/switchSourceHeader", {"uri": uri}, timeout=self._timeout
                )
            except ResponseError as e:
                if e.code == ErrorCode.METHOD_NOT_FOUND:
                    return None
                raise
            return self._pos.ui_uri(raw) if isinstance(raw, str) and raw else None

        return await first(servers, ask, lambda r: not r, None)

    async def custom(
        self,
        uri: str,
        method: str,
        params: Mapping[str, Any] | None,
        *,
        server: str | None,
        owned: Collection[str],
        pos: T.Position | None,
        timeout: float | None,
        text_document: bool = True,
    ) -> tuple[str, Any, str]:
        """A plugin's request (``ctx.lsp.request``, API 1.8.0): ``(server, raw result,
        position encoding)``. ``server`` None = the first of ``owned`` serving ``uri``.
        ``text_document`` False: ``params`` are sent as they are (no ``textDocument``).
        Raises :class:`LookupError` (no such server / file), ``ResponseError``,
        ``TimeoutError``."""
        limit = self._timeout if timeout is None else max(0.0, timeout)
        async with asyncio.timeout(limit):  # the whole call: settle, ready, the answer
            return await self._custom(uri, method, params, server, owned, pos, text_document)

    async def _custom(
        self,
        uri: str,
        method: str,
        params: Mapping[str, Any] | None,
        server: str | None,
        owned: Collection[str],
        pos: T.Position | None,
        text_document: bool = True,
    ) -> tuple[str, Any, str]:
        doc = self._doc(uri)
        if doc is None:
            raise LookupError("the file is not open in a language server")
        await self._settle(self._servers_for(doc.language_id, doc.uri))
        candidates = self._servers_for(doc.language_id, doc.uri)
        if server is not None:
            srv = next((s for s in candidates if s.name == server), None)
            if srv is None:
                raise LookupError(f"the language server {server} does not serve this file")
        else:
            srv = next((s for s in candidates if s.name in owned), None)
            if srv is None:
                raise LookupError("no language server of this plugin serves this file")
        off = caps_mod.method_disabled(method, srv.spec.disabled_features)
        if off is not None:
            raise LookupError(f"{method} is disabled for {srv.name} (disabled_features: {off})")
        c = srv.client
        if c is None or not await self._wait_ready(c) or srv.client is not c:
            raise LookupError(f"the language server {srv.name} is not running")
        self._flush_for(doc)
        out: dict[str, Any] = dict(params or {})
        if text_document and method.startswith("textDocument/"):
            out.setdefault("textDocument", {"uri": uri})
        if pos is not None:
            out["position"] = self._pos.from_utf8(c).pos(uri, pos)
        raw = await c.request(method, out, timeout=None)
        return srv.name, raw, c.encoding


def _hover_empty(h: T.Hover) -> bool:
    c = h.get("contents")
    if isinstance(c, dict):
        return not c.get("value")
    return not c


def _overlaps(a: T.Range, b: T.Range) -> bool:
    def key(p: T.Position) -> tuple[int, int]:
        return p["line"], p["character"]

    return key(a["start"]) <= key(b["end"]) and key(b["start"]) <= key(a["end"])


def _commands_of(c: LanguageClient) -> set[str]:
    out = set((c.capabilities.get("executeCommandProvider") or {}).get("commands") or [])
    for reg in c.registrations.values():
        if reg.get("method") == "workspace/executeCommand":
            opts = reg.get("registerOptions") or {}
            out.update(opts.get("commands") or [])
    return out
