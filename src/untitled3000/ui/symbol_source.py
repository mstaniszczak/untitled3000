"""Document symbols for the Outline pane and Goto Anything ``@``.

One per window. Symbols come from the language server (``documentSymbol``) when the LSP
bridge provides them, otherwise from an outline of our own (Python, Markdown, PHP). For PHP
our own outline comes first (``_PREFER_OWN``): it has visibility and full signatures, which
the PHP servers do not report, and needs no server. A server that fails or answers with no
symbols at all falls back to our own outline too. Results
are cached per view and text version (``EditorView.change_counter``); computing runs off
the GUI thread (``ast.parse`` takes ~20 ms for 5000 lines).
"""

from __future__ import annotations

import concurrent.futures
import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from untitled3000.core.document import live_view
from untitled3000.core.symbols import Symbol, python_outline

if TYPE_CHECKING:
    from untitled3000.ui.editor.view import EditorView
    from untitled3000.ui.main_frame import MainFrame

log = logging.getLogger(__name__)

SymbolsCallback = Callable[["EditorView", list[Symbol]], None]
# LSP hook: returns a future of symbols, or None when no server handles the view
LspSymbols = Callable[["EditorView"], "concurrent.futures.Future[list[Symbol] | None] | None"]


def _markdown_outline(text: str) -> list[Symbol]:
    from untitled3000.core.markdown.outline import markdown_outline

    return markdown_outline(text)


def _php_outline(text: str) -> list[Symbol]:
    from untitled3000.core.php_outline import php_outline

    return php_outline(text)


# syntaxes with an outline of our own (no language server needed)
_OWN_OUTLINES: dict[str, Callable[[str], list[Symbol]]] = {
    "python": python_outline,
    "markdown": _markdown_outline,
    "php": _php_outline,
}
# syntaxes whose own outline is used even when a language server could answer
_PREFER_OWN = frozenset({"php"})


def _document(view: EditorView) -> object:
    """What the caches are keyed by: the view's document owner (the view itself for a
    stand-in without one)."""
    return getattr(view, "owner", view)


class SymbolSource:
    def __init__(self, frame: MainFrame) -> None:
        self.frame = frame
        self.lsp: LspSymbols | None = None  # set by the LSP bridge
        # keyed by the document (``view.owner``, core/document.py: a tab moved to another
        # window keeps its symbols): id(document) → (document, version, symbols); the
        # document is kept to rule out a reused id
        self._cache: dict[int, tuple[object, int, list[Symbol]]] = {}
        self._pending: dict[int, tuple[int, list[SymbolsCallback]]] = {}
        # id(document) → (document, syntax, hash of the text, symbols) of the last own
        # outline: the same text again (an undo, typing and deleting) is not parsed again
        self._parsed: dict[int, tuple[object, str, int, list[Symbol]]] = {}
        self.listeners: list[SymbolsCallback] = []  # every fresh result (Outline pane)

    def cached(self, view: EditorView) -> list[Symbol] | None:
        """Symbols for the view's current text if known (may be ``None`` → call request)."""
        doc = _document(view)
        hit = self._cache.get(id(doc))
        if hit is None or hit[0] is not doc or hit[1] != view.change_counter:
            return None
        return hit[2]

    def latest(self, view: EditorView) -> list[Symbol]:
        """Last known symbols, possibly for an older version of the text."""
        doc = _document(view)
        hit = self._cache.get(id(doc))
        return hit[2] if hit is not None and hit[0] is doc else []

    def supports(self, view: EditorView) -> bool:
        return view.buffer.syntax in _OWN_OUTLINES or getattr(view, "lsp_doc", None) is not None

    def request(self, view: EditorView, callback: SymbolsCallback | None = None) -> None:
        """Compute symbols for the view's current text; ``callback`` on the GUI thread."""
        current = live_view(view)  # never the retired view of a moved tab: its text is ""
        if current is None:
            return
        view = current
        version = view.change_counter
        cached = self.cached(view)
        if cached is not None:
            if callback is not None:
                callback(view, cached)
            return
        doc = _document(view)
        key = id(doc)
        pending = self._pending.get(key)
        if pending is not None and pending[0] == version:
            if callback is not None:
                pending[1].append(callback)
            return
        self._pending[key] = (version, [callback] if callback is not None else [])

        own = _OWN_OUTLINES.get(view.buffer.syntax) if not view.is_large() else None
        text = view.GetText() if own is not None else ""

        syntax = view.buffer.syntax

        def fallback() -> concurrent.futures.Future[Any] | None:
            if own is None:
                return None
            outline = own
            digest = hash(text)
            last = self._parsed.get(key)
            if last is not None and last[0] is doc and last[1:3] == (syntax, digest):
                done_now: concurrent.futures.Future[Any] = concurrent.futures.Future()
                done_now.set_result(last[3])
                return done_now

            def parse() -> list[Symbol]:
                symbols = outline(text)
                self._parsed[key] = (doc, syntax, digest, symbols)
                return symbols

            return self.frame.app.runtime.run_blocking(parse)

        def done(f: concurrent.futures.Future[Any], *, lsp: bool) -> None:
            try:
                symbols = f.result() or []
            except Exception:
                log.debug("document symbols failed", exc_info=True)
                symbols = []
                failed = True
            else:
                failed = False
            if lsp and (failed or not symbols):
                alt = fallback()  # server failed or found nothing: our own outline
                if alt is not None:
                    alt.add_done_callback(lambda g: done(g, lsp=False))
                    return
            self.frame.app.dispatcher.post(lambda: self._deliver(view, version, symbols))

        hook = None if own is not None and syntax in _PREFER_OWN else self.lsp
        fut = hook(view) if hook is not None else None
        if fut is not None:
            fut.add_done_callback(lambda f: done(f, lsp=True))
            return
        fut = fallback()
        if fut is None:
            self._deliver(view, version, [])
            return
        fut.add_done_callback(lambda f: done(f, lsp=False))

    def _deliver(self, view: EditorView, version: int, symbols: list[Symbol]) -> None:
        doc = _document(view)
        key = id(doc)
        view = live_view(view) or view  # the tab may have moved to another window meanwhile
        pending = self._pending.get(key)
        callbacks: list[SymbolsCallback] = []
        if pending is not None and pending[0] == version:
            callbacks = pending[1]
            del self._pending[key]
        if not view:  # closed meanwhile
            self._cache.pop(key, None)
            return
        self._cache[key] = (doc, version, symbols)
        for cb in [*callbacks, *self.listeners]:
            try:
                cb(view, symbols)
            except Exception:
                log.exception("symbols callback failed")

    def forget(self, view: EditorView) -> None:
        key = id(_document(view))
        self._cache.pop(key, None)
        self._pending.pop(key, None)
        self._parsed.pop(key, None)
