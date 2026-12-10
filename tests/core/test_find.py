from __future__ import annotations

import random
import time

import pytest

from untitled3000.core import find
from untitled3000.core.find import (
    MAX_MATCHES,
    FindError,
    FindQuery,
    FindTimeout,
    Match,
    expand_replacement,
    find_all,
    next_match,
    replace_all,
)

TEXT = "Żółw foo FOO foobar\nżółw foo_x foo"


def spans(ms) -> list[tuple[int, int]]:
    return [(m.start, m.end) for m in ms]


def b(s: str) -> int:
    return len(s.encode())


def test_literal_case_insensitive_byte_offsets() -> None:
    ms = find_all(TEXT, FindQuery("foo"))
    assert len(ms) == 5
    assert ms[0].start == b("Żółw ")  # byte offset after multi-byte chars
    assert ms[0].end == b("Żółw foo")


def test_case_sensitive_and_whole_word() -> None:
    assert len(find_all(TEXT, FindQuery("foo", case_sensitive=True))) == 4
    ww = find_all(TEXT, FindQuery("foo", whole_word=True))
    assert [m.text for m in ww] == ["foo", "FOO", "foo"]  # not foobar / foo_x


def test_unicode_case_folding_and_word_boundaries() -> None:
    ms = find_all(TEXT, FindQuery("żółw", whole_word=True))
    assert [m.text for m in ms] == ["Żółw", "żółw"]
    assert ms[1].start == b("Żółw foo FOO foobar\n")


def test_regex_groups_and_errors() -> None:
    ms = find_all(TEXT, FindQuery(r"(f)(o+)", regex=True, case_sensitive=True))
    assert ms[0].groups == ("f", "oo")
    with pytest.raises(FindError):
        find_all(TEXT, FindQuery("(", regex=True))
    with pytest.raises(FindError):
        find_all(TEXT, FindQuery(""))


def test_range_restriction_in_bytes() -> None:
    start = b("Żółw foo ")
    end = b("Żółw foo FOO foobar")
    ms = find_all(TEXT, FindQuery("foo"), start=start, end=end)
    assert [m.text for m in ms] == ["FOO", "foo"]


def test_empty_regex_matches_do_not_loop() -> None:
    ms = find_all("a\nb\n", FindQuery("^", regex=True))
    assert spans(ms) == [(0, 0), (2, 2), (4, 4)]


def test_next_match_wraps_both_ways() -> None:
    ms = find_all("ab ab ab", FindQuery("ab"))

    def start(pos: int, forward: bool = True) -> int:
        m = next_match(ms, pos, forward=forward)
        assert m is not None
        return m.start

    assert start(0) == 0
    assert start(1) == 3
    assert start(7) == 0  # wrap
    assert next_match(ms, 7, wrap=False) is None
    assert start(3, forward=False) == 0
    assert start(0, forward=False) == 6  # wrap back


def test_replacement_templates() -> None:
    q = FindQuery(r"(\w+)@(\w+)", regex=True)
    m = find_all("x jan@host y", q)[0]
    assert expand_replacement(q, m, r"\2:\1") == "host:jan"
    assert expand_replacement(q, m, "$2:$1") == "host:jan"
    lit = FindQuery("a.b")
    m2 = find_all("xa.by", lit)[0]
    assert expand_replacement(lit, m2, r"$1\n") == r"$1\n"  # literal mode: as-is


def test_replace_all_pairs() -> None:
    pairs = replace_all("ółw ółw", FindQuery("ółw"), "X")
    assert [(m.start, m.end, r) for m, r in pairs] == [(0, 5, "X"), (6, 11, "X")]


# -- CRLF (D-6) -------------------------------------------------------------------------------
REVIEW_CASE = "foo  \r\nbar\r\n\r\nbaz"


def apply(text: str, pairs: list[tuple[Match, str]]) -> str:
    data = text.encode()
    for m, rep in reversed(pairs):
        data = data[: m.start] + rep.encode() + data[m.end :]
    return data.decode()


def rx(pattern: str) -> FindQuery:
    return FindQuery(pattern, regex=True, case_sensitive=True)


def test_crlf_line_end_anchors_behave_like_lf() -> None:
    assert [m.text for m in find_all(REVIEW_CASE, rx("foo  $"))] == ["foo  "]
    assert [m.text for m in find_all(REVIEW_CASE, rx(r"[ \t]+$"))] == ["  "]
    assert spans(find_all(REVIEW_CASE, rx("^$"))) == [(12, 12)]  # the empty line, before \r
    assert [m.text for m in find_all(REVIEW_CASE, rx("(.*)"))] == ["foo  ", "bar", "", "baz"]
    assert find_all(REVIEW_CASE, rx("(.*)"))[0].groups == ("foo  ",)
    assert [m.text for m in find_all(REVIEW_CASE, rx(r"\s+$"))] == ["  ", "\r\n"]


def test_crlf_trailing_space_removal_keeps_crlf() -> None:
    out = apply(REVIEW_CASE, replace_all(REVIEW_CASE, rx(r"[ \t]+$"), ""))
    assert out == "foo\r\nbar\r\n\r\nbaz"
    # \s+$ takes a line break where LF text loses one too, but never leaves a bare LF behind
    lf = REVIEW_CASE.replace("\r\n", "\n")
    lf_out = apply(lf, replace_all(lf, rx(r"\s+$"), ""))
    crlf_out = apply(REVIEW_CASE, replace_all(REVIEW_CASE, rx(r"\s+$"), ""))
    assert crlf_out.replace("\r\n", "\n") == lf_out
    assert "\n" not in crlf_out.replace("\r\n", "")


def test_match_taking_the_line_break_takes_the_whole_crlf() -> None:
    ms = find_all("a\r\nb", rx(r"a\nb"))
    assert spans(ms) == [(0, 4)]
    assert ms[0].text == "a\r\nb"
    assert find_all("a\r\nb", rx(r"a\s"))[0].text == "a\r\n"
    assert find_all("a\r\nb", rx(r"a\r")) == []  # the \r is invisible, like on LF text


def test_template_line_break_becomes_buffer_eol_and_groups_keep_theirs() -> None:
    text = "k=v\r\nx=y\r\n"
    pairs = replace_all(text, rx(r"(\w)=(\w)"), r"\1\n\2", eol="\r\n")
    assert apply(text, pairs) == "k\r\nv\r\nx\r\ny\r\n"
    # a group spanning a CRLF in a mixed (LF) buffer keeps its CRLF
    mixed = "a\r\nb\nc"
    pairs = replace_all(mixed, rx(r"(a\nb)\n"), r"[\1]\n", eol="\n")
    assert apply(mixed, pairs) == "[a\r\nb]\nc"
    assert pairs[0][0].groups == ("a\r\nb",)
    # default eol: the text's own
    assert replace_all("a\r\nb", rx("a$"), r"x\ny")[0][1] == "x\r\ny"


def test_replacement_group_zero_named_and_missing_groups() -> None:
    text = "ab\r\ncd"
    q = rx(r"(?P<first>a)(x)?b\n")
    out = apply(text, replace_all(text, q, r"<\g<0>|\g<first>|\2|$1|${first}>"))
    assert out == "<ab\r\n|a||a|a>cd"
    with pytest.raises(FindError, match="bad replacement"):
        replace_all(text, q, r"\5")


LINE_PIECES = ["", "a", "ab c", "  ", "\t", "żółw", "𝄞x", "x𝄞 ", "a  ", "ÉÉ"]
PATTERNS = [
    r"$",
    r"^",
    r"^$",
    r"\s+$",
    r"[ \t]+$",
    r"(.*)",
    r".$",
    r"^.",
    r"\s",
    r"\n",
    r"a\s*\n",
    r"(\w+)\s+(\w*)",
    r"$\n^",
    r"\W",
    r"𝄞",
    r"x$",
    r"\Z",
    r"(?s).",
]


def _lf_bytes(text: str, b_off: int) -> int:
    """Byte offset in ``text`` → the same spot with every CRLF read as LF."""
    return b_off - text.encode()[:b_off].count(b"\r\n")


@pytest.mark.parametrize("pattern", PATTERNS)
def test_crlf_and_mixed_match_like_lf(pattern: str) -> None:
    rnd = random.Random(pattern)
    q = rx(pattern)
    for _ in range(60):
        lines = [rnd.choice(LINE_PIECES) for _ in range(rnd.randint(1, 6))]
        ends = [rnd.choice(["\n", "\r\n"]) for _ in lines]
        if rnd.random() < 0.3:
            ends = ["\r\n"] * len(lines)  # pure CRLF
        real = "".join(line + e for line, e in zip(lines, ends, strict=True))
        if rnd.random() < 0.5:
            real = real[: -len(ends[-1])]  # no line break at the end
        lf = real.replace("\r\n", "\n")
        want = find_all(lf, q)
        got = find_all(real, q)
        assert [(_lf_bytes(real, m.start), _lf_bytes(real, m.end)) for m in got] == [
            (m.start, m.end) for m in want
        ], (pattern, real)
        assert [m.text.replace("\r\n", "\n") for m in got] == [m.text for m in want]
        for m in got:  # never between \r and \n, and the bytes are the reported text
            assert real.encode()[m.start : m.end].decode() == m.text
        # replace: the same result as on LF text, and a pure CRLF text stays pure CRLF
        for tpl in ("", "-", r"<\g<0>>", r"\n"):
            out = apply(real, replace_all(real, q, tpl, eol="\r\n"))
            lf_out = apply(lf, replace_all(lf, q, tpl, eol="\n"))
            assert out.replace("\r\n", "\n") == lf_out, (pattern, tpl, real)
            if "\n" not in real.replace("\r\n", ""):
                assert "\n" not in out.replace("\r\n", ""), (pattern, tpl, real, out)


def test_crlf_range_restriction_in_bytes() -> None:
    text = "ż a\r\nb a\r\nc a"
    start = b("ż a\r\n")
    end = b("ż a\r\nb a\r\n")
    assert spans(find_all(text, rx("a$"), start=start, end=end)) == [
        (b("ż a\r\nb "), b("ż a\r\nb a"))
    ]


# -- limits and time budget (D-7, W-7) --------------------------------------------------------
def test_replace_all_has_no_match_limit() -> None:
    text = "," * 250_000
    assert len(replace_all(text, FindQuery(","), ";")) == 250_000
    assert len(find_all(text, FindQuery(","))) == MAX_MATCHES  # highlighting keeps its cap
    assert len(find_all(text, FindQuery(","), limit=None)) == 250_000


def test_pathological_regex_gives_up_instead_of_hanging() -> None:
    t0 = time.monotonic()
    with pytest.raises(FindTimeout):
        find_all("a" * 60 + "b", rx("(a|aa)+$"), timeout=0.2)
    with pytest.raises(FindTimeout):
        replace_all("a" * 60 + "b", rx("(a|aa)+$"), "", timeout=0.2)
    assert time.monotonic() - t0 < 3.0


def test_budget_bounds_the_whole_search() -> None:
    with pytest.raises(FindTimeout):
        find_all("x" * 100, FindQuery("x"), budget=0)


def test_budget_starts_once_the_engine_is_loaded(monkeypatch: pytest.MonkeyPatch) -> None:
    real = find._regex  # pyright: ignore[reportPrivateUsage]

    def slow() -> object:
        time.sleep(0.4)  # the first search imports it
        return real()

    monkeypatch.setattr(find, "_regex", slow)
    assert spans(find_all("a needle", FindQuery("needle"), budget=0.2)) == [(2, 8)]


def test_many_quick_matches_are_not_a_timeout() -> None:
    # each step's timeout starts again after a chunk: a long run of cheap matches is fine
    text = "ab " * 300_000
    ms = find_all(text, rx(r"\w+"), limit=None, timeout=0.5)
    assert len(ms) == 300_000
    assert ms[-1].end == len(text) - 1


def test_chunk_restart_keeps_empty_match_semantics(monkeypatch: pytest.MonkeyPatch) -> None:
    import untitled3000.core.find as find_mod

    text = "ab\n\ncd x\n" * 50
    q = rx(r"\b|^$|x*")
    full = spans(find_all(text, q, limit=None))
    monkeypatch.setattr(find_mod, "_CHUNK", 3)
    assert spans(find_all(text, q, limit=None)) == full


def test_speed_replace_all_plan_100k_on_crlf() -> None:
    # the non-GUI part of Replace All (search + replacements) for 100 000 matches, CRLF text
    text = "".join(f"row {i}: alpha = beta;\r\n" for i in range(100_000))
    t0 = time.perf_counter()
    pairs = replace_all(text, rx(r"alpha = (\w+);$"), r"gamma = \1;", eol="\r\n")
    elapsed = time.perf_counter() - t0
    assert len(pairs) == 100_000
    assert pairs[-1][1] == "gamma = beta;"
    assert elapsed < 10.0, f"{elapsed:.2f} s"
