"""Review threads on an agent diff (``ui/diffview/threads.py``) without a window: a stub
controller and host over the real thread store and the real document model."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from untitled3000.core.diffdoc import from_texts
from untitled3000.core.review import threads as T
from untitled3000.services.review.thread_store import ThreadStore
from untitled3000.ui.diffview import threads as UT

OLD = "".join(f"line {i}\n" for i in range(1, 21))
NEW = OLD.replace("line 5\n", "line five\n").replace("line 12\n", "")


class StubCtl:
    def __init__(self, old: str, new: str) -> None:
        self.doc = from_texts(old, new)
        self.loaded = SimpleNamespace(old_text=old, new_text=new)
        self.ops: dict[str, Any] = {}
        self.init_extras: list[Any] = []
        self.menu_extras: list[Any] = []
        self.closed = False
        self.sent: list[dict[str, Any]] = []
        self.results: list[tuple[Any, bool, str | None]] = []
        self.status: list[str] = []
        self.host = SimpleNamespace(status=self.status.append, run=lambda *a, **k: None)

    def send(self, msg: dict[str, Any]) -> bool:
        self.sent.append(msg)
        return True

    def _result(self, req: Any, ok: bool, error: str | None = None, **kw: Any) -> None:
        self.results.append((req, ok, error))


class StubHost:
    def __init__(self, store: ThreadStore, root: Path, why: str = "") -> None:
        self.store, self.root, self.why = store, root, why
        self.asked: list[tuple[T.ThreadPrompt, str, Any]] = []

    def unavailable(self) -> str:
        return self.why

    def ask(self, path: Path, draft: T.ThreadPrompt, body: str, delivered: Any) -> None:
        self.asked.append((draft, body, delivered))


@pytest.fixture
def rig(tmp_path: Path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "a.py").write_text(NEW)
    store = ThreadStore(None, tmp_path / "data")
    ctl = StubCtl(OLD, NEW)
    host = StubHost(store, root)
    src = SimpleNamespace(
        file=root / "a.py",
        checkpoint=SimpleNamespace(id="cp-1-aaaa", time_ms=1_700_000_000_000),
        until=None,
    )
    th = UT.AgentThreads(ctl, src, host)  # type: ignore[arg-type]
    return SimpleNamespace(ctl=ctl, host=host, th=th, store=store, root=root)


def row_of(rig, line: int) -> int:
    r = rig.ctl.doc.row_of("new", line)
    assert r is not None
    return r


def test_registers_ops_caps_and_menu(rig):
    assert set(rig.ctl.ops) == {"comment", "reply", "resolve"}
    fields = rig.ctl.init_extras[0]()
    assert fields["caps"]["comment"] and fields["caps"]["resolve"] and fields["threads"] == []
    assert rig.th.menu_items(None)[0][0].startswith("Comment")


def test_rows_range_new_side_skips_removed_rows():
    doc = from_texts(OLD, NEW)
    a, b = doc.row_of("new", 4), doc.row_of("new", 6)
    side, start, lines = UT.rows_range(doc, a, b)  # type: ignore[misc,arg-type]
    assert (side, start) == ("new", 4) and lines == ["line 4", "line five", "line 6"]


def test_rows_range_refuses_a_gap_and_nothing():
    doc = from_texts(OLD, NEW, context=1)
    gaps = [i for i, r in enumerate(doc.rows) if r.kind == "gap"]
    assert gaps and UT.rows_range(doc, 0, gaps[0]) is None


def test_comment_asks_the_prompt_box_then_creates_the_thread(rig):
    a, b = row_of(rig, 5), row_of(rig, 6)
    rig.ctl.ops["comment"]({"req": 3, "startRow": a, "endRow": b, "body": " why five? "})
    assert rig.ctl.results == [(3, True, None)]
    draft, body, delivered = rig.host.asked[0]
    assert body == "why five?" and draft.new and (draft.start, draft.end) == (5, 6)
    assert rig.store.threads(rig.root) == []  # nothing before the prompt went out
    delivered("why five?", "term1", "w1")
    (th,) = rig.store.threads(rig.root, "a.py")
    assert th.messages[0].text == "why five?" and th.lines == ["line five", "line 6"]
    assert rig.store.is_awaiting(th.id)
    wired = rig.ctl.sent[-1]["threads"][0]
    assert wired["id"] == th.id and wired["row"] == b and wired["startRow"] == a
    assert wired["comments"][0]["author"] == "You" and "why five" in wired["comments"][0]["html"]


def test_comment_refused_without_terminal_or_body(rig):
    rig.host.why = UT.NO_TERMINAL
    rig.ctl.ops["comment"]({"req": 1, "startRow": 0, "endRow": 0, "body": "x"})
    assert rig.ctl.results[-1] == (1, False, UT.NO_TERMINAL)
    rig.host.why = ""
    rig.ctl.ops["comment"]({"req": 2, "startRow": 0, "endRow": 0, "body": "  "})
    assert rig.ctl.results[-1][1] is False and not rig.host.asked


def make(rig, start=5, lines=("line five",), scope=None) -> T.Thread:
    th = T.make_thread(
        rig.store.new_id(), "comment", "a.py", scope or rig.th.scope(), "new", start, list(lines),
        T.Message("m00001", "user", 1_700_000_000, "q"),
    )  # fmt: skip
    rig.store.create(rig.root, th)
    return th


def test_reply_prompt_carries_the_thread_so_far(rig):
    th = make(rig)
    rig.store.add_message(th.id, "agent", "because")
    rig.ctl.ops["reply"]({"req": 4, "thread": th.id, "body": "and now?"})
    draft, body, delivered = rig.host.asked[0]
    text = draft.text() + body
    assert not draft.new and f"thread_id: {th.id}" in text
    assert "> because" in text and text.endswith("and now?")
    delivered("and now?", "t1", "")
    got = rig.store.get(th.id)
    assert [m.author for m in got.messages] == ["user", "agent", "user"]  # type: ignore[union-attr]


def test_resolve_and_reopen(rig):
    th = make(rig)
    rig.ctl.ops["resolve"]({"req": 5, "thread": th.id, "value": True})
    assert rig.store.get(th.id).resolved  # type: ignore[union-attr]
    assert rig.ctl.sent[-1]["threads"][0]["resolved"] is True
    rig.ctl.ops["resolve"]({"req": 6, "thread": th.id, "value": False})
    assert not rig.store.get(th.id).resolved  # type: ignore[union-attr]


def test_a_thread_whose_lines_changed_shows_outdated_with_the_new_code(rig):
    th = make(rig, lines=("line 5 as it was",))
    (wired,) = rig.th.wire_threads()[0]
    assert wired["id"] == th.id and wired["outdated"] is True
    assert wired["comments"][-1]["id"] == "now" and "line five" in wired["comments"][-1]["html"]


def test_another_range_sees_only_threads_it_can_place(rig):
    other = make(rig, scope=T.Scope("agent", "cp-9-zzzz"))
    assert rig.th.wire_threads() == ([wired_of(rig, other)], [])
    gone = make(rig, lines=("never existed",), scope=T.Scope("agent", "cp-9-zzzz"))
    ids = [t["id"] for t in rig.th.wire_threads()[0]] + [t["id"] for t in rig.th.wire_threads()[1]]
    assert gone.id not in ids


def wired_of(rig, th: T.Thread) -> dict[str, Any]:
    return next(t for t in rig.th.wire_threads()[0] if t["id"] == th.id)


def test_a_detached_thread_that_cannot_be_placed_is_an_orphan_with_its_lines(rig):
    th = make(rig, lines=("never existed",), scope=T.Scope("file", was="cp-0"))
    threads, orphans = rig.th.wire_threads()
    assert threads == [] and orphans[0]["id"] == th.id
    assert orphans[0]["excerpt"] == "+never existed"


def test_markdown_export(rig):
    th = make(rig)
    md = rig.th.markdown_of(th.id)
    assert md and md.startswith("**a.py:5**") and "**You**" in md
    assert rig.th.markdown_of("tnone") is None


def test_next_and_previous_thread_wrap_over_open_threads(rig):
    from untitled3000.ui.diffview import threads_cmds

    a = make(rig, 5, ("line five",))
    b = make(rig, 15, ("line 15",))
    rig.store.set_resolved(make(rig, 2, ("line 2",)).id, True)
    said: list[str] = []
    revealed: list[tuple[str, int]] = []
    frame = SimpleNamespace(set_status_message=said.append)
    ctl = SimpleNamespace(cursor=None, reveal=lambda side, line: revealed.append((side, line)))
    tab = SimpleNamespace(threads=rig.th, controller=ctl)
    threads_cmds.goto_thread(frame, tab, 1)
    assert revealed[-1] == ("new", 5) and "1 of 2" in said[-1]
    ctl.cursor = row_of(rig, 5)
    threads_cmds.goto_thread(frame, tab, 1)
    assert revealed[-1] == ("new", 14)
    ctl.cursor = row_of(rig, 14)
    threads_cmds.goto_thread(frame, tab, 1)
    assert revealed[-1] == ("new", 5) and "wrapped" in said[-1]
    threads_cmds.goto_thread(frame, tab, -1)
    assert revealed[-1] == ("new", 5)
    assert a.id and b.id


def test_a_hostile_time_does_not_break_the_page_wire(rig):
    th = make(rig)
    th.messages[0].t = 1 << 62  # a copy: the store keeps its own
    assert UT._iso(1 << 62) is None and UT._iso(1_700_000_000) == "2023-11-14T22:13:20Z"
    wired = rig.th._wire(rig.store.get(th.id), 3, None, None, 5, 5)  # type: ignore[arg-type]
    assert wired["comments"][0]["time"] is not None
