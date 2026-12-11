"""Is the new side the current file (``services/review/current.py``)? The real diff sources,
without a window: what each of them loads → its document's facts, as the annotation channel
makes them."""

from __future__ import annotations

import asyncio
import shutil
from pathlib import Path
from typing import Any

import pytest

from tests.services.git.git_helpers import commit_all, init_repo, isolated_env, sh, write
from tests.ui.test_agent_diff import _source  # pyright: ignore[reportPrivateUsage]
from untitled3000.core.review.annotations import DiffFacts, facts_of
from untitled3000.core.textfile import TextFormat
from untitled3000.services.git import GitRepo, GitRunner
from untitled3000.services.local_history import LocalHistory
from untitled3000.services.review.current import new_side_is_file, new_side_is_text
from untitled3000.ui.diffview import sources
from untitled3000.ui.diffview.controller import build
from untitled3000.ui.diffview.history import HistoryVersion

TEXT = "".join(f"line {i}\n" for i in range(1, 21))


@pytest.fixture(autouse=True)
def _isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("U3K_HOME", str(tmp_path / "u3k-home"))
    cfg = tmp_path / "gitcfg"
    cfg.mkdir()
    for k, v in isolated_env(cfg).items():
        monkeypatch.setenv(k, v)
    for k in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        monkeypatch.delenv(k, raising=False)


async def facts_of_source(src: Any, encoding: str | None = None) -> DiffFacts:
    loaded = await src.load(encoding=encoding, fallback="cp1250")
    doc = build(loaded, ignore_whitespace=False, max_lines=50_000, word_diff=False).doc
    return facts_of(
        doc,
        path=src.path,
        kind=src.kind,
        worktree=src.worktree_path(),
        old_text=loaded.old_text,
        new_text=loaded.new_text,
        encoding=loaded.encoding,
    )


async def current(src: Any) -> bool:
    return await new_side_is_file(await facts_of_source(src))


@pytest.mark.skipif(shutil.which("git") is None, reason="git not found on PATH")
def test_git_sources(tmp_path: Path) -> None:
    root = init_repo(tmp_path / "repo").resolve()
    f = root / "a.txt"
    write(f, TEXT)
    commit_all(root, "first")
    write(f, TEXT.replace("line 2\n", "line two\n"))
    commit_all(root, "second")
    repo = GitRepo(GitRunner(), root, root / ".git", root / ".git")

    async def go() -> None:
        commit = sources.CommitFile(repo, "HEAD", "a.txt")
        working = sources.WorkingChanges(repo, "a.txt")
        staged = sources.StagedChanges(repo, "a.txt")
        assert await current(commit)  # the last commit: the file is still that
        assert not await current(sources.CommitFile(repo, "HEAD~1", "a.txt"))
        write(f, TEXT.replace("line 5\n", "line five\n"))
        assert await current(working)
        assert not await current(commit)
        sh(root, "add", "a.txt")
        assert await current(staged)  # staged, nothing changed since
        write(f, TEXT.replace("line 5\n", "line FIVE\n"))
        assert await current(working)
        assert not await current(staged)
        write(root / "new.txt", "zażółć\n".encode("cp1250"))
        assert await current(sources.Untracked(repo, "new.txt"))
        f.unlink()
        assert not await current(working)  # deleted

    asyncio.run(go())


def test_an_agent_diff_in_another_encoding(tmp_path: Path) -> None:
    src, _store = _source(tmp_path, "b\n".encode("cp1250"), "zażółć\n".encode("cp1250"))

    async def go() -> None:
        src.fallback = "cp1250"
        facts = await facts_of_source(src)
        assert facts.encoding == "cp1250" and facts.new_text == "zażółć\n"
        assert await new_side_is_file(facts)
        # unsaved changes in the file's tab: the diff shows the buffer, not the disk
        src.buffer_provider = lambda: ("zażółć gęślą\n", TextFormat("cp1250"))
        src.sync_buffer()
        facts = await facts_of_source(src)
        assert not await new_side_is_file(facts)
        assert new_side_is_text(facts, "zażółć gęślą\n")

    asyncio.run(go())


def test_a_history_version_in_another_encoding(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    proj.mkdir()
    history = LocalHistory(tmp_path / "history", roots=lambda: [proj])
    f = proj / "main.txt"
    write(f, "zażółć\n".encode("cp1250"))

    async def go() -> None:
        sid = await history.snapshot(
            f, "gęślą\n".encode("cp1250"), "save", encoding_info={"encoding": "cp1250"}
        )
        assert sid is not None
        entry = await history.entry(sid)
        assert entry is not None
        src = HistoryVersion(history, f, entry)
        facts = await facts_of_source(src)
        assert facts.encoding == "cp1250" and facts.new_text == "zażółć\n"
        assert await new_side_is_file(facts)
        src.buffer_text = "unsaved\n"
        assert not await current(src)

    asyncio.run(go())
