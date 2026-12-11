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
    assert r is not None
    assert sorted(r.files) == ["shop/__init__.py", "shop/cart.py"]  # "\" became "/"
    data = r.files[CART]
    assert data.executed == {4, 6, 7, 8, 10, 12, 15}
    assert data.missing == {11, 16}


def test_the_xml_time_stamp_is_milliseconds() -> None:
    r = cov.parse_xml(XML)
    assert r is not None and r.stamp == pytest.approx(1797001156.008)


def test_a_json_time_stamp_needs_a_time_zone() -> None:
    # coverage.py writes naive local time: it says nothing about when, here
    j = cov.parse_json(JSON)
    assert j is not None and j.stamp is None
    aware = json.dumps({"meta": {"timestamp": "2026-01-01T00:00:00+00:00"}, "files": {}})
    r = cov.parse_json(aware)
    assert r is not None and r.stamp == 1767225600
    assert cov.parse_json(aware.replace("+00:00", "Z")) is not None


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


def test_entries_are_counted_before_the_sets_are_built(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cov, "MAX_ENTRIES", 5)
    doc = {"files": {"a.py": {"executed_lines": list(range(1, 10_000)), "missing_lines": []}}}
    built: list[int] = []
    real = cov._lines  # pyright: ignore[reportPrivateUsage]
    monkeypatch.setattr(cov, "_lines", lambda v: built.append(1) or real(v))
    assert cov.parse_json(json.dumps(doc)) is None
    assert built == []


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
WIN = "C:/work/demo"
POSIX = "/work/demo"


def project(*files: str):
    """``exists`` of a project holding ``files``; it also records what it was asked."""
    asked: list[str] = []

    def exists(rel: str) -> bool:
        asked.append(rel)
        return rel in files

    exists.asked = asked  # pyright: ignore[reportFunctionMemberAccess]
    return exists


def find(r: cov.Report, rel: str = CART, root: str = POSIX, *files: str):
    return cov.lookup(r, rel, root, project(*files))


@pytest.mark.parametrize(
    ("path", "root"),
    [
        ("shop/cart.py", WIN),
        ("shop\\cart.py", WIN),
        ("./shop/cart.py", POSIX),
        ("shop/../shop/./cart.py", POSIX),
        ("C:\\work\\demo\\shop\\cart.py", "C:\\work\\demo"),
        ("c:/WORK/demo/shop/cart.py", "C:\\work\\demo"),  # Windows: case does not matter
        ("/work/demo/shop/cart.py", POSIX),
    ],
)
def test_the_exact_ways_a_report_names_a_file(path: str, root: str) -> None:
    status, data = find(report({path: LINES}), CART, root)
    assert status == "found" and data is not None and data.missing == {2}


@pytest.mark.parametrize(
    ("path", "root"),
    [
        ("/app/shop/cart.py", "C:\\work\\demo"),  # tests ran in Docker
        ("/home/me/demo/shop/cart.py", "\\\\wsl.localhost\\Ubuntu\\home\\me\\demo"),
        ("demo/shop/cart.py", POSIX),  # relative to the parent folder
        ("/app/shop/cart.py", POSIX),
    ],
)
def test_a_lone_entry_with_a_tail_of_two_components_is_the_file(path: str, root: str) -> None:
    status, data = find(report({path: LINES}), CART, root)
    assert status == "found" and data is not None and data.missing == {2}


@pytest.mark.parametrize(
    ("path", "root"),
    [
        ("shop/other.py", POSIX),
        ("shop/CART.py", POSIX),  # POSIX: case matters
        ("Shop/cart.py", POSIX),
        ("/work/demo/sub/shop/cart.py", POSIX),  # inside the project: another file
        ("/work/demo/cart.py", POSIX),
    ],
)
def test_names_that_are_not_the_file(path: str, root: str) -> None:
    assert find(report({path: LINES}), CART, root)[0] in ("absent", "ambiguous")
    assert find(report({path: LINES}), CART, root)[1] is None


def test_a_name_in_the_middle_of_another_is_not_a_tail() -> None:
    for path in ("hop/cart.py", "xshop/cart.py"):
        assert find(report({path: LINES}))[1] is None


def test_a_lone_one_component_tail_is_no_answer() -> None:
    # "cart.py" could be any cart.py: a guess
    assert find(report({"cart.py": LINES}))[1] is None
    assert find(report({"/app/cart.py": LINES}), "shop/cart.py")[1] is None


def test_docker_paths_are_vouched_for_by_other_entries() -> None:
    r = report({"/app/shop/cart.py": LINES, "/app/shop/models.py": LINES, "/app/main.py": LINES})
    ok = project("shop/models.py", "main.py")
    status, data = cov.lookup(r, "shop/cart.py", POSIX, ok)
    assert status == "found" and data is not None
    assert r.mappings[POSIX] == (("app",), ())
    # the mapping is kept: another file of it is found without asking again, a file the
    # mapped report lacks is "absent" (not "ambiguous")
    quiet = project()
    assert cov.lookup(r, "main.py", POSIX, quiet)[0] == "found"
    assert cov.lookup(r, "shop/new.py", POSIX, quiet)[0] == "absent"
    assert quiet.asked == []  # type: ignore[attr-defined]


def test_a_monorepo_report_relative_to_a_sub_project() -> None:
    r = report({"app/x.py": LINES, "app/y.py": ([], [3]), "lib/z.py": LINES})
    exists = project("backend/app/y.py", "backend/lib/z.py")
    status, data = cov.lookup(r, "backend/app/x.py", POSIX, exists)
    assert status == "found" and data is not None and data.missing == {2}
    assert r.mappings[POSIX] == ((), ("backend",))


def test_a_file_of_the_same_name_elsewhere_is_not_this_file() -> None:
    # the report knows utils.py and src/a/utils.py; the diff file is other/pkg/utils.py
    r = report({"utils.py": LINES, "src/a/utils.py": ([], [5])})
    assert find(r, "other/pkg/utils.py", POSIX, "other/pkg/x.py")[1] is None
    # even when the project holds the other files, nothing maps other/pkg/ onto them
    assert find(r, "other/pkg/utils.py", POSIX, "src/a/utils.py", "utils.py")[1] is None


@pytest.mark.parametrize("prefix", ["", "/app/", "/work/demo/"])
def test_a_new_package_like_an_old_one_is_not_that_package(prefix: str) -> None:
    # app1 is in the report, app2 is new: the same file names in both folders
    r = report({f"{prefix}app1/models.py": LINES, f"{prefix}app1/views.py": LINES})
    files = [f"app{n}/{f}.py" for n in (1, 2) for f in ("models", "views")]
    assert find(r, "app2/models.py", POSIX, *files)[1] is None
    # ... below a folder the container mounts as /app, too
    nested = [f"backend/{f}" for f in files]
    assert find(r, "backend/app2/models.py", POSIX, *nested)[1] is None


def test_a_package_in_the_root_is_not_its_subfolder() -> None:
    r = report({"models.py": LINES, "views.py": LINES})
    files = ("models.py", "views.py", "sub/models.py", "sub/views.py")
    assert find(r, "sub/models.py", POSIX, *files)[1] is None


def test_a_folder_mounted_as_the_container_root() -> None:
    r = report({"/app/shop/models.py": LINES, "/app/shop/views.py": LINES})
    files = ("backend/shop/models.py", "backend/shop/views.py")
    assert find(r, "backend/shop/models.py", POSIX, *files)[0] == "found"


def test_very_many_files_of_one_name_give_no_answer() -> None:
    r = report({f"/app/p{i}/__init__.py": LINES for i in range(cov.MAX_CANDIDATES + 1)})
    exists = project("p1/__init__.py")
    assert cov.lookup(r, "new/__init__.py", POSIX, exists)[0] == "ambiguous"
    assert exists.asked == []  # type: ignore[attr-defined]


def test_the_same_names_in_models_and_shop_models() -> None:
    r = report({"/app/models.py": LINES, "/app/shop/models.py": ([], [7])})
    exists = project("models.py", "shop/models.py")
    status, data = cov.lookup(r, "models.py", POSIX, exists)
    assert status == "found" and data is not None and data.missing == {2}
    status, data = cov.lookup(cov.Report(r.files), "shop/models.py", POSIX, exists)
    assert status == "found" and data is not None and data.missing == {7}


def test_several_equally_good_mappings_give_no_answer() -> None:
    r = report({"/a/shop/cart.py": LINES, "/b/shop/cart.py": LINES})
    assert find(r)[0] == "ambiguous"
    two = report(
        {
            "/a/shop/cart.py": LINES,
            "/a/shop/m.py": LINES,
            "/b/shop/cart.py": LINES,
            "/b/shop/m.py": LINES,
        }
    )
    assert find(two, CART, POSIX, "shop/m.py")[0] == "ambiguous"


def test_the_mapping_with_the_most_vouchers_wins() -> None:
    r = report(
        {
            "/a/shop/cart.py": ([], [1]),
            "/a/shop/m.py": LINES,
            "/b/shop/cart.py": ([], [2]),
            "/b/shop/m.py": LINES,
            "/b/shop/n.py": LINES,
        }
    )
    status, data = find(r, CART, POSIX, "shop/m.py", "shop/n.py")
    assert status == "found" and data is not None and data.missing == {2}


def test_a_lone_init_file() -> None:
    # nothing but __init__.py files: a tail of one component names no package
    r = report({"shop/__init__.py": LINES, "other/__init__.py": LINES})
    assert find(r, "pkg/__init__.py")[0] == "ambiguous"
    assert find(r, "shop/__init__.py")[0] == "found"  # exact
    # a lone entry whose tail is two components: pkg/__init__.py
    assert find(report({"/app/pkg/__init__.py": LINES}), "pkg/__init__.py")[0] == "found"


def test_the_exact_match_beats_the_rest() -> None:
    r = report({"shop/cart.py": LINES, "other/shop/cart.py": ([], [9])})
    status, data = find(r)
    assert status == "found" and data is not None and data.missing == {2}


def test_case_variants_on_windows_are_ambiguous() -> None:
    r = report({"shop/cart.py": LINES, "SHOP/cart.py": LINES})
    assert find(r, CART, WIN)[0] == "ambiguous"
    assert find(r, CART, POSIX)[0] == "found"


def test_exists_is_asked_about_clean_relative_paths_only() -> None:
    r = report({"../../etc/passwd": LINES, "a\x00b.py": LINES, "con:*?.py": LINES})
    assert find(r, "etc/passwd")[0] == "found"  # a tail of two components, compared only
    assert find(r, CART)[1] is None


def test_the_paths_are_folded_before_matching() -> None:
    assert cov.normal_path("a/./b/../c\\d.py") == "a/c/d.py"
    assert cov.normal_path("./x.py") == "x.py"
    assert cov.normal_path("") == ""
    assert cov.normal_path("/../x") == "/x"


@pytest.mark.parametrize(
    ("rel", "test"),
    [
        ("tests/test_a.py", True),
        ("src/pkg/test_a.py", True),
        ("src/a_test.py", True),
        ("conftest.py", True),
        ("src/Tests/helper.py", True),
        ("test/x.py", True),
        ("src/pkg/a.py", False),
        ("src/contest.py", False),
        ("src/testing/a.py", False),
    ],
)
def test_test_files(rel: str, test: bool) -> None:
    assert cov.is_test_path(rel) is test


def test_a_file_is_a_gap_only_when_the_report_looks_at_its_folder() -> None:
    r = report({"shop/cart.py": LINES, "setup.py": LINES, "docs/conf.py": LINES})
    never = project()
    assert cov.covers_siblings(r, "shop/new.py", POSIX, never)
    assert not cov.covers_siblings(r, "scripts/tool.py", POSIX, never)
    assert cov.covers_siblings(r, "manage.py", POSIX, never)  # another file in the root
    assert not cov.covers_siblings(report({"shop/cart.py": LINES}), "manage.py", POSIX, never)
    # a Docker report: its tail from the folder's name exists in the project
    docker = report({"/app/shop/cart.py": LINES})
    assert cov.covers_siblings(docker, "shop/new.py", POSIX, project("shop/cart.py"))
    assert not cov.covers_siblings(docker, "scripts/new.py", POSIX, project("shop/cart.py"))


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
