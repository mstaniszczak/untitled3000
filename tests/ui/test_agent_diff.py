"""The agent review's diff source with a fake store (no wx): what it loads, the maths of
accepting rows (a new baseline, nothing in the file changes) and of reverting rows (the
buffer text with those rows back, only after ``revert_plan`` said ``write``), encodings."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from untitled3000.core.agent_changes import (
    REASON_GONE,
    REASON_READ_FAILED,
    Change,
    ChangeSet,
    Checkpoint,
    PreImage,
    RevertPlan,
)
from untitled3000.core.agent_review import accepted_baseline
from untitled3000.core.diffdoc import from_texts
from untitled3000.core.hunk_restore import change_rows_in, hunk_rows
from untitled3000.core.textfile import TextFormat
from untitled3000.ui.diffview.agent import AgentDiff
from untitled3000.ui.diffview.controller import build

OLD = "a\nb\n" + "".join(f"x{n}\n" for n in range(12)) + "i\nj\n"
NEW = OLD.replace("b\n", "B\n").replace("i\n", "I\n")


class Store:
    def __init__(
        self, path: Path, pre: bytes | None, *, plan: str = "write", stale: bool = False
    ) -> None:
        self.path, self.pre, self.plan, self.stale = path, pre, plan, stale
        self.accepted: list[tuple[str, bytes | None, Any]] = []
        self.currents: list[bytes | None] = []
        self.asked_paths: list[Any] = []  # ``paths`` of every listing
        self.listed = True

    def _change(self) -> Change:
        exists = self.pre is not None
        pre = PreImage(
            "disk",
            exists,
            "0" * 64 if exists else None,
            len(self.pre or b""),
            "memory" if exists else "",
        )
        return Change(str(self.path), "modified" if exists else "added", pre, "cp-1-0123456789ab")

    async def changes(
        self, cp: Any, *, current: Any = None, paths: Any = None, **_kw: Any
    ) -> ChangeSet:
        self.asked_paths.append(list(paths) if paths is not None else None)
        self.currents.append(next(iter(current.values())) if current else None)
        return ChangeSet(cp, changes=(self._change(),) if self.listed else ())

    async def pre_image_bytes(self, change: Change) -> bytes | None:
        return self.pre

    async def revert_plan(self, change: Change, current: bytes | None) -> RevertPlan:
        if self.plan == "write":
            return RevertPlan("write", self.pre, stale_risk=self.stale)
        if self.plan == "delete":
            return RevertPlan("delete")
        return RevertPlan("none", reason="the file changed since the list was made")

    async def accept(
        self, cp: Any, path: str, data: bytes | None, *, encoding_info: Any = None
    ) -> bool:
        self.accepted.append((path, data, encoding_info))
        return True


def _source(
    tmp_path: Path, pre: bytes | None, now: bytes | None, **kw: Any
) -> tuple[AgentDiff, Store]:
    path = tmp_path / "f.txt"
    if now is not None:
        path.write_bytes(now)
    store = Store(path, pre, **kw)
    cp = Checkpoint("cp-1-0123456789ab", 1_764_800_000_000, str(tmp_path), "fix", "prompt")
    src = AgentDiff(store, store._change(), cp)  # type: ignore[arg-type]
    return src, store


def _run(coro: Any) -> Any:
    return asyncio.run(coro)


def test_load_shows_the_checkpoint_against_the_disk(tmp_path: Path) -> None:
    src, store = _source(tmp_path, OLD.encode(), NEW.encode())
    loaded = _run(src.load(encoding=None, fallback="utf-8"))
    assert (loaded.old_text, loaded.new_text) == (OLD, NEW)
    assert loaded.caps["keep"] and loaded.caps["undo"] and not loaded.caps["restore"]
    assert loaded.computed and loaded.file["status"] == "M"
    assert src.key[0] == "agent" and src.suffix().startswith("agent ")
    assert store.currents == [NEW.encode()]  # listed again with the bytes shown
    assert store.asked_paths == [[src.file]]  # for this file only, not the whole project


def test_load_prefers_the_open_buffer_and_its_encoding(tmp_path: Path) -> None:
    fmt = TextFormat("cp1250", False)
    src, store = _source(tmp_path, "zażółć\n".encode("cp1250"), "x\n".encode("cp1250"))
    src.buffer_provider = lambda: ("zażółć gęślą\n", fmt)
    src.sync_buffer()
    loaded = _run(src.load(encoding=None, fallback="utf-8"))
    assert (loaded.old_text, loaded.new_text) == ("zażółć\n", "zażółć gęślą\n")
    assert store.currents == ["zażółć gęślą\n".encode("cp1250")]


def test_an_unknown_pre_image_is_not_shown_as_a_new_file(tmp_path: Path) -> None:
    src, store = _source(tmp_path, OLD.encode(), NEW.encode())
    store.pre = None
    store._change = lambda: Change(  # type: ignore[method-assign]
        str(store.path),
        "modified",
        PreImage("unknown", None, reason="not known"),
        "cp-1-0123456789ab",
    )
    loaded = _run(src.load(encoding=None, fallback="utf-8"))
    assert loaded.old_text is None and not loaded.caps["keep"] and not loaded.caps["undo"]
    assert "not known" in loaded.detail
    # no rows: never the whole file as added, the reason in the page's head
    assert "not known" in loaded.file["unavailable"]
    assert build(loaded, ignore_whitespace=False, max_lines=10_000, word_diff=False).doc.rows == ()


@pytest.mark.parametrize("ignore_whitespace", [False, True])
def test_a_pre_image_whose_bytes_are_gone_is_not_shown_as_a_new_file(
    tmp_path: Path, ignore_whitespace: bool
) -> None:
    """A checkpoint of 0.8.0 whose snapshot id never resolves (``_noproject:15``): the diff
    says the content before the change is gone — no rows, no accept / revert of rows."""
    src, store = _source(tmp_path, OLD.encode(), NEW.encode())
    store.pre = None  # pre_image_bytes: unreadable
    store._change = lambda: Change(  # type: ignore[method-assign]
        str(store.path),
        "modified",
        PreImage("disk", True, "0" * 64, 10, "history", snapshot_id="_noproject:15"),
        "cp-1-0123456789ab",
    )
    loaded = _run(src.load(encoding=None, fallback="utf-8"))
    assert loaded.old_text is None and not loaded.caps["keep"] and not loaded.caps["undo"]
    assert loaded.file["unavailable"] == f"Not compared: {REASON_GONE}."
    assert REASON_GONE in loaded.detail
    built = build(loaded, ignore_whitespace=ignore_whitespace, max_lines=10_000, word_diff=False)
    assert built.doc.rows == ()


def test_diff_as_text_of_a_missing_pre_image_says_so(tmp_path: Path) -> None:
    src, store = _source(tmp_path, OLD.encode(), NEW.encode())
    store.pre = None
    store._change = lambda: Change(  # type: ignore[method-assign]
        str(store.path),
        "modified",
        PreImage("disk", True, "0" * 64, 10, "history", snapshot_id="_noproject:15"),
        "cp-1-0123456789ab",
    )
    assert _run(src.patch_text()) == f"Not compared: {REASON_GONE}.\n"
    # a read that failed (git time-out) is not "gone": try again
    store.read_failed = lambda _c: True  # type: ignore[attr-defined]
    loaded = _run(src.load(encoding=None, fallback="utf-8"))
    assert loaded.file["unavailable"] == f"Not compared: {REASON_READ_FAILED}."


def test_an_added_file_still_shows_its_lines(tmp_path: Path) -> None:
    src, _store = _source(tmp_path, None, NEW.encode())
    loaded = _run(src.load(encoding=None, fallback="utf-8"))
    assert "unavailable" not in loaded.file
    built = build(loaded, ignore_whitespace=False, max_lines=10_000, word_diff=False)
    assert built.doc.rows and all(r.kind == "+" for r in built.doc.rows)


def test_accepted_baseline_takes_only_the_chosen_rows() -> None:
    doc = from_texts(OLD, NEW)
    first = change_rows_in(doc, hunk_rows(doc, 0))
    assert accepted_baseline(OLD, NEW, doc, first) == OLD.replace("b", "B")
    every = change_rows_in(doc, range(len(doc.rows)))
    assert accepted_baseline(OLD, NEW, doc, every) == NEW
    gone = from_texts(OLD, None)
    assert accepted_baseline(OLD, None, gone, range(len(gone.rows))) is None  # accept a delete


def test_accept_rows_stores_a_baseline_and_leaves_the_file(tmp_path: Path) -> None:
    src, store = _source(tmp_path, OLD.encode(), NEW.encode())
    loaded = _run(src.load(encoding=None, fallback="utf-8"))
    doc = from_texts(loaded.old_text, loaded.new_text)
    changed: list[int] = []
    src.on_changed = lambda: changed.append(1)
    edit = _run(src.apply_rows("keep", doc, loaded, change_rows_in(doc, hunk_rows(doc, 1))))
    assert edit.text is None  # state only
    assert store.accepted == [
        (
            str(store.path),
            OLD.replace("i\n", "I\n").encode(),
            {"encoding": "utf-8", "bom": False, "eol": "\n"},
        )
    ]
    assert (tmp_path / "f.txt").read_bytes() == NEW.encode() and changed == [1]


class History:
    """The local history as far as a revert on disk needs it."""

    def __init__(self, *, keeps: bool = True) -> None:
        self.keeps = keeps
        self.kept: list[tuple[Path, bytes, str]] = []

    async def snapshot(self, path: Path, data: bytes, reason: str) -> Any:
        if not self.keeps:
            return None
        self.kept.append((path, data, reason))
        return object()

    async def timeline(self, path: Path) -> list[Any]:
        return []

    async def read(self, snapshot_id: str) -> bytes | None:
        return None


def _open_in_a_tab(src: AgentDiff, text: str = NEW) -> None:
    src.buffer_provider = lambda: (text, TextFormat())
    src.sync_buffer()


def test_revert_rows_of_an_open_file_puts_the_rows_back_into_its_buffer(tmp_path: Path) -> None:
    src, _store = _source(tmp_path, OLD.encode(), NEW.encode())
    _open_in_a_tab(src)
    src.history = History()
    loaded = _run(src.load(encoding=None, fallback="utf-8"))
    doc = from_texts(loaded.old_text, loaded.new_text)
    edit = _run(src.apply_rows("undo", doc, loaded, change_rows_in(doc, hunk_rows(doc, 0))))
    assert edit.text == NEW.replace("B", "b") and edit.base == NEW
    assert "Undo reverts it" in edit.message
    assert (tmp_path / "f.txt").read_bytes() == NEW.encode()  # nothing written
    assert src.history.kept == []


def test_revert_rows_of_a_file_that_is_not_open_writes_the_file(tmp_path: Path) -> None:
    """Marcin, 2026-12-07: *Revert hunk* on a file Claude Code changed, not open in a tab,
    left the file as it was. The file itself is written now, like *Revert File*."""
    src, _store = _source(tmp_path, OLD.encode(), NEW.encode())
    history = History()
    src.history = history
    changed: list[int] = []
    src.on_changed = lambda: changed.append(1)
    loaded = _run(src.load(encoding=None, fallback="utf-8"))
    doc = from_texts(loaded.old_text, loaded.new_text)
    edit = _run(src.apply_rows("undo", doc, loaded, change_rows_in(doc, hunk_rows(doc, 0))))
    path = tmp_path / "f.txt"
    assert path.read_bytes() == NEW.replace("B", "b").encode()  # only the first hunk
    assert edit.text is None and edit.base is None  # nothing for a buffer: no tab is opened
    assert "file written" in edit.message and "local history" in edit.message
    assert history.kept == [(path, NEW.encode(), "revert")] and changed == [1]
    # the second hunk, on the reloaded diff: the file is the checkpoint's again
    loaded = _run(src.load(encoding=None, fallback="utf-8"))
    doc = from_texts(loaded.old_text, loaded.new_text)
    _run(src.apply_rows("undo", doc, loaded, change_rows_in(doc, hunk_rows(doc, 0))))
    assert path.read_bytes() == OLD.encode()


def test_revert_rows_on_disk_keeps_the_files_line_endings(tmp_path: Path) -> None:
    old, new = OLD.replace("\n", "\r\n"), NEW.replace("\n", "\r\n")
    src, _store = _source(tmp_path, old.encode(), new.encode())
    src.history = History()
    loaded = _run(src.load(encoding=None, fallback="utf-8"))
    doc = from_texts(loaded.old_text, loaded.new_text)
    every = change_rows_in(doc, range(len(doc.rows)))
    _run(src.apply_rows("undo", doc, loaded, every))
    assert (tmp_path / "f.txt").read_bytes() == old.encode()


def test_revert_rows_on_disk_without_a_backup_asks_first(tmp_path: Path) -> None:
    src, _store = _source(tmp_path, OLD.encode(), NEW.encode())
    src.history = History(keeps=False)  # history off / the file too large for it
    loaded = _run(src.load(encoding=None, fallback="utf-8"))
    doc = from_texts(loaded.old_text, loaded.new_text)
    rows = change_rows_in(doc, hunk_rows(doc, 0))
    path = tmp_path / "f.txt"
    with pytest.raises(ValueError, match="Not reverted"):
        _run(src.apply_rows("undo", doc, loaded, rows))  # no way to ask: "no"
    assert path.read_bytes() == NEW.encode()
    asked: list[str] = []

    async def yes(question: str) -> bool:
        asked.append(question)
        return True

    src.confirm = yes
    edit = _run(src.apply_rows("undo", doc, loaded, rows))
    assert len(asked) == 1 and "cannot be backed up" in asked[0]
    assert path.read_bytes() == NEW.replace("B", "b").encode()
    assert "no backup was kept" in edit.message


def test_revert_rows_on_disk_refuses_a_file_changed_since_the_plan(tmp_path: Path) -> None:
    src, _store = _source(tmp_path, OLD.encode(), NEW.encode())
    path = tmp_path / "f.txt"
    src.history = History()
    loaded = _run(src.load(encoding=None, fallback="utf-8"))
    doc = from_texts(loaded.old_text, loaded.new_text)
    rows = change_rows_in(doc, hunk_rows(doc, 0))
    real_fresh = src._fresh

    async def fresh(now: bytes | None) -> Any:  # the agent writes again right after the plan
        change = await real_fresh(now)
        path.write_bytes(NEW.encode() + b"more\n")
        return change

    src._fresh = fresh  # type: ignore[method-assign]
    with pytest.raises(ValueError, match="changed"):
        _run(src.apply_rows("undo", doc, loaded, rows))
    assert path.read_bytes() == NEW.encode() + b"more\n"  # not overwritten


def test_revert_rows_on_disk_refuses_a_file_that_does_not_round_trip(tmp_path: Path) -> None:
    tail = b"\xc3 broken\n"  # not valid UTF-8: decoded with a replacement character
    src, _store = _source(tmp_path, OLD.encode() + tail, NEW.encode() + tail)
    src.fallback = "utf-8"
    src.history = History()
    loaded = _run(src.load(encoding=None, fallback="utf-8"))
    doc = from_texts(loaded.old_text, loaded.new_text)
    with pytest.raises(ValueError, match="revert the whole file"):
        _run(src.apply_rows("undo", doc, loaded, change_rows_in(doc, hunk_rows(doc, 0))))
    assert (tmp_path / "f.txt").read_bytes() == NEW.encode() + tail


@pytest.mark.parametrize("plan", ["none", "delete"])
def test_revert_rows_refuses_unless_the_plan_says_write(tmp_path: Path, plan: str) -> None:
    src, _store = _source(tmp_path, OLD.encode(), NEW.encode(), plan=plan)
    loaded = _run(src.load(encoding=None, fallback="utf-8"))
    doc = from_texts(loaded.old_text, loaded.new_text)
    with pytest.raises(ValueError):
        _run(src.apply_rows("undo", doc, loaded, change_rows_in(doc, hunk_rows(doc, 0))))


def test_revert_rows_with_stale_risk_asks_and_plans_again(tmp_path: Path) -> None:
    src, store = _source(tmp_path, OLD.encode(), NEW.encode(), stale=True)
    loaded = _run(src.load(encoding=None, fallback="utf-8"))
    doc = from_texts(loaded.old_text, loaded.new_text)
    rows = change_rows_in(doc, hunk_rows(doc, 0))
    with pytest.raises(ValueError, match="Not reverted"):
        _run(src.apply_rows("undo", doc, loaded, rows))  # no way to ask: "no"
    asked: list[str] = []

    async def yes(question: str) -> bool:
        asked.append(question)
        return True

    src.confirm = yes
    src.history = History()
    n = len(store.currents)
    edit = _run(src.apply_rows("undo", doc, loaded, rows))
    assert edit.text is None and len(asked) == 1  # not open in a tab: written
    assert (tmp_path / "f.txt").read_bytes() == NEW.replace("B", "b").encode()
    assert len(store.currents) - n == 2  # planned again after the answer


def test_revert_rows_refuses_when_the_pre_image_differs_from_the_diff(tmp_path: Path) -> None:
    src, store = _source(tmp_path, OLD.encode(), NEW.encode())
    loaded = _run(src.load(encoding=None, fallback="utf-8"))
    doc = from_texts(loaded.old_text, loaded.new_text)
    store.pre = b"something else\n"
    with pytest.raises(ValueError, match="changed"):
        _run(src.apply_rows("undo", doc, loaded, change_rows_in(doc, hunk_rows(doc, 0))))


def test_accept_rows_refuses_a_file_that_does_not_round_trip(tmp_path: Path) -> None:
    tail = b"\xc3 broken\n"  # not valid UTF-8: decoded with a replacement character
    src, store = _source(tmp_path, OLD.encode() + tail, NEW.encode() + tail)
    src.fallback = "utf-8"
    loaded = _run(src.load(encoding=None, fallback="utf-8"))
    doc = from_texts(loaded.old_text, loaded.new_text)
    with pytest.raises(ValueError, match="accept the whole file"):
        _run(src.apply_rows("keep", doc, loaded, change_rows_in(doc, hunk_rows(doc, 0))))
    assert store.accepted == []


def test_accept_rows_is_refused_while_the_tab_has_unsaved_edits(tmp_path: Path) -> None:
    src, store = _source(tmp_path, OLD.encode(), NEW.encode())
    src.buffer_provider = lambda: (NEW + "typed\n", TextFormat())
    src.sync_buffer()
    loaded = _run(src.load(encoding=None, fallback="utf-8"))
    doc = from_texts(loaded.old_text, loaded.new_text)
    with pytest.raises(ValueError, match="unsaved edits"):
        _run(src.apply_rows("keep", doc, loaded, change_rows_in(doc, hunk_rows(doc, 0))))
    assert store.accepted == []
    src.buffer_provider = lambda: (NEW, TextFormat())  # saved: the same as the disk
    src.sync_buffer()
    loaded = _run(src.load(encoding=None, fallback="utf-8"))
    doc = from_texts(loaded.old_text, loaded.new_text)
    _run(src.apply_rows("keep", doc, loaded, change_rows_in(doc, hunk_rows(doc, 0))))
    assert len(store.accepted) == 1


def test_a_checkpoint_diff_names_its_checkpoint_a_turn_does_not(tmp_path: Path) -> None:
    src, store = _source(tmp_path, b"a\n", b"b\n")
    assert src.checkpoint_id == "cp-1-0123456789ab"
    until = Checkpoint("cp-2-0123456789ab", 1_764_800_000_001, str(tmp_path), "", "turn_end")
    turn = AgentDiff(store, store._change(), src.checkpoint, until)  # type: ignore[arg-type]
    assert turn.checkpoint_id is None
