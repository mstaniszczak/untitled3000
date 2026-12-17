"""Ask the agent (``core/review/ask.py``): the prompt and the notes of the questions (review
threads with ``origin == "ask"``; the answer's arguments are tested with the threads')."""

from __future__ import annotations

from pathlib import Path

from untitled3000.core.diffdoc import from_texts
from untitled3000.core.review import ask as A
from untitled3000.core.review import threads as T
from untitled3000.core.review.annotations import clean, facts_of

OLD = "".join(f"line {i}\n" for i in range(1, 41))
NEW = OLD.replace("line 5\n", "line five\n").replace("line 30\n", "line thirty\nextra\n")
GONE = OLD.replace("line 20\n", "")


def facts(old: str = OLD, new: str = NEW, kind: str = "working"):
    return facts_of(
        from_texts(old, new),
        path="src/a.py",
        kind=kind,
        worktree=Path("/work/demo/src/a.py"),
        old_text=old,
        new_text=new,
    )


def question(
    side: str = "new", start: int = 5, lines: list[str] | None = None, answer: str | None = None,
    about: tuple[str, int, int] | None = None, text: str = OLD,
) -> T.Thread:  # fmt: skip
    src = T.side_lines(text) or []
    got = lines if lines is not None else src[start - 1 : start]
    th = T.make_thread(
        "q1", "ask", "src/a.py", T.Scope("file"), side, start, got,
        T.Message("m1", "user", 1, "why?"), now=1,
    )  # fmt: skip
    if answer is not None:
        th.messages.append(T.Message("m2", "agent", 2, answer, about))
    return th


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
def annotate(threads, f=None):
    return A.annotate_threads(threads, f or facts(), "src/a.py")


def test_every_changed_hunk_offers_the_action() -> None:
    anns = annotate([])
    assert [a.hunk for a in anns] == [0, 1]
    assert all([x.id for x in a.actions] == ["ask"] and not a.notes for a in anns)
    assert anns[0].actions[0].label == "Ask the agent"


def test_a_pending_question_and_its_answer_are_notes_of_the_agent() -> None:
    new_line_5 = question(text=NEW)  # asked about the line as it is now
    n = annotate([new_line_5])[0].notes[0]
    assert (n.text, n.author, n.outdated) == (A.PENDING_NOTE, "agent", False)
    assert annotate([new_line_5])[1].notes == ()
    answered = question(text=NEW, answer="Retries.")
    anns = annotate([answered])
    assert anns[0].notes[0].text == "Answer: Retries."
    merged = clean("ask", anns, 2)  # the notes survive the channel's cleaning
    assert merged[0].notes[0].text == "Answer: Retries."


def test_a_question_goes_outdated_when_its_lines_change() -> None:
    q = question(text=NEW, answer="a")
    assert annotate([q])[0].notes[0].outdated is False
    later = facts(new=NEW.replace("line five\n", "line FIVE\n"))
    assert annotate([q], later)[0].notes[0].outdated is True


def test_a_question_that_moved_is_found_again() -> None:
    q = question(text=NEW, answer="a")
    moved = facts(new="new top\n" + NEW)
    anns = annotate([q], moved)
    assert [len(a.notes) for a in anns] == [1, 0] and anns[0].notes[0].outdated is False


def test_an_old_side_question_finds_its_deletion() -> None:
    q = question(side="old", start=20, text=OLD)
    assert [len(a.notes) for a in annotate([q], facts(new=GONE))] == [1]


def test_a_question_no_hunk_touches_is_not_shown() -> None:
    q = question(start=15, text=NEW)
    assert all(not a.notes for a in annotate([q]))


def test_a_question_of_another_file_is_not_shown() -> None:
    q = question(text=NEW)
    q.path = "src/b.py"
    assert all(not a.notes for a in annotate([q]))


def test_on_an_agent_diff_questions_are_threads_not_notes() -> None:
    q = question(text=NEW, answer="x")
    anns = annotate([q], facts(kind="agent"))
    assert [a.hunk for a in anns] == [0, 1] and all(not a.notes for a in anns)
    assert anns[0].actions  # the button stays


def test_an_answer_about_other_lines_keeps_the_note_at_its_own_hunk() -> None:
    # named lines no hunk touches: the note stays where the question was asked
    q = question(text=NEW, answer="x", about=("src/a.py", 9999, 9999))
    anns = annotate([q])
    assert [n.text for a in anns for n in a.notes] == ["Answer (about src/a.py:9999): x"]
    assert [len(a.notes) for a in anns] == [1, 0]
    # named lines of a file this diff is not about: nothing there, still at its own hunk
    other = question(text=NEW, answer="x", about=("b.py", 3, 4))
    anns = annotate([other])
    assert [len(a.notes) for a in anns] == [1, 0]
    assert anns[0].notes[0].text == "Answer (about b.py:3-4): x"
    # named lines of a hunk here: shown there as well, plainly
    both = question(text=NEW, answer="x", about=("src/a.py", 30, 31))
    anns = annotate([both])
    assert [len(a.notes) for a in anns] == [1, 1]
    assert anns[1].notes[0].text == "Answer: x"
    # the diff of the file the answer names shows it, the question's own file may be elsewhere
    away = question(text=NEW, answer="x", about=("src/a.py", 5, 5))
    away.path = "elsewhere.py"
    anns = annotate([away])
    assert [len(a.notes) for a in anns] == [1, 0] and anns[0].notes[0].text == "Answer: x"


def test_the_typed_question_is_what_follows_the_prefill() -> None:
    text = A.prompt_text("q1", "a.py", A.HunkSpan("new", 1, 1))
    assert A.typed_question(text + " why? ") == "why?" and A.typed_question("nothing") == ""


def test_an_answered_question_offers_resolve_and_a_resolved_one_shows_nothing() -> None:
    answered = question(text=NEW, answer="Retries.")
    anns = annotate([answered])
    assert [a.id for a in anns[0].actions] == ["ask", "resolve"]
    assert [a.id for a in anns[1].actions] == ["ask"]  # no question there
    pending = question(text=NEW)
    assert [a.id for a in annotate([pending])[0].actions] == ["ask"]  # nothing to resolve yet
    answered.resolved = True
    anns = annotate([answered])
    assert anns[0].notes == () and [a.id for a in anns[0].actions] == ["ask"]
    # on an agent diff the button stays, the question is a thread of the page
    agent = annotate([question(text=NEW, answer="x")], facts(kind="agent"))
    assert [a.id for a in agent[0].actions] == ["ask"]
