"""Pure helpers of the git UI (no wx needed)."""

from __future__ import annotations

from pathlib import Path

from untitled3000.core.conflicts import find_conflicts, resolve
from untitled3000.core.gitdiff import parse_diff
from untitled3000.core.line_changes import line_changes
from untitled3000.services.git.commandlog import CommandRecord
from untitled3000.services.git.models import (
    BlameCommit,
    BlameLine,
    BranchStatus,
    MergeState,
    Status,
    StatusEntry,
)
from untitled3000.ui.git import model as m

NOW = 1_800_000_000.0


def test_relative_time() -> None:
    cases = [
        (10, "just now"),
        (60, "a minute ago"),
        (5 * 60, "5 minutes ago"),
        (60 * 60, "an hour ago"),
        (3 * 3600, "3 hours ago"),
        (30 * 3600, "yesterday"),
        (3 * 86400, "3 days ago"),
        (60 * 86400, "2 months ago"),
        (400 * 86400, "a year ago"),
        (3 * 365 * 86400, "3 years ago"),
    ]
    for ago, text in cases:
        assert m.relative_time(NOW - ago, NOW) == text, ago
    assert m.relative_time(NOW + 100, NOW) == "just now"  # clock skew


def test_blame_text() -> None:
    c = BlameCommit("a" * 40, author="Marcin", author_time=int(NOW - 3 * 86400), summary="Fix")
    assert m.blame_text(BlameLine(0, 0, c, "a.py"), NOW) == "Marcin, 3 days ago · Fix"
    zero = BlameCommit("0" * 40, author="Not Committed Yet")
    assert m.blame_text(BlameLine(1, 1, zero, "a.py"), NOW) == "You · not committed yet"
    assert m.blame_text(None) == ""
    long = BlameCommit("b" * 40, author="X", author_time=int(NOW), summary="y" * 200)
    text = m.blame_text(BlameLine(0, 0, long, "a.py"), NOW)
    assert text.endswith("…") and len(text) < 100


def _status(*entries: StatusEntry, head: str | None = "main", **kw: object) -> Status:
    return Status(BranchStatus(oid="c" * 40, head=head, **kw), tuple(entries))  # type: ignore[arg-type]


def test_entry_kind_and_letters() -> None:
    mod = StatusEntry("a.py", "ordinary", ".", "M")
    added = StatusEntry("n.py", "ordinary", "A", ".")
    deleted = StatusEntry("d.py", "ordinary", ".", "D")
    renamed = StatusEntry("r.py", "renamed", "R", ".", orig_path="old.py")
    conflict = StatusEntry("c.py", "unmerged", "U", "U", conflict="both_modified")
    untracked = StatusEntry("u.py", "untracked", "?", "?")
    assert [m.entry_kind(e) for e in (mod, added, deleted, renamed, conflict, untracked)] == [
        "modified",
        "added",
        "deleted",
        "renamed",
        "conflicted",
        "untracked",
    ]
    assert m.status_letter(mod, "changes") == "M"
    assert m.status_letter(added, "staged") == "A"
    assert m.status_letter(untracked, "untracked") == "U"
    assert m.status_letter(conflict, "conflicts") == "!"


def test_tree_marks_folders_take_the_strongest_child(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    status = _status(
        StatusEntry("src/pkg/a.py", "ordinary", ".", "M"),
        StatusEntry("src/new.py", "untracked", "?", "?"),
        StatusEntry("docs/x.md", "untracked", "?", "?"),
        StatusEntry("src/pkg/c.py", "unmerged", "U", "U"),
        StatusEntry("build/", "ignored", "!", "!"),
    )
    marks = m.tree_marks(status, root)
    assert marks.kind_of(root / "src" / "pkg" / "a.py", False) == "modified"
    assert marks.kind_of(root / "src" / "pkg", True) == "conflicted"
    assert marks.kind_of(root / "src", True) == "conflicted"
    assert marks.kind_of(root / "docs", True) == "untracked"
    assert marks.kind_of(root, True) == "conflicted"
    assert marks.kind_of(root / "build", True) == "ignored"
    assert marks.kind_of(root / "build" / "out" / "x.o", False) == "ignored"
    assert marks.kind_of(root / "README.md", False) is None
    assert marks.kind_of(tmp_path / "elsewhere.txt", False) is None
    # merging marks of two repositories keeps the higher priority per folder
    other = m.TreeMarks(dirs={m.path_key(root / "docs"): "modified"})
    marks.update(other)
    assert marks.kind_of(root / "docs", True) == "modified"


def test_sections_and_branch_text() -> None:
    status = _status(
        StatusEntry("b.py", "ordinary", "M", "M"),
        StatusEntry("a.py", "ordinary", "A", "."),
        StatusEntry("c.py", "unmerged", "U", "U"),
        StatusEntry("z.txt", "untracked", "?", "?"),
        ahead=2,
        behind=1,
    )
    secs = {s.id: [e.path for e in s.entries] for s in m.sections(status)}
    assert secs == {
        "conflicts": ["c.py"],
        "staged": ["a.py", "b.py"],
        "changes": ["b.py"],
        "untracked": ["z.txt"],
    }
    assert m.branch_text(status) == "main ↑2 ↓1"
    assert m.branch_text(_status(head=None)) == "(detached ccccccc)"
    merging = MergeState("rebase", step=2, total=5)
    assert m.branch_text(_status(), merging) == "main · REBASING 2/5"
    assert m.branch_text(None) == ""


DIFF = b"""diff --git a/f.txt b/f.txt
--- a/f.txt
+++ b/f.txt
@@ -1,4 +1,5 @@
 one
+new
 two
 three
 four
@@ -10,3 +11,2 @@
 ten
-eleven
 twelve
"""


def test_hunk_at_and_line_mapping() -> None:
    (fd,) = parse_diff(DIFF)
    assert m.hunk_at(fd, 2) == 0
    assert m.hunk_at(fd, 5) == 0
    assert m.hunk_at(fd, 6) is None
    assert m.hunk_at(fd, 12) == 1
    # worktree → index: line 2 was added (maps to the hunk start), 3 was 2 …
    assert m.worktree_to_index_line(fd, 2) == 1
    assert m.worktree_to_index_line(fd, 3) == 2
    assert m.worktree_to_index_line(fd, 8) == 7
    assert m.worktree_to_index_line(fd, 12) == 12  # "twelve": 12 in the worktree, 12 in index
    assert m.worktree_to_index_line(fd, 20) == 20  # after a +1 and a -1 hunk
    assert m.worktree_to_index_line(None, 7) == 7


def test_next_change_line_wraps() -> None:
    lines = [f"line {i}\n" for i in range(20)]
    base = "".join(lines)
    lines[3], lines[10] = "three\n", "ten\n"
    del lines[15]
    cur = "".join(lines)
    changes = line_changes(base, cur)
    starts = [c.start for c in changes]
    assert starts == [3, 10, 15]
    assert m.next_change_line(changes, 0, True) == 3
    assert m.next_change_line(changes, 3, True) == 10
    assert m.next_change_line(changes, 15, True) == 3  # wraps
    assert m.next_change_line(changes, 10, False) == 3
    assert m.next_change_line(changes, 0, False) == 15  # wraps
    assert m.next_change_line([], 0, True) is None
    assert m.gutter_marks(changes) == [("modified", 3, 1), ("modified", 10, 1), ("deleted", 15, 0)]


def test_block_replacement_keeps_the_rest() -> None:
    text = "a\r\n<<<<<<< HEAD\r\nours\r\n=======\r\ntheirs\r\n>>>>>>> b\r\nz\r\n"
    (c,) = find_conflicts(text)
    for choice in ("ours", "theirs", "both"):
        resolved = resolve(text, c, choice)  # type: ignore[arg-type]
        repl = m.block_replacement(text, c, resolved)
        lines = text.splitlines(keepends=True)
        assert "".join(lines[: c.start]) + repl + "".join(lines[c.end + 1 :]) == resolved
    assert m.block_replacement(text, c, resolve(text, c, "theirs")) == "theirs\r\n"


def test_command_hint_and_codecs() -> None:
    rec = CommandRecord(1, ("git", "status"), ".", NOW, False, "ok", 0.0123, 0)
    assert m.command_hint(rec).endswith("12 ms · ok")
    failed = CommandRecord(2, ("git", "push"), ".", NOW, True, "failed", 1.5, 128)
    assert m.command_hint(failed).endswith("1500 ms · failed · exit 128")
    running = CommandRecord(3, ("git", "fetch"), ".", NOW, True)
    assert m.command_hint(running) == "running…"
    assert m.decode_blob("\ufeffzażółć".encode(), "utf-8") == "zażółć"
    assert m.decode_blob("x".encode("cp1250"), "no-such-codec") == "x"
    assert m.encode_text("ą", "cp1250") == "ą".encode("cp1250")


def test_command_log_rows_show_the_command_first() -> None:
    import shlex

    from untitled3000.core.wsl import wsl_command
    from untitled3000.services.git.commandlog import BASE_ARGS

    endpoint = (
        "projects/acme%2Forders/merge_requests?per_page=30&page=1&order_by=updated_at"
        "&sort=desc&state=opened&scope=assigned_to_me"
    )
    display = ("glab", "api", "--hostname", "gitlab.com", endpoint)
    raw = wsl_command(
        r"C:\Windows\System32\wsl.exe",
        "Ubuntu-22.04",
        "/home/marcin/work/orders",
        display,
        env={"NO_PROMPT": "1", "SECRET_TOKEN": "s3cr3t"},
        unset=("GH_REPO",),
    )
    rec = CommandRecord(
        1,
        tuple(raw),
        r"\\wsl.localhost\Ubuntu-22.04\home\marcin\work\orders",
        NOW,
        False,
        "failed",
        0.8,
        1,
        stderr_tail="\nglab: 404 Not Found (HTTP 404)\nmore\n",
        display=display,
        wsl=("Ubuntu-22.04", "/home/marcin/work/orders"),
    )
    # the meaningful command first; where it ran on the second line
    assert m.command_text(rec) == "✗ glab api --hostname gitlab.com " + shlex.quote(endpoint)
    assert m.command_detail(rec) == (
        "glab: 404 Not Found (HTTP 404) · WSL Ubuntu-22.04 · /home/…/orders"
    )
    assert m.command_failed(rec) and m.command_hint(rec).endswith("800 ms · failed · exit 1")
    # the copy / the details: what a user would type, never the environment or the wrapper
    assert rec.command_line.startswith(
        "wsl.exe -d Ubuntu-22.04 --cd /home/marcin/work/orders glab api"
    )
    details = m.command_details(rec, width=60)
    assert all(len(line) <= 60 for line in details.splitlines())
    assert "exit code 1" in details and "glab: 404 Not Found" in details and "more" in details
    assert "(WSL Ubuntu-22.04)" in details
    assert "scope=assigned_to_me" in details.replace("\n    ", "")
    for text in (m.command_text(rec), m.command_detail(rec), details, rec.command_line):
        assert "s3cr3t" not in text and "--exec" not in text and "setsid" not in text
    # a Windows git command: git first, without the runner's -c options
    git = CommandRecord(
        2,
        (r"C:\Git\cmd\git.exe", *BASE_ARGS, "status", "--porcelain=v2"),
        r"D:\work\clients\orders",
        NOW,
        False,
        "ok",
        0.012,
        0,
        stderr_tail="warning: ignored\n",
    )
    assert m.command_text(git) == "git status --porcelain=v2"
    assert m.command_detail(git) == "D:\\…\\orders"  # no stderr line for a success
    assert not m.command_failed(git)
    assert r"in D:\work\clients\orders" in m.command_details(git)


def test_abbreviate_path() -> None:
    from untitled3000.services.git.commandlog import abbreviate_path

    assert abbreviate_path("/home/me/work/orders") == "/home/…/orders"
    assert abbreviate_path("/home/me/orders") == "/home/me/orders"
    assert abbreviate_path("D:\\untitled") == "D:\\untitled"
    assert abbreviate_path("D:\\a\\b\\orders\\") == "D:\\…\\orders"
    assert abbreviate_path(r"\\wsl.localhost\Ubuntu\home\me\p") == r"\\wsl.localhost\…\p"
    assert abbreviate_path("a/b/c/d") == "…/c/d"
    assert abbreviate_path("") == ""


def test_dotgit_above_finds_a_repository_created_later(tmp_path: Path) -> None:
    from untitled3000.ui.git.hub import _dotgit_above

    sub = tmp_path / "p" / "src"
    sub.mkdir(parents=True)
    assert not _dotgit_above(sub) or (tmp_path / ".git").exists() or _dotgit_above(tmp_path)
    (tmp_path / "p" / ".git").mkdir()  # git init
    assert _dotgit_above(sub) and _dotgit_above(tmp_path / "p")
    (tmp_path / "w").mkdir()
    (tmp_path / "w" / ".git").write_text("gitdir: ../p/.git/worktrees/w\n")  # a worktree
    assert _dotgit_above(tmp_path / "w")


def test_only_text_conflicts_with_markers_count_as_resolvable_by_saving() -> None:
    from untitled3000.ui.git.bridge import TEXT_CONFLICTS, has_conflict_markers

    assert has_conflict_markers("a\n<<<<<<< HEAD\nx\n=======\ny\n>>>>>>> b\n")
    assert not has_conflict_markers("a\nb\n")
    assert not has_conflict_markers("text mentioning <<<<<<< inline\n")
    assert {"both_modified", "both_added"} == TEXT_CONFLICTS


def _lines(runs: m.MarkerRuns) -> set[tuple[str, int]]:
    return {(k, ln) for k, spans in runs.items() for a, b in spans for ln in range(a, b)}


def test_marker_runs_clamp_merge_and_mark_deletions() -> None:
    runs = m.marker_runs(
        [("added", 0, 2), ("added", 2, 1), ("modified", 8, 5), ("deleted", 20, 0)], 10
    )
    assert runs == {"added": [(0, 3)], "modified": [(8, 10)], "deleted": [(9, 10)]}
    assert m.marker_runs([("modified", 3, 0)], 10) == {"modified": [(3, 4)]}  # at least one
    assert m.marker_runs([], 0) == {}


def test_marker_runs_diff_touches_only_changed_lines() -> None:
    import random

    rng = random.Random(7)
    kinds = ["added", "modified", "deleted"]
    for _ in range(300):
        n = rng.randrange(1, 40)

        def marks(n: int = n) -> list[tuple[str, int, int]]:
            return [
                (rng.choice(kinds), rng.randrange(n + 2), rng.randrange(4))
                for _ in range(rng.randrange(6))
            ]

        old, new = m.marker_runs(marks(), n), m.marker_runs(marks(), n)
        removed, added = m.marker_runs_diff(old, new)
        rem = {(k, ln) for k, a, b in removed for ln in range(a, b)}
        add = {(k, ln) for k, a, b in added for ln in range(a, b)}
        assert rem == _lines(old) - _lines(new)
        assert add == _lines(new) - _lines(old)
    big = m.marker_runs([("added", 0, 100_000)], 100_001)
    grown = m.marker_runs([("added", 0, 100_000), ("modified", 100_000, 1)], 100_001)
    assert m.marker_runs_diff(big, grown) == ([], [("modified", 100_000, 100_001)])


def test_blame_window_around_the_caret_in_long_files() -> None:
    short = "x\n" * 401
    assert m.blame_window(short, 200) is None  # whole file
    text = "x\n" * 1000  # git: 1000 lines; the editor shows an empty line 1000 after them
    assert m.blame_window(text, 500) == (300, 700)
    assert m.blame_window(text, 10) == (0, 400)
    end = m.blame_window(text, 1000)
    assert end == (599, m.END_OF_FILE)
    assert m.git_lines(end, text) == (599, 999)
    assert m.git_lines((300, 700), text) == (300, 700)
    assert m.git_lines(None, text) is None
    no_eol = text + "last"  # 1001 lines for git
    assert m.git_lines(m.blame_window(no_eol, 1000), no_eol) == (600, 1000)
