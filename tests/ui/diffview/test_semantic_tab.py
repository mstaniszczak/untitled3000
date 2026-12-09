"""The semantic diff in a real diff tab (GUI, CI): a working-tree diff of a Python file with
one real change and one formatting-only hunk after it (the page never folds the hunk under
the cursor, which starts on the first) — the cosmetic hunk arrives folded with its label,
*Show lines* unfolds it, the real change stays plain; ``review.collapse_cosmetic``
off keeps the label without the fold. Real temporary repository (the helpers of
``test_diff_tab.py``); the built-in provider (``ui/review_assist.py``)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from tests.services.git.git_helpers import commit_all, init_repo
from tests.ui.diffview.test_diff_tab import (  # noqa: F401 (_git_isolation: an autouse fixture)
    Probe,
    _git_isolation,
    diff_tab,
    loaded,
)
from tests.ui.test_git_ui import open_doc, write

pytestmark = pytest.mark.needs_webview

CODE = "def f(a):\n" + "".join(f"    x{i} = a+{i}\n" for i in range(20)) + "    return a\n"
CHANGED = CODE.replace("x0 = a+0", "x0 = a-0").replace("x19 = a+19", "x19 = a + 19")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = init_repo(tmp_path / "repo")
    write(root / "app.py", CODE)
    commit_all(root, "first commit")
    return root.resolve()


def open_diff(u3k: Any, repo: Path) -> Probe:
    write(repo / "app.py", CHANGED)
    u3k.focus_view(open_doc(u3k, repo / "app.py"))
    u3k.run_command("git.diff_file")
    probe = Probe(diff_tab(u3k))
    loaded(probe)
    return probe


def test_cosmetic_hunk_folded_with_its_label(u3k: Any, repo: Path) -> None:
    probe = open_diff(u3k, repo)
    # both hunks carry the reviewed state (the built-in provider), the second one the label
    s = probe.until("diffview.stats()", lambda s: s["annotated"] == 2 and s["hidden"] > 0)
    assert s["hidden"] > 0
    labels = probe.value("Array.from(document.querySelectorAll('.rv-b')).map(e => e.textContent)")
    # the real change (first hunk) has its risk class (risk triage, docs/dev/review-assist.md);
    # the cosmetic hunk gets only the semantic label: the cosmetic class adds no badge
    assert labels == ["risk: logic", "cosmetic"]
    assert probe.value("document.querySelector('.rv-sum').textContent").startswith("cosmetic: ")
    # the real change is not folded: its new line is on the page
    assert probe.value("document.body.textContent.includes('a-0')")
    # Show lines: unfolded, the label stays
    probe.value("document.querySelector('[data-a=hunk-toggle]').click()")
    probe.until("diffview.stats()", lambda s: s["hidden"] == 0)
    assert probe.value("document.body.textContent.includes('a + 19')")
    assert probe.value("document.querySelectorAll('.rv-b.k-cosmetic').length") == 1


def test_label_without_the_fold_when_collapse_is_off(u3k: Any, repo: Path) -> None:
    from untitled3000.core.settings import parse_settings_object

    probe = open_diff(u3k, repo)  # opening the file reloads the user layer: set it after
    probe.until("diffview.stats()", lambda s: s["hidden"] > 0)
    u3k.app.settings.set_layer(
        "user", parse_settings_object({"review": {"collapse_cosmetic": False}})
    )
    try:
        # the setting change reruns the provider in the open tab: unfolded, still labelled
        probe.until("diffview.stats()", lambda s: s["hidden"] == 0)
        assert probe.value("document.querySelectorAll('.rv-b.k-cosmetic').length") == 1
    finally:
        u3k.app.settings.set_layer("user", parse_settings_object({}))
