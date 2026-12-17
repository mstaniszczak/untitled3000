"""Line mapping with real commits: review threads → working tree / buffer lines, editor
lines → diff positions (GitHub: only lines of the diff; GitLab: also expanded context),
suggestions → line edits."""

from __future__ import annotations

from dataclasses import replace

import pytest
from forge_helpers import HEAD_TEXT, Scenario, run, write
from tests.fake_forge import FakeForgeCli, rest_file

from untitled3000.services.forge import (
    ChangeRequest,
    Comment,
    ForgeException,
    ForgeRepo,
    NotInDiff,
    ReviewThread,
    parse_suggestions,
    position_from_diff,
)
from untitled3000.services.forge.suggestions import apply_line_edit

PATH = "src/app.py"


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
        source_branch="feature/frob",
        target_branch="main",
    )


def _files(fake: FakeForgeCli, s: Scenario) -> None:
    fake.rest(
        "GET",
        "repos/acme/widgets/pulls/1/files?per_page=100",
        None,
        pages=[
            [
                rest_file(PATH, s.patch),
                rest_file("docs/new.md", "@@ -0,0 +1 @@\n+x", status="added"),
            ]
        ],
    )


def _thread(**kw: object) -> ReviewThread:
    base: dict[str, object] = {"id": "T", "path": PATH, "side": "new", "line": 13}
    base.update(kw)
    return ReviewThread(**base)  # type: ignore[arg-type]


def _shift_worktree(s: Scenario) -> str:
    """Two lines inserted at the top of the working-tree file (not committed)."""
    text = "import os\nimport sys\n" + HEAD_TEXT
    write(s.root / PATH, text)
    return text


# ----------------------------------------------------------------------------- threads


def test_thread_on_head_maps_to_working_tree(
    gh_fake: FakeForgeCli, gh_repo: ForgeRepo, gh_scenario: Scenario
) -> None:
    cr = _cr(gh_scenario)
    loc = run(gh_repo.map_thread(cr, _thread(line=13)))  # head line 13 = "line 11"
    assert (loc.line, loc.exact, loc.outdated) == (13, True, False)
    text = _shift_worktree(gh_scenario)
    loc = run(gh_repo.map_thread(cr, _thread(line=13, start_line=11)))
    assert (loc.start_line, loc.line, loc.exact) == (13, 15, True)
    # an unsaved buffer wins over the file on disk
    buffer = "# header\n" + text
    loc = run(gh_repo.map_thread(cr, _thread(line=13), text=buffer))
    assert loc.line == 16
    # the commented line was edited locally: nearest line, not exact
    edited = text.replace("line 11\n", "line eleven\n")
    loc = run(gh_repo.map_thread(cr, _thread(line=13), text=edited))
    assert loc.line == 15 and not loc.exact


def test_threads_of_one_file_share_the_commit_text_and_diff(
    gh_fake: FakeForgeCli,
    gh_repo: ForgeRepo,
    gh_scenario: Scenario,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """20 threads of a file read it from git and diff it once, not once each (W-19)."""
    cr = _cr(gh_scenario)
    _shift_worktree(gh_scenario)
    shows: list[str] = []
    real_show = gh_repo.git.show

    async def counting(commit: str, path: str) -> bytes | None:
        shows.append(commit)
        return await real_show(commit, path)

    monkeypatch.setattr(gh_repo.git, "show", counting)
    from untitled3000.core import review_lines

    diffs: list[int] = []
    real_from_texts = review_lines.LineMap.from_texts.__func__  # type: ignore[attr-defined]

    def counted(cls: type, a: str, b: str) -> object:
        diffs.append(1)
        return real_from_texts(cls, a, b)

    monkeypatch.setattr(review_lines.LineMap, "from_texts", classmethod(counted))
    lines = [run(gh_repo.map_thread(cr, _thread(line=n))).line for n in range(10, 20)]
    assert lines == [n + 2 for n in range(10, 20)]
    assert len(shows) == 1 and len(diffs) == 1
    _shift_worktree(gh_scenario)  # same text again: still the one diff
    run(gh_repo.map_thread(cr, _thread(line=12)))
    assert len(diffs) == 1


def test_cached_files_asks_the_host_once_per_head(
    gh_fake: FakeForgeCli, gh_repo: ForgeRepo, gh_scenario: Scenario
) -> None:
    cr = _cr(gh_scenario)
    _files(gh_fake, gh_scenario)
    a = run(gh_repo.cached_files(cr))
    b = run(gh_repo.cached_files(cr))
    assert a is b
    assert len(gh_fake.calls("GET repos/acme/widgets/pulls/1/files")) == 1


def test_outdated_thread_maps_from_its_original_commit(
    gh_fake: FakeForgeCli, gh_repo: ForgeRepo, gh_scenario: Scenario
) -> None:
    cr = _cr(gh_scenario)
    # made on the base commit at line 11 ("line 11"), now outdated (GitHub: line = None)
    t = _thread(line=None, original_line=11, commit=gh_scenario.base, outdated=True)
    loc = run(gh_repo.map_thread(cr, t))
    assert (loc.line, loc.exact, loc.outdated) == (13, True, True)
    # original line 15 was removed in the head: lands on the following line
    t2 = replace(t, original_line=15)
    loc = run(gh_repo.map_thread(cr, t2))
    assert (loc.line, loc.exact) == (17, False)


def test_old_side_threads_go_through_the_diff(
    gh_fake: FakeForgeCli, gh_repo: ForgeRepo, gh_scenario: Scenario
) -> None:
    _files(gh_fake, gh_scenario)
    cr = _cr(gh_scenario)
    # LEFT side, base line 15 (removed in the PR)
    loc = run(gh_repo.map_thread(cr, _thread(side="old", line=15)))
    assert (loc.line, loc.exact) == (17, False)
    # LEFT side on a context line inside a hunk: exact
    loc = run(gh_repo.map_thread(cr, _thread(side="old", line=9)))
    assert (loc.line, loc.exact) == (9, True)
    # LEFT side, base line 3 (modified): its replacement
    loc = run(gh_repo.map_thread(cr, _thread(side="old", line=3)))
    assert (loc.line, loc.exact) == (3, False)


def test_threads_that_cannot_be_placed(
    gh_fake: FakeForgeCli, gh_repo: ForgeRepo, gh_scenario: Scenario
) -> None:
    cr = _cr(gh_scenario)
    loc = run(gh_repo.map_thread(cr, _thread(path=None)))
    assert loc.line is None and "not attached" in loc.reason
    loc = run(gh_repo.map_thread(cr, _thread(path="missing.py")))
    assert loc.line is None and "does not exist" in loc.reason
    unknown = replace(cr, head_sha="f" * 40)
    loc = run(gh_repo.map_thread(unknown, _thread()))
    assert loc.line is None and "not available locally" in loc.reason
    loc = run(gh_repo.map_thread(cr, _thread(line=None, original_line=None)))
    assert loc.line is None and "whole file" in loc.reason


# ----------------------------------------------------------------------------- new comments


def test_position_for_lines_in_the_diff(
    gh_fake: FakeForgeCli, gh_repo: ForgeRepo, gh_scenario: Scenario
) -> None:
    _files(gh_fake, gh_scenario)
    cr = _cr(gh_scenario)
    added = run(gh_repo.position_for(cr, PATH, 11))  # "new a"
    assert (added.side, added.line, added.kind, added.new_line, added.old_line) == (
        "new",
        11,
        "+",
        11,
        None,
    )
    assert added.head_sha == gh_scenario.head and added.base_sha == gh_scenario.base
    context = run(gh_repo.position_for(cr, PATH, 13))  # "line 11", context in the hunk
    assert (context.kind, context.new_line, context.old_line, context.in_diff) == (
        " ",
        13,
        11,
        True,
    )
    rng = run(gh_repo.position_for(cr, PATH, 12, start_line=9))
    assert (rng.start_line, rng.line, rng.is_range, rng.start_kind, rng.kind) == (
        9,
        12,
        True,
        " ",
        "+",
    )
    # reversed arguments are put in order; one-line ranges are single lines
    assert run(gh_repo.position_for(cr, PATH, 9, start_line=12)).start_line == 9
    assert not run(gh_repo.position_for(cr, PATH, 11, start_line=11)).is_range
    # working tree shifted by two lines: the same diff lines, other editor lines
    _shift_worktree(gh_scenario)
    assert run(gh_repo.position_for(cr, PATH, 13)).line == 11
    # the files list is fetched once per head commit
    assert len(gh_fake.calls("GET repos/acme/widgets/pulls/1/files")) == 1


def test_position_for_refusals_on_github(
    gh_fake: FakeForgeCli, gh_repo: ForgeRepo, gh_scenario: Scenario
) -> None:
    _files(gh_fake, gh_scenario)
    cr = _cr(gh_scenario)
    with pytest.raises(NotInDiff, match="only on lines of the pull request's diff") as ei:
        run(gh_repo.position_for(cr, PATH, 7))  # between the two hunks
    assert ei.value.path == PATH and ei.value.line == 7
    with pytest.raises(NotInDiff, match="within one hunk"):
        run(gh_repo.position_for(cr, PATH, 11, start_line=2))
    with pytest.raises(NotInDiff, match="not changed in this change request"):
        run(gh_repo.position_for(cr, "README.md", 1))
    text = HEAD_TEXT.replace("new a\n", "new A!\n")
    with pytest.raises(NotInDiff, match="changed locally"):
        run(gh_repo.position_for(cr, PATH, 11, text=text))
    with pytest.raises(ForgeException, match="head commit is not available"):
        run(gh_repo.position_for(replace(cr, head_sha="e" * 40), PATH, 11))


def test_position_outside_hunks_allowed_on_gitlab(
    gl_fake: FakeForgeCli, gl_repo: ForgeRepo, gl_scenario: Scenario
) -> None:
    from tests.fake_forge import gl_diff

    gl_fake.rest(
        "GET",
        "projects/acme%2Ftools%2Fwidgets/merge_requests/1/diffs?per_page=100",
        None,
        pages=[[gl_diff(PATH, gl_scenario.patch)]],
    )
    cr = _cr(gl_scenario, "gitlab")
    pos = run(gl_repo.position_for(cr, PATH, 7))
    assert (pos.line, pos.new_line, pos.old_line, pos.in_diff, pos.kind) == (7, 7, 7, False, " ")
    far = run(gl_repo.position_for(cr, PATH, 21))
    assert (far.new_line, far.old_line) == (21, 20)
    span = run(gl_repo.position_for(cr, PATH, 11, start_line=2))  # two hunks: fine on GitLab
    assert span.is_range and span.start_line == 2


def test_position_from_diff_lines_old_side(gh_scenario: Scenario) -> None:
    from untitled3000.services.forge import ChangedFile

    f = ChangedFile(PATH, "modified", patch=gh_scenario.patch)
    hunks = f.hunks()
    removed = next(ln for h in hunks for ln in h.lines if ln.kind == "-" and ln.text == "line 15")
    ctx = next(ln for h in hunks for ln in h.lines if ln.kind == " " and ln.text == "line 13")
    p = position_from_diff(_cr(gh_scenario), f, removed, ctx)
    assert (p.side, p.line, p.old_line, p.new_line, p.kind) == ("old", 15, 15, None, "-")
    assert (p.start_side, p.start_line, p.start_kind) == ("new", 15, " ")
    assert p.is_range


# ----------------------------------------------------------------------------- suggestions


def test_suggestion_edit_on_the_working_tree(
    gh_fake: FakeForgeCli, gh_repo: ForgeRepo, gh_scenario: Scenario
) -> None:
    cr = _cr(gh_scenario)
    text = _shift_worktree(gh_scenario)
    body = "Merge these:\n```suggestion\nnew ab\n```"
    c = Comment("c1", "bob", body, suggestions=parse_suggestions(body))
    t = _thread(line=12, start_line=11, comments=(c,))  # head lines "new a", "new b"
    edit = run(gh_repo.suggestion_edit(cr, t, c))
    assert (edit.path, edit.start, edit.end, edit.lines, edit.exact) == (
        PATH,
        13,
        14,
        ("new ab",),
        True,
    )
    result = apply_line_edit(text.splitlines(), edit)
    assert result[11:14] == ["line 10", "new ab", "line 11"]
    # outdated threads are applied, but flagged for confirmation
    old = replace(
        t,
        outdated=True,
        line=None,
        original_line=12,
        original_start_line=11,
        commit=gh_scenario.head,
    )
    assert not run(gh_repo.suggestion_edit(cr, old, c)).exact
    with pytest.raises(ForgeException, match="no suggestion"):
        run(gh_repo.suggestion_edit(cr, t, Comment("c2", "bob", "plain")))
    with pytest.raises(ForgeException, match="cannot place"):
        run(gh_repo.suggestion_edit(cr, replace(t, path="nope.py"), c))
