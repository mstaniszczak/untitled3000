"""``Window.open_file`` returns a ``Pending[View]`` (Plugin API 1.11.0): it settles with the
tab, or fails with the reason the file did not open. Real tabs, a real read, a plugin's runtime
(the built-in ``line_tools`` plugin's ``ctx``)."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

from tests.ui.conftest import pump
from untitled3000 import api
from untitled3000.api import _deprecation as dep

pytestmark = pytest.mark.gui


@pytest.fixture
def window(u3k: Any) -> Any:
    host = u3k.app.plugins
    host.start(defer=False)
    assert host.activate("line_tools")
    yield host.records["line_tools"].runtime.window
    host.shutdown()
    for mod in [m for m in sys.modules if m.startswith("u3k_plugins")]:
        del sys.modules[mod]


class Outcome:
    def __init__(self, pending: Any) -> None:
        self.views: list[Any] = []
        self.errors: list[BaseException] = []
        pending.then(self.views.append, self.errors.append)

    @property
    def settled(self) -> bool:
        return bool(self.views or self.errors)


def test_open_file_settles_with_the_view(u3k: Any, window: Any, tmp_path: Path) -> None:
    f = tmp_path / "a.txt"
    f.write_bytes(b"one\ntwo\nthree\n")
    pending = window.open_file(f, line=2)
    assert isinstance(pending, api.Pending)
    out = Outcome(pending)
    assert pump(lambda: out.settled)
    assert not out.errors
    assert out.views[0].path == f
    assert out.views[0].selections()[0].b == 8  # the caret went to line 2 first
    # already open: the same view, delivered later (never inside then)
    again = Outcome(window.open_file(f))
    assert not again.settled
    assert pump(lambda: again.settled) and again.views[0] == out.views[0]


def test_a_missing_file_fails_and_the_status_bar_still_says_so(
    u3k: Any, window: Any, tmp_path: Path
) -> None:
    out = Outcome(window.open_file(tmp_path / "nope.txt"))
    assert pump(lambda: out.settled)
    assert isinstance(out.errors[0], FileNotFoundError) and not out.views
    assert "File not found" in u3k.status.GetStatusText(0)


def test_a_binary_file_fails_with_value_error(window: Any, tmp_path: Path) -> None:
    f = tmp_path / "blob.bin"
    f.write_bytes(bytes(range(256)) * 8)
    out = Outcome(window.open_file(f))
    assert pump(lambda: out.settled)
    assert isinstance(out.errors[0], ValueError) and not out.views


def test_a_folder_opens_as_the_project_and_fails_with_is_a_directory(
    u3k: Any, window: Any, tmp_path: Path
) -> None:
    folder = tmp_path / "proj"
    folder.mkdir()
    out = Outcome(window.open_file(folder))
    assert pump(lambda: out.settled)
    assert isinstance(out.errors[0], IsADirectoryError) and not out.views
    assert pump(lambda: u3k.project_root == folder)


def test_a_closed_window_fails_with_runtime_error(window: Any, tmp_path: Path) -> None:
    window._frame = None  # what a destroyed window looks like
    out = Outcome(window.open_file(tmp_path / "a.txt"))
    assert pump(lambda: out.settled)
    assert isinstance(out.errors[0], RuntimeError)


def test_two_requests_for_one_read_both_settle(window: Any, tmp_path: Path) -> None:
    f = tmp_path / "a.txt"
    f.write_text("x", encoding="utf-8")
    first, second = Outcome(window.open_file(f)), Outcome(window.open_file(f))  # one read
    assert pump(lambda: first.settled and second.settled)
    assert first.views[0] == second.views[0] and not first.errors and not second.errors


def test_two_requests_for_one_failing_read_both_fail(window: Any, tmp_path: Path) -> None:
    f = tmp_path / "nope.txt"
    first, second = Outcome(window.open_file(f)), Outcome(window.open_file(f))
    assert pump(lambda: first.settled and second.settled)
    assert isinstance(first.errors[0], FileNotFoundError)
    assert isinstance(second.errors[0], FileNotFoundError)


def test_then_keyword_keeps_working_and_reports(window: Any, tmp_path: Path) -> None:
    f = tmp_path / "a.txt"
    f.write_text("x", encoding="utf-8")
    hits: list[dep.Hit] = []
    dep.set_sink(hits.append)
    try:
        got: list[Any] = []
        window.open_file(f, then=got.append)
        assert pump(lambda: bool(got))
    finally:
        dep.set_sink(None)
    assert [h.dep.id for h in hits] == ["window.open_file.then"]
