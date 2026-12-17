"""GitHubRepo against the fake gh: parsing real shapes, list / view / create / checkout,
threads, replies, resolve, single and multi-line comments, pending reviews, merge."""

from __future__ import annotations

from pathlib import Path

import pytest
from forge_helpers import Scenario, fixture, init_repo, run, sh
from tests.fake_forge import (
    FakeForgeCli,
    check_run,
    pr_node,
    rest_comment,
    rest_file,
    review_comment_node,
    status_context,
    thread_node,
)

from untitled3000.services.forge import (
    BranchNotPushed,
    DiffPosition,
    ForgeException,
    ForgeRepo,
    ForgeService,
    ForgeUnsupported,
    PendingReview,
)
from untitled3000.services.forge.github import (
    parse_pull_request,
    parse_rest_file,
    parse_thread,
)

REPO_VARS = {"owner": "acme", "name": "widgets"}


def _view(fake: FakeForgeCli, node: dict[str, object]) -> None:
    fake.graphql(
        "ForgePullRequest",
        {"repository": {"pullRequest": node}},
        vars={"number": node["number"]},
    )


def _set_upstream(s: Scenario) -> None:
    sh(s.root, "update-ref", "refs/remotes/origin/feature/frob", "HEAD")
    sh(s.root, "branch", "-q", "--set-upstream-to=origin/feature/frob")


# ----------------------------------------------------------------------------- parsing


def test_parse_real_shapes() -> None:
    view = fixture("gh_pr_view.json")["data"]["repository"]["pullRequest"]
    cr = parse_pull_request(view)
    assert cr.provider == "github" and cr.number == 15178 and cr.state == "open"
    assert cr.ref == "#15178" and cr.is_open and not cr.draft
    assert cr.source_branch == "feature/widget" and cr.target_branch == "trunk"
    assert len(cr.head_sha) == 40 and cr.base_sha == cr.start_sha
    assert cr.created is not None and cr.created.tzinfo is not None
    assert cr.review_decision == "review_required" and cr.mergeable == "mergeable"
    assert cr.merge_status == "BLOCKED" and cr.threads_count == 2
    assert {r.state for r in cr.reviewers} == {"requested", "commented"}
    assert cr.reviews[0].state == "commented"
    assert cr.checks.state == "success" and len(cr.checks.runs) == 3
    run0 = cr.checks.runs[0]
    assert run0.status == "completed" and run0.conclusion == "skipped" and run0.workflow
    assert cr.url == "https://github.com/acme/widgets/pull/15178"
    listed = fixture("gh_pr_list.json")["data"]["repository"]["pullRequests"]["nodes"]
    for node in listed:
        c = parse_pull_request(node)
        assert c.number and c.checks.runs == () and c.reviewers == ()
    threads = fixture("gh_review_threads.json")["data"]["repository"]["pullRequest"]
    parsed = [parse_thread(n) for n in threads["reviewThreads"]["nodes"]]
    assert parsed[0].resolved and not parsed[0].outdated and parsed[0].line == 558
    assert parsed[0].start_line is None  # GitHub sends startLine == line for one line
    assert parsed[1].outdated and parsed[1].line is None and parsed[1].original_line == 653
    assert all(t.commit and len(t.commit) == 40 for t in parsed)
    c0 = parsed[0].comments[0]
    assert c0.database_id and c0.author and not c0.pending and c0.created is not None
    f = parse_rest_file(fixture("gh_pr_files.json")[0])
    assert f.status == "modified" and f.hunks() and f.diff() is not None


def test_parse_checks_statuses_teams_and_reviews() -> None:
    node = pr_node(
        3,
        checks=(
            check_run("lint"),
            check_run("test", "IN_PROGRESS", None),
            check_run("build", "COMPLETED", "FAILURE"),
            status_context("ci/legacy", "PENDING"),
            status_context("ci/ok", "SUCCESS"),
        ),
        rollup="FAILURE",
        review_requests=("carol",),
        team_requests=("core",),
        reviews=(("dave", "APPROVED"), ("erin", "CHANGES_REQUESTED"), ("carol", "COMMENTED")),
        decision="CHANGES_REQUESTED",
        mergeable="CONFLICTING",
        labels=("bug", "ui"),
        draft=True,
        state="MERGED",
    )
    cr = parse_pull_request(node)
    assert cr.checks.state == "failure"
    assert cr.checks.counts == {"success": 2, "pending": 2, "failure": 1}
    legacy = next(r for r in cr.checks.runs if r.name == "ci/legacy")
    assert legacy.status == "in_progress" and legacy.conclusion is None
    states = {r.login: (r.state, r.team) for r in cr.reviewers}
    assert states == {
        "carol": ("requested", False),  # re-requested after commenting
        "core": ("requested", True),
        "dave": ("approved", False),
        "erin": ("changes_requested", False),
    }
    assert cr.review_decision == "changes_requested" and cr.mergeable == "conflicting"
    assert cr.labels == ("bug", "ui") and cr.draft and cr.state == "merged"
    assert parse_pull_request(pr_node(4, rollup=None)).checks.state == "none"


def test_parse_files_statuses() -> None:
    renamed = parse_rest_file(rest_file("new.py", None, status="renamed", previous="old.py"))
    assert renamed.status == "renamed" and renamed.old_path == "old.py" and not renamed.binary
    binary = parse_rest_file(rest_file("img.png", None, status="added"))
    assert binary.binary and binary.patch is None and binary.hunks() == ()
    removed = parse_rest_file(rest_file("gone.py", "@@ -1,1 +0,0 @@\n-x", status="removed"))
    assert removed.status == "deleted" and removed.deletions == 1


# ----------------------------------------------------------------------------- reads


def test_list_open_with_paging(gh_fake: FakeForgeCli, gh_repo: ForgeRepo) -> None:
    gh_fake.graphql(
        "ForgePullRequests",
        {
            "repository": {
                "pullRequests": {
                    "totalCount": 3,
                    "pageInfo": {"hasNextPage": True, "endCursor": "CUR1"},
                    "nodes": [pr_node(1), pr_node(2)],
                }
            }
        },
    )
    page = run(gh_repo.list_change_requests("open", limit=2))
    assert [c.number for c in page.items] == [1, 2]
    assert page.next_cursor == "CUR1" and page.total == 3
    call = gh_fake.calls("graphql ForgePullRequests")[0]
    assert call["vars"] == {**REPO_VARS, "states": ["OPEN"], "first": 2, "after": None}
    assert call["host"] == "github.com"
    run(gh_repo.list_change_requests("all", cursor="CUR1"))
    call = gh_fake.calls("graphql ForgePullRequests")[1]
    assert call["vars"]["states"] == ["OPEN", "CLOSED", "MERGED"]
    assert call["vars"]["after"] == "CUR1" and call["vars"]["first"] == 30


@pytest.mark.parametrize(
    ("filter", "qualifier"),
    [
        ("mine", "author:@me"),
        ("review_requested", "review-requested:@me"),
        ("assigned", "assignee:@me"),
    ],
)
def test_list_search_filters(
    gh_fake: FakeForgeCli, gh_repo: ForgeRepo, filter: str, qualifier: str
) -> None:
    gh_fake.graphql(
        "ForgeSearchPullRequests",
        {
            "search": {
                "issueCount": 1,
                "pageInfo": {"hasNextPage": False, "endCursor": None},
                "nodes": [pr_node(5), {}],
            }
        },
    )
    page = run(gh_repo.list_change_requests(filter))  # type: ignore[arg-type]
    assert [c.number for c in page.items] == [5] and page.next_cursor is None
    q = gh_fake.calls("graphql ForgeSearchPullRequests")[0]["vars"]["query"]
    assert q == f"repo:acme/widgets is:pr is:open {qualifier} sort:updated-desc"


def test_current_branch_pull_request(gh_fake: FakeForgeCli, gh_repo: ForgeRepo) -> None:
    gh_fake.graphql(
        "ForgeBranchPullRequests",
        {
            "repository": {
                "pullRequests": {
                    "nodes": [
                        pr_node(9, state="CLOSED"),
                        pr_node(8, head_owner="someone-else"),
                        pr_node(7),
                    ]
                }
            }
        },
    )
    _view(gh_fake, pr_node(7, review_requests=("bob",)))
    cr = run(gh_repo.current())
    assert cr is not None and cr.number == 7 and cr.reviewers[0].login == "bob"
    assert gh_fake.calls("graphql ForgeBranchPullRequests")[0]["vars"]["branch"] == "feature/frob"


def test_current_none_when_detached_or_missing(
    gh_fake: FakeForgeCli, gh_repo: ForgeRepo, gh_scenario: Scenario
) -> None:
    gh_fake.graphql("ForgeBranchPullRequests", {"repository": {"pullRequests": {"nodes": []}}})
    assert run(gh_repo.current()) is None
    sh(gh_scenario.root, "switch", "-q", "--detach", "HEAD")
    assert run(gh_repo.current()) is None


def test_files_threads_comments(gh_fake: FakeForgeCli, gh_repo: ForgeRepo) -> None:
    cr = parse_pull_request(pr_node(1))
    gh_fake.rest(
        "GET",
        "repos/acme/widgets/pulls/1/files?per_page=100",
        None,
        pages=[[rest_file("a.py")], [rest_file("b.py", None, status="added")]],
    )
    files = run(gh_repo.files(cr))
    assert [f.path for f in files] == ["a.py", "b.py"]
    assert gh_fake.calls("GET repos/acme/widgets/pulls/1/files")[0]["paginate"]
    page1 = {
        "repository": {
            "pullRequest": {
                "reviewThreads": {
                    "pageInfo": {"hasNextPage": True, "endCursor": "T1"},
                    "nodes": [
                        thread_node(
                            "T-range",
                            line=12,
                            start_line=10,
                            start_side="RIGHT",
                            comments=(
                                review_comment_node(
                                    11, body="Better:\n```suggestion\nx = 1\n```\n"
                                ),
                                review_comment_node(12, author="alice", state="PENDING"),
                            ),
                        )
                    ],
                }
            }
        }
    }
    page2 = {
        "repository": {
            "pullRequest": {
                "reviewThreads": {
                    "pageInfo": {"hasNextPage": False, "endCursor": "T2"},
                    "nodes": [
                        thread_node("T-old", line=None, original_line=4, outdated=True, side="LEFT")
                    ],
                }
            }
        }
    }
    gh_fake.graphql("ForgeReviewThreads", page2, vars={"after": "T1"})
    gh_fake.graphql("ForgeReviewThreads", page1, vars={"after": None})
    threads = run(gh_repo.threads(cr))
    assert [t.id for t in threads] == ["T-range", "T-old"]
    rng, old = threads
    assert rng.is_range and (rng.start_line, rng.line, rng.side) == (10, 12, "new")
    assert rng.comments[0].is_suggestion and rng.comments[0].suggestions[0].text == "x = 1"
    assert rng.comments[1].pending and not rng.comments[0].pending
    assert old.outdated and old.side == "old" and old.line is None and old.original_line == 4
    gh_fake.rest(
        "GET",
        "repos/acme/widgets/issues/1/comments?per_page=100",
        [rest_comment(1, body="LGTM"), rest_comment(2, author="bob")],
    )
    comments = run(gh_repo.comments(cr))
    assert [c.kind for c in comments] == ["general", "general"]
    assert comments[0].body == "LGTM" and comments[0].database_id == 1


# ----------------------------------------------------------------------------- create


def _repo_info(fake: FakeForgeCli) -> None:
    fake.graphql("ForgeRepository", {"repository": {"defaultBranchRef": {"name": "main"}}})


def test_create_draft_with_reviewers_and_labels(
    gh_fake: FakeForgeCli, gh_repo: ForgeRepo, gh_scenario: Scenario
) -> None:
    _set_upstream(gh_scenario)
    _repo_info(gh_fake)
    gh_fake.rest("POST", "repos/acme/widgets/pulls", {"number": 7, "id": 1})
    gh_fake.rest("POST", "repos/acme/widgets/pulls/7/requested_reviewers", {})
    gh_fake.rest("POST", "repos/acme/widgets/issues/7/labels", [])
    _view(gh_fake, pr_node(7, draft=True))
    res = run(
        gh_repo.create(
            "  Frobnicate  ",
            "Body *md*",
            draft=True,
            reviewers=["@bob", "acme/core", " "],
            labels=["bug"],
        )
    )
    assert res.change_request.number == 7 and res.change_request.draft and not res.pushed
    assert res.warnings == ()
    (create,) = gh_fake.calls("POST repos/acme/widgets/pulls")[:1]
    assert create["body"] == {
        "title": "Frobnicate",
        "head": "feature/frob",
        "base": "main",
        "body": "Body *md*",
        "draft": True,
    }
    rr = gh_fake.calls("POST repos/acme/widgets/pulls/7/requested_reviewers")[0]
    assert rr["body"] == {"reviewers": ["bob"], "team_reviewers": ["core"]}
    assert gh_fake.calls("POST repos/acme/widgets/issues/7/labels")[0]["body"] == {
        "labels": ["bug"]
    }


def test_create_reports_reviewer_failure_as_warning(
    gh_fake: FakeForgeCli, gh_repo: ForgeRepo, gh_scenario: Scenario
) -> None:
    _set_upstream(gh_scenario)
    gh_fake.rest("POST", "repos/acme/widgets/pulls", {"number": 8})
    gh_fake.rest(
        "POST",
        "repos/acme/widgets/pulls/8/requested_reviewers",
        {"message": "Reviews may only be requested from collaborators."},
        status=422,
    )
    _view(gh_fake, pr_node(8))
    res = run(gh_repo.create("T", base="develop", reviewers=["nobody"]))
    assert res.change_request.number == 8
    assert len(res.warnings) == 1 and "collaborators" in res.warnings[0]
    assert gh_fake.calls("POST repos/acme/widgets/pulls")[0]["body"]["base"] == "develop"
    assert not gh_fake.calls("graphql ForgeRepository")  # base given: no lookup


def test_create_requires_pushed_branch(
    gh_fake: FakeForgeCli, gh_repo: ForgeRepo, gh_scenario: Scenario
) -> None:
    _repo_info(gh_fake)
    with pytest.raises(BranchNotPushed) as ei:
        run(gh_repo.create("T"))
    assert ei.value.reason == "no_upstream" and ei.value.branch == "feature/frob"
    _set_upstream(gh_scenario)
    sh(gh_scenario.root, "commit", "-q", "--allow-empty", "-m", "more")
    with pytest.raises(BranchNotPushed) as ei2:
        run(gh_repo.create("T"))
    assert ei2.value.reason == "ahead" and ei2.value.ahead == 1
    assert "1 commit" in str(ei2.value)
    assert not gh_fake.calls("POST")
    with pytest.raises(ForgeException, match="title"):
        run(gh_repo.create("  "))


def test_create_with_push(
    gh_fake: FakeForgeCli, gh_repo: ForgeRepo, gh_scenario: Scenario, tmp_path: Path
) -> None:
    bare = init_repo(tmp_path / "remote.git", bare=True)
    sh(gh_scenario.root, "remote", "set-url", "--push", "origin", str(bare))
    _repo_info(gh_fake)
    gh_fake.rest("POST", "repos/acme/widgets/pulls", {"number": 9})
    _view(gh_fake, pr_node(9))
    res = run(gh_repo.create("T", push=True))
    assert res.pushed and res.change_request.number == 9
    assert sh(bare, "rev-parse", "refs/heads/feature/frob").strip() == gh_scenario.head
    info = run(gh_repo.branch_info())
    assert info is not None and info.remote == "origin" and info.remote_branch == "feature/frob"
    # the push went through the git runner, so it is in the git command log
    assert any("push" in r.command_line for r in gh_repo.git.runner.log.entries())


def test_create_from_fork_uses_owner_prefix(
    gh_fake: FakeForgeCli, service: ForgeService, gh_scenario: Scenario
) -> None:
    root = gh_scenario.root
    sh(root, "remote", "add", "fork", "git@github.com:me/widgets.git")
    sh(root, "update-ref", "refs/remotes/fork/feature/frob", "HEAD")
    sh(root, "branch", "-q", "--set-upstream-to=fork/feature/frob")
    repo = run(service.open(gh_scenario.git, remote="origin"))
    assert repo.ref.path == "acme/widgets"
    gh_fake.rest("POST", "repos/acme/widgets/pulls", {"number": 4})
    _view(gh_fake, pr_node(4, cross=True, head_owner="me"))
    res = run(repo.create("From fork", base="main"))
    assert gh_fake.calls("POST repos/acme/widgets/pulls")[0]["body"]["head"] == "me:feature/frob"
    assert res.change_request.cross_repository
    # without remote=, the branch's remote (the fork) is the detected repository
    assert run(ForgeService(gh_argv=gh_fake.argv).detect(gh_scenario.git)).path == "me/widgets"


# ----------------------------------------------------------------------------- state changes


def test_set_draft_and_checkout(
    gh_fake: FakeForgeCli, gh_repo: ForgeRepo, gh_scenario: Scenario
) -> None:
    cr = parse_pull_request(pr_node(1))
    gh_fake.graphql(
        "ForgeConvertToDraft",
        {"convertPullRequestToDraft": {"pullRequest": pr_node(1, draft=True)}},
    )
    drafted = run(gh_repo.set_draft(cr, True))
    assert drafted.draft
    assert gh_fake.calls("graphql ForgeConvertToDraft")[0]["vars"] == {"id": cr.node_id}
    gh_fake.graphql(
        "ForgeMarkReady", {"markPullRequestReadyForReview": {"pullRequest": pr_node(1)}}
    )
    assert not run(gh_repo.set_draft(drafted, False)).draft
    assert run(gh_repo.set_draft(cr, False)) is cr  # already ready: no call
    assert len(gh_fake.calls("graphql ForgeMarkReady")) == 1
    gh_fake.command(["pr", "checkout"], git=[["switch", "-q", "-c", "review-1", "main"]])
    branch = run(gh_repo.checkout(cr))
    assert branch == "review-1"
    call = gh_fake.calls("pr checkout")[0]
    assert call["argv"] == ["pr", "checkout", "1", "--repo", "acme/widgets"]
    assert Path(call["cwd"]).resolve() == gh_scenario.root.resolve()


def test_merge(gh_fake: FakeForgeCli, gh_repo: ForgeRepo) -> None:
    cr = parse_pull_request(pr_node(1))
    gh_fake.rest("PUT", "repos/acme/widgets/pulls/1/merge", {"merged": True})
    gh_fake.rest("DELETE", "repos/acme/widgets/git/refs/heads/feature/frob", None, status=204)
    run(gh_repo.merge(cr, "squash", delete_branch=True))
    assert gh_fake.calls("PUT")[0]["body"] == {"merge_method": "squash", "sha": cr.head_sha}
    assert gh_fake.calls("DELETE repos/acme/widgets/git/refs/heads/feature/frob")


# ----------------------------------------------------------------------------- comments


def _threads(fake: FakeForgeCli, *nodes: dict[str, object]) -> None:
    fake.graphql(
        "ForgeReviewThreads",
        {
            "repository": {
                "pullRequest": {
                    "reviewThreads": {
                        "pageInfo": {"hasNextPage": False, "endCursor": None},
                        "nodes": list(nodes),
                    }
                }
            }
        },
    )


def test_reply_resolve_unresolve(gh_fake: FakeForgeCli, gh_repo: ForgeRepo) -> None:
    cr = parse_pull_request(pr_node(1))
    _threads(gh_fake, thread_node("T1"))
    (thread,) = run(gh_repo.threads(cr))
    gh_fake.rest(
        "POST",
        "repos/acme/widgets/pulls/1/comments/1001/replies",
        rest_comment(3001, body="Done", path="src/app.py", line=2),
    )
    c = run(gh_repo.reply(cr, thread, "Done"))
    assert c.body == "Done" and c.database_id == 3001 and not c.pending
    assert gh_fake.calls("POST repos/acme/widgets/pulls/1/comments/1001/replies")[0]["body"] == {
        "body": "Done"
    }
    gh_fake.graphql(
        "ForgeAddThreadReply",
        {
            "addPullRequestReviewThreadReply": {
                "comment": review_comment_node(3002, state="PENDING")
            }
        },
    )
    c2 = run(gh_repo.reply(cr, thread, "Later", review=PendingReview("PRR_1")))
    assert c2.pending
    assert gh_fake.calls("graphql ForgeAddThreadReply")[0]["vars"] == {
        "thread": "T1",
        "review": "PRR_1",
        "body": "Later",
    }
    gh_fake.graphql("ForgeResolveThread", {"resolveReviewThread": {"thread": {"id": "T1"}}})
    gh_fake.graphql("ForgeUnresolveThread", {"unresolveReviewThread": {"thread": {"id": "T1"}}})
    run(gh_repo.set_resolved(cr, thread, True))
    run(gh_repo.set_resolved(cr, thread, False))
    assert gh_fake.calls("graphql ForgeResolveThread")[0]["vars"] == {"id": "T1"}
    assert gh_fake.calls("graphql ForgeUnresolveThread")[0]["vars"] == {"id": "T1"}


def test_single_and_multiline_comments(gh_fake: FakeForgeCli, gh_repo: ForgeRepo) -> None:
    cr = parse_pull_request(pr_node(1))
    gh_fake.rest("POST", "repos/acme/widgets/pulls/1/comments", rest_comment(4001, path="a.py"))
    run(gh_repo.add_comment(cr, DiffPosition("a.py", "new", 5), "one line"))
    run(
        gh_repo.add_comment(
            cr, DiffPosition("a.py", "new", 7, start_line=5, start_side="new"), "range"
        )
    )
    run(gh_repo.add_comment(cr, DiffPosition("a.py", "old", 3), "removed line"))
    single, multi, left = (
        c["body"] for c in gh_fake.calls("POST repos/acme/widgets/pulls/1/comments")
    )
    assert single == {
        "body": "one line",
        "commit_id": cr.head_sha,
        "path": "a.py",
        "line": 5,
        "side": "RIGHT",
    }
    assert multi["start_line"] == 5 and multi["start_side"] == "RIGHT" and multi["line"] == 7
    assert left["side"] == "LEFT" and "start_line" not in left


@pytest.mark.parametrize(
    ("verdict", "event"),
    [("approve", "APPROVE"), ("request_changes", "REQUEST_CHANGES"), ("comment", "COMMENT")],
)
def test_pending_review_flow(
    gh_fake: FakeForgeCli, gh_repo: ForgeRepo, verdict: str, event: str
) -> None:
    cr = parse_pull_request(pr_node(1))
    gh_fake.graphql(
        "ForgePendingReview", {"repository": {"pullRequest": {"reviews": {"nodes": []}}}}
    )
    gh_fake.graphql(
        "ForgeAddReview", {"addPullRequestReview": {"pullRequestReview": {"id": "PRR_9"}}}
    )
    review = run(gh_repo.start_review(cr))
    assert review == PendingReview("PRR_9", 0)
    assert gh_fake.calls("graphql ForgeAddReview")[0]["vars"] == {
        "pr": cr.node_id,
        "commit": cr.head_sha,
    }
    gh_fake.graphql(
        "ForgeAddReviewThread",
        {
            "addPullRequestReviewThread": {
                "thread": {
                    "id": "T9",
                    "comments": {"nodes": [review_comment_node(9001, state="PENDING")]},
                }
            }
        },
    )
    pos = DiffPosition("a.py", "new", 7, start_line=5, start_side="new")
    c = run(gh_repo.add_comment(cr, pos, "in review", review=review))
    assert c.pending and c.database_id == 9001
    assert gh_fake.calls("graphql ForgeAddReviewThread")[0]["vars"]["input"] == {
        "pullRequestReviewId": "PRR_9",
        "path": "a.py",
        "body": "in review",
        "line": 7,
        "side": "RIGHT",
        "subjectType": "LINE",
        "startLine": 5,
        "startSide": "RIGHT",
    }
    gh_fake.graphql(
        "ForgeSubmitReview",
        {"submitPullRequestReview": {"pullRequestReview": {"id": "PRR_9", "state": event}}},
    )
    assert run(gh_repo.submit_review(cr, review, verdict, "Summary")) == ()  # type: ignore[arg-type]
    assert gh_fake.calls("graphql ForgeSubmitReview")[0]["vars"] == {
        "id": "PRR_9",
        "event": event,
        "body": "Summary",
    }


def test_existing_pending_review_discard_and_approve(
    gh_fake: FakeForgeCli, gh_repo: ForgeRepo
) -> None:
    cr = parse_pull_request(pr_node(1))
    gh_fake.graphql(
        "ForgePendingReview",
        {
            "repository": {
                "pullRequest": {
                    "reviews": {
                        "nodes": [
                            {
                                "id": "PRR_other",
                                "viewerDidAuthor": False,
                                "comments": {"totalCount": 1},
                            },
                            {
                                "id": "PRR_mine",
                                "viewerDidAuthor": True,
                                "comments": {"totalCount": 2},
                            },
                        ]
                    }
                }
            }
        },
    )
    review = run(gh_repo.start_review(cr))
    assert review == PendingReview("PRR_mine", 2)
    assert not gh_fake.calls("graphql ForgeAddReview")
    gh_fake.graphql(
        "ForgeDeleteReview", {"deletePullRequestReview": {"pullRequestReview": {"id": "x"}}}
    )
    run(gh_repo.discard_review(cr, review))
    assert gh_fake.calls("graphql ForgeDeleteReview")[0]["vars"] == {"id": "PRR_mine"}
    gh_fake.graphql("ForgeSubmitReview", {"submitPullRequestReview": {"pullRequestReview": {}}})
    run(gh_repo.approve(cr))  # a pending review exists: approve submits it
    assert gh_fake.calls("graphql ForgeSubmitReview")[0]["vars"]["event"] == "APPROVE"
    with pytest.raises(ForgeUnsupported):
        run(gh_repo.unapprove(cr))


def test_review_without_pending_review(gh_fake: FakeForgeCli, gh_repo: ForgeRepo) -> None:
    cr = parse_pull_request(pr_node(1))
    gh_fake.rest("POST", "repos/acme/widgets/pulls/1/reviews", {"id": 1, "state": "APPROVED"})
    run(gh_repo.submit_review(cr, None, "approve"))
    assert gh_fake.calls("POST repos/acme/widgets/pulls/1/reviews")[0]["body"] == {
        "event": "APPROVE",
        "commit_id": cr.head_sha,
    }
    with pytest.raises(ForgeException, match="needs a text"):
        run(gh_repo.submit_review(cr, None, "request_changes"))
    run(gh_repo.submit_review(cr, None, "request_changes", "Please fix"))
    assert (
        gh_fake.calls("POST repos/acme/widgets/pulls/1/reviews")[1]["body"]["body"] == "Please fix"
    )


def test_general_comment_edit_delete(gh_fake: FakeForgeCli, gh_repo: ForgeRepo) -> None:
    cr = parse_pull_request(pr_node(1))
    gh_fake.rest("POST", "repos/acme/widgets/issues/1/comments", rest_comment(55, body="hi"))
    general = run(gh_repo.add_general_comment(cr, "hi"))
    assert general.kind == "general" and general.database_id == 55
    gh_fake.rest("PATCH", "repos/acme/widgets/issues/comments/55", {})
    gh_fake.rest("DELETE", "repos/acme/widgets/issues/comments/55", None, status=204)
    run(gh_repo.edit_comment(cr, general, "hello"))
    run(gh_repo.delete_comment(cr, general))
    assert gh_fake.calls("PATCH repos/acme/widgets/issues/comments/55")[0]["body"] == {
        "body": "hello"
    }
    review_c = parse_thread(thread_node()).comments[0]
    gh_fake.rest("PATCH", "repos/acme/widgets/pulls/comments/1001", {})
    run(gh_repo.edit_comment(cr, review_c, "renamed"))
    assert gh_fake.calls("PATCH repos/acme/widgets/pulls/comments/1001")
