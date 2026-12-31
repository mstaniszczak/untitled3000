"""Scenario tests of several MicroPython targets in one project: the status bar field, the
picker, the sync plan header, one connection for two targets on one port, the question when
a switch changes the port, the board written into the active target's entry."""

from __future__ import annotations

import itertools
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from tests.fake_micropython import FakeBoard
from tests.ui.conftest import pump, wait_project
from untitled3000.services.micropython import register_fake

_names = itertools.count(1)


def _fake_board() -> Iterator[FakeBoard]:
    b = FakeBoard(files={"/boot.py": ""}, reset_delay=0.2, mpy=6 | 3 << 8)
    b.test_port = f"fake:tg{next(_names)}"  # type: ignore[attr-defined]
    unregister = register_fake(b.test_port.split(":", 1)[1], b)  # type: ignore[attr-defined]
    yield b
    unregister()
    b.close()


@pytest.fixture
def board_a() -> Iterator[FakeBoard]:
    yield from _fake_board()


@pytest.fixture
def board_b() -> Iterator[FakeBoard]:
    yield from _fake_board()


def port_of(b: FakeBoard) -> str:
    return b.test_port  # type: ignore[attr-defined]


def make_project(tmp_path: Path, targets: list[dict[str, Any]], **flat: Any) -> Path:
    root = tmp_path / "proj"
    (root / ".untitled").mkdir(parents=True)
    (root / "esp").mkdir()
    (root / "pico").mkdir()
    (root / "esp" / "main.py").write_bytes(b"print('esp')\n")
    (root / "pico" / "main.py").write_bytes(b"print('pico')\n")
    body = {"micropython": {**flat, "targets": targets}}
    (root / ".untitled" / "project.json").write_text(json.dumps(body), encoding="utf-8")
    return root


def open_project(u3k: Any, root: Path) -> Any:
    from untitled3000.core.settings import parse_settings_object

    u3k.app.settings.set_layer(
        "user", parse_settings_object({"micropython": {"reconnect_auto_s": 0}})
    )
    u3k.open_folder(root)
    wait_project(u3k)
    br = u3k.micropython
    br.refresh_board()
    assert pump(lambda: br._project_section is not None), "project.json not read"
    return br


def field(u3k: Any) -> str:
    return u3k.ext.status._texts["target"]


def connect(br: Any) -> None:
    assert br.frame.run_command("micropython.connect")
    assert pump(lambda: br.state == "connected" and not br.busy, timeout=10), br.state


def no_dialogs(monkeypatch: pytest.MonkeyPatch) -> None:
    from untitled3000.ui.micropython import dialogs

    monkeypatch.setattr(dialogs, "confirm", lambda *a, **k: pytest.fail("no question expected"))


def pick_in_panel(u3k: Any, monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """Replace the quick panel's ``show`` to record (items, callback)."""
    shown: list[Any] = []
    monkeypatch.setattr(
        type(u3k.quick_panel()), "show", lambda self, items, cb, **kw: shown.append((items, cb))
    )
    return shown


def test_status_field_only_with_two_targets(u3k, tmp_path: Path, board_a: FakeBoard) -> None:
    one = make_project(tmp_path / "one", [{"name": "esp", "port": port_of(board_a)}])
    br = open_project(u3k, one)
    assert field(u3k) == "" and br.target_names == ("esp",)
    two = make_project(
        tmp_path / "two",
        [{"name": "esp", "sync_root": "esp"}, {"name": "pico", "sync_root": "pico"}],
    )
    br = open_project(u3k, two)
    assert pump(lambda: field(u3k) == "MicroPython: esp")
    assert u3k.panes.pane("repl").caption == "MicroPython REPL · esp"
    # a project without targets: nothing shown, captions back to normal
    plain = tmp_path / "plain"
    plain.mkdir()
    u3k.open_folder(plain)
    wait_project(u3k)
    br.refresh_board()
    assert pump(lambda: field(u3k) == "")
    assert u3k.panes.pane("repl").caption == "MicroPython REPL"


def test_the_field_opens_the_picker_and_a_choice_is_remembered(
    u3k, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = make_project(
        tmp_path, [{"name": "esp", "sync_root": "esp"}, {"name": "pico", "sync_root": "pico"}]
    )
    br = open_project(u3k, root)
    no_dialogs(monkeypatch)
    shown = pick_in_panel(u3k, monkeypatch)
    spec = next(f for f in u3k.ext.status.fields if f.name == "target")
    assert spec.on_click is not None
    spec.on_click(None)  # the click on the field
    assert pump(lambda: bool(shown))
    items, chosen = shown[0]
    assert [i.text for i in items] == ["esp", "pico"]
    chosen(items[1])
    assert pump(lambda: br.active_target_name() == "pico" and field(u3k) == "MicroPython: pico")
    assert pump(lambda: br.ports.active(root) == "pico")
    assert (
        "pico"
        not in (root / ".untitled" / "project.json")
        .read_text(encoding="utf-8")
        .split('"targets"')[0]
    )  # nothing was written to the project file
    assert br.active_target().sync_root == "pico"
    # a restart (a new bridge state) reads the choice from local state
    br._project_board_key = None
    br.refresh_board()
    assert pump(lambda: br._active_stored == "pico")
    assert br.active_target_name() == "pico"


def record_status(u3k: Any, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    said: list[str] = []
    orig = u3k.set_status_message

    def say(text: str, *a: Any, **k: Any) -> Any:
        said.append(text)
        return orig(text, *a, **k)

    monkeypatch.setattr(u3k, "set_status_message", say)
    return said


def reload_project(u3k: Any, br: Any) -> None:
    br._project_board_key = None
    br.refresh_board()
    pump(lambda: False, timeout=0.5)


def test_a_removed_target_falls_back_to_the_first_and_says_so_once(
    u3k, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = make_project(tmp_path, [{"name": "esp"}, {"name": "pico"}])
    br = open_project(u3k, root)
    said = record_status(u3k, monkeypatch)
    br.ports.set_active(root, "gone")
    for _ in range(3):  # three reloads of the same state: one message
        reload_project(u3k, br)
    assert br._active_stored == "gone" and br.active_target_name() == "esp"
    assert sum("not in the project any more" in t for t in said) == 1


def test_a_reload_notifies_only_when_the_resolved_target_changed(u3k, tmp_path: Path) -> None:
    root = make_project(tmp_path, [{"name": "esp"}, {"name": "pico"}])
    br = open_project(u3k, root)
    seen: list[int] = []
    sub = br.on_target_changed(lambda: seen.append(1))
    for _ in range(2):
        reload_project(u3k, br)
    assert seen == []  # same project, same target: no spurious "changed", no flat-target window
    assert br._project_section is not None
    br.ports.set_active(root, "pico")
    reload_project(u3k, br)
    assert seen == [1] and br.active_target_name() == "pico"
    sub.dispose()


def test_invalid_targets_are_said_once_and_never_crash(
    u3k, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = make_project(
        tmp_path,
        [{"name": "esp", "mpy_opt_level": 9}, 7, {"name": "ESP"}, {"name": "pico"}],
    )
    said = record_status(u3k, monkeypatch)
    br = open_project(u3k, root)
    for _ in range(3):
        reload_project(u3k, br)
    assert br.target_names == ("esp", "pico")
    assert br.active_target().mpy_opt_level == -1  # the invalid value fell back
    assert sum("problem(s) in project.json targets" in t for t in said) == 1
    # targets of a wrong shape: the implicit target, no crash
    bad = tmp_path / "bad"
    bad.mkdir()
    (bad / ".untitled").mkdir()
    (bad / ".untitled" / "project.json").write_text(
        '{"micropython": {"targets": "oops"}}', encoding="utf-8"
    )
    br = open_project(u3k, bad)
    assert br.target_names == () and br.active_target().name == "default"
    assert field(u3k) == ""


def test_sync_acts_on_the_active_target_and_names_it(
    u3k, tmp_path: Path, board_a: FakeBoard, monkeypatch: pytest.MonkeyPatch
) -> None:
    from untitled3000.ui.micropython import dialogs

    port = port_of(board_a)
    root = make_project(
        tmp_path,
        [
            {"name": "esp", "sync_root": "esp", "port": port},
            {"name": "pico", "sync_root": "pico", "port": port, "device_root": "/app"},
        ],
    )
    br = open_project(u3k, root)
    no_dialogs(monkeypatch)
    seen: list[tuple[Any, str]] = []

    def review(parent: Any, plan: Any, target: str = "") -> set[str]:
        seen.append((plan, target))
        return {i.rel for i in plan.uploads}

    monkeypatch.setattr(dialogs, "review_sync", review)
    u3k.run_command("micropython.select_target", {"name": "pico"})
    assert pump(lambda: br.active_target_name() == "pico")
    assert u3k.run_command("micropython.sync")
    ok = pump(lambda: board_a.fs.get("/app/main.py") == b"print('pico')\n", timeout=10)
    assert ok, (u3k.status.GetStatusText(0), br.state, seen, board_a.fs.snapshot())
    plan, label = seen[0]
    assert label == "pico" and Path(plan.local_root) == root / "pico"
    assert pump(lambda: "[pico]" in u3k.status.GetStatusText(0), timeout=5)
    # the same connection serves the other target (one port): no question, no reconnect
    session = br.session
    u3k.run_command("micropython.select_target", {"name": "esp"})
    assert pump(lambda: br.active_target_name() == "esp")
    assert br.connected and br.session is session
    assert u3k.run_command("micropython.sync")
    assert pump(lambda: board_a.fs.get("/main.py") == b"print('esp')\n", timeout=10)
    assert seen[1][1] == "esp"
    assert br.state == "connected"


def test_switching_to_another_port_while_connected_asks(
    u3k, tmp_path: Path, board_a: FakeBoard, board_b: FakeBoard, monkeypatch: pytest.MonkeyPatch
) -> None:
    from untitled3000.ui.micropython import dialogs

    root = make_project(
        tmp_path,
        [
            {"name": "esp", "port": port_of(board_a)},
            {"name": "pico", "port": port_of(board_b)},
        ],
    )
    br = open_project(u3k, root)
    connect(br)  # the first target's board
    answers: list[bool] = [False, True]
    asked: list[str] = []

    def confirm(parent: Any, message: str, *, action: str = "OK") -> bool:
        asked.append(message)
        return answers.pop(0)

    monkeypatch.setattr(dialogs, "confirm", confirm)
    u3k.run_command("micropython.select_target", {"name": "pico"})
    assert pump(lambda: len(asked) == 1)
    assert port_of(board_b) in asked[0] and "'pico'" in asked[0]
    pump(lambda: False, timeout=0.3)
    assert br.active_target_name() == "esp" and br.connected  # No: stay
    u3k.run_command("micropython.select_target", {"name": "pico"})
    assert pump(lambda: br.active_target_name() == "pico")  # Yes: switch ...
    assert pump(lambda: br.state == "disconnected")  # ... and disconnect
    connect(br)  # the next connect goes to the new target's port
    assert br.port == port_of(board_b)


def test_the_remembered_port_is_per_target(
    u3k, tmp_path: Path, board_a: FakeBoard, board_b: FakeBoard
) -> None:
    root = make_project(tmp_path, [{"name": "esp"}, {"name": "pico"}])
    br = open_project(u3k, root)
    br.connect(port_of(board_a), remember=True)
    assert pump(lambda: br.state == "connected", timeout=10)
    u3k.run_command("micropython.disconnect")
    assert pump(lambda: br.state == "disconnected")
    u3k.run_command("micropython.select_target", {"name": "pico"})
    assert pump(lambda: br.active_target_name() == "pico")
    br.connect(port_of(board_b), remember=True)
    assert pump(lambda: br.state == "connected" and br.port == port_of(board_b), timeout=10)
    assert br.ports.get(root, "esp") == port_of(board_a)
    assert br.ports.get(root, "pico") == port_of(board_b)


def test_the_detected_board_is_written_into_the_active_entry(u3k, tmp_path: Path) -> None:
    root = make_project(
        tmp_path, [{"name": "esp", "board": "esp32"}, {"name": "pico", "board": "pico"}], port="x"
    )
    br = open_project(u3k, root)
    u3k.run_command("micropython.select_target", {"name": "pico"})
    assert pump(lambda: br.active_target_name() == "pico")
    br.set_board_setting("rp2040")
    cfg = root / ".untitled" / "project.json"

    def written() -> bool:
        data = json.loads(cfg.read_text(encoding="utf-8"))["micropython"]
        return data["targets"][1]["board"] == "rp2040"

    assert pump(written, timeout=5)
    data = json.loads(cfg.read_text(encoding="utf-8"))["micropython"]
    assert data["targets"][0]["board"] == "esp32" and "board" not in data  # no flat key
    assert pump(lambda: br.board_setting() == "rp2040", timeout=5)


def test_files_of_another_target_are_not_checked(u3k, tmp_path: Path) -> None:
    root = make_project(
        tmp_path, [{"name": "esp", "sync_root": "esp"}, {"name": "pico", "sync_root": "pico"}]
    )
    br = open_project(u3k, root)
    esp, pico = root / "esp" / "main.py", root / "pico" / "main.py"
    assert br.in_active_target(esp) and not br.in_active_target(pico)
    seen: list[int] = []
    sub = br.on_target_changed(lambda: seen.append(1))
    u3k.run_command("micropython.select_target", {"name": "pico"})
    assert pump(lambda: br.active_target_name() == "pico")
    assert br.in_active_target(pico) and not br.in_active_target(esp) and seen
    sub.dispose()


def test_an_unknown_target_name_is_reported(u3k, tmp_path: Path) -> None:
    root = make_project(tmp_path, [{"name": "esp"}, {"name": "pico"}])
    br = open_project(u3k, root)
    errors: list[str] = []
    u3k.show_error = errors.append  # type: ignore[method-assign]
    assert u3k.run_command("micropython.select_target", {"name": "nope"})
    assert errors and "nope" in errors[0] and br.active_target_name() == "esp"


def test_switching_is_refused_while_a_program_runs(
    u3k, tmp_path: Path, board_a: FakeBoard, monkeypatch: pytest.MonkeyPatch
) -> None:
    port = port_of(board_a)
    root = make_project(tmp_path, [{"name": "esp", "port": port}, {"name": "pico", "port": port}])
    br = open_project(u3k, root)
    connect(br)
    br.run_source("import time\nwhile True:\n    time.sleep(0.05)\n", None, "loop.py")
    assert pump(lambda: br.running is not None)
    u3k.run_command("micropython.select_target", {"name": "pico"})
    pump(lambda: False, timeout=0.5)
    assert br.active_target_name() == "esp"
    assert "still running" in u3k.status.GetStatusText(0)
    br.interrupt()
    assert pump(lambda: br.running is None, timeout=10)
    u3k.run_command("micropython.select_target", {"name": "pico"})
    assert pump(lambda: br.active_target_name() == "pico")


def test_a_target_without_a_fixed_port_asks_while_connected(
    u3k, tmp_path: Path, board_a: FakeBoard, monkeypatch: pytest.MonkeyPatch
) -> None:
    from untitled3000.ui.micropython import dialogs

    root = make_project(tmp_path, [{"name": "esp", "port": port_of(board_a)}, {"name": "any"}])
    br = open_project(u3k, root)
    connect(br)
    asked: list[str] = []
    answers = [False, True]

    def confirm(parent: Any, message: str, *, action: str = "OK") -> bool:
        asked.append(message)
        return answers.pop(0)

    monkeypatch.setattr(dialogs, "confirm", confirm)
    u3k.run_command("micropython.select_target", {"name": "any"})
    assert pump(lambda: len(asked) == 1)
    assert "no fixed port" in asked[0]
    pump(lambda: False, timeout=0.3)
    assert br.active_target_name() == "esp" and br.connected
    u3k.run_command("micropython.select_target", {"name": "any"})
    assert pump(lambda: br.active_target_name() == "any")
    assert pump(lambda: br.state == "disconnected")


def test_a_pending_reconnect_does_not_follow_the_old_port(
    u3k, tmp_path: Path, board_a: FakeBoard, board_b: FakeBoard
) -> None:
    from untitled3000.core.settings import parse_settings_object

    root = make_project(
        tmp_path,
        [{"name": "esp", "port": port_of(board_a)}, {"name": "pico", "port": port_of(board_b)}],
    )
    br = open_project(u3k, root)
    u3k.app.settings.set_layer(
        "user", parse_settings_object({"micropython": {"reconnect_auto_s": 30}})
    )
    connect(br)
    board_a.unplug()
    assert pump(lambda: br._reconnect is not None, timeout=10)
    u3k.run_command("micropython.select_target", {"name": "pico"})
    assert pump(lambda: br.active_target_name() == "pico")
    assert br._reconnect is None  # nobody keeps dialling the old board
    board_a.plug()
    pump(lambda: False, timeout=2.5)
    assert br.state != "connected"
    connect(br)  # the next connect goes to the new target's board
    assert br.port == port_of(board_b)


def test_board_write_keeps_an_edit_made_meanwhile(u3k, tmp_path: Path) -> None:
    root = make_project(tmp_path, [{"name": "esp", "extra": 1}, {"name": "pico"}])
    br = open_project(u3k, root)
    u3k.run_command("micropython.select_target", {"name": "PICO"})  # a case variant
    assert pump(lambda: br.active_target_name() == "pico")
    cfg = root / ".untitled" / "project.json"
    data = json.loads(cfg.read_text(encoding="utf-8"))
    data["micropython"]["targets"].append({"name": "by_hand", "port": "COM9"})
    cfg.write_text(json.dumps(data), encoding="utf-8")  # the editor's copy is old now
    br.set_board_setting("rp2040")

    def written() -> bool:
        t = json.loads(cfg.read_text(encoding="utf-8"))["micropython"]["targets"]
        return len(t) == 3 and t[1].get("board") == "rp2040"

    assert pump(written, timeout=5)
    t = json.loads(cfg.read_text(encoding="utf-8"))["micropython"]["targets"]
    assert t[0] == {"name": "esp", "extra": 1} and t[2]["port"] == "COM9"
