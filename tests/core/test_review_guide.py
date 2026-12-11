"""The agent's review guide model (``core/review/guide.py``): schema v1 validation, paths
inside the project only, caps, hostile text, and the anchors (a note goes outdated when its
lines or its hunk change)."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from untitled3000.core.diffdoc import from_texts
from untitled3000.core.paths import PathMapper, wsl_path
from untitled3000.core.review import guide as g
from untitled3000.core.review.annotations import facts_of

ROOT = Path(os.path.abspath("proj_root_for_tests")) / "demo"
MAPPER = PathMapper()


def parse(args: object, root: Path = ROOT, mapper: PathMapper = MAPPER, cwd: str | None = None):
    return g.parse_guide(args, root, mapper.to_host, cwd if cwd is not None else str(root))


def errors(args: object, **kw) -> tuple[str, ...]:
    with pytest.raises(g.GuideError) as e:
        parse(args, **kw)
    return e.value.errors


GOOD = {
    "summary": "Added retries.",
    "order": [{"path": "src/app.py", "start": 3, "end": 9, "why": "entry"}, "README.md"],
    "notes": [{"path": "src/app.py", "start": 5, "text": "Retries 3 times."}],
    "attention": ["Not reversible."],
}


def test_a_good_guide_is_taken() -> None:
    guide = parse(GOOD)
    assert guide.summary == "Added retries."
    assert [(o.rel, o.start, o.end, o.why) for o in guide.order] == [
        ("src/app.py", 3, 9, "entry"),
        ("README.md", None, None, ""),
    ]
    n = guide.notes[0]
    assert (n.rel, n.start, n.end) == ("src/app.py", 5, 5)
    assert Path(n.path) == ROOT / "src" / "app.py"
    assert guide.attention == ("Not reversible.",)
    assert guide.turn is None
    assert len(guide.files()) == 2


def test_a_minimal_guide_needs_a_summary_only() -> None:
    assert parse({"summary": "x"}).notes == ()
    assert "summary is required" in errors({})[0]
    assert errors({"summary": "  "}) == ("summary must not be empty",)
    assert errors([1]) == ("arguments must be an object",)


@pytest.mark.parametrize(
    "path",
    [
        "../outside.py",
        "src/../../outside.py",
        "/etc/passwd",
        "C:\\Windows\\x",
        # a UNC path is a plain relative name on POSIX
        pytest.param(
            "\\\\host\\s\\x",
            marks=pytest.mark.skipif(sys.platform != "win32", reason="Windows path forms"),
        ),
        "",
    ],
)
def test_paths_outside_the_project_are_refused(path: str) -> None:
    errs = errors({"summary": "s", "notes": [{"path": path, "start": 1, "text": "t"}]})
    assert len(errs) == 1 and errs[0].startswith("notes[0].path")


def test_a_path_with_dotdot_that_stays_inside_is_fine() -> None:
    guide = parse({"summary": "s", "order": ["src/../lib/a.py"]})
    assert guide.order[0].rel == "lib/a.py"


def test_an_absolute_path_inside_the_project_is_fine() -> None:
    guide = parse({"summary": "s", "order": [str(ROOT / "x" / "y.py")]})
    assert guide.order[0].rel == "x/y.py"


def test_the_project_folder_itself_is_not_a_file() -> None:
    assert "not a file" in errors({"summary": "s", "order": [str(ROOT)]})[0]


def test_a_nul_and_a_huge_path_are_refused() -> None:
    assert "NUL" in errors({"summary": "s", "order": ["a\0b"]})[0]
    assert "too long" in errors({"summary": "s", "order": ["a" * 5000]})[0]
    assert "string" in errors({"summary": "s", "order": [{"path": 5}]})[0]


@pytest.mark.skipif(sys.platform != "win32", reason="a WSL project is a Windows UNC folder")
def test_a_wsl_project_maps_linux_paths() -> None:
    root = wsl_path("Ubuntu", "/home/me/demo")
    m = PathMapper("Ubuntu")
    guide = parse(
        {
            "summary": "s",
            "order": ["/home/me/demo/src/a.py", "src/b.py"],
            "notes": [{"path": "/home/me/demo/c.py", "start": 2, "text": "t"}],
        },
        root=root,
        mapper=m,
        cwd="/home/me/demo",
    )
    assert [o.rel for o in guide.order] == ["src/a.py", "src/b.py"]
    assert guide.notes[0].rel == "c.py"
    assert Path(guide.notes[0].path) == root / "c.py"


@pytest.mark.parametrize("path", ["/home/me/other/a.py", "/etc/passwd", "/mnt/c/Users/x.py"])
def test_a_wsl_path_outside_the_project_is_refused(path: str) -> None:
    root = wsl_path("Ubuntu", "/home/me/demo")
    errs = errors(
        {"summary": "s", "order": [path]},
        root=root,
        mapper=PathMapper("Ubuntu"),
        cwd="/home/me/demo",
    )
    assert "outside the project" in errs[0]


def test_line_numbers_are_checked() -> None:
    def note(**kw: object) -> dict:
        return {"summary": "s", "notes": [{"path": "a.py", "text": "t", **kw}]}

    assert errors(note())[0].startswith("notes[0].start is required")
    assert "start" in errors(note(start=0))[0]
    assert "start" in errors(note(start=True))[0]
    assert "start" in errors(note(start="3"))[0]
    assert "end is before" in errors(note(start=5, end=2))[0]
    assert "end must" in errors(note(start=5, end=-1))[0]
    assert errors({"summary": "s", "order": [{"path": "a.py", "end": 4}]}) == (
        "order[0].end needs a start",
    )
    assert parse(note(start=5, end=9)).notes[0].end == 9


def test_every_problem_is_reported_up_to_a_cap() -> None:
    errs = errors({"summary": "s", "notes": [{"path": "/x", "start": 0} for _ in range(20)]})
    assert len(errs) == g.MAX_ERRORS + 1 and errs[-1].startswith("... and ")


def test_counts_are_capped() -> None:
    too_many = {"summary": "s", "order": ["a.py"] * (g.MAX_ORDER + 1)}
    assert errors(too_many) == (
        f"order has {g.MAX_ORDER + 1} items, at most {g.MAX_ORDER} are taken",
    )
    assert "notes has" in errors({"summary": "s", "notes": [{}] * (g.MAX_NOTES + 1)})[0]
    assert "attention has" in errors({"summary": "s", "attention": ["x"] * 11})[0]
    assert errors({"summary": "s", "order": "a.py"}) == ("order must be a list",)


def test_texts_are_cleaned_and_cut() -> None:
    long = "x" * 10_000
    guide = parse(
        {
            "summary": "ok\u202e evil\x00",
            "notes": [{"path": "a.py", "start": 1, "text": long}],
            "attention": [long, "  "],
            "order": [{"path": "a.py", "why": long}],
        }
    )
    assert guide.summary == "ok evil"
    assert len(guide.notes[0].text) <= g.MAX_NOTE_TEXT and guide.notes[0].text.endswith("…")
    assert len(guide.attention) == 1 and len(guide.attention[0]) <= g.MAX_ATTENTION_TEXT
    assert len(guide.order[0].why) <= g.MAX_WHY


def test_errors_never_echo_long_input() -> None:
    errs = errors({"summary": "s", "order": ["../" + "A" * 500]})
    assert len(errs[0]) < 120


def test_turn_is_a_checkpoint_id() -> None:
    assert parse({"summary": "s", "turn": "cp-1-abcdef012345"}).turn == "cp-1-abcdef012345"
    assert "turn" in errors({"summary": "s", "turn": "a b; rm"})[0]
    assert "turn" in errors({"summary": "s", "turn": 3})[0]


# -- anchors -----------------------------------------------------------------------------------
OLD = "".join(f"line {i}\n" for i in range(1, 41))
NEW = OLD.replace("line 5\n", "line five\n").replace("line 30\n", "line thirty\nextra\n")


def facts(new: str = NEW, path: Path | None = None):
    doc = from_texts(OLD, new)
    return facts_of(
        doc, path="a.py", kind="agent", worktree=path or ROOT / "a.py", old_text=OLD, new_text=new
    )


def note(start: int, end: int | None = None, text: str = "why") -> g.GuideNote:
    return g.GuideNote(str(ROOT / "a.py"), "a.py", start, end or start, text)


def test_a_note_lands_on_the_first_hunk_that_overlaps_its_lines() -> None:
    f = facts()
    anns, remember = g.annotate_file([(0, note(5)), (1, note(30, 31, "later"))], {}, f)
    assert [a.hunk for a in anns] == [0, 1]
    assert anns[0].notes[0].text == "Line 5: why" and not anns[0].notes[0].outdated
    assert anns[1].notes[0].text == "Lines 30-31: later"
    assert set(remember) == {0, 1}


def test_a_note_far_from_every_hunk_is_not_shown() -> None:
    assert g.annotate_file([(0, note(20))], {}, facts()) == ([], {})


def test_a_note_goes_outdated_when_its_hunk_changes() -> None:
    f = facts()
    _, remember = g.annotate_file([(0, note(5))], {}, f)
    changed = facts(NEW.replace("line five\n", "line FIVE\n"))
    anns, again = g.annotate_file([(0, note(5))], remember, changed)
    assert anns[0].notes[0].outdated is True
    assert again == {}  # an outdated note keeps its first anchor
    anns, _ = g.annotate_file([(0, note(5))], remember, f)  # the same hunk again
    assert anns[0].notes[0].outdated is False


def test_a_note_goes_outdated_when_its_lines_change_since_submission() -> None:
    n = g.with_digests(g.Guide("s", notes=(note(5),)), {g.path_key(note(5).path): NEW}).notes[0]
    assert n.digest is not None
    anns, remember = g.annotate_file([(0, n)], {}, facts())
    assert anns[0].notes[0].outdated is False and remember
    anns, remember = g.annotate_file([(0, n)], {}, facts(NEW.replace("line five\n", "other\n")))
    assert anns[0].notes[0].outdated is True and not remember


def test_digests_are_left_unset_for_unreadable_files() -> None:
    guide = g.with_digests(g.Guide("s", notes=(note(5),)), {})
    assert guide.notes[0].digest is None


def test_the_tour_follows_the_order() -> None:
    guide = parse(GOOD)
    steps = g.tour_steps(guide)
    assert [(s.rel, s.line, s.text) for s in steps] == [
        ("src/app.py", 3, "entry"),
        ("README.md", None, ""),
    ]
    wire = g.tour_wire(guide, 1)
    assert wire["current"] == 1 and wire["steps"][0] == {
        "rel": "src/app.py",
        "line": 3,
        "text": "entry",
    }
    assert wire["summary"] == "Added retries." and wire["attention"] == ["Not reversible."]


def test_range_digest_counts_lines_as_the_editor_does() -> None:
    # a form feed or U+2028 is not a line break in the editor: line 2 is "c"
    for odd in ("\x0c", "\u2028", "\x85"):
        text = f"a{odd}b\nc\nd\n"
        assert g.range_digest(text, 2, 2) == g.range_digest("x\nc\n", 2, 2)
    assert g.range_digest("a\r\nb\rc\n", 3, 3) == g.range_digest("x\ny\nc", 3, 3)
