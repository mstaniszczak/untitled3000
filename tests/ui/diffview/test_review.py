"""The review part of the diff view without a window: a :class:`DiffController` with a
:class:`ChangeRequestFile` source and the :class:`ReviewController`, a fake page, fake
hosts, real temporary repositories and the fake ``gh`` / ``glab`` (never a real host).

Covers: threads placed / orphans, reply, resolve, edit / delete, comments single and in a
review (GitHub and GitLab positions), RangeError messages, a moved head, suggestions applied
locally and committed through the API, review submit / discard, viewed (GitHub GraphQL,
GitLab local incl. "changed"), missing commits → hunks only + Fetch, render, links, orphans
→ the review pane, *Diff as Text*, thread reloads with the newer-head note."""

from __future__ import annotations

import asyncio
import base64
import shutil
import time
from collections.abc import Callable, Coroutine, Iterator
from pathlib import Path
from typing import Any

import pytest

from tests.services.forge.forge_helpers import (
    HEAD_TEXT,
    Scenario,
    init_repo,
    isolated_git_env,
    make_scenario,
    sh,
)
from untitled3000.core.async_bridge import AsyncRuntime, ManualDispatcher, run_async
from untitled3000.services.forge import ForgeRepo, ForgeService, LineEdit
from untitled3000.services.forge.fake import (
    FakeForgeCli,
    gl_diff,
    gl_discussion,
    gl_draft_note,
    gl_mr,
    gl_note,
    gl_position,
    gl_suggestion,
    gl_user,
    pr_node,
    rest_contents,
    rest_file,
    review_comment_node,
    thread_node,
    viewed_files,
)
from untitled3000.services.forge.github import parse_pull_request, parse_rest_file
from untitled3000.services.forge.gitlab import parse_diff_entry, parse_merge_request
from untitled3000.services.forge.suggestions import apply_line_edit
from untitled3000.ui.diffview.controller import STALE, DiffController, StyleResult
from untitled3000.ui.diffview.review import (
    ChangeRequestFile,
    ReviewController,
    attach,
    inside,
)

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git not found on PATH")

PATH = "src/app.py"
REST = "repos/acme/widgets"
MR = "projects/acme%2Ftools%2Fwidgets/merge_requests"


@pytest.fixture(autouse=True)
def _isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("U3K_HOME", str(tmp_path / "u3k-home"))
    cfg = tmp_path / "gitcfg"
    cfg.mkdir()
    for k, v in isolated_git_env(cfg).items():
        monkeypatch.setenv(k, v)
    for k in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GH_REPO", "GH_HOST"):
        monkeypatch.delenv(k, raising=False)
    yield


@pytest.fixture(scope="module")
def runtime() -> Iterator[AsyncRuntime]:
    rt = AsyncRuntime("review-tests").start()
    yield rt
    rt.shutdown()


class Host:
    """The window side of both the diff (``DiffHost``) and the review (``ReviewHost``)."""

    def __init__(self, runtime: AsyncRuntime, root: Path) -> None:
        self.runtime = runtime
        self.root = root
        self.dispatcher = ManualDispatcher()
        self.statuses: list[str] = []
        self.questions: list[str] = []
        self.answer = True
        self.changed: list[int] = []
        self.threads_opened: list[str] = []
        self.links: list[str] = []
        self.buffers: dict[Path, str] = {}
        self.applied: list[tuple[Path, LineEdit, str | None]] = []
        self.texts: list[tuple[int, str, int]] = []

    # DiffHost
    def run(
        self,
        coro: Coroutine[Any, Any, Any],
        on_done: Callable[[Any], None],
        on_error: Callable[[BaseException], None],
        *,
        write: bool = False,
    ) -> None:
        run_async(self.runtime, self.dispatcher, coro, on_done=on_done, on_error=on_error)

    def later(self, delay: float, fn: Callable[[], None]) -> Any:
        return self.dispatcher.call_later(delay, fn)

    def setting(self, key: str, default: Any = None, *, syntax: str | None = None) -> Any:
        return default

    def syntax_of(self, path: str) -> str:
        return "python"

    def encoding_of(self, path: Path | None) -> str | None:
        return None

    def confirm(self, message: str, action: str) -> bool:
        self.questions.append(message)
        return self.answer

    def status(self, text: str) -> None:
        self.statuses.append(text)

    def copy(self, text: str) -> None: ...

    def open_file(self, path: Path, line: int, column: int) -> None: ...

    def open_text(self, title: str, text: str, syntax: str, line: int) -> None: ...

    def popup_menu(self, items: list[Any], x: int, y: int) -> None: ...

    def style(self, syntax: str, old: Any, new: Any, done: Callable[[StyleResult | None], None]):
        done(None)

    def apply_buffer(
        self, edit: Any, on_done: Callable[[], None], on_error: Callable[[BaseException], None]
    ) -> None:
        on_error(RuntimeError("no buffer in this test"))

    def title_changed(self) -> None: ...

    # ReviewHost
    def forge_run(
        self,
        coro: Coroutine[Any, Any, Any],
        on_done: Callable[[Any], None],
        on_error: Callable[[BaseException], None],
    ) -> None:
        run_async(self.runtime, self.dispatcher, coro, on_done=on_done, on_error=on_error)

    def forge_changed(self, cr: Any) -> None:
        self.changed.append(cr.number)

    def open_thread(self, cr: Any, thread: Any) -> None:
        self.threads_opened.append(thread.id)

    def open_link(self, url: str) -> None:
        self.links.append(url)

    def buffer_text(self, path: Path) -> str | None:
        return self.buffers.get(path)

    def apply_local(
        self, path: Path, edit: LineEdit, expect: str | None, done: Callable[[str | None], None]
    ) -> None:
        self.applied.append((path, edit, expect))
        text = path.read_text(encoding="utf-8")
        path.write_text("\n".join(apply_line_edit(text.splitlines(), edit)) + "\n", "utf-8")
        done(None)

    def show_text(self, cr: Any, file: Any, threads: list[Any]) -> None:
        self.texts.append((cr.number, file.path, len(threads)))


class H:
    """A diff tab of a change request's file with the page and the window faked."""

    def __init__(self, runtime: AsyncRuntime, repo: ForgeRepo, cr: Any, file: Any) -> None:
        self.host = Host(runtime, repo.git.root)
        self.sent: list[dict[str, Any]] = []
        self.source = ChangeRequestFile(repo, cr, file)
        self.ctl = DiffController(self.source, self._send, self.host)
        review = attach(self.ctl, self.host)
        assert isinstance(review, ReviewController)
        self.review = review
        self.ctl.page_ready()
        self._req = 0

    def _send(self, msg: dict[str, Any]) -> bool:
        self.sent.append(msg)
        return True

    def pump(self, pred: Callable[[], bool], timeout: float = 30) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.host.dispatcher.run_pending()
            if pred():
                return
            time.sleep(0.01)
        raise AssertionError(f"timed out; sent: {[m.get('op') for m in self.sent][-10:]}")

    def ops(self, op: str) -> list[dict[str, Any]]:
        return [m for m in self.sent if m.get("op") == op]

    def init(self, n: int = 1) -> dict[str, Any]:
        self.pump(lambda: len(self.ops("init")) >= n)
        return self.ops("init")[n - 1]

    def request(self, msg: dict[str, Any]) -> dict[str, Any]:
        self._req += 1
        req = self._req
        self.ctl.on_message({**msg, "req": req})
        self.pump(lambda: any(m.get("req") == req for m in self.ops("result")))
        return next(m for m in self.ops("result") if m.get("req") == req)

    def row(self, init: dict[str, Any], kind: str, text: str) -> int:
        rows = init["doc"]["rows"]
        return next(i for i, r in enumerate(rows) if r[0] == kind and r[5] == text)

    def wait_reloads(self, n: int) -> None:
        self.pump(lambda: self.review.reloads >= n)


def _open(runtime: AsyncRuntime, service: ForgeService, s: Scenario) -> ForgeRepo:
    return runtime.submit(service.open(s.git)).result(30)


# ------------------------------------------------------------------------------- GitHub


def _empty_pending() -> dict[str, Any]:
    return {"repository": {"pullRequest": {"reviews": {"nodes": []}}}}


def _threads(*nodes: dict[str, Any]) -> dict[str, Any]:
    conn = {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": list(nodes)}
    return {"repository": {"pullRequest": {"reviewThreads": conn}}}


SUGGEST = "Shout it:\n```suggestion\nline THREE\n```"


def _gh_threads(s: Scenario) -> tuple[dict[str, Any], ...]:
    t1 = thread_node(
        "T1",
        path=PATH,
        line=3,
        comments=(
            review_comment_node(
                11, body=SUGGEST, diff_hunk="@@ -1,3 +1,3 @@\n line 1\n line 2\n+line three"
            ),
            review_comment_node(12, author="alice", body="ok <script>x</script>", can_edit=True),
        ),
    )
    t2 = thread_node(
        "T2",
        path=PATH,
        line=None,
        original_line=5,
        outdated=True,
        comments=(review_comment_node(13, diff_hunk="@@ -4,2 +4,2 @@\n line 4\n+something else"),),
    )
    t3 = thread_node(
        "T3",
        path=PATH,
        line=15,
        side="LEFT",
        comments=(review_comment_node(14, diff_hunk="@@ -14,2 +16,1 @@\n line 14\n-line 15"),),
    )
    t4 = thread_node("T4", path="README.md", line=1)
    return t1, t2, t3, t4


@pytest.fixture
def gh(tmp_path: Path, runtime: AsyncRuntime) -> Iterator[tuple[FakeForgeCli, Scenario, H]]:
    s = make_scenario(tmp_path / "work", "https://github.com/acme/widgets.git")
    fake = FakeForgeCli(tmp_path / "fake-gh", "gh").login("github.com", "alice")
    node = pr_node(1, head_sha=s.head, base_sha=s.base)
    fake.graphql("ForgePullRequest", {"repository": {"pullRequest": node}})
    fake.rest("GET", f"{REST}/pulls/1/files?per_page=100", None, pages=[[rest_file(PATH, s.patch)]])
    fake.graphql("ForgeReviewThreads", _threads(*_gh_threads(s)))
    fake.graphql("ForgePendingReview", _empty_pending())
    fake.graphql("ForgeViewedFiles", viewed_files({PATH: "UNVIEWED"}))
    fake.graphql("ForgeViewer", {"viewer": {"login": "alice"}})
    service = ForgeService(gh_argv=fake.argv, glab_argv=["nonexistent-glab"])
    repo = _open(runtime, service, s)
    cr = parse_pull_request(node)
    h = H(runtime, repo, cr, parse_rest_file(rest_file(PATH, s.patch)))
    h.ctl.refresh(keep=False)
    yield fake, s, h
    h.ctl.close()


def test_github_init_threads_and_orphans(gh: tuple[FakeForgeCli, Scenario, H]) -> None:
    _fake, _s, h = gh
    init = h.init()
    assert init["title"] == "DIFF: app.py (#1)"
    assert init["source"]["kind"] == "pr"
    caps = init["caps"]
    assert caps["comment"] and caps["review"] and caps["resolve"] and caps["viewed"]
    assert caps["applySuggestion"] and caps["suggest"] and not caps["commentOutsideHunks"]
    assert not caps["stage"] and not caps["lines"] and not caps["rangeAcrossHunks"]
    assert init["doc"]["complete"] is True  # whole file at merge base / head
    by_id = {t["id"]: t for t in init["threads"]}
    assert set(by_id) == {"T1", "T3"}  # T4 is another file's
    t1 = by_id["T1"]
    assert t1["row"] == h.row(init, "+", "line three") and t1["side"] == "new"
    assert by_id["T3"]["row"] == h.row(init, "-", "line 15")
    c1, c2 = t1["comments"]
    assert c1["suggestions"] == [
        {"index": 0, "old": ["line three"], "new": ["line THREE"], "canApply": True}
    ]
    assert "<script>" not in c2["html"] and "&lt;script&gt;" in c2["html"]
    assert c2["body"] == "ok <script>x</script>" and c2["canEdit"] and not c1["canEdit"]
    assert c1["time"] == "2026-11-27T11:48:11Z"
    [orphan] = init["orphans"]
    assert orphan["id"] == "T2" and orphan["row"] is None
    assert orphan["excerpt"] == " line 4\n+something else"
    assert init["review"] == {
        "pending": False,
        "count": 0,
        "verdicts": ["comment", "approve", "request_changes"],
        "provider": "github",
    }
    assert init["viewed"] == {"value": "unviewed", "local": False}
    assert "notice" not in init


def test_github_comments_single_review_and_range_errors(
    gh: tuple[FakeForgeCli, Scenario, H],
) -> None:
    fake, s, h = gh
    init = h.init()
    r3 = h.row(init, "+", "line three")
    fake.rest("POST", f"{REST}/pulls/1/comments", {"id": 99, "body": "x", "user": {"login": "a"}})
    res = h.request(
        {"op": "comment", "startRow": r3, "endRow": r3, "body": "Nice", "mode": "single"}
    )
    assert res["ok"], res
    body = fake.calls(f"POST {REST}/pulls/1/comments")[0]["body"]
    assert (body["line"], body["side"], body["commit_id"]) == (3, "RIGHT", s.head)
    assert "Comment posted" in h.host.statuses
    # removed line: the old side
    r15 = h.row(init, "-", "line 15")
    assert h.request({"op": "comment", "startRow": r15, "endRow": r15, "body": "x"})["ok"]
    body = fake.calls(f"POST {REST}/pulls/1/comments")[1]["body"]
    assert (body["line"], body["side"]) == (15, "LEFT")
    # a suggestion on the old side is refused
    res = h.request({"op": "comment", "startRow": r15, "endRow": r15, "body": SUGGEST})
    assert not res["ok"] and "new version" in res["error"]
    # a range across two hunks / outside the hunks (GitHub)
    rows = init["doc"]["rows"]
    outside = next(i for i, r in enumerate(rows) if r[3] is None and r[0] == " ")
    res = h.request({"op": "comment", "startRow": outside, "endRow": outside, "body": "x"})
    assert not res["ok"] and res["error"].startswith("Cannot comment here: these lines")
    res = h.request({"op": "comment", "startRow": r3, "endRow": r15, "body": "x"})
    assert not res["ok"] and "one hunk" in res["error"]
    # in a review: the pending review is started first
    fake.graphql("ForgeAddReview", {"addPullRequestReview": {"pullRequestReview": {"id": "R1"}}})
    fake.graphql(
        "ForgeAddReviewThread",
        {"addPullRequestReviewThread": {"thread": {"id": "T9", "comments": {"nodes": [
            review_comment_node(98, state="PENDING")]}}}},
    )  # fmt: skip
    res = h.request({"op": "comment", "startRow": r3, "endRow": r3, "body": "R", "mode": "review"})
    assert res["ok"], res
    inp = fake.calls("graphql ForgeAddReviewThread")[0]["vars"]["input"]
    assert inp["pullRequestReviewId"] == "R1" and inp["line"] == 3
    assert "Comment added to your review" in h.host.statuses
    assert h.host.changed  # the window's forge state is told
    h.wait_reloads(1)
    assert h.ops("threads") and h.ops("review")


def test_github_comment_refused_when_the_head_moved(
    gh: tuple[FakeForgeCli, Scenario, H],
) -> None:
    fake, s, h = gh
    init = h.init()
    r3 = h.row(init, "+", "line three")
    moved = pr_node(1, head_sha="c" * 40, base_sha=s.base)
    fake.graphql("ForgePullRequest", {"repository": {"pullRequest": moved}})
    res = h.request({"op": "comment", "startRow": r3, "endRow": r3, "body": "x"})
    assert not res["ok"] and "new commits" in res["error"]
    assert not fake.calls(f"POST {REST}/pulls/1/comments")


def test_comment_uses_the_shown_diff_until_the_newer_one_is_shown(
    gh: tuple[FakeForgeCli, Scenario, H],
) -> None:
    """A refresh loaded a newer head, its init still waits for styling: a comment on the
    shown rows is checked against the shown head (not the newer load's), and once the newer
    diff is shown a comment naming the old rows is refused."""
    fake, s, h = gh
    init = h.init()
    shown = h.review.data
    assert shown is not None and shown.cr.head_sha == s.head
    held: list[Callable[[StyleResult | None], None]] = []
    h.host.style = lambda _syn, _o, _n, done: held.append(done)  # type: ignore[method-assign]
    moved = pr_node(1, head_sha="c" * 40, base_sha=s.base)
    fake.graphql("ForgePullRequest", {"repository": {"pullRequest": moved}})
    h.ctl.refresh(keep=True)
    h.pump(lambda: h.ctl.loads == 2 and bool(held))  # loaded, init not sent yet
    assert h.source.data is not None and h.source.data.cr.head_sha == "c" * 40
    assert h.review.data is shown and h.ctl.version == 1
    r3 = h.row(init, "+", "line three")
    res = h.request({"op": "comment", "startRow": r3, "endRow": r3, "body": "x", "version": 1})
    assert not res["ok"] and "new commits" in res["error"]
    h.host.dispatcher.advance(0.2)  # styling took too long: the newer init goes out
    h.pump(lambda: h.ctl.version >= 2)
    assert h.review.data is h.source.data
    res = h.request({"op": "comment", "startRow": r3, "endRow": r3, "body": "x", "version": 1})
    assert res == {"op": "result", "req": res["req"], "ok": False, "error": STALE}
    assert not fake.calls(f"POST {REST}/pulls/1/comments")


def test_github_reply_resolve_edit_delete(gh: tuple[FakeForgeCli, Scenario, H]) -> None:
    fake, _s, h = gh
    h.init()
    fake.rest("POST", f"{REST}/pulls/1/comments/11/replies", {"id": 50, "body": "y"})
    assert h.request({"op": "reply", "thread": "T1", "body": "Done", "mode": "single"})["ok"]
    assert fake.calls(f"POST {REST}/pulls/1/comments/11/replies")[0]["body"] == {"body": "Done"}
    fake.graphql("ForgeResolveThread", {"resolveReviewThread": {"thread": {"id": "T1"}}})
    assert h.request({"op": "resolve", "thread": "T1", "value": True})["ok"]
    assert fake.calls("graphql ForgeResolveThread")[0]["vars"] == {"id": "T1"}
    # edit: own comments only
    cid = "PRRC_kwDOFake12"
    fake.rest("PATCH", f"{REST}/pulls/comments/12", {})
    assert h.request({"op": "edit", "comment": cid, "body": "better"})["ok"]
    assert fake.calls(f"PATCH {REST}/pulls/comments/12")[0]["body"] == {"body": "better"}
    res = h.request({"op": "edit", "comment": "PRRC_kwDOFake11", "body": "hack"})
    assert not res["ok"] and "cannot edit" in res["error"]
    # delete asks first
    h.host.answer = False
    res = h.request({"op": "delete", "comment": cid})
    assert res == {"op": "result", "req": res["req"], "ok": False, "cancelled": True}
    h.host.answer = True
    fake.rest("DELETE", f"{REST}/pulls/comments/12", {})
    assert h.request({"op": "delete", "comment": cid})["ok"]
    assert "Delete your comment?" in h.host.questions[0]
    res = h.request({"op": "reply", "thread": "nope", "body": "x"})
    assert not res["ok"] and "gone" in res["error"]


def test_github_suggestion_local_when_checked_out(gh: tuple[FakeForgeCli, Scenario, H]) -> None:
    fake, s, h = gh
    h.init()
    res = h.request(
        {"op": "applySuggestion", "thread": "T1", "comment": "PRRC_kwDOFake11", "index": 0}
    )
    assert res["ok"], res
    [(path, edit, expect)] = h.host.applied
    assert path == s.root / PATH and (edit.start, edit.end, edit.lines) == (3, 3, ("line THREE",))
    assert expect is None
    assert (s.root / PATH).read_text().splitlines()[2] == "line THREE"
    assert not fake.calls("PUT")  # nothing committed on the host
    assert any("review and commit it" in t for t in h.host.statuses)


def test_suggestion_path_outside_the_repository_is_refused(
    gh: tuple[FakeForgeCli, Scenario, H],
) -> None:
    _fake, s, h = gh
    h.init()
    d = h.review.data
    assert d is not None
    t1 = next(t for t in d.threads if t.id == "T1")
    object.__setattr__(t1, "path", "../outside.py")  # a path a forge sent
    res = h.request(
        {"op": "applySuggestion", "thread": "T1", "comment": "PRRC_kwDOFake11", "index": 0}
    )
    assert not res["ok"] and "outside the repository" in res["error"]
    assert h.host.applied == []
    assert inside(s.root, s.root / "src" / "app.py")
    assert not inside(s.root, s.root / ".." / "x.py")
    assert not inside(s.root, s.root.parent)


def test_github_suggestion_committed_through_the_api(
    gh: tuple[FakeForgeCli, Scenario, H],
) -> None:
    fake, s, h = gh
    h.init()
    sh(s.root, "switch", "-q", "main")  # the PR branch is not checked out
    h.host.answer = False
    res = h.request(
        {"op": "applySuggestion", "thread": "T1", "comment": "PRRC_kwDOFake11", "index": 0}
    )
    assert res.get("cancelled") and not fake.calls("PUT")
    question = h.host.questions[-1]
    assert "Branch: feature/frob" in question and "Apply suggestion from bob" in question
    h.host.answer = True
    fake.rest("GET", f"{REST}/contents/src/app.py?ref={s.head}", rest_contents(PATH, HEAD_TEXT))
    fake.rest("PUT", f"{REST}/contents/src/app.py", {"commit": {"sha": "9" * 40}})
    res = h.request(
        {"op": "applySuggestion", "thread": "T1", "comment": "PRRC_kwDOFake11", "index": 0}
    )
    assert res["ok"], res
    put = fake.calls(f"PUT {REST}/contents/src/app.py")[0]["body"]
    assert base64.b64decode(put["content"]).decode().splitlines()[2] == "line THREE"
    assert any("Committed the suggestion to feature/frob (9999999)" in t for t in h.host.statuses)
    h.init(2)  # the diff is loaded again (the newer head)
    assert h.source.loads == 2


def test_github_review_submit_discard_and_viewed(gh: tuple[FakeForgeCli, Scenario, H]) -> None:
    fake, _s, h = gh
    h.init()
    res = h.request({"op": "review", "action": "submit", "verdict": "comment", "body": ""})
    assert not res["ok"] and "needs a text" in res["error"]
    fake.rest("POST", f"{REST}/pulls/1/reviews", {})
    res = h.request({"op": "review", "action": "submit", "verdict": "approve", "body": ""})
    assert res["ok"] and fake.calls(f"POST {REST}/pulls/1/reviews")[0]["body"]["event"] == "APPROVE"
    assert "Approved #1" in h.host.statuses
    res = h.request({"op": "review", "action": "discard"})
    assert not res["ok"] and res["error"] == "No pending review"
    # a pending review: submit it, discard it (asked first)
    fake.graphql(
        "ForgePendingReview",
        {"repository": {"pullRequest": {"reviews": {"nodes": [
            {"id": "R7", "viewerDidAuthor": True, "comments": {"totalCount": 2}}]}}}},
    )  # fmt: skip
    h.review.reload_threads()
    h.pump(lambda: bool(h.ops("review")) and h.ops("review")[-1]["review"]["pending"])
    assert h.ops("review")[-1]["review"]["count"] == 2
    fake.graphql("ForgeSubmitReview", {"submitPullRequestReview": {"pullRequestReview": {}}})
    res = h.request(
        {"op": "review", "action": "submit", "verdict": "request_changes", "body": "Fix"}
    )
    assert res["ok"]
    assert fake.calls("graphql ForgeSubmitReview")[0]["vars"] == {
        "id": "R7",
        "event": "REQUEST_CHANGES",
        "body": "Fix",
    }
    fake.graphql("ForgeDeleteReview", {"deletePullRequestReview": {}})
    assert h.request({"op": "review", "action": "discard"})["ok"]
    assert "Discard your pending review" in h.host.questions[-1]
    # viewed: GraphQL
    fake.graphql("ForgeMarkFileViewed", {"markFileAsViewed": {"pullRequest": {"id": "x"}}})
    assert h.request({"op": "viewed", "value": True})["ok"]
    assert fake.calls("graphql ForgeMarkFileViewed")[0]["vars"]["path"] == PATH
    assert h.ops("viewed")[-1]["viewed"] == {"value": "viewed", "local": False}
    fake.graphql("ForgeUnmarkFileViewed", {"unmarkFileAsViewed": {}})
    h.review.toggle_viewed()  # the command: shown at once, then sent
    assert h.ops("viewed")[-1]["viewed"]["value"] == "unviewed"
    h.pump(lambda: bool(fake.calls("graphql ForgeUnmarkFileViewed")))


def test_page_messages_render_link_open_thread_as_text_and_commands(
    gh: tuple[FakeForgeCli, Scenario, H],
) -> None:
    _fake, _s, h = gh
    h.init()
    res = h.request({"op": "render", "body": "**b** <img src=x onerror=y>"})
    assert res["ok"]
    rendered = h.ops("rendered")[-1]
    assert "<strong>b</strong>" in rendered["html"] and "<img" not in rendered["html"]
    h.ctl.on_message({"op": "link", "url": "https://example.com/x"})
    assert h.host.links == ["https://example.com/x"]
    h.ctl.on_message({"op": "openThread", "thread": "T2"})
    assert h.host.threads_opened == ["T2"]
    h.ctl.as_text()
    assert h.host.texts == [(1, PATH, 3)]
    h.review.comment_selection()
    assert h.ops("compose")
    labels = [label for label, _fn in h.review.menu_items(None)]
    assert labels == ["Comment…", "Mark as Viewed"]
    res = h.request({"op": "action", "id": "nope"})
    assert not res["ok"]


def test_reload_on_forge_state_and_newer_head_note(gh: tuple[FakeForgeCli, Scenario, H]) -> None:
    fake, s, h = gh
    h.init()
    h.review.forge_reloaded(0.0)  # older than the last read: nothing
    assert h.review.reloads == 0
    moved = pr_node(1, head_sha="c" * 40, base_sha=s.base)
    fake.graphql("ForgePullRequest", {"repository": {"pullRequest": moved}})
    fake.graphql("ForgeReviewThreads", _threads(_gh_threads(s)[0]))
    h.review.forge_reloaded(time.monotonic())
    h.wait_reloads(1)
    assert [t["id"] for t in h.ops("threads")[-1]["threads"]] == ["T1"]
    assert h.ops("threads")[-1]["orphans"] == []
    notes = [t for t in h.host.statuses if "has new commits" in t]
    assert notes == ["#1 has new commits: this diff is older (Diff: Refresh updates it)"]
    h.review.reload_threads()
    h.wait_reloads(2)
    assert len([t for t in h.host.statuses if "has new commits" in t]) == 1  # once


def test_closed_pull_request_is_read_only(
    gh: tuple[FakeForgeCli, Scenario, H], runtime: AsyncRuntime
) -> None:
    _fake, s, h = gh
    h.init()
    merged = parse_pull_request(pr_node(1, state="MERGED", head_sha=s.head, base_sha=s.base))
    h2 = H(runtime, h.source.repo, merged, h.source.file)
    h2.ctl.refresh(keep=False)
    init = h2.init()
    assert not init["caps"]["comment"] and not init["caps"]["applySuggestion"]
    assert init["review"] is None
    t1 = next(t for t in init["threads"] if t["id"] == "T1")
    assert not t1["canReply"] and not t1["comments"][0]["suggestions"][0]["canApply"]
    res = h2.request({"op": "reply", "thread": "T1", "body": "x"})
    assert not res["ok"] and "merged" in res["error"]
    h2.ctl.close()


# ------------------------------------------------------------------------------- missing commits


def test_missing_commits_hunks_only_then_fetch(tmp_path: Path, runtime: AsyncRuntime) -> None:
    s = make_scenario(tmp_path / "work", "https://github.com/acme/widgets.git")
    bare = init_repo(tmp_path / "remote.git", bare=True)
    sh(s.root, "push", "-q", str(bare), "feature/frob:refs/pull/1/head", "main:refs/heads/main")
    other = init_repo(tmp_path / "other")
    sh(other, "remote", "add", "origin", "https://github.com/acme/widgets.git")
    fake = FakeForgeCli(tmp_path / "fake-gh", "gh").login("github.com", "alice")
    node = pr_node(1, head_sha=s.head, base_sha=s.base)
    fake.graphql("ForgePullRequest", {"repository": {"pullRequest": node}})
    fake.rest("GET", f"{REST}/pulls/1/files?per_page=100", None, pages=[[rest_file(PATH, s.patch)]])
    fake.graphql("ForgeReviewThreads", _threads(*_gh_threads(s)))
    fake.graphql("ForgePendingReview", _empty_pending())
    fake.graphql("ForgeViewedFiles", viewed_files({}))
    from untitled3000.services.git import GitRepo, GitRunner

    git = GitRepo(GitRunner(), other, other / ".git", other / ".git")
    service = ForgeService(gh_argv=fake.argv, glab_argv=["nonexistent-glab"])
    repo = runtime.submit(service.open(git)).result(30)
    sh(other, "remote", "set-url", "origin", str(bare))  # fetch from the local "host"
    h = H(runtime, repo, parse_pull_request(node), parse_rest_file(rest_file(PATH, s.patch)))
    h.ctl.refresh(keep=False)
    init = h.init()
    assert init["doc"]["complete"] is False
    assert init["notice"]["action"] == {"id": "fetch", "label": "Fetch Commits"}
    assert "not in your repository" in init["notice"]["text"]
    assert {t["id"] for t in init["threads"]} == {"T1", "T3"}  # rows of the hunks
    assert "Fetch Commits" in [label for label, _ in h.review.menu_items(None)]
    assert h.request({"op": "action", "id": "fetch"})["ok"]
    init2 = h.init(2)
    assert init2["doc"]["complete"] is True and "notice" not in init2
    assert init2["keepPosition"] is True
    assert sh(other, "branch", "--list").strip() == ""
    h.ctl.close()


def _long_patch() -> tuple[str, str]:
    import difflib

    old = [f"line {i}" for i in range(1, 61)]
    new = list(old)
    new[29] = "line 30 changed"
    body = "".join(x + "\n" for x in difflib.unified_diff(old, new, n=3, lineterm=""))
    return body[body.index("@@") :], "".join(x + "\n" for x in new)


def test_expand_gaps_of_a_patch_only_diff(tmp_path: Path, runtime: AsyncRuntime) -> None:
    s = make_scenario(tmp_path / "work", "https://github.com/acme/widgets.git")
    patch, head_text = _long_patch()
    other = init_repo(tmp_path / "other")  # the commits are not here
    sh(other, "remote", "add", "origin", "https://github.com/acme/widgets.git")
    fake = FakeForgeCli(tmp_path / "fake-gh", "gh").login("github.com", "alice")
    node = pr_node(1, head_sha=s.head, base_sha=s.base)
    fake.graphql("ForgePullRequest", {"repository": {"pullRequest": node}})
    fake.rest("GET", f"{REST}/pulls/1/files?per_page=100", None, pages=[[rest_file(PATH, patch)]])
    fake.graphql("ForgeReviewThreads", _threads())
    fake.graphql("ForgePendingReview", _empty_pending())
    fake.graphql("ForgeViewedFiles", viewed_files({}))
    from untitled3000.services.git import GitRepo, GitRunner

    git = GitRepo(GitRunner(), other, other / ".git", other / ".git")
    service = ForgeService(gh_argv=fake.argv, glab_argv=["nonexistent-glab"])
    repo = runtime.submit(service.open(git)).result(30)
    h = H(runtime, repo, parse_pull_request(node), parse_rest_file(rest_file(PATH, patch)))
    h.ctl.refresh(keep=False)
    init = h.init()

    def gaps(msg: dict[str, Any]) -> list[tuple[int, list[int]]]:
        return [(i, r[6]) for i, r in enumerate(msg["doc"]["rows"]) if r[0] == "gap"]

    g = gaps(init)
    assert [x[1] for x in g] == [[26, 26], [-1, -1]]  # before the hunk; unknown end
    assert init["doc"]["rows"][g[0][0]][4] == 8 and init["doc"]["rows"][g[1][0]][4] == 4
    assert "arrows on the gaps" in init["notice"]["text"]
    # the host refuses the file: a message, no traceback, asked once
    fake.rest("GET", f"{REST}/contents/{PATH}?ref={s.head}", None, status=404)
    res = h.request({"op": "expandGap", "row": g[0][0], "how": "up", "version": h.ctl.version})
    assert not res["ok"] and "was not found" in res["error"]
    n_calls = len(fake.calls(f"GET {REST}/contents"))
    res = h.request({"op": "expandGap", "row": g[0][0], "how": "up", "version": h.ctl.version})
    assert not res["ok"] and len(fake.calls(f"GET {REST}/contents")) == n_calls
    h.source.head_error = None
    # the file comes: ten lines above the hunk
    fake.rest("GET", f"{REST}/contents/{PATH}?ref={s.head}", rest_contents(PATH, head_text))
    res = h.request({"op": "expandGap", "row": g[0][0], "how": "up", "version": h.ctl.version})
    assert res["ok"]
    init2 = h.init(2)
    assert [x[1] for x in gaps(init2)] == [[16, 16], [27, 27]]
    ctx = [r for r in init2["doc"]["rows"] if r[0] == " " and r[3] is None]
    assert [r[2] for r in ctx] == list(range(17, 27)) and ctx[0][1] == 17
    # the end of the file now has its real size (27 lines after line 33); load it all
    last = gaps(init2)[1]
    assert last[1] == [27, 27]
    assert h.request({"op": "expandGap", "row": last[0], "how": "all", "version": h.ctl.version})[
        "ok"
    ]
    init3 = h.init(3)
    assert [x[1] for x in gaps(init3)] == [[16, 16]]
    assert init3["doc"]["rows"][-1][2] == 60
    assert len(fake.calls(f"GET {REST}/contents")) == n_calls + 1  # fetched once, cached
    # a stale version is refused like any row operation
    res = h.request({"op": "expandGap", "row": 0, "how": "all", "version": 0})
    assert not res["ok"]
    h.ctl.close()


def test_gap_answer_for_an_old_head_is_dropped(tmp_path: Path, runtime: AsyncRuntime) -> None:
    from dataclasses import replace

    s = make_scenario(tmp_path / "work", "https://github.com/acme/widgets.git")
    patch, head_text = _long_patch()
    other = init_repo(tmp_path / "other")
    sh(other, "remote", "add", "origin", "https://github.com/acme/widgets.git")
    fake = FakeForgeCli(tmp_path / "fake-gh", "gh").login("github.com", "alice")
    node = pr_node(1, head_sha=s.head, base_sha=s.base)
    fake.graphql("ForgePullRequest", {"repository": {"pullRequest": node}})
    fake.rest("GET", f"{REST}/pulls/1/files?per_page=100", None, pages=[[rest_file(PATH, patch)]])
    fake.graphql("ForgeReviewThreads", _threads())
    fake.graphql("ForgePendingReview", _empty_pending())
    fake.graphql("ForgeViewedFiles", viewed_files({}))
    fake.rest("GET", f"{REST}/contents/{PATH}?ref={s.head}", rest_contents(PATH, head_text))
    from untitled3000.services.git import GitRepo, GitRunner

    git = GitRepo(GitRunner(), other, other / ".git", other / ".git")
    service = ForgeService(gh_argv=fake.argv, glab_argv=["nonexistent-glab"])
    repo = runtime.submit(service.open(git)).result(30)
    h = H(runtime, repo, parse_pull_request(node), parse_rest_file(rest_file(PATH, patch)))
    h.ctl.refresh(keep=False)
    init = h.init()
    gap = next(i for i, r in enumerate(init["doc"]["rows"]) if r[0] == "gap")
    # a refusal of the host is asked once per head: a reload of the same head keeps it
    h.source.head_error = (s.head, "refused")
    h.ctl.refresh(keep=True)
    init = h.init(2)
    assert h.source.head_error == (s.head, "refused")
    assert not h.request({"op": "expandGap", "row": gap, "how": "up", "version": h.ctl.version})[
        "ok"
    ]
    h.source.head_error = None
    data = h.review.data
    assert data is not None
    latest, inits = h.ctl.latest, len(h.ops("init"))
    # click; before the answer is applied the tab loads a newer head
    h.ctl.on_message(
        {"op": "expandGap", "row": gap, "how": "up", "req": 77, "version": h.ctl.version}
    )
    loaded = h.ctl.loaded
    assert loaded is not None
    h.ctl.loaded = replace(loaded, extra=replace(data, cr=replace(data.cr, head_sha="c" * 40)))
    h.pump(lambda: any(m.get("req") == 77 for m in h.ops("result")))
    res = next(m for m in h.ops("result") if m.get("req") == 77)
    assert not res["ok"] and "changed meanwhile" in res["error"]
    assert h.source.head_file is None and h.source.expanded == {}
    assert h.ctl.latest is latest and len(h.ops("init")) == inits  # no stale rows
    # the old head is shown again: a later click fetches again and applies
    h.ctl.loaded = loaded
    calls = len(fake.calls(f"GET {REST}/contents"))
    assert h.request({"op": "expandGap", "row": gap, "how": "up", "version": h.ctl.version})["ok"]
    assert len(fake.calls(f"GET {REST}/contents")) == calls + 1
    assert h.source.head_file is not None and h.source.head_file[0] == s.head
    h.ctl.close()


# ------------------------------------------------------------------------------- GitLab


@pytest.fixture
def gl(tmp_path: Path, runtime: AsyncRuntime) -> Iterator[tuple[FakeForgeCli, Scenario, H, Any]]:
    s = make_scenario(tmp_path / "work", "git@gitlab.com:acme/tools/widgets.git")
    fake = FakeForgeCli(tmp_path / "fake-glab", "glab").login("gitlab.com", "alice")
    mr = gl_mr(1, head_sha=s.head, base_sha=s.base, start_sha=s.base)
    fake.rest("GET", f"{MR}/1", mr)
    fake.rest("GET", f"{MR}/1/approvals", {"approved_by": [{"user": gl_user("x")}]})
    fake.rest("GET", f"{MR}/1/diffs?per_page=100", None, pages=[[gl_diff(PATH, s.patch)]])
    same = gl_position(PATH, new_line=3, head_sha=s.head, base_sha=s.base, start_sha=s.base)
    other = gl_position(PATH, new_line=4, head_sha="c" * 40, base_sha=s.base, start_sha=s.base)
    body = "```suggestion\nline THREE\n```"
    discussions = [
        gl_discussion(
            "D1",
            notes=(gl_note(301, body=body, position=same, suggestions=(gl_suggestion(901),)),),
        ),
        gl_discussion("D2", notes=(gl_note(302, body="old one", position=other),)),
    ]
    fake.rest("GET", f"{MR}/1/discussions?per_page=100", None, pages=[discussions])
    fake.rest("GET", f"{MR}/1/draft_notes?per_page=100", None, pages=[[]])
    fake.rest("GET", "user", gl_user("alice"))
    service = ForgeService(gh_argv=["nonexistent-gh"], glab_argv=fake.argv)
    repo = _open(runtime, service, s)

    class Store:
        def __init__(self) -> None:
            self.data: dict[str, Any] = {}

        def get(self, key: str, default: Any = None) -> Any:
            return self.data.get(key, default)

        def set(self, key: str, value: Any) -> None:
            self.data[key] = value

    store = Store()
    repo.viewed_store = store
    h = H(runtime, repo, parse_merge_request(mr), parse_diff_entry(gl_diff(PATH, s.patch)))
    h.ctl.refresh(keep=False)
    yield fake, s, h, store
    h.ctl.close()


def test_gitlab_threads_positions_and_review(gl: tuple[FakeForgeCli, Scenario, H, Any]) -> None:
    fake, s, h, _store = gl
    init = h.init()
    assert init["title"] == "DIFF: app.py (!1)"
    assert init["caps"]["commentOutsideHunks"] is True
    assert [t["id"] for t in init["threads"]] == ["D1"]
    assert [t["id"] for t in init["orphans"]] == ["D2"]  # another version, commit missing
    assert init["review"]["verdicts"] == ["comment", "approve", "request_changes"]
    assert init["viewed"] == {"value": "unviewed", "local": True}
    # a context line outside the hunks: both numbers
    rows = init["doc"]["rows"]
    outside = next(i for i, r in enumerate(rows) if r[3] is None and r[0] == " ")
    fake.rest(
        "POST",
        f"{MR}/1/discussions",
        {"id": "D9", "notes": [gl_note(310, author="alice", position=same_pos(s))]},
    )
    res = h.request({"op": "comment", "startRow": outside, "endRow": outside, "body": "Hm"})
    assert res["ok"], res
    pos = fake.calls(f"POST {MR}/1/discussions")[0]["body"]["position"]
    assert pos["old_line"] == rows[outside][1] and pos["new_line"] == rows[outside][2]
    assert pos["head_sha"] == s.head and pos["base_sha"] == s.base
    # in a review: a draft note
    fake.rest("POST", f"{MR}/1/draft_notes", gl_draft_note(801, position=same_pos(s)))
    r3 = h.row(init, "+", "line three")
    res = h.request({"op": "comment", "startRow": r3, "endRow": r3, "body": "D", "mode": "review"})
    assert res["ok"], res
    assert fake.calls(f"POST {MR}/1/draft_notes")[0]["body"]["position"]["new_line"] == 3
    # submit with approve: publish + approve
    fake.rest("GET", f"{MR}/1/draft_notes?per_page=100", None, pages=[[gl_draft_note(801)]])
    fake.rest("POST", f"{MR}/1/draft_notes/bulk_publish", {})
    fake.rest("POST", f"{MR}/1/approve", {})
    res = h.request({"op": "review", "action": "submit", "verdict": "approve", "body": ""})
    assert res["ok"], res
    assert fake.calls(f"POST {MR}/1/draft_notes/bulk_publish")
    assert fake.calls(f"POST {MR}/1/approve")[0]["body"] == {"sha": s.head}
    # request changes: the comments are published, the verdict goes through GraphQL
    fake.graphql("ForgeRequestChanges", {"mergeRequestRequestChanges": {"errors": []}})
    res = h.request({"op": "review", "action": "submit", "verdict": "request_changes", "body": "x"})
    assert res["ok"], res
    assert fake.calls("graphql ForgeRequestChanges")[0]["vars"]["iid"] == "1"
    assert "Revoke My Approval" in [label for label, _ in h.review.menu_items(None)]


def test_gitlab_opening_a_diff_asks_the_host_for_little(
    gl: tuple[FakeForgeCli, Scenario, H, Any],
) -> None:
    """Every request is a process of its own (inside WSL a second or so)."""
    fake, _s, h, _store = gl
    h.init()
    asked_first = sorted(c["key"].split("?")[0] for c in fake.calls("GET "))
    assert asked_first == [
        f"GET {MR}/1/discussions",
        f"GET {MR}/1/draft_notes",
    ]
    # again: is there a newer head? There is not, so the files are not read again
    fake.clear_calls()
    h.ctl.refresh(keep=True)
    h.init(2)
    asked = {c["key"].split("?")[0] for c in fake.calls("GET ")}
    assert asked - {"GET user"} == {
        f"GET {MR}/1",
        f"GET {MR}/1/discussions",
        f"GET {MR}/1/draft_notes",
    }


def test_the_texts_and_the_review_are_read_side_by_side(
    gl: tuple[FakeForgeCli, Scenario, H, Any],
    runtime: AsyncRuntime,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake, _s, h, _store = gl
    h.init()
    repo = h.source.repo
    waiting: set[str] = set()
    all_here = asyncio.Event()

    def meet(name: str) -> None:
        real = getattr(repo, name)

        async def call(*args: Any) -> Any:
            waiting.add(name)
            if len(waiting) == 3:
                all_here.set()
            await asyncio.wait_for(all_here.wait(), 20)  # one after the other: never
            return await real(*args)

        monkeypatch.setattr(repo, name, call)

    for name in ("merge_base", "review_state", "viewed_files"):
        meet(name)
    loaded = runtime.submit(h.source.load(encoding=None, fallback="utf-8")).result(40)
    assert loaded.old_text and loaded.new_text
    assert len(waiting) == 3


def same_pos(s: Scenario) -> dict[str, Any]:
    return gl_position(PATH, new_line=3, head_sha=s.head, base_sha=s.base, start_sha=s.base)


def test_gitlab_viewed_local_and_changed(
    gl: tuple[FakeForgeCli, Scenario, H, Any], runtime: AsyncRuntime
) -> None:
    fake, s, h, store = gl
    h.init()
    assert h.request({"op": "viewed", "value": True})["ok"]
    assert h.ops("viewed")[-1]["viewed"] == {"value": "viewed", "local": True}
    assert list(store.data) == ["viewed:gitlab:gitlab.com:acme/tools/widgets:1"]
    assert not fake.calls("graphql")
    # the file's patch changes on the host (a new head): the mark reads back as "changed"
    new_mr = gl_mr(1, head_sha=s.head, base_sha=s.base, start_sha=s.base)
    fake.rest("GET", f"{MR}/1", new_mr)
    fake.rest(
        "GET",
        f"{MR}/1/diffs?per_page=100",
        None,
        pages=[[gl_diff(PATH, s.patch.replace("line three", "line 3!"))]],
    )
    h.source.repo._files.clear()  # pyright: ignore[reportPrivateUsage]  # the per-head cache
    h.ctl.refresh(keep=True)
    init = h.init(2)
    assert init["viewed"] == {"value": "changed", "local": True}


def test_gitlab_suggestion_committed_with_the_native_api(
    gl: tuple[FakeForgeCli, Scenario, H, Any],
) -> None:
    fake, s, h, _store = gl
    init = h.init()
    [d1] = init["threads"]
    assert d1["comments"][0]["suggestions"][0]["canApply"]
    sh(s.root, "switch", "-q", "main")
    fake.rest("PUT", "suggestions/901/apply", gl_suggestion(901, applied=True))
    res = h.request({"op": "applySuggestion", "thread": "D1", "comment": "301", "index": 0})
    assert res["ok"], res
    assert fake.calls("PUT suggestions/901/apply")[0]["body"] == {
        "commit_message": "Apply suggestion from bob"
    }
    assert "on GitLab" in h.host.questions[-1]
    h.init(2)


def test_gitlab_suggestion_local_with_an_open_buffer(
    gl: tuple[FakeForgeCli, Scenario, H, Any],
) -> None:
    fake, s, h, _store = gl
    h.init()
    path = s.root / PATH
    buffer = "# unsaved\n" + HEAD_TEXT
    h.host.buffers[path] = buffer
    res = h.request({"op": "applySuggestion", "thread": "D1", "comment": "301", "index": 0})
    assert res["ok"], res
    [(_p, edit, expect)] = h.host.applied
    assert expect == buffer and (edit.start, edit.end) == (4, 4)  # moved by the buffer's line
    assert not fake.calls("PUT")


def test_gitlab_list_item_gets_its_diff_refs_first(
    gl: tuple[FakeForgeCli, Scenario, H, Any], runtime: AsyncRuntime
) -> None:
    from dataclasses import replace

    _fake, _s, h, _store = gl
    h.init()
    bare = replace(h.source.cr, base_sha="", start_sha="")  # as the merge request list has it
    h2 = H(runtime, h.source.repo, bare, h.source.file)
    h2.ctl.refresh(keep=False)
    init = h2.init()
    assert init["doc"]["complete"] is True and "notice" not in init
    assert h2.source.cr.base_sha == h.source.cr.base_sha
    h2.ctl.close()
