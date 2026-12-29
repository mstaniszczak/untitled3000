"""Debug panes (dockable AUI panes; controls are built the first time a pane is shown):

* **Variables** (``debug_variables``) — scopes of the selected frame → variables, loaded
  when expanded; big lists / dicts in chunks of 100; Set Value (when the adapter supports
  it), Copy Value, Copy as Expression, Add to Watch. Expanded nodes stay expanded across steps.
* **Watch** (``debug_watch``) — expressions evaluated in the selected frame on every stop.
* **Call Stack** (``debug_stack``) — the session's toolbar (continue / pause, step over / into
  / out, restart, stop) and the threads → frames; selecting a frame shows its source and makes
  it the context of variables, watches, the console and hover.
* **Breakpoints** (``debug_breakpoints``) — the adapter's exception filters (Raised / Uncaught
  / User Uncaught …, with conditions where supported) and every breakpoint of the project with
  an enable check box.
* **Debug Console** (``debug_console``, ``ui/debug/console.py``).

Default places: Variables / Watch / Call Stack on the right (outside the minimap), Console
and Breakpoints at the bottom; all hidden until a session starts (``debug.open_panes_on_start``).
"""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import wx

from untitled3000.core.launch import NO_PAUSE_REASON
from untitled3000.core.theme import Theme
from untitled3000.ui.command_calls import command_call
from untitled3000.ui.debug.model import (
    PAGE_SIZE,
    PANES,
    breakpoint_detail,
    breakpoint_location,
    chunks,
    frame_label,
    one_line,
    relative,
    variable_label,
)
from untitled3000.ui.deferred import post_alive
from untitled3000.ui.editor.styling import colour

if TYPE_CHECKING:
    from untitled3000.services.dap import Variable
    from untitled3000.ui.debug.bridge import DebugBridge
    from untitled3000.ui.debug.console import ConsolePane
    from untitled3000.ui.main_frame import MainFrame


def _colours(theme: Theme) -> tuple[wx.Colour, wx.Colour, wx.Colour]:
    """(chrome background, chrome foreground, content background)."""
    bg = colour(theme.color("chrome_background", theme.color("background")))
    fg = colour(theme.color("chrome_foreground", theme.color("foreground")))
    return bg, fg, colour(theme.color("background"))


def _copy(text: str) -> None:
    if wx.TheClipboard.Open():
        try:
            wx.TheClipboard.SetData(wx.TextDataObject(text))
        finally:
            wx.TheClipboard.Close()


class _Pane(wx.Panel):
    """Base: controls created on first show (startup budget), themed, refreshed."""

    def __init__(self, parent: wx.Window, bridge: DebugBridge) -> None:
        super().__init__(parent)
        self.bridge = bridge
        self.built = False
        self._theme: Theme | None = None

    def ensure_built(self) -> None:
        if self.built:
            return
        self.built = True
        self.Freeze()
        try:
            self.build()
            if self._theme is not None:
                self.theme_controls(self._theme)
        finally:
            self.Thaw()
        self.Layout()  # the pane already has its size: lay the new controls out now
        self.refresh()

    def build(self) -> None:
        raise NotImplementedError

    def refresh(self) -> None:
        raise NotImplementedError

    def apply_theme(self, theme: Theme) -> None:
        self._theme = theme
        if self.built:
            self.theme_controls(theme)

    def theme_controls(self, theme: Theme) -> None:
        bg, fg, content = _colours(theme)
        self.SetBackgroundColour(bg)
        for w in self.GetChildren():
            if isinstance(w, wx.TreeCtrl | wx.ListCtrl):
                w.SetBackgroundColour(content)
                w.SetForegroundColour(fg)
            elif isinstance(w, wx.StaticText | wx.CheckBox | wx.Panel):
                w.SetBackgroundColour(bg)
                w.SetForegroundColour(fg)
        self.Refresh()

    def tool_button(
        self, sizer: wx.Sizer, label: str, tip: str, fn: Callable[[], None]
    ) -> wx.Button:
        b = wx.Button(self, label=label, style=wx.BU_EXACTFIT)
        b.SetToolTip(tip)
        b.Bind(wx.EVT_BUTTON, lambda e: fn())
        sizer.Add(b, 0, wx.RIGHT, 2)
        return b


# == variables trees ==========================================================================
@dataclass(eq=False)
class _Node:
    kind: str  # "scope" | "var" | "chunk" | "watch" | "info"
    ref: int = 0
    name: str = ""
    path: tuple[str, ...] = ()
    var: Variable | None = None
    parent_ref: int = 0  # container of a variable (set_variable)
    start: int | None = None
    count: int | None = None
    indexed: int | None = None  # indexed children of a container (paging)
    loaded: bool = False
    expression: str = ""  # evaluate name / watch expression
    watch_id: int | None = None


class _VarTree:
    """A TreeCtrl of lazily loaded variables (Variables and Watch panes)."""

    def __init__(self, parent: wx.Window, bridge: DebugBridge) -> None:
        self.bridge = bridge
        self.tree = wx.TreeCtrl(
            parent,
            style=wx.TR_HIDE_ROOT
            | wx.TR_HAS_BUTTONS
            | wx.TR_LINES_AT_ROOT
            | wx.TR_FULL_ROW_HIGHLIGHT
            | wx.TR_NO_LINES
            | wx.TR_SINGLE
            | wx.BORDER_NONE,
        )
        self.root = self.tree.AddRoot("")
        self.expanded: set[tuple[str, ...]] = set()
        self.gen = 0
        self.tree.Bind(wx.EVT_TREE_ITEM_EXPANDING, self._on_expanding)
        self.tree.Bind(wx.EVT_TREE_ITEM_EXPANDED, self._on_expanded)
        self.tree.Bind(wx.EVT_TREE_ITEM_COLLAPSED, self._on_collapsed)

    def clear(self) -> None:
        self.gen += 1
        self.tree.DeleteChildren(self.root)

    def node(self, item: wx.TreeItemId) -> _Node | None:
        if not item.IsOk() or item == self.root:
            return None
        data = self.tree.GetItemData(item)
        return data if isinstance(data, _Node) else None

    def info(self, parent: wx.TreeItemId, text: str) -> wx.TreeItemId:
        it = self.tree.AppendItem(parent, text, data=_Node("info"))
        self.tree.SetItemTextColour(it, wx.Colour(128, 128, 128))
        return it

    def add(
        self, parent: wx.TreeItemId, label: str, node: _Node, expandable: bool
    ) -> wx.TreeItemId:
        it = self.tree.AppendItem(parent, label, data=node)
        if expandable:
            self.tree.AppendItem(it, "…", data=_Node("info"))  # placeholder → [+] button
        return it

    def add_variable(
        self, parent: wx.TreeItemId, var: Variable, parent_ref: int, path: tuple[str, ...]
    ) -> wx.TreeItemId:
        node = _Node(
            "var",
            var.variables_reference,
            var.name,
            (*path, var.name),
            var,
            parent_ref=parent_ref,
            indexed=var.indexed_variables,
            expression=var.evaluate_name or "",
        )
        return self.add(parent, variable_label(var.name, var.value), node, var.expandable)

    def _on_expanded(self, evt: wx.TreeEvent) -> None:
        node = self.node(evt.GetItem())
        if node is not None and node.path:
            self.expanded.add(node.path)

    def _on_collapsed(self, evt: wx.TreeEvent) -> None:
        node = self.node(evt.GetItem())
        if node is not None and node.path:
            self.expanded.discard(node.path)

    def _on_expanding(self, evt: wx.TreeEvent) -> None:
        item = evt.GetItem()
        node = self.node(item)
        if node is None or node.loaded or node.ref <= 0:
            return
        self.load(item, node)

    def load(self, item: wx.TreeItemId, node: _Node) -> None:
        node.loaded = True
        tree = self.tree
        gen = self.gen
        if node.kind != "chunk" and node.indexed is not None and node.indexed > PAGE_SIZE:
            tree.DeleteChildren(item)
            for start, count in chunks(node.indexed):
                child = _Node(
                    "chunk",
                    node.ref,
                    f"[{start}…{start + count - 1}]",
                    (*node.path, f"[{start}]"),
                    start=start,
                    count=count,
                    parent_ref=node.ref,
                )
                self.add(item, child.name, child, True)
            self._reexpand(item)
            return

        def ok(variables: list[Variable]) -> None:
            if gen != self.gen or not tree:
                return
            tree.DeleteChildren(item)
            if not variables:
                self.info(item, "(empty)")
            for v in variables:
                self.add_variable(item, v, node.ref, node.path)
            self._reexpand(item)

        def failed(msg: str) -> None:
            if gen != self.gen or not tree:
                return
            tree.DeleteChildren(item)
            self.info(item, msg)

        if node.kind == "chunk":
            self.bridge.variables(
                node.ref, ok, failed, start=node.start, count=node.count, indexed=True
            )
        else:
            self.bridge.variables(node.ref, ok, failed)

    def _reexpand(self, item: wx.TreeItemId) -> None:
        child, cookie = self.tree.GetFirstChild(item)
        while child.IsOk():
            n = self.node(child)
            if n is not None and n.path in self.expanded and self.tree.ItemHasChildren(child):
                self.tree.Expand(child)
            child, cookie = self.tree.GetNextChild(item, cookie)

    def selected(self) -> _Node | None:
        return self.node(self.tree.GetSelection())

    def selected_variable(self) -> _Node | None:
        node = self.selected()
        return node if node is not None and node.var is not None else None


def set_value_args(node: _Node) -> dict[str, Any]:
    """The target of ``debug.set_variable_value`` for the clicked variable row."""
    var = node.var
    return {
        "parent_ref": node.parent_ref,
        "name": var.name if var is not None else "",
        "value": var.value if var is not None else "",
    }


def _variable_menu(bridge: DebugBridge, node: _Node | None) -> wx.Menu | None:
    if node is None or node.var is None:
        return None
    var = node.var
    menu = wx.Menu()

    def add(label: str, fn: Callable[[], None], enabled: bool = True) -> None:
        item = menu.Append(wx.ID_ANY, label)
        item.Enable(enabled)
        menu.Bind(wx.EVT_MENU, lambda e: fn(), item)

    add(
        "Set Value…",
        command_call(bridge.frame, "debug.set_variable_value", set_value_args(node), "menu"),
        bridge.can_set_variable,
    )
    add("Copy Value", lambda: _copy(var.value))
    add("Copy as Expression", lambda: _copy(node.expression or var.name), bool(node.expression))
    add("Add to Watch", lambda: bridge.add_watch(node.expression or var.name))
    return menu


class VariablesPane(_Pane):
    def build(self) -> None:
        self.vt = _VarTree(self, self.bridge)
        tree = self.vt.tree
        tree.Bind(wx.EVT_TREE_ITEM_MENU, self._on_menu)
        tree.Bind(wx.EVT_TREE_ITEM_ACTIVATED, self._on_activated)
        s = wx.BoxSizer(wx.VERTICAL)
        s.Add(tree, 1, wx.EXPAND)
        self.SetSizer(s)

    def refresh(self) -> None:
        if not self.built:
            return
        vt = self.vt
        vt.clear()
        b = self.bridge
        if not b.alive:
            vt.info(vt.root, "No debug session")
            return
        if not b.stopped or b.current_frame is None:
            vt.info(vt.root, "Running…" if b.running else "Not paused")
            return
        gen = vt.gen

        def got(scopes: list[Any]) -> None:
            if gen != vt.gen or not self:
                return
            if not scopes:
                vt.info(vt.root, "No variables")
            first = True
            for sc in scopes:
                node = _Node(
                    "scope",
                    sc.variables_reference,
                    sc.name,
                    (sc.name,),
                    indexed=sc.indexed_variables,
                )
                it = vt.add(vt.root, sc.name, node, sc.variables_reference > 0)
                vt.tree.SetItemBold(it, True)
                auto = first and not sc.expensive
                if sc.variables_reference > 0 and (auto or node.path in vt.expanded):
                    vt.tree.Expand(it)
                first = False

        b.scopes(got)

    def _on_menu(self, evt: wx.TreeEvent) -> None:
        node = self.vt.node(evt.GetItem())
        menu = _variable_menu(self.bridge, node)
        if menu is not None:
            self.vt.tree.PopupMenu(menu)
            menu.Destroy()

    def selected_variable(self) -> _Node | None:
        return self.vt.selected_variable()

    def _on_activated(self, evt: wx.TreeEvent) -> None:
        node = self.vt.node(evt.GetItem())
        if node is not None and node.var is not None and not node.var.expandable:
            self.bridge.frame.run_command("debug.set_variable_value", set_value_args(node), "key")
        else:
            evt.Skip()


class WatchPane(_Pane):
    def build(self) -> None:
        bar = wx.BoxSizer(wx.HORIZONTAL)

        def run(command: str, args: dict[str, Any] | None = None) -> Callable[[], None]:
            return command_call(self.bridge.frame, command, args)

        self.tool_button(
            bar, "+", "Add a watch expression", run("debug.add_watch", {"expression": ""})
        )
        self.tool_button(bar, "-", "Remove the selected watch (Delete)", run("debug.remove_watch"))
        self.tool_button(bar, "Clear", "Remove every watch", run("debug.remove_all_watches"))
        self.vt = _VarTree(self, self.bridge)
        tree = self.vt.tree
        tree.Bind(wx.EVT_TREE_ITEM_ACTIVATED, self._on_activated)
        tree.Bind(wx.EVT_TREE_ITEM_MENU, self._on_menu)
        tree.Bind(wx.EVT_TREE_KEY_DOWN, self._on_key)
        s = wx.BoxSizer(wx.VERTICAL)
        s.Add(bar, 0, wx.EXPAND | wx.ALL, 2)
        s.Add(tree, 1, wx.EXPAND)
        self.SetSizer(s)

    def refresh(self) -> None:
        if not self.built:
            return
        vt = self.vt
        vt.clear()
        b = self.bridge
        items = b.watches.items()
        if not items:
            vt.info(vt.root, "No watches (+ adds one)")
            return
        for w in items:
            result = b.watch_results.get(w.id) if b.stopped else None
            ref = 0
            if result is None:
                label = w.expression if b.stopped else f"{w.expression}  (not paused)"
            elif isinstance(result, str):
                label = f"{w.expression}: {one_line(result)}"
            else:
                label = f"{w.expression} = {one_line(result.result)}"
                ref = result.variables_reference
            node = _Node(
                "watch",
                ref,
                w.expression,
                ("watch", str(w.id)),
                expression=w.expression,
                watch_id=w.id,
                indexed=result.indexed_variables
                if result is not None and not isinstance(result, str)
                else None,
            )
            it = vt.add(vt.root, label, node, ref > 0)
            if ref > 0 and node.path in vt.expanded:
                vt.tree.Expand(it)

    def _watch_node(self, item: wx.TreeItemId | None = None) -> _Node | None:
        node = self.vt.node(item if item is not None else self.vt.tree.GetSelection())
        return node if node is not None and node.watch_id is not None else None

    def selected_variable(self) -> _Node | None:
        """The selected variable row (a child of a watch's value); never a watch itself."""
        return self.vt.selected_variable()

    def selected_watch_id(self) -> int | None:
        node = self._watch_node()
        return node.watch_id if node is not None else None

    def edit(self, watch_id: int) -> None:
        from untitled3000.ui.debug import dialogs

        current = next((w.expression for w in self.bridge.watches.items() if w.id == watch_id), "")
        expr = dialogs.ask_text(self, "Watch expression:", current, title="Edit Watch")
        if expr is not None:
            self.bridge.edit_watch(watch_id, expr)

    def _on_activated(self, evt: wx.TreeEvent) -> None:
        node = self._watch_node(evt.GetItem())
        if node is not None:
            self.bridge.frame.run_command("debug.edit_watch", {"watch_id": node.watch_id}, "key")
        else:
            evt.Skip()

    def _on_key(self, evt: wx.TreeEvent) -> None:
        code = evt.GetKeyCode()
        wid = self.selected_watch_id()
        if code in (wx.WXK_DELETE, wx.WXK_BACK):
            if wid is not None:
                self.bridge.frame.run_command("debug.remove_watch", {"watch_id": wid}, "key")
        elif code == wx.WXK_F2:
            if wid is not None:
                self.bridge.frame.run_command("debug.edit_watch", {"watch_id": wid}, "key")
        else:
            evt.Skip()

    def _on_menu(self, evt: wx.TreeEvent) -> None:
        node = self.vt.node(evt.GetItem())
        if node is None:
            return
        if node.watch_id is None:
            menu = _variable_menu(self.bridge, node)
        else:
            menu = wx.Menu()
            wid = node.watch_id

            def run(command: str) -> Callable[[], None]:
                return command_call(self.bridge.frame, command, {"watch_id": wid}, "menu")

            for label, fn in (
                ("Edit Expression…", run("debug.edit_watch")),
                ("Remove", run("debug.remove_watch")),
                ("Copy Value", lambda: _copy(self.vt.tree.GetItemText(evt.GetItem()))),
            ):
                item = menu.Append(wx.ID_ANY, label)
                menu.Bind(wx.EVT_MENU, lambda e, f=fn: f(), item)
        if menu is not None:
            self.vt.tree.PopupMenu(menu)
            menu.Destroy()


# == call stack ===============================================================================
@dataclass(eq=False)
class _StackNode:
    kind: str  # "thread" | "frame" | "more" | "info"
    thread_id: int | None = None
    frame: Any = None  # StackFrame


class CallStackPane(_Pane):
    def build(self) -> None:
        bar = wx.BoxSizer(wx.HORIZONTAL)
        b = self.bridge
        km = b.app.keymap
        from untitled3000.core.keymap import format_keys

        def tip(text: str, cmd: str) -> str:
            keys = km.keys_for(cmd)
            return f"{text} ({format_keys(keys)})" if keys else text

        self._pause_tip = tip("Pause", "debug.pause")
        self._pause_tip_shown = self._pause_tip

        def run(command: str) -> Callable[[], None]:
            return command_call(b.frame, command)

        def pause() -> None:
            b.frame.run_command(
                "debug.pause" if b.can_pause else "debug.pause_unavailable", None, "button"
            )

        self.buttons = {
            "continue": self.tool_button(
                bar, "▶", tip("Continue", "debug.start"), run("debug.continue")
            ),
            "pause": self.tool_button(
                bar,
                "❚❚",
                self._pause_tip,
                pause,
            ),
            "over": self.tool_button(
                bar, "↷", tip("Step Over", "debug.step_over"), run("debug.step_over")
            ),
            "into": self.tool_button(
                bar, "↓", tip("Step Into", "debug.step_into"), run("debug.step_into")
            ),
            "out": self.tool_button(
                bar, "↑", tip("Step Out", "debug.step_out"), run("debug.step_out")
            ),
            "restart": self.tool_button(
                bar, "⟳", tip("Restart", "debug.restart"), run("debug.restart")
            ),
            "stop": self.tool_button(bar, "■", tip("Stop", "debug.stop"), run("debug.stop")),
        }
        self.start_button = self.tool_button(
            bar, "Start…", tip("Start Debugging", "debug.start"), run("debug.start")
        )
        self.state = wx.StaticText(self, label="")
        bar.Add(self.state, 1, wx.ALIGN_CENTER_VERTICAL | wx.LEFT, 6)
        self.tree = wx.TreeCtrl(
            self,
            style=wx.TR_HIDE_ROOT
            | wx.TR_HAS_BUTTONS
            | wx.TR_LINES_AT_ROOT
            | wx.TR_FULL_ROW_HIGHLIGHT
            | wx.TR_NO_LINES
            | wx.TR_SINGLE
            | wx.BORDER_NONE,
        )
        self.root = self.tree.AddRoot("")
        self._updating = False
        self.tree.Bind(wx.EVT_TREE_SEL_CHANGED, self._on_selected)
        self.tree.Bind(wx.EVT_TREE_ITEM_ACTIVATED, self._on_activated)
        self.tree.Bind(wx.EVT_TREE_ITEM_EXPANDING, self._on_expanding)
        s = wx.BoxSizer(wx.VERTICAL)
        s.Add(bar, 0, wx.EXPAND | wx.ALL, 2)
        s.Add(self.tree, 1, wx.EXPAND)
        self.SetSizer(s)

    def _node(self, item: wx.TreeItemId) -> _StackNode | None:
        if not self.tree or self.IsBeingDeleted() or not item.IsOk() or item == self.root:
            return None
        d = self.tree.GetItemData(item)
        return d if isinstance(d, _StackNode) else None

    def refresh(self) -> None:
        if not self.built:
            return
        b = self.bridge
        alive, stopped = b.alive, b.stopped
        for name, btn in self.buttons.items():
            btn.Show(alive and name != ("pause" if stopped else "continue"))
            enabled = {
                "continue": stopped,
                "pause": b.can_pause,
                "over": stopped,
                "into": stopped,
                "out": stopped,
            }.get(name, alive)
            btn.Enable(enabled)
        # a debugger that cannot pause says why on the (grey) button
        tip_now = self._pause_tip if b.pauseable else f"{self._pause_tip}: {NO_PAUSE_REASON}"
        if tip_now != self._pause_tip_shown:
            self._pause_tip_shown = tip_now
            self.buttons["pause"].SetToolTip(tip_now)
        self.start_button.Show(not alive)
        from untitled3000.ui.debug.model import status_text

        self.state.SetLabel(
            status_text(b.sname, b.sstate, b.stop_reason, b.exit_code) if b.sstate else ""
        )
        self.Layout()
        self._fill()

    def _fill(self) -> None:
        b = self.bridge
        tree = self.tree
        self._updating = True
        tree.Freeze()
        try:
            tree.DeleteChildren(self.root)
            if not b.alive:
                self._info("No debug session")
                return
            if not b.stopped:
                self._info("Running…" if b.running else "Starting…")
                return
            root_path = str(b.frame.project_root) if b.frame.project_root else None
            threads = b.threads or []
            stopped_tid = b.stopped_thread
            if len(threads) <= 1:
                tid = threads[0].id if threads else stopped_tid
                self._frames(self.root, tid if tid is not None else 0, root_path)
                return
            for t in threads:
                label = t.name + ("  (paused)" if t.id == stopped_tid else "")
                it = tree.AppendItem(self.root, label, data=_StackNode("thread", t.id))
                tree.SetItemBold(it, True)
                if t.id in b.frames:
                    self._frames(it, t.id, root_path)
                    tree.Expand(it)
                else:
                    tree.AppendItem(it, "…", data=_StackNode("info"))
        finally:
            tree.Thaw()
            self._updating = False

    def _info(self, text: str) -> None:
        it = self.tree.AppendItem(self.root, text, data=_StackNode("info"))
        self.tree.SetItemTextColour(it, wx.Colour(128, 128, 128))

    def _frames(self, parent: wx.TreeItemId, tid: int, root_path: str | None) -> None:
        b = self.bridge
        tree = self.tree
        frames = b.frames.get(tid)
        if frames is None and b.frames:
            frames = next(iter(b.frames.values()))
        frames = frames or []
        current = b.current_frame
        for f in frames:
            it = tree.AppendItem(
                parent,
                frame_label(f.name, f.path, f.line, root_path),
                data=_StackNode("frame", tid, f),
            )
            if f.path is None or f.presentation_hint == "subtle":
                tree.SetItemTextColour(it, wx.Colour(128, 128, 128))
            if current is not None and f.id == current.id:
                tree.SelectItem(it)
                tree.SetItemBold(it, True)
        total = b.frames_total.get(tid)
        if total is not None and total > len(frames):
            tree.AppendItem(
                parent, f"Load more frames ({total - len(frames)})…", data=_StackNode("more", tid)
            )

    def _on_selected(self, evt: wx.TreeEvent) -> None:
        if self._updating:
            return
        node = self._node(evt.GetItem())
        if node is None:
            return
        if node.kind == "frame" and node.frame is not None:
            post_alive(
                self.bridge.app.dispatcher,
                self,
                self.bridge.select_frame,
                node.frame,
                thread_id=node.thread_id,
            )
        elif node.kind == "more" and node.thread_id is not None:
            post_alive(
                self.bridge.app.dispatcher,
                self,
                self.bridge.load_frames,
                node.thread_id,
                more=True,
            )

    def _on_activated(self, evt: wx.TreeEvent) -> None:
        node = self._node(evt.GetItem())
        if node is not None and node.kind == "frame":
            self.bridge.select_frame(node.frame, thread_id=node.thread_id)
        else:
            evt.Skip()

    def _on_expanding(self, evt: wx.TreeEvent) -> None:
        node = self._node(evt.GetItem())
        if self._updating or node is None or node.kind != "thread" or node.thread_id is None:
            return
        if node.thread_id not in self.bridge.frames:
            self.bridge.load_frames(node.thread_id)


# == breakpoints ==============================================================================
class BreakpointsPane(_Pane):
    def build(self) -> None:
        bar = wx.BoxSizer(wx.HORIZONTAL)
        b = self.bridge

        def run(command: str) -> Callable[[], None]:
            return command_call(b.frame, command)

        self.tool_button(
            bar, "Enable All", "Enable every breakpoint", run("debug.enable_all_breakpoints")
        )
        self.tool_button(
            bar, "Disable All", "Disable every breakpoint", run("debug.disable_all_breakpoints")
        )
        self.tool_button(
            bar, "Remove All", "Remove every breakpoint", run("debug.remove_all_breakpoints")
        )
        self.filters_panel = wx.Panel(self)
        self.filters_sizer = wx.WrapSizer(wx.HORIZONTAL)
        self.filters_panel.SetSizer(self.filters_sizer)
        self.filter_boxes: dict[str, wx.CheckBox] = {}
        self.list = wx.ListCtrl(self, style=wx.LC_REPORT | wx.LC_SINGLE_SEL | wx.BORDER_NONE)
        self.list.EnableCheckBoxes(True)
        for i, (title, width) in enumerate(
            (("Breakpoint", 170), ("Folder", 200), ("Details", 260))
        ):
            self.list.InsertColumn(i, title, width=width)
        self.rows: list[int] = []  # breakpoint ids in list order
        self._updating = False
        self.list.Bind(wx.EVT_LIST_ITEM_CHECKED, lambda e: self._checked(e.GetIndex(), True))
        self.list.Bind(wx.EVT_LIST_ITEM_UNCHECKED, lambda e: self._checked(e.GetIndex(), False))
        self.list.Bind(wx.EVT_LIST_ITEM_ACTIVATED, lambda e: self.open_row(e.GetIndex()))
        self.list.Bind(wx.EVT_LIST_ITEM_RIGHT_CLICK, self._on_menu)
        self.list.Bind(wx.EVT_LIST_KEY_DOWN, self._on_key)
        s = wx.BoxSizer(wx.VERTICAL)
        s.Add(bar, 0, wx.EXPAND | wx.ALL, 2)
        s.Add(self.filters_panel, 0, wx.EXPAND | wx.LEFT | wx.RIGHT, 4)
        s.Add(self.list, 1, wx.EXPAND | wx.TOP, 2)
        self.SetSizer(s)

    def refresh(self) -> None:
        if not self.built:
            return
        self._fill_filters()
        b = self.bridge
        root = str(b.frame.project_root) if b.frame.project_root else None
        bps = b.store.all()
        self._updating = True
        self.list.Freeze()
        try:
            self.list.DeleteAllItems()
            self.rows = []
            for i, bp in enumerate(bps):
                self.list.InsertItem(i, breakpoint_location(bp))
                folder = relative(os.path.dirname(bp.path), root)
                self.list.SetItem(i, 1, "" if folder == "." else folder)
                self.list.SetItem(i, 2, breakpoint_detail(bp))
                self.list.CheckItem(i, bp.enabled)
                self.rows.append(bp.id)
        finally:
            self.list.Thaw()
            self._updating = False

    def _fill_filters(self) -> None:
        rows = self.bridge.exception_filter_rows()
        key = [(r[0], r[1], r[3]) for r in rows]
        if key != getattr(self, "_filter_key", None):
            self._filter_key = key
            self.filters_sizer.Clear(delete_windows=True)
            self.filter_boxes = {}
            if not rows:
                hint = wx.StaticText(
                    self.filters_panel, label="Exception breakpoints appear when a session starts"
                )
                hint.SetForegroundColour(wx.Colour(128, 128, 128))
                self.filters_sizer.Add(hint, 0, wx.ALL, 3)
            for fid, label, _on, supports, _cond in rows:
                cb = wx.CheckBox(self.filters_panel, label=label)
                cb.Bind(
                    wx.EVT_CHECKBOX,
                    lambda e, f=fid: self.bridge.frame.run_command(
                        "debug.set_exception_filter",
                        {"filter": f, "enabled": e.IsChecked()},
                        "button",
                    ),
                )
                self.filter_boxes[fid] = cb
                self.filters_sizer.Add(cb, 0, wx.ALL | wx.ALIGN_CENTER_VERTICAL, 3)
                if supports:
                    btn = wx.Button(self.filters_panel, label="…", style=wx.BU_EXACTFIT)
                    btn.SetToolTip(f"Condition for {label}")
                    btn.Bind(
                        wx.EVT_BUTTON,
                        lambda e, f=fid: self.bridge.frame.run_command(
                            "debug.set_exception_condition", {"filter": f}, "button"
                        ),
                    )
                    self.filters_sizer.Add(btn, 0, wx.RIGHT | wx.ALIGN_CENTER_VERTICAL, 6)
            if self._theme is not None:
                bg, fg, _ = _colours(self._theme)
                for w in self.filters_panel.GetChildren():
                    w.SetBackgroundColour(bg)
                    if not isinstance(w, wx.StaticText):
                        w.SetForegroundColour(fg)
            self.Layout()
        for fid, _label, on, _supports, cond in rows:
            cb = self.filter_boxes.get(fid)
            if cb is not None:
                cb.SetValue(on)
                cb.SetToolTip(f"Condition: {cond}" if cond else "")

    def _checked(self, index: int, on: bool) -> None:
        if self._updating or not 0 <= index < len(self.rows):
            return
        post_alive(self.bridge.app.dispatcher, self, self.bridge.set_enabled, self.rows[index], on)

    def open_row(self, index: int) -> None:
        if 0 <= index < len(self.rows):
            self.bridge.frame.run_command(
                "debug.go_to_breakpoint_by_id", {"breakpoint_id": self.rows[index]}, "pane"
            )

    def _selected(self) -> int | None:
        i = self.list.GetFirstSelected()
        return self.rows[i] if 0 <= i < len(self.rows) else None

    def _on_key(self, evt: wx.ListEvent) -> None:
        if evt.GetKeyCode() in (wx.WXK_DELETE, wx.WXK_BACK):
            bp_id = self._selected()
            if bp_id is not None:
                self.bridge.remove_breakpoint(bp_id)
        else:
            evt.Skip()

    def _on_menu(self, evt: wx.ListEvent) -> None:
        index = evt.GetIndex()
        if not 0 <= index < len(self.rows):
            return
        bp_id = self.rows[index]
        bp = self.bridge.store.get(bp_id)
        if bp is None:
            return
        menu = wx.Menu()
        b = self.bridge
        row = {"breakpoint_id": bp_id}
        for label, command, args in (
            ("Edit Breakpoint…", "debug.edit_breakpoint_by_id", row),
            (
                "Disable" if bp.enabled else "Enable",
                "debug.set_breakpoint_enabled_by_id",
                {**row, "enabled": not bp.enabled},
            ),
            ("Remove", "debug.remove_breakpoint_by_id", row),
            ("Go to Line", "debug.go_to_breakpoint_by_id", row),
        ):
            item = menu.Append(wx.ID_ANY, label)
            menu.Bind(
                wx.EVT_MENU,
                lambda e, c=command, a=args: post_alive(
                    b.app.dispatcher, self, lambda: b.frame.run_command(c, a, "context_menu")
                ),
                item,
            )
        self.list.PopupMenu(menu)
        menu.Destroy()


# == container ================================================================================
class DebugPanes:
    """The five debug panes of a window, registered with its PaneManager."""

    def __init__(self, frame: MainFrame, bridge: DebugBridge) -> None:
        from untitled3000.ui.debug.console import ConsolePane
        from untitled3000.ui.panes import PaneSpec

        self.frame = frame
        self.variables = VariablesPane(frame, bridge)
        self.watch = WatchPane(frame, bridge)
        self.stack = CallStackPane(frame, bridge)
        self.breakpoints = BreakpointsPane(frame, bridge)
        self.console: ConsolePane = ConsolePane(frame, bridge)
        specs = (
            (
                PaneSpec(
                    "debug_variables",
                    PANES["debug_variables"],
                    "right",
                    (300, 280),
                    visible=False,
                    layer=1,
                    position=0,
                ),
                self.variables,
            ),
            (
                PaneSpec(
                    "debug_watch",
                    PANES["debug_watch"],
                    "right",
                    (300, 160),
                    visible=False,
                    layer=1,
                    position=1,
                ),
                self.watch,
            ),
            (
                PaneSpec(
                    "debug_stack",
                    PANES["debug_stack"],
                    "right",
                    (300, 220),
                    visible=False,
                    layer=1,
                    position=2,
                ),
                self.stack,
            ),
            (
                PaneSpec(
                    "debug_console",
                    PANES["debug_console"],
                    "bottom",
                    (700, 200),
                    visible=False,
                    row=1,
                    position=0,
                ),
                self.console,
            ),
            (
                PaneSpec(
                    "debug_breakpoints",
                    PANES["debug_breakpoints"],
                    "bottom",
                    (380, 200),
                    visible=False,
                    row=1,
                    position=1,
                ),
                self.breakpoints,
            ),
        )
        for spec, window in specs:
            frame.panes.add(spec, window, update=False)
        frame.panes.update()
        self.by_name: dict[str, _Pane | ConsolePane] = {s.name: w for s, w in specs}

    def all(self) -> list[Any]:
        return list(self.by_name.values())

    def after_layout_change(self) -> None:
        for name, pane in self.by_name.items():
            if self.frame.panes.is_shown(name) and not pane.built:
                pane.ensure_built()

    def show(self, name: str, focus: bool = False) -> None:
        self.frame.panes.show(name, True)
        pane = self.by_name[name]
        pane.ensure_built()
        self.frame.debug.pane_toggled(name, True)
        if focus:
            pane.SetFocus()

    def refresh_all(self) -> None:
        for pane in self.by_name.values():
            if pane.built:
                pane.refresh()

    def refresh_inspection(self) -> None:
        for pane in (self.variables, self.watch):
            if pane.built:
                pane.refresh()

    def stack_changed(self) -> None:
        """The call stack changed: rebuilt once however many changes a stop brings (the
        frame, the threads, the selection) — they are folded into one refresh."""
        if self.stack.built:
            self.frame.app.dispatcher.post_latest(("debug-stack", id(self)), self._refresh_stack)

    def _refresh_stack(self) -> None:
        if self.stack.built and self.stack:
            self.stack.refresh()

    def watches_changed(self) -> None:
        if self.watch.built:
            self.watch.refresh()

    def breakpoints_changed(self) -> None:
        if self.breakpoints.built:
            self.breakpoints.refresh()

    def apply_theme(self, theme: Theme) -> None:
        for pane in self.by_name.values():
            pane.apply_theme(theme)
