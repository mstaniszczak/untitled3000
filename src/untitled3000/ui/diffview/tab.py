"""``DiffTab``: one diff in a notebook tab — the diff page in a ``WebPage`` + its controller.

Like the documentation viewer (``ui/docs_viewer.py``) it is not an ``EditorPage``: nothing to
save, not restored with the session (0.6.0), closed by the tab bar / *File: Close*. It is the
:class:`~.controller.DiffHost` of its :class:`~.controller.DiffController`: async work runs on
the ``AsyncRuntime`` with results through the Dispatcher, git writes through the window's
git bridge (status refresh, file watcher poll), questions / menus / clipboard / the editor
through the window. Page messages are handled after the web view's callback returns
(``Dispatcher.post``), so a confirmation or a context menu never runs inside it.

Refresh: the repository's status changing (``RepoHub`` listeners, ``RepoState.version``)
and saves of the file (``diffview.file_saved``) refresh a *live* source after
``controller.REFRESH_DELAY``; a theme change re-sends the colours and the syntax runs.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Coroutine
from pathlib import Path
from typing import TYPE_CHECKING, Any

import wx

from untitled3000.core import webview as rules
from untitled3000.core.async_bridge import Cancellable, run_async
from untitled3000.core.diffview import diff_theme_vars
from untitled3000.core.paths import normalize_path, package_data_dir
from untitled3000.ui.diffview.controller import DiffController, MenuItem, StyleResult

if TYPE_CHECKING:
    from untitled3000.core.theme import Theme
    from untitled3000.ui.diffview.annotations import Job
    from untitled3000.ui.diffview.review import ReviewController
    from untitled3000.ui.diffview.sources import BufferEdit, DiffSource
    from untitled3000.ui.diffview.threads import AgentThreads
    from untitled3000.ui.forge.hub import ForgeState
    from untitled3000.ui.git.hub import RepoState
    from untitled3000.ui.main_frame import MainFrame

log = logging.getLogger(__name__)


def theme_payload(app: Any) -> dict[str, Any]:
    """``u3k.theme`` of the page: the editor's ``--u3k-*`` variables + the ``--diff-*`` ones."""
    from untitled3000.ui.plugins.web import theme_payload as base

    payload = base(app)
    payload["vars"].update(diff_theme_vars(app.theme.ui, app.theme.dark))
    return payload


class DiffTab(wx.Panel):
    def __init__(
        self, parent: wx.Window, frame: MainFrame, source: DiffSource, state: RepoState | None
    ) -> None:
        super().__init__(parent)
        from untitled3000.ui.webview.page import WebPage

        self.frame = frame
        self.app = frame.app
        self.state = state
        self._version = state.version if state is not None else None
        self.page = WebPage(
            self,
            root=package_data_dir() / "webview" / "diff",
            entry="index.html",
            label="diff",
            boot=self._boot,
            on_event=self._on_event,
            what="The diff view",
            key_frame=lambda: frame if frame else None,
        )
        sizer = wx.BoxSizer(wx.VERTICAL)
        sizer.Add(self.page, 1, wx.EXPAND)
        self.SetSizer(sizer)
        self.controller = DiffController(source, self._send, self)
        self._attach_review_assist()
        if hasattr(source, "before_discard"):  # a git source: local history keeps what goes
            source.before_discard = self.app.history_recorder.snapshot_before_revert  # pyright: ignore[reportAttributeAccessIssue]
        #: the review side of a pull / merge request's file (``review.py``), else None
        self.review: ReviewController | None = None
        if source.kind == "pr":
            from untitled3000.ui.diffview.review_host import attach_review

            self.review = attach_review(self)
            if self.review is not None:
                self.app.forge.listeners.append(self._on_forge)
        #: the review threads of an agent diff (``threads.py``), else None
        self.threads: AgentThreads | None = None
        self._threads_off: Callable[[], None] | None = None
        if source.kind == "agent":
            self._attach_threads()
        elif frame.project_root is not None:  # the questions of "ask the agent" show as notes
            from untitled3000.ui.review_assist import threads_changed

            self.app.load_review_threads(frame.project_root, lambda: threads_changed(self.app))
        self.app.git.listeners.append(self._on_repo)
        self._theme = frame.ext.on_theme(self._on_theme)
        self.Bind(wx.EVT_WINDOW_DESTROY, self._on_destroy)

    def start(self) -> None:
        self.page.ensure_built()
        self.controller.refresh(keep=False)

    def focus_page(self) -> None:
        self.page.focus_page()

    def _on_destroy(self, evt: wx.WindowDestroyEvent) -> None:
        evt.Skip()
        if evt.GetEventObject() is not self:
            return
        self.controller.close()
        self._settings_sub.dispose()
        if self._threads_off is not None:
            self._threads_off()
        if self._on_repo in self.app.git.listeners:
            self.app.git.listeners.remove(self._on_repo)
        if self._on_forge in self.app.forge.listeners:
            self.app.forge.listeners.remove(self._on_forge)
        self._theme.dispose()

    # -- review assist --------------------------------------------------------------------------
    def _attach_threads(self) -> None:
        """Threads on an agent diff: the page's thread UI over the review thread store."""
        from untitled3000.ui.diffview.threads import attach
        from untitled3000.ui.diffview.threads_host import TabThreadsHost

        host = TabThreadsHost(self)
        self.threads = attach(self.controller, host)
        if self.threads is not None:
            self._threads_off = host.store.subscribe(self.threads.send_threads)

    def _attach_review_assist(self) -> None:
        """The per-hunk annotations of the review assist (``docs/dev/review-assist.md``):
        providers run off the GUI thread for each document this tab shows."""
        from untitled3000.ui.diffview.annotations import AnnotationChannel

        channel = AnnotationChannel(
            self.controller,
            self.app.review_providers,
            self._submit,
            enabled=lambda: bool(self.app.settings.get("review.enabled", True)),
        )
        channel.on_counts = self._counts_changed
        self._settings_sub = self.app.settings.subscribe(self._on_settings)

    def _counts_changed(self) -> None:
        """The reviewed counts of this tab changed: the status field follows when it is the
        active tab (``ui/reviewed/subsystem.py``)."""
        if not self or not self.frame or not self.frame.ext.has("review_field"):
            return
        from untitled3000.ui import diffview

        if diffview.active_tab(self.frame) is self:
            self.frame.ext.get("review_field").update()

    def _submit(
        self,
        coro: Coroutine[Any, Any, Any],
        on_done: Callable[[Any], None],
        on_error: Callable[[BaseException], None],
    ) -> Job:
        return run_async(
            self.app.runtime,
            self.app.dispatcher,
            coro,
            on_done=lambda r: on_done(r) if self else None,
            on_error=lambda e: on_error(e) if self else None,
        )

    def _on_settings(self, changed: set[str]) -> None:
        if self and "diff.minimap" in changed:
            self.controller.set_minimap(bool(self.app.settings.get("diff.minimap", True)))
        if self and "review.enabled" in changed:
            # rebuilt without reloading: the annotations come (or go) with the new init
            self.controller.refresh(keep=True, reload=False)

    # -- page ---------------------------------------------------------------------------------
    def _boot(self) -> dict[str, Any]:
        return {"data": None, "state": None, "theme": theme_payload(self.app), "dialog": False}

    def _send(self, msg: dict[str, Any]) -> bool:
        if not self:
            return False
        try:
            text = rules.encode_json(msg, max_bytes=rules.MAX_POST_BYTES, what="diff")
        except (TypeError, ValueError) as e:
            log.warning("diff view: message not sent: %s", e)
            self.frame.set_status_message(f"The diff cannot be shown: {e}")
            return False
        return self.page.send(text)

    def _on_event(self, msg: rules.PageMessage) -> None:
        if msg.type == "ready":
            self.controller.page_ready()
        elif msg.type == "message":
            data = msg.data
            # after the web view's callback (a question / menu must not run inside it)
            self.app.dispatcher.post(lambda: self.controller.on_message(data) if self else None)
        elif msg.type == "error":
            log.warning("diff page: %s", msg.data)

    def _on_theme(self, _theme: Theme) -> None:
        if not self or not self.page.built:
            return
        self.page.apply_theme(
            rules.encode_json(theme_payload(self.app), max_bytes=rules.MAX_POST_BYTES)
        )
        self.controller.refresh(keep=True, reload=False)  # syntax colours of the new theme

    # -- refresh ------------------------------------------------------------------------------
    def _on_repo(self, st: RepoState) -> None:
        if not self or st is not self.state or st.version == self._version:
            return
        self._version = st.version
        if self.controller.source.live:
            self.controller.schedule_refresh()

    def _on_forge(self, fs: ForgeState) -> None:
        """The forge state of this repository reloaded: the review threads again (a pull
        / merge request's head moving is noted in the status bar)."""
        if not self or self.review is None or fs.git_state is not self.state or fs.loading:
            return
        self.review.forge_reloaded(fs.last_load)

    def file_saved(self, path: Path) -> None:
        own = self.controller.source.worktree_path()
        if not self.controller.source.live or own is None:
            return
        if normalize_path(own) == normalize_path(path):
            sync = getattr(self.controller.source, "sync_buffer", None)
            if sync is not None:  # a local history diff: its right side is the buffer's text
                sync()
            self.controller.schedule_refresh()

    # -- DiffHost -----------------------------------------------------------------------------
    def run(
        self,
        coro: Coroutine[Any, Any, Any],
        on_done: Callable[[Any], None],
        on_error: Callable[[BaseException], None],
        *,
        write: bool = False,
    ) -> None:
        def done(result: Any) -> None:
            if self:
                on_done(result)

        def failed(exc: BaseException) -> None:
            if self:
                on_error(exc)

        st = self.state
        if write and st is not None:
            if not self.app.git.enabled():
                coro.close()
                failed(RuntimeError("Git is not available"))
                return
            self.frame.git.run(st, coro, done=done, on_error=failed)
            return
        run_async(self.app.runtime, self.app.dispatcher, coro, on_done=done, on_error=failed)

    def later(self, delay: float, fn: Callable[[], None]) -> Cancellable:
        return self.app.dispatcher.call_later(delay, lambda: fn() if self else None)

    def setting(self, key: str, default: Any = None, *, syntax: str | None = None) -> Any:
        return self.app.settings.get(key, default, syntax=syntax)

    def syntax_of(self, path: str) -> str:
        from untitled3000.core.syntax import detect_syntax

        return detect_syntax(path, self.app.settings.get("files.associations") or {})

    def encoding_of(self, path: Path | None) -> str | None:
        if path is None:
            return None
        view = self.frame.find_view(normalize_path(path))
        return view.buffer.fmt.encoding if view is not None else None

    def confirm(self, message: str, action: str) -> bool:
        from untitled3000.ui.git import dialogs

        return dialogs.confirm(self.frame, message, action=action)

    def status(self, text: str) -> None:
        if self.frame:
            self.frame.set_status_message(text)

    def copy(self, text: str) -> None:
        from untitled3000.ui.plugins.host_services import WxClipboard

        try:
            WxClipboard().set_text(text)
        except (OSError, ValueError) as e:
            self.status(f"Copy failed: {e}")

    def open_file(self, path: Path, line: int, column: int) -> None:
        from untitled3000.core.textpos import Pos

        self.frame.open_at(path, Pos(max(0, line - 1), max(0, column)))

    def open_text(self, title: str, text: str, syntax: str, line: int) -> None:
        view = self.frame.git.open_text_tab(title, text, syntax=syntax)
        target = max(0, min(line - 1, view.GetLineCount() - 1))
        view.GotoLine(target)
        view.EnsureVisibleEnforcePolicy(target)
        view.VerticalCentreCaret()

    def popup_menu(self, items: list[MenuItem], x: int, y: int) -> None:
        if not items or not self:
            return
        menu = wx.Menu()
        for label, fn in items:
            if label == "-":
                menu.AppendSeparator()
                continue
            mi = menu.Append(wx.ID_ANY, label)
            if fn is None:
                mi.Enable(False)
            else:
                menu.Bind(wx.EVT_MENU, lambda _e, f=fn: f(), mi)
        pos = self.page.FromDIP(wx.Point(x, y))
        self.PopupMenu(menu, pos)
        menu.Destroy()

    def apply_buffer(
        self,
        edit: BufferEdit,
        on_done: Callable[[], None],
        on_error: Callable[[BaseException], None],
    ) -> None:
        from untitled3000.ui.diffview.buffer_op import apply_buffer_edit

        apply_buffer_edit(
            self.frame,
            edit,
            lambda: on_done() if self else None,
            lambda exc: on_error(exc) if self else None,
        )

    def style(
        self,
        syntax: str,
        old: str | None,
        new: str | None,
        done: Callable[[StyleResult | None], None],
    ) -> Cancellable | None:
        from untitled3000.ui.diffview.styles import styler_of

        return styler_of(self.frame).style(syntax, old, new, lambda r: done(r) if self else None)

    def title_changed(self) -> None:
        if not self:
            return
        area = self.frame.areas.of_page(self)  # any editor area (none: parked)
        if area is None:
            return
        nb = area.notebook
        idx = nb.GetPageIndex(self)
        nb.SetPageText(idx, self.controller.title())
        nb.SetPageToolTip(idx, self.controller.tooltip())
