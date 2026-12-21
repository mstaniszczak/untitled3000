"""State shared by the parts of the bridge: constants, per-view records, fields."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Coroutine
from pathlib import Path
from typing import TYPE_CHECKING, Any

import wx
import wx.stc as stc

from untitled3000.core.async_bridge import Cancellable
from untitled3000.ui.git.model import (
    TreeMarks,
)

if TYPE_CHECKING:
    from untitled3000.core.conflicts import Conflict
    from untitled3000.core.gitdiff import FileDiff
    from untitled3000.core.line_changes import LineChange
    from untitled3000.services.git import BlameLine, StatusEntry
    from untitled3000.ui.editor.view import EditorView
    from untitled3000.ui.git.hub import RepoHub, RepoState
    from untitled3000.ui.git.model import MarkerRuns
    from untitled3000.ui.git.pane import GitPane
    from untitled3000.ui.git.review_marks import EditorReviewMarks
    from untitled3000.ui.main_frame import MainFrame
log = logging.getLogger(__name__)


START_DELAY = 0.6  # s after the window is created: discover repositories, import the service
GUTTER_DELAY = 0.3  # s after the last edit
BLAME_IDLE = 0.6  # s without typing before the buffer is blamed again
BLAME_CARET_DELAY = 0.15  # s after the caret moved to another line (blame not cached yet)
BLAME_PAD = "    "
REVIEW_CHECK_S = 5.0  # s: the longest the commit waits for the unreviewed-hunks count
POLL_TICK = 1.0  # s between checks of the poll timer (refresh interval: git.status_poll_seconds)

TREE_COLOURS = {  # theme key → default (VS Code's git decoration colours)
    "conflicted": ("git_tree_conflicted", "#e4676b"),
    "modified": ("git_tree_modified", "#e2c08d"),
    "deleted": ("git_tree_deleted", "#c74e39"),
    "renamed": ("git_tree_renamed", "#73c991"),
    "added": ("git_tree_added", "#81b88b"),
    "untracked": ("git_tree_untracked", "#73c991"),
    "ignored": ("git_tree_ignored", "#6e7681"),
}
_UNSET = object()


class GutterFields:
    """The change gutter's part of :class:`GitDoc` (``ui/git/gutter.py``)."""

    def __init__(self) -> None:
        self.base: str | None = None  # index version of the file (None: not in the index)
        self.base_key: object = _UNSET  # status fingerprint the base was loaded for
        self.base_gen = 0
        self.changes: list[LineChange] = []
        self.conflicts: list[Conflict] = []
        # the buffer had conflict markers while open: removing them all and saving means
        # "resolved" (a binary or modify/delete conflict never has markers)
        self.had_markers = False
        self.computed = -1  # view.change_counter the changes belong to
        # the gutter marks painted now (git_decor.show_gutter); None after a line was added or
        # removed (the marks moved with their lines): the next paint starts over
        self.painted: MarkerRuns | None = None
        self.computing = False
        self.recompute = False
        self.edit_time = 0.0
        self.gutter_timer: Cancellable | None = None


class BlameFields:
    """The inline blame's part of :class:`GitDoc` (``ui/git/blame.py``)."""

    def __init__(self) -> None:
        self.blame: dict[int, BlameLine] | None = None
        self.blame_range: tuple[int, int] | None = None  # lines in blame (None: all of them)
        self.blame_counter = -1
        self.blame_head: str | None = None
        self.blame_timer: Cancellable | None = None
        self.blame_running = False
        self.blame_line: int | None = None  # line showing the annotation
        self.blame_stale = False  # the text changed: the annotation goes away


class ReviewFields:
    """The unreviewed-hunk marks' part of :class:`GitDoc` (``ui/git/review_marks.py``)."""

    def __init__(self) -> None:
        self.review_key: object = None  # what the marks shown / being computed belong to
        self.review_gen = 0
        self.review_shown = False
        self.review_cache: Any = None  # HunkCache of the last git diff HEAD
        self.review_job: Any = None  # its running job (a Future)
        self.review_held = 0  # px of the plugin column kept while the tab has unsaved edits


class GitDoc(GutterFields, BlameFields, ReviewFields):
    """Git state of one attached view (``EditorView.git_doc``): which file, and one field
    group per concern (gutter, blame, unreviewed-hunk marks; the attribute names are flat)."""

    def __init__(self, state: RepoState, path: Path, rel: str) -> None:
        GutterFields.__init__(self)
        BlameFields.__init__(self)
        ReviewFields.__init__(self)
        self.state = state
        self.path = path
        self.rel = rel
        self.handler: Callable[[stc.StyledTextEvent], None] | None = None


async def _in_thread[T](fn: Callable[..., T], *args: Any) -> T:
    return await asyncio.get_running_loop().run_in_executor(None, fn, *args)


def _compute(base: str | None, text: str, gutter: bool) -> tuple[list[LineChange], list[Conflict]]:
    from untitled3000.core.conflicts import find_conflicts
    from untitled3000.core.line_changes import line_changes

    changes = line_changes(base, text) if gutter and base is not None else []
    conflicts = find_conflicts(text) if "<<<<<<<" in text else []
    return changes, conflicts


def _import_service() -> None:
    import untitled3000.core.conflicts
    import untitled3000.core.line_changes
    import untitled3000.services.git  # noqa: F401  (warm the imports off the GUI thread)


#: conflicts whose file holds conflict markers (modify/delete, added-by-one-side and
#: both-deleted conflicts have none; neither have binary files)
TEXT_CONFLICTS = frozenset({"both_modified", "both_added"})


def has_conflict_markers(text: str) -> bool:
    """Conflict blocks (``<<<<<<<`` to ``>>>>>>>``) in ``text``."""
    from untitled3000.core.conflicts import find_conflicts

    return "<<<<<<<" in text and bool(find_conflicts(text))


def _first(fds: list[FileDiff]) -> FileDiff | None:
    return fds[0] if fds else None


def _names(rels: list[str]) -> str:
    names = [r.rsplit("/", 1)[-1] for r in rels]
    if len(names) <= 3:
        return ", ".join(names)
    return f"{', '.join(names[:2])} and {len(names) - 2} more"


class GitHost:
    def __init__(self, frame: MainFrame, pane: GitPane) -> None:
        self.frame = frame
        self.app = frame.app
        self.hub: RepoHub = frame.app.git
        self.pane = pane
        self.started = False
        self.blame_override: bool | None = None  # git.blame_toggle (this window)
        self.project_state: RepoState | None = None
        self._blame_view: EditorView | None = None
        self._indexes: list[Any] = []  # ProjectIndex objects we listen to
        self._poll_timer: Cancellable | None = None
        self._seen: dict[str, int] = {}  # repository key -> status version handled
        self._marks: TreeMarks | None = None
        self._colours: dict[str, wx.Colour] = {}
        self._busy_shown = ""
        self.review: EditorReviewMarks | None = None  # made in start(), off the startup path
        self.closed = False

    if TYPE_CHECKING:
        # Implemented by the other parts; declared once so every part type-checks alone.
        def gutter_on(self) -> bool: ...
        def blame_on(self) -> bool: ...
        def _gutter_visible(self, view: EditorView, doc: GitDoc) -> bool: ...
        def _clear_stale_blame(self, view: EditorView) -> None: ...
        def _set_blame(
            self, view: EditorView, doc: GitDoc, line: int | None, text: str = ""
        ) -> None: ...
        def _schedule_gutter(self, view: EditorView, doc: GitDoc, delay: float) -> None: ...
        def _load_base(self, view: EditorView, doc: GitDoc) -> None: ...
        def caret_moved(self, view: EditorView) -> None: ...
        def _hide_blame(self, view: EditorView) -> None: ...
        def _schedule_blame(self, view: EditorView, doc: GitDoc, delay: float) -> None: ...
        def current_state(self) -> RepoState | None: ...
        def entry(self, st: RepoState, rel: str) -> StatusEntry | None: ...
        def show_output(self, text: str, *, error: bool = False) -> None: ...
        def file_of(self, view: EditorView | None) -> tuple[RepoState, str] | None: ...
        def run(
            self,
            st: RepoState,
            coro: Coroutine[Any, Any, Any],
            *,
            label: str = "",
            done: str | Callable[[Any], None] | None = None,
            cancellable: bool = False,
            on_error: Callable[[BaseException], None] | None = None,
        ) -> None: ...
