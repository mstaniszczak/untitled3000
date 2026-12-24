"""GUI scenarios of the MicroPython import check: squiggles and Problems rows for imports the
board / lib/ / the project cannot satisfy, fallback idioms, the setting, the "Install ... with
mip" quick fix against a fake package site, the board's module list (fake board). No network,
no real board.

(Run them with ``uv run pytest tests/ui/test_micropython_imports_ui.py -m gui``.)"""

from __future__ import annotations

import asyncio
import itertools
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from tests.fake_micropython import FakeBoard
from tests.fake_mip_site import FakeSite
from tests.ui.conftest import pump, wait_project
from untitled3000.core.settings import parse_settings_object
from untitled3000.services.micropython import mip, register_fake
from untitled3000.ui.lsp.bridge import view_uri
from untitled3000.ui.micropython.imports import SERVER

BOARD = frozenset({"machine", "time", "json", "os", "sys", "asyncio"})
SOURCE = (
    "import machine\n"
    "import requests\n"
    "import aioble\n"
    "try:\n    import ujson\nexcept ImportError:\n    ujson = None\n"
)
_names = itertools.count(1)


@pytest.fixture(autouse=True)
def _fresh_index() -> Iterator[None]:
    mip._SHARED_CACHE.by_url.clear()
    yield
    mip._SHARED_CACHE.by_url.clear()


@pytest.fixture
def site() -> FakeSite:
    s = FakeSite()
    s.add_index(["aioble", "requests"])
    s.add_package("aioble", {"aioble/__init__.py": b"X = 1\n"}, flavour="py", version="0.6.3")
    return s


@pytest.fixture(autouse=True)
def _no_dialogs(monkeypatch: pytest.MonkeyPatch) -> None:
    from untitled3000.ui.micropython import dialogs

    monkeypatch.setattr(dialogs, "show_text", lambda parent, title, text: None)  # modal


@pytest.fixture
def project(u3k: Any, site: FakeSite, tmp_path: Path) -> Path:
    root = tmp_path / "demo"
    (root / ".untitled").mkdir(parents=True)
    (root / ".untitled" / "project.json").write_text(
        '{"micropython": {"sync_root": "firmware"}}\n', encoding="utf-8"
    )
    (root / "firmware").mkdir()
    u3k.open_folder(root)
    wait_project(u3k)
    u3k.micropython.packages().http = site
    return root


def write(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content.encode("utf-8"))
    return path


def open_view(frame: Any, path: Path) -> Any:
    frame.open_file(path)
    assert pump(lambda: frame.find_view(path) is not None)
    return frame.find_view(path)


def found(frame: Any, view: Any) -> list[Any]:
    store = frame.micropython.pins.store
    return [d for d in store.get(view_uri(view)) if d.server == SERVER]


def tops(frame: Any, view: Any) -> list[str]:
    return [str(d.raw["top"]) for d in found(frame, view)]


def set_modules(frame: Any, names: frozenset[str] | None = BOARD) -> None:
    frame.micropython.set_board_modules("ESP32_GENERIC v1.29.0", names)


def test_unknown_imports_are_warnings_against_the_board_list(u3k, project: Path) -> None:
    set_modules(u3k)
    view = open_view(u3k, write(project / "firmware" / "main.py", SOURCE))
    assert pump(lambda: tops(u3k, view) == ["requests", "aioble"], timeout=8)
    d = found(u3k, view)[0]
    assert d.source == "micropython" and d.severity.name == "WARNING" and d.range.start.line == 1
    assert "ESP32_GENERIC v1.29.0" in d.message and "requests" in d.message
    pane = u3k.problems
    pane.ensure_built()
    assert pump(lambda: len(pane.rows) == 2)  # Problems lists them, with the pin checks' store


def test_without_a_board_list_the_result_is_approximate_hints(u3k, project: Path) -> None:
    view = open_view(u3k, write(project / "firmware" / "main.py", SOURCE))
    assert pump(lambda: tops(u3k, view) == ["requests", "aioble"], timeout=8)
    d = found(u3k, view)[0]
    assert d.severity.name == "HINT" and "approximate" in d.message
    set_modules(u3k)  # a board list arrives: judged by it, as warnings
    assert pump(lambda: all(x.severity.name == "WARNING" for x in found(u3k, view)), timeout=8)


def test_local_modules_and_other_places(u3k, project: Path) -> None:
    write(project / "firmware" / "lib" / "requests.py", "")
    write(project / "firmware" / "drivers" / "__init__.py", "")
    write(project / "shared.py", "")
    set_modules(u3k)
    text = "import requests, drivers, shared, aioble\n"
    view = open_view(u3k, write(project / "firmware" / "app.py", text))
    # only what reaches the board counts: shared.py lies beside the sync root, not in it
    assert pump(lambda: tops(u3k, view) == ["shared", "aioble"], timeout=8)


def test_board_list_serves_only_files_of_its_own_port(u3k, project: Path) -> None:
    u3k.micropython.set_board_modules("ESP32 v1.29.0", frozenset({"machine", "esp32"}), "esp32")
    other = "# board: rp2040\nimport rp2\nimport esp32\n"
    view = open_view(u3k, write(project / "firmware" / "pico.py", other))
    assert pump(lambda: tops(u3k, view) == ["esp32"], timeout=8)  # the approximate rp2 list
    assert found(u3k, view)[0].severity.name == "HINT"
    plain = open_view(u3k, write(project / "firmware" / "plain.py", "import rp2\nimport esp32\n"))
    assert pump(lambda: tops(u3k, plain) == ["rp2"], timeout=8)  # no board of its own: the list
    assert found(u3k, plain)[0].severity.name == "WARNING"


def _plain_project(u3k: Any, tmp_path: Path, config: str | None) -> Path:
    root = tmp_path / "plainproj"
    root.mkdir()
    if config is not None:
        write(root / ".untitled" / "project.json", config)
    u3k.open_folder(root)
    wait_project(u3k)
    return root


def test_a_cpython_project_is_left_alone(u3k, tmp_path: Path) -> None:
    root = _plain_project(u3k, tmp_path, None)
    view = open_view(u3k, write(root / "tool.py", "import nothing_here\n"))
    assert not pump(lambda: bool(found(u3k, view)), timeout=1.5)


def test_a_section_without_sync_root_needs_the_micropython_signal(u3k, tmp_path: Path) -> None:
    root = _plain_project(u3k, tmp_path, '{"micropython": {"port": "COM3"}}')
    bad = "import nothing_here\n"
    by_machine = open_view(u3k, write(root / "app.py", "import machine\n" + bad))
    by_comment = open_view(u3k, write(root / "pico.py", "# board: rp2040\n" + bad))
    host = open_view(u3k, write(root / "tools" / "host.py", bad))
    venv = open_view(u3k, write(root / ".venv" / "lib" / "x.py", "import machine\n" + bad))
    stubs = open_view(u3k, write(root / "typings" / "machine.pyi", "import machine\n" + bad))
    assert pump(lambda: tops(u3k, by_machine) == ["nothing_here"], timeout=8)
    assert pump(lambda: tops(u3k, by_comment) == ["nothing_here"], timeout=8)
    for skipped in (host, venv, stubs):  # no signal / sync_exclude / a stub file
        assert found(u3k, skipped) == []
    assert not pump(lambda: any(found(u3k, v) for v in (host, venv, stubs)), timeout=1.5)


def test_project_exclude_rules_are_the_syncs(u3k, tmp_path: Path) -> None:
    config = '{"exclude": ["scratch/"], "micropython": {"sync_root": "src"}}'
    root = _plain_project(u3k, tmp_path, config)
    kept = open_view(u3k, write(root / "src" / "a.py", "import nothing_here\n"))
    skipped = open_view(u3k, write(root / "src" / "scratch" / "b.py", "import nothing_here\n"))
    assert pump(lambda: tops(u3k, kept) == ["nothing_here"], timeout=8)
    assert not pump(lambda: bool(found(u3k, skipped)), timeout=1.5)


def test_files_outside_the_sync_root_are_not_checked(u3k, project: Path) -> None:
    set_modules(u3k)
    inside = open_view(u3k, write(project / "firmware" / "a.py", "import nothing_here\n"))
    outside = open_view(u3k, write(project / "tools" / "b.py", "import nothing_here\n"))
    assert pump(lambda: tops(u3k, inside) == ["nothing_here"], timeout=8)
    assert not pump(lambda: bool(found(u3k, outside)), timeout=1.5)


def test_setting_off_clears_and_stops(u3k, project: Path) -> None:
    set_modules(u3k)
    view = open_view(u3k, write(project / "firmware" / "main.py", SOURCE))
    assert pump(lambda: len(found(u3k, view)) == 2, timeout=8)
    u3k.app.settings.set_layer(
        "user", parse_settings_object({"micropython": {"check_imports": False}})
    )
    assert pump(lambda: found(u3k, view) == [], timeout=5)
    view.SetText(SOURCE + "import more_missing\n")
    assert not pump(lambda: bool(found(u3k, view)), timeout=1.5)  # nothing runs
    u3k.app.settings.set_layer("user", parse_settings_object({"micropython": {}}))
    assert pump(lambda: len(found(u3k, view)) == 3, timeout=8)


def test_pin_diagnostics_and_import_diagnostics_live_side_by_side(u3k, project: Path) -> None:
    set_modules(u3k)
    text = "import machine\nimport nothing_here\nfrom machine import Pin\np = Pin(6, Pin.OUT)\n"
    view = open_view(u3k, write(project / "firmware" / "m.py", text))
    store = u3k.micropython.pins.store
    assert pump(
        lambda: {str(d.code) for d in store.get(view_uri(view))} == {"flash", "unknown-import"},
        timeout=8,
    )
    view.SetText("import machine\nimport nothing_here\n")  # the pin problem goes, not the import
    assert pump(lambda: {str(d.code) for d in store.get(view_uri(view))} == {"unknown-import"})


def _run_code_actions(frame: Any, view: Any, word: str) -> list[str]:
    start = view.GetText().index(word)
    view.GotoPos(start + 1)
    assert frame.run_command("lsp.code_actions")
    qp = frame.quick_panel()
    assert pump(lambda: qp.IsShown(), timeout=5)
    return [str(it.text) for it in qp.items]


def _accept(frame: Any, text: str) -> None:
    qp = frame.quick_panel()
    assert pump(lambda: any(it.text == text for it in qp.items), timeout=3)
    qp.input.SetValue(text)
    assert pump(lambda: (it := qp.selected_item()) is not None and it.text == text)
    qp._accept()


def test_quick_fix_searches_the_index_then_installs(u3k, project: Path, site: FakeSite) -> None:
    set_modules(u3k)
    view = open_view(u3k, write(project / "firmware" / "main.py", SOURCE))
    assert pump(lambda: "aioble" in tops(u3k, view), timeout=8)
    titles = _run_code_actions(u3k, view, "aioble")
    assert 'Search the package index for "aioble"…' in titles  # the index was never fetched
    assert site.requests == []  # deciding a diagnostic downloaded nothing
    _accept(u3k, 'Search the package index for "aioble"…')
    qp = u3k.quick_panel()  # now the install_package picker is up
    assert pump(lambda: any(it.payload == "aioble" for it in qp.items), timeout=8)
    qp.input.SetValue("aiob")
    assert pump(lambda: (it := qp.selected_item()) is not None and it.payload == "aioble")
    qp._accept()
    assert pump(lambda: (project / "firmware" / "lib" / "aioble" / "__init__.py").is_file(), 10)
    assert pump(lambda: "aioble" not in tops(u3k, view), timeout=8)  # rechecked after install
    assert "requests" in tops(u3k, view)


def test_quick_fix_installs_directly_when_the_index_is_known(
    u3k, project: Path, site: FakeSite
) -> None:
    set_modules(u3k)
    view = open_view(u3k, write(project / "firmware" / "main.py", SOURCE))
    assert pump(lambda: len(found(u3k, view)) == 2, timeout=8)
    from untitled3000.services.micropython.mip import find_in_index

    asyncio.run(find_in_index("aioble", http=site))  # an earlier fetch in the session
    titles = _run_code_actions(u3k, view, "aioble")
    assert "Install aioble with mip" in titles
    _accept(u3k, "Install aioble with mip")
    assert pump(lambda: (project / "firmware" / "lib" / "aioble" / "__init__.py").is_file(), 10)
    assert pump(lambda: tops(u3k, view) == ["requests"], timeout=8)


def test_fallback_import_has_no_fix_and_no_squiggle(u3k, project: Path) -> None:
    set_modules(u3k)
    text = "try:\n    import requests\nexcept ImportError:\n    requests = None\n"
    view = open_view(u3k, write(project / "firmware" / "f.py", text))
    assert not pump(lambda: bool(found(u3k, view)), timeout=1.5)
    assert u3k.micropython.imports.code_actions(view, 0, view.GetLength()) == []


@pytest.fixture
def board() -> Iterator[FakeBoard]:
    b = FakeBoard(files={"/boot.py": ""}, reset_delay=0.2)
    b.test_port = f"fake:imp{next(_names)}"  # type: ignore[attr-defined]
    unregister = register_fake(b.test_port.split(":", 1)[1], b)  # type: ignore[attr-defined]
    yield b
    unregister()
    b.close()


def test_read_board_modules_from_the_fake_board(u3k, project: Path, board: FakeBoard) -> None:
    frame = u3k
    frame.app.settings.set_layer(
        "user",
        parse_settings_object(
            {"micropython": {"port": board.test_port, "reconnect_auto_s": 0}}  # type: ignore[attr-defined]
        ),
    )
    view = open_view(
        frame,
        write(project / "firmware" / "main.py", "# board: rp2040\nimport rp2\nimport esp32\n"),
    )
    assert pump(lambda: tops(frame, view) == ["esp32"], timeout=8)  # approximate: the rp2 list
    assert frame.run_command("micropython.connect")
    br = frame.micropython
    assert pump(lambda: br.state == "connected" and not br.busy, timeout=10)
    assert br.board_modules is None  # connecting never asks for the list
    assert not [c for c in board.executed if "help(" in c or "_u3k_p(" in c]  # nothing sent
    assert frame.run_command("micropython.read_board_modules")
    assert pump(lambda: any("help(" in c for c in board.executed), timeout=10)
    assert pump(lambda: br.board_modules is not None, timeout=10)
    label, names, port = frame.micropython.board_modules
    assert port == "rp2"
    assert "RP2040" in label and {"machine", "rp2"} <= names
    assert pump(lambda: all(d.severity.name == "WARNING" for d in found(frame, view)), timeout=8)
    assert tops(frame, view) == ["esp32"]
    assert "Raspberry Pi Pico" in found(frame, view)[0].message
    # after a disconnect the list stays; a later connect finds it in the stored copy
    br.disconnect()
    assert pump(lambda: br.state == "disconnected", timeout=5)
    br.set_board_modules("", None)
    assert frame.run_command("micropython.connect")
    assert pump(lambda: br.state == "connected" and not br.busy, timeout=10)
    assert pump(lambda: br.board_modules is not None, timeout=8)
