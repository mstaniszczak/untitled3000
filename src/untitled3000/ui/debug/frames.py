"""Call stack / frames: loading, selecting, revealing sources."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from untitled3000.core.paths import openable_from_remote
from untitled3000.ui.debug.model import (
    start_error_text,
)

if TYPE_CHECKING:
    from untitled3000.services.dap import (
        StackFrame,
        Thread,
    )
    from untitled3000.ui.editor.view import EditorView

from untitled3000.ui.debug.host import (
    STACK_PAGE,
    BridgeHost,
    when_done,
)

log = logging.getLogger(__name__)


class FramesMixin(BridgeHost):
    """Frames of the debugger bridge."""

    def _stack_failed(self, gen: int, exc: BaseException) -> None:
        if gen != self._gen:
            return
        self.panes.console.error(f"Call stack: {start_error_text(exc)}\n")
        self.select_frame(None, reveal=False)

    def _load_threads(self, gen: int) -> None:
        m = self._manager
        if m is None:
            return

        def got(threads: list[Thread]) -> None:
            if gen != self._gen:
                return
            self.threads = list(threads)
            self.panes.stack_changed()

        when_done(self.app.dispatcher, m.threads(), got)

    def load_frames(self, thread_id: int, *, more: bool = False) -> None:
        """Frames of another thread (expanding it in the Call Stack), or the next page."""
        m = self._manager
        if m is None or not self.stopped:
            return
        have = self.frames.get(thread_id, [])
        start = len(have) if more else 0
        gen = self._gen

        def got(page: Any) -> None:
            if gen != self._gen:
                return
            frames = (have if more else []) + list(page.frames)
            self.frames[thread_id] = frames
            self.frames_total[thread_id] = page.total
            self.panes.stack_changed()

        when_done(self.app.dispatcher, m.stack_trace(thread_id, start, STACK_PAGE), got)

    def select_frame(
        self, frame: StackFrame | None, *, reveal: bool = True, thread_id: int | None = None
    ) -> None:
        """Make ``frame`` the context of variables, watches, console and hover."""
        self.current_frame = frame
        if thread_id is not None:
            self.current_thread = thread_id
        top_path = self.exec_mark
        if frame is not None and frame.path is not None and frame.line >= 0:
            mark = (frame.path, frame.line)
            self.frame_mark = None if mark == top_path else mark
            if reveal:
                self._reveal_frame(frame)
        else:
            self.frame_mark = None
        self.repaint_all()
        self.panes.stack_changed()
        self.refresh_inspection()
        if self.stopped:
            for v in self.frame.views():
                self._ensure_dwell(v)
        pending, self._pending_evals = self._pending_evals, []
        for expression in pending:  # typed while the stack was still loading
            self._evaluate(expression)

    def _reveal(self, path: str, line: int) -> None:
        from untitled3000.core.textpos import Pos

        if not openable_from_remote(path, self._local_roots()):
            # the adapter (maybe in a container the user does not control) named a file on
            # another computer: opening it would connect there with the user's credentials
            self.panes.console.error(f"{path}: not opened (a network path from the debugger)\n")
            return
        self.frame.open_at(path, Pos(line, 0), focus=True)

    def _local_roots(self) -> list[str]:
        """Folders the session's files may come from: the project and the configuration's
        ``cwd`` and ``pathMappings`` local roots (a project on a network share)."""
        roots = [str(r) for r in (self._sroot, self.frame.project_root) if r is not None]
        cfg = self.sconfig
        if cfg is not None:
            if cfg.cwd:
                roots.append(cfg.cwd)
            maps = cfg.extra.get("pathMappings")
            for mp in maps if isinstance(maps, list) else ():
                local = mp.get("localRoot") if isinstance(mp, dict) else None
                if isinstance(local, str) and local and "${" not in local:
                    roots.append(local)
        return roots

    def _reveal_frame(self, frame: StackFrame) -> None:
        """Show a frame's line: its file; for a source the adapter holds (``sourceReference``
        — e.g. a library inside a container) a local copy when one is known
        (``frame.ext.get("docker_sitepackages")``), else the content from the adapter in a
        read-only tab."""
        src = frame.source
        if src is None or src.source_reference <= 0:
            if frame.path is not None:
                self._reveal(frame.path, frame.line)
            return
        from untitled3000.core.docker_debug import container_path

        where = container_path(src.path) if src.path else ""
        ext = self.frame.ext
        if where and ext.has("docker_sitepackages"):
            packages = ext.get("docker_sitepackages")
            root = self.frame.project_root
            try:
                local = packages.local_source(root, where)
                note = "" if local is not None else packages.library_note(root, where)
            except Exception:
                log.debug("docker_sitepackages lookup failed for %s", where, exc_info=True)
                local, note = None, ""
            if local is not None:
                self._reveal(str(local), frame.line)
                return
            if note and note not in self._library_notes:
                self._library_notes.add(note)  # once per session
                self.panes.console.info(
                    f"{src.name or where}: read-only from the container: {note}\n"
                )
        key = where or f"<source {src.source_reference}>"
        view = self._ref_views.get(key)
        if view is not None and view and view in self.frame.views():
            self._show_ref_line(view, frame.line)
            return
        m = self._manager
        if m is None:
            return
        gen = self._gen
        name = src.name or (where.rsplit("/", 1)[-1] if where else "source")

        def got(text: str) -> None:
            if self.closed or not self.frame:
                return
            view = self._open_ref_tab(f"{name} (container, read-only)", text, where or name)
            self._ref_views[key] = view
            if gen == self._gen:
                self._show_ref_line(view, frame.line)

        def failed(exc: BaseException) -> None:
            self.panes.console.error(f"{where or name}: source not available ({exc})\n")

        when_done(self.app.dispatcher, m.source(src.source_reference, src.path), got, failed)

    def _open_ref_tab(self, title: str, text: str, name: str) -> EditorView:
        view = self.frame.new_file()
        view.buffer.title = title
        view.SetText(text)
        if name.endswith(".py") and view.buffer.syntax != "python":
            view.set_syntax("python")
        view.EmptyUndoBuffer()
        view.SetSavePoint()
        view.SetReadOnly(True)
        self.frame._update_tab(view)  # pyright: ignore[reportPrivateUsage]
        return view

    def _show_ref_line(self, view: EditorView, line: int) -> None:
        ln = max(0, min(line, view.GetLineCount() - 1))
        start, end = view.PositionFromLine(ln), view.GetLineEndPosition(ln)
        self.frame.focus_view(view)
        view.EnsureVisibleEnforcePolicy(ln)
        view.set_selections([(end, start)])
        view.VerticalCentreCaret()

    def refresh_inspection(self) -> None:
        """Variables + watches of the selected frame (after a stop, frame change, evaluate)."""
        self.panes.refresh_inspection()
        self.evaluate_watches()
