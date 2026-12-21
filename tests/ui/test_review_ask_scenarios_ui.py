"""Ask the agent about a hunk end to end in a real window (``gui``; written for CI, not run
locally): the *Ask the agent* button of a hunk in the agent diff tab opens the prompt box
prefilled with a question id, the typed question goes to the Claude Code terminal, the hunk
becomes a review thread of the page (an agent diff shows questions as threads, not hunk notes),
and the ``claude`` of that terminal answers through ``answer_review_question`` over the real MCP
endpoint with the token the editor gave it: the answer is a message of that thread."""

from __future__ import annotations

import re
from typing import Any

import pytest

from tests.ui import test_agent_scenarios_ui as agent_scenarios
from tests.ui.conftest import pump
from tests.ui.test_agent_scenarios_ui import ONE, Scenario
from tests.ui.test_review_guide_scenarios_ui import NOTES, mcp

pytestmark = [pytest.mark.gui, pytest.mark.needs_webview]

sc = agent_scenarios.sc  # the fixture: a project with a running Claude Code terminal

ASK_BUTTON = "[data-a=hunk-action][data-id=ask]"
THREADS = "Array.from(document.querySelectorAll('.thread')).map(function(t){return t.textContent})"


def answer(sc: Scenario, **arguments: Any) -> Any:
    status, doc = mcp(sc, "tools/call", {"name": "answer_review_question", "arguments": arguments})
    assert status == 200
    return doc["result"]


def changed_diff(sc: Scenario) -> Any:
    c = sc.claude
    c.prompt("rename it")
    c.edit(sc.proj / "app.py", ONE)
    sc.wait_listed({"app.py": "modified"})
    return sc.open_diff("app.py")


def question_id(text: str) -> str:
    found = re.match(r"Review question (q[0-9a-f]{6}) about a change in app\.py lines 3\.", text)
    assert found, text
    return found.group(1)


def test_the_button_opens_the_prompt_box_and_the_answer_appears_next_to_the_hunk(
    sc: Scenario,
) -> None:
    d = changed_diff(sc)
    d.dom.until(f"document.querySelectorAll('{ASK_BUTTON}').length", lambda n: n == 1)
    d.dom.click(ASK_BUTTON)
    actions = sc.u3k.ext.get("claude_actions")
    bar = actions.bar
    assert pump(bar.IsShown, 10)
    prefill = bar.input.GetValue()
    qid = question_id(prefill)
    assert "`answer_review_question`" in prefill and "app.py:3" in bar.info.GetLabel()
    # the reviewer types the question and sends it to the terminal of the project
    bar.input.ChangeValue(prefill + "why was this renamed?")
    bar.submit()
    assert pump(lambda: not bar.IsShown(), 10)
    d.dom.until(THREADS, lambda ts: len(ts) == 1 and "why was this renamed?" in ts[0])
    assert d.dom.probe(NOTES) == []  # a thread, not also a hunk note
    # the agent of that terminal answers through the tool
    result = answer(sc, question_id=qid, answer="The old name was misleading.")
    assert result["isError"] is False
    assert qid in result["content"][0]["text"]
    d.dom.until(THREADS, lambda ts: len(ts) == 1 and "The old name was misleading." in ts[0])
    assert "Claude" in d.dom.probe(THREADS)[0]


def test_a_wrong_question_id_is_refused_and_changes_nothing(sc: Scenario) -> None:
    d = changed_diff(sc)
    d.dom.until(f"document.querySelectorAll('{ASK_BUTTON}').length", lambda n: n == 1)
    result = answer(sc, question_id="qffffff", answer="x")
    assert result["isError"] is True
    assert "Unknown or expired" in result["content"][0]["text"]
    assert d.dom.probe(THREADS) == []


def test_the_command_asks_about_the_hunk_at_the_cursor(sc: Scenario) -> None:
    d = changed_diff(sc)
    d.dom.until(f"document.querySelectorAll('{ASK_BUTTON}').length", lambda n: n == 1)
    assert d.ctl.doc is not None
    d.ctl.cursor = d.ctl.doc.hunks[0].first
    assert sc.u3k.run_command("review.ask_agent")
    bar = sc.u3k.ext.get("claude_actions").bar
    assert pump(bar.IsShown, 10)
    question_id(bar.input.GetValue())
    # an unchanged prefill is not sent
    bar.submit()
    assert bar.IsShown() and "Type your question" in bar.info.GetLabel()
    bar.close()


def test_without_a_claude_code_terminal_the_status_bar_says_so(sc: Scenario) -> None:
    d = changed_diff(sc)
    d.dom.until(f"document.querySelectorAll('{ASK_BUTTON}').length", lambda n: n == 1)
    sc.u3k.ext.get("claude_targets").remove(sc.t.id)
    d.dom.click(ASK_BUTTON)
    sc.wait_said("Start Claude Code in the terminal first")
    assert not sc.u3k.ext.get("claude_actions").bar.IsShown()


def test_closing_the_terminal_removes_an_unanswered_question_from_the_open_diff(
    sc: Scenario,
) -> None:
    d = changed_diff(sc)
    d.dom.until(f"document.querySelectorAll('{ASK_BUTTON}').length", lambda n: n == 1)
    d.dom.click(ASK_BUTTON)
    bar = sc.u3k.ext.get("claude_actions").bar
    assert pump(bar.IsShown, 10)
    bar.input.ChangeValue(bar.input.GetValue() + "why was this renamed?")
    bar.submit()
    assert pump(lambda: not bar.IsShown(), 10)
    d.dom.until(THREADS, lambda ts: len(ts) == 1 and "why was this renamed?" in ts[0])
    sc.u3k.ext.get("claude_targets").remove(sc.t.id)  # the terminal closes, nobody can answer
    d.dom.until(THREADS, lambda ts: ts == [])
