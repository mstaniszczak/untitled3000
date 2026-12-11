"""The agent's review guide end to end in a real window (``gui``; written for CI, not run
locally): the ``claude`` of a Claude Code terminal calls ``submit_review_guide`` over the
real MCP endpoint with the token the editor gave it; the notes appear on the hunks of the
agent diff tab, the tour appears in the Agent changes list, a click on a step opens the file,
the commands walk the steps, and the setting off closes the endpoint."""

from __future__ import annotations

import http.client
import json
from pathlib import Path
from typing import Any

import pytest

from tests.ui import test_agent_scenarios_ui as agent_scenarios
from tests.ui.conftest import pump
from tests.ui.test_agent_scenarios_ui import ONE, Scenario
from untitled3000.core.paths import path_key

pytestmark = [pytest.mark.gui, pytest.mark.needs_webview]

# the fixture of the agent scenarios (a project with a running Claude Code terminal): pytest
# finds fixtures by module attribute, an imported class alone does not bring it along
sc = agent_scenarios.sc

NOTES = (
    "Array.prototype.map.call(document.querySelectorAll('.rv-notes'),"
    " function (n) { return n.textContent; })"
)
STEPS = (
    "Array.prototype.map.call(document.querySelectorAll('#tour .tour-step'),"
    " function (b) { return b.textContent; })"
)


def mcp(sc: Scenario, method: str, params: dict[str, Any] | None = None) -> tuple[int, Any]:
    """One JSON-RPC request to the terminal's endpoint, as its ``claude`` would send it."""
    bridge = sc.u3k.ext.get("claude_bridge").bridge_of(sc.proj)
    ep = next(iter(bridge.endpoints.values()))
    assert ep.hooks is not None
    c = http.client.HTTPConnection("127.0.0.1", ep.hooks.port, timeout=10)
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
    c.request(
        "POST",
        f"/mcp/{sc.t.id}",
        json.dumps(body),
        {"Authorization": f"Bearer {bridge.hooks_token}", "Content-Type": "application/json"},
    )
    r = c.getresponse()
    text = r.read()
    c.close()
    return r.status, json.loads(text) if text else None


def submit(sc: Scenario, **guide: Any) -> Any:
    status, doc = mcp(sc, "tools/call", {"name": "submit_review_guide", "arguments": guide})
    assert status == 200
    return doc["result"]


GUIDE = {
    "summary": "Changed line 3.",
    "order": [{"path": "app.py", "start": 3, "why": "the only change"}],
    "notes": [{"path": "app.py", "start": 3, "text": "Why: the name was misleading."}],
    "attention": ["Not run."],
}


def test_a_guide_shows_notes_in_the_diff_tab_and_the_tour_opens_the_hunk(sc: Scenario) -> None:
    c = sc.claude
    c.prompt("rename it")
    c.edit(sc.proj / "app.py", ONE)
    sc.wait_listed({"app.py": "modified"})
    result = submit(sc, **GUIDE)
    assert result["isError"] is False and "1 note on 1 file" in result["content"][0]["text"]
    lst = sc.show_list()
    assert pump(lambda: sc.rv.tour_source() is not None, 10)
    lst.until(STEPS, lambda steps: len(steps) == 1 and "app.py:3" in steps[0])
    # the tour step opens the file's diff, with the agent's note under the hunk
    lst.click("#tour .tour-step", 0)
    from untitled3000.ui import diffview

    def tab() -> Any:
        for t in diffview.tabs(sc.u3k):
            if path_key(getattr(t.controller.source, "file", "")) == path_key(sc.proj / "app.py"):
                return t
        return None

    assert pump(lambda: tab() is not None, 20)
    from tests.ui.agent_scenario import Dom

    dom = Dom(tab().page, "the diff of app.py")
    dom.until(NOTES, lambda notes: len(notes) == 1 and "the name was misleading" in notes[0])
    assert "Agent" in dom.probe(NOTES)[0]


def test_the_commands_walk_the_steps(sc: Scenario) -> None:
    c = sc.claude
    c.prompt("go")
    c.edit(sc.proj / "app.py", ONE)
    sc.wait_listed({"app.py": "modified"})
    submit(sc, **GUIDE)
    assert pump(lambda: sc.rv.tour_source() is not None, 10)
    sc.u3k.run_command("review.next_tour_step")
    assert pump(lambda: sc.rv.tour_index == 0, 10)
    sc.u3k.run_command("review.next_tour_step")
    sc.wait_said("no more steps")
    sc.u3k.run_command("review.prev_tour_step")
    sc.wait_said("no more steps")


def test_a_guide_with_a_path_outside_the_project_is_refused(sc: Scenario, tmp_path: Path) -> None:
    result = submit(
        sc, summary="x", notes=[{"path": str(tmp_path / "elsewhere.py"), "start": 1, "text": "t"}]
    )
    assert result["isError"] is True and "outside the project" in result["content"][0]["text"]
    assert sc.rv.tour_source() is None


def test_the_setting_off_stops_the_endpoint(sc: Scenario) -> None:
    from untitled3000.core.settings import parse_settings_object

    assert mcp(sc, "ping")[0] == 200
    sc.u3k.app.settings.set_layer("user", parse_settings_object({"review": {"agent_guide": False}}))
    assert pump(lambda: mcp(sc, "ping")[0] == 404, 10)
