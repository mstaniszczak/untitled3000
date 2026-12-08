"""The editor's unreviewed-hunk marks, data side (``services/review/reviewed.py``): the keys
of a file's hunks come from the one function the commit warning uses and are the diff tab's
keys for the same file and hunks; ``unreviewed_hunks`` says which hunks are not marked."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from untitled3000.core.diffdoc import from_hunks
from untitled3000.core.gitdiff import FileDiff, parse_diff
from untitled3000.core.review.annotations import DiffFacts, facts_of
from untitled3000.core.review.state import ReviewState
from untitled3000.services.review import reviewed as rv
from untitled3000.services.review.reviewed import (
    ReviewedProvider,
    diff_hunk_keys,
    hunk_keys,
    set_hunks,
    unreviewed_hunks,
)
from untitled3000.services.review.state_store import ReviewService, ReviewStore

OLD = "".join(f"line {i}\n" for i in range(1, 31))
NEW = OLD.replace("line 3\n", "line three\n").replace("line 25\n", "line 25 x\n")
PATCH = (
    b"diff --git a/src/a.py b/src/a.py\n--- a/src/a.py\n+++ b/src/a.py\n"
    b"@@ -1,6 +1,6 @@\n line 1\n line 2\n-line 3\n+line three\n line 4\n line 5\n line 6\n"
    b"@@ -22,7 +22,7 @@\n line 22\n line 23\n line 24\n-line 25\n+line 25 x\n line 26\n"
    b" line 27\n line 28\n"
)


def service(tmp_path: Path, root: Path) -> ReviewService:
    return ReviewService(ReviewStore(tmp_path / "review", clock=lambda: 1e9), lambda: [root])  # type: ignore[arg-type]


def tab_facts(root: Path, fd: FileDiff, old: str, new: str) -> DiffFacts:
    """What the diff tab makes of the same file (its own document and facts)."""
    doc = from_hunks(old, new, fd, encoding="utf-8")
    return facts_of(
        doc,
        path="src/a.py",
        kind="working",
        worktree=root / "src" / "a.py",
        old_text=old,
        new_text=new,
    )


def test_the_keys_are_the_diff_tabs_keys_for_the_same_hunks(tmp_path: Path) -> None:
    root = tmp_path / "proj"
    svc = service(tmp_path, root)
    fd = parse_diff(PATCH)[0]
    facts = tab_facts(root, fd, OLD, NEW)
    _project, tab_keys = hunk_keys(svc, facts)
    files = asyncio.run(diff_hunk_keys(svc, [fd], root))
    assert [f.path for f in files] == ["src/a.py"]
    assert list(files[0].keys) == tab_keys
    assert all(k is not None for k in tab_keys) and len(tab_keys) == 2
    svc.shutdown()


def test_the_commit_warning_and_the_editor_share_one_implementation() -> None:
    import inspect

    assert "diff_hunk_keys(" in inspect.getsource(rv.unreviewed_staged)
    assert "diff_hunk_keys(" in inspect.getsource(rv.file_hunk_keys)
    assert "file_hunk_keys(" in inspect.getsource(rv.unreviewed_hunks)
    assert "key_of(" not in inspect.getsource(rv.unreviewed_hunks)


def test_unreviewed_hunks_follow_the_marks_made_in_the_diff_tab(tmp_path: Path) -> None:
    root = tmp_path / "proj"
    svc = service(tmp_path, root)
    fd = parse_diff(PATCH)[0]
    facts = tab_facts(root, fd, OLD, NEW)

    async def run() -> None:
        assert await unreviewed_hunks(svc, fd, root) == [0, 1]
        await ReviewedProvider(svc).annotate(facts)  # the diff tab loads the state
        set_hunks(svc, facts, [facts.hunks[0]], True)
        assert await unreviewed_hunks(svc, fd, root) == [1]
        set_hunks(svc, facts, list(facts.hunks), True)
        assert await unreviewed_hunks(svc, fd, root) == []
        set_hunks(svc, facts, [facts.hunks[0]], False)  # unmarked: the mark comes back
        assert await unreviewed_hunks(svc, fd, root) == [0]

    asyncio.run(run())
    svc.shutdown()


def test_no_marks_for_binary_nothing_or_a_huge_diff(tmp_path: Path) -> None:
    svc = service(tmp_path, tmp_path)
    binary = parse_diff(b"diff --git a/i.png b/i.png\nBinary files a/i.png and b/i.png differ\n")[0]
    empty = FileDiff(old_path="a", new_path="a", status="modified")  # type: ignore[arg-type]
    fd = parse_diff(PATCH)[0]

    async def run() -> None:
        assert await unreviewed_hunks(svc, binary, tmp_path) == []
        assert await unreviewed_hunks(svc, empty, tmp_path) == []
        assert await unreviewed_hunks(svc, fd, tmp_path, max_bytes=10) is None

    asyncio.run(run())
    svc.shutdown()


@pytest.mark.parametrize(
    ("label", "new", "fallback"),
    [
        ("cp1250", "zażółć\n".encode("cp1250"), "cp1250"),
        ("utf-8", "café\n".encode(), "cp1250"),
    ],
)
def test_the_editor_decodes_the_file_like_the_diff_tab(
    tmp_path: Path, label: str, new: bytes, fallback: str
) -> None:
    from untitled3000.ui.diffview.sources import decode_pair

    patch = b"diff --git a/src/a.py b/src/a.py\n--- a/src/a.py\n+++ b/src/a.py\n@@ -1 +1 @@\n-a\n+"
    fd = parse_diff(patch + new)[0]
    old_text, new_text, enc = decode_pair(b"a\n", new, None, fallback)
    facts = facts_of(
        from_hunks(old_text, new_text, fd, encoding=enc),
        path="src/a.py",
        kind="working",
        worktree=tmp_path / "src" / "a.py",
        old_text=old_text,
        new_text=new_text,
    )
    svc = service(tmp_path, tmp_path)

    async def read(_p: str) -> bytes | None:
        return new

    async def run() -> None:
        await ReviewedProvider(svc).annotate(facts)
        set_hunks(svc, facts, list(facts.hunks), True)
        assert await unreviewed_hunks(svc, fd, tmp_path, read=read, fallback=fallback) == [], label

    asyncio.run(run())
    svc.shutdown()


def test_the_state_object_is_untouched_by_a_look(tmp_path: Path) -> None:
    """Looking at a file marks nothing: no mark appears in the state."""
    svc = service(tmp_path, tmp_path)
    fd = parse_diff(PATCH)[0]
    asyncio.run(unreviewed_hunks(svc, fd, tmp_path))
    project, _ = svc.locate(tmp_path / "src" / "a.py", "src/a.py")
    st = svc.loaded(project)
    assert isinstance(st, ReviewState) and len(st) == 0
    svc.shutdown()
