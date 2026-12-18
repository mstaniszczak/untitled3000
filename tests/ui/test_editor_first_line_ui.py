"""``EditorView.first_line``: the start of the first line for syntax detection, a bounded
read even when the whole file is one huge line (GUI thread)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from tests.ui.conftest import pump
from untitled3000.core.syntax import FIRST_LINE_CHARS


def _open(frame: Any, path: Path) -> Any:
    frame.open_file(path)
    assert pump(lambda: frame.find_view(path.resolve()) is not None)
    return frame.find_view(path.resolve())


def test_the_first_line_is_cut_and_has_no_line_break(u3k: Any, tmp_path: Path) -> None:
    p = tmp_path / "script"
    p.write_bytes(b"#!/usr/bin/env python3\nprint(1)\n")
    assert _open(u3k, p).first_line() == "#!/usr/bin/env python3"


def test_a_huge_single_line_is_read_in_part(u3k: Any, tmp_path: Path) -> None:
    p = tmp_path / "huge.txt"
    p.write_bytes(b"#!x " + b"a" * 3_000_000)
    line = _open(u3k, p).first_line()
    assert line.startswith("#!x aaa") and len(line) == FIRST_LINE_CHARS


def test_an_empty_file_has_an_empty_first_line(u3k: Any, tmp_path: Path) -> None:
    p = tmp_path / "empty.txt"
    p.write_bytes(b"")
    assert _open(u3k, p).first_line() == ""
