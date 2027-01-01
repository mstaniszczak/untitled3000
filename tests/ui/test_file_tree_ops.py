"""File tree operations (ui/file_ops.py, ui/sidebar.py): inline new / rename, delete to the
Recycle Bin (Send2Trash replaced by a recorder) or, on remote paths, permanently after a
second confirmation; open tabs, file index and tree follow."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import wx

from tests.ui.conftest import pump, wait_project
from untitled3000.core import fileops
from untitled3000.core.paths import normalize_path


def _open(u3k: Any, path: Path) -> Any:
    u3k.open_file(path)
    assert pump(lambda: u3k.find_view(normalize_path(path)) is not None)
    return u3k.find_view(normalize_path(path))


def _project(u3k: Any, root: Path) -> Any:
    u3k.open_folder(root)
    wait_project(u3k)
    sb = u3k.sidebar
    assert pump(lambda: sb.tree.GetChildrenCount(sb.root_item, False) > 0)
    idx = u3k.project_index
    assert pump(lambda: idx is not None and not idx.building and idx.index.ready, timeout=6)
    return sb


def _children(sb: Any, path: Path) -> list[str]:
    item = sb.item_of(path)
    out = []
    child, cookie = sb.tree.GetFirstChild(item)
    while child.IsOk():
        out.append(sb.tree.GetItemText(child))
        child, cookie = sb.tree.GetNextChild(item, cookie)
    return out


# -- file tree: new -------------------------------------------------------------------------------
def test_new_file_inline_validates_creates_and_opens(u3k, answers, tmp_path: Path) -> None:
    root = tmp_path / "proj"
    (root / "pkg").mkdir(parents=True)
    (root / "pkg" / "a.py").write_text("")
    sb = _project(u3k, root)
    assert u3k.run_command("sidebar.new_file", {"path": str(root / "pkg")}, "context_menu")
    assert pump(lambda: sb.editing and sb.edit_text() is not None)
    sb.end_label_edit("bad:name")
    assert pump(lambda: sb.edit_text() == "bad:name")  # error → editing again
    assert "can't contain" in u3k.status.GetStatusText(0)
    sb.end_label_edit("a.py")  # exists
    assert pump(lambda: "already exists" in u3k.status.GetStatusText(0))
    sb.end_label_edit("new.py")
    target = root / "pkg" / "new.py"
    assert pump(lambda: u3k.find_view(target) is not None)
    assert target.is_file()
    assert pump(lambda: _children(sb, root / "pkg") == ["a.py", "new.py"])
    assert sb.selected_path() == target
    assert not sb.editing
    assert "pkg/new.py" in u3k.project_index.index


def test_new_folder_on_a_file_creates_next_to_it_and_esc_cancels(u3k, answers, tmp_path) -> None:
    root = tmp_path / "proj"
    root.mkdir()
    (root / "f.txt").write_text("")
    sb = _project(u3k, root)
    assert u3k.run_command("sidebar.new_folder", {"path": str(root / "f.txt")}, "context_menu")
    assert pump(lambda: sb.edit_text() is not None)
    sb.end_label_edit(None)  # Esc
    assert pump(lambda: not sb.editing and _children(sb, root) == ["f.txt"])
    assert u3k.run_command("sidebar.new_folder", {"path": str(root)}, "context_menu")
    assert pump(lambda: sb.edit_text() is not None)
    sb.end_label_edit("")  # left empty (e.g. clicked elsewhere): cancelled, no error
    assert pump(lambda: not sb.editing and _children(sb, root) == ["f.txt"])
    assert u3k.run_command("sidebar.new_folder", {"path": str(root / "f.txt")}, "context_menu")
    assert pump(lambda: sb.edit_text() is not None)
    sb.end_label_edit("sub")
    assert pump(lambda: (root / "sub").is_dir() and _children(sb, root) == ["sub", "f.txt"])


def test_new_file_without_tree_item_uses_a_dialog(u3k, answers, tmp_path: Path) -> None:
    root = tmp_path / "proj"
    (root / "deep" / "er").mkdir(parents=True)
    sb = _project(u3k, root)
    answers.names = ["x.md"]
    assert u3k.run_command("sidebar.new_file", {"path": str(root / "deep" / "er")}, "context_menu")
    assert pump(lambda: (root / "deep" / "er" / "x.md").is_file())
    assert answers.kinds() == ["name"]
    assert not sb.editing


# -- file tree: rename ----------------------------------------------------------------------------
def test_rename_file_moves_open_clean_tab(u3k, answers, tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "proj"
    root.mkdir()
    old = root / "a.py"
    old.write_bytes(b"x = 1\n")
    sb = _project(u3k, root)
    view = _open(u3k, old)
    assert view.buffer.syntax == "python"
    attached: list[Path | None] = []
    monkeypatch.setattr(u3k.lsp, "attach", lambda v: attached.append(v.buffer.path))
    assert u3k.run_command("sidebar.rename", {"path": str(old)}, "context_menu")
    assert pump(lambda: sb.edit_text() == "a.py")
    ctrl = sb.tree.GetEditControl()
    assert ctrl.GetSelection() == (0, 1)  # the name without the extension
    sb.end_label_edit("b.md")
    new = root / "b.md"
    assert pump(lambda: view.buffer.path == new)
    assert new.read_bytes() == b"x = 1\n" and not old.exists()
    assert u3k.notebook.GetPageText(u3k.page_index(view)) == "b.md"
    assert view.buffer.syntax == "markdown"
    assert new in attached  # the language server bridge re-opened it under the new path
    w = u3k.app.watcher
    assert w.backend_of(new) is not None and w.backend_of(old) is None
    assert pump(lambda: _children(sb, root) == ["b.md"])
    assert "b.md" in u3k.project_index.index and "a.py" not in u3k.project_index.index
    pump(lambda: False, timeout=0.6)  # the old path vanishing must not mark it deleted
    assert not view.buffer.deleted_on_disk


@pytest.mark.parametrize("answer", ["cancel", "discard", "save"])
def test_rename_with_modified_tab(u3k, answers, tmp_path: Path, answer: str) -> None:
    root = tmp_path / "proj"
    root.mkdir()
    old = root / "a.txt"
    old.write_bytes(b"disk\n")
    sb = _project(u3k, root)
    view = _open(u3k, old)
    view.AddText("edit ")
    answers.save = answer
    assert u3k.run_command("sidebar.rename", {"path": str(old)}, "context_menu")
    assert pump(lambda: sb.edit_text() is not None)
    sb.end_label_edit("b.txt")
    new = root / "b.txt"
    if answer == "cancel":
        assert pump(lambda: not sb.editing)
        assert old.exists() and not new.exists() and view.buffer.path == old
        return
    assert pump(lambda: view.buffer.path == new)
    assert answers.calls == [("save", ["a.txt"])]
    if answer == "discard":
        assert new.read_bytes() == b"disk\n" and view.dirty
        assert view.GetText() == "edit disk\n"
    else:
        assert new.read_bytes() == b"edit disk\n" and not view.dirty


def test_rename_folder_moves_tabs_inside_and_keeps_expansion(u3k, answers, tmp_path) -> None:
    root = tmp_path / "proj"
    (root / "pkg" / "sub").mkdir(parents=True)
    (root / "pkg" / "sub" / "m.py").write_text("")
    (root / "pkg" / "n.txt").write_text("")
    sb = _project(u3k, root)
    sb.tree.Expand(sb.item_of(root / "pkg"))
    assert pump(lambda: sb.item_of(root / "pkg" / "sub") is not None)
    sb.tree.Expand(sb.item_of(root / "pkg" / "sub"))
    assert pump(lambda: sb.item_of(root / "pkg" / "sub" / "m.py") is not None)
    vm, vn = _open(u3k, root / "pkg" / "sub" / "m.py"), _open(u3k, root / "pkg" / "n.txt")
    assert u3k.run_command("sidebar.rename", {"path": str(root / "pkg")}, "context_menu")
    assert pump(lambda: sb.edit_text() == "pkg")
    assert sb.tree.GetEditControl().GetSelection() == (0, 3)  # folders: the whole name
    sb.end_label_edit("lib")
    assert pump(lambda: vm.buffer.path == root / "lib" / "sub" / "m.py")
    assert vn.buffer.path == root / "lib" / "n.txt"
    assert pump(lambda: sb.item_of(root / "lib" / "sub" / "m.py") is not None)
    assert sb.tree.IsExpanded(sb.item_of(root / "lib" / "sub"))
    assert pump(lambda: "lib/sub/m.py" in u3k.project_index.index)
    assert "pkg/sub/m.py" not in u3k.project_index.index


def test_rename_refuses_existing_name_from_palette_dialog(u3k, answers, tmp_path) -> None:
    root = tmp_path / "proj"
    (root / "deep").mkdir(parents=True)
    a = root / "deep" / "a.txt"
    a.write_text("")
    (root / "deep" / "b.txt").write_text("")
    _project(u3k, root)
    view = _open(u3k, a)  # not shown in the (collapsed) tree → dialog
    answers.names = ["b.txt"]
    assert u3k.run_command("sidebar.rename")  # palette: the active tab's file
    assert pump(lambda: "already exists" in u3k.status.GetStatusText(0))
    assert a.exists() and view.buffer.path == a


# -- file tree: delete ----------------------------------------------------------------------------
def test_delete_file_goes_to_recycle_bin_and_closes_clean_tab(u3k, answers, trash, tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    f = root / "f.txt"
    f.write_text("")
    (root / "g.txt").write_text("")
    sb = _project(u3k, root)
    view = _open(u3k, f)
    answers.confirms = [False]
    assert u3k.run_command("sidebar.delete", {"path": str(f)}, "context_menu")
    assert f.exists() and trash == []
    answers.confirms = [True]
    assert u3k.run_command("sidebar.delete", {"path": str(f)}, "context_menu")
    assert pump(lambda: view not in u3k.views())
    assert trash == [str(f)] and not f.exists()
    assert "Recycle Bin" in answers.calls[-1][1]
    assert _children(sb, root) == ["g.txt"]
    assert "f.txt" not in u3k.project_index.index


def test_delete_folder_counts_and_asks_for_modified_tabs(u3k, answers, trash, tmp_path):
    root = tmp_path / "proj"
    (root / "pkg" / "sub").mkdir(parents=True)
    (root / "pkg" / "a.txt").write_text("")
    (root / "pkg" / "sub" / "b.txt").write_text("")
    _project(u3k, root)
    va = _open(u3k, root / "pkg" / "a.txt")
    vb = _open(u3k, root / "pkg" / "sub" / "b.txt")
    vb.AddText("unsaved")
    answers.confirms = [True]
    answers.deleted = "keep"
    assert u3k.run_command("sidebar.delete", {"path": str(root / "pkg")}, "context_menu")
    assert pump(lambda: not (root / "pkg").exists())
    kind, message = answers.calls[0]
    assert kind == "confirm" and "2 files and 1 folder" in message
    assert pump(lambda: va not in u3k.views())
    assert answers.calls[-1] == ("deleted", ["b.txt"])
    assert vb in u3k.views() and vb.buffer.deleted_on_disk
    assert "(deleted)" in u3k.notebook.GetPageText(u3k.page_index(vb))


def test_delete_remote_path_needs_permanent_confirmation(
    u3k, answers, trash, tmp_path, monkeypatch
) -> None:
    root = tmp_path / "proj"
    (root / "d").mkdir(parents=True)
    (root / "d" / "x.txt").write_text("")
    _project(u3k, root)
    monkeypatch.setattr(fileops, "classify_path", lambda p, **_kw: "remote")
    answers.confirms = [True, False]  # first yes, the permanent-delete warning no
    assert u3k.run_command("sidebar.delete", {"path": str(root / "d")}, "context_menu")
    assert pump(lambda: len(answers.calls) == 2)
    assert "no Recycle Bin" in answers.calls[1][1]
    pump(lambda: False, timeout=0.1)
    assert (root / "d").exists()
    answers.confirms = [True, True]
    assert u3k.run_command("sidebar.delete", {"path": str(root / "d")}, "context_menu")
    assert pump(lambda: not (root / "d").exists())
    assert trash == []  # never Send2Trash on a remote path (it would delete silently)


def test_delete_key_and_f2_target_the_selected_tree_item(u3k, answers, trash, tmp_path) -> None:
    from untitled3000.ui.commands.sidebar_cmds import target

    root = tmp_path / "proj"
    root.mkdir()
    (root / "a.txt").write_text("")
    (root / "b.txt").write_text("")
    sb = _project(u3k, root)
    _open(u3k, root / "b.txt")
    sb.tree.SelectItem(sb.item_of(root / "a.txt"))
    ctx = u3k.command_context("key")
    assert target(ctx) == (root / "b.txt", False)  # tree not focused: the active tab's file
    ctx.keys = {**ctx.keys, "sidebar_focus": True}
    assert target(ctx) == (root / "a.txt", False)
    keys = u3k.app.keymap
    assert keys.keys_for("sidebar.rename", {}) == ("f2",)
    assert keys.keys_for("sidebar.delete", {}) == ("delete",)


# -- file tree: find in folder / menu -------------------------------------------------------------
# macOS: wx.Window.FindFocus reads the key window's first responder, and a quiet window is
# never the key window (FindFocus is None); elsewhere it works in a quiet window
@pytest.mark.gui_focus(platforms=("darwin",))
def test_find_in_folder_sets_where(u3k, tmp_path: Path) -> None:
    root = tmp_path / "proj"
    (root / "pkg").mkdir(parents=True)
    (root / "pkg" / "m.py").write_text("")
    _project(u3k, root)
    assert u3k.run_command("sidebar.find_in_folder", {"path": str(root / "pkg" / "m.py")}, "menu")
    panel = u3k.find_panel
    assert panel.IsShown() and panel.files_mode
    assert panel.where_text.GetValue() == str(root / "pkg")
    assert wx.Window.FindFocus() is panel.find_text


def test_tree_menu_entries(u3k, tmp_path: Path) -> None:
    root = tmp_path / "proj"
    (root / "pkg").mkdir(parents=True)
    (root / "f.txt").write_text("")
    sb = _project(u3k, root)

    def labels(path: Path, is_dir: bool) -> list[str]:
        return [e[0] if e else "-" for e in sb.menu_entries(path, is_dir)]

    assert labels(root / "pkg", True) == [
        "New File…",
        "New Folder…",
        "-",
        "Rename…",
        "Delete Folder…",
        "-",
        "Find in Folder…",
        "Refresh Folder",
        "-",
        "Git: Show History",
        "-",
        "Copy Path",
        "Reveal in Explorer",
    ]
    assert labels(root / "f.txt", False) == [
        "Open",
        "New File…",
        "New Folder…",
        "-",
        "Rename…",
        "Delete File…",
        "-",
        "Git: Show History",
        "Local History: Show File History",
        "-",
        "Copy Path",
        "Reveal in Explorer",
    ]
    assert "Rename…" not in labels(root, True) and "Refresh" in labels(root, True)
