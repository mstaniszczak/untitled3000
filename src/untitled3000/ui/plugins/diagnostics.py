"""The plugins' diagnostics (Plugin API 1.3.0): ``ctx.diagnostics(name)``.

One app-wide :class:`~untitled3000.core.diagnostics.DiagnosticStore` (``host.diagnostics``,
made with the first collection) holds every plugin's diagnostics, one *server* per
collection (``plugin:<plugin>/<name>``). It is an *extra store* of every window — like the
settings problems (``ui/settings_problems.py``): the LSP bridge paints it on the views of
its files (squiggles, gutter dots, hover, F8, edits move the ranges; ``ui/lsp/bridge.py``)
and counts it in the status field, the Problems pane lists it.

* A collection turns the plugin's character offsets / lines into the store's UTF-8 spans
  with ``core/plugin_marks.diagnostic_spans``: against the view's text, the open tab's text
  of a path, else the file read in the background (a newer ``set`` / ``clear`` of the same
  file wins over a read still on its way).
* Untitled tabs are ``untitled:<buffer id>``; their diagnostics go when the tab closes or
  is saved under a name.
* A collection is in the plugin's subscriptions: disposing it (or the plugin stopping)
  clears its server.
"""

from __future__ import annotations

import concurrent.futures
import logging
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING

from untitled3000 import api
from untitled3000.core.diagnostics import Diagnostic, DiagnosticStore, Severity
from untitled3000.core.disposable import Disposable
from untitled3000.core.events import BufferClosed, BufferSaved
from untitled3000.core.plugin_marks import (
    DiagItem,
    check_collection_name,
    check_diagnostic,
    diagnostic_spans,
)
from untitled3000.core.textpos import Pos, Span
from untitled3000.services.lsp.uris import path_to_uri, uri_key
from untitled3000.ui.lsp.bridge import UNTITLED, view_uri

if TYPE_CHECKING:
    from untitled3000.ui.editor.view import EditorView
    from untitled3000.ui.main_frame import MainFrame
    from untitled3000.ui.plugins.host import PluginHost
    from untitled3000.ui.plugins.wx_runtime import PluginRuntime

log = logging.getLogger(__name__)


def read_text(path: Path) -> str:
    """The file's text as the editor would open it (blocking: run it off the GUI thread)."""
    from untitled3000.core.textfile import read_text_file

    return read_text_file(path).text


class PluginDiagnostics:
    def __init__(self, host: PluginHost) -> None:
        self.host = host
        self.store = DiagnosticStore()
        self.collections: dict[tuple[str, str], _Collection] = {}
        self._subs: list[Disposable] = [
            host.app.bus.on(BufferClosed, self._on_closed, owner="plugin_diagnostics"),
            host.app.bus.on(BufferSaved, self._on_saved, owner="plugin_diagnostics"),
        ]
        for frame in host.app.windows:
            self.attach_window(frame)

    def attach_window(self, frame: MainFrame) -> None:
        """``frame`` paints, counts and lists the plugins' diagnostics."""
        if frame:
            frame.problems.add_store(self.store)
            frame.lsp.watch_store(self.store, counted=True)

    def collection(self, rt: PluginRuntime, name: str) -> _Collection:
        name = check_collection_name(name)
        key = (rt.name, name)
        c = self.collections.get(key)
        if c is not None and c.rt is rt and not c.disposed:
            return c
        c = self.collections[key] = _Collection(self, rt, name)
        rt.subscriptions.add(c.dispose)
        return c

    # -- untitled tabs ---------------------------------------------------------------------
    def _drop_untitled(self, buffer_id: int) -> None:
        uri = f"{UNTITLED}{buffer_id}"
        if self.store.get(uri):
            self.store.clear_uri(uri)

    def _on_closed(self, ev: BufferClosed) -> None:
        self._drop_untitled(ev.buffer_id)

    def _on_saved(self, ev: BufferSaved) -> None:
        self._drop_untitled(ev.buffer_id)  # an untitled tab saved under a name

    # -- lookups ---------------------------------------------------------------------------
    def open_view(self, path: Path) -> EditorView | None:
        """The tab of ``path`` in any window (None: not open)."""
        key = uri_key(path_to_uri(path))
        for frame in self.host.app.windows:
            if not frame:
                continue
            for view in frame.all_views():
                p = view.buffer.path
                if p is not None and uri_key(path_to_uri(p)) == key:
                    return view
        return None

    def close(self) -> None:
        for s in self._subs:
            s.dispose()
        self._subs.clear()


class _Collection(api.DiagnosticCollection):
    def __init__(self, owner: PluginDiagnostics, rt: PluginRuntime, name: str) -> None:
        self._owner = owner
        self.rt = rt
        self._name = name
        self.server = f"plugin:{rt.name}/{name}"
        self.disposed = False
        self._gen: dict[str, int] = {}  # uri key → generation (a read on its way is dropped)

    def __repr__(self) -> str:
        return f"<DiagnosticCollection {self.server}>"

    @property
    def name(self) -> str:
        return self._name

    @property
    def _store(self) -> DiagnosticStore:
        return self._owner.store

    def _live(self) -> bool:
        return not self.disposed and not self.rt.stopped

    # -- targets ---------------------------------------------------------------------------
    def _target(self, target: object) -> tuple[str, EditorView | None, Path | None]:
        """``(uri, open view or None, path or None)``."""
        from untitled3000.core.paths import normalize_path
        from untitled3000.ui.plugins.wx_view import WxView, widget_of

        if isinstance(target, WxView):
            ed = widget_of(target)  # RuntimeError: closed
            return view_uri(ed), ed, ed.buffer.path
        if isinstance(target, api.View):
            raise TypeError("target must be an api.View of this editor or a path")
        if not isinstance(target, str | Path):
            raise TypeError(f"target must be a View or a path, not {type(target).__name__}")
        path = Path(target)
        if not path.is_absolute():
            raise ValueError(f"target {str(target)!r} is not an absolute path")
        path = normalize_path(path)
        return path_to_uri(path), self._owner.open_view(path), path

    def _bump(self, uri: str) -> int:
        k = uri_key(uri)
        self._gen[k] = self._gen.get(k, 0) + 1
        return self._gen[k]

    # -- DiagnosticCollection --------------------------------------------------------------
    def set(self, target: api.View | Path | str, items: Sequence[api.Diagnostic]) -> None:
        if isinstance(items, str | bytes) or not isinstance(items, Sequence):
            raise TypeError("items must be a list of api.Diagnostic")
        checked = [self._check(d) for d in items]
        uri, view, path = self._target(target)
        if not self._live():
            return
        gen = self._bump(uri)
        if not checked:
            self._store.set(uri, self.server, [])
            return
        if view is not None:
            self._apply(uri, view.GetText(), checked)
            return
        if all(it.region is None for it in checked) or path is None:
            self._apply(uri, None, checked)
            return
        self._read_then_apply(uri, path, checked, gen)

    def clear(self, target: api.View | Path | str | None = None) -> None:
        if target is None:
            if self._live():
                self._gen = {k: g + 1 for k, g in self._gen.items()}
                self._store.clear_server(self.server)
            return
        uri, _view, _path = self._target(target)
        if self._live():
            self._bump(uri)
            self._store.set(uri, self.server, [])

    def dispose(self) -> None:
        if self.disposed:
            return
        self.disposed = True
        self._gen.clear()
        self._store.clear_server(self.server)
        key = (self.rt.name, self._name)
        if self._owner.collections.get(key) is self:
            del self._owner.collections[key]

    # -- internals -------------------------------------------------------------------------
    def _check(self, d: object) -> DiagItem:
        if not isinstance(d, api.Diagnostic):
            raise TypeError(f"an item must be an api.Diagnostic, not {type(d).__name__}")
        region = None
        if d.region is not None:
            if not isinstance(d.region, api.Region):
                raise TypeError(f"region must be an api.Region, not {type(d.region).__name__}")
            region = (d.region.a, d.region.b)
        return check_diagnostic(d.message, d.severity, region, d.line, d.source, d.code)

    def _apply(self, uri: str, text: str | None, items: list[DiagItem]) -> None:
        spans = diagnostic_spans(text, items)
        diags = [
            Diagnostic(
                Span(Pos(sl, sc), Pos(el, ec)),
                it.message,
                Severity(it.severity),
                source=it.source if it.source is not None else self._name,
                code=it.code,
                server=self.server,
            )
            for it, (sl, sc, el, ec) in zip(items, spans, strict=True)
        ]
        self._store.set(uri, self.server, diags)

    def _read_then_apply(self, uri: str, path: Path, items: list[DiagItem], gen: int) -> None:
        app = self._owner.host.app
        key = uri_key(uri)
        fut: concurrent.futures.Future[str] = app.runtime.run_blocking(read_text, path)

        def done(f: concurrent.futures.Future[str]) -> None:
            def apply() -> None:
                if not self._live() or self._gen.get(key) != gen:
                    return  # disposed, or a newer set / clear of this file
                view = self._owner.open_view(path)  # opened meanwhile: its text
                try:
                    text = view.GetText() if view is not None else f.result()
                except Exception as e:
                    self._owner.host.report(
                        self.rt.record, f"diagnostics {self._name}: cannot read {path}", e
                    )
                    return
                self._apply(uri, text, items)

            app.dispatcher.post(apply)

        fut.add_done_callback(done)


__all__ = ["PluginDiagnostics"]
