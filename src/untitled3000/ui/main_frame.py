"""The single main window: tabs, menus (generated from commands), status bar, key routing."""

from __future__ import annotations

import asyncio
import difflib
import functools
import logging
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

import wx
import wx.aui as aui
import wx.stc as stc

from untitled3000.core import jsonc, textops
from untitled3000.core.async_bridge import run_async
from untitled3000.core.buffer import Buffer
from untitled3000.core.commands import CommandContext, CommandNotFound
from untitled3000.core.events import (
    ActiveViewChanged,
    BufferClosed,
    BufferOpened,
    BufferSaved,
    DirtyChanged,
    SettingsChanged,
)
from untitled3000.core.keymap import Keymap, KeyResolver, format_keys, shortcut
from untitled3000.core.paths import display_name, normalize_path
from untitled3000.core.plugin_manifest import order_menus
from untitled3000.core.reload import LineMap, ReloadAction, decide
from untitled3000.core.session import ViewState
from untitled3000.core.status_layout import fit_bar
from untitled3000.core.syntax import detect_syntax
from untitled3000.core.textfile import (
    BinaryFileError,
    LoadedText,
    TextFormat,
    read_text_file,
    read_text_file_as,
    write_text_file,
)
from untitled3000.core.textpos import Pos
from untitled3000.core.undo_journal import JournalSnapshot
from untitled3000.core.watch import Deleted, WatchEvent
from untitled3000.ui.app import Application
from untitled3000.ui.editor.page import EditorPage
from untitled3000.ui.editor.styling import colour
from untitled3000.ui.editor.view import EditorView
from untitled3000.ui.find_panel import FindPanel
from untitled3000.ui.fonts import mono_face
from untitled3000.ui.keys import key_from_event
from untitled3000.ui.lazy_tabs import LazyTabs, TabPlaceholder
from untitled3000.ui.palette import QuickPanel
from untitled3000.ui.sidebar import DEFAULT_IGNORED
from untitled3000.ui.tabs import EditorTabs

if TYPE_CHECKING:
    from untitled3000.api import SaveReason
    from untitled3000.ui.micropython.bridge import DeviceBridge
    from untitled3000.ui.micropython.files import DeviceFilesPane
    from untitled3000.ui.micropython.repl import ReplPane
    from untitled3000.ui.plugins.save_run import SaveRun, Skipped

log = logging.getLogger(__name__)

# Appended to the shortcut text of menu labels so wx never parses it as an accelerator
# (keys go through our keymap). A zero-width space: U+2060 (word joiner) was drawn as a
# visible "·" in the owner-drawn dark-mode menus on Windows.
SHORTCUT_GUARD = chr(0x200B)
DIRTY_MARK = " " + chr(0x25CF)  # " ●"

# the built-in fields; subsystems add theirs after them (frame.ext.status: MicroPython board,
# debug session …; ui/extensions.py)
STATUS_FIELDS = (-1, 120, 120, 100, 120, 50, 100, 230, 160)
(
    SB_MESSAGE,
    SB_POSITION,
    SB_SELECTION,
    SB_INDENT,
    SB_ENCODING,
    SB_EOL,
    SB_SYNTAX,
    SB_LSP,
    SB_GIT,
) = range(len(STATUS_FIELDS))
REVIEW_SEPARATOR = "  ·  "  # between the git branch and the pull / merge request (SB_GIT)


# a polite status notice waits this long after another message before replacing it
POLITE_WAIT_S = 3.0


class MainFrame(wx.Frame):
    def __init__(self, app: Application) -> None:
        super().__init__(None, title="Untitled 3000", size=(1280, 860))
        self.app = app
        self.resolver = KeyResolver(app.keymap)
        self.palette: Any = None
        self.closed_paths: list[Path] = []
        self._loading: set[Path] = set()
        self._menu_ids: dict[int, str] = {}
        self._status_timer: wx.CallLater | None = None
        self._status_set_at = 0.0  # time.monotonic() of the last status message
        self._status_action: tuple[str, Callable[[], object]] | None = None  # clickable message
        self._closing = False
        self._save_runs: dict[int, SaveRun] = {}  # buffer id -> save participants running
        self._close_deadline: float | None = None  # time.monotonic(): saves while closing
        self._bulk = False  # True while adding/removing many tabs at once
        self._preview_view: EditorView | None = None  # Goto Anything preview tab
        self.lazy = LazyTabs(self)  # restored tabs built on first activation (lazy_tabs.py)
        from untitled3000.ui.project_open import ProjectOpener

        self.opener = ProjectOpener(self)  # project.json / ignore rules read off the GUI thread
        from untitled3000.ui.extensions import FrameExtensions

        # where subsystems plug in: panes, status fields, context keys, workspace hooks …
        self.ext = FrameExtensions(self, fixed_status_fields=len(STATUS_FIELDS))

        # Layout (ARCHITECTURE §11): AuiManager with the editor area as the center pane and
        # dockable/floating side panes (files, minimap, …); pane layout saved per project.
        self.center = wx.Panel(self)
        # Each workspace (project) owns its own notebook; switching projects swaps notebooks
        # (O(1), keeps tab groups/splits per project) instead of moving pages around.
        self.notebook = self._create_notebook()
        self.find_panel = FindPanel(self.center, self.active_view, app.theme)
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
        self.minimap = Minimap(self, int(app.settings.get("editor.minimap_width", 110)))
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
        from untitled3000.ui.preview import use_data_folder

        use_data_folder(app.paths.data_dir / "webview2")  # Markdown preview profile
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

        self._git_text = ""  # SB_GIT = branch (+ the branch's pull / merge request)
        self._review_text = ""
        self._status_widths: list[int] = []
        self._status_fitted: list[int] = []  # what SetStatusWidths got
        self._status_refit_pending = False
        self.status = self.CreateStatusBar(self.ext.status.count())
        self.ext.status.attach(
            self.status,
            relayout=self._apply_status_widths,
            run_command=lambda cid: self.run_command(cid, None, "menu"),
        )
        self.status.Bind(wx.EVT_LEFT_UP, self._on_status_click)
        self.status.Bind(wx.EVT_SIZE, self._on_status_size)

        self.build_menu()
        self.apply_chrome_theme()

        self.Bind(wx.EVT_CHAR_HOOK, self._on_char_hook)
        self.Bind(wx.EVT_CLOSE, self._on_close)
        self.Bind(wx.EVT_MENU, self._on_menu)
        self.Bind(wx.EVT_MENU_OPEN, self._on_menu_open)
        self.Bind(wx.EVT_ACTIVATE, self._on_activate)
        self.SetDropTarget(_FileDrop(self))

        self.project_root: Path | None = None
        from untitled3000.ui.workspace import WorkspaceManager

        self.workspace = WorkspaceManager(self, app.sessions)
        self.workspace.start_autosave(float(app.settings.get("session.autosave_seconds", 15)))
        self.layout_keeper = LayoutKeeper(self)  # saves the pane layout after changes
        self._subs = [app.bus.on(SettingsChanged, self._on_settings_changed, owner="window")]
        app.windows.append(self)
        app.error_sink = self.show_error

    def _create_notebook(self) -> EditorTabs:
        """The editor area of a workspace: tab groups with our own tab bar (ui/tabs.py)."""
        nb = EditorTabs(self.center)
        nb.on_page_close = self._on_page_close
        nb.on_page_changed = self._on_page_changed
        nb.on_tab_menu = self._on_tab_menu
        nb.set_drop_target_factory(lambda: _FileDrop(self))  # tab bars / empty editor area
        if hasattr(self, "app") and hasattr(self, "panes"):
            self._style_notebook(nb)
        return nb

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
            "completion_visible": self.lsp.completion_visible(),
            "docs_active": self._docs_active(),
            **self.debug.context_keys(),
            **self.ext.context_keys(focus),  # the subsystems' keys (MicroPython, …)
        }
        if view is not None:
            keys["syntax"] = view.buffer.syntax
            keys["has_selection"] = any(a != c for a, c in view.selections())
            keys["has_multiple_selections"] = view.GetSelections() > 1
        return keys

    def command_context(self, source: str = "api") -> CommandContext:
        return CommandContext(
            app=self.app,
            window=self,
            view=self.active_view(),
            keys=self.context_keys(),
            source=source,
        )

    def run_command(
        self, command_id: str, args: dict[str, Any] | None = None, source: str = "api"
    ) -> bool:
        try:
            return self.app.registry.execute(command_id, args, self.command_context(source))
        except CommandNotFound:
            self.show_error(f"Unknown command: {command_id}")
        except Exception as e:  # bad args etc. — configuration errors, reported not raised
            self.show_error(str(e))
        return False

    # == keyboard ==============================================================================
    def _on_char_hook(self, evt: wx.KeyEvent) -> None:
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
            wx.CallAfter(self.run_command, b.command, dict(b.args), "key")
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

    # == menus =================================================================================
    def build_menu(self) -> None:
        try:
            spec = jsonc.load(self.app.data_dir / "default_menu.jsonc")
        except (OSError, ValueError) as e:
            self.show_error(f"Menu error: {e}")
            return
        spec = self.ext.extend_menu(spec)  # menu entries of the subsystems
        plugins = getattr(self.app, "plugins", None)
        if plugins is not None:
            spec = plugins.extend_menu(spec)  # menu entries from plugin manifests
        spec = order_menus(spec)  # … always before Preferences and Help
        bar = wx.MenuBar()
        self._menu_ids.clear()
        with wx.LogNull():  # shortcut text is deliberately unparseable (no accelerators)
            for top in spec:
                menu = wx.Menu()
                for item in top.get("children", []):
                    if item == "-":
                        menu.AppendSeparator()
                        continue
                    self._append_menu_item(menu, item)
                bar.Append(menu, top["caption"])
        old = self.GetMenuBar()
        self.SetMenuBar(bar)
        if old is not None:
            old.Destroy()

    def _append_menu_item(self, menu: wx.Menu, item: dict[str, Any]) -> None:
        cid = item["command"]
        args = item.get("args", {})
        info = self.app.registry.get(cid)
        if info is None:
            log.warning("menu references unknown command %s", cid)
            return
        label = item.get("caption") or info.short_title or cid
        keys = self.app.keymap.keys_for(cid, args)
        if keys:
            # Trailing word joiner makes the *key* unrecognisable, so wx drops the whole
            # accelerator. (A joiner before a modifier is worse: wx ignores just the modifier
            # and registers the bare key — typing "x" would trigger Cut.)
            label = f"{label}\t{format_keys(keys)}{SHORTCUT_GUARD}"
        wid = wx.NewIdRef()
        kind = wx.ITEM_CHECK if info.is_checked is not None else wx.ITEM_NORMAL
        menu.Append(wid, label, info.description or "", kind)
        self._menu_ids[int(wid)] = cid

    def _on_menu(self, evt: wx.CommandEvent) -> None:
        cid = self._menu_ids.get(evt.GetId())
        if cid is None:
            evt.Skip()
            return
        wx.CallAfter(self.run_command, cid, None, "menu")

    def _on_menu_open(self, evt: wx.MenuEvent) -> None:
        menu = evt.GetMenu()
        if menu is None:
            return
        ctx = self.command_context("menu")
        for item in menu.GetMenuItems():
            cid = self._menu_ids.get(item.GetId())
            if cid is None:
                continue
            info = self.app.registry.get(cid)
            if info is None:
                continue
            item.Enable(self.app.registry.is_available(info, ctx))
            if item.IsCheckable():
                item.Check(self.app.registry.is_checked(cid, ctx))

    # == views =================================================================================
    def pages(self) -> list[EditorPage]:
        out = []
        for i in range(self.notebook.GetPageCount()):
            page = self.notebook.GetPage(i)
            if isinstance(page, EditorPage):
                out.append(page)
        return out

    def views(self) -> list[EditorView]:
        return [p.view for p in self.pages()]

    def active_view(self) -> EditorView | None:
        idx = self.notebook.GetSelection()
        if idx < 0:
            return None
        page = self.notebook.GetPage(idx)
        return page.view if isinstance(page, EditorPage) else None

    def page_index(self, view: EditorView) -> int:
        return self.notebook.GetPageIndex(view.page or view.GetParent())

    def find_view(self, path: Path) -> EditorView | None:
        for v in self.views():
            if v.buffer.path is not None and v.buffer.path == path:
                return v
        return None

    def focus_view(self, view: EditorView) -> None:
        idx = self.page_index(view)
        if idx >= 0:
            self.notebook.SetSelection(idx)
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
    ) -> EditorView:
        from untitled3000.core import startup_trace as trace

        with trace.span("view_create"):
            page = EditorPage(self.notebook, buffer, frame=self)
        view = page.view
        if loaded is not None:
            with trace.span("view_load_text"):
                view.load(loaded)  # before configure: minimap depends on the size
        with trace.span("view_configure"):
            page.configure(self.app.settings, self.app.theme)
        view.on_dirty_changed = self._on_view_dirty
        view.on_caret_moved = self._on_caret_moved
        view.on_scrolled = self._on_view_scrolled
        view.on_configured = self._on_view_configured
        view.on_files_dropped = lambda names: self.open_files([Path(n) for n in names])
        view.on_context_menu = self._on_editor_menu
        view.UsePopUp(stc.STC_POPUP_NEVER)
        if at is not None:  # in place of a restored tab's placeholder (lazy_tabs.py)
            self.notebook.InsertPage(at, page, buffer.display_name, select=select)
        else:
            # the first tab is always selected (otherwise nothing would be active)
            self.notebook.AddPage(
                page, buffer.display_name, select=select or self.notebook.GetPageCount() == 0
            )
        self._update_tab(view)
        return view

    def _on_editor_menu(self, view: EditorView, point: wx.Point | None) -> None:
        from untitled3000.ui import editor_menu

        editor_menu.show(self, view, point)

    def new_file(self) -> EditorView:
        s = self.app.settings
        fmt = TextFormat(
            encoding=str(s.get("files.default_encoding", "utf-8")),
            eol=str(s.get("files.default_eol", "\n")),
        )
        view = self._add_view(Buffer(fmt=fmt))
        self.debug.attach(view)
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

    def open_files(self, paths: list[Path]) -> None:
        for p in paths:
            self.open_file(p)

    def open_file(
        self,
        path: Path,
        *,
        focus: bool = True,
        then: Callable[[EditorView], None] | None = None,
        select: bool | None = None,
        preview: bool = False,
    ) -> None:
        """Open ``path`` in a tab (async read). ``then(view)`` runs after it is loaded (or at
        once if already open). ``select`` (default = ``focus``) shows the tab without taking
        keyboard focus; ``preview`` marks it as the transient Goto Anything preview tab."""
        path = normalize_path(path)
        select = focus if select is None else select
        existing = self.find_view(path)
        if existing is not None:
            if focus:
                self.focus_view(existing)
            elif select:
                idx = self.page_index(existing)
                if idx >= 0:
                    self.notebook.SetSelection(idx)
            if then is not None:
                then(existing)
            return
        placeholder = self.lazy.find(path)
        if placeholder is not None:  # a restored tab not built yet
            self.lazy.open(placeholder, focus=focus, select=select, then=then)
            return
        if path in self._loading:
            return
        self._loading.add(path)
        self.set_status_message(f"Opening {path.name}…", timeout=0)

        def done(loaded: LoadedText | None) -> None:
            self._loading.discard(path)
            if not self:
                return
            self.set_status_message("")
            if loaded is None:  # a folder (checked off the GUI thread)
                self.open_folder(path)
                return
            self._finish_open(path, loaded, focus=focus, select=select, then=then, preview=preview)

        def failed(exc: BaseException) -> None:
            self._loading.discard(path)
            if isinstance(exc, BinaryFileError):
                self.show_error(f"{path.name} looks like a binary file — not opened")
            elif isinstance(exc, FileNotFoundError):
                self.show_error(f"File not found: {path}")
            else:
                self.show_error(f"Cannot open {path}: {exc}")

        self.read_file_async(path, done, failed)

    def read_file_async(
        self,
        path: Path,
        on_done: Callable[[LoadedText | None], None],
        on_error: Callable[[BaseException], None],
    ) -> None:
        """Read ``path`` in the executor (encoding detection, EOL); ``on_done(None)`` when it
        is a folder — the stat runs off the GUI thread too (slow on WSL / network shares)."""
        settings = self.app.settings
        reader = functools.partial(
            read_text_file,
            path,
            fallback_encoding=str(settings.get("files.fallback_encoding", "system")),
            default_eol=str(settings.get("files.default_eol", "\n")),
        )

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
    ) -> EditorView:
        """A file was read: its tab, then watcher / LSP / git / debug / forge. ``place``
        (lazy tabs) puts the page where a placeholder is: ``place(build)`` calls
        ``build(index, select)``."""
        from untitled3000.core import startup_trace as trace

        settings = self.app.settings
        syntax = detect_syntax(path, settings.get("files.associations") or {})
        buffer = Buffer(path=path, syntax=syntax)
        with trace.span("tab_add_view"):
            if place is None:
                view = self._add_view(buffer, loaded, select=select)
            else:
                view = place(lambda at, sel: self._add_view(buffer, loaded, select=sel, at=at))
        if preview:
            view.is_preview = True
            self._preview_view = view
            self._update_tab(view)
        if loaded.mixed_eol:
            self.set_status_message(
                f"{path.name}: mixed line endings (new lines use {loaded.fmt.eol_name})"
            )
        self.app.watcher.watch_file(path, mtime_ns=loaded.mtime_ns, size=loaded.size)
        self.app.bus.emit(BufferOpened(view.buffer.id, str(path)))
        if place is None:
            with trace.span("tab_lsp_attach"):
                self.lsp.attach(view)
        else:  # a restored tab: editable first, the language servers a turn later
            self.app.dispatcher.post(lambda: self._attach_lsp_later(view))
        with trace.span("tab_git_attach"):
            self.git.attach(view)
        with trace.span("tab_debug_forge_attach"):
            self.debug.attach(view)
            self.forge.update_view(view)
        if then is not None:
            try:
                then(view)
            except Exception:
                log.exception("open_file callback failed")
        if focus:
            view.SetFocus()
        self._update_status()
        trace.mark("first_tab_loaded")
        if view is self.active_view():
            trace.mark("active_tab_editable")
        return view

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
        if self.project_root is None:
            return None
        return self.app.indexes.get(str(self.project_root).casefold())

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
            self.palette = QuickPanel(self, self.app.theme)
        else:
            self.palette.apply_theme(self.app.theme)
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
        self.SetTitle("Untitled 3000")
        self.git.project_changed()
        self.debug.project_changed()

    def close_all_silently(self) -> None:
        """Close every tab without prompting (the caller saved them in the session)."""
        self.minimap.attach(None, self.app.theme)
        self._bulk = True  # suppress per-page change handling while tearing down
        self.notebook.Freeze()
        try:
            for view in self.views():
                if view.buffer.path is not None:
                    self.app.watcher.unwatch_file(view.buffer.path)
                self.lsp.detach(view)
                self.git.detach(view)
                self.debug.detach(view)
                view.SetSavePoint()
            self.notebook.DeleteAllPages()
        finally:
            self.notebook.Thaw()
            self._bulk = False
        self._update_status()

    # -- warm workspaces (fast project switching) --------------------------------------------
    def park_workspace(self) -> Any:
        """Detach the current tabs and file tree (kept alive, hidden) → WarmWorkspace."""
        from untitled3000.ui.workspace import WarmWorkspace

        self.minimap.attach(None, self.app.theme)
        self.lsp.hide_popups()  # call tips are separate windows: they'd stay on screen
        self.debug.hide_popups()
        self.layout_keeper.save_now()  # leaving the no-project window: keep its layout
        layout = self.panes.save()
        pages = self.pages()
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
        ws = WarmWorkspace(self.project_root, pages, 0, sidebar, layout, parked_nb)
        self.project_root = None
        return ws

    def resume_workspace(self, root: Path | None, ws: Any) -> None:
        """Re-attach a parked workspace (no file reads, no tree listing)."""
        self.project_root = root
        if root is not None:
            self.app.recent_projects.add(root)
            self.opener.resume_settings(root)  # cached layer now, re-read in the background
            self.SetTitle(f"{display_name(root)} — Untitled 3000")
        else:
            self.app.settings_loader.set_project_file(None)
            self.app.settings_problems.project_changed()
            self.SetTitle("Untitled 3000")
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
        for page in self.pages():  # tab titles may have changed (reload, conflict) while parked
            self._update_tab(page.view)
        if ws.layout != self.panes.save():
            self.panes.load(ws.layout)
        self.layout_keeper.baseline()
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

    def discard_workspace(self, ws: Any) -> None:
        """Free a parked workspace that fell out of the warm set (its session is on disk)."""
        self.opener.unwatch_config(ws.root)
        for page in ws.pages:
            if page.view.buffer.path is not None:
                self.app.watcher.unwatch_file(page.view.buffer.path)
            self.lsp.detach(page.view)  # its project's servers stop with the last document
            self.git.detach(page.view)
            self.debug.detach(page.view)
            page.view.SetSavePoint()
        ws.notebook.Destroy()  # destroys its pages
        if ws.sidebar is not None:
            ws.sidebar.Destroy()

    def all_views(self) -> list[EditorView]:
        """Views of the shown workspace and of parked (warm) ones."""
        return self.views() + self.workspace.warm_views()

    def workspace_notebooks(self) -> list[EditorTabs]:
        manager = getattr(self, "workspace", None)  # not yet created during __init__
        return [ws.notebook for ws in manager.warm.values()] if manager else []

    def add_restored_view(
        self,
        state: ViewState,
        text: str,
        fmt: TextFormat,
        history: JournalSnapshot | None = None,
        *,
        place: Callable[[Callable[[int, bool], EditorView]], EditorView] | None = None,
        buffer: Buffer | None = None,
    ) -> EditorView:
        """Recreate a tab that had unsaved text when the session was saved (hot exit), with
        its undo/redo history when one was saved (``session.undo_history_mb``). ``place`` /
        ``buffer``: realising a hot-exit placeholder (lazy_tabs.py)."""
        from untitled3000.ui.workspace import apply_view_state, restored_buffer

        buf = buffer if buffer is not None else restored_buffer(state, fmt)
        if place is None:
            view = self._add_view(buf)
        else:
            view = place(lambda at, sel: self._add_view(buf, select=sel, at=at))
        view.SetEOLMode(
            {"\r\n": stc.STC_EOL_CRLF, "\r": stc.STC_EOL_CR}.get(fmt.eol, stc.STC_EOL_LF)
        )
        if not view.restore_text(text, history) and history is not None:
            log.warning("undo history of %s could not be restored", view.buffer.display_name)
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

    def set_lsp_status(self, text: str) -> None:
        if self.status.GetStatusText(SB_LSP) != text:
            self.status.SetStatusText(text, SB_LSP)

    def set_git_status(self, text: str) -> None:
        """Branch field of the status bar (click → switch branch)."""
        self._git_text = text
        self._show_git_field()

    def set_review_status(self, text: str) -> None:
        """The current branch's pull / merge request, after the branch in the git field
        (click → menu: switch branch / show it in the Code Review pane / browser)."""
        self._review_text = text
        self._show_git_field()

    def _show_git_field(self) -> None:
        git, review = self._git_text, self._review_text
        text = REVIEW_SEPARATOR.join(t for t in (git, review) if t)
        if self.status.GetStatusText(SB_GIT) == text:
            return
        self._apply_status_widths(text)
        self.status.SetStatusText(text, SB_GIT)

    def _apply_status_widths(self, git_text: str | None = None) -> None:
        widths: list[int] = list(STATUS_FIELDS)
        text = git_text if git_text is not None else self.status.GetStatusText(SB_GIT)
        if self._review_text and text:
            need = self.status.GetTextExtent(text)[0] + 24
            widths[SB_GIT] = max(STATUS_FIELDS[SB_GIT], min(need, 520))
        widths += self.ext.status.widths()  # the subsystems' fields
        self._status_widths = widths  # as asked for; the bar may get them narrower
        self._fit_status_widths()

    def _fit_status_widths(self, *, follow_up: bool = True) -> None:
        """Give the requested widths to the bar so that the message field (status messages,
        errors, the chord prompt) keeps room in a narrow window; the bar's own spacing
        (field gaps, borders, size grip) is measured from the message field's drawn width
        (core/status_layout). Where the native bar lays the fields out only after it has
        processed the change, one more fit runs once events have been handled."""
        bar = self.status
        before = self._status_fitted
        self._status_fitted = fit_bar(
            self._status_widths,
            bar.GetClientSize().width,
            lambda: bar.GetFieldRect(0).width,
            bar.SetStatusWidths,
            self._status_fitted,
        )
        if follow_up and self._status_fitted != before and not self._status_refit_pending:
            self._status_refit_pending = True
            wx.CallAfter(self._refit_status_widths)

    def _refit_status_widths(self) -> None:
        self._status_refit_pending = False
        if self:  # the window may be gone
            self._fit_status_widths(follow_up=False)  # one follow-up, never a chain

    def _on_status_size(self, evt: wx.SizeEvent) -> None:
        evt.Skip()
        self._fit_status_widths()  # the requested widths are cached: only re-fit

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
        wx.CallAfter(self.after_layout_change)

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
        idx = self.notebook.GetSelection()
        page = self.notebook.GetPage(idx) if idx >= 0 else None
        return type(page).__name__ == "DocsPage"

    def open_docs(self, path: Path, *, text: str | None = None) -> None:
        """Help: the documentation viewer tab (rendered only, Back / Forward), reused.
        ``text``: Markdown shown in place of the file's content (What's new)."""
        from untitled3000.ui.docs_viewer import DocsPage

        for i in range(self.notebook.GetPageCount()):
            page = self.notebook.GetPage(i)
            if isinstance(page, DocsPage):
                self.notebook.SetSelection(i)
                page.navigate(path, text=text)
                return
        page = DocsPage(self.notebook, self)
        self.notebook.AddPage(page, "Documentation", select=True)
        page.navigate(path, text=text)

    def _on_view_scrolled(self, view: EditorView) -> None:
        page = view.page
        if page is not None and page.preview is not None:
            page.preview.sync_scroll()
        if view is self.minimap.editor:
            self.minimap.sync()

    # -- saving -------------------------------------------------------------------------------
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
        bid = view.buffer.id
        pending = self._save_runs.get(bid)
        if pending is not None:  # a save of this view is waiting for its participants
            if not sync:
                self.set_status_message(f"Still saving {view.buffer.display_name}…")
                return True
            pending.cancel()  # this save (closing …) takes over
            self._save_runs.pop(bid, None)
        path = view.buffer.path
        if save_as or path is None:
            chosen = self._ask_save_path(view)
            if chosen is None:
                return False
            path = chosen
        target = normalize_path(path)
        if view.buffer.conflict and target == view.buffer.path:
            answer = wx.MessageBox(
                f"{target.name} was changed on disk after you started editing.\n\n"
                "Overwrite the file on disk with your version?",
                "Untitled 3000",
                wx.YES_NO | wx.NO_DEFAULT | wx.ICON_WARNING,
                self,
            )
            if answer != wx.YES:
                return False
        self._apply_save_edits(view)
        counter = view.change_counter
        notes: list[str] = []

        def participants_done(text: str) -> None:
            if self._save_runs.get(bid) is run:
                del self._save_runs[bid]
            if not view:
                return
            skipped = run.skipped if run is not None else []
            notes.append(self._apply_participants(view, before, counter, text, skipped))
            if not sync:
                self._write_view(view, target, note=notes[0])

        syntax = view.buffer.syntax
        if syntax == "plain" and target != view.buffer.path:  # first save as .py …
            syntax = detect_syntax(target, self.app.settings.get("files.associations") or {})
        run = self.app.plugins.will_save(
            view,
            path=target,
            reason=reason,
            project_root=self.project_root,
            on_done=participants_done,
            closing=sync,
            syntax=syntax,
        )
        if run is None:  # no participant applies: the plain save, no extra work
            return self._write_view(view, target, sync=sync)
        before = view.get_text()  # the snapshot the participants work on
        if sync:
            self._run_participants_blocking(run, before)
            if not view:
                return False
            return self._write_view(view, target, sync=True, note=notes[0] if notes else "")
        self._save_runs[bid] = run
        run.start(before)
        if not run.done:
            self.set_status_message(f"Saving {target.name}…", timeout=0)
        return True

    def _run_participants_blocking(self, run: SaveRun, text: str) -> None:
        """Run ``run`` to the end, at most its budget (and the close deadline): events are
        processed meanwhile (painting, the participants' results) but user input is not."""
        now = time.monotonic()
        if self._close_deadline is not None:
            run.budget_s = min(run.budget_s, max(0.0, self._close_deadline - now))
        deadline = now + run.budget_s + 0.2  # the run's own timers normally end it first
        run.start(text)
        if run.done:
            return
        self.set_status_message("Running save participants…", timeout=0)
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

    def _write_view(
        self, view: EditorView, target: Path, *, sync: bool = False, note: str = ""
    ) -> bool:
        """Write the view's current text to ``target`` (the second half of :meth:`save_view`)."""
        text = view.get_text()
        snapshot = view.change_counter
        fmt = view.buffer.fmt
        atomic = bool(self.app.settings.get("files.atomic_save", True))
        watcher = self.app.watcher
        old_path = view.buffer.path
        watcher.begin_write(target)  # our own write must not look like an external change

        def finished(st: Any) -> None:
            watcher.expect_write(target, st.st_mtime_ns, st.st_size)
            if not view:
                return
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
                new_syntax = detect_syntax(target, assoc)
                if new_syntax != old_syntax:
                    view.buffer.syntax = new_syntax
                    self.configure_view(view)
            self._update_tab(view)
            self._update_status()
            if note:
                self.set_status_message(
                    f"⚠ Saved {target.name} — {note} (Plugins: Show Log)", timeout=10
                )
            else:
                self.set_status_message(f"Saved {target.name}")
            self.app.bus.emit(BufferSaved(view.buffer.id, str(target)))
            self.lsp.saved(view)
            self.git.saved(view)
            self.debug.saved(view, old_path)
            self.app.on_file_saved(target)

        def failed(exc: BaseException) -> None:
            watcher.cancel_write(target)
            if isinstance(exc, UnicodeEncodeError):
                self.show_error(
                    f"Cannot save {target.name} as {fmt.encoding_label}: "
                    f"{exc.reason} (position {exc.start}). Change the encoding first."
                )
            else:
                self.show_error(f"Cannot save {target}: {exc}")

        if sync:
            try:
                st = write_text_file(target, text, fmt, atomic=atomic)
            except (OSError, UnicodeEncodeError) as e:
                failed(e)
                return False
            finished(st)
            return True

        async def write() -> Any:
            return await asyncio.get_running_loop().run_in_executor(
                None, functools.partial(write_text_file, target, text, fmt, atomic=atomic)
            )

        run_async(self.app.runtime, self.app.dispatcher, write(), on_done=finished, on_error=failed)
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
        return dialogs.ask_save_path(self, view.buffer.display_name, default_dir)

    def save_all(self) -> None:
        self.lazy.realize_dirty()  # hot-exit buffers not shown yet hold unsaved text too
        for v in self.views():
            needs_save = v.dirty or (v.buffer.is_untitled and v.GetLength() > 0)
            if needs_save and not self.save_view(v):
                break  # Save As cancelled

    # -- closing ------------------------------------------------------------------------------
    def close_view(self, view: EditorView) -> bool:
        if view.dirty and not self._confirm_discard([view]):
            return False
        idx = self.page_index(view)
        if view.buffer.path is not None:
            self.app.watcher.unwatch_file(view.buffer.path)
            self.closed_paths.append(view.buffer.path)
            del self.closed_paths[:-50]
        self.app.bus.emit(BufferClosed(view.buffer.id, str(view.buffer.path or "")))
        self.symbols.forget(view)
        self.lsp.detach(view)
        self.git.detach(view)
        self.debug.detach(view)
        if idx >= 0:
            self.notebook.DeletePage(idx)
        self._update_status()
        return True

    def close_all(self) -> bool:
        self.lazy.realize_dirty()
        dirty = [v for v in self.views() if v.dirty]
        if dirty and not self._confirm_discard(dirty):
            return False
        for v in self.views():
            v.SetSavePoint()  # already confirmed
            self.close_view(v)
        for ph in self.lazy.placeholders():
            self.lazy.close(ph)
        return True

    def reopen_closed(self) -> None:
        while self.closed_paths:
            p = self.closed_paths.pop()
            if p.exists():
                self.open_file(p)
                return

    def _confirm_discard(self, views: list[EditorView], *, verb: str = "Save changes to") -> bool:
        """Ask Save / Don't save / Cancel once for all ``views``. True = proceed (all saved,
        or the user chose not to save); a cancelled Save As stops at that file."""
        from untitled3000.ui import dialogs

        answer = dialogs.ask_save_changes(self, [v.buffer.display_name for v in views], verb=verb)
        if answer == "cancel":
            return False
        if answer == "save":
            # one deadline for the save participants of all these files
            budget = self.app.plugins.save_limits().close_budget_s
            self._close_deadline = time.monotonic() + budget
            try:
                return all(self.save_view(v, sync=True, reason="close") for v in views)
            finally:
                self._close_deadline = None
        return True

    def _on_page_close(self, page: wx.Window) -> None:
        """Close button or middle click on a tab: closed after the mouse event (the dirty check may
        ask; the tab's bar may go away with its last tab)."""
        wx.CallAfter(self._close_tab_page, page)

    def _close_tab_page(self, page: wx.Window) -> None:
        if not page or self.notebook.GetPageIndex(page) < 0:
            return
        page = self.lazy.realize_if_dirty(page)
        if isinstance(page, EditorPage):
            self.close_view(page.view)
        elif isinstance(page, TabPlaceholder):  # a restored tab never shown: nothing to save
            self.lazy.close(page)
        else:  # documentation viewer: nothing to save
            idx = self.notebook.GetPageIndex(page)
            if idx >= 0:
                self.notebook.DeletePage(idx)

    def _on_tab_menu(self, index: int) -> None:
        """Right-click on a tab: the tab commands, acting on the clicked tab."""
        from untitled3000.ui import tab_ops

        if index >= 0:
            tab_ops.show_tab_menu(self, index)

    def _on_close(self, evt: wx.CloseEvent) -> None:
        warnings = self.ext.close_warnings()  # e.g. live terminal processes (workspace hooks)
        if warnings and evt.CanVeto():
            from untitled3000.ui import dialogs

            text = "\n".join(warnings) + "\n\nClose the window anyway?"
            if not dialogs.confirm(self, text, action="Close"):
                evt.Veto()
                return
        hot_exit = bool(self.app.settings.get("session.hot_exit", True))
        if hot_exit:
            # hot exit: unsaved tabs survive in the session, no prompt
            if not self.workspace.save_sync() and evt.CanVeto():
                evt.Veto()
                return
        else:
            self.lazy.realize_dirty()
            dirty = [v for v in self.views() if v.dirty]
            if dirty and evt.CanVeto() and not self._confirm_discard(dirty):
                evt.Veto()
                return
            self.workspace.save_sync()  # remember tabs/carets even without hot exit
        self.layout_keeper.save_now()
        self.layout_keeper.stop()
        self.app.remember_window(self)
        self.workspace.start_autosave(0)
        self._closing = True
        for run in self._save_runs.values():  # async saves still waiting for participants:
            run.cancel()  # hot exit keeps their text in the session (no hot exit: saved above)
        self._save_runs.clear()
        if self._status_timer is not None and self._status_timer.IsRunning():
            self._status_timer.Stop()
        for s in self._subs:
            s.dispose()
        self.opener.unwatch_all()
        if self in self.app.windows:
            self.app.windows.remove(self)
        if self.palette:
            self.palette.Destroy()
        self.minimap.detach()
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
        idx = self.page_index(view)
        if idx < 0:
            return
        b = view.buffer
        title = b.display_name + (DIRTY_MARK if view.dirty else "")
        if getattr(view, "is_preview", False):
            title = f"· {title} ·"  # preview tab marker
        if b.deleted_on_disk:
            title += " (deleted)"
        elif b.conflict:
            title += " (changed on disk)"
        if self.notebook.GetPageText(idx) != title:  # SetPageText re-lays out the tab bar
            self.notebook.SetPageText(idx, title)
        tip = str(view.buffer.path) if view.buffer.path else view.buffer.display_name
        if self.notebook.GetPageToolTip(idx) != tip:
            self.notebook.SetPageToolTip(idx, tip)
        if view is self.active_view():
            self._update_title(view)

    def _update_title(self, view: EditorView | None) -> None:
        if view is None:
            self.SetTitle("Untitled 3000")
            return
        where = str(view.buffer.path) if view.buffer.path else view.buffer.display_name
        self.SetTitle(f"{where}{DIRTY_MARK if view.dirty else ''} — Untitled 3000")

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
            page = view.page
            if page is not None and page.preview is not None:
                page.preview.text_changed()
            self.git.caret_moved(view)
        self.lsp.caret_moved(view)

    def _on_page_changed(self) -> None:
        """The current tab changed (ui/tabs.py ``on_page_changed``)."""
        if self._closing or self._bulk:
            return
        self.lazy.page_changed()  # a restored tab shown for the first time: build it
        view = self.active_view()
        self._update_title(view)
        self._update_status()
        self.app.watcher.set_active(view.buffer.path if view else None)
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
        """Click on encoding / EOL / syntax fields opens the matching picker."""
        evt.Skip()
        pos = evt.GetPosition()
        action = getattr(self, "_status_action", None)
        if (
            action is not None
            and self.status.GetFieldRect(SB_MESSAGE).Contains(pos)
            and self.status.GetStatusText(SB_MESSAGE) == action[0]
        ):
            self.set_status_message("")
            wx.CallAfter(action[1])
            return
        if self.status.GetFieldRect(SB_GIT).Contains(pos):
            if self._review_text:
                self._git_field_menu(pos)
            elif self.status.GetStatusText(SB_GIT):
                wx.CallAfter(self.run_command, "git.checkout_branch", None, "menu")
            return
        if self.status.GetFieldRect(SB_LSP).Contains(pos):
            menu = wx.Menu()
            for label, cmd in self.lsp.status_menu():
                item = menu.Append(wx.ID_ANY, label)
                menu.Bind(wx.EVT_MENU, lambda e, c=cmd: self.run_command(c, None, "menu"), item)
            self.status.PopupMenu(menu, pos)
            menu.Destroy()
            return
        if self.ext.status.click(pos):  # the subsystems' fields (board, debug session …)
            return
        for field in (SB_ENCODING, SB_EOL, SB_SYNTAX, SB_INDENT):
            # wxPython returns a Rect here (not the C++ (bool, rect) pair)
            if self.status.GetFieldRect(field).Contains(pos):
                break
        else:
            return
        if self.active_view() is None:
            return
        if field == SB_ENCODING:
            menu = wx.Menu()
            for label, cmd in (
                ("Reopen with Encoding…", "file.reopen_with_encoding"),
                ("Save with Encoding…", "file.save_with_encoding"),
            ):
                item = menu.Append(wx.ID_ANY, label)
                menu.Bind(wx.EVT_MENU, lambda e, c=cmd: self.run_command(c, None, "menu"), item)
            self.status.PopupMenu(menu, pos)
            menu.Destroy()
        elif field == SB_EOL:
            wx.CallAfter(self.run_command, "file.set_line_endings", None, "menu")
        elif field == SB_SYNTAX:
            wx.CallAfter(self.run_command, "view.set_syntax", None, "menu")
        elif field == SB_INDENT:
            wx.CallAfter(self.run_command, "view.set_indentation", None, "menu")

    def _git_field_menu(self, pos: wx.Point) -> None:
        """Branch + pull / merge request field: what to do."""
        menu = wx.Menu()
        ref = self._review_text.split(" ", 1)[0]
        entries: list[tuple[str, Callable[[], object]]] = [
            (f"Show {ref} in the Code Review Pane", lambda: self.forge.show_pane(current=True)),
            (f"Open {ref} in the Browser", lambda: self.run_command("forge.open_in_browser")),
        ]
        if self._git_text:
            entries.append(("Switch Branch…", lambda: self.run_command("git.checkout_branch")))
        for label, fn in entries:
            item = menu.Append(wx.ID_ANY, label)
            menu.Bind(wx.EVT_MENU, lambda e, f=fn: wx.CallAfter(f), item)
        self.status.PopupMenu(menu, pos)
        menu.Destroy()

    def reload_view(
        self, view: EditorView, *, encoding: str | None = None, confirm: bool = True
    ) -> None:
        """Re-read the file from disk (optionally with a forced encoding), keeping the caret
        line/column and scroll position."""
        path = view.buffer.path
        if path is None:
            return
        if confirm and view.dirty:
            answer = wx.MessageBox(
                f"Discard unsaved changes in {path.name} and reload?",
                "Untitled 3000",
                wx.YES_NO | wx.ICON_WARNING,
                self,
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

        async def read() -> LoadedText:
            return await asyncio.get_running_loop().run_in_executor(None, reader)

        def done(loaded: LoadedText) -> None:
            if not view:
                return
            # Map every caret/anchor and the scroll position through a line diff so they stay
            # on the "same" lines even when lines were inserted/removed above them.
            old_lines = view.GetText().split("\n")
            sels = [(_line_col(view, a), _line_col(view, c)) for a, c in view.selections()]
            top_doc = view.DocLineFromVisible(view.GetFirstVisibleLine())
            view.load(loaded)
            lmap = LineMap(old_lines, loaded.text.split("\n"))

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
            self.configure_view(view)
            self._update_tab(view)
            self._update_status()
            self.set_status_message(f"Reloaded {path.name} ({loaded.fmt.encoding_label})")

        def failed(exc: BaseException) -> None:
            self.show_error(f"Cannot reload {path}: {exc}")

        run_async(self.app.runtime, self.app.dispatcher, read(), on_done=done, on_error=failed)

    # -- external changes (file watcher) -----------------------------------------------------
    def _page_of(self, view: EditorView) -> EditorPage:
        page = view.page or view.GetParent()
        assert isinstance(page, EditorPage)
        return page

    def handle_disk_event(self, ev: WatchEvent) -> None:
        """A watched file changed on disk: silent reload, conflict bar, or 'deleted' mark.

        Also applies to tabs of parked (warm) workspaces, so no change is missed while
        another project is shown."""
        target = normalize_path(ev.path)
        view = next((v for v in self.all_views() if v.buffer.path == target), None)
        if view is None:
            return
        b = view.buffer
        if isinstance(ev, Deleted):
            if not b.deleted_on_disk:
                b.deleted_on_disk = True
                self._update_tab(view)
                self.set_status_message(
                    f"{ev.path.name} was deleted on disk (text kept; saving recreates it)",
                    timeout=10,
                )
            return
        action = decide(view.dirty, b.disk_mtime_ns, b.disk_size, ev)
        if action == ReloadAction.NONE:
            if b.deleted_on_disk:
                b.deleted_on_disk = False
                self._update_tab(view)
            return
        if action == ReloadAction.RELOAD:
            # keep the buffer's encoding (it may have been chosen with Reopen with Encoding)
            self.reload_view(view, encoding=b.fmt.encoding, confirm=False)
            return
        # CONFLICT: unsaved edits + the file changed → let the user decide, never overwrite
        b.conflict = True
        b.disk_mtime_ns, b.disk_size = ev.mtime_ns, ev.size  # don't re-prompt for this state
        page = self._page_of(view)
        bar = page.conflict_bar
        bar.on_reload = lambda: self.reload_view(view, encoding=b.fmt.encoding, confirm=False)
        bar.on_keep = lambda: self._keep_mine(view)
        bar.on_diff = lambda: self.show_disk_diff(view)
        page.show_conflict(f"{ev.path.name} changed on disk, and you have unsaved changes.")
        self._update_tab(view)

    def _keep_mine(self, view: EditorView) -> None:
        view.buffer.conflict = False  # saving now overwrites the disk version on purpose
        self._page_of(view).hide_conflict()
        self._update_tab(view)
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
            on_error=lambda e: self.show_error(f"Cannot read {path}: {e}"),
        )

    def _update_status(self) -> None:
        if self._closing or self.IsBeingDeleted():
            return  # AUI fires page-changed while tearing down; the status bar is gone
        view = self.active_view()
        if view is None:
            for i in range(1, len(STATUS_FIELDS)):  # the subsystems' fields are not per tab
                self.status.SetStatusText("", i)
            return
        pos = view.GetCurrentPos()
        line = view.LineFromPosition(pos) + 1
        col = view.GetColumn(pos) + 1
        n = view.GetSelections()
        if n > 1:
            sel = f"{n} selections"
        else:
            a, c = view.GetSelectionNAnchor(0), view.GetSelectionNCaret(0)
            if a == c:
                sel = ""
            else:
                chars = view.CountCharacters(min(a, c), max(a, c))
                lines = abs(view.LineFromPosition(c) - view.LineFromPosition(a)) + 1
                sel = f"{chars} chars" if lines == 1 else f"{lines} lines, {chars} chars"
        b = view.buffer
        indent = (
            f"Tab Size: {view.GetTabWidth()}"
            if view.GetUseTabs()
            else f"Spaces: {view.GetIndent()}"
        )
        values = {
            SB_POSITION: f"Line {line}, Column {col}",
            SB_SELECTION: sel,
            SB_INDENT: indent,
            SB_ENCODING: b.fmt.encoding_label,
            SB_EOL: b.fmt.eol_name,
            SB_SYNTAX: _syntax_name(b.syntax) + (" (large file)" if view.is_large() else ""),
        }
        for field, text in values.items():
            if self.status.GetStatusText(field) != text:
                self.status.SetStatusText(text, field)

    def set_status_action(
        self,
        message: str,
        action: Callable[[], object],
        timeout: float = 60.0,
        *,
        polite: bool = False,
    ) -> None:
        """A status message that runs ``action`` when clicked (while it is shown), e.g.
        "2 plugins have updates — click to update". ``polite``: a background notice that
        waits until a message shown less than :data:`POLITE_WAIT_S` ago has had its time,
        instead of replacing it (e.g. the settings notice must not hide "fix its syntax
        error first")."""
        if polite and self._status_fresh():
            self._defer_polite(message, action, timeout, tries=10)
            return
        self.set_status_message(message, timeout=timeout)
        self._status_action = (message, action)

    def _status_fresh(self) -> bool:
        return bool(self.status.GetStatusText(SB_MESSAGE)) and (
            time.monotonic() - self._status_set_at < POLITE_WAIT_S
        )

    def _defer_polite(
        self, message: str, action: Callable[[], object], timeout: float, tries: int
    ) -> None:
        def again() -> None:
            if not self:
                return
            if self._status_fresh() and tries > 1:
                self._defer_polite(message, action, timeout, tries - 1)
                return
            self.set_status_message(message, timeout=timeout)
            self._status_action = (message, action)

        wx.CallLater(int(POLITE_WAIT_S * 1000), again)

    def set_status_message(self, message: str, timeout: float = 4.0) -> None:
        if self._closing or not self:
            # a late answer (a review submitted, a request finished) after the window began
            # closing: its status bar may already be gone (GTK crashed on it)
            return
        self._status_action = None
        self._status_set_at = time.monotonic()
        self.status.SetStatusText(message, SB_MESSAGE)
        if self._status_timer is not None and self._status_timer.IsRunning():
            self._status_timer.Stop()
        if message and timeout:
            self._status_timer = wx.CallLater(int(timeout * 1000), self._clear_status, message)

    def _clear_status(self, message: str) -> None:
        if self and self.status.GetStatusText(SB_MESSAGE) == message:
            self.status.SetStatusText("", SB_MESSAGE)

    def show_error(self, message: str) -> None:
        log.error(message)
        if self:
            self.set_status_message(f"⚠ {message}", timeout=10)
            wx.Bell()

    # == theme / settings ======================================================================
    def _style_notebook(self, nb: EditorTabs) -> None:
        nb.apply_theme(self.app.theme)

    def apply_chrome_theme(self) -> None:
        t = self.app.theme
        for nb in (self.notebook, *self.workspace_notebooks()):
            self._style_notebook(nb)
        bg = colour(t.color("chrome_background", t.color("background")))
        for w in (self, self.center, self.files_pane, self.minimap):
            w.SetBackgroundColour(bg)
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
        for page in self.pages():
            page.configure(self.app.settings, self.app.theme)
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
        if not evt.GetActive():
            self.resolver.reset()
            self.lsp.hide_popups()
            self.debug.hide_popups()
        elif not self._closing:
            # coming back from another app: re-check all open files right away (safety net for
            # both watcher backends — e.g. edits made in WSL while we were in the background)
            self.app.watcher.poll_all_now()
            self.git.activated(True)  # e.g. a commit made in a terminal
            self.forge.activated(True)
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
        wx.CallAfter(self.frame.open_files, [Path(f) for f in filenames])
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


def _line_col(view: EditorView, pos: int) -> tuple[int, int]:
    line = view.LineFromPosition(pos)
    return line, pos - view.PositionFromLine(line)


def _is_excluded(name: str, patterns: list[str]) -> bool:
    import fnmatch

    if name in DEFAULT_IGNORED:
        return True
    return any(fnmatch.fnmatch(name, pat.rstrip("/\\")) for pat in patterns)


def _syntax_name(syntax_id: str) -> str:
    from untitled3000.core.syntax import get_syntax

    return get_syntax(syntax_id).name
