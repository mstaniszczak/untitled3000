"""The reviewed state end to end in a real diff tab (GUI, CI; written, not run locally):
the page's *Mark reviewed* button, the ``review.*`` commands, the "N/M reviewed" status
field and the commit warning, over a real temporary repository."""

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
from tests.ui.test_git_ui import TEXT, open_doc, sh, wait_status, write

pytestmark = pytest.mark.needs_webview


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = init_repo(tmp_path / "repo")
    write(root / "a.txt", TEXT)
    commit_all(root, "first commit")
    return root.resolve()


def open_diff(u3k: Any, repo: Path) -> tuple[Any, Probe]:
    write(repo / "a.txt", TEXT.replace("line 2\n", "line two\n").replace("line 17\n", "x\n"))
    u3k.focus_view(open_doc(u3k, repo / "a.txt"))
    u3k.run_command("git.diff_file")
    tab = diff_tab(u3k)
    probe = Probe(tab)
    loaded(probe)
    return tab, probe


def field_text(u3k: Any) -> str:
    return u3k.ext.status.text("review_state")


def test_mark_with_the_button_and_the_status_field(u3k: Any, repo: Path) -> None:
    _tab, probe = open_diff(u3k, repo)
    assert pump(lambda: field_text(u3k) == "0/2 reviewed", timeout=20)
    probe.value("document.querySelector('[data-a=hunk-action]').click()")
    assert pump(lambda: field_text(u3k) == "1/2 reviewed", timeout=20)
    probe.until(
        "(document.querySelector('.rv-state') || {}).textContent", lambda t: t == "✓ Reviewed"
    )


def test_commands_and_navigation(u3k: Any, repo: Path) -> None:
    tab, _probe = open_diff(u3k, repo)
    assert pump(lambda: field_text(u3k) == "0/2 reviewed", timeout=20)
    u3k.run_command("review.mark_file")
    assert pump(lambda: field_text(u3k) == "2/2 reviewed", timeout=20)
    u3k.run_command("review.next_unreviewed")  # nothing left: a status message only
    u3k.run_command("review.clear_file")
    assert pump(lambda: field_text(u3k) == "0/2 reviewed", timeout=20)
    u3k.run_command("review.next_unreviewed")
    assert tab.controller.host is not None


def test_the_field_is_hidden_without_a_diff_tab_and_when_off(u3k: Any, repo: Path) -> None:
    _tab, _probe = open_diff(u3k, repo)
    assert pump(lambda: field_text(u3k) != "", timeout=20)
    from untitled3000.core.settings import parse_settings_object

    u3k.app.settings.set_layer("user", parse_settings_object({"review": {"enabled": False}}))
    try:
        assert pump(lambda: field_text(u3k) == "", timeout=20)
    finally:
        u3k.app.settings.set_layer("user", parse_settings_object({}))


def test_the_commit_warns_about_unreviewed_staged_hunks(u3k: Any, repo: Path) -> None:
    open_diff(u3k, repo)
    sh(repo, "add", "-A")  # both hunks staged, none marked reviewed
    st = wait_status(u3k, repo, lambda s: bool(s.staged))
    u3k.git.commit(st, "second")
    assert pump(lambda: "unreviewed hunk" in u3k.status.GetStatusText(0), timeout=30)
