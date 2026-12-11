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
  tab asked about arms a debounce, and when it fires the snapshot of each file a diff tab
  still shows is made again: the provider runs again only when one *really* differs (and the
  new snapshot is then the one compared with, so one change is one run).

The marks are what the stores hold, the same as the squiggles of the editor. The claim "new"
needs more: the record of a checkpoint says which servers had checked the text of that moment
(``LspManager.checked_by``), and nothing is claimed for a file when one that has diagnostics now
had not. Only an open document can be checked and clean; of a closed one only diagnostics count.

It never opens a file in a language server.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import logging
import weakref
from collections import OrderedDict
from collections.abc import Callable, Iterable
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


class _Text(str):
    """A buffer's text with the change counter it was taken at; held weakly by the source, so
    it lives while a run uses it (several tabs, several providers) and not longer."""

    stamp: int = -1


def _dedupe(diags: Iterable[Diagnostic]) -> list[Diagnostic]:
    """One of each ``(source, code, message, range)``: two project stores holding the same
    file report the same problem twice."""
    seen: set[tuple[Any, ...]] = set()
    out: list[Diagnostic] = []
    for d in diags:
        k = (d.source, d.code_text, d.message, d.range)
        if k not in seen:
            seen.add(k)
            out.append(d)
    return out


class DiagnosticsSource:
    """GUI thread, except :meth:`take` (any loop: it only posts and awaits)."""

    def __init__(self, app: Any, on_change: Callable[[], None] | None = None) -> None:
        self.app = app
        #: called (GUI thread) when a watched file's snapshot really changed
        self.on_change = on_change
        self.records = Records()
        #: store key of a file → (path, the snapshot last given / compared, without text)
        self.watched: OrderedDict[str, tuple[Path, Snapshot]] = OrderedDict()
        self._fresh: set[str] = set()  # watched since the last pass (its tab may not be up yet)
        self._texts: weakref.WeakValueDictionary[str, _Text] = weakref.WeakValueDictionary()
        self._timer: Any = None
        self.snapshots = 0  # snapshots made (tests)
        self.texts = 0  # buffer texts taken (tests)

    # -- the stores ---------------------------------------------------------------------
    def _extra_stores(self) -> list[DiagnosticStore]:
        stores: list[DiagnosticStore] = []
        windows: list[Any] = list(getattr(self.app, "windows", ()))
        for frame in windows:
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
        view = self._view_of(path)
        doc = getattr(view, "lsp_doc", None) if view is not None else None
        diags: list[Diagnostic] = []
        checked = False
        if doc is not None:  # the project that owns the document: no other store's copy
            proj = doc.project
            diags += proj.store.get(uri)
            checked = bool(diags) or bool(proj.manager.checked_by(doc.uri))
        else:
            for proj in self._projects():
                diags += proj.store.get(uri)
            checked = bool(diags)
        for store in self._extra_stores():
            extra = store.get(uri)
            checked = checked or bool(extra)
            diags += extra
        stamp = text = None
        if view is not None:
            stamp = view.change_counter
            if watch and view.GetLength() <= MAX_SIZE:
                text = self._text_of(key, view, stamp)
        hub = self.app.lsp
        wanted = False
        if not checked and view is None and hub.enabled():
            from untitled3000.core.syntax import detect_syntax

            syntax = detect_syntax(path, self.app.settings.get("files.associations") or {})
            wanted = hub.handles(syntax, path)
        before = None
        record = self.records.get(checkpoint) if checkpoint else None
        if record is not None:
            before = record.before(key, frozenset(d.server for d in diags))
            if before is not None:
                before = tuple(_dedupe(before))
        snap = Snapshot(tuple(_dedupe(diags)), stamp, checked, wanted, text, before)
        if watch:
            self.watched[key] = (path, dataclasses.replace(snap, text=None, before=None))
            self.watched.move_to_end(key)
            self._fresh.add(key)
            while len(self.watched) > MAX_WATCHED:
                self.watched.popitem(last=False)
        return snap

    def _text_of(self, key: str, view: Any, stamp: int) -> str:
        """The buffer's text; the one a run still holds when the buffer did not change."""
        held = self._texts.get(key)
        if held is not None and held.stamp == stamp:
            return held
        self.texts += 1
        text = _Text(view.GetText())
        text.stamp = stamp
        self._texts[key] = text
        return text

    def _view_of(self, path: Path) -> Any:
        found = None
        want = path_key(path)
        windows: list[Any] = list(getattr(self.app, "windows", ()))
        for frame in windows:
            if not frame:
                continue
            views: list[Any] = frame.all_views()
            for view in views:
                vp = view.buffer.path
                if vp is not None and path_key(vp) == want:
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
    def stores_changed(self, uris: Iterable[str]) -> None:
        """Files (URIs) whose diagnostics or tab changed. Called on every edit of a file that
        has diagnostics: nothing but a lookup unless a diff tab asked about one."""
        if not self.watched or self._timer is not None:
            return
        if any(uri_key(u) in self.watched for u in uris):
            self._timer = self.app.dispatcher.call_later(DEBOUNCE, self._fire)

    def shown(self) -> set[str]:
        """Store keys of the files the open diff tabs show."""
        from untitled3000.ui import diffview

        keys: set[str] = set()
        windows: list[Any] = list(getattr(self.app, "windows", ()))
        for frame in windows:
            if not frame:
                continue
            for tab in diffview.all_tabs(frame):
                channel = getattr(tab.controller, "annotations", None)
                facts = channel.facts() if channel is not None else None
                if facts is not None and facts.worktree is not None:
                    keys.add(uri_key(path_to_uri(facts.worktree)))
        return keys

    def _fire(self) -> None:
        """The debounce ran out: forget files no diff tab shows, compare the others with what
        their run got (that value is replaced, so one change is one run)."""
        self._timer = None
        try:
            shown = self.shown()
            fresh, self._fresh = self._fresh, set()
            changed = False
            for key, (path, old) in list(self.watched.items()):
                if key not in shown and key not in fresh:
                    del self.watched[key]
                    continue
                new = dataclasses.replace(self.snapshot(path, watch=False), text=None)
                if new != old:
                    self.watched[key] = (path, new)
                    changed = True
            if changed and self.on_change is not None:
                self.on_change()
        except Exception:  # a destroyed view, a window closing: the next change tries again
            log.exception("diagnostics: looking at the shown files failed")

    def forget(self) -> None:
        """Nothing is watched any more (the provider is off)."""
        self.watched.clear()
        self._fresh.clear()
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def close(self) -> None:
        """The application is closing."""
        self.forget()
        self.on_change = None

    # -- checkpoints --------------------------------------------------------------------
    def record(self, checkpoint: str, root: Path, session: str = "", origin: str = "") -> None:
        """An agent checkpoint was taken: keep the project's diagnostics of this moment, with
        who had checked which file's text. A file open in a tab counts for the servers that
        had answered for its current text, a closed one for those with diagnostics.

        It runs before the agent gets its prompt, so it only keeps references (a server may
        report tens of thousands of problems): duplicates go when a file is looked at."""
        proj = self.app.lsp.project_of(root)
        files: dict[str, tuple[Diagnostic, ...]] = {}
        checked: dict[str, frozenset[str]] = {}

        def keep(key: str, diags: tuple[Diagnostic, ...], servers: frozenset[str]) -> None:
            files[key] = files[key] + diags if key in files else diags
            checked[key] = checked.get(key, frozenset()) | servers

        if proj is not None:
            documents: set[str] = set()
            for view in proj.docs.values():
                doc = getattr(view, "lsp_doc", None)
                if doc is None:
                    continue
                key = uri_key(doc.uri)
                documents.add(key)
                servers = proj.manager.checked_by(doc.uri)
                if servers:
                    keep(
                        key,
                        tuple(d for d in proj.store.get(doc.uri) if d.server in servers),
                        servers,
                    )
            for key, diags in proj.store.snapshot().items():
                if key not in documents:
                    keep(key, diags, frozenset(d.server for d in diags))
        for store in self._extra_stores():
            for key, diags in store.snapshot().items():
                keep(key, diags, frozenset(d.server for d in diags))
        if len(checked) > MAX_RECORD_FILES:
            return  # too much to keep: no claim for this checkpoint
        record = Record({k: v for k, v in files.items() if v}, checked)
        self.records.add(path_key(root), checkpoint, record, session, origin)
