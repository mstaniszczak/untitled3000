"""The reviewed state through the channel without a window: the real ``reviewed`` provider and
store behind a :class:`DiffController` with a fake page / host — the page's *Mark reviewed*
action, the ``review.*`` helpers (``ui/diffview/reviewed.py``), the counts for the status
field, the context keys, one state for two tabs of the same content."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests.ui.diffview.test_annotations_channel import NEW, OLD, Harness, TextSource, by_hunk
from untitled3000.core.async_bridge import AsyncRuntime
from untitled3000.services.review.reviewed import ReviewedProvider
from untitled3000.services.review.state_store import ReviewService, ReviewStore
from untitled3000.ui.diffview import reviewed


@pytest.fixture(scope="module")
def runtime() -> Iterator[AsyncRuntime]:
    rt = AsyncRuntime("reviewed-tests").start()
    yield rt
    rt.shutdown()


@pytest.fixture(autouse=True)
def _home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("U3K_HOME", str(tmp_path / "u3k-home"))


class FileSource(TextSource):
    """A working-tree source whose file is under the project root."""

    def __init__(self, root: Path, old: str = OLD, new: str = NEW, kind: str = "working") -> None:
        super().__init__(old, new)
        self.root = root
        self.kind = kind

    def worktree_path(self) -> Path | None:
        return self.root / self.path


class Rig:
    """One or more diff tabs of the same file over one :class:`ReviewService`."""

    def __init__(self, runtime: AsyncRuntime, tmp_path: Path, *, tabs: int = 1) -> None:
        self.root = tmp_path / "proj"
        self.service = ReviewService(ReviewStore(tmp_path / "review"), lambda: [self.root])
        provider = ReviewedProvider(self.service)
        self.tabs: list[Harness] = []
        for _ in range(tabs):
            h = Harness(runtime)
            h.registry.register(provider, order=10)
            h.channel.on_counts = lambda: None
            self.tabs.append(h)
        for h in self.tabs:
            h.ctl.source = FileSource(self.root)

        def changed() -> None:
            for h in self.tabs:
                h.registry.changed("reviewed")

        self.service.changed = changed
        self.app = SimpleNamespace(
            review_state=self.service, settings=SimpleNamespace(get=lambda k, d=None: True)
        )

    def tab(self, i: int = 0) -> Any:
        h = self.tabs[i]
        return SimpleNamespace(app=self.app, controller=h.ctl)

    def start(self) -> None:
        for h in self.tabs:
            h.ctl.refresh(keep=False)
        for h in self.tabs:
            h.init()

    def close(self) -> None:
        self.service.shutdown()


@pytest.fixture
def rig(runtime: AsyncRuntime, tmp_path: Path) -> Any:
    r = Rig(runtime, tmp_path)
    yield r
    r.close()


def counts(h: Harness) -> tuple[int, int] | None:
    return h.channel.counts


def test_the_init_has_keys_and_states_and_the_counts(rig: Rig) -> None:
    rig.start()
    h = rig.tabs[0]
    anns = by_hunk(h.init()["annotations"])
    assert set(anns) == {0, 1}
    for a in anns.values():
        assert a["reviewed"] is False
        assert len(a["key"]) == 32
        assert [x["id"] for x in a["actions"]] == ["mark"]
    assert anns[0]["key"] != anns[1]["key"]
    assert counts(h) == (0, 2)
    assert reviewed.status_text(rig.tab()) == "0/2 reviewed"
    assert reviewed.context_keys(rig.tab()) == {"review_hunk": False, "review_unreviewed": True}


def test_the_pages_action_marks_and_the_page_hears(rig: Rig) -> None:
    rig.start()
    h = rig.tabs[0]
    version = h.init()["version"]
    h.ctl.on_message(
        {
            "op": "hunkAction",
            "req": 7,
            "version": version,
            "hunk": 1,
            "provider": "reviewed",
            "action": "mark",
        }
    )
    assert h.result(7)["ok"] is True
    h.pump(lambda: bool(h.ops("annotations")))
    h.pump(lambda: by_hunk(h.last_annotations()["hunks"])[1]["reviewed"] is True)
    hunks = by_hunk(h.last_annotations()["hunks"])
    assert hunks[0]["reviewed"] is False
    assert [x["id"] for x in hunks[1]["actions"]] == ["unmark"]
    assert counts(h) == (1, 2)
    assert "Hunk marked reviewed" in h.host.statuses


def cursor_in(h: Harness, hunk: int) -> None:
    assert h.ctl.doc is not None
    h.ctl.cursor = h.ctl.doc.hunks[hunk].first


def test_the_command_marks_the_hunk_at_the_cursor(rig: Rig) -> None:
    rig.start()
    h = rig.tabs[0]
    h.init()
    cursor_in(h, 1)
    assert reviewed.context_keys(rig.tab())["review_hunk"] is True
    reviewed.mark_hunk(rig.tab(), True)
    h.pump(lambda: counts(h) == (1, 2))
    h.pump(lambda: by_hunk(h.last_annotations()["hunks"])[1]["reviewed"] is True)
    assert by_hunk(h.last_annotations()["hunks"])[0]["reviewed"] is False
    assert h.host.statuses[-1] == "Hunk marked reviewed"
    reviewed.mark_hunk(rig.tab(), False)
    h.pump(lambda: counts(h) == (0, 2))
    assert h.host.statuses[-1] == "Hunk marked unreviewed"


def test_the_command_outside_a_hunk_says_so(rig: Rig) -> None:
    rig.start()
    h = rig.tabs[0]
    h.init()
    h.ctl.cursor = None
    reviewed.mark_hunk(rig.tab(), True)
    assert h.host.statuses[-1] == "No hunk at the cursor"
    assert counts(h) == (0, 2)


def test_mark_and_clear_the_whole_file(rig: Rig) -> None:
    rig.start()
    h = rig.tabs[0]
    h.init()
    reviewed.mark_file(rig.tab(), True)
    h.pump(lambda: counts(h) == (2, 2))
    assert h.host.statuses[-1] == "2 hunks marked reviewed"
    assert reviewed.context_keys(rig.tab())["review_unreviewed"] is False
    reviewed.goto_unreviewed(rig.tab(), 1)
    assert h.host.statuses[-1] == "No unreviewed hunks"
    reviewed.mark_file(rig.tab(), False)
    h.pump(lambda: counts(h) == (0, 2))
    assert h.host.statuses[-1] == "2 hunks marked unreviewed"


def test_next_and_previous_unreviewed_wrap_round(rig: Rig) -> None:
    rig.start()
    h = rig.tabs[0]
    h.init()
    assert h.ctl.doc is not None
    first, second = h.ctl.doc.hunks[0], h.ctl.doc.hunks[1]
    h.ctl.cursor = first.first
    reviewed.goto_unreviewed(rig.tab(), 1)
    assert h.host.statuses[-1] == "Unreviewed hunk 2 of 2"
    assert h.sent[-1] == {"op": "reveal", "side": "new", "line": 30}  # "line thirty"
    h.ctl.cursor = second.first
    reviewed.goto_unreviewed(rig.tab(), 1)
    assert h.host.statuses[-1] == "Unreviewed hunk 1 of 2 (wrapped)"
    assert h.sent[-1] == {"op": "reveal", "side": "new", "line": 3}
    reviewed.goto_unreviewed(rig.tab(), -1)
    assert h.host.statuses[-1] == "Unreviewed hunk 1 of 2"
    h.ctl.cursor = first.first
    reviewed.goto_unreviewed(rig.tab(), -1)
    assert h.host.statuses[-1] == "Unreviewed hunk 2 of 2 (wrapped)"
    # only the unreviewed ones count
    cursor_in(h, 0)
    reviewed.mark_hunk(rig.tab(), True)
    h.pump(lambda: counts(h) == (1, 2))
    h.pump(lambda: by_hunk(h.last_annotations()["hunks"])[0]["reviewed"] is True)
    reviewed.goto_unreviewed(rig.tab(), 1)
    assert h.host.statuses[-1] == "Unreviewed hunk 1 of 1"


def test_two_tabs_of_the_same_content_share_the_state(
    runtime: AsyncRuntime, tmp_path: Path
) -> None:
    rig = Rig(runtime, tmp_path, tabs=2)
    try:
        rig.start()
        a, b = rig.tabs
        a.init()
        b.init()
        cursor_in(a, 0)
        reviewed.mark_hunk(rig.tab(0), True)
        b.pump(lambda: counts(b) == (1, 2))  # the other tab was told through registry.changed
        assert by_hunk(b.last_annotations()["hunks"])[0]["reviewed"] is True
    finally:
        rig.close()


def test_the_status_field_is_hidden_when_the_review_assist_is_off(rig: Rig) -> None:
    rig.start()
    rig.tabs[0].init()
    rig.app.settings = SimpleNamespace(get=lambda k, d=None: False if k == "review.enabled" else d)
    assert reviewed.status_text(rig.tab()) == ""
    assert reviewed.status_text(None) == ""
    assert reviewed.context_keys(None) == {"review_hunk": False, "review_unreviewed": False}


def test_counts_changes_reach_the_status_field(rig: Rig) -> None:
    seen: list[tuple[int, int] | None] = []
    h = rig.tabs[0]
    h.channel.on_counts = lambda: seen.append(h.channel.counts)
    rig.start()
    h.init()
    reviewed.mark_file(rig.tab(), True)
    h.pump(lambda: counts(h) == (2, 2))
    assert seen[0] == (0, 2) and seen[-1] == (2, 2)
    h.channel.close()
    assert h.channel.counts is None


def test_the_setting_off_means_no_annotations(runtime: AsyncRuntime, tmp_path: Path) -> None:
    rig = Rig(runtime, tmp_path)
    try:
        rig.tabs[0].host.settings["review.enabled"] = False
        rig.start()
        assert rig.tabs[0].init()["annotations"] == []
        assert counts(rig.tabs[0]) is None
        reviewed.mark_hunk(rig.tab(), True)
        assert rig.tabs[0].host.statuses[-1] == "The diff is not annotated yet"
    finally:
        rig.close()


def test_mark_hunk_says_when_nothing_changed(rig: Rig) -> None:
    rig.start()
    h = rig.tabs[0]
    h.init()
    cursor_in(h, 0)
    reviewed.mark_hunk(rig.tab(), False)
    assert h.host.statuses[-1] == "Hunk is not marked reviewed"
    reviewed.mark_hunk(rig.tab(), True)
    h.pump(lambda: counts(h) == (1, 2))
    h.pump(lambda: by_hunk(h.last_annotations()["hunks"])[0]["reviewed"] is True)
    reviewed.mark_hunk(rig.tab(), True)
    assert h.host.statuses[-1] == "Hunk is already reviewed"


def test_mark_file_shows_folded_hunks_first(runtime: AsyncRuntime, tmp_path: Path) -> None:
    from tests.fake_review import FakeProvider

    rig = Rig(runtime, tmp_path)
    try:
        h = rig.tabs[0]
        h.registry.register(FakeProvider("fold"), order=20)  # collapses hunk 1
        rig.start()
        h.init()
        reviewed.mark_file(rig.tab(), True)
        assert h.host.statuses[-1].startswith("A folded hunk shown")
        assert {"op": "openFolds"} in h.sent
        h.settle()
        assert counts(h) == (0, 2)  # nothing marked unseen
        reviewed.mark_file(rig.tab(), True)  # the second press acts
        h.pump(lambda: counts(h) == (2, 2))
        reviewed.mark_file(rig.tab(), False)  # unmarking needs no look
        h.pump(lambda: counts(h) == (0, 2))
        reviewed.mark_file(rig.tab(), True)  # a fresh look is needed after the pair
        assert h.host.statuses[-1].startswith("A folded hunk shown")
    finally:
        rig.close()
