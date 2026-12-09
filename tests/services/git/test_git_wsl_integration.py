"""The git service against a repository inside a real WSL distribution (git runs there).

Skipped without a running distribution that has git. Each test gets a fresh
``/tmp/u3k-test-<random>`` inside the distribution (a work repository with a bare
"remote"), reached through ``\\\\wsl.localhost\\<distro>\\tmp\\…`` like the editor does.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
from git_helpers import run
from tests.wsl_helpers import ISOLATED, WslDir, need_distro, pgrep, temp_dir

from untitled3000.services.forge.github import GitHubRepo
from untitled3000.services.forge.models import ChangeRequest
from untitled3000.services.forge.remotes import RepoRef
from untitled3000.services.forge.runner import ForgeCli
from untitled3000.services.git import GitError, GitRepo, GitRunner, GitTimeout, discover
from untitled3000.services.git.runner import Progress
from untitled3000.services.wsl import WslPrograms

pytestmark = pytest.mark.wsl_integration

SETUP = """
set -e
git init -q --bare -b main remote.git
git init -q -b main work
cd work
git config user.name "Test User"
git config user.email test@example.com
git config commit.gpgsign false
printf 'line 1\\nline 2\\nline 3\\n' > a.txt
mkdir -p 'dir with space'
printf 'gęślą\\njaźń\\n' > 'dir with space/zażółć.txt'
git add -A
git commit -qm first
git remote add origin "$D/remote.git"
git push -q -u origin main 2>/dev/null
"""


@pytest.fixture
def wsl_dir() -> Iterator[WslDir]:
    with temp_dir(need_distro()) as d:
        d.sh(SETUP)
        yield d


@pytest.fixture
def runner() -> GitRunner:
    return GitRunner(wsl_env=ISOLATED, wsl=WslPrograms())


@pytest.fixture
def repo(wsl_dir: WslDir, runner: GitRunner) -> GitRepo:
    return run(GitRepo.open(wsl_dir.path("work"), runner))


def test_discover_gives_canonical_unc_paths(wsl_dir: WslDir, runner: GitRunner) -> None:
    loc = run(discover(wsl_dir.path("work/dir with space"), runner))
    assert loc is not None
    root = wsl_dir.path("work")
    assert loc.root == root
    assert loc.git_dir == root / ".git"
    assert loc.common_dir == root / ".git"
    assert str(loc.root).startswith("\\\\wsl.localhost\\")
    rec = runner.log.entries()[-1]
    assert rec.wsl == (wsl_dir.distro, f"{wsl_dir.linux}/work/dir with space")
    assert rec.command_line.startswith(f"wsl.exe -d {wsl_dir.distro} --cd ")
    assert "git rev-parse" in rec.command_line
    assert rec.state == "ok"


def test_status_with_spaces_and_polish_names(wsl_dir: WslDir, repo: GitRepo) -> None:
    # edits through the share, like the editor saving a file
    repo.abspath("dir with space/zażółć.txt").write_bytes("gęślą\nzmiana\n".encode())
    repo.abspath("nowy plik ż.txt").write_bytes(b"new\n")
    st = run(repo.status())
    paths = {e.path: e.kind for e in st.entries}
    assert paths == {"dir with space/zażółć.txt": "ordinary", "nowy plik ż.txt": "untracked"}
    assert st.branch.head == "main"
    one = run(repo.status(["dir with space/zażółć.txt"]))
    assert [e.path for e in one.entries] == ["dir with space/zażółć.txt"]


def test_diff_stage_hunk_commit_blame(repo: GitRepo) -> None:
    repo.abspath("a.txt").write_bytes(b"line 1\nline two\nline 3\nline 4\n")
    fds = run(repo.diff(["a.txt"]))
    assert len(fds) == 1 and fds[0].path == "a.txt"
    assert run(repo.stage_hunk(fds[0], 0))  # the patch goes through stdin
    staged = run(repo.diff(staged=True))
    assert [f.path for f in staged] == ["a.txt"]
    assert run(repo.diff(["a.txt"])) == []
    message = "Zmiana: zażółć gęślą jaźń\n\nbody with 'quotes' and \"more\""
    oid = run(repo.commit(message))
    assert len(oid) == 40
    assert run(repo.head_message()) == message
    blame = run(repo.blame("a.txt", contents=b"line 1\nline two\nline 3\nline 4\nnew line\n"))
    assert [b.commit.uncommitted for b in blame] == [False, False, False, False, True]
    assert blame[1].commit.oid == oid
    log = run(repo.log("a.txt"))
    assert [c.oid for c in log][:1] == [oid]


def test_show_is_binary_exact(repo: GitRepo) -> None:
    data = bytes(range(256)) * 64 + b"\r\n\x00end"
    repo.abspath("bin.dat").write_bytes(data)
    run(repo.stage(["bin.dat"]))
    assert run(repo.show("", "bin.dat")) == data


def test_branches_translate_worktree_paths(repo: GitRepo) -> None:
    run(repo.create_branch("feature/x", checkout=False))
    branches = {b.name: b for b in run(repo.branches())}
    assert branches["main"].current
    assert branches["main"].worktree is not None
    assert Path(branches["main"].worktree) == repo.root
    assert "feature/x" in branches
    assert "origin/main" in branches


def test_push_and_fetch_with_progress(wsl_dir: WslDir, repo: GitRepo) -> None:
    import secrets

    repo.abspath("big.bin").write_bytes(secrets.token_bytes(3_000_000))
    run(repo.stage())
    run(repo.commit("big"))
    seen: list[Progress] = []
    result = run(repo.push(progress=seen.append))
    assert result.refs and not any(r.rejected for r in result.refs)
    assert any(p.phase == "Writing objects" for p in seen)
    # someone else pushes; we fetch it
    wsl_dir.sh(
        "git clone -q remote.git other && cd other && git config user.name O && "
        "git config user.email o@e && echo x > other.txt && git add -A && "
        "git commit -qm other && git push -q origin main 2>/dev/null"
    )
    run(repo.fetch())
    behind = {b.name: b for b in run(repo.branches(remotes=False))}["main"].behind
    assert behind == 1
    assert "Merge" not in run(repo.pull())
    assert repo.abspath("other.txt").exists()


def _hook(wsl_dir: WslDir, marker: str) -> None:
    wsl_dir.sh(
        f"printf '#!/bin/sh\\nsleep {marker}\\n' > work/.git/hooks/pre-commit && "
        "chmod +x work/.git/hooks/pre-commit"
    )


def _gone(distro: str, marker: str, within: float = 10.0) -> bool:
    deadline = time.monotonic() + within
    while time.monotonic() < deadline:
        if not pgrep(distro, f"sleep {marker}"):
            return True
        time.sleep(0.5)
    return False


def test_cancel_kills_git_and_its_hook(wsl_dir: WslDir, repo: GitRepo) -> None:
    marker = "301.25"
    _hook(wsl_dir, marker)
    repo.abspath("a.txt").write_bytes(b"changed\n")
    run(repo.stage())

    async def go() -> None:
        task = asyncio.ensure_future(repo.commit("never"))
        await asyncio.sleep(3)
        assert pgrep(wsl_dir.distro, f"sleep {marker}"), "the hook did not start"
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    run(go())
    assert _gone(wsl_dir.distro, marker), pgrep(wsl_dir.distro, f"sleep {marker}")
    assert repo.runner.log.entries()[-1].state == "cancelled"
    # git got SIGTERM and removed its index.lock: the repository is usable at once
    assert not repo.abspath(".git/index.lock").exists()
    run(repo.git("commit", "--no-verify", "-qm", "now", write=True))


def test_timeout_kills_git(wsl_dir: WslDir, repo: GitRepo) -> None:
    marker = "302.75"
    _hook(wsl_dir, marker)
    with pytest.raises(GitTimeout):
        run(repo.git("commit", "--allow-empty", "-m", "y", write=True, timeout=2.5))
    assert _gone(wsl_dir.distro, marker)


def test_prompts_fail_fast_instead_of_waiting_on_the_terminal(
    wsl_dir: WslDir, repo: GitRepo
) -> None:
    # an ssh that asks for a passphrase on /dev/tty (what ssh does without an agent)
    wsl_dir.sh(
        'printf \'#!/bin/sh\\nprintf "Enter passphrase: " >/dev/tty || exit 255\\n'
        'read pw </dev/tty || exit 255\\necho "got $pw" >&2\\nexit 1\\n\' > fake-ssh && '
        "chmod +x fake-ssh"
    )
    t0 = time.perf_counter()
    with pytest.raises(GitError) as info:
        run(
            repo.runner.run(
                ["fetch", "ssh://example.invalid/x.git"],
                cwd=repo.root,
                env={"GIT_SSH_COMMAND": f"{wsl_dir.linux}/fake-ssh"},
                write=True,
                timeout=60,
            )
        )
    assert time.perf_counter() - t0 < 30
    assert "/dev/tty" in info.value.stderr or "Could not read" in info.value.stderr


def test_missing_git_falls_back_to_git_for_windows(wsl_dir: WslDir) -> None:
    notices: list[str] = []
    # PATH without git: the probe ("env PATH=… git --version") fails like a distro without it
    runner = GitRunner(
        wsl_env={**ISOLATED, "PATH": "/nonexistent"}, wsl=WslPrograms(), on_notice=notices.append
    )
    loc = run(discover(wsl_dir.path("work"), runner))
    assert len(notices) == 1 and "not installed" in notices[0]
    assert loc is not None and loc.root == wsl_dir.path("work")
    assert runner.log.entries()[-1].wsl is None  # Git for Windows over the share
    run(discover(wsl_dir.path("work"), runner))
    assert len(notices) == 1


def test_probe_of_an_unknown_distribution() -> None:
    need_distro()
    res = run(WslPrograms().probe("NoSuchDistro-u3k", "git"))
    assert not res.ok
    # what wsl.exe said, in the language of the system ("There is no distribution with the
    # supplied name", "Brak dystrybucji o podanej nazwie")
    assert res.detail.strip()


def _pr(number: int, *, branch: str, fork: str = "") -> ChangeRequest:
    return ChangeRequest(
        "github",
        number,
        "t",
        "open",
        "https://github.com/o/r/pull/1",
        source_branch=branch,
        cross_repository=bool(fork),
        source_repository=fork or "o/r",
    )


def test_github_checkout_through_git(wsl_dir: WslDir, repo: GitRepo) -> None:
    wsl_dir.sh(
        "git clone -q remote.git other && cd other && git config user.name O && "
        "git config user.email o@e && git switch -qc feature && echo f > f.txt && "
        "git add -A && git commit -qm feature && git push -q origin feature 2>/dev/null && "
        "git switch -qc forkwork main && echo k > k.txt && git add -A && git commit -qm fork && "
        "git push -q origin forkwork:refs/pull/7/head 2>/dev/null"
    )
    ref = RepoRef("github", "github.com", "o/r", remote="origin", url="git@github.com:o/r.git")
    gh = GitHubRepo(ForgeCli("gh", argv=["gh-not-used"]), ref, repo)
    assert run(gh.checkout(_pr(3, branch="feature"))) == "feature"
    info = run(gh.branch_info())
    assert info is not None and info.name == "feature" and info.upstream == "origin/feature"
    # from a fork; a local "forkwork" branch that is not the pull request's exists already
    run(repo.create_branch("forkwork", "main", checkout=False))
    assert run(gh.checkout(_pr(7, branch="forkwork", fork="alice/r"))) == "alice-forkwork"
    assert repo.abspath("k.txt").exists()
    assert run(gh._config("branch.alice-forkwork.remote")) == "git@github.com:alice/r.git"  # pyright: ignore[reportPrivateUsage]
    assert run(gh._config("branch.alice-forkwork.merge")) == "refs/heads/forkwork"  # pyright: ignore[reportPrivateUsage]
    # checking out the same pull request again reuses (and fast-forwards) that branch
    run(repo.checkout("main"))
    assert run(gh.checkout(_pr(7, branch="forkwork", fork="alice/r"))) == "alice-forkwork"
    assert gh._remote_path("git@github.com:alice/r.git") == "alice/r"  # pyright: ignore[reportPrivateUsage]
    assert all(r.wsl is not None for r in repo.runner.log.entries() if r.tool == "git")
