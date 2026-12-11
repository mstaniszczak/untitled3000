"""tools/sign_code.py: the maintainer's helper that hands the SimplySign code to a release run.

``gh`` is replaced by a scripted fake; nothing touches GitHub.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
REPO = "owner/app"
RUN = 4242


@pytest.fixture(scope="module")
def sc() -> ModuleType:
    spec = importlib.util.spec_from_file_location("sign_code", ROOT / "tools" / "sign_code.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod  # dataclasses look the module up
    spec.loader.exec_module(mod)
    return mod


def job(
    steps: list[tuple[str, str, str | None]],
    *,
    status: str = "in_progress",
    conclusion: str | None = None,
    name: str = "Windows x64 (sign, zip, installer)",
) -> dict[str, Any]:
    return {
        "name": name,
        "status": status,
        "conclusion": conclusion,
        "steps": [{"name": n, "status": s, "conclusion": c} for n, s, c in steps],
    }


LOGIN = "Log in to SimplySign (waits for the maintainer's one-time code)"


class FakeGh:
    """Answers ``gh api`` paths from queues; records every call."""

    def __init__(
        self,
        *,
        jobs: list[list[dict[str, Any]]],
        pending: list[Any] | None = None,
        runs: list[dict[str, Any]] | None = None,
    ) -> None:
        self.jobs = jobs  # one entry per jobs request; the last one repeats
        self.pending = pending or [[]]
        self.runs = runs or []
        self.actor = "me"
        self.calls: list[list[str]] = []

    def __call__(self, args: Sequence[str]) -> str:
        args = list(args)
        self.calls.append(args)
        if args[0] == "variable":
            return ""
        path = args[3]
        if path.endswith("/jobs?per_page=50"):
            answer = self.jobs.pop(0) if len(self.jobs) > 1 else self.jobs[0]
            return json.dumps({"jobs": answer})
        if path.endswith("/pending_deployments") and args[2] == "GET":
            answer = self.pending.pop(0) if len(self.pending) > 1 else self.pending[0]
            return json.dumps(answer)
        if path.endswith("/pending_deployments"):
            return "[]"
        if "/workflows/" in path:
            return json.dumps({"workflow_runs": self.runs})
        if path == "user":
            return json.dumps({"login": "me"})
        if path.endswith(f"/runs/{RUN}"):
            return json.dumps(
                {
                    "id": RUN,
                    "event": "push",
                    "head_branch": "v1.0.0",
                    "head_sha": "abc",
                    "triggering_actor": {"login": self.actor},
                }
            )
        raise AssertionError(args)

    def sent(self) -> list[str]:
        return [c[c.index("--body") + 1] for c in self.calls if c[:2] == ["variable", "set"]]

    def deleted(self) -> bool:
        return any(c[:2] == ["variable", "delete"] for c in self.calls)


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def sleep(self, s: float) -> None:
        self.now += s

    def __call__(self) -> float:
        return self.now


def helper(sc: ModuleType, gh: FakeGh, answers: list[str]) -> tuple[Any, list[str]]:
    said: list[str] = []
    clock = Clock()
    h = sc.Helper(
        gh, REPO, ask=lambda _q: answers.pop(0), say=said.append, sleep=clock.sleep, clock=clock
    )
    return h, said


def test_codes_and_values(sc: ModuleType) -> None:
    assert sc.valid_code(" 123 456 ") == "123456"
    assert sc.valid_code("12345") is None
    assert sc.valid_code("12a456") is None
    assert sc.mailbox_value(RUN, 2, "654321") == "4242.2:654321"


def test_pick_run_takes_the_newest_unfinished(sc: ModuleType) -> None:
    runs = [
        {"id": 1, "status": "completed", "created_at": "2026-12-09T10:00:00Z"},
        {"id": 2, "status": "waiting", "created_at": "2026-12-09T09:00:00Z"},
        {"id": 3, "status": "in_progress", "created_at": "2026-12-09T09:30:00Z"},
    ]
    assert sc.pick_run(runs)["id"] == 3
    assert sc.pick_run(runs[:1]) is None


def test_signing_step_states(sc: ModuleType) -> None:
    assert sc.signing_step([]) is None
    assert (
        sc.signing_step([job([("Build", "in_progress", None)], name="Windows x64 (app)")]) is None
    )
    assert sc.signing_step([job([(LOGIN, "queued", None)])]) == sc.Step("queued", None)
    # a job that ended before the login step (e.g. an earlier step failed)
    ended = job(
        [("Install SimplySign Desktop", "completed", "failure")],
        status="completed",
        conclusion="failure",
    )
    assert sc.signing_step([ended]) == sc.Step("completed", "failure")


def test_pending_signing_only_for_the_environment(sc: ModuleType) -> None:
    other = {"environment": {"id": 1, "name": "pages"}}
    mine = {"environment": {"id": 2, "name": "code-signing"}, "current_user_can_approve": True}
    assert sc.pending_signing([other]) is None
    assert sc.pending_signing([other, mine]) is mine


def test_happy_path_approves_sends_one_code_and_cleans_up(sc: ModuleType) -> None:
    pending = [
        {"environment": {"id": 77, "name": "code-signing"}, "current_user_can_approve": True}
    ]
    gh = FakeGh(
        jobs=[[], [job([(LOGIN, "in_progress", None)])], [job([(LOGIN, "completed", "success")])]],
        pending=[pending, []],
    )
    h, said = helper(sc, gh, ["y", "123456"])
    assert h.run(RUN, 0) == 0
    assert gh.sent() == ["4242.1:123456"]
    approve = [c for c in gh.calls if c[:3] == ["api", "-X", "POST"]]
    assert (
        len(approve) == 1
        and "environment_ids[]=77" in approve[0]
        and "state=approved" in approve[0]
    )
    assert gh.deleted()
    assert any("Logged in" in s for s in said)


def test_no_login_asks_for_a_fresh_code_with_a_new_sequence(sc: ModuleType) -> None:
    running = [job([(LOGIN, "in_progress", None)])]
    # long enough in progress for the first code to time out, then success
    jobs = [running] * 40 + [[job([(LOGIN, "completed", "success")])]]
    gh = FakeGh(jobs=jobs)
    h, _ = helper(sc, gh, ["111111", "222222"])
    assert h.run(RUN, 0) == 0
    assert gh.sent() == ["4242.1:111111", "4242.2:222222"]


def test_a_failed_login_step_stops_without_more_codes(sc: ModuleType) -> None:
    gh = FakeGh(
        jobs=[[job([(LOGIN, "in_progress", None)])], [job([(LOGIN, "completed", "failure")])]]
    )
    h, said = helper(sc, gh, ["123456", "999999"])
    assert h.run(RUN, 0) == 1
    assert gh.sent() == ["4242.1:123456"]
    assert gh.deleted()
    assert any("failure" in s for s in said)


def test_invalid_input_is_asked_again_and_empty_stops(sc: ModuleType) -> None:
    gh = FakeGh(jobs=[[job([(LOGIN, "in_progress", None)])]])
    h, said = helper(sc, gh, ["12", ""])
    assert h.run(RUN, 0) == 1
    assert gh.sent() == []
    assert gh.deleted()
    assert any("6-8 digits" in s for s in said)


def test_a_job_that_ends_before_the_login_sends_nothing(sc: ModuleType) -> None:
    ended = job(
        [("Install SimplySign Desktop", "completed", "failure")],
        status="completed",
        conclusion="failure",
    )
    gh = FakeGh(jobs=[[ended]])
    h, _ = helper(sc, gh, [])
    assert h.run(RUN, 0) == 1
    assert gh.sent() == []


def test_finds_the_running_release_run(sc: ModuleType) -> None:
    runs = [
        {
            "id": 9,
            "status": "in_progress",
            "created_at": "2026-12-09T09:00:00Z",
            "display_title": "v0.9.0",
        }
    ]
    gh = FakeGh(jobs=[[job([(LOGIN, "completed", "success")])]], runs=runs)
    h, _ = helper(sc, gh, [])
    assert h.find_run(None, 60) == 9


def test_no_run_gives_up_after_the_wait(sc: ModuleType) -> None:
    gh = FakeGh(jobs=[[]], runs=[])
    h, _ = helper(sc, gh, [])
    with pytest.raises(SystemExit):
        h.find_run(None, 30)


def test_declining_the_approval_asks_only_once(sc: ModuleType) -> None:
    pending = [
        {"environment": {"id": 77, "name": "code-signing"}, "current_user_can_approve": True}
    ]
    jobs = [[]] * 5 + [
        [job([(LOGIN, "in_progress", None)])],
        [job([(LOGIN, "completed", "success")])],
    ]
    gh = FakeGh(jobs=jobs, pending=[pending])
    h, _ = helper(sc, gh, ["n", "123456"])
    assert h.run(RUN, 0) == 0
    assert not [c for c in gh.calls if c[:3] == ["api", "-X", "POST"]]


def test_a_run_started_by_someone_else_is_flagged(sc: ModuleType) -> None:
    gh = FakeGh(jobs=[[job([(LOGIN, "completed", "success")])]])
    gh.actor = "stranger"
    h, said = helper(sc, gh, [])
    h.run(RUN, 0)
    assert any("WARNING" in s and "stranger" in s for s in said)
    assert any("event push" in s and "v1.0.0" in s for s in said)


# --- transient GitHub failures ------------------------------------------------------------------


class Flaky:
    """Wraps a FakeGh: the first calls whose args contain ``marker`` raise ``error``."""

    def __init__(
        self, inner: FakeGh, sc: ModuleType, marker: str, times: int, *, kind: str = "5xx"
    ):
        self.inner = inner
        self.marker = marker
        self.times = times
        self.error = sc.GhError(
            "gh api …: gh: Bad Gateway (HTTP 502)"
            if kind == "5xx"
            else "gh api …: gh: Not Found (HTTP 404)",
            transient=sc.is_transient("Bad Gateway (HTTP 502)" if kind == "5xx" else "HTTP 404"),
        )
        self.failed = 0
        self.after_effect: Any = None  # runs when a call fails (the server took it anyway)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)

    def __call__(self, args: Sequence[str]) -> str:
        if any(self.marker in a for a in args) and self.failed < self.times:
            self.failed += 1
            if self.after_effect:
                self.after_effect()
            raise self.error
        return self.inner(args)


def test_error_text_classification(sc: ModuleType) -> None:
    assert sc.is_transient("gh: Bad Gateway (HTTP 502)")
    assert sc.is_transient("Post https://api.github.com: dial tcp: no such host")
    assert sc.is_transient("error connecting to api.github.com")
    assert not sc.is_transient("gh: Not Found (HTTP 404)")
    assert not sc.is_transient("gh: Forbidden (HTTP 403) timed out token")
    assert not sc.is_transient("something else")


def test_a_read_is_repeated_after_a_5xx(sc: ModuleType) -> None:
    gh = FakeGh(
        jobs=[[job([(LOGIN, "in_progress", None)])], [job([(LOGIN, "completed", "success")])]]
    )
    flaky = Flaky(gh, sc, "/jobs?", 2)
    h, said = helper(sc, flaky, ["123456"])  # type: ignore[arg-type]
    assert h.run(RUN, 0) == 0
    assert flaky.failed == 2
    assert sum("hiccup" in s for s in said) >= 2


def test_a_4xx_is_final_at_once(sc: ModuleType) -> None:
    gh = FakeGh(jobs=[[job([(LOGIN, "completed", "success")])]])
    flaky = Flaky(gh, sc, "/jobs?", 5, kind="4xx")
    h, _ = helper(sc, flaky, [])  # type: ignore[arg-type]
    with pytest.raises(sc.GhError):
        h.run(RUN, 0)
    assert flaky.failed == 1
    assert gh.deleted()


def test_retries_are_bounded(sc: ModuleType) -> None:
    gh = FakeGh(jobs=[[job([(LOGIN, "completed", "success")])]])
    flaky = Flaky(gh, sc, "/jobs?", 1000)
    h, _ = helper(sc, flaky, [])  # type: ignore[arg-type]
    with pytest.raises(sc.GhError):
        h.run(RUN, 0)
    assert flaky.failed == len(sc.BACKOFF) + 1
    assert gh.deleted()


PENDING = [{"environment": {"id": 77, "name": "code-signing"}, "current_user_can_approve": True}]


def test_a_502_on_an_approval_that_went_through_is_not_repeated(sc: ModuleType) -> None:
    gh = FakeGh(
        jobs=[[job([(LOGIN, "in_progress", None)])], [job([(LOGIN, "completed", "success")])]],
        pending=[PENDING],
    )
    flaky = Flaky(gh, sc, "state=approved", 1)
    flaky.after_effect = lambda: gh.pending.__setitem__(slice(None), [[]])  # taken anyway
    h, said = helper(sc, flaky, ["y", "123456"])  # type: ignore[arg-type]
    assert h.run(RUN, 0) == 0
    assert flaky.failed == 1
    assert not [c for c in gh.calls if "state=approved" in c]  # never sent a second time
    assert any("Approved" in s for s in said)


def test_a_502_on_an_approval_that_did_not_happen_is_posted_again(sc: ModuleType) -> None:
    gh = FakeGh(
        jobs=[[job([(LOGIN, "in_progress", None)])], [job([(LOGIN, "completed", "success")])]],
        pending=[PENDING, PENDING, PENDING, []],
    )
    flaky = Flaky(gh, sc, "state=approved", 1)
    h, _ = helper(sc, flaky, ["y", "123456"])  # type: ignore[arg-type]
    assert h.run(RUN, 0) == 0
    assert len([c for c in gh.calls if "state=approved" in c]) == 1  # the retry (1st was refused)
    assert flaky.failed == 1


def test_writing_the_code_is_repeated_while_it_is_young(sc: ModuleType) -> None:
    gh = FakeGh(
        jobs=[[job([(LOGIN, "in_progress", None)])], [job([(LOGIN, "completed", "success")])]]
    )
    flaky = Flaky(gh, sc, "set", 1)
    h, _ = helper(sc, flaky, ["123456"])  # type: ignore[arg-type]
    assert h.run(RUN, 0) == 0
    assert gh.sent() == ["4242.1:123456"]
    assert gh.deleted()


def test_an_expired_code_is_never_sent_a_new_one_is_asked(sc: ModuleType) -> None:
    gh = FakeGh(
        jobs=[[job([(LOGIN, "in_progress", None)])], [job([(LOGIN, "completed", "success")])]]
    )
    flaky = Flaky(gh, sc, "set", 4)  # pauses 2 + 5 + 10 s, then 20 s more would pass the age limit
    h, said = helper(sc, flaky, ["111111", "222222"])  # type: ignore[arg-type]
    assert h.run(RUN, 0) == 0
    assert gh.sent() == ["4242.2:222222"]  # the old code never went out after it expired
    assert any("too old" in s for s in said)
    assert gh.deleted()
