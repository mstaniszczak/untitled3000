"""GitLabRepo against the fake glab (shapes from the GitLab API docs): list / view /
create (draft) / checkout, discussions, replies, resolve, single and multi-line diff
notes, draft notes + bulk publish, approve / unapprove, merge."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest
from forge_helpers import Scenario, commit_all, init_repo, run, sh, write
from tests.fake_forge import (
    FakeForgeCli,
    gl_diff,
    gl_discussion,
    gl_draft_note,
    gl_job,
    gl_mr,
    gl_note,
    gl_position,
    gl_user,
)

from untitled3000.services.forge import (
    DiffPosition,
    ForgeException,
    ForgeRepo,
    ForgeService,
    ForgeUnsupported,
    PendingReview,
    RepoRef,
)
from untitled3000.services.forge.gitlab import (
    line_code,
    parse_discussion,
    parse_merge_request,
    strip_draft,
)

P = "projects/acme%2Ftools%2Fwidgets"
MR = f"{P}/merge_requests"


def _view(fake: FakeForgeCli, mr: dict[str, object], *, approved_by: tuple[str, ...] = ()) -> None:
    iid = mr["iid"]
    fake.rest("GET", f"{MR}/{iid}", mr)
    fake.rest(
        "GET",
        f"{MR}/{iid}/approvals",
        {
            "approved": bool(approved_by),
            "approvals_required": 1,
            "approvals_left": 0 if approved_by else 1,
            "approved_by": [{"user": gl_user(u)} for u in approved_by],
        },
    )
    fake.rest(
        "GET",
        "projects/42/pipelines/77/jobs?per_page=100",
        None,
        pages=[[gl_job("lint"), gl_job("test", "failed")], [gl_job("deploy", "manual", "deploy")]],
    )


# ----------------------------------------------------------------------------- parsing


def test_parse_merge_request() -> None:
    mr = gl_mr(
        5,
        draft=True,
        reviewers=("bob", "carol"),
        labels=("bug",),
        pipeline="running",
        detailed_merge_status="conflict",
    )
    cr = parse_merge_request(
        mr,
        approvals={
            "approved": False,
            "approvals_required": 2,
            "approvals_left": 1,
            "approved_by": [{"user": gl_user("bob")}],
        },
        jobs=[
            gl_job("test", "running"),
            gl_job("lint", "success"),
            gl_job("flaky", "failed") | {"allow_failure": True},
        ],
    )
    assert cr.provider == "gitlab" and cr.number == 5 and cr.ref == "!5"
    assert cr.draft and cr.title == "Draft: Add the widget frobnicator"
    assert cr.state == "open" and cr.mergeable == "conflicting" and cr.merge_status == "conflict"
    assert (cr.head_sha, cr.base_sha, cr.start_sha) == ("a" * 40, "b" * 40, "b" * 40)
    assert {r.login: r.state for r in cr.reviewers} == {"bob": "approved", "carol": "requested"}
    assert cr.reviews[0].author == "bob" and cr.review_decision == "review_required"
    assert (cr.approvals_required, cr.approvals_left) == (2, 1)
    assert cr.checks.state == "pending" and cr.checks.url.endswith("/pipelines/77")
    assert [(r.name, r.status, r.conclusion) for r in cr.checks.runs] == [
        ("test", "in_progress", None),
        ("lint", "completed", "success"),
        ("flaky", "completed", "neutral"),
    ]
    assert cr.labels == ("bug",) and cr.changed_files == 2 and not cr.cross_repository
    assert cr.created is not None and cr.created.tzinfo is not None
    fork = parse_merge_request(gl_mr(6, source_project_id=99, state="merged"))
    assert fork.cross_repository and fork.state == "merged" and fork.source_repository
    assert parse_merge_request(gl_mr(7, pipeline=None)).checks.state == "none"


def test_strip_draft_and_line_code() -> None:
    assert strip_draft("Draft: Fix") == "Fix"
    assert strip_draft("[Draft] (draft) WIP: Fix") == "Fix"
    assert strip_draft("Drafting rules") == "Drafting rules"
    sha = hashlib.sha1(b"src/app.py").hexdigest()
    assert line_code("src/app.py", 11, 13) == f"{sha}_11_13"


def test_parse_discussions() -> None:
    pos = gl_position(
        new_line=12,
        old_line=None,
        line_range={
            "start": {"line_code": "x_10_10", "type": None, "old_line": 10, "new_line": 10},
            "end": {"line_code": "x_11_12", "type": "new", "old_line": None, "new_line": 12},
        },
    )
    d = gl_discussion(
        "D1",
        notes=(
            gl_note(1, position=pos, body="```suggestion:-1+0\nab\n```"),
            gl_note(2, author="alice", body="ok", position=pos),
            gl_note(3, system=True, body="changed this line"),
        ),
    )
    t = parse_discussion(d, head_sha="a" * 40, viewer="alice")
    assert t is not None and (t.path, t.side, t.start_line, t.line) == ("src/app.py", "new", 10, 12)
    assert t.is_range and not t.outdated and t.commit == "a" * 40 and t.position is not None
    assert [c.id for c in t.comments] == ["1", "2"]
    assert t.comments[0].suggestions[0].lines_above == 1
    assert t.comments[1].viewer_can_edit and not t.comments[0].viewer_can_edit
    old = parse_discussion(
        gl_discussion(
            "D2",
            notes=(gl_note(4, position=gl_position(new_line=None, old_line=7, head_sha="c" * 40)),),
        ),
        head_sha="a" * 40,
    )
    assert old is not None and old.side == "old" and old.line == 7 and old.outdated
    general = parse_discussion(gl_discussion("D3", notes=(gl_note(5, resolved=True),)))
    assert general is not None and general.path is None and general.resolved
    assert general.resolved_by == "alice"
    assert parse_discussion(gl_discussion("D4", notes=(gl_note(6, system=True),))) is None


# ----------------------------------------------------------------------------- reads


def test_list_filters_and_paging(gl_fake: FakeForgeCli, gl_repo: ForgeRepo) -> None:
    gl_fake.rest("GET", f"{MR}?*", [gl_mr(1), gl_mr(2)])
    gl_fake.rest("GET", "user", gl_user("alice"))
    page = run(gl_repo.list_change_requests("open", limit=2))
    assert [c.number for c in page.items] == [1, 2] and page.next_cursor == "2"
    page = run(gl_repo.list_change_requests("mine", limit=5, cursor="3"))
    assert page.next_cursor is None
    run(gl_repo.list_change_requests("review_requested"))
    run(gl_repo.list_change_requests("merged"))
    endpoints = [c["endpoint"] for c in gl_fake.calls(f"GET {MR}?")]
    assert endpoints == [
        f"{MR}?per_page=2&page=1&order_by=updated_at&sort=desc&state=opened",
        f"{MR}?per_page=5&page=3&order_by=updated_at&sort=desc&state=opened&scope=created_by_me",
        f"{MR}?per_page=30&page=1&order_by=updated_at&sort=desc&state=opened&reviewer_username=alice",
        f"{MR}?per_page=30&page=1&order_by=updated_at&sort=desc&state=merged",
    ]
    assert all(c["host"] == "gitlab.com" for c in gl_fake.calls(f"GET {MR}?"))


def test_list_is_conditional(gl_fake: FakeForgeCli, gl_repo: ForgeRepo) -> None:
    gl_fake.rest("GET", f"{MR}?*", [gl_mr(1), gl_mr(2)], etag='W/"p1"')
    first = run(gl_repo.list_change_requests("assigned"))
    # unchanged: GitLab answers 304, the page is the one kept from the last answer
    again = run(gl_repo.list_change_requests("assigned"))
    assert again is first and [c.number for c in again.items] == [1, 2]
    calls = gl_fake.calls(f"GET {MR}?")
    assert len(calls) == 2 and "If-None-Match" not in " ".join(calls[0]["headers"])
    assert 'If-None-Match: W/"p1"' in calls[1]["headers"]
    # another filter is another endpoint: no If-None-Match of the first one
    run(gl_repo.list_change_requests("mine"))
    assert "If-None-Match" not in " ".join(gl_fake.calls(f"GET {MR}?")[-1]["headers"])
    # changed: the new page and its ETag
    gl_fake.rest("GET", f"{MR}?*", [gl_mr(4)], etag='W/"p2"')
    page = run(gl_repo.list_change_requests("assigned"))
    assert [c.number for c in page.items] == [4]
    # without an ETag nothing is kept (no If-None-Match next time)
    gl_fake.rest("GET", f"{MR}?*", [gl_mr(5)])
    run(gl_repo.list_change_requests("closed"))
    run(gl_repo.list_change_requests("closed"))
    assert "If-None-Match" not in " ".join(gl_fake.calls(f"GET {MR}?")[-1]["headers"])


def test_threads_and_comments_share_one_discussions_request(
    gl_fake: FakeForgeCli, gl_repo: ForgeRepo
) -> None:
    import asyncio

    cr = parse_merge_request(gl_mr(3))
    gl_fake.rest(
        "GET",
        f"{MR}/3/discussions?per_page=100",
        None,
        pages=[[gl_discussion("D1", notes=(gl_note(1, body="general"),), individual=True)]],
    )
    gl_fake.rest("GET", f"{MR}/3/draft_notes?per_page=100", None, pages=[[]])

    async def both() -> tuple[object, object]:
        t, c = await asyncio.gather(gl_repo.threads(cr), gl_repo.comments(cr))
        return t, c

    _threads, comments = run(both())
    assert [c.body for c in comments] == ["general"]  # type: ignore[attr-defined]
    assert len(gl_fake.calls(f"GET {MR}/3/discussions")) == 1
    # one after the other: asked again (never an old answer)
    run(gl_repo.comments(cr))
    assert len(gl_fake.calls(f"GET {MR}/3/discussions")) == 2


def test_get_current_files(gl_fake: FakeForgeCli, gl_repo: ForgeRepo) -> None:
    gl_fake.rest(
        "GET",
        f"{MR}?source_branch=*",
        [gl_mr(9, state="closed"), gl_mr(3), gl_mr(4, source_project_id=77)],
    )
    _view(gl_fake, gl_mr(3, reviewers=("bob",)), approved_by=("bob",))
    cr = run(gl_repo.current())
    assert cr is not None and cr.number == 3 and cr.review_decision == "approved"
    assert [r.name for r in cr.checks.runs] == ["lint", "test", "deploy"]
    assert cr.checks.counts == {"success": 1, "failure": 1, "manual": 1}
    (q,) = gl_fake.calls(f"GET {MR}?source_branch=")
    assert "source_branch=feature%2Ffrob" in q["endpoint"] and "state=all" in q["endpoint"]
    gl_fake.rest(
        "GET",
        f"{MR}/3/diffs?per_page=100",
        None,
        pages=[
            [gl_diff("a.py"), gl_diff("new.py", "@@ -0,0 +1,2 @@\n+x\n+y\n", new_file=True)],
            [
                gl_diff("b.py", "", old_path="old_b.py", renamed_file=True),
                gl_diff("gone.py", "@@ -1 +0,0 @@\n-z\n", deleted_file=True),
            ],
        ],
    )
    files = run(gl_repo.files(cr))
    assert [(f.path, f.status, f.old_path, f.additions, f.deletions) for f in files] == [
        ("a.py", "modified", None, 1, 0),
        ("new.py", "added", None, 2, 0),
        ("b.py", "renamed", "old_b.py", 0, 0),
        ("gone.py", "deleted", None, 0, 1),
    ]
    assert files[0].hunks()[0].new_count == 4


def test_files_fall_back_to_changes(gl_fake: FakeForgeCli, gl_repo: ForgeRepo) -> None:
    cr = parse_merge_request(gl_mr(3))
    gl_fake.rest("GET", f"{MR}/3/diffs?per_page=100", {"message": "404 Not Found"}, status=404)
    gl_fake.rest("GET", f"{MR}/3/changes", {"changes": [gl_diff("a.py")]})
    assert [f.path for f in run(gl_repo.files(cr))] == ["a.py"]


def test_threads_with_drafts_and_general_comments(
    gl_fake: FakeForgeCli, gl_repo: ForgeRepo
) -> None:
    cr = parse_merge_request(gl_mr(3))
    gl_fake.rest(
        "GET",
        f"{MR}/3/discussions?per_page=100",
        None,
        pages=[
            [
                gl_discussion("D1", notes=(gl_note(1, position=gl_position(new_line=2)),)),
                gl_discussion(
                    "D2", notes=(gl_note(2, body="general", resolvable=False),), individual=True
                ),
                gl_discussion("D3", notes=(gl_note(3, system=True),)),
                gl_discussion("D4", notes=(gl_note(4, body="thread without file"),)),
            ]
        ],
    )
    gl_fake.rest(
        "GET",
        f"{MR}/3/draft_notes?per_page=100",
        None,
        pages=[
            [
                gl_draft_note(801, discussion_id="D1"),
                gl_draft_note(802, position=gl_position(new_line=5)),
                gl_draft_note(803),
            ]
        ],
    )
    threads = run(gl_repo.threads(cr))
    assert [t.id for t in threads] == ["D1", "D4", "draft:802"]
    d1, d4, new = threads
    assert [c.pending for c in d1.comments] == [False, True]
    assert d4.path is None
    assert new.line == 5 and new.comments[0].pending and not new.viewer_can_reply
    comments = run(gl_repo.comments(cr))
    assert [(c.body, c.kind) for c in comments] == [("general", "general")]


# ----------------------------------------------------------------------------- writes


def test_create_draft_with_reviewers_labels(
    gl_fake: FakeForgeCli, gl_repo: ForgeRepo, gl_scenario: Scenario
) -> None:
    sh(gl_scenario.root, "update-ref", "refs/remotes/origin/feature/frob", "HEAD")
    sh(gl_scenario.root, "branch", "-q", "--set-upstream-to=origin/feature/frob")
    gl_fake.rest(
        "GET", P, {"id": 42, "default_branch": "main", "path_with_namespace": "acme/tools/widgets"}
    )
    gl_fake.rest("GET", "users?username=bob", [gl_user("bob", 21)])
    gl_fake.rest("GET", "users?username=nobody", [])
    gl_fake.rest("POST", MR, {"iid": 12})
    _view(gl_fake, gl_mr(12, draft=True))
    res = run(
        gl_repo.create("Frob", "desc", draft=True, reviewers=["bob", "nobody"], labels=["a", "b"])
    )
    assert res.change_request.number == 12 and res.change_request.draft
    assert res.warnings == ("unknown reviewers: nobody",)
    assert gl_fake.calls(f"POST {MR}")[0]["body"] == {
        "source_branch": "feature/frob",
        "target_branch": "main",
        "title": "Draft: Frob",
        "description": "desc",
        "labels": "a,b",
        "reviewer_ids": [21],
    }
    assert "Content-Type: application/json" in gl_fake.calls(f"POST {MR}")[0]["headers"]


def test_set_draft_by_title(gl_fake: FakeForgeCli, gl_repo: ForgeRepo) -> None:
    cr = parse_merge_request(gl_mr(3, draft=True))
    gl_fake.rest("PUT", f"{MR}/3", {})
    _view(gl_fake, gl_mr(3))
    ready = run(gl_repo.set_draft(cr, False))
    assert not ready.draft
    assert gl_fake.calls(f"PUT {MR}/3")[0]["body"] == {"title": "Add the widget frobnicator"}
    run(gl_repo.set_draft(ready, True))
    assert gl_fake.calls(f"PUT {MR}/3")[1]["body"] == {"title": "Draft: Add the widget frobnicator"}


def test_single_line_comments_positions(gl_fake: FakeForgeCli, gl_repo: ForgeRepo) -> None:
    cr = parse_merge_request(gl_mr(3, start_sha="s" * 40))
    gl_fake.rest(
        "POST", f"{MR}/3/discussions", gl_discussion("DN", notes=(gl_note(70, author="alice"),))
    )
    added = DiffPosition("a.py", "new", 11, kind="+", new_line=11)
    ctx = DiffPosition("a.py", "new", 13, kind=" ", new_line=13, old_line=11)
    removed = DiffPosition("a.py", "old", 15, kind="-", old_line=15)
    for p in (added, ctx, removed):
        c = run(gl_repo.add_comment(cr, p, "note"))
        assert c.database_id == 70
    bodies = [c["body"] for c in gl_fake.calls(f"POST {MR}/3/discussions")]
    common = {
        "position_type": "text",
        "base_sha": "b" * 40,
        "start_sha": "s" * 40,
        "head_sha": "a" * 40,
        "old_path": "a.py",
        "new_path": "a.py",
    }
    assert bodies[0] == {"body": "note", "position": {**common, "new_line": 11}}
    assert bodies[1]["position"] == {**common, "old_line": 11, "new_line": 13}
    assert bodies[2]["position"] == {**common, "old_line": 15}


def test_multiline_comment_line_range(
    gl_fake: FakeForgeCli, gl_repo: ForgeRepo, gl_scenario: Scenario
) -> None:
    cr = parse_merge_request(
        gl_mr(3, head_sha=gl_scenario.head, base_sha=gl_scenario.base, start_sha=gl_scenario.base)
    )
    gl_fake.rest(
        "GET",
        f"{MR}/3/diffs?per_page=100",
        None,
        pages=[[gl_diff("src/app.py", gl_scenario.patch)]],
    )
    gl_fake.rest("POST", f"{MR}/3/draft_notes", gl_draft_note(900))
    pos = run(gl_repo.position_for(cr, "src/app.py", 12, start_line=9))
    c = run(gl_repo.add_comment(cr, pos, "range", review=PendingReview("drafts")))
    assert c.pending and c.id == "draft:900"
    body = gl_fake.calls(f"POST {MR}/3/draft_notes")[0]["body"]
    sha = hashlib.sha1(b"src/app.py").hexdigest()
    assert body["note"] == "range"
    position = body["position"]
    assert position["new_line"] == 12 and "old_line" not in position
    assert position["line_range"] == {
        "start": {"line_code": f"{sha}_9_9", "type": None, "old_line": 9, "new_line": 9},
        "end": {"line_code": f"{sha}_11_12", "type": "new", "new_line": 12},
    }


def test_reply_resolve_edit_delete(gl_fake: FakeForgeCli, gl_repo: ForgeRepo) -> None:
    cr = parse_merge_request(gl_mr(3))
    t = parse_discussion(gl_discussion("D1", notes=(gl_note(1, position=gl_position()),)))
    assert t is not None
    gl_fake.rest("POST", f"{MR}/3/discussions/D1/notes", gl_note(2, author="alice", body="ok"))
    c = run(gl_repo.reply(cr, t, "ok"))
    assert c.database_id == 2 and c.body == "ok"
    gl_fake.rest("POST", f"{MR}/3/draft_notes", gl_draft_note(5, discussion_id="D1"))
    d = run(gl_repo.reply(cr, t, "later", review=PendingReview("drafts")))
    assert d.pending
    assert gl_fake.calls(f"POST {MR}/3/draft_notes")[0]["body"] == {
        "note": "later",
        "in_reply_to_discussion_id": "D1",
    }
    gl_fake.rest("PUT", f"{MR}/3/discussions/D1", {})
    run(gl_repo.set_resolved(cr, t, True))
    run(gl_repo.set_resolved(cr, t, False))
    assert [x["body"] for x in gl_fake.calls(f"PUT {MR}/3/discussions/D1")] == [
        {"resolved": True},
        {"resolved": False},
    ]
    gl_fake.rest("PUT", f"{MR}/3/notes/2", {})
    gl_fake.rest("DELETE", f"{MR}/3/notes/2", None, status=204)
    gl_fake.rest("PUT", f"{MR}/3/draft_notes/5", {})
    gl_fake.rest("DELETE", f"{MR}/3/draft_notes/5", None, status=204)
    run(gl_repo.edit_comment(cr, c, "okay"))
    run(gl_repo.delete_comment(cr, c))
    run(gl_repo.edit_comment(cr, d, "later!"))
    run(gl_repo.delete_comment(cr, d))
    assert gl_fake.calls(f"PUT {MR}/3/notes/2")[0]["body"] == {"body": "okay"}
    assert gl_fake.calls(f"PUT {MR}/3/draft_notes/5")[0]["body"] == {"note": "later!"}
    assert gl_fake.calls(f"DELETE {MR}/3/notes/2") and gl_fake.calls(f"DELETE {MR}/3/draft_notes/5")
    gl_fake.rest(
        "POST", f"{MR}/3/notes", gl_note(9, author="alice", body="hello", resolvable=False)
    )
    g = run(gl_repo.add_general_comment(cr, "hello"))
    assert g.kind == "general" and gl_fake.calls(f"POST {MR}/3/notes")[0]["body"] == {
        "body": "hello"
    }


@pytest.mark.parametrize("verdict", ["approve", "request_changes", "comment"])
def test_draft_notes_publish_and_verdicts(
    gl_fake: FakeForgeCli, gl_repo: ForgeRepo, verdict: str
) -> None:
    cr = parse_merge_request(gl_mr(3))
    gl_fake.rest(
        "GET",
        f"{MR}/3/draft_notes?per_page=100",
        None,
        pages=[[gl_draft_note(801), gl_draft_note(802)]],
    )
    review = run(gl_repo.start_review(cr))
    assert review == PendingReview("drafts", 2, (801, 802))
    gl_fake.rest("POST", f"{MR}/3/draft_notes", gl_draft_note(803))
    gl_fake.rest("POST", f"{MR}/3/draft_notes/bulk_publish", None, status=204)
    gl_fake.rest("POST", f"{MR}/3/approve", {"approved": True})
    gl_fake.graphql("ForgeRequestChanges", {"mergeRequestRequestChanges": {"errors": []}})
    warnings = run(gl_repo.submit_review(cr, review, verdict, "Summary"))  # type: ignore[arg-type]
    keys = [c["key"] for c in gl_fake.calls("POST")]
    assert keys[:2] == [f"POST {MR}/3/draft_notes", f"POST {MR}/3/draft_notes/bulk_publish"]
    assert gl_fake.calls(f"POST {MR}/3/draft_notes")[0]["body"] == {"note": "Summary"}
    if verdict == "approve":
        assert keys[2:] == [f"POST {MR}/3/approve"]
        assert gl_fake.calls(f"POST {MR}/3/approve")[0]["body"] == {"sha": "a" * 40}
        assert warnings == ()
    else:
        assert len(keys) == 2
        assert warnings == ()
        asked = gl_fake.calls("graphql ForgeRequestChanges")
        assert len(asked) == (1 if verdict == "request_changes" else 0)
        if asked:
            assert asked[0]["vars"] == {"path": "acme/tools/widgets", "iid": "3"}


def test_request_changes_gitlab_refuses_is_a_warning(
    gl_fake: FakeForgeCli, gl_repo: ForgeRepo
) -> None:
    """The comments are published anyway; what GitLab answered is shown."""
    cr = parse_merge_request(gl_mr(3))
    gl_fake.rest("POST", f"{MR}/3/notes", gl_note(5, body="Please fix"))
    gl_fake.graphql(
        "ForgeRequestChanges",
        {"mergeRequestRequestChanges": {"errors": ["Reviewer not found"]}},
    )
    (warning,) = run(gl_repo.submit_review(cr, None, "request_changes", "Please fix"))
    assert "Reviewer not found" in warning and "published" in warning
    # a server without the mutation: the GraphQL error becomes the warning, nothing raises
    gl_fake.graphql(
        "ForgeRequestChanges",
        None,
        errors=[{"message": "Field 'mergeRequestRequestChanges' doesn't exist on type 'Mutation'"}],
    )
    (warning,) = run(gl_repo.submit_review(cr, None, "request_changes", "Please fix"))
    assert "doesn't exist" in warning


def test_discard_approve_unapprove_merge(gl_fake: FakeForgeCli, gl_repo: ForgeRepo) -> None:
    cr = parse_merge_request(gl_mr(3))
    gl_fake.rest("DELETE", f"{MR}/3/draft_notes/*", None, status=204)
    run(gl_repo.discard_review(cr, PendingReview("drafts", 2, (801, 802))))
    assert [c["endpoint"] for c in gl_fake.calls("DELETE")] == [
        f"{MR}/3/draft_notes/801",
        f"{MR}/3/draft_notes/802",
    ]
    gl_fake.rest("POST", f"{MR}/3/unapprove", {})
    run(gl_repo.unapprove(cr))
    assert gl_fake.calls(f"POST {MR}/3/unapprove")
    gl_fake.rest("PUT", f"{MR}/3/merge", {"state": "merged"})
    run(gl_repo.merge(cr, "squash", delete_branch=True))
    assert gl_fake.calls(f"PUT {MR}/3/merge")[0]["body"] == {
        "sha": "a" * 40,
        "squash": True,
        "should_remove_source_branch": True,
    }
    with pytest.raises(ForgeUnsupported):
        run(gl_repo.merge(cr, "rebase"))
    # without a pending review: approve only
    gl_fake.rest("POST", f"{MR}/3/approve", {})
    assert run(gl_repo.submit_review(cr, None, "approve")) == ()
    assert not gl_fake.calls(f"POST {MR}/3/draft_notes/bulk_publish")


@pytest.mark.parametrize("status", [401, 409])
def test_approve_retries_without_the_sha_when_the_head_is_unchanged(
    gl_fake: FakeForgeCli, gl_repo: ForgeRepo, status: int
) -> None:
    """The target branch moved: GitLab refuses the head's own sha (409, formerly 401)."""
    cr = parse_merge_request(gl_mr(3))
    _view(gl_fake, gl_mr(3))
    gl_fake.rest("POST", f"{MR}/3/approve", {"approved": True})
    gl_fake.rest(
        "POST",
        f"{MR}/3/approve",
        {"message": "Merge request diff changed since a version with this SHA."},
        status=status,
        body={"sha": "a" * 40},
    )
    run(gl_repo.approve(cr))
    assert [c["body"] for c in gl_fake.calls(f"POST {MR}/3/approve")] == [{"sha": "a" * 40}, {}]


def test_approve_is_not_repeated_when_the_merge_request_has_new_commits(
    gl_fake: FakeForgeCli, gl_repo: ForgeRepo
) -> None:
    cr = parse_merge_request(gl_mr(3))
    _view(gl_fake, gl_mr(3, head_sha="c" * 40))
    gl_fake.rest("POST", f"{MR}/3/approve", {"message": "SHA does not match"}, status=409)
    with pytest.raises(ForgeException, match="new commits"):
        run(gl_repo.approve(cr))
    assert len(gl_fake.calls(f"POST {MR}/3/approve")) == 1


def _moved_branch(fake: FakeForgeCli, *reads: dict[str, object]) -> None:
    """The first approval (with the ``sha``) is refused; the merge request answers ``reads``
    one after the other (the last one repeats)."""
    _view(fake, reads[0])
    fake.route(f"GET {MR}/3", *({"json": r} for r in reads))
    fake.rest("POST", f"{MR}/3/approve", {"approved": True})
    fake.rest("POST", f"{MR}/3/approve", {"message": "SHA"}, status=409, body={"sha": "a" * 40})


def test_approve_without_the_sha_checks_the_head_afterwards(
    gl_fake: FakeForgeCli, gl_repo: ForgeRepo
) -> None:
    cr = parse_merge_request(gl_mr(3))
    _moved_branch(gl_fake, gl_mr(3))
    run(gl_repo.approve(cr))
    reads = [c for c in gl_fake.calls("GET") if c["endpoint"] == f"{MR}/3"]
    assert len(reads) == 2  # the check before, one more afterwards
    assert not gl_fake.calls(f"POST {MR}/3/unapprove")


def test_approve_is_revoked_when_the_head_moved_during_it(
    gl_fake: FakeForgeCli, gl_repo: ForgeRepo
) -> None:
    cr = parse_merge_request(gl_mr(3))
    _moved_branch(gl_fake, gl_mr(3), gl_mr(3, head_sha="c" * 40))
    gl_fake.rest("POST", f"{MR}/3/unapprove", {})
    with pytest.raises(ForgeException, match="new commits: reload it"):
        run(gl_repo.approve(cr))
    assert len(gl_fake.calls(f"POST {MR}/3/unapprove")) == 1


def test_approve_that_cannot_be_revoked_says_so(gl_fake: FakeForgeCli, gl_repo: ForgeRepo) -> None:
    cr = parse_merge_request(gl_mr(3))
    _moved_branch(gl_fake, gl_mr(3), gl_mr(3, head_sha="c" * 40))
    gl_fake.rest("POST", f"{MR}/3/unapprove", {"message": "500"}, status=500)
    with pytest.raises(ForgeException, match="given to the newer head") as info:
        run(gl_repo.approve(cr))
    assert "revoke it by hand" in str(info.value)


def test_approve_without_a_known_head_uses_the_head_read_now(
    gl_fake: FakeForgeCli, gl_repo: ForgeRepo
) -> None:
    from dataclasses import replace

    cr = replace(parse_merge_request(gl_mr(3)), head_sha="")
    _view(gl_fake, gl_mr(3))
    gl_fake.rest("POST", f"{MR}/3/approve", {"approved": True})
    run(gl_repo.approve(cr))
    assert [c["body"] for c in gl_fake.calls(f"POST {MR}/3/approve")] == [{"sha": "a" * 40}]


def test_request_changes_warning_says_published_only_when_something_was(
    gl_fake: FakeForgeCli, gl_repo: ForgeRepo
) -> None:
    cr = parse_merge_request(gl_mr(3))
    gl_fake.graphql("ForgeRequestChanges", {"mergeRequestRequestChanges": {"errors": ["No"]}})
    (warning,) = run(gl_repo.submit_review(cr, None, "request_changes"))
    assert "No" in warning and "published" not in warning


def test_a_refused_approval_does_not_ask_to_log_in(
    gl_fake: FakeForgeCli, gl_repo: ForgeRepo
) -> None:
    """GitLab answers 401 to an approval it refuses (e.g. approved already)."""
    cr = parse_merge_request(gl_mr(3))
    _view(gl_fake, gl_mr(3))
    gl_fake.rest("POST", f"{MR}/3/approve", {"message": "401 Unauthorized"}, status=401)
    with pytest.raises(ForgeException, match="refused the approval") as info:
        run(gl_repo.approve(cr))
    assert not info.value.hint


def _viewer_state(
    fake: FakeForgeCli,
    mr: dict[str, object],
    *,
    can: bool,
    has: bool = False,
    approved_by: tuple[str, ...] = (),
) -> None:
    """The merge request as the logged-in viewer (alice) sees it (``user_can_approve`` …)."""
    iid = mr["iid"]
    fake.rest("GET", f"{MR}/{iid}", mr)
    fake.rest(
        "GET",
        f"{MR}/{iid}/approvals",
        {
            "approved": bool(approved_by),
            "approvals_required": 1,
            "approvals_left": 0 if approved_by else 1,
            "approved_by": [{"user": gl_user(u)} for u in approved_by],
            "user_can_approve": can,
            "user_has_approved": has,
        },
    )


@pytest.mark.parametrize(
    ("author", "can", "has", "reason"),
    [
        ("alice", False, False, "You are the author of this merge request"),
        ("bob", False, True, "You have already approved it"),
        ("bob", False, False, "You are not among the eligible approvers"),
        ("bob", True, False, ""),
        ("alice", True, False, ""),  # this project lets authors approve
    ],
)
def test_the_viewer_state_comes_with_the_merge_request(
    gl_fake: FakeForgeCli, gl_repo: ForgeRepo, author: str, can: bool, has: bool, reason: str
) -> None:
    from untitled3000.services.forge.approval import approval_blocker

    _viewer_state(gl_fake, gl_mr(3, author=author), can=can, has=has)
    cr = run(gl_repo.get(3))
    assert (cr.viewer_can_approve, cr.viewer_has_approved) == (can, has)
    assert cr.viewer_is_author is (author == "alice")
    assert approval_blocker(cr) == reason


def test_a_list_entry_knows_nothing_about_the_viewer() -> None:
    cr = parse_merge_request(gl_mr(3))
    assert (cr.viewer_can_approve, cr.viewer_has_approved, cr.viewer_is_author) == (None,) * 3


@pytest.mark.parametrize(
    ("author", "can", "has", "reason"),
    [
        ("alice", False, False, "you are the author of this merge request"),
        ("bob", False, True, "you have already approved it"),
        ("bob", False, False, "you are not among the eligible approvers"),
    ],
)
def test_a_refused_approval_names_the_reason(
    gl_fake: FakeForgeCli, gl_repo: ForgeRepo, author: str, can: bool, has: bool, reason: str
) -> None:
    cr = parse_merge_request(gl_mr(3, author=author))
    _viewer_state(gl_fake, gl_mr(3, author=author), can=can, has=has)
    gl_fake.rest("POST", f"{MR}/3/approve", {"message": "401 Unauthorized"}, status=401)
    with pytest.raises(ForgeException) as info:
        run(gl_repo.approve(cr))
    assert str(info.value).lower().endswith(reason)
    assert "!3" in str(info.value) and not info.value.hint
    assert len(gl_fake.calls(f"POST {MR}/3/approve")) == 1  # not asked again


def test_a_refusal_without_a_known_cause_says_so(gl_fake: FakeForgeCli, gl_repo: ForgeRepo) -> None:
    cr = parse_merge_request(gl_mr(3, author="bob"))
    _viewer_state(gl_fake, gl_mr(3, author="bob"), can=True)
    gl_fake.rest("POST", f"{MR}/3/approve", {"message": "401 Unauthorized"}, status=401)
    with pytest.raises(ForgeException, match="gave no reason"):
        run(gl_repo.approve(cr))


# ----------------------------------------------------------------------------- checkout


def test_checkout_same_project_and_fork(
    service: ForgeService, gl_scenario: Scenario, tmp_path: Path
) -> None:
    # a local "GitLab": a bare repository with a branch and a merge request ref
    src = init_repo(tmp_path / "upstream-work")
    write(src / "f.txt", "one\n")
    commit_all(src, "one")
    sh(src, "switch", "-q", "-c", "topic")
    write(src / "f.txt", "two\n")
    topic = commit_all(src, "two")
    sh(src, "switch", "-q", "-c", "forked")
    write(src / "f.txt", "three\n")
    forked = commit_all(src, "three")
    bare = init_repo(tmp_path / "lab.git", bare=True)
    sh(src, "push", "-q", str(bare), "topic", f"{forked}:refs/merge-requests/8/head")
    root = gl_scenario.root
    sh(root, "remote", "add", "lab", str(bare))
    ref = RepoRef("gitlab", "gitlab.com", "acme/tools/widgets", "lab", str(bare))
    repo = service.repo_for(ref, gl_scenario.git)
    same = parse_merge_request(gl_mr(5, source="topic"))
    assert run(repo.checkout(same)) == "topic"
    assert sh(root, "rev-parse", "HEAD").strip() == topic
    assert sh(root, "rev-parse", "--abbrev-ref", "@{u}").strip() == "lab/topic"
    assert run(repo.checkout(same)) == "topic"  # existing branch: just switch
    fork = parse_merge_request(gl_mr(8, source="forked", source_project_id=99))
    assert run(repo.checkout(fork)) == "mr/8"
    assert sh(root, "rev-parse", "HEAD").strip() == forked
    sh(root, "switch", "-q", "topic")
    assert run(repo.checkout(fork)) == "mr/8"  # again: switch + fast-forward
    cmds = [r.command_line for r in gl_scenario.git.runner.log.entries()]
    assert any("fetch lab +refs/merge-requests/8/head" in c for c in cmds)
