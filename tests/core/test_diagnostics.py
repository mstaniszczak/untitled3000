from __future__ import annotations

import sys
from typing import Any

import pytest

from untitled3000.core.diagnostics import (
    Diagnostic,
    DiagnosticStore,
    Severity,
    SeverityCounts,
    from_lsp,
    shift_span,
)
from untitled3000.core.textpos import Pos, Span


def r(l1: int, c1: int, l2: int, c2: int) -> dict[str, Any]:
    return {"start": {"line": l1, "character": c1}, "end": {"line": l2, "character": c2}}


def lsp(line: int, col: int, msg: str = "m", sev: int | None = 1, **kw: Any) -> dict[str, Any]:
    d: dict[str, Any] = {"range": r(line, col, line, col + 2), "message": msg, **kw}
    if sev is not None:
        d["severity"] = sev
    return d


A = "file:///C:/proj/a.py"
B = "file:///C:/proj/b.py"
C = "file:///C:/proj/sub/c.py"


def test_from_lsp_full() -> None:
    d = from_lsp(
        {
            "range": r(1, 2, 1, 6),
            "message": "Unused 'zażółć' 😀",
            "code": "reportUnused",
            "codeDescription": {"href": "https://x/y"},
            "source": "Pyright",
            "tags": [1, 2],
            "relatedInformation": [
                {"location": {"uri": B, "range": r(0, 0, 0, 1)}, "message": "here"}
            ],
            "data": {"k": 1},
        },
        "basedpyright",
    )
    assert d.severity is Severity.ERROR  # missing -> error
    assert d.range == Span(Pos(1, 2), Pos(1, 6))
    assert d.code == "reportUnused" and d.code_href == "https://x/y"
    assert d.unnecessary and d.deprecated
    assert d.related[0].uri == B and d.related[0].message == "here"
    assert d.server == "basedpyright" and d.raw["data"] == {"k": 1}
    assert from_lsp(lsp(0, 0, code=123)).code_text == "123"
    assert from_lsp(lsp(0, 0, sev=9)).severity is Severity.ERROR
    hash(d)  # raw excluded from hashing


def test_set_replaces_per_server_and_merges_sorted() -> None:
    st = DiagnosticStore()
    st.set(A, "pyright", [lsp(5, 0, "p5"), lsp(1, 0, "p1", sev=2)], version=3)
    st.set(A, "ruff", [lsp(1, 0, "r1", sev=1), lsp(3, 0, "r3")])
    assert [d.message for d in st.get(A)] == ["r1", "p1", "r3", "p5"]
    assert st.version(A, "pyright") == 3 and st.version(A, "ruff") is None
    assert st.servers(A) == ["pyright", "ruff"]
    st.set(A, "pyright", [lsp(0, 0, "new")])
    assert [d.message for d in st.get(A)] == ["new", "r1", "r3"]
    assert st.counts(A) == SeverityCounts(errors=3)


def test_change_notifications() -> None:
    st = DiagnosticStore()
    seen: list[frozenset[str]] = []
    sub = st.subscribe(seen.append)
    assert st.set(A, "s", [lsp(0, 0)]) == {A}
    assert st.set(A, "s", [lsp(0, 0)]) == frozenset()  # unchanged -> no event
    assert st.set(B, "s", []) == frozenset()  # clearing nothing
    st.set(B, "s", [lsp(0, 0)])
    st.set(B, "t", [lsp(1, 0)])
    assert st.clear_server("s") == {A, B}
    assert st.uris() == [B]
    assert st.clear_uri(B) == {B}
    assert len(st) == 0
    sub.dispose()
    st.set(A, "s", [lsp(0, 0)])
    assert seen == [{A}, {B}, {B}, {A, B}, {B}]
    assert st.clear() == {A}


@pytest.mark.skipif(sys.platform != "win32", reason="Windows path semantics")
def test_uri_spellings_are_one_file() -> None:
    st = DiagnosticStore()
    st.set("file:///c%3A/proj/a.py", "s", [lsp(0, 0)])
    st.set("file:///C:/proj/a.py", "t", [lsp(1, 0)])
    assert len(st.get("file:///C:/Proj/A.py")) == 2
    assert st.uris() == ["file:///C:/proj/a.py"]  # latest spelling wins


def test_counts_and_problems() -> None:
    st = DiagnosticStore()
    st.set(B, "s", [lsp(2, 4, "b-w", sev=2), lsp(0, 0, "b-e")])
    st.set(A, "s", [lsp(3, 0, "a-h", sev=4), lsp(1, 1, "a-i", sev=3, source="ruff", code="F401")])
    assert st.counts() == SeverityCounts(1, 1, 1, 1)
    assert st.counts().total == 4
    rows = st.problems()
    assert [x.message for x in rows] == ["a-i", "a-h", "b-e", "b-w"]
    assert rows[0].path.endswith("a.py") and rows[0].line == 1 and rows[0].col == 1
    assert rows[0].source == "ruff" and rows[0].code == "F401"
    only = st.problems({Severity.ERROR, Severity.WARNING})
    assert [x.message for x in only] == ["b-e", "b-w"]


def test_at_and_navigation_wraps() -> None:
    st = DiagnosticStore()
    st.set(A, "s", [lsp(1, 0, "one"), lsp(4, 4, "two", sev=2), lsp(4, 4, "two-e"), lsp(9, 0, "z")])
    assert [d.message for d in st.at(A, Pos(4, 5))] == ["two-e", "two"]
    assert st.at(A, Pos(4, 7)) == []
    assert st.next_after(A, Pos(0, 0)).message == "one"  # type: ignore[union-attr]
    assert st.next_after(A, Pos(1, 0)).message in ("two", "two-e")  # type: ignore[union-attr]
    assert st.next_after(A, Pos(9, 0)).message == "one"  # type: ignore[union-attr]
    assert st.next_after(A, Pos(9, 0), wrap=False) is None
    assert st.prev_before(A, Pos(9, 0)).message in ("two", "two-e")  # type: ignore[union-attr]
    assert st.prev_before(A, Pos(1, 0)).message == "z"  # type: ignore[union-attr]
    assert st.prev_before(A, Pos(1, 0), wrap=False) is None
    assert st.next_after(B, Pos(0, 0)) is None


def test_workspace_navigation() -> None:
    st = DiagnosticStore()
    st.set(A, "s", [lsp(1, 0, "a1"), lsp(5, 0, "a5")])
    st.set(C, "s", [lsp(2, 0, "c2")])
    st.set(B, "s", [lsp(0, 0, "b0"), lsp(7, 0, "b7")])
    nxt = st.next_in_workspace(A, Pos(5, 0))
    assert nxt is not None and nxt[0] == B and nxt[1].message == "b0"
    nxt = st.next_in_workspace(C, Pos(3, 0))
    assert nxt is not None and nxt[0] == A and nxt[1].message == "a1"  # wraps
    prv = st.prev_in_workspace(B, Pos(0, 0))
    assert prv is not None and prv[0] == A and prv[1].message == "a5"
    nxt = st.next_in_workspace(A, Pos(0, 0))
    assert nxt is not None and nxt[1].message == "a1"
    # current file without diagnostics: placed by path
    nxt = st.next_in_workspace("file:///C:/proj/aa.py", Pos(0, 0))
    assert nxt is not None and nxt[0] == B
    prv = st.prev_in_workspace("file:///C:/proj/aa.py", Pos(0, 0))
    assert prv is not None and prv[0] == A and prv[1].message == "a5"
    only = DiagnosticStore()
    only.set(A, "s", [lsp(1, 0, "a1")])
    nxt = only.next_in_workspace(A, Pos(3, 0))
    assert nxt is not None and nxt[0] == A and nxt[1].message == "a1"
    assert DiagnosticStore().next_in_workspace(A, Pos(0, 0)) is None


S = Span(Pos(2, 4), Pos(2, 8))


@pytest.mark.parametrize(
    ("start", "old_end", "new_end", "expected"),
    [
        # insertion before on the same line moves both ends
        (Pos(2, 0), Pos(2, 0), Pos(2, 3), Span(Pos(2, 7), Pos(2, 11))),
        # insertion at the start moves the range; at the end it does not grow
        (Pos(2, 4), Pos(2, 4), Pos(2, 5), Span(Pos(2, 5), Pos(2, 9))),
        (Pos(2, 8), Pos(2, 8), Pos(2, 9), S),
        # newline inserted on an earlier line
        (Pos(0, 3), Pos(0, 3), Pos(1, 0), Span(Pos(3, 4), Pos(3, 8))),
        # line joined above: line 1 deleted entirely (1,0)-(2,0)
        (Pos(1, 0), Pos(2, 0), Pos(1, 0), Span(Pos(1, 4), Pos(1, 8))),
        # newline inserted before the range on its line
        (Pos(2, 2), Pos(2, 2), Pos(3, 0), Span(Pos(3, 2), Pos(3, 6))),
        # deletion covering the start collapses it to the edit start
        (Pos(2, 2), Pos(2, 6), Pos(2, 2), Span(Pos(2, 2), Pos(2, 4))),
        # whole range deleted -> empty at the edit start
        (Pos(2, 0), Pos(3, 0), Pos(2, 0), Span(Pos(2, 0), Pos(2, 0))),
        # edit inside the range grows/shrinks its end
        (Pos(2, 5), Pos(2, 5), Pos(2, 7), Span(Pos(2, 4), Pos(2, 10))),
        # edit after the range: untouched
        (Pos(5, 0), Pos(6, 0), Pos(5, 0), S),
    ],
)
def test_shift_span(start: Pos, old_end: Pos, new_end: Pos, expected: Span) -> None:
    assert shift_span(S, start, old_end, new_end) == expected


def test_store_shift_with_multibyte_text() -> None:
    st = DiagnosticStore()
    st.set(A, "s", [{"range": r(0, 6, 0, 9), "message": "x"}])
    seen: list[frozenset[str]] = []
    st.subscribe(seen.append)
    assert st.shift(A, Pos(0, 0), "", "ż😀") == {A}  # 2 + 4 bytes
    assert st.get(A)[0].range == Span(Pos(0, 12), Pos(0, 15))
    assert st.shift(A, Pos(0, 0), "ż😀", "") == {A}
    assert st.get(A)[0].range == Span(Pos(0, 6), Pos(0, 9))
    assert st.shift(A, Pos(4, 0), "a", "b") == frozenset()  # after: no change
    assert st.shift(B, Pos(0, 0), "", "x") == frozenset()
    assert len(seen) == 2
    d = st.get(A)[0]
    assert isinstance(d, Diagnostic) and d.raw["range"] == r(0, 6, 0, 9)


def test_merged_store_walks_every_store() -> None:
    lsp, plugins = DiagnosticStore(), DiagnosticStore()

    def d(line: int, server: str) -> Diagnostic:
        return Diagnostic(Span(Pos(line, 0), Pos(line, 1)), "m", Severity.ERROR, server=server)

    lsp.set("file:///a.py", "pyright", [d(5, "pyright")])
    plugins.set("file:///a.py", "plugin:x/lint", [d(2, "plugin:x/lint")])
    plugins.set("untitled:7", "plugin:x/lint", [d(0, "plugin:x/lint")])
    m = DiagnosticStore.merged([lsp, plugins])
    assert [x.range.start.line for x in m.get("file:///a.py")] == [2, 5]
    assert m.next_after("file:///a.py", Pos(2, 0)) == d(5, "pyright")
    assert m.servers("file:///a.py") == ["0:pyright", "1:plugin:x/lint"]
    assert m.counts().errors == 3
    assert len(lsp) == 1 and len(plugins) == 2  # the sources are untouched


def _brute_counts(store: DiagnosticStore) -> SeverityCounts:
    return sum((SeverityCounts.of(store.get(u)) for u in store.uris()), SeverityCounts())


@pytest.mark.parametrize("seed", range(10))
def test_running_counts_match_a_full_recount(seed: int) -> None:
    """The workspace counts are kept up to date, not summed per call (review W-10)."""
    import random

    rng = random.Random(seed)
    store = DiagnosticStore()
    uris = [f"file:///c:/p/f{i}.py" for i in range(6)]
    for _ in range(300):
        uri = rng.choice(uris)
        k = rng.random()
        if k < 0.6:
            diags = [
                lsp(rng.randrange(5), rng.randrange(5), sev=rng.choice([1, 2, 3, 4, None]))
                for _ in range(rng.randrange(4))
            ]
            store.set(uri, rng.choice(["a", "b"]), diags)
        elif k < 0.75:
            store.shift(uri, Pos(rng.randrange(4), 0), "", "x\n")
        elif k < 0.85:
            store.clear_server(rng.choice(["a", "b"]))
        elif k < 0.95:
            store.clear_uri(uri)
        else:
            store.clear()
        assert store.counts() == _brute_counts(store)
        assert store.counts(uri) == SeverityCounts.of(store.get(uri))


def test_speed_status_counts_during_a_workspace_publish() -> None:
    """2000 files x 20 diagnostics, counted after every publish like the status field:
    2.1 s when every count summed all files, ~0.1 s with running totals."""
    import time

    store = DiagnosticStore()
    seen: list[SeverityCounts] = []
    store.subscribe(lambda _uris: seen.append(store.counts()))
    diags = [lsp(i, 0, sev=1 + i % 4) for i in range(20)]
    t = time.perf_counter()
    for f in range(2000):
        store.set(f"file:///c:/p/f{f}.py", "pyright", diags)
    assert store.counts() == SeverityCounts(10_000, 10_000, 10_000, 10_000)
    assert time.perf_counter() - t < 1.0


def test_published_remembers_empty_publishes_and_their_version() -> None:
    store = DiagnosticStore()
    uri = "file:///c:/p/a.py"
    assert store.published(uri) == {}
    store.set(uri, "ruff", [lsp(1, 0)], 3)
    store.set(uri, "pyright", [], 4)  # looked, found nothing: the entry is dropped, the fact stays
    assert store.published(uri) == {"ruff": 3, "pyright": 4}
    assert len(store) == 1 and set(store.published_all()) == {next(iter(store.snapshot()))}
    store.set(uri, "pyright", [lsp(2, 0)], None)
    assert store.published(uri)["pyright"] is None
    store.clear_server("ruff")
    assert set(store.published(uri)) == {"pyright"}
    store.clear_uri(uri)
    assert store.published(uri) == {}
    store.set(uri, "ruff", [], 1)
    store.clear()
    assert store.published_all() == {}
