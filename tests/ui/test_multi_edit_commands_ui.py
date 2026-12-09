"""GUI scenario tests: the editing commands built on the multi-range edit helper.

They pin what a user sees (text, undo steps, carets, selections), not how it is done.
"""

from __future__ import annotations

from pathlib import Path

import wx.stc as stc

from tests.ui.conftest import pump


def _open(frame, path: Path):
    frame.open_file(path)
    assert pump(lambda: frame.find_view(path.resolve()) is not None)
    return frame.find_view(path.resolve())


def _view_with(u3k, tmp_path: Path, name: str, data: bytes):
    p = tmp_path / name
    p.write_bytes(data)
    return _open(u3k, p)


def _sel_texts(view) -> list[str]:
    return sorted(
        view.GetTextRange(*sorted((view.GetSelectionNAnchor(i), view.GetSelectionNCaret(i))))
        for i in range(view.GetSelections())
    )


def test_toggle_comment_two_carets_keep_their_characters_and_undo_once(u3k, tmp_path) -> None:
    view = _view_with(u3k, tmp_path, "a.py", b"    a = 1\nmid\n    b = 2\n")
    text = view.GetText().encode()
    view.SetSelection(text.index(b"a"), text.index(b"a"))
    view.AddSelection(text.index(b"b"), text.index(b"b"))
    assert u3k.run_command("editor.toggle_comment")
    assert view.GetText() == "    # a = 1\nmid\n    # b = 2\n"
    assert view.GetSelections() == 2
    after = view.GetText().encode()
    assert sorted(view.GetSelectionNCaret(i) for i in range(2)) == [
        after.index(b"a"),
        after.index(b"b"),
    ]
    assert u3k.run_command("editor.undo")
    assert view.GetText() == "    a = 1\nmid\n    b = 2\n"


def test_toggle_comment_keeps_selected_text_selected(u3k, tmp_path) -> None:
    view = _view_with(u3k, tmp_path, "b.py", b"x = 1\ny = 2\nz = 3\n")
    view.SetSelection(len("x = 1\n"), len("x = 1\ny = 2\nz"))  # "y = 2\nz": starts at the y
    assert u3k.run_command("editor.toggle_comment")
    assert view.GetText() == "x = 1\n# y = 2\n# z = 3\n"
    assert _sel_texts(view) == ["y = 2\n# z"]


def test_toggle_comment_keeps_each_lines_own_line_ending(u3k, tmp_path) -> None:
    view = _view_with(u3k, tmp_path, "c.py", b"a\r\nb\nc\r\n")
    view.SetEOLMode(stc.STC_EOL_LF)  # a mixed file: the command must not unify it
    view.SetSelection(0, view.GetLength())
    assert u3k.run_command("editor.toggle_comment")
    assert view.GetText() == "# a\r\n# b\n# c\r\n"


def test_toggle_block_comment_wraps_each_selection_in_one_undo_step(u3k, tmp_path) -> None:
    view = _view_with(u3k, tmp_path, "d.css", b"a b c\nd\n")
    view.SetSelection(0, 1)
    view.AddSelection(5, 4)
    assert u3k.run_command("editor.toggle_block_comment")
    assert view.GetText() == "/* a */ b /* c */\nd\n"
    assert u3k.run_command("editor.undo")
    assert view.GetText() == "a b c\nd\n"


def test_toggle_block_comment_without_selection_wraps_the_line(u3k, tmp_path) -> None:
    view = _view_with(u3k, tmp_path, "e.css", b"a b\nc d\n")
    view.GotoPos(5)
    assert u3k.run_command("editor.toggle_block_comment")
    assert view.GetText() == "a b\n/* c d */\n"


def test_join_lines_without_selection_joins_the_next_line(u3k, tmp_path) -> None:
    view = _view_with(u3k, tmp_path, "f.txt", b"one\n   two\nthree\n")
    view.GotoPos(1)
    assert u3k.run_command("editor.join_lines")
    assert view.GetText() == "one two\nthree\n"
    assert u3k.run_command("editor.undo")
    assert view.GetText() == "one\n   two\nthree\n"


def test_join_lines_two_blocks_are_one_undo_step(u3k, tmp_path) -> None:
    view = _view_with(u3k, tmp_path, "g.txt", b"a\nb\nc\nd\ne\nf\n")
    view.SetSelection(0, len("a\nb\nc"))
    # Lines 0-2 and 4-5 (line d between them keeps the blocks apart; adjacent blocks would merge).
    view.AddSelection(len("a\nb\nc\nd\ne\nf"), len("a\nb\nc\nd\n"))
    assert u3k.run_command("editor.join_lines")
    assert view.GetText() == "a b c\nd\ne f\n"
    assert u3k.run_command("editor.undo")
    assert view.GetText() == "a\nb\nc\nd\ne\nf\n"


def test_join_lines_on_the_last_line_does_nothing(u3k, tmp_path) -> None:
    view = _view_with(u3k, tmp_path, "h.txt", b"a\nb")
    view.GotoPos(view.GetLength())
    assert u3k.run_command("editor.join_lines")
    assert view.GetText() == "a\nb"


def test_case_change_keeps_selection_direction_and_undoes_once(u3k) -> None:
    view = u3k.new_file()
    view.SetText("żółw abc def")
    n = len("żółw".encode())
    # Backwards: caret at the start (the first one is the main selection).
    view.set_selections([(n, 0), (len("żółw abc ".encode()), len("żółw abc def".encode()))])
    assert (view.GetSelectionNAnchor(0), view.GetSelectionNCaret(0)) == (n, 0)
    assert u3k.run_command("editor.upper_case")
    assert view.GetText() == "ŻÓŁW abc DEF"
    assert (view.GetSelectionNAnchor(0), view.GetSelectionNCaret(0)) == (n, 0)
    assert _sel_texts(view) == ["DEF", "ŻÓŁW"]
    assert u3k.run_command("editor.undo")
    assert view.GetText() == "żółw abc def"


def test_case_change_with_growing_text_moves_later_selections(u3k) -> None:
    view = u3k.new_file()
    view.SetText("straße x straße")
    first = len("straße".encode())
    view.SetSelection(0, first)
    view.AddSelection(len("straße x straße".encode()), len("straße x ".encode()))
    assert u3k.run_command("editor.upper_case")  # ß -> SS: the text grows by one byte
    assert view.GetText() == "STRASSE x STRASSE"
    assert _sel_texts(view) == ["STRASSE", "STRASSE"]


def test_replace_all_is_one_undo_step_and_keeps_crlf(u3k) -> None:
    view = u3k.new_file()
    view.SetEOLMode(stc.STC_EOL_CRLF)
    view.SetText("a = 1\r\nb = 1\r\n")
    panel = u3k.find_panel
    u3k.run_command("find.show_replace")
    panel.find_text.ChangeValue("= 1")
    panel.replace_text.ChangeValue("= 22\nx")
    panel.regex.SetValue(True)
    panel.replace_everything()
    assert view.GetText() == "a = 22\r\nx\r\nb = 22\r\nx\r\n"
    assert u3k.run_command("editor.undo")
    assert view.GetText() == "a = 1\r\nb = 1\r\n"
    panel.close()


def test_case_change_selection_inside_a_caret_word_is_converted_once(u3k) -> None:
    view = u3k.new_file()
    view.SetText("hello")
    view.SetSelection(1, 4)  # "ell"
    view.AddSelection(0, 0)  # a caret: its word is 0..5, which contains the selection
    assert u3k.run_command("editor.upper_case")
    assert view.GetText() == "HELLO"
    assert u3k.run_command("editor.undo")
    assert view.GetText() == "hello"


def test_case_change_selection_overlapping_a_caret_word_is_converted_as_one(u3k) -> None:
    view = u3k.new_file()
    view.SetText("foo bar")
    view.SetSelection(2, 5)  # "o b"
    view.AddSelection(6, 6)  # a caret inside "bar": its word is 4..7
    assert u3k.run_command("editor.upper_case")
    assert view.GetText() == "foO BAR"
    assert u3k.run_command("editor.undo")
    assert view.GetText() == "foo bar"


def test_case_change_several_carets_in_one_word_convert_it_once(u3k) -> None:
    view = u3k.new_file()
    view.SetText("straße x")
    view.SetSelection(1, 1)
    view.AddSelection(3, 3)  # both inside "straße"; ß grows the text by one byte
    assert u3k.run_command("editor.upper_case")
    assert view.GetText() == "STRASSE x"


def test_toggle_block_comment_several_carets_on_one_line_wrap_it_once(u3k, tmp_path) -> None:
    view = _view_with(u3k, tmp_path, "i.css", b"a b c\nd\n")
    view.SetSelection(0, 0)
    view.AddSelection(2, 2)
    view.AddSelection(4, 4)
    assert u3k.run_command("editor.toggle_block_comment")
    assert view.GetText() == "/* a b c */\nd\n"
    assert u3k.run_command("editor.toggle_block_comment")
    assert view.GetText() == "a b c\nd\n"


def test_toggle_block_comment_overlapping_ranges_are_wrapped_as_their_union(u3k, tmp_path) -> None:
    view = _view_with(u3k, tmp_path, "j.css", b"a b\nc d\ne f\n")
    view.SetSelection(1, 1)  # a caret on line 1: its whole line
    view.AddSelection(9, 2)  # from the middle of line 1 to after the "e" on line 3
    assert u3k.run_command("editor.toggle_block_comment")
    assert view.GetText() == "/* a b\nc d\ne */ f\n"


def test_toggle_comment_on_non_ascii_lines_keeps_carets_on_their_characters(u3k, tmp_path) -> None:
    view = _view_with(u3k, tmp_path, "k.py", "żółw = 1\n😀 = 2\n".encode())
    raw = view.GetText().encode()
    view.SetSelection(raw.index(b"= 1"), raw.index(b"= 1"))
    view.AddSelection(raw.index(b"= 2"), raw.index(b"= 2"))
    assert u3k.run_command("editor.toggle_comment")
    assert view.GetText() == "# żółw = 1\n# 😀 = 2\n"
    after = view.GetText().encode()
    assert sorted(view.GetSelectionNCaret(i) for i in range(2)) == [
        after.index(b"= 1"),
        after.index(b"= 2"),
    ]
    assert u3k.run_command("editor.toggle_comment")
    assert view.GetText() == "żółw = 1\n😀 = 2\n"


def test_join_lines_keeps_the_line_endings_after_each_block(u3k, tmp_path) -> None:
    view = _view_with(u3k, tmp_path, "l.txt", b"a\r\nb\r\nc\nd\ne\r\nf\n")
    view.SetSelection(0, len("a\r\nb"))
    view.AddSelection(len("a\r\nb\r\nc\nd\ne"), len("a\r\nb\r\nc\nd"))
    assert u3k.run_command("editor.join_lines")
    assert view.GetText() == "a b\r\nc\nd e\r\nf\n"
