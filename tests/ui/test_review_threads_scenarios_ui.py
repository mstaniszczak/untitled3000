"""Review threads on an agent diff end to end in a real window (``gui``; written for CI, not
run locally): a comment on lines of the agent diff opens the prompt box with the thread id and
the comment, the sent prompt creates the thread, the ``claude`` of that terminal replies
through ``reply_review_thread`` over the real MCP endpoint and the reply shows in the thread;
the user replies, resolves and reopens, and the older tool name answers a thread too."""

from __future__ import annotations

import re
from typing import Any

import pytest

from tests.ui import test_agent_scenarios_ui as agent_scenarios
from tests.ui.conftest import pump
from tests.ui.test_agent_scenarios_ui import ONE, Scenario
from tests.ui.test_review_guide_scenarios_ui import mcp
from tests.ui.test_terminal import IDLE

pytestmark = [pytest.mark.gui, pytest.mark.needs_webview]

sc = agent_scenarios.sc  # the fixture: a project with a running Claude Code terminal


@pytest.fixture(autouse=True)
def at_its_prompt(sc: Scenario, monkeypatch: pytest.MonkeyPatch) -> None:
    """The fake Claude Code sits at an empty prompt: the test stages the screen the terminal's
    page reports (as test_agent_scenarios_ui does) — the real page of a fake process shows a
    blank screen, which the editor rightly treats as "a dialog is open" and sends nothing."""
    term, t = sc.term, sc.t
    real_call = term.view.call
    monkeypatch.setattr(
        term.view, "call", lambda fn, *a: None if fn == "report" else real_call(fn, *a)
    )
    staged = term.page_screen
    monkeypatch.setattr(
        term, "page_screen", lambda tid, msg: None if "cursor" in msg else staged(tid, msg)
    )
    assert t.idle is not None
    term.page_screen(t.id, {**IDLE, "seen": t.idle.output_seq})


THREADS = "Array.from(document.querySelectorAll('.thread')).map(function(t){return t.textContent})"


def reply(sc: Scenario, name: str = "reply_review_thread", **arguments: Any) -> Any:
    status, doc = mcp(sc, "tools/call", {"name": name, "arguments": arguments})
    assert status == 200
    return doc["result"]


def changed_diff(sc: Scenario) -> Any:
    c = sc.claude
    c.prompt("rename it")
    c.edit(sc.proj / "app.py", ONE)
    sc.wait_listed({"app.py": "modified"})
    return sc.open_diff("app.py")


def comment(sc: Scenario, d: Any, text: str) -> str:
    """Comment on the changed line through the page's own op; send the prompt; the thread id."""
    assert d.ctl.doc is not None
    row = next(i for i, r in enumerate(d.ctl.doc.rows) if r.kind == "+")  # a changed line
    d.ctl.ops["comment"]({"req": 1, "startRow": row, "endRow": row, "body": text})
    bar = sc.u3k.ext.get("claude_actions").bar
    assert pump(bar.IsShown, 10)
    prefill = bar.input.GetValue()
    found = re.match(r"Review thread (t[0-9a-f]{8}) about a change in app\.py", prefill)
    assert found, prefill
    assert prefill.rstrip().endswith(text) and "`reply_review_thread`" in prefill
    bar.submit()
    assert pump(lambda: not bar.IsShown(), 10)
    tid = found.group(1)
    assert pump(lambda: any(tid in w and text in w for w in sc.pty.writes), 15), sc.pty.writes
    return found.group(1)


def test_comment_reply_and_resolve(sc: Scenario) -> None:
    d = changed_diff(sc)
    tid = comment(sc, d, "why was this renamed?")
    d.dom.until(THREADS, lambda ts: len(ts) == 1 and "why was this renamed?" in ts[0])
    result = reply(sc, thread_id=tid, text="The old name was misleading.")
    assert result["isError"] is False and tid in result["content"][0]["text"]
    d.dom.until(THREADS, lambda ts: len(ts) == 1 and "The old name was misleading." in ts[0])
    assert "Claude" in d.dom.probe(THREADS)[0]
    # the user replies: a new prompt that carries the thread so far
    d.ctl.ops["reply"]({"req": 2, "thread": tid, "body": "ok, thanks"})
    bar = sc.u3k.ext.get("claude_actions").bar
    assert pump(bar.IsShown, 10)
    assert "The old name was misleading." in bar.input.GetValue()
    bar.submit()
    assert pump(lambda: not bar.IsShown(), 10)
    d.dom.until(THREADS, lambda ts: "ok, thanks" in ts[0])
    d.ctl.ops["resolve"]({"req": 3, "thread": tid, "value": True})
    d.dom.until("document.querySelectorAll('.thread.resolved').length", lambda n: n == 1)
    assert reply(sc, thread_id=tid, text="x")["isError"] is True  # resolved: refused
    d.ctl.ops["resolve"]({"req": 4, "thread": tid, "value": False})
    d.dom.until("document.querySelectorAll('.thread.resolved').length", lambda n: n == 0)


def test_a_wrong_thread_id_is_refused_and_changes_nothing(sc: Scenario) -> None:
    d = changed_diff(sc)
    result = reply(sc, thread_id="tffffffff", text="x")
    assert result["isError"] is True and "Unknown or expired" in result["content"][0]["text"]
    assert d.dom.probe(THREADS) == []


def test_the_older_tool_name_answers_a_thread(sc: Scenario) -> None:
    d = changed_diff(sc)
    tid = comment(sc, d, "what does this do?")
    result = reply(sc, "answer_review_question", question_id=tid, answer="It renames.")
    assert result["isError"] is False
    d.dom.until(THREADS, lambda ts: len(ts) == 1 and "It renames." in ts[0])


def test_without_a_claude_code_terminal_a_comment_is_refused_with_a_reason(sc: Scenario) -> None:
    changed_diff(sc)
    sc.u3k.ext.get("claude_targets").remove(sc.t.id)
    sc.u3k.run_command("review.comment_lines")  # runs, and says why it does nothing
    sc.wait_said("Claude Code terminal")
    assert not sc.u3k.ext.get("claude_actions").bar.IsShown()


def test_a_reply_in_a_resolved_thread_reopens_it_and_the_answer_is_kept(sc: Scenario) -> None:
    d = changed_diff(sc)
    tid = comment(sc, d, "why was this renamed?")
    d.dom.until(THREADS, lambda ts: len(ts) == 1)
    d.ctl.ops["resolve"]({"req": 2, "thread": tid, "value": True})
    d.dom.until("document.querySelectorAll('.thread.resolved').length", lambda n: n == 1)
    d.ctl.ops["reply"]({"req": 3, "thread": tid, "body": "one more thing"})
    bar = sc.u3k.ext.get("claude_actions").bar
    assert pump(bar.IsShown, 10)
    bar.submit()
    assert pump(lambda: not bar.IsShown(), 10)
    d.dom.until("document.querySelectorAll('.thread.resolved').length", lambda n: n == 0)
    result = reply(sc, thread_id=tid, text="Because it was misleading.")
    assert result["isError"] is False
    d.dom.until(THREADS, lambda ts: len(ts) == 1 and "Because it was misleading." in ts[0])
