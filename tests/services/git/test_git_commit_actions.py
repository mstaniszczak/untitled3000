"""Commit actions of ``GitRepo`` (Git Log context menu): checkout, tag, cherry-pick, revert,
reset, files changed since a commit. Real git, temporary repositories."""

from __future__ import annotations

from pathlib import Path

import pytest
from git_helpers import commit_all, run, sh, write

from untitled3000.services.git import GitError, GitRepo, GitRunner


def head(root: Path) -> str:
    return sh(root, "rev-parse", "HEAD").decode().strip()


def branch_with_commit(root: Path, name: str, file: str, text: str) -> str:
    """Commit ``file`` on a new branch ``name`` off HEAD and return to ``main``."""
    sh(root, "switch", "-q", "-c", name)
    write(root / file, text)
    oid = commit_all(root, f"add {file}")
    sh(root, "switch", "-q", "main")
    return oid


def test_checkout_commit_detaches_head(repo: GitRepo, repo_path: Path) -> None:
    first = sh(repo_path, "rev-parse", "HEAD~1").decode().strip()
    run(repo.checkout_commit(first))
    assert head(repo_path) == first
    snap = run(repo.refs())
    assert snap.detached and snap.head_branch is None


def test_checkout_commit_refuses_a_dirty_tree_with_gits_message(
    repo: GitRepo, repo_path: Path
) -> None:
    first = sh(repo_path, "rev-parse", "HEAD~1").decode().strip()
    write(repo_path / "a.txt", "local edit\n")
    with pytest.raises(GitError) as e:
        run(repo.checkout_commit(first))
    assert "would be overwritten" in e.value.stderr
    assert (repo_path / "a.txt").read_text() == "local edit\n"


def test_branch_at_a_commit(repo: GitRepo, repo_path: Path) -> None:
    first = sh(repo_path, "rev-parse", "HEAD~1").decode().strip()
    run(repo.create_branch("old", start=first))
    assert head(repo_path) == first
    assert sh(repo_path, "branch", "--show-current").decode().strip() == "old"
    run(repo.create_branch("keep", start=first, checkout=False))
    assert sh(repo_path, "rev-parse", "keep").decode().strip() == first


def test_light_and_annotated_tags(repo: GitRepo, repo_path: Path) -> None:
    first = sh(repo_path, "rev-parse", "HEAD~1").decode().strip()
    run(repo.create_tag("v1", first))
    assert sh(repo_path, "cat-file", "-t", "v1").decode().strip() == "commit"
    run(repo.create_tag("v2", first, "release two\n\nmore"))
    assert sh(repo_path, "cat-file", "-t", "v2").decode().strip() == "tag"
    assert "release two" in sh(repo_path, "cat-file", "-p", "v2").decode()
    assert sh(repo_path, "rev-parse", "v2^{commit}").decode().strip() == first


@pytest.mark.parametrize("name", ["", "-x", "a b", "a..b", "x~1", "bad.lock", "/x", "a//b"])
def test_tag_names_are_validated(repo: GitRepo, repo_path: Path, name: str) -> None:
    with pytest.raises(GitError, match="not a valid tag name"):
        run(repo.create_tag(name, head(repo_path)))
    assert sh(repo_path, "tag", "--list").decode().strip() == ""


def test_tag_that_exists_is_an_error(repo: GitRepo, repo_path: Path) -> None:
    run(repo.create_tag("v1", head(repo_path)))
    with pytest.raises(GitError, match="already exists"):
        run(repo.create_tag("v1", head(repo_path)))


def test_cherry_pick_makes_a_commit(repo: GitRepo, repo_path: Path) -> None:
    pick = branch_with_commit(repo_path, "side", "new.txt", "hello\n")
    before = head(repo_path)
    res = run(repo.cherry_pick(pick))
    assert res.state == "done" and res.operation == "cherry_pick" and not res.mainline
    assert res.head == head(repo_path) != before
    assert (repo_path / "new.txt").read_text() == "hello\n"
    assert sh(repo_path, "log", "-1", "--format=%s").decode().strip() == "add new.txt"


def test_cherry_pick_conflict_is_a_result_and_can_be_aborted(
    repo: GitRepo, repo_path: Path
) -> None:
    pick = branch_with_commit(repo_path, "side", "a.txt", "side version\n")
    write(repo_path / "a.txt", "main version\n")
    before = commit_all(repo_path, "main edit")
    res = run(repo.cherry_pick(pick))
    assert res.state == "conflict" and res.conflicted == ("a.txt",) and res.head is None
    assert run(repo.merge_state()).operation == "cherry_pick"
    run(repo.abort_operation("cherry_pick"))
    assert run(repo.merge_state()).operation is None
    assert head(repo_path) == before
    assert (repo_path / "a.txt").read_text() == "main version\n"


def test_cherry_pick_conflict_then_continue(repo: GitRepo, repo_path: Path) -> None:
    pick = branch_with_commit(repo_path, "side", "a.txt", "side version\n")
    write(repo_path / "a.txt", "main version\n")
    commit_all(repo_path, "main edit")
    assert run(repo.cherry_pick(pick)).state == "conflict"
    write(repo_path / "a.txt", "resolved\n")
    run(repo.stage("a.txt"))
    res = run(repo.continue_operation("cherry_pick"))
    assert res.state == "done" and res.head == head(repo_path)
    assert run(repo.merge_state()).operation is None


def test_cherry_pick_with_a_dirty_tree_is_an_error(repo: GitRepo, repo_path: Path) -> None:
    pick = branch_with_commit(repo_path, "side", "a.txt", "side version\n")
    write(repo_path / "a.txt", "dirty\n")
    with pytest.raises(GitError) as e:
        run(repo.cherry_pick(pick))
    assert "a.txt" in e.value.stderr
    assert run(repo.merge_state()).operation is None


def make_merge(root: Path) -> str:
    """``main`` with a merge commit of ``side`` (which added ``side.txt``); its oid."""
    branch_with_commit(root, "side", "side.txt", "side\n")
    write(root / "main.txt", "main\n")
    commit_all(root, "main work")
    sh(root, "merge", "-q", "--no-ff", "-m", "merge side", "side")
    return head(root)


def test_cherry_pick_of_a_merge_commit_uses_mainline_one(repo: GitRepo, repo_path: Path) -> None:
    merge = make_merge(repo_path)
    sh(repo_path, "switch", "-q", "-c", "other", "HEAD~2")  # before both sides
    assert run(repo.is_merge_commit(merge))
    res = run(repo.cherry_pick(merge))
    assert res.state == "done" and res.mainline
    assert (repo_path / "side.txt").exists()  # the change against the first parent
    assert not (repo_path / "main.txt").exists()  # not a change of the merge itself


def test_revert_undoes_a_commit(repo: GitRepo, repo_path: Path) -> None:
    write(repo_path / "n.txt", "x\n")
    oid = commit_all(repo_path, "add n")
    res = run(repo.revert(oid))
    assert res.state == "done" and res.operation == "revert"
    assert not (repo_path / "n.txt").exists()
    assert sh(repo_path, "log", "-1", "--format=%s").decode().startswith('Revert "add n"')


def test_revert_of_a_merge_commit_uses_mainline_one(repo: GitRepo, repo_path: Path) -> None:
    merge = make_merge(repo_path)
    res = run(repo.revert(merge))
    assert res.state == "done" and res.mainline
    assert not (repo_path / "side.txt").exists()
    assert (repo_path / "main.txt").exists()


def test_revert_conflict_and_abort(repo: GitRepo, repo_path: Path) -> None:
    write(repo_path / "a.txt", "changed once\n")
    oid = commit_all(repo_path, "change a")
    write(repo_path / "a.txt", "changed twice\n")
    before = commit_all(repo_path, "change a again")
    res = run(repo.revert(oid))
    assert res.state == "conflict" and res.conflicted == ("a.txt",)
    assert run(repo.merge_state()).operation == "revert"
    run(repo.abort_operation("revert"))
    assert head(repo_path) == before and run(repo.merge_state()).operation is None


def test_reset_modes(repo: GitRepo, repo_path: Path) -> None:
    first = sh(repo_path, "rev-parse", "HEAD~1").decode().strip()
    second = head(repo_path)
    run(repo.reset(first, "soft"))  # keeps the index and the files
    assert head(repo_path) == first
    assert sh(repo_path, "diff", "--cached", "--name-only").decode().split() == ["a.txt"]
    run(repo.reset(second, "hard"))
    run(repo.reset(first, "mixed"))  # resets the index, keeps the files
    assert sh(repo_path, "diff", "--cached", "--name-only").decode().strip() == ""
    assert "line five" in (repo_path / "a.txt").read_text()
    run(repo.reset(first, "hard"))  # the files too
    assert "line five" not in (repo_path / "a.txt").read_text()
    with pytest.raises(ValueError):
        run(repo.reset(first, "merge"))  # type: ignore[arg-type]


def test_files_changed_since_a_commit(repo: GitRepo, repo_path: Path) -> None:
    first = sh(repo_path, "rev-parse", "HEAD~1").decode().strip()
    write(repo_path / "new.txt", "staged new\n")
    sh(repo_path, "add", "new.txt")
    (repo_path / "gone.txt").unlink()
    write(repo_path / "untracked.txt", "not listed\n")
    got = {f.path: f.status for f in run(repo.files_changed_since(first))}
    assert got == {"a.txt": "M", "new.txt": "A", "gone.txt": "D"}


def test_files_changed_since_detects_a_rename(repo: GitRepo, repo_path: Path) -> None:
    sh(repo_path, "mv", "a.txt", "renamed.txt")
    files = run(repo.files_changed_since(head(repo_path)))
    assert [(f.status, f.path, f.old_path) for f in files] == [("R", "renamed.txt", "a.txt")]


def test_actions_run_through_the_runner_and_its_log(repo: GitRepo, repo_path: Path) -> None:
    run(repo.create_tag("v1", head(repo_path)))
    lines = [r.command_line for r in repo.runner.log.entries()]
    assert any(" tag " in ln and "v1" in ln for ln in lines)


def test_actions_work_in_an_untrusted_folder_without_running_hooks(
    repo_path: Path, tmp_path: Path
) -> None:
    untrusted = GitRepo(
        GitRunner(trust=lambda path: None), repo_path, repo_path / ".git", repo_path / ".git"
    )
    pick = branch_with_commit(repo_path, "side", "new.txt", "hello\n")
    marker = tmp_path / "hook-ran"
    hook = repo_path / ".git" / "hooks" / "post-commit"
    hook.write_text(f"#!/bin/sh\ntouch '{marker.as_posix()}'\n", newline="\n")
    hook.chmod(0o755)
    assert run(untrusted.cherry_pick(pick)).state == "done"
    assert not marker.exists()


def test_untracked_and_ignored_files_in_the_way_of_a_reset(repo: GitRepo, repo_path: Path) -> None:
    write(repo_path / ".gitignore", "*.cache\n")
    sh(repo_path, "add", ".gitignore")
    write(repo_path / "later.txt", "tracked later\n")
    write(repo_path / "kept.cache", "ignored, tracked later\n")
    write(repo_path / "x.txt", "x\n")
    sh(repo_path, "add", "-f", "later.txt", "kept.cache")
    sh(repo_path, "commit", "-q", "-m", "add later")
    target = head(repo_path)
    sh(repo_path, "reset", "-q", "--hard", "HEAD~1")  # later.txt / kept.cache are gone again
    write(repo_path / "later.txt", "my untracked work\n")
    write(repo_path / "kept.cache", "my ignored work\n")
    assert run(repo.untracked_in_the_way(target)) == ["kept.cache", "later.txt"]
    run(repo.reset(target, "hard"))  # git overwrites them without asking
    assert (repo_path / "later.txt").read_text() == "tracked later\n"
    assert run(repo.untracked_in_the_way(target)) == []


def test_continue_with_unresolved_conflicts_is_an_error(repo: GitRepo, repo_path: Path) -> None:
    pick = branch_with_commit(repo_path, "side", "a.txt", "side version\n")
    write(repo_path / "a.txt", "main version\n")
    commit_all(repo_path, "main edit")
    assert run(repo.cherry_pick(pick)).state == "conflict"
    with pytest.raises(GitError):
        run(repo.continue_operation("cherry_pick"))
    assert run(repo.merge_state()).operation == "cherry_pick"  # still stopped


def test_an_empty_cherry_pick_stops_without_conflicted_files(
    repo: GitRepo, repo_path: Path
) -> None:
    pick = branch_with_commit(repo_path, "side", "new.txt", "hello\n")
    run(repo.cherry_pick(pick))  # now the same change is in HEAD
    res = run(repo.cherry_pick(pick))
    assert res.state == "conflict" and res.conflicted == ()
    assert run(repo.merge_state()).operation == "cherry_pick"
    run(repo.abort_operation("cherry_pick"))
    assert run(repo.merge_state()).operation is None
