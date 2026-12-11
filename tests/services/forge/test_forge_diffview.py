"""The provider methods the diff view adds: viewed files (GitHub GraphQL, GitLab local with
"changed"), committing a suggestion through the host's API (GitHub contents API incl. the
fork refusal, GitLab ``suggestions/:id/apply``), the merge base, ``checked_out`` and
fetching a change request's commits from a local bare remote."""

from __future__ import annotations

import base64
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from forge_helpers import HEAD_TEXT, Scenario, init_repo, run, sh

from untitled3000.services.forge import (
    ChangeRequest,
    Comment,
    ForgeException,
    ForgeRepo,
    ForgeService,
    ReviewThread,
    parse_suggestions,
)
from untitled3000.services.forge.fake import (
    FakeForgeCli,
    gl_diff,
    gl_discussion,
    gl_mr,
    gl_note,
    gl_position,
    gl_suggestion,
    gl_user,
    pr_node,
    rest_contents,
    viewed_files,
)
from untitled3000.services.forge.gitlab import parse_discussion
from untitled3000.services.forge.provider import patch_hash
from untitled3000.services.forge.suggestions import apply_to_text

PATH = "src/app.py"
MR = "projects/acme%2Ftools%2Fwidgets/merge_requests"


class DictStore:
    def __init__(self) -> None:
        self.data: dict[str, Any] = {}

    def get(self, key: str, default: Any = None) -> Any:
        return self.data.get(key, default)

    def set(self, key: str, value: Any) -> None:
        self.data[key] = value


def _cr(s: Scenario, provider: str = "github", **kw: Any) -> ChangeRequest:
    base: dict[str, Any] = {
        "provider": provider,
        "number": 1,
        "title": "t",
        "state": "open",
        "url": "",
        "head_sha": s.head,
        "base_sha": s.base,
        "start_sha": s.base,
        "source_branch": "feature/frob",
        "target_branch": "main",
        "node_id": "PR_kwDOFake0001",
    }
    base.update(kw)
    return ChangeRequest(**base)


def _suggesting(body: str = "Better:\n```suggestion\nline THREE\n```") -> Comment:
    return Comment("c1", "bob", body, database_id=11, suggestions=parse_suggestions(body))


# ------------------------------------------------------------------------------ pure parts


def test_apply_to_text_keeps_line_endings() -> None:
    from untitled3000.services.forge.models import LineEdit

    assert apply_to_text("a\r\nb\r\nc\r\n", LineEdit("x", 2, 2, ("B", "B2"))) == (
        "a\r\nB\r\nB2\r\nc\r\n"
    )
    assert apply_to_text("a\nb\nc", LineEdit("x", 3, 3, ("C",))) == "a\nb\nC"  # no final EOL
    assert apply_to_text("a\nb\nc", LineEdit("x", 2, 3, ())) == "a"
    assert apply_to_text("a\nb\nc\n", LineEdit("x", 1, 1, ())) == "b\nc\n"
    with pytest.raises(ValueError, match="not in the file"):
        apply_to_text("a\n", LineEdit("x", 2, 2, ("x",)))


def test_gitlab_note_suggestion_ids() -> None:
    body = "x\n```suggestion:-0+1\nA\nB\n```"
    d = gl_discussion(
        notes=(gl_note(body=body, position=gl_position(), suggestions=(gl_suggestion(77),)),)
    )
    t = parse_discussion(d)
    assert t is not None
    s = t.comments[0].suggestions[0]
    assert (s.host_id, s.applied, s.lines_below, s.text) == (77, False, 1, "A\nB")
    # a count mismatch keeps the parsed blocks without ids
    d2 = gl_discussion(notes=(gl_note(body=body, position=gl_position(), suggestions=()),))
    t2 = parse_discussion(d2)
    assert t2 is not None and t2.comments[0].suggestions[0].host_id is None


# ------------------------------------------------------------------------------ viewed


def test_github_viewed_files_and_marking(gh_fake: FakeForgeCli, gh_repo: ForgeRepo) -> None:
    cr = replace(_cr_plain(), node_id="PR_kwDOFake0001")
    gh_fake.graphql(
        "ForgeViewedFiles",
        viewed_files({"a.py": "VIEWED", "b.py": "UNVIEWED"}, cursor="C1"),
        vars={"after": None},
    )
    gh_fake.graphql("ForgeViewedFiles", viewed_files({"c.py": "DISMISSED"}), vars={"after": "C1"})
    assert run(gh_repo.viewed_files(cr)) == {
        "a.py": "viewed",
        "b.py": "unviewed",
        "c.py": "changed",
    }
    gh_fake.graphql("ForgeMarkFileViewed", {"markFileAsViewed": {"pullRequest": {"id": "x"}}})
    gh_fake.graphql("ForgeUnmarkFileViewed", {"unmarkFileAsViewed": {"pullRequest": {"id": "x"}}})
    run(gh_repo.set_viewed(cr, "b.py", True))
    run(gh_repo.set_viewed(cr, "a.py", False))
    mark = gh_fake.calls("graphql ForgeMarkFileViewed")[0]
    assert mark["vars"] == {"pr": "PR_kwDOFake0001", "path": "b.py"}
    assert gh_fake.calls("graphql ForgeUnmarkFileViewed")[0]["vars"]["path"] == "a.py"


def _cr_plain() -> ChangeRequest:
    return ChangeRequest("github", 1, "t", "open", "", head_sha="a" * 40, base_sha="b" * 40)


def test_gitlab_viewed_is_local_and_reads_changed(
    gl_fake: FakeForgeCli, gl_repo: ForgeRepo
) -> None:
    cr = ChangeRequest("gitlab", 1, "t", "open", "", head_sha="a" * 40, base_sha="b" * 40)
    gl_fake.rest(
        "GET", f"{MR}/1/diffs?per_page=100", None, pages=[[gl_diff(PATH), gl_diff("b.py")]]
    )
    store = DictStore()
    assert run(gl_repo.viewed_files(cr)) == {}  # no store: nothing viewed
    gl_repo.viewed_store = store
    run(gl_repo.set_viewed(cr, PATH, True))
    assert run(gl_repo.viewed_files(cr)) == {PATH: "viewed"}
    key = "viewed:gitlab:gitlab.com:acme/tools/widgets:1"
    assert set(store.data[key]) == {PATH}
    # a new head with another patch for the file: "changed"
    cr2 = replace(cr, head_sha="c" * 40)
    gl_fake.rest(
        "GET",
        f"{MR}/1/diffs?per_page=100",
        None,
        pages=[[gl_diff(PATH, "@@ -1 +1 @@\n-x\n+y\n"), gl_diff("b.py")]],
    )
    assert run(gl_repo.viewed_files(cr2)) == {PATH: "changed"}
    run(gl_repo.set_viewed(cr2, PATH, False))
    assert run(gl_repo.viewed_files(cr2)) == {}
    assert not gl_fake.calls("graphql")  # nothing went to the host
    with pytest.raises(ForgeException, match="not changed"):
        run(gl_repo.set_viewed(cr2, "nope.py", True))


def test_patch_hash_follows_the_patch() -> None:
    from untitled3000.services.forge import ChangedFile

    a = ChangedFile(PATH, "modified", patch="@@ -1 +1 @@\n-a\n+b")
    assert patch_hash(a) == patch_hash(replace(a))
    assert patch_hash(a) != patch_hash(replace(a, patch="@@ -1 +1 @@\n-a\n+c"))


# ------------------------------------------------------------------------------ suggestions


def test_github_commit_suggestion_through_the_contents_api(
    gh_fake: FakeForgeCli, gh_repo: ForgeRepo, gh_scenario: Scenario
) -> None:
    cr = _cr(gh_scenario, source_repository="acme/widgets")
    c = _suggesting()
    t = ReviewThread("T", PATH, line=3, comments=(c,))  # head line 3 = "line three"
    ep = f"repos/acme/widgets/contents/src/app.py?ref={gh_scenario.head}"
    gh_fake.rest("GET", ep, rest_contents(PATH, HEAD_TEXT, blob="f" * 40))
    gh_fake.rest("PUT", "repos/acme/widgets/contents/src/app.py", {"commit": {"sha": "9" * 40}})
    sha = run(gh_repo.commit_suggestion(cr, t, c, 0, "Apply suggestion from bob"))
    assert sha == "9" * 40
    put = gh_fake.calls("PUT repos/acme/widgets/contents/src/app.py")[0]["body"]
    assert put["sha"] == "f" * 40 and put["branch"] == "feature/frob"
    assert put["message"] == "Apply suggestion from bob"
    text = base64.b64decode(put["content"]).decode()
    assert text == HEAD_TEXT.replace("line three\n", "line THREE\n")


def test_github_commit_suggestion_refusals(
    gh_fake: FakeForgeCli, gh_repo: ForgeRepo, gh_scenario: Scenario
) -> None:
    c = _suggesting()
    t = ReviewThread("T", PATH, line=3, comments=(c,))
    fork = _cr(gh_scenario, cross_repository=True, source_repository="mallory/widgets")
    gh_fake.graphql("ForgeViewer", {"viewer": {"login": "alice"}})
    with pytest.raises(ForgeException, match="does not allow edits by maintainers"):
        run(gh_repo.commit_suggestion(fork, t, c, 0, "m"))
    assert not gh_fake.calls("GET repos/mallory")
    # with maintainer edits the fork's branch is written
    ok = replace(fork, maintainer_can_modify=True)
    ep = f"repos/mallory/widgets/contents/src/app.py?ref={gh_scenario.head}"
    gh_fake.rest("GET", ep, rest_contents(PATH, HEAD_TEXT))
    gh_fake.rest("PUT", "repos/mallory/widgets/contents/src/app.py", {"commit": {"sha": "8" * 40}})
    assert run(gh_repo.commit_suggestion(ok, t, c, 0, "m")) == "8" * 40
    # outdated / old side / no such suggestion
    with pytest.raises(ForgeException, match="changed since"):
        run(gh_repo.commit_suggestion(ok, replace(t, outdated=True, line=None), c, 0, "m"))
    with pytest.raises(ForgeException, match="new version"):
        run(gh_repo.commit_suggestion(ok, replace(t, side="old"), c, 0, "m"))
    with pytest.raises(ForgeException, match="no such suggestion"):
        run(gh_repo.commit_suggestion(ok, t, c, 3, "m"))
    with pytest.raises(ForgeException, match="merged"):
        run(gh_repo.commit_suggestion(replace(ok, state="merged"), t, c, 0, "m"))


def test_gitlab_commit_suggestion_uses_the_native_api(
    gl_fake: FakeForgeCli, gl_repo: ForgeRepo
) -> None:
    body = "```suggestion\nchanged\n```"
    c = Comment("301", "bob", body, database_id=301, suggestions=parse_suggestions(body))
    c = replace(c, suggestions=(replace(c.suggestions[0], host_id=901),))
    t = ReviewThread("D", PATH, line=2, comments=(c,))
    cr = ChangeRequest("gitlab", 1, "t", "open", "", head_sha="a" * 40)
    gl_fake.rest("PUT", "suggestions/901/apply", gl_suggestion(901, applied=True))
    gl_fake.rest("GET", f"{MR}/1", gl_mr(1, head_sha="e" * 40))
    gl_fake.rest("GET", f"{MR}/1/approvals", {"approved_by": [{"user": gl_user("x")}]})
    assert run(gl_repo.commit_suggestion(cr, t, c, 0, "Apply it")) == "e" * 40
    assert gl_fake.calls("PUT suggestions/901/apply")[0]["body"] == {"commit_message": "Apply it"}
    applied = replace(c, suggestions=(replace(c.suggestions[0], applied=True),))
    with pytest.raises(ForgeException, match="applied already"):
        run(gl_repo.commit_suggestion(cr, t, applied, 0, "m"))
    no_id = replace(c, suggestions=(replace(c.suggestions[0], host_id=None),))
    with pytest.raises(ForgeException, match="did not list"):
        run(gl_repo.commit_suggestion(cr, t, no_id, 0, "m"))


# ------------------------------------------------------------------------------ commits


def test_a_commit_found_once_is_not_looked_for_again(
    gh_repo: ForgeRepo, gh_scenario: Scenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    real, calls = gh_repo.git.git, list[str]()

    async def git(*args: str, **kw: Any) -> Any:
        calls.append(args[-1])
        return await real(*args, **kw)

    monkeypatch.setattr(gh_repo.git, "git", git)
    head, gone = gh_scenario.head, "0" * 40
    for _ in range(2):
        assert run(gh_repo.has_commit(head)) and not run(gh_repo.has_commit(gone))
    # a missing one may have been fetched meanwhile
    assert calls == [f"{head}^{{commit}}", f"{gone}^{{commit}}", f"{gone}^{{commit}}"]


def test_commented_lines_read_each_version_once(
    gl_repo: ForgeRepo, gl_scenario: Scenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = gl_scenario
    cr = _cr(s, "gitlab")

    def thread(tid: str, line: int, head: str) -> ReviewThread:
        pos = gl_position(PATH, new_line=line, head_sha=head, base_sha=s.base, start_sha=s.base)
        t = parse_discussion(
            gl_discussion(tid, notes=(gl_note(int(tid[1:]), position=pos),)), head_sha=s.head
        )
        assert t is not None
        return t

    asked: list[tuple[str, str]] = []
    real = gl_repo._text_at  # pyright: ignore[reportPrivateUsage]

    async def text_at(commit: str | None, path: str) -> str | None:
        asked.append((commit or "", path))
        return await real(commit, path)

    monkeypatch.setattr(gl_repo, "_text_at", text_at)
    gone = "c" * 40
    threads = [
        thread("D1", 1, s.base),
        thread("D2", 2, s.base),
        thread("D3", 9999, s.base),
        thread("D4", 1, gone),
        thread("D5", 2, gone),
    ]
    texts = run(gl_repo.commented_lines(cr, threads))
    assert texts == {"D1": "line 1", "D2": "line 2", "D3": None, "D4": None, "D5": None}
    assert sorted(asked) == sorted([(s.base, PATH), (gone, PATH)])


def test_merge_base_checked_out_and_has_commit(gh_repo: ForgeRepo, gh_scenario: Scenario) -> None:
    s = gh_scenario
    cr = _cr(s)
    assert run(gh_repo.has_commit(s.head)) and not run(gh_repo.has_commit("0" * 40))
    assert run(gh_repo.merge_base(cr)) == s.base
    assert run(gh_repo.checked_out(cr))  # feature/frob at the head
    sh(s.root, "switch", "-q", "main")
    assert not run(gh_repo.checked_out(cr))
    assert run(gh_repo.merge_base(replace(cr, head_sha="0" * 40))) is None
    # the base tip is not here: the remote-tracking target branch stands in for it
    moved = replace(cr, base_sha="0" * 40)
    assert run(gh_repo.merge_base(moved)) is None  # no origin/main yet
    sh(s.root, "update-ref", "refs/remotes/origin/main", s.base)
    assert run(gh_repo.merge_base(moved)) == s.base


def test_fetch_change_request_brings_the_commits(
    tmp_path: Path, service: ForgeService, gh_scenario: Scenario
) -> None:
    s = gh_scenario
    bare = init_repo(tmp_path / "remote.git", bare=True)
    sh(s.root, "push", "-q", str(bare), "feature/frob:refs/pull/1/head", "main:refs/heads/main")
    other = init_repo(tmp_path / "other")
    sh(other, "remote", "add", "origin", "https://github.com/acme/widgets.git")
    from untitled3000.services.git import GitRepo, GitRunner

    git = GitRepo(GitRunner(), other, other / ".git", other / ".git")
    repo = run(service.open(git))
    cr = _cr(s)
    assert run(repo.merge_base(cr)) is None
    sh(other, "remote", "set-url", "origin", str(bare))
    run(repo.fetch_change_request(cr))
    assert run(repo.merge_base(cr)) == s.base
    assert sh(other, "branch", "--list").strip() == ""  # no branch made


def test_github_pr_maintainer_flag_parsed(gh_fake: FakeForgeCli, gh_repo: ForgeRepo) -> None:
    gh_fake.graphql(
        "ForgePullRequest",
        {"repository": {"pullRequest": pr_node(4, cross=True, maintainer_can_modify=True)}},
    )
    cr = run(gh_repo.get(4))
    assert cr.cross_repository and cr.maintainer_can_modify
