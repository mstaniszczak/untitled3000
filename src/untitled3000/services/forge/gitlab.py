"""GitLab merge requests through ``glab api`` (GitLab REST API v4).

Built from the GitLab API documentation (``glab`` is not installed on the development
machine; the tests use a fake ``glab``). Endpoints, all under
``projects/<url-encoded path>/merge_requests``:

* list / view: ``GET merge_requests?state=…&scope=…&reviewer_username=…`` (conditional:
  ``If-None-Match`` with the page's last ``ETag``, ``304`` = the page kept), ``GET …/:iid``
  (+ ``…/approvals``, ``projects/:id/pipelines/:pid/jobs`` for the checks),
* files: ``GET …/:iid/diffs`` (GitLab ≥ 15.7; falls back to ``…/:iid/changes``),
* threads: ``GET …/:iid/discussions`` (+ ``…/draft_notes``, the viewer's pending review),
* comments: ``POST …/discussions`` (with a ``position``: ``base_sha`` / ``start_sha`` /
  ``head_sha``, ``old_line`` / ``new_line``, ``line_range`` for multi-line), replies
  ``POST …/discussions/:id/notes``, resolve ``PUT …/discussions/:id``, edit / delete
  ``…/notes/:note_id``,
* pending review = draft notes: ``POST …/draft_notes`` (``position`` or
  ``in_reply_to_discussion_id``), ``POST …/draft_notes/bulk_publish``, approve
  ``POST …/approve``, ``POST …/unapprove``,
* create ``POST projects/:id/merge_requests``; draft ↔ ready by the ``Draft:`` title prefix
  (works on every GitLab version); merge ``PUT …/:iid/merge``.

Request bodies are JSON on stdin (``glab api --input - -H "Content-Type: application/json"``).
Checkout is plain git (fetch of the branch / ``refs/merge-requests/<iid>/head``), logged by
the git runner.
"""

from __future__ import annotations

import asyncio
import hashlib
import re
from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import datetime
from typing import Any, cast
from urllib.parse import quote, urlencode

from untitled3000.core.gitdiff import Hunk
from untitled3000.core.review_lines import find_diff_line, gitlab_positions
from untitled3000.services.forge.approval import approval_blocker
from untitled3000.services.forge.errors import (
    ForgeAuthError,
    ForgeError,
    ForgeException,
    ForgeNotFound,
    ForgeUnsupported,
)
from untitled3000.services.forge.models import (
    ChangedFile,
    ChangeRequest,
    CheckConclusion,
    CheckRun,
    ChecksState,
    ChecksSummary,
    CheckStatus,
    Comment,
    CreateResult,
    CRState,
    DiffPosition,
    FileStatus,
    ListFilter,
    Mergeable,
    MergeMethod,
    Page,
    PendingReview,
    Review,
    Reviewer,
    ReviewThread,
    Side,
    Suggestion,
    Verdict,
)
from untitled3000.services.forge.provider import ForgeRepo, decode_file_payload
from untitled3000.services.forge.runner import NETWORK_TIMEOUT
from untitled3000.services.forge.suggestions import parse_suggestions

_DRAFT_RE = re.compile(r"^\s*(?:\[draft\]|\(draft\)|draft:|draft\s*-|\[wip\]|wip:)\s*", re.I)
DRAFTS_ID = "drafts"


def _dt(v: Any) -> datetime | None:
    if not isinstance(v, str) or not v:
        return None
    try:
        return datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError:
        return None


def _int(v: Any) -> int | None:
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def _str(v: Any) -> str:
    return v if isinstance(v, str) else ""


def _user(v: Any) -> str:
    if isinstance(v, dict):
        name = cast(dict[str, Any], v).get("username")
        if isinstance(name, str):
            return name
    return "ghost"


def _dicts(v: Any) -> list[dict[str, Any]]:
    return [x for x in cast(list[Any], v) if isinstance(x, dict)] if isinstance(v, list) else []


def strip_draft(title: str) -> str:
    """``"Draft: Fix it"`` → ``"Fix it"`` (also ``[Draft]``, ``(Draft)``, ``WIP:``)."""
    prev = None
    t = title
    while prev != t:
        prev = t
        t = _DRAFT_RE.sub("", t, count=1)
    return t.strip()


def line_code(path: str, old_pos: int, new_pos: int) -> str:
    """GitLab's ``line_code``: ``<sha1(path)>_<old>_<new>``."""
    return f"{hashlib.sha1(path.encode('utf-8')).hexdigest()}_{old_pos}_{new_pos}"


_STATE: dict[str, CRState] = {
    "opened": "open",
    "closed": "closed",
    "merged": "merged",
    "locked": "open",
}
_PIPELINE: dict[str, ChecksState] = {
    "success": "success",
    "failed": "failure",
    "running": "pending",
    "pending": "pending",
    "created": "pending",
    "waiting_for_resource": "pending",
    "preparing": "pending",
    "scheduled": "pending",
    "waiting_for_callback": "pending",
    "canceled": "neutral",
    "canceling": "neutral",
    "skipped": "neutral",
    "manual": "neutral",
}
_JOB_STATUS: dict[str, tuple[CheckStatus, CheckConclusion | None]] = {
    "created": ("queued", None),
    "pending": ("queued", None),
    "waiting_for_resource": ("queued", None),
    "preparing": ("queued", None),
    "scheduled": ("queued", None),
    "running": ("in_progress", None),
    "success": ("completed", "success"),
    "failed": ("completed", "failure"),
    "canceled": ("completed", "cancelled"),
    "canceling": ("in_progress", None),
    "skipped": ("completed", "skipped"),
    "manual": ("completed", "manual"),
}


def _mergeable(mr: Mapping[str, Any]) -> tuple[Mergeable, str]:
    detailed = _str(mr.get("detailed_merge_status"))
    simple = _str(mr.get("merge_status"))
    raw = detailed or simple
    if mr.get("has_conflicts") or detailed in ("conflict", "broken_status"):
        return "conflicting", raw
    if detailed == "mergeable" or (not detailed and simple == "can_be_merged"):
        return "mergeable", raw
    if not detailed and simple == "cannot_be_merged":
        return "conflicting", raw
    return "unknown", raw


def _opt_bool(v: Any) -> bool | None:
    return v if isinstance(v, bool) else None


def parse_merge_request(
    mr: Mapping[str, Any],
    *,
    approvals: Mapping[str, Any] | None = None,
    jobs: list[dict[str, Any]] | None = None,
    viewer: str | None = None,
) -> ChangeRequest:
    """A merge request (REST) [+ its approvals, pipeline jobs, the viewer's login] →
    :class:`ChangeRequest`."""
    refs = mr.get("diff_refs")
    refs_d = cast(dict[str, Any], refs) if isinstance(refs, dict) else {}
    labels_raw = mr.get("labels")
    labels: list[str] = []
    for lb in cast(list[Any], labels_raw) if isinstance(labels_raw, list) else []:
        if isinstance(lb, str):
            labels.append(lb)
        elif isinstance(lb, dict) and isinstance(cast(dict[str, Any], lb).get("name"), str):
            labels.append(cast(dict[str, Any], lb)["name"])
    reviewers: dict[str, Reviewer] = {
        _user(r): Reviewer(_user(r), "requested") for r in _dicts(mr.get("reviewers"))
    }
    reviews: list[Review] = []
    approvals_required = approvals_left = None
    decision = None
    can_approve = has_approved = None
    if approvals is not None:
        can_approve = _opt_bool(approvals.get("user_can_approve"))
        has_approved = _opt_bool(approvals.get("user_has_approved"))
        for a in _dicts(approvals.get("approved_by")):
            who = _user(a.get("user"))
            reviews.append(Review(who, "approved", None))
            reviewers[who] = Reviewer(who, "approved")
        approvals_required = _int(approvals.get("approvals_required"))
        approvals_left = _int(approvals.get("approvals_left"))
        if approvals.get("approved") is True and reviews:
            decision = "approved"
        elif approvals_left:
            decision = "review_required"
    pipeline = mr.get("head_pipeline") or mr.get("pipeline")
    checks = ChecksSummary()
    if isinstance(pipeline, dict):
        p = cast(dict[str, Any], pipeline)
        runs: list[CheckRun] = []
        for j in jobs or []:
            status, concl = _JOB_STATUS.get(_str(j.get("status")), ("queued", None))
            if j.get("allow_failure") and concl == "failure":
                concl = "neutral"
            runs.append(
                CheckRun(
                    _str(j.get("name")), status, concl, _str(j.get("web_url")), _str(j.get("stage"))
                )
            )
        checks = ChecksSummary(
            _PIPELINE.get(_str(p.get("status")), "none"), tuple(runs), _str(p.get("web_url"))
        )
    mergeable, raw_status = _mergeable(mr)
    changes = _str(mr.get("changes_count"))
    draft = bool(mr.get("draft", mr.get("work_in_progress", False)))
    src_id, tgt_id = _int(mr.get("source_project_id")), _int(mr.get("target_project_id"))
    references = mr.get("references")
    full_ref = (
        _str(cast(dict[str, Any], references).get("full")) if isinstance(references, dict) else ""
    )
    return ChangeRequest(
        provider="gitlab",
        number=int(mr.get("iid") or 0),
        title=_str(mr.get("title")),
        state=_STATE.get(_str(mr.get("state")), "open"),
        url=_str(mr.get("web_url")),
        author=_user(mr.get("author")),
        body=_str(mr.get("description")),
        draft=draft,
        source_branch=_str(mr.get("source_branch")),
        target_branch=_str(mr.get("target_branch")),
        head_sha=_str(refs_d.get("head_sha")) or _str(mr.get("sha")),
        base_sha=_str(refs_d.get("base_sha")),
        start_sha=_str(refs_d.get("start_sha")),
        node_id=str(mr.get("id") or ""),
        created=_dt(mr.get("created_at")),
        updated=_dt(mr.get("updated_at")),
        labels=tuple(labels),
        reviewers=tuple(reviewers.values()),
        reviews=tuple(reviews),
        review_decision=cast(Any, decision),
        approvals_required=approvals_required,
        approvals_left=approvals_left,
        viewer_can_approve=can_approve,
        viewer_has_approved=has_approved,
        viewer_is_author=(_user(mr.get("author")) == viewer) if viewer else None,
        mergeable=mergeable,
        merge_status=raw_status,
        checks=checks,
        comments_count=_int(mr.get("user_notes_count")) or 0,
        threads_count=None,
        changed_files=int(changes) if changes.isdigit() else None,
        cross_repository=src_id is not None and tgt_id is not None and src_id != tgt_id,
        source_repository=full_ref.split("!", 1)[0] if src_id != tgt_id else "",
        source_project_id=src_id,
        target_project_id=tgt_id,
    )


def _with_host_suggestions(parsed: tuple[Suggestion, ...], raw: Any) -> tuple[Suggestion, ...]:
    """The body's suggestion blocks with GitLab's ids / applied flags (a diff note's
    ``suggestions``, in the same order)."""
    hosts = _dicts(raw)
    if not hosts or len(hosts) != len(parsed):
        return parsed
    return tuple(
        replace(s, host_id=_int(h.get("id")), applied=bool(h.get("applied")))
        for s, h in zip(parsed, hosts, strict=True)
    )


def parse_note(n: Mapping[str, Any], *, viewer: str | None = None, kind: str = "review") -> Comment:
    body = _str(n.get("body"))
    author = _user(n.get("author"))
    created, updated = _dt(n.get("created_at")), _dt(n.get("updated_at"))
    mine = viewer is not None and author == viewer
    nid = _int(n.get("id"))
    return Comment(
        id=str(nid if nid is not None else ""),
        author=author,
        body=body,
        created=created,
        updated=updated,
        edited=bool(n.get("last_edited_at")),
        url="",
        database_id=nid,
        kind="general" if kind == "general" else "review",
        system=bool(n.get("system")),
        viewer_can_edit=mine,
        viewer_can_delete=mine,
        suggestions=_with_host_suggestions(parse_suggestions(body), n.get("suggestions")),
    )


def parse_draft_note(d: Mapping[str, Any], *, viewer: str | None = None) -> Comment:
    body = _str(d.get("note"))
    did = _int(d.get("id"))
    return Comment(
        id=f"draft:{did}",
        author=viewer or "",
        body=body,
        database_id=did,
        pending=True,
        viewer_can_edit=True,
        viewer_can_delete=True,
        suggestions=parse_suggestions(body),
    )


def _position(p: Mapping[str, Any]) -> DiffPosition | None:
    new_path = _str(p.get("new_path"))
    old_path = _str(p.get("old_path"))
    path = new_path or old_path
    if not path:
        return None
    new_line, old_line = _int(p.get("new_line")), _int(p.get("old_line"))
    side: Side = "new" if new_line is not None else "old"
    line = new_line if new_line is not None else old_line
    if line is None:  # a file-level position (image / file note)
        line = 0
    start_line = start_old = start_new = None
    start_side: Side | None = None
    lr = p.get("line_range")
    if isinstance(lr, dict):
        start = cast(dict[str, Any], lr).get("start")
        if isinstance(start, dict):
            s = cast(dict[str, Any], start)
            start_new, start_old = _int(s.get("new_line")), _int(s.get("old_line"))
            start_side = "new" if start_new is not None else "old"
            start_line = start_new if start_new is not None else start_old
    return DiffPosition(
        path=path,
        side=side,
        line=line,
        old_path=old_path if old_path and old_path != path else None,
        start_line=start_line,
        start_side=start_side,
        old_line=old_line,
        new_line=new_line,
        start_old_line=start_old,
        start_new_line=start_new,
        kind=" " if new_line is not None and old_line is not None else ("+" if new_line else "-"),
        head_sha=_str(p.get("head_sha")),
        base_sha=_str(p.get("base_sha")),
        start_sha=_str(p.get("start_sha")),
    )


def parse_discussion(
    d: Mapping[str, Any], *, head_sha: str = "", viewer: str | None = None
) -> ReviewThread | None:
    """A discussion → :class:`ReviewThread` (None for system-only discussions)."""
    notes = [n for n in _dicts(d.get("notes")) if not n.get("system")]
    if not notes:
        return None
    first = notes[0]
    comments = tuple(parse_note(n, viewer=viewer) for n in notes)
    pos_raw = first.get("position")
    pos = _position(cast(dict[str, Any], pos_raw)) if isinstance(pos_raw, dict) else None
    resolvable = any(n.get("resolvable") for n in notes)
    resolved = resolvable and all(n.get("resolved") for n in notes if n.get("resolvable"))
    resolved_by = first.get("resolved_by")
    if pos is None:
        return ReviewThread(
            id=_str(d.get("id")),
            path=None,
            resolved=resolved,
            resolvable=resolvable,
            resolved_by=_user(resolved_by) if isinstance(resolved_by, dict) else None,
            comments=comments,
            viewer_can_resolve=resolvable,
        )
    commit = pos.head_sha or None
    outdated = bool(head_sha and commit and commit != head_sha)
    line = pos.line or None
    start = pos.start_line if pos.start_line is not None and pos.start_line != pos.line else None
    return ReviewThread(
        id=_str(d.get("id")),
        path=pos.path,
        side=pos.side,
        line=line,
        start_line=start,
        start_side=pos.start_side if start is not None else None,
        original_line=line,
        original_start_line=start,
        commit=commit,
        old_path=pos.old_path,
        resolved=resolved,
        resolvable=resolvable,
        outdated=outdated,
        resolved_by=_user(resolved_by) if isinstance(resolved_by, dict) else None,
        comments=comments,
        position=pos,
        viewer_can_resolve=resolvable,
    )


def parse_diff_entry(e: Mapping[str, Any]) -> ChangedFile:
    new_path, old_path = _str(e.get("new_path")), _str(e.get("old_path"))
    status: FileStatus = "modified"
    if e.get("new_file"):
        status = "added"
    elif e.get("deleted_file"):
        status = "deleted"
    elif e.get("renamed_file"):
        status = "renamed"
    diff = e.get("diff")
    patch = diff if isinstance(diff, str) and diff else None
    adds = dels = 0
    if patch:
        for line in patch.split("\n"):
            if line.startswith("+"):
                adds += 1
            elif line.startswith("-"):
                dels += 1
    too_large = bool(e.get("too_large")) or bool(e.get("collapsed"))
    binary = patch is None and not too_large and status != "renamed"
    if patch is not None and patch.startswith("Binary files"):
        patch, binary = None, True
    return ChangedFile(
        path=new_path or old_path,
        status=status,
        old_path=old_path if old_path and old_path != new_path else None,
        additions=adds,
        deletions=dels,
        patch=patch,
        binary=binary,
    )


LIST_CACHE_SIZE = 32  # list pages kept per repository for conditional requests


M_REQUEST_CHANGES = """
mutation ForgeRequestChanges($path: ID!, $iid: String!) {
  mergeRequestRequestChanges(input: {projectPath: $path, iid: $iid}) { errors }
}
"""


class GitLabRepo(ForgeRepo):
    kind = "gitlab"
    comments_outside_diff = True
    can_unapprove = True
    can_request_changes = True  # GraphQL mergeRequestRequestChanges (GitLab 16.9+)
    viewed_local = True  # GitLab's "viewed" checkboxes are browser-local; ours are too

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        # list endpoint → (ETag, page): asked again with If-None-Match, 304 = the same page
        self._lists: dict[str, tuple[str, Page[ChangeRequest]]] = {}
        # merge request number → the running discussions request (threads + comments share it)
        self._discussions_running: dict[int, asyncio.Future[list[dict[str, Any]]]] = {}

    @property
    def _mr(self) -> str:
        return f"projects/{self.ref.project_id}/merge_requests"

    async def _api(
        self, endpoint: str, *, method: str = "GET", body: Any = None, paginate: bool = False
    ) -> Any:
        return await self.cli.api(
            endpoint,
            method=method,
            body=body,
            host=self.ref.host,
            paginate=paginate,
        )

    # ------------------------------------------------------------------ identity

    async def viewer(self) -> str:
        if self._viewer is None:
            data = await self._api("user")
            self._viewer = _user(data)
        return self._viewer

    async def _project(self) -> dict[str, Any]:
        data = await self._api(f"projects/{self.ref.project_id}")
        return cast(dict[str, Any], data) if isinstance(data, dict) else {}

    async def default_branch(self) -> str:
        name = _str((await self._project()).get("default_branch"))
        if not name:
            raise ForgeException(f"{self.ref.path} has no default branch (empty project?)")
        return name

    # ------------------------------------------------------------------ reads

    async def list_change_requests(
        self, filter: ListFilter = "open", *, limit: int | None = None, cursor: str | None = None
    ) -> Page[ChangeRequest]:
        per_page = max(1, min(limit or self.list_limit, 100))
        page = int(cursor) if cursor and cursor.isdigit() else 1
        params: dict[str, Any] = {
            "per_page": per_page,
            "page": page,
            "order_by": "updated_at",
            "sort": "desc",
        }
        state = {"closed": "closed", "merged": "merged", "all": "all"}.get(filter, "opened")
        params["state"] = state
        if filter == "mine":
            params["scope"] = "created_by_me"
        elif filter == "assigned":
            params["scope"] = "assigned_to_me"
        elif filter == "review_requested":
            params["reviewer_username"] = await self.viewer()
        endpoint = f"{self._mr}?{urlencode(params)}"
        known = self._lists.get(endpoint)
        res = await self.cli.api_conditional(
            endpoint, host=self.ref.host, etag=known[0] if known is not None else None
        )
        if res.not_modified and known is not None:
            return known[1]
        rows = _dicts(res.data)
        items = tuple(parse_merge_request(r) for r in rows)
        nxt = str(page + 1) if len(rows) >= per_page else None
        result = Page(items, nxt, None)
        self._lists.pop(endpoint, None)
        if res.etag:
            self._lists[endpoint] = (res.etag, result)
            while len(self._lists) > LIST_CACHE_SIZE:
                del self._lists[next(iter(self._lists))]
        return result

    async def get(self, number: int) -> ChangeRequest:
        mr_data, approvals, viewer = await asyncio.gather(
            self._api(f"{self._mr}/{number}"), self._approvals(number), self._viewer_or_none()
        )
        if not isinstance(mr_data, dict):
            raise ForgeException(f"merge request !{number} not found in {self.ref.path}")
        mr = cast(dict[str, Any], mr_data)
        jobs: list[dict[str, Any]] | None = None
        pipeline = mr.get("head_pipeline")
        if isinstance(pipeline, dict):
            pid = _int(cast(dict[str, Any], pipeline).get("id"))
            project = _int(cast(dict[str, Any], pipeline).get("project_id")) or _int(
                mr.get("source_project_id")
            )
            if pid is not None:
                try:
                    jobs = _dicts(
                        await self._api(
                            f"projects/{project or self.ref.project_id}/pipelines/{pid}/jobs"
                            "?per_page=100",
                            paginate=True,
                        )
                    )
                except ForgeException:
                    jobs = None  # e.g. no access to a fork's pipeline
        return parse_merge_request(mr, approvals=approvals, jobs=jobs, viewer=viewer)

    async def recheck(self, cr: ChangeRequest) -> ChangeRequest:
        """One request: no approvals, no pipeline jobs (:meth:`get` reads those in two
        steps)."""
        data, viewer = await asyncio.gather(
            self._api(f"{self._mr}/{cr.number}"), self._viewer_or_none()
        )
        if not isinstance(data, dict):
            raise ForgeException(f"merge request !{cr.number} not found in {self.ref.path}")
        return parse_merge_request(cast(dict[str, Any], data), viewer=viewer)

    async def _viewer_or_none(self) -> str | None:
        """The viewer's login for "did I write it"; not worth failing a view for."""
        try:
            return await self.viewer() or None
        except ForgeException:
            return None

    async def _approvals(self, number: int) -> dict[str, Any] | None:
        try:
            data = await self._api(f"{self._mr}/{number}/approvals")
        except ForgeNotFound:
            return None
        return cast(dict[str, Any], data) if isinstance(data, dict) else None

    async def find_by_branch(
        self, branch: str, *, source_path: str | None = None
    ) -> ChangeRequest | None:
        params = {
            "source_branch": branch,
            "state": "all",
            "order_by": "updated_at",
            "sort": "desc",
            "per_page": 20,
        }
        rows = _dicts(await self._api(f"{self._mr}?{urlencode(params)}"))
        if source_path and source_path != self.ref.path:
            source_id = _int((await self._project_of(source_path)).get("id"))
            rows = [r for r in rows if _int(r.get("source_project_id")) == source_id]
        else:
            rows = [
                r
                for r in rows
                if r.get("source_project_id") is None
                or r.get("source_project_id") == r.get("target_project_id")
            ]
        if not rows:
            return None
        best = next((r for r in rows if r.get("state") == "opened"), rows[0])
        return parse_merge_request(best)

    async def _project_of(self, path: str) -> dict[str, Any]:
        try:
            data = await self._api(f"projects/{quote(path, safe='')}")
        except ForgeNotFound:
            return {}
        return cast(dict[str, Any], data) if isinstance(data, dict) else {}

    async def files(self, cr: ChangeRequest) -> list[ChangedFile]:
        try:
            data = await self._api(f"{self._mr}/{cr.number}/diffs?per_page=100", paginate=True)
            rows = _dicts(data)
        except ForgeNotFound:  # GitLab < 15.7
            data = await self._api(f"{self._mr}/{cr.number}/changes")
            rows = (
                _dicts(cast(dict[str, Any], data).get("changes")) if isinstance(data, dict) else []
            )
        return [parse_diff_entry(r) for r in rows]

    async def _discussions(self, cr: ChangeRequest) -> list[dict[str, Any]]:
        """All discussions of ``cr``; callers that ask while a request for the same merge
        request is running (``threads`` + ``comments`` of one details load) share it."""
        number = cr.number
        running = self._discussions_running.get(number)
        if running is None or running.get_loop() is not asyncio.get_running_loop():

            async def fetch() -> list[dict[str, Any]]:
                return _dicts(
                    await self._api(f"{self._mr}/{number}/discussions?per_page=100", paginate=True)
                )

            task = asyncio.ensure_future(fetch())
            self._discussions_running[number] = task

            def forget(t: asyncio.Future[list[dict[str, Any]]]) -> None:
                if self._discussions_running.get(number) is t:
                    del self._discussions_running[number]
                if not t.cancelled():
                    t.exception()  # retrieved: every waiter may have gone meanwhile

            task.add_done_callback(forget)
            running = task
        return await asyncio.shield(running)

    async def _draft_notes(self, cr: ChangeRequest) -> list[dict[str, Any]]:
        try:
            return _dicts(
                await self._api(f"{self._mr}/{cr.number}/draft_notes?per_page=100", paginate=True)
            )
        except ForgeNotFound:
            return []

    async def threads(self, cr: ChangeRequest) -> list[ReviewThread]:
        return self._threads_of(cr, *await self._notes(cr))

    async def review_state(
        self, cr: ChangeRequest
    ) -> tuple[list[ReviewThread], PendingReview | None]:
        discussions, drafts = await self._notes(cr)  # the drafts are in both answers
        pending = self._pending_of(drafts) if cr.is_open else None
        return self._threads_of(cr, discussions, drafts), pending

    async def _notes(self, cr: ChangeRequest) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        return await asyncio.gather(self._discussions(cr), self._draft_notes(cr))

    def _threads_of(
        self, cr: ChangeRequest, discussions: list[dict[str, Any]], drafts: list[dict[str, Any]]
    ) -> list[ReviewThread]:
        viewer = self._viewer
        threads: list[ReviewThread] = []
        by_id: dict[str, int] = {}
        for d in discussions:
            if d.get("individual_note"):
                continue
            t = parse_discussion(d, head_sha=cr.head_sha, viewer=viewer)
            if t is not None:
                by_id[t.id] = len(threads)
                threads.append(t)
        for dn in drafts:
            c = parse_draft_note(dn, viewer=viewer)
            parent = _str(dn.get("discussion_id")) or _str(dn.get("in_reply_to_discussion_id"))
            if parent and parent in by_id:
                i = by_id[parent]
                t = threads[i]
                threads[i] = _with_comment(t, c)
                continue
            pos_raw = dn.get("position")
            pos = _position(cast(dict[str, Any], pos_raw)) if isinstance(pos_raw, dict) else None
            if pos is None:
                continue  # a pending general comment: shown by comments()
            start = pos.start_line if pos.start_line != pos.line else None
            threads.append(
                ReviewThread(
                    id=c.id,
                    path=pos.path,
                    side=pos.side,
                    line=pos.line or None,
                    start_line=start,
                    start_side=pos.start_side if start is not None else None,
                    original_line=pos.line or None,
                    original_start_line=start,
                    commit=pos.head_sha or cr.head_sha or None,
                    old_path=pos.old_path,
                    resolvable=False,
                    comments=(c,),
                    position=pos,
                    viewer_can_resolve=False,
                    viewer_can_reply=False,
                )
            )
        return threads

    async def comments(self, cr: ChangeRequest) -> list[Comment]:
        out: list[Comment] = []
        for d in await self._discussions(cr):
            if not d.get("individual_note"):
                continue
            for n in _dicts(d.get("notes")):
                if n.get("system") or n.get("position"):
                    continue
                out.append(parse_note(n, viewer=self._viewer, kind="general"))
        return out

    # ------------------------------------------------------------------ writes

    async def _user_ids(self, names: tuple[str, ...]) -> tuple[list[int], list[str]]:
        ids: list[int] = []
        missing: list[str] = []
        for name in names:
            rows = _dicts(await self._api(f"users?{urlencode({'username': name})}"))
            uid = _int(rows[0].get("id")) if rows else None
            if uid is None:
                missing.append(name)
            else:
                ids.append(uid)
        return ids, missing

    async def _create(
        self,
        head_branch: str,
        source_path: str,
        base: str,
        *,
        title: str,
        body: str,
        draft: bool,
        reviewers: tuple[str, ...],
        labels: tuple[str, ...],
        pushed: bool,
    ) -> CreateResult:
        warnings: list[str] = []
        req: dict[str, Any] = {
            "source_branch": head_branch,
            "target_branch": base,
            "title": f"Draft: {strip_draft(title)}" if draft else title,
            "description": body,
        }
        project = self.ref.project_id
        if source_path != self.ref.path:  # from a fork: created in the fork, targets us
            target = _int((await self._project()).get("id"))
            if target is None:
                raise ForgeException(f"cannot read the project id of {self.ref.path}")
            req["target_project_id"] = target
            project = quote(source_path, safe="")
        if labels:
            req["labels"] = ",".join(labels)
        if reviewers:
            ids, missing = await self._user_ids(reviewers)
            if ids:
                req["reviewer_ids"] = ids
            if missing:
                warnings.append("unknown reviewers: " + ", ".join(missing))
        data = await self._api(f"projects/{project}/merge_requests", method="POST", body=req)
        iid = _int(cast(dict[str, Any], data).get("iid")) if isinstance(data, dict) else None
        if iid is None:
            raise ForgeException("GitLab did not return the new merge request's iid")
        return CreateResult(await self.get(iid), pushed, tuple(warnings))

    async def set_draft(self, cr: ChangeRequest, draft: bool) -> ChangeRequest:
        if cr.draft == draft:
            return cr
        base = strip_draft(cr.title)
        title = f"Draft: {base}" if draft else base
        await self._api(f"{self._mr}/{cr.number}", method="PUT", body={"title": title})
        return await self.get(cr.number)

    async def checkout(self, cr: ChangeRequest) -> str:
        remote = self.ref.remote or "origin"
        local = {b.name for b in await self.git.branches(remotes=False)}
        if not cr.cross_repository and cr.source_branch:
            branch = cr.source_branch
            tracking = f"refs/remotes/{remote}/{branch}"
            await self.git.git(
                "fetch",
                remote,
                f"+refs/heads/{branch}:{tracking}",
                write=True,
                timeout=NETWORK_TIMEOUT,
            )
            if branch in local:
                await self.git.checkout(branch)
            else:
                await self.git.git(
                    "switch", "--track", "-c", branch, f"{remote}/{branch}", write=True
                )
            return branch
        branch = f"mr/{cr.number}"
        ref = f"refs/remotes/{remote}/merge-requests/{cr.number}"
        await self.git.git(
            "fetch",
            remote,
            f"+refs/merge-requests/{cr.number}/head:{ref}",
            write=True,
            timeout=NETWORK_TIMEOUT,
        )
        if branch in local:
            await self.git.checkout(branch)
            await self.git.git("merge", "--ff-only", ref, write=True)
        else:
            await self.git.git("switch", "-c", branch, ref, write=True)
        return branch

    async def merge(
        self, cr: ChangeRequest, method: MergeMethod = "merge", *, delete_branch: bool = False
    ) -> None:
        if method == "rebase":
            raise ForgeUnsupported(
                "GitLab's merge method is a project setting; use merge or squash"
            )
        body: dict[str, Any] = {"sha": cr.head_sha, "squash": method == "squash"}
        if delete_branch:
            body["should_remove_source_branch"] = True
        await self._api(f"{self._mr}/{cr.number}/merge", method="PUT", body=body)

    # ------------------------------------------------------------------ comments

    async def _full(self, cr: ChangeRequest) -> ChangeRequest:
        """Positions need the diff refs, which only the single-MR endpoint returns."""
        if cr.base_sha and cr.start_sha and cr.head_sha:
            return cr
        return await self.get(cr.number)

    async def _position_payload(self, cr: ChangeRequest, p: DiffPosition) -> dict[str, Any]:
        cr = await self._full(cr)
        pos: dict[str, Any] = {
            "position_type": "text",
            "base_sha": p.base_sha or cr.base_sha,
            "start_sha": p.start_sha or cr.start_sha,
            "head_sha": p.head_sha or cr.head_sha,
            "old_path": p.old_path or p.path,
            "new_path": p.path,
        }
        if p.kind == "+" or (p.side == "new" and p.old_line is None):
            pos["new_line"] = p.new_line if p.new_line is not None else p.line
        elif p.kind == "-" or (p.side == "old" and p.new_line is None):
            pos["old_line"] = p.old_line if p.old_line is not None else p.line
        else:
            pos["old_line"] = p.old_line
            pos["new_line"] = p.new_line
        if p.is_range:
            f = await self.file(cr, p.path)
            hunks = f.hunks() if f is not None else ()
            path = p.path
            start = _range_end(
                hunks,
                path,
                p.start_kind,
                p.start_old_line,
                p.start_new_line,
                p.start_side,
                p.start_line,
            )
            end = _range_end(hunks, path, p.kind, p.old_line, p.new_line, p.side, p.line)
            pos["line_range"] = {"start": start, "end": end}
        return pos

    async def add_comment(
        self,
        cr: ChangeRequest,
        position: DiffPosition,
        body: str,
        *,
        review: PendingReview | None = None,
    ) -> Comment:
        pos = await self._position_payload(cr, position)
        if review is not None:
            data = await self._api(
                f"{self._mr}/{cr.number}/draft_notes",
                method="POST",
                body={"note": body, "position": pos},
            )
            return parse_draft_note(cast(dict[str, Any], data or {}), viewer=self._viewer)
        data = await self._api(
            f"{self._mr}/{cr.number}/discussions",
            method="POST",
            body={"body": body, "position": pos},
        )
        notes = _dicts(cast(dict[str, Any], data).get("notes")) if isinstance(data, dict) else []
        if not notes:
            raise ForgeException("GitLab did not return the new comment")
        return parse_note(notes[0], viewer=self._viewer)

    async def reply(
        self,
        cr: ChangeRequest,
        thread: ReviewThread,
        body: str,
        *,
        review: PendingReview | None = None,
    ) -> Comment:
        if review is not None:
            data = await self._api(
                f"{self._mr}/{cr.number}/draft_notes",
                method="POST",
                body={"note": body, "in_reply_to_discussion_id": thread.id},
            )
            return parse_draft_note(cast(dict[str, Any], data or {}), viewer=self._viewer)
        data = await self._api(
            f"{self._mr}/{cr.number}/discussions/{thread.id}/notes",
            method="POST",
            body={"body": body},
        )
        return parse_note(cast(dict[str, Any], data or {}), viewer=self._viewer)

    async def set_resolved(self, cr: ChangeRequest, thread: ReviewThread, resolved: bool) -> None:
        await self._api(
            f"{self._mr}/{cr.number}/discussions/{thread.id}",
            method="PUT",
            body={"resolved": resolved},
        )

    async def add_general_comment(self, cr: ChangeRequest, body: str) -> Comment:
        data = await self._api(f"{self._mr}/{cr.number}/notes", method="POST", body={"body": body})
        return parse_note(cast(dict[str, Any], data or {}), viewer=self._viewer, kind="general")

    async def edit_comment(self, cr: ChangeRequest, comment: Comment, body: str) -> None:
        if comment.database_id is None:
            raise ForgeException("the comment has no id")
        if comment.pending:
            await self._api(
                f"{self._mr}/{cr.number}/draft_notes/{comment.database_id}",
                method="PUT",
                body={"note": body},
            )
            return
        await self._api(
            f"{self._mr}/{cr.number}/notes/{comment.database_id}",
            method="PUT",
            body={"body": body},
        )

    async def delete_comment(self, cr: ChangeRequest, comment: Comment) -> None:
        if comment.database_id is None:
            raise ForgeException("the comment has no id")
        kind = "draft_notes" if comment.pending else "notes"
        await self._api(f"{self._mr}/{cr.number}/{kind}/{comment.database_id}", method="DELETE")

    # ------------------------------------------------------------------ reviews

    async def pending_review(self, cr: ChangeRequest) -> PendingReview | None:
        return self._pending_of(await self._draft_notes(cr))

    @staticmethod
    def _pending_of(drafts: list[dict[str, Any]]) -> PendingReview | None:
        if not drafts:
            return None
        ids = tuple(i for i in (_int(d.get("id")) for d in drafts) if i is not None)
        return PendingReview(DRAFTS_ID, len(drafts), ids)

    async def start_review(self, cr: ChangeRequest) -> PendingReview:
        """GitLab has no review object: draft notes are the pending review."""
        return await self.pending_review(cr) or PendingReview(DRAFTS_ID, 0)

    async def submit_review(
        self, cr: ChangeRequest, review: PendingReview | None, verdict: Verdict, body: str = ""
    ) -> tuple[str, ...]:
        warnings: list[str] = []
        if body.strip():
            if review is not None:
                await self._api(
                    f"{self._mr}/{cr.number}/draft_notes", method="POST", body={"note": body}
                )
            else:
                await self.add_general_comment(cr, body)
        if review is not None:
            await self._api(f"{self._mr}/{cr.number}/draft_notes/bulk_publish", method="POST")
        if verdict == "approve":
            await self.approve(cr)
        elif verdict == "request_changes":
            problem = await self._request_changes(cr)
            if problem:
                posted = review is not None or bool(body.strip())
                warnings.append(
                    f"GitLab did not take 'request changes' ({problem})"
                    + ("; your comments were published" if posted else "")
                )
        return tuple(warnings)

    async def _request_changes(self, cr: ChangeRequest) -> str:
        """Set the viewer's review state to "requested changes" (GraphQL; REST has no such
        call). Returns why GitLab did not take it ("" = done): an older server without the
        mutation, or its own message (e.g. the author cannot request changes)."""
        try:
            data = await self.cli.graphql(
                M_REQUEST_CHANGES,
                {"path": self.ref.path, "iid": str(cr.number)},
                host=self.ref.host,
                write=True,
            )
        except ForgeError as e:
            return e.summary
        payload = data.get("mergeRequestRequestChanges")
        errors = payload.get("errors") if isinstance(payload, dict) else None
        if isinstance(errors, list) and errors:
            return "; ".join(str(x) for x in errors)
        return ""

    async def discard_review(self, cr: ChangeRequest, review: PendingReview) -> None:
        ids = review.draft_ids or tuple(
            i for i in (_int(d.get("id")) for d in await self._draft_notes(cr)) if i is not None
        )
        for i in ids:
            await self._api(f"{self._mr}/{cr.number}/draft_notes/{i}", method="DELETE")

    async def approve(self, cr: ChangeRequest) -> None:
        """Approve ``cr`` as it was reviewed (``sha`` = the head commit the user loaded).

        GitLab answers 401 to an approval it refuses, logged in or not (already approved,
        not allowed to approve), and 401 / 409 when it does not accept the ``sha`` although
        it is the head (the target branch moved: a newer diff version with the same head).
        In that case the head is checked again and the approval sent without the ``sha`` —
        which GitLab would give to whatever head exists by then, so the merge request is
        read once more afterwards and an approval that landed on a newer head is revoked.
        Without a known head the merge request is read first and its head is the guard.
        """
        endpoint = f"{self._mr}/{cr.number}/approve"
        head = cr.head_sha
        fresh: ChangeRequest | None = None
        if not head:  # nothing the user saw to guard with: the head read now is the guard
            fresh = await self.get(cr.number)
            head = fresh.head_sha
        if head:
            try:
                await self._api(endpoint, method="POST", body={"sha": head})
                return
            except ForgeError as e:
                if e.status not in (401, 409):
                    raise
            # not logged in: this request fails with the login hint
            fresh = await self.get(cr.number)
            if fresh.head_sha != head:
                raise self._new_commits(cr)
            if approval_blocker(fresh):  # no point in asking again
                raise self._refused(cr, fresh)
        try:
            await self._api(endpoint, method="POST", body={})
        except ForgeAuthError as e:
            if e.status != 401:
                raise
            raise self._refused(cr, await self.get(cr.number)) from e
        if not head:  # GitLab sent no head at all: nothing to compare with
            return
        if (await self.get(cr.number)).head_sha == head:
            return
        try:  # a push landed between the check and the approval: it was not reviewed
            await self.unapprove(cr)
        except ForgeException as e:
            raise ForgeException(
                f"merge request !{cr.number} has new commits and your approval was given to the "
                f"newer head ({e}): revoke it by hand (Revoke My Approval) and review the "
                "new commits"
            ) from e
        raise self._new_commits(cr)

    @staticmethod
    def _new_commits(cr: ChangeRequest) -> ForgeException:
        return ForgeException(
            f"merge request !{cr.number} has new commits: reload it and review them "
            "before approving"
        )

    @staticmethod
    def _refused(cr: ChangeRequest, fresh: ChangeRequest) -> ForgeException:
        """The error for an approval GitLab refused, with the reason the merge request's
        current approvals state gives (not a guess)."""
        why = approval_blocker(fresh)
        if not why:
            why = "GitLab gave no reason (you may lack the rights to approve it)"
        return ForgeException(f"GitLab refused the approval of !{cr.number}: {why}")

    async def unapprove(self, cr: ChangeRequest) -> None:
        await self._api(f"{self._mr}/{cr.number}/unapprove", method="POST")

    # ------------------------------------------------------------------ the diff view

    def _fetch_refspecs(self, cr: ChangeRequest) -> list[str]:
        specs = [f"refs/merge-requests/{cr.number}/head"]
        if cr.target_branch:
            specs.append(f"refs/heads/{cr.target_branch}")
        return specs

    async def file_at_head(self, cr: ChangeRequest, path: str) -> bytes:
        """``GET projects/:id/repository/files/:path?ref=<head>`` (the JSON form with
        base64 content, not ``/raw``: the runner parses JSON) on the source project."""
        if not cr.head_sha:
            raise ForgeException(f"{cr.ref} has no head commit")
        project = cr.source_project_id or self.ref.project_id
        ref = quote(cr.head_sha, safe="")
        endpoint = f"projects/{project}/repository/files/{quote(path, safe='')}?ref={ref}"
        try:
            data = await self._api(endpoint)
        except ForgeNotFound as e:
            raise ForgeException(
                f"{path} was not found at the head commit of {cr.ref} (or the source "
                "repository is gone or private)"
            ) from e
        return decode_file_payload(data, path)

    async def commit_suggestion(
        self,
        cr: ChangeRequest,
        thread: ReviewThread,
        comment: Comment,
        index: int,
        message: str,
    ) -> str:
        """``PUT suggestions/:id/apply`` (GitLab commits it to the source branch), then the
        merge request again for its new head."""
        if not cr.is_open:
            raise ForgeException(f"{cr.ref} is {cr.state}")
        if comment.pending:
            raise ForgeException("a suggestion in a pending review cannot be applied yet")
        if not 0 <= index < len(comment.suggestions):
            raise ForgeException("the comment has no such suggestion")
        s = comment.suggestions[index]
        if s.applied:
            raise ForgeException("the suggestion is applied already")
        if s.host_id is None:
            raise ForgeException("GitLab did not list this suggestion (reload the threads)")
        body = {"commit_message": message} if message.strip() else None
        await self._api(f"suggestions/{s.host_id}/apply", method="PUT", body=body)
        return (await self.get(cr.number)).head_sha


def _range_end(
    hunks: Sequence[Hunk],
    path: str,
    kind: str,
    old_line: int | None,
    new_line: int | None,
    side: Side | None,
    line: int | None,
) -> dict[str, Any]:
    """One end of a ``line_range`` (``line_code`` + ``type`` + old / new line)."""
    old_pos, new_pos = old_line, new_line
    look_side: Side = side or "new"
    look_line = new_line if look_side == "new" else old_line
    if look_line is None:
        look_line = line
    ref = find_diff_line(hunks, look_line, look_side) if look_line is not None else None
    if ref is not None:
        old_pos, new_pos = gitlab_positions(hunks[ref.hunk])[ref.index]
    out: dict[str, Any] = {
        "line_code": line_code(path, old_pos or 0, new_pos or 0),
        "type": "new" if kind == "+" else "old" if kind == "-" else None,
    }
    if kind != "+":
        out["old_line"] = old_line
    if kind != "-":
        out["new_line"] = new_line
    return out


def _with_comment(t: ReviewThread, c: Comment) -> ReviewThread:
    return replace(t, comments=(*t.comments, c))
