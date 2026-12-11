from __future__ import annotations

import os
import sqlite3
import time
import zlib
from pathlib import Path

import pytest

from untitled3000.core.history_policy import HistoryLimits
from untitled3000.platform import IS_WINDOWS
from untitled3000.services.local_history import store as store_mod
from untitled3000.services.local_history.store import ProjectStore

DAY = 86_400_000
LIM = HistoryLimits()


@pytest.fixture
def root(tmp_path: Path) -> Path:
    r = tmp_path / "proj"
    r.mkdir()
    return r


@pytest.fixture
def st(tmp_path: Path, root: Path) -> ProjectStore:
    return ProjectStore(tmp_path / "history" / "p1", str(root))


def snap(st: ProjectStore, root: Path, name: str, data: bytes, **kw):
    limits = kw.pop("limits", LIM)
    reason = kw.pop("reason", "save")
    return st.snapshot(root / name, data, reason, limits, **kw)


def blob_files(st: ProjectStore) -> list[Path]:
    return [p for p in st.blob_dir.rglob("*") if p.is_file()]


def test_snapshot_roundtrip_and_layout(st: ProjectStore, root: Path) -> None:
    sid = snap(st, root, "a.py", "héllo\r\nworld".encode(), encoding_info={"encoding": "utf-8"})
    assert sid is not None
    rid = st.row_id(sid)
    assert rid is not None
    assert st.read(rid) == "héllo\r\nworld".encode()
    (e,) = st.timeline(root / "a.py")
    assert e.id == sid and e.reason == "save" and e.size == len("héllo\r\nworld".encode())
    assert e.lines == 2 and e.encoding_info == {"encoding": "utf-8"} and e.checkpoint_id is None
    assert abs(e.time_ms - time.time() * 1000) < 60_000
    (blob,) = blob_files(st)
    assert blob.parent.name == e.blob[:2] and blob.name == e.blob
    assert zlib.decompress(blob.read_bytes()) == "héllo\r\nworld".encode()
    con = sqlite3.connect(st.db_path)
    assert con.execute("PRAGMA user_version").fetchone()[0] == store_mod.SCHEMA_VERSION
    assert con.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    con.close()


def test_dedup_blobs_and_identical_skip(st: ProjectStore, root: Path) -> None:
    assert snap(st, root, "a.py", b"same") is not None
    assert snap(st, root, "a.py", b"same") is None  # identical to the newest snapshot
    assert snap(st, root, "b.py", b"same") is not None  # another file: new row, shared blob
    assert snap(st, root, "a.py", b"other") is not None
    assert snap(st, root, "a.py", b"same") is not None  # not identical to the newest now
    assert len(st.timeline(root / "a.py")) == 3
    assert len(blob_files(st)) == 2
    s = st.stats()
    assert (s.snapshots, s.files, s.blobs) == (4, 2, 2)


def test_checkpoint_forces_a_row_even_when_identical(st: ProjectStore, root: Path) -> None:
    assert snap(st, root, "a.py", b"x") is not None
    sid = snap(st, root, "a.py", b"x", checkpoint_id="cp1", reason="agent")
    assert sid is not None
    (e,) = st.entries_for_checkpoint("cp1")
    assert e.id == sid and e.reason == "agent" and e.checkpoint_id == "cp1"
    assert len(blob_files(st)) == 1


def test_skips(st: ProjectStore, root: Path) -> None:
    lim = HistoryLimits(max_file_bytes=100)
    assert snap(st, root, "big.txt", b"x" * 101, limits=lim) is None
    assert snap(st, root, "bin.dat", b"ab\x00cd") is None
    assert snap(st, root, "node_modules/p/i.js", b"x") is None
    assert snap(st, root, "sub/.git/config", b"x") is None
    assert snap(st, root, "a.py", b"x", limits=HistoryLimits(enabled=False)) is None
    assert snap(st, root, "a.py", b"x" * 100, limits=lim) is not None
    assert st.stats().snapshots == 1


def test_utf16_text_is_not_binary(st: ProjectStore, root: Path) -> None:
    data = "hello".encode("utf-16")  # BOM + NULs
    assert snap(st, root, "u.txt", data) is not None
    assert snap(
        st, root, "v.txt", "hi".encode("utf-16-le"), encoding_info={"encoding": "utf-16-le"}
    )


def test_empty_file_and_timeline_order(st: ProjectStore, root: Path) -> None:
    ids = [snap(st, root, "a.py", f"v{i}".encode(), now_ms=1000 + i) for i in range(3)]
    assert snap(st, root, "a.py", b"", now_ms=2000) is not None
    t = st.timeline(root / "a.py")
    assert [e.time_ms for e in t] == [2000, 1002, 1001, 1000]
    assert t[0].size == 0 and t[0].lines == 0
    assert st.latest(root / "a.py") == t[0]
    assert st.latest(root / "a.py", before=1002) == t[2]
    assert st.latest(root / "a.py", before=ids[1]) == t[3]
    assert st.latest(root / "a.py", before=1000) is None
    assert st.latest(root / "none.py") is None


def test_read_missing_or_damaged_blob(st: ProjectStore, root: Path) -> None:
    sid = snap(st, root, "a.py", b"content")
    assert sid is not None
    rid = st.row_id(sid)
    assert rid is not None
    (blob,) = blob_files(st)
    blob.write_bytes(b"garbage")
    assert st.read(rid) is None
    blob.write_bytes(zlib.compress(b"other content"))
    assert st.read(rid) is None  # hash mismatch
    blob.unlink()
    assert st.read(rid) is None
    assert st.read(9999) is None
    assert st.row_id("other:1") is None


def test_deleted_files(st: ProjectStore, root: Path) -> None:
    keep = root / "keep.py"
    keep.write_text("x")
    snap(st, root, "keep.py", b"x")
    snap(st, root, "gone.py", b"1", now_ms=1)
    snap(st, root, "gone.py", b"2", now_ms=2)
    snap(st, root, "gone2.py", b"3", now_ms=3)
    out = st.deleted_files()
    assert [os.path.basename(d.path) for d in out] == ["gone2.py", "gone.py"]
    assert out[1].last.size == 1 and st.read(st.row_id(out[1].last.id) or 0) == b"2"
    # bounded: a limit and a budget
    assert len(st.deleted_files(limit=2)) == 1  # keep.py (newest) and gone2.py only
    assert st.deleted_files(budget_s=-1) == []
    # a stat that raises is skipped, not fatal

    def boom(p: str) -> bool:
        raise OSError("hung share")

    assert st.deleted_files(boom) == []


# ------------------------------------------------------------------------------- pruning


def fill(st: ProjectStore, root: Path, name: str, n: int, *, age_days: float, size: int = 200):
    now = int(time.time() * 1000)
    for i in range(n):
        data = os.urandom(size // 2).hex().encode()  # incompressible-ish
        snap(st, root, name, data, now_ms=now - int(age_days * DAY) + i)


def test_prune_by_age_keeps_newest(st: ProjectStore, root: Path) -> None:
    fill(st, root, "old.py", 3, age_days=60)
    fill(st, root, "new.py", 2, age_days=1)
    r = st.prune(LIM)
    assert r.rows == 2 and r.blobs == 2
    assert len(st.timeline(root / "old.py")) == 1  # the newest version survives
    assert len(st.timeline(root / "new.py")) == 2
    assert len(blob_files(st)) == 3


def test_prune_reads_a_bounded_number_of_rows(
    st: ProjectStore, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """More rows than one prune reads: the newest PRUNE_MAX_ROWS get the full plan, the
    older ones the age rule in SQL — never a file's newest version."""
    monkeypatch.setattr(store_mod, "PRUNE_MAX_ROWS", 4)
    fill(st, root, "old.py", 3, age_days=60)  # all beyond the rows read
    fill(st, root, "lone.py", 1, age_days=90)  # its only (newest) version: kept
    fill(st, root, "new.py", 4, age_days=1)  # the 4 rows read
    r = st.prune(LIM)
    assert r.rows == 2  # old.py's two older versions, deleted by the tail rule
    assert len(st.timeline(root / "old.py")) == 1
    assert len(st.timeline(root / "lone.py")) == 1
    assert len(st.timeline(root / "new.py")) == 4
    # their blobs are orphans now; no sweep while the store has more distinct blobs than a
    # prune reads (which are orphans is not known) ...
    st.prune(LIM, orphan_grace_s=-1)
    assert len(blob_files(st)) == 8
    # ... a sweep removes them once it can know
    monkeypatch.setattr(store_mod, "PRUNE_MAX_ROWS", 100)
    st.prune(LIM, orphan_grace_s=-1)
    assert len(blob_files(st)) == 6


def test_prune_by_size_oldest_first(st: ProjectStore, root: Path) -> None:
    fill(st, root, "a.py", 5, age_days=3, size=2000)
    fill(st, root, "b.py", 5, age_days=2, size=2000)
    total = st.stats().stored_bytes
    lim = HistoryLimits(max_total_bytes=total // 2, max_days=0)
    st.prune(lim)
    s = st.stats()
    assert s.stored_bytes <= total // 2
    # a's older versions went first; every file keeps at least its newest version
    assert len(st.timeline(root / "a.py")) >= 1 and len(st.timeline(root / "b.py")) >= 1
    assert len(st.timeline(root / "a.py")) <= len(st.timeline(root / "b.py"))
    assert len(blob_files(st)) == s.blobs
    st.prune(HistoryLimits(max_total_bytes=0, max_days=0))
    assert len(st.timeline(root / "a.py")) == 1 and len(st.timeline(root / "b.py")) == 1


def test_prune_never_removes_a_blob_still_referenced(st: ProjectStore, root: Path) -> None:
    snap(st, root, "a.py", b"shared", now_ms=1)
    snap(st, root, "b.py", b"shared", now_ms=int(time.time() * 1000))
    st.prune(LIM)  # a.py's only version is its newest: stays
    assert len(st.timeline(root / "a.py")) == 1
    snap(st, root, "a.py", b"newer", now_ms=int(time.time() * 1000))
    st.prune(LIM)  # a's old version goes, the blob stays for b.py
    (e,) = st.timeline(root / "b.py")
    assert st.read(st.row_id(e.id) or 0) == b"shared"


def test_crash_between_blob_and_row_leaves_only_an_orphan(
    st: ProjectStore, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Crash(BaseException):
        pass

    real = st._write_blob

    def write_then_die(digest: str, data: bytes) -> int:
        real(digest, data)
        raise Crash

    monkeypatch.setattr(st, "_write_blob", write_then_die)
    with pytest.raises(Crash):
        snap(st, root, "a.py", b"data")
    monkeypatch.undo()
    assert st.timeline(root / "a.py") == []  # no row ...
    assert len(blob_files(st)) == 1  # ... an orphan blob only
    # a young orphan is kept (it may belong to a snapshot in flight), an old one is removed
    assert st.prune(LIM).blobs == 0
    assert st.prune(LIM, orphan_grace_s=-1).blobs == 1
    assert blob_files(st) == []
    # and the same content can be snapshotted afterwards
    assert snap(st, root, "a.py", b"data") is not None


def test_failed_blob_write_leaves_no_row(
    st: ProjectStore, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def full(*a: object, **k: object) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(store_mod, "atomic_write", full)
    assert snap(st, root, "a.py", b"x") is None
    monkeypatch.undo()
    assert st.timeline(root / "a.py") == []
    assert blob_files(st) == []


def test_crash_between_row_deletion_and_blob_deletion_never_dangles(
    st: ProjectStore, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fill(st, root, "a.py", 3, age_days=60)
    monkeypatch.setattr(st, "_delete_blob", lambda digest: 0)  # the process "dies" here
    assert st.prune(LIM).rows == 2
    monkeypatch.undo()
    # every remaining row has its blob; the two blobs of the deleted rows are orphans
    for e in st.timeline(root / "a.py"):
        assert st.read(st.row_id(e.id) or 0) is not None
    assert len(blob_files(st)) == 3
    st.prune(LIM, orphan_grace_s=-1)
    assert len(blob_files(st)) == 1


def test_prune_removes_stale_temp_files(st: ProjectStore, root: Path) -> None:
    snap(st, root, "a.py", b"x")
    d = blob_files(st)[0].parent
    tmp = d / ".abc.123.u3k-tmp"
    tmp.write_bytes(b"half")
    st.prune(LIM)
    assert tmp.exists()
    st.prune(LIM, orphan_grace_s=-1)
    assert not tmp.exists() and len(blob_files(st)) == 1


def test_prune_due(st: ProjectStore, root: Path) -> None:
    assert st.prune_due(3)  # a store just opened
    st.prune(LIM)
    assert not st.prune_due(3)
    for i in range(3):
        snap(st, root, "a.py", f"v{i}".encode())
    assert st.prune_due(3)


# ------------------------------------------------------------------------ robustness


def test_corrupt_db_is_moved_aside_and_started_fresh(
    tmp_path: Path, root: Path, caplog: pytest.LogCaptureFixture
) -> None:
    d = tmp_path / "h"
    d.mkdir()
    (d / "index.db").write_bytes(b"this is not a database" * 100)
    st = ProjectStore(d, str(root))
    sid = snap(st, root, "a.py", b"fresh")  # saving still works
    assert sid is not None
    assert [p.name for p in d.glob("index.db.corrupt-*")]
    assert any("corrupt" in r.message for r in caplog.records)
    assert len(st.timeline(root / "a.py")) == 1


def test_db_corrupted_while_running_is_replaced(st: ProjectStore, root: Path) -> None:
    snap(st, root, "a.py", b"one")
    st.db_path.write_bytes(b"\x00" * 4096)  # damaged under our feet (no WAL left over)
    for suffix in ("-wal", "-shm"):
        Path(str(st.db_path) + suffix).unlink(missing_ok=True)
    assert snap(st, root, "a.py", b"two") is not None
    assert len(st.timeline(root / "a.py")) == 1


def test_unmovable_corrupt_db_disables_the_store_quietly(
    tmp_path: Path, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d = tmp_path / "h"
    d.mkdir()
    (d / "index.db").write_bytes(b"junk" * 100)

    def locked(*a: object) -> None:
        raise PermissionError("in use")

    monkeypatch.setattr(os, "replace", locked)
    st = ProjectStore(d, str(root))
    assert snap(st, root, "a.py", b"x") is None
    assert st.timeline(root / "a.py") == []
    assert st.stats().snapshots == 0


def test_newer_schema_is_left_alone(tmp_path: Path, root: Path) -> None:
    d = tmp_path / "h"
    st = ProjectStore(d, str(root))
    assert snap(st, root, "a.py", b"x") is not None
    con = sqlite3.connect(d / "index.db")
    con.execute(f"PRAGMA user_version={store_mod.SCHEMA_VERSION + 1}")
    con.close()
    st2 = ProjectStore(d, str(root))
    assert snap(st2, root, "a.py", b"y") is None
    assert st2.timeline(root / "a.py") == []
    assert not list(d.glob("index.db.corrupt-*"))


def test_migration_hook(tmp_path: Path, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    d = tmp_path / "h"
    st = ProjectStore(d, str(root))
    snap(st, root, "a.py", b"x")
    steps = [*store_mod.MIGRATIONS, lambda c: c.execute("ALTER TABLE snapshot ADD COLUMN extra")]
    monkeypatch.setattr(store_mod, "MIGRATIONS", steps)
    monkeypatch.setattr(store_mod, "SCHEMA_VERSION", len(steps))
    st2 = ProjectStore(d, str(root))
    assert len(st2.timeline(root / "a.py")) == 1
    con = sqlite3.connect(d / "index.db")
    assert con.execute("PRAGMA user_version").fetchone()[0] == 2
    assert "extra" in [r[1] for r in con.execute("PRAGMA table_info(snapshot)")]
    con.close()


def test_disk_full_warns_once(
    st: ProjectStore, root: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def full(*a: object, **k: object) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(store_mod, "atomic_write", full)
    for i in range(3):
        assert snap(st, root, "a.py", f"v{i}".encode()) is None
    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 1 and "disk full" in warnings[0].message


def test_sqlite_disk_full_is_quiet(
    st: ProjectStore, root: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    snap(st, root, "a.py", b"x")
    err = sqlite3.OperationalError("database or disk is full")
    err.sqlite_errorcode = sqlite3.SQLITE_FULL  # type: ignore[attr-defined]
    monkeypatch.setattr(st, "_write_blob", lambda *a: (_ for _ in ()).throw(err))
    assert snap(st, root, "a.py", b"y") is None
    assert snap(st, root, "a.py", b"z") is None
    assert len([r for r in caplog.records if "disk full" in r.message]) == 1


def test_two_store_instances_share_a_folder(tmp_path: Path, root: Path) -> None:
    d = tmp_path / "shared"
    a, b = ProjectStore(d, str(root)), ProjectStore(d, str(root))  # "two processes"
    assert snap(a, root, "x.py", b"from a") is not None
    assert snap(b, root, "x.py", b"from b") is not None
    assert snap(b, root, "x.py", b"from b") is None  # b sees a's and its own rows
    assert [e.size for e in a.timeline(root / "x.py")] == [6, 6]
    # a writer holding the lock does not break a reader (WAL) ...
    holder = sqlite3.connect(d / "index.db", isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    assert len(b.timeline(root / "x.py")) == 2
    holder.execute("ROLLBACK")
    holder.close()
    # ... both can prune and the blobs stay consistent
    a.prune(LIM)
    b.prune(LIM)
    for e in a.timeline(root / "x.py"):
        assert a.read(a.row_id(e.id) or 0) is not None


def test_concurrent_writers_from_threads(tmp_path: Path, root: Path) -> None:
    import threading

    d = tmp_path / "shared"
    stores = [ProjectStore(d, str(root)) for _ in range(3)]
    errors: list[BaseException] = []

    def work(s: ProjectStore, n: int) -> None:
        try:
            for i in range(10):
                assert snap(s, root, f"f{n}.py", f"{n}-{i}".encode()) is not None
        except BaseException as e:
            errors.append(e)

    threads = [threading.Thread(target=work, args=(s, n)) for n, s in enumerate(stores)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert not errors
    assert stores[0].stats().snapshots == 30


@pytest.mark.skipif(not IS_WINDOWS, reason="case-insensitive file system keys")
def test_paths_differing_by_case_share_a_timeline_on_windows(st: ProjectStore, root: Path) -> None:
    assert snap(st, root, "Readme.MD", b"one") is not None
    assert snap(st, root, "readme.md", b"two") is not None
    t = st.timeline(root / "README.md")
    assert len(t) == 2
    assert Path(t[0].path).name == "readme.md" and Path(t[1].path).name == "Readme.MD"
    assert st.stats().files == 1


def test_5mb_file_near_the_limit(st: ProjectStore, root: Path) -> None:
    limit = 5 * 1024 * 1024
    lim = HistoryLimits(max_file_bytes=limit)
    data = (b"line of text\n" * 500_000)[:limit]
    assert len(data) == limit
    sid = snap(st, root, "big.txt", data, limits=lim)
    assert sid is not None
    assert snap(st, root, "big2.txt", data + b"x", limits=lim) is None  # one byte over
    assert st.read(st.row_id(sid) or 0) == data
    assert st.stats().stored_bytes < limit // 10  # compressed


@pytest.mark.parametrize("which", ["blobs", "aa", "file"])
def test_untrusted_store_follows_no_link_under_blobs(
    tmp_path: Path, root: Path, which: str
) -> None:
    r"""Review A1-4: a link at blobs/, blobs/<aa> or the blob file is never read through
    (a link to \\host\share would connect with the user's credentials), and no blob is
    deleted through one; with blobs/ itself a link nothing is swept (it may be another
    store's)."""
    links: set[str] = set()
    s = ProjectStore(
        tmp_path / "h", str(root), untrusted=True, is_redirected=lambda p: str(p) in links
    )
    sid = snap(s, root, "a.py", b"one\n", now_ms=1)
    snap(s, root, "a.py", b"two\n")
    assert sid is not None
    rid = s.row_id(sid)
    assert rid is not None and s.read(rid) == b"one\n"
    (e,) = [x for x in s.timeline(root / "a.py") if x.id == sid]
    path = s.blob_path(e.blob)
    orphan = s.blob_dir / "ff" / ("f" * 64)
    orphan.parent.mkdir(parents=True)
    orphan.write_bytes(b"x")
    links.add(str({"blobs": s.blob_dir, "aa": path.parent, "file": path}[which]))
    assert s.read(rid) is None
    s.prune(HistoryLimits(max_days=1), orphan_grace_s=-1)  # the old row goes
    assert path.exists()  # its blob is not deleted through the link
    assert orphan.exists() == (which == "blobs")  # swept unless blobs/ is a link
