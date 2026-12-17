"""GUI tests for the LSP editor pieces: decorations, completion popup, call tips, change hook."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
import wx.stc as stc

from tests.ui.conftest import pump, wait_project
from untitled3000.ui.completion_popup import CompletionPopup, PopupRow
from untitled3000.ui.editor import decorations, tips


def _view(frame, tmp_path: Path, text: str, name: str = "a.py"):
    p = tmp_path / name
    p.write_bytes(text.encode("utf-8"))
    frame.open_file(p)
    assert pump(lambda: frame.find_view(p.resolve()) is not None)
    return frame.find_view(p.resolve())


def test_text_change_hook_reports_line_byte_col_and_texts(u3k, tmp_path: Path) -> None:
    view = _view(u3k, tmp_path, "zażółć\nb = 2\n")
    calls: list[list[tuple[int, int, str, str]]] = []
    view.on_text_changed = lambda v, edits: calls.append(list(edits))
    end_of_first = view.GetLineEndPosition(0)
    view.InsertText(end_of_first, "ę")
    view.DeleteRange(view.PositionFromLine(1), 1)
    view.Undo()
    assert calls == [
        [(0, len("zażółć".encode()), "", "ę")],
        [(1, 0, "b", "")],
        [(1, 0, "", "b")],
    ]
    # a batch (Replace All, replacing the whole text) and Undo / Redo: one call, in order
    calls.clear()
    with view.undo_group(), view.batched_text_changes():
        view.InsertText(0, "x")
        view.InsertText(view.PositionFromLine(1), "y")
    assert calls == [[(0, 0, "", "x"), (1, 0, "", "y")]]
    calls.clear()
    view.undo_keeping_selections()
    assert calls == [[(1, 0, "y", ""), (0, 0, "x", "")]]  # undone last to first


def test_decorations_mark_ranges_and_gutter(u3k, tmp_path: Path) -> None:
    view = _view(u3k, tmp_path, "x = 1\ny = undefined\n")
    decorations.define(view, u3k.app.theme)
    start = view.PositionFromLine(1) + 4
    decorations.show(
        view,
        [
            (start, start + 9, decorations.ERROR, False),
            (0, 0, decorations.WARNING, False),  # empty range → one character
            (2, 3, decorations.HINT, True),
        ],
    )
    err = decorations.INDICATORS[decorations.ERROR]
    assert view.IndicatorValueAt(err, start) and view.IndicatorValueAt(err, start + 8)
    assert not view.IndicatorValueAt(err, start + 9)
    assert view.IndicatorValueAt(decorations.INDICATORS[decorations.WARNING], 0)
    assert view.IndicatorValueAt(decorations.UNNECESSARY_INDICATOR, 2)
    assert view.MarkerGet(1) & (1 << decorations.MARKERS[decorations.ERROR])
    assert view.MarkerGet(0) & (1 << decorations.MARKERS[decorations.WARNING])
    # regression: the minimap's viewport marker once shared the error marker's number and
    # redefined it as invisible on every sync
    u3k.minimap.attach(None, u3k.app.theme)  # tab switch: the minimap re-attaches
    u3k.minimap.attach(view, u3k.app.theme)
    u3k.minimap.sync()
    sci_markersymboldefined = 2529  # no wrapper in wxPython
    defined = view.SendMsg(sci_markersymboldefined, decorations.MARKERS[decorations.ERROR], 0)
    assert defined == stc.STC_MARK_CIRCLE
    assert view.MarkerGet(1) & (1 << decorations.MARKERS[decorations.ERROR])
    decorations.clear(view)
    assert not view.IndicatorValueAt(err, start)
    assert view.MarkerGet(1) & decorations.MARKER_MASK == 0


def test_completion_popup_rows_selection_and_accept(u3k, tmp_path: Path) -> None:
    view = _view(u3k, tmp_path, "import os\nos.pa\n")
    popup = CompletionPopup(u3k, u3k.app.theme)
    accepted: list[PopupRow] = []
    popup.on_accept = accepted.append
    rows = [
        PopupRow("path", "module", "module", (0, 1)),
        PopupRow("pardir", "str", "constant", (0, 1)),
        PopupRow("pathsep", "str", "constant", (0, 1)),
    ]
    anchor = view.PositionFromLine(1) + 3
    popup.show_rows(view, anchor, rows)
    try:
        assert popup.visible and popup.view is view
        assert popup.selected_row() == rows[0]
        popup.move(-1)  # wraps to the last row
        assert popup.selected_row() == rows[2]
        popup.move(1)
        popup.move(1)
        assert popup.selected_row() == rows[1]
        popup.set_doc("Doc for pardir")
        # re-showing a filtered list keeps the highlighted item
        popup.show_rows(view, anchor, [rows[1], rows[2]])
        assert popup.selected_row() == rows[1]
        popup.accept()
        assert accepted == [rows[1]]
        popup.dismiss()
        assert not popup.visible and popup.view is None
    finally:
        popup.Destroy()


def test_call_tip_with_unicode_highlight(u3k, tmp_path: Path) -> None:
    view = _view(u3k, tmp_path, "f(\n")
    tips.define(view, u3k.app.theme)
    tips.show(view, 2, "f(żółw: int, b: str)", highlight=(2, 11))
    assert view.CallTipActive()
    tips.hide(view)
    assert not view.CallTipActive()


_PY = (
    "class Foo:\n    def bar(self, x):\n        return x\n\n\n"
    "def zażółć():\n    pass\n\nLIMIT = 3\n"
)


@pytest.mark.skipif(sys.platform != "win32", reason="GTK's tree control selects an item by itself")
def test_outline_pane_shows_python_symbols_and_follows_caret(u3k, tmp_path: Path) -> None:
    view = _view(u3k, tmp_path, _PY)
    assert u3k.panes.is_shown("outline")  # shown by default, below the Files pane
    outline = u3k.outline
    assert pump(lambda: outline.view is view and bool(outline.symbols))
    names = [s.name for s in outline.symbols]
    assert names == ["Foo", "zażółć", "LIMIT"]
    assert [c.name for c in outline.symbols[0].children] == ["bar"]
    # caret inside bar → bar selected in the tree
    view.GotoPos(view.PositionFromLine(2) + 8)
    outline.on_caret(view)
    current = outline.current_symbol()
    assert current is not None and current.name == "bar"
    assert not outline.tree.GetSelection().IsOk()  # bold marker, the selection is untouched
    # edits refresh the outline after a short delay
    view.AppendText("\ndef added():\n    pass\n")
    outline.on_caret(view)
    assert pump(lambda: "added" in [s.name for s in outline.symbols], timeout=3.0)
    # filter + go
    outline.filter.SetValue("zaż")
    root = outline.tree.GetRootItem()
    first, _ = outline.tree.GetFirstChild(root)
    assert outline.tree.GetItemData(first).name == "zażółć"
    outline._go(first, focus=False)
    start = view.PositionFromLine(5) + 4
    assert view.GetSelectionStart() == start
    assert view.GetSelectionEnd() == start + len("zażółć".encode())
    assert u3k.run_command("view.toggle_outline")
    assert not u3k.panes.is_shown("outline")


def test_outline_keeps_its_items_when_only_positions_move(u3k, tmp_path: Path) -> None:
    # W-4: a blank line above everything moves every range; the tree is not rebuilt, its
    # items get the new symbols
    view = _view(u3k, tmp_path, _PY)
    outline = u3k.outline
    assert pump(lambda: outline.view is view and bool(outline.symbols))
    count = len(outline._items)
    assert count
    item_of_foo = outline._items[id(outline.symbols[0])]
    view.InsertText(0, "\n")
    outline.on_caret(view)
    assert pump(lambda: outline.symbols and outline.symbols[0].range.start.line == 1, timeout=3)
    foo = outline.symbols[0]
    assert outline._items[id(foo)] == item_of_foo
    assert outline.tree.GetItemData(item_of_foo) is foo
    assert len(outline._items) == count
    view.SetSavePoint()


def test_goto_anything_at_lists_current_file_symbols(u3k, tmp_path: Path) -> None:
    from untitled3000.ui.goto_anything import GotoAnything

    view = _view(u3k, tmp_path, _PY)
    view.SetFocus()
    goto = GotoAnything(u3k)
    goto.show("@")
    panel = u3k.quick_panel()
    try:
        assert pump(lambda: any(it.text == "Foo.bar" for it, _ in panel.results), timeout=3.0)
        panel.input.SetValue("@bar")
        assert pump(lambda: panel.results and panel.results[0][0].text == "Foo.bar")
        _item, match = panel.results[0]
        assert match is not None and list(match.positions) == [4, 5, 6]
        panel._accept()
        assert pump(lambda: view.GetSelectedText() == "bar")
    finally:
        panel.dismiss()


def test_problems_pane_lists_filters_and_opens(u3k, tmp_path: Path) -> None:
    from untitled3000.core.diagnostics import DiagnosticStore
    from untitled3000.core.uris import path_to_uri

    view = _view(u3k, tmp_path, "x = undefined\ny = 2\n")
    uri = path_to_uri(str(view.buffer.path))
    store = DiagnosticStore()
    pane = u3k.problems
    assert not pane._built  # hidden panes are built when first shown (startup time)
    assert u3k.run_command("view.toggle_problems")
    assert pane._built
    pane.set_store(store, str(tmp_path))
    rng = {"start": {"line": 0, "character": 4}, "end": {"line": 0, "character": 13}}
    rng2 = {"start": {"line": 1, "character": 0}, "end": {"line": 1, "character": 1}}
    store.set(
        uri,
        "basedpyright",
        [
            {"range": rng, "message": '"undefined" is not defined', "severity": 1, "source": "bp"},
            {"range": rng2, "message": "unused", "severity": 2, "code": "F841", "source": "ruff"},
        ],
    )
    assert pump(lambda: len(pane.rows) == 2)
    assert pane.list.OnGetItemText(0, 3) == "a.py"
    assert pane.list.OnGetItemText(1, 2) == "ruff(F841)"
    assert pane.toggles[1].GetLabel() == "Errors (1)"
    pane.toggles[2].SetValue(False)
    pane.refresh()
    assert [r.message for r in pane.rows] == ['"undefined" is not defined']
    view.GotoPos(view.GetLength())
    pane.open_row(0)
    assert pump(lambda: view.GetSelectedText() == "undefined")
    assert u3k.panes.is_shown("problems")
    pane.set_store(None)
    assert pane.rows == []


# -- end to end with the real servers from .venv (basedpyright + ruff) -----------------------
def _need_servers() -> None:
    import shutil

    for exe in ("basedpyright-langserver", "ruff"):
        if shutil.which(exe) is None:
            pytest.skip(f"{exe} not found")


def _project(u3k, tmp_path: Path, text: str):
    root = tmp_path / "proj"
    root.mkdir()
    p = root / "m.py"
    p.write_bytes(text.encode("utf-8"))
    u3k.open_folder(root)
    wait_project(u3k)
    u3k.open_file(p)
    assert pump(lambda: u3k.find_view(p.resolve()) is not None)
    view = u3k.find_view(p.resolve())
    assert pump(lambda: view.lsp_doc is not None)
    return view


def _diag_lines(view) -> set[int]:
    from untitled3000.ui.editor import decorations

    lines = set()
    for line in range(view.GetLineCount()):
        if view.MarkerGet(line) & decorations.MARKER_MASK:
            lines.add(line)
    return lines


@pytest.mark.lsp
@pytest.mark.lsp_integration
def test_lsp_diagnostics_reach_editor_and_problems(u3k, tmp_path: Path) -> None:
    _need_servers()
    view = _project(u3k, tmp_path, "import os\n\nx: int = 'zażółć'\nprint(undefined_name)\n")
    assert pump(lambda: {2, 3} <= _diag_lines(view), timeout=20.0)
    pane = u3k.problems
    assert u3k.run_command("view.toggle_problems")
    assert pump(lambda: len(pane.rows) >= 2, timeout=5.0)
    assert any("undefined_name" in r.message for r in pane.rows)
    assert "basedpyright" in u3k.status.GetStatusText(7) or "✕" in u3k.status.GetStatusText(7)
    # F8 goes to the first problem
    view.GotoPos(0)
    assert u3k.run_command("lsp.next_problem")
    assert view.GetSelectionStart() != view.GetSelectionEnd()


@pytest.mark.lsp
@pytest.mark.lsp_integration
def test_lsp_completion_popup_and_accept(u3k, tmp_path: Path) -> None:
    _need_servers()
    view = _project(u3k, tmp_path, "import os\nos.\n")
    view.SetFocus()
    view.GotoPos(view.GetLineEndPosition(1))
    feats = u3k.lsp.features
    feats.complete(view)
    assert pump(feats.completion_visible, timeout=20.0)
    # typing narrows the list (client-side filter)
    view.AddText("pat")
    feats.text_changed(view)
    assert pump(
        lambda: (
            feats.completion_visible()
            and feats.popup().selected_row() is not None
            and feats.popup().selected_row().label.startswith("path")
        ),
        timeout=5.0,
    )
    assert u3k.context_keys()["completion_visible"]
    feats.completion_accept()
    assert view.GetLine(1).rstrip().startswith("os.path")
    assert not feats.completion_visible()


@pytest.mark.lsp
@pytest.mark.lsp_integration
def test_lsp_definition_rename_and_format(u3k, tmp_path: Path) -> None:
    _need_servers()
    text = "def zażółć(a,b):\n    return a+b\n\n\nvalue=zażółć(1,2)\n"
    view = _project(u3k, tmp_path, text)
    view.SetFocus()
    # go to definition from the call
    call = view.PositionFromLine(4) + len(b"value=")
    view.GotoPos(call + 2)
    assert u3k.run_command("lsp.goto_definition")
    assert pump(lambda: view.LineFromPosition(view.GetCurrentPos()) == 0, timeout=20.0)
    # rename through the workspace edit path (dialog bypassed)
    feats = u3k.lsp.features
    doc = view.lsp_doc
    fut = doc.manager.rename(doc.uri, {"line": 0, "character": 5}, "suma")
    edit = fut.result(timeout=20)
    results: list[tuple[bool, str | None, int]] = []
    feats.apply_workspace_edit(edit, root=doc.project.root, on_done=lambda *r: results.append(r))
    assert pump(lambda: bool(results))
    ok, failure, files = results[0]
    assert ok, failure
    assert files == 1
    assert view.GetText().count("suma") == 2
    view.Undo()  # one undo step for the whole rename
    assert view.GetText().count("zażółć") == 2
    # ruff formats the document in one undo step
    assert u3k.run_command("lsp.format_document")
    assert pump(lambda: "def zażółć(a, b):" in view.GetText(), timeout=20.0)
    assert "value = zażółć(1, 2)" in view.GetText()


@pytest.mark.lsp
@pytest.mark.lsp_integration
def test_lsp_document_symbols_feed_outline(u3k, tmp_path: Path) -> None:
    _need_servers()
    _project(u3k, tmp_path, "class Zażółć:\n    def metoda(self):\n        pass\n")
    calls: list[object] = []
    original = u3k.lsp.document_symbols

    def spy(v):
        fut = original(v)
        calls.append(fut)
        return fut

    u3k.symbols.lsp = spy
    u3k.symbols.forget(u3k.active_view())  # the first outline came before the spy
    u3k.outline.attach(None)
    u3k.after_layout_change()
    outline = u3k.outline
    assert pump(lambda: [s.name for s in outline.symbols] == ["Zażółć"], timeout=20.0)
    assert calls, "the outline came from the language server"
    assert [c.name for c in outline.symbols[0].children] == ["metoda"]


def test_hover_tip_never_outlives_a_switch_or_a_late_answer(u3k, tmp_path: Path) -> None:
    view = _view(u3k, tmp_path, "x = 1\n")
    feats = u3k.lsp.features
    tips.define(view, u3k.app.theme)
    feats._show_hover(view, 0, "hover text")
    assert view.CallTipActive()
    u3k.lsp.hide_popups()  # project switch / window deactivated
    assert not view.CallTipActive()
    # a mouse-hover answer that arrives after the mouse moved on is dropped
    dwell = feats._dwell
    feats._on_leave(__import__("wx").MouseEvent())
    assert feats._dwell != dwell


def test_offset_of_never_splits_a_character(u3k, tmp_path: Path) -> None:
    from untitled3000.core.textpos import Pos

    view = _view(u3k, tmp_path, "żółw = 1\n")  # ż ó ł: 2 bytes each
    assert view.offset_of(Pos(0, 1)) == 0  # inside "ż": its first byte
    assert view.offset_of(Pos(0, 2)) == 2
    assert view.offset_of(Pos(0, 3)) == 2  # inside "ó"
    assert view.offset_of(Pos(0, 99)) == view.GetLineEndPosition(0)
    assert view.offset_of(Pos(9, 0)) == view.GetLength()


def test_outside_file_in_its_own_project_gets_that_projects_servers(
    u3k, tmp_path: Path, monkeypatch
) -> None:
    """W-20: the folder of an outside file is looked at off the GUI thread, once."""
    from types import SimpleNamespace

    tmp_path = tmp_path.resolve()
    proj, other, loose = tmp_path / "proj", tmp_path / "other", tmp_path / "loose"
    for d in (proj, other / "src", loose):
        d.mkdir(parents=True)
    (other / ".venv").mkdir()
    u3k.open_folder(proj)
    wait_project(u3k)
    proj = u3k.project_root
    bridge = u3k.lsp
    attached: list[object] = []
    monkeypatch.setattr(bridge, "attach", lambda v: attached.append(v))
    assert bridge.root_for(proj / "a.py") == (proj, False)
    assert bridge.root_for(other / "src" / "a.py") is None  # not looked at yet
    # distinct by value too: SimpleNamespace compares equal by attributes
    v1, v2 = SimpleNamespace(lsp_doc=None, n=1), SimpleNamespace(lsp_doc=None, n=2)
    bridge._find_own_root(v1, other / "src")
    bridge._find_own_root(v2, other / "src")  # the same folder: one look, both wait
    bridge._find_own_root(v1, loose)
    assert pump(lambda: len(attached) == 3, timeout=15)
    assert attached.count(v1) == 2 and attached.count(v2) == 1
    assert bridge.root_for(other / "src" / "a.py") == (other, True)
    assert bridge.root_for(loose / "a.py") == (proj, False)
