"""The review assist's pure model (``core/review/annotations.py``): untrusted text cleaned
and capped, the facts of a document's hunks, the deterministic merge of several providers'
annotations and its wire form."""

from __future__ import annotations

from pathlib import Path

from untitled3000.core.diffdoc import from_texts
from untitled3000.core.review import annotations as ra
from untitled3000.core.review.annotations import (
    Badge,
    HunkAction,
    HunkAnnotation,
    MergedHunk,
    Note,
    clean,
    clean_text,
    combine,
    facts_of,
    merge,
)

OLD = "".join(f"line {i}\n" for i in range(1, 31))
NEW = (
    OLD.replace("line 3\n", "line three\n")
    .replace("line 25\n", "")
    .replace("line 28\n", "line 28\nadded\n")
)


def doc_facts():
    doc = from_texts(OLD, NEW)
    return doc, facts_of(
        doc, path="src/a.txt", kind="working", worktree=Path("x"), old_text=OLD, new_text=NEW
    )


# -- text ------------------------------------------------------------------------------------
def test_clean_text_removes_controls_and_bidi_and_collapses_whitespace() -> None:
    hostile = "a\x00b\x1b[31m\u202eevil\u2066x\ufeff \t\n  c\r\nd"
    assert clean_text(hostile, 100) == "ab[31mevilx c d"
    assert clean_text("one\r\ntwo  \r\rthree\n\n", 100, multiline=True) == "one\ntwo\n\nthree"
    assert clean_text("\ttab\tkept", 100, multiline=True) == "\ttab\tkept"


def test_clean_text_removes_invisible_marks_and_lone_surrogates() -> None:
    marks = [0x061C, 0x200B, 0x200C, 0x200D, 0x200E, 0x200F, 0x2060, 0xFEFF, 0xD800, 0xDC00]
    text = "a" + "".join(chr(c) for c in marks) + "b"
    assert clean_text(text, 100) == "ab"
    sep = "one" + chr(0x2028) + "two" + chr(0x2029) + "three"
    assert clean_text(sep, 100) == "one two three"
    assert clean_text(sep, 100, multiline=True) == "one\ntwo\nthree"
    smile = chr(0x1F600)
    assert clean_text("x" + smile + smile, 100) == "x" + smile + smile  # a pair stays


def test_caps_count_utf16_units_and_never_split_a_character() -> None:
    smile = chr(0x1F600)  # two UTF-16 units
    assert ra.utf16_len("a" + smile) == 3
    assert ra.cut("ab" + smile, 4) == "ab" + smile  # 4 units: fits
    assert ra.cut("ab" + smile + "c", 4) == "ab…"  # the pair does not fit before the "…"
    assert ra.cut("a" + smile + "cd", 4) == "a" + smile + "…"
    assert clean_text(smile * 30, ra.MAX_SHORT) == smile * 23 + "…"
    assert ra.utf16_len(clean_text(smile * 30, ra.MAX_SHORT)) == ra.MAX_SHORT - 1


def test_badges_cannot_imitate_the_reviewed_indicator() -> None:
    check = chr(0x2713)
    merged = merge(
        [
            (
                "p",
                [
                    HunkAnnotation(
                        0,
                        badges=(
                            Badge("x", check + " Reviewed"),
                            Badge("x", "not REVIEWED yet"),
                            Badge("x", "done " + chr(0x2714)),
                            Badge("x", "review this"),
                        ),
                    )
                ],
            )
        ],
        1,
    )
    assert [b.text for b in merged[0].badges] == ["review this"]


def test_clean_text_caps_and_ignores_non_strings() -> None:
    assert clean_text("x" * 50, 10) == "x" * 9 + "…"
    assert len(clean_text("y" * 5000, ra.MAX_NOTE, multiline=True)) == ra.MAX_NOTE
    assert clean_text(None, 10) == ""
    assert clean_text(42, 10) == ""
    assert clean_text(b"bytes", 10) == ""


def test_tokens() -> None:
    assert ra.is_token("reviewed") and ra.is_token("semantic.diff-v2_1")
    for bad in ("", "Upper", "-x", "a b", 'x"y', "a" * 49, None, 3):
        assert not ra.is_token(bad)


# -- facts -----------------------------------------------------------------------------------
def test_facts_of_a_document() -> None:
    doc, facts = doc_facts()
    assert facts.path == "src/a.txt" and facts.kind == "working" and facts.complete
    assert len(facts.hunks) == len(doc.hunks) == 2
    h0, h1 = facts.hunks
    assert h0.index == 0 and h0.header == doc.hunks[0].header
    assert (h0.first_row, h0.last_row) == (doc.hunks[0].first, doc.hunks[0].last)
    assert h0.removed == ("line 3",) and h0.added == ("line three",)
    assert h0.removed_at == (3,) and h0.added_at == (3,)
    assert h0.old_lines == (1, 6) and h0.new_lines == (1, 6)
    # 25 removed, "added" after 28: one hunk (closer than 2 x 3 lines)
    assert h1.removed == ("line 25",) and h1.added == ("added",)
    assert h1.removed_at == (25,) and h1.added_at == (28,)
    assert facts.hunk(1) is h1 and facts.hunk(2) is None and facts.hunk(-1) is None


def test_facts_of_an_empty_document() -> None:
    doc = from_texts("same\n", "same\n", context=3)
    facts = facts_of(doc, path="a", kind="commit", worktree=None, old_text=None, new_text=None)
    assert facts.hunks == () and facts.others == ()


def test_facts_of_carry_the_other_files_of_the_diff() -> None:
    doc = from_texts("a\n", "b\n", context=3)
    other = ra.FileTexts("src/b.py", "x = 1\n", None)
    facts = facts_of(
        doc, path="a", kind="agent", worktree=None, old_text="a\n", new_text="b\n", others=(other,)
    )
    assert facts.others == (other,)


# -- merge -----------------------------------------------------------------------------------
def test_merge_keeps_provider_order_and_first_wins() -> None:
    first = [
        HunkAnnotation(0, key="k-first", badges=(Badge("reviewed", "A"),), reviewed=True),
        HunkAnnotation(1, collapsed="cosmetic: 2 lines"),
    ]
    second = [
        HunkAnnotation(
            0,
            key="k-second",
            badges=(Badge("rename", "B"),),
            reviewed=False,
            notes=(Note("why"),),
        ),
        HunkAnnotation(1, collapsed="other summary", badges=(Badge("moved", "C"),)),
    ]
    merged = merge([("first", first), ("second", second)], hunk_count=2)
    assert [m.hunk for m in merged] == [0, 1]
    m0, m1 = merged
    assert [b.text for b in m0.badges] == ["A", "B"]
    assert m0.key == "k-first" and m0.reviewed is True
    assert [n.text for n in m0.notes] == ["why"]
    assert m1.collapsed == "cosmetic: 2 lines" and [b.text for b in m1.badges] == ["C"]
    # the other order: the other provider's values win
    again = merge([("second", second), ("first", first)], hunk_count=2)
    assert [b.text for b in again[0].badges] == ["B", "A"] and again[0].reviewed is False
    assert again[1].collapsed == "other summary"


def test_merge_is_deterministic_and_combine_matches() -> None:
    results = [
        ("a", [HunkAnnotation(2, badges=(Badge("x", "2"),)), HunkAnnotation(0, reviewed=False)]),
        ("b", [HunkAnnotation(0, notes=(Note("n"),)), HunkAnnotation(1, collapsed="")]),
    ]
    one = merge(results, 3)
    assert one == merge(results, 3)
    assert one == combine([clean("a", results[0][1], 3), clean("b", results[1][1], 3)])
    assert [m.hunk for m in one] == [0, 1, 2]
    assert one[1].collapsed == "collapsed"  # an empty summary still collapses


def test_collapsed_only_when_a_provider_says_so() -> None:
    merged = merge([("a", [HunkAnnotation(0, badges=(Badge("k", "t"),))])], 1)
    assert merged[0].collapsed is None


def test_merge_drops_bad_entries() -> None:
    anns = [
        HunkAnnotation(-1, reviewed=True),
        HunkAnnotation(5, reviewed=True),  # no such hunk
        HunkAnnotation(True, reviewed=True),  # pyright: ignore[reportArgumentType]
        "not an annotation",
        HunkAnnotation(0),  # nothing to show
        HunkAnnotation(
            1,
            key="bad key with spaces",
            badges=(Badge("Bad Kind!", "kept as info"), Badge("k", "  "), "x"),  # pyright: ignore[reportArgumentType]
            actions=(HunkAction("Bad Id", "x"), HunkAction("ok", ""), HunkAction("ok", "Go")),
            notes=(Note(""), Note("t", author="Not A Token")),
        ),
    ]
    merged = merge([("p", anns)], hunk_count=2)  # pyright: ignore[reportArgumentType]
    assert [m.hunk for m in merged] == [1]
    m = merged[0]
    assert m.key is None
    assert [(b.kind, b.text) for b in m.badges] == [("info", "kept as info")]
    assert [(p, a.id, a.label) for p, a in m.actions] == [("p", "ok", "Go")]
    assert m.notes == ()  # an author the page does not know: dropped


def test_merge_caps_per_hunk_and_per_diff() -> None:
    many = HunkAnnotation(
        0,
        badges=tuple(Badge("k", f"b{i}") for i in range(20)),
        notes=tuple(Note(f"n{i}") for i in range(50)),
        actions=tuple(HunkAction(f"a{i}", "A") for i in range(10)),
    )
    m = merge([("p", [many]), ("q", [many])], 1)[0]
    assert len(m.badges) == ra.MAX_BADGES and len(m.notes) == ra.MAX_NOTES
    assert len(m.actions) == ra.MAX_ACTIONS
    assert [p for p, _a in m.actions] == ["p"] * ra.MAX_ACTIONS  # provider order
    big = "x" * ra.MAX_NOTE
    hunks = [HunkAnnotation(i, notes=(Note(big),) * 5) for i in range(30)]
    merged = merge([("p", hunks)], 30)
    total = sum(len(n.text) for mm in merged for n in mm.notes)
    assert total <= ra.MAX_NOTE_TOTAL and total == ra.MAX_NOTE_TOTAL // ra.MAX_NOTE * ra.MAX_NOTE


def test_one_providers_action_counts_once_per_hunk() -> None:
    merged = merge(
        [
            ("p", [HunkAnnotation(0, actions=(HunkAction("mark", "Mark"),))]),
            ("p", [HunkAnnotation(0, actions=(HunkAction("mark", "Mark again"),))]),
            ("q", [HunkAnnotation(0, actions=(HunkAction("mark", "Mark"),))]),
        ],
        1,
    )
    assert [(p, a.label) for p, a in merged[0].actions] == [("p", "Mark"), ("q", "Mark")]
    assert merged[0].offers("q", "mark") and not merged[0].offers("r", "mark")
    assert not merged[0].offers("p", "other")


def test_hostile_text_is_cleaned_but_kept_as_text() -> None:
    text = '<img src=x onerror="alert(1)">\u202e\x07'
    m = merge(
        [
            (
                "agent",
                [
                    HunkAnnotation(
                        0,
                        badges=(Badge("k", text, text),),
                        collapsed=text,
                        notes=(Note(text + "\nline 2"),),
                    )
                ],
            )
        ],
        1,
    )[0]
    plain = '<img src=x onerror="alert(1)">'
    assert m.badges[0].text == plain
    assert m.badges[0].tooltip == plain and m.collapsed == plain
    assert m.notes[0].text == plain + "\nline 2"  # escaping is the page's job


def test_wire_form() -> None:
    m = MergedHunk(
        3,
        key="abc",
        badges=(Badge("cosmetic", "cosmetic", "tip"),),
        collapsed="cosmetic: 2 lines",
        notes=(Note("n", "agent", True),),
        reviewed=False,
        actions=(("reviewed", HunkAction("mark", "Mark reviewed", "t")),),
    )
    assert ra.wire([m]) == [
        {
            "hunk": 3,
            "key": "abc",
            "badges": [{"kind": "cosmetic", "text": "cosmetic", "tooltip": "tip"}],
            "collapsed": "cosmetic: 2 lines",
            "notes": [{"author": "agent", "text": "n", "outdated": True}],
            "reviewed": False,
            "actions": [
                {"provider": "reviewed", "id": "mark", "label": "Mark reviewed", "tooltip": "t"}
            ],
        }
    ]
