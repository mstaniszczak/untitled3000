"""Pure parts of the MicroPython UI: the REPL terminal model, key routing / key bytes,
paste payloads, status text, edit-on-device cache paths, port memory, plan filtering."""

from __future__ import annotations

from pathlib import Path

from untitled3000.core.mpy_sync import SyncItem, SyncPlan
from untitled3000.ui.micropython import model
from untitled3000.ui.micropython.terminal import MAX_LINE, Terminal

# ------------------------------------------------------------------------------ terminal


def test_plain_output_and_crlf() -> None:
    t = Terminal()
    t.feed("MicroPython v1.24.0\r\n>>> ")
    assert t.lines == ["MicroPython v1.24.0", ">>> "]
    assert t.cursor == (1, 4)


def test_backspace_and_erase_to_end_of_line() -> None:
    t = Terminal()
    t.feed(">>> 1+2")
    t.feed("\b\x1b[K")  # what the board sends when Backspace is pressed
    assert t.lines[-1] == ">>> 1+"
    assert t.cursor == (0, 6)


def test_history_recall_redraws_the_line() -> None:
    t = Terminal()
    t.feed(">>> print(1)\r\n1\r\n>>> x")
    # Up: the board moves back over what is typed, erases and prints the old line
    t.feed("\b\x1b[Kprint(1)")
    assert t.lines[-1] == ">>> print(1)"
    # a longer move back uses ESC [ n D
    t.feed("\x1b[8D\x1b[Kx=5")
    assert t.lines[-1] == ">>> x=5"


def test_insert_in_the_middle_overwrites_then_moves_back() -> None:
    t = Terminal()
    t.feed(">>> abd")
    t.feed("\x1b[1D")  # cursor left
    t.feed("cd\x1b[1D")  # the board reprints the rest of the line and moves back
    assert t.lines[-1] == ">>> abcd"
    assert t.cursor == (0, 7)


def test_cursor_right_pads_and_column_moves() -> None:
    t = Terminal()
    t.feed("ab\x1b[3Cx")
    assert t.lines[0] == "ab   x"
    t.feed("\x1b[2Gz")
    assert t.lines[0] == "az   x"


def test_colours_and_unknown_sequences_are_swallowed() -> None:
    t = Terminal()
    t.feed("\x1b[31mred\x1b[0m \x1b]0;title\x07ok \x1b[?25lend\x07")
    assert t.lines[0] == "red ok end"


def test_escape_split_across_feeds() -> None:
    t = Terminal()
    t.feed(">>> abc\b\x1b")
    t.feed("[")
    t.feed("K!")
    assert t.lines[0] == ">>> ab!"


def test_styles_follow_characters() -> None:
    t = Terminal()
    t.feed("ok ", 0)
    t.feed("err", 1)
    assert t.attrs[0] == "\x00" * 3 + "\x01" * 3
    t.feed("\r\x1b[K", 0)
    assert t.attrs[0] == "" and t.lines[0] == ""


def test_damage_is_only_the_tail() -> None:
    t = Terminal()
    for i in range(100):
        t.feed(f"line {i}\r\n")
    d = t.feed(">>> x")
    assert d.first_row == 100 and d.trimmed == 0
    d = t.feed("\x1b[1D")  # only the cursor moved
    assert d.first_row == len(t.lines)
    d = t.feed("\r\n")
    assert d.first_row == 100  # the old last line gets its line break


def test_scrollback_is_capped_in_chunks() -> None:
    t = Terminal(max_lines=100)
    total = 0
    for i in range(300):
        d = t.feed(f"{i}\r\n")
        total += d.trimmed
    assert len(t.lines) <= 100 + 20
    assert t.trimmed_total == total > 0
    assert t.lines[-2] == "299" and t.lines[-1] == ""
    assert t.row == len(t.lines) - 1


def test_clear_keeps_the_prompt_line() -> None:
    t = Terminal()
    t.feed("a\r\nb\r\n>>> pri")
    d = t.clear()
    assert t.lines == [">>> pri"] and t.cursor == (0, 7)
    assert d.trimmed == 2 and d.first_row == 0


def test_very_long_lines_wrap() -> None:
    t = Terminal()
    t.feed("x" * (MAX_LINE + 10))
    assert len(t.lines) == 2 and len(t.lines[1]) == 10


def test_tab_and_ignored_controls() -> None:
    t = Terminal()
    t.feed("a\tb\x07\x00c")
    assert t.lines[0] == "a       bc"


# --------------------------------------------------------------------------- key routing


def test_repl_owns_typing_and_its_ctrl_keys_only() -> None:
    owns = model.repl_owns_key
    for key in ("a", "shift+a", "enter", "backspace", "tab", "up", "left", "home", "space", "+"):
        assert owns(key), key
    for key in ("ctrl+c", "ctrl+d", "ctrl+e", "ctrl+v", "ctrl+a", "ctrl+l", "shift+insert"):
        assert owns(key), key
    for key in (
        "f5",
        "f7",
        "shift+f7",
        "escape",
        "ctrl+p",
        "ctrl+shift+p",
        "ctrl+s",
        "ctrl+tab",
        "ctrl+k",
        "alt+1",
        "ctrl++",
        "ctrl+w",
    ):
        assert not owns(key), key


def test_key_bytes() -> None:
    assert model.KEY_BYTES["enter"] == b"\r"
    assert model.KEY_BYTES["up"] == b"\x1b[A"
    assert model.KEY_BYTES["ctrl+d"] == b"\x04"
    assert model.split_key("ctrl++") == (frozenset({"ctrl"}), "+")


def test_paste_payloads() -> None:
    assert model.paste_bytes("x = 1", ">>> ") == b"x = 1"
    assert model.paste_bytes("x = 1\n", ">>> ") == b"x = 1\r"
    block = "for i in range(2):\n    print(i)\n"
    assert model.paste_bytes(block, ">>> ") == b"\x05for i in range(2):\r    print(i)\r\x04"
    # a half-typed line is cleared first (Ctrl+C at a prompt only clears the line)
    assert model.paste_bytes(block, ">>> abc").startswith(b"\x03\x05")
    # not at a prompt (input()): typed with Enter
    assert model.paste_bytes("a\nb", "Name? ") == b"a\rb"
    assert model.prompt_state("... ") == (True, False)


# ------------------------------------------------------------------------- status text


class _Info:
    def __init__(self, platform: str, machine: str) -> None:
        self.platform = platform
        self.machine = machine


def test_status_texts() -> None:
    esp = _Info("esp32", "Generic ESP32 module with ESP32")
    assert model.status_text("connected", info=esp, port="COM5") == "⚡ ESP32 · COM5"  # type: ignore[arg-type]
    pico = _Info("rp2", "Raspberry Pi Pico W with RP2040")
    assert model.short_board(pico) == "Pico"  # type: ignore[arg-type]
    assert model.status_text("disconnected") == "○ no board"
    assert model.status_text("disconnected", lost=True) == "⚠ board disconnected"
    assert model.status_text("connected", port="COM5", busy="ls /") == "⚡ board · COM5"
    assert model.status_text("connected", port="COM5", busy="sync") == "⟳ sync"
    assert model.status_text("connected", port="COM5", progress="sync 3/7 · 40%") == (
        "⟳ sync 3/7 · 40%"
    )
    assert model.status_text("connected", port="COM5", running="main.py").startswith("▶ main.py")
    assert model.status_text("disconnected", port="COM5", reconnecting=True) == (
        "⟳ reconnecting COM5…"
    )


# ---------------------------------------------------------------------- edit on device


def test_cache_paths_round_trip(tmp_path: Path) -> None:
    root = tmp_path / "cache"
    p = model.cache_path(root, "fake:demo", "/lib/x.py")
    assert p == root / "fake_demo" / "lib" / "x.py"
    assert model.cache_device_path(root, p) == ("fake_demo", "/lib/x.py")
    assert model.cache_device_path(root, tmp_path / "other.py") is None
    # review B-8: Windows device names would open the device, not a file
    for bad in ("/a:b.py", "/", "/x/../y?", "/nul", "/lib/con.py", "/COM3", "/lpt1.txt", "/x."):
        try:
            model.cache_path(root, "COM5", bad)
        except ValueError:
            continue
        raise AssertionError(bad)


def test_port_memory(tmp_path: Path) -> None:
    mem = model.PortMemory(tmp_path / "mp.json")
    proj = tmp_path / "proj"
    assert mem.get(proj) is None
    mem.remember(proj, "COM7")
    assert model.PortMemory(tmp_path / "mp.json").get(proj) == "COM7"
    mem.remember(proj, "auto")  # forget
    assert model.PortMemory(tmp_path / "mp.json").get(proj) is None


def test_port_memory_per_target_and_active_target(tmp_path: Path) -> None:
    f = tmp_path / "mp.json"
    mem = model.PortMemory(f)
    proj = tmp_path / "proj"
    mem.remember(proj, "COM7")  # the implicit target keeps the project key
    mem.remember(proj, "COM8", "esp")
    mem.remember(proj, "COM9", "Pico")
    assert mem.active(proj) is None
    mem.set_active(proj, "pico")
    again = model.PortMemory(f)
    assert again.get(proj) == "COM7" and again.get(proj, "default") == "COM7"
    assert again.get(proj, "esp") == "COM8" and again.get(proj, "PICO") == "COM9"
    assert again.active(proj) == "pico" and again.active(tmp_path / "other") is None
    again.remember(proj, "auto", "esp")  # forgets only that target's port
    assert again.get(proj, "esp") is None and again.get(proj) == "COM7"
    assert again.active(proj) == "pico"  # saving ports keeps the active target
    again.set_active(proj, None)
    assert model.PortMemory(f).active(proj) is None


def test_filter_plan_keeps_only_chosen_changes(tmp_path: Path) -> None:
    items = (
        SyncItem("main.py", "upload", "new", tmp_path / "main.py", "/main.py", 10),
        SyncItem("lib/a.py", "upload", "new", tmp_path / "lib/a.py", "/lib/a.py", 5),
        SyncItem("old.py", "delete", "missing locally", None, "/old.py", 3),
        SyncItem("same.py", "unchanged", "same content", tmp_path / "same.py", "/same.py", 1),
    )
    plan = SyncPlan(tmp_path, "/", items, mkdirs=("/lib",))
    f = model.filter_plan(plan, {"main.py"})
    assert [i.rel for i in f.uploads] == ["main.py"]
    assert f.deletes == () and f.mkdirs == ()
    assert [i.rel for i in f.unchanged] == ["same.py"]
    assert model.filter_plan(plan, {"lib/a.py", "old.py"}).mkdirs == ("/lib",)


def test_edit_cache_is_per_board_not_per_port(tmp_path: Path) -> None:
    """Review: after a restart a tab saved for the board that used to be on COM5 was
    uploaded to whichever board is on COM5 now."""
    root = tmp_path / "cache"
    key = model.board_key("COM5", "DEADBEEF0001")
    assert key == "COM5-deadbeef0001" and model.board_key("COM5") == "COM5"
    p = model.cache_path(root, key, "/main.py")
    found = model.cache_device_path(root, p)
    assert found is not None and found == ("COM5-deadbeef0001", "/main.py")
    assert model.same_board(found[0], "COM5", "deadbeef0001")
    assert not model.same_board(found[0], "COM5", "0102")  # another board on the port
    assert not model.same_board(found[0], "COM6", "deadbeef0001")
    assert model.same_board("COM5", "COM5", "")  # boards without an id: by port
    assert not model.same_board("COM5", "COM5", "0102")  # opened before the id was known


def test_filter_plan_drops_the_stale_delete_with_an_unticked_upload(tmp_path) -> None:
    from untitled3000.core.mpy_sync import LocalFile, RemoteFile, make_plan
    from untitled3000.ui.micropython.model import filter_plan

    out = tmp_path / "a.mpy"
    out.write_bytes(b"M\x06\x03zz")
    local = {"a.mpy": LocalFile("a.mpy", out, 5, source="a.py")}
    plan = make_plan(
        local,
        {"a.py": RemoteFile("a.py", 6)},
        local_root=tmp_path,
        remote_hashes={},
        superseded={"a.py": "a.mpy"},
        budget=None,
    )
    assert [i.rel for i in plan.deletes] == ["a.py"]
    assert not filter_plan(plan, {"a.py"}).deletes  # the upload is unticked: the source stays
    assert [i.rel for i in filter_plan(plan, {"a.py", "a.mpy"}).deletes] == ["a.py"]


def test_port_memory_default_target_is_case_insensitive(tmp_path: Path) -> None:
    mem = model.PortMemory(tmp_path / "mp.json")
    proj = tmp_path / "proj"
    mem.remember(proj, "COM7", "Default")
    assert mem.get(proj) == "COM7" and mem.get(proj, "DEFAULT") == "COM7"
