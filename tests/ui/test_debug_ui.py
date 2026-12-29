"""GUI tests of the debugger UI (ui/debug/): gutter breakpoints, persistence, launch.json,
keys, and real debug sessions (debugpy; marker ``dap_integration``) + the fake adapter.

Each debugpy session starts in ≈ 1 s; the program runs with the editor's interpreter
(``.untitled/project.json`` ``"python"``) so the result does not depend on PATH.
"""

from __future__ import annotations

import ctypes
import importlib.util
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

import pytest
import wx
import wx.stc as stc

from tests.ui.conftest import new_window, pump, wait_project
from untitled3000.core.keymap import KeyResolver
from untitled3000.ui.debug import dialogs, gutter
from untitled3000.ui.debug.model import PANES
from untitled3000.ui.editor.styling import MARGIN_DEBUG

HAS_DEBUGPY = importlib.util.find_spec("debugpy") is not None
TIMEOUT = 30.0

GREET = """\
def greet(n):
    greeting = "Zażółć gęślą jaźń"
    total = n * 2
    return total


x = greet(21)
print("wynik", x)
"""


# ------------------------------------------------------------------------------- helpers
def _project(
    frame: Any, tmp_path: Path, files: dict[str, str], name: str = "proj", *, switch: bool = False
) -> Path:
    root = tmp_path / name
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(text.encode("utf-8"))
    cfg = root / ".untitled" / "project.json"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(json.dumps({"python": sys.executable}), encoding="utf-8")
    if switch:  # keeps the project shown so far (warm), as the UI does
        frame.workspace.switch(root)
    else:
        frame.workspace.load(root)
    wait_project(frame)
    return frame.project_root


def _open(frame: Any, path: Path) -> Any:
    frame.open_file(path)
    assert pump(lambda: frame.find_view(path) is not None)
    return frame.find_view(path)


def _margin_click(view: Any, line: int, *, right: bool = False, margin: int = MARGIN_DEBUG) -> None:
    kind = stc.wxEVT_STC_MARGIN_RIGHT_CLICK if right else stc.wxEVT_STC_MARGINCLICK
    evt = stc.StyledTextEvent(kind, view.GetId())
    evt.SetEventObject(view)
    evt.SetMargin(margin)
    evt.SetPosition(view.PositionFromLine(line))
    view.GetEventHandler().ProcessEvent(evt)


def _texts(tree: wx.TreeCtrl, item: wx.TreeItemId | None = None) -> list[str]:
    item = item if item is not None else tree.GetRootItem()
    out: list[str] = []
    child, cookie = tree.GetFirstChild(item)
    while child.IsOk():
        out.append(tree.GetItemText(child))
        out += _texts(tree, child)
        child, cookie = tree.GetNextChild(item, cookie)
    return out


def _lines(frame: Any) -> list[int]:
    return [b.line for b in frame.debug.store.all()]


def _process_alive(pid: int) -> bool:
    if sys.platform != "win32":
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        try:  # a zombie (exited, not reaped yet) is not alive
            return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z"
        except OSError, IndexError:
            return True
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return False
    try:
        code = ctypes.c_ulong()
        kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
        return code.value == 259  # STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


def _start(frame: Any, name: str = "Python: Current File") -> Any:
    dbg = frame.debug
    assert frame.run_command("debug.start", {"name": name})
    return dbg


# ------------------------------------------------------------------------ no debug session
def test_margin_click_and_f9_toggle_breakpoints_that_follow_edits(u3k, tmp_path: Path) -> None:
    root = _project(u3k, tmp_path, {"a.py": "a = 1\nb = 2\nc = 3\nd = 4\n", "notes.txt": "x\n"})
    view = _open(u3k, root / "a.py")
    assert view.GetMarginWidth(MARGIN_DEBUG) > 0  # Python file: the breakpoint margin
    _margin_click(view, 1)
    assert _lines(u3k) == [1]
    assert gutter.markers_on(view, 1) == {gutter.ENABLED}
    _margin_click(view, 1, margin=1)  # the line numbers: not a toggle
    assert _lines(u3k) == [1]
    view.GotoLine(3)
    assert u3k.run_command("debug.toggle_breakpoint")
    assert _lines(u3k) == [1, 3]

    view.InsertText(0, "# top\n")  # a line above both
    assert _lines(u3k) == [2, 4]
    pump(lambda: gutter.markers_on(view, 4) == {gutter.ENABLED}, timeout=1)
    assert gutter.markers_on(view, 2) == {gutter.ENABLED}
    view.Undo()
    assert _lines(u3k) == [1, 3]
    view.GotoPos(view.PositionFromLine(3))
    view.AddText("\n")  # Enter at the start of the breakpoint's line pushes it down
    assert _lines(u3k) == [1, 4]

    _margin_click(view, 1)  # click again: removed
    assert _lines(u3k) == [4]
    assert gutter.markers_on(view, 1) == set()

    txt = _open(u3k, root / "notes.txt")
    assert txt.GetMarginWidth(MARGIN_DEBUG) == 0  # no margin without breakpoints (not Python)
    assert u3k.run_command("debug.toggle_breakpoint")
    assert txt.GetMarginWidth(MARGIN_DEBUG) > 0
    assert u3k.run_command("debug.remove_all_breakpoints")
    assert _lines(u3k) == []
    assert txt.GetMarginWidth(MARGIN_DEBUG) == 0


def test_breakpoint_dialog_kinds_and_menu(u3k, tmp_path: Path, monkeypatch) -> None:
    root = _project(u3k, tmp_path, {"a.py": "for i in range(3):\n    print(i)\n"})
    view = _open(u3k, root / "a.py")
    answers = [
        dialogs.BreakpointEdit(condition="i == 2"),
        dialogs.BreakpointEdit(log_message="i={i}"),
    ]
    asked: list[str] = []

    def fake_edit(parent, location, current, *, focus="condition"):
        asked.append(f"{location} {focus}")
        return answers.pop(0)

    monkeypatch.setattr(dialogs, "edit_breakpoint", fake_edit)
    view.GotoLine(0)
    assert u3k.run_command("debug.edit_breakpoint")
    view.GotoLine(1)
    assert u3k.run_command("debug.add_logpoint")
    assert asked == ["a.py:1 condition", "a.py:2 log_message"]
    bps = u3k.debug.store.all()
    assert [(b.line, b.kind) for b in bps] == [(0, "conditional"), (1, "logpoint")]
    assert gutter.markers_on(view, 0) == {gutter.CONDITIONAL}
    assert gutter.markers_on(view, 1) == {gutter.LOGPOINT}
    assert u3k.run_command("debug.toggle_breakpoint_enabled")  # caret on line 1
    assert gutter.markers_on(view, 1) == {gutter.DISABLED}
    pane = u3k.debug.panes.breakpoints
    u3k.run_command("view.toggle_debug_breakpoints")
    assert pane.built and pane.list.GetItemCount() == 2
    assert pane.list.GetItemText(0) == "a.py:1"
    assert not pane.list.IsItemChecked(1)
    pane.list.CheckItem(1, True)  # the check box enables it again
    assert pump(lambda: u3k.debug.store.all()[1].enabled, timeout=1)


def test_breakpoints_and_watches_survive_a_restart(u3k, tmp_path: Path) -> None:
    root = _project(u3k, tmp_path, {"a.py": "x = 1\ny = 2\nz = 3\n"})
    view = _open(u3k, root / "a.py")
    _margin_click(view, 2)
    u3k.debug.store.update(u3k.debug.store.all()[0].id, condition="y > 1")
    u3k.debug.add_watch("x + y")
    app = u3k.app
    assert u3k.Close()
    pump(lambda: False, timeout=0.1)

    w2 = new_window(app)
    w2.workspace.load(app.state.last_active_project)
    wait_project(w2)
    assert pump(lambda: len(w2.views()) == 1)
    v2 = w2.views()[0]
    assert [(b.line, b.condition) for b in w2.debug.store.all()] == [(2, "y > 1")]
    assert w2.debug.watches.to_json() == ["x + y"]
    assert pump(lambda: gutter.markers_on(v2, 2) == {gutter.CONDITIONAL}, timeout=2)


def test_breakpoints_follow_renames_and_deletes_in_the_file_tree(u3k, tmp_path: Path) -> None:
    """Review: only open tabs carried their breakpoints along (BreakpointStore.remove_path
    had no caller)."""
    root = _project(u3k, tmp_path, {"pkg/a.py": GREET, "other.py": GREET})
    view = _open(u3k, root / "other.py")
    _margin_click(view, 1)
    u3k.debug.store.add(str(root / "pkg" / "a.py"), 2)  # a file without a tab
    u3k.debug.files_renamed(root / "pkg", root / "lib")
    assert {Path(b.path).relative_to(root) for b in u3k.debug.store.all()} == {
        Path("other.py"),
        Path("lib") / "a.py",
    }
    u3k.debug.files_deleted(root / "lib")
    assert [Path(b.path).name for b in u3k.debug.store.all()] == ["other.py"]


def test_keys_f11_is_full_screen_without_a_session(u3k) -> None:
    r = KeyResolver(u3k.app.keymap)

    def cmd(key: str, **ctx: Any) -> str | None:
        res = r.feed(key, {"editor_focus": True, **ctx})
        return res.binding.command if res.binding is not None else None

    assert cmd("f11") == "view.toggle_fullscreen"
    assert cmd("f11", debug_active=True) == "debug.step_into"
    assert cmd("shift+f11", debug_active=True) == "debug.step_out"
    assert cmd("f10") is None  # the menu bar keeps F10
    assert cmd("f10", debug_active=True) == "debug.step_over"
    assert cmd("f5") == "debug.start"
    assert cmd("f5", sidebar_focus=True, editor_focus=False) == "sidebar.refresh_selected"
    assert cmd("shift+f5") is None
    assert cmd("shift+f5", debug_active=True) == "debug.stop"
    assert cmd("f9") == "debug.toggle_breakpoint"
    assert cmd("f6", debug_running=True, debug_can_pause=True) == "debug.pause"
    # a debugger that cannot pause: F6 explains instead
    assert cmd("f6", debug_running=True, debug_can_pause=False) == "debug.pause_unavailable"
    keys = u3k.context_keys()
    assert keys["debug_active"] is False and keys["debug_stopped"] is False


def test_launch_json_errors_are_shown_with_their_place(u3k, tmp_path: Path, monkeypatch) -> None:
    broken = '{\n  "configurations": [\n    {"name": "Broken", "request": "launch"}\n  ]\n}\n'
    root = _project(u3k, tmp_path, {".untitled/launch.json": broken})
    shown: list[list[str]] = []

    def fake_errors(parent, path, problems):
        shown.append(list(problems))
        return 0

    monkeypatch.setattr(dialogs, "launch_errors", fake_errors)
    assert u3k.run_command("debug.start")
    assert pump(lambda: bool(shown))
    assert shown[0][0].startswith("line 3, col ")
    launch = root / ".untitled" / "launch.json"
    assert pump(lambda: u3k.find_view(launch) is not None)
    view = u3k.find_view(launch)
    assert pump(lambda: view.LineFromPosition(view.GetCurrentPos()) == 2, timeout=1)
    assert not u3k.debug.alive


def test_config_picker_and_creating_launch_json(u3k, tmp_path: Path) -> None:
    root = _project(u3k, tmp_path, {"app.py": "print(1)\n"})
    launch = root / ".untitled" / "launch.json"
    u3k.debug.state.last_config = "pytest: All Tests"
    assert u3k.run_command("debug.select_config")
    assert pump(lambda: u3k.palette is not None and u3k.palette.IsShown())
    texts = [it.text for it in u3k.palette.items]
    assert texts[0] == "pytest: All Tests"  # the one used last on top
    assert "Python: Current File" in texts and texts[-1] == "Create launch.json…"
    u3k.palette.input.SetValue("Create launch")
    pump(lambda: False, timeout=0.1)
    u3k.palette._accept()
    assert pump(lambda: u3k.find_view(launch) is not None)
    assert '"Python: Current File"' in launch.read_text(encoding="utf-8")
    assert not u3k.debug.alive


# ---------------------------------------------------------------------- fake adapter (fast)
def _fake_config(tmp_path: Path, **cfg: Any) -> Any:
    from untitled3000.core.launch import LaunchConfig
    from untitled3000.services.dap.adapters import register_adapter

    helpers = Path(__file__).resolve().parents[1] / "services" / "dap" / "dap_helpers.py"
    spec = importlib.util.spec_from_file_location("u3k_dap_helpers", helpers)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    register_adapter(mod.FakeAdapter())
    path = tmp_path / "fake.json"
    path.write_text(json.dumps(cfg), encoding="utf-8")
    return LaunchConfig(
        "Fake", type="fake", program=str(tmp_path / "prog.py"), extra={"fake_config": str(path)}
    )


def test_fake_session_panes_paging_and_set_value(u3k, tmp_path: Path) -> None:
    root = _project(u3k, tmp_path, {"prog.py": "".join(f"line{i}\n" for i in range(20))})
    view = _open(u3k, root / "prog.py")
    _margin_click(view, 4)
    dbg = u3k.debug
    dbg.state.hidden_panes.add("debug_watch")  # closed while debugging last time
    dbg._launch(_fake_config(tmp_path, log=str(tmp_path / "fake.jsonl")), None)
    assert pump(lambda: dbg.stopped, timeout=TIMEOUT)
    for name in PANES:
        assert u3k.panes.is_shown(name) == (name != "debug_watch"), name
    variables = dbg.panes.variables
    assert pump(lambda: "big = [0, 1, …]" in _texts(variables.vt.tree), timeout=5)
    tree = variables.vt.tree
    big = next(it for it in _iter(tree) if tree.GetItemText(it) == "big = [0, 1, …]")
    tree.Expand(big)
    assert pump(lambda: "[200…249]" in _texts(tree, big), timeout=5)  # 250 items → 3 chunks
    chunk = next(it for it in _iter(tree, big) if tree.GetItemText(it) == "[100…199]")
    tree.Expand(chunk)
    assert pump(lambda: "[150] = 150" in _texts(tree, chunk), timeout=5)
    stack = dbg.panes.stack
    assert pump(lambda: any(t.startswith("Load more frames") for t in _texts(stack.tree)))
    a = next(it for it in _iter(tree) if tree.GetItemText(it) == "a = 1")
    node = variables.vt.node(a)
    dbg.set_variable(node.parent_ref, "a", "41")
    assert pump(lambda: "a = 41" in _texts(variables.vt.tree), timeout=5)
    assert pump(lambda: "big = [0, 1, …]" in _texts(variables.vt.tree), timeout=5)
    # the expanded "big" node is expanded again after the refresh
    assert pump(lambda: "[200…249]" in _texts(variables.vt.tree), timeout=5)
    assert "stopped" in u3k.status.GetStatusText(u3k.ext.status.index("debug"))

    # run to cursor: a temporary breakpoint, gone at the next stop
    view.GotoLine(9)
    assert u3k.run_command("debug.run_to_cursor")
    assert pump(lambda: dbg.stopped and dbg.exec_mark == ("fake.py", 9), timeout=TIMEOUT)
    assert _lines(u3k) == [4]

    # a line inserted above the breakpoint while debugging: it moves and is sent again
    log = tmp_path / "fake.jsonl"
    view.InsertText(0, "line-new\n")
    assert _lines(u3k) == [5]

    def sent_lines() -> list[list[int]]:
        out = []
        for raw in log.read_text(encoding="utf-8").splitlines():
            msg = json.loads(raw)
            if msg.get("command") == "setBreakpoints":
                out.append([b["line"] for b in msg["arguments"]["breakpoints"]])
        return out

    assert pump(lambda: sent_lines()[-1] == [6], timeout=5)  # DAP lines are 1-based
    assert pump(lambda: gutter.markers_on(view, 5) == {gutter.ENABLED}, timeout=2)

    sid = dbg.sid
    assert u3k.run_command("debug.restart")
    assert pump(lambda: dbg.sid != sid and dbg.stopped, timeout=TIMEOUT)
    # a restart keeps the panes (they used to be hidden by the old session's end)
    assert u3k.panes.is_shown("debug_stack") and u3k.panes.is_shown("debug_console")
    stack_dock = u3k.panes.pane("debug_stack").dock_direction
    assert u3k.run_command("debug.stop")
    assert pump(lambda: dbg.sstate == "terminated", timeout=TIMEOUT)
    # the session is over: the panes go away and come back in the same place
    assert not u3k.panes.is_shown("debug_console")
    assert not u3k.panes.is_shown("debug_stack")
    dbg._open_panes()
    assert u3k.panes.is_shown("debug_stack")
    assert u3k.panes.pane("debug_stack").dock_direction == stack_dock
    assert "ended" in u3k.status.GetStatusText(u3k.ext.status.index("debug"))
    assert dbg.store.all()[0].verified is False  # session state cleared


def _pack_type(name: str, *, can_pause: bool) -> Any:
    """Register a pack debugger of type ``name`` (only its manifest entry matters here)."""
    from untitled3000.core.language_packs import DebuggerContribution, ToolCommand, ToolPaths
    from untitled3000.core.pack_tools import PACK_DEBUGGERS, PackDebugger

    spec = DebuggerContribution(name, "Fake", ToolCommand({"*": ("x",)}), can_pause=can_pause)
    return PACK_DEBUGGERS.register(name, PackDebugger("p", ToolPaths("n", "p", "d"), spec), "p")


@pytest.mark.parametrize("can_pause", [True, False])
def test_pause_is_greyed_out_for_a_debugger_that_cannot_pause(
    u3k, tmp_path: Path, can_pause: bool
) -> None:
    root = _project(u3k, tmp_path, {"prog.py": "".join(f"line{i}\n" for i in range(20))})
    view = _open(u3k, root / "prog.py")
    _margin_click(view, 4)
    reg = None
    try:
        dbg = u3k.debug
        dbg._launch(_fake_config(tmp_path), None)
        assert pump(lambda: dbg.stopped, timeout=TIMEOUT)
        # (registered after the start: a pack's type would be run by its own adapter)
        reg = _pack_type("fake", can_pause=can_pause)
        dbg.sstate = "running"  # the fake program never idles: show the running state
        u3k.debug.panes.stack.refresh()
        btn = dbg.panes.stack.buttons["pause"]
        assert btn.IsEnabled() is can_pause
        assert dbg.can_pause is can_pause
        assert ("cannot pause" in btn.GetToolTipText()) is (not can_pause)
        info = next(c for c in u3k.app.registry.all() if c.id == "debug.pause")
        assert info.is_enabled is not None
        assert info.is_enabled(u3k.command_context()) is can_pause  # menu / palette
        assert u3k.context_keys()["debug_can_pause"] is can_pause
        dbg.pause()
        if not can_pause:
            assert "cannot pause" in u3k.status.GetStatusText()
            u3k.set_status_message("")
            assert u3k.run_command("debug.pause_unavailable")  # what F6 runs then
            assert "cannot pause" in u3k.status.GetStatusText()
        dbg.sstate = "stopped"
        dbg.stop()
        assert pump(lambda: not dbg.alive, timeout=TIMEOUT)
        assert dbg.pauseable  # no live session: sconfig of the ended one does not count
    finally:
        if reg is not None:
            reg.dispose()


def test_pause_is_back_for_a_session_after_one_that_could_not_pause(u3k, tmp_path: Path) -> None:
    root = _project(u3k, tmp_path, {"prog.py": "".join(f"line{i}\n" for i in range(20))})
    view = _open(u3k, root / "prog.py")
    _margin_click(view, 4)
    dbg = u3k.debug
    for can_pause in (False, True):
        reg = None
        try:
            dbg._launch(_fake_config(tmp_path), None)
            assert pump(lambda: dbg.stopped, timeout=TIMEOUT)
            reg = _pack_type("fake", can_pause=can_pause)
            dbg.sstate = "running"
            dbg.panes.stack.refresh()
            assert dbg.can_pause is can_pause
            assert dbg.panes.stack.buttons["pause"].IsEnabled() is can_pause
            dbg.sstate = "stopped"
            dbg.stop()
            assert pump(lambda: not dbg.alive, timeout=TIMEOUT)
        finally:
            if reg is not None:
                reg.dispose()


def test_session_keeps_its_project_when_another_is_shown(u3k, tmp_path: Path) -> None:
    """Review D-10: switching the shown project during a session neither clears the
    session's breakpoints nor lets its run-to-cursor breakpoint remove the other project's
    breakpoint with the same id; the manager follows the shown project after the end."""
    prog = "".join(f"line{i}\n" for i in range(20))
    root_b = _project(u3k, tmp_path, {"prog.py": prog}, name="b")
    view_b = _open(u3k, root_b / "prog.py")
    _margin_click(view_b, 1)
    _margin_click(view_b, 2)  # ids 1 and 2 in B's store
    root_a = _project(u3k, tmp_path, {"prog.py": prog}, name="a", switch=True)
    view_a = _open(u3k, root_a / "prog.py")
    _margin_click(view_a, 4)  # id 1 in A's store
    dbg = u3k.debug
    log = tmp_path / "fake.jsonl"
    dbg._launch(_fake_config(tmp_path, log=str(log)), None)
    assert pump(lambda: dbg.stopped, timeout=TIMEOUT)
    store_a = dbg.store
    dbg.run_to_line(view_a, 9)  # a temporary breakpoint: id 2 in A's store
    u3k.workspace.switch(root_b)
    wait_project(u3k)
    assert u3k.project_root == root_b
    assert pump(lambda: dbg.stopped and dbg.exec_mark == ("fake.py", 9), timeout=TIMEOUT)
    assert [b.line for b in dbg.store.all()] == [1, 2]  # B's breakpoints untouched
    assert [b.line for b in store_a.all()] == [4]  # the temporary one left A's store
    assert dbg._sroot == root_a

    def cleared_a() -> bool:  # an empty list sent for A's file
        for raw in log.read_text(encoding="utf-8").splitlines():
            msg = json.loads(raw)
            if msg.get("command") == "setBreakpoints":
                args = msg["arguments"]
                if Path(args["source"]["path"]) == root_a / "prog.py" and not args["breakpoints"]:
                    return True
        return False

    assert not cleared_a()
    assert u3k.run_command("debug.stop")
    assert pump(lambda: dbg.sstate == "terminated", timeout=TIMEOUT)
    assert dbg._spd is None and dbg._sroot is None
    assert [b.line for b in dbg.store.all()] == [1, 2]


def _iter(tree: wx.TreeCtrl, item: wx.TreeItemId | None = None) -> list[wx.TreeItemId]:
    item = item if item is not None else tree.GetRootItem()
    out: list[wx.TreeItemId] = []
    child, cookie = tree.GetFirstChild(item)
    while child.IsOk():
        out.append(child)
        out += _iter(tree, child)
        child, cookie = tree.GetNextChild(item, cookie)
    return out


# ---------------------------------------------------------------------------- real debugpy
@pytest.mark.dap_integration
@pytest.mark.skipif(not HAS_DEBUGPY, reason="debugpy missing")
def test_debug_current_file_stop_inspect_step_continue(u3k, tmp_path: Path) -> None:
    root = _project(u3k, tmp_path, {"app.py": GREET})
    view = _open(u3k, root / "app.py")
    view.GotoLine(2)
    assert u3k.run_command("debug.toggle_breakpoint")
    dbg = _start(u3k)
    assert pump(lambda: dbg.stopped, timeout=TIMEOUT)
    assert pump(lambda: dbg.exec_mark is not None and dbg.exec_mark[1] == 2)
    # on a breakpoint: the smaller arrow (the circle stays visible) + the line background
    on_bp = {gutter.ENABLED, gutter.EXEC_ARROW_SMALL, gutter.EXEC_LINE}
    assert pump(lambda: gutter.markers_on(view, 2) == on_bp)  # verified: a filled circle
    for name in PANES:
        assert u3k.panes.is_shown(name), name
    assert "stopped (breakpoint)" in u3k.status.GetStatusText(u3k.ext.status.index("debug"))
    stack = dbg.panes.stack
    assert pump(lambda: any(t.startswith("greet") for t in _texts(stack.tree)))
    variables = dbg.panes.variables
    want = "greeting = 'Zażółć gęślą jaźń'"
    assert pump(lambda: want in _texts(variables.vt.tree), timeout=10)
    assert "n = 21" in _texts(variables.vt.tree)
    dbg.add_watch("n * 2")
    assert pump(lambda: "n * 2 = 42" in _texts(dbg.panes.watch.vt.tree), timeout=10)
    dbg.evaluate_console("greeting.upper()")
    assert pump(lambda: "'ZAŻÓŁĆ GĘŚLĄ JAŹŃ'" in dbg.panes.console.text(), timeout=10)
    found = dbg.expression_at(view, view.PositionFromLine(1) + 6)  # hover over "greeting"
    assert found == ("greeting", view.PositionFromLine(1) + 4)
    dbg._hover_start(view, view.PositionFromLine(1) + 6)  # the mouse rests there
    assert pump(lambda: dbg.hover_prefix(view) == "greeting = 'Zażółć gęślą jaźń'", timeout=10)
    dbg._hover_end(view)
    assert dbg.hover_prefix(view) == ""

    assert u3k.run_command("debug.step_over")
    # the stack trace (exec_mark) arrives a moment after the stop
    assert pump(
        lambda: dbg.stopped and dbg.exec_mark is not None and dbg.exec_mark[1] == 3,
        timeout=10,
    )
    assert pump(lambda: gutter.markers_on(view, 3) == {gutter.EXEC_ARROW, gutter.EXEC_LINE})
    assert gutter.markers_on(view, 2) == {gutter.ENABLED}
    assert pump(lambda: "total = 42" in _texts(variables.vt.tree), timeout=10)

    assert u3k.run_command("debug.start")  # F5 while paused = continue
    assert pump(lambda: dbg.sstate == "terminated", timeout=TIMEOUT)
    text = dbg.panes.console.text()
    assert "wynik 42" in text
    assert "ended with exit code 0" in text
    assert gutter.markers_on(view, 3) == set()
    assert gutter.markers_on(view, 2) == {gutter.ENABLED}
    assert dbg.state.last_config == "Python: Current File"
    assert not u3k.context_keys()["debug_active"]


@pytest.mark.lsp
@pytest.mark.dap_integration
@pytest.mark.skipif(not HAS_DEBUGPY, reason="debugpy missing")
def test_resting_the_mouse_on_a_name_shows_its_value(u3k, tmp_path: Path, monkeypatch) -> None:
    """The dwell event of a paused program's tab (with a language server on it too) shows
    ``name = value`` — the value first, the server's text below."""
    from untitled3000.ui.editor import tips

    root = _project(u3k, tmp_path, {"app.py": LOOP_SUM})
    view = _open(u3k, root / "app.py")
    assert pump(lambda: view.lsp_doc is not None, timeout=20.0)
    view.GotoLine(2)
    assert u3k.run_command("debug.toggle_breakpoint")
    dbg = _start(u3k)
    assert pump(lambda: dbg.stopped and dbg.exec_mark is not None and dbg.exec_mark[1] == 2)
    assert view.GetMouseDwellTime() != stc.STC_TIME_FOREVER  # dwell events are on
    # the language server lets go of the tab (a restart): the debugger still holds the dwell
    u3k.lsp.features.unbind_hover(view)
    assert view.holds_dwell("debug") and view.GetMouseDwellTime() != stc.STC_TIME_FOREVER
    shown: list[str] = []
    real_show = tips.show

    def spy(ed: Any, pos: int, text: str, highlight: Any = None) -> None:
        shown.append(text)
        real_show(ed, pos, text, highlight)

    monkeypatch.setattr(tips, "show", spy)
    evt = stc.StyledTextEvent(stc.wxEVT_STC_DWELLSTART, view.GetId())
    evt.SetEventObject(view)
    evt.SetPosition(view.PositionFromLine(2) + 6)  # on "total"
    view.GetEventHandler().ProcessEvent(evt)
    assert pump(lambda: any(t.startswith("total = 0") for t in shown), timeout=10), shown
    assert view.CallTipActive()
    end = stc.StyledTextEvent(stc.wxEVT_STC_DWELLEND, view.GetId())
    end.SetEventObject(view)
    view.GetEventHandler().ProcessEvent(end)
    assert not view.CallTipActive()
    assert u3k.run_command("debug.stop")
    assert pump(lambda: dbg.sstate == "terminated", timeout=TIMEOUT)
    assert not view.holds_dwell("debug")  # the session ended: nobody holds the dwell
    assert view.GetMouseDwellTime() == stc.STC_TIME_FOREVER


def test_dwell_time_is_the_smallest_of_its_holders(u3k, tmp_path: Path) -> None:
    view = _open(u3k, _project(u3k, tmp_path, {"a.txt": "x"}) / "a.txt")
    forever = stc.STC_TIME_FOREVER
    assert view.GetMouseDwellTime() == forever
    view.acquire_dwell("lsp", 500)
    view.acquire_dwell("debug", 300)
    assert view.GetMouseDwellTime() == 300
    view.release_dwell("debug")
    assert view.GetMouseDwellTime() == 500
    view.release_dwell("debug")  # twice: harmless
    view.release_dwell("lsp")
    assert view.GetMouseDwellTime() == forever


LOOP_SUM = """\
total = 0
for i in range(5):
    total += i
    marker = i
print("suma", total)
"""


@pytest.mark.dap_integration
@pytest.mark.skipif(not HAS_DEBUGPY, reason="debugpy missing")
def test_conditional_breakpoint_and_logpoint(u3k, tmp_path: Path) -> None:
    root = _project(u3k, tmp_path, {"loop.py": LOOP_SUM})
    path = root / "loop.py"
    _open(u3k, path)
    store = u3k.debug.store
    store.add(str(path), 2, condition="i == 3")
    store.add(str(path), 3, log_message="i={i}")
    u3k.debug.repaint_path(str(path))
    dbg = _start(u3k)
    assert pump(lambda: dbg.stopped, timeout=TIMEOUT)
    dbg.evaluate_console("i")
    ok = pump(lambda: "> i\n3\n" in dbg.panes.console.text().replace("\r\n", "\n"), timeout=10)
    assert ok, repr(dbg.panes.console.text())
    assert u3k.run_command("debug.continue")
    assert pump(lambda: dbg.sstate == "terminated", timeout=TIMEOUT)
    text = dbg.panes.console.text().replace("\r\n", "\n")
    for i in range(5):
        assert f"i={i}\n" in text
    # logpoint messages come on their own channel: they may land inside print()'s chunks
    assert "suma 10" in re.sub(r"i=\d\n", "", text)


RAISE = 'def bad():\n    raise ValueError("zła wartość")\n\n\nbad()\n'
LOOP = "import time\nprint('start', flush=True)\nwhile True:\n    time.sleep(0.05)\n"


@pytest.mark.dap_integration
@pytest.mark.skipif(not HAS_DEBUGPY, reason="debugpy missing")
def test_uncaught_exception_stops_and_stop_ends_the_process(u3k, tmp_path: Path) -> None:
    root = _project(u3k, tmp_path, {"bad.py": RAISE, "loop.py": LOOP})
    view = _open(u3k, root / "bad.py")
    dbg = _start(u3k)
    assert pump(lambda: dbg.stopped and dbg.stop_reason == "exception", timeout=TIMEOUT)
    assert pump(lambda: "ValueError: zła wartość" in dbg.panes.console.text(), timeout=10)
    assert pump(lambda: dbg.exec_mark is not None and dbg.exec_mark[1] == 1)
    assert gutter.EXEC_ARROW in gutter.markers_on(view, 1)
    boxes = dbg.panes.breakpoints.filter_boxes
    assert pump(lambda: {"raised", "uncaught"} <= set(boxes), timeout=2)
    assert boxes["uncaught"].GetValue() and not boxes["raised"].GetValue()
    assert u3k.run_command("debug.stop")
    assert pump(lambda: dbg.sstate == "terminated", timeout=TIMEOUT)

    _open(u3k, root / "loop.py")
    dbg = _start(u3k)
    assert pump(lambda: dbg.running and "start" in dbg.panes.console.text(), timeout=TIMEOUT)
    assert pump(lambda: (info := dbg.manager.active_session()) and info.debuggee_pid, timeout=5)
    pid = dbg.manager.active_session().debuggee_pid
    assert pid and _process_alive(pid)
    assert u3k.run_command("debug.pause")
    assert pump(lambda: dbg.stopped and dbg.stop_reason == "pause", timeout=10)
    assert u3k.run_command("debug.stop")
    assert pump(lambda: dbg.sstate == "terminated", timeout=TIMEOUT)
    assert pump(lambda: not _process_alive(pid), timeout=10)

    dbg = _start(u3k)  # closing the window ends a running session too
    assert pump(lambda: (info := dbg.manager.active_session()) and info.debuggee_pid, timeout=30)
    pid2 = dbg.manager.active_session().debuggee_pid
    assert _process_alive(pid2)
    assert u3k.Close()
    assert pump(lambda: not _process_alive(pid2), timeout=10)


def test_breakpoint_row_menu_runs_named_commands(u3k, tmp_path: Path, monkeypatch) -> None:
    """The Breakpoints pane's row menu: every item is a command taking the breakpoint id."""
    root = _project(u3k, tmp_path, {"a.py": "x = 1\ny = 2\nz = 3\n", "b.py": "q = 1\n"})
    view = _open(u3k, root / "a.py")
    _margin_click(view, 1)
    other = _open(u3k, root / "b.py")
    _margin_click(other, 0)
    u3k.focus_view(view)
    pane = u3k.debug.panes.breakpoints
    u3k.run_command("view.toggle_debug_breakpoints")
    assert pane.built and pane.list.GetItemCount() == 2
    ran: list[tuple[str, dict[str, Any]]] = []
    real = u3k.run_command

    def spy(cid: str, args: Any = None, source: str = "api", **kw: Any) -> bool:
        ran.append((cid, dict(args or {})))
        return real(cid, args, source, **kw)

    monkeypatch.setattr(u3k, "run_command", spy)
    edits: list[Any] = []
    monkeypatch.setattr(
        u3k.debug, "edit_breakpoint_by_id", lambda bp_id, **kw: edits.append((bp_id, kw))
    )

    def click(index: int, label: str) -> None:
        shown: list[wx.Menu] = []

        def popup(self: Any, menu: wx.Menu, *a: Any) -> bool:
            shown.append(menu)
            labels = [i.GetItemLabelText() for i in menu.GetMenuItems()]
            assert label in labels
            item = menu.GetMenuItems()[labels.index(label)]
            menu.ProcessEvent(wx.CommandEvent(wx.wxEVT_MENU, item.GetId()))
            return True

        monkeypatch.setattr(type(pane.list), "PopupMenu", popup)
        evt = wx.ListEvent(wx.wxEVT_LIST_ITEM_RIGHT_CLICK, pane.list.GetId())
        evt.SetIndex(index)
        pane._on_menu(evt)
        assert shown
        pump(lambda: False, timeout=0.2)

    first, second = (b.id for b in u3k.debug.store.all())
    assert pane.list.GetItemText(1) == "b.py:1"
    click(0, "Disable")
    assert ran[-1] == (
        "debug.set_breakpoint_enabled_by_id",
        {"breakpoint_id": first, "enabled": False},
    )
    assert not u3k.debug.store.get(first).enabled
    click(0, "Enable")
    assert u3k.debug.store.get(first).enabled
    click(1, "Edit Breakpoint…")
    assert ran[-1][0] == "debug.edit_breakpoint_by_id" and edits[-1][0] == second
    u3k.focus_view(view)
    click(1, "Go to Line")
    assert ran[-1] == ("debug.go_to_breakpoint_by_id", {"breakpoint_id": second})
    assert pump(lambda: u3k.active_view() is other)
    click(0, "Remove")
    assert ran[-1] == ("debug.remove_breakpoint_by_id", {"breakpoint_id": first})
    assert [b.id for b in u3k.debug.store.all()] == [second]
