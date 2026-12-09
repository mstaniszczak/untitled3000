"""Ask the agent on the service side: the question store (bounded, per terminal, expiring),
the tool (transport-neutral ``handle``) and the annotation provider."""

from __future__ import annotations

import asyncio
import dataclasses
from pathlib import Path

import pytest

from untitled3000.core.diffdoc import from_texts
from untitled3000.core.paths import PathMapper, path_key
from untitled3000.core.review import ask as A
from untitled3000.core.review.annotations import facts_of, merge
from untitled3000.services.review import ask_tool as T
from untitled3000.services.review import run_provider
from untitled3000.services.review.ask_provider import AskProvider
from untitled3000.services.review.questions import (
    MAX_AGE_S,
    MAX_PER_TERMINAL,
    MAX_TERMINALS,
    QuestionRefused,
    QuestionStore,
)

OLD = "".join(f"line {i}\n" for i in range(1, 41))
NEW = OLD.replace("line 5\n", "line five\n").replace("line 30\n", "line thirty\nextra\n")


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def project(tmp_path: Path) -> Path:
    root = tmp_path / "demo"
    (root / "src").mkdir(parents=True)
    (root / "src" / "a.py").write_text(NEW, encoding="utf-8", newline="")
    return root


def ask(store: QuestionStore, root: Path, terminal: str = "t1", **kw: object) -> A.Question:
    base = dict(
        id=store.new_id(), terminal=terminal, root=path_key(root),
        path=path_key(root / "src" / "a.py"), rel="src/a.py", side="new", start=5, end=5,
        digest=None, asked=store.now(),
    )  # fmt: skip
    q = A.Question(**{**base, **kw})  # type: ignore[arg-type]
    store.add(q)
    return q


def context(root: Path, store: QuestionStore, terminal: str = "t1", **kw: object) -> T.AskContext:
    return T.AskContext(root, PathMapper().to_host, str(root), terminal, store, **kw)  # type: ignore[arg-type]


# -- the store ---------------------------------------------------------------------------------
def test_ids_are_short_and_not_reused(tmp_path: Path) -> None:
    s = QuestionStore()
    ids = {s.new_id() for _ in range(50)}
    assert all(len(i) == 7 and i[0] == "q" and A.valid_id(i) for i in ids)
    q = ask(s, tmp_path)
    assert s.new_id() != q.id


def test_the_store_is_bounded(tmp_path: Path) -> None:
    s = QuestionStore()
    for _ in range(MAX_PER_TERMINAL + 5):
        ask(s, tmp_path)
    assert len(s.questions()) == MAX_PER_TERMINAL
    for i in range(MAX_TERMINALS + 4):
        ask(s, tmp_path / f"p{i}", terminal=f"t{i}")
    assert len({(q.root, q.terminal) for q in s.questions()}) <= MAX_TERMINALS


def test_a_question_expires(tmp_path: Path) -> None:
    clock = Clock()
    s = QuestionStore(clock)
    q = ask(s, tmp_path)
    clock.t += MAX_AGE_S - 1
    assert [x.id for x in s.questions()] == [q.id]
    clock.t += 2
    assert s.questions() == []
    with pytest.raises(QuestionRefused, match="expired"):
        s.answer(tmp_path, "t1", A.Answer(q.id, "late"))


def test_an_answer_needs_the_terminal_and_the_project_of_the_question(tmp_path: Path) -> None:
    s = QuestionStore()
    q = ask(s, tmp_path)
    for root, terminal in [(tmp_path, "t2"), (tmp_path / "other", "t1")]:
        with pytest.raises(QuestionRefused, match="Unknown or expired"):
            s.answer(root, terminal, A.Answer(q.id, "x"))
    with pytest.raises(QuestionRefused):
        s.answer(tmp_path, "t1", A.Answer("qffffff", "x"))
    assert s.questions()[0].answer is None


def test_a_question_is_answered_once_and_the_answer_is_a_copy(tmp_path: Path) -> None:
    s = QuestionStore()
    q = ask(s, tmp_path)
    got = s.answer(tmp_path, "t1", A.Answer(q.id, "first"))
    assert got.answer == "first" and got.answered is not None
    with pytest.raises(QuestionRefused, match="already answered"):
        s.answer(tmp_path, "t1", A.Answer(q.id, "second"))
    got.answer = "mutated"  # a copy: the store's question is not affected
    assert s.questions()[0].answer == "first"


def test_an_answer_with_lines_keeps_the_question_where_it_was_asked(tmp_path: Path) -> None:
    s = QuestionStore()
    q = ask(s, tmp_path, digest="d")
    before = q.path
    other = tmp_path / "src" / "b.py"
    got = s.answer(tmp_path, "t1", A.Answer(q.id, "x", str(other), "src/b.py", 7, 9))
    assert (got.path, got.start, got.end, got.digest) == (before, 5, 5, "d")
    assert (got.alt_path, got.alt_rel, got.alt_start, got.alt_end, got.alt_digest) == (
        path_key(other), "src/b.py", 7, 9, None,
    )  # fmt: skip
    assert s.for_file(path_key(other))[0].id == q.id and s.for_file(before)[0].id == q.id


def test_dropping_a_terminal_forgets_its_questions(tmp_path: Path) -> None:
    s = QuestionStore()
    ask(s, tmp_path / "a")
    ask(s, tmp_path / "b")
    assert s.drop_terminal("t1", tmp_path / "a") and not s.drop_terminal("t1", tmp_path / "a")
    assert len(s.questions()) == 1
    assert s.drop_terminal("t1") and s.questions() == []


# -- the tool ----------------------------------------------------------------------------------
def test_the_definition_says_when_to_call_it() -> None:
    d = T.definition()
    assert d["name"] == "answer_review_question"
    assert (
        "question id" in d["description"] and "Do not call it for anything else" in d["description"]
    )
    assert d["inputSchema"]["required"] == ["question_id", "answer"]
    assert set(d["inputSchema"]["properties"]) == {"question_id", "answer", "path", "start", "end"}


def test_a_good_answer_is_kept_and_the_caller_told(tmp_path: Path) -> None:
    root, store, got = project(tmp_path), QuestionStore(), []
    q = ask(store, root)
    r = T.handle(
        {"question_id": q.id, "answer": "Retries."}, context(root, store, answered=got.append)
    )
    assert r == T.ToolResult(f"Answer received for question {q.id}.")
    assert [x.answer for x in got] == ["Retries."] and got[0].id == q.id
    assert store.questions()[0].answer == "Retries."


def test_a_long_answer_is_cut_and_the_model_is_told(tmp_path: Path) -> None:
    root, store = project(tmp_path), QuestionStore()
    q = ask(store, root)
    r = T.handle({"question_id": q.id, "answer": "x" * 9000}, context(root, store))
    assert not r.is_error and "shortened" in r.text
    assert len(store.questions()[0].answer or "") <= A.MAX_ANSWER


def test_an_unknown_or_expired_id_is_a_readable_error(tmp_path: Path) -> None:
    root, store, got = project(tmp_path), QuestionStore(), []
    r = T.handle(
        {"question_id": "qdeadbe", "answer": "x"}, context(root, store, answered=got.append)
    )
    assert r.is_error and "Unknown or expired" in r.text and "qdeadbe" in r.text
    assert "answer in the terminal" in r.text and len(r.text) < 300 and got == []


def test_another_terminals_question_is_unknown(tmp_path: Path) -> None:
    root, store = project(tmp_path), QuestionStore()
    q = ask(store, root, terminal="t1")
    r = T.handle({"question_id": q.id, "answer": "x"}, context(root, store, terminal="t2"))
    assert r.is_error and store.questions()[0].answer is None


def test_a_bad_call_keeps_nothing_and_says_what_is_wrong(tmp_path: Path) -> None:
    root, store = project(tmp_path), QuestionStore()
    q = ask(store, root)
    r = T.handle(
        {"question_id": q.id, "answer": "x", "path": "../x.py", "start": 1}, context(root, store)
    )
    assert r.is_error and "outside the project" in r.text and "Fix these" in r.text
    assert store.questions()[0].answer is None
    assert T.handle(["x"], context(root, store)).is_error
    assert T.handle({"question_id": q.id}, context(root, store)).is_error


def test_a_failing_receiver_does_not_fail_the_call(tmp_path: Path) -> None:
    root, store = project(tmp_path), QuestionStore()
    q = ask(store, root)

    def boom(_q: A.Question) -> None:
        raise RuntimeError("x")

    r = T.handle({"question_id": q.id, "answer": "x"}, context(root, store, answered=boom))
    assert not r.is_error


# -- the provider ------------------------------------------------------------------------------
def facts(path: Path, new: str = NEW):
    return facts_of(
        from_texts(OLD, new),
        path="src/a.py",
        kind="agent",
        worktree=path,
        old_text=OLD,
        new_text=new,
    )


def run(provider: AskProvider, f):
    async def go():
        return await run_provider(provider, f)

    return asyncio.run(go())


def test_the_provider_offers_the_action_and_shows_pending_then_answer(tmp_path: Path) -> None:
    root, store = project(tmp_path), QuestionStore()
    f = facts(root / "src" / "a.py")
    q = ask(store, root, digest=A.G.hunk_digest(f.hunks[0]))
    provider = AskProvider(store)

    def notes():
        merged = merge([("ask", run(provider, f) or ())], len(f.hunks))
        return merged, [(n.text, n.outdated) for n in merged[0].notes]

    merged, shown = notes()
    assert shown == [(A.PENDING_NOTE, False)]
    assert [(p, a.id) for m in merged for p, a in m.actions] == [("ask", "ask"), ("ask", "ask")]
    T.handle({"question_id": q.id, "answer": "Because."}, context(root, store))
    assert notes()[1] == [("Answer: Because.", False)]
    later = facts(root / "src" / "a.py", NEW.replace("line five\n", "line FIVE\n"))
    merged = merge([("ask", run(provider, later) or ())], len(later.hunks))
    assert merged[0].notes[0].outdated is True


def test_an_answer_with_its_own_lines_lands_on_that_hunk(tmp_path: Path) -> None:
    root, store = project(tmp_path), QuestionStore()
    q = ask(store, root)  # asked about line 5 ...
    T.handle(
        {"question_id": q.id, "answer": "see here", "path": "src/a.py", "start": 30, "end": 31},
        context(root, store),
    )  # ... answered about the second hunk
    f = facts(root / "src" / "a.py")
    merged = merge([("ask", run(AskProvider(store), f) or ())], len(f.hunks))
    assert [(m.hunk, len(m.notes)) for m in merged] == [(0, 1), (1, 1)]  # both places
    assert store.questions()[0].alt_digest == A.G.hunk_digest(f.hunks[1])  # remembered


def test_the_provider_has_nothing_for_other_files_or_when_off(tmp_path: Path) -> None:
    root, store = project(tmp_path), QuestionStore()
    ask(store, root)
    other = run(AskProvider(store), facts(root / "src" / "other.py"))
    assert other is not None and all(not a.notes for a in other)  # the action only
    assert run(AskProvider(store, lambda: False), facts(root / "src" / "a.py")) == ()
    detached = dataclasses.replace(facts(root / "src" / "a.py"), worktree=None)
    assert run(AskProvider(store), detached) == ()


def test_the_action_calls_the_ui_and_refuses_without_one(tmp_path: Path) -> None:
    root, store, got = project(tmp_path), QuestionStore(), []
    f = facts(root / "src" / "a.py")
    provider = AskProvider(store, on_ask=lambda facts, hunk: got.append((facts, hunk.index)))
    assert asyncio.run(provider.on_action("ask", f.hunks[1], None, f)) is None
    assert got == [(f, 1)]
    with pytest.raises(ValueError):
        asyncio.run(provider.on_action("other", f.hunks[1], None, f))
    with pytest.raises(ValueError):
        asyncio.run(AskProvider(store).on_action("ask", f.hunks[1], None, f))
    with pytest.raises(ValueError):
        asyncio.run(
            AskProvider(store, lambda: False, lambda *_: None).on_action("ask", f.hunks[1], None, f)
        )


@pytest.mark.parametrize(
    "named",
    [
        {"path": "src/a.py", "start": 9999},  # lines no hunk touches
        {"path": "src/nodiff.py", "start": 3, "end": 4},  # a file without a diff
    ],
)
def test_an_accepted_answer_always_shows_at_the_question(tmp_path: Path, named: dict) -> None:
    root, store = project(tmp_path), QuestionStore()
    (root / "src" / "nodiff.py").write_text("x" * 5, encoding="utf-8")
    f = facts(root / "src" / "a.py")
    q = ask(store, root, digest=A.G.hunk_digest(f.hunks[0]))
    r = T.handle({"question_id": q.id, "answer": "Because.", **named}, context(root, store))
    assert not r.is_error
    merged = merge([("ask", run(AskProvider(store), f) or ())], len(f.hunks))
    texts = [n.text for m in merged for n in m.notes]
    assert (
        len(texts) == 1 and texts[0].startswith("Answer (about ") and texts[0].endswith("Because.")
    )
    assert merged[0].notes[0].outdated is False


def test_an_answer_refreshes_the_terminals_place_in_the_bounds(tmp_path: Path) -> None:
    s = QuestionStore()
    first = ask(s, tmp_path / "p0", terminal="t0")
    for i in range(1, MAX_TERMINALS):
        ask(s, tmp_path / f"p{i}", terminal=f"t{i}")
    s.answer(tmp_path / "p0", "t0", A.Answer(first.id, "x"))  # in use: no longer the oldest
    ask(s, tmp_path / "new", terminal="tn")
    assert {q.terminal for q in s.questions()} >= {"t0", "tn"}
    assert "t1" not in {q.terminal for q in s.questions()}


def test_two_windows_on_one_project_do_not_share_terminal_ids(tmp_path: Path) -> None:
    s = QuestionStore()
    a = ask(s, tmp_path, scope="w1")
    b = ask(s, tmp_path, scope="w2")  # same root, same terminal id "t1"
    assert len(s.questions()) == 2
    with pytest.raises(QuestionRefused):
        s.answer(tmp_path, "t1", A.Answer(a.id, "x"), scope="w2")  # w2 has not asked a
    s.answer(tmp_path, "t1", A.Answer(a.id, "x"), scope="w1")
    assert s.drop_terminal("t1", tmp_path, scope="w1")
    assert [q.id for q in s.questions()] == [b.id]
    assert s.remove(b.id, scope="w1") is False and s.remove(b.id, scope="w2") is True
    assert s.questions() == []
