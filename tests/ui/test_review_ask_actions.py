"""Which prompts of "ask the agent" keep their question (``ClaudeActions.ask_review``), without
a window: the real action code over a fake frame, a real ``TargetRegistry`` and a fake terminal
that answers ``send_when_idle`` as scripted and emits the prompt events a waiting prompt
produces. A question is kept only when the prompt went out (or waits for a busy Claude Code),
and goes again when the waiting prompt is replaced, cancelled or expires."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from untitled3000.core.claude_target import (
    PromptEvent,
    SendResult,
    TargetRegistry,
    make_target,
)
from untitled3000.core.review.ask import HunkSpan
from untitled3000.services.review.questions import QuestionStore
from untitled3000.ui.bridge.actions.actions import ClaudeActions


class FakeTerminal:
    def __init__(self) -> None:
        self.results: list[SendResult] = []
        self.calls: list[tuple[str, str]] = []
        self.listeners: list[Any] = []

    def send_when_idle(self, target: Any, text: str, **kw: Any) -> SendResult:
        self.calls.append((target.terminal_id, text))
        return self.results.pop(0)

    def on_prompt_event(self, fn: Any) -> Any:
        self.listeners.append(fn)
        return SimpleNamespace(dispose=lambda: None)

    def emit(self, event: PromptEvent) -> None:
        for fn in self.listeners:
            fn(event)


class FakeBar:
    def __init__(self) -> None:
        self.submit: Any = None
        self.text = ""
        self.infos: list[str] = []

    def open(self, info: str, text: str, on_submit: Any, *, return_focus: Any = None) -> None:
        self.text, self.submit = text, on_submit

    def set_info(self, text: str, *, error: bool = False) -> None:
        self.infos.append(text)


class FakePanel:
    """The "input is not empty" question: the test picks an answer."""

    def __init__(self) -> None:
        self.chosen: Any = None
        self.items: list[Any] = []

    def show(self, items: list[Any], chosen: Any, placeholder: str = "") -> None:
        self.items, self.chosen = items, chosen


class Rig:
    def __init__(self, tmp_path: Path) -> None:
        self.root = tmp_path / "proj"
        (self.root / "src").mkdir(parents=True)
        self.path = self.root / "src" / "a.py"
        self.store = QuestionStore()
        self.terminal = FakeTerminal()
        self.targets = TargetRegistry()
        self.target = make_target(self.root, "t1")
        self.targets.add(self.target)
        self.said: list[str] = []
        self.panel = FakePanel()
        services: dict[str, Any] = {"claude_targets": self.targets, "terminal": self.terminal}
        values = {"review.enabled": True, "claude.auto_submit": True}
        self.frame = SimpleNamespace(
            project_root=self.root,
            app=SimpleNamespace(
                settings=SimpleNamespace(get=lambda k, d=None: values.get(k, d)),
                review_questions=self.store,
            ),
            ext=SimpleNamespace(
                has=lambda n: n in services,
                get=lambda n: services[n],
                status=SimpleNamespace(set=lambda *a: None),
            ),
            set_status_message=lambda text, *a: self.said.append(text),
            show_error=lambda text: self.said.append(text),
            quick_panel=lambda: self.panel,
        )
        self.actions = ClaudeActions.__new__(ClaudeActions)
        self.actions.frame = self.frame  # type: ignore[assignment]
        self.actions.bar = FakeBar()  # type: ignore[assignment]
        self.actions._tracked = {}
        self.actions.confirmed = set()
        self.actions._hooked_terminal = self.actions._hooked_registry = False
        self.actions.history = None  # type: ignore[assignment]
        self.actions.hook = lambda: None  # type: ignore[method-assign]
        self.actions.update_status = lambda: None  # type: ignore[method-assign]
        self.actions.reveal = lambda *a, **k: None  # type: ignore[method-assign]
        self.actions.hint_no_target = lambda: self.said.append("no target")  # type: ignore[method-assign]
        # follow the terminal's prompt events like ClaudeActions.hook() does
        self.terminal.on_prompt_event(self.actions._prompt_event)

    @property
    def bar(self) -> FakeBar:
        return self.actions.bar  # type: ignore[return-value]

    def open(self) -> str:
        self.actions.ask_review(self.path, HunkSpan("new", 3, 4), "digest", None)
        assert self.bar.submit is not None, self.said
        return self.bar.text

    def send(self, text: str) -> bool:
        return bool(self.bar.submit(text))

    def kept(self) -> list[str]:
        return [q.id for q in self.store.questions()]


@pytest.fixture
def rig(tmp_path: Path) -> Rig:
    return Rig(tmp_path)


def qid_of(text: str) -> str:
    return text.split()[2]


def test_a_sent_prompt_keeps_its_question(rig: Rig) -> None:
    rig.terminal.results = [SendResult("sent")]
    text = rig.open()
    assert rig.kept() == []  # opening the box asks nothing
    assert rig.send(text + "why?") is True
    assert rig.kept() == [qid_of(text)]
    q = rig.store.questions()[0]
    assert (q.terminal, q.rel, q.start, q.end, q.side) == ("t1", "src/a.py", 3, 4, "new")
    assert q.scope and rig.terminal.calls[0][0] == "t1" and qid_of(text) in rig.terminal.calls[0][1]


def test_a_refused_prompt_keeps_nothing_and_the_box_stays(rig: Rig) -> None:
    rig.terminal.results = [SendResult("refused", "a dialog is open")]
    text = rig.open()
    assert rig.send(text + "why?") is False
    assert rig.kept() == [] and "a dialog is open" in rig.bar.infos[-1]


def test_an_unchanged_prefill_is_not_sent(rig: Rig) -> None:
    text = rig.open()
    assert rig.send(text) is False
    assert rig.terminal.calls == [] and rig.kept() == []


def test_a_prompt_without_the_id_is_sent_but_not_linked(rig: Rig) -> None:
    rig.terminal.results = [SendResult("sent")]
    rig.open()
    assert rig.send("just a question") is True
    assert rig.kept() == [] and len(rig.terminal.calls) == 1
    assert "cannot be linked" in rig.said[-1]


def test_a_cancelled_input_choice_keeps_nothing(rig: Rig) -> None:
    rig.terminal.results = [SendResult("input", "its input is not empty", draft="half a thought")]
    text = rig.open()
    rig.send(text + "why?")
    assert rig.kept() == [] and rig.panel.chosen is not None  # the question is asked first
    rig.panel.chosen(rig.panel.items[2])  # Cancel
    assert rig.kept() == [] and len(rig.terminal.calls) == 1


def test_a_chosen_replace_keeps_the_question_after_the_delivery(rig: Rig) -> None:
    rig.terminal.results = [SendResult("input", "x", draft="d"), SendResult("sent")]
    text = rig.open()
    rig.send(text + "why?")
    rig.panel.chosen(rig.panel.items[0])  # Replace it
    assert rig.kept() == [qid_of(text)]


def test_a_refused_delivery_after_the_choice_keeps_nothing(rig: Rig) -> None:
    rig.terminal.results = [SendResult("input", "x", draft="d"), SendResult("refused", "gone")]
    text = rig.open()
    rig.send(text + "why?")
    rig.panel.chosen(rig.panel.items[1])  # Append to it
    assert rig.kept() == []


def test_a_queued_prompt_keeps_its_question_until_it_is_replaced(rig: Rig) -> None:
    rig.terminal.results = [SendResult("queued", "busy")]
    first = rig.open()
    rig.send(first + "why?")
    assert rig.kept() == [qid_of(first)]
    # a newer waiting prompt takes the single slot: the terminal says "dropped", then queues
    rig.terminal.emit(PromptEvent("dropped", "t1", "a newer prompt replaced it"))
    assert rig.kept() == []


def test_a_queued_prompt_that_is_sent_later_keeps_its_question(rig: Rig) -> None:
    rig.terminal.results = [SendResult("queued", "busy")]
    text = rig.open()
    rig.send(text + "why?")
    rig.terminal.emit(PromptEvent("sent", "t1"))
    # a later waiting prompt (another action) dropped does not take the delivered question
    rig.terminal.emit(PromptEvent("dropped", "t1", "a newer prompt replaced it"))
    assert rig.kept() == [qid_of(text)]


@pytest.mark.parametrize("kind", ["cancelled", "expired", "dropped"])
def test_a_waiting_prompt_that_never_goes_out_takes_its_question_along(rig: Rig, kind: str) -> None:
    rig.terminal.results = [SendResult("queued", "busy")]
    text = rig.open()
    rig.send(text + "why?")
    assert rig.kept() == [qid_of(text)]
    rig.terminal.emit(PromptEvent(kind, "t1", "x"))  # pyright: ignore[reportArgumentType]
    assert rig.kept() == []
    rig.terminal.emit(PromptEvent(kind, "t1", "x"))  # nothing left to forget: no error  # pyright: ignore[reportArgumentType]


def test_a_prompt_that_was_not_typed_after_all_takes_its_question_along(rig: Rig) -> None:
    rig.terminal.results = [SendResult("sent")]
    text = rig.open()
    rig.send(text + "why?")
    rig.terminal.emit(PromptEvent("failed", "t1", "the input could not be cleared"))
    assert rig.kept() == []


def test_another_terminals_events_do_not_touch_the_question(rig: Rig) -> None:
    rig.terminal.results = [SendResult("queued", "busy")]
    text = rig.open()
    rig.send(text + "why?")
    rig.terminal.emit(PromptEvent("cancelled", "t2", "x"))
    assert rig.kept() == [qid_of(text)]
