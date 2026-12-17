from __future__ import annotations

import random

import pytest

from untitled3000.core.multi_edit import OverlapError, diff_edit, plan_edits


def apply_bytes(text: str, edits: list[tuple[int, int, str]]) -> bytes:
    data = text.encode()
    for start, end, rep in plan_edits(edits).steps:
        data = data[:start] + rep.encode() + data[end:]
    return data


def apply(text: str, edits: list[tuple[int, int, str]]) -> str:
    return apply_bytes(text, edits).decode()


def test_steps_run_from_the_end_backwards() -> None:
    plan = plan_edits([(0, 1, "X"), (4, 5, "YY"), (2, 2, "-")])
    assert plan.steps == ((4, 5, "YY"), (2, 2, "-"), (0, 1, "X"))
    assert apply("abcde", [(0, 1, "X"), (4, 5, "YY"), (2, 2, "-")]) == "Xb-cdYY"


def test_no_edits_leave_selections_alone() -> None:
    plan = plan_edits([], [(3, 1)])
    assert plan.steps == ()
    assert plan.selections == ((3, 1),)


def test_overlap_is_an_error() -> None:
    with pytest.raises(OverlapError):
        plan_edits([(0, 5, ""), (3, 6, "x")])
    with pytest.raises(OverlapError):
        plan_edits([(0, 5, ""), (2, 2, "x")])  # an insertion inside a replaced range
    with pytest.raises(OverlapError):
        plan_edits([(2, 4, "a"), (2, 4, "b")])


def test_touching_edits_and_same_position_insertions_are_fine() -> None:
    assert apply("abcd", [(0, 2, "X"), (2, 4, "Y")]) == "XY"
    assert apply("ab", [(1, 1, "1"), (1, 1, "2")]) == "a12b"  # given order kept
    assert apply("ab", [(1, 1, "1"), (1, 2, "Z")]) == "a1Z"


def test_bad_range_is_a_value_error() -> None:
    with pytest.raises(ValueError):
        plan_edits([(3, 1, "")])
    with pytest.raises(ValueError):
        plan_edits([(-1, 1, "")])


def test_selection_remap_rules() -> None:
    # "0123456789": replace [2,4) by "ABCDE" (+3) and insert "zz" at 6 (+2)
    edits = [(2, 4, "ABCDE"), (6, 6, "zz")]
    sels = [(0, 1), (2, 3), (3, 3), (4, 5), (6, 7), (9, 10)]
    got = plan_edits(edits, sels).selections
    assert got == (
        (0, 1),  # before the edits
        (2, 7),  # start of a replaced range stays; inside moves to the end of the replacement
        (7, 7),  # strictly inside: end of the replacement
        (7, 8),  # end of a replaced range: end of the replacement
        (11, 12),  # at an insertion: after the inserted text
        (14, 15),  # after both
    )


def test_selection_direction_is_kept() -> None:
    assert plan_edits([(0, 0, "ab")], [(5, 2)]).selections == ((7, 4),)


def test_utf8_lengths_count_bytes() -> None:
    # "ż" is two bytes; "ZZ" is two bytes: no change in length, "ß" -> "SS" likewise
    assert plan_edits([(0, 2, "Ż"), (3, 3, "ą")], [(4, 4)]).selections == ((6, 6),)


def test_diff_edit() -> None:
    assert diff_edit("abc", "abc") is None
    assert diff_edit("    x", "    # x") == (4, 4, "# ")
    assert diff_edit("    # x", "    x") == (4, 6, "")
    assert diff_edit("żółw", "żółwie") == (len("żółw".encode()), len("żółw".encode()), "ie")
    assert diff_edit("ab", "") == (0, 2, "")


def _naive_pos(text: str, edits: list[tuple[int, int, str]], p: int) -> int:
    """Reference: apply the edits one by one with positions tracked step by step."""
    order = sorted(edits, key=lambda e: e[:2])
    shift = 0
    for start, end, rep in order:
        n = len(rep.encode())
        if p < start or (p == start and end > start):
            break
        if p >= end:
            shift += n - (end - start)
        else:
            return start + shift + n
    return p + shift


def test_random_edits_match_a_naive_reference() -> None:
    rng = random.Random(7)
    for _ in range(300):
        text = "".join(rng.choice("ab żó\n") for _ in range(rng.randint(0, 30)))
        size = len(text.encode())
        cuts = sorted(rng.randint(0, size) for _ in range(rng.randint(0, 8)))
        edits = []
        for i in range(0, len(cuts) - 1, 2):
            rep = "".join(rng.choice("xyż") for _ in range(rng.randint(0, 3)))
            edits.append((cuts[i], cuts[i + 1], rep))
        rng.shuffle(edits)
        sels = [(rng.randint(0, size), rng.randint(0, size)) for _ in range(5)]
        plan = plan_edits(edits, sels)
        expect = text.encode()
        for start, end, rep in reversed(sorted(edits, key=lambda e: e[:2])):
            expect = expect[:start] + rep.encode() + expect[end:]
        assert apply_bytes(text, edits) == expect
        for (a, c), (na, nc) in zip(sels, plan.selections, strict=True):
            assert (na, nc) == (_naive_pos(text, edits, a), _naive_pos(text, edits, c))


def test_speed_many_edits_stay_linear() -> None:
    import time

    n = 200_000
    edits = [(i * 3, i * 3 + 1, "xx") for i in range(n)]
    sels = [(i * 3 + 1, i * 3 + 2) for i in range(n)]
    t0 = time.perf_counter()
    plan = plan_edits(edits, sels)
    assert time.perf_counter() - t0 < 5.0
    assert plan.selections[5] == (5 * 3 + 1 + 5 + 1, 5 * 3 + 2 + 5 + 1)


def test_fold_ranges_unions_overlapping_and_nested_ranges() -> None:
    from untitled3000.core.multi_edit import fold_ranges

    assert fold_ranges([]) == []
    assert fold_ranges([(5, 9), (0, 5), (12, 12)]) == [(0, 5), (5, 9), (12, 12)]  # touching apart
    assert fold_ranges([(0, 5), (1, 4)]) == [(0, 5)]  # nested
    assert fold_ranges([(2, 5), (4, 7)]) == [(2, 7)]  # partly overlapping
    assert fold_ranges([(4, 7), (0, 3), (2, 5), (6, 6)]) == [(0, 7)]


# -- what the LSP and Replace-All callers hand over ---------------------------------------------


def lsp_apply(text: str, edits: list[dict]) -> str:
    """Apply LSP edits the way ``apply_replacements`` does: ``to_replacements`` gives a
    descending list, which is handed over reversed (ascending) to the helper."""
    from untitled3000.core.text_edits import LineIndex, to_replacements

    reps = to_replacements(LineIndex(text), edits)
    return apply(text, list(reversed(reps)))


def _lsp(sl: int, sc: int, el: int, ec: int, new: str) -> dict:
    return {
        "range": {"start": {"line": sl, "character": sc}, "end": {"line": el, "character": ec}},
        "newText": new,
    }


def test_lsp_edits_out_of_order() -> None:
    edits = [_lsp(2, 0, 2, 1, "C"), _lsp(0, 0, 0, 1, "A"), _lsp(1, 0, 1, 1, "B")]
    assert lsp_apply("a\nb\nc", edits) == "A\nB\nC"


def test_lsp_insertions_at_one_position_keep_the_listed_order() -> None:
    edits = [_lsp(0, 1, 0, 1, "1"), _lsp(0, 1, 0, 1, "2"), _lsp(0, 1, 0, 1, "3")]
    assert lsp_apply("ab", edits) == "a123b"


def test_lsp_overlapping_edits_are_refused_before_the_helper() -> None:
    from untitled3000.core.text_edits import LineIndex, OverlappingEditsError, to_replacements

    with pytest.raises(OverlappingEditsError):
        to_replacements(LineIndex("abcdef"), [_lsp(0, 0, 0, 4, "x"), _lsp(0, 2, 0, 5, "y")])


def test_lsp_edit_at_the_end_of_the_document() -> None:
    assert lsp_apply("abc\n", [_lsp(1, 0, 1, 0, "tail")]) == "abc\ntail"
    assert lsp_apply("abc", [_lsp(0, 3, 0, 3, "!")]) == "abc!"


def test_lsp_edits_in_a_crlf_document() -> None:
    edits = [_lsp(1, 0, 1, 1, "B\r\nB2"), _lsp(0, 0, 0, 1, "A")]
    assert lsp_apply("a\r\nb\r\nc", edits) == "A\r\nB\r\nB2\r\nc"


def test_lsp_edits_with_multibyte_characters() -> None:
    # server columns here are UTF-8 bytes (the helper's unit): "ż", "ó" are 2 bytes, the emoji 4
    text = "żółw\n😀x"
    edits = [_lsp(0, 2, 0, 4, "O"), _lsp(1, 4, 1, 5, "Y")]
    assert lsp_apply(text, edits) == "żOłw\n😀Y"


def test_replace_all_style_ascending_edits_match_a_str_replacement() -> None:
    from untitled3000.core.minimal_edit import minimal_edits, to_utf8

    old = "one\r\ntwo ł\r\nthree 😀\r\n"
    new = "one\r\nTWO ł\r\nthree 😀 !\r\nfour"
    assert apply(old, to_utf8(old, minimal_edits(old, new))) == new


# -- the checks of the plugin API's View.apply_edits ---------------------------------------------


def test_check_edits_accepts_good_edits_and_any_iterable() -> None:
    from untitled3000.core.multi_edit import check_edits

    assert check_edits(((0, 1, "x"), (3, 3, ""), (2, 3, "y")), 3) == [
        (0, 1, "x"),
        (3, 3, ""),
        (2, 3, "y"),
    ]
    assert check_edits([], 0) == []


@pytest.mark.parametrize("bad", [(1.0, 2, "x"), (True, 2, "x"), (0, "2", "x"), (None, 1, "x")])
def test_check_edits_type_errors(bad: tuple) -> None:
    from untitled3000.core.multi_edit import check_edits

    with pytest.raises(TypeError):
        check_edits([bad], 5)


def test_check_edits_text_must_be_str() -> None:
    from untitled3000.core.multi_edit import check_edits

    with pytest.raises(TypeError):
        check_edits([(0, 1, b"x")], 5)  # type: ignore[list-item]


@pytest.mark.parametrize("bad", [(-1, 1, "x"), (3, 2, "x"), (0, 6, "x"), (6, 6, "x")])
def test_check_edits_value_errors(bad: tuple) -> None:
    from untitled3000.core.multi_edit import check_edits

    with pytest.raises(ValueError):
        check_edits([bad], 5)


def test_check_positions_and_length_after() -> None:
    from untitled3000.core.multi_edit import check_positions, length_after

    assert check_positions([(0, 5), (5, 2)], 5) == [(0, 5), (5, 2)]
    for bad in [(0, 6), (-1, 0)]:
        with pytest.raises(ValueError):
            check_positions([bad], 5)
    for bad in [(True, 0), (0.5, 1)]:
        with pytest.raises(TypeError):
            check_positions([bad], 5)  # type: ignore[list-item]
    assert length_after(5, [(0, 3, "ab"), (5, 5, "xyz")]) == 5 - 1 + 3
