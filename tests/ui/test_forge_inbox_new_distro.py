"""The review inbox polls at once when a repository inside a new WSL distribution becomes
usable (its glab may exist only there), not at the next scheduled poll minutes later."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from untitled3000.services.forge.reviews import InboxSnapshot, SourceStatus
from untitled3000.ui.forge.inbox import InboxController


def _controller(snapshot: InboxSnapshot | None, new: bool) -> Any:
    polls: list[bool] = []
    me = SimpleNamespace(
        _started=True,
        snapshot=snapshot,
        active=lambda: True,
        core=SimpleNamespace(is_new_distribution=lambda root: new),
        poll=lambda force=False: polls.append(force),
    )
    return me, polls


GITHUB = SourceStatus("gh", "github.com", "me", "", ok=True)


def test_new_distribution_polls_now() -> None:
    me, polls = _controller(InboxSnapshot(sources=(GITHUB,)), new=True)
    InboxController.logged_in(me, r"\\wsl.localhost\Ubuntu-22.04\home\me\orders")
    assert polls == [False]


def test_known_distribution_waits_for_the_schedule() -> None:
    me, polls = _controller(InboxSnapshot(sources=(GITHUB,)), new=False)
    InboxController.logged_in(me, r"\\wsl.localhost\Ubuntu-22.04\home\me\orders")
    assert polls == []


def test_no_host_polled_yet_forces_a_poll() -> None:
    me, polls = _controller(InboxSnapshot(), new=False)
    InboxController.logged_in(me, None)
    assert polls == [True]
