"""Lazy restored tabs (ui/lazy_tabs.py): only the active tab gets an editor at restore."""

from __future__ import annotations

import threading
from pathlib import Path

import pytest
import wx

from tests.ui.conftest import Answers, pump, wait_project, wait_tabs
from untitled3000.core.paths import normalize_path
from untitled3000.core.session import GroupState, Session, SidebarState, ViewState
from untitled3000.core.textfile import TextFormat
from untitled3000.ui.editor.page import EditorPage
from untitled3000.ui.lazy_tabs import TabPlaceholder
from untitled3000.ui.workspace import capture


def _project(tmp_path: Path, n: int = 4, lines: int = 300) -> tuple[Path, list[Path]]:
    root = normalize_path(tmp_path / "lazy")
    root.mkdir()
    files = []
    for i in range(n):
        f = root / f"f{i}.py"
        body = "".join(f"def fn{j}():\n    return {j}\n\n" for j in range(lines // 3))
        f.write_bytes(body.encode())
        files.append(f)
    return root, files


def _state(path: Path, *, caret: int = 0, top: int = 0, folded: list[int] | None = None):
    return ViewState(
        path=path,
        display_name=path.name,
        syntax="python",
        selections=[(caret, caret)],
        first_visible_line=top,
        folded_lines=folded or [],
    )


def _save(frame, root: Path, tabs: list[ViewState], active: int = 0, buffers=None) -> None:
    session = Session(project_root=root, groups=[GroupState(tabs, active)], sidebar=SidebarState())
    frame.app.sessions.save(session, buffers or {}, {})


def _placeholders(frame) -> list[TabPlaceholder]:
    return frame.lazy.placeholders()


def test_restore_builds_only_the_active_tab(u3k, tmp_path: Path) -> None:
    root, files = _project(tmp_path)
    _save(u3k, root, [_state(f) for f in files], active=2)
    u3k.workspace.load(root)
    # every tab is there at once, as placeholders; no editor yet
    assert u3k.notebook.GetPageCount() == 4
    assert [u3k.notebook.GetPageText(i) for i in range(4)] == [f.name for f in files]
    wait_project(u3k)
    wait_tabs(u3k)
    views = u3k.views()
    assert [v.buffer.path for v in views] == [files[2]]  # only the active one is an editor
    assert u3k.active_view() is views[0]
    assert len(_placeholders(u3k)) == 3
    assert u3k.notebook.GetPageCount() == 4  # in place: no extra or missing tab
    assert u3k.notebook.GetPage(2) is views[0].page


def test_activating_a_placeholder_restores_carets_scroll_and_folds(u3k, tmp_path: Path) -> None:
    root, files = _project(tmp_path, lines=600)
    caret = 2000
    target = _state(files[1], caret=caret, top=40, folded=[0, 3])
    _save(u3k, root, [_state(files[0]), target], active=0)
    u3k.workspace.load(root)
    wait_project(u3k)
    wait_tabs(u3k)
    assert isinstance(u3k.notebook.GetPage(1), TabPlaceholder)
    u3k.notebook.SetSelection(1)
    assert pump(lambda: u3k.active_view() is not None and u3k.active_view().buffer.path == files[1])
    v = u3k.active_view()
    assert v.GetCurrentPos() == caret
    assert v.DocLineFromVisible(v.GetFirstVisibleLine()) == 40
    assert not v.GetFoldExpanded(0) and not v.GetFoldExpanded(3)
    assert v.GetFoldExpanded(6)
    assert u3k.notebook.GetPage(1) is v.page  # the real page took the placeholder's place
    assert not _placeholders(u3k)


def test_capture_writes_placeholders_back_unchanged(u3k, tmp_path: Path) -> None:
    root, files = _project(tmp_path)
    states = [
        _state(f, caret=10 * i, top=i, folded=[3] if i == 3 else None) for i, f in enumerate(files)
    ]
    _save(u3k, root, states, active=1)
    u3k.workspace.load(root)
    wait_project(u3k)
    wait_tabs(u3k)
    session, buffers, _ = capture(u3k)
    tabs = session.groups[0].tabs
    assert [t.path for t in tabs] == files
    assert session.groups[0].active == 1
    for i in (0, 2, 3):  # never shown: exactly what was saved
        assert tabs[i] == states[i]
    assert buffers == {}


def test_open_file_of_a_placeholder_path_materialises_it(u3k, tmp_path: Path) -> None:
    root, files = _project(tmp_path)
    _save(u3k, root, [_state(f, caret=5) for f in files], active=0)
    u3k.workspace.load(root)
    wait_project(u3k)
    wait_tabs(u3k)
    got = []
    u3k.open_file(files[3], then=got.append)
    assert pump(lambda: bool(got))
    assert got[0].buffer.path == files[3]
    assert u3k.active_view() is got[0]
    assert got[0].GetCurrentPos() == 5  # the saved caret, then the caller's callback
    assert u3k.notebook.GetPageCount() == 4  # not opened twice
    assert u3k.notebook.GetPage(3) is got[0].page


def test_open_file_of_a_placeholder_whose_file_is_gone_reports_the_failure(
    u3k, tmp_path: Path
) -> None:
    root, files = _project(tmp_path)
    _save(u3k, root, [_state(f) for f in files], active=0)
    u3k.workspace.load(root)
    wait_project(u3k)
    wait_tabs(u3k)
    files[3].unlink()
    got, failed = [], []
    u3k.open_file(files[3], then=got.append, on_error=failed.append)
    assert pump(lambda: bool(failed))
    assert isinstance(failed[0], FileNotFoundError) and not got


@pytest.mark.parametrize("change", ["binary", "folder", "closed"])
def test_open_file_of_a_placeholder_reports_why_it_did_not_open(
    u3k, tmp_path: Path, change: str
) -> None:
    root, files = _project(tmp_path)
    _save(u3k, root, [_state(f) for f in files], active=0)
    u3k.workspace.load(root)
    wait_project(u3k)
    wait_tabs(u3k)
    target = files[3]
    if change == "binary":
        target.write_bytes(bytes(range(256)) * 8)
    elif change == "folder":
        target.unlink()
        target.mkdir()
    got, failed = [], []
    u3k.open_file(target, then=got.append, on_error=failed.append)
    if change == "closed":
        ph = u3k.lazy.find(target)
        u3k.lazy.close(ph)  # the tab goes while its file is being read
    assert pump(lambda: bool(failed) or bool(got))
    assert not got
    expected = {"binary": ValueError, "folder": IsADirectoryError, "closed": RuntimeError}
    assert isinstance(failed[0], expected[change])


def test_close_others_and_save_all_with_placeholders(u3k, tmp_path: Path) -> None:
    root, files = _project(tmp_path)
    _save(u3k, root, [_state(f) for f in files], active=0)
    u3k.workspace.load(root)
    wait_project(u3k)
    wait_tabs(u3k)
    u3k.save_all()  # placeholders are never dirty: nothing to do, nothing breaks
    assert u3k.run_command("tab.close_others", {"index": 0})
    assert pump(lambda: u3k.notebook.GetPageCount() == 1)
    assert not _placeholders(u3k)
    assert set(u3k.closed_paths) >= set(files[1:])  # remembered for Reopen Closed Tab
    assert u3k.run_command("tab.close")
    assert pump(lambda: u3k.notebook.GetPageCount() == 0)


def test_tab_close_button_on_a_placeholder(u3k, tmp_path: Path) -> None:
    root, files = _project(tmp_path, n=2)
    _save(u3k, root, [_state(f) for f in files], active=0)
    u3k.workspace.load(root)
    wait_project(u3k)
    wait_tabs(u3k)
    ph = u3k.notebook.GetPage(1)
    assert isinstance(ph, TabPlaceholder)
    u3k.lazy.close(ph)
    assert u3k.notebook.GetPageCount() == 1
    assert files[1] in u3k.closed_paths


def test_hot_exit_buffer_stays_safe_and_is_built_after_the_active_tab(u3k, tmp_path: Path) -> None:
    root, files = _project(tmp_path, n=2)
    dirty = ViewState(
        path=files[1],
        display_name=files[1].name,
        syntax="python",
        selections=[(3, 3)],
        dirty=True,
        buffer_id="b1",
    )
    _save(
        u3k,
        root,
        [_state(files[0]), dirty],
        active=0,
        buffers={"b1": ("unsaved text\n", TextFormat())},
    )
    u3k.workspace.load(root)
    # before anything was built, the session still has the unsaved text (a fresh id)
    session, buffers, _ = capture(u3k)
    bid = session.groups[0].tabs[1].buffer_id
    assert bid and bid != "b1" and buffers[bid][0] == "unsaved text\n"
    wait_project(u3k)
    wait_tabs(u3k)
    views = {v.buffer.path: v for v in u3k.views()}
    assert set(views) == set(files)  # the hot-exit tab was realised eagerly
    assert views[files[1]].dirty and views[files[1]].GetText() == "unsaved text\n"
    assert u3k.active_view() is views[files[0]]  # the selection stayed on the active tab
    assert u3k.notebook.GetPage(1) is views[files[1]].page


def test_close_all_asks_about_a_hot_exit_placeholder(u3k, tmp_path: Path, monkeypatch) -> None:
    answers = Answers(monkeypatch)
    answers.save = "cancel"
    root, files = _project(tmp_path, n=2)
    dirty = ViewState(path=files[1], display_name=files[1].name, dirty=True, buffer_id="b9")
    _save(u3k, root, [_state(files[0]), dirty], buffers={"b9": ("x\n", TextFormat())})
    u3k.workspace.load(root)  # no pumping: the hot-exit tab is still a placeholder
    assert any(ph.dirty for ph in _placeholders(u3k))
    assert not u3k.close_all()  # realised first, so the question covers its unsaved text
    assert answers.calls and "f1.py" in str(answers.calls[-1])
    assert any(v.dirty for v in u3k.views())


def test_placeholder_of_a_vanished_file_is_dropped(u3k, tmp_path: Path) -> None:
    root, files = _project(tmp_path, n=3)
    _save(u3k, root, [_state(f) for f in files], active=0)
    files[2].unlink()
    u3k.workspace.load(root)
    wait_project(u3k)
    wait_tabs(u3k)
    assert pump(lambda: u3k.notebook.GetPageCount() == 2)  # background existence check
    assert [ph.path for ph in _placeholders(u3k)] == [files[1]]
    # vanished between the check and the activation: dropped when its read fails
    files[1].unlink()
    u3k.notebook.SetSelection(1)
    assert pump(lambda: u3k.notebook.GetPageCount() == 1)
    assert u3k.active_view() is not None and u3k.active_view().buffer.path == files[0]


def test_vanished_active_tab_moves_on_and_restore_completes(u3k, tmp_path: Path) -> None:
    root, files = _project(tmp_path, n=3)
    dirty = ViewState(path=files[2], display_name=files[2].name, dirty=True, buffer_id="b5")
    _save(
        u3k,
        root,
        [_state(files[0]), _state(files[1]), dirty],
        active=0,
        buffers={"b5": ("kept\n", TextFormat())},
    )
    files[0].unlink()  # the active tab's file
    u3k.workspace.load(root)
    wait_project(u3k)
    assert pump(lambda: u3k.notebook.GetPageCount() == 2)
    wait_tabs(u3k)
    views = {v.buffer.path: v for v in u3k.views()}
    assert set(views) == {files[1], files[2]}  # the neighbour got built, the hot-exit tab too
    assert views[files[2]].GetText() == "kept\n" and views[files[2]].dirty


def test_restore_makes_no_file_system_calls_on_the_gui_thread(
    u3k, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, files = _project(tmp_path)
    (root / ".untitled").mkdir()
    (root / ".untitled" / "project.json").write_bytes(b'{"settings": {"editor.tab_size": 3}}')
    _save(u3k, root, [_state(f) for f in files], active=1)
    gui = threading.get_ident()
    calls: list[str] = []
    for name in ("exists", "is_dir", "is_file", "stat"):
        real = getattr(Path, name)

        def guarded(self, *a, _real=real, _name=name, **kw):
            if threading.get_ident() == gui and str(self).startswith(str(root)):
                calls.append(f"{_name} {self}")
            return _real(self, *a, **kw)

        monkeypatch.setattr(Path, name, guarded)
    u3k.workspace.load(root)
    assert calls == []  # load + restore: no stat of the project on the GUI thread
    wait_project(u3k)
    wait_tabs(u3k)
    monkeypatch.undo()
    assert u3k.active_view().buffer.path == files[1]
    assert u3k.app.settings.get("editor.tab_size") == 3  # project.json read in the background
    assert u3k.sidebar is not None and u3k.sidebar.root == root


def test_park_and_resume_keep_placeholders(u3k, tmp_path: Path) -> None:
    root, files = _project(tmp_path)
    other = normalize_path(tmp_path / "other")
    other.mkdir()
    _save(u3k, root, [_state(f) for f in files], active=0)
    u3k.workspace.load(root)
    wait_project(u3k)
    wait_tabs(u3k)
    u3k.workspace.switch(other)
    wait_project(u3k)
    assert u3k.notebook.GetPageCount() == 0
    u3k.workspace.switch(root)  # warm: the same pages, still placeholders
    assert u3k.notebook.GetPageCount() == 4
    assert len(_placeholders(u3k)) == 3
    assert u3k.active_view() is not None and u3k.active_view().buffer.path == files[0]
    u3k.notebook.SetSelection(2)
    assert pump(lambda: u3k.active_view() is not None and u3k.active_view().buffer.path == files[2])


def test_placeholder_in_another_tab_group_stays_in_its_group(u3k, tmp_path: Path) -> None:
    root, files = _project(tmp_path)
    _save(u3k, root, [_state(f) for f in files], active=0)
    u3k.workspace.load(root)
    wait_project(u3k)
    wait_tabs(u3k)
    nb = u3k.notebook
    u3k._bulk = True  # splitting selects the page: keep it a placeholder for this test
    try:
        nb.Split(3, wx.RIGHT)  # the last (placeholder) tab gets its own group
        nb.SetSelection(nb.GetPageIndex(u3k.views()[0].page))
    finally:
        u3k._bulk = False
    pump(lambda: False, timeout=0.05)
    ph = next(p for p in _placeholders(u3k) if p.path == files[3])
    right = nb.group_of(ph)
    assert right is not None and right != nb.group_of(u3k.views()[0].page)
    got = []
    u3k.open_file(files[3], focus=False, select=False, then=got.append)  # not selected
    assert pump(lambda: bool(got))
    page = got[0].page
    assert isinstance(page, EditorPage)
    assert nb.group_of(page) == right
    assert nb.group_selection(right) is page  # still the tab shown in that group
    assert u3k.active_view().buffer.path == files[0]  # the selection did not move


def test_goto_anything_lists_placeholders_as_open_files(u3k, tmp_path: Path) -> None:
    from untitled3000.ui.goto_anything import GotoAnything

    root, files = _project(tmp_path)
    _save(u3k, root, [_state(f) for f in files], active=0)
    u3k.workspace.load(root)
    wait_project(u3k)
    wait_tabs(u3k)
    assert set(GotoAnything(u3k)._recent_paths()) >= set(files)
