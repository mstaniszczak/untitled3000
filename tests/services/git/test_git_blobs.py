"""Reading many blobs with one git process (``GitRepo.read_blobs``), the bounded output of a
command, and the shared configuration listing of an untrusted folder."""

from __future__ import annotations

import asyncio
import os
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from git_helpers import commit_all, init_repo, run, sh, write

from untitled3000.services.git import CommandRecord, GitRepo, GitRunner
from untitled3000.services.git.parsers import blob_batch_input, parse_blob_batch

NONCE = "u3k0123456789abcdef"
A, B, C = "a" * 40, "b" * 40, "c" * 40


def open_repo(path: Path, runner: GitRunner | None = None) -> GitRepo:
    return GitRepo(runner or GitRunner(), path, path / ".git", path / ".git")


def blobs_of(repo: Path, names: Sequence[str]) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for name in names:
        out.append((sh(repo, "rev-parse", f"HEAD:{name}").decode().strip(), name))
    return out


def single(repo: Path, name: str) -> bytes:
    return sh(repo, "cat-file", "--filters", f"HEAD:{name}")


# ------------------------------------------------------------------ framing


def _answer(*records: tuple[str, str, bytes], end: bool = True) -> bytes:
    out = b"".join(f"{NONCE} {oid} {path}\n".encode() + data + b"\n" for oid, path, data in records)
    return out + (f"{NONCE} missing\n".encode() if end else b"")


def test_batch_input_ends_with_the_nonce() -> None:
    got = blob_batch_input([(A, "a b.txt"), (B, "zażółć")], NONCE)
    assert got == f"{A} a b.txt\n{B} zażółć\n{NONCE}\n".encode()


def test_batch_answer_is_split_at_the_nonce() -> None:
    asked = [(A, "a"), (B, "b"), (C, "c")]
    tricky = f"x\n{B} blob 12\nu3k missing\n{C} missing".encode()
    data = _answer((A, "a", b""), (B, "b", tricky), (C, "c", b"end\n"))
    assert parse_blob_batch(data, asked, NONCE) == {0: b"", 1: tricky, 2: b"end\n"}


def test_a_content_counts_only_when_the_next_record_follows() -> None:
    asked = [(A, "a"), (B, "b"), (C, "c")]
    # git died in b (a filter), with or without part of it written
    died = _answer((A, "a", b"1"), (B, "b", b"par"), end=False)
    assert parse_blob_batch(died, asked, NONCE) == {0: b"1"}
    assert parse_blob_batch(died[:-1], asked, NONCE) == {0: b"1"}
    # the last one: the end must be there too
    whole = _answer((A, "a", b"1"), (B, "b", b"2"), (C, "c", b"3"), end=False)
    assert parse_blob_batch(whole, asked, NONCE) == {0: b"1", 1: b"2"}
    # "missing" comes without a record: it would end up in the content before it
    no_b = _answer((A, "a", b"1"), end=False) + f"{B} missing\n".encode() + _answer((C, "c", b"3"))
    assert parse_blob_batch(no_b, asked, NONCE) == {2: b"3"}
    assert parse_blob_batch(b"", asked, NONCE) == {}
    assert parse_blob_batch(b"fatal: nonsense\n", asked, NONCE) == {}


# ------------------------------------------------------------------ the same as one by one


CONTENTS: dict[str, bytes] = {
    "lf.txt": b"one\ntwo\n",
    "run.bat": b"one\ntwo\n",  # the same blob, other conversions
    "empty.txt": b"",
    "no newline.txt": b"one\ntwo",
    "newlines.txt": b"\n\n\n",
    "bin.dat": bytes(range(256)) * 3,
    "header.txt": f"{A} blob 3\nabc\n{A} missing\nu3k missing\n".encode(),
    "dir with space/zażółć gęślą.txt": "jaźń\n".encode(),
    "trailing.txt": b"x" * 70_000 + b"\n",
}
if os.name != "nt":
    CONTENTS["trailing space "] = b"s\n"
    CONTENTS["tab\tinside"] = b"t\n"


@pytest.mark.parametrize("autocrlf", ["false", "true"])
def test_a_batch_gives_what_single_reads_give(tmp_path: Path, autocrlf: str) -> None:
    repo = init_repo(tmp_path / "r")
    write(repo / ".gitattributes", "*.bat text eol=crlf\n*.dat -text\n")
    for name, data in CONTENTS.items():
        write(repo / name, data)
    commit_all(repo, "first")
    sh(repo, "config", "core.autocrlf", autocrlf)
    asked = blobs_of(repo, list(CONTENTS))
    runner = GitRunner()
    got = run(open_repo(repo, runner).read_blobs(asked))
    assert got == {i: single(repo, name) for i, name in enumerate(CONTENTS)}
    assert got[1] == b"one\r\ntwo\r\n"
    assert got[0] == (b"one\r\ntwo\r\n" if autocrlf == "true" else b"one\ntwo\n")
    assert len(runner.log.entries()) == 1


def test_settings_for_one_read(tmp_path: Path) -> None:
    repo = init_repo(tmp_path / "r")
    write(repo / "a.txt", b"one\n")
    commit_all(repo, "first")
    sh(repo, "config", "core.autocrlf", "true")
    asked = blobs_of(repo, ["a.txt"])
    r = open_repo(repo)
    assert run(r.read_blobs(asked)) == {0: b"one\r\n"}
    config = {"core.autocrlf": "false", "core.eol": "lf"}
    assert run(r.read_blobs(asked, config=config)) == {0: b"one\n"}


def test_a_missing_object_leaves_the_others(tmp_path: Path) -> None:
    repo = init_repo(tmp_path / "r")
    for n in "abc":
        write(repo / n, f"{n}\n")
    commit_all(repo, "first")
    a, b, c = blobs_of(repo, ["a", "b", "c"])
    got = run(open_repo(repo).read_blobs([a, ("0" * 40, "gone"), b, c]))
    # what came right before the missing one cannot be told from its answer: not answered
    assert got == {2: b"b\n", 3: b"c\n"}


def test_a_failing_required_filter_ends_the_batch(tmp_path: Path) -> None:
    repo = init_repo(tmp_path / "r")
    for n in ("a.txt", "b.dat", "c.txt"):
        write(repo / n, f"{n}\n")
    write(repo / ".gitattributes", "*.dat filter=broken\n")
    commit_all(repo, "first")
    sh(repo, "config", "filter.broken.smudge", "exit 1")
    sh(repo, "config", "filter.broken.required", "true")
    asked = blobs_of(repo, ["a.txt", "b.dat", "c.txt"])
    assert run(open_repo(repo).read_blobs(asked)) == {0: b"a.txt\n"}


def test_filters_of_an_untrusted_repository_never_run_in_a_batch(
    repo_path: Path, tmp_path: Path
) -> None:
    marker = tmp_path / "marker"
    write(repo_path / ".gitattributes", "a.txt filter=x\n")
    commit_all(repo_path, "attributes")
    sh(repo_path, "config", "filter.x.smudge", f"touch '{marker.as_posix()}'; cat")
    sh(repo_path, "config", "filter.x.process", f"touch '{marker.as_posix()}'; exit 1")
    sh(repo_path, "config", "filter.x.required", "true")
    asked = blobs_of(repo_path, ["a.txt", "crlf.txt"])
    raw = sh(repo_path, "cat-file", "blob", "HEAD:a.txt")
    got = run(open_repo(repo_path, GitRunner(trust=lambda _p: None)).read_blobs(asked))
    assert got == {0: raw, 1: b"one\r\ntwo\r\nthree\r\n"}
    assert not marker.exists()
    run(open_repo(repo_path, GitRunner(trust=lambda p: p)).read_blobs(asked))
    assert marker.exists()  # the vector is real


# ------------------------------------------------------------------ bounded output


def test_output_over_the_bound_is_cut(tmp_path: Path) -> None:
    repo = init_repo(tmp_path / "r")
    write(repo / "small.txt", b"s\n")
    write(repo / "big.bin", os.urandom(3_000_000))
    commit_all(repo, "first")
    asked = blobs_of(repo, ["small.txt", "big.bin"])
    runner = GitRunner()
    r = open_repo(repo, runner)

    async def go() -> None:
        out = await runner.run(["cat-file", "blob", asked[1][0]], cwd=repo, max_output=1000)
        assert out.cut and len(out.stdout) == 1000
        whole = await runner.run(["cat-file", "blob", asked[0][0]], cwd=repo, max_output=1000)
        assert not whole.cut and whole.stdout == b"s\n"
        assert await r.read_blobs(asked, max_output=100_000) == {0: b"s\n"}
        with pytest.raises(Exception, match="valid object name"):  # errors as ever
            await runner.run(["cat-file", "blob", "nope"], cwd=repo, max_output=1000)

    run(go())
    assert all(e.state != "running" for e in runner.log.entries())


# ------------------------------------------------------------------ one configuration listing


def _listings(runner: GitRunner) -> list[CommandRecord]:
    return [e for e in runner.log.entries() if "--show-scope" in e.argv]


def test_commands_at_the_same_time_share_one_configuration_listing(repo_path: Path) -> None:
    runner = GitRunner(trust=lambda _p: None)

    async def go() -> None:
        await asyncio.gather(*(runner.run(["status"], cwd=repo_path) for _ in range(5)))

    run(go())
    assert len(_listings(runner)) == 1


def test_a_cancelled_caller_does_not_take_the_listing_from_the_others(repo_path: Path) -> None:
    runner = GitRunner(trust=lambda _p: None)

    async def until_listing() -> None:
        while not _listings(runner):
            await asyncio.sleep(0)

    async def go() -> None:
        first = asyncio.create_task(runner.run(["status"], cwd=repo_path))
        second = asyncio.create_task(runner.run(["status"], cwd=repo_path))
        await until_listing()
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        assert (await second).returncode == 0
        assert len(_listings(runner)) == 1
        # the last one cancelled stops it
        runner.forget_trust()
        runner.log.clear()
        third = asyncio.create_task(runner.run(["status"], cwd=repo_path))
        await until_listing()
        third.cancel()
        with pytest.raises(asyncio.CancelledError):
            await third
        assert [e.state for e in runner.log.entries()] == ["cancelled"]
        assert (await runner.run(["status"], cwd=repo_path)).returncode == 0

    run(go())


def test_a_listing_made_before_the_trust_changed_is_not_kept(
    repo_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = GitRunner(trust=lambda _p: None)
    real = runner._run_once  # pyright: ignore[reportPrivateUsage]
    forget = [True]

    async def once(args: Any, *a: Any, **kw: Any) -> Any:
        out = await real(args, *a, **kw)
        if "--show-scope" in args and forget[0]:
            forget[0] = False
            runner.forget_trust()
        return out

    monkeypatch.setattr(runner, "_run_once", once)

    async def go() -> None:
        await runner.run(["status"], cwd=repo_path)
        await runner.run(["status"], cwd=repo_path)

    run(go())
    assert len(_listings(runner)) == 2
