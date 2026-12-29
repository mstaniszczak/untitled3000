"""Moving a tab as a new view of the same Scintilla document (ui/editor/move.py, F2 of the
floating windows): text, undo history, dirty state and change counter are shared; selections,
folds, scroll, zoom and overrides are copied; the old view lets go of the document and its
page is destroyed a turn later. GUI tests (they run on CI)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from tests.ui.conftest import pump
from untitled3000.ui.editor.move import move_view
from untitled3000.ui.tabs import EditorTabs


def _open(frame: Any, path: Path) -> Any:
    frame.open_file(path)
    assert pump(lambda: frame.find_view(path.resolve()) is not None)
    return frame.find_view(path.resolve())


def _second_area(frame: Any) -> EditorTabs:
    """Another tab area (a floating window's, later)."""
    return EditorTabs(frame.center, frame.app.dispatcher)


def test_moved_view_shows_the_same_document_with_its_history(u3k: Any) -> None:
    old = u3k.new_file()
    old.AddText("world\n")
    old.GotoPos(0)  # not where the last insertion ended: Scintilla would merge the two steps
    old.AddText("hello\n")
    assert len(old.journal.steps) == 2
    owner, counter = old.owner, old.change_counter
    steps = len(old.journal.steps)
    old_page = old.page
    new = move_view(old, u3k.notebook)
    assert new is not old and new.owner is owner and owner.view is new
    assert owner.views == (new,)
    assert new.GetText() == "hello\nworld\n"
    assert new.dirty and new.CanUndo()
    assert new.change_counter == counter and len(new.journal.steps) == steps
    assert new in u3k.views() and old_page.view is old
    assert u3k.notebook.GetPageIndex(old_page) < 0  # out of its tab area at once
    assert pump(lambda: not old_page)  # destroyed a dispatcher turn later
    new.Undo()
    assert new.GetText() == "world\n"
    new.Redo()
    assert new.GetText() == "hello\nworld\n"


def test_edits_after_a_move_are_recorded_once(u3k: Any) -> None:
    old = u3k.new_file()
    old.AddText("a")
    new = move_view(old, u3k.notebook)
    counter, steps = new.change_counter, len(new.journal.steps)
    new.GotoPos(0)  # typing on right after "a" would merge into its undo step
    new.AddText("b")
    assert new.GetText() == "ba"
    assert new.change_counter == counter + 1  # one view recorded it, not two
    assert len(new.journal.steps) == steps + 1
    snap = new.history_snapshot()
    assert snap is not None and snap.base_text(new.GetText()) == ""


def test_the_old_view_lets_go_of_the_document(u3k: Any) -> None:
    old = u3k.new_file()
    old.AddText("shared")
    doc = int(old.GetDocPointer())
    new = move_view(old, u3k.notebook)
    assert int(new.GetDocPointer()) == doc  # sip.voidptr == is identity: compare ints
    if old:  # not yet destroyed: its own empty document, no callbacks
        assert int(old.GetDocPointer()) != doc and old.GetText() == ""
        assert old.on_dirty_changed is None and old.on_text_changed is None
    new.AddText("!")
    assert new.GetText() == "shared!"


def test_per_view_state_is_copied(u3k: Any, tmp_path: Path) -> None:
    p = tmp_path / "f.py"
    p.write_text("".join(f"def f{i}():\n    return {i}\n\n" for i in range(200)), "utf-8")
    old = _open(u3k, p)
    old.Colourise(0, -1)
    old.ToggleFold(0)  # close the first function
    old.set_selections([(30, 33), (60, 60)], 1)
    old.SetFirstVisibleLine(old.VisibleFromDocLine(120))
    old.set_override("editor.word_wrap", False)
    old.set_font_delta(2)
    new = move_view(old, u3k.notebook)
    assert not new.GetFoldExpanded(0)
    assert new.selections()[0] == (60, 60) and (30, 33) in new.selections()
    assert new.DocLineFromVisible(new.GetFirstVisibleLine()) == 120
    assert new.overrides == {"editor.word_wrap": False}
    assert new._font_delta == 2  # pyright: ignore[reportPrivateUsage]
    assert new.buffer is old.buffer and new.buffer.path == p.resolve()


def test_saving_after_a_move_marks_the_shared_document_clean(u3k: Any, tmp_path: Path) -> None:
    p = tmp_path / "s.txt"
    p.write_text("x\n", "utf-8")
    old = _open(u3k, p)
    old.AddText("y")
    new = move_view(old, u3k.notebook)
    assert new.dirty
    assert u3k.save_view(new, sync=True)
    assert not new.dirty and p.read_text("utf-8").startswith("y")


def test_move_to_another_tab_area(u3k: Any) -> None:
    area = _second_area(u3k)
    old = u3k.new_file()
    old.AddText("elsewhere")
    new = move_view(old, area)
    assert area.GetPageIndex(new.page) == 0
    assert new.page.GetParent() is area  # built there: never reparented
    assert new not in u3k.views()
    assert new.GetText() == "elsewhere"


def test_a_plugin_handle_follows_the_moved_tab(u3k: Any) -> None:
    from untitled3000.ui.plugins.wx_api import WxView, widget_of

    old = u3k.new_file()
    handle = WxView(old, None)  # type: ignore[arg-type]
    new = move_view(old, u3k.notebook)
    assert pump(lambda: not old)
    assert handle.is_alive and widget_of(handle) is new


def test_closing_the_moved_tab_closes_the_document(u3k: Any) -> None:
    old = u3k.new_file()
    new = move_view(old, u3k.notebook)
    assert u3k.close_view(new)
    assert pump(lambda: not new)
    assert new.owner.view is new and not new  # owner keeps only a dead view: live_view None


def test_hand_overs_run_on_the_source_window_wiring_on_the_target(
    u3k: Any, monkeypatch: Any
) -> None:
    from tests.ui.conftest import new_window

    dst = new_window(u3k.app)
    calls: list[tuple[str, Any]] = []
    for frame in (u3k, dst):
        for name in ("lsp", "git", "debug", "forge"):
            bridge = getattr(frame, name)
            monkeypatch.setattr(
                bridge,
                "view_moved",
                lambda old, new, n=name, f=frame: calls.append((n, f)),
            )
    old = u3k.new_file()
    old.AddText("across")
    new = move_view(old, dst.notebook)
    assert sorted(n for n, _f in calls) == ["debug", "forge", "git", "lsp"]
    assert all(f is u3k for _n, f in calls)  # the window the tab left
    assert new.page.frame is dst and new.on_dirty_changed == dst._on_view_dirty
    assert new in dst.views() and new not in u3k.views()
    assert new.GetText() == "across"


def test_the_outline_never_shows_the_retired_view(u3k: Any, tmp_path: Path) -> None:
    p = tmp_path / "o.py"
    p.write_text("def alpha():\n    pass\n\n\ndef beta():\n    pass\n", "utf-8")
    old = _open(u3k, p)
    outline = u3k.outline
    outline.attach(old)
    outline.refresh()  # a refresh still pending when the tab moves
    new = move_view(old, u3k.notebook)
    assert outline.view is not old
    assert pump(lambda: [s.name for s in u3k.symbols.latest(new)] == ["alpha", "beta"])
    assert u3k.symbols.cached(new) == u3k.symbols.latest(new)  # not [] for the shared text


def test_the_find_panel_follows_the_moved_view(u3k: Any) -> None:
    fp = u3k.find_panel
    old = u3k.new_file()
    old.AddText("needle haystack needle")
    query = object()
    fp._highlighted = old  # pyright: ignore[reportPrivateUsage]
    fp._scope_view, fp._scope = old, (0, 6)  # pyright: ignore[reportPrivateUsage]
    fp._searched = (old, old.change_counter, query, None)  # pyright: ignore[reportPrivateUsage]
    new = move_view(old, u3k.notebook)
    assert fp._highlighted is new  # pyright: ignore[reportPrivateUsage]
    assert fp._scope_view is new  # pyright: ignore[reportPrivateUsage]
    assert fp._searched == (new, new.change_counter, query, None)  # pyright: ignore[reportPrivateUsage]


def test_the_find_panel_lets_go_when_the_tab_leaves_the_window(u3k: Any) -> None:
    from tests.ui.conftest import new_window

    dst = new_window(u3k.app)
    fp = u3k.find_panel
    old = u3k.new_file()
    old.AddText("needle")
    fp._highlighted = old  # pyright: ignore[reportPrivateUsage]
    fp._searched = (old, old.change_counter, object(), None)  # pyright: ignore[reportPrivateUsage]
    move_view(old, dst.notebook)
    assert fp._highlighted is None and fp._searched is None  # pyright: ignore[reportPrivateUsage]
