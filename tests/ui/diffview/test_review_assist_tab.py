"""The review assist's channel in a real diff tab (GUI, CI): the test-only
:class:`~tests.fake_review.FakeProvider` annotates a working-tree diff — a badge, the
reviewed state with *Mark reviewed*, an agent note, a collapsed hunk with hostile text —
and the user clicks *Show lines*, *Collapse* and *Mark reviewed*; ``review.enabled`` off
takes everything away. Real temporary repository (the helpers of ``test_diff_tab.py``)."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from tests.fake_review import HOSTILE, FakeProvider
from tests.services.git.git_helpers import commit_all, init_repo
from tests.ui.conftest import pump
from tests.ui.diffview.test_diff_tab import (  # noqa: F401 (_git_isolation: an autouse fixture)
    Probe,
    _git_isolation,
    diff_tab,
    loaded,
)
from tests.ui.test_git_ui import TEXT, open_doc, write
from untitled3000.core.review.annotations import DiffFacts, HunkAnnotation, LineMark

pytestmark = pytest.mark.needs_webview


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = init_repo(tmp_path / "repo")
    write(root / "a.txt", TEXT)
    commit_all(root, "first commit")
    return root.resolve()


@pytest.fixture
def provider(u3k: Any) -> Iterator[FakeProvider]:
    p = FakeProvider()
    # before the built-in providers (the reviewed state is order 10): its reviewed state and
    # its actions come first on each hunk
    handle = u3k.app.review_providers.register(p, order=5)
    yield p
    handle.dispose()


def stats_until(probe: Probe, check: Any) -> dict[str, Any]:
    return probe.until("diffview.stats()", check)


def test_annotations_on_the_hunks_and_their_buttons(
    u3k: Any, repo: Path, provider: FakeProvider
) -> None:
    write(repo / "a.txt", TEXT.replace("line 2\n", "line two\n").replace("line 17\n", "x\n"))
    u3k.focus_view(open_doc(u3k, repo / "a.txt"))
    u3k.run_command("git.diff_file")
    tab = diff_tab(u3k)
    probe = Probe(tab)
    loaded(probe)
    s = stats_until(probe, lambda s: s["annotated"] == 2)
    assert s["hidden"] > 0 and s["notes"] == 2  # hunk 1 folded; one note per hunk
    # hostile text is text: no element made of it, shown literally
    assert probe.value("document.querySelectorAll('#vbox img, #vbox script').length") == 0
    notes = probe.value(
        "Array.from(document.querySelectorAll('.rv-note .rv-text')).map(e => e.textContent)"
    )
    assert notes == ["Check the loop bound.\nIt was 10.", HOSTILE.replace("\u202e", "")]
    assert probe.value("document.querySelector('.rv-sum').textContent").startswith("cosmetic: ")
    assert probe.value("document.querySelector('.rv-state').textContent") == "Not reviewed"
    # Show lines / Collapse
    probe.value("document.querySelector('[data-a=hunk-toggle]').click()")
    stats_until(probe, lambda s: s["hidden"] == 0)
    probe.value("document.querySelector('[data-a=hunk-toggle]').click()")
    stats_until(probe, lambda s: s["hidden"] > 0)
    # Mark reviewed: to the provider, then annotated again
    probe.value("document.querySelector('[data-a=hunk-action][data-p=fake]').click()")
    assert pump(lambda: provider.actions == [("mark", 0, "k0")], timeout=15)
    probe.until(
        "(document.querySelector('.rv-state') || {}).textContent",
        lambda t: t == "✓ Reviewed",
    )
    # the setting off: plain hunks
    from untitled3000.core.settings import parse_settings_object

    u3k.app.settings.set_layer("user", parse_settings_object({"review": {"enabled": False}}))
    try:
        stats_until(probe, lambda s: s["annotated"] == 0 and s["hidden"] == 0)
    finally:
        u3k.app.settings.set_layer("user", parse_settings_object({}))


def test_closing_the_tab_cancels_a_slow_provider(u3k: Any, repo: Path) -> None:
    import threading

    gate = threading.Event()
    slow = FakeProvider("slow", gate=gate)
    handle = u3k.app.review_providers.register(slow)
    try:
        write(repo / "a.txt", TEXT.replace("line 2\n", "line two\n"))
        u3k.focus_view(open_doc(u3k, repo / "a.txt"))
        u3k.run_command("git.diff_file")
        diff_tab(u3k)  # the init went without the slow provider's answer
        assert pump(lambda: bool(slow.calls), timeout=15)
        u3k.run_command("file.close")
        assert pump(lambda: slow.cancelled == 1, timeout=15)
    finally:
        gate.set()
        handle.dispose()


def test_line_marks_of_two_providers_and_a_later_answer(
    u3k: Any, repo: Path, provider: FakeProvider
) -> None:
    """Marks of two providers on one line, a later answer that changes only marks, and
    *Ignore whitespace* (a new document: the marks of its own hunks)."""
    kind = "uncovered"

    def covered(facts: DiffFacts) -> list[HunkAnnotation]:
        return [
            HunkAnnotation(h.index, marks=tuple(LineMark("new", n, n, kind) for n in h.added_at))
            for h in facts.hunks
        ]

    def problems(facts: DiffFacts) -> list[HunkAnnotation]:
        return [
            HunkAnnotation(
                h.index, marks=(LineMark("new", h.added_at[0], 99, "diag-error", "boom"),)
            )
            for h in facts.hunks[:1]
        ]

    provider.make = covered
    other = u3k.app.review_providers.register(FakeProvider("problems", problems), order=6)
    try:
        write(
            repo / "a.txt",
            TEXT.replace("line 2\n", "line two\n").replace("line 17\n", "  line 17\n"),
        )
        u3k.focus_view(open_doc(u3k, repo / "a.txt"))
        u3k.run_command("git.diff_file")
        tab = diff_tab(u3k)
        probe = Probe(tab)
        loaded(probe)
        bars = "document.querySelectorAll('.lm-bar.k-%s').length"
        probe.until(bars % "uncovered", lambda n: n == 2)
        line = "document.querySelector('.ln.add .lm-bar').closest('.ln').querySelector('%s').title"
        assert probe.value(line % ".lm-sign") == "boom\nNot covered by tests"
        # only the marks change
        kind = "uncovered-stale"
        u3k.app.review_providers.changed("fake")
        probe.until(bars % "uncovered-stale", lambda n: n == 2)
        assert probe.value(bars % "uncovered") == 0
        # without the change of line 17, which is only whitespace
        u3k.run_command("diff.toggle_ignore_whitespace")
        probe.until(bars % "uncovered-stale", lambda n: n == 1)
        assert probe.value(line % ".lm-sign").startswith("boom\n")
    finally:
        other.dispose()
