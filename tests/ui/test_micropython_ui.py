"""GUI tests of the MicroPython UI against the fake board (``register_fake``): connect +
banner, REPL typing / Ctrl+C / key routing, run current file, clickable tracebacks, sync
with a ``sync_root`` subfolder, the Device Files pane (list / upload / download / delete /
edit on device), unplug → reconnect."""

from __future__ import annotations

import itertools
from collections.abc import Iterator
from pathlib import Path
from typing import Any, ClassVar

import pytest
import wx

from tests.fake_micropython import FakeBoard
from tests.ui.conftest import pump, wait_project
from untitled3000.services.micropython import register_fake

_names = itertools.count(1)


@pytest.fixture
def board() -> Iterator[FakeBoard]:
    b = FakeBoard(
        files={"/boot.py": "", "/data.txt": "hello board\n"}, reset_delay=0.2, mpy=6 | 3 << 8
    )
    b.test_port = f"fake:ui{next(_names)}"  # type: ignore[attr-defined]
    unregister = register_fake(b.test_port.split(":", 1)[1], b)  # type: ignore[attr-defined]
    yield b
    unregister()
    b.close()


def configure(frame: Any, board: FakeBoard, **extra: Any) -> None:
    from untitled3000.core.settings import parse_settings_object

    mp = {"port": board.test_port, "reconnect_auto_s": 0, **extra}  # type: ignore[attr-defined]
    frame.app.settings.set_layer("user", parse_settings_object({"micropython": mp}))


def connect(frame: Any, board: FakeBoard, **extra: Any) -> Any:
    configure(frame, board, **extra)
    assert frame.run_command("micropython.connect")
    br = frame.micropython
    assert pump(lambda: br.state == "connected" and not br.busy, timeout=10), br.state
    return br


def text(frame: Any) -> str:
    return frame.repl_pane.term.text()


def wait_text(frame: Any, needle: str, timeout: float = 5.0) -> None:
    assert pump(lambda: needle in text(frame), timeout=timeout), (
        f"{needle!r} not in {text(frame)!r}"
    )


def prompt(frame: Any) -> None:
    assert pump(lambda: frame.repl_pane.term.current_line() == ">>> ", timeout=5), text(frame)


def char_hook(frame: Any, code: int, *, ctrl: bool = False, shift: bool = False) -> wx.KeyEvent:
    evt = wx.KeyEvent(wx.wxEVT_CHAR_HOOK)
    evt.SetKeyCode(code)
    evt.SetControlDown(ctrl)
    evt.SetShiftDown(shift)
    frame._on_char_hook(evt)
    return evt


def write(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content.encode("utf-8"))
    return path


# ------------------------------------------------------------------------------ tests


def test_nothing_is_connected_before_first_use(u3k) -> None:
    assert u3k.micropython.session is None  # created (and the service imported) on first use
    assert u3k.status.GetStatusText(9) == "○ no board"
    assert not u3k.panes.is_shown("repl")


def test_ui_modules_do_not_import_the_service_or_pyserial() -> None:
    """Startup budget: the window imports the MicroPython UI, the service comes later."""
    import subprocess
    import sys

    code = (
        "import sys, untitled3000.ui.main_frame, untitled3000.ui.micropython.bridge, "
        "untitled3000.ui.micropython.repl, untitled3000.ui.micropython.files, "
        "untitled3000.ui.commands.micropython_cmds\n"
        "bad = [m for m in ('serial', 'pathspec', 'untitled3000.services.micropython') "
        "if m in sys.modules]\n"
        "print(bad)\n"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "[]", out.stdout + out.stderr


def test_connect_shows_banner_header_and_status(u3k, board: FakeBoard) -> None:
    br = connect(u3k, board)
    assert u3k.panes.is_shown("repl")  # micropython.open_repl_on_connect
    wait_text(u3k, "MicroPython v1.24.0")
    prompt(u3k)
    assert "Connected: MicroPython 1.24.0 — Raspberry Pi Pico" in u3k.repl_pane.label.GetLabel()
    assert board.test_port in u3k.repl_pane.label.GetLabel()  # type: ignore[attr-defined]
    assert pump(lambda: u3k.status.GetStatusText(9) == f"⚡ Pico · {board.test_port}")  # type: ignore[attr-defined]
    assert u3k.context_keys()["micropython_connected"]
    assert u3k.repl_pane.buttons["connect"].GetLabel() == "Disconnect"
    labels = [label for label, _ in br.status_menu()]
    assert labels[0] == "Disconnect" and "Hard Reset" in labels
    u3k.run_command("micropython.disconnect")
    assert pump(lambda: br.state == "disconnected")
    assert u3k.status.GetStatusText(9) == "○ no board"
    assert not board.connected


def test_typing_in_the_repl_evaluates_on_the_board(u3k, board: FakeBoard) -> None:
    connect(u3k, board)
    prompt(u3k)
    view = u3k.repl_pane.view
    view.type_text("1+1")
    wait_text(u3k, ">>> 1+1")
    view.handle_key("backspace")
    assert pump(lambda: u3k.repl_pane.term.current_line() == ">>> 1+")
    view.type_text("1")
    view.handle_key("enter")
    wait_text(u3k, "1+1\n2\n>>> ")
    # the view shows the model, caret at the terminal cursor
    assert pump(lambda: view.GetText() == text(u3k))
    assert view.GetCurrentPos() == view.GetLength()


def test_ctrl_c_interrupts_a_running_loop(u3k, board: FakeBoard) -> None:
    connect(u3k, board)
    prompt(u3k)
    view = u3k.repl_pane.view
    view.type_text("while True: pass")
    view.handle_key("enter")
    view.handle_key("enter")  # end of the compound statement
    assert pump(lambda: "... " in text(u3k), timeout=5)
    pump(lambda: False, timeout=0.2)  # let it spin
    view.handle_key("ctrl+c")  # nothing selected → interrupt
    wait_text(u3k, "KeyboardInterrupt")
    prompt(u3k)


def test_key_routing_keeps_repl_keys_and_global_shortcuts(
    u3k, board: FakeBoard, monkeypatch
) -> None:
    connect(u3k, board)
    view = u3k.repl_pane.view
    monkeypatch.setattr(wx.Window, "FindFocus", staticmethod(lambda: view))
    assert u3k.context_keys()["repl_focus"]
    assert not u3k.context_keys()["editor_focus"]
    # REPL keys are skipped by the frame hook (they reach the pane)
    for code, ctrl in (
        (ord("C"), True),
        (ord("D"), True),
        (wx.WXK_UP, False),
        (wx.WXK_TAB, False),
        (ord("A"), False),
        (wx.WXK_RETURN, False),
    ):
        assert char_hook(u3k, code, ctrl=ctrl).GetSkipped(), (code, ctrl)
    # global shortcuts still run their command (not skipped)
    before = u3k.notebook.GetPageCount()
    assert not char_hook(u3k, ord("N"), ctrl=True).GetSkipped()
    assert pump(lambda: u3k.notebook.GetPageCount() == before + 1)
    # a chord prefix is global; its second key completes the chord even if the REPL owns it
    monkeypatch.setattr(wx.Window, "FindFocus", staticmethod(lambda: view))
    assert not char_hook(u3k, ord("K"), ctrl=True).GetSkipped()
    assert not char_hook(u3k, ord("R"), ctrl=True).GetSkipped()  # ctrl+k, ctrl+r: toggle REPL
    assert pump(lambda: not u3k.panes.is_shown("repl"))


def test_paste_multiline_uses_paste_mode(u3k, board: FakeBoard) -> None:
    connect(u3k, board)
    prompt(u3k)
    u3k.repl_pane.view.paste("for i in range(3):\n    print('n', i)\n")
    wait_text(u3k, "n 2")
    prompt(u3k)


def test_run_current_file_streams_output(u3k, board: FakeBoard, tmp_path: Path) -> None:
    path = write(
        tmp_path / "proj" / "blink.py", "print('start')\nfor i in range(3):\n    print('tick', i)\n"
    )
    configure(u3k, board)
    u3k.open_file(path)
    assert pump(lambda: u3k.find_view(path) is not None)
    assert u3k.run_command("micropython.run_current_file")  # connects first
    wait_text(u3k, "tick 2", timeout=10)
    br = u3k.micropython
    assert pump(lambda: br.running is None, timeout=5)
    assert "run blink.py" in text(u3k)
    assert "/blink.py" not in board.fs.snapshot()  # run does not copy the file
    assert "finished" in u3k.status.GetStatusText(0)


def test_stop_interrupts_a_run(u3k, board: FakeBoard, tmp_path: Path) -> None:
    path = write(
        tmp_path / "loop.py", "import time\nprint('go')\nwhile True:\n    time.sleep(0.01)\n"
    )
    connect(u3k, board)
    u3k.open_file(path)
    assert pump(lambda: u3k.find_view(path) is not None)
    u3k.run_command("micropython.run_current_file")
    wait_text(u3k, "go")
    assert u3k.status.GetStatusText(9).startswith("▶ loop.py")
    u3k.run_command("micropython.stop")
    assert pump(lambda: u3k.micropython.running is None, timeout=5)
    assert "stopped" in u3k.status.GetStatusText(0)


def test_traceback_lines_open_the_local_file(u3k, board: FakeBoard, tmp_path: Path) -> None:
    root = tmp_path / "proj"
    util = "def f():\n    x = 1\n    raise ValueError('bad')\n"
    write(root / "util.py", util)
    board.fs.put("/util.py", util)  # as if synced
    main = write(root / "main.py", "import util\n\nutil.f()\n")
    configure(u3k, board)
    u3k.open_folder(root)
    wait_project(u3k)
    u3k.open_file(main)
    assert pump(lambda: u3k.find_view(main) is not None)
    u3k.run_command("micropython.run_current_file")
    wait_text(u3k, "ValueError: bad", timeout=10)
    assert pump(lambda: u3k.micropython.running is None)
    term = u3k.repl_pane.term
    rows = {i: line for i, line in enumerate(term.lines) if line.strip().startswith("File ")}
    stdin_row = next(i for i, line in rows.items() if "<stdin>" in line)
    util_row = next(i for i, line in rows.items() if "util.py" in line)
    # links are styled as hotspots
    view = u3k.repl_pane.view
    pos = view.PositionFromLine(util_row) + 4
    assert view.GetStyleAt(pos) == 3  # STYLE_LINK
    assert u3k.repl_pane.open_link(util_row)
    upath = root / "util.py"
    assert pump(lambda: (v := u3k.active_view()) is not None and v.buffer.path == upath, timeout=5)
    assert pump(lambda: u3k.active_view().GetCurrentLine() == 2)
    assert u3k.repl_pane.open_link(stdin_row)  # <stdin> = the file that was run
    assert pump(
        lambda: u3k.active_view().buffer.path == main and u3k.active_view().GetCurrentLine() == 2
    )
    assert not u3k.repl_pane.open_link(0)  # the banner is not a link


def test_sync_with_sync_root_subfolder(u3k, board: FakeBoard, tmp_path: Path, monkeypatch) -> None:
    from untitled3000.ui.micropython import dialogs

    root = tmp_path / "dust"
    write(root / "esp32" / "main.py", "import gates\n")
    write(root / "esp32" / "gates.py", "G = 1\n")
    write(root / "esp32" / "lib" / "x.py", "X = 2\n")
    write(root / "rpi" / "server.py", "print('not for the board')\n")
    write(root / ".untitled" / "project.json", '{"micropython": {"sync_root": "esp32"}}\n')
    connect(u3k, board)
    u3k.open_folder(root)
    wait_project(u3k)
    seen: list[Any] = []

    def review(parent: Any, plan: Any) -> set[str]:
        seen.append(plan)
        return {i.rel for i in plan.uploads if i.rel != "lib/x.py"}  # untick one

    monkeypatch.setattr(dialogs, "review_sync", review)
    u3k.run_command("micropython.sync")
    assert pump(lambda: board.fs.get("/gates.py") == b"G = 1\n", timeout=10)
    assert pump(lambda: board.fs.get("/main.py") == b"import gates\n")
    plan = seen[0]
    assert sorted(i.rel for i in plan.uploads) == ["gates.py", "lib/x.py", "main.py"]
    assert board.fs.get("/lib/x.py") is None  # unticked
    assert board.fs.get("/server.py") is None and board.fs.get("/rpi/server.py") is None
    assert pump(lambda: "Sync: 2 uploaded" in u3k.status.GetStatusText(0), timeout=5)
    # a second sync: only the unticked file is left
    seen.clear()
    u3k.run_command("micropython.sync")
    assert pump(lambda: bool(seen), timeout=10)
    assert [i.rel for i in seen[0].uploads] == ["lib/x.py"]


def test_upload_current_file_maps_to_the_board_path(u3k, board: FakeBoard, tmp_path: Path) -> None:
    root = tmp_path / "proj"
    path = write(root / "fw" / "lib" / "sensor.py", "S = 1\n")
    write(root / ".untitled" / "project.json", '{"micropython": {"sync_root": "fw"}}\n')
    connect(u3k, board)
    u3k.open_folder(root)
    wait_project(u3k)
    u3k.open_file(path)
    assert pump(lambda: u3k.find_view(path) is not None)
    view = u3k.find_view(path)
    view.AppendText("S = 2\n")  # unsaved text is uploaded too
    u3k.run_command("micropython.upload_current_file")
    assert pump(lambda: board.fs.get("/lib/sensor.py") == b"S = 1\nS = 2\n", timeout=10)


def test_device_files_pane_list_upload_download_delete(
    u3k, board: FakeBoard, tmp_path: Path, monkeypatch
) -> None:
    from untitled3000.ui.micropython import dialogs

    board.fs.put("/lib/a.py", "A = 1\n")
    connect(u3k, board)
    u3k.run_command("micropython.toggle_device_files")
    pane = u3k.device_files_pane
    assert pump(lambda: "/" in pane.loaded, timeout=5)
    names = [e.path for e in pane.loaded["/"]]
    assert names[0] == "/lib" and "/data.txt" in names  # folders first
    # expand a folder → listed lazily
    pane.tree.Expand(pane.item_for("/lib"))
    assert pump(lambda: "/lib" in pane.loaded)
    assert [e.path for e in pane.loaded["/lib"]] == ["/lib/a.py"]
    # upload into the selected folder
    local = write(tmp_path / "up.py", "U = 1\n")
    assert pane.select("/lib")
    monkeypatch.setattr(dialogs, "choose_files", lambda parent, d: [local])
    pane.upload_dialog()
    assert pump(lambda: board.fs.get("/lib/up.py") == b"U = 1\n", timeout=5)
    assert pump(lambda: any(e.path == "/lib/up.py" for e in pane.loaded.get("/lib", [])), timeout=5)
    # download
    target = tmp_path / "down" / "data.txt"
    target.parent.mkdir()
    assert pane.select("/data.txt")
    monkeypatch.setattr(dialogs, "choose_save_path", lambda parent, name, d: target)
    pane.download_selected()
    assert pump(lambda: target.exists() and target.read_bytes() == b"hello board\n", timeout=5)
    # new folder, rename, delete
    monkeypatch.setattr(dialogs, "ask_text", lambda parent, prompt, value="": "logs")
    pane.select("/data.txt")
    pane.new_folder()
    assert pump(lambda: "/logs" in board.fs.dirs, timeout=5)
    assert pump(lambda: pane.select("/data.txt"), timeout=5)
    monkeypatch.setattr(dialogs, "ask_text", lambda parent, prompt, value="": "renamed.txt")
    pane.rename_selected()
    assert pump(lambda: board.fs.get("/renamed.txt") == b"hello board\n", timeout=5)
    asked: list[str] = []
    monkeypatch.setattr(
        dialogs, "confirm", lambda parent, msg, action="": asked.append(msg) or True
    )
    assert pump(lambda: pane.select("/lib"), timeout=5)
    pane.delete_selected()
    assert pump(
        lambda: board.fs.get("/lib/a.py") is None and "/lib" not in board.fs.dirs, timeout=5
    )
    assert "everything in it" in asked[0]
    # hidden pane: a change is listed when it is shown again
    u3k.run_command("micropython.toggle_device_files")
    assert not u3k.panes.is_shown("device_files")
    u3k.micropython.write_remote("/later.py", b"L = 1\n")
    assert pump(lambda: board.fs.get("/later.py") is not None, timeout=5)
    u3k.run_command("micropython.toggle_device_files")
    assert pump(lambda: any(e.path == "/later.py" for e in pane.loaded.get("/", [])), timeout=5)


def test_edit_on_device_round_trip(u3k, board: FakeBoard) -> None:
    board.fs.put("/main.py", "print('v1')\n")
    connect(u3k, board)
    u3k.run_command("micropython.toggle_device_files")
    pane = u3k.device_files_pane
    assert pump(lambda: pane.select("/main.py"), timeout=5)
    pane.open_selected()
    br = u3k.micropython

    def opened() -> Any:
        v = u3k.active_view()
        return (
            v
            if v is not None and v.buffer.path is not None and br.device_path_of(v.buffer.path)
            else None
        )

    assert pump(lambda: opened() is not None, timeout=5)
    view = opened()
    assert br.device_path_of(view.buffer.path)[1] == "/main.py"
    assert view.GetText() == "print('v1')\n"
    view.SetText("print('v2')\n")
    u3k.save_view(view)
    assert pump(lambda: board.fs.get("/main.py") == b"print('v2')\n", timeout=5)
    assert pump(lambda: "saved /main.py on the board" in u3k.status.GetStatusText(0), timeout=5)


def test_unplug_then_automatic_reconnect(u3k, board: FakeBoard) -> None:
    br = connect(u3k, board, reconnect_auto_s=20)
    prompt(u3k)
    board.unplug()
    assert pump(lambda: br.lost or br.reconnecting, timeout=5)
    wait_text(u3k, "Disconnected:")
    assert pump(lambda: u3k.status.GetStatusText(9).startswith("⟳ reconnecting"), timeout=3)
    board.plug()
    assert pump(lambda: br.state == "connected", timeout=10)
    assert not br.lost and not br.reconnecting
    wait_text(u3k, "Reconnected to")
    view = u3k.repl_pane.view
    view.handle_key("enter")
    view.type_text("6*7")
    view.handle_key("enter")
    wait_text(u3k, "42")


def test_unplug_without_auto_reconnect_offers_reconnect(u3k, board: FakeBoard) -> None:
    br = connect(u3k, board)
    board.unplug()
    assert pump(lambda: br.lost, timeout=5)
    assert not br.reconnecting
    assert u3k.status.GetStatusText(9) == "⚠ board disconnected"
    assert u3k.repl_pane.buttons["connect"].GetLabel() == "Reconnect"
    assert br.status_menu()[0] == ("Reconnect", "micropython.connect")
    # typing while disconnected only explains
    u3k.repl_pane.view.type_text("x")
    assert "not connected" in u3k.status.GetStatusText(0)
    board.plug()
    u3k.repl_pane._on_button("connect")
    assert pump(lambda: br.state == "connected", timeout=10)


def test_port_picker_remembers_the_port_per_project(u3k, board: FakeBoard, tmp_path: Path) -> None:
    root = tmp_path / "proj"
    root.mkdir()
    configure(u3k, board, port="COM_DOES_NOT_EXIST")
    u3k.open_folder(root)
    wait_project(u3k)
    br = u3k.micropython
    br.select_port()
    assert pump(lambda: u3k.palette is not None and u3k.palette.IsShown(), timeout=5)
    pal = u3k.palette
    item = next(it for it in pal.items if it.payload == board.test_port)  # type: ignore[attr-defined]
    assert pal.items[0].payload == "auto"
    pal._on_select(item)
    pal.dismiss(accepted=True)
    assert pump(lambda: br.state == "connected", timeout=10)
    assert pump(lambda: br.ports.get(root) == board.test_port, timeout=3)  # type: ignore[attr-defined]
    # next connect (e.g. after a restart) uses the remembered port, not the setting
    u3k.run_command("micropython.disconnect")
    assert pump(lambda: br.state == "disconnected")
    u3k.run_command("micropython.connect")
    assert pump(lambda: br.state == "connected", timeout=10)


def test_soft_reset_and_hard_reset(u3k, board: FakeBoard) -> None:
    br = connect(u3k, board)
    prompt(u3k)
    u3k.run_command("micropython.soft_reset")
    assert pump(lambda: board.soft_resets >= 1, timeout=5)
    u3k.run_command("micropython.hard_reset")
    assert pump(lambda: board.hard_resets == 1, timeout=5)
    assert pump(lambda: br.state == "connected" and not br.busy, timeout=10)
    assert "board reset and reconnected" in u3k.status.GetStatusText(0)


def test_stubs_help_text(u3k, board: FakeBoard, monkeypatch) -> None:
    from untitled3000.ui.micropython import dialogs

    shown: list[str] = []
    monkeypatch.setattr(dialogs, "show_text", lambda parent, title, t: shown.append(t))
    u3k.run_command("micropython.stubs_help")
    assert "Connect a board first" in shown[0]
    connect(u3k, board)
    u3k.run_command("micropython.stubs_help")
    assert "micropython-rp2-stubs==1.24.*" in shown[1]
    assert "uv pip install --target typings" in shown[1]


# ------------------------------------------------------------------------------ board


def _board_field(frame: Any) -> str:
    return frame.ext.status.text("board")


def test_board_field_shows_the_board_of_a_machine_file(u3k, tmp_path: Path) -> None:
    plain = write(tmp_path / "proj" / "plain.py", "print('hi')\n")
    esp = write(tmp_path / "proj" / "esp.py", "# board: s3\nimport machine\n")
    pico = write(tmp_path / "proj" / "pico.py", "import machine\nmachine.Pin(2)\n")
    br = u3k.micropython
    u3k.open_file(plain)
    assert pump(lambda: u3k.find_view(plain) is not None)
    br.refresh_board()
    assert _board_field(u3k) == ""  # an ordinary Python file: hidden
    u3k.open_file(esp)
    assert pump(lambda: _board_field(u3k) == "board: ESP32-S3")
    assert "comment" in u3k.ext.status._tips["board"]
    u3k.open_file(pico)
    assert pump(lambda: _board_field(u3k) == "board: ESP32 ?")  # no board known: the default
    assert "fallback" in u3k.ext.status._tips["board"]
    view = u3k.find_view(esp)
    assert br.board_for(view).board == "esp32s3"


def test_board_comment_edit_updates_the_field_and_notifies(u3k, tmp_path: Path) -> None:
    path = write(tmp_path / "proj" / "a.py", "import machine\n")
    u3k.open_file(path)
    assert pump(lambda: _board_field(u3k) == "board: ESP32 ?")
    seen: list[str] = []
    sub = u3k.micropython.on_board_changed(lambda view, res: seen.append(res.board))
    view = u3k.find_view(path)
    view.InsertText(0, "# board: pico_w\n")
    assert pump(lambda: _board_field(u3k) == "board: Pico W", timeout=5)  # debounced
    assert seen[-1] == "rp2040w"
    view.InsertText(0, "# board: nope\n")
    assert pump(lambda: _board_field(u3k).endswith("⚠"), timeout=5)
    sub.dispose()


def test_board_follows_the_connected_device(u3k, board: FakeBoard, tmp_path: Path) -> None:
    board.machine = "ESP32S3 module (spiram octal) with ESP32S3"
    path = write(tmp_path / "proj" / "d.py", "x = 1\n")
    u3k.open_file(path)
    assert pump(lambda: u3k.find_view(path) is not None)
    connect(u3k, board)
    assert pump(lambda: _board_field(u3k) == "board: ESP32-S3", timeout=5)
    assert "connected board" in u3k.ext.status._tips["board"]
    u3k.run_command("micropython.disconnect")
    assert pump(lambda: _board_field(u3k) == "")  # nothing connected, no setting: hidden


def test_select_board_writes_the_user_setting_without_a_project(u3k, tmp_path: Path) -> None:
    path = write(tmp_path / "x.py", "x = 1\n")
    u3k.open_file(path)
    assert pump(lambda: u3k.find_view(path) is not None)
    assert u3k.run_command("micropython.select_board")
    assert pump(lambda: u3k.palette is not None and u3k.palette.IsShown(), timeout=5)
    pal = u3k.palette
    item = next(it for it in pal.items if it.payload == "esp32c3")
    pal._on_select(item)
    pal.dismiss(accepted=True)
    assert pump(lambda: u3k.app.settings.get("micropython.board") == "esp32c3", timeout=5)
    assert pump(lambda: _board_field(u3k) == "board: ESP32-C3", timeout=5)


def test_select_board_writes_the_project_file(u3k, tmp_path: Path) -> None:
    root = tmp_path / "proj"
    root.mkdir()
    path = write(root / "m.py", "import machine\n")
    u3k.open_folder(root)
    wait_project(u3k)
    u3k.open_file(path)
    assert pump(lambda: u3k.find_view(path) is not None)
    u3k.micropython.set_board_setting("rp2040")
    cfg = root / ".untitled" / "project.json"
    assert pump(lambda: cfg.exists() and "rp2040" in cfg.read_text(encoding="utf-8"), timeout=5)
    assert pump(lambda: _board_field(u3k) == "board: Pico", timeout=5)


def _project_with(tmp_path: Path, name: str, micropython: Any) -> Path:
    import json

    root = tmp_path / name
    (root / ".untitled").mkdir(parents=True)
    body: dict[str, Any] = {} if micropython is None else {"micropython": micropython}
    (root / ".untitled" / "project.json").write_text(json.dumps(body), encoding="utf-8")
    return root


def test_board_setting_user_project_and_switching(u3k, tmp_path: Path, caplog) -> None:
    from untitled3000.core.settings import parse_settings_object

    br = u3k.micropython
    assert br.board_setting() == ""  # no project, nothing set
    u3k.app.settings.set_layer("user", parse_settings_object({"micropython": {"board": "pico"}}))
    assert br.board_setting() == "pico"  # no project: the user value

    plain = _project_with(tmp_path, "plain", None)  # no micropython section
    u3k.open_folder(plain)
    wait_project(u3k)
    br.refresh_board()  # reads the project's object in the background
    assert pump(lambda: br._project_board_key is not None and br._project_section == {})
    assert br.board_setting() == "pico"

    empty = _project_with(tmp_path, "empty", {"board": ""})  # "" = detect again
    u3k.open_folder(empty)
    wait_project(u3k)
    br.refresh_board()  # reads the project's object in the background
    assert pump(lambda: br._project_section == {"board": ""})
    assert br.board_setting() == ""

    bad = _project_with(tmp_path, "bad", {"board": 3, "sync_root": 5})  # wrong types
    u3k.open_folder(bad)
    wait_project(u3k)
    br.refresh_board()  # reads the project's object in the background
    assert pump(lambda: br._project_section == {"board": 3, "sync_root": 5})
    caplog.clear()
    with caplog.at_level("WARNING"):
        for _ in range(5):
            assert br.board_setting() == "pico"  # falls back to the user value
    assert caplog.text.count("invalid value") == 0  # logged when built, not on every call

    other = _project_with(tmp_path, "other", {"board": "esp32s3", "sync_root": "fw"})
    u3k.open_folder(other)
    wait_project(u3k)
    br.refresh_board()  # reads the project's object in the background
    assert pump(lambda: br.board_setting() == "esp32s3")


# ----------------------------------------------------------------- Board Info, flash budget


def test_board_info_shows_the_facts(u3k, board: FakeBoard, monkeypatch) -> None:
    from untitled3000.ui.micropython import dialogs

    connect(u3k, board)
    shown: list[tuple[str, str]] = []
    monkeypatch.setattr(
        dialogs, "show_info", lambda parent, title, body: shown.append((title, body))
    )
    monkeypatch.setattr(dialogs, "confirm", lambda *a, **k: pytest.fail("nothing runs"))
    assert u3k.run_command("micropython.board_info")
    assert pump(lambda: bool(shown), timeout=10)
    title, body = shown[0]
    assert title == "Board info"
    assert "MicroPython 1.24.0" in body and f"Machine: {board.machine}" in body
    assert "Flash: " in body and "free of 1.0 MB" in body and "CPU frequency" in body
    assert ".mpy format: 6" in body
    assert not u3k.micropython.busy


def test_board_info_asks_before_stopping_a_program(
    u3k, board: FakeBoard, tmp_path: Path, monkeypatch
) -> None:
    from untitled3000.ui.micropython import dialogs

    path = write(
        tmp_path / "loop.py", "import time\nprint('go')\nwhile True:\n    time.sleep(0.01)\n"
    )
    connect(u3k, board)
    u3k.open_file(path)
    assert pump(lambda: u3k.find_view(path) is not None)
    u3k.run_command("micropython.run_current_file")
    wait_text(u3k, "go")
    shown: list[str] = []
    asked: list[str] = []
    answers = iter([False, True])

    def confirm(parent: Any, message: str, *, action: str = "OK") -> bool:
        asked.append(message)
        return next(answers)

    monkeypatch.setattr(dialogs, "confirm", confirm)
    monkeypatch.setattr(dialogs, "show_info", lambda parent, title, body: shown.append(body))
    u3k.run_command("micropython.board_info")  # refused, the user says no: the program goes on
    assert pump(lambda: len(asked) == 1, timeout=10)
    assert "stops it" in asked[0] and not shown
    assert u3k.micropython.running is not None
    u3k.run_command("micropython.board_info")  # the user agrees: stopped, then read
    assert pump(lambda: bool(shown), timeout=10)
    assert len(asked) == 2 and "Machine:" in shown[0]
    assert pump(lambda: u3k.micropython.running is None, timeout=5)


def _click(win: Any) -> None:
    """Press a button the way the toolkit does: a button event through its own handler."""
    evt = wx.CommandEvent(wx.wxEVT_BUTTON, win.GetId())
    evt.SetEventObject(win)
    win.GetEventHandler().ProcessEvent(evt)


def test_sync_plan_warns_when_the_files_do_not_fit(
    u3k, board: FakeBoard, tmp_path: Path, monkeypatch
) -> None:
    from untitled3000.ui.micropython import dialogs

    root = tmp_path / "big"
    write(root / "blob.py", "X = '" + "x" * 9000 + "'\n")  # 3 blocks of 4 KB
    write(root / "small.py", "S = 1\n")
    board.statvfs_result = (4096, 4096, 8, 3, 3, 0, 0, 0, 0, 255)  # 32 KB, 12 KB free
    board.fs.put("/fill.bin", b"\0" * (5 * 4096))
    connect(u3k, board)
    u3k.open_folder(root)
    wait_project(u3k)
    seen: dict[str, Any] = {}
    questions: list[str] = []

    def dialog() -> Any:
        return next(w for w in wx.GetTopLevelWindows() if isinstance(w, dialogs.SyncDialog))

    def step_one() -> None:  # the plan does not fit: Sync asks, the answer is no
        dlg = dialog()
        seen["head"] = dlg.head.GetLabel()
        monkeypatch.setattr(
            dialogs, "confirm", lambda p, m, *, action="OK": questions.append(m) or False
        )
        _click(dlg.FindWindow(wx.ID_OK))
        seen["still_open"] = dlg.IsModal()
        dlg.list.Check(0, False)  # untick blob.py: only small.py is left
        evt = wx.CommandEvent(wx.wxEVT_CHECKLISTBOX, dlg.list.GetId())
        evt.SetInt(0)
        dlg.list.GetEventHandler().ProcessEvent(evt)
        seen["head_after"] = dlg.head.GetLabel()
        wx.CallLater(50, step_two)

    def step_two() -> None:  # it fits now: Sync closes the dialog without a question
        _click(dialog().FindWindow(wx.ID_OK))

    real = dialogs.review_sync

    def review(parent: Any, plan: Any) -> Any:
        wx.CallLater(300, step_one)
        return real(parent, plan)

    monkeypatch.setattr(dialogs, "review_sync", review)
    u3k.run_command("micropython.sync")
    assert pump(lambda: board.fs.get("/small.py") is not None, timeout=15)
    assert "after sync:" in seen["head"] and "does not fit" in seen["head"]
    assert seen["still_open"] and len(questions) == 1 and "too small" in questions[0]
    assert "does not fit" not in seen["head_after"]
    assert board.fs.get("/blob.py") is None


def test_unticking_the_mpy_keeps_the_stale_source(
    u3k, board: FakeBoard, tmp_path: Path, monkeypatch
) -> None:
    from untitled3000.services.micropython import mpycross
    from untitled3000.ui.micropython import dialogs

    root = tmp_path / "proj"
    _compile_project(root)
    board.fs.put("/lib/util.py", "old source\n")
    monkeypatch.setattr(mpycross, "MpyCrossEnv", _StubCrossEnv)
    connect(u3k, board)
    u3k.open_folder(root)
    wait_project(u3k)
    monkeypatch.setattr(dialogs, "confirm", lambda *a, **k: True)
    chosen: list[set[str]] = []

    def review(parent: Any, plan: Any) -> set[str]:
        keep = {i.rel for i in plan.items if i.action in ("upload", "delete")} - {"lib/util.mpy"}
        chosen.append(keep)
        return keep

    monkeypatch.setattr(dialogs, "review_sync", review)
    u3k.run_command("micropython.sync")
    assert pump(lambda: bool(chosen), timeout=15)
    assert "lib/util.py" in chosen[0]  # the plan offered the delete ...
    assert pump(lambda: board.fs.get("/main.py") is not None, timeout=10)
    assert board.fs.get("/lib/util.py") == b"old source\n"  # ... but it went with the upload
    assert board.fs.get("/lib/util.mpy") is None


def test_upload_folder_asks_when_it_does_not_fit(
    u3k, board: FakeBoard, tmp_path: Path, monkeypatch
) -> None:
    from untitled3000.ui.micropython import dialogs

    folder = tmp_path / "pack"
    write(folder / "blob.py", "X = '" + "x" * 9000 + "'\n")
    board.statvfs_result = (4096, 4096, 8, 3, 3, 0, 0, 0, 0, 255)  # 12 KB free
    board.fs.put("/fill.bin", b"\0" * (5 * 4096))
    connect(u3k, board)
    asked: list[str] = []
    answers = iter([False, True])
    monkeypatch.setattr(
        dialogs, "confirm", lambda p, m, *, action="OK": asked.append(m) or next(answers)
    )
    u3k.micropython.upload_files([folder], "/")
    assert pump(lambda: len(asked) == 1, timeout=10)
    assert "too small" in asked[0] and "pack" in asked[0]
    assert pump(lambda: "uploaded 0 item" in u3k.status.GetStatusText(0), timeout=10)
    assert board.fs.get("/pack/blob.py") is None  # declined: nothing was written
    u3k.micropython.upload_files([folder], "/")
    assert pump(lambda: len(asked) == 2, timeout=10)
    assert pump(lambda: board.fs.get("/pack/blob.py") is not None, timeout=10)


# ------------------------------------------------------------------ compiling at sync


class _StubCrossEnv:
    """Stands in for the managed mpy-cross environment: the fake tool, no download."""

    requirement = "mpy-cross>=1.24.0,<1.25.0"
    instances: ClassVar[list[_StubCrossEnv]] = []

    def __init__(self, version: Any = None) -> None:
        self.ready = False
        self.ensured = 0
        _StubCrossEnv.instances.append(self)

    async def ensure(self, progress: Any = None) -> list[str]:
        import sys

        self.ensured += 1
        self.ready = True
        return [sys.executable, str(Path(__file__).resolve().parents[1] / "fake_mpy_cross.py")]


def _compile_project(root: Path, bad: bool = False) -> None:
    write(root / "main.py", "import lib.util\n")
    write(root / "lib" / "util.py", "def f():\n    return 1\n")
    if bad:
        write(root / "lib" / "broken.py", "x = 1\ny = (\n")
    write(root / ".untitled" / "project.json", '{"micropython": {"mpy_compile": true}}\n')


def test_sync_compiles_after_the_user_agreed_to_the_download(
    u3k, board: FakeBoard, tmp_path: Path, monkeypatch
) -> None:
    from untitled3000.services.micropython import mpycross
    from untitled3000.ui.micropython import dialogs

    root = tmp_path / "proj"
    _compile_project(root)
    board.fs.put("/lib/util.py", "old source\n")
    _StubCrossEnv.instances.clear()
    monkeypatch.setattr(mpycross, "MpyCrossEnv", _StubCrossEnv)
    connect(u3k, board)
    u3k.open_folder(root)
    wait_project(u3k)
    questions: list[str] = []
    plans: list[Any] = []
    monkeypatch.setattr(
        dialogs, "confirm", lambda p, m, *, action="OK": questions.append(m) or True
    )

    def review(parent: Any, plan: Any) -> set[str]:
        plans.append(plan)
        return {i.rel for i in plan.items if i.action in ("upload", "delete")}

    monkeypatch.setattr(dialogs, "review_sync", review)
    u3k.run_command("micropython.sync")
    assert pump(lambda: board.fs.get("/lib/util.mpy") is not None, timeout=15)
    assert len(questions) == 1 and "mpy-cross" in questions[0] and "downloaded once" in questions[0]
    assert _StubCrossEnv.instances[-1].ensured == 1
    by = {i.rel: i for i in plans[0].items}
    assert by["lib/util.mpy"].source == "lib/util.py" and by["lib/util.py"].action == "delete"
    assert pump(lambda: board.fs.get("/lib/util.py") is None, timeout=10)  # stale source gone
    assert board.fs.get("/main.py") == b"import lib.util\n"  # main.py stays a .py
    # the dialog text of a compiled file says "x.py → x.mpy"
    dlg = dialogs.SyncDialog(u3k, plans[0])
    try:
        assert "lib/util.py → lib/util.mpy" in "\n".join(
            dlg.list.GetString(n) for n in range(dlg.list.GetCount())
        )
    finally:
        dlg.Destroy()


def test_a_compile_error_is_a_diagnostic_and_the_rest_syncs(
    u3k, board: FakeBoard, tmp_path: Path, monkeypatch
) -> None:
    from untitled3000.core.uris import path_to_uri
    from untitled3000.services.micropython import mpycross
    from untitled3000.ui.micropython import dialogs

    root = tmp_path / "proj"
    _compile_project(root, bad=True)
    monkeypatch.setattr(mpycross, "MpyCrossEnv", _StubCrossEnv)
    connect(u3k, board)
    u3k.open_folder(root)
    wait_project(u3k)
    monkeypatch.setattr(dialogs, "confirm", lambda *a, **k: True)
    monkeypatch.setattr(
        dialogs,
        "review_sync",
        lambda parent, plan: {i.rel for i in plan.items if i.action in ("upload", "delete")},
    )
    u3k.run_command("micropython.sync")
    assert pump(lambda: board.fs.get("/lib/util.mpy") is not None, timeout=15)
    assert board.fs.get("/lib/broken.py") is None and board.fs.get("/lib/broken.mpy") is None
    store = u3k.micropython.pins.store
    uri = path_to_uri(root / "lib" / "broken.py")
    [diag] = store.get(uri)
    assert diag.range.start.line >= 1 and "SyntaxError" in diag.message
    assert diag.server == "mpy-cross"
    # fixing the file clears the diagnostic on the next sync
    write(root / "lib" / "broken.py", "x = 1\ny = (1,)\n")
    u3k.run_command("micropython.sync")
    assert pump(lambda: board.fs.get("/lib/broken.mpy") is not None, timeout=15)
    assert not store.get(uri)


def test_compile_diagnostics_go_when_compiling_is_switched_off(
    u3k, board: FakeBoard, tmp_path: Path, monkeypatch
) -> None:
    from untitled3000.core.uris import path_to_uri
    from untitled3000.services.micropython import mpycross
    from untitled3000.ui.micropython import dialogs

    root = tmp_path / "proj"
    _compile_project(root, bad=True)
    monkeypatch.setattr(mpycross, "MpyCrossEnv", _StubCrossEnv)
    connect(u3k, board)
    u3k.open_folder(root)
    wait_project(u3k)
    monkeypatch.setattr(dialogs, "confirm", lambda *a, **k: True)
    monkeypatch.setattr(
        dialogs,
        "review_sync",
        lambda parent, plan: {i.rel for i in plan.items if i.action in ("upload", "delete")},
    )
    u3k.run_command("micropython.sync")
    store = u3k.micropython.pins.store
    uri = path_to_uri(root / "lib" / "broken.py")
    assert pump(lambda: bool(store.get(uri)), timeout=15)
    write(root / ".untitled" / "project.json", '{"micropython": {"mpy_compile": false}}\n')
    u3k.run_command("micropython.sync")
    assert pump(lambda: not store.get(uri), timeout=10)
    assert pump(lambda: board.fs.get("/lib/broken.py") is not None, timeout=15)  # plain source
