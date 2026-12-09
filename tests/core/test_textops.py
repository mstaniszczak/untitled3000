from __future__ import annotations

from untitled3000.core.textops import (
    join_lines,
    toggle_block_comment,
    toggle_line_comments,
    trailing_whitespace_ranges,
)


def test_comment_aligns_at_min_indent_and_skips_blank() -> None:
    lines = ["    if x:", "        y = 1", "", "    z = 2"]
    assert toggle_line_comments(lines, "#") == [
        "    # if x:",
        "    #     y = 1",
        "",
        "    # z = 2",
    ]


def test_uncomment_when_all_commented() -> None:
    lines = ["    # if x:", "    #     y = 1", "", "#z"]
    assert toggle_line_comments(lines, "#") == ["    if x:", "        y = 1", "", "z"]


def test_mixed_block_gets_commented() -> None:
    assert toggle_line_comments(["# a", "b"], "#") == ["# # a", "# b"]


def test_roundtrip() -> None:
    lines = ["def f():", "    return 1", "", "\tx = 2"]
    assert toggle_line_comments(toggle_line_comments(lines, "//"), "//") == lines


def test_only_blank_lines_unchanged() -> None:
    assert toggle_line_comments(["", "  "], "#") == ["", "  "]


def test_block_comment_wrap_unwrap() -> None:
    assert toggle_block_comment("a = 1", "/*", "*/") == "/* a = 1 */"
    assert toggle_block_comment("/* a = 1 */", "/*", "*/") == "a = 1"
    assert toggle_block_comment("  <!--x-->  ", "<!--", "-->") == "  x  "


def test_trailing_whitespace_ranges() -> None:
    data = b"a  \r\nb\t\nc \rd  "
    assert trailing_whitespace_ranges(data) == [(1, 3), (6, 7), (9, 10), (12, 14)]
    assert trailing_whitespace_ranges(b"clean\nlines\n") == []
    assert trailing_whitespace_ranges(b"") == []
    assert trailing_whitespace_ranges("ż  \n".encode()) == [(2, 4)]


def test_join_lines() -> None:
    assert join_lines("foo(  ", "    bar)") == "foo( bar)"
    assert join_lines("", "  x") == "x"
    assert join_lines("x", "") == "x"


def test_take_chunks_joins_only_what_it_sends() -> None:
    """W-22: a flush sends MAX_FLUSH characters without joining the whole backlog."""
    from untitled3000.core.textops import take_chunks

    assert take_chunks(["ab", "cd", "ef"], 3) == ("abc", ["d", "ef"])
    assert take_chunks(["ab", "cd"], 4) == ("abcd", [])
    assert take_chunks(["ab"], 10) == ("ab", [])
    assert take_chunks([], 10) == ("", [])
    emoji = chr(0x1F600)  # one character in a Python str
    assert take_chunks(["a" + emoji + "b"], 2) == ("a" + emoji, ["b"])
    high, low = (
        chr(0xD83D),
        chr(0xDE00),
    )  # a surrogate pair (as text from the PTY decoder may carry)
    assert take_chunks(["a" + high + low + "b"], 2) == ("a", [high + low + "b"])  # never split
    backlog = ["x" * 1000] * 10_000  # 10 MB queued: the rest stays as it was
    text, rest = take_chunks(backlog, 512 * 1024)
    assert len(text) == 512 * 1024 and sum(map(len, rest)) == 10_000_000 - 512 * 1024
    assert rest[1:] == backlog[525:]


def _old_trailing_whitespace_ranges(data: bytes) -> list[tuple[int, int]]:
    out: list[tuple[int, int]] = []
    i, n = 0, len(data)
    while i <= n:
        j = i
        while j < n and data[j] not in (0x0A, 0x0D):
            j += 1
        k = j
        while k > i and data[k - 1] in (0x20, 0x09):
            k -= 1
        if k < j:
            out.append((k, j))
        if j >= n:
            break
        i = j + 2 if data[j] == 0x0D and j + 1 < n and data[j + 1] == 0x0A else j + 1
    return out


def test_trailing_whitespace_ranges_match_the_reference_loop() -> None:
    import random

    rng = random.Random(7)
    for _ in range(3000):
        data = bytes(rng.choice(b" \t\r\nab") for _ in range(rng.randint(0, 24)))
        assert trailing_whitespace_ranges(data) == _old_trailing_whitespace_ranges(data), data


def test_trailing_whitespace_ranges_hostile_input_is_linear() -> None:
    data = b" " * 200_000 + b"x" + b"\t " * 100_000
    assert trailing_whitespace_ranges(data) == [(200_001, 400_001)]
