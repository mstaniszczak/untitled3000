"""The unreviewed-hunk marks of the editor in a real window (GUI, CI; written, not run
locally): a file with two changed hunks against HEAD shows a gutter dot and a minimap bar at
each; marking a hunk in its diff tab removes its dot, unmarking brings it back; the setting
and unsaved edits remove them. Real temporary repository, real clicks on the diff page's
*Mark reviewed* button and real ``review.*`` commands."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from tests.services.git.git_helpers import commit_all, init_repo
from tests.ui.conftest import pump
from tests.ui.diffview.test_diff_tab import (  # noqa: F401 (_git_isolation: an autouse fixture)
    Probe,
    _git_isolation,
    diff_tab,
    loaded,
)
from tests.ui.test_git_ui import TEXT, open_doc, write
from untitled3000.ui.editor import review_decor
from untitled3000.ui.plugins import margins

pytestmark = pytest.mark.needs_webview


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = init_repo(tmp_path / "repo")
    write(root / "a.txt", TEXT)
    commit_all(root, "first commit")
    return root.resolve()


EDITED = TEXT.replace("line 2\n", "line two\n").replace("line 17\n", "x\n")


def dots(view: Any) -> list[int]:
    st = margins.state(view)
    if st is None:
        return []
    return sorted(line for line, cell in st.cells.items() if any(m.text == "●" for m in cell.marks))


def bars(view: Any) -> list[int]:
    out = []
    for line in range(view.GetLineCount()):
        if view.IndicatorValueAt(review_decor.INDICATOR, view.PositionFromLine(line)):
            out.append(line)
    return out


def open_both(u3k: Any, repo: Path) -> tuple[Any, Any, Probe]:
    write(repo / "a.txt", EDITED)
    view = open_doc(u3k, repo / "a.txt")
    u3k.focus_view(view)
    assert pump(lambda: dots(view) == [1, 16], timeout=20), dots(view)
    u3k.run_command("git.diff_file")
    tab = diff_tab(u3k)
    probe = Probe(tab)
    loaded(probe)
    return view, tab, probe


def test_dots_and_minimap_bars_at_the_first_line_of_each_unreviewed_hunk(
    u3k: Any, repo: Path
) -> None:
    view, _tab, _probe = open_both(u3k, repo)
    assert bars(view) == [1, 16]
    marks = margins.state(view)
    assert marks is not None
    cell = marks.cells[1]
    assert "Not reviewed" in cell.tooltip
    # the minimap draws the indicator in its own colour, the editor not at all
    assert u3k.minimap.IndicatorGetStyle(review_decor.INDICATOR) != view.IndicatorGetStyle(
        review_decor.INDICATOR
    )


def test_marking_a_hunk_in_the_diff_tab_removes_its_dot_and_unmarking_brings_it_back(
    u3k: Any, repo: Path
) -> None:
    view, _tab, probe = open_both(u3k, repo)
    probe.value("document.querySelector('[data-a=hunk-action]').click()")  # the first hunk
    assert pump(lambda: dots(view) == [16], timeout=20), dots(view)
    assert bars(view) == [16]
    probe.until(
        "(document.querySelector('.rv-state') || {}).textContent", lambda t: t == "✓ Reviewed"
    )
    probe.value("document.querySelector('[data-a=hunk-action]').click()")  # unmark it again
    assert pump(lambda: dots(view) == [1, 16], timeout=20), dots(view)
    assert bars(view) == [1, 16]


def test_mark_file_clears_every_dot_and_clear_file_restores_them(u3k: Any, repo: Path) -> None:
    view, _tab, _probe = open_both(u3k, repo)
    u3k.run_command("review.mark_file")
    assert pump(lambda: dots(view) == [] and bars(view) == [], timeout=20)
    u3k.run_command("review.clear_file")
    assert pump(lambda: dots(view) == [1, 16], timeout=20)


def test_unsaved_edits_and_the_setting_remove_the_marks(u3k: Any, repo: Path) -> None:
    from untitled3000.core.settings import parse_settings_object

    write(repo / "a.txt", EDITED)
    view = open_doc(u3k, repo / "a.txt")
    assert pump(lambda: dots(view) == [1, 16], timeout=20)
    view.AppendText("more\n")  # unsaved: the lines come from the disk, so no marks
    assert pump(lambda: dots(view) == [] and bars(view) == [], timeout=20)
    view.Undo()
    u3k.run_command("file.save")
    assert pump(lambda: dots(view) == [1, 16], timeout=20)
    layer = parse_settings_object({"review": {"editor_marks": False}})
    u3k.app.settings.set_layer("user", layer)
    try:
        assert pump(lambda: dots(view) == [] and bars(view) == [], timeout=20)
    finally:
        u3k.app.settings.set_layer("user", parse_settings_object({}))
    assert pump(lambda: dots(view) == [1, 16], timeout=20)
