"""The review assist's channel without a window (``ui/diffview/annotations.py``): a
:class:`DiffController` with a fake page and host, the real ``AsyncRuntime``, a manual
Dispatcher and the test-only :class:`~tests.fake_review.FakeProvider`. Checks the
``annotations`` field of ``init``, the late ``annotations`` message, versions, cancellation,
``review.enabled``, provider changes and the ``hunkAction`` route."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Coroutine, Iterator
from pathlib import Path
from typing import Any

import pytest

from tests.fake_review import HOSTILE, FakeProvider
from tests.ui.diffview.test_controller import FakeHost
from untitled3000.core.async_bridge import AsyncRuntime, run_async
from untitled3000.core.review import annotations as ra
from untitled3000.core.review.annotations import Badge, DiffFacts, HunkAnnotation, LineMark
from untitled3000.services.review import AnnotationProvider, ProviderRegistry
from untitled3000.ui.diffview import sources
from untitled3000.ui.diffview.annotations import AnnotationChannel
from untitled3000.ui.diffview.controller import STALE, STYLE_WAIT, DiffController

OLD = "".join(f"line {i}\n" for i in range(1, 41))
NEW = OLD.replace("line 3\n", "line three\n").replace("line 30\n", "line thirty\n")


@pytest.fixture(scope="module")
def runtime() -> Iterator[AsyncRuntime]:
    rt = AsyncRuntime("review-tests").start()
    yield rt
    rt.shutdown()


@pytest.fixture(autouse=True)
def _home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("U3K_HOME", str(tmp_path / "u3k-home"))


class TextSource:
    """Two texts, hunks computed (like an untracked file or a history version)."""

    kind = "working"
    path = "src/app.py"
    live = False

    def __init__(self, old: str, new: str) -> None:
        self.old, self.new = old, new

    @property
    def key(self) -> tuple[str, ...]:
        return ("text", self.path)

    def suffix(self) -> str:
        return ""

    def label(self) -> str:
        return ""

    def worktree_path(self) -> Path | None:
        return None

    async def load(self, *, encoding: str | None, fallback: str) -> sources.Loaded:
        return sources.Loaded(
            self.old, self.new, None, computed=True, file={"path": self.path, "status": "M"}
        )

    async def patch_text(self) -> str:
        return ""

    async def apply(self, op: str, selection: Any, fd: Any) -> str:
        raise ValueError("read-only")


class Harness:
    def __init__(
        self,
        runtime: AsyncRuntime,
        *providers: AnnotationProvider,
        page_ready: bool = True,
        **settings: Any,
    ) -> None:
        self.host = FakeHost(runtime)
        self.host.settings.update(settings)
        self.sent: list[dict[str, Any]] = []
        self.source = TextSource(OLD, NEW)
        self.ctl = DiffController(self.source, self._send, self.host)
        self.registry = ProviderRegistry()
        for i, p in enumerate(providers):
            self.registry.register(p, order=10 * (i + 1))

        def submit(
            coro: Coroutine[Any, Any, Any],
            ok: Callable[[Any], None],
            err: Callable[[BaseException], None],
        ) -> Any:
            return run_async(runtime, self.host.dispatcher, coro, on_done=ok, on_error=err)

        self.channel = AnnotationChannel(
            self.ctl,
            self.registry,
            submit,
            enabled=lambda: bool(self.host.settings.get("review.enabled", True)),
        )
        if page_ready:
            self.ctl.page_ready()

    def _send(self, msg: dict[str, Any]) -> bool:
        self.sent.append(msg)
        return True

    def pump(self, pred: Callable[[], bool], timeout: float = 15) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.host.dispatcher.run_pending()
            if pred():
                return
            time.sleep(0.01)
        raise AssertionError("timed out")

    def settle(self, seconds: float = 0.2) -> None:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            self.host.dispatcher.run_pending()
            time.sleep(0.01)

    def ops(self, op: str) -> list[dict[str, Any]]:
        return [m for m in self.sent if m.get("op") == op]

    def init(self, n: int = 1) -> dict[str, Any]:
        self.pump(lambda: len(self.ops("init")) >= n)
        return self.ops("init")[n - 1]

    def result(self, req: int) -> dict[str, Any]:
        self.pump(lambda: any(m.get("req") == req for m in self.ops("result")))
        return next(m for m in self.ops("result") if m.get("req") == req)

    def last_annotations(self) -> dict[str, Any]:
        return self.ops("annotations")[-1]


def by_hunk(hunks: list[dict[str, Any]]) -> dict[int, dict[str, Any]]:
    return {h["hunk"]: h for h in hunks}


def test_init_carries_the_annotations_of_quick_providers(runtime: AsyncRuntime) -> None:
    p = FakeProvider()
    h = Harness(runtime, p)
    h.ctl.refresh(keep=False)
    init = h.init()
    anns = by_hunk(init["annotations"])
    assert set(anns) == {0, 1}
    assert anns[0]["reviewed"] is False and anns[0]["key"] == "k0"
    assert anns[0]["actions"] == [
        {
            "provider": "fake",
            "id": "mark",
            "label": "Mark reviewed",
            "tooltip": "Mark this hunk reviewed",
        }
    ]
    assert anns[0]["notes"] == [
        {"author": "agent", "text": "Check the loop bound.\nIt was 10.", "outdated": False}
    ]
    assert anns[1]["collapsed"].startswith("cosmetic: 2 lines")
    assert "\u202e" not in anns[1]["collapsed"]  # cleaned in the model
    assert anns[1]["notes"][0]["outdated"] is True
    assert h.ops("annotations") == []
    # the provider saw the shown document's facts
    facts = p.calls[0]
    assert facts.path == "src/app.py" and len(facts.hunks) == 2
    assert facts.hunks[0].removed == ("line 3",) and facts.hunks[0].added == ("line three",)


def test_slow_providers_come_after_the_init(runtime: AsyncRuntime) -> None:
    gate = threading.Event()
    quick, slow = FakeProvider("quick"), FakeProvider("slow", gate=gate)
    h = Harness(runtime, quick, slow)
    h.ctl.refresh(keep=False)
    h.pump(lambda: bool(slow.calls) and bool(quick.calls))
    h.settle()
    assert h.ops("init") == []  # waits for both (at most STYLE_WAIT)
    h.host.dispatcher.advance(STYLE_WAIT)
    init = h.init()
    assert [len(a["badges"]) for a in init["annotations"]] == [1, 1]  # quick only
    gate.set()
    h.pump(lambda: bool(h.ops("annotations")))
    msg = h.last_annotations()
    assert msg["version"] == init["version"]
    first = by_hunk(msg["hunks"])[0]
    # both providers, in registry order; the first one's key and reviewed state win
    assert [b["text"] for b in first["badges"]] == ["logic", "logic"]
    assert [a["provider"] for a in first["actions"]] == ["quick", "slow"]


def test_annotations_that_came_before_the_page_are_in_its_init(runtime: AsyncRuntime) -> None:
    """The web view loads slower than the providers answer: a message sent before the page
    is ready is dropped there (no init to belong to), so the init sent when the page says
    "ready" carries what the providers said meanwhile."""
    gate = threading.Event()
    quick, slow = FakeProvider("quick"), FakeProvider("slow", gate=gate)
    h = Harness(runtime, quick, slow, page_ready=False)
    h.ctl.refresh(keep=False)
    h.pump(lambda: bool(slow.calls) and bool(quick.calls))
    h.host.dispatcher.advance(STYLE_WAIT)
    h.settle()
    assert h.ops("init") == []  # nothing is sent to a page that is not ready
    gate.set()
    h.pump(lambda: bool(h.ops("annotations")))  # sent into the void: the page is not there
    h.ctl.page_ready()
    init = h.init()
    assert init["annotations"] == h.last_annotations()["hunks"]
    assert [a["provider"] for a in by_hunk(init["annotations"])[0]["actions"]] == ["quick", "slow"]


def test_a_failing_provider_does_not_hold_the_others(runtime: AsyncRuntime) -> None:
    h = Harness(runtime, FakeProvider("broken", fail=True), FakeProvider("fine"))
    h.ctl.refresh(keep=False)
    init = h.init()
    assert {a["provider"] for x in init["annotations"] for a in x["actions"]} == {"fine"}


def test_a_new_document_ends_the_old_run(runtime: AsyncRuntime) -> None:
    gate = threading.Event()
    slow = FakeProvider("slow", gate=gate)
    h = Harness(runtime, slow)
    h.ctl.refresh(keep=False)
    h.pump(lambda: bool(slow.calls))
    h.host.dispatcher.advance(STYLE_WAIT)
    first = h.init()
    assert first["annotations"] == []
    h.source.new = NEW.replace("line 10\n", "line ten\n")
    h.ctl.refresh(keep=True)
    h.pump(lambda: len(slow.calls) == 2)
    h.host.dispatcher.advance(STYLE_WAIT)
    second = h.init(2)
    h.pump(lambda: slow.cancelled >= 1)  # the first document's run was cancelled
    gate.set()
    h.pump(lambda: bool(h.ops("annotations")))
    h.settle()
    assert {m["version"] for m in h.ops("annotations")} == {second["version"]}


def test_closing_the_tab_cancels_the_providers(runtime: AsyncRuntime) -> None:
    gate = threading.Event()
    slow = FakeProvider("slow", gate=gate)
    h = Harness(runtime, slow)
    h.ctl.refresh(keep=False)
    h.pump(lambda: bool(slow.calls))
    h.ctl.close()
    h.pump(lambda: slow.cancelled == 1)
    gate.set()
    h.settle()
    assert h.ops("init") == [] and h.ops("annotations") == []
    h.registry.changed()  # unsubscribed: nothing runs
    h.settle()
    assert len(slow.calls) == 1


def test_review_disabled_runs_nothing(runtime: AsyncRuntime) -> None:
    p = FakeProvider()
    h = Harness(runtime, p, **{"review.enabled": False})
    h.ctl.refresh(keep=False)
    init = h.init()
    assert init["annotations"] == [] and p.calls == []
    # switched on again (the tab rebuilds on the setting): the next init has them
    h.host.settings["review.enabled"] = True
    h.ctl.refresh(keep=True, reload=False)
    assert len(h.init(2)["annotations"]) == 2


def test_no_provider_no_wait(runtime: AsyncRuntime) -> None:
    h = Harness(runtime)
    h.ctl.refresh(keep=False)
    assert h.init()["annotations"] == []


def test_registry_changes_reach_the_shown_document(runtime: AsyncRuntime) -> None:
    p = FakeProvider()
    h = Harness(runtime, p)
    h.ctl.refresh(keep=False)
    init = h.init()
    p.reviewed.add(0)  # e.g. marked in another tab
    h.registry.changed("fake")
    h.pump(lambda: bool(h.ops("annotations")))
    msg = h.last_annotations()
    assert msg["version"] == init["version"] and by_hunk(msg["hunks"])[0]["reviewed"] is True
    # a new provider joins, then leaves again
    extra = FakeProvider("extra", lambda f: [HunkAnnotation(1, badges=(Badge("moved", "moved"),))])
    handle = h.registry.register(extra)
    h.pump(lambda: any("moved" in str(m) for m in h.ops("annotations")))
    handle.dispose()
    h.pump(lambda: "moved" not in str(h.last_annotations()))
    assert by_hunk(h.last_annotations()["hunks"])[0]["reviewed"] is True


def test_hunk_action_goes_to_the_provider_and_reannotates(runtime: AsyncRuntime) -> None:
    p = FakeProvider()
    h = Harness(runtime, p)
    h.ctl.refresh(keep=False)
    init = h.init()
    v = init["version"]
    h.ctl.on_message(
        {
            "op": "hunkAction",
            "req": 1,
            "version": v,
            "hunk": 0,
            "provider": "fake",
            "action": "mark",
        }
    )
    assert h.result(1)["ok"] is True
    assert p.actions == [("mark", 0, "k0")]
    assert "Hunk 1 marked" in h.host.statuses
    h.pump(lambda: bool(h.ops("annotations")))
    assert by_hunk(h.last_annotations()["hunks"])[0]["reviewed"] is True


def test_hunk_action_refusals(runtime: AsyncRuntime) -> None:
    p = FakeProvider()
    h = Harness(runtime, p)
    h.ctl.refresh(keep=False)
    v = h.init()["version"]
    base = {"op": "hunkAction", "version": v, "provider": "fake", "action": "mark", "hunk": 0}
    cases: list[tuple[dict[str, Any], str]] = [
        ({"hunk": 1}, "not offered"),  # hunk 1 has no action
        ({"action": "other"}, "not offered"),
        ({"provider": "nobody"}, "not offered"),
        ({"hunk": "0"}, "not offered"),
        ({"hunk": True}, "not offered"),
        ({"version": v + 7}, STALE),
    ]
    for n, (change, text) in enumerate(cases, start=10):
        h.ctl.on_message({**base, **change, "req": n})
        res = h.result(n)
        assert res["ok"] is False and text in res["error"], change
    p.action_error = "Not on this hunk"
    h.ctl.on_message({**base, "req": 20})
    assert h.result(20)["error"] == "Not on this hunk"
    assert len(p.actions) == 1  # only the one that got through


def test_hostile_text_reaches_the_page_as_text(runtime: AsyncRuntime) -> None:
    h = Harness(runtime, FakeProvider())
    h.ctl.refresh(keep=False)
    second = by_hunk(h.init()["annotations"])[1]
    plain = HOSTILE.replace("\u202e", "")
    assert second["notes"][0]["text"] == plain  # escaping is the page's job (review.js)
    assert second["badges"][0]["tooltip"] == plain


def test_facts_of_the_provider_are_frozen(runtime: AsyncRuntime) -> None:
    seen: list[DiffFacts] = []

    def make(f: DiffFacts) -> list[HunkAnnotation]:
        seen.append(f)
        return []

    h = Harness(runtime, FakeProvider("look", make))
    h.ctl.refresh(keep=False)
    h.init()
    assert seen and seen[0].hunks[1].removed_at == (30,)


def test_a_failed_rerun_keeps_the_providers_earlier_answer(runtime: AsyncRuntime) -> None:
    p = FakeProvider()
    h = Harness(runtime, p)
    h.ctl.refresh(keep=False)
    assert by_hunk(h.init()["annotations"])[0]["badges"][0]["text"] == "logic"
    p.fail = True
    h.registry.changed("fake")  # e.g. after an action: the rerun fails
    h.pump(lambda: len(p.calls) == 2)
    h.settle()
    assert not h.ops("annotations")  # nothing changed on the page
    # another provider's answer: the merge still has the failed one's earlier result
    extra = FakeProvider("extra", lambda f: [HunkAnnotation(1, badges=(Badge("moved", "moved"),))])
    h.registry.register(extra)
    h.pump(lambda: bool(h.ops("annotations")))
    hunks = by_hunk(h.last_annotations()["hunks"])
    assert hunks[0]["badges"][0]["text"] == "logic"
    assert [b["text"] for b in hunks[1]["badges"]][-1] == "moved"
    # a new document starts over: the failed provider says nothing there
    h.ctl.refresh(keep=False)
    assert 0 not in by_hunk(h.init(2)["annotations"])


def test_action_texts_are_cleaned_like_annotations(runtime: AsyncRuntime) -> None:
    p = FakeProvider()
    h = Harness(runtime, p)
    h.ctl.refresh(keep=False)
    v = h.init()["version"]
    msg = {"op": "hunkAction", "version": v, "hunk": 0, "provider": "fake", "action": "mark"}
    p.action_error = "\u202eBad\u200b " + "x" * 400 + "\nsecond line"
    h.ctl.on_message({**msg, "req": 1})
    error = h.result(1)["error"]
    assert error.startswith("Bad x") and error.endswith("…") and len(error) == ra.MAX_STATUS
    p.action_error = "\u202e\u200b"
    h.ctl.on_message({**msg, "req": 2})
    assert h.result(2)["error"] == "The action failed"


def test_the_real_guide_provider_puts_the_agents_notes_on_the_hunks(
    runtime: AsyncRuntime, tmp_path: Path
) -> None:
    """The review guide's provider (order 30) in the real channel: a note of a stored guide
    lands on its hunk as an agent note; a hunk that changed since makes it outdated."""
    from untitled3000.core.paths import PathMapper
    from untitled3000.services.review import guide_tool
    from untitled3000.services.review.guide_provider import GuideProvider
    from untitled3000.services.review.guides import GuideStore

    root = tmp_path / "demo"
    (root / "src").mkdir(parents=True)
    (root / "src" / "app.py").write_text(NEW, encoding="utf-8", newline="")
    store = GuideStore()
    ctx = guide_tool.GuideContext(root, PathMapper().to_host, str(root), "t1", store)
    args = {"summary": "s", "notes": [{"path": "src/app.py", "start": 3, "text": "Renamed."}]}
    assert not run_async_sync(runtime, guide_tool.handle(args, ctx)).is_error

    class Source(TextSource):
        def worktree_path(self) -> Path | None:
            return root / "src" / "app.py"

    h = Harness(runtime, GuideProvider(store))
    h.source.__class__ = Source
    h.ctl.refresh(keep=False)
    anns = by_hunk(h.init()["annotations"])
    assert anns[0]["notes"] == [{"author": "agent", "text": "Line 3: Renamed.", "outdated": False}]
    assert 1 not in anns  # the second hunk has no note
    # the agent changes the hunk afterwards: the same note is outdated
    h.source.new = NEW.replace("line three\n", "line THREE\n")
    h.ctl.refresh(keep=False)
    later = by_hunk(h.init(2)["annotations"])
    assert later[0]["notes"][0]["outdated"] is True


def run_async_sync(runtime: AsyncRuntime, coro: Coroutine[Any, Any, Any]) -> Any:
    return runtime.submit(coro).result(10)


def test_the_other_files_are_read_after_the_diff_is_shown(runtime: AsyncRuntime) -> None:
    """``Loaded.others_later``: the diff goes out without waiting for the files that only
    the annotations need; the providers then get them in the facts."""
    import asyncio

    gate = threading.Event()
    other = ra.FileTexts("src/util.py", "a = 1\n", "a = 2\n")

    async def later() -> tuple[ra.FileTexts, ...]:
        while not gate.is_set():
            await asyncio.sleep(0.01)
        return (other,)

    p = FakeProvider()
    h = Harness(runtime, p)

    async def load(*, encoding: str | None, fallback: str) -> sources.Loaded:
        return sources.Loaded(
            OLD, NEW, None, computed=True, file={"path": "src/app.py"}, others_later=later
        )

    h.source.load = load  # type: ignore[method-assign]
    h.ctl.refresh(keep=False)
    h.pump(lambda: h.channel.runs != [])
    h.host.dispatcher.advance(STYLE_WAIT)
    init = h.init()  # the diff is there although the other files are not read yet
    assert init["annotations"] == [] and p.calls == []
    gate.set()
    h.pump(lambda: bool(p.calls))
    assert p.calls[0].others == (other,)
    h.pump(lambda: bool(h.ops("annotations")))


def test_line_marks_reach_the_page_inside_their_hunks(runtime: AsyncRuntime) -> None:
    def make(facts: DiffFacts) -> list[HunkAnnotation]:
        return [
            HunkAnnotation(
                h.index,
                marks=(
                    LineMark("new", 1, 1000, "uncovered", "not\u202e covered"),
                    LineMark("old", h.removed_at[0], h.removed_at[0], "diag-error", "boom"),
                    LineMark("new", 1000, 1000, "diag-error", "outside"),
                ),
            )
            for h in facts.hunks
        ]

    p = FakeProvider(make=make)
    h = Harness(runtime, p)
    h.ctl.refresh(keep=False)
    anns = by_hunk(h.init()["annotations"])
    assert anns[0]["marks"] == [
        {"side": "new", "first": 1, "last": 6, "kind": "uncovered", "tooltip": "not covered"},
        {"side": "old", "first": 3, "last": 3, "kind": "diag-error", "tooltip": "boom"},
    ]
    assert [(m["first"], m["last"]) for m in anns[1]["marks"]] == [(27, 33), (30, 30)]
    # only the marks change: a new message
    p.make = lambda facts: [HunkAnnotation(0, marks=(LineMark("new", 3, 3, "uncovered-stale"),))]
    h.registry.changed("fake")
    h.pump(lambda: bool(h.ops("annotations")))
    (only,) = h.last_annotations()["hunks"]
    assert [m["kind"] for m in only["marks"]] == ["uncovered-stale"]


def test_the_facts_carry_the_diffs_encoding(
    runtime: AsyncRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    p = FakeProvider()
    h = Harness(runtime, p)

    async def load(*, encoding: str | None, fallback: str) -> sources.Loaded:
        return sources.Loaded(OLD, NEW, None, "cp1250", computed=True, file={"path": "x"})

    monkeypatch.setattr(h.source, "load", load)
    h.ctl.refresh(keep=False)
    h.init()
    assert p.calls[0].encoding == "cp1250"


def test_the_agent_checkpoint_reaches_the_facts_of_a_provider(runtime: AsyncRuntime) -> None:
    class Spy:
        id = "spy"

        def __init__(self) -> None:
            self.seen: list[DiffFacts] = []

        async def annotate(self, facts: DiffFacts) -> list[HunkAnnotation]:
            self.seen.append(facts)
            return []

    spy = Spy()
    h = Harness(runtime, spy)
    h.source.checkpoint_id = "cp-1-abc"  # type: ignore[attr-defined]  # an agent diff
    h.ctl.refresh(keep=False)
    h.init()
    assert spy.seen[0].checkpoint == "cp-1-abc"
    plain = Spy()
    h2 = Harness(runtime, plain)  # a source without a checkpoint (git, history, a turn)
    h2.ctl.refresh(keep=False)
    h2.init()
    assert plain.seen[0].checkpoint is None
