"""Pull diagnostics (``textDocument/diagnostic``) for the servers configured for them
(``lsp.servers.*.pull_diagnostics``; TypeScript 7 never publishes the diagnostics of a source
file), see :class:`~untitled3000.services.lsp.manager.LspManager`.

Only such a server is told ``textDocument.diagnostic`` in ``initialize``
(:func:`~untitled3000.services.lsp.capabilities.initialize_params`): announcing pull to every
server would make basedpyright stop publishing the diagnostics of files that are not open.

* After ``didOpen`` and every ``didChange`` of a document the server has open, its
  diagnostics are asked for (with the provider's ``identifier`` and the last ``resultId`` as
  ``previousResultId``). One request per (server, document): a newer one cancels the one
  still running (``$/cancelRequest``), each has the manager's request timeout.
* A ``full`` report is delivered like a published list, tagged with the document version it
  was asked for; ``unchanged`` keeps what is shown. An answer for an older version, a
  document the server no longer has open or an earlier process of the server is dropped.
* The server cancelled it (``ServerCancelled`` unless ``retriggerRequest`` is false,
  ``ContentModified``, e.g. while it loads the project): asked again after
  :data:`RETRY_DELAYS`. Other errors are logged; the next change asks again.
* ``interFileDependencies``: a change of one document also asks again for the server's other
  open documents, once typing pauses (:attr:`dependents_delay`).
* ``workspace/diagnostic/refresh``: every open document is asked for again, from scratch.

The per-server state (``Server.pull_result_ids``, ``pull_tasks``, ``pull_dependents``)
belongs to one process of the server: :meth:`DiagnosticPulls.forget` drops it when the
process goes (crash, stop, restart, trust change).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Coroutine, Mapping
from typing import Any, cast

from untitled3000.core.jsonrpc import ResponseError
from untitled3000.services.lsp import types as T
from untitled3000.services.lsp.client import LanguageClient
from untitled3000.services.lsp.state import Doc, Server

log = logging.getLogger(__name__)

#: seconds to wait before asking again after the server cancelled a pull
RETRY_DELAYS: tuple[float, ...] = (0.5, 1.0, 2.0, 4.0)
_RETRY_CODES = frozenset({T.LSPErrorCodes.ServerCancelled, T.LSPErrorCodes.ContentModified})

type Deliver = Callable[[Server, LanguageClient, T.PublishDiagnosticsParams], None]
type Spawn = Callable[[Coroutine[Any, Any, Any]], asyncio.Task[Any]]


class DiagnosticPulls:
    """Pull diagnostics of one project's manager: ``docs`` are its open documents (by key),
    ``deliver`` takes a full report as a published list, ``spawn`` runs a task on the
    manager's loop, ``timeout`` / ``dependents_delay`` give the current request timeout and
    pause before the other documents are asked for (seconds)."""

    def __init__(
        self,
        *,
        loop: asyncio.AbstractEventLoop,
        docs: Mapping[str, Doc],
        deliver: Deliver,
        spawn: Spawn,
        timeout: Callable[[], float],
        dependents_delay: Callable[[], float],
    ) -> None:
        self._loop = loop
        self._docs = docs
        self._deliver = deliver
        self._spawn = spawn
        self._timeout = timeout
        self.dependents_delay = dependents_delay

    @staticmethod
    def provider(srv: Server, client: LanguageClient) -> T.DiagnosticOptions | None:
        """The server's ``diagnosticProvider`` when diagnostics are pulled from it."""
        if not srv.spec.pull_diagnostics or not client.supports("diagnostics"):
            return None
        provider = client.capabilities.get("diagnosticProvider")
        if not provider:
            return None
        return provider if isinstance(provider, dict) else cast(T.DiagnosticOptions, {})

    def pull(self, srv: Server, client: LanguageClient, doc: Doc, *, edited: bool = False) -> None:
        """Ask for the diagnostics of ``doc`` as it is now; ``edited``: after a change (the
        documents that depend on it are asked for too, when the server says they can)."""
        provider = self.provider(srv, client)
        if provider is None:
            return
        old = srv.pull_tasks.pop(doc.key, None)
        if old is not None:
            old.cancel()
        task = self._spawn(self._pull(srv, client, doc, provider))
        srv.pull_tasks[doc.key] = task
        task.add_done_callback(lambda t, key=doc.key: _drop_task(srv, key, t))
        if edited and provider.get("interFileDependencies"):
            if srv.pull_dependents is not None:
                srv.pull_dependents.cancel()
            srv.pull_dependents = self._loop.call_later(
                self.dependents_delay(), self._pull_others, srv, client, doc.key
            )

    def refresh(self, srv: Server, client: LanguageClient) -> None:
        """``workspace/diagnostic/refresh``: ask again for every open document."""
        srv.pull_result_ids.clear()
        for key in list(srv.opened):
            doc = self._docs.get(key)
            if doc is not None:
                self.pull(srv, client, doc)

    def closed(self, srv: Server, key: str) -> bool:
        """The server closed the document: stop asking. True when its diagnostics came from
        a pull (nobody publishes an empty list for it: the caller clears them)."""
        task = srv.pull_tasks.pop(key, None)
        if task is not None:
            task.cancel()
        return srv.pull_result_ids.pop(key, None) is not None

    @staticmethod
    def forget(srv: Server) -> None:
        """The server's process is gone: its result ids mean nothing to the next one."""
        for task in srv.pull_tasks.values():
            task.cancel()
        srv.pull_tasks.clear()
        srv.pull_result_ids.clear()
        if srv.pull_dependents is not None:
            srv.pull_dependents.cancel()
            srv.pull_dependents = None

    # -- internals ------------------------------------------------------------------------
    def _pull_others(self, srv: Server, client: LanguageClient, changed: str) -> None:
        srv.pull_dependents = None
        if srv.client is not client:
            return
        for key in list(srv.opened):
            doc = self._docs.get(key)
            if key != changed and doc is not None:
                self.pull(srv, client, doc)

    def _current(self, srv: Server, client: LanguageClient, doc: Doc, version: int) -> bool:
        return (
            self._docs.get(doc.key) is doc
            and doc.version == version
            and srv.client is client
            and doc.key in srv.opened
        )

    async def _pull(
        self, srv: Server, client: LanguageClient, doc: Doc, provider: T.DiagnosticOptions
    ) -> None:
        version = doc.version
        for delay in (*RETRY_DELAYS, None):
            params: T.DocumentDiagnosticParams = {"textDocument": {"uri": doc.uri}}
            identifier = provider.get("identifier")
            if identifier:
                params["identifier"] = identifier
            previous = srv.pull_result_ids.get(doc.key)
            if previous:
                params["previousResultId"] = previous
            try:
                report = await client.request(
                    "textDocument/diagnostic", params, timeout=self._timeout()
                )
            except ResponseError as e:
                if delay is None or not _should_retry(e):
                    log.debug("LSP %s: textDocument/diagnostic failed: %s", srv.name, e)
                    return
                await asyncio.sleep(delay)
                if not self._current(srv, client, doc, version):
                    return
                continue
            except asyncio.CancelledError:
                raise
            except Exception as e:  # timeout / the server went away: the next change asks again
                log.debug("LSP %s: textDocument/diagnostic failed: %s", srv.name, e)
                return
            self._answered(srv, client, doc, version, report)
            return

    def _answered(
        self, srv: Server, client: LanguageClient, doc: Doc, version: int, report: Any
    ) -> None:
        if not isinstance(report, dict) or not self._current(srv, client, doc, version):
            return
        rep = cast(T.DocumentDiagnosticReport, report)
        result_id = rep.get("resultId")
        srv.pull_result_ids[doc.key] = result_id if isinstance(result_id, str) else ""
        if rep.get("kind") != "full":
            return  # "unchanged": what is shown is still right
        items = rep.get("items")
        published: T.PublishDiagnosticsParams = {
            "uri": doc.uri,
            "diagnostics": list(items) if isinstance(items, list) else [],
            "version": version,
        }
        self._deliver(srv, client, published)


def _should_retry(e: ResponseError) -> bool:
    if e.code not in _RETRY_CODES:
        return False
    if e.code == T.LSPErrorCodes.ServerCancelled and isinstance(e.data, dict):
        return e.data.get("retriggerRequest") is not False
    return True


def _drop_task(srv: Server, key: str, task: asyncio.Task[Any]) -> None:
    if srv.pull_tasks.get(key) is task:
        del srv.pull_tasks[key]
