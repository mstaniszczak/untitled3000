"""Ask the agent (``core/review/ask.py``): the answer's validation, the prompt, the notes."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from untitled3000.core.diffdoc import from_texts
from untitled3000.core.paths import PathMapper, path_key, wsl_path
from untitled3000.core.review import ask as A
from untitled3000.core.review.annotations import MAX_NOTE, clean, facts_of, utf16_len

OLD = "".join(f"line {i}\n" for i in range(1, 41))
NEW = OLD.replace("line 5\n", "line five\n").replace("line 30\n", "line thirty\nextra\n")
GONE = OLD.replace("line 20\n", "")


def parse(
    args: object, root: Path = Path("/work/demo"), mapper: PathMapper | None = None, cwd=None
):
    m = mapper or PathMapper()
    return A.parse_answer(args, root, m.to_host, cwd if cwd is not None else str(root))


def errors(args: object, **kw: object) -> list[str]:
    with pytest.raises(A.AnswerError) as e:
        parse(args, **kw)  # type: ignore[arg-type]
    return list(e.value.errors)


def facts(old: str = OLD, new: str = NEW):
    return facts_of(
        from_texts(old, new),
        path="src/a.py",
        kind="working",
        worktree=Path("/work/demo/src/a.py"),
        old_text=old,
        new_text=new,
    )


def question(**kw: object) -> A.Question:
    base = dict(
        id="q1", terminal="t1", root="r", path=path_key("/work/demo/src/a.py"), rel="src/a.py",
        side="new", start=5, end=5, digest=None, asked=1.0,
    )  # fmt: skip
    return A.Question(**{**base, **kw})  # type: ignore[arg-type]


# -- the call ----------------------------------------------------------------------------------
def test_a_minimal_answer_is_taken() -> None:
    a = parse({"question_id": "q3fa81c", "answer": "  Because it retries.  "})
    assert (a.question_id, a.text, a.path, a.start, a.truncated) == (
        "q3fa81c",
        "Because it retries.",
        None,
        None,
        False,
    )


def test_an_answer_may_name_its_lines() -> None:
    a = parse({"question_id": "q1", "answer": "x", "path": "src/b.py", "start": 4, "end": 9})
    assert (a.rel, a.start, a.end) == ("src/b.py", 4, 9)
    assert Path(a.path or "").name == "b.py"
    assert parse({"question_id": "q1", "answer": "x", "path": "b.py", "start": 4}).end == 4


@pytest.mark.parametrize(
    ("args", "needle"),
    [
        ("text", "object"),
        ({"answer": "x"}, "question_id is required"),
        ({"question_id": "", "answer": "x"}, "question_id is required"),
        ({"question_id": "a b", "answer": "x"}, "not a question id"),
        ({"question_id": "q" * 40, "answer": "x"}, "not a question id"),
        ({"question_id": 5, "answer": "x"}, "question_id is required"),
        ({"question_id": "q1"}, "answer is required"),
        ({"question_id": "q1", "answer": "\u200b \n"}, "must not be empty"),
        (
            {"question_id": "q1", "answer": "x", "path": "../x.py", "start": 1},
            "outside the project",
        ),
        ({"question_id": "q1", "answer": "x", "path": "a.py"}, "start is required"),
        ({"question_id": "q1", "answer": "x", "path": "a.py", "start": 0}, "start is required"),
        ({"question_id": "q1", "answer": "x", "path": "a.py", "start": True}, "start is required"),
        (
            {"question_id": "q1", "answer": "x", "path": "a.py", "start": 5, "end": 2},
            "before start",
        ),
        ({"question_id": "q1", "answer": "x", "path": "a.py", "start": 5, "end": "9"}, "end must"),
        ({"question_id": "q1", "answer": "x", "start": 5}, "need a path"),
        ({"question_id": "q1", "answer": "x", "path": 7, "start": 5}, "non-empty string"),
        ({"question_id": "q1", "answer": "x", "path": "a\0b", "start": 5}, "NUL"),
    ],
)
def test_a_bad_call_says_what_is_wrong(args: object, needle: str) -> None:
    assert any(needle in e for e in errors(args)), errors(args)


def test_every_problem_is_reported_and_input_is_quoted_briefly() -> None:
    errs = errors({"path": "../" + "x" * 500, "start": 1})
    assert len(errs) == 4 or len(errs) == 3
    assert all(len(e) < 200 for e in errs)
    assert any("outside the project" in e for e in errs)


def test_the_answer_is_cleaned_and_cut_to_the_note_cap() -> None:
    a = parse({"question_id": "q1", "answer": "ok\u202e\x00\u200b done\r\nnext"})
    assert a.text == "ok done\nnext"
    big = parse({"question_id": "q1", "answer": "x" * 10_000})
    assert big.truncated and utf16_len(big.text) <= A.MAX_ANSWER
    assert big.text.endswith("…")
    # the note the page gets stays inside the channel's cap
    assert utf16_len(A.ANSWER_PREFIX + big.text) <= MAX_NOTE
    emoji = parse({"question_id": "q1", "answer": "\U0001f600" * 5000})
    assert utf16_len(emoji.text) <= A.MAX_ANSWER and emoji.truncated


@pytest.mark.parametrize(
    "path", ["/etc/passwd", "C:\\Windows\\x.py", "//srv/share/x.py", "../a.py"]
)
def test_paths_outside_the_project_are_refused(path: str) -> None:
    assert any(
        "outside the project" in e or "not valid" in e
        for e in errors({"question_id": "q1", "answer": "x", "path": path, "start": 1})
    )


def test_an_absolute_path_inside_the_project_is_taken() -> None:
    a = parse({"question_id": "q1", "answer": "x", "path": "/work/demo/src/a.py", "start": 2})
    assert a.rel == "src/a.py"


@pytest.mark.skipif(sys.platform != "win32", reason="a WSL project is a Windows UNC folder")
def test_a_wsl_project_maps_linux_paths() -> None:
    root = wsl_path("Ubuntu", "/home/me/demo")
    m = PathMapper("Ubuntu")
    a = A.parse_answer(
        {"question_id": "q1", "answer": "x", "path": "/home/me/demo/src/a.py", "start": 3},
        root,
        m.to_host,
        "/home/me/demo",
    )
    assert a.rel == "src/a.py" and Path(a.path or "") == root / "src" / "a.py"
    for outside in ("/home/me/other/a.py", "/etc/passwd", "/mnt/c/Users/x.py"):
        with pytest.raises(A.AnswerError) as e:
            A.parse_answer(
                {"question_id": "q1", "answer": "x", "path": outside, "start": 1},
                root,
                m.to_host,
                "/home/me/demo",
            )
        assert "outside the project" in e.value.errors[0]


# -- the hunk and the prompt -------------------------------------------------------------------
def test_a_hunks_span_is_its_changed_lines() -> None:
    f = facts()
    spans = [A.hunk_span(h) for h in f.hunks]
    assert spans == [A.HunkSpan("new", 5, 5), A.HunkSpan("new", 30, 31)]
    assert spans[1] and spans[1].lines == "30-31" and spans[0] and spans[0].lines == "5"
    deleted = facts(new=GONE)
    assert [A.hunk_span(h) for h in deleted.hunks] == [A.HunkSpan("old", 20, 20)]


def test_the_prompt_carries_the_id_the_file_and_the_tool() -> None:
    text = A.prompt_text("q3fa81c", "src/a.py", A.HunkSpan("new", 30, 31))
    assert text.startswith("Review question q3fa81c about a change in src/a.py lines 30-31.")
    assert "`answer_review_question`" in text and "question_id: q3fa81c" in text
    assert text.endswith("My question: ")
    gone = A.prompt_text("q1", "src/a.py", A.HunkSpan("old", 20, 20))
    assert "lines 20 of the old version were removed" in gone


# -- the notes ---------------------------------------------------------------------------------
def test_every_changed_hunk_offers_the_action() -> None:
    anns, remember = A.annotate_file([], facts())
    assert [a.hunk for a in anns] == [0, 1] and remember == {}
    assert all([x.id for x in a.actions] == ["ask"] and not a.notes for a in anns)
    assert anns[0].actions[0].label == "Ask the agent"


def test_a_pending_question_and_its_answer_are_notes_of_the_agent() -> None:
    pending = question()
    anns, _ = A.annotate_file([pending], facts())
    n = anns[0].notes[0]
    assert (n.text, n.author, n.outdated) == (A.PENDING_NOTE, "agent", False)
    assert anns[1].notes == ()
    pending.answer = "Retries."
    anns, _ = A.annotate_file([pending], facts())
    assert anns[0].notes[0].text == "Answer: Retries."
    # the notes survive the channel's cleaning: the author is one the page knows
    merged = clean("ask", anns, 2)
    assert merged[0].notes[0].text == "Answer: Retries."


def test_a_question_goes_outdated_when_its_hunk_changes() -> None:
    f = facts()
    digest = A.G.hunk_digest(f.hunks[0])
    q = question(digest=digest, answer="a")
    assert A.annotate_file([q], f)[0][0].notes[0].outdated is False
    later = facts(new=NEW.replace("line five\n", "line FIVE\n"))
    assert A.annotate_file([q], later)[0][0].notes[0].outdated is True


def test_a_question_without_a_digest_remembers_the_first_hunk_it_sees() -> None:
    f = facts()
    q = question(digest=None)
    anns, remember = A.annotate_file([q], f)
    assert (
        remember == {("q1", False): A.G.hunk_digest(f.hunks[0])} and not anns[0].notes[0].outdated
    )


def test_an_old_side_question_finds_its_deletion() -> None:
    f = facts(new=GONE)
    q = question(side="old", start=20, end=20)
    anns, _ = A.annotate_file([q], f)
    assert [len(a.notes) for a in anns] == [1]


def test_a_question_no_hunk_touches_is_not_shown() -> None:
    q = question(start=15, end=16)
    anns, _ = A.annotate_file([q], facts())
    assert all(not a.notes for a in anns)


def test_an_answer_about_other_lines_keeps_the_note_at_its_own_hunk() -> None:
    f = facts()
    key = path_key("/work/demo/src/a.py")
    # named lines no hunk touches: the note stays where the question was asked
    q = question(answer="x", alt_path=key, alt_rel="src/a.py", alt_start=9999, alt_end=9999)
    anns, _ = A.annotate_file([q], f)
    assert [n.text for a in anns for n in a.notes] == ["Answer (about src/a.py:9999): x"]
    assert [len(a.notes) for a in anns] == [1, 0]
    # named lines of a file this diff is not about: nothing there, still at its own hunk
    other = question(answer="x", alt_path="elsewhere", alt_rel="b.py", alt_start=3, alt_end=4)
    anns, _ = A.annotate_file([other], f)
    assert [len(a.notes) for a in anns] == [1, 0]
    assert anns[0].notes[0].text == "Answer (about b.py:3-4): x"
    # named lines of a hunk here: shown there as well, plainly
    both = question(answer="x", alt_path=key, alt_rel="src/a.py", alt_start=30, alt_end=31)
    anns, remember = A.annotate_file([both], f)
    assert [len(a.notes) for a in anns] == [1, 1]
    assert anns[1].notes[0].text == "Answer: x"
    assert set(remember) == {("q1", False), ("q1", True)}
    # the diff of the file the answer names shows it, the question's own file may be elsewhere
    away = question(path="elsewhere", answer="x", alt_path=key, alt_start=5, alt_end=5)
    anns, _ = A.annotate_file([away], f)
    assert [len(a.notes) for a in anns] == [1, 0]
