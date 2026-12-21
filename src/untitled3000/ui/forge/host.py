"""State shared by the parts of the bridge: constants, per-view records, fields."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import wx.stc as stc

from untitled3000.ui.forge import LazyModule

if TYPE_CHECKING:
    from untitled3000.core.patch_lines import PatchMap
    from untitled3000.services.forge import (
        ChangedFile,
        ChangeRequest,
        Comment,
        ReviewThread,
        ThreadLocation,
    )
    from untitled3000.ui.editor.view import EditorView
    from untitled3000.ui.forge import decor, model
    from untitled3000.ui.forge.hub import ForgeHub, ForgeState
    from untitled3000.ui.forge.inbox import InboxView
    from untitled3000.ui.forge.pane import ReviewPane
    from untitled3000.ui.main_frame import MainFrame
else:
    decor = LazyModule("untitled3000.ui.forge.decor")
    model = LazyModule("untitled3000.ui.forge.model")


START_DELAY = 1.5  # s after the window is created before the first tick
TICK = 1.0  # s between ticks (repository / branch changes, refresh interval)
MODES: tuple[model.ThreadsMode, ...] = ("full", "compact", "off")


@dataclass(eq=False)
class ThreadItem:
    thread: ReviewThread
    loc: ThreadLocation
    handle: int = -1  # anchor marker (decor.ANCHOR_MARKER); -1: no line


@dataclass(eq=False)
class PatchTab:
    """A change request's diff in a read-only tab: what it shows, so comments and threads
    can be placed on its rows (``files[i]`` is ``pmap.files[i]``)."""

    view: EditorView
    fs: ForgeState
    cr: ChangeRequest  # as of when the diff was read: its head_sha / diff refs are the tab's
    files: tuple[ChangedFile, ...]
    pmap: PatchMap
    threads: list[ReviewThread] | None = None  # own copy (not the checked-out one); None: unread
    loaded_at: float = -1.0  # the ForgeState.last_load the own threads follow
    loading: bool = False
    version: int = 0  # grows when the own threads or the diff change
    noted_head: str = ""  # the newer head the status bar mentioned already


@dataclass(eq=False)
class ReviewDoc:
    """Review threads shown in one editor view."""

    view: EditorView
    rel: str
    key: tuple[Any, ...] | None = None  # (repository, state version, number) mapped
    items: list[ThreadItem] = field(default_factory=list)
    gen: int = 0
    mapping: bool = False
    mapping_key: tuple[Any, ...] | None = None  # what the running mapping is for
    margin_keep: int | None = None
    handler: Callable[[stc.StyledTextEvent], None] | None = None
    zoom_handler: Callable[[stc.StyledTextEvent], None] | None = None
    defined: bool = False
    patch: PatchTab | None = None  # a diff tab (rows, not file lines)


def _first_changed_line(f: ChangedFile) -> int:
    """1-based new-side line of the first hunk (1 without a patch)."""
    import re

    m = re.search(r"^@@ -\d+(?:,\d+)? \+(\d+)", f.patch or "", re.M)
    return max(1, int(m.group(1))) if m else 1


def _goto(view: EditorView, line: int) -> None:
    line = max(0, min(line, view.GetLineCount() - 1))
    view.GotoLine(line)
    view.EnsureVisibleEnforcePolicy(line)
    view.VerticalCentreCaret()


def _short(text: str, width: int = 30) -> str:
    s = " ".join(text.split())
    return s if len(s) <= width else s[: width - 1] + "…"


class ForgeHost:
    def __init__(self, frame: MainFrame, pane: ReviewPane) -> None:
        self.frame = frame
        self.app = frame.app
        self.hub: ForgeHub = frame.app.forge
        self.pane = pane
        self.fs: ForgeState | None = None
        self.docs: dict[int, ReviewDoc] = {}  # id(view) → doc
        self.patches: dict[int, PatchTab] = {}  # id(view) → a change request's diff tab
        self.resolved_override: bool | None = None  # forge.toggle_resolved_threads
        self.closed = False
        self._status = ""

    if TYPE_CHECKING:
        inbox: InboxView  # made by ForgeBridge

        # Implemented by the other parts; declared once so every part type-checks alone.
        def threads_mode(self) -> model.ThreadsMode: ...
        def show_resolved(self) -> bool: ...
        def pane_shown(self) -> bool: ...
        def ensure_loaded(self, *, retry: bool = False) -> ForgeState | None: ...
        def patch_tab(self, view: EditorView | None) -> PatchTab | None: ...
        def is_current(self, tab: PatchTab) -> bool: ...
        def update_view(self, view: EditorView) -> None: ...
        def remap(self, view: EditorView) -> None: ...
        def paint(self, doc: ReviewDoc) -> None: ...
        def need_repo(self) -> ForgeState | None: ...
        def need_current(
            self, *, open_only: bool = True
        ) -> tuple[ForgeState, ChangeRequest] | None: ...
        def target(self) -> tuple[ForgeState, ChangeRequest] | None: ...
        def run(
            self,
            fs: ForgeState,
            coro: Any,
            *,
            label: str = "",
            done: str | Callable[[Any], None] | None = None,
            on_error: Callable[[BaseException], None] | None = None,
            reload: bool = True,
            cr: ChangeRequest | None = None,
            what: str | None = None,
        ) -> None: ...
        def reply(self, fs: ForgeState, cr: ChangeRequest, thread: ReviewThread) -> None: ...
        def set_resolved(
            self, fs: ForgeState, cr: ChangeRequest, thread: ReviewThread, resolved: bool
        ) -> None: ...
        def edit(self, fs: ForgeState, cr: ChangeRequest, comment: Comment) -> None: ...
        def delete(self, fs: ForgeState, cr: ChangeRequest, comment: Comment) -> None: ...
        def apply_suggestion(
            self, view: EditorView, item: ThreadItem, comment: Comment | None = None
        ) -> None: ...
        def add_comment(self, view: EditorView | None) -> None: ...
        def refresh_patch(self, tab: PatchTab) -> None: ...
        def show_pane(
            self, *, select: ChangeRequest | None = None, current: bool = False
        ) -> None: ...
