"""The single main window: tabs, menus (generated from commands), status bar, key routing."""

from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

import wx
import wx.aui as aui
import wx.stc as stc

from untitled3000.core.buffer import Buffer
from untitled3000.core.commands import CommandContext, CommandNotFound
from untitled3000.core.events import (
    ActiveViewChanged,
    DirtyChanged,
    SettingsChanged,
)
from untitled3000.core.keymap import Keymap, KeyResolver, format_keys, shortcut
from untitled3000.core.paths import display_name, normalize_path
from untitled3000.core.project import window_title
from untitled3000.core.session import ViewState
from untitled3000.core.textfile import (
    LoadedText,
    TextFormat,
)
from untitled3000.core.textpos import Pos
from untitled3000.core.undo_journal import JournalSnapshot
from untitled3000.core.watch import WatchEvent
from untitled3000.ui import diffview
from untitled3000.ui.app import Application
from untitled3000.ui.deferred import post_alive
from untitled3000.ui.documents import DocumentController
from untitled3000.ui.editor.page import EditorPage
from untitled3000.ui.editor.styling import colour
from untitled3000.ui.editor.view import EditorView
from untitled3000.ui.editor_area import EditorArea, EditorAreas
from untitled3000.ui.find_panel import FindPanel
from untitled3000.ui.fonts import mono_face
from untitled3000.ui.keys import key_from_event
from untitled3000.ui.lazy_tabs import LazyTabs, TabPlaceholder
from untitled3000.ui.menus import SHORTCUT_GUARD, MenuController  # noqa: F401
from untitled3000.ui.palette import QuickPanel
from untitled3000.ui.status_bar import (  # noqa: F401  (re-exported: tests, plugins' status fields)
    POLITE_WAIT_S,
    REVIEW_SEPARATOR,
    SB_ENCODING,
    SB_EOL,
    SB_GIT,
    SB_INDENT,
    SB_LSP,
    SB_MESSAGE,
    SB_POSITION,
    SB_SELECTION,
    SB_SYNTAX,
    STATUS_FIELDS,
    StatusBarController,
)
from untitled3000.ui.tabs import EditorTabs

if TYPE_CHECKING:
    from untitled3000.api import SaveReason
    from untitled3000.core.pending_opens import PendingOpens
    from untitled3000.ui.floating_window import FloatingWindow
    from untitled3000.ui.micropython.bridge import DeviceBridge
    from untitled3000.ui.micropython.files import DeviceFilesPane
    from untitled3000.ui.micropython.repl import ReplPane
    from untitled3000.ui.plugins.save_run import SaveRun

log = logging.getLogger(__name__)

DIRTY_MARK = " " + chr(0x25CF)  # " ●"


class MainFrame(wx.Frame):
    def __init__(self, app: Application) -> None:
        super().__init__(None, title="Untitled 3000", size=(1280, 860))
        self.app = app
        self.resolver = KeyResolver(app.keymap)
        self.palette: Any = None
        self.closed_paths: list[Path] = []
        self.docs = DocumentController(self)  # open / save / close / reload (ui/documents.py)
        self._closing = False
        self._away = True  # none of this window's frames is active (another app has the focus)
        self._bulk = False  # True while adding/removing many tabs at once
        self._preview_view: EditorView | None = None  # Goto Anything preview tab
        self._preview_wanted: Path | None = None  # the file the preview tab should show now
        self.lazy = LazyTabs(self)  # restored tabs built on first activation (lazy_tabs.py)
        from untitled3000.ui.project_open import ProjectOpener

        self.opener = ProjectOpener(self)  # project.json / ignore rules read off the GUI thread
        from untitled3000.ui.extensions import FrameExtensions

        # where subsystems plug in: panes, status fields, context keys, workspace hooks …
        self.ext = FrameExtensions(self, fixed_status_fields=len(STATUS_FIELDS))

        # Layout (ARCHITECTURE §11): AuiManager with the editor area as the center pane and
        # dockable/floating side panes (files, minimap, …); pane layout saved per project.
        self.center = wx.Panel(self)
        from untitled3000.ui.tab_drag import TabDrag

        self.tab_drag = TabDrag(self)  # tab drags over all editor areas (before the notebook)
        self._last_window_id = 0  # floating window ids are never reused within a run
        # Each workspace (project) owns its own notebook; switching projects swaps notebooks
        # (O(1), keeps tab groups/splits per project) instead of moving pages around.
        self.notebook = self._create_notebook()
        # the editor areas: this window's (the notebook above) + its floating windows'
        self.areas = EditorAreas(EditorArea(self, self, lambda: self.notebook))
        self.editor_area = self.areas.main  # ui/editor_area.area_of
        # floating areas' EVT_ACTIVATE handlers (unbound by remove_area)
        self._area_activations: dict[EditorArea, Callable[[wx.ActivateEvent], None]] = {}
        self.find_panel = FindPanel(self.center, self.active_view, app.theme, app.dispatcher)
        self.find_panel.Hide()
        self._csizer = csizer = wx.BoxSizer(wx.VERTICAL)
        csizer.Add(self.notebook, 1, wx.EXPAND)
        csizer.Add(self.find_panel, 0, wx.EXPAND)
        self.center.SetSizer(csizer)
        self.sidebar: Any = None  # Sidebar (file tree) of the open project, inside files_pane

        from untitled3000.ui.minimap import Minimap
        from untitled3000.ui.panes import PaneManager, PaneSpec

        self.panes = PaneManager(self, self.center)
        self.files_pane = _FilesPane(self, app.keymap)
        self.panes.add(PaneSpec("files", "Files", "left", (260, 400)), self.files_pane)
        self.minimap = Minimap(
            self, int(app.settings.get("editor.minimap_width", 110)), dispatcher=app.dispatcher
        )
        self.panes.add(
            PaneSpec(
                "minimap",
                "Minimap",
                "right",
                (int(app.settings.get("editor.minimap_width", 110)), 400),
                visible=bool(app.settings.get("editor.minimap", True)),
            ),
            self.minimap,
        )
        from untitled3000.ui.find_results import FindResults

        self.find_results = FindResults(self, self)
        self.panes.add(
            PaneSpec("find_results", "Find Results", "bottom", (600, 220), visible=False),
            self.find_results,
        )
        from untitled3000.ui.outline import OutlinePane
        from untitled3000.ui.symbol_source import SymbolSource

        self.symbols = SymbolSource(self)
        self.outline = OutlinePane(self, self)
        self.panes.add(PaneSpec("outline", "Outline", "left", (260, 300), position=1), self.outline)
        from untitled3000.ui.problems import ProblemsPane

        self.problems = ProblemsPane(self, self)
        self.panes.add(
            PaneSpec("problems", "Problems", "bottom", (600, 200), visible=False), self.problems
        )
        from untitled3000.ui.git.pane import GitPane

        self.git_pane = GitPane(self, self)
        self.panes.add(
            PaneSpec("git", "Changes", "left", (300, 420), visible=False, position=2),
            self.git_pane,
        )
        from untitled3000.ui.forge.pane import ReviewPane

        self.review_pane = ReviewPane(self, self)
        self.panes.add(
            # right of the minimap (layer 1): a tall column for the list + details
            PaneSpec("review", "Code Review", "right", (400, 600), visible=False, layer=1),
            self.review_pane,
        )
        from untitled3000.ui.extensions import WorkspaceHook
        from untitled3000.ui.lsp.edit_preview import PANE as EDIT_PREVIEW
        from untitled3000.ui.lsp.edit_preview import EditPreviewPane

        self.edit_preview = EditPreviewPane(self, self)  # multi-file edits, before they apply
        self.panes.add(
            PaneSpec(EDIT_PREVIEW, "Edit Preview", "bottom", (700, 260), visible=False),
            self.edit_preview,
        )
        self.ext.add_workspace_hook(  # a project switch is Cancel (a server waits for the answer)
            WorkspaceHook(
                parked=self.edit_preview.workspace_left,
                discarded=self.edit_preview.workspace_left,
            )
        )
        from untitled3000.ui.webview import use_data_folder

        use_data_folder(app.paths.data_dir / "webview2")  # every web view's profile
        from untitled3000.ui.lsp.bridge import LspBridge

        # Goto Anything "#": (query, refresh) -> rows; set by the LSP features
        self.lsp = LspBridge(self)
        app.settings_problems.attach_window(self)  # squiggles + Problems rows of settings files
        # Goto Anything "#": (query, refresh) -> rows, answered by the language servers
        self.workspace_symbols: Any = lambda q, refresh: self.lsp.features.workspace_symbol_items(
            q, refresh
        )
        from untitled3000.ui.git.bridge import GitBridge

        self.git = GitBridge(self, self.git_pane)  # gutter, blame, file tree status, pane
        # before the subsystems: they may ask for it while installing (no project yet)
        self.project_root: Path | None = None
        from untitled3000.ui.subsystems import install_all

        install_all(self)  # MicroPython, … (ui/subsystems.py)
        from untitled3000.ui.debug.bridge import DebugBridge

        self.debug = DebugBridge(self)  # breakpoints, debug panes; DebugManager on first use
        from untitled3000.ui.forge.bridge import ForgeBridge

        # pull / merge requests: status bar, review threads in the editor, Code Review pane
        self.forge = ForgeBridge(self, self.review_pane)
        from untitled3000.ui.file_ops import FileOps

        self.file_ops = FileOps(self)  # file tree: new / rename / delete (ui/file_ops.py)
        self.find_panel.on_find_in_files = self.run_find_in_files
        self.panes.remember_default()
        from untitled3000.ui.layout_keeper import LayoutKeeper, read_layout

        self.panes.global_default = read_layout(app.paths.default_layout)
        if self.panes.global_default:
            self.panes.load(None)  # the user's default layout, not the built-in one
        self.Bind(aui.EVT_AUI_PANE_CLOSE, self._on_pane_close)

        self.status_ctl = StatusBarController(self)  # ui/status_bar.py
        self.status = self.status_ctl.bar

        self.menus = MenuController(self)  # ui/menus.py
        self.build_menu()
        self.apply_chrome_theme()

        self.Bind(wx.EVT_CHAR_HOOK, self._on_char_hook)
        self.Bind(wx.EVT_CLOSE, self._on_close)
        self.Bind(wx.EVT_ACTIVATE, self._on_activate)
        self.SetDropTarget(_FileDrop(self))

        from untitled3000.ui.workspace import WorkspaceManager

        self.workspace = WorkspaceManager(self, app.sessions)
        self.workspace.start_autosave(float(app.settings.get("session.autosave_seconds", 15)))
        self.layout_keeper = LayoutKeeper(self)  # saves the pane layout after changes
        self._subs = [app.bus.on(SettingsChanged, self._on_settings_changed, owner="window")]
        app.windows.append(self)
        app.error_sink = self.show_error

    def _create_notebook(self) -> EditorTabs:
        """The editor area of a workspace: tab groups with our own tab bar (ui/tabs.py)."""
        nb = EditorTabs(self.center, self.app.dispatcher)
        self._wire_notebook(nb)
        return nb

    def _wire_notebook(self, nb: EditorTabs) -> None:
        """Tabs of this window or of one of its floating windows report here."""
        nb.on_page_close = self._on_page_close
        nb.on_page_changed = self._on_page_changed
        nb.on_tab_menu = self._on_tab_menu
        nb.drag_router = self.tab_drag  # tabs can be dragged to another window or out
        nb.set_drop_target_factory(lambda: _FileDrop(self))  # tab bars / empty editor area
        if hasattr(self, "app") and hasattr(self, "panes"):
            self._style_notebook(nb)

    # -- editor areas (ui/editor_area.py) ----------------------------------------------------
    def add_area(self, area: EditorArea) -> None:
        """A floating window's editor area joins this window: its tabs report here, its keys
        go through this window's key map, and focusing it makes it the active area."""
        self.areas.add(area)
        self._wire_notebook(area.notebook)
        area.host.Bind(wx.EVT_CHAR_HOOK, self._on_area_key)
        on_activate = self._area_activations[area] = lambda evt: self._on_area_activate(area, evt)
        area.host.Bind(wx.EVT_ACTIVATE, on_activate)

    def remove_area(self, area: EditorArea) -> None:
        """A floating window closes (its tabs were moved or closed first)."""
        if area.host:
            area.host.Unbind(wx.EVT_CHAR_HOOK, handler=self._on_area_key)
            on_activate = self._area_activations.pop(area, None)
            if on_activate is not None:
                area.host.Unbind(wx.EVT_ACTIVATE, handler=on_activate)
        if area.status is not self.status_ctl:
            area.status.close()  # its pending message timer
        if self.areas.remove(area) and not self._closing:
            self._on_page_changed()  # the area focused before it is active again

    # -- floating windows (ui/floating_window.py) ------------------------------------------
    def floating_windows(self) -> list[FloatingWindow]:
        """The floating windows that are open (oldest first)."""
        from untitled3000.ui.floating_window import FloatingWindow

        out: list[FloatingWindow] = []
        for area in self.areas.floating():
            host = area.host
            if isinstance(host, FloatingWindow) and not host.closing:
                out.append(host)
        return out

    def can_create_floating_window(self) -> bool:
        """False at ``core.windows.MAX_WINDOWS`` floating windows (a session keeps no more)."""
        from untitled3000.core.windows import MAX_WINDOWS

        return len(self.areas.floating()) < MAX_WINDOWS

    def create_floating_window(
        self,
        *,
        rect: wx.Rect | tuple[int, int, int, int] | None = None,
        window_id: int | None = None,
        activate: bool = True,
    ) -> FloatingWindow:
        """A new, empty floating window: created, registered as an editor area, shown and
        made the active area. ``rect`` (a ``wx.Rect`` or ``(x, y, w, h)``, screen pixels;
        default: cascaded from the active window) is kept reachable on the connected
        displays (``core.screen.fit_on_screen``: a reachable rectangle is used as given).
        ``window_id``: a restored window's id (default: the next one; ids are never reused).
        ``activate`` False (a session restore, a project resumed): shown without taking the
        focus and not made the active area.
        ``RuntimeError`` beyond ``MAX_WINDOWS`` windows, ``ValueError`` for an id in use."""
        from untitled3000.core.windows import MAX_WINDOWS
        from untitled3000.ui import floating_window as fw

        if not self.can_create_floating_window():
            raise RuntimeError(f"at most {MAX_WINDOWS} floating windows")
        if window_id is None:
            window_id = self._last_window_id + 1
        elif window_id <= 0 or any(a.window_id == window_id for a in self.areas.all()):
            raise ValueError(f"window id {window_id} is not free")
        self._last_window_id = max(self._last_window_id, window_id)
        if isinstance(rect, wx.Rect):
            rect = (rect.x, rect.y, rect.width, rect.height)
        near = self.dialog_parent()  # the window the user works in
        win = fw.FloatingWindow(self, window_id, fw.place(rect or fw.default_rect(near)))
        self.add_area(win.area)
        win.update_title()
        fw.present(win, activate=activate)
        if activate:
            self.focus_area(win.area)
        return win

    def close_floating_window(self, win: FloatingWindow, *, move_tabs_to_main: bool = True) -> bool:
        """Take a floating window down; True when it went.

        ``move_tabs_to_main``: its tabs go to the main window's active group first (in
        display order, its current tab selected there; no questions, nothing is lost). A
        tab that cannot be moved keeps the window open (an error is shown) - its unsaved
        text is never destroyed. False: the tabs are closed without questions (the caller
        has kept what they hold, e.g. in the session).

        A window whose area is no longer registered (a parked project's) never gives its
        tabs to the shown project: empty, it is just taken down; with tabs only
        ``move_tabs_to_main=False`` takes it down (else it stays, logged)."""
        if not win or win.closing:
            return False
        area = win.area
        registered = area in self.areas.floating()
        if move_tabs_to_main and not self._closing and area.notebook.GetPageCount():
            if not registered:
                log.warning("not moving a parked floating window's tabs to the main window")
                return False
            win.closing = True  # no auto-close / second close while its tabs leave
            left = self._return_tabs(area)
            if left:
                win.closing = False
                self.show_error(
                    f"{left} tab(s) could not be moved to the main window; the window stays open"
                )
                return False
        win.closing = True
        try:
            if area.notebook.GetPageCount():
                self._drop_tabs(area)
        finally:
            win.release()
            self.remove_area(area)
            win.Destroy()
        if not self._closing:
            self._update_titles()
        return True

    def _return_tabs(self, area: EditorArea) -> int:
        """Every tab of ``area`` to the main window; the number of tabs left behind (a move
        failed: the tab stays where it is, logged)."""
        from untitled3000.ui import tab_transfer

        nb = area.notebook
        pages = [nb.GetPage(i) for i in range(nb.GetPageCount())]
        current = area.active_page()
        moved: wx.Window | None = None
        self._bulk = True  # one refresh at the end, not one per tab
        try:
            for page in pages:
                try:
                    new = tab_transfer.transfer(self, page, self.notebook, select=page is current)
                except Exception:
                    log.exception("cannot move a tab of a closing floating window: %r", page)
                    continue
                if new is None:
                    log.warning("cannot move a tab of a closing floating window: %r", page)
                elif page is current:
                    moved = new
        finally:
            self._bulk = False
        if moved is not None:
            self.notebook.select_page(moved)
        self._on_page_changed()
        return nb.GetPageCount() if nb else 0

    def _drop_tabs(self, area: EditorArea) -> None:
        self._bulk = True
        try:
            for page in area.pages():
                self._teardown_view(page.view)
                page.view.SetSavePoint()
            area.notebook.DeleteAllPages()
        finally:
            self._bulk = False

    def _close_emptied_windows(self) -> None:
        """A floating window whose last tab left (closed, moved) closes, one turn later
        (the tab may be leaving inside its own event handler). A new window stays open until
        it has had a tab."""
        for win in self.floating_windows():
            if not win.IsShown():
                continue  # hidden (a parked project's): never closed from here
            if win.notebook.GetPageCount():
                win.had_tabs = True
            elif win.had_tabs:
                post_alive(self.app.dispatcher, win, self._close_if_empty, win)

    def _close_if_empty(self, win: FloatingWindow) -> None:
        if (
            not win.closing
            and win.IsShown()
            and win.area in self.areas.floating()
            and not win.notebook.GetPageCount()
            and not self._closing
        ):
            self.close_floating_window(win)

    def keep_preview(self, view: EditorView) -> None:
        """The Goto Anything preview tab becomes a normal tab (moved to another window)."""
        view.is_preview = False
        if self._preview_view is view:
            self._preview_view = None
        self._update_tab(view)

    def dock_find_panel(self, area: EditorArea | None = None) -> None:
        """The find panel goes into ``area``'s window (default: the active area's): it is
        opened where the user works and searches that window's editor."""
        from untitled3000.ui.floating_window import FloatingWindow

        area = area or self.areas.active
        host = area.host
        if isinstance(host, FloatingWindow) and not host.closing:
            parent, sizer = host.panel, host.sizer
        else:
            parent, sizer = self.center, self._csizer
        panel = self.find_panel
        old = panel.GetParent()
        if old is parent:
            return
        held = panel.GetContainingSizer()
        if held is not None:
            held.Detach(panel)
        panel.Reparent(parent)
        sizer.Add(panel, 0, wx.EXPAND)
        old.Layout()
        parent.Layout()

    def focus_area(self, area: EditorArea) -> None:
        """``area`` becomes the active one (it got the focus): everything that follows the
        active editor (status bar, panes, bridges) switches to its current tab."""
        if self.areas.focus(area) and not self._closing:
            self._on_page_changed()

    def dialog_parent(self) -> wx.Frame:
        """Where dialogs and the quick panel open: the active area's window (``ui/dialogs``
        maps a ``MainFrame`` parent through this)."""
        host = self.areas.active.host
        return host if host and not host.IsBeingDeleted() else self

    def is_active(self) -> bool:
        """This window or one of its floating windows is the active top-level window."""
        return any(a.host.IsActive() for a in self.areas.all())

    def _on_area_activate(self, area: EditorArea, evt: wx.ActivateEvent) -> None:
        if self._closing:
            pass  # the window is going: its bridges may be closed already
        elif evt.GetActive():
            self.focus_area(area)
            self._came_back()
        else:
            self.resolver.reset()  # a pending chord does not carry over to another window
            self.lsp.hide_popups()
            self.debug.hide_popups()
            post_alive(self.app.dispatcher, self, self._check_away)
        evt.Skip()

    def _check_away(self) -> None:
        """After a deactivation: did the focus leave all of this window's frames (another
        app), or only move between them (main window <-> a floating window)?"""
        if not self._closing and not self.is_active():
            self._away = True

    def _came_back(self) -> None:
        """One of this window's frames was activated: when coming back from another app,
        re-check all open files right away (safety net for both watcher backends, e.g. edits
        made in WSL meanwhile) and let git / the review bridge look again (a commit made in a
        terminal). Not when the focus only moved between this window's own frames."""
        if not self._away or self._closing:
            return
        self._away = False
        self.app.watcher.poll_all_now()
        self.git.activated(True)
        self.forge.activated(True)

    def _swap_notebook(self, nb: EditorTabs) -> EditorTabs:
        """Show ``nb`` in the editor area; returns the previous (now hidden) notebook."""
        old = self.notebook
        if nb is old:
            return old
        # no Freeze/Thaw here: thawing a panel with many native children forces a full
        # repaint (~35 ms each, measured); hiding/showing a notebook is cheap by itself
        self._csizer.Replace(old, nb)
        old.Hide()
        nb.Show()
        self.notebook = nb
        self.center.Layout()
        return old

    # -- subsystems (ui/subsystems.py) -------------------------------------------------------
    @property
    def micropython(self) -> DeviceBridge:
        """The MicroPython board of this window (ui/micropython/subsystem.py)."""
        return self.ext.get("micropython")

    @property
    def repl_pane(self) -> ReplPane:
        return self.micropython.repl

    @property
    def device_files_pane(self) -> DeviceFilesPane:
        return self.micropython.files

    # == commands & context ===================================================================
    def context_keys(self) -> dict[str, Any]:
        view = self.active_view()
        focus = wx.Window.FindFocus()
        keys: dict[str, Any] = {
            "editor_focus": isinstance(focus, EditorView),
            "palette_visible": bool(self.palette and self.palette.IsShown()),
            "find_panel_visible": self.find_panel.IsShown(),
            "find_panel_focus": focus is not None and focus.GetParent() is self.find_panel,
            "sidebar_focus": bool(self.sidebar) and focus is self.sidebar.tree,
            "sidebar_visible": self.panes.is_shown("files"),
            "has_project": self.sidebar is not None,
            "has_open_views": view is not None,
            "floating_window": self.areas.active.floating,
            "completion_visible": self.lsp.completion_visible(),
            "docs_active": self._docs_active(),
            "diff_focus": diffview.has_focus(self, focus),
            "history_diff": diffview.is_history(self),
            "edit_preview_focus": self.edit_preview.has_focus(focus),
            **self.debug.context_keys(),
            **self.ext.context_keys(focus),  # the subsystems' keys (MicroPython, …)
        }
        if view is not None:
            keys["syntax"] = view.buffer.syntax
            # one native call each: no per-selection list with thousands of carets
            keys["has_selection"] = not view.GetSelectionEmpty()
            keys["has_multiple_selections"] = view.GetSelections() > 1
        return keys

    def command_context(self, source: str = "api", target: Any = None) -> CommandContext:
        return CommandContext(
            app=self.app,
            window=self,
            view=self.active_view(),
            keys=self.context_keys(),
            source=source,
            target=target,
        )

    def run_command(
        self,
        command_id: str,
        args: dict[str, Any] | None = None,
        source: str = "api",
        *,
        target: Any = None,
    ) -> bool:
        """Run a command in this window; ``target``: what a context menu was opened on
        (``CommandContext.target``, e.g. the clicked tab)."""
        try:
            ctx = self.command_context(source, target)
            return self.app.registry.execute(command_id, args, ctx)
        except CommandNotFound:
            self.show_error(f"Unknown command: {command_id}")
        except Exception as e:  # bad args etc. — configuration errors, reported not raised
            self.show_error(str(e))
        return False

    # == keyboard ==============================================================================
    def _on_char_hook(self, evt: wx.KeyEvent) -> None:
        """Keys of this window, and of its child frames that pass on what they don't use
        (the quick panel). wx sends CHAR_HOOK up the parent chain, so a key pressed in a
        floating window arrives here too once its frame's handler skipped it: it was
        handled there already (or the area was removed): never a second time."""
        from untitled3000.ui.editor_area import area_of

        area = area_of(evt.GetEventObject())
        if area is not None and area.floating:
            evt.Skip()
            return
        self._handle_key(evt)

    def _on_area_key(self, evt: wx.KeyEvent) -> None:
        """Keys of a floating window's frame (bound by ``add_area``)."""
        self._handle_key(evt)

    def _handle_key(self, evt: wx.KeyEvent) -> None:
        key = key_from_event(evt)
        if key is None:
            evt.Skip()
            return
        if not self.resolver.pending:
            # a terminal-like pane (MicroPython REPL) keeps its keys: typing, arrows, Tab,
            # Ctrl+C / Ctrl+D … reach it; other shortcuts stay global
            owns = getattr(wx.Window.FindFocus(), "owns_key", None)
            if owns is not None and owns(key):
                evt.Skip()
                return
        res = self.resolver.feed(key, self.context_keys())
        if res.kind == "command" and res.binding is not None:
            b = res.binding
            self.set_status_message("")
            # run after the key event unwinds (commands may open modal dialogs)
            post_alive(self.app.dispatcher, self, self.run_command, b.command, dict(b.args), "key")
        elif res.kind == "pending":
            self.set_status_message(
                f"{format_keys(res.sequence)} was pressed. Waiting for second key...", timeout=0
            )
        elif res.kind == "cancelled":
            if res.sequence[-1] != "escape":
                self.set_status_message(f"({format_keys(res.sequence)}) is not a command")
            else:
                self.set_status_message("")
        else:
            evt.Skip()

    # == menus (ui/menus.py) ==================================================================
    def build_menu(self) -> None:
        self.menus.build()

    # == views =================================================================================
    def pages(self) -> list[EditorPage]:
        """The editor tabs of every area of the shown workspace (main window first)."""
        return [page for area in self.areas.all() for page in area.pages()]

    def views(self) -> list[EditorView]:
        return [p.view for p in self.pages()]

    def active_view(self) -> EditorView | None:
        """The selected editor of the active area (the one focused last)."""
        return self.areas.active.active_view()

    def active_notebook(self) -> EditorTabs:
        """The tab area that commands and new tabs act on: the active area's."""
        return self.areas.active.notebook

    def area_of_view(self, view: EditorView) -> EditorArea | None:
        """The area showing ``view`` (None: closed, or in a parked workspace)."""
        return self.areas.of_view(view)

    def page_index(self, view: EditorView) -> int:
        """The index of ``view``'s tab in its own area's notebook; -1 when no shown area
        has it (closed, or in a parked workspace)."""
        area = self.areas.of_view(view)
        return area.notebook.GetPageIndex(view.page or view.GetParent()) if area else -1

    def select_view(self, view: EditorView) -> None:
        """Make ``view`` the selected tab of its area (the keyboard focus stays)."""
        area = self.areas.of_view(view)
        if area is not None:
            area.notebook.SetSelection(area.notebook.GetPageIndex(view.page or view.GetParent()))

    def find_view(self, path: Path) -> EditorView | None:
        for v in self.views():
            if v.buffer.path is not None and v.buffer.path == path:
                return v
        return None

    def focus_view(self, view: EditorView) -> None:
        area = self.areas.of_view(view)
        if area is not None:
            self.select_view(view)
            if area.floating and not area.host.IsActive():
                # a floating window of ours: to the front (never the main window: opening a
                # file, a breakpoint hit or a CLI open must not take the foreground)
                area.host.Raise()
            self.focus_area(area)  # now, not when the activation arrives
        view.SetFocus()

    def configure_view(self, view: EditorView) -> None:
        page = view.page or view.GetParent()
        if isinstance(page, EditorPage):
            page.configure(self.app.settings, self.app.theme)
        else:
            view.configure(self.app.settings, self.app.theme)

    def _add_view(
        self,
        buffer: Buffer,
        loaded: LoadedText | None = None,
        *,
        select: bool = True,
        at: int | None = None,
        notebook: EditorTabs | None = None,
    ) -> EditorView:
        """A new editor tab in ``notebook``: by default the active area's, or with ``at``
        (in place of a lazy placeholder) the main window's."""
        from untitled3000.core import startup_trace as trace

        nb = notebook or (self.notebook if at is not None else self.active_notebook())
        with trace.span("view_create"):
            page = EditorPage(nb, buffer, frame=self)
        view = page.view
        if loaded is not None:
            with trace.span("view_load_text"):
                view.load(loaded)  # before configure: minimap depends on the size
        with trace.span("view_configure"):
            page.configure(self.app.settings, self.app.theme)
        self.wire_view(view)
        plugins = getattr(self.app, "plugins", None)
        if plugins is not None:  # text_changed / caret_moved, only while a plugin listens
            plugins.ui.view_added(view)
        if at is not None:  # in place of a restored tab's placeholder (lazy_tabs.py)
            nb.InsertPage(at, page, buffer.display_name, select=select)
        else:
            # the first tab is always selected (otherwise nothing would be active)
            nb.AddPage(page, buffer.display_name, select=select or nb.GetPageCount() == 0)
        self._update_tab(view)
        return view

    def wire_view(self, view: EditorView) -> None:
        """Connect an editor's callbacks to this window (a new tab, or a tab moved here as
        a new view: ``ui/editor/move.py``)."""
        view.on_dirty_changed = self._on_view_dirty
        view.on_caret_moved = self._on_caret_moved
        view.on_scrolled = self._on_view_scrolled
        view.on_configured = self._on_view_configured
        # called from inside the drop: the files open one dispatcher turn later
        view.on_files_dropped = lambda names: post_alive(
            self.app.dispatcher, self, self.open_files, [Path(n) for n in names]
        )
        view.on_context_menu = self._on_editor_menu
        view.on_text_input = lambda v, text: self.app.plugins.ui.text_input(self, v, text)
        view.on_char_typed = self.lsp.char_typed  # completion triggers (server or plugins)
        view.on_goto_definition = self._goto_definition_from_click
        view.UsePopUp(stc.STC_POPUP_NEVER)

    def _goto_definition_from_click(self, view: EditorView) -> None:
        """Ctrl+click with ``editor.ctrl_click`` = "definition": the same as F12."""
        self.run_command("lsp.goto_definition")

    def _on_editor_menu(self, view: EditorView, point: wx.Point | None) -> None:
        from untitled3000.ui import editor_menu

        editor_menu.show(self, view, point)

    # == documents (ui/documents.py) ============================================
    def new_file(self, *, plugin_state: dict[str, dict[str, Any]] | None = None) -> EditorView:
        """See :meth:`DocumentController.new_file`."""
        return self.docs.new_file(plugin_state=plugin_state)

    def open_at(
        self, path: str | Path, start: Pos, end: Pos | None = None, *, focus: bool = True
    ) -> None:
        """See :meth:`DocumentController.open_at`."""
        self.docs.open_at(path, start, end, focus=focus)

    def open_files(self, paths: list[Path], *, create_missing: bool = False) -> None:
        """See :meth:`DocumentController.open_files`."""
        self.docs.open_files(paths, create_missing=create_missing)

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
        """See :meth:`DocumentController.open_file`."""
        self.docs.open_file(
            path,
            focus=focus,
            then=then,
            select=select,
            preview=preview,
            create_missing=create_missing,
            on_error=on_error,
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
        """See :meth:`DocumentController.read_file_async`."""
        self.docs.read_file_async(path, on_done, on_error, text=text, max_size=max_size)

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
        return self.docs._finish_open(
            path,
            loaded,
            focus=focus,
            select=select,
            then=then,
            preview=preview,
            place=place,
            preview_only=preview_only,
            missing=missing,
            into=into,
        )

    def reopen_as_text(self, view: EditorView) -> None:
        """See :meth:`DocumentController.reopen_as_text`."""
        self.docs.reopen_as_text(view)

    def save_view(
        self,
        view: EditorView,
        *,
        save_as: bool = False,
        sync: bool = False,
        reason: SaveReason = "manual",
    ) -> bool:
        """See :meth:`DocumentController.save_view`."""
        return self.docs.save_view(view, save_as=save_as, sync=sync, reason=reason)

    def save_all(self) -> None:
        self.docs.save_all()

    def close_view(self, view: EditorView) -> bool:
        return self.docs.close_view(view)

    def _teardown_view(self, view: EditorView) -> None:
        self.docs._teardown_view(view)

    def close_all(self) -> bool:
        return self.docs.close_all()

    def reopen_closed(self) -> None:
        self.docs.reopen_closed()

    def _confirm_discard(self, views: list[EditorView], *, verb: str = "Save changes to") -> bool:
        return self.docs._confirm_discard(views, verb=verb)

    def _keep_unsaved_for_close(self, evt: wx.CloseEvent) -> bool:
        return self.docs._keep_unsaved_for_close(evt)

    def reload_view(
        self,
        view: EditorView,
        *,
        encoding: str | None = None,
        confirm: bool = True,
        silent: bool = False,
    ) -> None:
        """See :meth:`DocumentController.reload_view`."""
        self.docs.reload_view(view, encoding=encoding, confirm=confirm, silent=silent)

    def _page_of(self, view: EditorView) -> EditorPage:
        return self.docs._page_of(view)

    def handle_disk_event(self, ev: WatchEvent) -> None:
        """See :meth:`DocumentController.handle_disk_event`."""
        self.docs.handle_disk_event(ev)

    def _recheck_fresh_load(self, view: EditorView, loaded: LoadedText) -> None:
        self.docs._recheck_fresh_load(view, loaded)

    # read-only views of the document state (tests, diagnostics)
    @property
    def _loading(self) -> PendingOpens:
        return self.docs.loading

    @property
    def _save_runs(self) -> dict[int, SaveRun]:
        return self.docs.save_runs

    # -- find in files ------------------------------------------------------------------------
    def run_find_in_files(self, q: Any, where: str) -> None:
        """Search files (FindQuery + "Where") and show the results pane."""
        from untitled3000.services.search import SearchError, SearchQuery
        from untitled3000.ui.find_results import parse_where

        roots, include, exclude = parse_where(where, self.project_root)
        if not roots:
            self.show_error("Find in Files: open a folder first, or type a folder in Where")
            return
        try:
            query = SearchQuery(
                q.pattern,
                regex=q.regex,
                case_sensitive=q.case_sensitive,
                whole_word=q.whole_word,
                include=tuple(include),
                exclude=tuple(exclude),
            )
        except SearchError as e:
            self.find_panel._set_info(str(e), error=True)
            return
        face = mono_face(str(self.app.settings.get("editor.font_face", "Consolas")))
        size = int(self.app.settings.get("editor.font_size", 11))
        self.find_results.apply_theme(self.app.theme, face, size)
        self.panes.show("find_results", True)
        self.find_results.start(query, roots, title=f'"{q.pattern}"')

    # -- Goto Anything preview tab -------------------------------------------------------------
    @property
    def project_index(self) -> Any:
        """ProjectIndex of the shown project (None without a project)."""
        return self.app.index_of(self.project_root)

    def open_preview(self, path: Path, then: Callable[[EditorView], None] | None = None) -> None:
        """Show ``path`` in the single transient preview tab (keyboard focus stays where it
        is). An already open file is just shown."""
        path = normalize_path(path)
        current = self._preview_view
        if current and current.buffer.path == path:
            if then is not None:
                then(current)
            return
        self.close_preview()
        self._preview_wanted = path

        def shown(view: EditorView) -> None:
            if self.palette is not None:
                self.palette.keep_focus()  # the quick panel stays in charge while previewing
            if then is not None:
                then(view)

        self.open_file(
            path, focus=False, select=True, then=shown, preview=self.find_view(path) is None
        )

    def close_preview(self) -> None:
        """Close the preview tab (if it wasn't committed or edited)."""
        view, self._preview_view = self._preview_view, None
        self._preview_wanted = None
        if view and getattr(view, "is_preview", False) and not view.dirty:
            self.close_view(view)

    def commit_preview(self, path: Path, then: Callable[[EditorView], None] | None = None) -> None:
        """Make ``path`` a normal tab (the previewed one, or open it)."""
        path = normalize_path(path)
        view = self._preview_view
        if view and view.buffer.path == path:
            view.is_preview = False
            self._preview_view = None
            self._update_tab(view)
            self.focus_view(view)
            if then is not None:
                then(view)
            return
        self.close_preview()
        self.open_file(path, focus=True, then=then)

    # -- quick panel -------------------------------------------------------------------------
    def quick_panel(self) -> QuickPanel:
        """The shared quick panel (palette, pickers, Goto Anything), themed and ready."""
        if self.palette is None:
            self.palette = QuickPanel(self, self.app.theme, self.app.dispatcher)
        else:
            self.palette.apply_theme(self.app.theme)
        self.palette.anchor = self.dialog_parent()  # over the window the user works in
        return self.palette

    # -- folders / sidebar -------------------------------------------------------------------
    def open_folder(self, root: Path, *, restore: bool = True) -> None:
        """Open folder ``root`` as the project.

        ``restore=True`` (commands, CLI): save the current workspace and switch to the
        folder's saved session. ``restore=False`` (used by the workspace manager): show the
        folder as the project now; its settings, file tree and index follow once
        project.json and the ignore rules were read in the background (ui/project_open.py).
        """
        root = normalize_path(root)
        if self.sidebar is not None and self.sidebar.root == root:
            self.show_sidebar(True)
            return
        if restore:
            self.workspace.switch(root)
            return
        self.sidebar = None  # the pane's old content is destroyed by the opener
        self.opener.open(root)

    def close_folder(self) -> None:
        """Back to no project (scratch workspace): remove the file tree and project settings."""
        self.opener.cancel()
        self.opener.unwatch_config(self.project_root)
        if self.sidebar is not None:
            self.files_pane.set_content(None)
            self.sidebar = None
        self.panes.pane("files").Caption("Files")
        self.panes.update()
        self.project_root = None
        self.app.settings_loader.set_project_file(None)
        self.app.settings_problems.project_changed()
        self._update_title(self.active_view())
        self.git.project_changed()
        self.debug.project_changed()
        self.app.prune_indexes()  # unless the project stays parked or open elsewhere

    def close_all_silently(self) -> None:
        """Close every tab without prompting (the caller saved them in the session), and the
        floating windows with theirs."""
        self.minimap.attach(None, self.app.theme)
        floating = self.areas.floating()
        self._bulk = True  # suppress per-page change handling while tearing down
        self.notebook.Freeze()
        try:
            for area in (self.areas.main, *floating):
                for view in [p.view for p in area.pages()]:
                    self._teardown_view(view)
                    view.SetSavePoint()
                area.notebook.DeleteAllPages()
        finally:
            self.notebook.Thaw()
            self._bulk = False
        for area in floating:
            self._close_floating_area(area)
        self._update_status()

    def _close_floating_area(self, area: EditorArea) -> None:
        """Close a floating window whose tabs are gone already (torn down by the caller)."""
        if not area.host:
            return
        # the floating window frame (F4, ui/floating_window.py)
        close = getattr(self, "close_floating_window", None)
        if close is not None:
            close(area.host, move_tabs_to_main=False)
        else:
            self.remove_area(area)
            area.host.Destroy()

    # -- warm workspaces (fast project switching) --------------------------------------------
    def park_workspace(self) -> Any:
        """Detach the current tabs and file tree (kept alive, hidden) → WarmWorkspace."""
        from untitled3000.ui.workspace import WarmWorkspace

        self.minimap.attach(None, self.app.theme)
        self.lsp.hide_popups()  # call tips are separate windows: they'd stay on screen
        self.debug.hide_popups()
        self.layout_keeper.save_now()  # leaving the no-project window: keep its layout
        layout = self.panes.save()
        # the floating windows go with the project: hidden, out of the window's areas (their
        # handlers stay bound), shown again by resume_workspace
        floating = self.areas.floating()
        active = self.areas.active
        pages = [*self.areas.main.pages(), *(p for a in floating for p in a.pages())]
        for area in floating:
            self.areas.remove(area)
            area.host.Hide()
        # swap in a fresh, empty notebook; the parked one keeps its pages, groups and splits
        self._bulk = True
        try:
            parked_nb = self._swap_notebook(self._create_notebook())
        finally:
            self._bulk = False
        sidebar = self.sidebar
        if sidebar is not None:
            self.files_pane.release_content()
            sidebar.Hide()
            self.sidebar = None
        ws = WarmWorkspace(
            self.project_root, pages, 0, sidebar, layout, parked_nb, floating=floating
        )
        ws.active_area = active if active in floating else None
        self.project_root = None
        return ws

    def resume_workspace(self, root: Path | None, ws: Any) -> None:
        """Re-attach a parked workspace (no file reads, no tree listing)."""
        self.project_root = root
        if root is not None:
            self.app.recent_projects.add(root)
            self.opener.resume_settings(root)  # cached layer now, re-read in the background
        else:
            self.app.settings_loader.set_project_file(None)
            self.app.settings_problems.project_changed()
        self._update_title(self.active_view())
        if ws.sidebar is not None:
            self.sidebar = ws.sidebar
            ws.sidebar.Show()
            self.files_pane.set_content(ws.sidebar)
            self.panes.pane("files").Caption(display_name(root) if root else "Files")
        else:
            self.files_pane.set_content(None)
            self.panes.pane("files").Caption("Files")
        self._bulk = True
        try:
            empty = self._swap_notebook(ws.notebook)
        finally:
            self._bulk = False
        if empty.GetPageCount() == 0:
            empty.Destroy()
        else:  # pragma: no cover - callers park before resuming
            self.workspace.adopt_orphan_notebook(empty)
        floating, ws.floating = [a for a in ws.floating if a.alive], []
        for area in floating:  # its floating windows come back (the main one keeps the focus)
            self.areas.add(area)
            area.host.ShowWithoutActivating()
        self._seed_status_bars(floating)
        if ws.stale_keys:  # settings / theme changed while it was parked
            self._catch_up(ws)
        for page in self.pages():  # tab titles may have changed (reload, conflict) while parked
            self._update_tab(page.view)
        if ws.layout != self.panes.save():
            self.panes.load(ws.layout)
        self.layout_keeper.baseline()
        back, ws.active_area = ws.active_area, None
        if back is not None and back in floating:  # it was parked from a floating window
            from untitled3000.ui.workspace import activate_area

            activate_area(self, back)
        self.lazy.page_changed()  # parked while its active tab was still a placeholder
        view = self.active_view()
        self._update_title(view)
        self._update_status()
        self.app.watcher.set_active(view.buffer.path if view else None)
        self.after_layout_change()
        self.lsp.active_changed()  # status field + Problems pane of this project
        self.git.project_changed()  # file tree colours, branch, Changes pane
        self.git.active_changed()
        self.debug.project_changed()  # breakpoints / watches of this project
        if view is not None:
            view.SetFocus()
        self.app.watcher.poll_all_now()

    def _catch_up(self, ws: Any) -> None:
        """Apply the settings and theme changes a parked workspace missed (its pages,
        tab bar and file tree) — cheaper than configuring hidden tabs at every change."""
        keys, ws.stale_keys = ws.stale_keys, set()
        for page in self.pages():
            page.configure_when_shown(self.app.settings, self.app.theme)
        if ws.sidebar is not None:
            if "theme" in keys:
                ws.sidebar.apply_theme(self.app.theme)
            if keys & {"files.tree_ignored", "files.show_hidden"}:
                ws.sidebar.refresh_all()

    def _seed_status_bars(self, areas: list[EditorArea]) -> None:
        """Floating windows shown again missed the LSP / git / review fields meanwhile (they
        are written on change only): the main window's bar has them."""
        main = self.status_ctl
        for area in areas:
            bar = area.status
            if bar is main:
                continue
            bar.set_lsp(main.bar.GetStatusText(SB_LSP))
            bar.git_text = main.git_text
            bar.set_review(main.review_text)

    def discard_workspace(self, ws: Any) -> None:
        """Free a parked workspace that fell out of the warm set (its session is on disk),
        its floating windows too."""
        self.opener.unwatch_config(ws.root)
        # the tabs there are now: the parked notebook's and those of its floating windows
        # still alive (not the page list taken when parking)
        floating = [a for a in ws.floating if a.alive]
        for nb in (ws.notebook, *(a.notebook for a in floating)):
            for page in [nb.GetPage(i) for i in range(nb.GetPageCount())]:
                if isinstance(page, EditorPage):
                    self._teardown_view(page.view)  # its servers stop with the last document
                    page.view.SetSavePoint()
        ws.notebook.Destroy()  # destroys its pages
        for area in floating:
            area.notebook.DeleteAllPages()
            self._close_floating_area(area)
        ws.floating, ws.active_area = [], None
        if ws.sidebar is not None:
            ws.sidebar.Destroy()
        self.app.prune_indexes()  # its file index and tree watch, unless another window has it

    def all_views(self) -> list[EditorView]:
        """Views of the shown workspace and of parked (warm) ones."""
        return self.views() + self.workspace.warm_views()

    def workspace_notebooks(self) -> list[EditorTabs]:
        """The tabs of the parked (warm) workspaces, their floating windows' included."""
        manager = getattr(self, "workspace", None)  # not yet created during __init__
        return [nb for ws in manager.warm.values() for nb in ws.notebooks()] if manager else []

    def floating_hosts(self) -> list[wx.Frame]:
        """The floating windows of the shown and the parked workspaces."""
        manager = getattr(self, "workspace", None)
        parked = [a for ws in manager.warm.values() for a in ws.floating] if manager else []
        return [a.host for a in (*self.areas.floating(), *parked) if a.alive]

    def add_restored_view(
        self,
        state: ViewState,
        text: str,
        fmt: TextFormat,
        history: JournalSnapshot | None = None,
        *,
        place: Callable[[Callable[[int, bool], EditorView]], EditorView] | None = None,
        buffer: Buffer | None = None,
        into: EditorTabs | None = None,
    ) -> EditorView:
        """Recreate a tab that had unsaved text when the session was saved (hot exit), with
        its undo/redo history when one was saved (``session.undo_history_mb``). ``place`` /
        ``buffer`` / ``into``: realising a hot-exit placeholder in the tabs ``into`` (default:
        the main window's; lazy_tabs.py)."""
        from untitled3000.ui.workspace import apply_view_state, restored_buffer

        if buffer is not None:
            buf = buffer
        else:
            assoc = self.app.settings.get("files.associations") or {}
            buf = restored_buffer(state, fmt, assoc, text)
        if place is None:
            view = self._add_view(buf)
        else:
            view = place(lambda at, sel: self._add_view(buf, select=sel, at=at, notebook=into))
        view.SetEOLMode(
            {"\r\n": stc.STC_EOL_CRLF, "\r": stc.STC_EOL_CR}.get(fmt.eol, stc.STC_EOL_LF)
        )
        if not view.restore_text(text, history) and history is not None:
            log.warning("undo history of %s could not be restored", view.buffer.display_name)
        if not text and not state.dirty:  # an empty untitled tab kept for a plugin's state
            view.SetSavePoint()
        apply_view_state(view, state)
        self.lsp.attach(view)
        self.git.attach(view)
        self.debug.attach(view)  # after the text: replaying the history must not move breakpoints
        if state.path is not None:
            # baseline = what the file looked like when the edits began → a later external
            # change shows the conflict bar instead of being lost
            self.app.watcher.watch_file(
                state.path, mtime_ns=state.disk_mtime_ns, size=state.disk_size
            )
        self._update_tab(view)
        return view

    def show_sidebar(self, show: bool) -> None:
        """Show/hide the file tree pane."""
        self.panes.show("files", show)

    def _sync_minimap(self, view: EditorView | None = None) -> None:
        """Point the minimap pane at the active editor (called on tab change / reconfigure)."""
        active = self.active_view()
        if view is not None and view is not active:
            return
        if self.panes.is_shown("minimap"):
            self.minimap.attach(active, self.app.theme)
            self.minimap.sync()
        else:
            self.minimap.attach(None, self.app.theme)

    def _on_view_configured(self, view: EditorView) -> None:
        self._sync_minimap(view)
        self.lsp.reconfigured(view)
        self.git.reconfigured(view)
        self.debug.reconfigured(view)
        self.forge.reconfigured(view)
        if getattr(view, "_u3k_plugin_margins", None) is not None:
            from untitled3000.ui.plugins.margins import reconfigured

            reconfigured(view)  # plugins' margin markers / regions / notes (API 1.3.0)

    def status_bars(self) -> list[StatusBarController]:
        """The status bars of this window and of its floating windows (each once)."""
        out: list[StatusBarController] = []
        for area in self.areas.all():
            if all(area.status is not s for s in out):
                out.append(area.status)
        return out

    def set_lsp_status(self, text: str) -> None:
        for bar in self.status_bars():
            bar.set_lsp(text)

    def set_git_status(self, text: str) -> None:
        """Branch field of the status bars (click → switch branch)."""
        for bar in self.status_bars():
            bar.set_git(text)

    def set_review_status(self, text: str) -> None:
        """The current branch's pull / merge request, after the branch in the git field."""
        for bar in self.status_bars():
            bar.set_review(text)

    def _apply_status_widths(self, git_text: str | None = None) -> None:
        self.status_ctl.apply_widths(git_text)

    # read-only views of the status bar's state (tests, diagnostics)
    @property
    def _status_widths(self) -> list[int]:
        return self.status_ctl.widths

    @property
    def _status_fitted(self) -> list[int]:
        return self.status_ctl.fitted

    @property
    def _status_action(self) -> tuple[str, Callable[[], object]] | None:
        return self.status_ctl.action

    def _attach_lsp_later(self, view: EditorView) -> None:
        from untitled3000.core import startup_trace as trace

        if self and view:  # (closed meanwhile → destroyed; parked → still attached)
            with trace.span("tab_lsp_attach"):
                self.lsp.attach(view)

    def _panes_follow_tab(self) -> None:
        from untitled3000.core import startup_trace as trace

        if self and not self._closing:
            with trace.span("panes_follow_tab"):
                self._sync_minimap()
                self._sync_outline()

    def _sync_outline(self) -> None:
        self.outline.attach(self.active_view() if self.panes.is_shown("outline") else None)

    def after_layout_change(self) -> None:
        """Pane shown/hidden/closed or a perspective loaded: re-sync pane contents."""
        if self._closing:
            return  # a late answer after the window began closing: its panes are going
        self._sync_minimap()
        self._sync_outline()
        if self.panes.is_shown("problems"):
            self.problems.ensure_built()
        if self.panes.is_shown("git"):
            self.git_pane.ensure_built()
            self.git_pane.sync()
        self.forge.after_layout_change()
        self.ext.after_layout_change()  # the subsystems' panes
        self.debug.after_layout_change()

    def _on_pane_close(self, evt: aui.AuiManagerEvent) -> None:
        evt.Skip()
        if evt.GetPane().name == "edit_preview":
            self.edit_preview.on_pane_closed()  # closing the pane is Cancel
        post_alive(self.app.dispatcher, self, self.after_layout_change)

    def open_markdown(
        self,
        path: Path,
        *,
        preview: bool = True,
        fragment: str = "",
        layout: str | None = None,
    ) -> None:
        """Open a Markdown file in a tab showing its preview (links between pages);
        ``layout`` "split" opens it side by side (a link clicked side by side), ``fragment``
        scrolls to a heading."""

        def arrived(view: EditorView) -> None:
            page = self._page_of(view)
            if layout == "split":
                page.show_markdown("edit", layout="split")
            elif preview:
                page.show_markdown("preview")
            if fragment and page.preview is not None:
                page.preview.scroll_to_fragment(fragment)

        self.open_file(path, then=arrived)

    def _docs_active(self) -> bool:
        return type(self.areas.active.active_page()).__name__ == "DocsPage"

    def open_docs(self, path: Path, *, text: str | None = None) -> None:
        """Help: the documentation viewer tab (rendered only, Back / Forward), reused.
        ``text``: Markdown shown in place of the file's content (What's new)."""
        from untitled3000.ui.docs_viewer import DocsPage

        for area in self.areas.all():
            nb = area.notebook
            for i in range(nb.GetPageCount()):
                page = nb.GetPage(i)
                if isinstance(page, DocsPage):
                    nb.SetSelection(i)
                    if area.floating and not area.host.IsActive():
                        area.host.Raise()  # in a floating window: to the front
                    self.focus_area(area)
                    page.navigate(path, text=text)
                    return
        nb = self.active_notebook()
        page = DocsPage(nb, self)
        nb.AddPage(page, "Documentation", select=True)
        page.navigate(path, text=text)

    def _on_view_scrolled(self, view: EditorView) -> None:
        page = view.page
        if page is not None:
            page.previews.scrolled()  # e.g. the Markdown preview scrolls along
        if view is self.minimap.editor:
            self.minimap.sync()

    # -- saving -------------------------------------------------------------------------------

    # -- closing ------------------------------------------------------------------------------

    @property
    def closing(self) -> bool:
        """The window is closing (its close was confirmed)."""
        return self._closing

    def _on_page_close(self, page: wx.Window) -> None:
        """Close button or middle click on a tab: closed after the mouse event (the dirty check may
        ask; the tab's bar may go away with its last tab)."""
        post_alive(self.app.dispatcher, self, self._close_tab_page, page)

    def _close_tab_page(self, page: wx.Window) -> None:
        if not page or self.areas.of_page(page) is None:
            return
        page = self.lazy.realize_if_dirty(page)
        if isinstance(page, EditorPage):
            self.close_view(page.view)
        elif isinstance(page, TabPlaceholder):  # a restored tab never shown: nothing to save
            self.lazy.close(page)
        else:  # documentation viewer: nothing to save
            self.delete_page(page)

    def delete_page(self, page: wx.Window) -> None:
        """Remove and destroy a tab that has nothing to save (no editor), in any area."""
        area = self.areas.of_page(page)
        if area is not None:
            area.notebook.DeletePage(area.notebook.GetPageIndex(page))

    def _on_tab_menu(self, page: wx.Window) -> None:
        """Right-click on a tab (of any area): the tab commands, acting on the clicked tab."""
        from untitled3000.ui import tab_ops

        tab_ops.show_tab_menu(self, page)

    def _on_close(self, evt: wx.CloseEvent) -> None:
        warnings = self.ext.close_warnings()  # e.g. live terminal processes (workspace hooks)
        if warnings and evt.CanVeto():
            from untitled3000.ui import dialogs

            text = "\n".join(warnings) + "\n\nClose the window anyway?"
            if not dialogs.confirm(self, text, action="Close"):
                evt.Veto()
                return
        if not self._keep_unsaved_for_close(evt):
            evt.Veto()
            return
        self.layout_keeper.save_now()
        self.layout_keeper.stop()
        self.app.remember_window(self)
        self.workspace.start_autosave(0)
        self._closing = True
        self.docs.cancel_save_runs()  # async saves still waiting for participants
        self.status_ctl.close()
        for s in self._subs:
            s.dispose()
        self.opener.unwatch_all()
        if self in self.app.windows:
            self.app.windows.remove(self)
            self.app.prune_indexes()
        if self.palette:
            self.palette.Destroy()
        self.minimap.detach()
        self.edit_preview.cancel_pending("the window was closed")  # the server waits
        self.edit_preview.applied = None
        self.lsp.dismiss()
        self.lsp.close()
        self.git.close()
        self.forge.close()
        self.ext.close()  # the subsystems (MicroPython board, …)
        self.debug.close()  # ends a running debug session
        self.panes.uninit()  # AuiManager must be uninitialised before the frame dies
        self.Destroy()

    # == tabs / status =========================================================================
    def _update_tab(self, view: EditorView) -> None:
        area = self.areas.of_view(view)
        if area is None:
            return
        nb = area.notebook
        idx = nb.GetPageIndex(view.page or view.GetParent())
        b = view.buffer
        title = b.display_name + (DIRTY_MARK if view.dirty else "")
        if getattr(view, "is_preview", False):
            title = f"· {title} ·"  # preview tab marker
        if b.deleted_on_disk:
            title += " (deleted)"
        elif b.conflict:
            title += " (changed on disk)"
        if b.lossy:
            title += " (decoding errors)"
        if nb.GetPageText(idx) != title:  # SetPageText re-lays out the tab bar
            nb.SetPageText(idx, title)
        tip = str(view.buffer.path) if view.buffer.path else view.buffer.display_name
        if nb.GetPageToolTip(idx) != tip:
            nb.SetPageToolTip(idx, tip)
        if view is area.active_view():
            self._update_titles(area)

    def _update_title(self, view: EditorView | None = None) -> None:
        """The titles of this window and of its floating windows: each follows its own
        current tab (``view``: ignored, kept for older callers)."""
        self._update_titles()

    def _update_titles(self, area: EditorArea | None = None) -> None:
        """The title of ``area``'s window (default: every window's)."""
        from untitled3000.ui.floating_window import FloatingWindow

        for a in self.areas.all() if area is None else [area]:
            host = a.host
            if isinstance(host, FloatingWindow):
                host.update_title()
            elif host is self:
                view = a.active_view()
                if view is None:
                    title = window_title(self.project_root)
                else:
                    b = view.buffer
                    where = str(b.path) if b.path else b.display_name
                    title = window_title(self.project_root, where, dirty=view.dirty)
                if self.GetTitle() != title:
                    self.SetTitle(title)

    def _on_view_dirty(self, view: EditorView) -> None:
        if view.dirty and getattr(view, "is_preview", False):
            view.is_preview = False  # editing a preview makes it a normal tab
            if self._preview_view is view:
                self._preview_view = None
        self._update_tab(view)
        self.app.bus.emit(DirtyChanged(view.buffer.id, view.dirty))

    def _on_caret_moved(self, view: EditorView) -> None:
        if view is self.active_view():
            self._update_status()
            self.outline.on_caret(view)
            self.git.caret_moved(view)
        page = view.page
        if page is not None:
            page.previews.update()  # the tab's preview: text / caret changes
        self.lsp.caret_moved(view)

    def _on_page_changed(self) -> None:
        """The current tab changed (ui/tabs.py ``on_page_changed``)."""
        if self._closing or self._bulk:
            return
        self.lazy.page_changed()  # a restored tab shown for the first time: build it
        view = self.active_view()
        if view is not None and view.page is not None:
            view.page.ensure_configured()  # a change made while it was hidden (W-14)
        self._update_titles()
        self._close_emptied_windows()
        self._update_status()
        self.app.watcher.set_active(view.buffer.path if view else None)
        for bar in self.status_bars():  # a floating window's tab may have changed too
            if bar is not self.areas.active.status:
                bar.update()
        # minimap + outline follow one dispatcher turn later (coalesced): the tab is usable
        # first — their first build costs ~100 ms (startup: the restored active tab)
        self.app.dispatcher.post_latest(("follow-tab", id(self)), self._panes_follow_tab)
        self.problems.on_active_view_changed()
        self.lsp.active_changed()
        self.git.active_changed()
        self.forge.active_changed()
        self.app.bus.emit(ActiveViewChanged(view.buffer.id if view else None))

    def refresh_status(self) -> None:
        self._update_status()

    def _on_status_click(self, evt: wx.MouseEvent) -> None:
        self.status_ctl.on_click(evt)

    # -- external changes (file watcher) -----------------------------------------------------

    def _update_status(self) -> None:
        """The per-tab fields of the active area's status bar (the caret moved, …)."""
        self.areas.active.status.update()

    def set_status_action(
        self,
        message: str,
        action: Callable[[], object],
        timeout: float = 60.0,
        *,
        polite: bool = False,
    ) -> None:
        """A status message that runs ``action`` when clicked (ui/status_bar.py), in the
        active area's status bar."""
        self.areas.active.status.set_action(message, action, timeout, polite=polite)

    def set_status_message(self, message: str, timeout: float = 4.0) -> None:
        """A message in the status bar of the active area (the window the user works in)."""
        self.areas.active.status.set_message(message, timeout)

    def show_error(self, message: str) -> None:
        self.areas.active.status.show_error(message)

    # == theme / settings ======================================================================
    def _style_notebook(self, nb: EditorTabs) -> None:
        nb.apply_theme(self.app.theme)

    def apply_chrome_theme(self) -> None:
        t = self.app.theme
        for nb in (*(a.notebook for a in self.areas.all()), *self.workspace_notebooks()):
            self._style_notebook(nb)
        bg = colour(t.color("chrome_background", t.color("background")))
        hosts = self.floating_hosts()
        for w in (self, self.center, self.files_pane, self.minimap, *hosts):
            w.SetBackgroundColour(bg)
        for host in hosts:
            host.Refresh()
        self.find_panel.apply_theme(t)
        self.files_pane.apply_theme(t)
        self.outline.apply_theme(t)
        self.problems.apply_theme(t)
        self.git.apply_theme()
        self.forge.apply_theme()
        self.ext.apply_theme(t)
        self.debug.apply_theme()
        if self.lsp._features is not None:
            self.lsp._features.apply_theme(t)
        if self.sidebar is not None:
            self.sidebar.apply_theme(t)
        self.panes.apply_theme(t)
        self._sync_minimap()
        self.Refresh()

    def _on_settings_changed(self, evt: SettingsChanged) -> None:
        for page in self.pages():  # hidden tabs: when shown (W-14)
            page.configure_when_shown(self.app.settings, self.app.theme)
        for ws in self.workspace.warm.values():  # parked: configured when shown again
            ws.stale_keys |= evt.keys
        if "theme" in evt.keys:
            self.apply_chrome_theme()
        if self.sidebar is not None and evt.keys & {"files.tree_ignored", "files.show_hidden"}:
            self.sidebar.refresh_all()  # ignored / hidden entries appear or go
        self.git.settings_changed()
        self.forge.settings_changed()
        self._update_status()

    def rebuild_menus(self) -> None:
        self.build_menu()
        self.files_pane.refresh_hint()  # it names the Open Folder / Switch Project keys

    def _on_activate(self, evt: wx.ActivateEvent) -> None:
        if evt.GetActive() and not self._closing:
            self.focus_area(self.areas.main)
        if not evt.GetActive():
            self.resolver.reset()
            self.lsp.hide_popups()
            self.debug.hide_popups()
            if not self._closing:
                post_alive(self.app.dispatcher, self, self._check_away)
        else:
            self._came_back()
        evt.Skip()


class _FilesPane(wx.Panel):
    """Container of the "files" pane: the project's file tree, or a hint without a project."""

    def __init__(self, parent: wx.Window, keymap: Keymap) -> None:
        super().__init__(parent)
        self.keymap = keymap
        self._sizer = wx.BoxSizer(wx.VERTICAL)
        self.hint = wx.StaticText(self, label=self.hint_text(), style=wx.ALIGN_CENTRE_HORIZONTAL)
        self._sizer.Add(self.hint, 0, wx.ALL | wx.EXPAND, 16)
        self.SetSizer(self._sizer)
        self.content: wx.Window | None = None

    def hint_text(self) -> str:
        """The shortcuts as bound now (the user's key map too), labelled for the platform."""
        open_folder = shortcut(self.keymap, "project.open_folder", fallback=("ctrl+k", "ctrl+o"))
        switch = shortcut(self.keymap, "project.switch", fallback=("ctrl+alt+p",))
        return f"No folder open.\n\n{open_folder} — Open Folder\n{switch} — Switch Project"

    def refresh_hint(self) -> None:
        """After a key map change (the menus are rebuilt then too)."""
        text = self.hint_text()
        if self.hint.GetLabel() != text:
            self.hint.SetLabel(text)
            self.Layout()

    def release_content(self) -> None:
        """Detach the current content without destroying it (warm workspaces)."""
        if self.content is not None:
            self._sizer.Detach(self.content)
            self.content = None
        self.hint.Show()
        self.Layout()

    def set_loading(self, name: str) -> None:
        """A project is opening: neither the "no folder" hint nor a tree (it follows)."""
        self.set_content(None)
        self.hint.Hide()
        self.Layout()

    def set_content(self, window: wx.Window | None) -> None:
        if self.content is not None and self.content is not window:
            self._sizer.Detach(self.content)
            self.content.Destroy()
        self.content = window
        self.hint.Show(window is None)
        if window is not None:
            self._sizer.Add(window, 1, wx.EXPAND)
        self.Layout()

    def apply_theme(self, theme: Any) -> None:
        self.hint.SetForegroundColour(
            colour(theme.color("palette_hint", theme.color("foreground")))
        )


class _FileDrop(wx.FileDropTarget):
    def __init__(self, frame: MainFrame) -> None:
        super().__init__()
        self.frame = frame

    def OnDropFiles(self, x: int, y: int, filenames: list[str]) -> bool:
        post_alive(
            self.frame.app.dispatcher,
            self.frame,
            self.frame.open_files,
            [Path(f) for f in filenames],
        )
        return True


def is_hidden(path: Path) -> bool:
    """Dot-files/folders, or the Windows *hidden* attribute."""
    if path.name.startswith("."):
        return True
    try:
        attrs = getattr(path.stat(), "st_file_attributes", 0)
    except OSError:
        return False
    return bool(attrs & 0x2)  # FILE_ATTRIBUTE_HIDDEN
