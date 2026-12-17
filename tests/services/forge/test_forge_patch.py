"""Review comments from a diff tab (services/forge/patch.py): positions built from diff rows
and the requests they make on GitHub / GitLab (fake gh / glab), threads placed on rows."""

from __future__ import annotations

import hashlib
from dataclasses import replace

from forge_helpers import Scenario, run
from tests.fake_forge import (
    FakeForgeCli,
    gl_diff,
    gl_discussion,
    gl_draft_note,
    gl_note,
    rest_comment,
)

from untitled3000.core.patch_lines import PatchMap, parse_patch_text
from untitled3000.services.forge import (
    ChangedFile,
    ChangeRequest,
    DiffPosition,
    ForgeRepo,
    PendingReview,
    ReviewThread,
    place_threads,
    position_from_patch,
)
from untitled3000.services.forge.patch import (
    commented_text,
    file_index,
    patch_text,
    suggestion_allowed,
)

PATH = "src/app.py"
GH = "repos/acme/widgets/pulls/1"
GL = "projects/acme%2Ftools%2Fwidgets/merge_requests/1"


def _cr(s: Scenario, provider: str = "github") -> ChangeRequest:
    return ChangeRequest(
        provider=provider,  # type: ignore[arg-type]
        number=1,
        title="t",
        state="open",
        url="",
        head_sha=s.head,
        base_sha=s.base,
        start_sha=s.base,
    )


def _tab(s: Scenario) -> tuple[list[ChangedFile], PatchMap, str]:
    files = [
        ChangedFile("docs/new.md", "added", patch="@@ -0,0 +1,2 @@\n+# New\n+text"),
        ChangedFile(PATH, "modified", patch=s.patch),
    ]
    text = patch_text(files)
    return files, parse_patch_text(text), text


def _row(text: str, content: str) -> int:
    return text.split("\n").index(content)


def _pos(s: Scenario, a: str, b: str | None = None, provider: str = "github") -> DiffPosition:
    files, pmap, text = _tab(s)
    rng = pmap.selection(_row(text, a), _row(text, b if b is not None else a))
    return position_from_patch(_cr(s, provider), files[rng.end.file], rng)


def test_patch_text_lines_up_with_the_files(gh_scenario: Scenario) -> None:
    files, pmap, text = _tab(gh_scenario)
    assert [f.path for f in pmap.files] == [f.path for f in files]
    assert text.startswith("diff --git a/docs/new.md b/docs/new.md\n--- /dev/null\n")
    assert file_index(files, PATH) == 1 and file_index(files, "nope") is None


def test_positions_from_rows(gh_scenario: Scenario) -> None:
    s = gh_scenario
    added = _pos(s, "+line three")
    assert (added.path, added.side, added.line, added.kind, added.old_line) == (
        PATH,
        "new",
        3,
        "+",
        None,
    )
    removed = _pos(s, "-line 15")
    assert (removed.side, removed.line, removed.old_line, removed.new_line) == ("old", 15, 15, None)
    ctx = _pos(s, " line 9")
    assert (ctx.side, ctx.line, ctx.old_line, ctx.new_line, ctx.kind) == ("new", 9, 9, 9, " ")
    rng = _pos(s, "-line 3", "+line three")
    assert (rng.start_side, rng.start_line, rng.side, rng.line) == ("old", 3, "new", 3)
    assert rng.is_range and (rng.head_sha, rng.base_sha) == (s.head, s.base)


def test_github_requests_old_new_and_range(
    gh_fake: FakeForgeCli, gh_repo: ForgeRepo, gh_scenario: Scenario
) -> None:
    s = gh_scenario
    cr = _cr(s)
    gh_fake.rest("POST", f"{GH}/comments", rest_comment(4001, path=PATH))
    for a, b in (("+line three", None), ("-line 15", None), ("-line 3", "+line three")):
        run(gh_repo.add_comment(cr, _pos(s, a, b), "c"))
    new, old, span = (c["body"] for c in gh_fake.calls(f"POST {GH}/comments"))
    common = {"body": "c", "commit_id": s.head, "path": PATH}
    assert new == {**common, "line": 3, "side": "RIGHT"}
    assert old == {**common, "line": 15, "side": "LEFT"}
    assert span == {
        **common,
        "line": 3,
        "side": "RIGHT",
        "start_line": 3,
        "start_side": "LEFT",
    }
    # into a pending review: the GraphQL thread input carries the sides as well
    gh_fake.graphql(
        "ForgeAddReviewThread",
        {"addPullRequestReviewThread": {"thread": {"id": "T", "comments": {"nodes": [{}]}}}},
    )
    run(gh_repo.add_comment(cr, _pos(s, "-line 15", " line 16"), "r", review=PendingReview("R")))
    inp = gh_fake.calls("graphql ForgeAddReviewThread")[0]["vars"]["input"]
    assert (inp["startLine"], inp["startSide"], inp["line"], inp["side"]) == (
        15,
        "LEFT",
        17,  # old line 16 = new line 17 (two lines added, one removed above)
        "RIGHT",
    )


def test_gitlab_requests_old_new_context_and_range(
    gl_fake: FakeForgeCli, gl_repo: ForgeRepo, gl_scenario: Scenario
) -> None:
    s = gl_scenario
    cr = _cr(s, "gitlab")
    gl_fake.rest("GET", f"{GL}/diffs?per_page=100", None, pages=[[gl_diff(PATH, s.patch)]])
    gl_fake.rest("POST", f"{GL}/discussions", gl_discussion("DN", notes=(gl_note(70),)))
    for a in ("+line three", "-line 15", " line 9"):
        run(gl_repo.add_comment(cr, _pos(s, a, provider="gitlab"), "n"))
    new, old, ctx = (c["body"]["position"] for c in gl_fake.calls(f"POST {GL}/discussions"))
    refs = {
        "position_type": "text",
        "base_sha": s.base,
        "start_sha": s.base,
        "head_sha": s.head,
        "old_path": PATH,
        "new_path": PATH,
    }
    assert new == {**refs, "new_line": 3}
    assert old == {**refs, "old_line": 15}
    assert ctx == {**refs, "old_line": 9, "new_line": 9}
    # a range from a removed line to an added one, as a draft note
    gl_fake.rest("POST", f"{GL}/draft_notes", gl_draft_note(900))
    pos = _pos(s, "-line 3", "+line three", provider="gitlab")
    run(gl_repo.add_comment(cr, pos, "range", review=PendingReview("drafts")))
    p = gl_fake.calls(f"POST {GL}/draft_notes")[0]["body"]["position"]
    sha = hashlib.sha1(PATH.encode()).hexdigest()
    assert p["new_line"] == 3 and "old_line" not in p
    assert p["line_range"] == {
        "start": {"line_code": f"{sha}_3_3", "type": "old", "old_line": 3},
        "end": {"line_code": f"{sha}_4_3", "type": "new", "new_line": 3},
    }


def test_suggestions_only_on_the_new_side(gh_scenario: Scenario) -> None:
    _, pmap, text = _tab(gh_scenario)

    def sel(a: str, b: str) -> bool:
        return suggestion_allowed(pmap.selection(_row(text, a), _row(text, b)))

    assert sel("+line three", "+line three") and sel(" line 9", "+new b")
    assert not sel("-line 15", "-line 15") and not sel("-line 3", "+line three")


# ----------------------------------------------------------------------------- threads


def _gh_thread(tid: str, side: str, line: int | None, hunk: str, **kw: object) -> ReviewThread:
    return ReviewThread(tid, PATH, side=side, line=line, diff_hunk=hunk, **kw)  # type: ignore[arg-type]


def test_github_threads_on_rows_by_their_text(gh_scenario: Scenario) -> None:
    files, pmap, text = _tab(gh_scenario)
    hunk = "@@ -12,6 +14,5 @@\n line 12\n line 13\n line 14\n-line 15"
    left = _gh_thread("L", "old", 15, hunk)
    right = _gh_thread("R", "new", 3, "@@ -1,3 +1,3 @@\n line 2\n-line 3\n+line three")
    # outdated: made on line 12 of an older head whose text was different
    stale = _gh_thread("S", "new", None, "@@ -1 +1 @@\n+old text", original_line=12, outdated=True)
    # outdated, but the commented line is still in this diff with the same text
    kept = replace(stale, id="K", original_line=11, diff_hunk="@@ -1 +1 @@\n+new a")
    elsewhere = replace(right, id="E", path="other.py")
    placed = {
        p.thread.id: p.row
        for p in place_threads(
            pmap, files, [left, right, stale, kept, elsewhere], head_sha=gh_scenario.head
        )
    }
    assert placed == {
        "L": _row(text, "-line 15"),
        "R": _row(text, "+line three"),
        "S": None,
        "K": _row(text, "+new a"),
        "E": None,
    }
    assert commented_text(left) == "line 15" and commented_text(ReviewThread("x", PATH)) is None


def test_gitlab_threads_of_this_and_other_versions(
    gl_repo: ForgeRepo, gl_scenario: Scenario
) -> None:
    from tests.fake_forge import gl_position

    from untitled3000.services.forge.gitlab import parse_discussion

    s = gl_scenario
    files, pmap, text = _tab(s)
    cr = _cr(s, "gitlab")

    def thread(tid: str, **pos: object) -> ReviewThread:
        d = gl_discussion(tid, notes=(gl_note(1, position=gl_position(**pos)),))  # type: ignore[arg-type]
        t = parse_discussion(d, head_sha=s.head)
        assert t is not None
        return t

    here_old = thread("A", new_line=None, old_line=15, head_sha=s.head, base_sha=s.base)
    here_new = thread("B", new_line=12, head_sha=s.head, base_sha=s.base)
    # made on the base version (another "head"): line 9 is "line 9" there and here
    other_ok = thread("C", new_line=9, head_sha=s.base, base_sha=s.base)
    # made on the base version at line 11 ("line 11"), but new line 11 here is "new a"
    other_moved = thread("D", new_line=11, head_sha=s.base, base_sha=s.base)
    missing = thread("E", new_line=9, head_sha="f" * 40, base_sha=s.base)
    placed = {
        p.thread.id: p.row
        for p in run(
            gl_repo.threads_in_patch(
                cr, pmap, files, [here_old, here_new, other_ok, other_moved, missing]
            )
        )
    }
    assert placed == {
        "A": _row(text, "-line 15"),
        "B": _row(text, "+new b"),
        "C": _row(text, " line 9"),
        "D": None,
        "E": None,
    }
