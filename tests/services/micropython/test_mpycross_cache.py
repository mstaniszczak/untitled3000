from __future__ import annotations

import os
from pathlib import Path

from untitled3000.services.micropython.mpycross import prune_build_cache

NOW = 10_000_000.0
DAY = 86400.0


def _file(root: Path, name: str, size: int, age: float) -> Path:
    p = root / name
    p.write_bytes(b"x" * size)
    os.utime(p, (NOW - age, NOW - age))
    return p


def test_old_files_are_removed_and_recent_kept(tmp_path: Path) -> None:
    old = _file(tmp_path, "old.mpy", 10, 40 * DAY)
    new = _file(tmp_path, "new.mpy", 10, 2 * DAY)
    assert prune_build_cache(tmp_path, now=NOW) == 1
    assert not old.exists()
    assert new.exists()


def test_size_cap_drops_least_recently_used_first(tmp_path: Path) -> None:
    a = _file(tmp_path, "a.mpy", 100, 5 * DAY)
    b = _file(tmp_path, "b.mpy", 100, 4 * DAY)
    c = _file(tmp_path, "c.mpy", 100, 3 * DAY)
    assert prune_build_cache(tmp_path, now=NOW, max_bytes=250) == 1
    assert not a.exists()
    assert b.exists()
    assert c.exists()


def test_young_files_are_never_deleted_even_over_the_cap(tmp_path: Path) -> None:
    a = _file(tmp_path, "a.mpy", 100, 60)
    t = _file(tmp_path, "a.123.tmp", 100, 10)
    assert prune_build_cache(tmp_path, now=NOW, max_bytes=1) == 0
    assert a.exists()
    assert t.exists()


def test_stale_tmp_files_go_and_folders_stay(tmp_path: Path) -> None:
    t = _file(tmp_path, "x.1.tmp", 5, 40 * DAY)
    (tmp_path / "sub").mkdir()
    assert prune_build_cache(tmp_path, now=NOW) == 1
    assert not t.exists()
    assert (tmp_path / "sub").is_dir()


def test_missing_folder_is_fine(tmp_path: Path) -> None:
    assert prune_build_cache(tmp_path / "nope", now=NOW) == 0


def test_a_symlink_is_never_followed_or_deleted(tmp_path: Path) -> None:
    import pytest

    outside = tmp_path / "outside"
    outside.mkdir()
    target = _file(outside, "precious.mpy", 100, 60 * DAY)
    root = tmp_path / "cache"
    root.mkdir()
    link = root / "link.mpy"
    try:
        link.symlink_to(target)
    except OSError, NotImplementedError:
        pytest.skip("symlinks need a privilege here")
    assert prune_build_cache(root, now=NOW, max_bytes=1) == 0
    assert link.is_symlink()
    assert target.exists()
