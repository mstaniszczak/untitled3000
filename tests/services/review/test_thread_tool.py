"""The reply tool (``services/review/thread_tool.py``) without HTTP: results, caps, a failing
receiver, the older tool's wording."""

from __future__ import annotations

from pathlib import Path

import pytest

from untitled3000.core.paths import PathMapper
from untitled3000.core.review import threads as T
from untitled3000.services.review import thread_tool as TT
from untitled3000.services.review.thread_store import ThreadStore


@pytest.fixture
def rig(tmp_path: Path):
    root = tmp_path / "proj"
    root.mkdir()
    st = ThreadStore(None, tmp_path / "data")
    th = T.make_thread(
        "tabc00001", "comment", "a.py", T.Scope("file"), "new", 1, ["x"],
        T.Message("m1", "user", 1_700_000_000, "why?"), now=1_700_000_000,
    )  # fmt: skip
    st.create(root, th, arm=("t1", ""))
    replied: list[T.Thread] = []
    ctx = TT.ThreadContext(root, PathMapper().to_host, str(root), "t1", st, replied=replied.append)
    return st, ctx, replied, th


def test_three_replies_per_prompt_and_the_fourth_is_refused(rig):
    st, ctx, replied, th = rig
    for i in range(T.MAX_REPLIES):
        assert not TT.handle({"thread_id": th.id, "text": f"r{i}"}, ctx).is_error
    r = TT.handle({"thread_id": th.id, "text": "again"}, ctx)
    assert r.is_error and "reply in the terminal instead" in r.text
    assert len(replied) == 3
    st.arm(th.id, "t1")  # the user's next message
    assert not TT.handle({"thread_id": th.id, "text": "once more"}, ctx).is_error


def test_a_failing_receiver_does_not_fail_the_call(rig):
    st, ctx, _replied, th = rig

    def boom(_: T.Thread) -> None:
        raise RuntimeError("receiver down")

    bad = TT.ThreadContext(ctx.root, ctx.to_host, ctx.cwd, "t1", st, replied=boom)
    r = TT.handle({"thread_id": th.id, "text": "kept"}, bad)
    assert not r.is_error
    assert st.get(th.id).messages[-1].text == "kept"  # type: ignore[union-attr]


def test_a_long_reply_is_cut_and_the_model_is_told(rig):
    _st, ctx, _r, th = rig
    r = TT.handle({"thread_id": th.id, "text": "x" * 6000}, ctx)
    assert not r.is_error and f"shortened to {T.MAX_TEXT} characters" in r.text


def test_the_older_tool_keeps_its_wording(rig):
    _st, ctx, _r, th = rig
    r = TT.handle({"question_id": th.id, "answer": "yes"}, ctx, legacy=True)
    assert r.text == f"Answer received for question {th.id}."
    bad = TT.handle({"thread_id": th.id, "text": "x"}, ctx, legacy=True)
    assert bad.is_error and "question_id is required" in bad.text


def test_bad_arguments_keep_nothing(rig):
    st, ctx, replied, th = rig
    r = TT.handle({"thread_id": th.id, "text": "  "}, ctx)
    assert r.is_error and "must not be empty" in r.text
    assert len(st.get(th.id).messages) == 1 and replied == []  # type: ignore[union-attr]
