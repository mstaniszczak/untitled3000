"""The Git Log's commit menu end to end in a real window (``gui``): real menu clicks on a real
temporary repository, the dialogs answered through ``ui/git/dialogs.py``."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import wx

from tests.ui.conftest import pump
from tests.ui.test_git_log_ui import click_row, open_log, subjects
from tests.ui.test_git_log_ui import repo as repo
from tests.ui.test_git_ui import _git_isolation as _git_isolation
from tests.ui.test_git_ui import sh, write
from untitled3000.ui.git import dialogs


class Dialogs:
    """Scripted answers of the git dialogs; every question is recorded."""

    def __init__(self, mp: pytest.MonkeyPatch) -> None:
        self.asked: list[tuple[str, Any]] = []
        self.confirm = True
        self.choice: int | None = 0
        self.text: str | None = "topic"
        self.tag: tuple[str, str] | None = ("rel1", "")
        mp.setattr(dialogs, "confirm", self._confirm)
        mp.setattr(dialogs, "choose", self._choose)
        mp.setattr(dialogs, "ask_text", self._text)
        mp.setattr(dialogs, "ask_tag", self._tag)

    def _confirm(self, parent: Any, message: str, *, action: str = "") -> bool:
        self.asked.append(("confirm", message))
        return self.confirm

    def _choose(self, parent: Any, message: str, choices: list[str]) -> int | None:
        self.asked.append(("choose", list(choices)))
        return self.choice

    def _text(self, parent: Any, prompt: str, value: str = "") -> str | None:
        self.asked.append(("text", prompt))
        return self.text

    def _tag(self, parent: Any, prompt: str) -> tuple[str, str] | None:
        self.asked.append(("tag", prompt))
        return self.tag


@pytest.fixture
def ask(monkeypatch: pytest.MonkeyPatch) -> Dialogs:
    return Dialogs(monkeypatch)


@pytest.fixture
def errors(u3k: Any, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    out: list[str] = []
    monkeypatch.setattr(u3k.app, "show_error", out.append)
    monkeypatch.setattr(u3k, "show_error", out.append)
    return out


def head(root: Path) -> str:
    return sh(root, "rev-parse", "HEAD").strip()


def branch(root: Path) -> str:
    return sh(root, "branch", "--show-current").strip()


def select(pane: Any, subject: str) -> Any:
    index = subjects(pane).index(subject)
    click_row(pane.list, index)
    row = pane.controller.model.rows[index]
    assert pane.list.selected_oid() == row.oid
    return row


def menu_item(menu: wx.Menu, *labels: str) -> tuple[wx.Menu, wx.MenuItem]:
    owner = menu
    for i, label in enumerate(labels):
        item = next(x for x in owner.GetMenuItems() if x.GetItemLabelText() == label)
        if i == len(labels) - 1:
            return owner, item
        owner = item.GetSubMenu()
    raise AssertionError("no labels")


def click_menu(pane: Any, row: Any, *labels: str) -> None:
    menu = pane.context_menu(row)
    owner, item = menu_item(menu, *labels)
    owner.ProcessEvent(wx.CommandEvent(wx.wxEVT_MENU, item.GetId()))
    menu.Destroy()


def all_branches(pane: Any) -> None:
    pane.all_branches.SetValue(True)
    pane._apply_filters()
    ctl = pane.controller
    assert pump(lambda: ctl.model.complete and not ctl.loading, timeout=10)


def test_the_menu_has_the_commit_actions(u3k: Any, repo: Path) -> None:
    pane = open_log(u3k, repo)
    menu = pane.context_menu(pane.controller.model.rows[0])
    labels = [
        i.GetItemLabelText() if i.GetId() != wx.ID_SEPARATOR else "-" for i in menu.GetMenuItems()
    ]
    assert labels == [
        "Copy Hash",
        "Copy Short Hash",
        "-",
        "Checkout\u2026",
        "New Branch Here\u2026",
        "New Tag Here\u2026",
        "-",
        "Cherry-Pick",
        "Revert",
        "Reset Here",
        "-",
        "Compare with Local\u2026",
    ]
    _, hard = menu_item(menu, "Reset Here", "Hard\u2026")
    assert hard.IsEnabled()
    menu.Destroy()


def test_checkout_offers_the_branch_first_then_a_detached_head(
    u3k: Any, repo: Path, ask: Dialogs
) -> None:
    pane = open_log(u3k, repo)
    all_branches(pane)
    row = select(pane, "feature work")
    click_menu(pane, row, "Checkout\u2026")
    assert pump(lambda: branch(repo) == "feature/x")
    kind, choices = ask.asked[0]
    assert kind == "choose" and choices[0] == "Switch to branch feature/x"
    assert choices[1].startswith("Detached HEAD at ")
    # a commit no branch points at: detached at once (the branch-less choice)
    row = select(pane, "first commit")
    click_menu(pane, row, "Checkout\u2026")
    assert pump(lambda: branch(repo) == "")
    assert head(repo) == row.oid
    st = u3k.git.current_state()
    from untitled3000.ui.git.model import branch_text

    assert pump(lambda: st.status is not None and st.status.branch.head is None)
    assert branch_text(st.status, st.merge).startswith(f"(detached {row.oid[:7]}")


def test_checkout_of_a_commit_with_a_dirty_tree_shows_gits_message(
    u3k: Any, repo: Path, ask: Dialogs, errors: list[str]
) -> None:
    write(repo / "a.txt", "local edit\n")
    pane = open_log(u3k, repo)
    before = head(repo)
    row = select(pane, "first commit")
    click_menu(pane, row, "Checkout\u2026")
    assert pump(lambda: bool(errors))
    assert "overwritten" in errors[0] or "a.txt" in errors[0]
    assert head(repo) == before and (repo / "a.txt").read_text() == "local edit\n"


def test_new_branch_and_tag_here(u3k: Any, repo: Path, ask: Dialogs) -> None:
    pane = open_log(u3k, repo)
    row = select(pane, "second commit")
    ask.text = "topic"
    click_menu(pane, row, "New Branch Here\u2026")
    assert pump(lambda: sh(repo, "rev-parse", "--verify", "-q", "topic", check=False).strip() != "")
    assert sh(repo, "rev-parse", "topic").strip() == row.oid
    assert branch(repo) == "main"  # not switched
    ask.tag = ("rel1", "")
    click_menu(pane, row, "New Tag Here\u2026")
    assert pump(lambda: sh(repo, "tag", "--list", "rel1").strip() == "rel1")
    assert sh(repo, "cat-file", "-t", "rel1").strip() == "commit"
    ask.tag = ("rel2", "notes")
    click_menu(pane, row, "New Tag Here\u2026")
    assert pump(lambda: sh(repo, "tag", "--list", "rel2").strip() == "rel2")
    assert sh(repo, "cat-file", "-t", "rel2").strip() == "tag"
    # a cancelled dialog does nothing
    ask.tag = None
    click_menu(pane, row, "New Tag Here\u2026")
    pump(lambda: False, timeout=0.5)
    assert sh(repo, "tag", "--list").split() == ["rel1", "rel2", "v1"]


def start_other(repo: Path) -> None:
    """HEAD on ``other``, at the first commit (the merge is not below it)."""
    sh(repo, "switch", "-q", "-c", "other", "main~3")


def test_cherry_pick_a_clean_commit_selects_the_new_one(u3k: Any, repo: Path, ask: Dialogs) -> None:
    start_other(repo)
    pane = open_log(u3k, repo)
    all_branches(pane)
    row = select(pane, "feature work")
    click_menu(pane, row, "Cherry-Pick")
    ctl = pane.controller
    assert pump(lambda: (repo / "src" / "f.txt").exists())
    assert pump(lambda: ctl.selected == head(repo) != row.oid, timeout=10)
    assert sh(repo, "log", "-1", "--format=%s").strip() == "feature work"


def test_cherry_pick_with_a_conflict_shows_the_banner_and_can_be_aborted(
    u3k: Any, repo: Path, ask: Dialogs
) -> None:
    start_other(repo)
    write(repo / "a.txt", "one\nconflict\n")
    sh(repo, "commit", "-qam", "other edit")
    before = head(repo)
    pane = open_log(u3k, repo)
    all_branches(pane)
    click_menu(pane, select(pane, "second commit"), "Cherry-Pick")
    st = u3k.git.current_state()
    assert pump(lambda: st.merge is not None and st.merge.operation == "cherry_pick", timeout=10)
    assert pump(lambda: pane.banner.IsShown())
    assert "Cherry-pick" in pane.banner_text.GetLabel()
    assert u3k.panes.is_shown("git")  # the conflicts are in the Changes pane
    assert "<<<<<<<" in (repo / "a.txt").read_text()
    # Abort on the banner (asks first)
    ask.confirm = True
    pane.banner_abort.Command(wx.CommandEvent(wx.wxEVT_BUTTON, pane.banner_abort.GetId()))
    assert pump(lambda: st.merge is not None and st.merge.operation is None, timeout=10)
    assert pump(lambda: not pane.banner.IsShown())
    assert head(repo) == before and (repo / "a.txt").read_text() == "one\nconflict\n"


def test_cherry_pick_conflict_then_continue(u3k: Any, repo: Path, ask: Dialogs) -> None:
    start_other(repo)
    write(repo / "a.txt", "one\nconflict\n")
    sh(repo, "commit", "-qam", "other edit")
    pane = open_log(u3k, repo)
    all_branches(pane)
    click_menu(pane, select(pane, "second commit"), "Cherry-Pick")
    st = u3k.git.current_state()
    assert pump(lambda: st.merge is not None and st.merge.operation == "cherry_pick", timeout=10)
    write(repo / "a.txt", "one\nresolved\n")
    sh(repo, "add", "a.txt")
    assert u3k.run_command("git.cherry_pick_continue")
    assert pump(lambda: st.merge is not None and st.merge.operation is None, timeout=10)
    assert sh(repo, "log", "-1", "--format=%s").strip() == "second commit"
    assert pump(lambda: pane.controller.selected == head(repo), timeout=10)


def test_revert_a_commit_and_a_merge_commit(u3k: Any, repo: Path, ask: Dialogs) -> None:
    pane = open_log(u3k, repo)
    click_menu(pane, select(pane, "Merge feature/x"), "Revert")
    assert pump(lambda: sh(repo, "log", "-1", "--format=%s").startswith('Revert "Merge'))
    kind, text = ask.asked[0]
    assert kind == "confirm" and "merge commit" in text and "first parent" in text
    assert not (repo / "src" / "f.txt").exists()  # the merge's change against the first parent
    assert pump(lambda: pane.controller.selected == head(repo), timeout=10)


def test_reset_soft_and_mixed_ask_and_cancel_does_nothing(
    u3k: Any, repo: Path, ask: Dialogs
) -> None:
    pane = open_log(u3k, repo)
    row = select(pane, "second commit")
    before = head(repo)
    ask.confirm = False
    click_menu(pane, row, "Reset Here", "Soft")
    pump(lambda: False, timeout=0.5)
    assert head(repo) == before
    assert "main" in ask.asked[0][1] and row.oid[:7] in ask.asked[0][1]
    ask.confirm = True
    click_menu(pane, row, "Reset Here", "Mixed")
    assert pump(lambda: head(repo) == row.oid, timeout=10)
    assert sh(repo, "diff", "--cached", "--name-only").strip() == ""  # index reset
    assert "three" in (repo / "a.txt").read_text()  # files kept


def file_versions(u3k: Any, path: Path) -> list[tuple[str, bytes]]:
    h = u3k.app.history_recorder.history
    out = []
    for e in h.timeline_sync(path):
        data = u3k.app.runtime.submit(h.read(e.id)).result(5)
        out.append((e.reason, data))
    return out


def test_reset_hard_lists_the_files_and_keeps_a_copy_in_local_history(
    u3k: Any, repo: Path, ask: Dialogs
) -> None:
    write(repo / "a.txt", "precious local work\n")
    write(repo / "untracked.txt", "stays\n")
    pane = open_log(u3k, repo)
    row = select(pane, "second commit")
    click_menu(pane, row, "Reset Here", "Hard\u2026")
    assert pump(lambda: head(repo) == row.oid, timeout=10)
    question = ask.asked[0][1]
    assert (
        "a.txt" in question
        and "Other untracked and ignored" in question
        and "Local History" in question
    )
    assert (repo / "a.txt").read_text() == "one\ntwo\n"
    assert (repo / "untracked.txt").exists()
    kept = file_versions(u3k, repo / "a.txt")
    assert ("revert", b"precious local work\n") in kept  # restorable


def test_reset_hard_does_not_reset_when_the_copy_fails(
    u3k: Any, repo: Path, ask: Dialogs, errors: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from untitled3000.services.local_history.recorder import CheckpointError

    write(repo / "a.txt", "precious local work\n")
    pane = open_log(u3k, repo)
    row = select(pane, "second commit")
    before = head(repo)

    async def broken(*_a: Any, **_k: Any) -> None:
        raise CheckpointError("disk full")

    monkeypatch.setattr(u3k.app.history_recorder, "checkpoint_files", broken)
    click_menu(pane, row, "Reset Here", "Hard\u2026")
    assert pump(lambda: bool(errors), timeout=10)
    assert "Reset not done" in errors[0]
    assert head(repo) == before and (repo / "a.txt").read_text() == "precious local work\n"


def test_compare_with_local_lists_the_files_and_opens_a_diff(
    u3k: Any, repo: Path, ask: Dialogs, monkeypatch: pytest.MonkeyPatch
) -> None:
    write(repo / "a.txt", "one\nchanged since\n")
    pane = open_log(u3k, repo)
    row = select(pane, "second commit")
    shown: list[Any] = []

    class Panel:
        def show(self, items: Any, chosen: Any, placeholder: str = "") -> None:
            shown.append((items, chosen, placeholder))

    monkeypatch.setattr(u3k, "quick_panel", lambda: Panel())
    click_menu(pane, row, "Compare with Local\u2026")
    assert pump(lambda: bool(shown), timeout=10)
    items, chosen, _ = shown[0]
    assert [i.text for i in items] == ["M  a.txt", "A  src/f.txt"]  # f.txt: only in the tree
    chosen(items[0])
    assert pump(
        lambda: u3k.active_view() is not None and "+changed since" in u3k.active_view().GetText(),
        timeout=10,
    )
    assert "-two" in u3k.active_view().GetText()  # the commit's version is the old side


def test_commands_are_disabled_without_a_selected_commit(u3k: Any, repo: Path) -> None:
    pane = open_log(u3k, repo)
    ctx = u3k.command_context("test")
    info = u3k.app.registry.get("git.cherry_pick")
    assert not u3k.app.registry.is_available(info, ctx)
    select(pane, "second commit")
    assert u3k.app.registry.is_available(info, u3k.command_context("test"))
    abort = u3k.app.registry.get("git.cherry_pick_abort")
    assert not u3k.app.registry.is_available(abort, u3k.command_context("test"))


def test_reset_hard_names_and_keeps_untracked_files_in_the_way(
    u3k: Any, repo: Path, ask: Dialogs
) -> None:
    pane = open_log(u3k, repo)
    # src/b.txt is tracked at the target but untracked on disk now
    sh(repo, "rm", "-q", "--cached", "src/b.txt")  # untracked on disk, tracked in the target
    write(repo / "src" / "b.txt", "my own b\n")
    sh(repo, "commit", "-qm", "untrack b")
    click_menu(pane, select(pane, "first commit"), "Reset Here", "Hard\u2026")
    assert pump(lambda: (repo / "src" / "b.txt").read_text() == "bee\n", timeout=10)
    question = ask.asked[0][1]
    assert "untracked or ignored" in question and "src/b.txt" in question
    assert ("revert", b"my own b\n") in file_versions(u3k, repo / "src" / "b.txt")


def test_reset_hard_with_local_history_off_still_resets_after_the_question(
    u3k: Any, repo: Path, ask: Dialogs
) -> None:
    from untitled3000.core.settings import parse_settings_object

    write(repo / "a.txt", "precious local work\n")
    pane = open_log(u3k, repo)
    u3k.app.settings.set_layer(
        "user",
        parse_settings_object({"history": {"enabled": False}, "diff": {"web_view": False}}),
    )
    row = select(pane, "second commit")
    click_menu(pane, row, "Reset Here", "Hard\u2026")
    assert pump(lambda: head(repo) == row.oid, timeout=10)
    assert "WARNING: LOCAL HISTORY IS OFF" in ask.asked[0][1]
    assert (repo / "a.txt").read_text() == "one\ntwo\n"
    res = u3k.app.runtime.submit(
        u3k.app.history_recorder.checkpoint_files([repo / "a.txt"])
    ).result(5)
    assert not res.enabled and res.saved == ()


def test_reset_hard_names_a_file_local_history_cannot_keep(
    u3k: Any, repo: Path, ask: Dialogs
) -> None:
    (repo / "blob.bin").write_bytes(b"\x00\x01\x02 binary")
    sh(repo, "add", "blob.bin")
    sh(repo, "commit", "-qm", "add blob")
    (repo / "blob.bin").write_bytes(b"\x00\x09\x09 changed")
    write(repo / "a.txt", "text work\n")
    pane = open_log(u3k, repo)
    row = select(pane, "second commit")
    click_menu(pane, row, "Reset Here", "Hard\u2026")
    assert pump(lambda: head(repo) == row.oid, timeout=10)
    q = ask.asked[0][1]
    assert "no copy can be kept of 1 file(s)" in q and "blob.bin" in q and "binary" in q
    assert ("revert", b"text work\n") in file_versions(u3k, repo / "a.txt")


def test_the_banner_follows_an_abort_made_outside_the_editor(
    u3k: Any, repo: Path, ask: Dialogs
) -> None:
    start_other(repo)
    write(repo / "a.txt", "one\nconflict\n")
    sh(repo, "commit", "-qam", "other edit")
    pane = open_log(u3k, repo)
    all_branches(pane)
    click_menu(pane, select(pane, "second commit"), "Cherry-Pick")
    st = u3k.git.current_state()
    assert pump(lambda: pane.banner.IsShown(), timeout=10)
    sh(repo, "cherry-pick", "--abort")
    u3k.app.watcher.poll_all_now()
    u3k.app.git.refresh(st, delay=0)
    assert pump(lambda: not pane.banner.IsShown(), timeout=10)


def test_the_banners_continue_button_finishes_the_cherry_pick(
    u3k: Any, repo: Path, ask: Dialogs
) -> None:
    start_other(repo)
    write(repo / "a.txt", "one\nconflict\n")
    sh(repo, "commit", "-qam", "other edit")
    pane = open_log(u3k, repo)
    all_branches(pane)
    click_menu(pane, select(pane, "second commit"), "Cherry-Pick")
    st = u3k.git.current_state()
    assert pump(lambda: pane.banner.IsShown(), timeout=10)
    write(repo / "a.txt", "one\nresolved\n")
    sh(repo, "add", "a.txt")
    pane.banner_continue.Command(wx.CommandEvent(wx.wxEVT_BUTTON, pane.banner_continue.GetId()))
    assert pump(lambda: st.merge is not None and st.merge.operation is None, timeout=10)
    assert pump(lambda: not pane.banner.IsShown(), timeout=10)
    assert sh(repo, "log", "-1", "--format=%s").strip() == "second commit"


def test_continue_with_unresolved_conflicts_shows_gits_message(
    u3k: Any, repo: Path, ask: Dialogs, errors: list[str]
) -> None:
    start_other(repo)
    write(repo / "a.txt", "one\nconflict\n")
    sh(repo, "commit", "-qam", "other edit")
    pane = open_log(u3k, repo)
    all_branches(pane)
    click_menu(pane, select(pane, "second commit"), "Cherry-Pick")
    st = u3k.git.current_state()
    assert pump(lambda: pane.banner.IsShown(), timeout=10)
    assert u3k.run_command("git.cherry_pick_continue")
    assert pump(lambda: bool(errors), timeout=10)
    assert st.merge is not None and st.merge.operation == "cherry_pick"
    assert pane.banner.IsShown()
