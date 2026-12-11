"""The GUI-thread side of the diagnostics provider (``docs/dev/review-assist.md``,
"Diagnostics").

The diagnostics stores (``ui/lsp/hub.py``: one per project; ``ui/lsp/bridge.py``: the extra
ones) are touched on the GUI thread only. :class:`DiagnosticsSource` is what reads them:

* :meth:`~DiagnosticsSource.snapshot` — an immutable :class:`Snapshot` of one file (its
  diagnostics, the open tab's buffer, whether a server looked at it);
* :meth:`~DiagnosticsSource.take` — the provider's async handle: runs ``snapshot`` on the GUI
  thread through the dispatcher and answers on the loop (never blocks either side);
* :meth:`~DiagnosticsSource.record` — the diagnostics when an agent checkpoint was taken, kept
  in memory (``Records``) to tell later which are new;
* :meth:`~DiagnosticsSource.stores_changed` — a store (or a tab's server) changed: **cheap**
  (a set lookup, once per edit — squiggles are shifted on every keystroke); only a file a diff
  tab asked about arms a debounce, and when it fires the snapshot of each such file is made
  again: the provider runs again only when one *really* differs.

It never opens a file in a language server.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections import OrderedDict
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from untitled3000.core.paths import path_key
from untitled3000.core.review.diagnostics import (
    MAX_RECORD_FILES,
    Record,
    Records,
    Snapshot,
)
from untitled3000.core.uris import uri_key
from untitled3000.services.lsp.uris import path_to_uri
from untitled3000.services.review.current import MAX_SIZE

if TYPE_CHECKING:
    from untitled3000.core.diagnostics import Diagnostic, DiagnosticStore

log = logging.getLogger(__name__)

#: seconds a store change waits (and collects further ones) before the files are looked at
DEBOUNCE = 0.5
#: seconds the loop waits for the GUI thread's snapshot
TAKE_TIMEOUT = 10.0
#: files remembered as "a diff tab asked about it"
MAX_WATCHED = 128


class DiagnosticsSource:
    """GUI thread, except :meth:`take` (any loop: it only posts and awaits)."""

    def __init__(self, app: Any, on_change: Callable[[], None] | None = None) -> None:
        self.app = app
        #: called (GUI thread) when a watched file's snapshot really changed
        self.on_change = on_change
        self.records = Records()
        #: store key of a file → (path, the snapshot the provider last got)
        self.watched: OrderedDict[str, tuple[Path, Snapshot]] = OrderedDict()
        self._timer: Any = None
        self.snapshots = 0  # snapshots made (tests)

    # -- the stores ---------------------------------------------------------------------
    def _extra_stores(self) -> list[DiagnosticStore]:
        stores: list[DiagnosticStore] = []
        for frame in list(getattr(self.app, "windows", ())):
            bridge = getattr(frame, "lsp", None) if frame else None
            for store in getattr(bridge, "extra_stores", ()):
                if not any(s is store for s in stores):
                    stores.append(store)
        return stores

    def _projects(self) -> list[Any]:
        return list(self.app.lsp.projects.values())

    # -- one file -----------------------------------------------------------------------
    def snapshot(
        self, path: Path, checkpoint: str | None = None, *, watch: bool = True
    ) -> Snapshot:
        """The state of ``path`` now. ``watch``: a provider asks (the buffer's text is taken
        and a later change re-runs it); False: only the comparison value."""
        self.snapshots += 1
        uri = path_to_uri(path)
        key = uri_key(uri)
        diags: list[Diagnostic] = []
        for proj in self._projects():
            diags += proj.store.get(uri)
        for store in self._extra_stores():
            diags += store.get(uri)
        view = self._view_of(path)
        stamp = text = None
        served = False
        syntax = None
        if view is not None:
            stamp = view.change_counter
            served = view.lsp_doc is not None
            syntax = view.buffer.syntax
            if watch and view.GetLength() <= MAX_SIZE:
                text = view.GetText()
        checked = bool(diags) or served
        hub = self.app.lsp
        wanted = False
        if not checked and view is None and hub.enabled():
            from untitled3000.core.syntax import detect_syntax

            syntax = detect_syntax(path, self.app.settings.get("files.associations") or {})
            wanted = hub.handles(syntax, path)
        before = None
        record = self.records.get(checkpoint) if checkpoint else None
        if record is not None:
            before = record.before(key)
        snap = Snapshot(tuple(diags), stamp, checked, wanted, text, before)
        if watch:
            self.watched[key] = (path, snap)
            self.watched.move_to_end(key)
            while len(self.watched) > MAX_WATCHED:
                self.watched.popitem(last=False)
        return snap

    def _view_of(self, path: Path) -> Any:
        found = None
        windows: list[Any] = list(getattr(self.app, "windows", ()))
        for frame in windows:
            if not frame:
                continue
            views: list[Any] = frame.all_views()
            for view in views:
                if view.buffer.path == path:
                    if view.lsp_doc is not None:
                        return view
                    found = found or view
        return found

    async def take(self, path: Path, checkpoint: str | None) -> Snapshot | None:
        """The provider's handle (loop thread): the snapshot made on the GUI thread; None when
        the GUI does not answer in :data:`TAKE_TIMEOUT` (closing)."""
        loop = asyncio.get_running_loop()
        done: asyncio.Future[Snapshot | None] = loop.create_future()

        def settle(value: Snapshot | None) -> None:
            if not done.done():
                done.set_result(value)

        def run() -> None:  # GUI thread
            try:
                value: Snapshot | None = self.snapshot(path, checkpoint)
            except Exception:
                log.exception("diagnostics snapshot of %s failed", path)
                value = None
            with contextlib.suppress(RuntimeError):  # the loop is gone
                loop.call_soon_threadsafe(settle, value)

        self.app.dispatcher.post(run)
        try:
            return await asyncio.wait_for(done, TAKE_TIMEOUT)
        except TimeoutError:
            return None

    # -- changes ------------------------------------------------------------------------
    def stores_changed(self, keys: set[str] | frozenset[str]) -> None:
        """Files (store keys) whose diagnostics or tab changed. Called on every edit of a file
        that has diagnostics: nothing but a lookup unless a diff tab asked about one."""
        if not self.watched or self._timer is not None:
            return
        if any(k in self.watched for k in keys):
            self._timer = self.app.dispatcher.call_later(DEBOUNCE, self._fire)

    def _fire(self) -> None:
        self._timer = None
        for _key, (path, old) in list(self.watched.items()):
            if self.snapshot(path, watch=False) != old:
                if self.on_change is not None:
                    self.on_change()
                return

    def forget(self) -> None:
        """Nothing is watched any more (the provider is off)."""
        self.watched.clear()
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    # -- checkpoints --------------------------------------------------------------------
    def record(self, checkpoint: str, root: Path) -> None:
        """An agent checkpoint was taken: keep the project's diagnostics of this moment."""
        proj = self.app.lsp.project_of(root)
        files: dict[str, tuple[Diagnostic, ...]] = {}
        stores = ([proj.store] if proj is not None else []) + self._extra_stores()
        for store in stores:
            for k, diags in store.snapshot().items():
                files[k] = files.get(k, ()) + diags
        if len(files) > MAX_RECORD_FILES:
            return  # too much to keep: no claim for this checkpoint
        checked = set(files)
        if proj is not None and proj.ready_at is not None and not proj.progress:
            checked.update(proj.docs)  # open files the servers had settled on
        self.records.add(path_key(root), checkpoint, Record(files, frozenset(checked)))
