"""The review thread store (``services/review/thread_store.py``): files, merge, bounds,
pruning, the awaiting rules."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from untitled3000.core import history_policy as hp
from untitled3000.core.review import threads as T
from untitled3000.services.review import thread_store as S

LINES = [f"line {i}" for i in range(1, 20)]


class Clock:
    def __init__(self) -> None:
        self.t = 1_700_000_000.0

    def __call__(self) -> float:
        return self.t


@pytest.fixture
def root(tmp_path: Path) -> Path:
    r = tmp_path / "proj"
    r.mkdir()
    return r


@pytest.fixture
def clock() -> Clock:
    return Clock()


def store(tmp_path: Path, clock: Clock) -> S.ThreadStore:
    return S.ThreadStore(None, tmp_path / "data", clock=clock, monotonic=clock)


def thread(st: S.ThreadStore, scope: T.Scope | None = None, tid: str | None = None) -> T.Thread:
    return T.make_thread(
        tid or st.new_id(),
        "comment",
        "a.py",
        scope or T.Scope("agent", "cp-1-aaaa"),
        "new",
        3,
        LINES[2:5],
        T.Message("m00001", "user", 1_700_000_000, "why?"),
        now=1_700_000_000,
    )


def files(tmp_path: Path, root: Path) -> list[Path]:
    d = tmp_path / "data" / hp.project_id(str(root))
    return sorted(d.glob("*.json")) if d.is_dir() else []


def test_create_saves_and_reloads(tmp_path, root, clock):
    st = store(tmp_path, clock)
    t = thread(st)
    st.create(root, t)
    st.flush()
    assert [p.stem for p in files(tmp_path, root)] == [t.id]
    again = store(tmp_path, clock)
    again.ensure_loaded(root)
    got = again.threads(root, "a.py")
    assert [x.id for x in got] == [t.id] and got[0].messages[0].text == "why?"
    assert again.open_counts(root) == {"a.py": 1}


def test_corrupt_and_foreign_files_are_ignored(tmp_path, root, clock):
    st = store(tmp_path, clock)
    st.create(root, thread(st))
    st.flush()
    d = files(tmp_path, root)[0].parent
    (d / "tbad00001.json").write_text("{not json", encoding="utf-8")
    (d / "tfore0001.json").write_text(json.dumps({"version": 9, "id": "tfore0001"}))
    (d / "twrong001.json").write_text(
        json.dumps(T.to_file(thread(st, tid="tother0001"))), encoding="utf-8"
    )  # the name does not match the id
    again = store(tmp_path, clock)
    again.ensure_loaded(root)
    assert len(again.threads(root)) == 1


def test_resolve_and_messages_persist(tmp_path, root, clock):
    st = store(tmp_path, clock)
    t = thread(st)
    st.create(root, t)
    st.add_message(t.id, "agent", "because")
    st.set_resolved(t.id, True)
    st.flush()
    again = store(tmp_path, clock)
    again.ensure_loaded(root)
    got = again.get(t.id)
    assert (
        got is not None and got.resolved and [m.author for m in got.messages] == ["user", "agent"]
    )
    assert again.open_counts(root) == {}


def test_save_merges_a_newer_file(tmp_path, root, clock):
    a, b = store(tmp_path, clock), store(tmp_path, clock)
    t = thread(a)
    a.create(root, t)
    a.flush()
    b.ensure_loaded(root)
    b.add_message(t.id, "user", "from b")
    b.flush()
    a.add_message(t.id, "agent", "from a")  # a's rev is behind the file's
    a.flush()
    again = store(tmp_path, clock)
    again.ensure_loaded(root)
    texts = [m.text for m in again.get(t.id).messages]  # type: ignore[union-attr]
    assert set(texts) == {"why?", "from b", "from a"}


def reply(tid: str, text: str = "ok") -> T.Reply:
    return T.Reply(tid, text)


def test_reply_needs_the_prompt_of_that_terminal_and_window(tmp_path, root, clock):
    st = store(tmp_path, clock)
    t = thread(st)
    st.create(root, t)
    with pytest.raises(S.ThreadRefused):
        st.reply(root, "term1", reply(t.id))  # nobody asked
    st.arm(t.id, "term1", "w1")
    with pytest.raises(S.ThreadRefused):
        st.reply(root, "term2", reply(t.id), scope="w1")
    with pytest.raises(S.ThreadRefused):
        st.reply(root, "term1", reply(t.id), scope="w2")
    with pytest.raises(S.ThreadRefused):
        st.reply(root / "other", "term1", reply(t.id), scope="w1")
    got = st.reply(root, "term1", reply(t.id, "done"), scope="w1")
    assert got.messages[-1].author == "agent" and got.messages[-1].text == "done"


def test_three_replies_per_prompt_then_rearm(tmp_path, root, clock):
    st = store(tmp_path, clock)
    t = thread(st)
    st.create(root, t)
    st.arm(t.id, "t1")
    for i in range(T.MAX_REPLIES):
        st.reply(root, "t1", reply(t.id, f"r{i}"))
    with pytest.raises(S.ThreadRefused):
        st.reply(root, "t1", reply(t.id))
    st.arm(t.id, "t1")  # the user's next message
    st.reply(root, "t1", reply(t.id))


def test_reply_expires_and_resolved_refuses(tmp_path, root, clock):
    st = store(tmp_path, clock)
    t = thread(st)
    st.create(root, t)
    st.arm(t.id, "t1")
    clock.t += S.MAX_AGE_S + 1
    with pytest.raises(S.ThreadRefused):
        st.reply(root, "t1", reply(t.id))
    st.arm(t.id, "t1")
    st.set_resolved(t.id, True)
    with pytest.raises(S.ThreadRefused, match="resolved"):
        st.reply(root, "t1", reply(t.id))


def test_drop_terminal_clears_awaiting_keeps_thread(tmp_path, root, clock):
    st = store(tmp_path, clock)
    t = thread(st)
    st.create(root, t)
    st.arm(t.id, "t1", "w1")
    assert st.drop_terminal("t1", root, scope="w1")
    assert not st.is_awaiting(t.id) and st.get(t.id) is not None
    assert not st.drop_terminal("t1")


def test_message_cap(tmp_path, root, clock):
    st = store(tmp_path, clock)
    t = thread(st)
    st.create(root, t)
    for _ in range(T.MAX_MESSAGES - 1):
        st.add_message(t.id, "user", "x")
    with pytest.raises(S.ThreadRefused):
        st.add_message(t.id, "user", "x")
    st.arm(t.id, "t1")
    with pytest.raises(S.ThreadRefused):
        st.reply(root, "t1", reply(t.id))
    assert st.is_awaiting(t.id)  # the refused reply used nothing


def test_thread_bound_drops_resolved_first(tmp_path, root, clock, monkeypatch):
    monkeypatch.setattr(S, "MAX_THREADS", 3)
    st = store(tmp_path, clock)
    ts = [thread(st) for _ in range(3)]
    for t in ts:
        st.create(root, t)
    st.set_resolved(ts[1].id, True)
    st.create(root, thread(st))
    assert st.get(ts[1].id) is None and len(st.threads(root)) == 3
    with pytest.raises(S.ThreadRefused):
        st.create(root, thread(st))


def test_pruning_deletes_resolved_detaches_open(tmp_path, root, clock):
    st = store(tmp_path, clock)
    open_t, done_t, other = thread(st), thread(st), thread(st, T.Scope("agent", "cp-2-bbbb"))
    for t in (open_t, done_t, other):
        st.create(root, t)
    st.set_resolved(done_t.id, True)
    st.flush()
    st.checkpoints_pruned(root, {"cp-1-aaaa"})
    st.flush()
    assert st.get(done_t.id) is None
    d = st.get(open_t.id)
    assert d is not None and d.scope.kind == "file" and d.scope.was == "cp-1-aaaa"
    assert st.get(other.id).scope.kind == "agent"  # type: ignore[union-attr]
    names = {p.stem for p in files(tmp_path, root)}
    assert names == {open_t.id, other.id}


def test_load_reconciles_with_live_checkpoints(tmp_path, root, clock):
    st = store(tmp_path, clock)
    open_t, done_t = thread(st), thread(st)
    st.create(root, open_t)
    st.create(root, done_t)
    st.set_resolved(done_t.id, True)
    st.flush()
    again = store(tmp_path, clock)
    again.ensure_loaded(root, live_checkpoints={"cp-9-zzzz"})
    again.flush()
    assert again.get(done_t.id) is None
    assert again.get(open_t.id).scope.kind == "file"  # type: ignore[union-attr]


def test_old_resolved_file_threads_age_out(tmp_path, root, clock):
    st = store(tmp_path, clock)
    t = thread(st, T.Scope("file"))
    st.create(root, t)
    st.set_resolved(t.id, True)
    st.flush()
    clock.t += (S.RESOLVED_FILE_DAYS + 1) * 86400
    again = store(tmp_path, clock)
    again.ensure_loaded(root)
    again.flush()
    assert again.get(t.id) is None and files(tmp_path, root) == []


def test_copies_do_not_alias(tmp_path, root, clock):
    st = store(tmp_path, clock)
    t = thread(st)
    st.create(root, t)
    got = st.get(t.id)
    got.messages.clear()  # type: ignore[union-attr]
    assert len(st.get(t.id).messages) == 1  # type: ignore[union-attr]


# -- review fixes ---------------------------------------------------------------------------------
def test_a_retracted_message_does_not_come_back_from_the_file(tmp_path, root, clock):
    st = store(tmp_path, clock)
    t = thread(st)
    st.create(root, t)
    st.add_message(t.id, "user", "second")
    st.flush()  # the file holds both messages
    assert st.retract_last_user(t.id)
    st.add_message(t.id, "user", "third")  # a later save merges with the file
    st.flush()
    texts = [m.text for m in st.get(t.id).messages]  # type: ignore[union-attr]
    assert texts == ["why?", "third"]
    again = store(tmp_path, clock)
    again.ensure_loaded(root)
    assert [m.text for m in again.get(t.id).messages] == ["why?", "third"]  # type: ignore[union-attr]


def test_a_reopened_thread_is_not_resolved_again_by_the_file(tmp_path, root, clock):
    st = store(tmp_path, clock)
    t = thread(st)
    st.create(root, t)
    st.set_resolved(t.id, True)
    st.flush()
    st.set_resolved(t.id, False)
    st.add_message(t.id, "user", "again")
    st.flush()
    again = store(tmp_path, clock)
    again.ensure_loaded(root)
    assert not again.get(t.id).resolved  # type: ignore[union-attr]


def test_a_delete_after_a_queued_save_leaves_no_file(tmp_path, root, clock):
    st = store(tmp_path, clock)
    t = thread(st)
    st.create(root, t)  # queued, maybe not written yet
    st.set_resolved(t.id, True)
    st.checkpoints_pruned(root, {"cp-1-aaaa"})  # resolved + anchored: deleted
    st.flush()
    assert files(tmp_path, root) == [] and st.get(t.id) is None


def test_the_worker_gets_a_copy_not_the_live_thread(tmp_path, root, clock):
    st = store(tmp_path, clock)
    t = thread(st)
    st.create(root, t)
    t.messages.clear()  # the caller's object is not the stored one
    st.flush()
    assert len(st.get(t.id).messages) == 1  # type: ignore[union-attr]


def test_a_thread_file_never_exceeds_its_size_bound(tmp_path, root, clock, monkeypatch):
    monkeypatch.setattr(S, "MAX_FILE_BYTES", 2000)
    st = store(tmp_path, clock)
    t = thread(st)
    st.create(root, t)
    with pytest.raises(S.ThreadRefused, match="too long"):
        for _ in range(50):
            st.add_message(t.id, "user", "x" * 300)
    assert len(st.get(t.id).messages) < 50  # type: ignore[union-attr]
    big = thread(st)
    big.messages[0].text = "y" * 5000
    with pytest.raises(S.ThreadRefused):
        st.create(root, big)


def test_an_empty_live_checkpoint_list_means_unknown(tmp_path, root, clock):
    st = store(tmp_path, clock)
    t = thread(st)
    st.create(root, t)
    st.flush()
    again = store(tmp_path, clock)
    again.ensure_loaded(root, live_checkpoints=set())
    assert again.get(t.id).scope.kind == "agent"  # type: ignore[union-attr]


def test_hostile_times_in_a_file_are_capped(tmp_path, root, clock):
    st = store(tmp_path, clock)
    t = thread(st)
    st.create(root, t)
    st.flush()
    path = files(tmp_path, root)[0]
    data = json.loads(path.read_text(encoding="utf-8"))
    data["messages"][0]["t"] = 1 << 62
    data["updated"] = 1 << 62
    path.write_text(json.dumps(data), encoding="utf-8")
    again = store(tmp_path, clock)
    again.ensure_loaded(root)
    assert again.get(t.id) is None or again.get(t.id).messages[0].t < (1 << 40)  # type: ignore[union-attr]
    md = T.to_markdown(
        T.make_thread(
            "t1", "comment", "a", T.Scope(), "new", 1, ["x"], T.Message("m1", "user", 1 << 62, "hi")
        )
    )
    assert "?" in md  # the clock cannot format it: no exception


def test_an_unanswered_question_goes_with_its_terminal_or_a_restart(tmp_path, root, clock):
    st = store(tmp_path, clock)
    q = T.make_thread(
        "q111111", "ask", "a.py", T.Scope("file"), "new", 3, ["x"],
        T.Message("m1", "user", 1_700_000_000, "why?"), now=1_700_000_000,
    )  # fmt: skip
    st.create(root, q, arm=("t1", "w1"))
    assert st.get(q.id) is not None and st.threads(root)
    st.drop_terminal("t1", root, scope="w1")
    assert st.threads(root) == [] and st.get(q.id) is None  # nobody can answer it any more
    st.flush()
    assert files(tmp_path, root) == []
    # asked in a run that is over: gone at load
    st2 = store(tmp_path, clock)
    q2 = thread(st2, tid="q222222")
    q2.origin = "ask"
    st2.create(root, q2, arm=("t1", ""))
    st2.flush()
    again = store(tmp_path, clock)
    again.ensure_loaded(root)
    assert again.get("q222222") is None


def test_an_expired_awaiting_drops_the_unanswered_question(tmp_path, root, clock):
    st = store(tmp_path, clock)
    q = thread(st, tid="q333333")
    q.origin = "ask"
    st.create(root, q, arm=("t1", ""))
    clock.t += S.MAX_AGE_S + 1
    assert st.threads(root) == []


def test_an_answered_question_stays_and_can_be_resolved(tmp_path, root, clock):
    st = store(tmp_path, clock)
    q = thread(st, tid="q444444")
    q.origin = "ask"
    st.create(root, q, arm=("t1", ""))
    st.reply(root, "t1", T.Reply(q.id, "because"))
    clock.t += S.MAX_AGE_S + 1
    assert [t.id for t in st.threads(root)] == [q.id]
    st.set_resolved(q.id, True)
    assert st.open_counts(root) == {}


def test_the_cap_evicts_answered_questions_before_refusing(tmp_path, root, clock, monkeypatch):
    monkeypatch.setattr(S, "MAX_THREADS", 2)
    st = store(tmp_path, clock)
    q = thread(st, tid="q555555")
    q.origin = "ask"
    st.create(root, q, arm=("t1", ""))
    st.reply(root, "t1", T.Reply(q.id, "answer"))
    st.create(root, thread(st))
    st.create(root, thread(st))  # over the bound: the answered question goes
    assert st.get(q.id) is None and len(st.threads(root)) == 2
    with pytest.raises(S.ThreadRefused):
        st.create(root, thread(st))


def test_resolved_agent_threads_age_out_too(tmp_path, root, clock):
    st = store(tmp_path, clock)
    t = thread(st)
    st.create(root, t)
    st.set_resolved(t.id, True)
    st.flush()
    clock.t += (S.RESOLVED_FILE_DAYS + 1) * 86400
    again = store(tmp_path, clock)
    again.ensure_loaded(root)
    assert again.get(t.id) is None


def test_loading_keeps_at_most_the_bound(tmp_path, root, clock, monkeypatch):
    st = store(tmp_path, clock)
    for _ in range(6):
        st.create(root, thread(st))
    st.flush()
    monkeypatch.setattr(S, "MAX_THREADS", 4)
    again = store(tmp_path, clock)
    again.ensure_loaded(root)
    assert len(again.threads(root)) == 4


def test_paths_are_not_resolved_on_the_read_path(tmp_path, root, clock, monkeypatch):
    st = store(tmp_path, clock)
    st.create(root, thread(st))
    monkeypatch.setattr(Path, "resolve", lambda *a, **k: (_ for _ in ()).throw(AssertionError))
    rel, found = st.for_file(root / "a.py")
    assert rel == "a.py" and len(found) == 1


def test_a_merge_never_writes_a_file_the_loader_refuses(tmp_path, root, clock):
    a, b = store(tmp_path, clock), store(tmp_path, clock)
    t = thread(a)
    a.create(root, t)
    a.flush()
    b.ensure_loaded(root)
    big = "x" * 9000
    for _ in range(20):  # ~180 KB each: fine alone, too much together
        a.add_message(t.id, "user", big)
        b.add_message(t.id, "user", big)
    a.flush()
    b.flush()
    again = store(tmp_path, clock)
    again.ensure_loaded(root)
    got = again.get(t.id)
    assert got is not None  # the thread did not vanish
    (path,) = files(tmp_path, root)
    assert path.stat().st_size <= S.MAX_FILE_BYTES


def test_a_thread_filled_up_to_the_limit_is_read_back(tmp_path, root, clock):
    """The size check measures the file as it is written (indented): a thread that was let
    grow up to the limit must never be a file the loader refuses (it would vanish)."""
    st = store(tmp_path, clock)
    t = thread(st)
    st.create(root, t)
    with pytest.raises(S.ThreadRefused):
        for _ in range(T.MAX_MESSAGES):  # small messages: the limit is met almost exactly
            st.add_message(t.id, "user", "x" * 2600)
    st.flush()
    (path,) = files(tmp_path, root)
    assert path.stat().st_size <= S.MAX_FILE_BYTES
    again = store(tmp_path, clock)
    again.ensure_loaded(root)
    assert again.get(t.id) is not None


def test_the_measured_size_is_the_written_size(tmp_path, root, clock):
    st = store(tmp_path, clock)
    t = thread(st)
    st.create(root, t)
    st.add_message(t.id, "user", "zażółć " * 50)
    st.flush()
    (path,) = files(tmp_path, root)
    live = st.get(t.id)
    assert live is not None
    assert S._file_size(live) == path.stat().st_size  # pyright: ignore[reportPrivateUsage]


def test_a_tie_with_another_resolved_state_is_merged(tmp_path, root, clock):
    a, b = store(tmp_path, clock), store(tmp_path, clock)
    t = thread(a)
    a.create(root, t)
    a.flush()
    b.ensure_loaded(root)
    b.set_resolved(t.id, True)
    b.flush()
    a.set_resolved(t.id, False)  # same rev as b's change
    a.add_message(t.id, "user", "again")
    a.flush()
    again = store(tmp_path, clock)
    again.ensure_loaded(root)
    assert len(again.get(t.id).messages) == 2  # type: ignore[union-attr]


def test_a_live_unanswered_question_is_not_doomed_by_a_load(tmp_path, root, clock):
    st = store(tmp_path, clock)
    q = thread(st, tid="q555555")
    q.origin = "ask"
    st.create(root, q, arm=("t1", "w1"))
    st.flush()
    st.ensure_loaded(root)  # loaded after the question was created in this process
    assert st.get(q.id) is not None
    st.flush()
    assert len(files(tmp_path, root)) == 1


def test_a_thread_taken_back_during_a_load_is_not_resurrected(tmp_path, root, clock):
    st = store(tmp_path, clock)
    t = thread(st)
    st.create(root, t)
    st.flush()
    other = store(tmp_path, clock)
    other._deleted.add(t.id)  # deleted while the file was being read
    other.ensure_loaded(root)
    assert other.get(t.id) is None


def test_a_refused_create_evicts_nothing(tmp_path, root, clock, monkeypatch):
    st = store(tmp_path, clock)
    for _ in range(3):
        st.create(root, thread(st))
    done = thread(st)
    done.resolved = True
    st.create(root, done)
    monkeypatch.setattr(S, "MAX_THREADS", 3)  # three open ones fill it; one resolved is spare
    with pytest.raises(S.ThreadRefused):
        st.create(root, thread(st))
    assert st.get(done.id) is not None and len(st.threads(root)) == 4


def _workers() -> list[str]:
    import threading

    return [t.name for t in threading.enumerate() if t.name.startswith("review-threads")]


def test_close_stops_the_worker(tmp_path, root, clock):
    before = _workers()  # other tests' stores may still own a worker
    st = store(tmp_path, clock)
    st.create(root, thread(st))
    assert len(_workers()) == len(before) + 1
    st.close()
    assert len(_workers()) == len(before)
    assert len(files(tmp_path, root)) == 1  # the queued save was written first


def test_close_is_bounded_when_a_write_hangs(tmp_path, root, clock, monkeypatch):
    import threading
    import time

    gate = threading.Event()
    monkeypatch.setattr(st_write := S.ThreadStore, "_write", lambda *a, **k: gate.wait(30))
    assert st_write
    st = store(tmp_path, clock)
    try:
        st.create(root, thread(st))
        t0 = time.monotonic()
        st.close(timeout=0.2)
        assert time.monotonic() - t0 < 5
    finally:
        gate.set()


def test_reopening_a_resolved_thread_lets_the_agent_answer_again(tmp_path, root, clock):
    st = store(tmp_path, clock)
    t = thread(st)
    st.create(root, t)
    st.set_resolved(t.id, True)
    st.arm(t.id, "t1", "w1")
    with pytest.raises(S.ThreadRefused, match="resolved"):
        st.reply(root, "t1", reply(t.id), scope="w1")
    st.set_resolved(t.id, False)  # what a user reply does before it arms
    st.arm(t.id, "t1", "w1")
    got = st.reply(root, "t1", reply(t.id, "back"), scope="w1")
    assert got.resolved is False and got.messages[-1].text == "back"
