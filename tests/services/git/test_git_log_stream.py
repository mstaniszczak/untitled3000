"""The history API of GitRepo against real repositories: ``log_stream`` (portions, filters,
cancellation, errors), ``refs``, ``resolve_commit``, ``commit_files``, ``fingerprint``."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from git_helpers import commit_all, make_history, run, sh, write

from untitled3000.services import process
from untitled3000.services.git import (
    GitError,
    GitRepo,
    GitRunner,
    LogFilters,
    LogRow,
    RefLabel,
)


def open_repo(path: Path, runner: GitRunner | None = None) -> GitRepo:
    return GitRepo(runner or GitRunner(), path, path / ".git", path / ".git")


async def collect(it: AsyncIterator[list[LogRow]]) -> list[list[LogRow]]:
    out: list[list[LogRow]] = []
    async with contextlib.aclosing(it) as portions:  # type: ignore[type-var]
        async for p in portions:
            out.append(p)
    return out


def many_commits(root: Path, n: int, subject: str = "commit number") -> None:
    """``n`` commits on main in one ``fast-import`` run."""
    lines: list[str] = []
    for i in range(n):
        msg = f"{subject} {i} " + "x" * 150
        lines += [
            "commit refs/heads/main",
            f"committer T <t@example.com> {1_700_000_000 + i} +0000",
            f"data {len(msg)}",
            msg,
            "",
        ]
    sh(root, "fast-import", "--quiet", input="\n".join(lines).encode())


# ---------------------------------------------------------------- the stream


def test_log_stream_portions_and_limit(make_repo) -> None:  # type: ignore[no-untyped-def]
    root = make_repo("big")
    many_commits(root, 25)
    repo = open_repo(root)
    portions = run(collect(repo.log_stream(portion=10)))
    assert [len(p) for p in portions] == [10, 10, 5]
    rows = [r for p in portions for r in p]
    assert rows[0].subject.startswith("commit number 24") and len(rows) == 25
    assert rows[0].parents == (rows[1].oid,) and rows[-1].parents == ()
    assert rows[0].author == "T" and rows[0].committer_time == 1_700_000_024
    limited = run(collect(repo.log_stream(limit=7, portion=100)))
    assert [len(p) for p in limited] == [7]
    assert run(collect(repo.log_stream(order="date", portion=1000)))[0][0].oid == rows[0].oid


def test_log_stream_refs_and_decorations(make_repo) -> None:  # type: ignore[no-untyped-def]
    root = make_repo("refs")
    oids = make_history(
        root,
        [("a", [], []), ("b", ["a"], ["main"]), ("c", ["a"], ["side"]), ("d", ["c"], [])],
    )
    sh(root, "symbolic-ref", "HEAD", "refs/heads/main")
    sh(root, "tag", "v1", oids["a"])
    sh(root, "update-ref", "refs/remotes/origin/main", oids["b"])
    repo = open_repo(root)
    rows = {r.subject: r for p in run(collect(repo.log_stream())) for r in p}
    assert set(rows) == {"a", "b", "c"}  # d is not on a branch: --all does not reach it
    assert rows["b"].refs == (RefLabel("branch", "main", True), RefLabel("remote", "origin/main"))
    assert rows["a"].refs == (RefLabel("tag", "v1"),)
    only = [r.subject for p in run(collect(repo.log_stream(["side"]))) for r in p]
    assert only == ["c", "a"]
    both = {r.subject for p in run(collect(repo.log_stream(["side", "main"]))) for r in p}
    assert both == {"a", "b", "c"}
    sh(root, "checkout", "-q", "--detach", oids["a"])
    detached = {r.subject: r for p in run(collect(repo.log_stream())) for r in p}
    assert RefLabel("head", "HEAD", True) in detached["a"].refs


def test_log_stream_text_author_and_dates(make_repo) -> None:  # type: ignore[no-untyped-def]
    root = make_repo("filters")
    for i, (subject, author) in enumerate(
        [("Fix the bug 1", "Ann"), ("Add feature", "Bob"), ("fix a.b regex", "Ann")]
    ):
        write(root / "f.txt", f"{i}\n")
        sh(root, "add", "-A")
        sh(
            root,
            "commit",
            "-q",
            f"--author={author} <{author.lower()}@example.com>",
            "-m",
            subject,
        )
    repo = open_repo(root)

    def subjects(**kw: object) -> list[str]:
        f = LogFilters(**kw)  # type: ignore[arg-type]
        return [r.subject for p in run(collect(repo.log_stream(filters=f))) for r in p]

    assert subjects(text="fix") == ["fix a.b regex", "Fix the bug 1"]  # ignores case
    assert subjects(text="fix", match_case=True) == ["fix a.b regex"]
    assert subjects(text="a.b") == ["fix a.b regex"]  # fixed string: the dot is a dot
    assert subjects(text="fix.*bug", regex=True) == ["Fix the bug 1"]
    assert subjects(author="bob") == ["Add feature"]
    assert subjects(text="-fix") == []  # an option-like text is only a search text
    assert len(subjects(since="2000-01-01")) == 3  # --since / --until read the commit date
    assert subjects(until="2000-01-01") == []
    assert subjects(since="2000-01-01", until="2000-01-02") == []
    assert subjects(refs=("main",), paths=("f.txt",)) == [
        "fix a.b regex",
        "Add feature",
        "Fix the bug 1",
    ]


def test_log_stream_path_with_follow(make_repo) -> None:  # type: ignore[no-untyped-def]
    root = make_repo("follow")
    text = "".join(f"line {i}\n" for i in range(30))
    write(root / "old.txt", text)
    commit_all(root, "add old")
    sh(root, "mv", "old.txt", "new.txt")
    commit_all(root, "rename")
    write(root / "new.txt", text + "more\n")
    commit_all(root, "edit new")
    repo = open_repo(root)

    def subjects(follow: bool) -> list[str]:
        f = LogFilters(paths=("new.txt",), follow=follow)
        return [r.subject for p in run(collect(repo.log_stream(filters=f))) for r in p]

    assert subjects(False) == ["edit new", "rename"]
    assert subjects(True) == ["edit new", "rename", "add old"]
    folder = LogFilters(paths=(str(root / "new.txt"),))  # absolute paths are made relative
    assert len(run(collect(repo.log_stream(filters=folder)))[0]) == 2


def test_log_stream_empty_and_errors(make_repo) -> None:  # type: ignore[no-untyped-def]
    root = make_repo("empty")
    repo = open_repo(root)
    assert run(collect(repo.log_stream())) == []  # --all in an empty repository
    assert run(collect(repo.log_stream(["HEAD"]))) == []  # unborn branch
    with pytest.raises(GitError):
        run(collect(repo.log_stream(["no-such-ref"])))
    with pytest.raises(GitError):
        run(collect(repo.log_stream(["--output=x"])))  # a ref name, never an option


def test_closing_the_iterator_kills_git(make_repo, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    root = make_repo("cancel")
    many_commits(root, 6000)  # a few MB of output: git blocks on a full pipe
    runner = GitRunner()
    repo = open_repo(root, runner)
    procs: list[process.Process] = []
    original = process.running

    @contextlib.asynccontextmanager
    async def spy(*args, **kwargs):  # type: ignore[no-untyped-def]
        async with original(*args, **kwargs) as proc:
            procs.append(proc)
            yield proc

    monkeypatch.setattr(process, "running", spy)

    async def go() -> None:
        it = repo.log_stream(portion=500)
        first = await anext(it)
        assert len(first) == 500
        (proc,) = procs
        assert proc.returncode is None  # still running: the output is far from read
        await it.aclose()
        assert proc.returncode is not None  # no zombie

    run(go())
    assert runner.log.entries()[-1].state == "cancelled"


def test_cancelling_the_consumer_kills_git(make_repo, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    root = make_repo("cancel2")
    many_commits(root, 6000)
    repo = open_repo(root)
    procs: list[process.Process] = []
    original = process.running

    @contextlib.asynccontextmanager
    async def spy(*args, **kwargs):  # type: ignore[no-untyped-def]
        async with original(*args, **kwargs) as proc:
            procs.append(proc)
            yield proc

    monkeypatch.setattr(process, "running", spy)

    async def go() -> None:
        started = asyncio.Event()

        async def consume() -> None:
            async with contextlib.aclosing(repo.log_stream(portion=100)) as it:
                async for _ in it:
                    started.set()
                    await asyncio.sleep(30)  # a slow consumer

        task = asyncio.ensure_future(consume())
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert procs[0].returncode is not None

    run(go())


# ---------------------------------------------------------------- refs, hashes, files


def test_resolve_commit(repo: GitRepo) -> None:
    head = sh(repo.root, "rev-parse", "HEAD").decode().strip()
    assert run(repo.resolve_commit(head[:7])) == head
    assert run(repo.resolve_commit(head.upper())) in (head, None)
    assert run(repo.resolve_commit("HEAD")) == head
    assert run(repo.resolve_commit("deadbeefdead")) is None
    assert run(repo.resolve_commit("-h")) is None
    assert run(repo.resolve_commit("")) is None
    blob = sh(repo.root, "rev-parse", "HEAD:a.txt").decode().strip()
    assert run(repo.resolve_commit(blob)) is None  # not a commit


def test_refs_snapshot(repo: GitRepo) -> None:
    root = repo.root
    head = sh(root, "rev-parse", "HEAD").decode().strip()
    first = sh(root, "rev-parse", "HEAD~1").decode().strip()
    sh(root, "branch", "feature/x", first)
    sh(root, "tag", "light", first)
    sh(root, "tag", "-a", "annotated", "-m", "release", head)
    sh(root, "update-ref", "refs/remotes/origin/main", head)
    sh(root, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
    sh(root, "config", "remote.origin.url", ".")
    sh(root, "config", "remote.origin.fetch", "+refs/heads/*:refs/remotes/origin/*")
    sh(root, "config", "branch.main.remote", "origin")
    sh(root, "config", "branch.main.merge", "refs/heads/main")
    snap = run(repo.refs())
    by = {r.full: r for r in snap.refs}
    assert snap.head_oid == head and snap.head_branch == "main" and not snap.detached
    assert by["refs/heads/main"].current and by["refs/heads/main"].upstream == "origin/main"
    assert by["refs/heads/feature/x"].oid == first and not by["refs/heads/feature/x"].current
    assert by["refs/tags/light"].oid == first and not by["refs/tags/light"].annotated
    assert by["refs/tags/annotated"].oid == head and by["refs/tags/annotated"].annotated
    assert by["refs/remotes/origin/main"].kind == "remote"
    assert by["refs/remotes/origin/HEAD"].symref == "origin/main"
    sh(root, "checkout", "-q", "--detach", first)
    snap = run(repo.refs())
    assert snap.detached and snap.head_branch is None and snap.head_oid == first
    assert not any(r.current for r in snap.refs)


def test_refs_of_an_empty_repository(make_repo) -> None:  # type: ignore[no-untyped-def]
    snap = run(open_repo(make_repo("noref")).refs())
    assert snap.refs == () and snap.head_oid is None and not snap.detached


def test_commit_files(make_repo) -> None:  # type: ignore[no-untyped-def]
    root = make_repo("files")
    text = "".join(f"line {i}\n" for i in range(40))
    write(root / "a.txt", text)
    write(root / "dir" / "zażółć.txt", "x\n")
    root_oid = commit_all(root, "root")
    sh(root, "mv", "a.txt", "renamed.txt")
    write(root / "dir" / "zażółć.txt", "y\n")
    write(root / "new.txt", "n\n")
    second = commit_all(root, "second")
    repo = open_repo(root)
    got = {(c.status, c.path, c.old_path) for c in run(repo.commit_files(root_oid))}
    assert got == {("A", "a.txt", None), ("A", "dir/zażółć.txt", None)}  # a root commit
    files = {c.path: c for c in run(repo.commit_files(second))}
    assert files["renamed.txt"].status == "R" and files["renamed.txt"].old_path == "a.txt"
    assert files["renamed.txt"].score == 100
    assert files["dir/zażółć.txt"].status == "M" and files["new.txt"].status == "A"
    with pytest.raises(GitError):
        run(repo.commit_files("-bad"))


def test_commit_files_of_a_merge_uses_the_first_parent(make_repo) -> None:  # type: ignore[no-untyped-def]
    root = make_repo("mergefiles")
    write(root / "base.txt", "b\n")
    commit_all(root, "base")
    sh(root, "checkout", "-q", "-b", "side")
    write(root / "side.txt", "s\n")
    commit_all(root, "side work")
    sh(root, "checkout", "-q", "main")
    write(root / "main.txt", "m\n")
    commit_all(root, "main work")
    sh(root, "merge", "-q", "--no-ff", "-m", "merge side", "side")
    merge = sh(root, "rev-parse", "HEAD").decode().strip()
    files = {c.path: c.status for c in run(open_repo(root).commit_files(merge))}
    assert files == {"side.txt": "A"}  # what the merge brought in, against the first parent


# ---------------------------------------------------------------- fingerprint


def test_fingerprint_sees_tags_and_remote_updates(repo: GitRepo) -> None:
    root = repo.root
    head = sh(root, "rev-parse", "HEAD").decode().strip()
    first = sh(root, "rev-parse", "HEAD~1").decode().strip()
    fp0 = repo.fingerprint()
    assert repo.fingerprint() == fp0  # stable while nothing happens

    sh(root, "tag", "v1", head)
    fp1 = repo.fingerprint()
    assert fp1 != fp0  # a new tag

    sh(root, "update-ref", "refs/remotes/origin/main", first)
    fp2 = repo.fingerprint()
    assert fp2 != fp1  # a new remote-tracking branch (a new folder)

    sh(root, "update-ref", "refs/remotes/origin/main", head)  # a fetch moves an existing ref
    fp3 = repo.fingerprint()
    assert fp3 != fp2

    sh(root, "update-ref", "refs/remotes/origin/feature/x", head)  # nested folder, new
    fp4 = repo.fingerprint()
    assert fp4 != fp3
    sh(root, "update-ref", "refs/remotes/origin/feature/x", first)  # nested file replaced
    assert repo.fingerprint() != fp4

    before = repo.fingerprint()
    sh(root, "pack-refs", "--all")
    assert repo.fingerprint() != before


def test_a_slow_consumer_loses_nothing(make_repo) -> None:  # type: ignore[no-untyped-def]
    root = make_repo("slow")
    many_commits(root, 600)  # ~150 KB: more than the pipe and the reader buffer hold
    runner = GitRunner()
    repo = open_repo(root, runner)

    async def go() -> int:
        n = 0
        async with contextlib.aclosing(repo.log_stream(portion=50)) as it:
            first = await anext(it)
            n += len(first)
            await asyncio.sleep(1.3)  # git is blocked on the full pipe meanwhile
            async for p in it:
                n += len(p)
        return n

    assert run(go()) == 600
    assert runner.log.entries()[-1].state == "ok"


def test_an_exception_thrown_into_the_stream_fails_the_record(make_repo) -> None:  # type: ignore[no-untyped-def]
    from untitled3000.services.cli import CliRunner, Launch
    from untitled3000.services.git.commandlog import CommandLog

    root = make_repo("thrown")
    many_commits(root, 600)
    log = CommandLog()
    launch = Launch((GitRunner().executable(), "log", "--format=%H"), str(root), None, str(root))

    async def go() -> None:
        it = CliRunner(log).stream(launch)
        await anext(it)
        with pytest.raises(RuntimeError):
            await it.athrow(RuntimeError("boom"))

    run(go())
    rec = log.entries()[-1]
    assert rec.state == "failed" and "boom" in rec.stderr_tail


def test_invalid_dates_are_refused() -> None:
    for ok in ("2026-01-31", "2026-01-31 10:30", "2026-01-31T10:30:00+01:00", "2 weeks ago",
               "1 year 2 months ago", "yesterday", "1700000000", "last week", ""):  # fmt: skip
        LogFilters(since=ok, until=ok)
    for bad in ("banana", "2026-13", "weeks ago", "--since=x"):
        with pytest.raises(ValueError, match="Cannot read the date"):
            LogFilters(since=bad)
        with pytest.raises(ValueError, match="Cannot read the date"):
            LogFilters(until=bad)


def test_fingerprint_sees_the_reftable_backend(tmp_path: Path) -> None:
    root = tmp_path / "rt"
    root.mkdir()
    try:
        sh(root, "init", "-q", "--ref-format=reftable", "-b", "main")
    except AssertionError:
        pytest.skip("this git has no reftable backend")
    sh(root, "config", "user.name", "T")
    sh(root, "config", "user.email", "t@example.com")
    write(root / "a.txt", "1\n")
    commit_all(root, "one")
    repo = open_repo(root)
    fp = repo.fingerprint()
    sh(root, "tag", "v1")
    assert repo.fingerprint() != fp
    fp = repo.fingerprint()
    write(root / "a.txt", "2\n")
    commit_all(root, "two")
    assert repo.fingerprint() != fp
