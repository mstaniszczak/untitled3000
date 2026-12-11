"""The complexity badge in a real window (``gui``; written for CI, not run locally): a fake
Claude Code session makes a Python function much more complex, the Agent changes diff tab
shows ``util: 1 → 6`` on the hunk with the explanation in its tooltip, and the setting
``review.complexity_min_increase`` switches it off live."""

from __future__ import annotations

import pytest

from tests.ui.conftest import pump
from tests.ui.test_agent_scenarios_ui import Scenario, sc  # noqa: F401  (the fixture)
from untitled3000.core.settings import parse_settings_object

pytestmark = [pytest.mark.gui, pytest.mark.needs_webview]

BRANCHY = (
    "def util(a):\n"
    + "".join(f"    if a == {i}:\n        return {i}\n" for i in range(5))
    + "    return 1\n"
)
BADGE = "document.querySelector('.rv-b.k-complexity')"
COUNT = "document.querySelectorAll('.rv-b.k-complexity').length"


def test_the_badge_shows_the_rise_and_the_setting_switches_it_off(sc: Scenario) -> None:  # noqa: F811
    c = sc.claude
    c.prompt("make util smarter")
    c.edit(sc.proj / "util.py", BRANCHY)
    sc.wait_listed({"util.py": "modified"})
    diff = sc.open_diff("util.py")
    diff.dom.until(f"!!{BADGE}", lambda v: v is True)
    assert diff.dom.probe(f"{BADGE}.textContent") == "util: 1 → 6"
    assert "Cyclomatic complexity" in diff.dom.probe(f"{BADGE}.title")
    # a complexity badge never folds the hunk
    assert diff.dom.probe("document.querySelectorAll('.rv-folded').length") == 0
    # 0 switches the feature off: the open tab asks again and the badge goes
    sc.u3k.app.settings.set_layer(
        "project", parse_settings_object({"review": {"complexity_min_increase": 0}})
    )
    diff.dom.until(COUNT, lambda n: n == 0)
    # back to the default brings it back
    sc.u3k.app.settings.set_layer("project", parse_settings_object({}))
    diff.dom.until(COUNT, lambda n: n == 1)


def test_a_small_rise_has_no_badge(sc: Scenario) -> None:  # noqa: F811
    c = sc.claude
    c.prompt("tweak util")
    c.edit(sc.proj / "util.py", "def util(a):\n    if a:\n        return 1\n    return 2\n")
    sc.wait_listed({"util.py": "modified"})
    diff = sc.open_diff("util.py")
    assert pump(lambda: diff.changed_texts() != [], 15)
    diff.dom.until("document.querySelectorAll('.rv-b').length", lambda n: n >= 1)  # risk's
    assert diff.dom.probe(COUNT) == 0
    sc.u3k.app.settings.set_layer(
        "project", parse_settings_object({"review": {"complexity_min_increase": 1}})
    )
    diff.dom.until(COUNT, lambda n: n == 1)  # +1 is a rise when the limit is 1
