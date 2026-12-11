"""The agent changes review store (services/agent_changes): checkpoints, pre-images through
local history, git facts, ranges, accept, pruning and placement."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Coroutine
from pathlib import Path
from typing import Any

import pytest
from tests.services.git.git_helpers import commit_all, init_repo, sh, write

from untitled3000.core import agent_changes as ac
from untitled3000.core import project_state as ps
from untitled3000.core.history_policy import HistoryLimits, project_id, store_key
from untitled3000.core.paths import normalize_path
from untitled3000.platform import IS_WINDOWS
from untitled3000.services.agent_changes import AgentChanges, agent_changes_dir
from untitled3000.services.agent_changes import service as svc_mod
from untitled3000.services.agent_changes.repos import RepoScan
from untitled3000.services.git import GitRunner
from untitled3000.services.local_history import LocalHistory


def run[T](coro: Coroutine[Any, Any, T]) -> T:
    return asyncio.run(coro)


def local(_p: object) -> Any:
    return "local"


def remote(_p: object) -> Any:
    return "remote"


class Env:
    """A project with local history, local state and the review store, all under ``tmp``;
    :meth:`restart` makes new service objects over the same folders (a new editor run)."""

    def __init__(
        self,
        tmp: Path,
        proj: Path,
        *,
        enabled: bool = True,
        git: bool = False,
        keep: int = 20,
        path_class: Callable[[object], Any] = local,
        max_files: int = ac.MAX_FILES,
        is_redirected: Callable[[str | Any], bool] | None = None,
        **extra: Any,
    ) -> None:
        self.tmp, self.proj = tmp, proj
        self._extra = extra
        self.limits = HistoryLimits(enabled=enabled)
        self.keep = keep
        self._git = git
        self._max_files = max_files
        self._path_class = path_class
        self._is_redirected = is_redirected
        self.start()

    def start(self) -> None:
        kw: dict[str, Any] = {}
        if self._is_redirected is not None:
            kw["is_redirected"] = self._is_redirected
        self.state = ps.LocalState(self.tmp / "data", path_class=self._path_class, **kw)
        self.history = LocalHistory(
            self.tmp / "data" / "history",
            limits=lambda: self.limits,
            roots=lambda: [self.proj],
            local_state=self.state,
        )
        self.svc = AgentChanges(
            self.history,
            base_dir=self.data_dir,
            local_state=self.state,
            git_runner=GitRunner() if self._git else None,
            keep=lambda: self.keep,
            max_files=self._max_files,
            **kw,
            **self._extra,
        )

    @property
    def data_dir(self) -> Path:
        return self.tmp / "data" / "agent-changes"

    @property
    def project_dir(self) -> Path:
        return self.proj / ".untitled" / "local" / "agent-changes"

    def restart(self) -> None:
        self.svc.shutdown()
        self.history.shutdown()
        self.start()


@pytest.fixture
def proj(tmp_path: Path) -> Path:
    p = normalize_path(tmp_path / "proj")
    p.mkdir()
    return p


@pytest.fixture
def env(tmp_path: Path, proj: Path) -> Env:
    return Env(tmp_path, proj)


def by_path(cs: ac.ChangeSet) -> dict[str, ac.Change]:
    return {Path(c.path).name: c for c in cs}


# ------------------------------------------------------------------ basics


def test_data_dir_follows_u3k_home(tmp_path: Path) -> None:
    assert agent_changes_dir() == tmp_path / "u3k-home" / "data" / "agent-changes"


def test_source_pre_image_flow(env: Env, proj: Path) -> None:
    a = proj / "a.txt"
    a.write_bytes(b"one\n")

    async def go() -> None:
        svc = env.svc
        cp = await svc.new_checkpoint(proj, label="fix it", origin="prompt")
        assert cp.origin == "prompt" and cp.label == "fix it"
        assert cp.project_root == str(proj)
        assert await svc.record_pre_image(proj, a, b"one\n", "source")
        a.write_bytes(b"two\n")
        svc.note_changed(proj, a)
        cs = await svc.changes(cp)
        assert cs.history_enabled and not cs.truncated
        (c,) = cs.changes
        assert c.kind == "modified" and c.path == str(a) and c.checkpoint_id == cp.id
        assert c.pre_image.kind == "source" and c.pre_image.where == "history"
        assert c.revertible and c.target is None
        assert await svc.pre_image_bytes(c) == b"one\n"
        entries = await env.history.entries_for_checkpoint(cp.id, project_root=proj)
        assert [e.reason for e in entries] == ["agent"]
        a.write_bytes(b"one\n")  # reverted to the pre-image: not listed any more
        assert len(await svc.changes(cp)) == 0

    run(go())


def test_capture_before_write_keeps_what_the_file_held(env: Env, proj: Path) -> None:
    """Claude Code's PreToolUse hook: the file is read before the tool writes it, so its
    content at the checkpoint is exact — also for a file git ignores or does not know."""
    a = proj / "a.txt"
    new = proj / ".planning" / "task" / "notes.md"
    a.write_bytes(b"one\n")

    async def go() -> None:
        svc = env.svc
        cp = await svc.new_checkpoint(proj, origin="prompt", session="t1-00000000")
        assert cp.session == "t1-00000000"
        assert (await svc.checkpoints(proj))[0].session == "t1-00000000"
        assert await svc.capture_before_write(proj, a)
        assert await svc.capture_before_write(proj, new)  # not there yet: an added file
        a.write_bytes(b"two\n")
        write(new, b"notes\n")
        cs = await svc.changes(cp)  # no note_changed, no scan: the capture noted both
        got = by_path(cs)
        assert sorted(got) == ["a.txt", "notes.md"]
        assert got["a.txt"].kind == "modified" and got["a.txt"].pre_image.kind == "source"
        assert await svc.pre_image_bytes(got["a.txt"]) == b"one\n"
        assert got["notes.md"].kind == "added" and got["notes.md"].revertible
        # the second write of a turn: the content before stays the first one
        assert not await svc.capture_before_write(proj, a)
        a.write_bytes(b"three\n")
        assert await svc.pre_image_bytes(by_path(await svc.changes(cp))["a.txt"]) == b"one\n"
        # outside the project, or one of the editor's own folders: nothing is kept
        assert not await svc.capture_before_write(proj, proj.parent / "x.txt")
        assert not await svc.capture_before_write(proj, proj / ".untitled" / "local" / "x")
        assert len(await svc.changes(cp)) == 2

    run(go())


def test_content_read_after_the_agent_stopped_waiting_is_not_kept(env: Env, proj: Path) -> None:
    """The hook's answer was not held any longer: the tool may have written already, and
    what is read then would hide the change (content before == content now)."""
    import time

    a = proj / "a.txt"
    a.write_bytes(b"one\n")

    async def go() -> None:
        cp = await env.svc.new_checkpoint(proj, origin="prompt")
        a.write_bytes(b"two\n")  # the write came first
        assert not await env.svc.capture_before_write(proj, a, deadline=time.monotonic() - 1)
        (c,) = (await env.svc.changes(cp)).changes  # still listed: noted
        assert c.path == str(a) and c.pre_image.kind != "source"
        b = proj / "b.txt"
        b.write_bytes(b"b1\n")
        assert await env.svc.capture_before_write(proj, b, deadline=time.monotonic() + 60)

    run(go())


def test_capture_before_write_without_a_checkpoint_keeps_nothing(env: Env, proj: Path) -> None:
    async def go() -> None:
        assert not await env.svc.capture_before_write(proj, proj / "a.txt")
        assert await env.svc.checkpoints(proj) == []

    run(go())


def test_an_invalid_session_tag_is_dropped(env: Env, proj: Path) -> None:
    async def go() -> None:
        cp = await env.svc.new_checkpoint(proj, origin="prompt", session="not a tag")
        assert cp.session == ""

    run(go())


def test_checkpoints_and_notes_are_logged(
    env: Env, proj: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A report is diagnosed from the log: what was captured, noted and listed."""
    a = proj / "a.txt"
    a.write_bytes(b"one\n")
    caplog.set_level("INFO", logger="untitled3000.services.agent_changes.service")

    async def go() -> None:
        cp = await env.svc.new_checkpoint(proj, origin="prompt", session="t1-00000000")
        a.write_bytes(b"two\n")
        env.svc.note_changed(proj, a)
        await env.svc.changes(cp)

    run(go())
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "checkpoint cp-" in text and "(prompt, session t1-00000000)" in text
    assert "1 changed files noted against cp-" in text and "a.txt" in text
    assert "tracked files differ" in text


def test_current_content_given_by_the_caller(env: Env, proj: Path) -> None:
    a = proj / "a.txt"
    a.write_bytes(b"one\n")

    async def go() -> None:
        cp = await env.svc.new_checkpoint(proj)
        await env.svc.record_pre_image(proj, a, b"one\n")
        a.write_bytes(b"two\n")
        env.svc.note_changed(proj, a)
        assert len(await env.svc.changes(cp, current={a: b"one\n"})) == 0
        (c,) = await env.svc.changes(cp, current={str(a): None})
        assert c.kind == "deleted" and c.current_digest is None

    run(go())


def test_a_better_pre_image_wins_until_the_file_changed(env: Env, proj: Path) -> None:
    a = proj / "a.txt"

    async def go() -> None:
        svc = env.svc
        cp = await svc.new_checkpoint(proj)
        assert await svc.record_pre_image(proj, a, b"buffer\n", "buffer")
        assert await svc.record_pre_image(proj, a, b"source\n", "source")
        assert not await svc.record_pre_image(proj, a, b"buffer 2\n", "buffer")
        a.write_bytes(b"new\n")
        svc.note_changed(proj, a)
        # the file changed: what the agent says now is not the checkpoint's content
        b = proj / "b.txt"
        b.write_bytes(b"b2\n")
        svc.note_changed(proj, b)
        assert not await svc.record_pre_image(proj, b, b"b1-late\n", "source")
        # ... unless the content was the file's before the checkpoint (a clean buffer)
        assert await svc.record_pre_image(proj, b, b"b1\n", "buffer", as_of_ms=cp.time_ms - 5)
        changes = by_path(await svc.changes(cp))
        assert await svc.pre_image_bytes(changes["a.txt"]) == b"source\n"
        assert changes["b.txt"].pre_image.kind == "buffer"
        assert await svc.pre_image_bytes(changes["b.txt"]) == b"b1\n"
        with pytest.raises(ValueError):
            await svc.record_pre_image(proj, a, b"x", "history")

    run(go())


def test_new_file_from_the_agent_protocol(env: Env, proj: Path) -> None:
    n = proj / "new.txt"

    async def go() -> None:
        cp = await env.svc.new_checkpoint(proj)
        assert await env.svc.record_pre_image(proj, n, None, "source")
        n.write_bytes(b"hello\n")
        env.svc.note_changed(proj, n)
        (c,) = await env.svc.changes(cp)
        assert c.kind == "added" and not c.pre_image.exists and c.revertible
        assert await env.svc.pre_image_bytes(c) is None  # revert = delete
        n.unlink()
        assert len(await env.svc.changes(cp)) == 0

    run(go())


def test_pre_image_from_local_history_before_the_checkpoint(env: Env, proj: Path) -> None:
    a = proj / "a.txt"
    a.write_bytes(b"saved\n")

    async def go() -> None:
        sid = await env.history.snapshot(a, b"saved\n", "save")
        assert sid is not None
        await asyncio.sleep(0.01)
        cp = await env.svc.new_checkpoint(proj)
        a.write_bytes(b"agent\n")
        env.svc.note_changed(proj, a)
        (c,) = await env.svc.changes(cp)
        assert c.pre_image.kind == "history" and c.pre_image.snapshot_id == sid
        assert await env.svc.pre_image_bytes(c) == b"saved\n"

    run(go())


def test_unknown_pre_image(env: Env, proj: Path) -> None:
    a = proj / "a.txt"
    tmp = proj / "a.txt.tmp"

    async def go() -> None:
        cp = await env.svc.new_checkpoint(proj)
        a.write_bytes(b"agent\n")
        tmp.write_bytes(b"x")
        env.svc.note_changed(proj, a, tmp)
        tmp.unlink()  # a temporary file of the agent: nothing says it ever existed
        (c,) = await env.svc.changes(cp)
        assert c.path == str(a) and c.kind == "modified"
        assert not c.pre_image.known and not c.revertible and c.pre_image.reason
        assert await env.svc.pre_image_bytes(c) is None

    run(go())


def test_ignored_paths(env: Env, proj: Path, tmp_path: Path) -> None:
    inside = [
        proj / "node_modules" / "x.js",
        proj / ".untitled" / "local" / "x.txt",
        proj / ".git" / "config",
    ]
    outside = tmp_path / "outside.txt"

    async def go() -> None:
        cp = await env.svc.new_checkpoint(proj)
        for p in [*inside, outside]:
            write(p, b"x")
        env.svc.note_changed(proj, *inside, outside)
        assert len(await env.svc.changes(cp)) == 0
        assert not await env.svc.record_pre_image(proj, inside[0], b"y")
        assert not await env.svc.accept(cp, outside, b"x")

    run(go())


def test_file_limit_truncates(tmp_path: Path, proj: Path) -> None:
    e = Env(tmp_path, proj, max_files=2)

    async def go() -> None:
        cp = await e.svc.new_checkpoint(proj)
        files = [proj / f"{n}.txt" for n in "abc"]
        for p in files:
            p.write_bytes(b"x")
        e.svc.note_changed(proj, *files)
        cs = await e.svc.changes(cp)
        assert cs.truncated and len(cs) == 2

    run(go())


def test_no_checkpoint_no_notes(env: Env, proj: Path) -> None:
    async def go() -> None:
        env.svc.note_changed(proj, proj / "a.txt")
        assert not await env.svc.record_pre_image(proj, proj / "a.txt", b"x")
        assert await env.svc.checkpoints(proj) == []
        with pytest.raises(ValueError):
            await env.svc.new_checkpoint(proj, origin="cron")  # pyright: ignore[reportArgumentType]

    run(go())


# ------------------------------------------------------------------ history off


def test_history_disabled_keeps_pre_images_in_memory(tmp_path: Path, proj: Path) -> None:
    e = Env(tmp_path, proj, enabled=False)
    a = proj / "a.txt"
    a.write_bytes(b"one\n")

    async def first_run() -> ac.Checkpoint:
        assert not e.svc.history_enabled
        cp = await e.svc.new_checkpoint(proj)
        assert await e.svc.record_pre_image(proj, a, b"one\n")
        a.write_bytes(b"two\n")
        e.svc.note_changed(proj, a)
        cs = await e.svc.changes(cp)
        assert not cs.history_enabled
        (c,) = cs.changes
        assert c.pre_image.where == "memory" and c.revertible
        assert await e.svc.pre_image_bytes(c) == b"one\n"
        assert await e.history.entries_for_checkpoint(cp.id) == []  # nothing in history
        await e.svc.flush()
        return cp

    cp = run(first_run())
    e.restart()

    async def second_run() -> None:
        assert await e.svc.checkpoints(proj) == [cp]
        (c,) = await e.svc.changes(cp)
        assert not c.revertible and c.pre_image.reason == ac.REASON_LOST
        assert await e.svc.pre_image_bytes(c) is None
        a.write_bytes(b"one\n")  # the digest is still known: changed back = not listed
        assert len(await e.svc.changes(cp)) == 0

    run(second_run())


def test_memory_budget(tmp_path: Path, proj: Path) -> None:
    e = Env(tmp_path, proj, enabled=False)
    e.svc = AgentChanges(e.history, base_dir=e.data_dir, local_state=e.state, memory_budget=6)
    a, b = proj / "a.txt", proj / "b.txt"

    async def go() -> None:
        cp = await e.svc.new_checkpoint(proj)
        assert await e.svc.record_pre_image(proj, a, b"12345")
        assert await e.svc.record_pre_image(proj, b, b"67890")  # kept: its digest
        for p in (a, b):
            p.write_bytes(b"changed")
        e.svc.note_changed(proj, a, b)
        c = by_path(await e.svc.changes(cp))
        assert c["a.txt"].revertible
        assert not c["b.txt"].revertible and c["b.txt"].pre_image.reason == ac.REASON_NOT_KEPT
        b.write_bytes(b"67890")
        assert set(by_path(await e.svc.changes(cp))) == {"a.txt"}

    run(go())


# ------------------------------------------------------------------ git


def test_git_pre_images(tmp_path: Path, proj: Path, git_env: None) -> None:
    init_repo(proj)
    write(proj / "a.txt", "A\n")
    write(proj / "gone.txt", "G\n")
    write(proj / "old.txt", "O\n")
    write(proj / "dirty.txt", "D1\n")
    write(proj / ".gitignore", "*.log\n")
    commit_all(proj, "first")
    write(proj / "dirty.txt", "D2\n")  # uncommitted when the checkpoint is taken
    write(proj / "untracked.txt", "U1\n")
    write(proj / "app.log", "L1\n")  # ignored: git does not vouch for it
    e = Env(tmp_path, proj, git=True)

    async def go() -> None:
        cp = await e.svc.new_checkpoint(proj, origin="prompt")
        write(proj / "a.txt", "A2\n")
        write(proj / "new.txt", "N\n")
        (proj / "gone.txt").unlink()
        (proj / "old.txt").rename(proj / "moved.txt")  # a rename = delete + add
        write(proj / "dirty.txt", "D3\n")
        write(proj / "untracked.txt", "U2\n")
        write(proj / "app.log", "L2\n")
        names = ["a.txt", "new.txt", "gone.txt", "old.txt", "moved.txt", "app.log"]
        e.svc.note_changed(proj, *(proj / n for n in names))
        e.svc.note_changed(proj, proj / "dirty.txt", proj / "untracked.txt")
        ch = by_path(await e.svc.changes(cp))
        assert {n: c.kind for n, c in ch.items()} == {
            "a.txt": "modified",
            "app.log": "modified",
            "dirty.txt": "modified",
            "gone.txt": "deleted",
            "moved.txt": "added",
            "new.txt": "added",
            "old.txt": "deleted",
            "untracked.txt": "modified",
        }
        assert ch["a.txt"].pre_image.kind == "git_blob" and ch["a.txt"].pre_image.where == "git"
        assert await e.svc.pre_image_bytes(ch["a.txt"]) == b"A\n"
        assert await e.svc.pre_image_bytes(ch["gone.txt"]) == b"G\n"
        assert await e.svc.pre_image_bytes(ch["old.txt"]) == b"O\n"
        assert ch["new.txt"].pre_image.kind == "git_blob" and not ch["new.txt"].pre_image.exists
        assert not ch["moved.txt"].pre_image.exists
        # changed / untracked files were read when the checkpoint was taken
        assert ch["dirty.txt"].pre_image.kind == "disk"
        assert await e.svc.pre_image_bytes(ch["dirty.txt"]) == b"D2\n"
        assert await e.svc.pre_image_bytes(ch["untracked.txt"]) == b"U1\n"
        assert not ch["app.log"].pre_image.known  # ignored, no history: unknown
        # the agent commits: the pre-images stay those of the checkpoint's commit
        commit_all(proj, "agent")
        ch = by_path(await e.svc.changes(cp))
        assert await e.svc.pre_image_bytes(ch["a.txt"]) == b"A\n"
        await e.svc.flush()

    run(go())
    doc = json.loads(next(e.project_dir.glob("cp-*.json")).read_text(encoding="utf-8"))
    assert doc["git"]["complete"] and len(doc["git"]["head"]) == 40
    assert {"dirty.txt", "untracked.txt", "app.log"} <= set(doc["git"]["dirty"])
    assert "nested_git" not in doc  # one repository: the format is unchanged


@pytest.mark.skipif(not IS_WINDOWS, reason="a case-insensitive file system")
def test_git_blob_found_under_another_case(tmp_path: Path, proj: Path, git_env: None) -> None:
    init_repo(proj)
    write(proj / "Readme.txt", "R\n")
    commit_all(proj, "first")
    e = Env(tmp_path, proj, git=True)

    async def go() -> None:
        cp = await e.svc.new_checkpoint(proj)
        write(proj / "Readme.txt", "R2\n")
        e.svc.note_changed(proj, proj / "README.TXT")
        (c,) = await e.svc.changes(cp)
        assert c.kind == "modified" and c.pre_image.git_path == "Readme.txt"
        assert await e.svc.pre_image_bytes(c) == b"R\n"

    run(go())


def test_project_without_a_commit(tmp_path: Path, proj: Path, git_env: None) -> None:
    init_repo(proj)
    write(proj / "u.txt", "U\n")
    e = Env(tmp_path, proj, git=True)

    async def go() -> None:
        cp = await e.svc.new_checkpoint(proj)
        write(proj / "new.txt", "N\n")
        write(proj / "u.txt", "U2\n")
        e.svc.note_changed(proj, proj / "new.txt", proj / "u.txt")
        ch = by_path(await e.svc.changes(cp))
        assert ch["new.txt"].kind == "added" and ch["new.txt"].pre_image.kind == "git_blob"
        assert await e.svc.pre_image_bytes(ch["u.txt"]) == b"U\n"  # untracked: captured

    run(go())


# ------------------------------------------------------------------ ranges


def test_two_checkpoints_and_the_range_between(env: Env, proj: Path) -> None:
    a, b, c = proj / "a.txt", proj / "b.txt", proj / "c.txt"
    a.write_bytes(b"a1\n")
    b.write_bytes(b"b1\n")
    c.write_bytes(b"c1\n")

    async def go() -> None:
        svc = env.svc
        cp1 = await svc.new_checkpoint(proj, origin="prompt")
        await svc.record_pre_image(proj, a, b"a1\n")
        await svc.record_pre_image(proj, c, b"c1\n")
        a.write_bytes(b"a2\n")
        c.write_bytes(b"c-tmp\n")
        svc.note_changed(proj, a, c)
        c.write_bytes(b"c1\n")  # changed and changed back within the turn
        cp2 = await svc.new_checkpoint(proj, origin="turn_end")
        await svc.record_pre_image(proj, b, b"b1\n")
        b.write_bytes(b"b2\n")
        a.write_bytes(b"a3\n")
        svc.note_changed(proj, a, b)

        turn1 = await svc.changes(cp1, until=cp2)
        (ch,) = turn1.changes
        assert ch.path == str(a) and ch.kind == "modified" and turn1.until == cp2
        assert ch.target is not None and ch.target_checkpoint_id == cp2.id
        assert ch.target.kind == "disk"
        assert await svc.pre_image_bytes(ch) == b"a1\n"
        assert await svc.target_bytes(ch) == b"a2\n"

        turn2 = by_path(await svc.changes(cp2))
        assert set(turn2) == {"a.txt", "b.txt"}
        assert await svc.pre_image_bytes(turn2["a.txt"]) == b"a2\n"
        assert await svc.target_bytes(turn2["a.txt"]) is None  # ends at the disk

        since1 = by_path(await svc.changes(cp1))
        assert set(since1) == {"a.txt", "b.txt"}
        assert await svc.pre_image_bytes(since1["a.txt"]) == b"a1\n"
        assert await svc.pre_image_bytes(since1["b.txt"]) == b"b1\n"  # held by cp2's record

        assert len(await svc.changes(cp2, until=cp1)) == 0  # not a range
        assert [x.id for x in await svc.checkpoints(proj)] == [cp2.id, cp1.id]

    run(go())


# ------------------------------------------------------------------ accept


def test_accept_whole_file_and_hunks(env: Env, proj: Path) -> None:
    a, b, d = proj / "a.txt", proj / "b.txt", proj / "d.txt"
    a.write_bytes(b"1\n2\n3\n")
    b.write_bytes(b"b\n")
    d.write_bytes(b"d\n")

    async def go() -> None:
        svc = env.svc
        cp = await svc.new_checkpoint(proj)
        for p in (a, b, d):
            await svc.record_pre_image(proj, p, p.read_bytes())
        a.write_bytes(b"1\nX\n3\nY\n")
        b.write_bytes(b"b2\n")
        d.unlink()
        svc.note_changed(proj, a, b, d)
        assert set(by_path(await svc.changes(cp))) == {"a.txt", "b.txt", "d.txt"}

        assert await svc.accept(cp, b, b"b2\n")  # the whole file
        assert await svc.accept(cp, d, None)  # the deletion
        assert await svc.accept(cp, a, b"1\nX\n3\n")  # one of two hunks
        (ch,) = await svc.changes(cp)
        assert ch.path == str(a) and ch.pre_image.kind == "accepted"
        assert ch.pre_image.where == "memory"  # never on disk: no history version
        assert await svc.pre_image_bytes(ch) == b"1\nX\n3\n"
        hist = await env.history.entries_for_checkpoint(cp.id, project_root=proj)
        assert sum(1 for x in hist if x.path == str(b)) == 2  # pre-image + accepted text
        gone = ac.Checkpoint("cp-1-000000000000", 1, str(proj))
        assert not await svc.accept(gone, a, b"x")

    run(go())


# ------------------------------------------------------------------ pruning, persistence


def test_pruning_keeps_the_newest(tmp_path: Path, proj: Path) -> None:
    e = Env(tmp_path, proj, keep=2)

    async def go() -> list[ac.Checkpoint]:
        cps = [await e.svc.new_checkpoint(proj, label=str(i)) for i in range(4)]
        await e.svc.flush()
        assert await e.svc.checkpoints(proj) == [cps[3], cps[2]]
        assert len(await e.svc.changes(cps[0])) == 0  # pruned: an empty review
        e.keep = 1
        assert await e.svc.prune(proj) == 1
        await e.svc.flush()
        return cps

    cps = run(go())
    assert sorted(p.stem for p in e.project_dir.glob("*.json")) == [cps[3].id]
    e.restart()
    assert run(e.svc.checkpoints(proj)) == [cps[3]]


def test_checkpoints_survive_a_restart(env: Env, proj: Path) -> None:
    a = proj / "a.txt"
    a.write_bytes(b"one\n")

    async def first() -> ac.Checkpoint:
        cp = await env.svc.new_checkpoint(proj, label="L", origin="manual")
        await env.svc.record_pre_image(proj, a, b"one\n")
        a.write_bytes(b"two\n")
        env.svc.note_changed(proj, a)
        await env.svc.flush()
        return cp

    cp = run(first())
    env.restart()

    async def second() -> None:
        assert await env.svc.checkpoints(proj) == [cp]
        (c,) = await env.svc.changes(cp)
        assert c.pre_image.kind == "source" and await env.svc.pre_image_bytes(c) == b"one\n"

    run(second())


def test_wait_idle_and_shutdown(env: Env, proj: Path) -> None:
    run(env.svc.new_checkpoint(proj))
    env.svc.note_changed(proj, proj / "a.txt")
    assert env.svc.wait_idle(5.0)
    env.svc.shutdown()
    env.svc.note_changed(proj, proj / "a.txt")  # after shutdown: ignored, no error
    assert env.svc.wait_idle(0.1)


# ------------------------------------------------------------------ placement and trust


def test_checkpoints_are_signed_into_the_project(env: Env, proj: Path) -> None:
    cp = run(env.svc.new_checkpoint(proj))
    run(env.svc.flush())
    f = env.project_dir / f"{cp.id}.json"
    doc = json.loads(f.read_text(encoding="utf-8"))
    assert doc["format"] == ac.FORMAT and doc[ps.SIGNATURE_KEY].startswith("hmac-sha256:")
    assert (proj / ".untitled" / "local" / ps.GITIGNORE).is_file()
    assert not (env.data_dir / project_id(proj)).exists()


def test_a_remote_project_uses_the_data_folder(tmp_path: Path, proj: Path) -> None:
    e = Env(tmp_path, proj, path_class=remote)
    cp = run(e.svc.new_checkpoint(proj))
    run(e.svc.flush())
    assert not e.project_dir.exists()
    doc = json.loads((e.data_dir / project_id(proj) / f"{cp.id}.json").read_text("utf-8"))
    assert ps.SIGNATURE_KEY not in doc
    e.restart()
    assert run(e.svc.checkpoints(proj)) == [cp]


def test_project_folder_not_writable_falls_back(env: Env, proj: Path) -> None:
    env.project_dir.parent.mkdir(parents=True)
    env.project_dir.write_text("a file where the folder should be")
    cp = run(env.svc.new_checkpoint(proj))
    run(env.svc.flush())
    assert (env.data_dir / project_id(proj) / f"{cp.id}.json").is_file()
    assert env.state.store_dir(proj, ps.AGENT_CHANGES_DIR, writing=True) is None
    env.restart()
    assert run(env.svc.checkpoints(proj)) == [cp]


def test_the_newer_copy_wins(env: Env, proj: Path) -> None:
    """A checkpoint in both places (written to the data folder after a failure, later to
    the project again): the copy saved last is read."""
    a = proj / "a.txt"
    cp = run(env.svc.new_checkpoint(proj, label="x"))
    run(env.svc.flush())
    old = (env.project_dir / f"{cp.id}.json").read_bytes()
    env.svc.note_changed(proj, a)
    run(env.svc.flush())
    newer = json.loads((env.project_dir / f"{cp.id}.json").read_text("utf-8"))
    newer.pop(ps.SIGNATURE_KEY)
    dst = env.data_dir / project_id(proj) / f"{cp.id}.json"
    dst.parent.mkdir(parents=True)
    dst.write_text(json.dumps(newer), encoding="utf-8")
    (env.project_dir / f"{cp.id}.json").write_bytes(old)
    env.restart()
    a.write_bytes(b"x")
    (c,) = run(env.svc.changes(cp))  # the note is in the newer copy only
    assert c.path == str(a)


def _forged(env: Env, proj: Path, cp_id: str) -> dict[str, Any]:
    data = ac.CheckpointData(ac.Checkpoint(cp_id, ac.id_time(cp_id), str(proj), "forged"))
    target = str(proj / "important.py")
    data.record(store_key(target), target, ac.PreImage.absent("source"))
    return ac.to_doc(data)


def test_foreign_checkpoints_in_the_project_are_ignored(
    tmp_path: Path, proj: Path, env: Env
) -> None:
    (proj / "important.py").write_text("keep me\n")
    env.project_dir.mkdir(parents=True)
    # unsigned
    unsigned = "cp-1700000000000-aaaaaaaaaaaa"
    (env.project_dir / f"{unsigned}.json").write_text(json.dumps(_forged(env, proj, unsigned)))
    # signed by another installation
    other = ps.StateSigner(tmp_path / "elsewhere" / ps.KEY_FILE)
    stranger = "cp-1700000000001-bbbbbbbbbbbb"
    doc = _forged(env, proj, stranger)
    doc[ps.SIGNATURE_KEY] = other.sign(doc)
    (env.project_dir / f"{stranger}.json").write_text(json.dumps(doc))
    # ours, then changed
    ours = run(env.svc.new_checkpoint(proj))
    run(env.svc.flush())
    f = env.project_dir / f"{ours.id}.json"
    tampered = json.loads(f.read_text("utf-8"))
    tampered["label"] = "changed"
    f.write_text(json.dumps(tampered))
    # not JSON, too big, a name that is no checkpoint id
    (env.project_dir / "cp-1700000000002-cccccccccccc.json").write_text("{nope")
    (env.project_dir / "evil.json").write_text(json.dumps(_forged(env, proj, unsigned)))
    env.restart()
    assert run(env.svc.checkpoints(proj)) == []
    # nothing was moved or deleted
    names = sorted(p.name for p in env.project_dir.iterdir())
    assert names == sorted(
        [
            f"{unsigned}.json",
            f"{stranger}.json",
            f"{ours.id}.json",
            "cp-1700000000002-cccccccccccc.json",
            "evil.json",
        ]
    )
    # a new checkpoint and a prune leave the foreign files alone
    env.keep = 1
    run(env.svc.new_checkpoint(proj))
    run(env.svc.new_checkpoint(proj))
    run(env.svc.flush())
    assert (env.project_dir / f"{unsigned}.json").is_file()
    assert (env.project_dir / f"{stranger}.json").is_file()


def test_oversized_and_linked_checkpoint_files_are_not_read(
    tmp_path: Path, proj: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = Env(tmp_path, proj)
    big = run(e.svc.new_checkpoint(proj, label="x" * 150))
    run(e.svc.flush())
    monkeypatch.setattr(svc_mod, "PROJECT_DOC_BYTES", 100)
    e.restart()
    assert run(e.svc.checkpoints(proj)) == []
    monkeypatch.undo()
    f = e.project_dir / f"{big.id}.json"
    e2 = Env(tmp_path, proj, is_redirected=lambda p: Path(p) == f)
    assert run(e2.svc.checkpoints(proj)) == []
    # a link on the way to the folder: the project's folder is not used at all
    e3 = Env(tmp_path, proj, is_redirected=lambda p: Path(p) == e.project_dir)
    assert run(e3.svc.checkpoints(proj)) == []


def test_a_checkpoint_too_big_for_the_project_folder_goes_to_the_data_folder(
    tmp_path: Path, proj: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(svc_mod, "PROJECT_DOC_BYTES", 100)
    e = Env(tmp_path, proj)
    cp = run(e.svc.new_checkpoint(proj, label="x" * 150))
    run(e.svc.flush())
    assert not (e.project_dir / f"{cp.id}.json").exists()
    assert (e.data_dir / project_id(str(proj)) / f"{cp.id}.json").is_file()
    e.restart()
    assert [c.id for c in run(e.svc.checkpoints(proj))] == [cp.id]


def test_files_that_do_not_verify_cannot_displace_ours(
    tmp_path: Path, proj: Path, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(svc_mod, "LOAD_MAX_FILES", 2)
    ours = run(env.svc.new_checkpoint(proj))
    run(env.svc.flush())
    for i in range(5):  # newer than ours, never verify
        junk = f"cp-{ours.time_ms + 1000 + i}-{i:012x}"
        (env.project_dir / f"{junk}.json").write_text(json.dumps(_forged(env, proj, junk)))
    env.restart()
    assert [c.id for c in run(env.svc.checkpoints(proj))] == [ours.id]
    # the work of one listing is bounded: with room for only the junk, ours is not reached
    monkeypatch.setattr(svc_mod, "LOAD_SCAN_FILES", 5)
    env.restart()
    assert run(env.svc.checkpoints(proj)) == []


def test_a_signature_without_the_checkpoint_context_does_not_verify(proj: Path, env: Env) -> None:
    ours = run(env.svc.new_checkpoint(proj))
    run(env.svc.flush())
    f = env.project_dir / f"{ours.id}.json"
    doc = json.loads(f.read_text("utf-8"))
    doc[ps.SIGNATURE_KEY] = env.state.signer.sign(  # same key, signed as other state
        {k: v for k, v in doc.items() if k != ps.SIGNATURE_KEY}
    )
    f.write_text(json.dumps(doc))
    env.restart()
    assert run(env.svc.checkpoints(proj)) == []


def test_a_pre_image_gone_from_history_is_still_compared(env: Env, proj: Path) -> None:
    a = proj / "a.txt"
    a.write_bytes(b"one\n")

    async def go() -> None:
        cp = await env.svc.new_checkpoint(proj)
        await env.svc.record_pre_image(proj, a, b"one\n")
        a.write_bytes(b"two\n")
        env.svc.note_changed(proj, a)
        (c,) = await env.svc.changes(cp)
        assert c.pre_image.digest is not None
        blob = env.history.store_for(a).blob_path(c.pre_image.digest)
        blob.unlink()  # pruned / lost: the bytes cannot be restored any more
        assert await env.svc.pre_image_bytes(c) is None
        a.write_bytes(b"one\n")
        assert len(await env.svc.changes(cp)) == 0

    run(go())


def test_notes_from_another_thread(env: Env, proj: Path) -> None:
    import threading

    a = proj / "a.txt"

    async def go() -> None:
        cp = await env.svc.new_checkpoint(proj)
        a.write_bytes(b"x")
        t = threading.Thread(target=env.svc.note_changed, args=(proj, a))
        t.start()
        t.join()
        (c,) = await env.svc.changes(cp)
        assert c.path == str(a)

    run(go())


# ------------------------------------------------------------------ git: never a false "absent"


def _with_submodule(proj: Path) -> Path:
    init_repo(proj)
    write(proj / "top.txt", "T\n")
    sub = init_repo(proj / "vendor")
    write(sub / "x.c", "int x;\n")
    commit_all(sub, "sub")
    sh(proj, "add", "top.txt", "vendor")  # vendor becomes a gitlink
    sh(proj, "commit", "-q", "-m", "with a submodule")
    return sub


def test_a_file_in_a_clean_submodule_uses_the_submodule_s_facts(
    tmp_path: Path, proj: Path, git_env: None
) -> None:
    sub = _with_submodule(proj)
    e = Env(tmp_path, proj, git=True)

    async def go() -> None:
        cp = await e.svc.new_checkpoint(proj)
        write(sub / "x.c", "int y;\n")
        e.svc.note_changed(proj, sub / "x.c")
        (c,) = await e.svc.changes(cp)
        # the innermost repository vouches: its own commit, not the outer gitlink
        assert c.kind == "modified" and c.pre_image.kind == "git_blob"
        assert c.pre_image.git_path == "x.c"
        assert await e.svc.pre_image_bytes(c) == b"int x;\n"

    run(go())


async def _no_repos(_root: str, _patterns: Any) -> RepoScan:
    return RepoScan((), True, "walk")


def test_a_file_in_an_undiscovered_submodule_is_unknown_not_new(
    tmp_path: Path, proj: Path, git_env: None
) -> None:
    sub = _with_submodule(proj)
    e = Env(tmp_path, proj, git=True, find_repos=_no_repos)  # e.g. deeper than the search

    async def go() -> None:
        cp = await e.svc.new_checkpoint(proj)
        write(sub / "x.c", "int y;\n")
        e.svc.note_changed(proj, sub / "x.c")
        (c,) = await e.svc.changes(cp)
        assert c.kind == "modified" and not c.pre_image.known  # never "added"
        assert c.pre_image.reason == ac.REASON_GIT_SUBMODULE
        assert not c.revertible

    run(go())


def test_a_failing_filter_is_unknown_not_new(tmp_path: Path, proj: Path, git_env: None) -> None:
    init_repo(proj)
    write(proj / "x.dat", "data\n")
    commit_all(proj, "first")
    write(proj / ".gitattributes", "*.dat filter=broken\n")
    commit_all(proj, "attributes")
    sh(proj, "config", "filter.broken.clean", "cat")
    sh(proj, "config", "filter.broken.smudge", "exit 1")
    sh(proj, "config", "filter.broken.required", "true")
    e = Env(tmp_path, proj, git=True)

    async def go() -> None:
        cp = await e.svc.new_checkpoint(proj)
        write(proj / "x.dat", "changed\n")
        e.svc.note_changed(proj, proj / "x.dat")
        (c,) = await e.svc.changes(cp)
        assert c.kind == "modified" and not c.pre_image.known
        assert c.pre_image.reason == ac.REASON_GIT_UNREADABLE

    run(go())


def test_a_new_file_in_a_new_folder_is_proven_absent(
    tmp_path: Path, proj: Path, git_env: None
) -> None:
    init_repo(proj)
    write(proj / "a.txt", "A\n")
    commit_all(proj, "first")
    e = Env(tmp_path, proj, git=True)

    async def go() -> None:
        cp = await e.svc.new_checkpoint(proj)
        write(proj / "new" / "deep" / "n.txt", "N\n")
        e.svc.note_changed(proj, proj / "new" / "deep" / "n.txt")
        (c,) = await e.svc.changes(cp)
        assert c.kind == "added" and c.pre_image.kind == "git_blob"

    run(go())


def test_case_insensitive_fs_probe(tmp_path: Path) -> None:
    from untitled3000.services.agent_changes.service import case_insensitive_fs

    d = tmp_path / "Probe"
    d.mkdir()
    want = IS_WINDOWS or (tmp_path / "pROBE").exists()
    assert case_insensitive_fs(str(d)) == want


# ------------------------------------------------------------------ the revert plan


def test_revert_plan(tmp_path: Path, proj: Path) -> None:
    e = Env(tmp_path, proj, enabled=False)
    a, n, u = proj / "a.txt", proj / "n.txt", proj / "u.txt"
    a.write_bytes(b"one\n")

    async def first() -> ac.Checkpoint:
        cp = await e.svc.new_checkpoint(proj)
        await e.svc.record_pre_image(proj, a, b"one\n")
        await e.svc.record_pre_image(proj, n, None)
        a.write_bytes(b"two\n")
        n.write_bytes(b"new\n")
        u.write_bytes(b"?\n")
        e.svc.note_changed(proj, a, n, u)
        ch = by_path(await e.svc.changes(cp))
        plan = await e.svc.revert_plan(ch["a.txt"], b"two\n")
        assert plan == ac.RevertPlan("write", b"one\n")
        assert await e.svc.revert_plan(ch["n.txt"], b"new\n") == ac.RevertPlan("delete")
        unknown = await e.svc.revert_plan(ch["u.txt"], b"?\n")
        assert unknown.action == "none" and unknown.reason == ac.REASON_UNKNOWN
        # the file changed after the list was made: nothing is written
        stale = await e.svc.revert_plan(ch["a.txt"], b"three\n")
        assert stale == ac.RevertPlan("none", reason=ac.REASON_STALE)
        assert (await e.svc.revert_plan(ch["a.txt"], None)).reason == ac.REASON_STALE
        await e.svc.flush()
        return cp

    cp = run(first())
    e.restart()

    async def second() -> None:
        ch = by_path(await e.svc.changes(cp))
        gone = await e.svc.revert_plan(ch["a.txt"], b"two\n")  # memory lost at the restart
        assert gone.action == "none" and gone.reason == ac.REASON_LOST

    run(second())


def test_revert_plan_of_a_history_pre_image_is_a_stale_risk(env: Env, proj: Path) -> None:
    a = proj / "a.txt"
    a.write_bytes(b"saved\n")

    async def go() -> None:
        await env.history.snapshot(a, b"saved\n", "save")
        cp = await env.svc.new_checkpoint(proj)
        a.write_bytes(b"agent\n")
        env.svc.note_changed(proj, a)
        (c,) = await env.svc.changes(cp)
        plan = await env.svc.revert_plan(c, b"agent\n")
        assert plan == ac.RevertPlan("write", b"saved\n", stale_risk=True)

    run(go())


def test_only_versions_that_were_on_disk_serve_as_history_pre_images(env: Env, proj: Path) -> None:
    a = proj / "a.txt"
    a.write_bytes(b"saved\n")

    async def go() -> None:
        saved = await env.history.snapshot(a, b"saved\n", "save")
        await env.history.snapshot(a, b"dirty buffer\n", "reload")
        await env.history.snapshot(a, b"before restore\n", "revert")
        cp = await env.svc.new_checkpoint(proj)
        await asyncio.sleep(0.01)
        await env.history.snapshot(a, b"later\n", "save")  # after the checkpoint
        a.write_bytes(b"agent\n")
        env.svc.note_changed(proj, a)
        (c,) = await env.svc.changes(cp)
        assert c.pre_image.kind == "history" and c.pre_image.snapshot_id == saved

    run(go())


def test_files_of_an_untracked_folder_are_captured(
    tmp_path: Path, proj: Path, git_env: None
) -> None:
    init_repo(proj)
    write(proj / "a.txt", "A\n")
    commit_all(proj, "first")
    write(proj / "scratch" / "notes.txt", "S1\n")
    write(proj / "scratch" / "deep" / "more.txt", "M1\n")
    e = Env(tmp_path, proj, git=True)

    async def go() -> None:
        cp = await e.svc.new_checkpoint(proj)
        write(proj / "scratch" / "notes.txt", "S2\n")
        write(proj / "scratch" / "deep" / "more.txt", "M2\n")
        e.svc.note_changed(proj, proj / "scratch" / "notes.txt")
        e.svc.note_changed(proj, proj / "scratch" / "deep" / "more.txt")
        ch = by_path(await e.svc.changes(cp))
        assert ch["notes.txt"].pre_image.kind == "disk"
        assert await e.svc.pre_image_bytes(ch["notes.txt"]) == b"S1\n"
        assert await e.svc.pre_image_bytes(ch["more.txt"]) == b"M1\n"

    run(go())


@pytest.mark.parametrize("fold", [True, False])
def test_a_case_variant_in_git_counts_only_on_a_case_insensitive_fs(
    tmp_path: Path, proj: Path, git_env: None, monkeypatch: pytest.MonkeyPatch, fold: bool
) -> None:
    monkeypatch.setattr(svc_mod, "case_insensitive_fs", lambda root: fold)
    init_repo(proj)
    write(proj / "Foo.txt", "F1\n")
    commit_all(proj, "first")
    e = Env(tmp_path, proj, git=True)

    async def go() -> None:
        cp = await e.svc.new_checkpoint(proj)
        write(proj / "Foo.txt", "F2\n")
        if not (proj / "foo.txt").exists():  # a case-sensitive file system: a file of its own
            write(proj / "foo.txt", "F2\n")
        e.svc.note_changed(proj, proj / "foo.txt")
        change = by_path(await e.svc.changes(cp))["foo.txt"]
        assert change.pre_image.kind == "git_blob"
        if fold:  # foo.txt is Foo.txt
            assert await e.svc.pre_image_bytes(change) == b"F1\n"
        else:  # a different name on a case-sensitive file system: it did not exist
            assert change.pre_image.exists is False

    run(go())


def test_a_git_pre_image_over_the_cap_is_not_read(
    tmp_path: Path, proj: Path, git_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    init_repo(proj)
    write(proj / "a.txt", "A1\n")
    commit_all(proj, "first")
    e = Env(tmp_path, proj, git=True)

    async def go() -> None:
        cp = await e.svc.new_checkpoint(proj)
        write(proj / "a.txt", "A2\n")
        e.svc.note_changed(proj, proj / "a.txt")
        (c,) = await e.svc.changes(cp)
        assert c.pre_image.kind == "git_blob"
        assert await e.svc.pre_image_bytes(c) == b"A1\n"
        monkeypatch.setattr(svc_mod, "GIT_BLOB_LIMIT", 2)  # the blob has 3 bytes
        assert await e.svc.pre_image_bytes(c) is None
        plan = await e.svc.revert_plan(c, b"A2\n")
        assert plan.action == "none"

    run(go())


def test_a_checkpoint_keeps_its_bytes_when_the_previous_one_is_pruned(proj: Path, env: Env) -> None:
    a = proj / "a.txt"
    a.write_bytes(b"one\n")
    env.keep = 1

    async def go() -> None:
        await env.svc.new_checkpoint(proj)
        await env.svc.record_pre_image(proj, env.proj / "a.txt", b"one\n")
        env.svc.note_changed(proj, a)
        cp2 = await env.svc.new_checkpoint(proj)  # same bytes as the first one
        await env.svc.flush()
        assert [c.id for c in await env.svc.checkpoints(proj)] == [cp2.id]
        a.write_bytes(b"two\n")
        env.svc.note_changed(proj, a)
        (c,) = await env.svc.changes(cp2)
        assert await env.svc.pre_image_bytes(c) == b"one\n"
        # its own version, not a pointer to the pruned checkpoint's
        own = await env.history.entries_for_checkpoint(cp2.id, project_root=proj)
        assert [ent.id for ent in own] == [c.pre_image.snapshot_id]

    run(go())


def test_memory_makes_room_from_the_oldest_checkpoints(tmp_path: Path, proj: Path) -> None:
    e = Env(tmp_path, proj, enabled=False)
    e.svc = AgentChanges(e.history, base_dir=e.data_dir, local_state=e.state, memory_budget=6)
    a, b, c = proj / "a.txt", proj / "b.txt", proj / "c.txt"

    def held() -> int:
        return e.svc._memory_bytes  # pyright: ignore[reportPrivateUsage]

    async def go() -> None:
        cp1 = await e.svc.new_checkpoint(proj)
        assert await e.svc.record_pre_image(proj, a, b"12345")
        assert held() == 5
        assert await e.svc.accept(cp1, a, None)  # the replaced bytes are freed
        assert held() == 0
        assert await e.svc.record_pre_image(proj, b, b"67890")
        b.write_bytes(b"changed")
        e.svc.note_changed(proj, b)
        cp2 = await e.svc.new_checkpoint(proj)
        assert await e.svc.record_pre_image(proj, c, b"xyz12")  # room from cp1's bytes
        c.write_bytes(b"changed")
        e.svc.note_changed(proj, c)
        (newer,) = await e.svc.changes(cp2)
        assert await e.svc.pre_image_bytes(newer) == b"xyz12"
        older = by_path(await e.svc.changes(cp1, until=cp2))
        assert older["b.txt"].pre_image.reason == ac.REASON_LOST

    run(go())


def _symlink(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target)
    except OSError as e:  # Windows without the symlink privilege / developer mode
        pytest.skip(f"cannot create symlinks here: {e}")


def test_a_dangling_link_is_not_absent(tmp_path: Path, proj: Path) -> None:
    link = proj / "link.txt"
    _symlink(link, proj / "nowhere.txt")
    assert svc_mod.digest_file(str(link)) == ac.UNHASHED
    assert svc_mod._read_capped(str(link), 100) is svc_mod.SKIP  # pyright: ignore[reportPrivateUsage]


def test_a_link_leading_outside_the_project_is_not_read_or_reverted(
    tmp_path: Path, proj: Path, env: Env
) -> None:
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"secret\n")
    link = proj / "link.txt"
    _symlink(link, outside)
    assert svc_mod.escapes(str(link), str(proj))
    assert not svc_mod.escapes(str(proj / "a.txt"), str(proj))

    async def go() -> None:
        cp = await env.svc.new_checkpoint(proj)
        await env.svc.record_pre_image(proj, link, b"secret\n")
        outside.write_bytes(b"changed\n")
        env.svc.note_changed(proj, link)
        (c,) = await env.svc.changes(cp)
        plan = await env.svc.revert_plan(c, b"changed\n")
        assert plan == ac.RevertPlan("none", reason=ac.REASON_OUTSIDE)

    run(go())


@pytest.mark.skipif(not IS_WINDOWS, reason="junctions are Windows-only")
def test_a_junction_leading_outside_the_project_escapes(tmp_path: Path, proj: Path) -> None:
    import _winapi  # pyright: ignore[reportMissingModuleSource]

    out = tmp_path / "out"
    out.mkdir()
    (out / "x.txt").write_bytes(b"x\n")
    _winapi.CreateJunction(str(out), str(proj / "j"))  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]
    assert svc_mod.escapes(str(proj / "j" / "x.txt"), str(proj))
    assert svc_mod._read_capped(str(proj / "j" / "x.txt"), 100, str(proj)) is svc_mod.SKIP  # pyright: ignore[reportPrivateUsage]
    assert svc_mod._read_capped(str(out / "x.txt"), 100, str(tmp_path)) == b"x\n"  # pyright: ignore[reportPrivateUsage]


# ------------------------------------------------------------------ found by the e2e tests


def test_changes_no_event_reported_are_noted_from_git_status(
    tmp_path: Path, proj: Path, git_env: None
) -> None:
    """A project without file events (WSL): the scan finds modified files only. A file the
    agent deleted — or changed unseen — is listed anyway: the turn-end checkpoint's git
    status shows it changed where the previous checkpoint's said clean."""
    init_repo(proj)
    write(proj / "keep.txt", "K\n")
    write(proj / "gone.txt", "G\n")
    write(proj / "touched.txt", "T\n")
    write(proj / "dirty.txt", "D1\n")
    commit_all(proj, "first")
    write(proj / "dirty.txt", "D2\n")  # dirty before the prompt
    e = Env(tmp_path, proj, git=True)

    async def go() -> None:
        cp1 = await e.svc.new_checkpoint(proj, origin="prompt")
        (proj / "gone.txt").unlink()  # no note: nothing saw it
        write(proj / "touched.txt", "T2\n")  # not noted either (a missed event)
        await e.svc.new_checkpoint(proj, origin="turn_end")
        ch = by_path(await e.svc.changes(cp1))
        assert {n: c.kind for n, c in ch.items()} == {
            "gone.txt": "deleted",
            "touched.txt": "modified",
        }
        assert await e.svc.pre_image_bytes(ch["gone.txt"]) == b"G\n"
        assert await e.svc.pre_image_bytes(ch["touched.txt"]) == b"T\n"
        await e.svc.flush()

    run(go())
    e.restart()  # the notes were written with the older checkpoint

    async def after() -> None:
        cps = await e.svc.checkpoints(proj)
        ch = by_path(await e.svc.changes(cps[-1]))
        assert sorted(ch) == ["gone.txt", "touched.txt"]
        assert not (await e.svc.changes(cps[0])).changes  # nothing since the turn's end

    run(after())


def test_no_note_from_git_status_after_a_commit(tmp_path: Path, proj: Path, git_env: None) -> None:
    """After a commit git status compares with another commit: nothing is concluded."""
    init_repo(proj)
    write(proj / "a.txt", "A\n")
    commit_all(proj, "first")
    e = Env(tmp_path, proj, git=True)

    async def go() -> None:
        cp1 = await e.svc.new_checkpoint(proj, origin="prompt")
        write(proj / "b.txt", "B\n")
        commit_all(proj, "agent")
        write(proj / "a.txt", "A2\n")
        await e.svc.new_checkpoint(proj, origin="turn_end")
        assert not (await e.svc.changes(cp1)).changes

    run(go())


def test_a_staged_rename_lists_the_old_path(tmp_path: Path, proj: Path, git_env: None) -> None:
    """``git mv a b`` by the agent (no events): status lists ``b`` with ``a`` as its origin;
    both are noted, so the old path shows as deleted."""
    init_repo(proj)
    write(proj / "a.txt", "A\n")
    commit_all(proj, "first")
    e = Env(tmp_path, proj, git=True)

    async def go() -> None:
        cp1 = await e.svc.new_checkpoint(proj, origin="prompt")
        sh(proj, "mv", "a.txt", "b.txt")
        await e.svc.new_checkpoint(proj, origin="turn_end")
        ch = by_path(await e.svc.changes(cp1))
        assert {n: c.kind for n, c in ch.items()} == {"a.txt": "deleted", "b.txt": "added"}
        assert await e.svc.pre_image_bytes(ch["a.txt"]) == b"A\n"

    run(go())


@pytest.mark.parametrize(
    ("wsl", "local_autocrlf", "lf_pre"),
    [
        (True, None, b"one\ntwo\n"),  # Git for Windows reads a WSL repository like Linux git
        (True, "true", b"one\r\ntwo\r\n"),  # the repository's own autocrlf applies
        (False, None, b"one\r\ntwo\r\n"),  # elsewhere: this git's own conversion (a limit)
    ],
)
def test_git_pre_image_converts_like_the_checkouts_git(
    tmp_path: Path,
    proj: Path,
    git_env: None,
    monkeypatch: pytest.MonkeyPatch,
    wsl: bool,
    local_autocrlf: str | None,
    lf_pre: bytes,
) -> None:
    """The global ``core.autocrlf=true`` of a Git for Windows install must not turn the LF of
    a Linux checkout into CRLF; ``eol=crlf`` files keep CRLF (modified and deleted)."""
    import os

    Path(os.environ["GIT_CONFIG_GLOBAL"]).write_text("[core]\n\tautocrlf = true\n")
    init_repo(proj)  # (sets the repository's core.autocrlf=false: unset it again)
    sh(proj, "config", "--unset", "core.autocrlf")
    if local_autocrlf is not None:
        sh(proj, "config", "core.autocrlf", local_autocrlf)
    write(proj / ".gitattributes", "* text=auto\n*.bat eol=crlf\n")
    for name in ("lf.txt", "run.bat", "gone.bat"):
        write(proj / name, "one\ntwo\n")
    commit_all(proj, "first")
    for name in ("run.bat", "gone.bat"):
        write(proj / name, "one\r\ntwo\r\n")  # what a checkout writes
    if local_autocrlf == "true" or not wsl:
        write(proj / "lf.txt", "one\r\ntwo\r\n")
    sh(proj, "add", "-A")  # the same blobs; the index takes the sizes: clean
    assert not sh(proj, "status", "--porcelain")
    # a WSL path read by Git for Windows (the runner is not inside a distribution here)
    monkeypatch.setattr(svc_mod, "is_wsl_path", lambda _p: wsl)
    e = Env(tmp_path, proj, git=True)

    async def go() -> None:
        cp = await e.svc.new_checkpoint(proj, origin="prompt")
        write(proj / "lf.txt", "one\nTWO\n")
        write(proj / "run.bat", "one\r\nTWO\r\n")
        (proj / "gone.bat").unlink()
        e.svc.note_changed(proj, *(proj / n for n in ("lf.txt", "run.bat", "gone.bat")))
        ch = by_path(await e.svc.changes(cp))
        assert ch["lf.txt"].pre_image.kind == "git_blob"
        assert await e.svc.pre_image_bytes(ch["lf.txt"]) == lf_pre
        assert await e.svc.pre_image_bytes(ch["run.bat"]) == b"one\r\ntwo\r\n"
        assert await e.svc.pre_image_bytes(ch["gone.bat"]) == b"one\r\ntwo\r\n"
        plan = await e.svc.revert_plan(ch["gone.bat"], None)
        assert plan.action == "write" and plan.data == b"one\r\ntwo\r\n"
        await e.svc.flush()

    run(go())
    e.restart()

    async def after() -> None:  # read again from git after a restart: the same bytes
        cps = await e.svc.checkpoints(proj)
        ch = by_path(await e.svc.changes(cps[0]))
        assert await e.svc.pre_image_bytes(ch["lf.txt"]) == lf_pre

    run(after())


def test_a_failed_read_is_not_called_gone(
    tmp_path: Path, proj: Path, git_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from untitled3000.services.git.errors import GitTimeout

    init_repo(proj)
    write(proj / "a.txt", "A\n")
    commit_all(proj, "first")
    e = Env(tmp_path, proj, git=True)

    async def go() -> None:
        cp = await e.svc.new_checkpoint(proj, origin="prompt")
        write(proj / "a.txt", "A2\n")
        e.svc.note_changed(proj, proj / "a.txt")
        (c,) = (await e.svc.changes(cp)).changes
        e.svc._bytes.clear()  # pyright: ignore[reportPrivateUsage]  # (the listing read it)
        real = e.svc._show_checked_out  # pyright: ignore[reportPrivateUsage]

        async def slow(*_a: Any) -> bytes | None:
            raise GitTimeout(["git", "cat-file"], 30)

        monkeypatch.setattr(e.svc, "_show_checked_out", slow)
        assert await e.svc.pre_image_bytes(c) is None and e.svc.read_failed(c)
        monkeypatch.setattr(e.svc, "_show_checked_out", real)
        assert await e.svc.pre_image_bytes(c) == b"A\n" and not e.svc.read_failed(c)

    run(go())


# ------------------------------------------------------------------ checkpoint order


def _slow_first_git_facts(env: Env, monkeypatch: pytest.MonkeyPatch, slow_root: Path) -> None:
    """Make the first checkpoint of ``slow_root`` take long between reading the chain and
    publishing, so a second one overtakes it unless they are serialised."""
    real = env.svc._git_facts
    first = {"left": True}

    async def slow(chain: Any) -> Any:
        if Path(chain.root) == slow_root and first["left"]:
            first["left"] = False
            await asyncio.sleep(0.15)
        return await real(chain)

    monkeypatch.setattr(env.svc, "_git_facts", slow)


def test_back_to_back_checkpoints_keep_call_order(
    tmp_path: Path, proj: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from untitled3000.core.agent_turns import pair_turns

    env = Env(tmp_path, proj, clock=lambda: 5000)  # the same millisecond every time
    _slow_first_git_facts(env, monkeypatch, proj)

    async def go() -> list[ac.Checkpoint]:
        sid = "t1-00000000"
        # a turn ends and the next prompt arrives right after it (typed while it ran)
        await env.svc.new_checkpoint(proj, origin="prompt", session=sid)
        a = asyncio.create_task(env.svc.new_checkpoint(proj, origin="turn_end", session=sid))
        await asyncio.sleep(0)
        b = asyncio.create_task(env.svc.new_checkpoint(proj, origin="prompt", session=sid))
        await asyncio.gather(a, b)
        c = await env.svc.new_checkpoint(proj, origin="turn_end", session=sid)
        assert c is not None
        return await env.svc.checkpoints(proj)

    cps = run(go())  # newest first
    oldest = list(reversed(cps))
    assert [c.origin for c in oldest] == ["prompt", "turn_end", "prompt", "turn_end"]
    times = [c.time_ms for c in oldest]
    assert times == sorted(set(times)), "times must increase strictly"
    turns = pair_turns(cps)
    assert len(turns) == 2
    assert [(t.start.origin, t.end.origin) for t in turns] == [("prompt", "turn_end")] * 2
    assert turns[0].start.time_ms > turns[1].end.time_ms


def test_checkpoints_of_other_projects_do_not_wait(
    tmp_path: Path, proj: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = normalize_path(tmp_path / "other")
    other.mkdir()
    env = Env(tmp_path, proj)
    _slow_first_git_facts(env, monkeypatch, proj)

    async def go() -> list[str]:
        order: list[str] = []

        async def take(root: Path, name: str) -> None:
            await env.svc.new_checkpoint(root, origin="manual")
            order.append(name)

        await asyncio.gather(take(proj, "slow"), take(other, "other"))
        return order

    assert run(go()) == ["other", "slow"]


def test_failing_checkpoint_does_not_block_the_next(
    tmp_path: Path, proj: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = Env(tmp_path, proj)
    real = env.svc._git_facts
    calls = {"n": 0}

    async def flaky(chain: Any) -> Any:
        calls["n"] += 1
        if calls["n"] == 1:
            await asyncio.sleep(0.05)
            raise RuntimeError("boom")
        return await real(chain)

    monkeypatch.setattr(env.svc, "_git_facts", flaky)

    async def go() -> tuple[bool, ac.Checkpoint]:
        a = asyncio.create_task(env.svc.new_checkpoint(proj, origin="manual"))
        await asyncio.sleep(0)
        b = asyncio.create_task(env.svc.new_checkpoint(proj, origin="manual"))
        got = await asyncio.gather(a, b, return_exceptions=True)
        return isinstance(got[0], RuntimeError), got[1]  # type: ignore[return-value]

    failed, cp = run(go())
    assert failed and cp.origin == "manual"
