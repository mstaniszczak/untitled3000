"""Scenario GUI tests: widgets (menus, buttons, check boxes) run named commands with the
clicked target (the R8 command wiring): debugger panes, terminal menu, Device Files pane,
file tree, "changed on disk" bar. Real controls and the real command registry; dialogs are
answered by monkeypatching the dialog helpers, the board and the adapter are fakes."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import wx

from tests.ui.conftest import pump
from tests.ui.test_debug_ui import TIMEOUT, _fake_config, _iter, _margin_click, _open, _project
from untitled3000.ui.debug import dialogs as debug_dialogs
from untitled3000.ui.debug.panes import _variable_menu  # pyright: ignore[reportPrivateUsage]


def choose(menu: wx.Menu, label: str) -> None:
    """Click the menu item ``label`` (the menu's own handler runs)."""
    item = next(i for i in menu.GetMenuItems() if i.GetItemLabelText() == label)
    assert item.IsEnabled(), label
    menu.ProcessEvent(wx.CommandEvent(wx.wxEVT_MENU, item.GetId()))


def test_watch_child_set_value_changes_the_clicked_row_not_the_selected_one(
    u3k, tmp_path: Path, monkeypatch
) -> None:
    root = _project(u3k, tmp_path, {"prog.py": "".join(f"line{i}\n" for i in range(20))})
    view = _open(u3k, root / "prog.py")
    _margin_click(view, 4)
    dbg = u3k.debug
    log = tmp_path / "fake.jsonl"
    dbg._launch(_fake_config(tmp_path, log=str(log)), None)
    assert pump(lambda: dbg.stopped, timeout=TIMEOUT)
    dbg.panes.show("debug_watch")
    dbg.add_watch("big")
    watch = dbg.panes.watch
    tree = watch.vt.tree
    assert pump(lambda: any("big = [0, 1" in t for t in _texts(tree)), timeout=10)
    top = next(it for it in _iter(tree) if tree.GetItemText(it).startswith("big = "))
    tree.Expand(top)
    assert pump(lambda: any(tree.GetItemText(i).startswith("[0…") for i in _iter(tree, top)))
    chunk = next(i for i in _iter(tree, top) if tree.GetItemText(i).startswith("[0…"))
    tree.Expand(chunk)
    assert pump(lambda: any(tree.GetItemText(i) == "[5] = 5" for i in _iter(tree, chunk)))
    clicked = next(i for i in _iter(tree, chunk) if tree.GetItemText(i) == "[5] = 5")
    other = next(i for i in _iter(tree, chunk) if tree.GetItemText(i) == "[7] = 7")
    tree.SelectItem(other)  # the selection is another row than the one clicked
    asked: list[str] = []

    def answer(parent: Any, prompt: str, value: str = "", title: str = "") -> str:
        asked.append(prompt)
        return "99"

    monkeypatch.setattr(debug_dialogs, "ask_text", answer)
    menu = _variable_menu(dbg, watch.vt.node(clicked))
    assert menu is not None
    choose(menu, "Set Value…")
    assert asked == ["New value of [5]:"]

    def set_requests() -> list[dict[str, Any]]:
        msgs = [json.loads(x) for x in log.read_text(encoding="utf-8").splitlines()]
        return [m["arguments"] for m in msgs if m.get("command") == "setVariable"]

    assert pump(lambda: bool(set_requests()), timeout=5)
    assert set_requests()[-1] == {"variablesReference": 2000, "name": "[5]", "value": "99"}
    # no argument form (palette): the selected child of the focused pane
    asked.clear()
    assert pump(  # the refresh after the change rebuilt the tree; the expansion comes back
        lambda: any(tree.GetItemText(i) == "[7] = 7" for i in _iter(tree)), timeout=10
    )
    tree.SelectItem(next(i for i in _iter(tree) if tree.GetItemText(i) == "[7] = 7"))
    tree.SetFocus()
    assert u3k.run_command("debug.set_variable_value")
    assert asked == ["New value of [7]:"]


def test_exception_check_box_runs_the_command(u3k, tmp_path: Path) -> None:
    root = _project(u3k, tmp_path, {"prog.py": "".join(f"line{i}\n" for i in range(20))})
    view = _open(u3k, root / "prog.py")
    _margin_click(view, 4)
    dbg = u3k.debug
    dbg._launch(_fake_config(tmp_path), None)
    assert pump(lambda: dbg.stopped, timeout=TIMEOUT)
    pane = dbg.panes.breakpoints
    assert pump(lambda: "raised" in getattr(pane, "filter_boxes", {}), timeout=5)
    box = pane.filter_boxes["raised"]
    assert not box.GetValue()
    box.SetValue(True)
    evt = wx.CommandEvent(wx.wxEVT_CHECKBOX, box.GetId())
    evt.SetInt(1)
    evt.SetEventObject(box)
    box.GetEventHandler().ProcessEvent(evt)
    assert dbg.store.exception_filters["raised"] is True
    # the command also works from the palette form: no filter → a picker, a filter → a flip
    assert u3k.run_command("debug.set_exception_filter", {"filter": "raised"})
    assert dbg.store.exception_filters["raised"] is False
    assert pump(lambda: not pane.filter_boxes["raised"].GetValue(), timeout=2)


def _texts(tree: wx.TreeCtrl) -> list[str]:
    return [tree.GetItemText(i) for i in _iter(tree)]


# ------------------------------------------------------------------------------- terminal
class FakeClipboard:
    """Stands in for ``wx.TheClipboard`` (the user's clipboard stays alone)."""

    def __init__(self) -> None:
        self.text = ""

    def Open(self) -> bool:
        return True

    def Close(self) -> None:
        pass

    def SetData(self, data: Any) -> bool:
        self.text = data.GetText()
        return True

    def GetData(self, data: Any) -> bool:
        data.SetText(self.text)
        return True


def test_terminal_menu_select_all_copy_and_paste_run_the_commands(
    u3k, monkeypatch, tmp_path: Path
) -> None:
    import sys

    from tests.ui.test_terminal import _screen, _settings, started

    _settings(u3k)
    u3k.SetSize((1400, 900))
    term = u3k.ext.get("terminal")
    clip = FakeClipboard()
    monkeypatch.setattr(wx, "TheClipboard", clip)
    # hidden pane: the clipboard commands are not offered
    assert not u3k.panes.is_shown("terminal")
    assert u3k.run_command("terminal.toggle")
    t = term.current()
    started(t)
    term.page_input(t.id, "hello menu\r")
    assert pump(lambda: any("echo:hello menu" in ln for ln in _screen(term, t.id)), timeout=10)
    shown: list[list[tuple[str, Any]]] = []
    monkeypatch.setattr(term.pane, "popup", lambda entries, pos=None: shown.append(list(entries)))
    term.page_menu(t.id, True)  # a right click on a terminal with a selection
    menu = dict(shown[-1])
    assert list(menu)[:4] == ["Copy", "Paste", "Select All", "Clear"]
    menu["Select All"]()
    menu["Copy"]()
    assert pump(lambda: "echo:hello menu" in clip.text, timeout=10), clip.text
    # Paste: a single line from the clipboard reaches the program (Enter runs it)
    clip.text = "pasted-text"
    menu["Paste"]()
    pump(lambda: False, timeout=1)
    term.page_input(t.id, "\r")
    assert pump(lambda: "echo:pasted-text" in t.process.transcript, timeout=10), sys.platform
    # the pane hidden: the palette form of the clipboard commands is off
    u3k.panes.show("terminal", False)
    assert not u3k.run_command("terminal.paste")


# ----------------------------------------------------------------------------- device files
def click(button: wx.Window) -> None:
    button.GetEventHandler().ProcessEvent(wx.CommandEvent(wx.wxEVT_BUTTON, button.GetId()))


def test_device_files_buttons_and_menu_name_the_clicked_entry(u3k, monkeypatch) -> None:
    from tests.fake_micropython import FakeBoard
    from tests.ui.test_micropython_ui import connect
    from untitled3000.services.micropython import register_fake
    from untitled3000.ui.micropython import dialogs

    board = FakeBoard(files={"/boot.py": "", "/data.txt": "hello board\n", "/old.txt": "x"})
    port = "fake:r8files"
    board.test_port = port  # type: ignore[attr-defined]
    unregister = register_fake("r8files", board)
    try:
        board.fs.put("/lib/a.py", "A = 1\n")
        connect(u3k, board)
        u3k.run_command("micropython.toggle_device_files")
        pane = u3k.device_files_pane
        assert pump(lambda: "/" in pane.loaded, timeout=5)
        # the New Folder button asks the command, which asks for the name
        monkeypatch.setattr(dialogs, "ask_text", lambda parent, prompt, value="": "made")
        assert pane.select("/lib")
        click(pane.buttons["mkdir"])
        assert pump(lambda: "/lib/made" in board.fs.dirs, timeout=5)
        # a menu opened on /old.txt deletes that file even though /data.txt is selected
        assert pump(lambda: pane.select("/data.txt"), timeout=5)
        asked: list[str] = []
        monkeypatch.setattr(
            dialogs, "confirm", lambda parent, msg, action="": asked.append(msg) or True
        )
        entries = dict((e[0], e[1]) for e in pane.menu_entries() if e)
        assert "Delete…" in entries  # for the selected /data.txt
        assert pump(lambda: pane.select("/old.txt"), timeout=5)
        menu_entries = dict((e[0], e[1]) for e in pane.menu_entries() if e)
        assert pump(
            lambda: pane.select("/data.txt"), timeout=5
        )  # the selection moves before the click lands
        menu_entries["Delete…"]()
        assert pump(lambda: board.fs.get("/old.txt") is None, timeout=5)
        assert board.fs.get("/data.txt") == b"hello board\n"
        assert "/old.txt" in asked[0]
        # Refresh without a connection empties the pane instead of doing nothing
        assert u3k.run_command("micropython.disconnect")
        assert pump(lambda: u3k.micropython.state != "connected", timeout=10)
        pane.tree.AppendItem(pane.root, "stale")
        pane.label.SetLabel("stale")
        click(pane.buttons["refresh"])
        assert pane.label.GetLabel().startswith("Not connected")
        assert not pane._children(pane.root)
    finally:
        unregister()
        board.close()


# ------------------------------------------------------------------------------- file tree
def test_file_tree_copy_path_copies_the_clicked_item(u3k, tmp_path: Path, monkeypatch) -> None:
    from tests.ui.test_file_tree_ops import _project as open_project

    root = tmp_path / "proj"
    root.mkdir()
    (root / "a.txt").write_text("a")
    (root / "b.txt").write_text("b")
    sb = open_project(u3k, root)
    clip = FakeClipboard()
    monkeypatch.setattr(wx, "TheClipboard", clip)
    sb.tree.SelectItem(sb.item_of(root / "a.txt"))  # selected: a; the menu is opened on b
    entries = dict(e for e in sb.menu_entries(root / "b.txt", False) if e)
    assert entries["Copy Path"] == "sidebar.copy_path"
    sb.run_menu_action(entries["Copy Path"], root / "b.txt")
    assert clip.text == str(root / "b.txt")
    opened: list[Path] = []
    monkeypatch.setattr(sb, "on_open", opened.append)
    sb.run_menu_action(entries["Open"], root / "b.txt")
    assert opened == [root / "b.txt"]


# ------------------------------------------------------------------ changed-on-disk bar
def _bar_button(view: Any, label: str) -> wx.Button:
    return next(
        c
        for c in view.page.conflict_bar.GetChildren()
        if isinstance(c, wx.Button) and c.GetLabel() == label
    )


def _conflict(u3k: Any, tmp_path: Path, name: str) -> Any:
    p = tmp_path / name
    p.write_bytes(b"disk one\n")
    u3k.open_file(p)
    assert pump(lambda: u3k.find_view(p) is not None)
    view = u3k.find_view(p)
    view.AddText("mine ")
    p.write_bytes(b"disk two is longer\n")
    assert pump(lambda: view.buffer.conflict, timeout=10)
    assert pump(view.page.conflict_bar.IsShown, timeout=5)
    return view


def test_conflict_bar_keep_mine_and_reload_buttons_run_the_commands(u3k, tmp_path: Path) -> None:
    view = _conflict(u3k, tmp_path, "keep.txt")
    click(_bar_button(view, "Keep mine"))
    assert not view.buffer.conflict
    assert not view.page.conflict_bar.IsShown()
    assert view.GetText() == "mine disk one\n"
    view2 = _conflict(u3k, tmp_path, "reload.txt")
    click(_bar_button(view2, "Reload"))
    assert pump(lambda: view2.GetText() == "disk two is longer\n", timeout=5)
    assert not view2.buffer.conflict
    # the commands are off for a tab that shows no bar
    assert not u3k.run_command("file.keep_my_version")
