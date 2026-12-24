"""Workspace = what a window shows for one project (or the scratch session): tabs with
carets/scroll/folds, unsaved buffers (hot exit) and side bar state.

* :func:`capture` turns the window into a core ``Session`` + dirty buffer texts and their undo
  histories (GUI thread); restored tabs not built yet (``ui/lazy_tabs.py``) are written back
  unchanged. Tab groups of a split editor area are saved with their layout; floating editor
  windows go to ``misc["windows"]`` (``core/window_session.py``).
* :func:`restore` rebuilds tabs (and tab groups, and floating windows) from a saved session:
  every tab appears at once as a light placeholder, only the shown ones are loaded
  (asynchronously) — no file-system call on the GUI thread (docs/dev/sessions.md).
* :class:`WorkspaceManager` saves sessions (async autosave, sync on close), restores the last
  project at startup and switches projects.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import inspect
import json
import logging
import time
import weakref
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import wx
import wx.stc as stc

from untitled3000.core import startup_trace as trace
from untitled3000.core import tab_layout
from untitled3000.core.async_bridge import run_async
from untitled3000.core.buffer import Buffer
from untitled3000.core.paths import normalize_path, path_key
from untitled3000.core.session import (
    GroupState,
    LayoutState,
    Session,
    SessionStore,
    SidebarState,
    ViewState,
    WindowGeometry,
    session_key,
)
from untitled3000.core.textfile import TextFormat
from untitled3000.core.undo_journal import JournalSnapshot
from untitled3000.core.view_state import keep_plugins
from untitled3000.core.window_session import (
    FloatingWindowState,
    fit_geometry,
    parse_active_window,
    parse_windows,
    set_windows,
)
from untitled3000.ui.forge import model as forge_model

if TYPE_CHECKING:
    from untitled3000.core.screen import Rect
    from untitled3000.ui.editor.view import EditorView
    from untitled3000.ui.editor_area import EditorArea
    from untitled3000.ui.lazy_tabs import TabPlaceholder
    from untitled3000.ui.main_frame import MainFrame
    from untitled3000.ui.tabs import EditorTabs

log = logging.getLogger(__name__)

DirtyBuffers = dict[str, tuple[str, TextFormat]]
Histories = dict[str, JournalSnapshot]


def _buffer_id(view: EditorView) -> str:
    return view.buffer.session_id


#: session_id → (change_counter, text, undo history) of a tab's last capture: a tab not
#: edited since is not copied out of Scintilla again (GetText of every modified tab every
#: 15 s); see :class:`WorkspaceManager`
type TextCache = dict[str, tuple[int, str, JournalSnapshot | None]]


def folded_lines(view: EditorView) -> list[int]:
    """Header lines of the collapsed folds (``ContractedFoldNext``: one call per fold, not
    a Python loop over every line)."""
    out: list[int] = []
    line = view.ContractedFoldNext(0)
    while line >= 0:
        out.append(line)
        line = view.ContractedFoldNext(line + 1)
    return out


def _text_of(view: EditorView, cache: TextCache | None) -> tuple[str, JournalSnapshot | None]:
    sid = view.buffer.session_id
    hit = cache.get(sid) if cache is not None else None
    if hit is not None and hit[0] == view.change_counter:
        return hit[1], hit[2]
    text, history = view.GetText(), view.history_snapshot()
    if cache is not None:
        cache[sid] = (view.change_counter, text, history)
    return text, history


def _view_state(
    view: EditorView, *, discard: bool = False, cache: TextCache | None = None
) -> tuple[ViewState, tuple[str, TextFormat] | None, JournalSnapshot | None]:
    """``discard``: the user chose not to save this tab's changes — no text is kept.
    Returns the state, the text to keep (with its format) and its undo history."""
    b = view.buffer
    folded = folded_lines(view)
    unsaved = not discard and (view.dirty or (b.is_untitled and view.GetLength() > 0))
    # an empty untitled tab is kept too while a plugin keeps state for it (a SQL console)
    keep_text = unsaved or (not discard and b.is_untitled and bool(b.plugin_state))
    page = getattr(view, "page", None)
    state = ViewState(
        path=b.path,
        untitled_id=None if b.path else str(b.untitled_index),
        display_name=b.display_name,
        syntax=b.syntax,
        syntax_chosen=b.syntax_chosen,
        encoding=b.fmt.encoding,
        eol=b.fmt.eol,
        bom=b.fmt.bom,
        selections=view.selections(),
        first_visible_line=view.DocLineFromVisible(view.GetFirstVisibleLine()),
        folded_lines=folded,
        dirty=unsaved,
        buffer_id=_buffer_id(view) if keep_text else None,
        disk_mtime_ns=b.disk_mtime_ns,
        disk_size=b.disk_size,
        preview=page.previews.session_state() if page is not None else None,
        preview_only=b.preview_only,
        plugin_state=dict(b.plugin_state),
    )
    if not keep_text:
        return state, None, None
    text, history = _text_of(view, cache)
    return state, (text, b.fmt), history


def _capture_groups(
    nb: EditorTabs,
    discard: frozenset[str],
    cache: TextCache | None,
    buffers: DirtyBuffers,
    histories: Histories,
) -> tuple[list[GroupState], list[int], int]:
    """The tab groups of one editor area that have tabs to save, the ids of those groups
    and the index of the active one; kept texts / histories are added to ``buffers`` /
    ``histories``."""
    from untitled3000.ui.editor.page import EditorPage
    from untitled3000.ui.lazy_tabs import TabPlaceholder

    groups: list[GroupState] = []
    kept: list[int] = []  # ids of the tab groups saved (a group of only docs tabs is not)
    active_group = 0
    for gid, pages in zip(nb.group_ids(), nb.groups(), strict=True):
        tabs: list[ViewState] = []
        selected = nb.group_selection(gid)
        active = 0
        for page in pages:
            if page is selected:
                active = len(tabs)
            if isinstance(page, TabPlaceholder):  # not built yet: its restored state, unchanged
                tabs.append(page.state)
                if page.text is not None and page.state.buffer_id:
                    buffers[page.state.buffer_id] = page.text
                    if page.history is not None:
                        histories[page.state.buffer_id] = page.history
                continue
            if not isinstance(page, EditorPage):
                continue  # documentation viewer
            view = page.view
            dropped = view.buffer.session_id in discard
            if (dropped and view.buffer.is_untitled) or view.buffer.transient:
                continue
            state, text, history = _view_state(view, discard=dropped, cache=cache)
            tabs.append(state)
            if text is not None and state.buffer_id:
                buffers[state.buffer_id] = text
                if history is not None:
                    histories[state.buffer_id] = history
        if not tabs:
            continue
        if gid == nb.active_group():
            active_group = len(groups)
        groups.append(GroupState(tabs, min(active, len(tabs) - 1)))
        kept.append(gid)
    return groups, kept, active_group


#: the geometry of each floating window at its last capture (for a minimised window)
_last_geometry: weakref.WeakKeyDictionary[EditorArea, WindowGeometry] = weakref.WeakKeyDictionary()


def window_geometry(area: EditorArea) -> WindowGeometry:
    """Where a floating window is (screen pixels). A minimised window has no useful
    rectangle: the one it had when last captured (or restored) is used then, else a default
    size next to the main window."""
    host = area.host
    if host.IsIconized():
        last = _last_geometry.get(area)
        if last is not None:
            return last
        m = area.frame.GetRect() if not area.frame.IsIconized() else wx.Rect(0, 0, 800, 600)
        return WindowGeometry(m.x + 40, m.y + 40, 800, 600)
    r = host.GetRect()
    geometry = WindowGeometry(r.x, r.y, max(r.width, 1), max(r.height, 1), host.IsMaximized())
    _last_geometry[area] = geometry
    return geometry


def _capture_floating(
    frame: MainFrame,
    session: Session,
    discard: frozenset[str],
    cache: TextCache | None,
    buffers: DirtyBuffers,
    histories: Histories,
) -> None:
    """The floating windows of the shown workspace into ``session.misc["windows"]`` (and
    ``misc["active_window"]`` when one of them is the active area)."""
    windows: list[FloatingWindowState] = []
    active: int | None = None
    for area in frame.areas.floating():
        nb = area.notebook
        groups, kept, active_group = _capture_groups(nb, discard, cache, buffers, histories)
        if not groups:
            continue  # nothing to restore (only documentation tabs, or empty)
        tree, _orientation, _ratios = nb.layout_snapshot(kept)
        layout = tab_layout.from_json(tree, len(groups)) if tree is not None else 0
        if layout is None:  # pragma: no cover - layout_snapshot writes valid trees
            layout = tab_layout.flat("horizontal", [], len(groups))
        if area is frame.areas.active:
            active = len(windows)
        windows.append(FloatingWindowState(window_geometry(area), groups, layout, active_group))
    set_windows(session, windows, active)


def capture(
    frame: MainFrame, discard: frozenset[str] = frozenset(), cache: TextCache | None = None
) -> tuple[Session, DirtyBuffers, Histories]:
    """The shown workspace as a session, its floating windows included. ``discard``:
    ``Buffer.session_id`` of tabs whose changes the user chose not to save (file tabs are
    kept clean, untitled ones dropped). ``cache``: texts of earlier captures, reused for tabs
    not edited since (updated)."""
    buffers: DirtyBuffers = {}
    histories: Histories = {}
    nb = frame.notebook
    groups, kept, active_group = _capture_groups(nb, discard, cache, buffers, histories)
    tree, orientation, ratios = nb.layout_snapshot(kept)
    sidebar = SidebarState()
    sidebar.visible = frame.panes.is_shown("files")
    sb = frame.sidebar
    if sb is not None:
        sidebar.expanded = sb.expanded_relative()
    misc: dict[str, Any] = {"pane_layout": frame.panes.save()}  # AUI perspective, per project
    if tree is not None:
        misc["tab_layout"] = tree  # nested splits of the tab groups (core/tab_layout.py)
    debug = getattr(frame, "debug", None)
    if debug is not None:
        misc["debug"] = debug.capture()  # breakpoints, watches, last launch configuration
    review = getattr(frame, "review_pane", None)
    if review is not None:  # the Code Review pane's filter (Waiting for my review ...)
        misc[forge_model.SESSION_FILTER_KEY] = review.saved_filter
    plugins = getattr(frame.app, "plugins", None)
    if plugins is not None and plugins.ui.web_states:
        misc["web_panes"] = plugins.ui.web_session()  # plugin web panes' states (API 1.2.0)
    trees = plugins.ui.tree_session(frame) if plugins is not None else None
    if trees:
        misc["tree_views"] = trees  # plugin tree views' states in this window (API 1.3.0)
    session = Session(
        project_root=frame.project_root,
        groups=groups or [GroupState()],
        active_group=active_group,
        layout=LayoutState(orientation, ratios),
        sidebar=sidebar,
        misc=misc,
    )
    _capture_floating(frame, session, discard, cache, buffers, histories)
    return session, buffers, histories


def apply_view_state(view: EditorView, state: ViewState) -> None:
    """Carets, folds and scroll for a freshly loaded view (positions are clamped); a syntax
    the user picked comes back too (the file was detected again when it was read)."""
    from untitled3000.core.syntax import is_known

    if state.syntax_chosen and is_known(state.syntax) and view.buffer.syntax != state.syntax:
        view.set_syntax(state.syntax)
    n = view.GetLength()
    if state.folded_lines:
        last = min(max(state.folded_lines) + 1, view.GetLineCount() - 1)
        view.Colourise(0, view.PositionFromLine(last))  # fold levels need lexing
        for line in sorted(state.folded_lines, reverse=True):
            if (
                line < view.GetLineCount()
                and view.GetFoldExpanded(line)
                and (view.GetFoldLevel(line) & stc.STC_FOLDLEVELHEADERFLAG)
            ):
                view.ToggleFold(line)
    sels = [(min(a, n), min(c, n)) for a, c in state.selections] or [(0, 0)]
    view.set_selections(sels)
    view.SetFirstVisibleLine(
        view.VisibleFromDocLine(min(state.first_visible_line, view.GetLineCount() - 1))
    )
    page = getattr(view, "page", None)
    if state.preview is not None and page is not None:
        page.previews.restore(state.preview)  # layout, sash, … of the tab's preview


type _Picked = list[list[tuple[ViewState, tuple[str, TextFormat] | None]]]


def _pick(
    frame: MainFrame,
    groups: list[GroupState],
    buffers: DirtyBuffers,
    seen: set[str],
    known: Callable[[str], bool] | None,
) -> _Picked:
    """Per group, the tabs to restore with their hot-exit text: not an empty untitled tab,
    not a file already open (in this window, or earlier in this restore: ``seen``)."""
    out: _Picked = []
    for group in groups:
        tabs: list[tuple[ViewState, tuple[str, TextFormat] | None]] = []
        for state in group.tabs:
            if state.plugin_state and known is not None:  # not of uninstalled plugins
                state.plugin_state = keep_plugins(state.plugin_state, known)
            text = buffers.get(state.buffer_id or "")
            if text is None and state.path is None:
                continue  # an empty untitled tab
            if state.path is not None:
                key = path_key(state.path)
                if key in seen or frame.find_view(state.path) is not None:
                    continue
                seen.add(key)
            tabs.append((state, text))
        out.append(tabs)
    return out


def _place(
    frame: MainFrame,
    nb: EditorTabs,
    groups: list[GroupState],
    picked: _Picked,
    gids: list[int],
    active_group: int,
    histories: Histories,
) -> None:
    """Placeholders for ``picked`` in ``nb``'s groups ``gids``; each group shows its saved
    tab, the group ``active_group`` (an index) is the active one."""
    shown: dict[int, TabPlaceholder] = {}  # group index → its placeholder to show
    for gi, (group, tabs) in enumerate(zip(groups, picked, strict=True)):
        wanted = group.tabs[min(group.active, len(group.tabs) - 1)] if group.tabs else None
        for state, text in tabs:
            ph = frame.lazy.add(
                state,
                text=text,
                history=histories.get(state.buffer_id or ""),
                group=gids[gi],
                notebook=nb,
            )
            if state is wanted or gi not in shown:
                shown[gi] = ph
    nb.prune_empty_groups()  # e.g. a group whose files were all open already
    for ph in shown.values():
        nb.select_in_group(ph)
    active = shown.get(active_group) or next(iter(shown.values()), None)
    if active is not None:
        nb.SetSelection(nb.GetPageIndex(active))


def _displays() -> tuple[list[Rect], int]:
    """The client rectangles of the connected displays and the primary one's index."""
    areas: list[Rect] = []
    primary = 0
    for i in range(wx.Display.GetCount()):
        d = wx.Display(i)
        a = d.GetClientArea()
        areas.append((a.x, a.y, a.width, a.height))
        if d.IsPrimary():
            primary = i
    return areas, primary


def _restore_floating(
    frame: MainFrame,
    session: Session,
    buffers: DirtyBuffers,
    histories: Histories,
    seen: set[str],
    known: Callable[[str], bool] | None,
) -> tuple[bool, EditorArea | None]:
    """The floating windows of ``session.misc["windows"]``, placed on the displays connected
    now, with placeholder tabs. Returns whether any window was opened and the one that was
    active (None: the main window). A window none of whose tabs is restored (files open
    already, empty untitled tabs) is not opened; when no window can be opened, its tabs go
    to the main window (nothing is lost)."""
    from untitled3000.ui.editor_area import area_of

    windows = parse_windows(session.misc)
    if not windows:
        return False, None
    active_index = parse_active_window(session.misc)
    displays, primary = _displays()
    # the floating window frame (F4, ui/floating_window.py): creates, registers and shows it
    create = getattr(frame, "create_floating_window", None)
    opened = False
    active: EditorArea | None = None
    for i, w in enumerate(windows):
        picked = _pick(frame, w.groups, buffers, seen, known)
        if not any(picked):
            continue
        area: EditorArea | None = None
        if create is not None:
            g = fit_geometry(w.geometry, displays, primary)
            try:
                win = _create_window(create, wx.Rect(g.x, g.y, g.width, g.height))
            except Exception:  # e.g. too many windows: the tabs must still come back
                log.exception("could not open a floating window")
                win = None
            area = area_of(win) if win else None
            if area is not None:
                _last_geometry[area] = g  # until captured (a window minimised before that)
                if g.maximized:
                    area.host.Maximize()
        if area is None:  # no floating window possible: its tabs join the main window
            log.warning("floating window not restored; its tabs open in the main window")
            for tabs in picked:
                for state, text in tabs:
                    frame.lazy.add(state, text=text, history=histories.get(state.buffer_id or ""))
            continue
        opened = True
        nb = area.notebook
        count = len(w.groups)
        tree = tab_layout.to_json(w.layout, {g: g for g in range(count)}) if count > 1 else None
        gids = nb.prepare_groups(count, tree, "horizontal", [])
        nb.Freeze()
        try:
            _place(frame, nb, w.groups, picked, gids, w.active_group, histories)
        finally:
            nb.Thaw()
        if i == active_index:
            active = area
    return opened, active


def _create_window(create: Callable[..., Any], rect: wx.Rect) -> Any:
    """``create_floating_window(rect=…)``, without activating the window where it can be
    asked (``activate=False``): the restore decides which window is active."""
    try:
        params = inspect.signature(create).parameters
    except TypeError, ValueError:
        params = {}
    takes = "activate" in params or any(p.kind is p.VAR_KEYWORD for p in params.values())
    return create(rect=rect, activate=False) if takes else create(rect=rect)


def activate_area(frame: MainFrame, area: EditorArea) -> None:
    """``area`` becomes the active one again (a restore, a project shown again), and
    everything that follows the active editor is refreshed once, also when it was active
    already. Its window comes to the front only while one of this window's frames has the
    foreground (never taken from another app)."""
    if frame.is_active() and area.host and not area.host.IsActive():
        area.host.Raise()
    before = frame.areas.active
    frame.focus_area(area)  # refreshes when the active area changed
    if frame.areas.active is before:
        frame._on_page_changed()


def restore(
    frame: MainFrame,
    session: Session,
    buffers: DirtyBuffers,
    histories: Histories | None = None,
) -> None:
    groups = session.groups or [GroupState()]
    active_group = min(max(session.active_group, 0), len(groups) - 1)
    histories = histories or {}
    debug = getattr(frame, "debug", None)
    if debug is not None:  # before the tabs: their breakpoint markers come from it
        debug.restore_state(session.project_root, session.misc.get("debug"))
    review = getattr(frame, "review_pane", None)
    if review is not None:
        review.restore_filter(session.misc.get(forge_model.SESSION_FILTER_KEY))
    plugins = getattr(frame.app, "plugins", None)
    if plugins is not None:
        plugins.ui.restore_web_session(session.misc.get("web_panes"))
        plugins.ui.restore_tree_session(frame, session.misc.get("tree_views"))
    nb = frame.notebook
    seen: set[str] = set()
    known = plugins.knows_plugin if plugins is not None else None
    # one batch, no repaint per tab; placeholders only (no editor, no stat, no read)
    frame._bulk = True
    nb.Freeze()
    try:
        with trace.span("restore_placeholders"):
            picked = _pick(frame, groups, buffers, seen, known)
            # the saved tab groups (an editor area with tabs already keeps its single group)
            layout = session.layout
            gids = nb.prepare_groups(
                len(groups), session.misc.get("tab_layout"), layout.orientation, layout.ratios
            )
            _place(frame, nb, groups, picked, gids, active_group, histories)
    finally:
        nb.Thaw()
        frame._bulk = False
    frame._bulk = True
    try:
        with trace.span("restore_floating_windows"):
            opened, active_area = _restore_floating(frame, session, buffers, histories, seen, known)
    finally:
        frame._bulk = False
    if opened:
        activate_area(frame, active_area or frame.areas.main)
    trace.mark("restore_tabs_requested")
    layout = session.misc.get("pane_layout")
    if session.project_root is None and frame.panes.global_default:
        layout = None  # the no-project window shows (and edits) the global default layout
    frame.panes.load(layout if isinstance(layout, str) else None)
    keeper = getattr(frame, "layout_keeper", None)
    if keeper is not None:
        keeper.baseline()
    frame.opener.expand_when_ready(session.project_root, session.sidebar.expanded)
    with trace.span("restore_after_layout"):
        frame.after_layout_change()
    frame.lazy.after_restore()  # load the active tab, then the hot-exit buffers


@dataclass(slots=True)
class Saved:
    """What one session save wrote (:meth:`WorkspaceManager._fingerprint`)."""

    doc: str  # the session document (JSON)
    texts: DirtyBuffers
    histories: Histories

    def same_as(self, other: Saved | None) -> bool:
        if other is None or self.doc != other.doc:
            return False
        if self.texts.keys() != other.texts.keys():
            return False
        if self.histories.keys() != other.histories.keys():
            return False
        for bid, (text, fmt) in self.texts.items():
            old_text, old_fmt = other.texts[bid]
            if text is not old_text or fmt != old_fmt:
                return False
        return all(h is other.histories[bid] for bid, h in self.histories.items())


class WorkspaceManager:
    def __init__(self, frame: MainFrame, store: SessionStore) -> None:
        self.frame = frame
        self.store = store
        self._saving = False
        self._pending: list[concurrent.futures.Future[None]] = []  # background saves
        self._texts: TextCache = {}  # texts of modified tabs at the last capture
        self._last_saved: Saved | None = None  # what the last save wrote
        self._timer = wx.Timer(frame)
        frame.Bind(wx.EVT_TIMER, self._on_timer, self._timer)

    def start_autosave(self, seconds: float) -> None:
        if seconds > 0:
            self._timer.Start(int(seconds * 1000))
        else:
            self._timer.Stop()

    def _on_timer(self, _evt: wx.TimerEvent) -> None:
        self.save_async(only_if_changed=True)

    def _capture(
        self, discard: frozenset[str] = frozenset()
    ) -> tuple[Session, DirtyBuffers, Histories]:
        cache = self._texts
        session, buffers, histories = capture(self.frame, discard, cache)
        live = {v.buffer.session_id for v in self.frame.views()}
        for sid in [s for s in cache if s not in live]:
            del cache[sid]  # closed or saved tabs: drop their text
        return session, buffers, histories

    @staticmethod
    def _fingerprint(session: Session, buffers: DirtyBuffers, histories: Histories) -> Saved:
        """What a save writes: the session document and the kept texts / histories (as
        objects: unchanged tabs reuse the same ones, compared with ``is``; holding them
        keeps an address from being reused by a new text)."""
        doc = json.dumps(session.to_json(), sort_keys=True, default=str)
        return Saved(doc, dict(buffers), dict(histories))

    # -- saving -------------------------------------------------------------------------------
    def hot_exit(self) -> bool:
        """Whether unsaved tabs survive closing in the session (``session.hot_exit``; never
        in an editor started separately — ``--new-instance``)."""
        app = self.frame.app
        if getattr(app, "separate_instance", False):
            return False
        return bool(app.settings.get("session.hot_exit", True))

    def save_async(
        self,
        then: Callable[[BaseException | None], None] | None = None,
        *,
        only_if_changed: bool = False,
    ) -> bool:
        """Save the shown workspace in the background; ``then(error | None)`` runs on the
        GUI thread when done. False (and no ``then``) when a save is still running.
        ``only_if_changed`` (the autosave timer): nothing is written when the session is
        what the last save wrote."""
        if self._saving:
            return False
        session, buffers, histories = self._capture()
        fingerprint = self._fingerprint(session, buffers, histories)
        if only_if_changed and fingerprint.same_as(self._last_saved):
            if then is not None:
                then(None)
            return True
        self._saving = True
        store = self.store

        async def work() -> None:
            await asyncio.get_running_loop().run_in_executor(
                None, store.save, session, buffers, histories
            )

        def done(_: None) -> None:
            self._saving = False
            self._last_saved = fingerprint
            if then is not None:
                then(None)

        def failed(exc: BaseException) -> None:
            self._saving = False
            log.warning("session autosave failed: %s", exc)
            if then is not None:
                then(exc)

        app = self.frame.app
        fut = run_async(app.runtime, app.dispatcher, work(), on_done=done, on_error=failed)
        self._pending = [f for f in self._pending if not f.done()] + [fut]
        return True

    def save_sync(self, discard: frozenset[str] = frozenset()) -> bool:
        """Save the shown workspace now; shows the error and returns False on failure."""
        error = self.try_save_sync(discard)
        if error is not None:
            self.frame.show_error(f"Could not save the session: {error}")
        return error is None

    def try_save_sync(self, discard: frozenset[str] = frozenset()) -> Exception | None:
        """Save the shown workspace now (``discard``: see :func:`capture`); the error."""
        session, buffers, histories = self._capture(discard)
        try:
            self.store.save(session, buffers, histories)
        except (OSError, ValueError) as e:
            return e
        self._last_saved = self._fingerprint(session, buffers, histories)
        return None

    def finish_saves(self, timeout: float = 5.0) -> None:
        """Closing: wait for the background saves still running (a project switched away
        from just before) and run their completions, so :meth:`unsaved_parked` knows."""
        deadline = time.monotonic() + timeout
        for fut in self._pending:
            with contextlib.suppress(Exception):
                fut.result(max(0.0, deadline - time.monotonic()))
        self._pending.clear()
        self.frame.app.dispatcher.run_pending()

    def unsaved_parked(self, *, all_dirty: bool) -> list[tuple[WarmWorkspace, EditorView]]:
        """Tabs of parked projects whose changes are not safe on disk: with
        ``all_dirty`` every modified tab (no hot exit), otherwise the modified tabs of
        projects whose session could not be saved."""
        out: list[tuple[WarmWorkspace, EditorView]] = []
        for ws in self.warm.values():
            if not all_dirty and ws.session_saved:
                continue
            for nb in ws.notebooks():
                for i in range(nb.GetPageCount()):
                    view = getattr(nb.GetPage(i), "view", None)
                    if view is not None and view.dirty and not view.buffer.transient:
                        out.append((ws, view))
        return out

    def forget_parked(self, views: list[tuple[WarmWorkspace, EditorView]]) -> None:
        """The user chose not to save these parked tabs: drop their text from the
        projects' saved sessions too (else it would come back on the next start)."""
        by_root: dict[str, tuple[Path | None, list[str]]] = {}
        for ws, view in views:
            view.SetSavePoint()
            by_root.setdefault(_wkey(ws.root), (ws.root, []))[1].append(view.buffer.session_id)
        for root, ids in by_root.values():
            try:
                self.store.forget_buffers(root, ids)
            except OSError as e:
                log.warning("could not drop discarded buffers from the session: %s", e)

    # -- loading / switching ------------------------------------------------------------------
    def load(self, root: Path | None) -> None:
        """Show ``root`` (or the scratch session) with its saved tabs."""
        frame = self.frame
        if root is not None:
            with trace.span("open_folder_sync"):
                frame.open_folder(root, restore=False)
        with trace.span("session_load"):
            session, buffers = self.store.load(root)
        histories: Histories = {}
        for bid, (text, _fmt) in buffers.items():
            history = self.store.load_history(root, bid, text)
            if history is not None:
                histories[bid] = history
        with trace.span("restore_sync"):
            restore(frame, session, buffers, histories)
        frame.ext.workspace_shown(frame.project_root, warm=False)

    def switch(self, root: Path | None) -> None:
        """Save the current workspace (incl. unsaved buffers) and show another one.

        The workspace we leave stays *warm* (its tabs and file tree are detached, not
        destroyed) for the last ``projects.keep_warm`` projects, so switching back is instant.
        A workspace a subsystem keeps alive (workspace hooks: a live terminal process) is
        always parked and never freed, whatever ``keep_warm`` says (ARCHITECTURE §7).
        """
        frame = self.frame
        target = normalize_path(root) if root is not None else None
        if target == frame.project_root:
            return
        # on disk for crash safety (state is captured synchronously, written in the
        # background); if an autosave is still running, write synchronously so the
        # workspace we leave is never skipped. The workspace is parked either way and
        # freed (keep_warm) only once its session is on disk: a failed save never loses
        # its unsaved tabs (they stay open in the background).
        result: dict[str, Any] = {}
        if self._saving:
            if not self.save_sync():
                return
            result["error"] = None
        else:
            self.save_async(lambda error: self._left_saved(result, error))
        parked = self._park_current()
        if "error" in result:
            parked.session_saved = result["error"] is None
        else:
            parked.session_saved = None  # until the background save is done
        result["ws"] = parked
        warm = self.warm.pop(_wkey(target), None)
        if warm is not None:
            frame.resume_workspace(target, warm)
            frame.ext.workspace_shown(target, warm=True)
        else:
            if target is None:
                frame.close_folder()
            self.load(target)
        self._evict()

    def _left_saved(self, result: dict[str, Any], error: BaseException | None) -> None:
        """The background save of a workspace we switched away from is done."""
        result["error"] = error
        ws: WarmWorkspace | None = result.get("ws")
        if ws is None:
            return
        ws.session_saved = error is None
        if error is None:
            self._evict()
        elif self.frame:
            name = ws.root.name if ws.root is not None else "the no-project window"
            self.frame.show_error(
                f"Could not save the session of {name}: {error}. Its tabs stay open in the "
                "background; you will be asked about their changes when the window closes."
            )

    # -- warm workspaces ----------------------------------------------------------------------
    @property
    def warm(self) -> dict[str, WarmWorkspace]:
        if not hasattr(self, "_warm"):
            self._warm: dict[str, WarmWorkspace] = {}
        return self._warm

    def _park_current(self) -> WarmWorkspace:
        frame = self.frame
        parked = frame.park_workspace()  # (resets frame.project_root → key from parked.root)
        key = _wkey(parked.root)
        self.warm.pop(key, None)
        self.warm[key] = parked  # most recently used last → eviction pops from the front
        frame.ext.workspace_parked(parked.root)
        return parked

    def _may_free(self, ws: WarmWorkspace) -> bool:
        """A parked workspace can be freed once its session is on disk — and, without hot
        exit, only when no tab has unsaved changes (they are asked about on closing)."""
        if not ws.session_saved:
            return False
        if self.hot_exit():
            return True
        return not any(getattr(p, "view", None) is not None and p.view.dirty for p in ws.pages)

    def _evict(self, keep: int | None = None) -> None:
        """Free the least recently used parked workspaces beyond ``keep`` (default:
        ``projects.keep_warm``); pinned ones (kept alive by a subsystem) and ones not safe
        to free yet (:meth:`_may_free`) neither count nor go."""
        if keep is None:
            keep = int(self.frame.app.settings.get("projects.keep_warm", 3))
        ext = self.frame.ext
        free = [
            k for k, ws in self.warm.items() if not ext.keeps_alive(ws.root) and self._may_free(ws)
        ]
        while len(free) > max(0, keep):
            ws = self.warm.pop(free.pop(0))
            self.frame.discard_workspace(ws)
            ext.workspace_discarded(ws.root)

    def warm_views(self) -> list[EditorView]:
        out: list[EditorView] = []
        for ws in self.warm.values():
            for nb in ws.notebooks():
                for i in range(nb.GetPageCount()):
                    view = getattr(nb.GetPage(i), "view", None)
                    if view is not None:
                        out.append(view)
        return out

    def adopt_orphan_notebook(self, nb: Any) -> None:
        """Defensive: a non-empty notebook replaced without parking → keep it as scratch."""
        self.warm[_wkey(None) + "-orphan"] = WarmWorkspace(None, [], 0, None, "", nb)


@dataclass
class WarmWorkspace:
    """A project's live tabs and file tree, detached from the window while another project
    is shown."""

    root: Path | None
    pages: list[Any]  # EditorPage
    active: int
    sidebar: Any  # Sidebar | None
    layout: str
    notebook: Any = None  # the workspace's own AuiNotebook (hidden while parked)
    # its session is on disk: True / False (the save failed) / None (still saving)
    session_saved: bool | None = True
    # settings keys changed while parked: its pages are configured when shown again
    stale_keys: set[str] = field(default_factory=set)
    # its floating editor windows (EditorArea), hidden and detached from the window's areas
    floating: list[Any] = field(default_factory=list)
    # the floating window that was the active area when parked (None: the main window)
    active_area: Any = None

    def notebooks(self) -> list[Any]:
        """The parked tabs: the main area's and those of its floating windows."""
        out = [self.notebook] if self.notebook is not None else []
        return out + [a.notebook for a in self.floating if a.alive]


def _wkey(root: Path | None) -> str:
    return session_key(root)


def restored_syntax(
    state: ViewState, associations: Mapping[str, str] | None, text: str | None = None
) -> str:
    """The syntax of a restored tab: the one the user picked (if it still exists), else
    detected again from the file name and the first line of ``text`` (a language pack may
    have come or gone); an untitled tab keeps its own."""
    from untitled3000.core.syntax import detect_syntax, first_line_of, is_known

    if state.path is None or (state.syntax_chosen and is_known(state.syntax)):
        return state.syntax
    return detect_syntax(state.path, associations, first_line_of(text))


def restored_buffer(
    state: ViewState,
    fmt: TextFormat,
    associations: Mapping[str, str] | None = None,
    text: str | None = None,
) -> Buffer:
    untitled = None
    if state.path is None and state.untitled_id and state.untitled_id.isdigit():
        untitled = int(state.untitled_id)
    syntax = restored_syntax(state, associations, text)
    buffer = Buffer(
        path=state.path,
        fmt=fmt,
        syntax=syntax,
        # chosen only when the chosen syntax is the one restored (its pack may be gone:
        # then it was detected, and enabling the pack later detects the tab again)
        syntax_chosen=state.syntax_chosen and syntax == state.syntax,
        disk_mtime_ns=state.disk_mtime_ns,
        disk_size=state.disk_size,
        untitled_index=untitled,
    )
    # an untitled tab with its own title (a diff tab: "a.py (diff)") keeps it
    if buffer.path is None and state.display_name and state.display_name != buffer.display_name:
        buffer.title = state.display_name
    buffer.plugin_state = dict(state.plugin_state)
    return buffer
