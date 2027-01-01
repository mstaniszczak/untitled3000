"""The pure parts of the Git Log's commit actions (no window): which files a hard reset
costs, the texts of the questions, the branches offered by Checkout."""

from __future__ import annotations

from untitled3000.services.git import RefInfo, RefSnapshot, Status, StatusEntry
from untitled3000.services.git.models import BranchStatus
from untitled3000.ui.git.log_actions import (
    ResetPlan,
    branches_at,
    files_losing_changes,
    reset_question,
)


def status(*entries: StatusEntry) -> Status:
    return Status(BranchStatus(head="main"), tuple(entries))


def entry(path: str, kind: str = "ordinary", index: str = ".", worktree: str = "M") -> StatusEntry:
    return StatusEntry(path, kind, index, worktree)  # type: ignore[arg-type]


def test_hard_reset_costs_tracked_changes_only() -> None:
    st = status(
        entry("a.txt"),
        entry("b.txt", index="M", worktree="."),
        entry("c.txt", "unmerged"),
        entry("new.txt", "untracked", "?", "?"),
        entry("x.log", "ignored", "!", "!"),
    )
    assert files_losing_changes(st) == ["a.txt", "b.txt", "c.txt"]


def test_reset_questions_name_the_branch_and_the_target() -> None:
    soft = reset_question("soft", "abc1234", "a subject", "main")
    assert "main" in soft and "abc1234" in soft and "a subject" in soft and "Soft" in soft
    assert "Mixed" in reset_question("mixed", "abc1234", "", None)
    assert "detached HEAD" in reset_question("mixed", "abc1234", "", None)


def test_hard_reset_question_lists_files_and_says_where_the_copy_goes() -> None:
    lost = [f"f{i}.txt" for i in range(20)]
    q = reset_question("hard", "abc1234", "s", "main", ResetPlan(lost))
    assert "These 20 file(s) lose their changes" in q and "f0.txt" in q
    assert "f19.txt" not in q and "and 8 more" in q
    assert "kept in Local History" in q and "WARNING" not in q
    assert "Other untracked and ignored files are not touched" in q
    assert "no uncommitted changes" in reset_question("hard", "abc1234", "s", "main", ResetPlan())


def test_hard_reset_question_names_untracked_files_in_the_way() -> None:
    q = reset_question("hard", "abc1234", "s", "main", ResetPlan(in_the_way=["later.txt"]))
    assert "untracked or ignored" in q and "later.txt" in q and "overwritten" in q


def test_hard_reset_question_warns_when_history_is_off() -> None:
    q = reset_question("hard", "abc1234", "s", "main", ResetPlan(["a.txt"], history_on=False))
    assert "WARNING: LOCAL HISTORY IS OFF" in q and "CANNOT be restored" in q
    assert "kept in Local History" not in q


def test_hard_reset_question_names_files_that_cannot_be_kept() -> None:
    plan = ResetPlan(["a.txt", "big.bin"], not_kept=[("big.bin", "too_big"), ("l.log", "excluded")])
    q = reset_question("hard", "abc1234", "s", "main", plan)
    assert "WARNING: no copy can be kept of 2 file(s)" in q
    assert "big.bin \u2014 too big" in q and "l.log \u2014 excluded" in q


def test_checkout_offers_the_other_branches_at_the_commit() -> None:
    def ref(name: str, oid: str, kind: str = "branch", current: bool = False) -> RefInfo:
        return RefInfo(f"refs/heads/{name}", name, kind, oid, current=current)  # type: ignore[arg-type]

    snap = RefSnapshot(
        (ref("main", "a", current=True), ref("zed", "a"), ref("dev", "a"), ref("v1", "a", "tag")),
        "a",
        "main",
        False,
    )
    assert branches_at(snap, "a") == ["dev", "zed"]
    assert branches_at(snap, "b") == [] and branches_at(None, "a") == []
