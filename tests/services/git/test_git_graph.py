"""Lane layout (``services/git/graph.py``): hand-written parent lists, synthetic histories in
real repositories, portions of any size, the width cap."""

from __future__ import annotations

import contextlib
import random
from collections.abc import Sequence
from pathlib import Path
from typing import NamedTuple

from git_helpers import make_history, run

from untitled3000.services.git import GitRepo, GitRunner, GraphLayout, LogFilters, LogRow, RowGraph
from untitled3000.services.git.graph import BRANCH_OUT, MERGE_IN, STRAIGHT, STUB


class N(NamedTuple):
    oid: str
    parents: tuple[str, ...] = ()


def nodes(*spec: tuple[str, str]) -> list[N]:
    """``("M", "A B")`` = commit M with parents A and B."""
    return [N(o, tuple(p.split())) for o, p in spec]


def layout(rows: Sequence[N | LogRow], cap: int = 24) -> list[RowGraph]:
    return GraphLayout(cap).feed(rows)


def seg(g: RowGraph) -> list[tuple[int, int, int]]:
    """(from, to, kind) of the whole lower half."""
    return [(s.from_col, s.to_col, s.kind) for s in g.segments]


def check_invariants(rows: Sequence[N | LogRow], graphs: list[RowGraph], cap: int) -> None:
    assert len(rows) == len(graphs)
    seen_parents: set[str] = set()
    for row, g in zip(rows, graphs, strict=True):
        assert g.top == (row.oid in seen_parents), row.oid
        assert 0 <= g.col <= cap
        cols = [s.from_col for s in g.passing]
        assert len(set(cols)) == len(cols) and g.col not in cols
        assert all(s.kind == STRAIGHT and s.from_col == s.to_col < cap for s in g.passing)
        for s in g.segments:
            assert 0 <= s.from_col <= cap and 0 <= s.to_col <= cap
        # one own segment per distinct parent (a root: none), plus the stub of an evicted lane
        assert len(g.own) - len(set(row.parents)) in (0, 1)
        assert g.col < cap
        seen_parents.update(row.parents)
    assert all(g.stub_in <= g.top for g in graphs)


# ---------------------------------------------------------------- hand-written parent lists


def test_linear() -> None:
    rows = nodes(("C", "B"), ("B", "A"), ("A", ""))
    g = layout(rows)
    assert [(r.col, r.top, seg(r)) for r in g] == [
        (0, False, [(0, 0, STRAIGHT)]),
        (0, True, [(0, 0, STRAIGHT)]),
        (0, True, []),
    ]
    assert len({r.color for r in g}) == 1  # one branch, one colour
    check_invariants(rows, g, 24)


def test_merge_and_colours() -> None:
    rows = nodes(("M", "A B"), ("A", "R"), ("B", "R"), ("R", ""))
    g = layout(rows)
    assert (g[0].col, seg(g[0])) == (0, [(0, 0, STRAIGHT), (0, 1, BRANCH_OUT)])
    assert (g[1].col, g[1].top, seg(g[1])) == (0, True, [(1, 1, STRAIGHT), (0, 0, STRAIGHT)])
    assert (g[2].col, g[2].top, seg(g[2])) == (1, True, [(0, 0, STRAIGHT), (1, 0, MERGE_IN)])
    assert (g[3].col, g[3].top, g[3].own) == (0, True, ())
    # the main line keeps its colour, the merged branch has its own, a line joining a lane
    # is drawn in the colour of the branch it comes from
    assert g[0].color == g[1].color == g[3].color
    assert g[2].color != g[0].color
    assert g[0].segments[1].color == g[2].color  # the lane opened for B
    assert g[2].own[0].color == g[2].color
    check_invariants(rows, g, 24)


def test_passing_tuple_is_shared_between_rows() -> None:
    rows = nodes(("M", "A B"), ("A", "A1"), ("A1", "A2"), ("A2", "R"), ("B", "R"), ("R", ""))
    g = layout(rows)
    assert g[1].passing is g[2].passing is g[3].passing  # the same lanes, one tuple


def test_octopus() -> None:
    rows = nodes(("O", "A B C"), ("A", "R"), ("B", "R"), ("C", "R"), ("R", ""))
    g = layout(rows)
    assert seg(g[0]) == [(0, 0, STRAIGHT), (0, 1, BRANCH_OUT), (0, 2, BRANCH_OUT)]
    assert [r.col for r in g] == [0, 0, 1, 2, 0]
    assert [s.kind for r in g[2:4] for s in r.own] == [MERGE_IN, MERGE_IN]
    check_invariants(rows, g, 24)


def test_several_roots_and_a_second_tip() -> None:
    rows = nodes(("A2", "A1"), ("B2", "B1"), ("A1", ""), ("B1", ""), ("C", ""))
    g = layout(rows)
    assert [r.col for r in g] == [0, 1, 0, 1, 0]  # a freed lane is reused by the next tip
    assert not g[0].top and not g[1].top and g[2].top and g[3].top and not g[4].top
    assert g[4].own == () and g[2].own == ()
    check_invariants(rows, g, 24)


def test_criss_cross() -> None:
    rows = nodes(
        ("T", "M1 M2"), ("M2", "B1 A1"), ("M1", "A1 B1"), ("B1", "O"), ("A1", "O"), ("O", "")
    )
    gl = GraphLayout()
    g = gl.feed(rows)
    check_invariants(rows, g, 24)
    assert g[-1].top and g[-1].own == () and gl.open_lanes == 0


def test_duplicate_parent_and_unknown_parent() -> None:
    rows = nodes(("B", "A A"), ("A", "gone"))  # a log cut at a limit: the parent never comes
    gl = GraphLayout()
    g = gl.feed(rows)
    assert len(g[0].own) == 1 and gl.open_lanes == 1


def test_width_cap_collapses_lanes_never_nodes() -> None:
    rows = nodes(("M", "A B C"), ("A", "R"), ("B", "R"), ("C", "R"), ("R", ""))
    gl = GraphLayout(2)
    g = gl.feed(rows)
    # C gets no column: an arrow stub leaves the merge, nobody is evicted
    assert seg(g[0]) == [(0, 0, STRAIGHT), (0, 1, BRANCH_OUT), (0, 2, STUB)]
    # B ended and freed column 1: C's commit is drawn there, with an arrow above
    assert (g[3].col, g[3].top, g[3].stub_in) == (1, True, True)
    assert seg(g[3]) == [(0, 0, STRAIGHT), (1, 0, MERGE_IN)]
    assert (g[4].col, g[4].top, g[4].stub_in) == (0, True, False)
    assert gl.collapses == 1 and sum(r.stub_in for r in g) == 1
    check_invariants(rows, g, 2)


def test_hidden_chain_evicts_the_longest_dormant_lane() -> None:
    rows = nodes(
        ("M", "A B C"), ("A", "A0"), ("B", "B0"), ("C", "C1"), ("C1", "C0"), ("A0", ""),
        ("B0", ""), ("C0", ""),
    )  # fmt: skip
    gl = GraphLayout(2)
    g = gl.feed(rows)
    # C's lane has no column and none is free: A's lane (touched longest ago) leaves
    assert (g[3].col, g[3].stub_in) == (0, True)
    assert [s.kind for s in g[3].own] == [STRAIGHT, STUB] and g[3].own[1].from_col == 0
    assert g[3].own[1].color == g[1].color  # the stub is A's colour
    assert (g[5].col, g[5].stub_in) == (1, True)  # A0 comes back through the overflow arrow
    assert all(r.col < 2 for r in g) and sum(r.stub_in for r in g) == gl.collapses
    check_invariants(rows, g, 2)


def test_passing_rows_do_not_refresh_a_lane() -> None:
    # lane A is dormant (only passes), lane B is busy: a new tip takes A's column
    rows = nodes(
        ("T1", "A"), ("T2", "B"), ("B", "B1"), ("B1", "B2"), ("T3", "X"), ("A", ""),
        ("B2", ""), ("X", ""),
    )  # fmt: skip
    g = layout(rows, 2)
    assert (g[0].col, g[1].col, g[4].col) == (0, 1, 0)  # T3 evicts dormant A, not busy B
    assert g[4].own[-1].kind == STUB
    assert g[5].stub_in and g[5].col < 2


def test_cap_of_one() -> None:
    rows = nodes(("M", "A B"), ("A", ""), ("B", ""))
    gl = GraphLayout(1)
    g = gl.feed(rows)
    check_invariants(rows, g, 1)
    assert [r.col for r in g] == [0, 0, 0]
    assert (g[2].stub_in, g[1].stub_in) == (True, False)
    assert seg(g[0]) == [(0, 0, STRAIGHT), (0, 1, STUB)]


def random_dag(rng: random.Random, n: int) -> list[N]:
    """Newest first; parents are older commits; some commits have no parent."""
    ids = [f"c{i}" for i in range(n)]
    out = []
    for i, oid in enumerate(ids):
        k = rng.choice([0, 1, 1, 1, 2, 2, 3]) if i < n - 1 else 0
        older = ids[i + 1 :]
        parents = rng.sample(older, min(k, len(older)))
        out.append(N(oid, tuple(parents)))
    return out


def test_random_dags_never_hide_a_node() -> None:
    rng = random.Random(7)
    for _ in range(60):
        rows = random_dag(rng, rng.randint(1, 80))
        for cap in (1, 2, 3, 24):
            gl = GraphLayout(cap)
            g = gl.feed(rows)
            check_invariants(rows, g, cap)
            assert all(r.col < cap for r in g)
            # every lane that lost its column gets exactly one arrow above its commit
            # (a commit nobody points at, or a lane never closed, would not)
            assert sum(r.stub_in for r in g) <= gl.collapses
            gl2 = GraphLayout(cap)
            assert [x for r in rows for x in gl2.feed([r])] == g
            # the layout is complete when every parent is listed: all lanes close
            assert gl.open_lanes == 0 or any(
                p not in {r.oid for r in rows} for r in rows for p in r.parents
            )
            if gl.open_lanes == 0:
                assert sum(r.stub_in for r in g) == gl.collapses


def test_many_tips_then_their_nodes() -> None:
    n = 40  # far more tips than columns, then the commits below them
    rows = [N(f"t{i}", (f"p{i}",)) for i in range(n)] + [N(f"p{i}", ()) for i in range(n)]
    gl = GraphLayout(5)
    g = gl.feed(rows)
    check_invariants(rows, g, 5)
    assert all(r.col < 5 for r in g)
    assert not any(r.stub_in for r in g[:n])  # tips have nothing above them
    assert sum(r.stub_in for r in g) == gl.collapses >= n - 5
    assert gl.open_lanes == 0 and gl.widest == n


def test_portions_give_the_same_layout() -> None:
    rows = nodes(
        ("T", "M1 M2"), ("M2", "B1 A1"), ("M1", "A1 B1 X"), ("X", "O"), ("B1", "O"),
        ("A1", "O"), ("O", ""), ("Z", ""),
    )  # fmt: skip
    for cap in (1, 2, 3, 24):
        whole = layout(rows, cap)
        for size in range(1, len(rows) + 1):
            gl = GraphLayout(cap)
            parts: list[RowGraph] = []
            for i in range(0, len(rows), size):
                parts += gl.feed(rows[i : i + size])
            assert parts == whole, (cap, size)


# ---------------------------------------------------------------- real histories


async def stream_rows(repo: GitRepo, **kw: object) -> list[LogRow]:
    out: list[LogRow] = []
    async with contextlib.aclosing(repo.log_stream(**kw)) as it:  # type: ignore[arg-type]
        async for portion in it:
            out += portion
    return out


def open_repo(root: Path) -> GitRepo:
    return GitRepo(GitRunner(), root, root / ".git", root / ".git")


Spec = list[tuple[str, list[str], list[str]]]

HISTORIES: dict[str, Spec] = {
    "linear": [("a", [], []), ("b", ["a"], []), ("c", ["b"], ["main"])],
    "merge": [
        ("r", [], []),
        ("a", ["r"], []),
        ("b", ["r"], ["side"]),
        ("m", ["a", "b"], ["main"]),
    ],
    "octopus": [
        ("r", [], []),
        ("a", ["r"], []),
        ("b", ["r"], []),
        ("c", ["r"], []),
        ("o", ["a", "b", "c"], ["main"]),
    ],
    "roots": [
        ("x1", [], []),
        ("y1", [], []),
        ("x2", ["x1"], ["main"]),
        ("y2", ["y1"], ["other"]),
        ("z", [], ["third"]),
    ],
    "criss-cross": [
        ("o", [], []),
        ("a1", ["o"], []),
        ("b1", ["o"], []),
        ("m1", ["a1", "b1"], []),
        ("m2", ["b1", "a1"], []),
        ("t", ["m1", "m2"], ["main"]),
    ],
    "orphan": [
        ("a", [], []),
        ("b", ["a"], ["main"]),
        ("o1", [], []),
        ("o2", ["o1"], ["orphan"]),
        ("m", ["b", "o2"], ["merged"]),
    ],
}


def test_synthetic_histories_in_real_repos(make_repo) -> None:  # type: ignore[no-untyped-def]
    for name, spec in HISTORIES.items():
        root = make_repo(name)
        oids = make_history(root, spec)
        repo = open_repo(root)
        for order in ("topo", "date"):
            rows = run(stream_rows(repo, order=order, portion=2))
            assert {r.oid for r in rows} == set(oids.values()), name
            by = {r.oid: i for i, r in enumerate(rows)}
            for r in rows:  # children before parents, in both orders
                assert all(by[p] > by[r.oid] for p in r.parents), (name, order)
            for cap in (1, 2, 24):
                graphs = layout(rows, cap)
                check_invariants(rows, graphs, cap)
                gl = GraphLayout(cap)
                assert [g for r in rows for g in gl.feed([r])] == graphs


def test_path_filter_rewrites_parents(make_repo) -> None:  # type: ignore[no-untyped-def]
    from git_helpers import commit_all, write

    root = make_repo("pathf")
    write(root / "a.txt", "1\n")
    c1 = commit_all(root, "touch a 1")
    write(root / "b.txt", "x\n")
    commit_all(root, "touch b only")
    write(root / "c.txt", "x\n")
    commit_all(root, "touch c only")
    write(root / "a.txt", "2\n")
    c4 = commit_all(root, "touch a 2")
    repo = open_repo(root)
    rows = run(stream_rows(repo, filters=LogFilters(paths=("a.txt",))))
    assert [r.subject for r in rows] == ["touch a 2", "touch a 1"]
    assert rows[0].parents == (c1,) and rows[0].oid == c4  # the parent skips the other commits
    graphs = layout(rows)
    assert [g.col for g in graphs] == [0, 0] and graphs[1].top
    plain = run(stream_rows(repo, filters=LogFilters()))
    assert len(plain) == 4


def test_octopus_in_a_real_repo(make_repo) -> None:  # type: ignore[no-untyped-def]
    root = make_repo("octo")
    make_history(root, HISTORIES["octopus"])
    rows = run(stream_rows(open_repo(root)))
    g = layout(rows)
    octo = g[[r.subject for r in rows].index("o")]
    assert [s.kind for s in octo.own] == [STRAIGHT, BRANCH_OUT, BRANCH_OUT] and octo.col == 0
    assert len(rows[0].parents) == 3
    check_invariants(rows, g, 24)


def test_more_tips_than_columns_in_a_real_repo(make_repo) -> None:  # type: ignore[no-untyped-def]
    root = make_repo("tips")
    spec: Spec = [(f"p{i}", [], []) for i in range(8)]
    spec += [(f"t{i}", [f"p{i}"], [f"b{i}"]) for i in range(8)]
    make_history(root, spec)
    rows = run(stream_rows(open_repo(root), order="date"))  # all tips first, then their parents
    assert [r.subject[0] for r in rows] == ["t"] * 8 + ["p"] * 8
    for cap in (1, 3):
        gl = GraphLayout(cap)
        g = gl.feed(rows)
        check_invariants(rows, g, cap)
        assert all(r.col < cap for r in g)
        assert sum(r.stub_in for r in g) == gl.collapses and gl.open_lanes == 0
    assert gl.collapses > 0
