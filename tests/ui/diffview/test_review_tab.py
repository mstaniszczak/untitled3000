"""A pull request's file in the diff view, in a real window (GUI, CI) with the **fake**
``gh`` (never a real host): the review pane's *diff* link opens a ``DiffTab`` with the
review threads, a comment posted from the page, *Diff as Text* (the text tab with its
comments), the Viewed and Comment commands, and the text tab when the diff view is off."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from tests.fake_forge import review_comment_node, thread_node, viewed_files
from tests.ui.conftest import pump
from tests.ui.diffview.test_diff_tab import Probe, diff_tab, loaded
from tests.ui.test_forge_ui import (
    GH,
    TIMEOUT,
    _git_isolation,
    default_threads,
    gh_threads,
    github,
    wait_calls,
)
from tests.ui.test_forge_ui import loaded as forge_loaded

pytestmark = pytest.mark.needs_webview
_ = _git_isolation  # autouse: the user's git config stays out


def open_pr_diff(frame: Any, path: str = "src/app.py") -> Any:
    if not frame.panes.is_shown("review"):
        frame.run_command("forge.toggle_pane")
    pane = frame.review_pane
    assert pump(
        lambda: (
            pane.built
            and pane.selected is not None
            and not pane.loading_details
            and pane.files is not None
        ),
        timeout=TIMEOUT,
    )
    fi = next(i for i, f in enumerate(pane.files or []) if f.path == path)
    pane.click_link(f"u3k:{pane.nonce}:file:{fi}:diff")
    return diff_tab(frame)


def test_pane_diff_opens_the_review_diff(u3k: Any, tmp_path: Path) -> None:
    r, fake = github(tmp_path)
    fake.graphql("ForgeViewedFiles", viewed_files({"src/app.py": "UNVIEWED"}))
    here = thread_node(
        "T-here",
        line=3,
        comments=(review_comment_node(1010, diff_hunk="@@ -1,3 +1,3 @@\n line 2\n+line three"),),
    )
    gh_threads(fake, here, *default_threads(r))  # the others' diff_hunk is not this diff's
    forge_loaded(u3k, r, gh=fake, diff_view=True)
    tab = open_pr_diff(u3k)
    nb = u3k.notebook
    assert nb.GetPageText(nb.GetPageIndex(tab)) == "DIFF: app.py (#7)"
    assert tab.review is not None
    init = tab.controller.last_init
    assert [t["id"] for t in init["threads"]] == ["T-here"]
    assert {t["id"] for t in init["orphans"]} >= {"T-line3", "T-range"}
    assert init["caps"]["comment"] and init["review"]["pending"] is False
    probe = Probe(tab)
    stats = loaded(probe)
    assert stats["threads"] >= 1
    # a comment from the page: the GitHub REST call with the head commit
    doc = tab.controller.doc
    row = next(i for i, x in enumerate(doc.rows) if x.kind == "+" and x.text == "line three")
    fake.rest("POST", f"{GH}/pulls/7/comments", {"id": 77, "body": "Nice"})
    probe.post(
        {
            "op": "comment",
            "req": 5,
            "startRow": row,
            "endRow": row,
            "body": "Nice",
            "mode": "single",
        }
    )
    (call,) = wait_calls(fake, f"POST {GH}/pulls/7/comments")
    assert call["body"]["line"] == 3 and call["body"]["commit_id"] == r.head
    # the Comment command opens the page's composer at the cursor line (put there first:
    # without a cursor or a selection the page only says what to do)
    tab.controller.reveal("new", 3)
    probe.until("diffview.stats().cursorRow", lambda r: r == row)
    u3k.run_command("diff.comment_selection")
    probe.until("diffview.stats().composers.length", lambda n: n >= 1)
    # Viewed through the command: GitHub's mutation
    fake.graphql("ForgeMarkFileViewed", {"markFileAsViewed": {"pullRequest": {"id": "x"}}})
    u3k.run_command("diff.toggle_viewed")
    (mark,) = wait_calls(fake, "graphql ForgeMarkFileViewed")
    assert mark["vars"]["path"] == "src/app.py"
    # Diff as Text: today's text tab with its comments (PatchTab)
    before = len(u3k.views())
    u3k.run_command("diff.as_text")
    assert pump(lambda: len(u3k.views()) == before + 1, timeout=TIMEOUT)
    view = u3k.views()[-1]
    assert view.GetText().startswith("diff --git a/src/app.py b/src/app.py")
    assert u3k.forge.patch_tab(view) is not None


def test_pane_diff_without_the_diff_view_opens_text(u3k: Any, tmp_path: Path) -> None:
    r, fake = github(tmp_path)
    forge_loaded(u3k, r, gh=fake)  # diff.web_view off
    pane_shown = u3k.panes.is_shown("review")
    if not pane_shown:
        u3k.run_command("forge.toggle_pane")
    pane = u3k.review_pane
    assert pump(
        lambda: pane.built and pane.selected is not None and pane.files is not None,
        timeout=TIMEOUT,
    )
    before = len(u3k.views())
    fi = next(i for i, f in enumerate(pane.files or []) if f.path == "src/app.py")
    pane.click_link(f"u3k:{pane.nonce}:file:{fi}:diff")
    assert pump(lambda: len(u3k.views()) == before + 1, timeout=TIMEOUT)
    from untitled3000.ui import diffview

    assert diffview.tabs(u3k) == []
