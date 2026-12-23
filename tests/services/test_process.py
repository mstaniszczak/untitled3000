from __future__ import annotations

import asyncio
import re
import sys
import time
from pathlib import Path

import pytest

from untitled3000.services import process


def _feed(chunks: list[bytes]) -> asyncio.StreamReader:
    r = asyncio.StreamReader()
    for c in chunks:
        r.feed_data(c)
    r.feed_eof()
    return r


async def _collect(chunks: list[bytes], chunk_size: int) -> list[bytes]:
    out: list[bytes] = []
    async for batch in process.iter_lines(_feed(chunks), chunk_size=chunk_size):
        assert batch  # never empty batches
        out.extend(batch)
    return out


@pytest.mark.parametrize("chunk_size", [1, 2, 3, 7, 1 << 16])
def test_iter_lines_handles_chunk_boundaries(chunk_size: int) -> None:
    data = b"alpha\r\nbeta\n\ngamma\r\n" + b"x" * 3000 + b"\nlast-no-newline"
    lines = asyncio.run(_collect([data], chunk_size))
    assert lines == [b"alpha", b"beta", b"", b"gamma", b"x" * 3000, b"last-no-newline"]


def test_iter_lines_empty_stream() -> None:
    assert asyncio.run(_collect([], 16)) == []


def test_run_collects_output() -> None:
    r = asyncio.run(
        process.run(
            [sys.executable, "-c", "import sys; print('hi'); print('err', file=sys.stderr)"]
        )
    )
    assert r.returncode == 0
    assert r.stdout.strip() == b"hi"
    assert r.stderr.strip() == b"err"


def test_run_passes_input_and_cwd(tmp_path: Path) -> None:
    code = "import os, sys; sys.stdout.write(os.getcwd() + '|' + sys.stdin.read())"
    r = asyncio.run(process.run([sys.executable, "-c", code], cwd=tmp_path, input=b"data"))
    cwd, _, rest = r.stdout.decode().partition("|")
    assert Path(cwd).resolve() == tmp_path.resolve()
    assert rest == "data"


def test_run_timeout_kills() -> None:
    async def main() -> float:
        t0 = time.perf_counter()
        with pytest.raises(TimeoutError):
            await process.run([sys.executable, "-c", "import time; time.sleep(30)"], timeout=0.5)
        return time.perf_counter() - t0

    assert asyncio.run(main()) < 10


def _heartbeat_script(path: Path, spawn_child: bool) -> str:
    # Parent (optionally) starts a grandchild; both append to a heartbeat file every 50 ms.
    child = (
        "import subprocess, sys\n"
        f"subprocess.Popen([sys.executable, '-c', {_beat(path / 'child.txt')!r}])\n"
        if spawn_child
        else ""
    )
    return child + _beat(path / "parent.txt")


def _beat(f: Path) -> str:
    return f"import time\nwhile True:\n    open({str(f)!r}, 'a').write('x')\n    time.sleep(0.05)\n"


def _grows(f: Path, wait: float = 0.4) -> bool:
    before = f.stat().st_size if f.exists() else 0
    time.sleep(wait)
    after = f.stat().st_size if f.exists() else 0
    return after > before


def _wait_exists(f: Path, timeout: float = 15) -> None:
    t0 = time.perf_counter()
    while not f.exists():
        assert time.perf_counter() - t0 < timeout, f"{f} never appeared"
        time.sleep(0.05)


def test_cancel_kills_process_tree(tmp_path: Path) -> None:
    script = _heartbeat_script(tmp_path, spawn_child=True)

    async def main() -> None:
        async def worker() -> None:
            async with process.running([sys.executable, "-c", script]) as proc:
                await proc.wait()

        task = asyncio.create_task(worker())
        for _ in range(300):
            if (tmp_path / "child.txt").exists():
                break
            await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(main())
    _wait_exists(tmp_path / "parent.txt")
    _wait_exists(tmp_path / "child.txt")
    time.sleep(0.2)  # let any in-flight write finish
    assert not _grows(tmp_path / "parent.txt")
    assert not _grows(tmp_path / "child.txt")


def test_kill_tree_after_the_parent_exited_kills_what_it_left(tmp_path: Path) -> None:
    """A parent that exits by itself (a plugin backend after ``$/shutdown``, a language
    server after ``exit``) leaves its children running: ``kill_tree`` still ends them."""
    script = (
        "import subprocess, sys\n"
        f"subprocess.Popen([sys.executable, '-c', {_beat(tmp_path / 'child.txt')!r}])\n"
    )

    async def main() -> None:
        proc = await process.spawn([sys.executable, "-c", script], stdout=False, stderr=False)
        assert await proc.wait() == 0
        _wait_exists(tmp_path / "child.txt")
        await process.kill_tree(proc)

    asyncio.run(main())
    time.sleep(0.2)  # let any in-flight write finish
    assert not _grows(tmp_path / "child.txt")


def test_leaving_block_early_kills(tmp_path: Path) -> None:
    script = "import sys, time\nprint('ready', flush=True)\ntime.sleep(30)\n"

    async def main() -> int | None:
        async with process.running([sys.executable, "-c", script]) as proc:
            assert proc.stdout is not None
            assert (await proc.stdout.readline()).strip() == b"ready"
        return proc.returncode

    assert asyncio.run(main()) is not None


def test_spawn_without_pipes() -> None:
    async def main() -> int:
        proc = await process.spawn([sys.executable, "-c", "print(1)"], stdout=False, stderr=False)
        assert proc.stdout is None
        return await proc.wait()

    assert asyncio.run(main()) == 0


def test_stopping_early_with_unread_output_does_not_hang() -> None:
    # Child floods stdout; we read a little and walk away. The StreamReader buffer fills,
    # reading is paused, and Process.wait() (3.12: waits for pipes) must still return.
    script = "import sys\nwhile True:\n    sys.stdout.write('x' * 65536 + chr(10))\n"

    async def once(cancel: bool) -> None:
        async def worker() -> None:
            async with process.running([sys.executable, "-c", script]) as proc:
                assert proc.stdout is not None
                await proc.stdout.read(10)
                await asyncio.sleep(0.3)  # let the pipe and the reader buffer fill up
                if cancel:
                    await asyncio.sleep(30)

        task = asyncio.create_task(worker())
        if cancel:
            await asyncio.sleep(0.6)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 15)
        else:
            await asyncio.wait_for(task, 15)

    asyncio.run(once(cancel=False))
    asyncio.run(once(cancel=True))


@pytest.mark.skipif(sys.platform != "win32", reason="batch files are a Windows thing")
@pytest.mark.parametrize(
    "arg",
    [
        "a&echo.>marker&.php",  # injected a command before the fix
        "a&echo injected>marker&.php",
        "a|b.php",
        "50%PATH%.toy",
        'say "hi".toy',
        "-x.php",
        "x^y (1).toy",
        "trailing\\",
    ],
)
def test_a_batch_file_gets_every_argument_unchanged(tmp_path: Path, arg: str) -> None:
    """npm / Composer shims are .cmd files run by cmd.exe: a file name with cmd's special
    characters is one argument and never a second command."""
    dump = tmp_path / "dump.py"
    dump.write_text(
        "import sys, pathlib\npathlib.Path(sys.argv[1]).write_text("
        "repr(sys.argv[2:]), encoding='utf-8')\n",
        encoding="utf-8",
    )
    shim = tmp_path / "tool.cmd"
    shim.write_text(f'@"{sys.executable}" "{dump}" %*\r\n', encoding="utf-8")
    out = tmp_path / "out.txt"
    res = asyncio.run(process.run([str(shim), str(out), arg, "--two"], cwd=tmp_path, timeout=30))
    assert res.returncode == 0, res.stderr
    assert out.read_text(encoding="utf-8") == repr([arg, "--two"])
    assert not (tmp_path / "marker").exists()


def test_batch_detection() -> None:
    assert process.is_batch(r"C:\p\node_modules\.bin\prettier.CMD")
    assert process.is_batch("x.bat") and not process.is_batch("x.exe")


def test_batch_line_quotes_only_what_cmd_would_read() -> None:
    assert process.batch_line(["C:\\p\\tsc.cmd", "--lsp", "--stdio", "--path=a/b.c"]) == (
        "C:\\p\\tsc.cmd --lsp --stdio --path=a/b.c"
    )
    assert process.batch_line(["t.cmd", "a&b", "x y", "", "50%"]) == (
        't.cmd "a&b" "x y" "" "50"^%""'
    )


def test_batch_line_escapes_the_program_path_bare() -> None:
    """The batch file reads its own path as %0 / %~dp0: no quotes, no ``"``-closing around %."""
    assert process.batch_line([r"C:\100% (x)\a,b;c=d\t.cmd", "x"]) == (
        r"C:\100^%^ ^(x^)\a^,b^;c^=d\t.cmd x"
    )


@pytest.mark.parametrize("char", list("&^|<>"))
def test_batch_line_refuses_a_folder_the_batch_file_would_run(char: str) -> None:
    with pytest.raises(ValueError, match=r"folder name contains .*" + re.escape(repr(char)[1:-1])):
        process.batch_line([f"C:\\a{char}b\\t.cmd", "x"])


#: what a Windows folder name may contain that cmd.exe reads specially (``"`` ``<`` ``>`` ``|``
#: are not allowed in a file name)
_FOLDER_NAMES = [
    "zażółć app more",
    "100% (x)",
    "p%PATH%x",
    "100%",
    "e!f",
    "h'i",
    "a,b;c=d",
    "(g) [h] {i}",
    "two  spaces",
]
_SHIM = (
    "@ECHO off\r\nGOTO start\r\n:find_dp0\r\nSET dp0=%~dp0\r\nEXIT /b\r\n:start\r\n"
    "SETLOCAL\r\nCALL :find_dp0\r\n"
    '"{py}" "%dp0%\\..\\x\\cli.py" %*\r\n'
)
_NASTY_ARGS = ["a&b", "50%PATH%", "x^y", "!z!", "q (1)", 'say "hi"', "t\\", "a|b>c<d", "-x.php"]


def _npm_shim(folder: Path) -> Path:
    """An npm-shaped shim in ``<folder>/.bin`` and the program it starts in ``<folder>/x``."""
    (folder / "x").mkdir(parents=True)
    (folder / "x" / "cli.py").write_text(
        "import sys, pathlib\npathlib.Path(sys.argv[1]).write_text("
        "repr(sys.argv[2:]), encoding='utf-8')\n",
        encoding="utf-8",
    )
    (folder / ".bin").mkdir()
    shim = folder / ".bin" / "tool.cmd"
    shim.write_text(_SHIM.format(py=sys.executable), encoding="utf-8")
    return shim


@pytest.mark.skipif(sys.platform != "win32", reason="batch files are a Windows thing")
@pytest.mark.parametrize("name", _FOLDER_NAMES)
def test_a_batch_file_in_a_folder_with_special_characters_runs(tmp_path: Path, name: str) -> None:
    """The program folder, the file argument and other arguments may all hold cmd's special
    characters: the shim finds its program through %~dp0 and gets every argument unchanged."""
    shim = _npm_shim(tmp_path / name)
    out = tmp_path / "out.txt"
    res = asyncio.run(process.run([str(shim), str(out), *_NASTY_ARGS], cwd=tmp_path, timeout=30))
    assert res.returncode == 0, res.stderr
    assert out.read_text(encoding="utf-8") == repr(_NASTY_ARGS)
    assert res.stderr == b""


@pytest.mark.skipif(sys.platform != "win32", reason="batch files are a Windows thing")
@pytest.mark.parametrize("name", ["a&b", "c^d", "x&cd&y"])
def test_a_batch_file_in_a_folder_without_a_short_name_is_refused(
    tmp_path: Path, name: str
) -> None:
    """``SET dp0=%~dp0`` in the shim would run the folder name as commands; these names are
    valid 8.3 names themselves, so there is no safer short form: refused with a readable
    message, nothing runs."""
    shim = _npm_shim(tmp_path / name)
    out = tmp_path / "out.txt"
    with pytest.raises(ValueError, match="folder name contains"):
        asyncio.run(process.run([str(shim), str(out), "a"], cwd=tmp_path, timeout=30))
    assert not out.exists()
    assert not (tmp_path / "marker").exists()
    assert not (tmp_path / name / "marker").exists()


@pytest.mark.skipif(sys.platform != "win32", reason="batch files are a Windows thing")
@pytest.mark.parametrize(
    "name", ["documents x&md marker&y", "zażółć documents & more", "documents a^b"]
)
def test_a_batch_file_in_a_folder_with_an_ampersand_runs_by_its_short_name(
    tmp_path: Path, name: str
) -> None:
    from untitled3000.platform.winshort import short_path

    shim = _npm_shim(tmp_path / name)
    short = short_path(str(shim))
    if short is None or "&" in short or "^" in short:
        pytest.skip("this volume has no short (8.3) names without & or ^")
    out = tmp_path / "out.txt"
    res = asyncio.run(process.run([str(shim), str(out), *_NASTY_ARGS], cwd=tmp_path, timeout=30))
    assert res.returncode == 0, res.stderr
    assert out.read_text(encoding="utf-8") == repr(_NASTY_ARGS)
    assert res.stderr == b""
    assert not (tmp_path / "marker").exists()


@pytest.mark.skipif(sys.platform != "win32", reason="batch files are a Windows thing")
def test_a_short_name_keeps_an_early_ampersand_so_the_folder_is_still_refused(
    tmp_path: Path,
) -> None:
    """8.3 names keep ``&`` and ``^`` (``Tom & Jerry`` -> ``TOM&JE~1``): no way out."""
    from untitled3000.platform.winshort import short_path

    shim = _npm_shim(tmp_path / "Tom & Jerry")
    short = short_path(str(shim))
    assert short is None or "&" in short
    with pytest.raises(ValueError, match="no short"):
        asyncio.run(process.run([str(shim), "x"], cwd=tmp_path, timeout=30))


def test_batch_line_uses_the_short_path_for_an_unsafe_folder() -> None:
    short = {r"C:\Tom & Jerry\t.cmd": r"C:\TOMJER~1\t.cmd"}.get
    assert process.batch_line([r"C:\Tom & Jerry\t.cmd", "x"], short) == r"C:\TOMJER~1\t.cmd x"
    with pytest.raises(ValueError, match="no short"):
        process.batch_line([r"C:\Tom & Jerry\t.cmd"], lambda _p: r"C:\Tom & Jerry\t.cmd")
    # a safe path never asks for a short one
    asked: list[str] = []

    def never(p: str) -> str | None:
        asked.append(p)
        return None

    assert process.batch_line(["C:\\a b\\t.cmd"], never) == r"C:\a^ b\t.cmd"
    assert asked == []


#: cmd.exe splits words on these as on a space
_UNICODE_SPACES = ["\t", "\u00a0", "\u0085", "\u1680", "\u2003", "\u2028", "\u202f", "\u3000"]


@pytest.mark.skipif(sys.platform != "win32", reason="batch files are a Windows thing")
@pytest.mark.parametrize("space", _UNICODE_SPACES)
def test_a_batch_file_in_a_folder_with_a_unicode_space_runs(tmp_path: Path, space: str) -> None:
    try:
        shim = _npm_shim(tmp_path / f"a{space}b")
    except OSError:
        pytest.skip("the file system refuses this character in a name")
    out = tmp_path / "out.txt"
    res = asyncio.run(process.run([str(shim), str(out), "x"], cwd=tmp_path, timeout=30))
    assert res.returncode == 0, res.stderr
    assert out.read_text(encoding="utf-8") == "['x']"


@pytest.mark.skipif(sys.platform != "win32", reason="batch files are a Windows thing")
@pytest.mark.parametrize("folder", ["100% rel", "@x", "a b"])
def test_a_relative_batch_program_is_taken_from_the_cwd(tmp_path: Path, folder: str) -> None:
    (tmp_path / "sub").mkdir()
    _npm_shim(tmp_path / folder)
    out = tmp_path / "out.txt"
    for prog in (f"{folder}\\.bin\\tool.cmd", f"sub\\..\\{folder}\\.bin\\tool.cmd"):
        out.unlink(missing_ok=True)
        res = asyncio.run(process.run([prog, str(out), "x"], cwd=tmp_path, timeout=30))
        assert res.returncode == 0, (prog, res.stderr)
        assert out.read_text(encoding="utf-8") == "['x']"
