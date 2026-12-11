"""Is the new side of a diff the current file (``services/review/current.py``)? True only for
the same text, whatever its line endings; anything unsure is False."""

from __future__ import annotations

import asyncio
import os
from dataclasses import replace
from pathlib import Path

import pytest

from untitled3000.core.diffdoc import from_texts
from untitled3000.core.review.annotations import DiffFacts, facts_of
from untitled3000.services.review import current
from untitled3000.services.review.current import new_side_is_file, new_side_is_text

OLD = "one\ntwo\nthree\n"
NEW = "one\n2\nthree\nfour\n"


def facts(
    new: str | None = NEW, worktree: Path | None = None, *, old: str = OLD, encoding: str = "utf-8"
) -> DiffFacts:
    return facts_of(
        from_texts(old, new),
        path="src/app.py",
        kind="working",
        worktree=worktree,
        old_text=old,
        new_text=new,
        encoding=encoding,
    )


def on_disk(f: DiffFacts) -> bool:
    return asyncio.run(new_side_is_file(f))


@pytest.mark.parametrize("eol", ["\n", "\r\n", "\r"])
def test_the_same_text_whatever_the_line_endings(tmp_path: Path, eol: str) -> None:
    path = tmp_path / "app.py"
    path.write_bytes(NEW.replace("\n", eol).encode())
    assert on_disk(facts(worktree=path))
    # the diff's own endings do not count either
    assert on_disk(facts(NEW.replace("\n", "\r\n"), path))
    assert new_side_is_text(facts(), NEW.replace("\n", eol))


def test_another_text(tmp_path: Path) -> None:
    path = tmp_path / "app.py"
    for text in (OLD, NEW + "five\n", NEW.rstrip("\n"), NEW.replace("one", "ONE"), ""):
        path.write_bytes(text.encode())
        assert not on_disk(facts(worktree=path)), text
        assert not new_side_is_text(facts(), text), text


def test_no_file_or_no_new_side(tmp_path: Path) -> None:
    path = tmp_path / "app.py"
    assert not on_disk(facts(worktree=None))
    assert not on_disk(facts(worktree=path))  # not there
    assert not on_disk(facts(worktree=tmp_path))  # a directory
    path.write_bytes(b"")
    assert not on_disk(facts(None, path))  # deleted in the diff, there again (empty)
    assert not on_disk(facts("", path))
    assert not new_side_is_text(facts(None), "")


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no named pipes")
def test_a_pipe_is_not_opened(tmp_path: Path) -> None:
    path = tmp_path / "pipe"
    os.mkfifo(path)  # pyright: ignore[reportAttributeAccessIssue]
    assert not on_disk(facts(worktree=path))


def test_the_diffs_encoding(tmp_path: Path) -> None:
    path = tmp_path / "app.txt"
    new = "zażółć\n"
    path.write_bytes(new.encode("cp1250"))
    assert on_disk(facts(new, path, encoding="cp1250"))
    assert not on_disk(facts(new, path, encoding="utf-8"))  # does not decode
    assert not on_disk(facts(new, path, encoding="no-such-codec"))
    # what cannot be decoded is not "equal" because both show U+FFFD
    path.write_bytes(b"a\xff\n")
    assert not on_disk(facts("a\ufffd\n", path))


def test_a_byte_order_mark_does_not_count(tmp_path: Path) -> None:
    path = tmp_path / "app.txt"
    path.write_bytes(("\ufeff" + NEW).encode())
    for text in (NEW, "\ufeff" + NEW):  # git's texts keep it, the editor's do not
        assert on_disk(facts(text, path))
        assert new_side_is_text(facts(text), NEW)
    # on a changed first line the row carries it too
    assert on_disk(facts("\ufeff" + NEW, path, old="ONE\n"))
    path.write_bytes(("\ufeff" + NEW).encode("utf-16-le"))
    assert on_disk(facts(NEW, path, encoding="utf-16-le"))


def test_hunks_of_another_text_are_not_trusted() -> None:
    """git's diff ran, then the file changed, then it was read: the hunks' numbers are not
    the text's."""
    f = facts()
    moved = replace(f, new_text="zero\n" + NEW)
    assert not new_side_is_text(moved, "zero\n" + NEW)
    assert not new_side_is_text(replace(f, new_text="one\n"), "one\n")  # shorter than the hunks
    assert not new_side_is_text(replace(f, complete=False), NEW)


def test_too_big(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "app.py"
    path.write_bytes(NEW.encode())
    f = facts(worktree=path)
    monkeypatch.setattr(current, "MAX_SIZE", len(NEW))
    assert on_disk(f) and new_side_is_text(f, NEW)
    monkeypatch.setattr(current, "MAX_SIZE", len(NEW) - 1)
    assert not on_disk(f) and not new_side_is_text(f, NEW)
    # the file grew past the cap
    monkeypatch.setattr(current, "MAX_SIZE", len(NEW))
    path.write_bytes(NEW.encode() * 2)
    assert not on_disk(f)
