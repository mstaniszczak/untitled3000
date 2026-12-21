"""Document symbols for the Outline pane and Goto Anything ``@``.

One per window. Sources, asked in turn until one answers with symbols: the plugins' outline
providers that ``prefer`` it (``ctx.outline_provider``, API 1.9.0), the language server
(``documentSymbol``) when the LSP bridge provides them, the other plugin providers, and the
outline of our own (``core.symbols.python_outline``, Markdown). Results are cached per
view and text version (``EditorView.change_counter``); computing runs off the GUI thread
(``ast.parse`` takes ~20 ms for 5000 lines; a plugin's provider has a thread of its own).
"""

from __future__ import annotations

import concurrent.futures
import logging
from collections.abc import Callable, Collection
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


# syntaxes with an outline of our own (no language server needed)
_OWN_OUTLINES: dict[str, Callable[[str], list[Symbol]]] = {
    "python": python_outline,
    "markdown": _markdown_outline,
}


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
        self._cache: dict[int, tuple[object, int, list[Symbol], str]] = {}  # … and its syntax
        # id(document) → (version, callbacks, view, syntax) of the request on its way
        self._pending: dict[int, tuple[int, list[SymbolsCallback], EditorView, str]] = {}
        # syntax → counter, bumped when the outline providers for it change: a chain started
        # before is dropped (``providers_changed`` asks again)
        self._generations: dict[str, int] = {}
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
        return hit[2] if hit[3] == view.buffer.syntax else None

    def latest(self, view: EditorView) -> list[Symbol]:
        """Last known symbols, possibly for an older version of the text."""
        doc = _document(view)
        hit = self._cache.get(id(doc))
        return hit[2] if hit is not None and hit[0] is doc else []

    def plugin_entries(self, view: EditorView) -> list[Any]:
        """The plugins' outline providers for ``view`` (``[]`` at once without any),
        ``prefer`` ones first (API 1.9.0)."""
        host = getattr(self.frame.app, "plugins", None)
        if host is None:
            return []
        found = host.provider_hub.entries("outline", view, self.frame.project_root)
        return [e for e in found if e.prefer] + [e for e in found if not e.prefer]

    def supports(self, view: EditorView) -> bool:
        return (
            view.buffer.syntax in _OWN_OUTLINES
            or getattr(view, "lsp_doc", None) is not None
            or bool(self.plugin_entries(view))
        )

    def request(self, view: EditorView, callback: SymbolsCallback | None = None) -> None:
        """Compute symbols for the view's current text; ``callback`` on the GUI thread.

        The sources are asked one after the other until one answers with symbols: the
        plugins' outline providers that ``prefer`` it, the language server, the other
        providers, our own outline (Python, Markdown). A source that fails or answers with
        nothing hands over to the next. Every callback is called once, unless the view is
        closed: when the text or the syntax changed meanwhile, the new one is asked for."""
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
        syntax = view.buffer.syntax
        pending = self._pending.get(key)
        if pending is not None and pending[0] == version and pending[3] == syntax:
            if callback is not None:
                pending[1].append(callback)
            return
        waiting = list(pending[1]) if pending is not None else []  # asked for an older text:
        if callback is not None:  # the new answer serves them too (the old one is dropped)
            waiting.append(callback)
        self._pending[key] = (version, waiting, view, syntax)
        generation = self._generations.get(syntax, 0)

        large = view.is_large()
        own = _OWN_OUTLINES.get(syntax) if not large else None
        entries = self.plugin_entries(view) if not large else []
        text = view.GetText() if own is not None or entries else ""

        def own_outline() -> concurrent.futures.Future[Any] | None:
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

        def from_server() -> concurrent.futures.Future[Any] | None:
            return self.lsp(view) if self.lsp is not None else None

        def from_plugin(entry: Any) -> Callable[[], concurrent.futures.Future[Any] | None]:
            def ask() -> concurrent.futures.Future[Any] | None:
                runner = self.frame.app.plugins.provider_hub.outlines
                return runner.ask(entry, doc, text, syntax, view.buffer.path)

            return ask

        ahead = [from_plugin(e) for e in entries if e.prefer]
        after = [from_plugin(e) for e in entries if not e.prefer]
        sources = [*ahead, from_server, *after, own_outline]

        def advance(i: int) -> None:
            """Ask source ``i`` (or the next that has anything to ask); GUI thread."""
            if generation != self._generations.get(syntax, 0):
                return  # the providers changed meanwhile: ``providers_changed`` asked again
            while i < len(sources):
                try:
                    fut = sources[i]()
                except Exception:  # a source that raises is skipped, the next one is asked
                    log.exception("document symbols: source %d failed", i)
                    fut = None
                if fut is not None:
                    fut.add_done_callback(lambda f, i=i: finished(f, i))
                    return
                i += 1
            self._deliver(view, version, syntax, [])

        def finished(f: concurrent.futures.Future[Any], i: int) -> None:
            """Source ``i`` answered (any thread)."""
            try:
                symbols = f.result() or []
            except Exception:
                log.debug("document symbols failed", exc_info=True)
                symbols = []
            dispatcher = self.frame.app.dispatcher
            if symbols:
                dispatcher.post(
                    lambda: self._deliver_if_current(view, version, syntax, generation, symbols)
                )
            else:
                dispatcher.post(lambda: advance(i + 1))

        advance(0)

    def _deliver_if_current(
        self, view: EditorView, version: int, syntax: str, generation: int, symbols: list[Symbol]
    ) -> None:
        if generation == self._generations.get(syntax, 0):
            self._deliver(view, version, syntax, symbols)

    def providers_changed(self, syntaxes: Collection[str]) -> None:
        """A plugin's outline provider for ``syntaxes`` came or went (API 1.9.0): forget the
        cached outlines of the tabs of those syntaxes, drop answers still on their way, ask
        again for what was waiting and refresh the Outline pane if it shows such a tab."""

        def covered(syntax: str) -> bool:
            return syntax in syntaxes

        for syntax in syntaxes:
            self._generations[syntax] = self._generations.get(syntax, 0) + 1
        for key in [k for k, hit in self._cache.items() if covered(hit[3])]:
            del self._cache[key]
        waiting = [(k, v) for k, v in self._pending.items() if covered(v[3])]
        for key, _ in waiting:
            del self._pending[key]
        for _key, (_version, callbacks, view, _syntax) in waiting:
            if view:
                for cb in callbacks or [None]:
                    self.request(view, cb)
        outline = getattr(self.frame, "outline", None)
        shown = getattr(outline, "view", None)
        if outline is not None and shown is not None and covered(shown.buffer.syntax):
            outline.refresh()

    def _deliver(self, view: EditorView, version: int, syntax: str, symbols: list[Symbol]) -> None:
        doc = _document(view)
        key = id(doc)
        view = live_view(view) or view  # the tab may have moved to another window meanwhile
        pending = self._pending.get(key)
        callbacks: list[SymbolsCallback] = []
        if pending is not None and pending[0] == version and pending[3] == syntax:
            callbacks = pending[1]
            del self._pending[key]
        if view and (version != view.change_counter or syntax != view.buffer.syntax):
            # an answer for an older text never replaces (or ends as) a newer one; nobody
            # may have asked again since: do it for those who still wait for an answer
            for cb in callbacks:
                self.request(view, cb)
            return
        if not view:  # closed meanwhile
            self._cache.pop(key, None)
            return
        self._cache[key] = (doc, version, symbols, syntax)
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
