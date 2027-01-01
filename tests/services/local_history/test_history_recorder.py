from __future__ import annotations

import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from untitled3000.core.async_bridge import AsyncRuntime
from untitled3000.core.history_policy import HistoryLimits
from untitled3000.core.textfile import TextFormat
from untitled3000.services.local_history import LocalHistory
from untitled3000.services.local_history.recorder import CheckpointError, HistoryRecorder


@pytest.fixture
def runtime() -> Iterator[AsyncRuntime]:
    rt = AsyncRuntime().start()
    yield rt
    rt.shutdown()


def make(tmp_path: Path, runtime: AsyncRuntime, *, enabled: bool = True) -> HistoryRecorder:
    proj = tmp_path / "proj"
    proj.mkdir(exist_ok=True)
    history = LocalHistory(
        tmp_path / "history",
        roots=lambda: [proj],
        limits=lambda: HistoryLimits(enabled=enabled),
    )
    return HistoryRecorder(history, runtime.submit)


def versions(rec: HistoryRecorder, path: Path) -> list[tuple[str, bytes]]:
    store = rec.history.store_for(path)
    out: list[tuple[str, bytes]] = []
    for e in store.timeline(path):
        rid = store.row_id(e.id)
        out.append((e.reason, (store.read(rid) if rid is not None else None) or b""))
    return out


def wait_for(cond: Callable[[], bool], timeout: float = 5.0) -> None:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return
        time.sleep(0.02)
    raise AssertionError("timed out")


def test_record_is_fire_and_forget(tmp_path: Path, runtime: AsyncRuntime) -> None:
    rec = make(tmp_path, runtime)
    f = tmp_path / "proj" / "a.py"
    rec.record(f, b"one\n", "manual")
    wait_for(lambda: len(versions(rec, f)) == 1)
    assert versions(rec, f) == [("manual", b"one\n")]


def test_save_keeps_the_previous_disk_content_once(tmp_path: Path, runtime: AsyncRuntime) -> None:
    rec = make(tmp_path, runtime)
    f = tmp_path / "proj" / "a.py"
    f.write_bytes(b"old\n")
    prior = rec.prior_disk(f)
    assert prior == b"old\n"
    f.write_bytes(b"new\n")
    rec.record_saved(f, b"new\n", TextFormat(), prior)
    wait_for(lambda: len(versions(rec, f)) == 2)
    assert versions(rec, f) == [("save", b"new\n"), ("save", b"old\n")]
    # the next save: the content it replaces is the newest version already (not kept twice)
    prior = rec.prior_disk(f)
    assert prior == b"new\n"
    f.write_bytes(b"newer\n")
    rec.record_saved(f, b"newer\n", TextFormat(), prior)
    wait_for(lambda: len(versions(rec, f)) == 3)
    time.sleep(0.2)
    assert [d for _r, d in versions(rec, f)] == [b"newer\n", b"new\n", b"old\n"]


def test_save_keeps_a_change_made_outside_the_editor(tmp_path: Path, runtime: AsyncRuntime) -> None:
    rec = make(tmp_path, runtime)
    f = tmp_path / "proj" / "a.py"
    rec.record_saved(f, b"mine\n", TextFormat())
    wait_for(lambda: len(versions(rec, f)) == 1)
    f.write_bytes(b"theirs\n")  # not seen by the editor (e.g. while it was closed)
    prior = rec.prior_disk(f)
    rec.record_saved(f, b"mine again\n", TextFormat(), prior)
    wait_for(lambda: len(versions(rec, f)) == 3)
    assert [d for _r, d in versions(rec, f)] == [b"mine again\n", b"theirs\n", b"mine\n"]


def test_save_of_text_encodes_with_the_format(tmp_path: Path, runtime: AsyncRuntime) -> None:
    rec = make(tmp_path, runtime)
    f = tmp_path / "proj" / "a.txt"
    rec.record_saved(f, "zażółć\n", TextFormat(encoding="cp1250"))
    wait_for(lambda: len(versions(rec, f)) == 1)
    assert versions(rec, f)[0][1] == "zażółć\n".encode("cp1250")
    entry = rec.history.store_for(f).timeline(f)[0]
    assert entry.encoding_info is not None
    assert entry.encoding_info["encoding"] == "cp1250"


def test_prior_disk_skips_missing_empty_and_big_files(
    tmp_path: Path, runtime: AsyncRuntime
) -> None:
    rec = make(tmp_path, runtime)
    p = tmp_path / "proj"
    assert rec.prior_disk(p / "missing.py") is None
    (p / "empty.py").write_bytes(b"")
    assert rec.prior_disk(p / "empty.py") is None
    (p / "big.py").write_bytes(b"x" * (2048 * 1024 + 1))
    assert rec.prior_disk(p / "big.py") is None


def test_disabled_records_nothing(tmp_path: Path, runtime: AsyncRuntime) -> None:
    rec = make(tmp_path, runtime, enabled=False)
    f = tmp_path / "proj" / "a.py"
    f.write_bytes(b"old\n")
    assert rec.prior_disk(f) is None
    rec.record(f, b"x\n", "save")
    rec.record_saved(f, b"x\n", TextFormat())
    rec.record_reload(f, "y\n", TextFormat())
    rec.record_disk(f, "revert")
    time.sleep(0.3)
    assert versions(rec, f) == []


def test_reload_keeps_the_buffer_then_the_new_disk_content(
    tmp_path: Path, runtime: AsyncRuntime
) -> None:
    rec = make(tmp_path, runtime)
    f = tmp_path / "proj" / "a.py"
    f.write_bytes(b"from git\n")
    rec.record_reload(f, "my edits\n", TextFormat())
    wait_for(lambda: len(versions(rec, f)) == 2)
    assert versions(rec, f) == [("reload", b"from git\n"), ("reload", b"my edits\n")]
    # a clean buffer: only the disk content
    f.write_bytes(b"again\n")
    rec.record_reload(f, None, TextFormat())
    wait_for(lambda: len(versions(rec, f)) == 3)
    assert versions(rec, f)[0] == ("reload", b"again\n")


def test_snapshot_before_revert(tmp_path: Path, runtime: AsyncRuntime) -> None:
    rec = make(tmp_path, runtime)
    f = tmp_path / "proj" / "a.py"
    f.write_bytes(b"work\n")
    runtime.submit(rec.snapshot_before_revert(f)).result(timeout=5)
    f.write_bytes(b"discarded\n")  # the bytes were read before: the store keeps those
    wait_for(lambda: versions(rec, f) == [("revert", b"work\n")])
    # a vanished file is skipped quietly
    runtime.submit(rec.snapshot_before_revert(tmp_path / "proj" / "gone.py")).result(timeout=5)


def test_drain_waits_for_the_last_save_before_exit(
    tmp_path: Path, runtime: AsyncRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Suspected review item: a save while closing is recorded fire-and-forget and the
    runtime then cancels its tasks; ``drain`` (called by Application.shutdown first) lets
    it finish, bounded."""
    from untitled3000.services.local_history.store import ProjectStore

    original = ProjectStore._run  # pyright: ignore[reportPrivateUsage]

    def slow(self: ProjectStore, fn: Any, default: Any, what: str) -> Any:
        time.sleep(0.3)
        return original(self, fn, default, what)

    monkeypatch.setattr(ProjectStore, "_run", slow)
    rec = make(tmp_path, runtime)
    f = tmp_path / "proj" / "a.py"
    rec.record_saved(f, "closing save\n", TextFormat())
    assert rec.drain(10.0)
    monkeypatch.setattr(ProjectStore, "_run", original)
    assert versions(rec, f) == [("save", b"closing save\n")]  # already there, no wait
    assert rec.drain(0.0)  # nothing pending: returns at once

    monkeypatch.setattr(ProjectStore, "_run", slow)
    rec.record_saved(f, "late\n", TextFormat())
    assert not rec.drain(0.05)  # bounded: a slow store never holds the exit


def test_a_stopped_runtime_never_raises(tmp_path: Path) -> None:
    rt = AsyncRuntime().start()
    rec = make(tmp_path, rt)
    rt.shutdown()
    rec.record(tmp_path / "proj" / "a.py", b"x", "save")  # must not raise


def test_reload_of_a_clean_buffer_keeps_its_text_when_the_history_lacks_it(
    tmp_path: Path, runtime: AsyncRuntime
) -> None:
    """Review C-1: a file opened (never saved from the editor) and rewritten outside: the
    text the editor held is kept before the new disk content."""
    rec = make(tmp_path, runtime)
    f = tmp_path / "proj" / "a.py"
    f.write_bytes(b"rewritten\n")
    rec.record_reload(f, "as opened\n", TextFormat())  # clean buffer, no history yet
    wait_for(lambda: len(versions(rec, f)) == 2)
    assert versions(rec, f) == [("reload", b"rewritten\n"), ("reload", b"as opened\n")]
    # the next reload of the (clean) buffer: its text is the newest version already
    f.write_bytes(b"again\n")
    rec.record_reload(f, "rewritten\n", TextFormat())
    wait_for(lambda: len(versions(rec, f)) == 3)
    time.sleep(0.2)
    assert [d for _r, d in versions(rec, f)] == [b"again\n", b"rewritten\n", b"as opened\n"]


def test_checkpoint_files_keeps_every_file_under_one_id(
    tmp_path: Path, runtime: AsyncRuntime
) -> None:
    rec = make(tmp_path, runtime)
    a, b, gone = (tmp_path / "proj" / n for n in ("a.py", "b.py", "gone.py"))
    a.write_bytes(b"alpha\n")
    b.write_bytes(b"beta\n")
    res = runtime.submit(rec.checkpoint_files([a, b, gone])).result(5)
    assert res.enabled and res.saved == (str(a), str(b)) and res.skipped == (str(gone),)
    entries = runtime.submit(rec.history.entries_for_checkpoint(res.checkpoint_id)).result(5)
    assert len(entries) == 2 and {e.reason for e in entries} == {"revert"}
    assert versions(rec, a) == [("revert", b"alpha\n")]


def test_checkpoint_files_adds_a_row_even_for_unchanged_content(
    tmp_path: Path, runtime: AsyncRuntime
) -> None:
    rec = make(tmp_path, runtime)
    a = tmp_path / "proj" / "a.py"
    a.write_bytes(b"same\n")
    rec.record(a, b"same\n", "save")
    wait_for(lambda: len(versions(rec, a)) == 1)
    res = runtime.submit(rec.checkpoint_files([a])).result(5)
    assert res.saved == (str(a),)
    assert len(versions(rec, a)) == 2


def test_checkpoint_files_skips_binary_and_reports_disabled(
    tmp_path: Path, runtime: AsyncRuntime
) -> None:
    rec = make(tmp_path, runtime)
    img = tmp_path / "proj" / "x.bin"
    img.write_bytes(b"\x00\x01\x02binary")
    res = runtime.submit(rec.checkpoint_files([img])).result(5)
    assert res.saved == () and res.not_kept == ((str(img), "binary"),)
    (tmp_path / "off").mkdir()
    off = make(tmp_path / "off", runtime, enabled=False)
    f = tmp_path / "off" / "proj" / "a.py"
    f.write_bytes(b"x\n")
    res = runtime.submit(off.checkpoint_files([f])).result(5)
    assert not res.enabled and res.saved == ()


def test_checkpoint_files_raises_when_the_store_cannot_write(
    tmp_path: Path, runtime: AsyncRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    rec = make(tmp_path, runtime)
    a = tmp_path / "proj" / "a.py"
    a.write_bytes(b"alpha\n")

    async def broken(*_a: Any, **_k: Any) -> None:
        return None  # what snapshot() gives when the write failed (it logs and returns None)

    monkeypatch.setattr(rec.history, "snapshot", broken)
    with pytest.raises(CheckpointError):
        runtime.submit(rec.checkpoint_files([a])).result(5)


def test_checkpoint_files_reports_why_a_file_is_not_kept(
    tmp_path: Path, runtime: AsyncRuntime
) -> None:
    proj = tmp_path / "proj"
    proj.mkdir()
    history = LocalHistory(
        tmp_path / "history",
        roots=lambda: [proj],
        limits=lambda: HistoryLimits(max_file_bytes=10, exclude=("*.log",)),
    )
    rec = HistoryRecorder(history, runtime.submit)
    small, big, log_, empty = (proj / n for n in ("a.py", "big.py", "x.log", "empty.py"))
    small.write_bytes(b"ok\n")
    big.write_bytes(b"x" * 50)
    log_.write_bytes(b"log\n")
    empty.write_bytes(b"")
    plan = runtime.submit(rec.plan_checkpoint([small, big, log_, empty])).result(5)
    assert plan.saved == (str(small),) and plan.skipped == (str(empty),)
    assert dict(plan.not_kept) == {str(big): "too_big", str(log_): "excluded"}
    assert versions(rec, small) == []  # a plan writes nothing
    res = runtime.submit(rec.checkpoint_files([small, big, log_, empty])).result(5)
    assert (res.saved, res.skipped, res.not_kept) == (plan.saved, plan.skipped, plan.not_kept)
    assert versions(rec, small) == [("revert", b"ok\n")]


def test_checkpoint_files_stops_on_a_file_that_cannot_be_read(
    tmp_path: Path, runtime: AsyncRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    rec = make(tmp_path, runtime)
    a, locked = (tmp_path / "proj" / n for n in ("a.py", "locked.py"))
    a.write_bytes(b"one\n")
    locked.write_bytes(b"two\n")
    real = Path.read_bytes

    def read_bytes(self: Path) -> bytes:
        if self.name == "locked.py":
            raise PermissionError("locked")
        return real(self)

    monkeypatch.setattr(Path, "read_bytes", read_bytes)
    plan = runtime.submit(rec.plan_checkpoint([a, locked])).result(5)
    assert plan.not_kept == ((str(locked), "unreadable"),)
    with pytest.raises(CheckpointError, match="cannot be read"):
        runtime.submit(rec.checkpoint_files([a, locked])).result(5)


def test_plan_checkpoint_with_history_off(tmp_path: Path, runtime: AsyncRuntime) -> None:
    (tmp_path / "off").mkdir()
    off = make(tmp_path / "off", runtime, enabled=False)
    f = tmp_path / "off" / "proj" / "a.py"
    f.write_bytes(b"x\n")
    assert not runtime.submit(off.plan_checkpoint([f])).result(5).enabled
