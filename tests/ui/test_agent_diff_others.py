"""The agent review's diff source gives the review assist the other changed Python files of
its checkpoint (``Loaded.others`` → ``DiffFacts.others``: code moved across files), within
its caps, with a fake store (no wx)."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path
from typing import Any

from untitled3000.core.agent_changes import Change, ChangeSet, Checkpoint, PreImage
from untitled3000.core.diffdoc import from_texts
from untitled3000.core.review.annotations import FileTexts, facts_of
from untitled3000.core.semantic_diff import MOVED, Options, analyze
from untitled3000.ui.diffview import agent
from untitled3000.ui.diffview.agent import AgentDiff

MOVABLE = "def moved(a, b):\n    return a + b\n"


class Store:
    """Several changed files: ``files`` maps a path to (checkpoint bytes | None, existed)."""

    def __init__(self, files: dict[Path, tuple[bytes | None, bool | None]]) -> None:
        self.files = files
        self.read: list[str] = []  # whose pre-image was read, in order
        self.prefetched: list[list[str]] = []
        self.asked_paths: list[Any] = []

    def change(self, path: Path) -> Change:
        pre, existed = self.files[path]
        image = PreImage("disk", existed, "0" * 64 if existed else None, len(pre or b""))
        return Change(str(path), "modified" if existed else "added", image, "cp-1-0123456789ab")

    async def changes(self, cp: Any, *, current: Any = None, paths: Any = None) -> ChangeSet:
        self.asked_paths.append(paths)
        chosen = [Path(p) for p in paths] if paths is not None else list(self.files)
        return ChangeSet(cp, changes=tuple(self.change(p) for p in chosen))

    async def prefetch(self, changes: Any) -> None:
        self.prefetched.append([Path(c.path).name for c in changes])

    async def pre_image_bytes(self, change: Change) -> bytes | None:
        self.read.append(Path(change.path).name)
        return self.files[Path(change.path)][0]


def _write(path: Path, text: str) -> Path:
    path.write_bytes(text.encode())
    return path


def _source(tmp_path: Path, files: dict[Path, tuple[bytes | None, bool | None]], main: Path) -> Any:
    store = Store(files)
    cp = Checkpoint("cp-1-0123456789ab", 1_764_800_000_000, str(tmp_path), "fix", "prompt")
    src = AgentDiff(store, store.change(main), cp)  # type: ignore[arg-type]
    src.listed = tuple(store.change(p) for p in files)  # what the pane's listing gives
    return src


def _load(tmp_path: Path, files: dict[Path, tuple[bytes | None, bool | None]], main: Path) -> Any:
    """The source and its load with the other files read afterwards (``others_later``)."""
    src = _source(tmp_path, files, main)

    async def go() -> Any:
        loaded = await src.load(encoding=None, fallback="utf-8")
        if loaded.others_later is None:
            return loaded
        return replace(loaded, others=await loaded.others_later())

    return src, asyncio.run(go())


def test_the_other_python_files_come_along(tmp_path: Path) -> None:
    main = _write(tmp_path / "app.py", "X = 1\n")
    other = _write(tmp_path / "util.py", "Y = 2\n\n\n" + MOVABLE)
    notes = _write(tmp_path / "notes.txt", "new\n")
    unknown = _write(tmp_path / "gone.py", "Z = 3\n")
    added = _write(tmp_path / "fresh.py", MOVABLE)
    files: dict[Path, tuple[bytes | None, bool | None]] = {
        main: (("X = 1\n\n\n" + MOVABLE).encode(), True),
        other: (b"Y = 2\n", True),
        notes: (b"old\n", True),
        unknown: (None, True),  # checkpoint content unknown: left out
        added: (None, False),  # did not exist: old side None
    }
    src, loaded = _load(tmp_path, files, main)
    assert loaded.others == (
        FileTexts(str(other), "Y = 2\n", "Y = 2\n\n\n" + MOVABLE),
        FileTexts(str(added), None, MOVABLE),
    )
    # end to end: the hunk that removes the definition is "moved" to the other file
    doc = from_texts(loaded.old_text, loaded.new_text, context=3)
    facts = facts_of(
        doc,
        path=src.path,
        kind="agent",
        worktree=None,
        old_text=loaded.old_text,
        new_text=loaded.new_text,
        others=loaded.others,
    )
    (v,) = analyze(facts, Options())
    assert v.kind == MOVED and v.moves[0].path == str(other)


def test_caps_and_non_python_files(tmp_path: Path, monkeypatch: Any) -> None:
    main = _write(tmp_path / "app.py", "X = 1\n")
    files: dict[Path, tuple[bytes | None, bool | None]] = {main: (b"X = 0\n", True)}
    for i in range(5):
        p = _write(tmp_path / f"m{i}.py", f"V = {i}\n")
        files[p] = (b"V = 0\n", True)
    monkeypatch.setattr(agent, "OTHER_FILES", 3)
    _src, loaded = _load(tmp_path, files, main)
    assert len(loaded.others) == 3
    monkeypatch.setattr(agent, "OTHER_FILES", 20)
    monkeypatch.setattr(agent, "OTHER_BYTES", 20)  # two files of 6 + 6 bytes
    _src, loaded = _load(tmp_path, files, main)
    assert len(loaded.others) == 1
    # a file that is not Python reads none
    notes = _write(tmp_path / "notes.txt", "x\n")
    files[notes] = (b"y\n", True)
    _src, loaded = _load(tmp_path, files, notes)
    assert loaded.others == ()


def test_the_diff_is_loaded_before_the_other_files_are_read(tmp_path: Path) -> None:
    main = _write(tmp_path / "app.py", "X = 1\n")
    other = _write(tmp_path / "util.py", "Y = 2\n")
    files: dict[Path, tuple[bytes | None, bool | None]] = {
        main: (b"X = 0\n", True),
        other: (b"Y = 1\n", True),
    }
    src = _source(tmp_path, files, main)
    store: Any = src.store
    loaded = asyncio.run(src.load(encoding=None, fallback="utf-8"))
    # the diff itself: only this file was asked for and read
    assert (loaded.old_text, loaded.new_text) == ("X = 0\n", "X = 1\n")
    assert store.asked_paths == [[main]] and store.read == ["app.py"]
    assert loaded.others == () and loaded.others_later is not None
    # the other files come when the annotations ask, after one prefetch
    others = asyncio.run(loaded.others_later())
    assert [Path(o.path).name for o in others] == ["util.py"]
    assert store.prefetched == [["util.py"]] and store.read == ["app.py", "util.py"]


def test_no_listing_of_the_pane_means_no_other_files(tmp_path: Path) -> None:
    main = _write(tmp_path / "app.py", "X = 1\n")
    other = _write(tmp_path / "util.py", "Y = 2\n")
    src = _source(tmp_path, {main: (b"X = 0\n", True), other: (b"Y = 1\n", True)}, main)
    src.listed = ()  # the list shows another range
    loaded = asyncio.run(src.load(encoding=None, fallback="utf-8"))
    assert loaded.others_later is not None and asyncio.run(loaded.others_later()) == ()
    assert src.store.read == ["app.py"]  # type: ignore[attr-defined]
