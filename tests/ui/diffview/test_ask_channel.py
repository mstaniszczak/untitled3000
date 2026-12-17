"""Ask the agent through the channel without a window: the real ``ask`` provider behind a
:class:`DiffController` with a fake page / host. The page's *Ask the agent* button reaches the
UI callback, the pending note and the answer appear on the hunk, the command's helper
(``ui/diffview/ask.py``) opens the prompt box (a fake ``ClaudeActions``) for the hunk at the
cursor and says why when it cannot."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests.ui.diffview.test_annotations_channel import Harness, TextSource, by_hunk
from untitled3000.core.async_bridge import AsyncRuntime
from untitled3000.core.review import ask as A
from untitled3000.core.review import threads as T
from untitled3000.core.review.annotations import DiffFacts, HunkFacts
from untitled3000.services.review.ask_provider import AskProvider
from untitled3000.services.review.thread_store import ThreadStore
from untitled3000.services.review.thread_tool import ThreadContext, handle
from untitled3000.ui.diffview import ask

OLD = "".join(f"line {i}\n" for i in range(1, 41))
NEW = OLD.replace("line 3\n", "line three\n").replace("line 30\n", "line thirty\n")


@pytest.fixture(scope="module")
def runtime() -> Iterator[AsyncRuntime]:
    rt = AsyncRuntime("ask-tests").start()
    yield rt
    rt.shutdown()


@pytest.fixture(autouse=True)
def _home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("U3K_HOME", str(tmp_path / "u3k-home"))


class FileSource(TextSource):
    def __init__(self, root: Path) -> None:
        super().__init__(OLD, NEW)
        self.root = root

    def worktree_path(self) -> Path | None:
        return self.root / self.path


class Rig:
    def __init__(self, runtime: AsyncRuntime, tmp_path: Path) -> None:
        self.root = tmp_path / "proj"
        self.store = ThreadStore(None, tmp_path / "data")
        self.asked: list[tuple[DiffFacts, HunkFacts]] = []
        self.provider = AskProvider(
            self.store, on_ask=lambda facts, hunk: self.asked.append((facts, hunk))
        )
        self.h = Harness(runtime, self.provider)
        self.h.ctl.source = FileSource(self.root)

    def start(self) -> dict[str, Any]:
        self.h.ctl.refresh(keep=False)
        return self.h.init()

    def tab(self) -> Any:
        return SimpleNamespace(controller=self.h.ctl)


@pytest.fixture
def rig(runtime: AsyncRuntime, tmp_path: Path) -> Rig:
    return Rig(runtime, tmp_path)


def test_every_changed_hunk_has_the_button(rig: Rig) -> None:
    anns = by_hunk(rig.start()["annotations"])
    assert set(anns) == {0, 1}
    for a in anns.values():
        assert [(x["provider"], x["id"], x["label"]) for x in a["actions"]] == [
            ("ask", "ask", "Ask the agent")
        ]
        assert a["notes"] == []


def test_the_button_reaches_the_ui_with_the_hunk(rig: Rig) -> None:
    h = rig.h
    version = rig.start()["version"]
    h.ctl.on_message(
        {"op": "hunkAction", "req": 3, "version": version, "hunk": 1, "provider": "ask",
         "action": "ask"}
    )  # fmt: skip
    assert h.result(3)["ok"] is True
    assert [(f.path, hunk.index) for f, hunk in rig.asked] == [("src/app.py", 1)]
    assert rig.asked[0][1].added_at == (30,)


def test_the_pending_note_becomes_the_answer(rig: Rig) -> None:
    h = rig.h
    rig.start()
    f = h.channel.facts()
    assert f is not None
    span = A.hunk_span(f.hunks[1])
    assert span is not None
    qid = rig.store.new_question_id()
    lines = (T.side_lines(f.new_text) or [])[span.start - 1 : span.end]
    th = T.make_thread(
        qid, "ask", "src/app.py", T.Scope("file"), span.side, span.start, lines,
        T.Message("m1", "user", 1, "why?"),
    )  # fmt: skip
    rig.store.create(rig.root, th)
    rig.store.arm(qid, "t1")
    h.registry.changed("ask")
    h.pump(lambda: bool(h.ops("annotations")))
    h.pump(lambda: by_hunk(h.last_annotations()["hunks"])[1]["notes"] != [])
    note = by_hunk(h.last_annotations()["hunks"])[1]["notes"][0]
    assert note == {"author": "agent", "text": A.PENDING_NOTE, "outdated": False}
    # the agent answers through the tool; the UI tells the registry
    ctx = ThreadContext(rig.root, lambda raw, cwd=None: Path(raw), str(rig.root), "t1", rig.store)
    args = {"question_id": qid, "answer": "Thirty is special."}
    assert not handle(args, ctx, legacy=True).is_error
    h.registry.changed("ask")
    h.pump(
        lambda: by_hunk(h.last_annotations()["hunks"])[1]["notes"][0]["text"].startswith("Answer")
    )
    hunks = by_hunk(h.last_annotations()["hunks"])
    assert hunks[1]["notes"][0]["text"] == "Answer: Thirty is special."
    assert hunks[0]["notes"] == []  # the other hunk is untouched


def test_the_resolve_action_resolves_the_answered_question(rig: Rig) -> None:
    import asyncio

    rig.start()
    f = rig.h.channel.facts()
    assert f is not None and f.worktree is not None
    lines = (T.side_lines(f.new_text) or [])[29:30]
    th = T.make_thread(
        "q777777", "ask", "src/app.py", T.Scope("file"), "new", 30, lines,
        T.Message("m1", "user", 1, "why?"),
    )  # fmt: skip
    rig.store.create(rig.root, th, arm=("t1", ""))
    rig.store.reply(rig.root, "t1", T.Reply("q777777", "because"))
    done: list[int] = []
    provider = AskProvider(rig.store, on_resolved=lambda: done.append(1))
    msg = asyncio.run(provider.on_action("resolve", f.hunks[1], None, f))
    assert msg == "Resolved 1 question" and done == [1]
    assert rig.store.get("q777777").resolved  # type: ignore[union-attr]
    with pytest.raises(ValueError):
        asyncio.run(provider.on_action("resolve", f.hunks[1], None, f))


def test_the_resolve_action_without_a_worktree_says_so(rig: Rig) -> None:
    import asyncio
    from dataclasses import replace

    rig.start()
    f = rig.h.channel.facts()
    assert f is not None
    provider = AskProvider(rig.store)
    with pytest.raises(ValueError, match="no project folder"):
        asyncio.run(provider.on_action("resolve", f.hunks[1], None, replace(f, worktree=None)))


# -- the command's helper ----------------------------------------------------------------------
class FakeActions:
    def __init__(self) -> None:
        self.calls: list[tuple[Path, A.HunkSpan, list[str], str | None, Any]] = []

    def ask_review(
        self, path: Path, span: A.HunkSpan, lines: Any, checkpoint: str | None, focus: Any
    ) -> None:
        self.calls.append((path, span, list(lines), checkpoint, focus))


class FakeFrame:
    def __init__(self, root: Path, *, on: bool = True, actions: Any = None) -> None:
        self.project_root = root
        self.said: list[str] = []
        self.app = SimpleNamespace(
            settings=SimpleNamespace(get=lambda k, d=None: on if k.startswith("review.") else d)
        )
        services = {} if actions is None else {ask.ACTIONS_SERVICE: actions}
        self.ext = SimpleNamespace(has=lambda n: n in services, get=lambda n: services[n])

    def set_status_message(self, text: str, *a: Any) -> None:
        self.said.append(text)


def test_the_command_asks_about_the_hunk_at_the_cursor(rig: Rig) -> None:
    rig.start()
    h = rig.h
    assert h.ctl.doc is not None
    h.ctl.cursor = h.ctl.doc.hunks[1].first
    actions = FakeActions()
    frame = FakeFrame(rig.root, actions=actions)
    tab = rig.tab()
    ask.ask_cursor_hunk(frame, tab)
    assert frame.said == []
    [(path, span, lines, checkpoint, focus)] = actions.calls
    assert path == rig.root / "src/app.py" and span == A.HunkSpan("new", 30, 30)
    assert lines == ["line thirty"] and checkpoint is None and focus is tab


def test_the_command_says_why_it_cannot(rig: Rig) -> None:
    rig.start()
    h = rig.h
    tab = rig.tab()
    h.ctl.cursor = None
    frame = FakeFrame(rig.root, actions=FakeActions())
    ask.ask_cursor_hunk(frame, tab)
    assert frame.said[-1] == "No hunk at the cursor"
    assert h.ctl.doc is not None
    h.ctl.cursor = h.ctl.doc.hunks[0].first
    off = FakeFrame(rig.root, on=False, actions=FakeActions())
    ask.ask_cursor_hunk(off, tab)
    assert "is off" in off.said[-1]
    nothing = FakeFrame(rig.root)
    ask.ask_cursor_hunk(nothing, tab)
    assert "not available" in nothing.said[-1]
    elsewhere = FakeFrame(rig.root / "other", actions=FakeActions())
    ask.ask_cursor_hunk(elsewhere, tab)
    assert "inside the project" in elsewhere.said[-1]
