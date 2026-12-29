"""Save participants in the real editor (API 1.1.0): the fixture plugin ``save_fmt``
(tests/plugin_fixtures/save_fmt) installed from a local bare git repository registers an
isort-like participant (sync, order 10) and a black-like one (a coroutine, order 20).

What a save does with them: the result applied as a minimal edit in one undo step (carets,
selections kept), a failing / slow participant skipped with the file still saved, the text
changed meanwhile → saved as it is, closing a tab waits at most the close budget. The
runner's logic without windows: test_save_run.py."""

from __future__ import annotations

import sys
import time
from pathlib import Path
from typing import Any

import pytest

from tests.plugin_helpers import GIT, PluginRepo, isolated_git_env
from tests.ui.conftest import Answers, pump
from untitled3000.core.settings import parse_settings_object

MODULE = "u3k_plugins.save_fmt.main"
SOURCE = "import os\nimport abc\nx=1\nvalue = 2\n"
FORMATTED = "import abc\nimport os\nx = 1\nvalue = 2\n"


@pytest.fixture
def fmt(u3k: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """The installed + active ``save_fmt`` plugin's module (CONFIG, CALLS, CANCELLED)."""
    if GIT is None:
        pytest.skip("git not found")
    for k, v in isolated_git_env(tmp_path / "gitcfg").items():
        monkeypatch.setenv(k, v)
    host = u3k.app.plugins
    host.start(defer=False)
    repo = PluginRepo(tmp_path / "remote", "save_fmt")
    repo.publish("1.0.0")
    mgr = host.manager
    assert mgr.install(repo.url)
    assert pump(lambda: not mgr.busy, timeout=30)
    assert host.records["save_fmt"].state == "active"  # on_startup
    module = sys.modules[MODULE]
    yield module
    host.shutdown()
    for mod in [m for m in sys.modules if m.startswith("u3k_plugins")]:
        del sys.modules[mod]


def settings(u3k: Any, **plugins: Any) -> None:
    u3k.app.settings.set_layer("user", parse_settings_object({"plugins": plugins}))


def open_file(frame: Any, path: Path, text: str) -> Any:
    path.write_bytes(text.encode("utf-8"))
    frame.open_file(path)
    assert pump(lambda: frame.find_view(path.resolve()) is not None)
    return frame.find_view(path.resolve())


def edit(view: Any, text: str) -> None:
    """Make the buffer ``text`` as a user edit (dirty, undoable)."""
    view.SetTargetRange(0, view.GetLength())
    view.ReplaceTarget(text)
    view.EmptyUndoBuffer()


def saved(view: Any, path: Path, expected: str, timeout: float = 5.0) -> bool:
    return pump(lambda: not view.dirty and path.read_bytes() == expected.encode("utf-8"), timeout)


def status(frame: Any) -> str:
    return frame.status.GetStatusText(0)


def caret_line_col(view: Any) -> tuple[int, int]:
    pos = view.GetCurrentPos()
    line = view.LineFromPosition(pos)
    return line, pos - view.PositionFromLine(line)


# -- the plain path ---------------------------------------------------------------------
def test_participants_format_on_save_in_one_undo_step(u3k: Any, fmt: Any, tmp_path: Path) -> None:
    p = tmp_path / "a.py"
    view = open_file(u3k, p, "")
    view.SetText(SOURCE)  # dirty, as typed
    value = view.PositionFromLine(3)
    view.set_selections([(value + 6, value + 6), (value, value + 5)], 0)  # caret + "value"
    first_visible = view.GetFirstVisibleLine()
    assert u3k.save_view(view)
    assert saved(view, p, FORMATTED)
    assert view.GetText() == FORMATTED
    # the edit touched lines 0-2 only: the caret and the selection on line 3 stay
    assert caret_line_col(view) == (3, 6)
    assert [view.GetTextRange(a, c) for a, c in view.selections()] == ["", "value"]
    assert view.GetFirstVisibleLine() == first_visible
    # sequential, ascending order, each gets the previous one's text
    assert [(n, r) for n, r, _ in fmt.CALLS] == [("sort_imports", "manual"), ("spacing", "manual")]
    assert fmt.CALLS[1][2] == "import abc\nimport os\nx=1\nvalue = 2\n"
    assert "Saved a.py" in status(u3k)
    # one undo step undoes the formatting (and only it)
    view.Undo()
    assert view.GetText() == SOURCE and view.dirty


def test_other_syntax_and_unchanged_text_save_as_before(u3k: Any, fmt: Any, tmp_path: Path) -> None:
    txt = tmp_path / "notes.txt"
    view = open_file(u3k, txt, "")
    view.SetText("x=1\n")
    assert u3k.save_view(view)
    assert saved(view, txt, "x=1\n")
    assert fmt.CALLS == []  # syntaxes=["python"]
    py = tmp_path / "ok.py"
    view = open_file(u3k, py, "")
    view.SetText(FORMATTED)
    assert u3k.save_view(view)
    assert saved(view, py, FORMATTED)
    view.Undo()  # nothing was added to the undo history by the save
    assert view.GetText() == ""


def test_formatter_line_endings_follow_the_file(u3k: Any, fmt: Any, tmp_path: Path) -> None:
    fmt.CONFIG["crlf"] = True  # black in text mode on Windows
    p = tmp_path / "b.py"
    view = open_file(u3k, p, "a = 1\n")
    view.GotoPos(view.GetLength())
    view.AddText("b=2\n")
    assert u3k.save_view(view)
    assert saved(view, p, "a = 1\nb = 2\n")


def test_set_text_command_is_minimal_and_one_undo_step(u3k: Any, fmt: Any, tmp_path: Path) -> None:
    p = tmp_path / "c.py"
    view = open_file(u3k, p, SOURCE)
    value = view.PositionFromLine(3)
    view.set_selections([(value + 3, value + 3)])
    assert u3k.run_command("save_fmt.format_file")
    assert view.GetText() == FORMATTED
    assert caret_line_col(view) == (3, 3)
    view.Undo()
    assert view.GetText() == SOURCE


def test_first_save_of_an_untitled_buffer_as_py(
    u3k: Any, fmt: Any, tmp_path: Path, answers: Answers
) -> None:
    target = tmp_path / "new.py"
    answers.save_paths.append(target)
    view = u3k.new_file()
    view.SetText(SOURCE)
    assert u3k.save_view(view)
    assert saved(view, target, FORMATTED)
    assert view.buffer.syntax == "python"


# -- failures ---------------------------------------------------------------------------
def test_failing_participant_is_skipped_and_the_file_saved(
    u3k: Any, fmt: Any, tmp_path: Path
) -> None:
    fmt.CONFIG["fail"] = True
    p = tmp_path / "d.py"
    view = open_file(u3k, p, "")
    view.SetText(SOURCE)
    assert u3k.save_view(view)
    sorted_only = "import abc\nimport os\nx=1\nvalue = 2\n"
    assert saved(view, p, sorted_only)
    assert "save_fmt skipped: spacing: cannot parse" in status(u3k)
    log = [e.message for e in u3k.app.plugins.log.for_plugin("save_fmt")]
    assert any("save participant skipped" in m and "a long detail" in m for m in log)


def test_slow_participant_times_out(u3k: Any, fmt: Any, tmp_path: Path) -> None:
    fmt.CONFIG["delay"] = 30
    settings(u3k, save_participant_timeout_ms=300)
    p = tmp_path / "e.py"
    view = open_file(u3k, p, "")
    view.SetText(SOURCE)
    start = time.monotonic()
    assert u3k.save_view(view)
    assert view.dirty and u3k._save_runs  # the GUI did not wait
    assert saved(view, p, "import abc\nimport os\nx=1\nvalue = 2\n")
    assert time.monotonic() - start < 3
    assert "timed out after 0.3 s" in status(u3k)
    assert pump(lambda: fmt.CANCELLED == ["spacing"])


def test_text_changed_meanwhile_is_saved_as_it_is(u3k: Any, fmt: Any, tmp_path: Path) -> None:
    fmt.CONFIG["delay"] = 0.5
    p = tmp_path / "f.py"
    view = open_file(u3k, p, "")
    view.SetText(SOURCE)
    assert u3k.save_view(view)
    view.GotoPos(view.GetLength())
    view.AddText("z=3\n")  # the user types while the formatter runs
    expected = SOURCE + "z=3\n"  # nothing of the participants' work is applied

    # the file is written before the tab is marked saved: wait for both (macOS runner);
    # on Windows a read during the atomic replace fails with a sharing violation: not yet
    def written() -> bool:
        try:
            return p.read_bytes() == expected.encode()
        except PermissionError:
            return False

    assert pump(lambda: not u3k._save_runs and written() and not view.dirty, 5)
    assert view.GetText() == expected
    assert "the text changed while the save participants ran" in status(u3k)


def test_second_save_while_formatting_is_not_doubled(u3k: Any, fmt: Any, tmp_path: Path) -> None:
    fmt.CONFIG["delay"] = 0.3
    p = tmp_path / "g.py"
    view = open_file(u3k, p, "")
    view.SetText(SOURCE)
    assert u3k.save_view(view)
    assert u3k.save_view(view)
    assert "Still saving g.py" in status(u3k)
    assert saved(view, p, FORMATTED)
    assert [n for n, _, _ in fmt.CALLS] == ["sort_imports", "spacing"]


# -- closing ----------------------------------------------------------------------------
def test_close_waits_at_most_the_close_budget(
    u3k: Any, fmt: Any, tmp_path: Path, answers: Answers
) -> None:
    fmt.CONFIG["delay"] = 30
    settings(u3k, save_close_budget_ms=400)
    answers.save = "save"
    p = tmp_path / "h.py"
    view = open_file(u3k, p, "")
    view.SetText(SOURCE)
    start = time.monotonic()
    assert u3k.close_view(view)  # Save → the participants, then the tab closes
    elapsed = time.monotonic() - start
    assert elapsed < 3, elapsed
    assert u3k.find_view(p.resolve()) is None
    assert p.read_bytes() == b"import abc\nimport os\nx=1\nvalue = 2\n"  # sort only
    assert [(n, r) for n, r, _ in fmt.CALLS] == [("sort_imports", "close"), ("spacing", "close")]
    assert pump(lambda: fmt.CANCELLED == ["spacing"])


def test_close_with_quick_participants_formats(
    u3k: Any, fmt: Any, tmp_path: Path, answers: Answers
) -> None:
    fmt.CONFIG["delay"] = 0.05
    answers.save = "save"
    p = tmp_path / "i.py"
    view = open_file(u3k, p, "")
    view.SetText(SOURCE)
    assert u3k.close_view(view)
    assert p.read_bytes() == FORMATTED.encode()


def test_close_cancels_an_async_save_in_progress(
    u3k: Any, fmt: Any, tmp_path: Path, answers: Answers
) -> None:
    fmt.CONFIG["delay"] = 30
    settings(u3k, save_close_budget_ms=300)
    answers.save = "save"
    p = tmp_path / "j.py"
    view = open_file(u3k, p, "")
    view.SetText(SOURCE)
    assert u3k.save_view(view)  # Ctrl+S: formatting in the background …
    assert u3k._save_runs
    assert u3k.close_view(view)  # … then the tab is closed: Save waits, then closes
    assert not u3k._save_runs
    assert p.read_bytes() == b"import abc\nimport os\nx=1\nvalue = 2\n"
