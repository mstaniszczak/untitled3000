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
from untitled3000.services.micropython.secrets import BOARD_INDEX_FILE, make_board_service
from untitled3000.ui.micropython.dialogs import SecretsEdit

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
    u3k.app.board_secret_service = make_board_service(st, tmp_path / "idx" / BOARD_INDEX_FILE)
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
        lambda parent, values, target, unreadable=(), show=False: SecretsEdit(
            {"WIFI_PASSWORD": PASSWORD, "API_KEY": "abc"}
        ),
    )
    u3k.run_command("micropython.edit_secrets")
    assert pump(lambda: len(store.items) == 2, timeout=5)
    assert not any(PASSWORD in str(p.read_bytes()) for p in root.rglob("*") if p.is_file())
    # the dialog now shows them masked: it gets the stored values
    seen: dict[str, Any] = {}

    def second(
        parent: Any, values: dict[str, str], target: str, unreadable: Any = (), show: bool = False
    ) -> None:
        seen.update(values, _target=target)
        return None

    monkeypatch.setattr(dialogs, "edit_secrets", second)
    u3k.run_command("micropython.edit_secrets")
    assert pump(lambda: "_target" in seen, timeout=5)
    assert seen["WIFI_PASSWORD"] == PASSWORD and seen["_target"] == "default"
    # sync: the plan lists a generated file, the board gets it
    plans: list[Any] = []

    def review(parent: Any, plan: Any, target: str = "") -> set[str]:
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

    u3k.app.board_secret_service = make_board_service(
        FakeStore(unavailable="no keychain on this box"), tmp_path / BOARD_INDEX_FILE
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
    monkeypatch.setattr(dialogs, "review_sync", lambda parent, plan, target="": plans.append(plan))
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


def sync_plans(u3k: Any, monkeypatch: Any) -> list[Any]:
    from untitled3000.ui.micropython import dialogs

    plans: list[Any] = []
    monkeypatch.setattr(
        dialogs,
        "review_sync",
        lambda parent, plan, target="": plans.append(plan) or {i.rel for i in plan.uploads},
    )
    return plans


def test_dialog_validates_values_and_forgets_all(u3k: Any) -> None:
    from untitled3000.ui.micropython import dialogs

    dlg = dialogs.SecretsDialog(u3k, {"A": "one", "B": "two"}, "default", ["LOST"])
    try:
        assert dlg.set_value("C", "x" * 3000) is not None  # over the store's limit
        assert dlg.set_value("C", "a\x00b") is not None  # NUL
        assert "C" not in dlg.changes()
        assert dlg.set_value("LOST", "new") is None  # an unreadable one can be replaced
        assert dlg.changes() == {"LOST": "new"}
        dlg.forget_all(ask=False)
        assert dlg.forgot and dlg.list.GetItemCount() == 0
        assert dlg.changes() == {"A": None, "B": None, "LOST": None}
    finally:
        dlg.Destroy()


def test_forget_all_deletes_every_secret_of_the_target(
    u3k: Any, store: FakeStore, tmp_path: Path, monkeypatch
) -> None:
    from untitled3000.ui.micropython import dialogs

    project(u3k, tmp_path)
    monkeypatch.setattr(dialogs, "edit_secrets", lambda *a: SecretsEdit({"A": "1", "B": "2"}))
    u3k.run_command("micropython.edit_secrets")
    assert pump(lambda: len(store.items) == 2, timeout=5)
    monkeypatch.setattr(dialogs, "edit_secrets", lambda *a: SecretsEdit({}, forget_all=True))
    u3k.run_command("micropython.edit_secrets")
    assert pump(lambda: not store.items, timeout=5)


def test_board_secrets_are_not_in_the_plugin_forget_list(
    u3k: Any, store: FakeStore, tmp_path: Path, monkeypatch
) -> None:
    from untitled3000.ui.micropython import dialogs

    project(u3k, tmp_path)
    monkeypatch.setattr(dialogs, "edit_secrets", lambda *a: SecretsEdit({"A": "1"}))
    u3k.run_command("micropython.edit_secrets")
    assert pump(lambda: len(store.items) == 1, timeout=5)
    from tests.fake_secrets import FakeStore as Fake
    from untitled3000.services.secrets import INDEX_FILE, SecretService

    plugins = SecretService(Fake(), tmp_path / "plugins" / INDEX_FILE)
    assert plugins.saved() == {}
    assert not (tmp_path / "plugins" / INDEX_FILE).exists()


def test_a_partial_read_does_not_update_the_board_file(
    u3k: Any, board: FakeBoard, store: FakeStore, tmp_path: Path, monkeypatch
) -> None:
    from untitled3000.ui.micropython import dialogs

    project(u3k, tmp_path)
    connect(u3k, board)
    monkeypatch.setattr(dialogs, "edit_secrets", lambda *a: SecretsEdit({"A": "1", "B": "2"}))
    u3k.run_command("micropython.edit_secrets")
    assert pump(lambda: len(store.items) == 2, timeout=5)
    board.fs.put("/secrets.py", "A = 'old'\nB = 'old'\n")
    store.items.pop(next(k for k in store.items if k[1].endswith(":B")))
    plans = sync_plans(u3k, monkeypatch)
    u3k.run_command("micropython.sync")
    assert pump(lambda: bool(plans), timeout=10)
    assert "1 of 2 secrets could not be read; secrets.py was not updated" in plans[0].notes
    assert "secrets.py" not in [i.rel for i in plans[0].items]
    assert board.fs.get("/secrets.py") == b"A = 'old'\nB = 'old'\n"


def test_an_invalid_secrets_file_says_so_and_protects_the_guess(
    u3k: Any, board: FakeBoard, store: FakeStore, tmp_path: Path, monkeypatch
) -> None:
    from untitled3000.ui.micropython import dialogs

    project(u3k, tmp_path)
    connect(u3k, board, secrets_file="/secrets.py", sync_delete_remote=True)
    monkeypatch.setattr(dialogs, "edit_secrets", lambda *a: SecretsEdit({"A": "1"}))
    u3k.run_command("micropython.edit_secrets")
    assert pump(lambda: len(store.items) == 1, timeout=5)
    board.fs.put("/secrets.py", "A = 'old'\n")
    plans = sync_plans(u3k, monkeypatch)
    u3k.run_command("micropython.sync")
    assert pump(lambda: bool(plans), timeout=10)
    assert any("micropython.secrets_file '/secrets.py'" in n for n in plans[0].notes)
    assert not any(i.rel == "secrets.py" for i in plans[0].deletes)  # the guess is protected
    assert board.fs.get("/secrets.py") == b"A = 'old'\n"


def test_the_secrets_file_cannot_be_opened_for_editing(
    u3k: Any, board: FakeBoard, tmp_path: Path
) -> None:
    project(u3k, tmp_path)
    board.fs.put("/secrets.py", "A = 'x'\n")
    board.fs.put("/other.py", "B = 1\n")
    connect(u3k, board)
    u3k.run_command("micropython.toggle_device_files")
    pane = u3k.device_files_pane
    assert pump(lambda: "/" in pane.loaded, timeout=5)
    errors: list[str] = []
    u3k.show_error = errors.append
    assert pump(lambda: pane.select("/secrets.py"), timeout=5)
    pane.open_selected()
    assert pump(lambda: bool(errors), timeout=5)
    assert "Edit Secrets" in errors[0]
    pump(lambda: False, timeout=0.5)
    assert (
        u3k.active_view() is None
        or u3k.active_view().buffer.path is None
        or ("secrets" not in u3k.active_view().buffer.path.name)
    )
    assert pump(lambda: pane.select("/other.py"), timeout=5)
    pane.open_selected()  # another file still opens
    assert pump(
        lambda: (
            (v := u3k.active_view()) is not None
            and v.buffer.path is not None
            and v.buffer.path.name == "other.py"
        ),
        timeout=5,
    )


def _warned(u3k: Any, board: FakeBoard, tmp_path: Path, monkeypatch: Any) -> tuple[Path, Path, Any]:
    from untitled3000.core.uris import path_to_uri

    root = project(u3k, tmp_path)
    bad = write(root / "wifi.py", "password = 'abc'\n")
    connect(u3k, board)
    plans = sync_plans(u3k, monkeypatch)
    u3k.run_command("micropython.sync")
    assert pump(lambda: bool(plans), timeout=10)
    pins = u3k.micropython.pins.store
    assert pins.get(path_to_uri(bad))
    return root, bad, pins


def test_password_warnings_go_with_a_failed_plan(
    u3k: Any, board: FakeBoard, store: FakeStore, tmp_path: Path, monkeypatch
) -> None:
    from untitled3000.core.uris import path_to_uri

    root, bad, pins = _warned(u3k, board, tmp_path, monkeypatch)
    write(root / ".untitled" / "project.json", '{"micropython": {"sync_root": "nowhere"}}\n')
    errors: list[str] = []
    monkeypatch.setattr(u3k, "show_error", errors.append)
    u3k.run_command("micropython.sync")
    assert pump(lambda: bool(errors), timeout=10)
    assert not pins.get(path_to_uri(bad))


def test_password_warnings_go_with_a_project_switch(
    u3k: Any, board: FakeBoard, store: FakeStore, tmp_path: Path, monkeypatch
) -> None:
    from untitled3000.core.uris import path_to_uri

    _root, bad, pins = _warned(u3k, board, tmp_path, monkeypatch)
    other = tmp_path / "other"
    other.mkdir()
    u3k.open_folder(other)
    wait_project(u3k)
    u3k.micropython.refresh_board()
    assert pump(lambda: not pins.get(path_to_uri(bad)), timeout=5)


def test_two_targets_each_sync_writes_its_own_secrets(
    u3k: Any, board: FakeBoard, store: FakeStore, tmp_path: Path, monkeypatch
) -> None:
    import json

    from untitled3000.ui.micropython import dialogs

    port = board.test_port  # type: ignore[attr-defined]
    root = tmp_path / "multi"
    write(root / "esp" / "main.py", "print('esp')\n")
    write(root / "pico" / "main.py", "print('pico')\n")
    targets = [
        {"name": "esp", "sync_root": "esp", "port": port},
        {"name": "pico", "sync_root": "pico", "port": port, "device_root": "/app"},
    ]
    write(root / ".untitled" / "project.json", json.dumps({"micropython": {"targets": targets}}))
    u3k.open_folder(root)
    wait_project(u3k)
    br = u3k.micropython
    br.refresh_board()
    assert pump(lambda: br._project_section is not None)
    connect(u3k, board)
    titles: list[tuple[str, bool]] = []

    def edit(
        parent: Any, values: dict[str, str], target: str, unreadable: Any = (), show: bool = False
    ):
        titles.append((target, show))
        return SecretsEdit({"WIFI_PASSWORD": "pw-" + target})

    monkeypatch.setattr(dialogs, "edit_secrets", edit)
    for name in ("esp", "pico"):
        assert pump(lambda: not br.busy, timeout=10)
        u3k.run_command("micropython.select_target", {"name": name})
        assert pump(lambda name=name: br.active_target_name() == name)
        u3k.run_command("micropython.edit_secrets")
        assert pump(lambda name=name: any(t == (name, True) for t in titles), timeout=5)
    assert pump(lambda: len(store.items) == 2, timeout=5)  # one entry per target
    plans = sync_plans(u3k, monkeypatch)
    for name, path in (("esp", "/secrets.py"), ("pico", "/app/secrets.py")):
        # the previous sync may still be finishing; switching while busy is refused
        assert pump(lambda: not br.busy, timeout=10)
        u3k.run_command("micropython.select_target", {"name": name})
        assert pump(lambda name=name: br.active_target_name() == name)
        plans.clear()
        u3k.run_command("micropython.sync")
        assert pump(lambda path=path: board.fs.get(path) is not None, timeout=10)
        assert f"WIFI_PASSWORD = {'pw-' + name!r}".encode() in (board.fs.get(path) or b"")
    other = board.fs.get("/app/secrets.py") or b""
    assert b"pw-esp" not in other and b"pw-pico" in other


def test_no_project_still_refuses_to_edit_the_secrets_file(u3k: Any, board: FakeBoard) -> None:
    board.fs.put("/secrets.py", "A = 'x'\n")
    connect(u3k, board)
    assert u3k.project_root is None
    u3k.run_command("micropython.toggle_device_files")
    pane = u3k.device_files_pane
    assert pump(lambda: "/" in pane.loaded, timeout=5)
    errors: list[str] = []
    u3k.show_error = errors.append
    assert pump(lambda: pane.select("/secrets.py"), timeout=5)
    pane.open_selected()
    assert pump(lambda: bool(errors), timeout=5)
    assert "Edit Secrets" in errors[0]


def test_a_damaged_names_list_is_said_in_the_plan_and_blocks_edits(
    u3k: Any, board: FakeBoard, tmp_path: Path, monkeypatch
) -> None:
    from untitled3000.ui.micropython import dialogs

    project(u3k, tmp_path)
    index = tmp_path / "idx" / BOARD_INDEX_FILE
    index.parent.mkdir()
    index.write_text("{oops", encoding="utf-8")
    u3k.app.board_secret_service = make_board_service(FakeStore(), index)
    connect(u3k, board)
    plans = sync_plans(u3k, monkeypatch)
    u3k.run_command("micropython.sync")
    assert pump(lambda: bool(plans), timeout=10)
    assert any("list of secret names could not be read" in n for n in plans[0].notes)
    infos: list[str] = []
    monkeypatch.setattr(dialogs, "show_info", lambda parent, title, text: infos.append(text))
    u3k.run_command("micropython.edit_secrets")
    assert pump(lambda: bool(infos), timeout=5)
    assert "Nothing was changed" in infos[0]
