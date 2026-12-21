"""Inline blame of the caret line."""

from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING

from untitled3000.core.async_bridge import run_async
from untitled3000.core.document import live_view
from untitled3000.ui.editor import git_decor
from untitled3000.ui.git.host import (
    BLAME_CARET_DELAY,
    BLAME_IDLE,
    BLAME_PAD,
    GitDoc,
    GitHost,
)
from untitled3000.ui.git.model import (
    blame_text,
    blame_window,
    encode_text,
    git_lines,
)

if TYPE_CHECKING:
    from untitled3000.services.git import BlameLine
    from untitled3000.ui.editor.view import EditorView

log = logging.getLogger(__name__)


class BlameMixin(GitHost):
    def _clear_stale_blame(self, view: EditorView) -> None:
        view = live_view(view) or view
        doc: GitDoc | None = view.git_doc if view else None
        if doc is not None and doc.blame_stale:
            self._set_blame(view, doc, None)

    def _set_blame(self, view: EditorView, doc: GitDoc, line: int | None, text: str = "") -> None:
        """Show ``text`` at the end of ``line`` (None: no annotation). Touches only the lines
        involved: clearing every line's annotation costs ~a notification per line."""
        old = doc.blame_line
        if old is not None and old != line:
            git_decor.set_blame_line(view, old, "")
        if line is not None and text:
            git_decor.set_blame_line(view, line, text)
            doc.blame_line = line
        else:
            if line is not None:
                git_decor.set_blame_line(view, line, "")
            doc.blame_line = None
        doc.blame_stale = False

    # -- blame ------------------------------------------------------------------------------
    def caret_moved(self, view: EditorView) -> None:
        doc: GitDoc | None = view.git_doc
        if doc is None or view is not self.frame.active_view():
            return
        if self._blame_view is not None and self._blame_view is not view:
            self._hide_blame(self._blame_view)
        self._blame_view = view
        if not self.blame_on():
            return
        line = view.GetCurrentLine()
        if line == doc.blame_line and not doc.blame_stale:
            return
        if doc.blame_line is not None:
            self._set_blame(view, doc, None)
        if self._has_blame(view, doc, line):
            self._show_blame(view, doc)
        else:
            self._schedule_blame(view, doc, BLAME_CARET_DELAY)

    @staticmethod
    def _has_blame(view: EditorView, doc: GitDoc, line: int) -> bool:
        """The blame of ``line`` in the current text is known."""
        if doc.blame is None or doc.blame_counter != view.change_counter:
            return False
        rng = doc.blame_range
        return rng is None or rng[0] <= line <= rng[1]

    def _hide_blame(self, view: EditorView) -> None:
        doc: GitDoc | None = view.git_doc if view else None
        if doc is not None:
            if doc.blame_timer is not None:
                doc.blame_timer.cancel()
                doc.blame_timer = None
            if doc.blame_line is not None:
                self._set_blame(view, doc, None)

    def _schedule_blame(self, view: EditorView, doc: GitDoc, delay: float) -> None:
        if doc.blame_timer is None:
            doc.blame_timer = self.app.dispatcher.call_later(
                delay, lambda: self._blame_tick(view, doc)
            )

    def _blame_tick(self, view: EditorView, doc: GitDoc) -> None:
        doc.blame_timer = None
        view = live_view(view) or view
        if not view or view.git_doc is not doc or self.closed or not self.blame_on():
            return
        if view is not self.frame.active_view() or view.is_large():
            return
        caret = view.GetCurrentLine()
        if self._has_blame(view, doc, caret):
            self._show_blame(view, doc)
            return
        idle = time.monotonic() - doc.edit_time
        if idle < BLAME_IDLE:
            self._schedule_blame(view, doc, BLAME_IDLE - idle)
            return
        if doc.blame_running:
            return  # its completion re-checks the version
        e = self.entry(doc.state, doc.rel)
        if e is not None and e.kind in ("untracked", "ignored"):
            doc.blame, doc.blame_range, doc.blame_counter = {}, None, view.change_counter
            return
        text = view.GetText()
        fmt = view.buffer.fmt
        contents = encode_text(("\ufeff" if fmt.bom else "") + text, fmt.encoding)
        counter = view.change_counter
        # long files: only the lines around the caret (W-17); moving out of them asks again
        window = blame_window(text, caret)
        doc.blame_running = True
        head = doc.state.status.branch.oid if doc.state.status is not None else None

        def done(lines: list[BlameLine]) -> None:
            nonlocal view
            doc.blame_running = False
            view = live_view(view) or view
            if not view or view.git_doc is not doc:
                return
            doc.blame = {bl.line: bl for bl in lines}
            doc.blame_range = window
            doc.blame_counter = counter
            doc.blame_head = head
            if self._has_blame(view, doc, view.GetCurrentLine()):
                self._show_blame(view, doc)
            else:
                delay = BLAME_IDLE if counter != view.change_counter else BLAME_CARET_DELAY
                self._schedule_blame(view, doc, delay)

        def failed(exc: BaseException) -> None:
            doc.blame_running = False
            # don't retry until the text changes
            doc.blame, doc.blame_range, doc.blame_counter = {}, None, counter
            log.info("git blame failed: %s", exc)

        run_async(
            self.app.runtime,
            self.app.dispatcher,
            doc.state.repo.blame(doc.rel, contents=contents, lines=git_lines(window, text)),
            on_done=done,
            on_error=failed,
        )

    def _show_blame(self, view: EditorView, doc: GitDoc) -> None:
        if view is not self.frame.active_view() or not self.blame_on() or doc.blame is None:
            return
        line = view.GetCurrentLine()
        text = blame_text(doc.blame.get(line))
        self._set_blame(view, doc, line, BLAME_PAD + text if text else "")

    def toggle_blame(self) -> None:
        self.blame_override = not self.blame_on()
        view = self.frame.active_view()
        if view is None:
            return
        if self.blame_override:
            self.caret_moved(view)
        else:
            self._hide_blame(view)
        self.frame.set_status_message(f"Inline blame {'on' if self.blame_override else 'off'}")
