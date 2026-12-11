from __future__ import annotations

import asyncio
import os
import sys
import threading
from pathlib import Path

import pytest

from untitled3000.core import file_index as _fi
from untitled3000.core.file_index import (
    FileIndex,
    from_rel,
    list_files,
    list_files_walk,
    normalize_root,
    resolve_rg,
    to_rel,
)
from untitled3000.core.ignore import IgnoreRules
from untitled3000.services.search.rg import list_files_rg


@pytest.mark.skipif(sys.platform != "win32", reason="winget is Windows-only")
def test_resolve_rg_finds_winget_package_when_not_on_path(tmp_path, monkeypatch) -> None:
    exe = (
        tmp_path
        / "Microsoft"
        / "WinGet"
        / "Packages"
        / "BurntSushi.ripgrep.MSVC_x"
        / "ripgrep-16.0.0-x86_64-pc-windows-msvc"
        / "rg.exe"
    )
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(_fi.programs, "which", lambda name, path=None: None)
    monkeypatch.setattr(_fi.os, "name", "nt")
    assert _fi.resolve_rg(None) == str(exe)


def write(root: Path, rel: str, text: str = "x") -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(text.encode())


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    root = tmp_path / "proj"
    for rel in [
        "README.md",
        "src/app/main.py",
        "src/app/view.py",
        "src/app/__pycache__/main.cpython-312.pyc",
        "src/gen/out.py",
        "web/node_modules/react/index.js",
        "web/app.js",
        "web/app.min.js",
        "build/x.o",
        "logs/a.log",
        "logs/keep.log",
        ".hidden/conf.txt",
        ".git/config",
        "zażółć/plik.txt",
        "docs/out/index.html",
        "out/root_only.txt",
    ]:
        write(root, rel)
    write(root, ".gitignore", "build/\n*.log\n!keep.log\n")
    write(root, "src/.gitignore", "gen/\n")
    return root


EXCLUDES = ["node_modules", "*.min.js", "/out"]
EXPECTED = sorted(
    [
        ".gitignore",
        ".hidden/conf.txt",
        "README.md",
        "docs/out/index.html",
        "logs/keep.log",
        "src/.gitignore",
        "src/app/main.py",
        "src/app/view.py",
        "web/app.js",
        "zażółć/plik.txt",
    ]
)


def test_walk_respects_rules(tree: Path) -> None:
    rules = IgnoreRules.for_root(tree, EXCLUDES)
    assert sorted(list_files_walk(str(tree), rules)) == EXPECTED


def test_walk_subdir_and_batches(tree: Path) -> None:
    rules = IgnoreRules.for_root(tree, EXCLUDES)
    batches: list[list[str]] = []
    got = list_files_walk(str(tree), rules, subdir="src", on_batch=batches.append, batch_size=1)
    assert sorted(got) == ["src/.gitignore", "src/app/main.py", "src/app/view.py"]
    assert sorted(p for b in batches for p in b) == sorted(got)
    assert list_files_walk(str(tree), rules, subdir="build") == []


def test_walk_cancel_stops_early(tree: Path) -> None:
    ev = threading.Event()
    ev.set()
    assert list_files_walk(str(tree), IgnoreRules.for_root(tree), cancel=ev) == []


def test_rg_matches_walk(tree: Path, rg_exe: str) -> None:
    rules = IgnoreRules.for_root(tree, EXCLUDES)
    batches: list[list[str]] = []

    async def main() -> tuple[list[str], str]:
        return await list_files(
            str(tree), rules, rg_path=rg_exe, rg_lister=list_files_rg, on_batch=batches.append
        )

    paths, backend = asyncio.run(main())
    assert backend == "rg"
    assert sorted(paths) == EXPECTED
    assert sorted(p for b in batches for p in b) == EXPECTED


def test_rg_subdir(tree: Path, rg_exe: str) -> None:
    rules = IgnoreRules.for_root(tree, EXCLUDES)
    paths, _ = asyncio.run(
        list_files(str(tree), rules, rg_path=rg_exe, rg_lister=list_files_rg, subdir="src")
    )
    assert sorted(paths) == ["src/.gitignore", "src/app/main.py", "src/app/view.py"]


def test_missing_rg_falls_back_to_walk(tree: Path, tmp_path: Path) -> None:
    rules = IgnoreRules.for_root(tree, EXCLUDES)
    bogus = str(tmp_path / "no-such-rg.exe")
    batches: list[list[str]] = []
    paths, backend = asyncio.run(
        list_files(
            str(tree), rules, rg_path=bogus, rg_lister=list_files_rg, on_batch=batches.append
        )
    )
    assert backend == "walk"
    assert sorted(paths) == EXPECTED
    assert sorted(p for b in batches for p in b) == EXPECTED


def test_index_build_and_snapshot(tree: Path) -> None:
    idx = FileIndex(tree, IgnoreRules.for_root(tree, EXCLUDES))
    asyncio.run(idx.build(rg_path=None))
    assert idx.ready and idx.backend == "walk"
    v, paths = idx.snapshot()
    assert v == idx.version >= 1
    assert list(paths) == EXPECTED
    assert idx.snapshot() is idx.snapshot()  # cached while unchanged
    assert idx.abspath("src/app/main.py") == tree / "src" / "app" / "main.py"
    assert idx.relpath(tree / "src" / "app" / "main.py") == "src/app/main.py"


def test_incremental_updates(tree: Path) -> None:
    idx = FileIndex(tree, IgnoreRules.for_root(tree, EXCLUDES))
    asyncio.run(idx.build())
    v0 = idx.version
    assert idx.add(["src/app/new.py", tree / "web" / "new.js"]) == 2
    assert idx.version == v0 + 1
    assert "src/app/new.py" in idx and "web/new.js" in idx
    # ignored, outside, duplicate → skipped without a version bump
    assert idx.add(["src/__pycache__/x.pyc", "a.log", tree.parent / "other.py", "README.md"]) == 0
    assert idx.version == v0 + 1
    assert idx.remove([tree / "src" / "app" / "new.py", "missing.py"]) == 1
    assert "src/app/new.py" not in idx
    assert idx.remove_prefix("src/app") == 2
    assert not any(p.startswith("src/app/") for p in idx.paths())
    assert idx.remove_prefix(tree / "nothing") == 0
    v = idx.version
    assert idx.remove_prefix("") == len(EXPECTED) - 2 + 1
    assert idx.version == v + 1
    assert len(idx) == 0


def test_refresh_subtree(tree: Path) -> None:
    idx = FileIndex(tree, IgnoreRules.for_root(tree, EXCLUDES))
    asyncio.run(idx.build())
    write(tree, "src/app/added.py")
    (tree / "src" / "app" / "view.py").unlink()
    write(tree, "web/unrelated_new.js")
    asyncio.run(idx.refresh(tree / "src"))
    assert "src/app/added.py" in idx
    assert "src/app/view.py" not in idx
    assert "web/unrelated_new.js" not in idx  # other subtrees untouched
    assert "README.md" in idx
    # a vanished folder is dropped
    for f in (tree / "zażółć").iterdir():
        f.unlink()
    (tree / "zażółć").rmdir()
    asyncio.run(idx.refresh("zażółć"))
    assert not any(p.startswith("zażółć/") for p in idx.paths())
    with pytest.raises(ValueError):
        asyncio.run(idx.refresh(tree.parent))


def test_changes_during_a_build_survive_it(tree: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # The scan's result used to replace the index wholesale, dropping events that arrived
    # while it ran (a file created / deleted during a rebuild).
    real = _fi.list_files

    async def main() -> None:
        idx = FileIndex(tree, IgnoreRules.for_root(tree, EXCLUDES))
        await idx.build()
        gate = asyncio.Event()

        async def slow(*args: object, **kw: object) -> tuple[list[str], str]:
            got = await real(*args, **kw)  # pyright: ignore[reportArgumentType]
            await gate.wait()
            return got

        monkeypatch.setattr(_fi, "list_files", slow)
        build = asyncio.create_task(idx.build())
        sub = asyncio.create_task(idx.refresh("src"))
        await asyncio.sleep(0.05)
        write(tree, "src/app/during.py")
        assert idx.add(["src/app/during.py"]) == 1
        (tree / "README.md").unlink()
        idx.remove(["README.md"])
        idx.remove(["src/app/view.py"])  # deleted after the scan listed it
        idx.add(["web/tmp.js"])
        idx.remove(["web/tmp.js"])
        gate.set()
        await asyncio.gather(build, sub)
        paths = set(idx.paths())
        assert "src/app/during.py" in paths
        assert "README.md" not in paths
        assert "src/app/view.py" not in paths
        assert "web/tmp.js" not in paths
        assert idx._journals == []
        idx.add(["after.py"])  # no scan running: nothing recorded
        assert idx._journals == []

    asyncio.run(main())


def test_build_cancel(tree: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    stopped = threading.Event()

    def walk(*args: object, cancel: threading.Event, **kwargs: object) -> list[str]:
        # the real walk of this small tree may end before the build is cancelled
        if cancel.wait(10):
            stopped.set()
        return []

    monkeypatch.setattr(_fi, "list_files_walk", walk)

    async def main() -> None:
        idx = FileIndex(tree)
        t = asyncio.create_task(idx.build())
        await asyncio.sleep(0)
        t.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t
        assert not idx.ready

    asyncio.run(main())
    assert stopped.is_set()  # the thread was told to stop


def test_build_missing_root(tmp_path: Path) -> None:
    with pytest.raises(NotADirectoryError):
        asyncio.run(FileIndex(tmp_path / "missing").build())


def test_resolve_rg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = tmp_path / ("rg.exe" if sys.platform == "win32" else "rg")
    fake.write_bytes(b"")
    assert resolve_rg(str(fake)) == str(fake)
    assert resolve_rg(f'"{fake}"') == str(fake)
    monkeypatch.setattr(
        _fi.programs, "which", lambda name, path=None: "/on/path/rg" if name == "rg" else None
    )
    assert resolve_rg("") == "/on/path/rg"
    assert resolve_rg(None) == "/on/path/rg"
    assert resolve_rg(str(tmp_path / "missing")) == "/on/path/rg"
    monkeypatch.setattr(_fi.programs, "which", lambda name, path=None: None)
    monkeypatch.setattr(_fi, "_winget_rg", lambda: None)  # no winget install either
    assert resolve_rg("") is None


@pytest.mark.skipif(sys.platform != "win32", reason="Windows path forms")
@pytest.mark.parametrize(
    ("root", "path", "rel"),
    [
        ("C:\\", "C:\\a\\b.py", "a/b.py"),
        ("C:\\proj", "c:\\PROJ\\Src\\x.py", "Src/x.py"),
        ("C:\\proj", "C:\\project\\x.py", None),
        ("C:\\proj", "D:\\proj\\x.py", None),
        ("\\\\server\\share", "\\\\server\\share\\dir\\f.txt", "dir/f.txt"),
        ("\\\\wsl.localhost\\Ubuntu\\home\\me", "\\\\wsl.localhost\\Ubuntu\\home\\me\\a\\b", "a/b"),
        ("\\\\wsl.localhost\\Ubuntu\\home\\me", "\\\\wsl.localhost\\Ubuntu\\home\\me", ""),
    ],
)
def test_windows_roots(root: str, path: str, rel: str | None) -> None:
    r = normalize_root(root)
    assert to_rel(r, path) == rel
    if rel:
        assert os.path.normcase(str(from_rel(r, rel))) == os.path.normcase(path)


def test_posix_style_roundtrip(tmp_path: Path) -> None:
    r = normalize_root(tmp_path)
    p = tmp_path / "a" / "b.txt"
    assert to_rel(r, p) == "a/b.txt"
    assert from_rel(r, "a/b.txt") == p
    assert from_rel(r, "") == Path(r)


def _old_remove_prefix(paths: list[str], rel: str) -> list[str]:
    """The per-folder removal ``remove_prefixes`` replaced (one pass per folder)."""
    if rel == "":
        return []
    pre = rel + "/"
    return [p for p in paths if not (p.startswith(pre) or p == rel)]


def _synthetic_paths(n_dirs: int, files_per_dir: int) -> list[str]:
    out = []
    for d in range(n_dirs):
        top = f"pkg{d % 7}"
        for f in range(files_per_dir):
            out.append(f"{top}/mod{d}/sub{f % 3}/file{f}.py")
        out.append(f"{top}/mod{d}.py")  # a file next to the folder, sharing its prefix
    out += ["README.md", "pkg0", "pkg0x/y.py"]  # a file named like a folder; a prefix twin
    return out


@pytest.mark.parametrize(
    "folders",
    [
        ["pkg0/mod0"],
        ["pkg0", "pkg1/mod1/sub0"],
        ["pkg0/mod0", "pkg0/mod0/sub1", "missing/dir", "README.md"],  # nested, unknown, a file
        [f"pkg{d % 7}/mod{d}" for d in range(0, 200, 2)],  # > _PREFIX_TUPLE_MAX: ancestor sets
        [f"pkg{d % 7}/mod{d}/sub{d % 3}" for d in range(150)] + ["pkg3"],
    ],
)
def test_remove_prefixes_matches_one_removal_per_folder(tmp_path: Path, folders: list[str]) -> None:
    paths = _synthetic_paths(200, 6)
    idx = FileIndex(tmp_path)
    idx.replace(paths)
    expected = paths
    for rel in folders:
        expected = _old_remove_prefix(expected, rel)
    v = idx.version
    assert idx.remove_prefixes(folders) == len(paths) - len(expected)
    assert list(idx.paths()) == expected  # order kept
    assert idx.version == v + 1
    assert "pkg0x/y.py" in idx  # "pkg0" removes "pkg0/…" and "pkg0", never "pkg0x/…"


def test_remove_prefixes_absolute_root_and_outside(tmp_path: Path) -> None:
    idx = FileIndex(tmp_path)
    idx.replace(["a/x.py", "a/b/y.py", "c/z.py"])
    v = idx.version
    assert idx.remove_prefixes([tmp_path.parent / "elsewhere"]) == 0  # outside: skipped
    assert idx.remove_prefixes([]) == 0
    assert idx.version == v  # nothing removed, no new version
    assert idx.remove_prefixes([tmp_path / "a" / "b", "c"]) == 2
    assert list(idx.paths()) == ["a/x.py"]
    assert idx.remove_prefixes(["nothing", tmp_path]) == 1  # the root: everything
    assert len(idx) == 0


def test_remove_prefixes_during_a_scan_is_replayed(tmp_path: Path) -> None:
    idx = FileIndex(tmp_path)
    journal = idx._open_journal()
    idx.remove_prefixes(["a", "c/d"])
    idx._close_journal(journal)
    # the scan's result still lists the removed folders: the journal removes them again
    idx.replace(["a/x.py", "b/y.py", "c/d/z.py", "c/e.py"], journal=journal)
    assert list(idx.paths()) == ["b/y.py", "c/e.py"]
