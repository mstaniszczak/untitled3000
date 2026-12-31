"""GUI scenarios of the board secrets: the edit dialog (masking, add / replace / delete), a sync
that writes the generated file only to the board, the plan that says so, Problems warnings for a
password in the sources, the download question. The credential store is always a fake."""

from __future__ import annotations

import itertools
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from tests.fake_micropython import FakeBoard
from tests.fake_secrets import FakeStore
from tests.ui.conftest import pump, wait_project
from tests.ui.test_micropython_ui import connect, write
from untitled3000.core import mpy_secrets
from untitled3000.services.micropython import register_fake
from untitled3000.services.secrets import INDEX_FILE, SecretService

_names = itertools.count(1)
PASSWORD = "hunter2-\u2603-pw"


@pytest.fixture
def board() -> Iterator[FakeBoard]:
    b = FakeBoard(files={"/boot.py": ""}, reset_delay=0.2, mpy=6 | 3 << 8)
    b.test_port = f"fake:sec{next(_names)}"  # type: ignore[attr-defined]
    unregister = register_fake(b.test_port.split(":", 1)[1], b)  # type: ignore[attr-defined]
    yield b
    unregister()
    b.close()


@pytest.fixture
def store(u3k: Any, tmp_path: Path) -> FakeStore:
    st = FakeStore()
    u3k.app.plugins._secrets = SecretService(st, tmp_path / "idx" / INDEX_FILE)
    return st


def project(u3k: Any, tmp_path: Path) -> Path:
    root = tmp_path / "demo"
    write(root / "main.py", "import secrets\nprint(secrets.WIFI_PASSWORD)\n")
    write(root / ".untitled" / "project.json", "{}\n")
    u3k.open_folder(root)
    wait_project(u3k)
    return root


def test_dialog_masks_adds_replaces_deletes(u3k: Any) -> None:
    from untitled3000.ui.micropython import dialogs

    dlg = dialogs.SecretsDialog(u3k, {"WIFI_PASSWORD": PASSWORD, "OLD": "x"}, "default")
    try:
        rows = [(dlg.list.GetItemText(i, 0), dlg.list.GetItemText(i, 1)) for i in range(2)]
        assert rows == [("OLD", mpy_secrets.MASK), ("WIFI_PASSWORD", mpy_secrets.MASK + "pw")]
        assert PASSWORD not in "".join(c for r in rows for c in r)
        assert dlg.set_value("API_KEY", "k1") is None
        assert dlg.set_value("bad name", "k") is not None
        dlg.set_value("WIFI_PASSWORD", "new")
        dlg.list.Select(dlg.list.FindItem(-1, "OLD"))
        dlg.delete()
        assert dlg.changes() == {"API_KEY": "k1", "WIFI_PASSWORD": "new", "OLD": None}
    finally:
        dlg.Destroy()


def test_edit_secrets_then_sync_writes_only_to_the_board(
    u3k: Any,
    board: FakeBoard,
    store: FakeStore,
    tmp_path: Path,
    monkeypatch,
) -> None:
    from untitled3000.ui.micropython import dialogs

    root = project(u3k, tmp_path)
    connect(u3k, board)
    monkeypatch.setattr(
        dialogs,
        "edit_secrets",
        lambda parent, values, target: {"WIFI_PASSWORD": PASSWORD, "API_KEY": "abc"},
    )
    u3k.run_command("micropython.edit_secrets")
    assert pump(lambda: len(store.items) == 2, timeout=5)
    assert not any(PASSWORD in str(p.read_bytes()) for p in root.rglob("*") if p.is_file())
    # the dialog now shows them masked: it gets the stored values
    seen: dict[str, Any] = {}

    def second(parent: Any, values: dict[str, str], target: str) -> None:
        seen.update(values, _target=target)
        return None

    monkeypatch.setattr(dialogs, "edit_secrets", second)
    u3k.run_command("micropython.edit_secrets")
    assert pump(lambda: "_target" in seen, timeout=5)
    assert seen["WIFI_PASSWORD"] == PASSWORD and seen["_target"] == "default"
    # sync: the plan lists a generated file, the board gets it
    plans: list[Any] = []

    def review(parent: Any, plan: Any) -> set[str]:
        plans.append(plan)
        return {i.rel for i in plan.uploads}

    monkeypatch.setattr(dialogs, "review_sync", review)
    u3k.run_command("micropython.sync")
    assert pump(lambda: board.fs.get("/secrets.py") is not None, timeout=10)
    item = next(i for i in plans[0].items if i.rel == "secrets.py")
    assert item.generated == "generated, 2 values" and item.local_path is None
    body = (board.fs.get("/secrets.py") or b"").decode("utf-8")
    assert f"WIFI_PASSWORD = {PASSWORD!r}" in body and "API_KEY = 'abc'" in body
    assert not (root / "secrets.py").exists()
    assert not any(b"hunter2" in p.read_bytes() for p in root.rglob("*") if p.is_file())


def test_no_credential_store_says_so_and_changes_nothing(
    u3k: Any, tmp_path: Path, monkeypatch
) -> None:
    from untitled3000.ui.micropython import dialogs

    u3k.app.plugins._secrets = SecretService(
        FakeStore(unavailable="no keychain on this box"), tmp_path / INDEX_FILE
    )
    project(u3k, tmp_path)
    infos: list[str] = []
    monkeypatch.setattr(dialogs, "show_info", lambda parent, title, text: infos.append(text))
    monkeypatch.setattr(dialogs, "edit_secrets", lambda *a: pytest.fail("the dialog must not open"))
    u3k.run_command("micropython.edit_secrets")
    assert pump(lambda: bool(infos), timeout=5)
    assert "no keychain on this box" in infos[0] and "Nothing was changed" in infos[0]


def test_sync_warns_about_a_password_in_the_sources(
    u3k: Any,
    board: FakeBoard,
    store: FakeStore,
    tmp_path: Path,
    monkeypatch,
) -> None:
    from untitled3000.core.uris import path_to_uri
    from untitled3000.ui.micropython import dialogs

    root = project(u3k, tmp_path)
    bad = write(root / "wifi.py", "password = 'abc'\nssid = 'home'\n")
    connect(u3k, board)
    plans: list[Any] = []
    monkeypatch.setattr(dialogs, "review_sync", lambda parent, plan: plans.append(plan))
    u3k.run_command("micropython.sync")
    assert pump(lambda: bool(plans), timeout=10)
    assert any("wifi.py looks like it holds a password" in n for n in plans[0].notes)
    store_ = u3k.micropython.pins.store
    diags = store_.get(path_to_uri(bad))
    assert [(d.start.line, d.source, d.severity.name) for d in diags] == [
        (0, "micropython", "WARNING")
    ]


def test_downloading_the_secrets_file_into_the_project_asks_first(
    u3k: Any,
    board: FakeBoard,
    tmp_path: Path,
    monkeypatch,
) -> None:
    from untitled3000.ui.micropython import dialogs

    root = project(u3k, tmp_path)
    board.fs.put("/secrets.py", "WIFI_PASSWORD = 'x'\n")
    connect(u3k, board)
    u3k.run_command("micropython.toggle_device_files")
    pane = u3k.device_files_pane
    assert pump(lambda: "/" in pane.loaded, timeout=5)
    asked: list[str] = []
    answers = iter([False, True])
    monkeypatch.setattr(
        dialogs, "confirm", lambda parent, msg, action="": asked.append(msg) or next(answers)
    )
    target = root / "secrets.py"
    monkeypatch.setattr(dialogs, "choose_save_path", lambda parent, name, d: target)
    assert pump(lambda: pane.select("/secrets.py"), timeout=5)
    pane.download_selected()
    assert pump(lambda: bool(asked), timeout=5)
    assert "holds your secrets" in asked[0]
    pump(lambda: False, timeout=0.5)
    assert not target.exists()  # said no
    pane.download_selected()
    assert pump(lambda: target.exists(), timeout=5)
    # another file, or the same one outside the project: no question
    asked.clear()
    other = tmp_path / "elsewhere" / "secrets.py"
    monkeypatch.setattr(dialogs, "choose_save_path", lambda parent, name, d: other)
    pane.download_selected()
    assert pump(lambda: other.exists(), timeout=5)
    assert asked == []
