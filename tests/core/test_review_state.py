"""The reviewed state's pure model (``core/review/state.py``): the hunk key, mark / unmark,
counts, pruning, the age and size caps, the file form."""

from __future__ import annotations

import pytest

from untitled3000.core.review import state as rs
from untitled3000.core.review.state import Mark, ReviewState, hunk_key, is_key

DAY = 86400


def test_key_has_the_documented_shape() -> None:
    k = hunk_key("src/a.py", ["old"], ["new"])
    assert is_key(k) and len(k) == rs.KEY_LENGTH
    assert not is_key("xyz") and not is_key(k.upper())


def test_key_ignores_line_numbers_and_context_but_not_content() -> None:
    base = hunk_key("a.py", ["x = 1"], ["x = 2"])
    assert hunk_key("a.py", ["x = 1"], ["x = 2"]) == base
    assert hunk_key("a.py", ["x = 1"], ["x = 3"]) != base  # a changed hunk: a new key
    assert hunk_key("a.py", ["x = 0"], ["x = 2"]) != base
    assert hunk_key("b.py", ["x = 1"], ["x = 2"]) != base  # another file


def test_key_path_is_project_relative_with_slashes() -> None:
    assert hunk_key(r"src\a.py", [], ["x"]) == hunk_key("src/a.py", [], ["x"])
    assert hunk_key("./src/a.py", [], ["x"]) == hunk_key("src/a.py", [], ["x"])


def test_key_is_unambiguous() -> None:
    # moving a line from "removed" to "added", or joining / splitting lines, changes the key
    assert hunk_key("a", ["x"], []) != hunk_key("a", [], ["x"])
    assert hunk_key("a", ["x", "y"], []) != hunk_key("a", ["xy"], [])
    assert hunk_key("a", ["x\ny"], []) != hunk_key("a", ["x", "y"], [])
    assert hunk_key("a", ["1:x"], []) != hunk_key("a", ["x"], [])
    assert hunk_key("ab", [], ["c"]) != hunk_key("a", [], ["bc"])


def test_key_survives_lone_surrogates() -> None:
    assert is_key(hunk_key("a", ["\ud800"], []))


def test_mark_unmark_and_counts() -> None:
    st = ReviewState()
    a, b, c = (hunk_key("f", [], [x]) for x in "abc")
    assert st.mark(a, "f", 100) and st.mark(b, "f", 100)
    assert not st.mark(a, "f", 200)  # already marked
    assert st.count([a, b, c, a]) == 3  # per occurrence
    assert st.is_marked(a) and c not in st and len(st) == 2
    assert st.keys_of("f") == [a, b]
    assert st.unmark(a) and not st.unmark(a)
    assert st.count([a, b, c]) == 1
    assert st.mark_all([a, b, c], "f", 300) == 2 and st.unmark_all([a, b, c]) == 3
    assert len(st) == 0


def test_dirty_flag() -> None:
    st = ReviewState()
    assert not st.dirty
    st.unmark("0" * 32)
    assert not st.dirty  # nothing changed
    st.mark("0" * 32, "f", 1)
    assert st.dirty


def test_prune_drops_keys_missing_from_the_live_set() -> None:
    st = ReviewState()
    keys = [hunk_key("f", [], [str(i)]) for i in range(5)]
    st.mark_all(keys, "f", 1)
    assert st.prune(set(keys[:2])) == 3
    assert list(st) == keys[:2]
    assert st.prune(set(keys)) == 0


def test_age_cap() -> None:
    st = ReviewState({"a" * 32: Mark(0, "f"), "b" * 32: Mark(100 * DAY, "f")})
    assert st.prune_age(100 * DAY + 5, max_age_days=90) == 1
    assert list(st) == ["b" * 32]


def test_seen_keeps_a_used_mark_alive_without_touching_fresh_ones() -> None:
    a, b = "a" * 32, "b" * 32
    st = ReviewState({a: Mark(0, "f"), b: Mark(5 * DAY, "f")})
    now = 5 * DAY + 10
    assert st.seen([a, b, "c" * 32], now) == 1  # b is fresh, c is not marked
    assert st.get(a) == Mark(now, "f") and st.get(b) == Mark(5 * DAY, "f")
    assert st.prune_age(now + 80 * DAY, 90) == 0


def test_size_cap_drops_the_oldest() -> None:
    st = ReviewState({f"{i:032x}": Mark(i, "f") for i in range(10)})
    assert st.cap(4) == 6
    assert list(st) == [f"{i:032x}" for i in range(6, 10)]
    assert st.cap(4) == 0


def test_json_round_trip() -> None:
    k = hunk_key("a/b.py", ["x"], ["y"])
    st = ReviewState()
    st.mark(k, "a\\b.py", 1234.9)
    data = st.to_json()
    assert data == {"version": 1, "hunks": {k: {"t": 1234, "p": "a/b.py"}}}
    back = ReviewState.from_json(data)
    assert back is not None and back.get(k) == Mark(1234, "a/b.py")


@pytest.mark.parametrize(
    "data",
    [None, [], "x", {}, {"version": 2, "hunks": {}}, {"version": 1}, {"version": 1, "hunks": []}],
)
def test_from_json_refuses_foreign_data(data: object) -> None:
    assert ReviewState.from_json(data) is None


def test_from_json_skips_bad_entries() -> None:
    good = "a" * 32
    data = {
        "version": 1,
        "hunks": {
            good: {"t": 5, "p": "f"},
            "short": {"t": 5},
            "b" * 32: {"t": "x"},
            "c" * 32: {"t": True},
            "d" * 32: {"t": -1},
            "e" * 32: "nope",
            "F" * 32: {"t": 1},
            "f" * 32: {"t": 1, "p": 7},
        },
    }
    st = ReviewState.from_json(data)
    assert st is not None
    assert set(st) == {good, "f" * 32}
    assert st.get("f" * 32) == Mark(1, "")


def test_reviewed_count() -> None:
    st = ReviewState({"a" * 32: Mark(1)})
    assert rs.reviewed_count(st, ["a" * 32, "b" * 32]) == (1, 2)
