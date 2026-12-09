"""Review requests waiting for me (services/forge/reviews.py): the definition per host, the
GitHub search / GitLab reviewer + approval checks against the fake gh / glab, conditional
requests (ETag → 304), back-off, interval, discovery of the logged-in hosts, sorting."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from forge_helpers import run

from untitled3000.services.forge import ForgeSettings, settings_from
from untitled3000.services.forge.errors import ForgeError, ForgeTimeout
from untitled3000.services.forge.fake import (
    FakeForgeCli,
    gl_approvals,
    gl_mr,
    gl_reviewer,
    inbox_pr_node,
    inbox_search,
    pr_node,
)
from untitled3000.services.forge.github import parse_pull_request
from untitled3000.services.forge.reviews import (
    GITLAB_REVALIDATE,
    MAX_BACKOFF,
    InboxSnapshot,
    ReviewInbox,
    WaitingReview,
    backoff_delay,
    describe,
    github_waiting,
    gitlab_is_waiting,
    gitlab_needs_approvals,
    gitlab_reviewer_state,
    gitlab_waiting,
    is_network_error,
    merge_items,
    new_items,
    poll_interval,
)
from untitled3000.services.forge.runner import (
    ForgeCli,
    parse_auth_hosts_text,
    parse_include,
    retry_after,
)

HEAD = "a" * 40
OLD = "c" * 40
GL_LIST = (
    "merge_requests?scope=all&state=opened&reviewer_username=alice&per_page=100"
    "&order_by=updated_at&sort=desc"
)
GL_MR = "projects/42/merge_requests"


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def inbox(
    gh: FakeForgeCli | None = None,
    gl: FakeForgeCli | None = None,
    clock: Clock | None = None,
    **settings: Any,
) -> ReviewInbox:
    missing = "C:\\nowhere\\none.exe"
    return ReviewInbox(
        ForgeCli("gh", missing, argv=gh.argv if gh else None),
        ForgeCli("glab", missing, argv=gl.argv if gl else None),
        ForgeSettings(**settings),
        clock=clock or Clock(),
    )


# ----------------------------------------------------------------------------- GitHub rule


def gh(node: dict[str, Any], *, teams: bool = True) -> WaitingReview | None:
    return github_waiting(node, "alice", host="github.com", team_requests=teams)


def test_github_personal_request_is_waiting() -> None:
    w = gh(inbox_pr_node(7, users=("alice",), title="Fix it", author="bob"))
    assert w is not None
    assert (w.provider, w.host, w.repo, w.number, w.ref) == (
        "github",
        "github.com",
        "acme/widgets",
        7,
        "#7",
    )
    assert (w.title, w.author, w.reason, w.head_sha) == ("Fix it", "bob", "requested", HEAD)
    assert w.url == "https://github.com/acme/widgets/pull/7"
    assert w.updated == datetime(2026, 11, 27, 18, 37, 57, tzinfo=UTC)


def test_github_re_request_counts_even_at_the_same_head() -> None:
    # GitHub drops a personal request on review: one that is there again was re-requested
    node = inbox_pr_node(7, users=("Alice",), reviews=(("alice", "APPROVED", HEAD),))
    w = gh(node)
    assert w is not None and w.reason == "re-requested"


def test_github_team_request_dropped_when_my_review_is_at_head() -> None:
    reviewed = inbox_pr_node(1, teams=("backend",), reviews=(("alice", "COMMENTED", HEAD),))
    assert gh(reviewed) is None
    newer = inbox_pr_node(2, teams=("backend",), reviews=(("alice", "APPROVED", OLD),))
    w = gh(newer)
    assert w is not None and w.reason == "team backend (new commits)"
    fresh = gh(inbox_pr_node(3, teams=("backend",)))
    assert fresh is not None and fresh.reason == "team backend"


def test_github_dismissed_or_pending_review_is_no_current_review() -> None:
    for state in ("DISMISSED", "PENDING"):
        node = inbox_pr_node(1, teams=("backend",), reviews=(("alice", state, HEAD),))
        assert gh(node) is not None, state
    other = inbox_pr_node(1, teams=("backend",), reviews=(("carol", "APPROVED", HEAD),))
    assert gh(other) is not None  # someone else's review does not count


def test_github_personal_only_setting_and_stale_search_results() -> None:
    assert gh(inbox_pr_node(1, teams=("backend",)), teams=False) is None
    assert gh(inbox_pr_node(1, users=("alice",)), teams=False) is not None
    assert gh(inbox_pr_node(1)) is None  # nothing requested any more (search index lag)
    assert gh(inbox_pr_node(1, users=("alice",), state="CLOSED")) is None
    assert gh(inbox_pr_node(1, users=("bob",))) is None


# ----------------------------------------------------------------------------- GitLab rule


@pytest.mark.parametrize(
    ("state", "approved", "waiting", "reason"),
    [
        ("unreviewed", False, True, "requested"),
        ("unreviewed", True, True, "re-requested"),  # re-request after an approval
        ("review_started", None, True, "requested"),
        ("unapproved", False, True, "requested"),
        ("reviewed", False, False, ""),
        ("requested_changes", None, False, ""),
        ("approved", True, False, ""),
        ("approved", None, False, ""),
        ("approved", False, True, "approval reset"),
        (None, False, True, "requested"),  # older GitLab: approvals only
        (None, None, True, "requested"),
        (None, True, False, ""),
        ("some_future_state", True, False, ""),
    ],
)
def test_gitlab_rule(state: str | None, approved: bool | None, waiting: bool, reason: str) -> None:
    assert gitlab_is_waiting(state, approved) == (waiting, reason)


def test_gitlab_approvals_are_needed_only_when_the_state_does_not_decide() -> None:
    assert [gitlab_needs_approvals(s) for s in (None, "approved", "x")] == [True, True, True]
    for s in ("unreviewed", "review_started", "unapproved", "reviewed", "requested_changes"):
        assert not gitlab_needs_approvals(s)


def test_gitlab_merge_request_fields() -> None:
    mr = gl_mr(5, reviewers=("bob", "alice"), path="grp/sub/proj", title="Draft it", draft=True)
    w = gitlab_waiting(mr, "ALICE", host="git.example.com", state="unreviewed", approved=None)
    assert w is not None
    assert (w.provider, w.repo, w.number, w.ref, w.draft, w.project_id) == (
        "gitlab",
        "grp/sub/proj",
        5,
        "!5",
        True,
        42,
    )
    assert w.in_repo("gitlab", "GIT.example.com", "Grp/Sub/Proj")
    assert not w.in_repo("github", "git.example.com", "grp/sub/proj")
    assert gitlab_waiting(mr, "carol", host="h", state=None, approved=None) is None
    closed = gl_mr(5, reviewers=("alice",), state="merged")
    assert gitlab_waiting(closed, "alice", host="h", state=None, approved=None) is None
    reviewers = [gl_reviewer("bob", "approved"), gl_reviewer("Alice", "requested_changes")]
    assert gitlab_reviewer_state(reviewers, "alice") == "requested_changes"
    assert gitlab_reviewer_state([gl_reviewer("alice", None)], "alice") is None
    assert gitlab_reviewer_state({"message": "x"}, "alice") is None


# ----------------------------------------------------------------------------- timing


def test_interval_minimum_and_off() -> None:
    assert poll_interval(300) == 300.0
    assert poll_interval(5) == 60.0
    assert poll_interval(0) is None and poll_interval(-1) is None and poll_interval(None) is None
    s = settings_from(lambda k, d: d)
    assert (s.review_poll_seconds, s.review_team_requests, s.review_notify) == (300, True, "off")
    bad = settings_from(lambda k, d: "loud" if k == "forge.review_notify" else d)
    assert bad.review_notify == "off"


def test_backoff_doubles_up_to_the_cap_and_respects_retry_after() -> None:
    assert [backoff_delay(300, n) for n in range(5)] == [300, 600, 1200, 2400, MAX_BACKOFF]
    assert backoff_delay(300, 40) == MAX_BACKOFF
    assert backoff_delay(7200, 3) == 7200  # an interval longer than the cap stays
    assert backoff_delay(300, 1, retry_after=5000) == 5000


def test_include_headers_and_retry_after() -> None:
    status, headers, body = parse_include(
        'HTTP/2.0 200 OK\r\nEtag: W/"e1"\r\nX-Total: 3\r\n\r\n[{"id": 1}]'
    )
    assert (status, headers["etag"], headers["x-total"], body) == (
        200,
        'W/"e1"',
        "3",
        '[{"id": 1}]',
    )
    assert parse_include("HTTP/2.0 304 Not Modified\nEtag: x\n\n") == (304, {"etag": "x"}, "")
    assert parse_include('{"a": 1}') == (None, {}, '{"a": 1}')
    assert retry_after({"retry-after": "120"}, 0) == 120
    assert retry_after({"x-ratelimit-remaining": "0", "x-ratelimit-reset": "1060"}, 1000) == 60
    assert retry_after({"ratelimit-remaining": "0", "ratelimit-reset": "1030"}, 1000) == 30
    assert retry_after({"x-ratelimit-remaining": "5", "x-ratelimit-reset": "1060"}, 1000) is None


def test_glab_auth_status_text_lists_every_host() -> None:
    text = (
        "gitlab.com\n"
        "  \u2713 Logged in to gitlab.com as marcin.s (/home/me/.config/glab-cli/config.yml)\n"
        "  \u2713 Git operations for gitlab.com configured to use https protocol.\n"
        "git.example.com:8443\n"
        "  x git.example.com:8443: API call failed: 401 Unauthorized\n"
    )
    hosts = parse_auth_hosts_text("glab", text)
    assert [(h.host, h.logged_in, h.user) for h in hosts] == [
        ("gitlab.com", True, "marcin.s"),
        ("git.example.com:8443", False, None),
    ]


def test_network_errors_are_offline() -> None:
    err = ForgeError(("gh",), 1, b"", b"error connecting to api.github.com", tool="gh")
    assert is_network_error(err)
    assert is_network_error(ForgeTimeout(("gh",), 60, tool="gh"))
    assert not is_network_error(ForgeError(("gh",), 1, b"", b"x (HTTP 500)", tool="gh", status=500))


# ----------------------------------------------------------------------------- GitHub poll


def test_github_poll_one_search_for_every_repository(gh_fake: FakeForgeCli) -> None:
    gh_fake.graphql(
        "ForgeReviewInbox",
        inbox_search(
            inbox_pr_node(3, repo="acme/widgets", users=("alice",), updated="2026-11-20T10:00:00Z"),
            inbox_pr_node(9, repo="other/tool", teams=("core",), updated="2026-11-27T10:00:00Z"),
            inbox_pr_node(
                4, repo="acme/widgets", teams=("core",), reviews=(("alice", "APPROVED", HEAD),)
            ),
        ),
    )
    snap = run(inbox(gh_fake).poll())
    assert [(w.repo, w.number) for w in snap.items] == [("other/tool", 9), ("acme/widgets", 3)]
    (call,) = gh_fake.calls("graphql ForgeReviewInbox")
    q = call["vars"]["query"]
    assert "is:pr is:open review-requested:@me" in q and "archived:false" in q
    assert call["host"] == "github.com"
    assert [(s.tool, s.host, s.viewer, s.ok, s.count) for s in snap.sources] == [
        ("gh", "github.com", "alice", True, 2)
    ]
    assert [w.number for w in snap.for_repo("github", "github.com", "ACME/Widgets")] == [3]
    assert describe(snap) == "gh alice@github.com: 2"


def test_github_personal_only_query_and_pages(gh_fake: FakeForgeCli) -> None:
    gh_fake.graphql(
        "ForgeReviewInbox",
        inbox_search(inbox_pr_node(1, users=("alice",)), cursor="C1"),
        vars={"after": None},
    )
    gh_fake.graphql(
        "ForgeReviewInbox", inbox_search(inbox_pr_node(2, users=("alice",))), vars={"after": "C1"}
    )
    snap = run(inbox(gh_fake, review_team_requests=False).poll())
    assert sorted(w.number for w in snap.items) == [1, 2]
    calls = gh_fake.calls("graphql ForgeReviewInbox")
    assert [c["vars"]["after"] for c in calls] == [None, "C1"]
    assert "user-review-requested:@me" in calls[0]["vars"]["query"]


def test_github_failures_back_off_and_keep_the_last_items(gh_fake: FakeForgeCli) -> None:
    clock = Clock()
    ib = inbox(gh_fake, clock=clock, review_poll_seconds=300)
    gh_fake.graphql("ForgeReviewInbox", inbox_search(inbox_pr_node(1, users=("alice",))))
    first = run(ib.poll())
    assert first.count == 1
    gh_fake.graphql(
        "ForgeReviewInbox",
        None,
        errors=[{"type": "RATE_LIMITED", "message": "API rate limit exceeded"}],
    )
    clock.t += 300
    snap = run(ib.poll())
    assert snap.count == 1  # the last good answer stays
    (src,) = snap.sources
    assert (src.ok, src.error, src.retry_in) == (False, "rate limited", 600)
    n = len(gh_fake.calls("graphql ForgeReviewInbox"))
    clock.t += 300
    run(ib.poll())  # still in back-off: no call
    assert len(gh_fake.calls("graphql ForgeReviewInbox")) == n
    clock.t += 300
    snap = run(ib.poll())  # due again, fails again: 1200 s
    assert snap.sources[0].retry_in == 1200
    assert len(gh_fake.calls("graphql ForgeReviewInbox")) == n + 1
    gh_fake.graphql("ForgeReviewInbox", inbox_search())
    snap = run(ib.poll(force=True))  # a manual refresh ignores the back-off
    assert snap.count == 0 and snap.sources[0].ok and snap.sources[0].retry_in is None


def test_offline_is_reported(gh_fake: FakeForgeCli) -> None:
    gh_fake.route(
        "graphql ForgeReviewInbox",
        {"text": "", "stderr": "error connecting to api.github.com\n", "rc": 1},
    )
    snap = run(inbox(gh_fake).poll())
    assert snap.offline and snap.sources[0].error == "offline"
    assert "offline, retry in" in describe(snap)


# ----------------------------------------------------------------------------- GitLab poll


def gitlab_routes(fake: FakeForgeCli) -> None:
    fake.rest("GET", "user", {"username": "alice", "id": 11})
    fake.rest(
        "GET",
        GL_LIST,
        [
            gl_mr(1, reviewers=("alice",), title="Waiting"),
            gl_mr(2, reviewers=("alice",), title="Approved"),
            gl_mr(3, reviewers=("alice",), title="Reviewed"),
            gl_mr(4, reviewers=("alice",), title="Old GitLab"),
        ],
        etag='W/"list1"',
    )
    fake.rest("GET", f"{GL_MR}/1/reviewers", [gl_reviewer("alice", "unreviewed")], etag='W/"r1"')
    fake.rest("GET", f"{GL_MR}/2/reviewers", [gl_reviewer("alice", "approved")], etag='W/"r2"')
    fake.rest("GET", f"{GL_MR}/2/approvals", gl_approvals("alice"), etag='W/"a2"')
    fake.rest("GET", f"{GL_MR}/3/reviewers", [gl_reviewer("alice", "reviewed")], etag='W/"r3"')
    fake.rest("GET", f"{GL_MR}/4/reviewers", {"message": "404 Not found"}, status=404)
    fake.rest("GET", f"{GL_MR}/4/approvals", gl_approvals("bob"), etag='W/"a4"')


def test_gitlab_poll_reviewer_state_and_approvals(gl_fake: FakeForgeCli) -> None:
    gitlab_routes(gl_fake)
    snap = run(inbox(gl=gl_fake).poll())
    assert sorted((w.number, w.reason) for w in snap.items) == [(1, "requested"), (4, "requested")]
    assert {w.repo for w in snap.items} == {"acme/tools/widgets"}
    keys = [c["key"] for c in gl_fake.calls("GET")]
    # approvals only where the state does not decide (approved / no state)
    assert f"GET {GL_MR}/1/approvals" not in keys and f"GET {GL_MR}/3/approvals" not in keys
    assert f"GET {GL_MR}/2/approvals" in keys and f"GET {GL_MR}/4/approvals" in keys
    (lst,) = gl_fake.calls(f"GET {GL_LIST}")
    assert "--include" in lst["argv"] and lst["host"] == "gitlab.com"
    assert not any(h.lower().startswith("if-none-match") for h in lst["headers"])


def test_gitlab_second_poll_is_conditional(gl_fake: FakeForgeCli) -> None:
    gitlab_routes(gl_fake)
    clock = Clock()
    ib = inbox(gl=gl_fake, clock=clock)
    first = run(ib.poll())
    gl_fake.clear_calls()
    clock.t += 300
    second = run(ib.poll())
    assert second.keys() == first.keys()
    calls = {c["key"]: c for c in gl_fake.calls("GET")}
    assert "GET user" not in calls  # the viewer is cached
    assert 'If-None-Match: W/"list1"' in calls[f"GET {GL_LIST}"]["headers"]  # → 304
    # unchanged merge requests (same updated_at / sha): their details are not asked again
    assert list(calls) == [f"GET {GL_LIST}"]

    # after GITLAB_REVALIDATE they are, conditionally
    gl_fake.clear_calls()
    clock.t += GITLAB_REVALIDATE
    run(ib.poll())
    calls = {c["key"]: c for c in gl_fake.calls("GET")}
    assert 'If-None-Match: W/"r1"' in calls[f"GET {GL_MR}/1/reviewers"]["headers"]
    assert 'If-None-Match: W/"a2"' in calls[f"GET {GL_MR}/2/approvals"]["headers"]
    assert f"GET {GL_MR}/4/reviewers" not in calls  # no states on this GitLab: not asked again
    assert f"GET {GL_MR}/4/approvals" in calls

    # MR 2: a push reset the approval (reviewer state still "approved"); the list changes
    pushed = gl_mr(2, reviewers=("alice",), title="Approved", head_sha="d" * 40)
    gl_fake.rest(
        "GET",
        GL_LIST,
        [
            gl_mr(1, reviewers=("alice",), title="Waiting"),
            pushed,
            gl_mr(3, reviewers=("alice",), title="Reviewed"),
            gl_mr(4, reviewers=("alice",), title="Old GitLab"),
        ],
        etag='W/"list2"',
    )
    gl_fake.rest("GET", f"{GL_MR}/2/approvals", gl_approvals(), etag='W/"a2b"')
    gl_fake.clear_calls()
    clock.t += 300
    third = run(ib.poll())
    assert {c["key"] for c in gl_fake.calls("GET")} == {
        f"GET {GL_LIST}",
        f"GET {GL_MR}/2/reviewers",
        f"GET {GL_MR}/2/approvals",
    }
    assert sorted((w.number, w.reason) for w in third.items) == [
        (1, "requested"),
        (2, "approval reset"),
        (4, "requested"),
    ]
    assert [w.number for w in new_items(second, third)] == [2]


def test_gitlab_list_failure_backs_off(gl_fake: FakeForgeCli) -> None:
    gl_fake.rest("GET", "user", {"username": "alice"})
    gl_fake.rest(
        "GET",
        GL_LIST,
        {"message": "429 Too Many Requests"},
        status=429,
        headers={"Retry-After": "900"},
    )
    snap = run(inbox(gl=gl_fake).poll())
    (src,) = snap.sources
    assert (src.ok, src.error, src.retry_in) == (False, "rate limited", 900)


# ----------------------------------------------------------------------------- discovery


def test_hosts_come_from_the_cli_logins(gh_fake: FakeForgeCli, tmp_path: Path) -> None:
    gh_fake.login("ghe.example.com", "alice-ent")
    gh_fake.graphql("ForgeReviewInbox", inbox_search(viewer="alice"))
    gl = (
        FakeForgeCli(tmp_path / "gl2", "glab")
        .login("gitlab.com", "al")
        .login("git.example.com", "al")
    )
    gl.rest("GET", "user", {"username": "al"})
    gl.rest("GET", GL_LIST.replace("alice", "al"), [])
    ib = inbox(gh_fake, gl)
    snap = run(ib.poll())
    assert sorted((t, h) for t, h, _ in ib.sources) == [
        ("gh", "ghe.example.com"),
        ("gh", "github.com"),
        ("glab", "git.example.com"),
        ("glab", "gitlab.com"),
    ]
    assert sorted(c["host"] for c in gh_fake.calls("graphql ForgeReviewInbox")) == [
        "ghe.example.com",
        "github.com",
    ]
    assert all(s.ok for s in snap.sources)


def test_missing_or_logged_out_cli_is_not_polled(tmp_path: Path) -> None:
    snap = run(inbox().poll())
    assert snap.sources == () and snap.hint == "gh and glab not found"
    out = FakeForgeCli(tmp_path / "gh-out", "gh")  # installed, nobody logged in
    ib = inbox(out)
    snap = run(ib.poll())
    assert snap.sources == () and "gh auth login" in snap.hint
    assert out.calls("graphql") == []
    assert describe(snap) == snap.hint
    n = len(out.calls())
    run(ib.poll())  # no hosts: nothing runs again until rediscover()
    assert len(out.calls()) == n
    out.login("github.com", "alice")
    out.graphql("ForgeReviewInbox", inbox_search())
    ib.rediscover()
    assert run(ib.poll()).sources[0].ok


def test_wsl_roots_trigger_discovery() -> None:
    ib = inbox()
    run(ib.poll())
    ib.set_roots(["C:\\work\\x"])
    assert not ib._discovery_due(ib.clock())  # pyright: ignore[reportPrivateUsage]
    ib.set_roots(["\\\\wsl.localhost\\Ubuntu\\home\\me\\p"])
    assert ib._discovery_due(ib.clock())  # pyright: ignore[reportPrivateUsage]


# ----------------------------------------------------------------------------- sorting


def test_merge_items_puts_waiting_ones_first() -> None:
    rows = [parse_pull_request(pr_node(n)) for n in (5, 4, 3, 2)]
    waiting = [
        WaitingReview("github", "github.com", "acme/widgets", 3, "Three", "u3"),
        WaitingReview("github", "github.com", "acme/widgets", 9, "Nine", "u9"),
    ]
    merged, numbers = merge_items(rows, waiting, add_missing=False)
    assert [c.number for c in merged] == [3, 5, 4, 2] and numbers == {3, 9}
    merged, _ = merge_items(rows, waiting, add_missing=True)
    assert [c.number for c in merged] == [3, 9, 5, 4, 2]
    assert merged[1].title == "Nine" and merged[1].state == "open"


def test_new_items_needs_a_previous_snapshot() -> None:
    a = WaitingReview("github", "github.com", "x/y", 1, "a", "u")
    b = WaitingReview("gitlab", "gitlab.com", "x/y", 1, "b", "u")
    assert new_items(None, InboxSnapshot((a,))) == []
    assert new_items(InboxSnapshot((a,)), InboxSnapshot((a, b))) == [b]


def test_a_repository_in_an_unseen_wsl_distribution_is_new() -> None:
    """A repository inside a WSL distribution the inbox has not looked at yet is "new" —
    the window then polls at once instead of waiting minutes for a glab installed only
    inside WSL to be found."""
    box = inbox()
    unc = r"\\wsl.localhost\Ubuntu-22.04\home\me\orders"
    assert box.is_new_distribution(unc)
    assert not box.is_new_distribution(r"D:\work\shop")  # not inside WSL
    box.set_roots([unc])
    assert not box.is_new_distribution(r"\\wsl$\ubuntu-22.04\home\me\other")  # same distro
    assert box.is_new_distribution(r"\\wsl.localhost\Debian\home\me\x")
