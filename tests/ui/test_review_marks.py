"""The editor's unreviewed-hunk marks, control side (``ui/git/review_marks.py``) with fake
views and a fake repository (no window): when a job runs, what is dropped as stale, the
settings, nothing computed for files that cannot have marks."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from untitled3000.core.diffdoc import from_hunks
from untitled3000.core.gitdiff import parse_diff
from untitled3000.core.review.annotations import facts_of
from untitled3000.core.settings import Settings, parse_settings_object
from untitled3000.services.review.providers import ProviderRegistry
from untitled3000.services.review.reviewed import ReviewedProvider, set_hunks
from untitled3000.services.review.state_store import ReviewService, ReviewStore
from untitled3000.ui.git import review_marks as rm

OLD = "".join(f"line {i}\n" for i in range(1, 31))
NEW = OLD.replace("line 3\n", "line three\n").replace("line 25\n", "line 25 x\n")
PATCH = (
    b"diff --git a/src/a.py b/src/a.py\n--- a/src/a.py\n+++ b/src/a.py\n"
    b"@@ -1,6 +1,6 @@\n line 1\n line 2\n-line 3\n+line three\n line 4\n line 5\n line 6\n"
    b"@@ -22,7 +22,7 @@\n line 22\n line 23\n line 24\n-line 25\n+line 25 x\n line 26\n"
    b" line 27\n line 28\n"
)


class FakeRepo:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.calls: list[tuple[str, str | None]] = []

    async def diff(self, rel: str, *, rev: str | None = None) -> list[Any]:
        self.calls.append((rel, rev))
        return parse_diff(PATCH)

    def abspath(self, rel: str) -> Path:
        return self.root.joinpath(*rel.split("/"))


class FakeView:
    def __init__(self) -> None:
        self.dirty = False
        self.change_counter = 1
        self.large = False
        self.git_doc: Any = None
        self.width = 0  # the plugin margin column

    def GetMarginWidth(self, _margin: int) -> int:
        return self.width

    def SetMarginWidth(self, _margin: int, width: int) -> None:
        self.width = width

    def __bool__(self) -> bool:
        return True

    def is_large(self) -> bool:
        return self.large

    def GetLineCount(self) -> int:
        return 30


class FakeJob:
    def __init__(self) -> None:
        self.cancelled = False

    def cancel(self) -> None:
        self.cancelled = True


class Harness:
    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.root = tmp_path / "proj"
        self.settings = Settings()
        self.service = ReviewService(
            ReviewStore(tmp_path / "review", clock=lambda: 1e9),  # type: ignore[arg-type]
            lambda: [self.root],
        )
        self.registry = ProviderRegistry()
        self.jobs: list[tuple[Any, Any, Any, FakeJob]] = []
        self.latest: list[Any] = []  # the keys post_latest was given
        self.shown: list[dict[int, Any]] = []
        self.cleared = 0
        self.indicator: list[list[int]] = []
        self.entry: Any = SimpleNamespace(kind="modified")
        self.repo = FakeRepo(self.root)
        self.state = SimpleNamespace(
            repo=self.repo,
            status=SimpleNamespace(branch=SimpleNamespace(oid="abc")),
        )
        self.bridge: Any = SimpleNamespace(
            app=SimpleNamespace(
                settings=self.settings,
                theme=SimpleNamespace(color=lambda _k, d=None: d),
                review_state=self.service,
                review_providers=self.registry,
                runtime=None,
                dispatcher=SimpleNamespace(post_latest=self._post_latest),
            ),
            closed=False,
            started=True,
            entry=lambda _st, _rel: self.entry,
            base_key=lambda _st, _rel: "k",
            frame=SimpleNamespace(views=lambda: [self.view]),
        )
        self.view: Any = FakeView()
        self.doc: Any = SimpleNamespace(
            state=self.state,
            rel="src/a.py",
            review_key=None,
            review_gen=0,
            review_shown=False,
            review_cache=None,
            review_job=None,
            review_held=0,
        )
        self.view.git_doc = self.doc
        monkeypatch.setattr(rm, "run_async", self._run_async)
        monkeypatch.setattr(
            rm.margins, "set_marks", lambda _v, _a, _o, marks: self.shown.append(dict(marks))
        )
        monkeypatch.setattr(rm.margins, "clear", lambda *_a, **_k: self._clear())
        monkeypatch.setattr(rm.margins, "state", lambda _v: None)
        monkeypatch.setattr(rm.review_decor, "show", lambda _v, lines: self.indicator.append(lines))
        monkeypatch.setattr(rm.review_decor, "clear", lambda _v: None)
        self.marks = rm.EditorReviewMarks(self.bridge)

    def _clear(self) -> None:
        self.cleared += 1
        self.view.width = 0  # margins.clear: no cell left, the column has no width

    def _post_latest(self, key: Any, fn: Any) -> None:
        self.latest.append(key)
        fn()  # the GUI thread would run it a moment later

    def _run_async(
        self, _rt: Any, _disp: Any, coro: Any, *, on_done: Any, on_error: Any
    ) -> FakeJob:
        job = FakeJob()
        self.jobs.append((coro, on_done, on_error, job))
        return job

    def finish(self, index: int = -1) -> None:
        coro, on_done, on_error, _job = self.jobs[index]
        try:
            result = asyncio.run(coro)
        except Exception as e:
            on_error(e)
        else:
            on_done(result)

    def set(self, **review: object) -> None:
        self.settings.set_layer("user", parse_settings_object({"review": review}))


@pytest.fixture
def h(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    harness = Harness(tmp_path, monkeypatch)
    yield harness
    for coro, _done, _error, _job in harness.jobs:
        coro.close()  # a job the test never finished
    harness.marks.close()
    harness.service.shutdown()


def test_marks_the_first_line_of_each_unreviewed_hunk(h: Harness) -> None:
    h.marks.refresh(h.view, h.doc)
    assert len(h.jobs) == 1
    h.finish()
    assert h.repo.calls == [("src/a.py", "HEAD")]  # the working tree against HEAD
    assert sorted(h.shown[-1]) == [2, 24]  # 0-based lines of "line three" and "line 25 x"
    assert h.shown[-1][2].tooltip == rm.TIP and h.shown[-1][2].text == rm.DOT
    assert h.indicator[-1] == [2, 24]
    assert h.doc.review_shown


def test_a_mark_made_in_the_diff_tab_removes_the_dot_and_unmarking_brings_it_back(
    h: Harness,
) -> None:
    h.marks.refresh(h.view, h.doc)
    h.finish()
    fd = parse_diff(PATCH)[0]
    facts = facts_of(
        from_hunks(OLD, NEW, fd, encoding="utf-8"),
        path="src/a.py",
        kind="working",
        worktree=h.root / "src" / "a.py",
        old_text=OLD,
        new_text=NEW,
    )
    asyncio.run(ReviewedProvider(h.service).annotate(facts))  # the diff tab loads the state
    set_hunks(h.service, facts, [facts.hunks[0]], True)
    h.registry.changed("reviewed")  # what App.review_state posts after a change
    assert sorted(h.shown[-1]) == [24]
    set_hunks(h.service, facts, list(facts.hunks), True)
    h.registry.changed("reviewed")
    assert h.cleared == 1 and not h.doc.review_shown  # nothing left: the marks are gone
    set_hunks(h.service, facts, [facts.hunks[0]], False)
    h.registry.changed("reviewed")
    assert sorted(h.shown[-1]) == [2]
    # three mark changes: no new job, no new git diff, nothing hashed again
    assert len(h.jobs) == 1 and len(h.repo.calls) == 1


def test_a_result_for_an_older_version_is_dropped(h: Harness) -> None:
    h.marks.refresh(h.view, h.doc)
    h.view.change_counter += 1  # typed meanwhile
    h.finish()
    assert h.shown == []
    h.marks.refresh(h.view, h.doc)  # the version after the typing
    h.view.change_counter += 1
    h.marks.refresh(h.view, h.doc)
    assert [j[3].cancelled for j in h.jobs[-3:]] == [False, True, False]
    h.finish(-1)
    assert len(h.shown) == 1


def test_the_same_version_is_not_computed_again(h: Harness) -> None:
    h.marks.refresh(h.view, h.doc)
    h.finish()
    h.marks.refresh(h.view, h.doc)
    assert len(h.jobs) == 1
    h.view.change_counter += 1
    h.view.dirty = False
    h.marks.refresh(h.view, h.doc)
    assert len(h.jobs) == 2


def test_an_unsaved_tab_shows_nothing_and_runs_nothing(h: Harness) -> None:
    h.marks.refresh(h.view, h.doc)
    h.finish()
    assert h.doc.review_shown
    h.view.dirty = True
    h.marks.refresh(h.view, h.doc)
    assert not h.doc.review_shown and h.cleared == 1
    assert len(h.jobs) == 1


def test_a_file_that_cannot_have_marks_costs_nothing(h: Harness) -> None:
    for entry in (None, SimpleNamespace(kind="untracked"), SimpleNamespace(kind="ignored")):
        h.entry = entry
        h.marks.refresh(h.view, h.doc)
    h.view.large = True
    h.entry = SimpleNamespace(kind="modified")
    h.marks.refresh(h.view, h.doc)
    h.view.large = False
    h.state.status = None  # not loaded yet
    h.marks.refresh(h.view, h.doc)
    assert h.jobs == [] and h.repo.calls == []


def test_the_setting_turns_it_off_and_on(h: Harness) -> None:
    h.marks.refresh(h.view, h.doc)
    h.finish()
    assert h.doc.review_shown
    h.set(editor_marks=False)  # the settings listener
    assert not h.doc.review_shown and h.cleared == 1
    n = len(h.jobs)
    h.marks.refresh(h.view, h.doc)
    h.registry.changed("reviewed")
    assert len(h.jobs) == n  # off: nothing is computed
    h.set(editor_marks=True)  # the cached hunks of this version are shown again: no new diff
    assert len(h.jobs) == n and len(h.repo.calls) == 1
    assert h.doc.review_shown
    h.set(enabled=False, editor_marks=True)  # the review assist as a whole
    assert not h.doc.review_shown


def test_a_failing_job_leaves_no_marks(h: Harness) -> None:
    async def boom(rel: str, *, rev: str | None = None) -> list[Any]:
        raise RuntimeError("no HEAD yet")

    h.repo.diff = boom  # type: ignore[method-assign]
    h.marks.refresh(h.view, h.doc)
    h.finish()
    assert h.shown == [] and h.doc.review_key is None


def test_hide_forgets_the_version_so_it_is_shown_again_without_a_new_diff(h: Harness) -> None:
    h.marks.refresh(h.view, h.doc)
    h.finish()
    key = h.doc.review_key
    h.view.dirty = True
    h.marks.refresh(h.view, h.doc)
    assert h.doc.review_key is None  # also when nothing was shown any more
    h.marks.refresh(h.view, h.doc)
    assert h.doc.review_key is None
    h.view.dirty = False  # saved: the same version
    h.marks.refresh(h.view, h.doc)
    assert h.doc.review_key == key and h.doc.review_shown
    assert len(h.jobs) == 1 and len(h.repo.calls) == 1


def test_the_column_keeps_its_width_while_the_tab_has_unsaved_edits(h: Harness) -> None:
    h.marks.refresh(h.view, h.doc)
    h.finish()
    h.view.width = 14  # the column our dots needed
    h.view.dirty = True
    h.marks.refresh(h.view, h.doc)  # first keystroke: the dots go, the width stays
    assert h.view.width == 14 and not h.doc.review_shown
    h.marks.refresh(h.view, h.doc)
    assert h.view.width == 14
    h.view.change_counter += 1
    h.view.dirty = False  # saved with a change that leaves nothing to mark
    h.entry = None
    h.marks.refresh(h.view, h.doc)
    assert h.view.width == 0 and h.doc.review_held == 0


def test_bursts_are_coalesced_per_document_and_a_job_is_cancelled_by_the_next(
    h: Harness,
) -> None:
    h.marks.refresh(h.view, h.doc)
    assert h.latest == [("review-marks", id(h.doc))]  # post_latest: one slot per document
    h.view.change_counter += 1
    h.marks.refresh(h.view, h.doc)
    assert h.jobs[0][3].cancelled and not h.jobs[1][3].cancelled
    h.marks.refresh(h.view, h.doc, force=True)  # same version, job running: nothing new
    assert len(h.jobs) == 2


def test_at_most_four_git_diffs_run_at_once(h: Harness) -> None:
    running = peak = 0

    async def slow_diff(rel: str, *, rev: str | None = None) -> list[Any]:
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.02)
        running -= 1
        return parse_diff(PATCH)

    h.repo.diff = slow_diff  # type: ignore[method-assign]
    docs = []
    for i in range(12):
        doc: Any = SimpleNamespace(**{**vars(h.doc), "rel": f"src/f{i}.py"})
        docs.append(doc)
        view: Any = FakeView()
        view.git_doc = doc
        h.marks.refresh(view, doc)

    async def run_all() -> None:
        await asyncio.gather(*(j[0] for j in h.jobs))

    asyncio.run(run_all())
    assert len(h.jobs) == 12
    assert 1 < peak <= rm.MAX_JOBS
