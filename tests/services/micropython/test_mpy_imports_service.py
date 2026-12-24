"""The import check's lookups: project folders, the stored module list of a board, the
package index that is already cached (nothing is fetched)."""

from __future__ import annotations

from pathlib import Path

from tests.fake_micropython import FakeBoard
from tests.fake_mip_site import FakeSite
from tests.services.micropython.mpy_helpers import make_session, run

from untitled3000.services.micropython import mip
from untitled3000.services.micropython.imports import (
    board_label,
    cached_modules,
    local_module_names,
)
from untitled3000.services.micropython.probe import probe


def test_local_module_names(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    sync = proj / "firmware"
    (sync / "lib" / "aioble").mkdir(parents=True)
    (sync / "lib" / "aioble" / "__init__.py").write_text("", encoding="utf-8")
    (sync / "lib" / "urequests.mpy").write_bytes(b"")
    (sync / "drivers").mkdir()
    (sync / "drivers" / "led.py").write_text("", encoding="utf-8")  # a namespace package
    (sync / "empty").mkdir()  # no Python file: not a module
    (sync / "__pycache__").mkdir()
    (sync / "__pycache__" / "x.py").write_text("", encoding="utf-8")
    (sync / ".venv").mkdir()
    (sync / ".venv" / "a.py").write_text("", encoding="utf-8")
    (sync / "typings").mkdir()
    (sync / "typings" / "machine.pyi").write_text("", encoding="utf-8")
    (sync / "main.py").write_text("", encoding="utf-8")
    (sync / "notes.txt").write_text("", encoding="utf-8")
    (proj / "shared.py").write_text("", encoding="utf-8")  # the project root is not on the board
    names = local_module_names(sync)
    assert names == {"aioble", "urequests", "drivers", "main"}
    assert local_module_names(tmp_path / "nowhere") == frozenset()


def test_cached_modules_follow_a_probe(board: FakeBoard) -> None:
    async def go() -> None:
        s = make_session(board)
        await s.connect()
        assert cached_modules(s.info) is None  # never read: not guessed, not asked
        r = await probe(s)
        assert r.facts is not None and r.facts.modules is not None
        assert cached_modules(s.info) == r.facts.modules
        assert "RP2040" in board_label(s.info) and "1.24.0" in board_label(s.info)
        await s.disconnect()

    run(go())
    assert cached_modules(None) is None and board_label(None) == ""


def test_cached_index_is_never_fetched() -> None:
    site = FakeSite()
    site.add_index(["aioble"])
    mip._SHARED_CACHE.by_url.clear()
    try:
        assert mip.cached_index() is None
        assert site.requests == []
        run(mip.find_in_index("aioble", http=site))
        entries = mip.cached_index()
        assert entries is not None and "aioble" in entries
        assert mip.cached_index("http://not-https.example") is None
    finally:
        mip._SHARED_CACHE.by_url.clear()
