"""The document life cycle of a window: open, save, close, reload, disk changes."""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import difflib
import errno
import functools
import logging
import os
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

import wx

from untitled3000.core import history_ui, textops
from untitled3000.core.async_bridge import run_async
from untitled3000.core.buffer import Buffer
from untitled3000.core.document import live_view
from untitled3000.core.events import (
    BufferClosed,
    BufferOpened,
    BufferSaved,
)
from untitled3000.core.paths import normalize_path, path_key
from untitled3000.core.pending_opens import MergedOpen, OpenRequest, PendingOpens, merge
from untitled3000.core.reload import (
    COARSE_MTIME_NS,
    LineMap,
    ReloadAction,
    decide,
    file_hash,
    line_map_for,
)
from untitled3000.core.syntax import detect_syntax, first_line_of
from untitled3000.core.textfile import (
    BinaryFileError,
    FileTooLargeError,
    LoadedText,
    TextFormat,
    encoding_title,
    read_text_file,
    read_text_file_as,
    with_bom,
    write_bytes_file,
    write_text_file,
)
from untitled3000.core.textpos import Pos
from untitled3000.core.watch import Changed, Created, Deleted, WatchEvent
from untitled3000.ui import diffview
from untitled3000.ui.editor.page import EditorPage
from untitled3000.ui.editor.view import EditorView
from untitled3000.ui.lazy_tabs import TabPlaceholder

if TYPE_CHECKING:
    from untitled3000.api import SaveReason
    from untitled3000.ui.main_frame import MainFrame
    from untitled3000.ui.plugins.save_run import SaveRun, Skipped
    from untitled3000.ui.tabs import EditorTabs

log = logging.getLogger(__name__)

# a save while closing waits at most this long for a background save of the same tab
WRITE_WAIT_S = 30.0


@dataclass(eq=False, slots=True)
class _WriteSlot:
    """A background write of one buffer (D-19: one at a time per buffer). A save asked for
    meanwhile is ``queued`` (the newest one wins) and runs with the text of that moment
    when this one ends; ``stale``: a sync save (closing) wrote after it, its result is
    not applied."""

    future: concurrent.futures.Future[Any] | None = None
    queued: tuple[Path, str] | None = None  # (target, note)
    stale: bool = False


def _stat_only(path: Path) -> LoadedText:
    """A preview-only file (Plugin API 1.3.0): its disk state, no text (worker thread)."""
    st = path.stat()
    return LoadedText("", TextFormat(), False, st.st_mtime_ns, st.st_size)


def _write_payload(
    target: Path, payload: str | bytes, fmt: TextFormat, *, atomic: bool
) -> os.stat_result:
    """Write a save's content: bytes as they are, text encoded with ``fmt``."""
    if isinstance(payload, bytes):
        return write_bytes_file(target, payload, atomic=atomic)
    return write_text_file(target, payload, fmt, atomic=atomic)


def _write_recorded(
    target: Path, payload: str | bytes, fmt: TextFormat, *, atomic: bool, history: Any
) -> os.stat_result:
    """:func:`_write_payload` for a save with local history (worker thread): the content
    being replaced is read first (one file read, bounded by ``history.max_file_kb``), the
    write runs, then both are handed to the history (fire and forget; the store keeps the
    old content only when it is new to it). The history store is never consulted here: a
    slow, locked or hostile store cannot delay or fail the write (both helpers swallow
    their errors)."""
    prior = history.prior_disk(target)
    st = _write_payload(target, payload, fmt, atomic=atomic)
    history.record_saved(target, payload, fmt, prior)
    return st


def _line_col(view: EditorView, pos: int) -> tuple[int, int]:
    line = view.LineFromPosition(pos)
    return line, pos - view.PositionFromLine(line)


class DocumentController:
    """Opens, saves, closes and reloads the documents (tabs) of one window.

    One per window (``MainFrame.docs``); it owns the state of those operations (reads in
    flight, save participants running, background writes, the close deadline) and reaches
    everything else (the editor area, the language / git / debug bridges, the status bar)
    through its ``window``. ``MainFrame`` keeps thin delegating methods for the public names."""

    def __init__(self, window: MainFrame) -> None:
        self.window = window
        self.app = window.app
        self.loading = PendingOpens()  # path key -> open requests while it is read
        self.save_runs: dict[int, SaveRun] = {}  # buffer id -> save participants running
        self.writes: dict[int, _WriteSlot] = {}  # buffer id -> its background write
        self.close_deadline: float | None = None  # time.monotonic(): saves while closing

    def _history(self) -> Any:
        """The local history recorder of the application (None: unavailable — a save never
        depends on it)."""
        try:
            rec = self.app.history_recorder
            return rec if rec.enabled else None
        except Exception:
            log.exception("local history is unavailable")
            return None

    def cancel_save_runs(self) -> None:
        """The window closes: saves still waiting for their participants are dropped (hot
        exit keeps their text in the session; without hot exit it was saved before)."""
        for run in self.save_runs.values():
            run.cancel()
        self.save_runs.clear()

    def new_file(self, *, plugin_state: dict[str, dict[str, Any]] | None = None) -> EditorView:
        """A new untitled tab; ``plugin_state``: plugins' state of it (``View.set_state``),
        there before ``BufferOpened``."""
        s = self.app.settings
        fmt = TextFormat(
            encoding=str(s.get("files.default_encoding", "utf-8")),
            eol=str(s.get("files.default_eol", "\n")),
        )
        view = self.window._add_view(Buffer(fmt=fmt, plugin_state=dict(plugin_state or {})))
        self.window.debug.attach(view)
        self.app.bus.emit(BufferOpened(view.buffer.id, None))
        view.SetFocus()
        return view

    def open_at(
        self, path: str | Path, start: Pos, end: Pos | None = None, *, focus: bool = True
    ) -> None:
        """Open ``path`` and select ``start``..``end`` (UTF-8 line / byte column)."""

        def arrived(view: EditorView) -> None:
            a = view.offset_of(start)
            b = view.offset_of(end) if end is not None else a
            view.EnsureVisibleEnforcePolicy(view.LineFromPosition(a))
            view.set_selections([(a, b)])
            view.VerticalCentreCaret()
            if focus:
                view.SetFocus()

        self.open_file(Path(path), focus=focus, select=True, then=arrived)

    def open_files(self, paths: list[Path], *, create_missing: bool = False) -> None:
        """Open several files; ``create_missing``: see :meth:`open_file`."""
        for p in paths:
            self.open_file(p, create_missing=create_missing)

    def open_file(
        self,
        path: Path,
        *,
        focus: bool = True,
        then: Callable[[EditorView], None] | None = None,
        select: bool | None = None,
        preview: bool = False,
        create_missing: bool = False,
        on_error: Callable[[BaseException], None] | None = None,
    ) -> None:
        """Open ``path`` in a tab (async read). ``then(view)`` runs after it is loaded (or at
        once if already open); ``on_error(exc)`` when it cannot be opened (not found,
        binary: ``ValueError``, a folder: ``IsADirectoryError`` after the folder opened, the
        window closed: ``RuntimeError``, any other ``OSError``; the status-bar message is
        shown as always). ``select`` (default = ``focus``) shows the tab without taking
        keyboard focus; ``preview`` marks it as the transient Goto Anything preview tab.
        ``create_missing`` (paths from the command line / another start / Finder): a file
        that does not exist yet opens as an empty tab with that path, written on the first
        save (its folder must exist, else the usual error)."""
        path = normalize_path(path)
        select = focus if select is None else select
        existing = self.window.find_view(path)
        if existing is not None:
            if focus:
                self.window.focus_view(existing)
            elif select:
                self.window.select_view(existing)
            if then is not None:
                then(existing)
            return
        placeholder = self.window.lazy.find(path)
        if placeholder is not None:  # a restored tab not built yet
            self.window.lazy.open(
                placeholder, focus=focus, select=select, then=then, on_error=on_error
            )
            return
        key = path_key(path)
        request = OpenRequest(
            focus=focus, select=select, preview=preview, then=then, on_error=on_error
        )
        if not self.loading.add(key, request):
            return  # being read: that read opens it for this request too (D-24)
        self.window.set_status_message(f"Opening {path.name}…", timeout=0)
        # a plugin's preview-only file (API 1.3.0): never read into the editor
        previews = getattr(self.app, "previews", None)
        only = previews.preview_only_for(path, self.window.project_root) if previews else None

        def done(loaded: LoadedText | None) -> None:
            merged = self.loading.pop(key) or merge([request])
            if not self.window:
                merged.fail(RuntimeError("the window was closed"))
                return
            self.window.set_status_message("")
            if merged.preview and path != self.window._preview_wanted:
                # the highlight moved on (or the panel closed) during the read (W-13). No
                # plugin waits here: merged.preview means every request was a preview, and a
                # plugin's open_file never asks for one
                return
            if loaded is None:  # a folder (checked off the GUI thread)
                self.window.open_folder(path)
                merged.fail(IsADirectoryError(errno.EISDIR, "is a folder", str(path)))
                return
            self._finish_open(
                path,
                loaded,
                focus=merged.focus,
                select=merged.select,
                then=merged.then,
                preview=merged.preview,
                preview_only=only,
            )

        def failed(exc: BaseException) -> None:
            merged = self.loading.pop(key)
            if not self.window:
                if merged is not None:
                    merged.fail(RuntimeError("the window was closed"))
                return
            if isinstance(exc, FileTooLargeError) and merged is not None and not merged.preview:
                # opened for real while the preview read was refused: read it in full
                self.open_file(
                    path,
                    focus=merged.focus,
                    select=merged.select,
                    then=merged.then,
                    on_error=merged.on_error,
                )
                return
            if merged is not None and merged.preview and path != self.window._preview_wanted:
                return  # a preview nobody waits for any more (no plugin: see done())
            if isinstance(exc, FileTooLargeError):
                mb = exc.size / (1024 * 1024)
                self.window.set_status_message(
                    f"{path.name} is too large to preview ({mb:.0f} MB) — Enter opens it"
                )
            elif isinstance(exc, BinaryFileError):
                self.window.show_error(f"{path.name} looks like a binary file — not opened")
            elif isinstance(exc, FileNotFoundError):
                if create_missing and path.parent.is_dir() and self.window.find_view(path) is None:
                    self._open_new_path(path, merged)
                    return
                self.window.show_error(f"File not found: {path}")
            else:
                self.window.show_error(f"Cannot open {path}: {exc}")
            if merged is not None:
                merged.fail(exc)

        # a preview reads only files up to the large-file threshold (W-13)
        limit = None
        if preview:
            mb = float(self.app.settings.get("files.large_file_threshold_mb", 5))
            limit = int(max(mb, 0.0) * 1024 * 1024)
        self.read_file_async(path, done, failed, text=only is None, max_size=limit)

    def _open_new_path(self, path: Path, request: MergedOpen | None) -> None:
        """A tab for ``path``, which does not exist yet: empty, clean, not watched; the first
        save creates the file (like Sublime). Nothing is written before that."""
        s = self.app.settings
        fmt = TextFormat(
            encoding=str(s.get("files.default_encoding", "utf-8")),
            eol=str(s.get("files.default_eol", "\n")),
        )
        loaded = LoadedText("", fmt, False, 0, 0, raw=b"")
        request = request or merge([OpenRequest(focus=True, select=True, preview=False, then=None)])
        self._finish_open(
            path,
            loaded,
            focus=request.focus,
            select=request.select,
            then=request.then,
            missing=True,
        )

    def read_file_async(
        self,
        path: Path,
        on_done: Callable[[LoadedText | None], None],
        on_error: Callable[[BaseException], None],
        *,
        text: bool = True,
        max_size: int | None = None,
    ) -> None:
        """Read ``path`` in the executor (encoding detection, EOL); ``on_done(None)`` when it
        is a folder — the stat runs off the GUI thread too (slow on WSL / network shares).
        ``text=False``: a stat only (a preview-only tab: empty text, any size, binary too).
        ``max_size``: fail with :class:`FileTooLargeError` above it, without reading."""
        settings = self.app.settings
        reader: Callable[[], LoadedText] = functools.partial(
            read_text_file,
            path,
            fallback_encoding=str(settings.get("files.fallback_encoding", "system")),
            default_eol=str(settings.get("files.default_eol", "\n")),
            max_size=max_size,
            defer_text=True,  # _add_view -> EditorView.load takes loaded.raw
        )
        if not text:
            reader = functools.partial(_stat_only, path)

        def work() -> LoadedText | None:
            return None if path.is_dir() else reader()

        async def read() -> LoadedText | None:
            return await asyncio.get_running_loop().run_in_executor(None, work)

        run_async(self.app.runtime, self.app.dispatcher, read(), on_done=on_done, on_error=on_error)

    def _finish_open(
        self,
        path: Path,
        loaded: LoadedText,
        *,
        focus: bool,
        select: bool,
        then: Callable[[EditorView], None] | None = None,
        preview: bool = False,
        place: Callable[[Callable[[int, bool], EditorView]], EditorView] | None = None,
        preview_only: str | None = None,
        missing: bool = False,
        into: EditorTabs | None = None,
    ) -> EditorView:
        """A file was read: its tab, then watcher / LSP / git / debug / forge. ``missing``:
        the file does not exist (yet): no disk state until the first save. ``place``
        (lazy tabs) puts the page where a placeholder is: ``place(build)`` calls
        ``build(index, select)``, in ``into`` (default: the main window's tabs; without
        ``place`` the active area's). ``preview_only``: the provider key of a preview-only tab
        (its text was not read; read-only, no LSP / git / debug / forge)."""
        from untitled3000.core import startup_trace as trace

        settings = self.app.settings
        first = first_line_of(loaded.raw if loaded.raw is not None else loaded.text)
        syntax = detect_syntax(path, settings.get("files.associations") or {}, first)
        buffer = Buffer(path=path, syntax=syntax, preview_only=preview_only)
        with trace.span("tab_add_view"):
            if place is None:
                view = self.window._add_view(buffer, loaded, select=select)
            else:
                view = place(
                    lambda at, sel: self.window._add_view(
                        buffer, loaded, select=sel, at=at, notebook=into
                    )
                )
        if preview:
            view.is_preview = True
            self.window._preview_view = view
            self.window_of(view)._update_tab(view)
        if loaded.mixed_eol:
            self.window.set_status_message(
                f"{path.name}: mixed line endings (new lines use {loaded.fmt.eol_name})"
            )
        if loaded.lossy:
            self._tell_lossy(view)
        if missing:  # no disk state: the watcher reports a Created event when the file appears
            self.app.watcher.watch_file(path)
            buffer.disk_mtime_ns = buffer.disk_size = None
        else:
            self.app.watcher.watch_file(path, mtime_ns=loaded.mtime_ns, size=loaded.size)
            buffer.disk_mtime_ns, buffer.disk_size = loaded.mtime_ns, loaded.size
            self._recheck_fresh_load(view, loaded)
        if preview_only is not None:
            view.SetReadOnly(True)
            self.app.bus.emit(BufferOpened(view.buffer.id, str(path)))
            return self._opened(view, then=then, focus=focus)
        self.app.bus.emit(BufferOpened(view.buffer.id, str(path)))
        if place is None:
            with trace.span("tab_lsp_attach"):
                self.window.lsp.attach(view)
        else:  # a restored tab: editable first, the language servers a turn later
            self.app.dispatcher.post(lambda: self.window._attach_lsp_later(view))
        with trace.span("tab_git_attach"):
            self.window.git.attach(view)
        with trace.span("tab_debug_forge_attach"):
            self.window.debug.attach(view)
            self.window.forge.update_view(view)
        if place is None and not preview and not missing:  # an unknown language: offer a pack
            self.app.plugins.pack_offers.consider(view, first)
        return self._opened(view, then=then, focus=focus)

    def _opened(
        self, view: EditorView, *, then: Callable[[EditorView], None] | None, focus: bool
    ) -> EditorView:
        from untitled3000.core import startup_trace as trace

        if then is not None:
            try:
                then(view)
            except Exception:
                log.exception("open_file callback failed")
        if focus:
            view.SetFocus()
        self.window._update_status()
        trace.mark("first_tab_loaded")
        if view is self.window.active_view():
            trace.mark("active_tab_editable")
        return view

    def reopen_as_text(self, view: EditorView) -> None:
        """A preview-only tab → the file in the editor, in the same place (Plugin API
        1.3.0; ``file.reopen_as_text``)."""
        path = view.buffer.path
        page = view.page
        if path is None or view.buffer.preview_only is None or page is None:
            return

        def done(loaded: LoadedText | None) -> None:
            nonlocal view, page
            current = live_view(view)  # the tab may have moved meanwhile (ui/editor/move.py)
            if not self.window or loaded is None or current is None:
                return
            view, page = current, current.page
            area = self.window.area_of_view(view)
            if page is None or area is None:
                return  # closed meanwhile
            nb = area.notebook  # the tab is replaced in its own area
            idx = nb.GetPageIndex(page)

            def place(build: Callable[[int, bool], EditorView]) -> EditorView:
                new = build(idx, nb.GetSelection() == idx)
                self.close_view(view)
                if self.window.closed_paths and self.window.closed_paths[-1] == path:
                    self.window.closed_paths.pop()  # replaced, not closed
                return new

            self._finish_open(path, loaded, focus=True, select=True, place=place, into=nb)

        def failed(exc: BaseException) -> None:
            shown = live_view(view) or view
            if isinstance(exc, BinaryFileError):
                self.tell_error(shown, f"{path.name} looks like a binary file — not opened as text")
            else:
                self.tell_error(shown, f"Cannot open {path}: {exc}")

        self.read_file_async(path, done, failed)

    def save_view(
        self,
        view: EditorView,
        *,
        save_as: bool = False,
        sync: bool = False,
        reason: SaveReason = "manual",
    ) -> bool:
        """Save a view. Async by default; ``sync`` writes on the GUI thread (used when closing).

        Plugins' save participants (``ctx.on_will_save``) run first when any apply to the
        file (``reason`` is what they are told: ``"manual"`` / ``"auto"`` / ``"close"``):
        an async save writes when they are done; a ``sync`` save waits for them at most the
        close budget (``plugins.save_close_budget_ms``), the window painting but taking no
        input. Without participants nothing changes and nothing waits.

        Returns False if the user cancelled the Save As dialog or a sync save failed.
        """
        if view.buffer.preview_only is not None:  # never written: the editor is empty
            self.window.set_status_message(
                f"{view.buffer.display_name} is a preview — nothing to save"
            )
            return not save_as
        bid = view.buffer.id
        pending = self.save_runs.get(bid)
        if pending is not None:  # a save of this view is waiting for its participants
            if not sync:
                self.window.set_status_message(f"Still saving {view.buffer.display_name}…")
                return True
            pending.cancel()  # this save (closing …) takes over
            self.save_runs.pop(bid, None)
        path = view.buffer.path
        if save_as or path is None:
            chosen = self._ask_save_path(view)
            if chosen is None:
                return False
            path = chosen
        target = normalize_path(path)
        if view.buffer.lossy and not self._confirm_lossy_save(view):
            return False
        replaces = None
        if target != view.buffer.path:  # Save As onto a file open in another tab (D-22)
            replaces = self._tab_of_path(target, besides=view)
            if replaces is not None and not self._confirm_replace_tab(replaces, target):
                return False
        if view.buffer.conflict and target == view.buffer.path:
            answer = wx.MessageBox(
                f"{target.name} was changed on disk after you started editing.\n\n"
                "Overwrite the file on disk with your version?",
                "Untitled 3000",
                wx.YES_NO | wx.NO_DEFAULT | wx.ICON_WARNING,
                self.window,
            )
            if answer != wx.YES:
                return False
        self._apply_save_edits(view)
        counter = view.change_counter
        notes: list[str] = []

        def participants_done(text: str) -> None:
            nonlocal view
            if self.save_runs.get(bid) is run:
                del self.save_runs[bid]
            current = live_view(view)  # the tab may have moved meanwhile (ui/editor/move.py)
            if current is None:
                return
            view = current
            skipped = run.skipped if run is not None else []
            notes.append(self._apply_participants(view, before, counter, text, skipped))
            if not sync:
                self._write_view(view, target, note=notes[0], replaces=replaces)

        syntax = view.buffer.syntax
        if syntax == "plain" and target != view.buffer.path:  # first save as .py …
            syntax = detect_syntax(
                target,
                self.app.settings.get("files.associations") or {},
                view.first_line(),
            )
        run = self.app.plugins.saves.will_save(
            view,
            path=target,
            reason=reason,
            project_root=self.window.project_root,
            on_done=participants_done,
            closing=sync,
            syntax=syntax,
        )
        if run is None:  # no participant applies: the plain save, no extra work
            return self._write_view(view, target, sync=sync, replaces=replaces)
        before = view.get_text()  # the snapshot the participants work on
        if sync:
            self._run_participants_blocking(run, before)
            current = live_view(view)
            if current is None:
                return False
            view = current
            note = notes[0] if notes else ""
            return self._write_view(view, target, sync=True, note=note, replaces=replaces)
        self.save_runs[bid] = run
        run.start(before)
        if not run.done:
            self.window.set_status_message(f"Saving {target.name}…", timeout=0)
        return True

    def _run_participants_blocking(self, run: SaveRun, text: str) -> None:
        """Run ``run`` to the end, at most its budget (and the close deadline): events are
        processed meanwhile (painting, the participants' results) but user input is not."""
        now = time.monotonic()
        if self.close_deadline is not None:
            run.budget_s = min(run.budget_s, max(0.0, self.close_deadline - now))
        deadline = now + run.budget_s + 0.2  # the run's own timers normally end it first
        run.start(text)
        if run.done:
            return
        self.window.set_status_message("Running save participants…", timeout=0)
        disabler = wx.WindowDisabler()
        busy = wx.BusyCursor()
        try:
            while not run.done:
                if time.monotonic() >= deadline:
                    run.finish_now("timed out (saving had to finish)")
                    break
                run.check_timeout()  # wx timers need a running event loop
                self.app.dispatcher.run_pending()  # the participants' results
                if not run.done:
                    wx.YieldIfNeeded()  # painting (inside the main loop)
                    time.sleep(0.005)
        finally:
            del busy
            del disabler

    def _apply_participants(
        self, view: EditorView, before: str, counter: int, text: str, skipped: list[Skipped]
    ) -> str:
        """Put the participants' final ``text`` into the buffer (a minimal edit, one undo
        step) unless the user changed it meanwhile; returns a note for the status bar."""
        parts = [f"{s.plugin} skipped: {s.why}" for s in skipped]
        if view.change_counter != counter:
            if text != before:
                parts.insert(0, "the text changed while the save participants ran, saved as is")
        else:
            from untitled3000.core.minimal_edit import match_line_endings

            view.replace_all_text(match_line_endings(before, text))
        return "; ".join(parts)

    def _tell_lossy(self, view: EditorView) -> None:
        """The status bar note of a file loaded with replaced bytes (click: Reopen with
        Encoding…)."""
        b = view.buffer
        hint = ""
        if b.suggested_encodings:
            hint = f" ({encoding_title(b.suggested_encodings[0])} reads it without errors)"
        from untitled3000.ui.editor_area import area_of

        area = area_of(view)
        (area.status if area is not None else self.window.status_ctl).set_action(
            f"⚠ {b.display_name}: bytes not valid {b.fmt.encoding_label} show as \ufffd; "
            f"click to reopen with another encoding{hint}",
            lambda: self._reopen_with_encoding(view),
            timeout=30,
        )

    def _reopen_with_encoding(self, view: EditorView) -> None:
        current = live_view(view)
        win = self.window_of(current) if current is not None else self.window
        if current is not None and win.page_index(current) >= 0:
            win.focus_view(current)  # its area becomes the active one: the command acts on it
            win.run_command("file.reopen_with_encoding")

    def _confirm_lossy_save(self, view: EditorView) -> bool:
        """Saving would write U+FFFD for bytes the load could not decode: ask (D-3)."""
        from untitled3000.ui import dialogs

        b = view.buffer
        hint = encoding_title(b.suggested_encodings[0]) if b.suggested_encodings else ""
        answer = dialogs.ask_save_lossy(self.window, b.display_name, b.fmt.encoding_label, hint)
        if answer == "reopen":
            self._reopen_with_encoding(view)
        return answer == "save"

    def _tab_of_path(
        self, path: Path, *, besides: EditorView
    ) -> EditorView | TabPlaceholder | None:
        """Another tab of ``path`` in this window: a view, or a restored tab not built yet
        (one holding unsaved hot-exit text is built first, so it can be asked about)."""
        ph = self.window.lazy.find(path)
        if ph is not None:
            page = self.window.lazy.realize_if_dirty(ph)
            if isinstance(page, TabPlaceholder):
                return page
        other = self.window.find_view(path)
        return other if other is not None and other is not besides else None

    def _confirm_replace_tab(self, other: EditorView | TabPlaceholder, target: Path) -> bool:
        from untitled3000.ui import dialogs

        dirty = isinstance(other, EditorView) and other.dirty
        loss = ", discarding its unsaved changes" if dirty else ""
        return dialogs.confirm(
            self.window,
            f"{target.name} is already open in another tab.\n\n"
            f"Saving here replaces the file and closes that tab{loss}.\n\n{target}",
            action="Replace",
        )

    def _close_replaced(self, other: EditorView | TabPlaceholder) -> None:
        """Close the other tab of a file that a Save As has just replaced (no questions:
        the user agreed to replace it)."""
        if isinstance(other, TabPlaceholder):
            if other:
                self.window.lazy.close(other)
            return
        if other and self.window.page_index(other) >= 0:
            other.SetSavePoint()  # its edits were given up when the user chose Replace
            self.close_view(other)

    def _write_view(
        self,
        view: EditorView,
        target: Path,
        *,
        sync: bool = False,
        note: str = "",
        replaces: EditorView | TabPlaceholder | None = None,
    ) -> bool:
        """Write the view's current text to ``target`` (the second half of :meth:`save_view`).

        One write per buffer at a time: a save while one is in flight is queued and written
        (with the text of that moment) when it ends, so writes land in order and a slower
        older write never replaces newer text on disk. A ``sync`` save waits for it first.
        ``replaces``: another tab of ``target`` (Save As onto it), closed once written."""
        bid = view.buffer.id
        busy = self.writes.get(bid)
        if busy is not None:
            if not sync:
                busy.queued = (target, note)
                self.window.set_status_message(f"Saving {target.name}…", timeout=0)
                return True
            if busy.future is not None:  # closing: the GUI waits for this save anyway
                with contextlib.suppress(Exception):
                    busy.future.result(timeout=WRITE_WAIT_S)
            busy.stale, busy.queued = True, None
            del self.writes[bid]
        fmt = view.buffer.fmt
        # UTF-8 goes out as Scintilla holds it: no str and no second encode (W-31)
        payload: str | bytes = (
            with_bom(view.GetTextRaw(), fmt) if fmt.encoding == "utf-8" else view.get_text()
        )
        snapshot = view.change_counter
        atomic = bool(self.app.settings.get("files.atomic_save", True))
        watcher = self.app.watcher
        old_path = view.buffer.path
        history = self._history()
        watcher.begin_write(target)  # our own write must not look like an external change
        slot = _WriteSlot()

        def end_slot() -> tuple[Path, str] | None:
            """This write is over: free the buffer's slot; the save queued meanwhile."""
            if self.writes.get(bid) is slot:
                del self.writes[bid]
            return slot.queued

        def finished(st: Any) -> None:
            queued = end_slot()
            if slot.stale:  # a sync save wrote after this one: its state is the newer one
                watcher.cancel_write(target)
                return
            watcher.expect_write(target, st.st_mtime_ns, st.st_size)
            nonlocal view
            current = live_view(view)  # the tab may have moved meanwhile (ui/editor/move.py)
            if current is None:
                return
            view = current
            win = self.window_of(view)  # the window showing it now
            if replaces is not None:  # before the watch / language server move to target
                self._close_replaced(replaces)
            old_syntax = view.buffer.syntax
            view.buffer.mark_saved(target, st.st_mtime_ns, st.st_size)
            view.buffer.conflict = False
            view.buffer.deleted_on_disk = False
            self._page_of(view).hide_conflict()
            if old_path != target:  # Save As / first save: move the watch
                if old_path is not None:
                    watcher.unwatch_file(old_path)
                watcher.watch_file(target, mtime_ns=st.st_mtime_ns, size=st.st_size)
            if view.change_counter == snapshot:
                view.SetSavePoint()
            if old_syntax == "plain":  # e.g. untitled buffer saved as .py → pick up Python
                assoc = self.app.settings.get("files.associations") or {}
                new_syntax = detect_syntax(target, assoc, view.first_line())
                if new_syntax != old_syntax:
                    view.buffer.syntax = new_syntax
                    win.configure_view(view)
            win._update_tab(view)
            win._update_status()
            if note:
                self.tell(view, f"⚠ Saved {target.name} — {note} (Plugins: Show Log)", 10)
            else:
                self.tell(view, f"Saved {target.name}")
            self.app.bus.emit(BufferSaved(view.buffer.id, str(target)))
            win.lsp.saved(view)
            win.git.saved(view)
            diffview.file_saved(win, target)
            win.debug.saved(view, old_path)
            self.app.on_file_saved(target)
            if queued is not None:  # saved again while this write ran: the newest text
                self._write_view(view, queued[0], note=queued[1])

        def failed(exc: BaseException) -> None:
            queued = end_slot()
            watcher.cancel_write(target)
            if slot.stale:
                return
            current = live_view(view)
            shown = current if current is not None else view
            if isinstance(exc, UnicodeEncodeError):
                self.tell_error(
                    shown,
                    f"Cannot save {target.name} as {fmt.encoding_label}: "
                    f"{exc.reason} (position {exc.start}). Change the encoding first.",
                )
            else:
                self.tell_error(shown, f"Cannot save {target}: {exc}")
            if queued is not None and current is not None:
                self._write_view(current, queued[0], note=queued[1])

        if sync:
            try:
                st = _write_payload(target, payload, fmt, atomic=atomic)
            except (OSError, UnicodeEncodeError) as e:
                failed(e)
                return False
            if history is not None:  # closing: no blocking read of the previous content
                history.record_saved(target, payload, fmt)
            finished(st)
            return True

        async def write() -> Any:
            job = (
                functools.partial(_write_payload, target, payload, fmt, atomic=atomic)
                if history is None
                else functools.partial(
                    _write_recorded, target, payload, fmt, atomic=atomic, history=history
                )
            )
            return await asyncio.get_running_loop().run_in_executor(None, job)

        self.writes[bid] = slot
        slot.future = run_async(
            self.app.runtime, self.app.dispatcher, write(), on_done=finished, on_error=failed
        )
        return True

    def _apply_save_edits(self, view: EditorView) -> None:
        """editor.trim_trailing_whitespace_on_save / ensure_newline_at_eof_on_save (undoable)."""
        trim = bool(view.setting("editor.trim_trailing_whitespace_on_save", False))
        final_nl = bool(view.setting("editor.ensure_newline_at_eof_on_save", False))
        if not trim and not final_nl:
            return
        with view.undo_group():
            if trim:
                for start, end in reversed(textops.trailing_whitespace_ranges(view.GetTextRaw())):
                    view.DeleteRange(start, end - start)
            if final_nl and view.GetLength() > 0:
                last = view.GetCharAt(view.GetLength() - 1) & 0xFF
                if last not in (0x0A, 0x0D):
                    view.AppendText(view.buffer.fmt.eol)

    def _ask_save_path(self, view: EditorView) -> Path | None:
        from untitled3000.ui import dialogs

        default_dir = str(view.buffer.path.parent) if view.buffer.path else ""
        return dialogs.ask_save_path(self.window, view.buffer.display_name, default_dir)

    def save_all(self) -> None:
        self.window.lazy.realize_dirty()  # hot-exit buffers not shown yet hold unsaved text too
        for v in self.window.views():
            needs_save = not v.buffer.transient and (
                v.dirty or (v.buffer.is_untitled and v.GetLength() > 0)
            )
            if needs_save and not self.save_view(v):
                break  # Save As cancelled

    def close_view(self, view: EditorView) -> bool:
        if view.dirty and not self._confirm_discard([view]):
            return False
        page = view.page or view.GetParent()
        if view.buffer.path is not None:
            self.window.closed_paths.append(view.buffer.path)
            del self.window.closed_paths[:-50]
        self._teardown_view(view)
        self.window.delete_page(page)  # in its own area (none: parked)
        self.window._update_status()
        return True

    def _teardown_view(self, view: EditorView) -> None:
        """What every tab goes through before its page is destroyed — closed by the user,
        dropped by a project switch (``close_all_silently``) or freed with a parked
        workspace (``discard_workspace``): plugins see ``BufferClosed`` each time."""
        if view.buffer.path is not None:
            self.app.watcher.unwatch_file(view.buffer.path)
        self.app.bus.emit(BufferClosed(view.buffer.id, str(view.buffer.path or "")))
        self.window.symbols.forget(view)
        self.window.lsp.detach(view)
        self.window.git.detach(view)
        self.window.debug.detach(view)

    def close_all(self) -> bool:
        self.window.lazy.realize_dirty()
        dirty = [v for v in self.window.views() if v.dirty]
        if dirty and not self._confirm_discard(dirty):
            return False
        for v in self.window.views():
            v.SetSavePoint()  # already confirmed
            self.close_view(v)
        for ph in self.window.lazy.placeholders():
            self.window.lazy.close(ph)
        return True

    def reopen_closed(self) -> None:
        while self.window.closed_paths:
            p = self.window.closed_paths.pop()
            if p.exists():
                self.open_file(p)
                return

    def _confirm_discard(self, views: list[EditorView], *, verb: str = "Save changes to") -> bool:
        """Ask Save / Don't save / Cancel once for all ``views``. True = proceed (all saved,
        or the user chose not to save); a cancelled Save As stops at that file."""
        return self._resolve_unsaved(views, verb=verb) != "cancel"

    def _resolve_unsaved(
        self, views: list[EditorView], *, verb: str = "Save changes to"
    ) -> Literal["saved", "discarded", "cancel"]:
        """:meth:`_confirm_discard`, telling apart what the user chose."""
        from untitled3000.ui import dialogs

        answer = dialogs.ask_save_changes(
            self.window, [v.buffer.display_name for v in views], verb=verb
        )
        if answer == "cancel":
            return "cancel"
        if answer == "save":
            # one deadline for the save participants of all these files
            budget = self.app.plugins.saves.limits().close_budget_s
            self.close_deadline = time.monotonic() + budget
            try:
                ok = all(self.save_view(v, sync=True, reason="close") for v in views)
            finally:
                self.close_deadline = None
            return "saved" if ok else "cancel"
        return "discarded"

    def _keep_unsaved_for_close(self, evt: wx.CloseEvent) -> bool:
        """Before the window closes: make sure no unsaved change is lost silently. False =
        the user cancelled (the close is vetoed).

        Hot exit: the shown project is saved in the session; if that fails, or a parked
        project's session could not be saved, their modified tabs are asked about (D-21).
        No hot exit (``session.hot_exit`` off, ``--new-instance``): every modified tab is
        asked about — the parked projects' too — and "Don't Save" drops the changes from
        the sessions as well, so they do not come back on the next start (D-20)."""
        ws = self.window.workspace
        ws.finish_saves()  # a project switched away from just before: its save is done
        if ws.hot_exit():
            error = ws.try_save_sync()
            at_risk = ws.unsaved_parked(all_dirty=False)
            shown: list[EditorView] = []
            if error is not None:
                self.window.lazy.realize_dirty()
                shown = [
                    v
                    for v in self.window.views()
                    if not v.buffer.transient
                    and (v.dirty or (v.buffer.is_untitled and v.GetLength() > 0))
                ]
            views = shown + [v for _w, v in at_risk]
            if not views or not evt.CanVeto():
                return True
            reason = (
                f"The session could not be saved ({error})"
                if error
                else ("The session of a project in the background could not be saved")
            )
            return (
                self._resolve_unsaved(
                    views, verb=f"{reason}: unsaved changes would be lost.\n\nSave changes to"
                )
                != "cancel"
            )
        self.window.lazy.realize_dirty()
        shown = [v for v in self.window.views() if v.dirty]
        parked = ws.unsaved_parked(all_dirty=True)
        dirty = shown + [v for _w, v in parked]
        discard: frozenset[str] = frozenset()
        if dirty and evt.CanVeto():
            answer = self._resolve_unsaved(dirty)
            if answer == "cancel":
                return False
            if answer == "discarded":
                discard = frozenset(v.buffer.session_id for v in shown)
                ws.forget_parked(parked)
        ws.save_sync(discard)  # remember tabs/carets even without hot exit
        return True

    def reload_view(
        self,
        view: EditorView,
        *,
        encoding: str | None = None,
        confirm: bool = True,
        silent: bool = False,
    ) -> None:
        """Re-read the file from disk (optionally with a forced encoding), keeping the caret
        line/column and scroll position. ``silent``: the watcher's reload of a clean buffer —
        text typed while the file was being read is never replaced; the read goes to the
        conflict bar instead (D-4)."""
        path = view.buffer.path
        if path is None:
            return
        if view.buffer.preview_only is not None:  # its preview reads the file itself
            page = view.page
            if page is not None:
                page.previews.file_changed()
            return
        if confirm and view.dirty:
            answer = wx.MessageBox(
                f"Discard unsaved changes in {path.name} and reload?",
                "Untitled 3000",
                wx.YES_NO | wx.ICON_WARNING,
                self.window,
            )
            if answer != wx.YES:
                return
        settings = self.app.settings
        eol = str(settings.get("files.default_eol", "\n"))
        if encoding is not None:
            reader = functools.partial(read_text_file_as, path, encoding, default_eol=eol)
        else:
            reader = functools.partial(
                read_text_file,
                path,
                fallback_encoding=str(settings.get("files.fallback_encoding", "system")),
                default_eol=eol,
            )

        # The line map (carets, selections, scroll through a line diff) is computed in the
        # worker with the read: on the GUI thread it froze the window for a second or more
        # per big tab after a branch switch.
        old_text = view.GetText()

        async def read() -> tuple[LoadedText, LineMap]:
            loop = asyncio.get_running_loop()
            loaded = await loop.run_in_executor(None, reader)
            lmap = await loop.run_in_executor(None, line_map_for, old_text, loaded.text)
            return loaded, lmap

        counter = view.change_counter

        def done(result: tuple[LoadedText, LineMap]) -> None:
            nonlocal view
            loaded, lmap = result
            current = live_view(view)  # the tab may have moved meanwhile (ui/editor/move.py)
            if current is None:
                return
            view = current
            if silent and view.change_counter != counter and view.dirty:
                self._show_conflict(view, loaded.mtime_ns, loaded.size)
                return
            if view.change_counter != counter:  # edited while reading: map from the text now
                lmap = line_map_for(view.GetText(), loaded.text)
            # Map every caret/anchor and the scroll position through a line diff so they stay
            # on the "same" lines even when lines were inserted/removed above them.
            sels = [(_line_col(view, a), _line_col(view, c)) for a, c in view.selections()]
            top_doc = view.DocLineFromVisible(view.GetFirstVisibleLine())
            self._record_reload(view, path, loaded)
            view.load(loaded)

            def pos(lc: tuple[int, int]) -> int:
                line = min(lmap(lc[0]), view.GetLineCount() - 1)
                start = view.PositionFromLine(line)
                return min(start + lc[1], view.GetLineEndPosition(line))

            view.set_selections([(pos(a), pos(c)) for a, c in sels])
            view.SetFirstVisibleLine(view.VisibleFromDocLine(lmap(top_doc)))
            view.buffer.conflict = False
            view.buffer.deleted_on_disk = False
            self._page_of(view).hide_conflict()
            self.app.watcher.acknowledge(path, loaded.mtime_ns, loaded.size)
            self._recheck_fresh_load(view, loaded)
            win = self.window_of(view)  # the window showing it now
            win.configure_view(view)
            win._update_tab(view)
            win._update_status()
            self.tell(view, f"Reloaded {path.name} ({loaded.fmt.encoding_label})")
            if loaded.lossy:
                self._tell_lossy(view)

        def failed(exc: BaseException) -> None:
            self.tell_error(live_view(view) or view, f"Cannot reload {path}: {exc}")

        run_async(self.app.runtime, self.app.dispatcher, read(), on_done=done, on_error=failed)

    def _record_reload(self, view: EditorView, path: Path, loaded: LoadedText) -> None:
        """Local history, just before a reload replaces the buffer: the buffer's text (with
        unsaved edits or not: the store skips it when it is the file's newest version), then
        the new disk content (``reload``). Best effort, async; the buffer is copied only
        when its size fits ``history.max_file_kb`` (checked before the copy)."""
        history = self._history()
        if history is None:
            return
        fmt = view.buffer.fmt
        text: str | bytes | None = None
        if view.GetLength() <= history_ui.buffer_copy_limit(history.max_file_bytes, fmt.encoding):
            text = with_bom(view.GetTextRaw(), fmt) if fmt.encoding == "utf-8" else view.get_text()
        history.record_reload(path, text, loaded.fmt, fmt)

    def window_of(self, view: EditorView) -> MainFrame:
        """The window showing ``view`` now. A tab can move to another window (as a new view:
        ``ui/editor/move.py``) while a save, reload or read runs; its result is reported
        there (tab title, status bar, the language server / git / debugger bridges)."""
        from untitled3000.ui.editor_area import area_of

        area = area_of(view)
        return area.frame if area is not None else self.window

    def tell(self, view: EditorView, message: str, timeout: float = 4.0) -> None:
        """A status message about ``view``, in the status bar of the window showing it
        (a floating window's own bar)."""
        from untitled3000.ui.editor_area import area_of

        area = area_of(view)
        (area.status if area is not None else self.window.status_ctl).set_message(message, timeout)

    def tell_error(self, view: EditorView, message: str) -> None:
        """An error about ``view``, in the status bar of the window showing it."""
        from untitled3000.ui.editor_area import area_of

        area = area_of(view)
        (area.status if area is not None else self.window.status_ctl).show_error(message)

    def _page_of(self, view: EditorView) -> EditorPage:
        page = view.page or view.GetParent()
        assert isinstance(page, EditorPage)
        return page

    def handle_disk_event(self, ev: WatchEvent) -> None:
        """A watched file changed on disk: silent reload, conflict bar, or 'deleted' mark.

        Also applies to tabs of parked (warm) workspaces, so no change is missed while
        another project is shown."""
        target = normalize_path(ev.path)
        view = next((v for v in self.window.all_views() if v.buffer.path == target), None)
        if view is None:
            return
        b = view.buffer
        if b.preview_only is not None and not isinstance(ev, Deleted):
            # a preview-only tab: no text to reload — its preview reads the file again
            if (ev.mtime_ns, ev.size) != (b.disk_mtime_ns, b.disk_size):
                b.disk_mtime_ns, b.disk_size = ev.mtime_ns, ev.size
                self.app.watcher.acknowledge(ev.path, ev.mtime_ns, ev.size)
                page = view.page
                if page is not None:
                    page.previews.file_changed()
            if b.deleted_on_disk:
                b.deleted_on_disk = False
                self.window_of(view)._update_tab(view)
            return
        if isinstance(ev, Deleted):
            if not b.deleted_on_disk:
                b.deleted_on_disk = True
                self.window_of(view)._update_tab(view)
                self.tell(
                    view, f"{ev.path.name} was deleted on disk (text kept; saving recreates it)", 10
                )
            return
        action = decide(view.dirty, b.disk_mtime_ns, b.disk_size, ev)
        self._apply_disk_action(view, ev, action)

    def _apply_disk_action(
        self, view: EditorView, ev: Changed | Created, action: ReloadAction
    ) -> None:
        b = view.buffer
        if action == ReloadAction.NONE:
            if b.deleted_on_disk:
                b.deleted_on_disk = False
                self.window_of(view)._update_tab(view)
            return
        if action == ReloadAction.RELOAD:
            # keep the buffer's encoding (it may have been chosen with Reopen with Encoding)
            self.reload_view(view, encoding=b.fmt.encoding, confirm=False, silent=True)
            return
        # CONFLICT: unsaved edits + the file changed → let the user decide, never overwrite
        self._show_conflict(view, ev.mtime_ns, ev.size)

    def _show_conflict(self, view: EditorView, mtime_ns: int, size: int) -> None:
        """The file changed on disk while the buffer has unsaved edits: the conflict bar."""
        b = view.buffer
        b.conflict = True
        b.disk_mtime_ns, b.disk_size = mtime_ns, size  # don't re-prompt for this state
        b.disk_digest = None
        self.show_conflict_bar(view)

    def show_conflict_bar(self, view: EditorView) -> None:
        """The "changed on disk" bar above ``view`` for its buffer's conflict (also for a
        tab moved to another window as a new view: ``ui/editor/move.py``)."""
        b = view.buffer
        page = self._page_of(view)
        bar = page.conflict_bar

        def run(command: str) -> Callable[[], None]:
            def go() -> None:
                live = live_view(view) or view
                live.SetFocus()  # the commands act on the active tab
                self.window_of(live).run_command(command, None, "button")

            return go

        bar.on_reload = run("file.reload_from_disk")
        bar.on_keep = run("file.keep_my_version")
        bar.on_diff = run("file.show_disk_diff")
        name = b.path.name if b.path is not None else b.display_name
        page.show_conflict(f"{name} changed on disk, and you have unsaved changes.")
        self.window_of(view)._update_tab(view)

    def _recheck_fresh_load(self, view: EditorView, loaded: LoadedText) -> None:
        """A file read within one coarse mtime tick of its last change (FAT/exFAT: 2 s) may
        be rewritten with the same size and mtime, unseen by the watcher: once the tick is
        over, compare the content hash of the disk file with the loaded bytes (D-34)."""
        path, digest = view.buffer.path, loaded.digest
        if path is None or digest is None:
            return

        async def check() -> bytes:
            await asyncio.sleep(COARSE_MTIME_NS / 1e9 + 0.1)
            return await asyncio.get_running_loop().run_in_executor(None, file_hash, path)

        def done(disk_hash: bytes) -> None:
            nonlocal view
            current = live_view(view)  # the tab may have moved meanwhile (ui/editor/move.py)
            if not self.window or current is None:
                return
            view = current
            b = view.buffer
            if b.path != path or b.disk_digest is not digest:
                return  # saved, reloaded or in conflict meanwhile: that state is newer
            ev = Changed(path, loaded.mtime_ns, loaded.size)
            action = decide(
                view.dirty, b.disk_mtime_ns, b.disk_size, ev, known_hash=digest, disk_hash=disk_hash
            )
            b.disk_digest = None  # checked: from now on (mtime, size) tells changes apart
            self._apply_disk_action(view, ev, action)

        def failed(_exc: BaseException) -> None:
            pass  # gone or unreadable: the watcher reports that on its own

        run_async(self.app.runtime, self.app.dispatcher, check(), on_done=done, on_error=failed)

    def keep_mine(self, view: EditorView) -> None:
        view.buffer.conflict = False  # saving now overwrites the disk version on purpose
        self._page_of(view).hide_conflict()
        self.window_of(view)._update_tab(view)
        view.SetFocus()

    def show_disk_diff(self, view: EditorView) -> None:
        """Open a unified diff: file on disk → text in the editor."""
        path = view.buffer.path
        if path is None:
            return
        mine = view.GetText()
        reader = functools.partial(read_text_file_as, path, view.buffer.fmt.encoding)

        async def read() -> LoadedText:
            return await asyncio.get_running_loop().run_in_executor(None, reader)

        def done(loaded: LoadedText) -> None:
            diff = "".join(
                difflib.unified_diff(
                    loaded.text.splitlines(keepends=True),
                    mine.splitlines(keepends=True),
                    fromfile=f"{path.name} (on disk)",
                    tofile=f"{path.name} (editor)",
                )
            )
            d = self.new_file()
            d.SetText(diff or "(no differences)\n")
            d.set_syntax("diff")
            d.SetSavePoint()

        run_async(
            self.app.runtime,
            self.app.dispatcher,
            read(),
            on_done=done,
            on_error=lambda e: self.window.show_error(f"Cannot read {path}: {e}"),
        )
