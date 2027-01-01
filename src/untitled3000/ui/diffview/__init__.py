"""The diff view's host: diff tabs in a window (``docs/dev/diffview.md``).

* :class:`~.tab.DiffTab` — a page of one of ``frame``'s editor areas showing the diff page
  (``data/webview/diff``) for one :class:`~.sources.DiffSource`;
* :class:`~.controller.DiffController` — its protocol / loading / staging logic (no wx);
* :mod:`.sources` — the git sources; :mod:`.styles` — syntax colours from the editor's
  lexers.

This module is imported at startup (``MainFrame.context_keys`` asks :func:`has_focus`), so it
only has small helpers; the tab and everything it needs load on the first diff tab.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import wx

    from untitled3000.services.forge import ChangedFile, ChangeRequest
    from untitled3000.ui.diffview.sources import DiffSource
    from untitled3000.ui.diffview.tab import DiffTab
    from untitled3000.ui.forge.hub import ForgeState
    from untitled3000.ui.git.hub import RepoState
    from untitled3000.ui.main_frame import MainFrame

GIT_KINDS = ("working", "staged", "untracked")
#: attribute of the read-only text tab of a local history diff (the fallback without the diff
#: view) holding its ``HistoryVersion``: ``history.restore_hunk`` works from that tab too
TEXT_SOURCE_ATTR = "history_source"


def enabled(app: Any) -> bool:
    """Diffs open in the diff view (``diff.web_view`` and a web view engine); otherwise
    they open as text tabs like before 0.6.0."""
    if not bool(app.settings.get("diff.web_view", True)):
        return False
    from untitled3000.ui.webview import webview_available

    return webview_available()


def _is_tab(page: object) -> bool:
    return type(page).__name__ == "DiffTab"


def tabs(frame: MainFrame) -> list[DiffTab]:
    """The diff tabs of the shown workspace (every editor area)."""
    out: list[Any] = []
    for area in frame.areas.all():
        nb = area.notebook
        out += [p for i in range(nb.GetPageCount()) if _is_tab(p := nb.GetPage(i))]
    return out


def all_tabs(frame: MainFrame) -> list[DiffTab]:
    """The diff tabs of the shown and the parked workspaces."""
    out: list[Any] = list(tabs(frame))
    for nb in frame.workspace_notebooks():
        out += [p for i in range(nb.GetPageCount()) if _is_tab(p := nb.GetPage(i))]
    return out


def active_tab(frame: MainFrame) -> DiffTab | None:
    """The current tab of the active area when it is a diff tab."""
    page = frame.areas.active.active_page()
    return page if _is_tab(page) else None  # type: ignore[return-value]


def has_focus(frame: MainFrame, focus: wx.Window | None) -> bool:
    """The context key ``diff_focus``: the active diff tab's page has the keyboard focus."""
    tab = active_tab(frame)
    return tab is not None and tab.page.has_focus(focus)


def is_history(frame: MainFrame) -> bool:
    """The context key ``history_diff``: the active tab is a local history diff (a diff tab,
    or — without the diff view — the text tab of one, see :func:`_open_as_text`)."""
    tab = active_tab(frame)
    if tab is not None:
        return tab.controller.source.kind == "history"
    view = frame.active_view()
    return view is not None and getattr(view, TEXT_SOURCE_ATTR, None) is not None


def open_source(
    frame: MainFrame,
    source: DiffSource,
    state: RepoState | None,
    *,
    reveal: tuple[str, int] | None = None,
) -> DiffTab | None:
    """Show ``source`` in a diff tab: the existing one for the same source and file is
    selected and refreshed, else a new tab opens. Without the diff view (setting, engine)
    the diff opens as a text tab instead (None returned)."""
    if not enabled(frame.app):
        _open_as_text(frame, source, state)
        return None
    from untitled3000.ui.diffview.tab import DiffTab

    for tab in tabs(frame):
        if tab.controller.source.key == source.key:
            area = frame.areas.of_page(tab)
            if area is not None:  # in its own area
                area.notebook.SetSelection(area.notebook.GetPageIndex(tab))
            if reveal is not None:
                tab.controller.reveal(*reveal)
            tab.controller.refresh(keep=True)
            tab.focus_page()
            return tab
    nb = frame.active_notebook()  # a new diff tab opens where the user works
    tab = DiffTab(nb, frame, source, state)
    nb.AddPage(tab, tab.controller.title(), select=True)
    tab.title_changed()
    if reveal is not None:
        tab.controller.reveal(*reveal)
    tab.start()
    tab.focus_page()  # the diff keys work at once
    return tab


def open_git(
    frame: MainFrame, st: RepoState, rel: str, kind: str, *, line: int | None = None
) -> DiffTab | None:
    """The working (``kind`` "working"), staged or untracked changes of ``rel``; ``line``:
    the new side's line to put the cursor on (when it is in the diff)."""
    from untitled3000.ui.diffview import sources

    cls = {
        "working": sources.WorkingChanges,
        "staged": sources.StagedChanges,
        "untracked": sources.Untracked,
    }[kind]
    reveal = ("new", line) if line is not None else None
    return open_source(frame, cls(st.repo, rel), st, reveal=reveal)


def open_change_request(
    frame: MainFrame,
    fs: ForgeState,
    cr: ChangeRequest,
    file: ChangedFile,
    *,
    reveal: tuple[str, int] | None = None,
) -> DiffTab | None:
    """A pull / merge request's file (``cr`` = the version ``file`` was read at) with its
    review in a diff tab (``ui/diffview/review.py``); the same file of the same change
    request again: its tab, loaded again (the newest head)."""
    from untitled3000.ui.diffview.review import ChangeRequestFile

    repo = fs.repo
    if repo is None:
        return None
    return open_source(frame, ChangeRequestFile(repo, cr, file), fs.git_state, reveal=reveal)


def _open_as_text(frame: MainFrame, source: DiffSource, state: RepoState | None) -> None:
    """The fallback: the source's unified diff in a read-only text tab (``diff`` syntax)."""
    from untitled3000.core.async_bridge import run_async
    from untitled3000.core.diffview import base_name

    name = base_name(source.path)
    suffix = source.suffix()
    title = f"{name} ({suffix or 'diff'})"
    empty = "(no staged changes)\n" if source.kind == "staged" else "(no unstaged changes)\n"
    if source.kind in ("commit", "compare", "local"):
        empty = "(no changes)\n"

    def show(text: str) -> None:
        if frame:
            view = frame.git.open_text_tab(title, text or empty, syntax="diff")
            if source.kind == "history":
                setattr(view, TEXT_SOURCE_ATTR, source)

    def failed(exc: BaseException) -> None:
        if state is not None:
            frame.app.git.report(exc)
        elif frame:
            frame.show_error(str(exc))

    app = frame.app
    run_async(app.runtime, app.dispatcher, source.patch_text(), on_done=show, on_error=failed)


def file_saved(frame: MainFrame, path: Path) -> None:
    """A file was saved in ``frame``: the diff tabs of every window showing it refresh
    (debounced)."""
    for w in list(getattr(frame.app, "windows", [frame])):
        if w:
            for tab in all_tabs(w):
                tab.file_saved(path)
