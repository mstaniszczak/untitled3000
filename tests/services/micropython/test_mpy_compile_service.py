"""Compiling at sync with a fake mpy-cross: cache, errors, format check, the managed
environment (fake uv), and a whole sync on the fake board. No real tool, board or network."""

from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import Coroutine
from pathlib import Path
from typing import Any

import pytest
from mpy_helpers import Recorder, make_session
from tests.fake_micropython import FakeBoard

from untitled3000.core.mpy_compile import MpyCompileOptions
from untitled3000.services.micropython.mpycross import (
    MpyCrossEnv,
    MpyCrossError,
    SyncCompiler,
    ToolNeeded,
    make_compiler,
    requirement_for,
)

TESTS = Path(__file__).resolve().parents[2]
FAKE_CROSS = [sys.executable, str(TESTS / "fake_mpy_cross.py")]


def run[T](coro: Coroutine[Any, Any, T]) -> T:
    return asyncio.run(coro)


class StubEnv:
    """Stands in for MpyCrossEnv: the argv is the fake script."""

    requirement = "mpy-cross>=1.24.0,<1.25.0"

    def __init__(self, ready: bool = True) -> None:
        self.ready = ready
        self.ensured = 0

    async def ensure(self, progress: Any = None) -> list[str]:
        self.ensured += 1
        self.ready = True
        return FAKE_CROSS


@pytest.fixture
def log(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    p = tmp_path / "cross.jsonl"
    monkeypatch.setenv("FAKE_MPY_LOG", str(p))
    return p


def calls(log: Path) -> list[list[str]]:
    if not log.exists():
        return []
    return [json.loads(x) for x in log.read_text(encoding="utf-8").splitlines()]


def project(root: Path) -> None:
    files = {
        "main.py": "import lib.util\n",
        "lib/util.py": "def f():\n    return 1\n",
        "boot.py": "pass\n",
        "data.json": "{}",
    }
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(text.encode())


def compiler(tmp_path: Path, **kw: Any) -> SyncCompiler:
    return SyncCompiler(
        FAKE_CROSS,
        kw.pop("options", MpyCompileOptions(True)),
        kw.pop("board", 6),
        "fake 1.29",
        tmp_path / "build",
    )


def build(c: SyncCompiler, root: Path) -> Any:
    from untitled3000.core import mpy_sync

    return run(c.build(mpy_sync.scan_local(root)))


def test_build_compiles_cached_and_skips_excluded(tmp_path: Path, log: Path) -> None:
    root = tmp_path / "p"
    project(root)
    c = compiler(tmp_path)
    res = build(c, root)
    assert sorted(res.local) == ["boot.py", "data.json", "lib/util.mpy", "main.py"]
    assert res.superseded == {"lib/util.py": "lib/util.mpy"} and res.compiled == 1
    out = res.local["lib/util.mpy"]
    assert out.path.parent == tmp_path / "build" and out.source == "lib/util.py"
    assert out.path.read_bytes()[:3] == b"M\x06\x03"
    args = calls(log)[0]
    assert args[args.index("-s") + 1] == "lib/util.py" and "-O3" not in args
    again = build(c, root)  # same source, tool and level: from the cache, no process
    assert again.cached == 1 and again.compiled == 0 and len(calls(log)) == 1
    (root / "lib" / "util.py").write_bytes(b"def f():\n    return 2\n")
    assert build(c, root).compiled == 1 and len(calls(log)) == 2


def test_opt_level_is_passed_and_keys_the_cache(tmp_path: Path, log: Path) -> None:
    root = tmp_path / "p"
    project(root)
    build(compiler(tmp_path), root)
    res = build(compiler(tmp_path, options=MpyCompileOptions(True, opt_level=3)), root)
    assert res.compiled == 1
    assert "-O3" in calls(log)[-1]


def test_a_source_error_blocks_that_file(tmp_path: Path, log: Path) -> None:
    root = tmp_path / "p"
    project(root)
    (root / "bad.py").write_bytes(b"x = 1\ny = (\n")
    res = build(compiler(tmp_path), root)
    assert "bad.py" in res.local and "bad.mpy" not in res.local  # kept as it is
    assert "lib/util.mpy" in res.local  # the good file still compiles
    [problem] = res.problems
    assert problem.rel == "bad.py" and problem.line is not None
    assert "compile error" in res.blocked["bad.py"]
    assert not any(p.suffix == ".tmp" for p in (tmp_path / "build").iterdir())


def test_a_wrong_mpy_format_is_an_error_naming_both(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_MPY_FORMAT", "5")
    root = tmp_path / "p"
    project(root)
    with pytest.raises(MpyCrossError, match=r"format 5.*format 6"):
        build(compiler(tmp_path), root)


def info(board: FakeBoard) -> Any:
    async def go() -> Any:
        s = make_session(board, Recorder())
        await s.connect()
        try:
            return s.info
        finally:
            await s.disconnect()

    return run(go())


def test_make_compiler_asks_before_downloading(tmp_path: Path, log: Path) -> None:
    board = FakeBoard()
    di = info(board)
    stub = StubEnv(ready=False)
    needed = run(make_compiler(di, MpyCompileOptions(True), env=stub, cache=tmp_path / "b"))
    assert isinstance(needed, ToolNeeded) and stub.ensured == 0 and not calls(log)
    ready = run(
        make_compiler(
            di,
            MpyCompileOptions(True),
            allow_download=True,
            env=stub,
            cache=tmp_path / "b",
        )
    )
    assert isinstance(ready, SyncCompiler) and stub.ensured == 1
    assert ready.tool_version.startswith("MicroPython v1.29.0")
    argv = [c for c in calls(log)]
    assert argv[0] == ["--version"] and "-o" in argv[1]  # version, then a probe compile
    assert not list((tmp_path / "b").glob(".probe-*"))


def test_make_compiler_refuses_a_mismatch_before_anything(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    di = info(FakeBoard())
    monkeypatch.setenv("FAKE_MPY_FORMAT", "5")
    with pytest.raises(MpyCrossError, match=r"format 5 .*format 6.*firmware 1\.24\.0"):
        run(
            make_compiler(
                di,
                MpyCompileOptions(True),
                env=StubEnv(),
                cache=tmp_path / "b",
            )
        )


def test_make_compiler_needs_board_facts(tmp_path: Path) -> None:
    with pytest.raises(MpyCrossError, match="Connect to the board"):
        run(make_compiler(None, MpyCompileOptions(True), env=StubEnv(), cache=tmp_path))
    di = info(FakeBoard(mpy=None))
    with pytest.raises(MpyCrossError, match=r"does not tell which \.mpy"):
        run(make_compiler(di, MpyCompileOptions(True), env=StubEnv(), cache=tmp_path))


def test_requirement_follows_the_firmware_line() -> None:
    assert requirement_for((1, 24, 0)) == "mpy-cross>=1.24.0,<1.25.0"
    assert requirement_for((1, 29, 3)) == "mpy-cross>=1.29.0,<1.30.0"


def test_env_is_built_for_the_firmware_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_UV_LOG", str(tmp_path / "uv.jsonl"))
    env = MpyCrossEnv(
        (1, 24, 0),
        tmp_path / "tools" / "1.24",
        uv=lambda: [sys.executable, str(TESTS / "fake_uv.py")],
        env={"UV_CACHE_DIR": str(tmp_path / "uvc")},
    )
    assert not env.ready
    lines: list[str] = []
    argv = run(env.ensure(lines.append))
    assert argv[1:] == ["-m", "mpy_cross"] and env.ready
    assert lines[0].startswith("Preparing mpy-cross>=1.24.0,<1.25.0")
    req = next((tmp_path / "tools" / "1.24" / "mpy-cross").glob("*/u3k-requirements.txt"))
    assert req.read_text(encoding="utf-8").strip() == "mpy-cross>=1.24.0,<1.25.0"
    monkeypatch.setenv("FAKE_UV_FAIL", "any")
    other = MpyCrossEnv(
        (1, 25, 0),
        tmp_path / "tools" / "1.25",
        uv=lambda: [sys.executable, str(TESTS / "fake_uv.py")],
        env={"UV_CACHE_DIR": str(tmp_path / "uvc")},
    )
    with pytest.raises(MpyCrossError, match=r"Could not prepare mpy-cross.*try again"):
        run(other.ensure())


def test_a_sync_uploads_the_mpy_and_removes_the_stale_source(tmp_path: Path) -> None:
    root = tmp_path / "p"
    project(root)
    board = FakeBoard(files={"/lib/util.py": "old source\n", "/main.py": "import lib.util\n"})
    c = compiler(tmp_path)

    async def go() -> Any:
        s = make_session(board, Recorder())
        await s.connect()
        try:
            plan = await s.plan_sync(root, compiler=c, excludes=["*.json"])
            by = {i.rel: i for i in plan.items}
            assert (
                by["lib/util.mpy"].action == "upload" and by["lib/util.mpy"].source == "lib/util.py"
            )
            assert by["lib/util.py"].action == "delete"
            assert not plan.problems
            return await s.apply_sync(plan)
        finally:
            await s.disconnect()

    res = run(go())
    assert res.ok
    assert (board.fs.get("/lib/util.mpy") or b"")[:3] == b"M\x06\x03"
    assert board.fs.get("/lib/util.py") is None
    assert board.fs.get("/main.py") == b"import lib.util\n"
