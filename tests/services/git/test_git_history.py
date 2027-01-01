"""History helpers without git: ``%D`` parsing, the incremental log parser, filters →
arguments, the ref tree, name-status output."""

from __future__ import annotations

import pytest

from untitled3000.services.git import (
    LogFilters,
    LogParser,
    RefInfo,
    RefLabel,
    group_refs,
    log_args,
)
from untitled3000.services.git.history import (
    LOG_STREAM_FIELDS,
    parse_decorations,
    parse_name_status,
    parse_refs,
)

K = len(LOG_STREAM_FIELDS)


def record(oid: str, parents: str = "", subject: str = "s", dec: str = "", an: str = "A") -> bytes:
    fields = [oid, parents, an, f"{an}@x", "1700000000", "C", "c@x", "1700000100", dec, subject]
    return "\0".join(fields).encode("utf-8") + b"\0"


def test_decorations() -> None:
    assert parse_decorations("") == ()
    assert parse_decorations(
        "HEAD -> refs/heads/main, tag: refs/tags/v1, "
        "refs/remotes/origin/main, refs/remotes/origin/HEAD"
    ) == (
        RefLabel("branch", "main", True),
        RefLabel("tag", "v1"),
        RefLabel("remote", "origin/main"),
        RefLabel("remote", "origin/HEAD"),
    )
    assert parse_decorations("HEAD") == (RefLabel("head", "HEAD", True),)  # detached
    # a local branch that looks like a remote one is told apart by the full name
    assert parse_decorations("refs/heads/origin/x, refs/remotes/origin/x") == (
        RefLabel("branch", "origin/x"),
        RefLabel("remote", "origin/x"),
    )
    assert parse_decorations("refs/stash, grafted") == (RefLabel("other", "refs/stash"),)
    assert parse_decorations("tag: refs/tags/rel/1.0") == (RefLabel("tag", "rel/1.0"),)


SUBJECTS = ["", "plain", "zażółć gęślą jaźń 🙂", "tab\tand | pipes", "a, b, c", "-- not an option"]


def test_parser_odd_subjects_and_boundaries() -> None:
    data = b"".join(
        record(f"{i:040x}", f"{i + 1:040x}", SUBJECTS[i], "HEAD -> refs/heads/m" if i == 0 else "")
        for i in range(len(SUBJECTS))
    )
    whole = LogParser()
    rows = whole.feed(data) + whole.finish()
    assert [r.subject for r in rows] == SUBJECTS
    assert rows[0].refs == (RefLabel("branch", "m", True),)
    assert rows[0].parents == (f"{1:040x}",) and rows[0].committer_time == 1700000100
    # every split point (1 byte at a time too) gives the same rows
    for cut in range(len(data) + 1):
        p = LogParser()
        got = p.feed(data[:cut]) + p.feed(data[cut:]) + p.finish()
        assert got == rows, cut
    p = LogParser()
    got = []
    for i in range(len(data)):
        got += p.feed(data[i : i + 1])
    assert got + p.finish() == rows


def test_parser_last_record_without_closing_nul_and_no_parents() -> None:
    data = record("a" * 40, "", "root")[:-1]  # git ends a record with NUL; be lenient
    p = LogParser()
    assert p.feed(data) == []
    (row,) = p.finish()
    assert row.parents == () and row.subject == "root"
    assert LogParser().finish() == []
    q = LogParser()
    assert q.feed(b"\n") == [] and q.finish() == []  # a stray newline is no record


def test_parser_shares_oid_objects_and_names() -> None:
    data = record("b" * 40, "a" * 40, an="Ann") + record("a" * 40, "", an="Ann")
    p = LogParser()
    child, parent = p.feed(data)
    assert child.parents[0] is parent.oid  # the parent's id is one string
    assert child.author is parent.author and child.author_email is parent.author_email


def test_row_is_compact_tuple() -> None:
    (row,) = LogParser().feed(record("a" * 40, "b" * 40))
    assert isinstance(row, tuple) and not hasattr(row, "__dict__")
    assert row.short_oid == "aaaaaaa"


def parts_of(args: tuple[str, ...]) -> tuple[list[str], list[str], list[str]]:
    """(options, revisions after --end-of-options, paths after --)"""
    opts, revs, paths = [], [], []
    target = opts
    for a in args:
        if a == "--end-of-options" and target is opts:
            target = revs
        elif a == "--" and target is not paths:
            target = paths
        else:
            target.append(a)
    return opts, revs, paths


@pytest.mark.parametrize(
    ("filters", "expected"),
    [
        (LogFilters(), ("--all",)),
        (
            LogFilters(text="fix"),
            ("--grep=fix", "--regexp-ignore-case", "--fixed-strings", "--all"),
        ),
        (
            LogFilters(text="fix.*bug", regex=True, match_case=True),
            ("--grep=fix.*bug", "--extended-regexp", "--all"),
        ),
        (
            LogFilters(author="ann", since="2026-01-01", until="2 weeks ago"),
            (
                "--author=ann",
                "--regexp-ignore-case",
                "--fixed-strings",
                "--since=2026-01-01",
                "--until=2 weeks ago",
                "--all",
            ),
        ),
        (
            LogFilters(refs=("main", "refs/tags/v1")),
            ("--end-of-options", "main", "refs/tags/v1"),
        ),
        (
            LogFilters(paths=("src/a.py", "docs")),
            ("--parents", "--all", "--", "src/a.py", "docs"),
        ),
        (
            LogFilters(paths=("a.py",), follow=True, refs=("HEAD",)),
            ("--parents", "--follow", "--end-of-options", "HEAD", "--", "a.py"),
        ),
        (  # --follow needs exactly one path
            LogFilters(paths=("a", "b"), follow=True),
            ("--parents", "--all", "--", "a", "b"),
        ),
        (LogFilters(follow=True), ("--all",)),  # no path: nothing to follow
    ],
)
def test_log_args_table(filters: LogFilters, expected: tuple[str, ...]) -> None:
    assert log_args(filters).args == expected


def test_log_args_never_reads_user_text_as_an_option() -> None:
    nasty = "--output=evil"
    q = log_args(
        LogFilters(
            text=nasty,
            author="-x",
            since="2026-01-01",
            until="yesterday",  # dates are validated: no option-like text gets through
            refs=(nasty, "-h"),
            paths=("-rf", nasty),
        )
    )
    opts, revs, paths = parts_of(q.args)
    assert revs == [nasty, "-h"] and paths == ["-rf", nasty]
    for o in opts:  # every value is glued to its option
        assert o.startswith("--") and (
            "=" in o
            or o
            in {
                "--regexp-ignore-case",
                "--fixed-strings",
                "--parents",
                "--all",
            }
        )
    assert "--grep=--output=evil" in opts and "--author=-x" in opts


@pytest.mark.parametrize(
    ("text", "hint"),
    [
        ("abc1", "abc1"),
        ("ABCDEF1234", "abcdef1234"),
        ("a" * 40, "a" * 40),
        (" 1a2b3c ", "1a2b3c"),
        ("abc", None),
        ("a" * 41, None),
        ("fix bug", None),
        ("g1234", None),
        ("", None),
    ],
)
def test_hash_hint(text: str, hint: str | None) -> None:
    assert log_args(LogFilters(text=text)).hash_hint == hint


def ref(full: str, oid: str = "0" * 40, **kw: object) -> RefInfo:
    kind = "branch" if "/heads/" in full else "remote" if "/remotes/" in full else "tag"
    name = full.split("/", 2)[2]
    return RefInfo(full, name, kind, oid, **kw)  # type: ignore[arg-type]


def test_group_refs_tree() -> None:
    refs = [
        ref("refs/heads/main", current=True),
        ref("refs/heads/feature/b"),
        ref("refs/heads/feature/a"),
        ref("refs/heads/feature/deep/x"),
        ref("refs/heads/Zed"),
        ref("refs/remotes/origin/main"),
        ref("refs/remotes/origin/release/1.0"),
        ref("refs/remotes/origin/HEAD", symref="origin/main"),
        ref("refs/remotes/up/main"),
        ref("refs/tags/v1"),
        ref("refs/tags/rel/v2"),
    ]
    tree = group_refs(refs)
    assert [n.name for n in tree] == ["Local", "Remote", "Tags"]

    def shape(n):  # type: ignore[no-untyped-def]
        return n.name if n.ref else (n.name, [shape(c) for c in n.children])

    assert shape(tree[0]) == (
        "Local",
        [("feature", [("deep", ["x"]), "a", "b"]), "main", "Zed"],
    )
    assert shape(tree[1]) == (
        "Remote",
        [("origin", [("release", ["1.0"]), "main"]), ("up", ["main"])],
    )
    assert shape(tree[2]) == ("Tags", [("rel", ["v2"]), "v1"])
    paths = [tree[0].children[0].children[1].path, tree[1].children[0].children[1].path]
    assert paths == ["local/feature/a", "remote/origin/main"]
    assert group_refs([ref("refs/tags/v1")])[0].name == "Tags"  # empty sections are left out
    assert group_refs([]) == []


def test_parse_refs() -> None:
    f = "\0"
    data = (
        f"refs/heads/main{f}{'a' * 40}{f}{f}origin/main{f}*{f}{f}\n"
        f"refs/remotes/origin/HEAD{f}{'a' * 40}{f}{f}{f} {f}origin/main{f}\n"
        f"refs/tags/v1{f}{'t' * 40}{f}{'c' * 40}{f}{f} {f}{f}\n"
        f"refs/tags/light{f}{'d' * 40}{f}{f}{f} {f}{f}\n"
        f"refs/stash{f}{'e' * 40}{f}{f}{f} {f}{f}\n"
    ).encode()
    main, head, ann, light = parse_refs(data)
    assert main.kind == "branch" and main.current and main.upstream == "origin/main"
    assert head.kind == "remote" and head.symref == "origin/main" and head.remote == "origin"
    assert ann.oid == "c" * 40 and ann.annotated and light.oid == "d" * 40 and not light.annotated


def test_parse_name_status() -> None:
    data = (
        b"A\0new.txt\0M\0d/\xc5\xbc.txt\0D\0gone\0R087\0old name.txt\0new name.txt\0"
        b"C100\0a\0b\0T\0t\0"
    )
    got = parse_name_status(data)
    assert [(c.status, c.path, c.old_path, c.score) for c in got] == [
        ("A", "new.txt", None, None),
        ("M", "d/ż.txt", None, None),
        ("D", "gone", None, None),
        ("R", "new name.txt", "old name.txt", 87),
        ("C", "b", "a", 100),
        ("T", "t", None, None),
    ]
    assert parse_name_status(b"") == [] and parse_name_status(b"R100\0only\0") == []


def _leaves(nodes) -> list[str]:  # type: ignore[no-untyped-def]
    out: list[str] = []
    for n in nodes:
        if n.ref is not None:
            out.append(n.ref.full)
        out += _leaves(n.children)
    return out


def test_filter_refs_keeps_matches_and_their_folders() -> None:
    from untitled3000.services.git.history import filter_refs

    refs = [
        ref("refs/heads/main"),
        ref("refs/heads/feature/Login"),
        ref("refs/heads/feature/other"),
        ref("refs/remotes/origin/feature/login-2"),
        ref("refs/tags/v1"),
    ]
    tree = group_refs(refs)
    assert filter_refs(tree, "") is not tree and _leaves(filter_refs(tree, "  ")) == _leaves(tree)
    got = filter_refs(tree, "LOGIN")  # case-insensitive substring
    assert _leaves(got) == ["refs/heads/feature/Login", "refs/remotes/origin/feature/login-2"]
    assert [n.name for n in got] == ["Local", "Remote"]  # Tags has no match: gone
    assert [c.name for c in got[0].children] == ["feature"]  # the folder above the match stays
    assert [c.name for c in got[0].children[0].children] == ["Login"]  # `other` is dropped
    assert filter_refs(tree, "zzz") == []
    assert len(_leaves(tree)) == 5  # the input is not changed
    assert got[0].path == "local" and got[0].children[0].path == "local/feature"


def test_favorites_node_lists_existing_refs_in_the_order_given() -> None:
    from untitled3000.services.git.history import favorites_node

    refs = [ref("refs/heads/main"), ref("refs/tags/v1"), ref("refs/heads/x/y")]
    node = favorites_node(refs, ["refs/tags/v1", "refs/heads/gone", "refs/heads/main"])
    assert node is not None and node.name == "Favourites"
    assert [c.ref.full for c in node.children if c.ref] == ["refs/tags/v1", "refs/heads/main"]
    assert node.children[0].path == "favorites/refs/tags/v1"  # never the path of the real node
    assert favorites_node(refs, []) is None and favorites_node(refs, ["refs/heads/gone"]) is None


def test_cap_refs_keeps_the_first_refs_in_tree_order_and_counts_the_rest() -> None:
    from untitled3000.services.git.history import cap_refs, count_leaves

    refs = [ref(f"refs/heads/b{i:02}") for i in range(5)] + [
        ref(f"refs/tags/t{i}") for i in range(4)
    ]
    tree = group_refs(refs)
    assert count_leaves(tree) == 9
    capped, more = cap_refs(tree, 6)
    assert more == 3 and _leaves(capped)[:5] == [f"refs/heads/b{i:02}" for i in range(5)]
    assert _leaves(capped)[5] == "refs/tags/t0" and count_leaves(capped) == 6
    capped, more = cap_refs(tree, 5)  # the Tags folder would be empty: it goes
    assert more == 4 and [n.name for n in capped] == ["Local"]
    assert cap_refs(tree, 100)[1] == 0 and count_leaves(tree) == 9  # the input is not changed
