"""Coverage of the changed lines, the pure part (``core/review/coverage.py``): reading real
``coverage json`` / Cobertura files and hostile ones, matching the report's paths, counting."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from untitled3000.core.diffdoc import from_texts
from untitled3000.core.review import coverage as cov
from untitled3000.core.review.annotations import DiffFacts, facts_of, merge

FIXTURES = Path(__file__).parent.parent / "fixtures" / "coverage"
JSON = (FIXTURES / "coverage.json").read_bytes()
XML = (FIXTURES / "coverage.xml").read_bytes()
CART = "shop/cart.py"


def report(files: dict[str, tuple[list[int], list[int]]], **kw: object) -> cov.Report:
    return cov.Report(
        {
            cov.normal_path(p): cov.FileData(frozenset(e), frozenset(m))
            for p, (e, m) in files.items()
        },
        **kw,  # pyright: ignore[reportArgumentType]
    )


# -- the real files ------------------------------------------------------------------------------
@pytest.mark.parametrize("name", ["coverage.json", "coverage.xml"])
def test_the_real_reports_say_the_same(name: str) -> None:
    r = cov.parse((FIXTURES / name).read_bytes(), name)
    assert r is not None and r.stamp is not None
    assert sorted(r.files) == ["shop/__init__.py", "shop/cart.py"]  # "\" became "/"
    data = r.files[CART]
    assert data.executed == {4, 6, 7, 8, 10, 12, 15}
    assert data.missing == {11, 16}


def test_the_xml_time_stamp_is_milliseconds() -> None:
    r = cov.parse_xml(XML)
    assert r is not None and r.stamp == pytest.approx(1797001156.008)
    j = cov.parse_json(JSON)
    assert j is not None and j.stamp is not None and abs(j.stamp - 1797001156) < 5 * 3600 * 24


def test_lines_of_a_class_that_repeats_add_up() -> None:
    xml = (
        b'<coverage><packages><package><classes><class filename="a.py"><lines>'
        b'<line number="1" hits="0"/><line number="2" hits="0"/></lines></class>'
        b'<class filename="a.py"><lines><line number="2" hits="3"/></lines></class>'
        b"</classes></package></packages></coverage>"
    )
    r = cov.parse_xml(xml)
    assert r is not None
    assert r.files["a.py"] == cov.FileData(frozenset({2}), frozenset({1}))


# -- hostile input -------------------------------------------------------------------------------
@pytest.mark.parametrize(
    "bad",
    [
        b"",
        b"not json",
        b"[]",
        b"null",
        b'{"files": []}',
        b'{"files": {"a.py": 5}}',
        b"[" * 100_000,
        b"\xff\xfe\x00",
    ],
)
def test_json_that_is_not_a_report_is_none_or_empty(bad: bytes) -> None:
    r = cov.parse_json(bad)
    assert r is None or r.files == {}


def test_json_entries_that_are_wrong_are_skipped_not_fatal() -> None:
    doc = {
        "meta": {"timestamp": "not a time"},
        "files": {
            "a.py": {"executed_lines": [1, 2], "missing_lines": [3]},
            "b.py": {"executed_lines": [True], "missing_lines": []},
            "c.py": {"executed_lines": [1], "missing_lines": [-4]},
            "d.py": {"executed_lines": "1", "missing_lines": []},
            "e.py": {"executed_lines": [1.5], "missing_lines": []},
            "f.py": [],
            "": {"executed_lines": [1], "missing_lines": []},
        },
    }
    r = cov.parse_json(json.dumps(doc))
    assert r is not None and list(r.files) == ["a.py"] and r.stamp is None


def test_json_too_big_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cov, "MAX_BYTES", 10)
    assert cov.parse_json(JSON) is None
    assert cov.parse_xml(XML) is None


def test_json_with_too_many_lines_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cov, "MAX_ENTRIES", 3)
    assert cov.parse_json(JSON) is None
    assert cov.parse_xml(XML) is None


BILLION = b"""<?xml version="1.0"?>
<!DOCTYPE coverage [
<!ENTITY a "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa">
<!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;&a;&a;">
<!ENTITY c "&b;&b;&b;&b;&b;&b;&b;&b;&b;&b;">
]>
<coverage><packages><package><classes>
<class filename="&c;"><lines/></class>
</classes></package></packages></coverage>
"""


@pytest.mark.parametrize(
    "bad",
    [
        BILLION,
        b'<!DOCTYPE x SYSTEM "file:///etc/passwd"><coverage/>',
        b'<?xml version="1.0"?><!DOCTYPE coverage><coverage/>',
        b"<coverage><unclosed>",
        b"",
        b"\x00\x01",
        b"<a>" * 50_000,
    ],
)
def test_xml_with_a_dtd_or_malformed_is_none(bad: bytes) -> None:
    assert cov.parse_xml(bad) is None


def test_xml_numbers_that_are_wrong_are_skipped() -> None:
    xml = (
        b'<coverage timestamp="x"><class filename="a.py"><lines>'
        b'<line number="0" hits="0"/><line number="-1" hits="0"/><line number="x" hits="0"/>'
        b'<line number="2" hits="y"/><line number="3" hits="0"/><line number="4"/>'
        b'<line number="5" hits="2"/></lines></class></coverage>'
    )
    r = cov.parse_xml(xml)
    assert r is not None and r.stamp is None
    assert r.files["a.py"] == cov.FileData(frozenset({5}), frozenset({3}))


def test_a_time_stamp_far_in_the_future_is_not_used() -> None:
    r = cov.parse_xml(b'<coverage timestamp="99999999999999"><x/></coverage>')
    assert r is not None and r.stamp is None


# -- matching ------------------------------------------------------------------------------------
LINES = ([1], [2])


@pytest.mark.parametrize(
    ("path", "root"),
    [
        ("shop/cart.py", "C:/work/demo"),
        ("shop\\cart.py", "C:/work/demo"),
        ("./shop/cart.py", "/work/demo"),
        ("C:\\work\\demo\\shop\\cart.py", "C:\\work\\demo"),
        ("c:/WORK/demo/shop/cart.py", "C:\\work\\demo"),  # Windows: case does not matter
        ("/work/demo/shop/cart.py", "/work/demo"),
        ("/app/shop/cart.py", "C:\\work\\demo"),  # tests ran in Docker: the tail is the file
        ("/home/me/demo/shop/cart.py", "\\\\wsl.localhost\\Ubuntu\\home\\me\\demo"),
        (
            "//wsl.localhost/Ubuntu/home/me/demo/shop/cart.py",
            "\\\\wsl.localhost\\Ubuntu\\home\\me\\demo",
        ),
        ("demo/shop/cart.py", "/work/demo"),  # relative to the parent folder
    ],
)
def test_the_ways_a_report_names_a_file(path: str, root: str) -> None:
    r = report({path: LINES})
    status, data = cov.lookup(r, CART, root)
    assert status == "found" and data is not None and data.missing == {2}


@pytest.mark.parametrize(
    ("path", "root"),
    [
        ("shop/other.py", "/work/demo"),
        ("shop/CART.py", "/work/demo"),  # POSIX: case matters
        ("Shop/cart.py", "/work/demo"),
        ("/work/demo/sub/shop/cart.py", "/work/demo"),  # a different file of this project
        ("/work/demo/cart.py", "/work/demo"),
        ("hop/cart.py", "/work/demo"),  # not at a "/"
        ("xshop/cart.py", "/work/demo"),
    ],
)
def test_names_that_are_not_the_file(path: str, root: str) -> None:
    assert cov.lookup(report({path: LINES}), CART, root) == ("absent", None)


def test_several_matches_give_no_answer() -> None:
    root = "/work/demo"
    two_exact = report({"/a/shop/cart.py": LINES, "/b/shop/cart.py": LINES})
    assert cov.lookup(two_exact, CART, root) == ("ambiguous", None)  # two suffix matches
    # "cart.py" and "src/shop/cart.py" both end the diff file's name
    mixed = report({"cart.py": LINES, "src/shop/cart.py": LINES})
    assert cov.lookup(mixed, CART, root) == ("ambiguous", None)
    assert cov.lookup(report({"pkg/cart.py": LINES}), "x/pkg/cart.py", root)[0] == "found"


def test_the_exact_match_beats_a_suffix_match() -> None:
    r = report({"shop/cart.py": LINES, "other/shop/cart.py": ([], [9])})
    status, data = cov.lookup(r, CART, "/work/demo")
    assert status == "found" and data is not None and data.missing == {2}


def test_case_variants_on_windows_are_ambiguous() -> None:
    r = report({"shop/cart.py": LINES, "SHOP/cart.py": LINES})
    assert cov.lookup(r, CART, "C:/work/demo")[0] == "ambiguous"
    assert cov.lookup(r, CART, "/work/demo")[0] == "found"


def test_an_absolute_path_in_another_project_folder_is_never_this_file() -> None:
    r = report({"/work/demo/other/shop/cart.py": LINES})
    assert cov.lookup(r, CART, "/work/demo")[0] == "absent"  # inside the project: another file
    # a path outside the project that merely ends the same is read as a Docker path
    assert cov.lookup(report({"/app/shop/cart.py": LINES}), CART, "/work/demo")[0] == "found"


def test_a_name_with_odd_characters_is_only_compared() -> None:
    r = report({"../../etc/passwd": LINES, "a\x00b.py": LINES, "con:*?.py": LINES})
    assert cov.lookup(r, "etc/passwd", "/work/demo")[0] == "found"  # compared, never opened
    assert cov.lookup(r, CART, "/work/demo")[0] == "absent"


# -- counting ------------------------------------------------------------------------------------
OLD = "\n".join(f"line{i}" for i in range(1, 21)) + "\n"


def facts_for(added: list[int], old: str = OLD) -> DiffFacts:
    lines = old.splitlines()
    new = [f"NEW{i + 1}" if i + 1 in added else s for i, s in enumerate(lines)]
    text = "\n".join(new) + "\n"
    return facts_of(
        from_texts(old, text),
        path=CART,
        kind="working",
        worktree=None,
        old_text=old,
        new_text=text,
    )


def test_blocks_are_runs_of_consecutive_lines() -> None:
    assert cov.blocks_of([3, 4, 5, 9, 1, 4]) == ((1, 1), (3, 5), (9, 9))
    assert cov.blocks_of([]) == ()


def test_counts_use_the_full_lists_and_ignore_lines_the_report_does_not_list() -> None:
    f = facts_for([2, 3, 4, 5, 6])
    # 2, 3 executed; 4, 5 missing; 6 not listed (a comment)
    data = cov.FileData(frozenset({2, 3, 7}), frozenset({4, 5}))
    (c,) = cov.count(f.hunks, data)
    assert (c.counted, c.uncovered, c.blocks) == (4, 2, ((4, 5),))
    assert cov.badge_text(c, stale=False) == "2 of 4 changed lines not covered"
    assert cov.badge_text(c, stale=True) == "2 of 4 not covered, data older than file"


def test_a_hunk_whose_lines_are_all_covered_or_unlisted_has_no_badge() -> None:
    f = facts_for([2, 3, 4])
    assert cov.annotate(f.hunks, cov.FileData(frozenset({2, 3, 4}), frozenset())) == []
    assert cov.annotate(f.hunks, cov.FileData()) == []


def test_old_lines_and_context_are_not_counted() -> None:
    f = facts_for([10])
    data = cov.FileData(frozenset(), frozenset({8, 9, 10, 11, 12}))  # the context is missing too
    (c,) = cov.count(f.hunks, data)
    assert (c.counted, c.uncovered, c.blocks) == (1, 1, ((10, 10),))


def test_annotations_survive_the_merge_with_marks_and_badge() -> None:
    f = facts_for([2, 3, 4, 10, 11])
    data = cov.FileData(frozenset({3}), frozenset({2, 4, 10, 11}))
    anns = cov.annotate(f.hunks, data)
    merged = merge([("coverage", anns)], len(f.hunks), f.hunks)
    marks = [(m.first, m.last, m.kind) for h in merged for m in h.marks]
    assert marks == [(2, 2, "uncovered"), (4, 4, "uncovered"), (10, 11, "uncovered")]
    badges = [b.text for h in merged for b in h.badges]
    assert badges == ["4 of 5 changed lines not covered"]
    stale = merge([("coverage", cov.annotate(f.hunks, data, stale=True))], len(f.hunks), f.hunks)
    assert {m.kind for h in stale for m in h.marks} == {"uncovered-stale"}
    assert all("older than file" in b.text for h in stale for b in h.badges)


def test_a_huge_number_of_marks_is_capped_but_the_badge_counts_all() -> None:
    old = "\n".join(f"l{i}" for i in range(3000)) + "\n"
    new = "\n".join(f"n{i}" if i % 2 == 0 else f"l{i}" for i in range(3000)) + "\n"
    f = facts_of(
        from_texts(old, new),
        path=CART,
        kind="working",
        worktree=None,
        old_text=old,
        new_text=new,
    )
    miss = frozenset(range(1, 3001, 2))  # every changed line: 1500 blocks in one hunk
    anns = cov.annotate(f.hunks, cov.FileData(frozenset(), miss))
    assert len(f.hunks) == 1 and len(anns[0].marks) == 1500
    (m,) = merge([("coverage", anns)], len(f.hunks), f.hunks)
    assert len(m.marks) == 500  # MAX_MARKS
    assert m.badges[0].text == "1500 of 1500 changed lines not covered"


def test_a_file_the_report_lacks_gets_a_badge_on_the_first_hunk_only() -> None:
    f = facts_for([2, 15])
    (a,) = cov.not_in_data(f.hunks)
    assert a.hunk == f.hunks[0].index and a.badges[0].text == "not in the coverage data"
    assert cov.not_in_data(()) == []
    assert cov.is_python("a/b.PY") and not cov.is_python("a/b.txt")
