"""GUI tests of the code review UI (ui/forge/) against the **fake** gh / glab
(tests/fake_forge.py) and real temporary git repositories — never the real CLIs, never
a real GitHub / GitLab repository."""

from __future__ import annotations

import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from tests.fake_forge import (
    FakeForgeCli,
    gl_approvals,
    gl_diff,
    gl_discussion,
    gl_draft_note,
    gl_mr,
    gl_note,
    gl_position,
    gl_reviewer,
    gl_user,
    inbox_pr_node,
    inbox_search,
    pr_node,
    rest_comment,
    rest_file,
    review_comment_node,
    thread_node,
)
from tests.ui.conftest import NO_FORGE_CLI, pump, wait_project
from untitled3000.ui.forge import decor, dialogs
from untitled3000.ui.forge import inbox as inbox_mod
from untitled3000.ui.main_frame import SB_GIT, SB_MESSAGE

GIT = shutil.which("git")
TIMEOUT = 20.0


def lines(n: int, prefix: str = "line") -> str:
    return "".join(f"{prefix} {i}\n" for i in range(1, n + 1))


BASE_TEXT = lines(20)
# head: line 3 modified, two lines inserted after line 10, line 15 removed
HEAD_TEXT = (
    lines(2)
    + "line three\n"
    + "".join(f"line {i}\n" for i in range(4, 11))
    + "new a\nnew b\n"
    + "".join(f"line {i}\n" for i in range(11, 15))
    + "".join(f"line {i}\n" for i in range(16, 21))
)
GH = "repos/acme/widgets"
GL = "projects/acme%2Ftools%2Fwidgets/merge_requests"


# ------------------------------------------------------------------------------- helpers


@pytest.fixture(autouse=True)
def _git_isolation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    if GIT is None:
        pytest.skip("git not found on PATH")
    empty = tmp_path / "empty-gitconfig"
    empty.write_text("")
    for k, v in {
        "GIT_CONFIG_GLOBAL": str(empty),
        "GIT_CONFIG_SYSTEM": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "Test User",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test User",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }.items():
        monkeypatch.setenv(k, v)
    for k in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GH_REPO", "GH_HOST"):
        monkeypatch.delenv(k, raising=False)


def sh(cwd: Path, *args: str) -> str:
    assert GIT is not None
    r = subprocess.run(
        [GIT, *args],
        cwd=cwd,
        capture_output=True,
        check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if r.returncode != 0:
        raise AssertionError(f"git {' '.join(args)}: {r.stderr.decode(errors='replace')}")
    return r.stdout.decode("utf-8", "replace")


def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))
    return path


@dataclass
class Repo:
    root: Path
    base: str
    head: str
    patch: str
    bare: Path


def make_repo(tmp_path: Path, url: str, *, pushed: bool = True) -> Repo:
    root = tmp_path / "work"
    root.mkdir()
    sh(root, "init", "-q", "-b", "main")
    for k, v in (
        ("user.name", "Test User"),
        ("user.email", "test@example.com"),
        ("core.autocrlf", "false"),
        ("commit.gpgsign", "false"),
    ):
        sh(root, "config", k, v)
    write(root / "src" / "app.py", BASE_TEXT)
    write(root / "README.md", "hello\n")
    sh(root, "add", "-A")
    sh(root, "commit", "-q", "-m", "base")
    base = sh(root, "rev-parse", "HEAD").strip()
    sh(root, "switch", "-q", "-c", "feature/frob")
    write(root / "src" / "app.py", HEAD_TEXT)
    sh(root, "add", "-A")
    sh(root, "commit", "-q", "-m", "Frobnicate the widgets\n\nBecause they need it.")
    head = sh(root, "rev-parse", "HEAD").strip()
    sh(root, "remote", "add", "origin", url)
    bare = tmp_path / "remote.git"
    bare.mkdir()
    sh(bare, "init", "-q", "--bare", "-b", "main")
    sh(root, "remote", "set-url", "--push", "origin", str(bare))  # pushes stay local
    if pushed:
        sh(root, "update-ref", "refs/remotes/origin/feature/frob", "HEAD")
        sh(root, "update-ref", "refs/remotes/origin/main", base)
        sh(root, "branch", "-q", "--set-upstream-to=origin/feature/frob")
    diff = sh(root, "diff", "--no-color", "-U3", base, head, "--", "src/app.py")
    return Repo(root.resolve(), base, head, diff[diff.index("@@") :], bare)


def gh_threads(fake: FakeForgeCli, *nodes: dict[str, Any]) -> None:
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


def gh_pending(fake: FakeForgeCli, review: str | None = None, count: int = 0) -> None:
    nodes = (
        [{"id": review, "viewerDidAuthor": True, "comments": {"totalCount": count}}]
        if review
        else []
    )
    fake.graphql(
        "ForgePendingReview", {"repository": {"pullRequest": {"reviews": {"nodes": nodes}}}}
    )


def default_threads(r: Repo) -> list[dict[str, Any]]:
    return [
        thread_node(
            "T-line3", line=3, comments=(review_comment_node(1001, body="Please rename this."),)
        ),
        thread_node(
            "T-range",
            line=12,
            start_line=11,
            start_side="RIGHT",
            comments=(
                review_comment_node(
                    1002, author="carol", body="Shout:\n```suggestion\nnew A\nnew B\n```\n"
                ),
                review_comment_node(1003, author="alice", body="Hm.", can_edit=True),
            ),
        ),
        thread_node(
            "T-resolved",
            line=5,
            resolved=True,
            comments=(review_comment_node(1004, body="Fixed?"),),
        ),
        thread_node(
            "T-outdated",
            line=None,
            original_line=15,
            outdated=True,
            comments=(review_comment_node(1005, body="Why remove 15?", original_commit=r.base),),
        ),
    ]


def github(tmp_path: Path, **kw: Any) -> tuple[Repo, FakeForgeCli]:
    r = make_repo(tmp_path, "https://github.com/acme/widgets.git", **kw)
    fake = FakeForgeCli(tmp_path / "fake-gh", "gh").login("github.com", "alice")
    node = pr_node(7, head_sha=r.head, base_sha=r.base, review_requests=("bob",))
    fake.graphql("ForgeBranchPullRequests", {"repository": {"pullRequests": {"nodes": [node]}}})
    fake.graphql("ForgePullRequest", {"repository": {"pullRequest": node}}, vars={"number": 7})
    other = pr_node(8, title="Another one", author="dave", head="feature/other")
    fake.graphql("ForgePullRequest", {"repository": {"pullRequest": other}}, vars={"number": 8})
    fake.graphql(
        "ForgePullRequests",
        {
            "repository": {
                "pullRequests": {
                    "totalCount": 2,
                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                    "nodes": [other, node],
                }
            }
        },
    )
    fake.graphql(
        "ForgeSearchPullRequests",
        {"search": {"issueCount": 1, "pageInfo": {"hasNextPage": False}, "nodes": [node]}},
    )
    fake.graphql("ForgeRepository", {"repository": {"defaultBranchRef": {"name": "main"}}})
    gh_threads(fake, *default_threads(r))
    gh_pending(fake)
    fake.rest(
        "GET", f"{GH}/pulls/7/files?per_page=100", None, pages=[[rest_file("src/app.py", r.patch)]]
    )
    fake.rest("GET", f"{GH}/pulls/8/files?per_page=100", None, pages=[[]])
    fake.rest("GET", f"{GH}/issues/7/comments?per_page=100", [rest_comment(1, body="LGTM")])
    fake.rest("GET", f"{GH}/issues/8/comments?per_page=100", [])
    return r, fake


def start(
    frame: Any,
    r: Repo,
    *,
    gh: FakeForgeCli | None = None,
    glab: FakeForgeCli | None = None,
    diff_view: bool = False,
) -> Any:
    """Open the repository as the project and wait for the forge state. The pane's *diff*
    opens the text tab here (``diff.web_view`` off) unless ``diff_view`` (the diff view:
    ``tests/ui/diffview/test_review_tab.py``)."""
    from untitled3000.core.settings import parse_settings_object

    frame.app.settings.set_layer(
        "user",
        parse_settings_object({"git": {"status_debounce_ms": 20}, "diff": {"web_view": diff_view}}),
    )
    # the CLI a test does not script fails at once: never the real gh / glab (the review
    # inbox polls both, whatever the repository's host)
    frame.app.forge.use_cli(
        gh_argv=gh.argv if gh else NO_FORGE_CLI, glab_argv=glab.argv if glab else NO_FORGE_CLI
    )
    frame.workspace.load(r.root)
    wait_project(frame)
    assert pump(lambda: frame.forge.fs is not None, timeout=TIMEOUT), "no forge state"
    fs = frame.forge.fs
    assert pump(lambda: fs.status not in ("idle", "opening") and not fs.loading, timeout=TIMEOUT)
    return fs


def list_texts(pane: Any) -> list[str]:
    """The pane's rows once none of them shows the loading spinner in place of its
    symbol (the current change request loads its details as soon as the list is there)."""
    pump(lambda: not pane._spin_rows, timeout=TIMEOUT)
    return pane.list_texts()


def loaded(frame: Any, r: Repo, **kw: Any) -> Any:
    fs = start(frame, r, **kw)
    assert fs.ok, fs.problem
    assert pump(lambda: fs.current is not None, timeout=TIMEOUT)
    return fs


def open_app(frame: Any, r: Repo) -> Any:
    path = r.root / "src" / "app.py"
    frame.open_file(path)
    assert pump(lambda: frame.find_view(path) is not None, timeout=5)
    view = frame.find_view(path)
    assert pump(
        lambda: _doc(frame, view) is not None and _doc(frame, view).key is not None, timeout=TIMEOUT
    )
    return view


def _doc(frame: Any, view: Any) -> Any:
    return frame.forge.docs.get(id(view))


def annotation(view: Any, line: int) -> str:
    """The annotation text without the stripe at the start of each line."""
    from untitled3000.ui.forge.model import BAR

    text = view.AnnotationGetText(line)
    return "\n".join(r.removeprefix(BAR) for r in text.split("\n"))


def wait_calls(fake: FakeForgeCli, key: str, n: int = 1) -> list[dict[str, Any]]:
    assert pump(lambda: len(fake.calls(key)) >= n, timeout=TIMEOUT), f"no call {key}"
    return fake.calls(key)


class Dlg:
    """Scripted answers for ui/forge/dialogs.py; records every question."""

    def __init__(self, mp: pytest.MonkeyPatch) -> None:
        self.calls: list[tuple[str, Any]] = []
        self.comments: list[dialogs.CommentInput | None] = []
        self.texts: list[str | None] = []
        self.submits: list[dialogs.SubmitInput | None] = []
        self.creates: list[dialogs.CreateInput | None] = []
        self.merges: list[dialogs.MergeInput | None] = []
        self.confirms: list[bool] = []
        self.urls: list[str] = []
        mp.setattr(dialogs, "ask_comment", self._comment)
        mp.setattr(dialogs, "ask_text", self._text)
        mp.setattr(dialogs, "ask_submit", self._submit)
        mp.setattr(dialogs, "ask_create", self._create)
        mp.setattr(dialogs, "ask_merge", self._merge)
        mp.setattr(dialogs, "confirm", self._confirm)
        mp.setattr(dialogs, "open_url", self.urls.append)

    def _comment(self, parent: Any, title: str, **kw: Any) -> Any:
        self.calls.append(("comment", (title, kw)))
        return self.comments.pop(0) if self.comments else None

    def _text(self, parent: Any, title: str, prompt: str = "", initial: str = "") -> Any:
        self.calls.append(("text", (title, initial)))
        return self.texts.pop(0) if self.texts else None

    def _submit(self, parent: Any, **kw: Any) -> Any:
        self.calls.append(("submit", kw))
        return self.submits.pop(0) if self.submits else None

    def _create(self, parent: Any, defaults: dialogs.CreateDefaults) -> Any:
        self.calls.append(("create", defaults))
        return self.creates.pop(0) if self.creates else None

    def _merge(self, parent: Any, what: str, methods: Any, *, warning: str = "") -> Any:
        self.calls.append(("merge", (what, list(methods), warning)))
        return self.merges.pop(0) if self.merges else None

    def _confirm(self, parent: Any, message: str, *, action: str) -> bool:
        self.calls.append(("confirm", message))
        return self.confirms.pop(0) if self.confirms else False

    def kinds(self) -> list[str]:
        return [k for k, _ in self.calls]


@pytest.fixture
def dlg(monkeypatch: pytest.MonkeyPatch) -> Dlg:
    return Dlg(monkeypatch)


def status(frame: Any, field: int = SB_MESSAGE) -> str:
    return frame.status.GetStatusText(field)


# ------------------------------------------------------------------------------- states


def test_tool_missing_and_not_logged_in(u3k, tmp_path: Path) -> None:
    from untitled3000.core.settings import parse_settings_object

    r = make_repo(tmp_path, "https://github.com/acme/widgets.git")
    u3k.app.settings.set_layer(
        "user",
        parse_settings_object({"forge": {"gh_path": str(tmp_path / "nope" / "gh.exe")}}),
    )
    # the configured (missing) executable, never PATH's gh; glab fails at once
    u3k.app.forge.use_cli(glab_argv=NO_FORGE_CLI)
    u3k.workspace.load(r.root)
    wait_project(u3k)
    assert pump(
        lambda: u3k.forge.fs is not None and u3k.forge.fs.status == "tool_missing", timeout=TIMEOUT
    )
    u3k.run_command("forge.toggle_pane")
    pane = u3k.review_pane
    assert pump(lambda: pane.built, timeout=5)
    assert "gh" in pane.header_text() and "winget install GitHub.cli" in pane.header_text()
    assert "winget" in pane.html
    # logged out: the login hint, no data
    fake = FakeForgeCli(tmp_path / "fake-gh", "gh")  # nobody logged in
    u3k.app.forge.use_cli(gh_argv=fake.argv, glab_argv=NO_FORGE_CLI)
    u3k.forge.refresh()
    fs = u3k.forge.fs
    assert pump(lambda: fs.status == "not_logged_in", timeout=TIMEOUT)
    assert "gh auth login --hostname github.com" in pane.header_text()
    assert status(u3k, SB_GIT).endswith("feature/frob") or "#" not in status(u3k, SB_GIT)
    assert not fake.calls("graphql")  # nothing but auth status


def test_no_forge_remote(u3k, tmp_path: Path) -> None:
    r = make_repo(tmp_path, str(tmp_path / "elsewhere.git"))
    fs = start(u3k, r)
    assert fs.status == "no_remote" and fs.problem is not None
    assert "no GitHub or GitLab remote" in fs.problem.message


# ------------------------------------------------------------------------------- editor threads


def test_threads_at_mapped_lines_of_the_buffer(u3k, tmp_path: Path) -> None:
    r, fake = github(tmp_path)
    fs = loaded(u3k, r, gh=fake)
    assert fs.current.number == 7 and "src/app.py" in fs.files
    view = open_app(u3k, r)
    # line 3 ("line three"), the range 11-12 (shown at its last line), the outdated one at
    # the line that followed the removed line 15 ("line 16" = line 17 now); resolved hidden
    assert decor.thread_lines(view) == [2, 11, 16]
    a3 = annotation(view, 2)
    assert "bob" in a3 and "Please rename this." in a3
    a12 = annotation(view, 11)
    assert "carol" in a12 and "│ new A" in a12 and "↳ alice" in a12
    assert "outdated" in annotation(view, 16) and "Why remove 15?" in annotation(view, 16)
    assert annotation(view, 4) == ""
    # status bar: after the branch
    assert pump(lambda: "#7" in status(u3k, SB_GIT), timeout=5)
    text = status(u3k, SB_GIT)
    assert text.startswith("feature/frob") and "3 threads" in text
    # resolved threads on demand (one line)
    u3k.run_command("forge.toggle_resolved_threads")
    assert decor.thread_lines(view) == [2, 4, 11, 16]
    assert annotation(view, 4).startswith("✓ bob: Fixed?")
    u3k.run_command("forge.toggle_resolved_threads")
    assert decor.thread_lines(view) == [2, 11, 16]
    # typing moves the threads with their lines; unsaved text is what gets mapped
    view.InsertText(0, "# one\n# two\n")
    assert decor.thread_lines(view) == [4, 13, 18]
    u3k.forge.remap(view)
    assert pump(
        lambda: not _doc(u3k, view).mapping and decor.thread_lines(view) == [4, 13, 18],
        timeout=TIMEOUT,
    )
    # right-click menu: comment on any line of a changed file, thread actions on a thread line
    from untitled3000.ui import editor_menu

    view.GotoLine(0)
    ids = [e.command for e in editor_menu.entries(u3k, view) if e is not None]
    assert "forge.add_comment" in ids and "forge.reply" not in ids
    view.GotoLine(4)
    # (commands only: subsystems' submenus such as Claude follow the review group)
    ids = [e.command for e in editor_menu.entries(u3k, view) if e and e.children is None]
    assert ids[-4:] == ["forge.add_comment", "forge.reply", "forge.resolve", "forge.thread_actions"]
    # next / previous thread
    view.GotoLine(0)
    u3k.run_command("forge.next_thread")
    assert view.GetCurrentLine() == 4
    u3k.run_command("forge.next_thread")
    assert view.GetCurrentLine() == 13
    u3k.run_command("forge.prev_thread")
    assert view.GetCurrentLine() == 4
    # off
    from untitled3000.core.settings import parse_settings_object

    u3k.app.settings.set_layer(
        "user", parse_settings_object({"forge": {"threads_in_editor": "compact"}})
    )
    assert pump(
        lambda: annotation(view, 4).count("\n") == 0 and "bob: Please" in annotation(view, 4),
        timeout=5,
    )
    u3k.app.settings.set_layer(
        "user", parse_settings_object({"forge": {"threads_in_editor": "off"}})
    )
    assert pump(lambda: decor.thread_lines(view) == [], timeout=5)


def test_thread_bubbles_follow_the_zoom(u3k, tmp_path: Path) -> None:
    from untitled3000.ui.editor.styling import MARGIN_SYMBOLS

    r, fake = github(tmp_path)
    loaded(u3k, r, gh=fake)
    view = open_app(u3k, r)
    assert decor.thread_lines(view) == [2, 11, 16]
    normal = view.GetMarginWidth(MARGIN_SYMBOLS)
    assert normal == decor.margin_width(view)
    view.SetZoom(10)  # bigger font: bigger bubbles, a wider margin
    assert pump(lambda: view.GetMarginWidth(MARGIN_SYMBOLS) == decor.margin_width(view) > normal)
    view.SetZoom(0)
    assert pump(lambda: view.GetMarginWidth(MARGIN_SYMBOLS) == normal)
    # no threads any more: the margin gets its old width back
    from untitled3000.core.settings import parse_settings_object

    u3k.app.settings.set_layer(
        "user", parse_settings_object({"forge": {"threads_in_editor": "off"}})
    )
    assert pump(lambda: decor.thread_lines(view) == [], timeout=5)
    assert view.GetMarginWidth(MARGIN_SYMBOLS) < normal


def test_reply_and_resolve(u3k, tmp_path: Path, dlg: Dlg) -> None:
    r, fake = github(tmp_path)
    loaded(u3k, r, gh=fake)
    view = open_app(u3k, r)
    view.GotoLine(2)
    fake.rest("POST", f"{GH}/pulls/7/comments/1001/replies", rest_comment(3001, body="Done"))
    dlg.comments.append(dialogs.CommentInput("Done", "single"))
    u3k.run_command("forge.reply")
    (call,) = wait_calls(fake, f"POST {GH}/pulls/7/comments/1001/replies")
    assert call["body"] == {"body": "Done"}
    title, kw = dlg.calls[0][1]
    assert "src/app.py:3" in title and kw["pending"] is None
    fake.graphql("ForgeResolveThread", {"resolveReviewThread": {"thread": {"id": "T-line3"}}})
    u3k.run_command("forge.resolve")
    (call,) = wait_calls(fake, "graphql ForgeResolveThread")
    assert call["vars"] == {"id": "T-line3"}
    # nothing on this line: a message, no request
    view.GotoLine(0)
    u3k.run_command("forge.resolve")
    assert "No review thread on this line" in status(u3k)
    # the thread menu (margin bubble / Thread Actions) of the range thread
    (item,) = u3k.forge.threads_at(view, 11)
    labels = [label for label, _ in u3k.forge.thread_actions(item)]
    assert labels[:3] == ["Reply…", "Resolve", "Apply Suggestion from carol"]
    assert "Edit My Comment (Hm.)…" in labels and labels[-1] == "Open in Browser"
    # edit / delete my own comment (alice's reply)
    view.GotoLine(11)
    fake.rest("PATCH", f"{GH}/pulls/comments/1003", {})
    dlg.texts.append("Hm, fine.")
    u3k.run_command("forge.edit_comment")
    (call,) = wait_calls(fake, f"PATCH {GH}/pulls/comments/1003")
    assert call["body"] == {"body": "Hm, fine."}
    fake.rest("DELETE", f"{GH}/pulls/comments/1003", None, status=204)
    dlg.confirms.append(True)
    u3k.run_command("forge.delete_comment")
    wait_calls(fake, f"DELETE {GH}/pulls/comments/1003")


def test_apply_suggestion_is_one_undo_step(u3k, tmp_path: Path, dlg: Dlg) -> None:
    r, fake = github(tmp_path)
    loaded(u3k, r, gh=fake)
    view = open_app(u3k, r)
    before = view.GetText()
    view.GotoLine(11)
    u3k.run_command("forge.apply_suggestion")
    assert pump(lambda: view.GetText() != before, timeout=TIMEOUT)
    got = view.GetText().splitlines()
    assert got[10:12] == ["new A", "new B"] and got[9] == "line 10" and got[12] == "line 11"
    assert "Applied carol's suggestion" in status(u3k)
    assert dlg.kinds() == []  # exact: no question
    view.Undo()
    assert view.GetText() == before


def test_comment_on_selection_sends_the_range(u3k, tmp_path: Path, dlg: Dlg) -> None:
    r, fake = github(tmp_path)
    loaded(u3k, r, gh=fake)
    view = open_app(u3k, r)
    # lines 11-12 ("new a", "new b"), the selection ends at the start of line 13
    view.SetSelection(view.PositionFromLine(10), view.PositionFromLine(12))
    fake.rest("POST", f"{GH}/pulls/7/comments", rest_comment(4001, path="src/app.py", line=12))
    dlg.comments.append(dialogs.CommentInput("Why two?", "single"))
    u3k.run_command("forge.add_comment")
    (call,) = wait_calls(fake, f"POST {GH}/pulls/7/comments")
    assert call["body"] == {
        "body": "Why two?",
        "commit_id": r.head,
        "path": "src/app.py",
        "line": 12,
        "side": "RIGHT",
        "start_line": 11,
        "start_side": "RIGHT",
    }
    _, kw = dlg.calls[0][1]
    assert "lines 11-12" in kw["context"]


def test_not_in_diff_message(u3k, tmp_path: Path, dlg: Dlg) -> None:
    r, fake = github(tmp_path)
    loaded(u3k, r, gh=fake)
    view = open_app(u3k, r)
    view.GotoLine(20)  # "line 20": far from every hunk
    u3k.run_command("forge.add_comment")
    assert pump(lambda: "Cannot comment on line 21" in status(u3k), timeout=TIMEOUT)
    assert "GitHub accepts comments only on lines" in status(u3k)
    assert dlg.kinds() == [] and not fake.calls(f"POST {GH}/pulls/7/comments")
    # a line changed in the buffer (not pushed) cannot be commented on either
    view.GotoLine(2)
    view.InsertText(view.PositionFromLine(2), "x")
    u3k.run_command("forge.add_comment")
    assert pump(lambda: "changed locally" in status(u3k), timeout=TIMEOUT)


@pytest.mark.parametrize(
    ("verdict", "event"),
    [("approve", "APPROVE"), ("request_changes", "REQUEST_CHANGES"), ("comment", "COMMENT")],
)
def test_pending_review_and_submit(u3k, tmp_path: Path, dlg: Dlg, verdict: str, event: str) -> None:
    r, fake = github(tmp_path)
    fs = loaded(u3k, r, gh=fake)
    view = open_app(u3k, r)
    fake.graphql("ForgeAddReview", {"addPullRequestReview": {"pullRequestReview": {"id": "PRR_9"}}})
    fake.graphql(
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
    view.GotoLine(2)
    view.SetSelection(view.PositionFromLine(2), view.PositionFromLine(2))
    dlg.comments.append(dialogs.CommentInput("Nit", "review"))
    gh_pending(fake, "PRR_9", 1)  # what the reload after the comment sees
    fake.graphql(
        "ForgePendingReview", {"repository": {"pullRequest": {"reviews": {"nodes": []}}}}
    )  # …but the first lookup (before the comment) finds none
    u3k.run_command("forge.add_comment")
    (call,) = wait_calls(fake, "graphql ForgeAddReviewThread")
    assert (
        call["vars"]["input"]["pullRequestReviewId"] == "PRR_9"
        and call["vars"]["input"]["line"] == 3
    )
    gh_pending(fake, "PRR_9", 1)
    u3k.forge.refresh()
    assert pump(lambda: fs.pending is not None and fs.pending.comments_count == 1, timeout=TIMEOUT)
    assert pump(lambda: "review: 1 pending" in status(u3k, SB_GIT), timeout=5)
    fake.graphql(
        "ForgeSubmitReview", {"submitPullRequestReview": {"pullRequestReview": {"id": "PRR_9"}}}
    )
    dlg.submits.append(dialogs.SubmitInput(verdict, "Summary"))  # type: ignore[arg-type]
    u3k.run_command("forge.submit_review")
    (call,) = wait_calls(fake, "graphql ForgeSubmitReview")
    assert call["vars"] == {"id": "PRR_9", "event": event, "body": "Summary"}
    assert dlg.calls[-1][1]["pending"] == 1 and dlg.calls[-1][1]["can_request_changes"]


def test_discard_pending_review(u3k, tmp_path: Path, dlg: Dlg) -> None:
    r, fake = github(tmp_path)
    gh_pending(fake, "PRR_5", 2)
    fs = loaded(u3k, r, gh=fake)
    assert pump(lambda: fs.pending is not None, timeout=TIMEOUT)
    fake.graphql(
        "ForgeDeleteReview", {"deletePullRequestReview": {"pullRequestReview": {"id": "x"}}}
    )
    u3k.run_command("forge.discard_review")  # asked, cancelled
    assert dlg.kinds() == ["confirm"] and not fake.calls("graphql ForgeDeleteReview")
    dlg.confirms.append(True)
    u3k.run_command("forge.discard_review")
    (call,) = wait_calls(fake, "graphql ForgeDeleteReview")
    assert call["vars"] == {"id": "PRR_5"}


# ------------------------------------------------------------------------------- pane


def test_pane_lists_filters_and_details(
    u3k, tmp_path: Path, dlg: Dlg, monkeypatch: pytest.MonkeyPatch
) -> None:
    r, fake = github(tmp_path)
    loaded(u3k, r, gh=fake)
    u3k.run_command("forge.toggle_pane")
    pane = u3k.review_pane
    assert pump(lambda: pane.built and pane.rows, timeout=TIMEOUT)
    texts = list_texts(pane)
    assert texts[0].startswith("● #7 ") and texts[1].startswith("#8 Another one")
    assert u3k.panes.pane("review").caption == "Pull Requests"
    assert "GitHub · acme/widgets" in pane.header_text()
    # the current one is selected with its details
    assert pump(
        lambda: pane.selected is not None and pane.selected.number == 7 and "LGTM" in pane.html,
        timeout=TIMEOUT,
    )
    html = pane.html
    assert "feature/frob" in html and "bob" in html and "requested" in html
    assert "Review threads" in html and "Why remove 15?" in html and "outdated" in html
    assert "Frobnicates widgets." in html  # the description, rendered
    # changed files: listed with open (checked out) / diff links; diff → a read-only tab
    assert pump(lambda: pane.files is not None, timeout=TIMEOUT)
    assert "Files changed" in pane.html and "src/app.py" in pane.html
    fi = next(i for i, f in enumerate(pane.files or []) if f.path == "src/app.py")
    assert f'href="u3k:{pane.nonce}:file:{fi}:open"' in pane.html
    before = len(u3k.views())
    pane.click_link(f"u3k:{pane.nonce}:file:{fi}:diff")
    assert pump(lambda: len(u3k.views()) == before + 1, timeout=TIMEOUT)
    diff_view = u3k.views()[-1]
    assert diff_view.GetText().startswith("diff --git a/src/app.py b/src/app.py")
    assert diff_view.GetReadOnly() and diff_view.buffer.syntax == "diff"
    # filters
    pane.set_filter("mine")
    (call,) = wait_calls(fake, "graphql ForgeSearchPullRequests")
    assert "author:@me" in call["vars"]["query"]
    assert pump(lambda: [c.number for c in pane.rows] == [7], timeout=TIMEOUT)
    # outdated thread from the pane: opened at the line it was made on, with a note
    idx = next(i for i, t in enumerate(pane.threads) if t.id == "T-outdated")
    pane.click_link(f"u3k:{pane.nonce}:thread:{idx}:open")
    path = r.root / "src" / "app.py"
    assert pump(lambda: u3k.find_view(path) is not None, timeout=TIMEOUT)
    view = u3k.find_view(path)
    assert pump(lambda: view.GetCurrentLine() == 16, timeout=TIMEOUT)
    assert "Outdated comment" in status(u3k)
    # open in browser goes through dialogs.open_url (never a real browser in tests)
    pane.on_button("browser")
    assert dlg.urls == ["https://github.com/acme/widgets/pull/7"]
    # links someone else could have written: no editor action without this page's key, and
    # only http / https / mailto reach the browser
    resolved: list[object] = []
    monkeypatch.setattr(pane.bridge, "set_resolved", lambda *a: resolved.append(a))
    for forged in (
        "u3k:thread:0:resolve",
        "u3k:not-the-key:thread:0:resolve",
        "u3k:comment:0:delete",
        "file://evil/share/x.exe",
        "tools/setup.bat",
        "ms-msdt:/id",
        "#fn1",
    ):
        pane.click_link(forged)
    pane.click_link("https://example.com/x")
    assert dlg.urls[1:] == ["https://example.com/x"]
    assert resolved == [] and not any(k == "confirm" for k in dlg.kinds())
    # conversation comment
    fake.rest("POST", f"{GH}/issues/7/comments", rest_comment(77, body="Thanks"))
    dlg.texts.append("Thanks")
    pane.click_link(f"u3k:{pane.nonce}:general")
    (call,) = wait_calls(fake, f"POST {GH}/issues/7/comments")
    assert call["body"] == {"body": "Thanks"}


def test_mark_ready_merge_and_checkout(u3k, tmp_path: Path, dlg: Dlg) -> None:
    r, fake = github(tmp_path)
    loaded(u3k, r, gh=fake)
    u3k.run_command("forge.toggle_pane")
    pane = u3k.review_pane
    assert pump(
        lambda: pane.selected is not None and pane.selected.number == 7 and pane.html,
        timeout=TIMEOUT,
    )
    fake.graphql(
        "ForgeConvertToDraft",
        {"convertPullRequestToDraft": {"pullRequest": pr_node(7, draft=True)}},
    )
    u3k.run_command("forge.mark_draft")
    wait_calls(fake, "graphql ForgeConvertToDraft")
    # merge: explicit question with the methods; cancelled → nothing
    u3k.run_command("forge.merge")
    assert pump(lambda: "merge" in dlg.kinds(), timeout=TIMEOUT)
    what, methods, _ = next(v for k, v in dlg.calls if k == "merge")
    assert what.startswith("#7 ") and methods == ["merge", "squash", "rebase"]
    assert not fake.calls(f"PUT {GH}/pulls/7/merge")
    fake.rest("PUT", f"{GH}/pulls/7/merge", {"merged": True})
    dlg.merges.append(dialogs.MergeInput("squash"))
    u3k.run_command("forge.merge")
    (call,) = wait_calls(fake, f"PUT {GH}/pulls/7/merge")
    assert call["body"] == {"merge_method": "squash", "sha": r.head}
    # checkout of #8 with a dirty working tree: asked first
    write(r.root / "README.md", "changed\n")
    u3k.app.git.refresh(u3k.forge.fs.git_state, delay=0)
    assert pump(
        lambda: bool(u3k.forge.fs.git_state.status and u3k.forge.fs.git_state.status.entries),
        timeout=TIMEOUT,
    )
    pane.select_number(8)
    assert pump(lambda: pane.selected is not None and pane.selected.number == 8, timeout=TIMEOUT)
    fake.command(["pr", "checkout"], git=[["switch", "-q", "-c", "review-8", "main"]])
    u3k.run_command("forge.checkout")
    assert "confirm" in dlg.kinds() and not fake.calls("pr checkout")
    dlg.confirms.append(True)
    u3k.run_command("forge.checkout")
    (call,) = wait_calls(fake, "pr checkout")
    assert call["argv"] == ["pr", "checkout", "8", "--repo", "acme/widgets"]
    assert pump(lambda: "Checked out #8 as review-8" in status(u3k), timeout=TIMEOUT)


def test_create_draft_push_confirm(u3k, tmp_path: Path, dlg: Dlg) -> None:
    r, fake = github(tmp_path, pushed=False)
    fake.graphql("ForgeBranchPullRequests", {"repository": {"pullRequests": {"nodes": []}}})
    fs = start(u3k, r, gh=fake)
    assert fs.ok and fs.current is None
    created = pr_node(9, draft=True, head_sha=r.head, base_sha=r.base)
    fake.rest("POST", f"{GH}/pulls", {"number": 9})
    fake.rest("POST", f"{GH}/pulls/9/requested_reviewers", {})
    fake.graphql("ForgePullRequest", {"repository": {"pullRequest": created}}, vars={"number": 9})
    fake.rest("GET", f"{GH}/pulls/9/files?per_page=100", None, pages=[[]])
    fake.rest("GET", f"{GH}/issues/9/comments?per_page=100", [])
    dlg.creates.append(
        dialogs.CreateInput(
            "main", "Frobnicate the widgets", "Body", draft=True, reviewers="@bob, carol"
        )
    )
    dlg.confirms += [True, False]  # push and create: yes; open in the browser: no
    u3k.run_command("forge.create")
    (call,) = wait_calls(fake, f"POST {GH}/pulls")
    defaults = dlg.calls[0][1]
    assert defaults.title == "Frobnicate the widgets" and defaults.base == "main"
    assert defaults.body == "Because they need it." and defaults.branch == "feature/frob"
    assert "not on the remote" in dlg.calls[1][1]
    assert call["body"] == {
        "title": "Frobnicate the widgets",
        "head": "feature/frob",
        "base": "main",
        "body": "Body",
        "draft": True,
    }
    assert sh(r.bare, "rev-parse", "refs/heads/feature/frob").strip() == r.head  # pushed
    rr = wait_calls(fake, f"POST {GH}/pulls/9/requested_reviewers")[0]
    assert rr["body"]["reviewers"] == ["bob", "carol"]
    assert pump(lambda: "Created #9 (draft)" in status(u3k), timeout=TIMEOUT)
    assert pump(
        lambda: u3k.review_pane.selected is not None and u3k.review_pane.selected.number == 9,
        timeout=TIMEOUT,
    )
    assert dlg.urls == []
    # the push went through git: it is in the command log with the gh calls
    lines_ = [rec.command_line for rec in u3k.app.git.runner.log.entries()]
    assert any(" push " in f" {ln} " for ln in lines_) and any(
        ln.startswith("gh ") for ln in lines_
    )


# ------------------------------------------------------------------------------- GitLab


def gitlab(tmp_path: Path) -> tuple[Repo, FakeForgeCli]:
    r = make_repo(tmp_path, "git@gitlab.com:acme/tools/widgets.git")
    fake = FakeForgeCli(tmp_path / "fake-glab", "glab").login("gitlab.com", "alice")
    mr = gl_mr(3, head_sha=r.head, base_sha=r.base, start_sha=r.base, reviewers=("bob",))
    fake.rest("GET", f"{GL}?source_branch=*", [mr])
    fake.rest("GET", f"{GL}?*", [mr])
    fake.rest("GET", f"{GL}/3", mr)
    fake.rest(
        "GET",
        f"{GL}/3/approvals",
        {"approved": False, "approvals_required": 1, "approvals_left": 1, "approved_by": []},
    )
    fake.rest("GET", "projects/42/pipelines/77/jobs?per_page=100", None, pages=[[]])
    fake.rest("GET", "user", gl_user("alice"))
    fake.rest("GET", f"{GL}/3/diffs?per_page=100", None, pages=[[gl_diff("src/app.py", r.patch)]])
    pos = gl_position(new_line=3, head_sha=r.head, base_sha=r.base, start_sha=r.base)
    fake.rest(
        "GET",
        f"{GL}/3/discussions?per_page=100",
        None,
        pages=[[gl_discussion("D1", notes=(gl_note(1, position=pos, body="Rename?"),))]],
    )
    fake.rest(
        "GET",
        f"{GL}/3/draft_notes?per_page=100",
        None,
        pages=[[gl_draft_note(801, discussion_id="D1")]],
    )
    fake.rest("GET", f"{GL}/3/notes?*", [])
    return r, fake


def test_gitlab_threads_draft_notes_and_approve(u3k, tmp_path: Path, dlg: Dlg) -> None:
    r, fake = gitlab(tmp_path)
    fs = loaded(u3k, r, glab=fake)
    assert fs.kind == "gitlab" and fs.current.ref == "!3"
    assert fs.pending is not None and fs.pending.draft_ids == (801,)
    view = open_app(u3k, r)
    assert decor.thread_lines(view) == [2]
    text = annotation(view, 2)
    assert "Rename?" in text and "(pending)" in text  # the draft note reply
    assert pump(
        lambda: "!3" in status(u3k, SB_GIT) and "review: 1 pending" in status(u3k, SB_GIT),
        timeout=5,
    )
    # pane caption by provider
    u3k.run_command("forge.toggle_pane")
    assert pump(lambda: u3k.review_pane.built, timeout=5)
    assert u3k.panes.pane("review").caption == "Merge Requests"
    # submit: approve publishes the drafts, then approves
    fake.rest("POST", f"{GL}/3/draft_notes", gl_draft_note(803))
    fake.rest("POST", f"{GL}/3/draft_notes/bulk_publish", None, status=204)
    fake.rest("POST", f"{GL}/3/approve", {"approved": True})
    dlg.submits.append(dialogs.SubmitInput("approve", ""))
    u3k.run_command("forge.submit_review")
    wait_calls(fake, f"POST {GL}/3/approve")
    assert fake.calls(f"POST {GL}/3/draft_notes/bulk_publish")
    kw = next(v for k, v in dlg.calls if k == "submit")
    assert kw["can_request_changes"] and kw["note"] == ""
    # un-approve (GitLab only)
    fake.rest("POST", f"{GL}/3/unapprove", {})
    u3k.run_command("forge.unapprove")
    wait_calls(fake, f"POST {GL}/3/unapprove")
    # a new comment as a draft note: the GitLab position with the diff refs
    fake.rest("POST", f"{GL}/3/draft_notes", gl_draft_note(804))
    view.SetSelection(view.PositionFromLine(2), view.PositionFromLine(2))
    dlg.comments.append(dialogs.CommentInput("Draft remark", "review"))
    u3k.run_command("forge.add_comment")
    assert pump(lambda: len(fake.calls(f"POST {GL}/3/draft_notes")) >= 2, timeout=TIMEOUT)
    body = fake.calls(f"POST {GL}/3/draft_notes")[-1]["body"]
    assert body["note"] == "Draft remark"
    p = body["position"]
    assert (p["new_line"], p["head_sha"], p["base_sha"], p["new_path"]) == (
        3,
        r.head,
        r.base,
        "src/app.py",
    )


# ------------------------------------------------------------------------------- review inbox


def inbox_settings(frame: Any, **forge: Any) -> None:
    from untitled3000.core.settings import parse_settings_object

    frame.app.settings.set_layer(
        "user",
        parse_settings_object(
            {"git": {"status_debounce_ms": 20}, "forge": forge, "diff": {"web_view": False}}
        ),
    )


def wait_inbox(frame: Any, polls: int) -> Any:
    inbox = frame.app.forge.inbox
    assert pump(lambda: inbox.polls >= polls and not inbox._running, timeout=TIMEOUT)
    return inbox.snapshot


def test_review_inbox_github_counter_pane_and_quick_panel(
    u3k, tmp_path: Path, dlg: Dlg, monkeypatch: pytest.MonkeyPatch
) -> None:
    r, fake = github(tmp_path)
    fake.graphql(
        "ForgeReviewInbox",
        inbox_search(
            inbox_pr_node(8, title="Another one", author="dave", users=("alice",)),
            inbox_pr_node(
                50,
                repo="other/tool",
                title="Elsewhere",
                teams=("core",),
                updated="2026-11-28T08:00:00Z",
            ),
            # reviewed at the head commit through a team request: not waiting
            inbox_pr_node(9, teams=("core",), reviews=(("alice", "APPROVED", "a" * 40),)),
        ),
    )
    loaded(u3k, r, gh=fake)
    inbox = u3k.app.forge.inbox
    inbox.start()
    inbox.poll(force=True)
    snap = wait_inbox(u3k, 1)
    assert [(w.repo, w.number) for w in snap.items] == [("other/tool", 50), ("acme/widgets", 8)]
    call = fake.calls("graphql ForgeReviewInbox")[0]
    assert "review-requested:@me" in call["vars"]["query"]
    # the counter: global, in its own status-bar field
    st = u3k.ext.status
    assert pump(lambda: st.text("reviews") == "2 to review", timeout=5)
    assert u3k.status.GetStatusText(st.index("reviews")) == "2 to review"
    assert [c for _, c in u3k.forge.inbox.menu()] == [
        "forge.show_waiting_reviews",
        "forge.pick_waiting_review",
        "forge.refresh_review_requests",
    ]
    # the pane: the current branch's first, then the waiting one (bold, ◆), then the rest
    u3k.run_command("forge.toggle_pane")
    pane = u3k.review_pane
    assert pump(lambda: pane.built and pane.list_loaded and pane.rows, timeout=TIMEOUT)
    texts = list_texts(pane)
    assert texts[0].startswith("● #7 ") and texts[1].startswith("◆ #8 Another one")
    assert pane.waiting == {8}
    assert pane.list.GetItemFont(1).GetWeight() == pane.list.GetFont().Bold().GetWeight()
    assert u3k.panes.pane("review").caption == "Pull Requests (1 to review)"

    # filtered to the waiting ones: no request, from the inbox
    # (only list queries count: a background poll may run meanwhile on a loaded machine)
    def list_calls() -> int:
        return len(fake.calls("graphql ForgePullRequests")) + len(
            fake.calls("graphql ForgeSearchPullRequests")
        )

    n = list_calls()
    u3k.run_command("forge.show_waiting_reviews")
    assert pump(lambda: [c.number for c in pane.rows] == [8], timeout=5)
    assert pane.filter == "waiting" and list_calls() == n
    # quick panel over every repository: elsewhere → the browser, here → the pane
    u3k.run_command("forge.pick_waiting_review")
    qp = u3k.quick_panel()
    assert [i.text for i in qp.items] == [
        "other/tool#50 Elsewhere",
        "acme/widgets#8 Another one",
    ]
    assert "this repository" in qp.items[1].hint and "team core" in qp.items[0].hint
    qp.Hide()
    u3k.forge.inbox.open(qp.items[0].payload)
    assert dlg.urls == ["https://github.com/other/tool/pull/50"]
    pane.set_filter("open")
    u3k.forge.inbox.open(qp.items[1].payload)
    assert pump(lambda: pane.selected is not None and pane.selected.number == 8, timeout=TIMEOUT)
    # a new one: announced only when asked (default off)
    shown: list[str] = []
    monkeypatch.setattr(inbox_mod, "show_desktop_notice", lambda f, t, fresh: shown.append(t))
    inbox_settings(u3k, review_notify="desktop")
    fake.graphql(
        "ForgeReviewInbox",
        inbox_search(
            inbox_pr_node(8, title="Another one", author="dave", users=("alice",)),
            inbox_pr_node(50, repo="other/tool", title="Elsewhere", teams=("core",)),
            inbox_pr_node(51, repo="other/tool", title="Brand new", users=("alice",)),
        ),
    )
    before = inbox.polls
    inbox.poll(force=True)
    wait_inbox(u3k, before + 1)
    assert pump(lambda: st.text("reviews") == "3 to review", timeout=5)
    assert shown == ["Review requested: other/tool#51 Brand new — click to see it"]
    assert status(u3k).startswith("Review requested: other/tool#51 Brand new")
    # polling off: the counter goes away, nothing runs
    inbox_settings(u3k, review_poll_seconds=0)
    assert pump(lambda: st.text("reviews") == "", timeout=5)
    n = len(fake.calls("graphql ForgeReviewInbox"))
    inbox.poll()
    assert len(fake.calls("graphql ForgeReviewInbox")) == n


def test_review_inbox_gitlab_conditional_poll_and_bold_row(u3k, tmp_path: Path) -> None:
    r, fake = gitlab(tmp_path)
    inbox_list = (
        "merge_requests?scope=all&state=opened&reviewer_username=alice&per_page=100"
        "&order_by=updated_at&sort=desc"
    )
    mine = gl_mr(5, title="Please look", reviewers=("alice", "bob"), author="bob")
    other = gl_mr(6, title="Approved already", reviewers=("alice",), project_id=43, path="acme/x")
    fake.rest("GET", inbox_list, [mine, other], etag='W/"l1"')
    fake.rest("GET", "projects/42/merge_requests/5/reviewers", [gl_reviewer("alice")])
    fake.rest("GET", "projects/43/merge_requests/6/reviewers", [gl_reviewer("alice", "approved")])
    fake.rest("GET", "projects/43/merge_requests/6/approvals", gl_approvals("alice"), etag='W/"a6"')
    loaded(u3k, r, glab=fake)
    inbox = u3k.app.forge.inbox
    inbox.start()
    inbox.poll(force=True)
    snap = wait_inbox(u3k, 1)
    assert [(w.repo, w.ref) for w in snap.items] == [("acme/tools/widgets", "!5")]
    assert pump(lambda: u3k.ext.status.text("reviews") == "1 to review", timeout=5)
    u3k.run_command("forge.toggle_pane")
    pane = u3k.review_pane
    assert pump(lambda: pane.built and pane.list_loaded, timeout=TIMEOUT)
    # !5 is not in the loaded page: the "Open" filter adds it at the top (after the current)
    assert pump(lambda: any(t.startswith("◆ !5 Please look") for t in pane.list_texts()), timeout=5)
    assert u3k.panes.pane("review").caption == "Merge Requests (1 to review)"
    # the next poll (a refresh: not due by the interval yet) is conditional: the list
    # answers 304, the unchanged merge requests' details are not asked again
    before = inbox.polls
    u3k.run_command("forge.refresh_review_requests")
    wait_inbox(u3k, before + 1)
    lists = fake.calls(f"GET {inbox_list}")
    assert len(lists) >= 2 and 'If-None-Match: W/"l1"' in lists[-1]["headers"]
    assert len(fake.calls("GET projects/43/merge_requests/6/approvals")) == 1
    assert len(fake.calls("GET projects/42/merge_requests/5/reviewers")) == 1
    assert [w.ref for w in inbox.snapshot.items] == ["!5"]


ASSIGNED = f"{GL}?*scope=assigned_to_me*"


def list_calls(fake: FakeForgeCli) -> list[dict[str, Any]]:
    """The pane's list requests (not the current branch's lookup ``?source_branch=…``)."""
    return fake.calls(f"GET {GL}?per_page=")


def test_pane_filters_waiting_assigned_cache_and_stale_answers(u3k, tmp_path: Path) -> None:
    r, fake = gitlab(tmp_path)
    inbox_list = (
        "merge_requests?scope=all&state=opened&reviewer_username=alice&per_page=100"
        "&order_by=updated_at&sort=desc"
    )
    fake.rest("GET", inbox_list, [gl_mr(5, title="Please look", reviewers=("alice",))])
    fake.rest("GET", "projects/42/merge_requests/5/reviewers", [gl_reviewer("alice")])
    fake.rest("GET", ASSIGNED, [gl_mr(11, title="Assigned one", author="dave")], etag='W/"as1"')
    loaded(u3k, r, glab=fake)
    inbox = u3k.app.forge.inbox
    inbox.start()
    inbox.poll(force=True)
    wait_inbox(u3k, 1)
    u3k.run_command("forge.toggle_pane")
    pane = u3k.review_pane
    assert pump(lambda: pane.built and pane.list_loaded and not pane.loading_list, timeout=TIMEOUT)
    u3k.run_command("forge.show_waiting_reviews")
    assert pump(lambda: pane.filter == "waiting", timeout=TIMEOUT)
    assert pump(lambda: [c.number for c in pane.rows] == [5], timeout=5)
    assert any(t.startswith("◆ !5 Please look") for t in pane.list_texts())
    # waiting → assigned: one list request, its own rows; the waiting one is not mixed in
    n = len(list_calls(fake))
    pane.set_filter("assigned")
    assert pane.rows == [] and pane.note_text() == "Loading…"  # never the waiting rows
    assert pump(lambda: [c.number for c in pane.rows] == [11], timeout=TIMEOUT)
    assert len(list_calls(fake)) == n + 1
    assert "scope=assigned_to_me" in list_calls(fake)[-1]["endpoint"]
    texts = list_texts(pane)
    assert texts[0].startswith("● !3 ") and texts[1].startswith("!11 Assigned one")
    assert not any("!5" in t for t in texts)
    assert pane.note_text() == ""
    assert not fake.calls(f"GET {GL}/11")  # drawing the list asks for no details
    # back to "Open" and to "Assigned to me" again: its last rows at once, "Updating…",
    # then a conditional request (304: the rows stay)
    pane.set_filter("open")
    assert pump(lambda: not pane.loading_list, timeout=TIMEOUT)
    pane.set_filter("assigned")
    assert [c.number for c in pane.rows] == [11] and pane.note_text() == "Updating…"
    assert pump(lambda: not pane.loading_list, timeout=TIMEOUT)
    assert [c.number for c in pane.rows] == [11] and pane.note_text() == ""
    last = list_calls(fake)[-1]
    assert "scope=assigned_to_me" in last["endpoint"]
    assert 'If-None-Match: W/"as1"' in last["headers"]
    # a slow answer of a filter left meanwhile is never shown
    fake.rest("GET", f"{GL}?*scope=created_by_me*", [gl_mr(21, title="Mine")], sleep=1.0)
    n = len(list_calls(fake))
    pane.set_filter("mine")
    pane.set_filter("assigned")
    assert pump(lambda: len(list_calls(fake)) >= n + 2 and not pane.loading_list, timeout=TIMEOUT)
    pump(lambda: False, timeout=1.5)  # the slow "mine" answer arrives meanwhile
    assert pane.filter == "assigned" and [c.number for c in pane.rows] == [11]
    # …but it is kept for that filter: "Mine" shows it at once
    pane.set_filter("mine")
    assert [c.number for c in pane.rows] == [21] and pane.note_text() == "Updating…"


def test_pane_failed_list_clears_rows_shows_why_and_retries(u3k, tmp_path: Path) -> None:
    r, fake = gitlab(tmp_path)
    fake.rest("GET", ASSIGNED, [gl_mr(11, title="Assigned one")])
    loaded(u3k, r, glab=fake)
    u3k.run_command("forge.toggle_pane")
    pane = u3k.review_pane
    assert pump(lambda: pane.built and pane.list_loaded and not pane.loading_list, timeout=TIMEOUT)
    pane.set_filter("assigned")
    assert pump(lambda: [c.number for c in pane.rows] == [11], timeout=TIMEOUT)
    pane.set_filter("open")
    assert pump(lambda: not pane.loading_list, timeout=TIMEOUT)
    # the request for "Assigned to me" fails now: no rows of the last answer (nor of
    # "Open"), the reason in the pane with Retry, not loaded
    fake.rest("GET", ASSIGNED, {"message": "500 Internal Server Error"}, status=500)
    pane.set_filter("assigned")
    assert pump(lambda: pane.list_error is not None, timeout=TIMEOUT)
    assert pane.rows == [] and not pane.list_loaded
    assert [t.split(" ")[1] for t in pane.list_texts()] == ["!3"]  # only the current branch's
    assert pane.note_text().startswith("Could not load “Assigned to me”:")
    assert "500" in pane.note_text() and pane.retry.IsShown()
    assert "500" in status(u3k)
    # the pane being shown again does not retry by itself
    n = len(list_calls(fake))
    pane.sync()
    assert len(list_calls(fake)) == n
    # Retry loads it again
    fake.rest("GET", ASSIGNED, [gl_mr(12, title="Back again")])
    pane.retry_list()
    assert pump(lambda: [c.number for c in pane.rows] == [12], timeout=TIMEOUT)
    assert pane.list_error is None and pane.note_text() == "" and not pane.retry.IsShown()
    # an empty answer says so
    fake.rest("GET", ASSIGNED, [])
    pane.reload()
    assert pump(lambda: not pane.loading_list and pane.rows == [], timeout=TIMEOUT)
    assert pane.note_text() == "No merge requests match “Assigned to me”."


def test_submit_review_acts_on_the_selected_change_request(u3k, tmp_path: Path, dlg: Dlg) -> None:
    """Approving #8 selected in the pane must not approve the current branch's #7."""
    r, fake = github(tmp_path)
    fs = loaded(u3k, r, gh=fake)
    assert fs.current.number == 7
    u3k.run_command("forge.toggle_pane")
    pane = u3k.review_pane
    assert pump(lambda: pane.built and pane.rows and pane.selected is not None, timeout=TIMEOUT)
    pane.select_number(8)
    assert pump(lambda: pane.selected is not None and pane.selected.number == 8, timeout=TIMEOUT)
    gh_pending(fake)  # no pending review on #8
    fake.rest("POST", f"{GH}/pulls/8/reviews", {"id": 1})
    dlg.submits.append(dialogs.SubmitInput("approve", ""))
    u3k.run_command("forge.submit_review")
    (call,) = wait_calls(fake, f"POST {GH}/pulls/8/reviews")
    assert call["body"]["event"] == "APPROVE"
    kw = [v for k, v in dlg.calls if k == "submit"][-1]
    assert kw["noun"].startswith("#8 ") and kw["pending"] == 0
    assert not fake.calls(f"POST {GH}/pulls/7/reviews")


def test_late_details_of_another_repository_are_dropped(u3k, tmp_path: Path) -> None:
    """A details reply that arrives after the pane moved to another repository is dropped,
    and a selection never targets a repository it does not belong to."""
    r, fake = github(tmp_path)
    fs = loaded(u3k, r, gh=fake)
    u3k.run_command("forge.toggle_pane")
    pane = u3k.review_pane
    assert pump(lambda: pane.built and pane.rows and pane.selected is not None, timeout=TIMEOUT)
    pane.select_number(8)
    assert pump(lambda: pane.selected is not None and pane.selected.number == 8, timeout=TIMEOUT)
    assert pane.selection_for(fs) is pane.selected
    pane.load_details(8)  # a reply in flight ...
    gen = pane._details_gen
    pane._fs_key = "another/repository"  # ... while the window moved to another repository
    assert pane.selection_for(fs) is None
    assert u3k.forge.target() is not None  # falls back to the current branch's, not #8
    assert u3k.forge.target()[1].number == fs.current.number
    assert gen == pane._details_gen


# ------------------------------------------------------------------------------- diff tab


def open_diff(frame: Any, number: int = 7, path: str = "src/app.py") -> Any:
    """Files changed → diff of ``path`` of the selected change request ``number``."""
    if not frame.panes.is_shown("review"):
        frame.run_command("forge.toggle_pane")
    pane = frame.review_pane
    # the list first: it selects the current branch's one when it arrives
    assert pump(lambda: pane.built and pane.rows and pane.selected is not None, timeout=TIMEOUT)
    if pane.selected.number != number:
        pane.select_number(number)
    assert pump(
        lambda: (
            pane.selected is not None
            and pane.selected.number == number
            and not pane.loading_details
            and pane.files is not None
        ),
        timeout=TIMEOUT,
    )
    fi = next(i for i, f in enumerate(pane.files or []) if f.path == path)
    pane.click_link(f"u3k:{pane.nonce}:file:{fi}:diff")
    assert pump(lambda: frame.forge.patch_tab(frame.active_view()) is not None, timeout=TIMEOUT)
    view = frame.active_view()
    assert pump(
        lambda: (
            _doc(frame, view) is not None
            and _doc(frame, view).key is not None
            and not _doc(frame, view).mapping
        ),
        timeout=TIMEOUT,
    )
    return view


def row(view: Any, text: str) -> int:
    return view.GetText().split("\n").index(text)


def caret(view: Any, first: str, last: str | None = None) -> None:
    """The caret on the row ``first``, or the rows ``first..last`` selected."""
    a = view.PositionFromLine(row(view, first))
    if last is None:
        view.SetEmptySelection(a)
    else:
        view.SetSelection(a, view.GetLineEndPosition(row(view, last)))


def diff_threads() -> list[dict[str, Any]]:
    """Threads with the diff excerpts GitHub stores (ending at the commented line)."""
    return [
        thread_node(
            "T-old",
            side="LEFT",
            line=15,
            comments=(
                review_comment_node(
                    2001,
                    body="Why remove 15?",
                    diff_hunk="@@ -12,4 +12,3 @@\n line 12\n line 13\n line 14\n-line 15",
                ),
            ),
        ),
        thread_node(
            "T-new",
            line=3,
            comments=(
                review_comment_node(
                    2002,
                    author="carol",
                    body="Better:\n```suggestion\nline 3!\n```\n",
                    diff_hunk="@@ -1,3 +1,3 @@\n line 1\n line 2\n-line 3\n+line three",
                ),
            ),
        ),
        thread_node(
            "T-gone",
            line=None,
            original_line=15,
            outdated=True,
            comments=(
                review_comment_node(
                    2003, body="Old remark", diff_hunk="@@ -1 +1 @@\n+something else"
                ),
            ),
        ),
    ]


def test_diff_tab_comments_on_both_sides(u3k, tmp_path: Path, dlg: Dlg) -> None:
    r, fake = github(tmp_path)
    gh_threads(fake, *diff_threads())
    loaded(u3k, r, gh=fake)
    view = open_diff(u3k)
    assert "💬 3" in u3k.review_pane.html  # the per-file count of the pane is unchanged
    # threads on their rows, both sides; the outdated one whose line is gone: not here
    assert decor.thread_lines(view) == sorted([row(view, "+line three"), row(view, "-line 15")])
    assert "Why remove 15?" in annotation(view, row(view, "-line 15"))
    assert "carol" in annotation(view, row(view, "+line three"))
    assert all("Old remark" not in view.AnnotationGetText(i) for i in decor.thread_lines(view))
    fake.rest("POST", f"{GH}/pulls/7/comments", rest_comment(4001, path="src/app.py"))
    base = {"commit_id": r.head, "path": "src/app.py"}

    def comment(body: str) -> dict[str, Any]:
        n = len(fake.calls(f"POST {GH}/pulls/7/comments"))
        dlg.comments.append(dialogs.CommentInput(body, "single"))
        u3k.run_command("forge.add_comment")
        return wait_calls(fake, f"POST {GH}/pulls/7/comments", n + 1)[-1]["body"]

    # a removed line: the old side (impossible in the file tab)
    caret(view, "-line 3")
    assert comment("Old") == {**base, "body": "Old", "line": 3, "side": "LEFT"}
    _, kw = dlg.calls[-1][1]
    assert "src/app.py — old line 3 (removed)" in kw["context"]
    assert kw["allow_review"] and not kw["suggestions"]
    # an added line and a context line: the new side
    caret(view, "+new a")
    assert comment("New") == {**base, "body": "New", "line": 11, "side": "RIGHT"}
    assert dlg.calls[-1][1][1]["suggestions"]
    caret(view, " line 9")
    assert comment("Ctx") == {**base, "body": "Ctx", "line": 9, "side": "RIGHT"}
    # a range from the removed line to the added one
    caret(view, "-line 3", "+line three")
    assert comment("Span") == {
        **base,
        "body": "Span",
        "line": 3,
        "side": "RIGHT",
        "start_line": 3,
        "start_side": "LEFT",
    }
    # the margin: a click on a row without a thread comments on that row
    n = len(fake.calls(f"POST {GH}/pulls/7/comments"))
    dlg.comments.append(dialogs.CommentInput("Gutter", "single"))
    u3k.forge.margin_comment(view, row(view, " line 12"))
    got = wait_calls(fake, f"POST {GH}/pulls/7/comments", n + 1)[-1]["body"]
    assert got == {**base, "body": "Gutter", "line": 14, "side": "RIGHT"}  # old 12 = new 14
    # refused without a request: a suggestion on the old side, rows of two hunks, a header
    n = len(fake.calls(f"POST {GH}/pulls/7/comments"))
    caret(view, "-line 15")
    dlg.comments.append(dialogs.CommentInput("```suggestion\nx\n```", "single"))
    u3k.run_command("forge.add_comment")
    assert pump(lambda: "Not posted: a suggested change" in status(u3k), timeout=TIMEOUT)
    asked = len(dlg.calls)
    caret(view, "-line 3", " line 9")
    u3k.run_command("forge.add_comment")
    assert "one hunk" in status(u3k)
    view.SetEmptySelection(0)
    u3k.run_command("forge.add_comment")
    assert "cannot be commented on" in status(u3k)
    assert len(dlg.calls) == asked and len(fake.calls(f"POST {GH}/pulls/7/comments")) == n
    # the right-click menu: the review group on any row, thread actions on a thread row
    from untitled3000.ui import editor_menu

    caret(view, "+line three")
    ids = [e.command for e in editor_menu.entries(u3k, view) if e and e.children is None]
    assert ids[-5:] == [
        "forge.add_comment",
        "forge.reply",
        "forge.resolve",
        "forge.apply_suggestion",  # checked out, new side
        "forge.thread_actions",
    ]
    caret(view, "-line 15")
    ids = [e.command for e in editor_menu.entries(u3k, view) if e and e.children is None]
    assert "forge.apply_suggestion" not in ids and "forge.reply" in ids
    view.SetSavePoint()


def test_diff_tab_reply_resolve_and_suggestion(u3k, tmp_path: Path, dlg: Dlg) -> None:
    r, fake = github(tmp_path)
    gh_threads(fake, *diff_threads())
    fs = loaded(u3k, r, gh=fake)
    view = open_diff(u3k)
    caret(view, "-line 15")
    fake.rest("POST", f"{GH}/pulls/7/comments/2001/replies", rest_comment(3001, body="Done"))
    dlg.comments.append(dialogs.CommentInput("Done", "single"))
    u3k.run_command("forge.reply")
    (call,) = wait_calls(fake, f"POST {GH}/pulls/7/comments/2001/replies")
    assert call["body"] == {"body": "Done"}
    fake.graphql("ForgeResolveThread", {"resolveReviewThread": {"thread": {"id": "T-old"}}})
    u3k.run_command("forge.resolve")
    (call,) = wait_calls(fake, "graphql ForgeResolveThread")
    assert call["vars"] == {"id": "T-old"}
    # thread actions; Apply Suggestion opens the file and applies it there
    (item,) = u3k.forge.threads_at(view, row(view, "+line three"))
    labels = [label for label, _ in u3k.forge.thread_actions(item, view)]
    assert labels[:3] == ["Reply…", "Resolve", "Apply Suggestion from carol"]
    caret(view, "+line three")
    u3k.run_command("forge.apply_suggestion")
    path = r.root / "src" / "app.py"
    assert pump(
        lambda: (
            u3k.find_view(path) is not None
            and u3k.find_view(path).GetText().splitlines()[2] == "line 3!"
        ),
        timeout=TIMEOUT,
    )
    u3k.find_view(path).SetSavePoint()
    # the threads follow the state: a new one after a refresh
    gh_threads(
        fake,
        *diff_threads(),
        thread_node(
            "T-more",
            line=12,
            comments=(
                review_comment_node(
                    2004, body="And this?", diff_hunk="@@ -8,3 +8,5 @@\n line 10\n+new a\n+new b"
                ),
            ),
        ),
    )
    u3k.focus_view(view)
    version = fs.version
    u3k.forge.refresh()
    assert pump(lambda: fs.version > version, timeout=TIMEOUT)
    assert pump(lambda: row(view, "+new b") in decor.thread_lines(view), timeout=TIMEOUT)
    # next / previous thread within the diff
    view.SetEmptySelection(0)
    u3k.run_command("forge.next_thread")
    assert view.GetCurrentLine() == row(view, "+line three")
    view.SetSavePoint()


def test_diff_tab_head_moved_offers_a_refresh(u3k, tmp_path: Path, dlg: Dlg) -> None:
    r, fake = github(tmp_path)
    gh_threads(fake, *diff_threads())
    loaded(u3k, r, gh=fake)
    view = open_diff(u3k)
    moved = pr_node(7, head_sha="c" * 40, base_sha=r.base)
    fake.graphql("ForgePullRequest", {"repository": {"pullRequest": moved}}, vars={"number": 7})
    caret(view, "-line 3")
    u3k.run_command("forge.add_comment")  # asked to refresh: no
    assert pump(lambda: "Not posted: the diff is out of date" in status(u3k), timeout=TIMEOUT)
    assert dlg.kinds() == ["confirm"] and "new commits" in dlg.calls[0][1]
    dlg.confirms.append(True)
    u3k.run_command("forge.add_comment")  # yes: the diff is read again, nothing posted
    tab = u3k.forge.patch_tab(view)
    assert pump(lambda: tab.cr.head_sha == "c" * 40, timeout=TIMEOUT)
    assert "comment" not in dlg.kinds() and not fake.calls(f"POST {GH}/pulls/7/comments")
    # now it posts, at the new head
    fake.rest("POST", f"{GH}/pulls/7/comments", rest_comment(4001, path="src/app.py"))
    dlg.comments.append(dialogs.CommentInput("Now", "single"))
    caret(view, "-line 3")
    u3k.run_command("forge.add_comment")
    (call,) = wait_calls(fake, f"POST {GH}/pulls/7/comments")
    assert call["body"]["commit_id"] == "c" * 40 and call["body"]["side"] == "LEFT"
    view.SetSavePoint()


def test_diff_tab_of_a_pull_request_not_checked_out(u3k, tmp_path: Path, dlg: Dlg) -> None:
    r, fake = github(tmp_path)
    other_sha = "d" * 40
    node8 = pr_node(8, title="Another one", author="dave", head="feature/other", head_sha=other_sha)
    fake.graphql("ForgePullRequest", {"repository": {"pullRequest": node8}}, vars={"number": 8})
    fake.rest(
        "GET", f"{GH}/pulls/8/files?per_page=100", None, pages=[[rest_file("src/app.py", r.patch)]]
    )
    t8 = thread_node(
        "T8",
        side="LEFT",
        line=3,
        comments=(review_comment_node(2101, body="On #8", diff_hunk="@@ -1,3 +1,3 @@\n-line 3"),),
    )
    fake.graphql(
        "ForgeReviewThreads",
        {
            "repository": {
                "pullRequest": {
                    "reviewThreads": {
                        "pageInfo": {"hasNextPage": False, "endCursor": None},
                        "nodes": [t8],
                    }
                }
            }
        },
        vars={"number": 8},
    )
    loaded(u3k, r, gh=fake)
    view = open_diff(u3k, 8)
    assert decor.thread_lines(view) == [row(view, "-line 3")]
    assert "On #8" in annotation(view, row(view, "-line 3"))
    fake.rest("POST", f"{GH}/pulls/8/comments", rest_comment(4101, path="src/app.py"))
    posted = thread_node(
        "T8b",
        side="LEFT",
        line=15,
        comments=(review_comment_node(4101, body="Removed?", diff_hunk="@@ -15 +15 @@\n-line 15"),),
    )
    page = {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": [t8, posted]}
    fake.graphql(  # what #8's threads are after the comment
        "ForgeReviewThreads",
        {"repository": {"pullRequest": {"reviewThreads": page}}},
        vars={"number": 8},
    )
    dlg.comments.append(dialogs.CommentInput("Removed?", "single"))
    caret(view, "-line 15")
    u3k.run_command("forge.add_comment")
    (call,) = wait_calls(fake, f"POST {GH}/pulls/8/comments")
    assert call["body"] == {
        "body": "Removed?",
        "commit_id": other_sha,
        "path": "src/app.py",
        "line": 15,
        "side": "LEFT",
    }
    _, kw = dlg.calls[-1][1]
    assert not kw["allow_review"] and "not checked out" in kw["context"]
    # the tab's threads are read again after the comment (not the checked-out one's)
    assert pump(lambda: row(view, "-line 15") in decor.thread_lines(view), timeout=TIMEOUT)
    # a reply on its thread goes to #8
    caret(view, "-line 3")
    fake.rest("POST", f"{GH}/pulls/8/comments/2101/replies", rest_comment(3101, body="ok"))
    dlg.comments.append(dialogs.CommentInput("ok", "single"))
    u3k.run_command("forge.reply")
    wait_calls(fake, f"POST {GH}/pulls/8/comments/2101/replies")
    view.SetSavePoint()


def test_gitlab_diff_tab_old_new_and_range(u3k, tmp_path: Path, dlg: Dlg) -> None:
    r, fake = gitlab(tmp_path)
    old = gl_position(new_line=None, old_line=15, head_sha=r.head, base_sha=r.base)
    new = gl_position(new_line=3, head_sha=r.head, base_sha=r.base, start_sha=r.base)
    fake.rest(
        "GET",
        f"{GL}/3/discussions?per_page=100",
        None,
        pages=[
            [
                gl_discussion("D1", notes=(gl_note(1, position=new, body="Rename?"),)),
                gl_discussion("D2", notes=(gl_note(2, position=old, body="Keep 15"),)),
            ]
        ],
    )
    loaded(u3k, r, glab=fake)
    view = open_diff(u3k, 3)
    assert decor.thread_lines(view) == sorted([row(view, "+line three"), row(view, "-line 15")])
    assert "Keep 15" in annotation(view, row(view, "-line 15"))
    fake.rest("POST", f"{GL}/3/discussions", gl_discussion("DN", notes=(gl_note(70),)))
    refs = {
        "position_type": "text",
        "base_sha": r.base,
        "start_sha": r.base,
        "head_sha": r.head,
        "old_path": "src/app.py",
        "new_path": "src/app.py",
    }
    for text, want in (
        ("-line 3", {"old_line": 3}),
        ("+new b", {"new_line": 12}),
        (" line 9", {"old_line": 9, "new_line": 9}),
    ):
        n = len(fake.calls(f"POST {GL}/3/discussions"))
        caret(view, text)
        dlg.comments.append(dialogs.CommentInput("n", "single"))
        u3k.run_command("forge.add_comment")
        got = wait_calls(fake, f"POST {GL}/3/discussions", n + 1)[-1]["body"]["position"]
        assert got == {**refs, **want}, text
    # a range into the pending review (draft notes): line_range with the sides' types
    fake.rest("POST", f"{GL}/3/draft_notes", gl_draft_note(805))
    caret(view, "-line 15", " line 16")
    dlg.comments.append(dialogs.CommentInput("range", "review"))
    u3k.run_command("forge.add_comment")
    body = wait_calls(fake, f"POST {GL}/3/draft_notes")[-1]["body"]
    lr = body["position"]["line_range"]
    assert (lr["start"]["type"], lr["start"]["old_line"]) == ("old", 15)
    assert (lr["end"]["type"], lr["end"]["old_line"], lr["end"]["new_line"]) == (None, 16, 17)
    _, kw = next(v for k, v in reversed(dlg.calls) if k == "comment")
    assert kw["pending"] == 1  # the existing draft note
    # resolve the old-side thread
    caret(view, "-line 15")
    fake.rest("PUT", f"{GL}/3/discussions/D2", {})
    u3k.run_command("forge.resolve")
    (call,) = wait_calls(fake, f"PUT {GL}/3/discussions/D2")
    assert call["body"] == {"resolved": True}
    view.SetSavePoint()


def test_pane_spinner_and_loading_row(u3k, tmp_path: Path) -> None:
    from untitled3000.ui.forge import model as fmodel

    r, fake = github(tmp_path)
    loaded(u3k, r, gh=fake)
    u3k.run_command("forge.toggle_pane")
    pane = u3k.review_pane
    assert pump(lambda: pane.built and pane.rows, timeout=TIMEOUT)
    assert pump(lambda: not pane.loads.busy, timeout=TIMEOUT)  # idle: no spinner, no timer
    assert pane._timer is not None and not pane._timer.IsRunning()
    # a filter not loaded before: the table says "Loading..." in a placeholder row
    pane.set_filter("closed")
    assert pane.loads.list_filter == "closed"
    assert any(t.endswith("Loading…") for t in pane.list_texts())
    assert pump(lambda: not pane.loads.busy, timeout=TIMEOUT)
    assert not any(t.endswith("Loading…") for t in pane.list_texts())
    # activating a row: its first column spins, the symbol comes back when loaded
    pane.set_filter("open")
    assert pump(lambda: pane.rows, timeout=TIMEOUT)
    pane.load_details(8)
    assert pane.loads.details_number == 8
    row = next(i for i, (n, _, _) in enumerate(pane._row_info) if n == 8)
    assert pane.list.GetItemText(row, 0).startswith(tuple(fmodel.SPINNER_FRAMES))
    assert pump(lambda: not pane.loads.busy, timeout=TIMEOUT)
    assert not pane.list.GetItemText(row, 0).startswith(tuple(fmodel.SPINNER_FRAMES))
    assert not pane._timer.IsRunning()
