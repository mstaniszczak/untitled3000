"""Who may approve: ``approval_blocker`` (the Submit Review dialog and the refusal message) and
what GitHub tells in advance (``viewerDidAuthor`` / ``viewerLatestReview``)."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest
from tests.fake_forge import pr_node

from untitled3000.services.forge import ChangeRequest
from untitled3000.services.forge.approval import approval_blocker
from untitled3000.services.forge.github import parse_pull_request


def _cr(provider: Any = "gitlab", **kw: Any) -> ChangeRequest:
    return ChangeRequest(provider=provider, number=3, title="t", state="open", url="", **kw)


@pytest.mark.parametrize(
    ("kw", "reason"),
    [
        ({}, ""),  # nothing known: the host decides
        ({"viewer_can_approve": True}, ""),
        ({"viewer_can_approve": False, "viewer_is_author": True}, "author of this merge request"),
        (
            {"viewer_can_approve": False, "viewer_is_author": False, "viewer_has_approved": True},
            "already approved",
        ),
        (
            {"viewer_can_approve": False, "viewer_is_author": False},
            "not among the eligible approvers",
        ),
        ({"viewer_can_approve": False}, "GitLab does not let you approve this merge request"),
        ({"viewer_is_author": True}, ""),  # some projects let authors approve
        ({"state": "merged"}, "is merged"),
    ],
)
def test_blocker_gitlab(kw: dict[str, Any], reason: str) -> None:
    got = approval_blocker(replace(_cr(), **kw))
    assert (reason in got) if reason else (got == "")


def test_github_allows_approving_again_but_not_your_own() -> None:
    again = _cr("github", viewer_can_approve=True, viewer_has_approved=True)
    assert approval_blocker(again) == ""
    own = _cr("github", viewer_can_approve=False, viewer_is_author=True)
    assert approval_blocker(own) == "You are the author of this pull request"


def test_github_node_tells_author_and_latest_review() -> None:
    node = pr_node(7)
    node["viewerDidAuthor"] = True
    cr = parse_pull_request(node)
    assert (cr.viewer_is_author, cr.viewer_can_approve, cr.viewer_has_approved) == (
        True,
        False,
        False,
    )
    node = pr_node(7)
    node["viewerDidAuthor"] = False
    node["viewerLatestReview"] = {"state": "APPROVED"}
    cr = parse_pull_request(node)
    assert (cr.viewer_is_author, cr.viewer_can_approve, cr.viewer_has_approved) == (
        False,
        True,
        True,
    )


def test_github_node_without_viewer_fields_is_unknown() -> None:
    cr = parse_pull_request(pr_node(7))
    assert (cr.viewer_is_author, cr.viewer_can_approve, cr.viewer_has_approved) == (None,) * 3
