"""Scenario tests of mounting the project folder on the board: the commands' enabled state,
the status marker, Run importing from the PC, two targets (the active target's root), the
marker going away on unmount / disconnect."""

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


@pytest.fixture
def board() -> Iterator[FakeBoard]:
    b = FakeBoard(files={"/boot.py": ""}, reset_delay=0.2, mpy=6 | 3 << 8)
    b.test_port = f"fake:mt{next(_names)}"  # type: ignore[attr-defined]
    unregister = register_fake(b.test_port.split(":", 1)[1], b)  # type: ignore[attr-defined]
    yield b
    unregister()
    b.close()


def make_project(tmp_path: Path, board: FakeBoard, targets: list[Any] | None = None) -> Path:
    root = tmp_path / "proj"
    (root / ".untitled").mkdir(parents=True)
    (root / "esp").mkdir()
    (root / "pico").mkdir()
    (root / "esp" / "helper.py").write_bytes(b"NAME = 'from esp'\n")
    (root / "pico" / "helper.py").write_bytes(b"NAME = 'from pico'\n")
    (root / "main.py").write_bytes(b"import helper\nprint('got', helper.NAME)\n")
    body: dict[str, Any] = {"port": board.test_port}  # type: ignore[attr-defined]
    if targets is not None:
        body["targets"] = targets
    (root / ".untitled" / "project.json").write_text(
        json.dumps({"micropython": body}), encoding="utf-8"
    )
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
    assert pump(lambda: br._project_section is not None)
    return br


def enabled(u3k: Any, command: str) -> bool:
    info = next(c for c in u3k.app.registry.all() if c.id == command)
    return bool(info.is_enabled is None or info.is_enabled(u3k.command_context()))


def field(u3k: Any) -> str:
    return u3k.ext.status._texts["mount"]


def connect(u3k: Any, br: Any) -> None:
    assert u3k.run_command("micropython.connect")
    assert pump(lambda: br.state == "connected" and not br.busy, timeout=10), br.state


def test_commands_follow_the_connection_and_the_marker_follows_the_mount(
    u3k, tmp_path: Path, board: FakeBoard
) -> None:
    br = open_project(u3k, make_project(tmp_path, board))
    assert not enabled(u3k, "micropython.mount") and not enabled(u3k, "micropython.unmount")
    connect(u3k, br)
    assert enabled(u3k, "micropython.mount") and not enabled(u3k, "micropython.unmount")
    assert field(u3k) == ""
    assert u3k.run_command("micropython.mount")
    assert pump(lambda: br.mounted and not br.busy, timeout=10)
    assert field(u3k) == "⛓ mounted: proj"
    assert "/remote" in board.fs.mounts
    assert not enabled(u3k, "micropython.mount") and enabled(u3k, "micropython.unmount")
    assert u3k.run_command("micropython.unmount")
    assert pump(lambda: not br.mounted and not br.busy, timeout=10)
    assert field(u3k) == "" and not board.fs.mounts


def test_run_imports_from_the_pc_and_disconnect_clears_the_marker(
    u3k, tmp_path: Path, board: FakeBoard
) -> None:
    root = make_project(tmp_path, board)
    (root / "helper.py").write_bytes(b"NAME = 'from root'\n")
    br = open_project(u3k, root)
    connect(u3k, br)
    u3k.run_command("micropython.mount")
    assert pump(lambda: br.mounted and not br.busy, timeout=10)
    main = root / "main.py"
    u3k.open_file(main)
    assert pump(lambda: u3k.find_view(main) is not None)
    u3k.run_command("micropython.run_current_file")
    assert pump(lambda: "got from root" in u3k.repl_pane.term.text(), timeout=10), (
        u3k.repl_pane.term.text()
    )
    assert pump(lambda: br.running is None)
    assert "/helper.py" not in board.fs.snapshot()  # nothing was copied
    u3k.run_command("micropython.disconnect")
    assert pump(lambda: not br.mounted and field(u3k) == "", timeout=10)


def test_two_targets_mount_the_active_targets_root(u3k, tmp_path: Path, board: FakeBoard) -> None:
    port = board.test_port  # type: ignore[attr-defined]
    root = make_project(
        tmp_path,
        board,
        [
            {"name": "esp", "sync_root": "esp", "port": port},
            {"name": "pico", "sync_root": "pico", "port": port},
        ],
    )
    br = open_project(u3k, root)
    br.select_target("pico")
    assert pump(lambda: br.active_target_name() == "pico")
    connect(u3k, br)
    u3k.run_command("micropython.mount")
    assert pump(lambda: br.mounted and not br.busy, timeout=10)
    assert br.mount_event.root == str(root / "pico")
    assert field(u3k) == "⛓ mounted: pico · pico"
    assert "/remote" in board.fs.mounts
