from __future__ import annotations

import random

import pytest

from untitled3000.core.undo_journal import (
    DELETE,
    INSERT,
    JournalSnapshot,
    Op,
    UndoJournal,
    apply_op,
    compact,
    merge,
    utf8_len,
)


class FakeDoc:
    """Minimal model of Scintilla's document + undo history, driving a journal like the
    editor view does (user changes → record, Undo/Redo → performed)."""

    def __init__(self, text: str, journal: UndoJournal) -> None:
        self.buf = bytearray(text.encode())
        self.history: list[list[Op]] = []  # raw ops per step, like Scintilla's actions
        self.cur = 0
        self.save = 0
        self.j = journal
        journal.is_clean = lambda: self.cur == self.save

    @property
    def text(self) -> str:
        return self.buf.decode()

    def edit(self, op: Op, *, start: bool) -> None:
        assert apply_op(self.buf, op)
        if self.cur == self.save:  # Scintilla never joins a step across the save point
            start = True
        del self.history[self.cur :]
        if self.save > self.cur:
            self.save = -1
        if start or not self.history:
            self.history.append([op])
            self.cur = len(self.history)
        else:
            self.history[-1].append(op)
        self.j.record(op, start=start or self.cur == 0)

    def undo(self) -> None:
        if self.cur == 0:
            return
        step = self.history[self.cur - 1]
        self.cur -= 1
        for i, op in enumerate(reversed(step)):
            inv = op.inverted()
            assert apply_op(self.buf, inv)
            self.j.performed(inv, redo=False, last=i == len(step) - 1)

    def redo(self) -> None:
        if self.cur == len(self.history):
            return
        step = self.history[self.cur]
        self.cur += 1
        for i, op in enumerate(step):
            assert apply_op(self.buf, op)
            self.j.performed(op, redo=True, last=i == len(step) - 1)

    def set_save_point(self) -> None:
        self.save = self.cur
        self.j.mark_saved()


def restore(snap: JournalSnapshot, current: str) -> tuple[FakeDoc, UndoJournal]:
    """What the editor does on hot-exit restore: base text + replayed steps + undos."""
    base = snap.base_text(current)
    assert base is not None
    j = UndoJournal()
    doc = FakeDoc(base, j)
    for k, step in enumerate(snap.steps, 1):
        for i, op in enumerate(step):
            doc.edit(op, start=i == 0)
        if k == snap.save_at:
            doc.set_save_point()
    for _ in range(len(snap.steps) - snap.cur):
        doc.undo()
    j.adopt(snap)
    if snap.save_at is None:
        doc.save = -1
    return doc, j


def undo_texts(doc: FakeDoc) -> list[str]:
    out = []
    while doc.cur:
        doc.undo()
        out.append(doc.text)
    return out


# -- ops -------------------------------------------------------------------------------------


def test_op_byte_lengths() -> None:
    assert Op.insert(0, "abc").nbytes == 3
    assert Op.insert(0, "żółw").nbytes == 7
    assert utf8_len("😀") == 4


def test_merge_typing_delete_and_backspace() -> None:
    assert merge(Op.insert(5, "a"), Op.insert(6, "b")) == Op.insert(5, "ab")
    assert merge(Op.insert(5, "ż"), Op.insert(7, "x")) == Op.insert(5, "żx")  # byte offsets
    assert merge(Op.insert(5, "a"), Op.insert(5, "b")) is None
    assert merge(Op.delete(3, "a"), Op.delete(3, "b")) == Op.delete(3, "ab")  # Delete key
    assert merge(Op.delete(3, "b"), Op.delete(2, "a")) == Op.delete(2, "ab")  # Backspace
    assert merge(Op.delete(3, "ł"), Op.delete(1, "ó")) == Op.delete(1, "ół")
    assert merge(Op.insert(3, "a"), Op.delete(3, "a")) is None
    assert compact([Op.insert(0, "a"), Op.insert(1, "b"), Op.insert(0, "c")]) == [
        Op.insert(0, "ab"),
        Op.insert(0, "c"),
    ]


def test_apply_op_checks_deleted_text() -> None:
    buf = bytearray(b"hello")
    assert apply_op(buf, Op.insert(5, "!"))
    assert not apply_op(buf, Op.delete(0, "x"))
    assert not apply_op(buf, Op.insert(99, "x"))
    assert apply_op(buf, Op.delete(0, "he"))
    assert buf == b"llo!"


# -- journal bookkeeping ----------------------------------------------------------------------


def test_record_groups_by_start_flag_and_merges() -> None:
    j = UndoJournal()
    j.record(Op.insert(0, "a"), start=True)
    j.record(Op.insert(1, "b"), start=False)
    j.record(Op.insert(0, "X"), start=True)
    assert j.steps == [[Op.insert(0, "ab")], [Op.insert(0, "X")]]
    assert j.cur == 2 and j.save_at == 0 and j.size == 3


def test_undo_redo_move_cursor_and_validate() -> None:
    j = UndoJournal()
    doc = FakeDoc("hello", j)
    doc.edit(Op.insert(5, "!"), start=True)
    doc.edit(Op.insert(0, ">"), start=True)
    doc.undo()
    assert j.cur == 1
    doc.redo()
    assert j.cur == 2
    assert j.rebases == 0


def test_edit_after_undo_drops_redo_and_save_point_beyond() -> None:
    j = UndoJournal()
    doc = FakeDoc("", j)
    doc.edit(Op.insert(0, "a"), start=True)
    doc.edit(Op.insert(1, "b"), start=True)
    doc.set_save_point()
    doc.undo()
    doc.edit(Op.insert(1, "c"), start=True)
    assert [s[0].text for s in j.steps] == ["a", "c"]
    assert j.save_at is None  # the saved state ("ab") is gone


def test_coalescing_into_an_older_step_after_undo() -> None:
    # Scintilla may join a change to the step before the undone one (no STARTACTION)
    j = UndoJournal()
    doc = FakeDoc("", j)
    doc.edit(Op.insert(0, "abc"), start=True)
    doc.edit(Op.insert(0, ">"), start=True)
    doc.undo()
    doc.edit(Op.insert(3, "d"), start=False)
    assert j.steps == [[Op.insert(0, "abcd")]]
    assert j.cur == 1


def test_mismatching_undo_rebases() -> None:
    j = UndoJournal(is_clean=lambda: False)
    j.record(Op.insert(0, "abc"), start=True)
    j.performed(Op.delete(0, "xyz"), redo=False, last=True)  # not what the journal knows
    assert j.rebases == 1 and j.steps == [] and j.cur == 0 and j.save_at is None


def test_undo_below_oldest_step_rebases_with_clean_state() -> None:
    j = UndoJournal(is_clean=lambda: True)
    j.performed(Op.delete(0, "a"), redo=False, last=True)
    assert j.rebases == 1 and j.save_at == 0


def test_size_limit_drops_oldest_steps() -> None:
    j = UndoJournal(limit_bytes=10)
    doc = FakeDoc("", j)
    for i in range(6):
        doc.edit(Op.insert(i * 3, "xyz"), start=True)
        if i == 1:
            doc.set_save_point()
    assert j.size <= 10
    assert j.cur == len(j.steps) == 3
    assert j.save_at is None  # the save point was among the dropped steps
    snap = j.snapshot()
    assert snap.base_text(doc.text) == "xyz" * 3


def test_one_step_larger_than_the_limit_keeps_nothing() -> None:
    j = UndoJournal(limit_bytes=4, is_clean=lambda: False)
    j.record(Op.insert(0, "a"), start=True)
    j.record(Op.insert(1, "too long"), start=True)
    assert j.steps == [] and j.rebases == 1


def test_snapshot_is_not_affected_by_later_changes() -> None:
    j = UndoJournal()
    j.record(Op.insert(0, "a"), start=True)
    snap = j.snapshot()
    j.record(Op.insert(1, "b"), start=False)  # merges into the shared last step
    assert snap.steps == ((Op.insert(0, "a"),),)
    assert j.steps == [[Op.insert(0, "ab")]]
    snap2 = j.snapshot()
    assert snap2.revision != snap.revision


def test_snapshot_shared_step_reopened_after_undo_is_copied() -> None:
    j = UndoJournal()
    doc = FakeDoc("", j)
    doc.edit(Op.insert(0, "a"), start=True)
    doc.edit(Op.insert(0, ">"), start=True)
    doc.undo()
    snap = j.snapshot()
    doc.edit(Op.insert(1, "b"), start=False)  # joins step 1, which the snapshot also holds
    assert snap.steps[0] == (Op.insert(0, "a"),)


# -- base text, JSON ---------------------------------------------------------------------------


def test_base_text_inverts_done_steps_and_checks_redo() -> None:
    j = UndoJournal()
    doc = FakeDoc("zażółć", j)
    doc.edit(Op.insert(0, "«"), start=True)
    doc.edit(Op.delete(utf8_len("«za"), "żół"), start=True)
    doc.edit(Op.insert(utf8_len("«zać"), " gęślą"), start=True)
    doc.undo()
    snap = j.snapshot()
    assert doc.text == "«zać"
    assert snap.base_text(doc.text) == "zażółć"
    assert snap.base_text("different") is None


def test_json_roundtrip_and_hash_guard() -> None:
    j = UndoJournal()
    doc = FakeDoc("a", j)
    doc.edit(Op.insert(1, "ż\x00\ud800"), start=True)
    doc.set_save_point()
    doc.edit(Op.delete(0, "a"), start=True)
    doc.undo()
    snap = j.snapshot()
    data = snap.dumps("h1")
    back = JournalSnapshot.loads(data, "h1")
    assert back is not None
    assert (back.steps, back.cur, back.save_at) == (snap.steps, snap.cur, snap.save_at)
    assert JournalSnapshot.loads(data, "other") is None
    assert JournalSnapshot.loads(b"{not json", "h1") is None


@pytest.mark.parametrize(
    "bad",
    [
        {"version": 2},
        {"version": 1, "text_hash": "h", "cur": 2, "save_at": 0, "steps": [[["i", 0, "a"]]]},
        {"version": 1, "text_hash": "h", "cur": 0, "save_at": None, "steps": [[["x", 0, "a"]]]},
        {"version": 1, "text_hash": "h", "cur": 0, "save_at": None, "steps": [[["i", -1, "a"]]]},
        {"version": 1, "text_hash": "h", "cur": 0, "save_at": None, "steps": [[]]},
        {"version": 1, "text_hash": "h", "cur": True, "save_at": None, "steps": []},
    ],
)
def test_from_json_rejects_malformed(bad: dict) -> None:
    assert JournalSnapshot.from_json(bad, "h") is None


# -- randomized: journal + hot-exit restore reproduce the same undo/redo behaviour -------------

_WORDS = ["a", "ż", "ół", "x\n", "😀", "  ", "def ", "\r\n"]


def _random_session(rng: random.Random, doc: FakeDoc) -> None:
    for _ in range(rng.randint(5, 60)):
        r = rng.random()
        n = len(doc.buf)
        if r < 0.45 or n == 0:
            # insert at a character boundary
            chars = doc.text
            cpos = rng.randint(0, len(chars))
            pos = utf8_len(chars[:cpos])
            doc.edit(Op.insert(pos, rng.choice(_WORDS)), start=rng.random() < 0.6)
        elif r < 0.7:
            chars = doc.text
            a = rng.randint(0, len(chars) - 1)
            b = min(len(chars), a + rng.randint(1, 3))
            doc.edit(Op.delete(utf8_len(chars[:a]), chars[a:b]), start=rng.random() < 0.6)
        elif r < 0.85:
            doc.undo()
        elif r < 0.95:
            doc.redo()
        else:
            doc.set_save_point()


@pytest.mark.parametrize("seed", range(40))
def test_random_sessions_restore_identically(seed: int) -> None:
    rng = random.Random(seed)
    j = UndoJournal()
    doc = FakeDoc(rng.choice(["", "hello\n", "zażółć gęślą jaźń\n"]), j)
    _random_session(rng, doc)
    assert j.rebases == 0
    assert j.cur == doc.cur and len(j.steps) == len(doc.history)
    assert j.save_at == (doc.save if doc.save >= 0 else None)
    snap = j.snapshot()
    snap = JournalSnapshot.loads(snap.dumps("h"), "h")
    assert snap is not None
    restored, rj = restore(snap, doc.text)
    assert restored.text == doc.text
    assert (restored.cur == restored.save) == (doc.cur == doc.save)  # same dirty state
    # redo all, then undo all: identical texts at every step
    while doc.cur < len(doc.history):
        doc.redo()
        restored.redo()
        assert restored.text == doc.text
    assert undo_texts(restored) == undo_texts(doc)
    assert rj.rebases == 0


def test_kinds_are_short_strings() -> None:
    assert (INSERT, DELETE) == ("i", "d")


def test_limited_keeps_newest_steps_within_replay_budget() -> None:
    j = UndoJournal()
    doc = FakeDoc("", j)
    for i in range(10):
        doc.edit(Op.insert(i, "x"), start=True)
        if i == 7:
            doc.set_save_point()
    doc.undo()
    doc.undo()  # cur = 8, two redo steps
    snap = j.snapshot()
    assert snap.limited(100) is snap  # 10 ops x 100 bytes fits easily
    small = snap.limited(text_bytes=10, budget=60)  # room for 6 ops: redo goes first
    assert len(small.steps) == 6 and small.cur == 6 and small.save_at == 6
    assert small.base_text(doc.text) == "xx"
    mid = snap.limited(text_bytes=10, budget=90)  # 9 ops: one redo step stays
    assert len(mid.steps) == 9 and mid.cur == 8 and mid.save_at == 8
    tiny = snap.limited(text_bytes=10, budget=10)  # 1 op: the newest done step
    assert len(tiny.steps) == 1 and tiny.cur == 1 and tiny.save_at == 1
    assert tiny.base_text(doc.text) == "x" * 7
    assert snap.limited(text_bytes=10, budget=0).steps == ()


@pytest.mark.parametrize("seed", range(30))
def test_growing_step_matches_plain_merging(seed: int) -> None:
    """Typing / Delete / Backspace runs merged as parts give the same steps as merging op by
    op, also when snapshots read the step half way (review W-29)."""
    rng = random.Random(seed)
    j = UndoJournal(limit_bytes=10**9)
    expected: list[list[Op]] = []
    pos = 0
    for k in range(400):
        r = rng.random()
        if r < 0.4:
            text = rng.choice(["a", "ż", "xy", "\n"])
            op = Op.insert(pos, text)
            pos += op.nbytes
        elif r < 0.6:
            op = Op.delete(pos, rng.choice(["a", "bc", "ł"]))  # Delete key
        elif r < 0.8:
            op = Op.delete(max(0, pos - 1), "q")  # Backspace
            pos = op.pos
        else:
            pos = rng.randrange(0, 50)
            op = Op.insert(pos, "j")
            pos += 1
        start = k == 0 or rng.random() < 0.05
        j.record(op, start=start)
        if start:
            expected.append([op])
        else:
            append_op_plain(expected[-1], op)
        if rng.random() < 0.05:
            snap = j.snapshot()
            assert [list(s) for s in snap.steps] == expected
    assert j.steps == expected
    assert j.size == sum(op.nbytes for s in expected for op in s)


def append_op_plain(ops: list[Op], op: Op) -> None:
    merged = merge(ops[-1], op) if ops else None
    if merged is None:
        ops.append(op)
    else:
        ops[-1] = merged


def test_speed_long_run_of_inserts_in_one_step() -> None:
    """20 000 inserts of 200 B joined into one step: 7.9 s when every merge copied the text,
    ~10 ms with the parts kept (review W-29)."""
    import time

    j = UndoJournal(limit_bytes=10**9)
    chunk = "x" * 200
    t = time.perf_counter()
    j.record(Op.insert(0, chunk), start=True)
    for i in range(1, 20_000):
        j.record(Op.insert(i * 200, chunk), start=False)
    assert j.steps[0][0].nbytes == 4_000_000
    assert time.perf_counter() - t < 1.0


def test_undo_file_with_a_huge_integer_is_ignored() -> None:
    assert JournalSnapshot.loads(b'{"steps": ' + b"9" * 5000 + b"}", "h1") is None
    assert JournalSnapshot.loads(b"[" * 200_000, "h1") is None
