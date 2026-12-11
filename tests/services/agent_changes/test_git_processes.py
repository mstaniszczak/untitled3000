"""How many git processes the review store starts (each costs over a second inside WSL), and
that reading many files at once gives what reading them one by one gives."""

from __future__ import annotations

import asyncio
import contextlib
import os
import sys
import threading
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from tests.services.agent_changes.test_agent_changes_service import Env, by_path, run
from tests.services.git.git_helpers import commit_all, init_repo, sh, write

from untitled3000.core import agent_changes as ac
from untitled3000.core.paths import normalize_path
from untitled3000.platform import IS_WINDOWS
from untitled3000.services.agent_changes import AgentChanges, blobs
from untitled3000.services.agent_changes import service as svc_mod
from untitled3000.services.agent_changes.repos import RepoScan
from untitled3000.services.git import CommandRecord, GitRunner

# pyright: reportPrivateUsage=false


@pytest.fixture
def proj(tmp_path: Path) -> Path:
    p = normalize_path(tmp_path / "proj")
    p.mkdir()
    return p


class GitEnv(Env):
    """:class:`Env` with git, noting every git process (``started``)."""

    trust: Callable[[str], str | None] | None = None

    def __init__(self, tmp: Path, proj: Path, **extra: Any) -> None:
        self.started: list[CommandRecord] = []
        super().__init__(tmp, proj, git=True, **extra)

    def start(self) -> None:
        super().start()
        self.runner = GitRunner(trust=self.trust)
        self.svc._runner = self.runner

        def note(rec: CommandRecord) -> None:
            if rec.state == "running":
                self.started.append(rec)

        self.runner.log.subscribe(note)

    def commands(self) -> list[str]:
        """The git subcommands started since the last call."""
        out = [_subcommand(r) for r in self.started]
        self.started.clear()
        return out


class UntrustedEnv(GitEnv):
    trust = staticmethod(lambda _path: None)


def _subcommand(rec: CommandRecord) -> str:
    words = list(rec.argv[1:])
    while words and (words[0].startswith("-") or words[0].startswith(("core.", "color.", "i18n."))):
        words.pop(0)
    sub = words[0]
    return f"{sub} batch" if any(w.startswith("--batch=") for w in words) else sub


async def no_repos(_root: str, _patterns: Any) -> RepoScan:
    return RepoScan((), True, "walk")


def make_files(proj: Path, n: int) -> list[Path]:
    init_repo(proj)
    files = [write(proj / f"src/f{i:02}.txt", f"old {i}\n") for i in range(n)]
    commit_all(proj, "first")
    return files


def change_all(env: Env, files: list[Path]) -> None:
    for f in files:
        f.write_bytes(b"new\n")
    env.svc.note_changed(env.proj, *files)


@contextlib.contextmanager
def finished(env: GitEnv) -> Iterator[None]:
    yield
    assert all(e.state != "running" for e in env.runner.log.entries())


# ------------------------------------------------------------------ counting


def test_a_listing_costs_the_same_for_any_number_of_files(
    tmp_path: Path, proj: Path, git_env: None
) -> None:
    files = make_files(proj, 40)
    e = GitEnv(tmp_path, proj)

    async def go() -> ac.Checkpoint:
        cp = await e.svc.new_checkpoint(proj)
        e.commands()
        change_all(e, files)
        added = [write(proj / "new" / f"n{i}.txt", "n\n") for i in range(10)]
        e.svc.note_changed(proj, *added)
        cs = await e.svc.changes(cp)
        assert len(cs) == 50
        assert e.commands() == ["ls-tree", "cat-file batch"]
        again = await e.svc.changes(cp)
        assert again == cs
        for c in again:
            want = None if c.kind == "added" else f"old {int(Path(c.path).stem[1:])}\n".encode()
            assert await e.svc.pre_image_bytes(c) == want
        assert e.commands() == []
        await e.svc.flush()
        return cp

    cp = run(go())
    e.restart()

    async def after() -> None:  # a new run: nothing is in memory
        cs = await e.svc.changes(cp)
        assert len(cs) == 50 and e.commands() == []
        await e.svc.prefetch(cs.changes)
        assert e.commands() == ["rev-parse", "ls-tree", "cat-file batch"]
        for c in cs:
            assert (await e.svc.pre_image_bytes(c) is None) == (c.kind == "added")
        await e.svc.prefetch(cs.changes)
        assert e.commands() == []

    run(after())


def test_listings_at_the_same_time_ask_git_once(tmp_path: Path, proj: Path, git_env: None) -> None:
    files = make_files(proj, 10)
    e = GitEnv(tmp_path, proj)

    async def go() -> None:
        cp = await e.svc.new_checkpoint(proj)
        e.commands()
        change_all(e, files)
        a, b = await asyncio.gather(e.svc.changes(cp), e.svc.changes(cp))
        assert len(a) == 10 and a == b
        assert e.commands() == ["ls-tree", "cat-file batch"]
        e.svc._bytes.clear()
        await asyncio.gather(*(e.svc.prefetch(a.changes) for _ in range(3)))
        assert e.commands() == ["cat-file batch"]

    run(go())


def test_a_cancelled_listing_leaves_nothing_running(
    tmp_path: Path, proj: Path, git_env: None
) -> None:
    files = make_files(proj, 4)
    write(proj / ".gitattributes", "*.txt filter=slow\n")
    commit_all(proj, "attributes")
    sh(proj, "config", "filter.slow.smudge", "sleep 60; cat")
    e = GitEnv(tmp_path, proj)

    async def go() -> None:
        cp = await e.svc.new_checkpoint(proj)
        e.commands()
        change_all(e, files)
        listing = asyncio.create_task(e.svc.changes(cp))
        waiting = asyncio.create_task(e.svc.changes(cp))
        while len(e.started) < 2:
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.2)  # git is in the filter
        waiting.cancel()
        listing.cancel()
        for t in (listing, waiting):
            with pytest.raises(asyncio.CancelledError):
                await t
        assert [r.state for r in e.runner.log.entries()[-2:]] == ["ok", "cancelled"]
        # ... nor anything locked
        sh(proj, "config", "filter.slow.smudge", "cat")
        assert len(await e.svc.changes(cp)) == 4

    with finished(e):
        run(go())


def test_a_lost_commit_costs_little_and_is_never_absent(
    tmp_path: Path, proj: Path, git_env: None
) -> None:
    files = make_files(proj, 10)
    e = GitEnv(tmp_path, proj)

    async def go() -> None:
        cp = await e.svc.new_checkpoint(proj)
        data = e.svc._data_of(cp.id)
        assert data is not None and data.git is not None
        data.git = replace(data.git, head="1" * 40)  # as if gc had removed it
        e.commands()
        change_all(e, files)
        cs = await e.svc.changes(cp)
        assert len(cs) == 10
        assert all(c.kind == "modified" and not c.pre_image.known for c in cs)
        assert {c.pre_image.reason for c in cs} == {ac.REASON_GIT_UNREADABLE}
        assert e.commands() == ["ls-tree", "cat-file"]
        await e.svc.changes(cp)
        assert e.commands() == ["cat-file"]  # the listing is not tried again at once

    run(go())


@pytest.mark.parametrize("how", ["too big", "partial clone"])
def test_a_commit_that_is_not_listed_is_asked_per_file(
    tmp_path: Path, proj: Path, git_env: None, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    files = make_files(proj, 3)
    if how == "too big":
        monkeypatch.setattr(svc_mod, "TREE_MAX_OUTPUT", 50)
    else:  # git would download every file just to tell its size
        with (proj / ".git" / "config").open("a", newline="\n") as f:
            f.write('[remote "origin"]\n\tpartialCloneFilter = blob:none\n')
    e = GitEnv(tmp_path, proj)

    async def go() -> None:
        cp = await e.svc.new_checkpoint(proj)
        e.commands()
        change_all(e, files)
        new = write(proj / "x" / "y" / "new.txt", "n\n")
        e.svc.note_changed(proj, new)
        ch = by_path(await e.svc.changes(cp))
        assert ch["new.txt"].kind == "added"
        assert all(ch[f.name].pre_image.kind == "git_blob" for f in files)
        cmds = e.commands()
        assert cmds.count("cat-file batch") == 1 and cmds.count("ls-tree") >= len(files)
        assert await e.svc.pre_image_bytes(ch["f01.txt"]) == b"old 1\n"
        assert e.commands() == []  # what was found in a commit is known
        # ... nor is the next commit tried
        late = write(proj / "late.txt", "L\n")
        commit_all(proj, "second")
        cp = await e.svc.new_checkpoint(proj)
        change_all(e, [late])
        e.commands()
        (c,) = (await e.svc.changes(cp, paths=[late])).changes
        assert c.pre_image.kind == "git_blob"
        assert e.commands() == ["cat-file", "ls-tree", "cat-file"]

    run(go())


def test_an_untrusted_folder_lists_its_configuration_once(
    tmp_path: Path, proj: Path, git_env: None
) -> None:
    files = make_files(proj, 20)
    marker = tmp_path / "marker"
    write(proj / ".gitattributes", "f05.txt filter=x\nf07.txt filter=x\n")
    commit_all(proj, "attributes")
    sh(proj, "config", "filter.x.smudge", f"touch '{marker.as_posix()}'; tr o X")
    sh(proj, "config", "filter.x.required", "true")
    e = UntrustedEnv(tmp_path, proj, find_repos=no_repos)

    async def go() -> None:
        cp = await e.svc.new_checkpoint(proj)
        e.commands()
        e.runner.forget_trust()
        change_all(e, files)
        ch = by_path(await e.svc.changes(cp))
        cmds = e.commands()
        assert cmds.count("config") <= 2  # (reused for 2 s)
        assert [c for c in cmds if c != "config"] == ["ls-tree", "cat-file batch"]
        assert await e.svc.pre_image_bytes(ch["f05.txt"]) == b"old 5\n"  # no filter ran

    run(go())
    assert not marker.exists()


# ------------------------------------------------------------------ the same content


ODD: dict[str, bytes] = {
    "plain.txt": b"one\ntwo\n",
    "same.txt": b"one\ntwo\n",
    "run.bat": b"one\ntwo\n",
    "empty.txt": b"",
    "open.txt": b"no newline",
    "bin.dat": bytes(range(256)),
    "dir with space/zażółć gęślą.txt": "jaźń\n".encode(),
    "header.txt": b"0" * 40 + b" blob 12\nx\n" + b"1" * 40 + b" missing\n",
    " lead.txt": b"a blank in front\n",
}
if not IS_WINDOWS:
    ODD |= {"new\nline.txt": b"n\n", "cr\r": b"c\n", "\ttab": b"t\n", "UPPER.txt": b"u\n"}
if sys.platform == "linux":  # elsewhere the same file as UPPER.txt
    ODD |= {"upper.txt": b"another file\n"}


@pytest.mark.parametrize("autocrlf", ["false", "true"])
def test_every_kind_of_file_reads_like_the_checkout(
    tmp_path: Path, proj: Path, git_env: None, autocrlf: str
) -> None:
    init_repo(proj)
    sh(proj, "config", "core.autocrlf", autocrlf)
    write(proj / ".gitattributes", "*.bat text eol=crlf\n*.dat -text\n")
    for name, data in ODD.items():
        write(proj / name, data)
    commit_all(proj, "first")
    want = {name: sh(proj, "cat-file", "--filters", f"HEAD:{name}") for name in ODD}
    assert want["run.bat"] == b"one\r\ntwo\r\n"
    for name, data in want.items():  # what a checkout writes: clean
        write(proj / name, data)
    sh(proj, "add", "-A")
    assert not sh(proj, "status", "--porcelain")
    e = GitEnv(tmp_path, proj)

    async def go() -> None:
        cp = await e.svc.new_checkpoint(proj)
        e.commands()
        for name in ODD:
            write(proj / name, b"changed by the agent\n")
        e.svc.note_changed(proj, *(proj / name for name in ODD))
        cs = await e.svc.changes(cp)
        got: dict[str, bytes | None] = {}
        for c in cs:
            assert c.kind == "modified" and c.pre_image.kind == "git_blob"
            assert c.pre_image.git_path is not None
            got[c.pre_image.git_path] = await e.svc.pre_image_bytes(c)
        assert got == want
        alone = [n for n in ODD if n[0] in " \t" or "\n" in n or "\r" in n]
        assert e.commands() == ["ls-tree", "cat-file batch", *["cat-file"] * len(alone)]

    run(go())


def test_a_link_is_not_converted_like_a_text(tmp_path: Path, proj: Path, git_env: None) -> None:
    init_repo(proj)
    sh(proj, "config", "core.symlinks", "false")  # a link is checked out as a plain file
    write(proj / ".gitattributes", "* text eol=crlf\n")
    for n in ("a.txt", "b.txt"):
        write(proj / n, b"x\r\n")
    commit_all(proj, "first")
    oid = sh(proj, "hash-object", "-w", "--stdin", input=b"somewhere\n").decode().strip()
    sh(proj, "update-index", "--add", "--cacheinfo", f"120000,{oid},link")
    sh(proj, "commit", "-q", "-m", "link")
    write(proj / "link", b"somewhere\n")
    sh(proj, "update-index", "--refresh", check=False)
    e = GitEnv(tmp_path, proj)

    async def go() -> None:
        cp = await e.svc.new_checkpoint(proj)
        e.commands()
        files = [proj / n for n in ("a.txt", "b.txt", "link")]
        change_all(e, files)
        ch = by_path(await e.svc.changes(cp))
        assert e.commands() == ["ls-tree", "cat-file batch", "cat-file"]
        assert ch["link"].pre_image.kind == "git_blob"
        assert await e.svc.pre_image_bytes(ch["link"]) == b"somewhere\n"
        assert await e.svc.pre_image_bytes(ch["a.txt"]) == b"x\r\n"

    run(go())


def test_a_failing_filter_costs_the_other_files_nothing(
    tmp_path: Path, proj: Path, git_env: None
) -> None:
    files = make_files(proj, 6)
    bad = files[2]
    write(proj / ".gitattributes", f"{bad.name} filter=broken\n")
    commit_all(proj, "attributes")
    sh(proj, "config", "filter.broken.clean", "cat")
    sh(proj, "config", "filter.broken.smudge", "exit 1")
    sh(proj, "config", "filter.broken.required", "true")
    e = GitEnv(tmp_path, proj)

    async def go() -> None:
        cp = await e.svc.new_checkpoint(proj)
        e.commands()
        change_all(e, files)
        ch = by_path(await e.svc.changes(cp))
        assert len(ch) == 6
        for i, f in enumerate(files):
            if f == bad:
                assert ch[f.name].pre_image.reason == ac.REASON_GIT_UNREADABLE
                assert ch[f.name].kind == "modified" and not ch[f.name].revertible
            else:
                assert await e.svc.pre_image_bytes(ch[f.name]) == f"old {i}\n".encode()
        # the batch it ended, one for the files after it, and the file alone
        assert e.commands() == ["ls-tree", "cat-file batch", "cat-file batch", "cat-file"]

    run(go())


def test_more_output_than_expected_is_read_in_parts(
    tmp_path: Path, proj: Path, git_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A filter can make a huge file of a small blob: the output of a batch is bounded."""
    monkeypatch.setattr(svc_mod, "BATCH_OUTPUT", 250_000)
    files = make_files(proj, 6)
    write(proj / ".gitattributes", "*.txt filter=big\n")
    commit_all(proj, "attributes")
    sh(proj, "config", "filter.big.smudge", "cat; head -c 100000 /dev/zero")
    e = GitEnv(tmp_path, proj)

    async def go() -> None:
        cp = await e.svc.new_checkpoint(proj)
        change_all(e, files)
        ch = by_path(await e.svc.changes(cp))
        for i, f in enumerate(files):
            want = f"old {i}\n".encode() + bytes(100_000)
            assert await e.svc.pre_image_bytes(ch[f.name]) == want

    with finished(e):
        run(go())


def test_a_blob_over_the_limit_is_not_read(
    tmp_path: Path, proj: Path, git_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = make_files(proj, 3)
    files.append(write(proj / "big.txt", "x" * 2000))
    commit_all(proj, "big")
    monkeypatch.setattr(svc_mod, "GIT_BLOB_LIMIT", 1000)
    e = GitEnv(tmp_path, proj)

    async def go() -> None:
        cp = await e.svc.new_checkpoint(proj)
        change_all(e, files)
        ch = by_path(await e.svc.changes(cp))
        assert ch["big.txt"].pre_image.reason == ac.REASON_TOO_BIG
        assert ch["f00.txt"].pre_image.kind == "git_blob"

    run(go())


@pytest.mark.parametrize("fold", [True, False])
def test_a_folder_in_another_case_is_not_absent(
    tmp_path: Path, proj: Path, git_env: None, monkeypatch: pytest.MonkeyPatch, fold: bool
) -> None:
    monkeypatch.setattr(svc_mod, "case_insensitive_fs", lambda root: fold)
    init_repo(proj)
    write(proj / "Src" / "Lib" / "a.txt", "A\n")
    commit_all(proj, "first")
    e = GitEnv(tmp_path, proj)

    async def go() -> None:
        cp = await e.svc.new_checkpoint(proj)
        e.commands()
        write(proj / "Src" / "lib" / "new.txt", "N\n")
        e.svc.note_changed(proj, proj / "Src" / "lib" / "new.txt")
        (c,) = await e.svc.changes(cp)
        assert e.commands() == ["ls-tree"]
        if fold:  # Src/Lib is that folder: nothing says what was in it under this name
            assert not c.pre_image.known
        else:
            assert c.kind == "added" and c.pre_image.kind == "git_blob"

    run(go())


# ------------------------------------------------------------------ the byte cache


def test_the_cache_gives_only_what_was_recorded(
    tmp_path: Path, proj: Path, git_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = make_files(proj, 2)
    e = GitEnv(tmp_path, proj)

    async def go() -> None:
        cp = await e.svc.new_checkpoint(proj)
        change_all(e, files)
        extra = proj / "h.txt"
        assert await e.svc.record_pre_image(proj, extra, b"kept\n")
        write(extra, b"new\n")
        e.svc.note_changed(proj, extra)
        ch = by_path(await e.svc.changes(cp))
        git_one, kept = ch["f00.txt"], ch["h.txt"]
        assert await e.svc.pre_image_bytes(kept) == b"kept\n"
        digest = kept.pre_image.digest
        assert digest is not None
        e.history.store_for(extra).blob_path(digest).unlink()  # pruned

        async def gone(*_a: Any) -> bytes | None:
            return None

        show = e.svc._show_checked_out
        monkeypatch.setattr(e.svc, "_show_checked_out", gone)
        assert await e.svc.pre_image_bytes(kept) == b"kept\n"
        assert await e.svc.pre_image_bytes(git_one) == b"old 0\n"
        # a revert may use them too: found by the recorded SHA-256, they are the content
        for c, old in ((kept, b"kept\n"), (git_one, b"old 0\n")):
            plan = await e.svc.revert_plan(c, b"new\n")
            assert (plan.action, plan.data) == ("write", old)
        e.svc._bytes.clear()  # not read before: gone
        for c in (kept, git_one):
            plan = await e.svc.revert_plan(c, b"new\n")
            assert plan == ac.RevertPlan("none", reason=ac.REASON_GONE)
        monkeypatch.setattr(e.svc, "_show_checked_out", show)
        assert await e.svc.pre_image_bytes(git_one) == b"old 0\n"
        # the facts decide for the cache too: another commit, a size that is not the one
        for pre in (
            replace(git_one.pre_image, git_oid="2" * 40),
            replace(git_one.pre_image, size=3),
        ):
            assert await e.svc.pre_image_bytes(replace(git_one, pre_image=pre)) is None
        assert e.commands() and await e.svc.pre_image_bytes(git_one) is not None
        monkeypatch.setattr(svc_mod, "GIT_BLOB_LIMIT", 2)
        assert await e.svc.pre_image_bytes(git_one) is None

    run(go())


def test_prefetch_reads_what_fits(tmp_path: Path, proj: Path, git_env: None) -> None:
    files = make_files(proj, 6)
    e = GitEnv(tmp_path, proj)
    e.svc._bytes = blobs.ByteCache(3 * blobs.ByteCache.cost(6))  # three files

    async def go() -> None:
        cp = await e.svc.new_checkpoint(proj)
        change_all(e, files)
        cs = await e.svc.changes(cp)
        e.svc._bytes.clear()
        e.commands()
        await e.svc.prefetch(cs.changes)
        assert len(e.svc._bytes) == 3 and e.commands() == ["cat-file batch"]
        for c in cs.changes[:3]:
            assert await e.svc.pre_image_bytes(c) is not None
        assert e.commands() == []
        await e.svc.prefetch(cs.changes)  # nothing pushed out to read it again
        assert e.commands() == []

    run(go())


def test_prefetch_of_a_range_and_of_history(tmp_path: Path, proj: Path, git_env: None) -> None:
    files = make_files(proj, 4)
    e = GitEnv(tmp_path, proj)

    async def go() -> None:
        cp1 = await e.svc.new_checkpoint(proj)
        change_all(e, files)
        await e.svc.changes(cp1)
        cp2 = await e.svc.new_checkpoint(proj)
        cs = await e.svc.changes(cp1, until=cp2)
        assert {c.target.where for c in cs if c.target is not None} == {"history"}
        e.svc._bytes.clear()
        await e.svc.prefetch(cs.changes)
        e.commands()
        calls: list[str] = []

        async def read(sid: str) -> bytes | None:
            calls.append(sid)
            return None

        e.history.read = read  # type: ignore[method-assign]
        for i, c in enumerate(cs):
            assert await e.svc.pre_image_bytes(c) == f"old {i}\n".encode()
            assert await e.svc.target_bytes(c) == b"new\n"
        assert e.commands() == [] and calls == []

    run(go())


def test_prefetch_never_raises(
    tmp_path: Path, proj: Path, git_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = make_files(proj, 3)
    e = GitEnv(tmp_path, proj)

    async def go() -> None:
        cp = await e.svc.new_checkpoint(proj)
        change_all(e, files)
        cs = await e.svc.changes(cp)
        e.svc._bytes.clear()
        other = replace(cs.changes[0], checkpoint_id="cp-1-000000000000")
        await e.svc.prefetch([other])
        assert len(e.svc._bytes) == 0
        wrong = replace(cs.changes[0].pre_image, digest="0" * 64)
        await e.svc.prefetch([replace(cs.changes[0], pre_image=wrong), cs.changes[1]])
        assert len(e.svc._bytes) == 1  # never bytes that are not the ones recorded

        async def broken(*_a: Any, **_kw: Any) -> Any:
            raise RuntimeError("boom")

        monkeypatch.setattr(e.svc, "_read_blobs", broken)
        await e.svc.prefetch(cs.changes)

    run(go())


def test_byte_cache_is_bounded() -> None:
    cost = blobs.ByteCache.cost
    c = blobs.ByteCache(2 * cost(10))
    c.put("a", bytes(10))
    c.put("b", bytes(10))
    assert c.get("a") is not None  # used: "b" is the oldest now
    c.put("c", bytes(10))
    assert "a" in c and "c" in c and "b" not in c
    c.put("a", bytes(10))
    c.put("big", bytes(cost(30)))
    assert "big" not in c and len(c) == 2
    c.clear()
    assert len(c) == 0 and c.get("a") is None


def test_tree_cache_is_bounded() -> None:
    def tree(n: int) -> blobs.CommitTree:
        return blobs.CommitTree(b"100644 blob " + b"a" * 40 + b"      12\tf" + b"x" * n + b"\0")

    t = blobs.TreeCache(kept=2, max_bytes=1000, entries=2)
    for i in "abc":
        t.add_tree(("r", i), tree(10))
    assert t.tree(("r", "a")) is None and t.tree(("r", "b")) is not None
    t.add_tree(("r", "big"), tree(5000))  # alone over the bound: still the one in use
    assert t.tree(("r", "big")) is not None and t.tree(("r", "b")) is None
    entry = tree(1).entry("fx")
    assert entry is not None and (entry.type, entry.size, entry.is_file) == ("blob", 12, True)
    for n in "xyz":
        t.add_entry(("r", "a"), n, entry)
    assert t.entry(("r", "a"), "x") is None and t.entry(("r", "a"), "z") == entry


# ------------------------------------------------------------------ listing some files


def test_a_listing_of_some_files_looks_at_those_only(
    tmp_path: Path, proj: Path, git_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = make_files(proj, 5)
    e = GitEnv(tmp_path, proj, max_files=5)
    hashed: list[str] = []
    real = svc_mod.digest_file

    def digest(path: str) -> str | None:
        hashed.append(Path(path).name)
        return real(path)

    monkeypatch.setattr(svc_mod, "digest_file", digest)

    async def go() -> None:
        cp = await e.svc.new_checkpoint(proj)
        e.commands()
        change_all(e, files)
        cs = await e.svc.changes(cp, paths=[files[1], str(files[3])])
        assert [Path(c.path).name for c in cs] == ["f01.txt", "f03.txt"]
        assert sorted(hashed) == ["f01.txt", "f03.txt"] and not cs.truncated
        hashed.clear()
        (c,) = await e.svc.changes(cp, current={files[2]: b"shown\n"}, paths={files[2]})
        assert c.current_digest == svc_mod._sha(b"shown\n") and hashed == []
        assert e.commands() == ["ls-tree", "cat-file batch", "cat-file"]
        assert len(await e.svc.changes(cp, paths=[])) == 0
        assert len(await e.svc.changes(cp, paths=[proj / "other.txt"])) == 0
        e.svc.note_changed(proj, proj / "one-too-many.txt")
        assert (await e.svc.changes(cp, paths=[files[0]])).truncated
        assert len(await e.svc.changes(cp)) == 5

    run(go())


# ------------------------------------------------------------------ files in parallel


def test_files_are_hashed_several_at_a_time_in_order(
    tmp_path: Path, proj: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = Env(tmp_path, proj)
    files = [proj / f"f{i:02}.txt" for i in range(8)]
    meet = threading.Barrier(4)
    real = svc_mod.digest_file

    def digest(path: str) -> str | None:
        meet.wait(20)  # breaks (an exception) unless four are hashed at a time
        return real(path)

    monkeypatch.setattr(svc_mod, "digest_file", digest)

    async def go() -> None:
        cp = await e.svc.new_checkpoint(proj)
        for i, f in enumerate(files):
            await e.svc.record_pre_image(proj, f, b"old\n")
            f.write_bytes(f"{i}\n".encode())
        e.svc.note_changed(proj, *reversed(files))
        cs = await e.svc.changes(cp)
        assert [c.path for c in cs] == [str(f) for f in files]
        assert [c.current_digest for c in cs] == [
            svc_mod._sha(f"{i}\n".encode()) for i in range(len(files))
        ]

    run(go())


def test_a_checkpoint_reads_files_at_the_same_time_within_its_bounds(
    tmp_path: Path, proj: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = Env(tmp_path, proj)
    names = [f"f{i:02}.txt" for i in range(40)]
    reading = [0]
    most = [0]
    count = threading.Lock()
    real = svc_mod._read_capped

    def read(path: str, *args: Any) -> Any:
        with count:
            reading[0] += 1
            most[0] = max(most[0], reading[0])
        try:
            if path.endswith(("f01.txt", "f02.txt")):  # later ones are done before these
                threading.Event().wait(0.2)
            return real(path, *args)
        finally:
            with count:
                reading[0] -= 1

    monkeypatch.setattr(svc_mod, "_read_capped", read)

    async def go() -> None:
        svc: AgentChanges = e.svc
        await svc.new_checkpoint(proj)
        for n in names:
            (proj / n).write_bytes(n.encode() * 10)  # 70 bytes
        noted = [proj / n for n in names[:10]]
        svc.note_changed(proj, *noted)
        cp = await svc.new_checkpoint(proj)
        data = svc._data_of(cp.id)
        assert data is not None
        assert [Path(r.path).name for r in data.files.values()] == names[:10]
        for n, r in zip(names, data.files.values(), strict=False):
            assert r.pre is not None and r.pre.digest == svc_mod._sha(n.encode() * 10)
        assert 1 < most[0] <= svc_mod.IO_THREADS
        # the byte bound: files are kept in the order of the plan until it is reached
        monkeypatch.setattr(svc_mod, "CAPTURE_MAX_BYTES", 200)
        cp = await svc.new_checkpoint(proj)
        data = svc._data_of(cp.id)
        assert data is not None
        assert [Path(r.path).name for r in data.files.values()] == names[:3]
        assert svc._pending == {}

    run(go())


# ------------------------------------------------------------------ a checkpoint's git calls


def test_the_status_runs_while_the_repository_is_found_again(
    tmp_path: Path, proj: Path, git_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_files(proj, 2)
    e = GitEnv(tmp_path, proj, find_repos=no_repos)
    asked = asyncio.Event()
    real_repo, real_status = AgentChanges._repo, AgentChanges._status

    async def repo(self: AgentChanges, chain: Any, *, refresh: bool = False) -> Any:
        got = await real_repo(self, chain, refresh=refresh)
        if chain.items:  # the second checkpoint: not before its status was asked for
            await asyncio.wait_for(asked.wait(), 20)
        return got

    async def status(self: AgentChanges, r: Any) -> Any:
        asked.set()
        return await real_status(self, r)

    async def go() -> None:
        cp = await e.svc.new_checkpoint(proj)
        asked.clear()
        e.commands()
        monkeypatch.setattr(AgentChanges, "_repo", repo)
        monkeypatch.setattr(AgentChanges, "_status", status)
        cp2 = await e.svc.new_checkpoint(proj)
        assert sorted(e.commands()) == ["rev-parse", "status"]
        for c in (cp, cp2):
            data = e.svc._data_of(c.id)
            assert data is not None and data.git is not None and data.git.complete

    with finished(e):
        run(go())


def test_a_repository_made_meanwhile_gives_the_facts(
    tmp_path: Path, proj: Path, git_env: None
) -> None:
    init_repo(proj.parent)  # the project is a folder of it
    write(proj / "a.txt", "A\n")
    sh(proj.parent, "add", "proj/a.txt")
    sh(proj.parent, "commit", "-q", "-m", "outer")
    e = GitEnv(tmp_path, proj, find_repos=no_repos)

    async def root_of(cp: ac.Checkpoint) -> str:
        data = e.svc._data_of(cp.id)
        assert data is not None and data.git is not None
        return data.git.repo_root

    async def go() -> None:
        assert await root_of(await e.svc.new_checkpoint(proj)) == str(proj.parent)
        init_repo(proj)
        commit_all(proj, "its own now")
        assert await root_of(await e.svc.new_checkpoint(proj)) == str(proj)

    with finished(e):
        run(go())


def test_untracked_folders_are_listed_together(
    tmp_path: Path, proj: Path, git_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_files(proj, 1)
    folders = [f"new {i}" for i in range(6)] + ["żółć", "a*b" if os.name != "nt" else "a[b]"]
    for f in folders:
        write(proj / f / "deep" / "x.txt", f"{f}\n")
    e = GitEnv(tmp_path, proj, find_repos=no_repos)

    async def captured() -> set[str]:
        cp = await e.svc.new_checkpoint(proj)
        data = e.svc._data_of(cp.id)
        assert data is not None
        return {Path(r.path).parent.parent.name for r in data.files.values()}

    async def go() -> None:
        assert await captured() == set(folders)
        assert e.commands() == ["rev-parse", "status", "ls-files"]
        monkeypatch.setattr(svc_mod, "FOLDER_ARGS_CHARS", 15)  # a command line has a limit
        assert await captured() == set(folders)
        assert 1 < e.commands().count("ls-files") < len(folders)

    run(go())
