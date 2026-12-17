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
    assert again.get(t.id) is None and files(tmp_path, root) == []


def test_copies_do_not_alias(tmp_path, root, clock):
    st = store(tmp_path, clock)
    t = thread(st)
    st.create(root, t)
    got = st.get(t.id)
    got.messages.clear()  # type: ignore[union-attr]
    assert len(st.get(t.id).messages) == 1  # type: ignore[union-attr]
