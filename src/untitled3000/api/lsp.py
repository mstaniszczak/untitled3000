"""Requests to language servers (Plugin API 1.8.0): :attr:`untitled3000.api.PluginContext.lsp`.
Re-exported by :mod:`untitled3000.api`; author guide: ``docs/dev/language-packs.md``,
"Language server requests".

A plugin sends a request to a running server — a server's own extension
(clangd's ``textDocument/switchSourceHeader``, whose parameters are ``{"uri": …}``) or a
standard request the editor has no command for — and gets the answer as it is::

    params = {"uri": ctx.lsp.uri(view, server="clangd")}
    ctx.lsp.request(
        view, "textDocument/switchSourceHeader", params, server="clangd", text_document=False
    ).then(lambda r: r.result and window.open_file(Path.from_uri(r.result)))

This module is part of the plugin API contract (it imports only the standard library).
"""

from __future__ import annotations

import abc
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from untitled3000.api import View
    from untitled3000.api.host import Pending

__all__ = ["Lsp", "LspError", "LspResponse", "LspServerInfo", "PositionEncoding"]

type PositionEncoding = Literal["utf-8", "utf-16", "utf-32"]


class LspError(RuntimeError):
    """A request failed: the server answered with an error (``code`` from it, e.g.
    ``-32601`` = it does not know the method), no running server serves the file, the
    file is not open in a server, the view was closed, the method is disabled for the
    server (``disabled_features``), or it timed out (``code`` ``None``). Added in API
    1.8.0."""

    def __init__(self, message: str, code: int | None = None) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True, slots=True)
class LspResponse:
    """A server's answer: ``server`` (its name), ``result`` (the JSON answer as it is;
    ``None`` for ``null``) and ``position_encoding`` — the encoding of the positions in
    ``result`` (``"utf-16"`` unless the server chose another). URIs in it are the
    server's. Added in API 1.8.0."""

    server: str
    result: Any
    position_encoding: PositionEncoding = "utf-16"


@dataclass(frozen=True, slots=True)
class LspServerInfo:
    """A running language server of a file: its ``name`` and ``disabled_features`` (the
    user's ``lsp.servers.<name>.disabled_features``: feature names such as ``"hover"`` or
    ``"switch_source_header"``, or request methods; a request they switch off fails with
    :class:`LspError`). Added in API 1.8.0."""

    name: str
    disabled_features: tuple[str, ...] = ()


class Lsp(abc.ABC):
    """The language servers of a view's file — GUI thread only, like the rest of the API
    (another thread gets ``RuntimeError``). Added in API 1.8.0."""

    @abc.abstractmethod
    def servers(self, view: View) -> list[LspServerInfo]:
        """The running servers for ``view``'s file, highest priority first."""

    @abc.abstractmethod
    def uri(self, view: View, server: str | None = None) -> str:
        """The URI of ``view``'s file as the server ``server`` sees it (``None``: the
        servers of the file) — for parameters the editor does not fill in itself (e.g.
        ``{"uri": …}`` of clangd's ``textDocument/switchSourceHeader``). Raises
        :class:`LspError` when the file is not open in a language server, or ``server`` is
        not one of its running servers."""

    @abc.abstractmethod
    def request(
        self,
        view: View,
        method: str,
        params: Mapping[str, Any] | None = None,
        *,
        server: str | None = None,
        position: int | None = None,
        timeout: float | None = None,
        text_document: bool = True,
    ) -> Pending[LspResponse]:
        """Send the request ``method`` for ``view``'s file and get the answer.

        * ``server``: a server name; ``None`` = the first running server of **this plugin**
          (its own ``lsp_servers``) for the file. The server must serve the file.
        * ``params``: a JSON object; for a ``textDocument/…`` method
          ``"textDocument": {"uri": …}`` is added unless it has one (the file as the server
          knows it), and with ``position`` (a character offset into ``view.text()``) a
          ``"position"`` in the server's encoding.
        * ``text_document=False``: ``params`` are sent exactly as given — nothing is added
          (for methods whose parameters have another shape; use :meth:`uri` for the file's
          URI). ``position`` cannot be combined with it (``ValueError``).
        * The view's pending changes reach the server first and a starting server is
          waited for — all within ``timeout`` seconds (``None``: ``lsp.request_timeout_s``;
          ``0`` fails unless the answer is there at once).
        * A method the server's ``disabled_features`` switch off (by feature name, e.g.
          ``textDocument/switchSourceHeader`` by ``switch_source_header``, or by method)
          fails with :class:`LspError`.
          A request to one of the editor's own servers goes through the same queue as the
          editor's requests.
        * Requests only: ``initialize``, ``shutdown``, ``exit``, methods starting with
          ``$/`` and the notifications the editor owns (``…/did…``, ``…/will…``) raise
          ``ValueError`` at once.

        Failures arrive as :class:`LspError`."""
