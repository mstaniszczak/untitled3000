"""GUI smoke tests: real MainFrame, real commands, isolated config dir."""

from __future__ import annotations

import sys
import time
from pathlib import Path

import wx

from tests.ui.conftest import pump, wait_project
from untitled3000.core import jsonc
from untitled3000.core.paths import package_data_dir
from untitled3000.core.settings import parse_settings_object
from untitled3000.ui.main_frame import DIRTY_MARK


def test_keymap_and_menu_reference_existing_commands(u3k) -> None:
    reg = u3k.app.registry
    missing = {b.command for b in u3k.app.keymap.bindings() if b.command not in reg}
    menu = jsonc.load(package_data_dir() / "default_menu.jsonc")
    for top in menu:
        for item in top["children"]:
            if item != "-" and item["command"] not in reg:
                missing.add(item["command"])
    assert missing == set()


def test_menu_items_register_no_accelerators(u3k) -> None:
    """Menus only *display* shortcuts; a real accelerator would bypass the keymap
    (regression: a joiner before the modifier made wx register bare keys — "x" ran Cut)."""
    bar = u3k.GetMenuBar()
    with_accel = []
    for i in range(bar.GetMenuCount()):
        for item in bar.GetMenu(i).GetMenuItems():
            if not item.IsSeparator() and item.GetAccel() is not None:
                if sys.platform == "darwin" and item.GetItemLabelText() == "Quit":
                    continue  # wx moves "Quit" into the app menu with the native Cmd+Q
                with_accel.append(item.GetItemLabelText())
    assert with_accel == []


def test_preferences_and_help_close_the_menu_bar(u3k) -> None:
    """Subsystems (Terminal, Docker, Claude, Debug …) add menus: they go before
    Preferences, which is always second to last, just before Help — also after a rebuild."""
    for _ in range(2):
        bar = u3k.GetMenuBar()
        labels = [bar.GetMenuLabelText(i) for i in range(bar.GetMenuCount())]
        assert labels[-2:] == ["Preferences", "Help"]
        assert "Terminal" in labels and "Docker" in labels
        u3k.rebuild_menus()


def _open(frame, path: Path):
    frame.open_file(path)
    assert pump(
        lambda: frame.find_view(path.resolve()) is not None or frame.find_view(path) is not None
    )
    return frame.find_view(path.resolve()) or frame.find_view(path)


def test_open_detects_syntax_and_eol(u3k, tmp_path: Path) -> None:
    p = tmp_path / "a.py"
    p.write_bytes(b"def f():\r\n    return 1\r\n")
    view = _open(u3k, p)
    assert view.buffer.syntax == "python"
    assert view.buffer.fmt.eol == "\r\n"
    assert view.GetText() == "def f():\r\n    return 1\r\n"
    assert not view.dirty
    assert u3k.status.GetStatusText(6) == "Python"


def test_save_roundtrip_preserves_crlf_and_encoding(u3k, tmp_path: Path) -> None:
    p = tmp_path / "b.txt"
    p.write_bytes("zażółć\r\nx\r\n".encode("cp1250"))
    u3k.app.settings.set_layer(
        "user", parse_settings_object({"files": {"fallback_encoding": "cp1250"}})
    )
    view = _open(u3k, p)
    assert view.buffer.fmt.encoding == "cp1250"
    view.GotoPos(view.GetLength())
    view.AddText("y\r\n")
    assert view.dirty
    assert u3k.save_view(view)
    assert pump(lambda: not view.dirty)
    assert p.read_bytes() == "zażółć\r\nx\r\ny\r\n".encode("cp1250")


def test_toggle_comment_command(u3k, tmp_path: Path) -> None:
    p = tmp_path / "c.py"
    p.write_bytes(b"a = 1\nb = 2\n")  # write_text would translate to CRLF on Windows
    view = _open(u3k, p)
    view.SetFocus()
    view.SetSelection(0, view.GetLength())
    assert u3k.run_command("editor.toggle_comment")
    assert view.GetText() == "# a = 1\n# b = 2\n"
    view.Undo()  # one undo step for the whole command
    assert view.GetText() == "a = 1\nb = 2\n"


def test_toggle_comment_keeps_caret_on_same_character(u3k, tmp_path: Path) -> None:
    p = tmp_path / "d.py"
    p.write_bytes("    żółw = 1\nb = 2\n".encode())
    view = _open(u3k, p)
    eq = view.GetText().encode().index(b"=")  # byte position of "=" (after Polish letters)
    view.GotoPos(eq)
    assert u3k.run_command("editor.toggle_comment")
    assert view.GetText().startswith("    # żółw = 1\n")
    assert view.GetCurrentLine() == 0
    assert chr(view.GetCharAt(view.GetCurrentPos())) == "="
    assert u3k.run_command("editor.toggle_comment")
    assert chr(view.GetCharAt(view.GetCurrentPos())) == "="
    assert view.GetText().startswith("    żółw = 1\n")


def test_case_conversion_handles_polish_and_keeps_selection(u3k) -> None:
    view = u3k.new_file()
    view.SetText("zażółć gęślą jaźń")
    view.SetSelection(0, len("zażółć".encode()))
    view.AddSelection(view.GetLength(), view.GetLength() - len("jaźń".encode()))
    assert u3k.run_command("editor.upper_case")
    assert view.GetText() == "ZAŻÓŁĆ gęślą JAŹŃ"
    texts = sorted(
        view.GetTextRange(*sorted((view.GetSelectionNAnchor(i), view.GetSelectionNCaret(i))))
        for i in range(view.GetSelections())
    )
    assert texts == ["JAŹŃ", "ZAŻÓŁĆ"]
    view.GotoPos(len("zażółć g".encode()))  # caret inside "gęślą" (after "g"), no selection
    assert u3k.run_command("editor.upper_case")
    assert view.GetText() == "ZAŻÓŁĆ GĘŚLĄ JAŹŃ"


def _regions(view) -> list[tuple[int, int]]:
    return sorted(
        tuple(sorted((view.GetSelectionNAnchor(i), view.GetSelectionNCaret(i))))
        for i in range(view.GetSelections())
    )


def test_multiselection_commands(u3k) -> None:
    view = u3k.new_file()
    view.SetText("foo foobar Foo foo\nfoo_x foo\n")
    view.GotoPos(1)
    assert u3k.run_command("editor.find_all_under")
    assert _regions(view) == [(0, 3), (15, 18), (25, 28)]
    view.GotoPos(1)  # user clicks → history resets
    u3k.run_command("editor.add_next_occurrence")
    u3k.run_command("editor.add_next_occurrence")
    assert _regions(view) == [(0, 3), (15, 18)]
    u3k.run_command("editor.skip_occurrence")
    assert _regions(view) == [(0, 3), (25, 28)]
    u3k.run_command("editor.undo_selection")
    assert _regions(view) == [(0, 3), (15, 18)]
    u3k.run_command("editor.undo_selection")
    assert _regions(view) == [(0, 3)]


def _type_char(view, ch: str) -> None:
    """Real keyboard typing path (EVT_CHAR → all carets), see spike S1."""
    import wx as _wx

    ev = _wx.KeyEvent(_wx.wxEVT_CHAR)
    ev.SetUnicodeKey(ord(ch))
    ev.SetKeyCode(ord(ch))
    ev.SetEventObject(view)
    view.ProcessWindowEvent(ev)


def test_undo_redo_keep_multi_cursor(u3k) -> None:
    view = u3k.new_file()
    view.SetText("foo bar foo baz foo\n")
    view.EmptyUndoBuffer()
    view.GotoPos(1)
    assert u3k.run_command("editor.find_all_under")  # 3 x "foo" selected
    _type_char(view, "X")
    assert view.GetText() == "X bar X baz X\n"
    assert u3k.run_command("editor.undo")
    assert view.GetText() == "foo bar foo baz foo\n"
    assert _regions(view) == [(0, 3), (8, 11), (16, 19)]  # selections are back
    assert u3k.run_command("editor.redo")
    assert view.GetText() == "X bar X baz X\n"
    assert view.GetSelections() == 3  # carets after each X


def test_status_bar_click_opens_encoding_picker(u3k, monkeypatch) -> None:
    import wx as _wx

    u3k.new_file()
    u3k.refresh_status()
    popped = []
    monkeypatch.setattr(
        u3k.status,
        "PopupMenu",
        lambda menu, pos: popped.append([m.GetItemLabelText() for m in menu.GetMenuItems()]),
    )
    rect = u3k.status.GetFieldRect(4)  # SB_ENCODING
    evt = _wx.MouseEvent(_wx.wxEVT_LEFT_UP)
    evt.SetPosition(rect.GetTopLeft() + _wx.Point(5, 5))
    u3k._on_status_click(evt)
    assert popped and "Reopen with Encoding…" in popped[0]


def test_add_caret_below(u3k) -> None:
    view = u3k.new_file()
    view.SetText("abcdef\nab\nabcdefgh\n")
    view.GotoPos(4)
    u3k.run_command("editor.add_caret_below")
    u3k.run_command("editor.add_caret_below")
    assert _regions(view) == [(4, 4), (9, 9), (14, 14)]


def test_minimap_shares_document_and_never_locks_editor(u3k, tmp_path: Path) -> None:
    p = tmp_path / "m.py"
    p.write_bytes(b"".join(b"x = %d\n" % i for i in range(3000)))
    view = _open(u3k, p)
    mm = u3k.minimap  # one minimap pane per window, following the active tab
    assert pump(lambda: mm.editor is view)  # follows one dispatcher turn after the tab
    assert int(mm.GetDocPointer()) == int(view.GetDocPointer())  # sip.voidptr == is identity
    assert not view.GetReadOnly()
    view.InsertText(0, "# top\n")
    assert mm.GetLine(0) == "# top\n"
    view.ScrollToLine(2000)
    mm.sync()
    assert mm.MarkerNext(0, 1 << 20) >= 1900  # viewport marker follows the editor
    other = u3k.new_file()  # switching tabs re-attaches the minimap
    assert pump(lambda: mm.editor is other)
    assert u3k.run_command("view.toggle_minimap")
    assert not u3k.panes.is_shown("minimap")
    assert mm.editor is None
    view.SetSavePoint()


def test_warm_switch_keeps_unsaved_edits_and_tree(u3k, tmp_path: Path) -> None:
    a, b = tmp_path / "wa", tmp_path / "wb"
    a.mkdir()
    b.mkdir()
    (a / "f.txt").write_bytes(b"v1\n")
    u3k.workspace.load(a)
    wait_project(u3k)
    v = _open(u3k, a / "f.txt")
    v.AddText("edit ")
    tree_a = u3k.sidebar
    u3k.workspace.switch(b)
    wait_project(u3k)
    assert u3k.views() == []
    assert len(u3k.workspace.warm) == 1
    # an external change while A is parked still reaches the (hidden) tab → conflict, not lost
    (a / "f.txt").write_bytes(b"v2 from disk\n")
    assert pump(lambda: v.buffer.conflict, timeout=6)
    u3k.workspace.switch(a)
    wait_project(u3k)
    assert u3k.views() == [v]  # the very same, live view — nothing reloaded
    assert v.GetText() == "edit v1\n"
    assert u3k.sidebar is tree_a
    assert v.page.conflict_bar.IsShown()


def test_goto_anything_files_lines_preview_and_cancel(u3k, tmp_path: Path) -> None:
    root = tmp_path / "ga"
    (root / "src" / "core").mkdir(parents=True)
    (root / "node_modules").mkdir()
    (root / ".gitignore").write_bytes(b"*.log\n")
    (root / "src" / "core" / "goto.py").write_bytes(b"".join(b"l%d\n" % i for i in range(50)))
    (root / "src" / "main.py").write_bytes(b"main\n")
    (root / "debug.log").write_bytes(b"x\n")
    (root / "node_modules" / "x.js").write_bytes(b"x\n")
    (root / ".untitled").mkdir()
    (root / ".untitled" / "project.json").write_bytes(b'{"exclude": ["node_modules"]}')
    u3k.workspace.load(root)
    wait_project(u3k)
    pidx = u3k.project_index
    assert pump(lambda: pidx.index.ready)
    assert set(pidx.index.paths()) >= {"src/core/goto.py", "src/main.py"}
    assert "debug.log" not in pidx.index.paths()  # .gitignore
    assert not any(p.startswith("node_modules") for p in pidx.index.paths())  # exclude
    origin = u3k.new_file()
    assert u3k.run_command("goto.anything")
    pal = u3k.palette
    pal.input.SetValue("goto:20")
    assert pal.results[0][0].text == "src/core/goto.py"
    # preview opens the file (after a short debounce) without committing it
    assert pump(lambda: u3k._preview_view is not None, timeout=3)
    assert pal.IsShown()  # showing the preview tab must not close the panel
    preview = u3k._preview_view
    assert pump(lambda: preview.LineFromPosition(preview.GetCurrentPos()) == 19, timeout=3)
    pal.dismiss()  # Esc → cancel: preview closed, back to the original tab
    assert pump(lambda: all(v.buffer.path is None for v in u3k.views()))
    assert u3k.active_view() is origin
    # accept → normal tab at the line
    u3k.run_command("goto.anything")
    pal.input.SetValue("main")
    pal._accept()
    assert pump(
        lambda: any(v.buffer.display_name == "main.py" and not v.is_preview for v in u3k.views())
    )


def test_find_in_files_results_and_navigation(u3k, tmp_path: Path) -> None:
    root = tmp_path / "fif"
    (root / "pkg").mkdir(parents=True)
    (root / "pkg" / "a.py").write_bytes("x = 1\nżółw = needle\n".encode())
    (root / "b.txt").write_bytes(b"no\nneedle here\nand needle again\n")
    (root / "skip.log").write_bytes(b"needle\n")
    (root / ".gitignore").write_bytes(b"*.log\n")
    u3k.workspace.load(root)
    wait_project(u3k)
    assert u3k.run_command("find.in_files")
    panel = u3k.find_panel
    assert panel.files_mode
    panel.find_text.SetValue("needle")
    panel.find_in_files()
    res = u3k.find_results
    assert u3k.panes.is_shown("find_results")
    assert pump(lambda: "matches in" in res.GetText(), timeout=10)
    text = res.GetText()
    assert "a.py" in text and "b.txt" in text and "skip.log" not in text
    assert len(res.targets) == 3
    assert u3k.run_command("find.next_result")  # opens the first match, selected
    assert pump(
        lambda: u3k.active_view() is not None and u3k.active_view().GetSelectedText() == "needle"
    )
    # Where with an include glob restricts the search
    panel.where_text.SetValue("*.txt")
    panel.find_in_files()
    assert pump(lambda: "matches in" in res.GetText() and "a.py" not in res.GetText(), timeout=10)
    assert len(res.targets) == 2
    panel.close()


def test_find_results_drop_late_batches_of_an_older_search(
    u3k, tmp_path: Path, monkeypatch
) -> None:
    import asyncio
    import threading

    from untitled3000.services.search import SearchQuery, SearchSummary
    from untitled3000.services.search.model import LineMatch, SubMatch
    from untitled3000.ui import find_results as fr

    posted = threading.Event()

    async def fake(query, scopes, *, rg_path, on_batch):
        root = scopes[0].root
        if query.pattern == "first":
            on_batch([LineMatch(root, "a.txt", 1, "STALE first", (SubMatch(6, 11, 6, 11),))])
            posted.set()
            await asyncio.sleep(3600)  # cancelled by the next search
        on_batch(
            [
                LineMatch(root, "b.txt", 2, "żółw second", (SubMatch(5, 11, 8, 14),)),
                LineMatch(root, "b.txt", 3, "x second", (SubMatch(2, 8, 2, 8),)),
            ]
        )
        return SearchSummary(backend="fake", files_matched=1, lines_matched=2, submatches=2)

    monkeypatch.setattr(fr, "find_in_files", fake)
    res = u3k.find_results
    res.start(SearchQuery("first"), [tmp_path], title="first")
    # the first search's batch now waits in the GUI queue (not pumped yet)
    assert posted.wait(5)
    res.start(SearchQuery("second"), [tmp_path], title="second")
    assert pump(lambda: "matches in" in res.GetText(), timeout=5)
    text = res.GetText()
    assert "STALE" not in text
    assert "żółw second" in text and "x second" in text
    lines = sorted(res.targets)
    assert [res.targets[n].line for n in lines] == [2, 3]
    assert res.GetLine(lines[0]).strip() == "2: żółw second"
    match_pos = res.PositionFromLine(lines[0]) + len("       2: żółw ".encode())
    assert res.IndicatorValueAt(fr.MATCH_INDICATOR, match_pos) == 1
    assert res.IndicatorValueAt(fr.MATCH_INDICATOR, match_pos - 1) == 0


def test_pane_layout_is_saved_per_project(u3k, tmp_path: Path) -> None:
    a, b = tmp_path / "la", tmp_path / "lb"
    a.mkdir()
    b.mkdir()
    u3k.workspace.load(a)
    wait_project(u3k)
    assert u3k.panes.is_shown("files")
    u3k.run_command("view.toggle_sidebar")  # hide files pane in project A only
    assert not u3k.panes.is_shown("files")
    u3k.workspace.switch(b)
    wait_project(u3k)
    assert u3k.panes.is_shown("files")  # B has the default layout
    u3k.workspace.switch(a)
    wait_project(u3k)
    assert not u3k.panes.is_shown("files")  # A's layout came back


def test_find_panel_first_search_waits_for_the_engine(u3k, monkeypatch) -> None:
    """The first search imports the regex engine, which may take longer than a search as you
    type may (a cold start): that is not the pattern being slow."""
    from untitled3000.core import find

    real = find._regex

    def slow():
        time.sleep(0.3)
        return real()

    monkeypatch.setattr(find, "_regex", slow)
    view = u3k.new_file()
    view.SetText("a needle here")
    assert u3k.run_command("find.show")
    u3k.find_panel.find_text.SetValue("needle")
    assert pump(lambda: len(u3k.find_panel.matches) == 1)


def test_find_panel_incremental_next_all_and_replace(u3k) -> None:
    view = u3k.new_file()
    view.SetText("żółw foo\nFoo bar foo\n")
    view.GotoPos(0)
    assert u3k.run_command("find.show")
    panel = u3k.find_panel
    assert panel.IsShown()
    panel.find_text.SetValue("foo")  # search as you type (after a pause): the first match
    assert pump(lambda: len(panel.matches) == 3)
    first = len("żółw ".encode())
    assert (view.GetSelectionStart(), view.GetSelectionEnd()) == (first, first + 3)
    panel.find_next()
    assert view.GetSelectedText() == "Foo"
    panel.case.SetValue(True)
    panel.refresh()
    assert len(panel.matches) == 2
    panel.find_all_select()
    assert view.GetSelections() == 2
    assert not panel.IsShown()
    u3k.run_command("find.show_replace")
    panel.find_text.SetValue("foo")
    panel.replace_text.SetValue("X")
    panel.case.SetValue(False)
    panel.replace_everything()
    assert view.GetText() == "żółw X\nX bar X\n"
    view.Undo()  # replace all = one undo step
    assert view.GetText() == "żółw foo\nFoo bar foo\n"
    panel.close()


def test_f3_searches_again_after_an_edit_or_in_another_tab(u3k) -> None:
    view = u3k.new_file()
    view.SetText("one foo two foo")
    view.GotoPos(0)
    assert u3k.run_command("find.show")
    panel = u3k.find_panel
    panel.find_text.ChangeValue("foo")
    panel.refresh()
    assert len(panel.matches) == 2
    view.SetFocus()
    view.InsertText(0, "żółw ")  # the old offsets now point into the middle of words
    view.GotoPos(0)
    assert u3k.run_command("find.next")
    assert view.GetSelectedText() == "foo"
    assert view.GetSelectionStart() == len("żółw one ".encode())
    other = u3k.new_file()  # another tab: its own matches
    other.SetText("x foo")
    other.GotoPos(0)
    assert u3k.active_view() is other
    assert u3k.run_command("find.next")
    assert (other.GetSelectionStart(), other.GetSelectedText()) == (2, "foo")
    panel.close()


def test_find_panel_pathological_regex_does_not_freeze(u3k) -> None:
    import time

    view = u3k.new_file()
    view.SetText("a" * 60 + "b\n")
    assert u3k.run_command("find.show")
    panel = u3k.find_panel
    panel.regex.SetValue(True)
    t0 = time.perf_counter()
    panel.find_text.SetValue("(a|aa)+$")  # backtracks for ages
    assert time.perf_counter() - t0 < 0.1  # typing only schedules the search
    assert pump(lambda: panel.info.GetLabel() == "Enter to search", timeout=3)
    t0 = time.perf_counter()
    panel.find_next()  # Enter: the full budget, then gives up
    assert time.perf_counter() - t0 < 3.0
    assert panel.info.GetLabel() == "Regex too slow"
    assert panel.matches == []
    panel.close()


def test_speed_replace_all_10k_is_one_quick_undo_step(u3k) -> None:
    import time

    import wx.stc as stc

    view = u3k.new_file()
    view.SetEOLMode(stc.STC_EOL_CRLF)
    original = "".join(f"row {i}: alpha = beta;  \r\n" for i in range(10_000))
    view.SetText(original)
    view.EmptyUndoBuffer()
    batches: list[int] = []
    view.on_text_changed = lambda v, edits: batches.append(len(edits))  # LSP stand-in
    panel = u3k.find_panel
    u3k.run_command("find.show_replace")
    panel.regex.SetValue(True)
    panel.find_text.ChangeValue(r"alpha = (\w+);[ \t]+$")  # trailing blanks, CRLF kept
    panel.replace_text.ChangeValue(r"gamma = \1;")
    t0 = time.perf_counter()
    panel.replace_everything()
    t_replace = time.perf_counter() - t0
    expected = original.replace("alpha = beta;  ", "gamma = beta;")
    assert view.GetText() == expected
    assert batches == [20_000]  # one batch: delete + insert per match
    t0 = time.perf_counter()
    u3k.run_command("editor.undo")
    t_undo = time.perf_counter() - t0
    assert view.GetText() == original  # one undo step
    assert view.GetSelections() == 1  # more places than are worth restoring
    t0 = time.perf_counter()
    u3k.run_command("editor.redo")
    t_redo = time.perf_counter() - t0
    assert view.GetText() == expected
    view.on_text_changed = None
    view.SetSavePoint()
    panel.close()
    # generous bounds (CI machines): measured ~0.2-0.3 s each on a desktop
    assert max(t_replace, t_undo, t_redo) < 5.0, (t_replace, t_undo, t_redo)


def test_find_under_caret(u3k) -> None:
    view = u3k.new_file()
    view.SetText("abc abcd abc\n")
    view.GotoPos(1)
    assert u3k.run_command("find.find_under")
    assert (view.GetSelectionStart(), view.GetSelectionEnd()) == (9, 12)  # whole word


def _children(sb, item) -> list[str]:
    out = []
    child, cookie = sb.tree.GetFirstChild(item)
    while child.IsOk():
        out.append(sb.tree.GetItemText(child))
        child, cookie = sb.tree.GetNextChild(item, cookie)
    return out


def test_sidebar_lists_lazily_and_refresh_folder_rescans(u3k, tmp_path: Path) -> None:
    root = tmp_path / "proj"
    (root / "pkg" / "sub").mkdir(parents=True)
    (root / ".git").mkdir()
    (root / "b.py").write_bytes(b"")
    (root / "A.txt").write_bytes(b"")
    (root / "pkg" / "x.py").write_bytes(b"")
    u3k.open_folder(root)
    wait_project(u3k)
    sb = u3k.sidebar
    assert pump(lambda: _children(sb, sb.root_item) == ["pkg", "A.txt", "b.py"])  # dirs first
    pkg = sb.find_item(root / "pkg")
    sb.tree.Expand(pkg)
    assert pump(lambda: _children(sb, sb.find_item(root / "pkg")) == ["sub", "x.py"])
    # change on disk behind the watcher's back, then manual refresh of the root
    (root / "pkg" / "new.py").write_bytes(b"")
    (root / "c.md").write_bytes(b"")
    assert u3k.run_command("project.refresh")
    assert pump(lambda: _children(sb, sb.root_item) == ["pkg", "A.txt", "b.py", "c.md"])
    # expanded sub-folder was re-listed too and stays expanded
    assert pump(lambda: _children(sb, sb.find_item(root / "pkg")) == ["sub", "new.py", "x.py"])
    assert sb.tree.IsExpanded(sb.find_item(root / "pkg"))
    (root / "pkg" / "sub" / "deep.py").write_bytes(b"")
    assert u3k.run_command("sidebar.refresh_folder", {"path": str(root / "pkg")})
    sub = sb.find_item(root / "pkg" / "sub")
    sb.tree.Expand(sub)
    assert pump(lambda: _children(sb, sb.find_item(root / "pkg" / "sub")) == ["deep.py"])


def test_save_trims_whitespace_and_adds_final_newline(u3k, tmp_path: Path) -> None:
    p = tmp_path / "t.txt"
    p.write_bytes(b"a  \nb\t")
    view = _open(u3k, p)
    view.overrides["editor.trim_trailing_whitespace_on_save"] = True
    view.overrides["editor.ensure_newline_at_eof_on_save"] = True
    view.AddText("x")
    assert u3k.save_view(view, sync=True)
    assert p.read_bytes() == b"xa\nb\n"


def test_project_settings_and_excludes(u3k, tmp_path: Path) -> None:
    root = tmp_path / "proj2"
    (root / ".untitled").mkdir(parents=True)
    (root / "node_modules").mkdir()
    (root / "src").mkdir()
    (root / ".untitled" / "project.json").write_text(
        '{"exclude": ["node_modules", "*.log"], "settings": {"editor": {"tab_size": 3}}}',
        encoding="utf-8",
    )
    (root / "x.log").write_bytes(b"")
    (root / "a.py").write_bytes(b"")
    u3k.open_folder(root)
    wait_project(u3k)
    sb = u3k.sidebar
    # excluded entries are greyed out (files.tree_ignored "dim", the default)
    want = [".untitled", "node_modules", "src", "a.py", "x.log"]
    assert pump(lambda: _children(sb, sb.root_item) == want)
    assert sb.is_dimmed(root / "node_modules") and sb.is_dimmed(root / "x.log")
    assert not sb.is_dimmed(root / "src")
    assert u3k.app.settings.get("editor.tab_size") == 3
    view = u3k.new_file()
    assert view.GetTabWidth() == 3


def test_project_associations_add_to_the_users(u3k, tmp_path: Path) -> None:
    """Marcin's 0.2.4 check M.1: the user's and the project's files.associations both apply,
    also when project.json is written and saved in the editor after the project is open."""
    app = u3k.app
    app.paths.user_settings.write_text(
        '{"files": {"associations": {"*.u3ka": "python"}}}', encoding="utf-8"
    )
    app.load_settings()
    root = tmp_path / "assoc"
    root.mkdir()
    u3k.open_folder(root)
    wait_project(u3k)
    u3k.run_command("project.open_settings")
    conf = root / ".untitled" / "project.json"
    assert pump(lambda: u3k.find_view(conf) is not None, timeout=10)
    view = u3k.find_view(conf)
    view.SetText('{\n  "settings": {"files": {"associations": {"*.u3kb": "json"}}},\n}\n')
    assert u3k.save_view(view)
    assert pump(
        lambda: app.settings.get("files.associations") == {"*.u3ka": "python", "*.u3kb": "json"},
        timeout=10,
    ), app.settings.get("files.associations")
    (root / "test.u3ka").write_text("x = 1\n", encoding="utf-8")
    (root / "test.u3kb").write_text("{}\n", encoding="utf-8")
    a = _open(u3k, root / "test.u3ka")
    b = _open(u3k, root / "test.u3kb")
    assert a.buffer.syntax == "python"
    assert b.buffer.syntax == "json"


def test_external_change_reloads_clean_buffer_keeping_caret(u3k, tmp_path: Path) -> None:
    p = tmp_path / "w.py"
    p.write_bytes(b"a = 1\nb = 2\nc = 3\n")
    view = _open(u3k, p)
    view.GotoPos(view.PositionFromLine(2) + 2)  # line "c = 3", column 2
    p.write_bytes(b"# new header\n# more\na = 1\nb = 2\nc = 3\n")  # 2 lines inserted above
    assert pump(lambda: view.GetText().startswith("# new header"), timeout=6)
    assert view.LineFromPosition(view.GetCurrentPos()) == 4  # still on "c = 3"
    assert view.GetCurrentPos() - view.PositionFromLine(4) == 2
    assert not view.dirty


def test_external_change_on_dirty_buffer_shows_conflict(u3k, tmp_path: Path) -> None:
    p = tmp_path / "c.txt"
    p.write_bytes(b"disk v1\n")
    view = _open(u3k, p)
    view.AddText("mine ")
    p.write_bytes(b"disk v2\n")
    page = view.page
    assert pump(lambda: page.conflict_bar.IsShown(), timeout=6)
    assert view.GetText() == "mine disk v1\n"  # never overwritten silently
    assert view.buffer.conflict
    page.conflict_bar.on_reload()
    assert pump(lambda: view.GetText() == "disk v2\n")
    assert not page.conflict_bar.IsShown()


def test_own_save_is_not_reported_and_delete_is_marked(u3k, tmp_path: Path) -> None:
    p = tmp_path / "s.txt"
    p.write_bytes(b"x\n")
    view = _open(u3k, p)
    view.AddText("y")
    assert u3k.save_view(view)
    assert pump(lambda: not view.dirty)
    pump(lambda: False, timeout=0.6)  # give the watcher time to (wrongly) react
    assert not view.page.conflict_bar.IsShown()
    assert view.GetText() == "yx\n"
    p.unlink()
    assert pump(lambda: view.buffer.deleted_on_disk, timeout=6)
    assert "(deleted)" in u3k.notebook.GetPageText(u3k.page_index(view))
    assert view.GetText() == "yx\n"


def test_hot_exit_restores_unsaved_tabs_carets_and_project(u3k, tmp_path: Path) -> None:
    from tests.ui.conftest import new_window

    root = tmp_path / "hx"
    root.mkdir()
    f1 = root / "one.py"
    f1.write_bytes(b"line0\nline1\nline2\n")
    u3k.workspace.load(root)
    wait_project(u3k)
    v1 = _open(u3k, f1)
    v1.GotoPos(v1.PositionFromLine(2) + 3)
    v1.AddText("EDIT")  # dirty
    scratch = u3k.new_file()
    scratch.SetText("untitled notes ż")
    app = u3k.app
    assert u3k.Close()  # hot exit: no prompt
    pump(lambda: False, timeout=0.1)
    assert f1.read_bytes() == b"line0\nline1\nline2\n"  # disk untouched

    w2 = new_window(app)
    w2.workspace.load(app.state.last_active_project)
    wait_project(w2)
    assert w2.project_root == root.resolve() or w2.project_root == root
    assert pump(lambda: len(w2.views()) == 2)
    texts = sorted(v.GetText() for v in w2.views())
    assert texts == ["line0\nline1\nlinEDITe2\n", "untitled notes ż"]
    restored = next(v for v in w2.views() if v.buffer.path is not None)
    assert restored.dirty
    assert restored.LineFromPosition(restored.GetCurrentPos()) == 2


def test_hot_exit_keeps_the_title_of_untitled_tabs(u3k, tmp_path: Path) -> None:
    from tests.ui.conftest import new_window

    root = tmp_path / "hxt"
    root.mkdir()
    u3k.workspace.load(root)
    wait_project(u3k)
    diff = u3k.new_file()  # like a git diff tab: an untitled buffer with its own title
    diff.buffer.title = "one.py (diff)"
    diff.SetText("@@ -1 +1 @@\n")
    plain = u3k.new_file()
    plain.SetText("notes")
    plain_name = plain.buffer.display_name
    app = u3k.app
    assert u3k.Close()
    pump(lambda: False, timeout=0.1)

    w2 = new_window(app)
    w2.workspace.load(app.state.last_active_project)
    wait_project(w2)
    assert pump(lambda: w2.notebook.GetPageCount() == 2)
    tabs = [w2.notebook.GetPageText(i).removesuffix(DIRTY_MARK) for i in range(2)]
    assert tabs == ["one.py (diff)", plain_name]
    names = sorted(v.buffer.display_name for v in w2.views())  # built: the title stays
    assert names == sorted(["one.py (diff)", plain_name])


def test_hot_exit_keeps_undo_history(u3k, tmp_path: Path) -> None:
    from tests.ui.conftest import new_window

    root = tmp_path / "hxu"
    root.mkdir()
    f = root / "a.txt"
    f.write_bytes(b"start\n")
    u3k.workspace.load(root)
    wait_project(u3k)
    v = _open(u3k, f)
    v.GotoPos(5)
    for ch in "abc":  # one coalesced typing step
        _type_char(v, ch)
    v.GotoPos(0)
    v.AddText("żółw ")  # second step
    assert u3k.run_command("editor.undo")  # → redo step kept
    assert v.GetText() == "startabc\n" and v.dirty
    app = u3k.app
    assert u3k.Close()
    pump(lambda: False, timeout=0.1)

    w2 = new_window(app)
    w2.workspace.load(app.state.last_active_project)
    wait_project(w2)
    assert pump(lambda: len(w2.views()) == 1)
    r = w2.views()[0]
    assert r.GetText() == "startabc\n" and r.dirty
    assert w2.run_command("editor.redo")
    assert r.GetText() == "żółw startabc\n"
    assert w2.run_command("editor.undo") and w2.run_command("editor.undo")
    assert r.GetText() == "start\n"
    assert not r.dirty  # back at the file's state on disk
    assert not r.CanUndo()
    assert r.journal.rebases == 0


def test_hot_exit_without_history_setting_keeps_text_dirty(u3k, tmp_path: Path) -> None:
    from untitled3000.core.undo_journal import JournalSnapshot

    v = u3k.new_file()
    v.AddText("abc")
    snap = v.history_snapshot()
    assert snap is not None
    r = u3k.new_file()
    stale = JournalSnapshot(snap.steps, snap.cur, snap.save_at)
    assert not r.restore_text("text changed elsewhere", stale)  # history doesn't fit
    assert r.GetText() == "text changed elsewhere" and r.dirty and not r.CanUndo()
    r.set_override("session.undo_history_mb", 0)
    r.AddText("x")
    assert r.history_snapshot() is None


def _history_walk(view) -> list[tuple[str, bool]]:
    """Undo to the start, then redo to the end: (text, modified) after every step."""
    out = []
    while view.CanUndo():
        view.Undo()
        out.append((view.GetText(), view.GetModify()))
    while view.CanRedo():
        view.Redo()
        out.append((view.GetText(), view.GetModify()))
    return out


def test_undo_journal_mirrors_scintilla_randomized(u3k) -> None:
    import random

    rng = random.Random(7)
    for _round in range(6):
        v = u3k.new_file()
        v.SetText("zażółć gęślą jaźń\ndef f():\n    return 1\n")
        v.EmptyUndoBuffer()
        for _ in range(80):
            n = v.GetLength()
            r = rng.random()
            if r < 0.3:
                v.GotoPos(v.PositionRelative(0, rng.randint(0, v.CountCharacters(0, n))))
                for ch in rng.choice(["ab", "x", " q", "\n"]):
                    _type_char(v, ch)
            elif r < 0.4:
                v.AddText(rng.choice(["ż", "ółw", "😀"]))
            elif r < 0.5 and n:
                v.DeleteBack()
            elif r < 0.6:  # multi-caret typing
                a = v.PositionRelative(0, rng.randint(0, v.CountCharacters(0, n)))
                b = v.PositionRelative(0, rng.randint(0, v.CountCharacters(0, n)))
                if a != b:
                    v.set_selections([(a, a), (b, b)])
                    _type_char(v, "M")
            elif r < 0.68:
                with v.undo_group():
                    v.InsertText(0, "#")
                    v.InsertText(v.GetLength(), "$")
            elif r < 0.85:
                assert u3k.run_command("editor.undo") or not v.CanUndo()
            elif r < 0.95:
                v.Redo()
            else:
                v.SetSavePoint()
        assert v.journal.rebases == 0
        assert v.journal.cur <= len(v.journal.steps)
        snap = v.history_snapshot()
        text = v.GetText()
        r2 = u3k.new_file()
        assert r2.restore_text(text, snap) == (snap is not None)
        assert r2.GetText() == text
        assert r2.GetModify() == v.GetModify()
        assert _history_walk(r2) == _history_walk(v)
        assert v.journal.rebases == 0 and r2.journal.rebases == 0


def test_project_switch_saves_and_restores_tabs(u3k, tmp_path: Path) -> None:
    a, b = tmp_path / "pa", tmp_path / "pb"
    a.mkdir()
    b.mkdir()
    (a / "a.txt").write_bytes(b"A\n")
    (b / "b.txt").write_bytes(b"B\n")
    u3k.workspace.load(a)
    wait_project(u3k)
    _open(u3k, a / "a.txt")
    u3k.workspace.switch(b)
    wait_project(u3k)
    assert pump(lambda: u3k.views() == [] or all(v.buffer.path != a / "a.txt" for v in u3k.views()))
    assert u3k.sidebar.root == b
    _open(u3k, b / "b.txt")
    u3k.workspace.switch(a)
    wait_project(u3k)
    assert pump(lambda: [v.buffer.display_name for v in u3k.views()] == ["a.txt"])
    assert u3k.project_root == a
    assert [p.name for p in u3k.app.recent_projects.items()][:2] == ["pa", "pb"]


def test_large_file_degraded_mode(u3k, tmp_path: Path) -> None:
    p = tmp_path / "big.py"
    p.write_bytes(b"x = 1\n" * 200_000)  # 1.2 MB
    view = _open(u3k, p)
    assert pump(lambda: u3k.minimap.editor is view)
    view.overrides["files.large_file_threshold_mb"] = 1
    u3k.configure_view(view)
    assert view.is_large()
    assert u3k.minimap.editor is None  # no minimap for large files
    u3k.refresh_status()
    assert "(large file)" in u3k.status.GetStatusText(6)


def test_split_and_unsplit_tabs(u3k) -> None:
    a = u3k.new_file()
    u3k.new_file()
    assert u3k.run_command("view.split_right")
    assert u3k.notebook.GetPageCount() == 2
    assert u3k.run_command("view.unsplit_all")
    assert a in u3k.views()


def test_auto_indent_after_colon(u3k) -> None:
    view = u3k.new_file()
    view.set_syntax("python")
    view.AddText("if x:")
    view.NewLine()
    pump(lambda: False, timeout=0.05)
    assert view.GetLineIndentation(1) == 4


def test_key_routing_runs_bound_command(u3k) -> None:
    before = u3k.notebook.GetPageCount()
    evt = wx.KeyEvent(wx.wxEVT_CHAR_HOOK)
    evt.SetKeyCode(ord("N"))
    evt.SetControlDown(True)
    u3k._on_char_hook(evt)
    assert pump(lambda: u3k.notebook.GetPageCount() == before + 1)


def _editor_focused(frame, monkeypatch) -> None:
    """Window focus is unreliable in tests (window may not be foreground)."""
    real = frame.context_keys
    monkeypatch.setattr(frame, "context_keys", lambda: {**real(), "editor_focus": True})


def test_chord_pending_then_cancel(u3k, monkeypatch) -> None:
    u3k.new_file()
    _editor_focused(u3k, monkeypatch)

    def key(code: int, ctrl: bool = True) -> None:
        e = wx.KeyEvent(wx.wxEVT_CHAR_HOOK)
        e.SetKeyCode(code)
        e.SetControlDown(ctrl)
        u3k._on_char_hook(e)

    key(ord("K"))
    assert "Waiting for second key" in u3k.status.GetStatusText(0)
    key(ord("Q"))
    assert "is not a command" in u3k.status.GetStatusText(0)


def test_palette_filters_commands(u3k) -> None:
    u3k.new_file()  # text commands need a view
    assert u3k.run_command("palette.show_commands")
    pal = u3k.palette
    assert pal.IsShown()
    pal.input.SetValue("tog com")
    assert pal.results
    assert pal.results[0][0].payload == "editor.toggle_comment"
    pal.dismiss()
    assert not pal.IsShown()


def test_settings_hot_reload_on_save(u3k) -> None:
    app = u3k.app
    path = app.ensure_user_file(app.paths.user_settings, "{}")
    plain = u3k.new_file()
    view = _open(u3k, path)
    view.SetText('{"editor.tab_size": 7}')
    assert u3k.save_view(view)
    assert pump(lambda: app.settings.get("editor.tab_size") == 7)
    # the JSON view keeps the syntax-specific default (2): syntax defaults beat user settings
    assert view.GetTabWidth() == 2
    u3k.focus_view(plain)  # a hidden tab is configured when it is shown (W-14)
    assert pump(lambda: plain.GetTabWidth() == 7)


def test_no_folder_hint_names_the_bound_keys_for_the_platform(u3k) -> None:
    from untitled3000.core.keymap import format_keys

    hint = u3k.files_pane.hint.GetLabel()
    assert format_keys(u3k.app.keymap.keys_for("project.open_folder")) in hint
    assert format_keys(u3k.app.keymap.keys_for("project.switch")) in hint
    # a user binding shows up after the key map is applied (menus are rebuilt then)
    from untitled3000.core.keymap import parse_bindings

    u3k.app.keymap.set_layer(
        "user", parse_bindings([{"keys": ["f9"], "command": "project.switch"}], source="user")
    )
    u3k.rebuild_menus()
    assert "F9 — Switch Project" in u3k.files_pane.hint.GetLabel()
