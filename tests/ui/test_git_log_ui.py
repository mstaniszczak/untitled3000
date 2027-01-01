"""The Git Log pane end to end in a real window (``gui``): a real temporary repository with
fixed dates, real clicks and keys on the list, the tree and the changed files, the file
tree's *Show History*, a commit made outside the editor, *Load more*, closing the pane."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest
import wx

from tests.ui.conftest import pump, wait_project
from tests.ui.test_git_ui import GIT, sh, write
from tests.ui.test_git_ui import _git_isolation as _git_isolation
from untitled3000.core.settings import parse_settings_object

D = "2026-03-0{n}T12:00:00 +0000"


def commit(root: Path, mp: pytest.MonkeyPatch, msg: str, day: int, *args: str) -> None:
    when = D.format(n=day)
    mp.setenv("GIT_AUTHOR_DATE", when)
    mp.setenv("GIT_COMMITTER_DATE", when)
    sh(root, "add", "-A")
    sh(root, "commit", "-q", "-m", msg, *args)


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    sh(root, "init", "-q", "-b", "main")
    for k, v in (("user.name", "Test User"), ("user.email", "t@example.com")):
        sh(root, "config", k, v)
    sh(root, "config", "commit.gpgsign", "false")
    write(root / "a.txt", "one\n")
    write(root / "src" / "b.txt", "bee\n")
    commit(root, monkeypatch, "first commit", 1)
    write(root / "a.txt", "one\ntwo\n")
    write(root / "src" / "c.txt", "sea\n")
    commit(root, monkeypatch, "second commit", 2)
    sh(root, "tag", "v1")
    sh(root, "switch", "-q", "-c", "feature/x")
    write(root / "src" / "f.txt", "eff\n")
    commit(root, monkeypatch, "feature work", 3)
    sh(root, "switch", "-q", "main")
    write(root / "a.txt", "one\ntwo\nthree\n")
    commit(root, monkeypatch, "main work", 4)
    commit_merge = ("merge", "--no-ff", "-q", "-m", "Merge feature/x", "feature/x")
    monkeypatch.setenv("GIT_AUTHOR_DATE", D.format(n=5))
    monkeypatch.setenv("GIT_COMMITTER_DATE", D.format(n=5))
    sh(root, *commit_merge)
    return root.resolve()


def bulk_commits(repo: Path, count: int) -> None:
    """``count`` more commits on main in one ``git fast-import`` (fast, no worktree)."""
    lines: list[str] = []
    for i in range(count):
        msg = f"bulk {i}"
        lines += [
            "commit refs/heads/main",
            f"committer T <t@example.com> {1_800_000_000 + i} +0000",
            f"data {len(msg)}",
            msg,
        ]
        if i == 0:
            lines.append("from refs/heads/main^0")
        lines.append("")
    assert GIT is not None
    subprocess.run(
        [GIT, "fast-import", "--quiet"], cwd=repo, input="\n".join(lines).encode(), check=True
    )


def settings(frame: Any, **extra: Any) -> None:
    data: dict[str, Any] = {"diff": {"web_view": False}, "git": {"status_debounce_ms": 20}}
    data["git"].update(extra)
    frame.app.settings.set_layer("user", parse_settings_object(data))


def open_log(u3k: Any, root: Path, **extra: Any) -> Any:
    settings(u3k, **extra)
    u3k.SetSize(1400, 1000)
    u3k.open_folder(root, restore=False)
    wait_project(u3k)
    assert pump(lambda: u3k.git.started, timeout=10)
    assert u3k.run_command("git.show_log")
    pane = u3k.ext.get("git_log").pane
    ctl = pane.controller
    assert pump(lambda: pane.built and ctl.model is not None and ctl.model.complete, timeout=15)
    return pane


def subjects(pane: Any) -> list[str]:
    return [r.subject for r in pane.controller.model.rows]


def click_row(lst: Any, index: int) -> None:
    down = wx.MouseEvent(wx.wxEVT_LEFT_DOWN)
    down.SetPosition(wx.Point(300, (index - lst.first_row()) * lst.row_height + 3))
    lst.GetEventHandler().ProcessEvent(down)


def press(win: Any, code: int) -> None:
    evt = wx.KeyEvent(wx.wxEVT_KEY_DOWN)
    evt.SetKeyCode(code)
    win.GetEventHandler().ProcessEvent(evt)


def test_pane_fills_and_a_click_shows_the_details(u3k: Any, repo: Path) -> None:
    pane = open_log(u3k, repo)
    assert u3k.panes.is_shown("git_log")
    rows = pane.controller.model.rows
    assert subjects(pane)[0] == "Merge feature/x"
    assert {"first commit", "second commit", "feature work", "main work"} <= set(subjects(pane))
    assert len(rows[0].parents) == 2
    merge_labels = [r.name for r in rows[0].refs]
    assert "main" in merge_labels
    assert pane.status.GetLabel().endswith("5 commits")
    # click the "second commit" row
    index = subjects(pane).index("second commit")
    click_row(pane.list, index)
    oid = rows[index].oid
    assert pane.list.selected_oid() == oid
    assert pump(lambda: pane.details._current and pane.details._current.files is not None)
    assert pane.details.hash.GetValue() == oid
    assert "second commit" in pane.details.message.GetValue()
    names = [pane.details.files.GetItemText(i, 1) for i in range(pane.details.files.GetItemCount())]
    assert sorted(names) == ["a.txt", "src/c.txt"]
    assert (
        "Test User" in pane.details.meta.GetLabel() and "2026-03-02" in pane.details.meta.GetLabel()
    )
    assert "v1" in pane.details.refs.GetLabel()


def test_clicking_a_file_opens_the_diff_of_that_commit(u3k: Any, repo: Path) -> None:
    pane = open_log(u3k, repo)
    index = subjects(pane).index("second commit")
    click_row(pane.list, index)
    files = pane.details.files
    assert pump(lambda: files.GetItemCount() == 2)
    row = next(i for i in range(2) if files.GetItemText(i, 1) == "src/c.txt")
    rect = files.GetItemRect(row)
    up = wx.MouseEvent(wx.wxEVT_LEFT_UP)
    up.SetPosition(wx.Point(rect.x + 40, rect.y + 3))
    files.GetEventHandler().ProcessEvent(up)
    assert pump(lambda: u3k.active_view() is not None and "+sea" in u3k.active_view().GetText())
    view = u3k.active_view()
    assert "src/c.txt" in view.GetText()  # the diff header names the file
    assert "+two" not in view.GetText()  # only this file's change
    assert "c.txt (" in u3k.notebook.GetPageText(u3k.notebook.GetSelection())


def test_ref_selection_filters_the_list(u3k: Any, repo: Path) -> None:
    pane = open_log(u3k, repo)
    ctl = pane.controller
    tree = pane.tree
    assert pump(lambda: ctl.refs is not None and len(pane._walk()) > 3)
    leaf = next(
        i
        for i, d in pane._walk()
        if d != "HEAD" and d.ref is not None and d.ref.name == "feature/x"
    )
    tree.UnselectAll()
    tree.SelectItem(leaf)
    assert pump(lambda: ctl.filters.refs == ("refs/heads/feature/x",), timeout=5)
    assert pump(lambda: ctl.model is not None and ctl.model.complete and len(ctl.model) == 3)
    assert subjects(pane) == ["feature work", "second commit", "first commit"]
    # "All branches" shows everything again, whatever is selected
    pane.all_branches.SetValue(True)
    pane._apply_filters()
    assert pump(lambda: ctl.model is not None and ctl.model.complete and len(ctl.model) == 5)
    # a tag leaf
    tag = next(
        i for i, d in pane._walk() if d != "HEAD" and d.ref is not None and d.ref.name == "v1"
    )
    pane.all_branches.SetValue(False)
    tree.UnselectAll()
    tree.SelectItem(tag)
    assert pump(lambda: ctl.filters.refs == ("refs/tags/v1",), timeout=5)
    assert pump(
        lambda: (
            ctl.model is not None
            and ctl.model.complete
            and subjects(pane) == ["second commit", "first commit"]
        )
    )


def test_text_author_regex_and_bad_date(u3k: Any, repo: Path) -> None:
    pane = open_log(u3k, repo)
    ctl = pane.controller
    pane.text.SetValue("work")
    assert pump(
        lambda: (
            ctl.model is not None
            and ctl.model.complete
            and sorted(subjects(pane)) == ["feature work", "main work"]
        )
    )
    # without match-case "MAIN" finds it, with match-case nothing
    pane.text.SetValue("MAIN")
    assert pump(
        lambda: ctl.model is not None and ctl.model.complete and subjects(pane) == ["main work"],
        timeout=5,
    )
    pane.match_case.SetValue(True)
    pane._apply_filters()
    assert pump(
        lambda: ctl.model is not None and ctl.model.complete and subjects(pane) == [], timeout=5
    )
    assert pane.list.message == "No commits match"
    pane.match_case.SetValue(False)
    pane.regex.SetValue(True)
    pane.text.SetValue("^(first|second)")
    pane._apply_filters()
    assert pump(
        lambda: (
            ctl.model is not None
            and ctl.model.complete
            and subjects(pane) == ["second commit", "first commit"]
        ),
        timeout=5,
    )
    pane.text.SetValue("")
    pane.author.SetValue("nobody")
    pane._apply_filters()
    assert pump(
        lambda: ctl.model is not None and ctl.model.complete and subjects(pane) == [], timeout=5
    )
    pane.author.SetValue("")
    pane._apply_filters()
    assert pump(
        lambda: ctl.model is not None and ctl.model.complete and len(subjects(pane)) == 5, timeout=5
    )


def test_a_broken_regex_is_shown_inline(u3k: Any, repo: Path) -> None:
    pane = open_log(u3k, repo)
    ctl = pane.controller
    pane.regex.SetValue(True)
    pane.text.SetValue("(")
    pane._apply_filters()
    assert pump(lambda: bool(ctl.error) and pane.error.IsShown(), timeout=5)
    assert pane.error.GetLabel()  # git's own words, next to the filter, not in a dialog
    pane.text.SetValue("first")
    pane._apply_filters()
    assert pump(
        lambda: (
            not ctl.error
            and ctl.model is not None
            and ctl.model.complete
            and subjects(pane) == ["first commit"]
        )
    )
    assert not pane.error.IsShown()


def test_hash_text_jumps_to_the_commit(u3k: Any, repo: Path) -> None:
    pane = open_log(u3k, repo)
    ctl = pane.controller
    oid = sh(repo, "rev-parse", "v1").strip()
    pane.text.SetValue(oid[:8])
    pane._apply_filters()
    assert pump(lambda: pane.list.selected_oid() == oid, timeout=8)
    assert len(ctl.model) >= 3  # the hash is not used as a message filter


def test_show_history_of_a_file_and_a_folder(u3k: Any, repo: Path) -> None:
    pane = open_log(u3k, repo)
    ctl = pane.controller
    assert u3k.run_command("git.show_history", {"path": str(repo / "src" / "c.txt")})
    assert pump(
        lambda: (
            ctl.filters.paths == ("src/c.txt",) and ctl.model is not None and ctl.model.complete
        ),
        timeout=8,
    )
    assert ctl.filters.follow
    assert subjects(pane) == ["second commit"]
    assert pump(lambda: pane.chips.GetItemCount() == 1)
    # the chip removes the filter
    chip = pane.chips.GetItem(0).GetWindow()
    chip.Command(wx.CommandEvent(wx.wxEVT_BUTTON, chip.GetId()))
    assert pump(
        lambda: (
            ctl.filters.paths == ()
            and ctl.model is not None
            and ctl.model.complete
            and len(ctl.model) >= 3
        ),
        timeout=8,
    )
    assert u3k.run_command("git.show_history", {"path": str(repo / "src")})
    assert pump(
        lambda: ctl.filters.paths == ("src",) and ctl.model is not None and ctl.model.complete,
        timeout=8,
    )
    assert not ctl.filters.follow
    assert {"first commit", "second commit", "feature work"} <= set(subjects(pane))
    assert "main work" not in subjects(pane)


def test_the_tree_and_tab_menus_offer_show_history(u3k: Any, repo: Path) -> None:
    from untitled3000.ui.tab_ops import MENU

    open_log(u3k, repo)
    assert ("git.show_history", "history") in MENU
    entries = u3k.sidebar.menu_entries(repo / "a.txt", False)
    assert ("Git: Show History", "git.show_history") in entries
    assert ("Git: Show History", "git.show_history") in u3k.sidebar.menu_entries(repo / "src", True)


def test_a_commit_made_outside_the_editor_refreshes_the_list(
    u3k: Any, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pane = open_log(u3k, repo)
    ctl = pane.controller
    index = subjects(pane).index("second commit")
    click_row(pane.list, index)
    oid = pane.list.selected_oid()
    write(repo / "z.txt", "zed\n")
    commit(repo, monkeypatch, "outside commit", 6)
    u3k.app.git.refresh(ctl.state, delay=0)
    assert pump(lambda: subjects(pane)[:1] == ["outside commit"], timeout=15)
    assert pump(lambda: ctl.model is not None and ctl.model.complete)
    assert pane.list.selected_oid() == oid  # the selection stays on the same commit
    assert ctl.selected == oid


def test_load_more_continues_a_cut_list(
    u3k: Any, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bulk_commits(repo, 130)
    pane = open_log(u3k, repo, **{"log": {"max_commits": 100}})
    ctl = pane.controller
    assert len(ctl.model) == 100 and ctl.model.truncated
    assert pane.list.row_total() == 101
    assert "limit reached" in pane.status.GetLabel()
    press_end(pane)
    assert pump(
        lambda: (
            ctl.model is not None
            and ctl.model.complete
            and not ctl.loading
            and len(ctl.model) == 135
        ),
        timeout=15,
    )
    assert not ctl.model.truncated and pane.list.row_total() == 135


def press_end(pane: Any) -> None:
    pane.list.SetFocus()
    press(pane.list, wx.WXK_END)


def test_closing_the_pane_stops_git(u3k: Any, repo: Path) -> None:
    pane = open_log(u3k, repo)
    ctl = pane.controller
    assert u3k.run_command("view.toggle_git_log")  # hides it
    assert not u3k.panes.is_shown("git_log")
    assert ctl.stale and not ctl.loading
    assert ctl._load is None
    # shown again: read again, the list is back
    assert u3k.run_command("view.toggle_git_log")
    assert pump(lambda: not ctl.stale and ctl.model is not None and ctl.model.complete, timeout=15)
    assert subjects(pane)[0] == "Merge feature/x"


def test_nothing_runs_at_startup(u3k: Any) -> None:
    pane = u3k.ext.get("git_log").pane
    assert not pane.built
    assert not u3k.panes.is_shown("git_log")
    assert u3k.ext.get("git_log").state is None


def test_column_widths_are_remembered_per_project(u3k: Any, repo: Path) -> None:
    pane = open_log(u3k, repo)
    ctl = pane.controller
    assert ctl.load_widths() is None
    pane.list_panel.set_widths({"graph": 180, "author": 120}, False)
    ctl.save_widths(pane.list.widths, pane.list.subject_auto)
    assert pump(lambda: ctl.load_widths() is not None, timeout=5)
    widths, auto = ctl.load_widths() or ({}, True)
    assert widths["graph"] == pane.list.widths["graph"] and auto is False
    # another project has its own entry
    other = repo.parent / "other"
    other.mkdir()
    u3k.open_folder(other, restore=False)
    wait_project(u3k)
    assert ctl.load_widths() is None


def test_a_burst_of_selections_reads_the_details_once(
    u3k: Any, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pane = open_log(u3k, repo)
    ctl = pane.controller
    repo_obj = ctl.state.repo
    calls: list[str] = []
    real = repo_obj.commit_message

    async def counting(oid: str) -> str:
        calls.append(oid)
        return await real(oid)

    monkeypatch.setattr(repo_obj, "commit_message", counting)
    for i in range(30):  # holding an arrow key
        pane.list.select_index(i % 5)
        assert pane.details.hash.GetValue() == ctl.model.rows[i % 5].oid  # the row shows at once
    last = ctl.model.rows[29 % 5].oid
    assert pump(lambda: pane.details._current and pane.details._current.files is not None)
    assert pump(lambda: len(calls) >= 1, timeout=5)
    pump(lambda: False, timeout=0.3)
    assert 1 <= len(calls) <= 3, calls
    assert calls[-1] == last
    assert pane.details.hash.GetValue() == last


def test_a_show_that_arrives_after_the_project_changed_is_dropped(
    u3k: Any, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pane = open_log(u3k, repo)
    ctl = pane.controller
    state = ctl.state
    pending: list[Any] = []
    monkeypatch.setattr(ctl, "resolve", lambda path, got: pending.append(got))
    ctl.show()
    assert ctl.opening and len(pending) == 1
    ctl.workspace_left()  # the project was switched while the repository was looked up
    assert not ctl.opening
    pending[0](state)  # the old project's answer arrives late
    assert ctl.state is None and not ctl.opening
    # a newer show() wins over an older answer
    ctl.show()
    ctl.show()
    pending[1](state)
    assert ctl.opening and ctl.state is None
    pending[2](state)
    assert not ctl.opening
    assert pump(lambda: ctl.state is state)  # what the project remembers is read first


def test_the_refs_key_is_the_snapshot_taken_before_the_stream(
    u3k: Any, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from untitled3000.ui.git.log_controller import _refs_key

    pane = open_log(u3k, repo)
    ctl = pane.controller
    repo_obj = ctl.state.repo
    real = repo_obj.refs
    taken: list[Any] = []

    async def racing() -> Any:
        snap = await real()
        taken.append(snap)
        write(repo / "race.txt", "r\n")
        commit(repo, monkeypatch, "raced commit", 7)  # lands after the snapshot
        return snap

    monkeypatch.setattr(repo_obj, "refs", racing)
    ctl.reload()
    assert pump(
        lambda: ctl.model is not None and ctl.model.complete and not ctl.loading, timeout=15
    )
    assert taken and ctl._refs_key == _refs_key(taken[0])  # not the key of the newer state
    monkeypatch.setattr(repo_obj, "refs", real)
    head = sh(repo, "rev-parse", "HEAD").strip()
    assert ctl._refs_key[0] != head
    ctl.refresh_now()  # sees the difference and reads the list again
    assert pump(
        lambda: ctl._refs_key[0] == head and ctl.model is not None and ctl.model.complete,
        timeout=15,
    )
    assert subjects(pane)[0] == "raced commit"


def test_load_more_after_a_hash_jump_keeps_the_filters_of_the_stream(u3k: Any, repo: Path) -> None:
    first = sh(repo, "rev-list", "--max-parents=0", "HEAD").strip()
    bulk_commits(repo, 130)
    pane = open_log(u3k, repo, **{"log": {"max_commits": 100}})
    ctl = pane.controller
    pane.text.SetValue(first[:10])
    pane._apply_filters()
    # the commit is beyond the cut: the jump reads on with the same filters (no text)
    assert pump(lambda: pane.list.selected_oid() == first, timeout=15)
    assert len(ctl.model) == 135 and not ctl.model.truncated
    assert not ctl.loading


def test_column_widths_are_read_off_the_gui_thread_and_saved_one_at_a_time(
    u3k: Any, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    from untitled3000.ui.git import log_controller

    pane = open_log(u3k, repo)
    ctl = pane.controller
    writes: list[tuple[int, int]] = []  # (thread id, graph width)
    real = log_controller._write_widths

    def counting(path: Path, key: str, widths: dict[str, int], auto: bool) -> None:
        writes.append((threading.get_ident(), widths["graph"]))
        real(path, key, widths, auto)

    monkeypatch.setattr(log_controller, "_write_widths", counting)
    for w in range(100, 130, 5):  # a drag: a request per step
        ctl.save_widths({"graph": w, "subject": 300, "author": 90, "date": 80}, False)
    assert pump(lambda: bool(writes) and not ctl._saving and ctl._pending_save is None, timeout=5)
    assert len(writes) <= 2 and writes[-1][1] == 125  # one pending write, the last wins
    assert all(tid != threading.get_ident() for tid, _ in writes)  # never on the GUI thread
    got: list[Any] = []
    ctl.load_widths_async(got.append)
    assert pump(lambda: bool(got), timeout=5)
    assert got[0][0]["graph"] == 125 and got[0][1] is False


def test_the_ref_tree_is_updated_in_place(u3k: Any, repo: Path) -> None:
    import dataclasses
    import time

    from untitled3000.services.git import RefInfo

    pane = open_log(u3k, repo)
    ctl = pane.controller
    assert pump(lambda: ctl.refs is not None and len(pane._walk()) > 3)
    base = ctl.refs
    tags = tuple(
        RefInfo(f"refs/tags/rel/{i // 100}/v{i}", f"rel/{i // 100}/v{i}", "tag", "a" * 40)
        for i in range(3000)
    )
    ctl.refs = dataclasses.replace(base, refs=base.refs + tags)
    t0 = time.perf_counter()
    pane.refs_changed()
    first = time.perf_counter() - t0
    tree = pane.tree
    items = {d.path: i for i, d in pane._walk() if d != "HEAD"}
    assert len(items) > 3000
    # the user opened a tag folder, selected the feature branch and looked at the tags
    folder = items["tags/rel"]
    deep = items["tags/rel/7"]
    tree.Expand(folder)
    tree.Expand(deep)
    leaf = next(i for p, i in items.items() if p.endswith("feature/x"))
    tree.UnselectAll()
    tree.SelectItem(leaf)
    assert pump(lambda: ctl.filters.refs == ("refs/heads/feature/x",), timeout=5)
    pump(lambda: ctl.model is not None and ctl.model.complete, timeout=10)
    # a tag appears and one vanishes
    changed = tags[:10] + tags[11:] + (RefInfo("refs/tags/new", "new", "tag", "b" * 40),)
    ctl.refs = dataclasses.replace(base, refs=base.refs + changed)
    t0 = time.perf_counter()
    pane.refs_changed()
    second = time.perf_counter() - t0
    after = {d.path: i for i, d in pane._walk() if d != "HEAD"}
    assert "tags/new" in after and "tags/rel/0/v10" not in after and "tags/rel/0/v9" in after
    assert tree.IsExpanded(after["tags/rel"]) and tree.IsExpanded(after["tags/rel/7"])
    assert not tree.IsExpanded(after["tags/rel/8"])
    assert [tree.GetItemData(i).path for i in tree.GetSelections()] == [
        "local/feature/x"
    ]  # the selection stayed; the filters did not change
    assert ctl.filters.refs == ("refs/heads/feature/x",)
    assert second < max(first, 1.0), (first, second)
    print(f"ref tree: full build {first * 1000:.0f} ms, in place {second * 1000:.0f} ms")


def test_show_history_clears_the_earlier_text_author_and_ref_filters(u3k: Any, repo: Path) -> None:
    pane = open_log(u3k, repo)
    ctl = pane.controller
    pane.text.SetValue("work")
    pane.author.SetValue("Test")
    pane.all_branches.SetValue(True)
    pane._apply_filters()
    assert pump(
        lambda: ctl.filters.text == "work" and ctl.model is not None and ctl.model.complete,
        timeout=5,
    )
    assert u3k.run_command("git.show_history", {"path": str(repo / "src" / "c.txt")})
    assert pump(
        lambda: (
            ctl.filters.paths == ("src/c.txt",) and ctl.model is not None and ctl.model.complete
        ),
        timeout=8,
    )
    f = ctl.filters
    assert (f.text, f.author, f.all_branches, f.refs) == ("", "", False, ("HEAD",))
    assert pane.text.GetValue() == "" and pane.author.GetValue() == ""
    assert not pane.all_branches.GetValue()
    assert subjects(pane) == ["second commit"]


class _Probe:
    """Replaces ``runner.stream``: the real git log for the first chunk, then it stalls (a
    long history). Records which streams started and which ended (their git was killed)."""

    def __init__(self, runner: Any, *, stall: bool = True) -> None:
        self.real = runner.stream
        self.stall = stall
        self.started = 0
        self.ended = 0

    @property
    def alive(self) -> int:
        return self.started - self.ended

    def __call__(self, args: Any, **kw: Any) -> Any:
        import contextlib

        async def gen() -> Any:
            self.started += 1
            try:
                async with contextlib.aclosing(self.real(args, **kw)) as chunks:
                    async for chunk in chunks:
                        yield chunk
                        break
                if self.stall:
                    import asyncio

                    await asyncio.sleep(3600)
            finally:
                self.ended += 1

        return gen()


def test_the_git_log_process_is_gone_after_close_filter_change_and_project_switch(
    u3k: Any, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pane = open_log(u3k, repo)
    ctl = pane.controller
    runner = ctl.state.repo.runner
    probe = _Probe(runner)
    monkeypatch.setattr(runner, "stream", probe)
    ctl.reload()
    assert pump(lambda: probe.alive == 1 and ctl.loading, timeout=10)
    # a filter change kills the running one and starts another
    pane.text.SetValue("work")
    pane._apply_filters()
    assert pump(lambda: probe.started == 2 and probe.ended == 1, timeout=10)
    assert probe.alive == 1
    # hiding the pane stops it
    assert u3k.run_command("view.toggle_git_log")
    assert pump(lambda: probe.alive == 0, timeout=10)
    assert not ctl.loading and ctl.stale
    # shown again: a stream runs; switching the project kills it
    assert u3k.run_command("view.toggle_git_log")
    assert pump(lambda: probe.alive == 1, timeout=10)
    other = repo.parent / "other"
    other.mkdir()
    u3k.workspace.switch(other)  # the real project switch (parks the workspace)
    assert pump(lambda: probe.alive == 0, timeout=10)
    assert ctl._load is None


def test_a_stale_portion_is_ignored_and_a_refresh_restarts_a_running_load(
    u3k: Any, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pane = open_log(u3k, repo)
    ctl = pane.controller
    runner = ctl.state.repo.runner
    probe = _Probe(runner)
    monkeypatch.setattr(runner, "stream", probe)
    ctl.reload()
    assert pump(lambda: probe.alive == 1 and ctl.loading, timeout=10)
    old = ctl._load
    rows = list(ctl.model.rows)  # whatever is there
    assert old is not None
    # a filter change while the stream runs: the old load's portion arrives late
    pane.text.SetValue("main")
    pane._apply_filters()
    assert pump(lambda: ctl._load is not old and probe.alive == 1, timeout=10)
    fresh = ctl._load
    before = len(fresh.model) if fresh else 0
    from untitled3000.services.git import GraphLayout

    extra = [rows[0]] if rows else []
    ctl._portion(old, extra, GraphLayout(4).feed(extra))
    ctl._finished(old, 1)
    assert len(old.model) == 0 and not old.done  # nothing was added, nothing finished
    assert ctl.loading and (len(fresh.model) if fresh else 0) == before
    # a ref moves while that load is still running: the refresh restarts it
    sh(repo, "tag", "late")
    ctl.refresh_now()
    assert pump(lambda: probe.started == 3 and probe.ended == 2 and probe.alive == 1, timeout=10)
    assert ctl.loading
    monkeypatch.setattr(runner, "stream", probe.real)
    ctl.reload()
    assert pump(
        lambda: ctl.model is not None and ctl.model.complete and not ctl.loading, timeout=10
    )
    assert probe.alive == 0


def test_copy_hash_runs_through_the_context_menu_command_path(u3k: Any, repo: Path) -> None:
    pane = open_log(u3k, repo)
    ctl = pane.controller
    row = ctl.model.rows[1]
    copied: list[str] = []

    class Clip:
        def Open(self) -> bool:
            return True

        def SetData(self, data: wx.TextDataObject) -> None:
            copied.append(data.GetText())

        def Close(self) -> None:
            pass

    real = wx.TheClipboard
    wx.TheClipboard = Clip()
    try:
        menu = pane.context_menu(row)
        labels = [i.GetItemLabelText() for i in menu.GetMenuItems()]
        assert labels[:2] == ["Copy Hash", "Copy Short Hash"]
        for item, want in zip(list(menu.GetMenuItems())[:2], (row.oid, row.oid[:7]), strict=True):
            menu.ProcessEvent(wx.CommandEvent(wx.wxEVT_MENU, item.GetId()))
            assert pump(lambda w=want: copied[-1:] == [w], timeout=5)  # type: ignore[misc]
        menu.Destroy()
    finally:
        wx.TheClipboard = real


def test_date_filter_runs_git_with_since_and_until_and_refuses_bad_text(
    u3k: Any, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from untitled3000.services.git.repo import GitRepo

    pane = open_log(u3k, repo)
    ctl = pane.controller
    streams: list[Any] = []
    real = GitRepo.log_stream

    def spy(self: Any, *a: Any, **kw: Any) -> Any:
        streams.append(kw.get("filters"))
        return real(self, *a, **kw)

    monkeypatch.setattr(GitRepo, "log_stream", spy)
    pane.since.SetValue("2026-03-03 13:00 +0000")  # typed: runs after the debounce
    assert pump(
        lambda: (
            ctl.model is not None
            and ctl.model.complete
            and subjects(pane) == ["Merge feature/x", "main work"]
        )
    )
    assert streams[-1].since == "2026-03-03 13:00 +0000"
    pane.since.SetValue("")
    pane.until.SetValue("2026-03-02 13:00 +0000")
    pane._apply_filters()
    assert pump(
        lambda: (
            ctl.model is not None
            and ctl.model.complete
            and subjects(pane) == ["second commit", "first commit"]
        )
    )
    assert streams[-1].until == "2026-03-02 13:00 +0000"
    # free text git can read: no error, the list is just empty (every commit is older)
    pane.until.SetValue("")
    pane.since.SetValue("2 weeks ago")
    pane._apply_filters()
    assert pump(lambda: ctl.model is not None and ctl.model.complete and subjects(pane) == [])
    assert not pane.error.IsShown()
    # bad text: a red hint, git does not run, the list stays
    runs = len(streams)
    pane.since.SetValue("banana")
    pane._apply_filters()
    assert pane.error.IsShown() and "banana" in pane.error.GetLabel()
    assert len(streams) == runs and ctl.filters.since == "2 weeks ago"
    # the text is fixed back to what runs: the hint goes
    pane.since.SetValue("2 weeks ago")
    pane._apply_filters()
    assert not pane.error.IsShown()


def _with_tags(pane: Any, count: int = 3000) -> None:
    import dataclasses

    from untitled3000.services.git import RefInfo

    ctl = pane.controller
    assert pump(lambda: ctl.refs is not None and len(pane._walk()) > 3)
    tags = tuple(
        RefInfo(f"refs/tags/rel/{i // 100}/v{i}", f"rel/{i // 100}/v{i}", "tag", "a" * 40)
        for i in range(count)
    )
    ctl.refs = dataclasses.replace(ctl.refs, refs=ctl.refs.refs + tags)
    pane.refs_changed()


def _found(pane: Any) -> list[str]:
    return sorted(d.ref.name for _i, d in pane._walk(pane.found) if d is not None and d.ref)


def test_ref_search_lists_a_capped_result_in_its_own_tree_and_escape_clears_it(
    u3k: Any, repo: Path
) -> None:
    import time

    pane = open_log(u3k, repo)
    ctl = pane.controller
    _with_tags(pane)
    full = len(pane._walk())
    assert full > 3000 and not pane.found.IsShown() and pane.tree.IsShown()
    # typed: the result tree follows after the debounce; matches keep their folders, any case
    pane.ref_search.SetValue("FEATURE")
    assert pump(lambda: _found(pane) == ["feature/x"], timeout=5)
    assert pane.found.IsShown() and not pane.tree.IsShown()
    names = [pane.found.GetItemText(i) for i, _d in pane._walk(pane.found)]
    assert "Local" in names and "feature" in names and "Tags" not in names
    # a burst of keys on 3000 tags: each is a small rebuild; a huge result is capped
    timings = []
    for text in ("v", "v1", "v12", "v123", "v12345", "v29"):
        pane.ref_search.ChangeValue(text)
        t0 = time.perf_counter()
        pane.apply_ref_search()
        timings.append((time.perf_counter() - t0) * 1000)
    print("ref search per key (ms):", [round(t) for t in timings])
    assert max(timings) < 500, timings
    assert len(_found(pane)) == 111  # v29, v290-v299, v2900-v2999
    pane.ref_search.ChangeValue("v")
    pane.apply_ref_search()
    shown = _found(pane)
    assert len(shown) == 200  # the cap
    last = [pane.found.GetItemText(i) for i, _d in pane._walk(pane.found)][-1]
    assert "more" in last and "refine" in last
    assert not pane.found.IsExpanded(pane.found.GetFirstChild(pane.found.GetRootItem())[0])
    # the log's own filters did not move while searching
    assert ctl.filters.refs == ("HEAD",)
    # Esc clears it: the full tree is back at once, untouched
    esc = wx.KeyEvent(wx.wxEVT_CHAR_HOOK)
    esc.SetKeyCode(wx.WXK_ESCAPE)
    esc.SetEventObject(pane.ref_search)
    t0 = time.perf_counter()
    pane.ref_search.GetEventHandler().ProcessEvent(esc)
    assert (time.perf_counter() - t0) * 1000 < 500
    assert pane.ref_search.GetValue() == ""
    assert pane.tree.IsShown() and not pane.found.IsShown() and len(pane._walk()) == full


def test_a_small_search_opens_its_folders_and_the_users_closing_stays(u3k: Any, repo: Path) -> None:
    pane = open_log(u3k, repo)
    _with_tags(pane, 300)
    pane.ref_search.ChangeValue("v29")
    pane.apply_ref_search()
    tags = next(i for i, d in pane._walk(pane.found) if d.path == "tags")
    assert pane.found.IsExpanded(tags)  # few matches: opened
    pane.found.Collapse(tags)
    pane.controller.refs = pane.controller.refs  # a refresh of the refs under the same query
    pane.refs_changed()
    tags = next(i for i, d in pane._walk(pane.found) if d.path == "tags")
    assert not pane.found.IsExpanded(tags)  # the user closed it: it stays closed


def test_hidden_refs_stay_selected_while_searching_and_editing_filters(
    u3k: Any, repo: Path
) -> None:
    pane = open_log(u3k, repo)
    ctl = pane.controller
    leaf = next(i for i, d in pane._walk() if d != "HEAD" and d.path == "local/feature/x")
    pane.tree.UnselectAll()
    pane.tree.SelectItem(leaf)
    assert pump(lambda: ctl.filters.refs == ("refs/heads/feature/x",), timeout=5)
    assert pump(lambda: ctl.model is not None and ctl.model.complete)
    # a search that hides it, then an edit of the text filter: the refs are not rewritten
    pane.ref_search.ChangeValue("v1")
    pane.apply_ref_search()
    assert _found(pane) == ["v1"]
    pane.text.SetValue("work")
    pane._apply_filters()
    assert ctl.filters.text == "work" and ctl.filters.refs == ("refs/heads/feature/x",)
    assert pump(lambda: _saved(u3k, ctl).get("filters", {}).get("text") == "work", timeout=5)
    assert _saved(u3k, ctl)["filters"]["refs"] == ["refs/heads/feature/x"]
    # selecting a visible ref adds to / replaces only what is visible: v1 joins, the hidden one
    # stays; clicking it away drops only it
    item = next(i for i, d in pane._walk(pane.found) if d.ref is not None)
    pane.found.SelectItem(item)
    pane._apply_filters()
    assert set(ctl.filters.refs) == {"refs/heads/feature/x", "refs/tags/v1"}
    pane.found.UnselectAll()
    pane._apply_filters()
    assert ctl.filters.refs == ("refs/heads/feature/x",)
    # the search is cleared: the full tree shows the hidden selection again
    pane.clear_ref_search()
    assert [pane.tree.GetItemData(i).path for i in pane.tree.GetSelections()] == ["local/feature/x"]


def _views_file(u3k: Any) -> Path:
    from untitled3000.services.git import log_views

    return u3k.app.paths.data_dir / log_views.FILE_NAME


def _saved(u3k: Any, ctl: Any) -> dict[str, Any]:
    from untitled3000.services.git import log_views

    return log_views.read_entry(_views_file(u3k), ctl._project_key())


def _restart_pane(u3k: Any, pane: Any) -> None:
    """What closing the project and opening it again does to the Git Log: everything it holds
    is forgotten; the next open reads the file."""
    ctl = pane.controller
    ctl.workspace_left()
    assert ctl.state is None and ctl.filters.text == "" and ctl.favorites == []
    assert u3k.run_command("git.show_log")
    assert pump(lambda: ctl.model is not None and ctl.model.complete and ctl.state is not None)


def test_filters_are_remembered_per_project_and_restored(
    u3k: Any, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pane = open_log(u3k, repo)
    ctl = pane.controller
    pane.text.SetValue("work")
    pane.author.SetValue("Test")
    pane.since.SetValue("2026-03-01 00:00 +0000")
    pane.until.SetValue("2026-03-31")
    pane.regex.SetValue(True)
    pane.match_case.SetValue(True)
    pane.all_branches.SetValue(True)
    pane._apply_filters()
    assert pump(
        lambda: (
            ctl.model is not None
            and ctl.model.complete
            and sorted(subjects(pane)) == ["feature work", "main work"]
        )
    )
    assert pump(lambda: _views_file(u3k).exists() and "work" in _views_file(u3k).read_text("utf-8"))
    _restart_pane(u3k, pane)
    assert pane.text.GetValue() == "work" and pane.author.GetValue() == "Test"
    assert (
        pane.since.GetValue() == "2026-03-01 00:00 +0000" and pane.until.GetValue() == "2026-03-31"
    )
    assert pane.regex.GetValue() and pane.match_case.GetValue() and pane.all_branches.GetValue()
    assert pump(
        lambda: (
            ctl.model is not None
            and ctl.model.complete
            and sorted(subjects(pane)) == ["feature work", "main work"]
        )
    )
    # a ref selection is restored too (and selected in the tree)
    leaf = next(i for i, d in pane._walk() if d != "HEAD" and d.path == "local/feature/x")
    pane.all_branches.SetValue(False)
    pane.tree.UnselectAll()
    pane.tree.SelectItem(leaf)
    assert pump(lambda: ctl.filters.refs == ("refs/heads/feature/x",), timeout=5)
    assert pump(lambda: "feature/x" in _views_file(u3k).read_text("utf-8"))
    _restart_pane(u3k, pane)
    assert ctl.filters.refs == ("refs/heads/feature/x",)
    assert [pane.tree.GetItemData(i).path for i in pane.tree.GetSelections()] == ["local/feature/x"]
    # another project has an entry of its own: this one's filters do not leak into it
    ctl.workspace_left()
    monkeypatch.setattr(ctl, "_project_key", lambda: "another-project")
    assert u3k.run_command("git.show_log")
    assert pump(lambda: ctl.state is not None and ctl.model is not None and ctl.model.complete)
    assert ctl.filters.text == "" and ctl.filters.refs == ("HEAD",) and ctl.favorites == []
    assert len(subjects(pane)) == 5


def test_show_history_does_not_touch_the_remembered_filters(u3k: Any, repo: Path) -> None:
    pane = open_log(u3k, repo)
    ctl = pane.controller
    pane.text.SetValue("work")
    pane._apply_filters()
    assert pump(lambda: ctl.model is not None and ctl.model.complete and _views_file(u3k).exists())
    assert pump(lambda: "work" in _views_file(u3k).read_text("utf-8"))
    assert u3k.run_command("git.show_history", {"path": str(repo / "src" / "c.txt")})
    assert pump(
        lambda: (
            ctl.filters.paths == ("src/c.txt",) and ctl.model is not None and ctl.model.complete
        ),
        timeout=8,
    )
    assert ctl.filters.text == ""  # G2: Show History starts clean ...
    _restart_pane(u3k, pane)
    assert ctl.filters.text == "work" and ctl.filters.paths == ()  # ... but forgets nothing


def test_remembered_refs_that_no_longer_exist_are_dropped_one_by_one(u3k: Any, repo: Path) -> None:
    from untitled3000.services.git import log_views
    from untitled3000.ui.git.log_controller import _filters_json

    pane = open_log(u3k, repo)
    ctl = pane.controller
    key = ctl._project_key()
    ctl.workspace_left()
    both = dataclasses_replace(ctl.filters, refs=("refs/heads/gone", "refs/tags/v1"))
    log_views.write_entry(_views_file(u3k), key, {"filters": _filters_json(both)})
    assert u3k.run_command("git.show_log")
    assert pump(
        lambda: (
            ctl.filters.refs == ("refs/tags/v1",) and ctl.model is not None and ctl.model.complete
        ),
        timeout=8,
    )
    assert sorted(subjects(pane)) == ["first commit", "second commit"] and not pane.error.IsShown()
    # nothing is written for the repair: the file still has what it had
    assert _saved(u3k, ctl)["filters"]["refs"] == ["refs/heads/gone", "refs/tags/v1"]
    # none left: HEAD
    only = dataclasses_replace(ctl.filters, refs=("refs/heads/gone",))
    ctl.workspace_left()
    log_views.write_entry(_views_file(u3k), key, {"filters": _filters_json(only)})
    assert u3k.run_command("git.show_log")
    assert pump(
        lambda: ctl.filters.refs == ("HEAD",) and ctl.model is not None and ctl.model.complete,
        timeout=8,
    )
    assert len(subjects(pane)) == 5


def test_a_second_repository_of_the_project_opens_with_what_was_just_saved(
    u3k: Any, repo: Path
) -> None:
    pane = open_log(u3k, repo)
    ctl = pane.controller
    state = ctl.state
    assert u3k.run_command("git.toggle_favorite_ref", {"ref": "refs/heads/feature/x"})
    # another repository of the same project is opened: memory, not the old file content
    ctl.state = None
    ctl.open(state)
    assert pump(lambda: ctl.state is state)
    assert ctl.favorites == ["refs/heads/feature/x"]
    assert u3k.run_command("git.toggle_favorite_ref", {"ref": "refs/tags/v1"})
    assert pump(
        lambda: _saved(u3k, ctl).get("favorites") == ["refs/heads/feature/x", "refs/tags/v1"],
        timeout=5,
    )


def test_enter_on_the_load_more_row_reads_on_and_opens_no_diff(u3k: Any, repo: Path) -> None:
    bulk_commits(repo, 130)
    pane = open_log(u3k, repo, **{"log": {"max_commits": 100}})
    ctl = pane.controller
    click_row(pane.list, 0)
    assert pump(lambda: ctl.selected is not None)
    pane.list._sel = len(ctl.model)  # the "Load more" row has the selection (no load started)
    tabs = u3k.notebook.GetPageCount()
    assert u3k.run_command("git.log_open_diff")
    assert pump(
        lambda: ctl.model is not None and len(ctl.model) > 100 and ctl.model.complete, timeout=15
    )
    assert u3k.notebook.GetPageCount() == tabs


def test_no_save_without_a_project_folder_and_a_full_file_fits_the_read_limit() -> None:
    from untitled3000.services.git import log_views as lv

    worst = {
        "filters": {
            "text": "x" * lv.MAX_TEXT,
            "author": "x" * lv.MAX_TEXT,
            "since": "2" * lv.MAX_DATE,
            "until": "2" * lv.MAX_DATE,
            "refs": ["refs/heads/" + "x" * (lv.MAX_REF - 11)] * lv.MAX_REFS,
        },
        "favorites": ["refs/tags/" + "y" * (lv.MAX_REF - 10)] * lv.MAX_FAVORITES,
    }
    import json

    size = len(json.dumps({"k" * lv.MAX_KEY: worst}))
    assert size * lv.MAX_PROJECTS < lv.READ_LIMIT / 2, size


def dataclasses_replace(obj: Any, **kw: Any) -> Any:
    import dataclasses

    return dataclasses.replace(obj, **kw)


def test_favourite_refs_are_starred_grouped_on_top_and_remembered(u3k: Any, repo: Path) -> None:
    pane = open_log(u3k, repo)
    ctl = pane.controller
    tree = pane.tree
    top = [tree.GetItemText(c) for c in _children(tree, tree.GetRootItem())]
    assert top == ["HEAD (main)", "Local", "Tags"]
    # the right-click menu of a branch offers the star; choosing it runs the command
    item = next(i for i, d in pane._walk() if d != "HEAD" and d.path == "local/feature/x")
    menu_labels: list[str] = []
    real_popup = wx.Window.PopupMenu

    def capture(self: Any, menu: wx.Menu, *a: Any) -> bool:
        menu_labels.extend(m.GetItemLabelText() for m in menu.GetMenuItems())
        wx.CallAfter(lambda: None)
        first = menu.GetMenuItems()[0]
        menu.ProcessEvent(wx.CommandEvent(wx.wxEVT_MENU, first.GetId()))
        return True

    wx.Window.PopupMenu = capture  # type: ignore[method-assign,assignment]
    try:
        evt = wx.TreeEvent(wx.wxEVT_TREE_ITEM_MENU, tree, item)
        tree.GetEventHandler().ProcessEvent(evt)
    finally:
        wx.Window.PopupMenu = real_popup  # type: ignore[method-assign]
    assert menu_labels == ["Add to Favourites"]
    assert pump(lambda: ctl.favorites == ["refs/heads/feature/x"], timeout=5)
    top = [tree.GetItemText(c) for c in _children(tree, tree.GetRootItem())]
    assert top == ["HEAD (main)", "Favourites", "Local", "Tags"]
    fav = _children(tree, tree.GetRootItem())[1]
    assert [tree.GetItemText(c) for c in _children(tree, fav)] == ["feature/x"]
    assert tree.IsExpanded(fav)
    starred = next(i for i, d in pane._walk() if d != "HEAD" and d.path == "local/feature/x")
    assert tree.GetItemText(starred) == "\u2605 x"
    # a tag through the command on the selection
    tag = next(i for i, d in pane._walk() if d != "HEAD" and d.path == "tags/v1")
    tree.UnselectAll()
    tree.SelectItem(tag)
    assert pump(lambda: ctl.filters.refs == ("refs/tags/v1",), timeout=5)
    assert u3k.run_command("git.toggle_favorite_ref")
    assert pump(lambda: ctl.favorites == ["refs/heads/feature/x", "refs/tags/v1"], timeout=5)
    assert pump(lambda: _saved(u3k, ctl).get("favorites") == ctl.favorites, timeout=5)
    # the pane is opened again later: the favourites are back
    _restart_pane(u3k, pane)
    assert ctl.favorites == ["refs/heads/feature/x", "refs/tags/v1"]
    fav = _children(tree, tree.GetRootItem())[1]
    assert [tree.GetItemText(c) for c in _children(tree, fav)] == ["feature/x", "v1"]
    # the star is taken off again, the group goes
    assert u3k.run_command("git.toggle_favorite_ref", {"ref": "refs/heads/feature/x"})
    assert u3k.run_command("git.toggle_favorite_ref", {"ref": "refs/tags/v1"})
    assert pump(lambda: ctl.favorites == [], timeout=5)
    assert [tree.GetItemText(c) for c in _children(tree, tree.GetRootItem())][1] == "Local"


def _children(tree: Any, item: Any) -> list[Any]:
    out = []
    child, cookie = tree.GetFirstChild(item)
    while child.IsOk():
        out.append(child)
        child, cookie = tree.GetNextChild(item, cookie)
    return out


def key(u3k: Any, pane: Any, code: int, *, ctrl: bool = False, shift: bool = False) -> None:
    """A key pressed in the commit list, as the window's key hook gets it."""
    evt = wx.KeyEvent(wx.wxEVT_CHAR_HOOK)
    evt.SetKeyCode(code)
    evt.SetControlDown(ctrl)
    evt.SetShiftDown(shift)
    evt.SetEventObject(pane.list)
    u3k.GetEventHandler().ProcessEvent(evt)


def test_j_k_enter_and_ctrl_c_in_the_list(
    u3k: Any, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pane = open_log(u3k, repo)
    ctl = pane.controller
    focus: list[Any] = [pane.list]
    monkeypatch.setattr(wx.Window, "FindFocus", staticmethod(lambda: focus[0]))
    assert u3k.context_keys()["git_log_list_focus"] is True
    key(u3k, pane, ord("J"))
    assert pump(lambda: pane.list.selection == 0)
    key(u3k, pane, ord("J"))
    assert pump(lambda: pane.list.selection == 1)
    key(u3k, pane, ord("K"))
    assert pump(lambda: pane.list.selection == 0)
    oid = ctl.selected
    assert oid == ctl.model.rows[0].oid
    # Ctrl+C copies the hash, Ctrl+Shift+C the short one
    copied: list[str] = []
    monkeypatch.setattr("untitled3000.ui.sidebar.copy_text", copied.append)
    key(u3k, pane, ord("C"), ctrl=True)
    assert pump(lambda: copied == [oid])
    key(u3k, pane, ord("C"), ctrl=True, shift=True)
    assert pump(lambda: copied == [oid, oid[:7]])
    # Enter opens the DIFF of the first changed file (before or after the files arrived)
    before = u3k.notebook.GetPageCount()
    key(u3k, pane, wx.WXK_RETURN)
    assert pump(lambda: u3k.notebook.GetPageCount() == before + 1, timeout=8)
    # in a filter box the same keys are typing: nothing happens
    focus[0] = pane.text
    assert u3k.context_keys()["git_log_list_focus"] is False
    assert u3k.context_keys()["git_log_focus"] is True
    key(u3k, pane, ord("J"))
    pump(lambda: False, timeout=0.3)
    assert pane.list.selection == 0


def test_a_collapsed_lane_arrow_has_a_tooltip_and_a_click_jumps_to_its_other_end(
    u3k: Any, repo: Path
) -> None:
    from untitled3000.services.git.graph import STUB

    pane = open_log(u3k, repo, log={"max_lanes": 1})
    lst = pane.list
    graphs = pane.controller.model.graphs
    out = next(n for n, g in enumerate(graphs) if any(s.kind == STUB for s in g.own))
    back = next(n for n, g in enumerate(graphs) if g.stub_in)
    assert back > out
    st = lst.style
    arrow_x = st.pad + st.lane_w // 2 + graphs[out].col * st.lane_w + st.radius + 3
    y_out = (out - lst.first_row()) * st.row_h + st.row_h // 2

    def hover(x: int, y: int) -> None:
        evt = wx.MouseEvent(wx.wxEVT_MOTION)
        evt.SetPosition(wx.Point(x, y))
        lst.GetEventHandler().ProcessEvent(evt)

    hover(arrow_x, y_out)
    tip = lst.GetToolTipText()
    assert "lane collapsed" in tip and f"{back - out} rows away" in tip
    # the arrow above the commit where the lane comes back shows the other end too
    cx = st.pad + st.lane_w // 2 + graphs[back].col * st.lane_w
    y_in = (back - lst.first_row()) * st.row_h + st.row_h // 2 - st.radius - 2
    hover(cx, y_in)
    assert f"{back - out} rows above" in lst.GetToolTipText()
    hover(1, y_out)  # no arrow there
    assert lst.GetToolTipText() == ""
    # a click on the arrow selects the row where the lane resumes; beside it, its own row
    down = wx.MouseEvent(wx.wxEVT_LEFT_DOWN)
    down.SetPosition(wx.Point(arrow_x, y_out))
    lst.GetEventHandler().ProcessEvent(down)
    assert lst.selection == back
    down.SetPosition(wx.Point(cx, y_in))
    lst.GetEventHandler().ProcessEvent(down)
    assert lst.selection == out


def test_a_theme_change_repaints_the_graph_with_the_new_lane_colours(u3k: Any, repo: Path) -> None:
    from pathlib import Path as P

    import untitled3000
    from untitled3000.core.theme import load_theme
    from untitled3000.services.git.logview import contrast_ratio

    pane = open_log(u3k, repo)
    lst = pane.list
    model = pane.controller.model
    n = next(i for i, r in enumerate(model.rows) if len(r.parents) == 1)
    seen: dict[str, tuple[str, ...]] = {}
    for name in ("untitled-dark", "untitled-light"):
        theme = load_theme(P(untitled3000.__file__).parent / "data" / "themes" / f"{name}.jsonc")
        pane.apply_theme(theme)
        st = lst.style
        assert st.palette != ()
        bg = theme.color("background")
        assert all(contrast_ratio(c, bg) >= 3.0 for c in st.palette)  # readable on this theme
        bmp = wx.Bitmap(
            max(lst.GetClientSize().width, 400), max(lst.GetClientSize().height, 200), 24
        )
        dc = wx.MemoryDC(bmp)
        lst.render(dc)
        dc.SelectObject(wx.NullBitmap)
        g = model.graphs[n]
        x = st.pad + st.lane_w // 2 + g.col * st.lane_w
        y = (n - lst.first_row()) * st.row_h + st.row_h // 2
        img = bmp.ConvertToImage()
        got = (img.GetRed(x, y), img.GetGreen(x, y), img.GetBlue(x, y))
        assert got == wx.Colour(st.palette[g.color % len(st.palette)]).Get(False), name
        seen[name] = st.palette
    assert seen["untitled-dark"] != seen["untitled-light"]
