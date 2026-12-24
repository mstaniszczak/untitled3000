"""Flash budget of a sync plan and the Board Info text (pure)."""

from __future__ import annotations

from pathlib import Path

from untitled3000.core import mpy_sync
from untitled3000.core.mpy_budget import (
    DEFAULT_BLOCK,
    FlashFacts,
    describe_board,
    estimate_flash,
    flash_facts,
    round_up,
)
from untitled3000.core.mpy_probe import BoardFacts
from untitled3000.core.mpy_sync import LocalFile, RemoteFile, make_plan

KB = 1024


def test_round_up_to_blocks() -> None:
    assert round_up(1, 4096) == 4096
    assert round_up(4096, 4096) == 4096
    assert round_up(4097, 4096) == 8192
    assert round_up(0, 4096) == 4096  # an empty file still takes a block
    assert round_up(10, 0) == 10


def test_flash_facts_need_a_size() -> None:
    assert flash_facts(None) is None
    assert flash_facts(BoardFacts()) is None
    assert flash_facts(BoardFacts(fs_total=1000, fs_free=None)) is None
    f = flash_facts(BoardFacts(fs_total=1000, fs_free=400, fs_block=0))
    assert f == FlashFacts(1000, 400, None) and f is not None and f.used == 600
    assert flash_facts(BoardFacts(fs_total=1000, fs_free=4000)) == FlashFacts(1000, 1000, None)


def test_estimate_added_replaced_removed() -> None:
    board = FlashFacts(total=100 * KB, free=60 * KB, block=4096)
    est = estimate_flash(
        [(100, None), (5000, 3000), (4096, 4096)],  # new file, grown file, same size
        [10_000],  # removed: 3 blocks
        new_dirs=1,
        board=board,
    )
    assert est.used_before == 40 * KB
    # +1 dir, +1 new, +2-1 grown, +1-1 same, -3 removed = 40 + 4 + 4 + 4 + 0 - 12 KB
    assert est.used_after == 40 * KB
    assert (est.added, est.replaced, est.freed) == (4096, 8192 + 4096, 4096 + 4096 + 12288)
    assert est.fits and est.warning() is None and not est.approximate
    assert est.line() == "after sync: 40.0 KB of 100.0 KB used"


def test_estimate_peak_holds_old_and_new_copy() -> None:
    board = FlashFacts(total=20 * KB, free=8 * KB, block=4096)  # 12 KB used
    est = estimate_flash([(8192, 8192)], [], new_dirs=0, board=board)
    assert est.used_after == 12 * KB
    assert est.peak == 20 * KB and est.fits  # old + new copy together just fit
    tight = estimate_flash([(12288, 12288)], [], new_dirs=0, board=board)
    assert tight.used_after == 12 * KB and tight.peak == 24 * KB
    assert not tight.fits and tight.over_by == 4 * KB
    assert "too small" in (tight.warning() or "")


def test_estimate_deletes_come_after_uploads() -> None:
    board = FlashFacts(total=16 * KB, free=4 * KB, block=4096)  # 12 KB used
    est = estimate_flash([(8192, None)], [8192], new_dirs=0, board=board)
    assert est.used_after == 12 * KB and est.peak == 20 * KB and not est.fits


def test_unknown_block_is_about() -> None:
    est = estimate_flash([(1, None)], [], new_dirs=0, board=FlashFacts(10_000, 9000, None))
    assert est.block == DEFAULT_BLOCK and est.approximate
    assert est.line().startswith("after sync: about ")


def test_plan_carries_old_sizes_and_budget(tmp_path: Path) -> None:
    (tmp_path / "lib").mkdir()
    (tmp_path / "a.py").write_bytes(b"x" * 5000)
    (tmp_path / "lib" / "b.py").write_bytes(b"y")
    local = mpy_sync.scan_local(tmp_path)
    remote = {"a.py": RemoteFile("a.py", 100), "old.py": RemoteFile("old.py", 9000)}
    board = FlashFacts(64 * KB, 32 * KB, 4096)
    plan = make_plan(
        local, remote, local_root=tmp_path, delete_remote=True, remote_hashes={}, budget=board
    )
    by = {i.rel: i for i in plan.items}
    assert by["a.py"].old_size == 100 and by["lib/b.py"].old_size is None
    est = plan.flash_estimate()
    assert est is not None
    # a.py 4096 -> 8192 (+4096), lib dir +4096, lib/b.py +4096, old.py -12288
    assert est.used_after == 32 * KB + 4096 + 4096 + 4096 - 12288
    assert make_plan(local, remote, local_root=tmp_path).flash_estimate() is None
    assert isinstance(local["a.py"], LocalFile)


def test_describe_board() -> None:
    facts = BoardFacts(
        version=(1, 24, 0),
        build="v1.24.0 on 2024-10-25",
        machine="Raspberry Pi Pico with RP2040",
        platform="rp2",
        mpy_version=6,
        mpy_sub=3,
        arch="armv6m",
        fs_total=1441792,
        fs_free=1400832,
        mem_free=180_000,
        mem_alloc=20_000,
        freq=125_000_000,
    )
    text = describe_board(facts)
    assert "MicroPython 1.24.0" in text and "v1.24.0 on 2024-10-25" in text
    assert "Machine: Raspberry Pi Pico with RP2040" in text
    assert "RAM: 175.8 KB free of 195.3 KB" in text
    assert "Flash: 1.3 MB free of 1.4 MB (40.0 KB used)" in text
    assert "CPU frequency: 125 MHz" in text
    assert ".mpy format: 6.3 (armv6m)" in text
    empty = describe_board(BoardFacts())
    assert empty.count("unknown") >= 5
