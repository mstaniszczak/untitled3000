"""Board secrets on a fake credential store and the fake board: values only in the store,
the generated file only on the board, never in the project, the plan, the logs or reprs."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest
from mpy_helpers import make_session, run
from tests.fake_micropython import FakeBoard
from tests.fake_secrets import FakeStore

from untitled3000.core import mpy_secrets
from untitled3000.platform.secrets import SecretStoreError
from untitled3000.services.micropython.secrets import BoardSecrets, Generated, make_board_service
from untitled3000.services.secrets import SecretService

PASSWORD = "S3cr3t-hunter2-\u2603"


def make(tmp_path: Path, store: FakeStore | None = None, target: str = "default") -> BoardSecrets:
    service = make_board_service(store or FakeStore(), tmp_path / "idx" / "board-secrets.json")
    return BoardSecrets(service, tmp_path / "project", target)


def test_set_get_delete_and_names(tmp_path: Path) -> None:
    store = FakeStore()
    bs = make(tmp_path, store)
    bs.set("WIFI_PASSWORD", PASSWORD)
    bs.set("API_KEY", "k")
    assert bs.names() == ["API_KEY", "WIFI_PASSWORD"]
    assert bs.get("WIFI_PASSWORD") == PASSWORD
    assert bs.read().values == {"WIFI_PASSWORD": PASSWORD, "API_KEY": "k"}
    assert bs.delete("API_KEY") and not bs.delete("API_KEY")
    assert bs.names() == ["WIFI_PASSWORD"]
    # the store keys carry no project path or name
    assert all("project" not in account for _svc, account in store.items)
    # a namespace of its own: not the plugins' service name, account prefix or index file
    assert {svc for svc, _acc in store.items} == {"untitled3000.board"}
    assert all(acc.startswith("board/") for _svc, acc in store.items)
    assert (tmp_path / "idx" / "board-secrets.json").exists()
    assert not (tmp_path / "idx" / "plugin-secrets.json").exists()


def test_scopes_do_not_mix(tmp_path: Path) -> None:
    store = FakeStore()
    a = make(tmp_path, store, "default")
    b = make(tmp_path, store, "other")
    a.set("X", "1")
    assert b.names() == [] and b.get("X") is None
    b.set("X", "2")
    assert a.get("X") == "1" and b.get("X") == "2"


def test_bad_name_and_unavailable_store(tmp_path: Path) -> None:
    bs = make(tmp_path)
    with pytest.raises(ValueError):
        bs.set("not a name", "x")
    off = make(tmp_path, FakeStore(unavailable="no keychain here"))
    assert off.unavailable() == "no keychain here"
    with pytest.raises(SecretStoreError):
        off.set("X", "1")
    assert off.read().values == {} and off.generated_file("secrets.py").file is None


def test_generated_file_and_label(tmp_path: Path) -> None:
    bs = make(tmp_path)
    assert bs.generated_file("secrets.py") == Generated()
    bs.set("WIFI_PASSWORD", PASSWORD)
    one = bs.generated_file("secrets.py").file
    assert one is not None and one.label == "generated, 1 value"
    bs.set("B", "x")
    two = bs.generated_file("secrets.py").file
    assert two is not None and two.label == "generated, 2 values"
    assert PASSWORD not in repr(two) and PASSWORD not in repr(bs.service)


def test_values_never_in_log_records(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    store = FakeStore()
    bs = make(tmp_path, store)
    bs.set("WIFI_PASSWORD", PASSWORD)
    store.fail = RuntimeError(PASSWORD)  # an unexpected store error that carries the value
    assert bs.read().values == {}
    store.fail = RuntimeError(PASSWORD)
    with pytest.raises(SecretStoreError) as err:
        bs.get("WIFI_PASSWORD")
    assert PASSWORD not in str(err.value) and err.value.__cause__ is None
    assert PASSWORD not in caplog.text
    assert all(PASSWORD not in r.getMessage() for r in caplog.records)


def _project(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / "main.py").write_bytes(b"import secrets\nprint(secrets.WIFI_PASSWORD)\n")


def test_sync_writes_the_generated_file_only_to_the_board(board: FakeBoard, tmp_path: Path) -> None:
    root = tmp_path / "project"
    _project(root)
    bs = make(tmp_path)
    bs.set("WIFI_PASSWORD", PASSWORD)
    before = sorted(p.name for p in root.rglob("*"))

    async def main() -> None:
        s = make_session(board)
        await s.connect()
        gen = bs.generated_file("secrets.py").file
        plan = await s.plan_sync(root, excludes=["*.md"], generated=gen, protect=None)
        item = next(i for i in plan.items if i.rel == "secrets.py")
        assert item.action == "upload" and item.local_path is None
        assert item.generated == "generated, 1 value"
        assert PASSWORD not in repr(plan) and PASSWORD not in repr(item)
        result = await s.apply_sync(plan)
        assert result.ok and "secrets.py" in result.uploaded
        assert PASSWORD not in repr(result)
        on_board = board.fs.get("/secrets.py")
        assert on_board is not None and PASSWORD in on_board.decode("utf-8")
        again = await s.plan_sync(root, excludes=["*.md"], generated=gen)
        assert next(i for i in again.items if i.rel == "secrets.py").action == "unchanged"
        # a changed value is an upload again
        bs.set("WIFI_PASSWORD", PASSWORD + "2")
        changed = await s.plan_sync(root, generated=bs.generated_file("secrets.py").file)
        assert next(i for i in changed.items if i.rel == "secrets.py").action == "upload"
        await s.disconnect()

    run(main())
    assert sorted(p.name for p in root.rglob("*")) == before  # nothing new in the project
    assert not (root / "secrets.py").exists()
    assert not list((root / ".untitled").glob("**/*")) if (root / ".untitled").exists() else True


def test_generated_wins_over_a_local_file_and_plan_says_so(
    board: FakeBoard, tmp_path: Path
) -> None:
    root = tmp_path / "project"
    _project(root)
    (root / "secrets.py").write_bytes(b"WIFI_PASSWORD = 'local'\n")
    bs = make(tmp_path)
    bs.set("WIFI_PASSWORD", PASSWORD)

    async def main() -> None:
        s = make_session(board)
        await s.connect()
        plan = await s.plan_sync(root, generated=bs.generated_file("secrets.py").file)
        assert any("replaces the local file" in n for n in plan.notes)
        assert [i.rel for i in plan.items].count("secrets.py") == 1
        await s.apply_sync(plan)
        assert b"local" not in (board.fs.get("/secrets.py") or b"")
        await s.disconnect()

    run(main())
    assert (root / "secrets.py").read_bytes() == b"WIFI_PASSWORD = 'local'\n"  # untouched


def test_no_secrets_leaves_the_board_file_alone_even_with_delete(
    board: FakeBoard, tmp_path: Path
) -> None:
    root = tmp_path / "project"
    _project(root)
    board.fs.put("/secrets.py", "OLD = 'x'\n")

    async def main() -> None:
        s = make_session(board)
        await s.connect()
        plan = await s.plan_sync(root, delete_remote=True, generated=None, protect="secrets.py")
        assert "secrets.py" not in [i.rel for i in plan.deletes]
        await s.apply_sync(plan)
        assert board.fs.get("/secrets.py") == b"OLD = 'x'\n"
        await s.disconnect()

    run(main())


def test_scan_notes_in_the_plan(board: FakeBoard, tmp_path: Path) -> None:
    root = tmp_path / "project"
    _project(root)
    (root / "wifi.py").write_bytes(b"password = 'abc'\n")
    (root / "ok.py").write_bytes(b"password = 'abc'  # mpy: allow-secret\n")

    async def main() -> None:
        s = make_session(board)
        await s.connect()
        plan = await s.plan_sync(root, scan_secrets=True)
        assert [f.rel for f in plan.secret_files] == ["wifi.py"]
        assert plan.notes == (
            "wifi.py looks like it holds a password; use MicroPython: Edit Secrets",
        )
        assert "abc" not in repr(plan.notes)
        quiet = await s.plan_sync(root)
        assert quiet.notes == () and quiet.secret_files == ()
        await s.disconnect()

    run(main())


def test_default_setting_and_target() -> None:
    from untitled3000.services.micropython import target_from

    t = target_from(lambda _k, d: d)
    assert t.secrets_file == "secrets.py" and mpy_secrets.valid_device_file(t.secrets_file)


# -- partial reads, the namespace, the scan's notes ---------------------------------------------
def test_a_partial_read_writes_nothing(tmp_path: Path) -> None:
    store = FakeStore()
    bs = make(tmp_path, store)
    bs.set("A", "1")
    bs.set("B", "2")
    store.items.pop(next(k for k in store.items if k[1].endswith(":B")))  # a missing entry
    found = bs.read()
    assert found.values == {"A": "1"} and found.unreadable == ("B",) and not found.complete
    res = bs.generated_file("secrets.py")
    assert res.file is None
    assert res.note == "1 of 2 secrets could not be read; secrets.py was not updated"
    store.fail = RuntimeError("cancelled unlock")
    assert bs.generated_file("secrets.py").file is None  # a store error on one read


def test_an_unavailable_store_with_names_is_not_silent(tmp_path: Path) -> None:
    store = FakeStore()
    bs = make(tmp_path, store)
    bs.set("A", "1")
    store.unavailable = "keychain locked"
    bs2 = BoardSecrets(
        make_board_service(store, tmp_path / "idx" / "board-secrets.json"),
        tmp_path / "project",
        "default",
    )
    res = bs2.generated_file("secrets.py")
    assert res.file is None and res.note is not None
    assert "1 of 1 secrets could not be read (keychain locked)" in res.note


def test_a_refused_set_is_not_kept_in_memory(tmp_path: Path) -> None:
    store = FakeStore()
    bs = make(tmp_path, store)
    store.fail = SecretStoreError("refused")
    with pytest.raises(SecretStoreError):
        bs.set("A", "1")
    assert bs.names() == []
    assert bs.get("A") is None


def test_apply_reports_each_failure_and_keeps_going(tmp_path: Path) -> None:
    store = FakeStore()
    bs = make(tmp_path, store)
    bs.set("OLD", "x")
    store.fail = SecretStoreError("denied")
    failed = bs.apply({"A": "1", "B": "2", "OLD": None, "C": "x" * 5000})
    assert list(failed) == ["A", "C"] and failed["A"] == "denied"
    assert bs.names() == ["B"]  # B stored, OLD deleted
    assert "x" * 100 not in "".join(failed.values())
    assert bs.forget_all() == {} and bs.names() == []


def test_not_listed_with_the_plugins_secrets(tmp_path: Path) -> None:
    from untitled3000.core.secrets_naming import parse_index

    store = FakeStore()
    bs = make(tmp_path, store)
    bs.set("A", "1")
    plugins = SecretService(store, tmp_path / "idx" / "plugin-secrets.json")
    assert plugins.saved() == {} and plugins.get("board", "x:A") is None
    assert parse_index({"version": 1, "plugins": {"board": []}}) == {}


def test_scan_notes_for_bom_unparsable_and_oversize(board: FakeBoard, tmp_path: Path) -> None:
    root = tmp_path / "project"
    _project(root)
    (root / "bom.py").write_bytes(b"\xef\xbb\xbfpassword = 'abc'\n")
    (root / "bad.py").write_bytes(b"def (:\n")

    async def main() -> None:
        s = make_session(board)
        await s.connect()
        plan = await s.plan_sync(root, scan_secrets=True)
        assert [f.rel for f in plan.secret_files] == ["bom.py"]
        assert "bad.py was not checked for passwords (does not parse)" in plan.notes
        await s.disconnect()

    run(main())


def test_generated_file_conflicts_like_a_normal_file(board: FakeBoard, tmp_path: Path) -> None:
    root = tmp_path / "project"
    _project(root)
    board.fs.put("/data", "a file where a folder is needed\n")
    bs = make(tmp_path)
    bs.set("A", "1")

    async def main() -> None:
        s = make_session(board)
        await s.connect()
        plan = await s.plan_sync(root, generated=bs.generated_file("data/secrets.py").file)
        item = next(i for i in plan.items if i.rel == "data/secrets.py")
        assert item.action == "conflict" and item.data is None and item.local_path is None
        board.fs.put("/secrets.py/x", "dir where the file goes\n")
        plan = await s.plan_sync(root, generated=bs.generated_file("secrets.py").file)
        assert next(i for i in plan.items if i.rel == "secrets.py").action == "conflict"
        await s.disconnect()

    run(main())


# -- the index is part of the guarantee -------------------------------------------------------
def test_a_failed_index_write_raises_and_leaves_no_orphan(tmp_path: Path) -> None:
    store = FakeStore()
    index = tmp_path / "idx" / "board-secrets.json"
    bs = BoardSecrets(make_board_service(store, index), tmp_path / "project", "default")
    index.parent.mkdir(parents=True)
    index.mkdir()  # a directory where the file goes: the atomic write fails
    with pytest.raises(SecretStoreError):
        bs.set("A", "1")
    assert store.items == {}  # the stored value was rolled back, nothing nobody lists


def test_a_corrupt_index_is_reported_and_never_overwritten(tmp_path: Path) -> None:
    store = FakeStore()
    index = tmp_path / "idx" / "board-secrets.json"
    index.parent.mkdir(parents=True)
    index.write_text("{not json", encoding="utf-8")
    bs = BoardSecrets(make_board_service(store, index), tmp_path / "project", "default")
    res = bs.generated_file("secrets.py")
    assert res.file is None and res.withhold
    assert res.note == "the list of secret names could not be read; secrets.py was not updated"
    with pytest.raises(SecretStoreError):
        bs.set("A", "1")
    assert index.read_text(encoding="utf-8") == "{not json"  # not quarantined, not replaced
    assert not list(index.parent.glob("*.bak"))


def test_remember_false_is_an_error_for_board_secrets(tmp_path: Path) -> None:
    bs = make(tmp_path)
    with pytest.raises(ValueError):
        bs.service.set(mpy_secrets.PLUGIN, mpy_secrets.key(bs.scope, "A"), "1", remember=False)


def test_a_local_secrets_file_is_withheld_when_the_board_file_is_not_updated(
    board: FakeBoard, tmp_path: Path
) -> None:
    root = tmp_path / "project"
    _project(root)
    (root / "secrets.py").write_bytes(b"WIFI_PASSWORD = 'local'\n")

    async def main() -> None:
        s = make_session(board)
        await s.connect()
        plan = await s.plan_sync(
            root, protect="secrets.py", withhold="secrets.py", notes=["could not be read"]
        )
        assert "secrets.py" not in [i.rel for i in plan.items]
        assert any("local file is not uploaded" in n for n in plan.notes)
        await s.disconnect()

    run(main())
