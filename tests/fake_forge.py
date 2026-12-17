"""A fake ``gh`` / ``glab`` for tests (and for trying the UI without a real account).

The fake is this file run as a script — **standard library only**, so it starts fast and
never imports the editor::

    python -I fake.py <state.json> <the CLI's arguments…>

It answers from a scripted *state file* and records every call (argv, stdin, the request
body / GraphQL variables, cwd, a few environment variables) as JSON lines, so tests can
assert exact requests. The editor runs many fake processes at once, so a record is appended
under a lock file: appends are not atomic on Windows (the C runtime seeks to the end, then
writes), and records of concurrent calls would overwrite or garble each other.
:class:`FakeForgeCli` writes the state and reads the calls:

.. code-block:: python

    fake = FakeForgeCli(tmp_path, "gh")
    fake.login("github.com", "alice")
    fake.graphql("ForgePullRequest", {"repository": {"pullRequest": pr_node(7)}})
    fake.rest("GET", "repos/acme/widgets/pulls/7/files?per_page=100", [file_json(...)])
    service = ForgeService(gh_argv=fake.argv)            # the runner's argv prefix
    ...
    assert fake.calls("graphql ForgeSubmitReview")[0]["vars"]["event"] == "APPROVE"

Routing (first match wins, most recently added first):

* ``api graphql`` → key ``"graphql <OperationName>"`` (our documents are all named);
  ``vars`` in a route = a subset the request's variables must contain;
* ``api <endpoint>`` → key ``"<METHOD> <endpoint>"`` (endpoint as passed, with its query
  string); ``*`` in a route key matches anything; ``body`` = a subset of the JSON body;
* anything else → ``commands`` matched on an argv prefix (``*`` = any one argument);
  ``auth status`` / ``--version`` have built-in answers from ``auth``.

A route has ``responses`` (consumed in order, the last one repeats). A response:
``{"status": 200, "json": …, "pages": [[…], […]], "stderr": "", "rc": None, "sleep": 0,
"text": None}``. Non-2xx statuses print the JSON body and ``<tool>: <message> (HTTP n)`` on
stderr with exit code 1, like the real CLIs; GraphQL bodies with ``errors`` exit with 1.
An unknown ``api`` route answers 404 (``"fake: no route for …"`` in the message).
``api --include`` prints an HTTP status line and headers before the body (a response's
``headers``, plus ``Etag`` from its ``etag``); a request whose ``If-None-Match`` header
equals the response's ``etag`` gets ``304 Not Modified`` (no body, ``<tool>: HTTP 304`` on
stderr, exit code 1 — like the real CLIs). Command
routes may also run ``git`` commands in the caller's cwd (``"git": [["switch", "-c", "x"]]``)
to emulate ``gh pr checkout``.

Builders for API-shaped objects (anonymised copies of real ``gh`` output / GitLab API docs
examples): :func:`pr_node`, :func:`thread_node`, :func:`review_comment_node`,
:func:`rest_file`, :func:`rest_comment`, :func:`gl_mr`, :func:`gl_discussion`,
:func:`gl_note`, :func:`gl_diff`, :func:`gl_draft_note`.
"""

from __future__ import annotations

import base64
import contextlib
import fnmatch
import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

FAKE_SCRIPT = os.path.abspath(__file__)
_RECORD_ENV = (
    "GH_PROMPT_DISABLED",
    "GH_NO_UPDATE_NOTIFIER",
    "GH_PAGER",
    "NO_PROMPT",
    "GLAB_NO_PROMPT",
    "PAGER",
    "NO_COLOR",
    "GH_REPO",
)


# ============================================================================ helper (tests)


class FakeForgeCli:
    """Writes the fake's state file; reads the recorded calls."""

    def __init__(self, directory: str | os.PathLike[str], tool: str = "gh") -> None:
        self.dir = Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.tool = tool
        self.state_path = self.dir / f"fake-{tool}-state.json"
        self.calls_path = self.dir / f"fake-{tool}-calls.jsonl"
        self.state: dict[str, Any] = {
            "tool": tool,
            "calls": str(self.calls_path),
            "auth": {},
            "version": "gh version 2.98.0 (fake)" if tool == "gh" else "glab 1.60.0 (fake)",
            "routes": [],
            "commands": [],
        }
        self.save()

    @property
    def argv(self) -> list[str]:
        """The argv prefix for ``ForgeCli(argv=…)`` / ``ForgeService(gh_argv=…)``."""
        return [sys.executable, "-I", FAKE_SCRIPT, str(self.state_path)]

    def save(self) -> None:
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, indent=1), encoding="utf-8")
        # Windows: replacing a file another (fake CLI) process is reading fails briefly
        _retry_sharing(lambda: os.replace(tmp, self.state_path))

    # ------------------------------------------------------------------ scripting

    def login(
        self, host: str = "github.com", user: str = "alice", scopes: str = "repo, read:org"
    ) -> FakeForgeCli:
        self.state["auth"][host] = {"login": user, "scopes": scopes, "state": "success"}
        self.save()
        return self

    def logout(self, host: str = "github.com") -> FakeForgeCli:
        self.state["auth"].pop(host, None)
        self.save()
        return self

    def route(
        self,
        key: str,
        *responses: dict[str, Any],
        vars: dict[str, Any] | None = None,
        body: Any = None,
    ) -> FakeForgeCli:
        """Add a route (newest first wins). ``responses`` as described in the module doc."""
        r: dict[str, Any] = {"key": key, "responses": list(responses) or [{"json": {}}]}
        if vars is not None:
            r["vars"] = vars
        if body is not None:
            r["body"] = body
        self.state["routes"].insert(0, r)
        self.state.setdefault("counters", {})
        self.save()
        return self

    def graphql(
        self,
        operation: str,
        data: Any = None,
        *,
        vars: dict[str, Any] | None = None,
        errors: list[dict[str, Any]] | None = None,
    ) -> FakeForgeCli:
        body: dict[str, Any] = {"data": data}
        if errors is not None:
            body["errors"] = errors
        return self.route(f"graphql {operation}", {"json": body}, vars=vars)

    def rest(
        self,
        method: str,
        endpoint: str,
        json_body: Any = None,
        *,
        status: int = 200,
        pages: list[Any] | None = None,
        body: Any = None,
        sleep: float = 0.0,
        etag: str | None = None,
        headers: dict[str, str] | None = None,
    ) -> FakeForgeCli:
        resp: dict[str, Any] = {"status": status, "json": json_body}
        if pages is not None:
            resp["pages"] = pages
        if sleep:
            resp["sleep"] = sleep
        if etag is not None:
            resp["etag"] = etag
        if headers:
            resp["headers"] = headers
        return self.route(f"{method.upper()} {endpoint}", resp, body=body)

    def command(
        self,
        argv: list[str],
        *,
        stdout: str = "",
        stderr: str = "",
        rc: int = 0,
        git: list[list[str]] | None = None,
        sleep: float = 0.0,
    ) -> FakeForgeCli:
        self.state["commands"].insert(
            0,
            {
                "argv": argv,
                "stdout": stdout,
                "stderr": stderr,
                "rc": rc,
                "git": git or [],
                "sleep": sleep,
            },
        )
        self.save()
        return self

    # ------------------------------------------------------------------ inspection

    def calls(self, key: str | None = None) -> list[dict[str, Any]]:
        """Recorded calls (oldest first), optionally only those whose key starts with
        ``key`` (``"graphql ForgeAddReview"``, ``"POST repos/…"``, ``"pr checkout"``)."""
        if not self.calls_path.exists():
            return []
        out: list[dict[str, Any]] = []
        text = self.calls_path.read_text(encoding="utf-8")
        for line in text.split("\n")[:-1]:  # the last piece: "" or a line being written
            if line.strip():
                c = json.loads(line)
                if key is None or str(c.get("key", "")).startswith(key):
                    out.append(c)
        return out

    def clear_calls(self) -> None:
        self.calls_path.unlink(missing_ok=True)


# ============================================================================ builders

_SHA_HEAD = "a" * 40
_SHA_BASE = "b" * 40


def pr_node(
    number: int = 1,
    *,
    title: str = "Add the widget frobnicator",
    state: str = "OPEN",
    draft: bool = False,
    author: str = "alice",
    head: str = "feature/frob",
    base: str = "main",
    head_sha: str = _SHA_HEAD,
    base_sha: str = _SHA_BASE,
    repo: str = "acme/widgets",
    body: str = "Frobnicates widgets.\n\nFixes #3.",
    labels: tuple[str, ...] = (),
    review_requests: tuple[str, ...] = (),
    team_requests: tuple[str, ...] = (),
    reviews: tuple[tuple[str, str], ...] = (),
    checks: tuple[dict[str, Any], ...] = (),
    rollup: str | None = "SUCCESS",
    decision: str | None = "REVIEW_REQUIRED",
    mergeable: str = "MERGEABLE",
    comments: int = 0,
    threads: int = 0,
    head_owner: str | None = None,
    cross: bool = False,
    maintainer_can_modify: bool = False,
) -> dict[str, Any]:
    """A ``ForgePRFull`` node shaped like real ``gh api graphql`` output."""
    owner = head_owner or repo.split("/", 1)[0]
    rollup_obj = (
        {"state": rollup, "contexts": {"nodes": list(checks)}} if rollup is not None else None
    )
    return {
        "id": f"PR_kwDOFake{number:04d}",
        "number": number,
        "title": title,
        "body": body,
        "state": state,
        "isDraft": draft,
        "url": f"https://github.com/{repo}/pull/{number}",
        "createdAt": "2026-11-20T10:00:00Z",
        "updatedAt": "2026-11-27T18:37:57Z",
        "author": {"login": author},
        "headRefName": head,
        "baseRefName": base,
        "headRefOid": head_sha,
        "baseRefOid": base_sha,
        "isCrossRepository": cross,
        "maintainerCanModify": maintainer_can_modify,
        "headRepository": {"nameWithOwner": f"{owner}/{repo.split('/', 1)[1]}"},
        "headRepositoryOwner": {"login": owner},
        "additions": 12,
        "deletions": 3,
        "changedFiles": 2,
        "mergeable": mergeable,
        "mergeStateStatus": "BLOCKED",
        "reviewDecision": decision,
        "labels": {"nodes": [{"name": x} for x in labels]},
        "comments": {"totalCount": comments},
        "reviewThreads": {"totalCount": threads},
        "reviewRequests": {
            "nodes": [
                {"requestedReviewer": {"__typename": "User", "login": u}} for u in review_requests
            ]
            + [{"requestedReviewer": {"__typename": "Team", "slug": t}} for t in team_requests]
            + [{"requestedReviewer": None}]
        },
        "latestReviews": {
            "nodes": [
                {"author": {"login": who}, "state": st, "submittedAt": "2026-11-27T11:48:11Z"}
                for who, st in reviews
            ]
        },
        "commits": {"nodes": [{"commit": {"oid": head_sha, "statusCheckRollup": rollup_obj}}]},
    }


def check_run(
    name: str = "test",
    status: str = "COMPLETED",
    conclusion: str | None = "SUCCESS",
    workflow: str = "CI",
) -> dict[str, Any]:
    return {
        "__typename": "CheckRun",
        "name": name,
        "status": status,
        "conclusion": conclusion,
        "detailsUrl": "https://github.com/acme/widgets/actions/runs/1/job/2",
        "checkSuite": {"workflowRun": {"workflow": {"name": workflow}}},
    }


def status_context(context: str = "ci/legacy", state: str = "PENDING") -> dict[str, Any]:
    return {
        "__typename": "StatusContext",
        "context": context,
        "state": state,
        "targetUrl": "https://ci.example.com/1",
    }


def review_comment_node(
    database_id: int = 1001,
    *,
    author: str = "bob",
    body: str = "Please rename this.",
    state: str = "SUBMITTED",
    original_commit: str = _SHA_HEAD,
    diff_hunk: str = "@@ -1,3 +1,4 @@\n line 1\n+added",
    can_edit: bool = False,
) -> dict[str, Any]:
    return {
        "id": f"PRRC_kwDOFake{database_id}",
        "databaseId": database_id,
        "author": {"login": author},
        "body": body,
        "createdAt": "2026-11-27T11:48:11Z",
        "updatedAt": "2026-11-27T11:48:11Z",
        "lastEditedAt": None,
        "url": f"https://github.com/acme/widgets/pull/1#discussion_r{database_id}",
        "state": state,
        "viewerCanUpdate": can_edit,
        "viewerCanDelete": can_edit,
        "diffHunk": diff_hunk,
        "originalCommit": {"oid": original_commit},
        "commit": {"oid": original_commit},
    }


def thread_node(
    thread_id: str = "PRRT_kwDOFake1",
    *,
    path: str = "src/app.py",
    line: int | None = 2,
    start_line: int | None = None,
    original_line: int | None = None,
    original_start_line: int | None = None,
    side: str = "RIGHT",
    start_side: str | None = None,
    resolved: bool = False,
    outdated: bool = False,
    comments: tuple[dict[str, Any], ...] = (),
) -> dict[str, Any]:
    """A review thread node shaped like real ``gh api graphql`` output."""
    return {
        "id": thread_id,
        "isResolved": resolved,
        "isOutdated": outdated,
        "path": path,
        "line": line,
        "startLine": start_line,
        "originalLine": original_line if original_line is not None else line,
        "originalStartLine": original_start_line,
        "diffSide": side,
        "startDiffSide": start_side,
        "subjectType": "LINE",
        "resolvedBy": {"login": "alice"} if resolved else None,
        "viewerCanResolve": not resolved,
        "viewerCanUnresolve": resolved,
        "viewerCanReply": True,
        "comments": {"nodes": list(comments) or [review_comment_node()]},
    }


def rest_file(
    path: str = "src/app.py",
    patch: str | None = "@@ -1,3 +1,4 @@\n line 1\n+added\n line 2\n line 3",
    *,
    status: str = "modified",
    previous: str | None = None,
) -> dict[str, Any]:
    """An entry of ``GET repos/{o}/{r}/pulls/{n}/files``."""
    adds = sum(1 for ln in (patch or "").split("\n") if ln.startswith("+"))
    dels = sum(1 for ln in (patch or "").split("\n") if ln.startswith("-"))
    d: dict[str, Any] = {
        "sha": "c" * 40,
        "filename": path,
        "status": status,
        "additions": adds,
        "deletions": dels,
        "changes": adds + dels,
        "blob_url": f"https://github.com/acme/widgets/blob/{_SHA_HEAD}/{path}",
        "previous_filename": previous,
    }
    if patch is not None:
        d["patch"] = patch
    return d


def rest_comment(
    comment_id: int = 2001,
    *,
    author: str = "alice",
    body: str = "Thanks!",
    path: str | None = None,
    line: int | None = None,
) -> dict[str, Any]:
    """A REST review comment (``pulls/comments``) or issue comment (no ``path``)."""
    d: dict[str, Any] = {
        "id": comment_id,
        "node_id": f"IC_kwDOFake{comment_id}",
        "user": {"login": author, "id": 1, "type": "User"},
        "body": body,
        "created_at": "2026-11-27T12:00:00Z",
        "updated_at": "2026-11-27T12:00:00Z",
        "html_url": f"https://github.com/acme/widgets/pull/1#issuecomment-{comment_id}",
    }
    if path is not None:
        d.update(path=path, line=line, side="RIGHT", commit_id=_SHA_HEAD)
    return d


def gl_user(username: str = "alice", uid: int = 11) -> dict[str, Any]:
    return {
        "id": uid,
        "username": username,
        "name": username.title(),
        "state": "active",
        "web_url": f"https://gitlab.com/{username}",
    }


def gl_mr(
    iid: int = 1,
    *,
    title: str = "Add the widget frobnicator",
    state: str = "opened",
    draft: bool = False,
    author: str = "alice",
    source: str = "feature/frob",
    target: str = "main",
    head_sha: str = _SHA_HEAD,
    base_sha: str = _SHA_BASE,
    start_sha: str = _SHA_BASE,
    project_id: int = 42,
    source_project_id: int | None = None,
    path: str = "acme/tools/widgets",
    reviewers: tuple[str, ...] = (),
    labels: tuple[str, ...] = (),
    pipeline: str | None = "success",
    detailed_merge_status: str = "mergeable",
    notes: int = 0,
    host: str = "gitlab.com",
) -> dict[str, Any]:
    """``GET projects/:id/merge_requests/:iid`` (fields from the GitLab API docs)."""
    src = source_project_id if source_project_id is not None else project_id
    d: dict[str, Any] = {
        "id": 9000 + iid,
        "iid": iid,
        "project_id": project_id,
        "title": f"Draft: {title}" if draft else title,
        "description": "Frobnicates widgets.",
        "state": state,
        "created_at": "2026-11-20T10:00:00.000Z",
        "updated_at": "2026-11-27T18:37:57.123Z",
        "target_branch": target,
        "source_branch": source,
        "user_notes_count": notes,
        "author": gl_user(author),
        "assignees": [],
        "reviewers": [gl_user(r, 20 + i) for i, r in enumerate(reviewers)],
        "source_project_id": src,
        "target_project_id": project_id,
        "labels": list(labels),
        "draft": draft,
        "work_in_progress": draft,
        "merge_status": "can_be_merged",
        "detailed_merge_status": detailed_merge_status,
        "sha": head_sha,
        "has_conflicts": False,
        "references": {"full": f"{path}!{iid}"},
        "web_url": f"https://{host}/{path}/-/merge_requests/{iid}",
        "changes_count": "2",
        "diff_refs": {"base_sha": base_sha, "head_sha": head_sha, "start_sha": start_sha},
    }
    if pipeline is not None:
        d["head_pipeline"] = {
            "id": 77,
            "project_id": src,
            "status": pipeline,
            "web_url": f"https://{host}/{path}/-/pipelines/77",
        }
    return d


def inbox_pr_node(
    number: int = 1,
    *,
    repo: str = "acme/widgets",
    title: str = "Add the widget frobnicator",
    author: str = "bob",
    head_sha: str = _SHA_HEAD,
    state: str = "OPEN",
    draft: bool = False,
    updated: str = "2026-11-27T18:37:57Z",
    users: tuple[str, ...] = (),
    teams: tuple[str, ...] = (),
    reviews: tuple[tuple[str, str, str], ...] = (),
    host: str = "github.com",
) -> dict[str, Any]:
    """A ``ForgeReviewInbox`` search node (shape of real ``gh api graphql`` output):
    ``users`` / ``teams`` requested, ``reviews`` = (login, state, commit oid)."""
    return {
        "number": number,
        "title": title,
        "url": f"https://{host}/{repo}/pull/{number}",
        "state": state,
        "isDraft": draft,
        "updatedAt": updated,
        "author": {"login": author},
        "headRefOid": head_sha,
        "repository": {"nameWithOwner": repo},
        "reviewRequests": {
            "nodes": [{"requestedReviewer": {"__typename": "User", "login": u}} for u in users]
            + [
                {
                    "requestedReviewer": {
                        "__typename": "Team",
                        "slug": t,
                        "combinedSlug": f"{repo.split('/', 1)[0]}/{t}",
                    }
                }
                for t in teams
            ]
        },
        "latestReviews": {
            "nodes": [
                {
                    "author": {"login": who},
                    "state": st,
                    "submittedAt": "2026-11-26T10:00:00Z",
                    "commit": {"oid": oid},
                }
                for who, st, oid in reviews
            ]
        },
    }


def inbox_search(*nodes: dict[str, Any], viewer: str = "alice", cursor: str | None = None) -> Any:
    """The ``data`` of a ``ForgeReviewInbox`` answer (``cursor`` = there is a next page)."""
    return {
        "viewer": {"login": viewer},
        "search": {
            "issueCount": len(nodes),
            "pageInfo": {"hasNextPage": cursor is not None, "endCursor": cursor},
            "nodes": list(nodes),
        },
    }


def gl_reviewer(username: str = "alice", state: str | None = "unreviewed", uid: int = 11) -> Any:
    """An entry of ``GET …/merge_requests/:iid/reviewers`` (``state=None``: older GitLab)."""
    d: dict[str, Any] = {"user": gl_user(username, uid), "created_at": "2026-11-26T13:34:24Z"}
    if state is not None:
        d["state"] = state
    return d


def gl_approvals(*approved_by: str, required: int = 1) -> dict[str, Any]:
    """``GET …/merge_requests/:iid/approvals``."""
    return {
        "approved": len(approved_by) >= required,
        "approvals_required": required,
        "approvals_left": max(0, required - len(approved_by)),
        "approved_by": [{"user": gl_user(u, 30 + i)} for i, u in enumerate(approved_by)],
    }


def gl_job(name: str = "test", status: str = "success", stage: str = "test") -> dict[str, Any]:
    return {
        "id": 501,
        "name": name,
        "status": status,
        "stage": stage,
        "allow_failure": False,
        "web_url": "https://gitlab.com/acme/tools/widgets/-/jobs/501",
    }


def gl_note(
    note_id: int = 301,
    *,
    author: str = "bob",
    body: str = "Please rename this.",
    position: dict[str, Any] | None = None,
    resolvable: bool = True,
    resolved: bool = False,
    system: bool = False,
    suggestions: tuple[dict[str, Any], ...] | None = None,
) -> dict[str, Any]:
    d: dict[str, Any] = {
        "id": note_id,
        "type": "DiffNote" if position else ("DiscussionNote" if resolvable else None),
        "body": body,
        "attachment": None,
        "author": gl_user(author, 30),
        "created_at": "2026-11-27T11:48:11.000Z",
        "updated_at": "2026-11-27T11:48:11.000Z",
        "system": system,
        "noteable_type": "MergeRequest",
        "resolvable": resolvable,
        "resolved": resolved,
        "resolved_by": gl_user("alice") if resolved else None,
    }
    if position is not None:
        d["position"] = position
        if suggestions is not None:
            d["suggestions"] = list(suggestions)
    return d


def gl_suggestion(
    suggestion_id: int = 901,
    *,
    from_line: int = 2,
    to_line: int = 2,
    from_content: str = "added\n",
    to_content: str = "changed\n",
    applied: bool = False,
) -> dict[str, Any]:
    """An entry of a diff note's ``suggestions`` (``API::Entities::Suggestion``)."""
    return {
        "id": suggestion_id,
        "from_line": from_line,
        "to_line": to_line,
        "appliable": not applied,
        "applied": applied,
        "from_content": from_content,
        "to_content": to_content,
    }


def viewed_files(states: dict[str, str], *, cursor: str | None = None) -> dict[str, Any]:
    """The ``ForgeViewedFiles`` answer: path → ``VIEWED`` / ``UNVIEWED`` / ``DISMISSED``."""
    return {
        "repository": {
            "pullRequest": {
                "files": {
                    "pageInfo": {"hasNextPage": cursor is not None, "endCursor": cursor},
                    "nodes": [{"path": p, "viewerViewedState": st} for p, st in states.items()],
                }
            }
        }
    }


def rest_contents(path: str, text: str, *, blob: str = "d" * 40) -> dict[str, Any]:
    """``GET repos/{o}/{r}/contents/{path}`` of a file (base64 in 60-character lines)."""
    b64 = base64.b64encode(text.encode("utf-8")).decode("ascii")
    return {
        "type": "file",
        "encoding": "base64",
        "size": len(text.encode("utf-8")),
        "name": path.rsplit("/", 1)[-1],
        "path": path,
        "sha": blob,
        "content": "\n".join(b64[i : i + 60] for i in range(0, len(b64), 60)) + "\n",
    }


def gl_file(path: str, text: str | bytes, *, ref: str = _SHA_HEAD) -> dict[str, Any]:
    """``GET projects/:id/repository/files/:path?ref=…`` (the JSON form, base64 content)."""
    data = text.encode("utf-8") if isinstance(text, str) else text
    return {
        "file_name": path.rsplit("/", 1)[-1],
        "file_path": path,
        "size": len(data),
        "encoding": "base64",
        "content_sha256": "e" * 64,
        "ref": ref,
        "blob_id": "b" * 40,
        "commit_id": ref,
        "last_commit_id": ref,
        "content": base64.b64encode(data).decode("ascii"),
    }


def gl_position(
    path: str = "src/app.py",
    *,
    new_line: int | None = 2,
    old_line: int | None = None,
    head_sha: str = _SHA_HEAD,
    base_sha: str = _SHA_BASE,
    start_sha: str = _SHA_BASE,
    line_range: dict[str, Any] | None = None,
    old_path: str | None = None,
) -> dict[str, Any]:
    d: dict[str, Any] = {
        "base_sha": base_sha,
        "start_sha": start_sha,
        "head_sha": head_sha,
        "old_path": old_path or path,
        "new_path": path,
        "position_type": "text",
        "old_line": old_line,
        "new_line": new_line,
    }
    if line_range is not None:
        d["line_range"] = line_range
    return d


def gl_discussion(
    discussion_id: str = "6a9c1750b37d513a43987b574953fceb50b03ce7",
    *,
    notes: tuple[dict[str, Any], ...] = (),
    individual: bool = False,
) -> dict[str, Any]:
    return {
        "id": discussion_id,
        "individual_note": individual,
        "notes": list(notes) or [gl_note()],
    }


def gl_diff(
    path: str = "src/app.py",
    diff: str = "@@ -1,3 +1,4 @@\n line 1\n+added\n line 2\n line 3\n",
    *,
    old_path: str | None = None,
    new_file: bool = False,
    deleted_file: bool = False,
    renamed_file: bool = False,
) -> dict[str, Any]:
    """An entry of ``GET …/merge_requests/:iid/diffs``."""
    return {
        "old_path": old_path or path,
        "new_path": path,
        "a_mode": "100644",
        "b_mode": "100644",
        "diff": diff,
        "new_file": new_file,
        "renamed_file": renamed_file,
        "deleted_file": deleted_file,
        "generated_file": False,
    }


def gl_draft_note(
    draft_id: int = 801,
    *,
    note: str = "Draft remark",
    position: dict[str, Any] | None = None,
    discussion_id: str | None = None,
) -> dict[str, Any]:
    return {
        "id": draft_id,
        "author_id": 11,
        "merge_request_id": 9001,
        "resolve_discussion": False,
        "discussion_id": discussion_id,
        "note": note,
        "commit_id": None,
        "line_code": None,
        "position": position,
    }


# ============================================================================ the fake


def _match_pattern(pattern: str, value: str) -> bool:
    if "*" not in pattern:
        return pattern == value
    rx = ".*".join(re.escape(p) for p in pattern.split("*"))
    return re.fullmatch(rx, value, re.S) is not None


def _subset(want: Any, have: Any) -> bool:
    if isinstance(want, dict):
        if not isinstance(have, dict):
            return False
        return all(k in have and _subset(v, have[k]) for k, v in want.items())
    return want == have


def _retry_sharing[T](fn: Callable[[], T]) -> T:
    """Run ``fn``, retrying a Windows sharing violation (PermissionError) for up to
    about a second — a state file replaced while another process reads it."""
    for _ in range(100):
        try:
            return fn()
        except PermissionError:
            time.sleep(0.01)
    return fn()


class _Lock:
    def __init__(self, path: Path) -> None:
        self.path = path

    def __enter__(self) -> None:
        for _ in range(2000):
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.close(fd)
                return
            except FileExistsError, PermissionError:
                # Windows: PermissionError while the last holder's unlink is still pending
                time.sleep(0.005)
        raise TimeoutError("fake cli lock")

    def __exit__(self, *_: object) -> None:
        with contextlib.suppress(OSError):
            os.unlink(self.path)


def _parse_api(args: list[str]) -> dict[str, Any]:
    method = "GET"
    host = None
    endpoint = None
    paginate = False
    use_input = False
    include = False
    headers: list[str] = []
    i = 0
    while i < len(args):
        a = args[i]
        if a in ("--method", "-X"):
            method = args[i + 1].upper()
            i += 2
            continue
        if a == "--hostname":
            host = args[i + 1]
            i += 2
            continue
        if a in ("--header", "-H"):
            headers.append(args[i + 1])
            i += 2
            continue
        if a == "--input":
            use_input = args[i + 1] == "-"
            i += 2
            continue
        if a == "--paginate":
            paginate = True
            i += 1
            continue
        if a in ("--include", "-i"):
            include = True
            i += 1
            continue
        if endpoint is None and not a.startswith("-"):
            endpoint = a
        i += 1
    return {
        "method": method,
        "host": host,
        "endpoint": endpoint or "",
        "paginate": paginate,
        "input": use_input,
        "headers": headers,
        "include": include,
    }


_REASONS = {200: "OK", 201: "Created", 304: "Not Modified", 403: "Forbidden", 404: "Not Found"}


def _http_head(status: int, headers: dict[str, Any]) -> str:
    lines = [f"HTTP/2.0 {status} {_REASONS.get(status, 'Status')}"]
    lines += [f"{k}: {v}" for k, v in headers.items()]
    return "\r\n".join(lines) + "\r\n\r\n"


def _if_none_match(headers: list[str]) -> str | None:
    for h in headers:
        name, _, value = h.partition(":")
        if name.strip().lower() == "if-none-match":
            return value.strip()
    return None


def _emit(out: Any) -> None:
    """stdout as UTF-8 bytes (like the real CLIs, whatever the console code page)."""
    text = out if isinstance(out, str) else json.dumps(out, ensure_ascii=False)
    sys.stdout.buffer.write(text.encode("utf-8"))
    sys.stdout.buffer.flush()


def _err(text: str) -> None:
    sys.stderr.buffer.write(text.encode("utf-8"))
    sys.stderr.buffer.flush()


def _fail_http(tool: str, status: int, body: Any) -> int:
    _emit(body if body is not None else {"message": f"HTTP {status}"})
    msg = body.get("message") if isinstance(body, dict) else None
    if not isinstance(msg, str):
        msg = {401: "Bad credentials", 403: "Forbidden", 404: "Not Found"}.get(status, "error")
    _err(f"{tool}: {msg} (HTTP {status})\n")
    return 1


def _auth_status(state: dict[str, Any], args: list[str]) -> int:
    tool = state["tool"]
    host = None
    if "--hostname" in args:
        host = args[args.index("--hostname") + 1]
    auth: dict[str, Any] = state.get("auth", {})
    hosts = [host] if host else list(auth) or ["github.com" if tool == "gh" else "gitlab.com"]
    if tool == "gh" and "--json" in args:
        out: dict[str, Any] = {"hosts": {}}
        for h in hosts:
            a = auth.get(h)
            if a:
                out["hosts"][h] = [
                    {
                        "state": a.get("state", "success"),
                        "active": True,
                        "host": h,
                        "login": a["login"],
                        "tokenSource": "keyring",
                        "scopes": a.get("scopes", ""),
                        "gitProtocol": "https",
                    }
                ]
        _emit(out)
        return 0
    rc = 0
    lines: list[str] = []
    for h in hosts:
        a = auth.get(h)
        lines.append(h)
        if a and tool == "gh":
            lines += [
                f"  \u2713 Logged in to {h} account {a['login']} (keyring)",
                "  - Active account: true",
                "  - Git operations protocol: https",
                "  - Token: gho_************************************",
                f"  - Token scopes: {a.get('scopes', '')}",
            ]
        elif a:
            lines += [
                f"  \u2713 Logged in to {h} as {a['login']} (C:\\Users\\x\\glab-cli\\config.yml)",
                f"  \u2713 Git operations for {h} configured to use https protocol.",
                f"  \u2713 API calls for {h} are made over https protocol.",
                "  \u2713 Token: **************************",
            ]
        else:
            rc = 1
            if tool == "gh":
                lines = ["You are not logged into any GitHub hosts. To log in, run: gh auth login"]
            else:
                lines += [
                    f"  x {h}: API call failed: GET https://{h}/api/v4/user: 401 "
                    "{message: 401 Unauthorized}",
                    "  x No token found (checked config file, keyring, and environment variables).",
                ]
    _err("\n".join(lines) + "\n")
    return rc


def _next_response(state: dict[str, Any], state_path: Path, idx: int) -> dict[str, Any]:
    route = state["routes"][idx]
    responses = route["responses"]
    with _Lock(state_path.with_suffix(".lock")):
        counters_path = state_path.with_suffix(".counters.json")
        try:
            counters = json.loads(counters_path.read_text(encoding="utf-8"))
        except OSError, ValueError:
            counters = {}
        key = f"{route['key']}#{json.dumps(route.get('vars'), sort_keys=True)}"
        key += f"#{json.dumps(route.get('body'), sort_keys=True)}#{len(state['routes']) - idx}"
        n = counters.get(key, 0)
        counters[key] = n + 1
        counters_path.write_text(json.dumps(counters), encoding="utf-8")
    return responses[min(n, len(responses) - 1)]


def main(argv: list[str]) -> int:
    state_path = Path(argv[0])
    args = argv[1:]
    state: dict[str, Any] = json.loads(
        _retry_sharing(lambda: state_path.read_text(encoding="utf-8"))
    )
    stdin_text = ""
    try:
        if not sys.stdin.isatty():
            stdin_text = sys.stdin.buffer.read().decode("utf-8")
    except OSError, ValueError:
        stdin_text = ""
    record: dict[str, Any] = {
        "argv": args,
        "stdin": stdin_text,
        "cwd": os.getcwd(),
        "env": {k: os.environ[k] for k in _RECORD_ENV if k in os.environ},
    }
    rc = 0
    try:
        if args[:1] == ["api"]:
            rc = _api(state, state_path, args[1:], stdin_text, record)
        elif args[:2] == ["auth", "status"]:
            record["key"] = "auth status"
            rc = _auth_status(state, args)
        elif args[:1] in (["--version"], ["version"]):
            record["key"] = "version"
            _emit(state.get("version", "") + "\n")
        else:
            rc = _command(state, args, record)
    finally:
        _append_record(state, state_path, record)
    return rc


def _append_record(state: dict[str, Any], state_path: Path, record: dict[str, Any]) -> None:
    """Append ``record`` as one line, one process at a time (see the module doc)."""
    line = (json.dumps(record) + "\n").encode("utf-8")
    with _Lock(state_path.with_suffix(".calls.lock")), open(state["calls"], "ab") as f:
        f.write(line)


def _api(
    state: dict[str, Any],
    state_path: Path,
    args: list[str],
    stdin_text: str,
    record: dict[str, Any],
) -> int:
    tool = state["tool"]
    req = _parse_api(args)
    record.update(req)
    body: Any = None
    if req["input"] and stdin_text:
        try:
            body = json.loads(stdin_text)
        except ValueError:
            body = stdin_text
    variables: dict[str, Any] = {}
    if req["endpoint"] == "graphql":
        query = body.get("query", "") if isinstance(body, dict) else ""
        variables = (body.get("variables") or {}) if isinstance(body, dict) else {}
        m = re.search(r"\b(query|mutation)\s+(\w+)", query)
        key = f"graphql {m.group(2) if m else '?'}"
        record["vars"] = variables
    else:
        key = f"{req['method']} {req['endpoint']}"
        record["body"] = body
    record["key"] = key
    for idx, route in enumerate(state["routes"]):
        if not _match_pattern(route["key"], key):
            continue
        if "vars" in route and not _subset(route["vars"], variables):
            continue
        if "body" in route and not _subset(route["body"], body):
            continue
        resp = _next_response(state, state_path, idx)
        if resp.get("sleep"):
            time.sleep(float(resp["sleep"]))
        if resp.get("stderr"):
            _err(resp["stderr"])
        status = int(resp.get("status", 200))
        if resp.get("text") is not None:
            _emit(resp["text"])
            return int(resp.get("rc") or 0)
        etag = resp.get("etag")
        if etag is not None and status < 400 and _if_none_match(req["headers"]) == etag:
            if req["include"]:
                _emit(_http_head(304, {"Etag": etag}))
            _err(f"{tool}: HTTP 304\n")
            return 1
        if req["include"]:
            extra = dict(resp.get("headers") or {})
            if etag is not None:
                extra["Etag"] = etag
            _emit(_http_head(status, extra))
        if status >= 400:
            return _fail_http(tool, status, resp.get("json"))
        if req["paginate"] and resp.get("pages") is not None:
            for page in resp["pages"]:
                _emit(page)
        else:
            payload = resp.get("json")
            if payload is not None:
                _emit(payload)
            if isinstance(payload, dict) and payload.get("errors"):
                first = payload["errors"][0]
                msg = first.get("message", "error") if isinstance(first, dict) else str(first)
                _err(f"{tool}: {msg}\n")
                return 1
        rc = resp.get("rc")
        return int(rc) if rc is not None else 0
    return _fail_http(tool, 404, {"message": f"Not Found (fake: no route for {key})"})


def _command(state: dict[str, Any], args: list[str], record: dict[str, Any]) -> int:
    record["key"] = " ".join(args[:2])
    for c in state.get("commands", []):
        pat: list[str] = c["argv"]
        if len(args) < len(pat):
            continue
        if all(p == "*" or fnmatch.fnmatchcase(a, p) for p, a in zip(pat, args, strict=False)):
            if c.get("sleep"):
                time.sleep(float(c["sleep"]))
            for g in c.get("git", []):
                flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                subprocess.run(["git", *g], check=True, capture_output=True, creationflags=flags)
            if c.get("stdout"):
                _emit(c["stdout"])
            if c.get("stderr"):
                _err(c["stderr"])
            return int(c.get("rc", 0))
    _err(f"{state['tool']}: fake: unknown command {' '.join(args)}\n")
    return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
