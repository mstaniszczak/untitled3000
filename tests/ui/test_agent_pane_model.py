"""The "Agent changes" pane without a window: the pure model (rows, notes, enabled
actions, page messages) and the runtime work (accept / revert of whole files through
``revert_plan``) with a fake store and real temp files."""

from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path
from typing import Any

from untitled3000.core import agent_review as ar
from untitled3000.core.agent_changes import (
    REASON_GONE,
    REASON_STALE,
    REASON_UNKNOWN,
    Change,
    ChangeSet,
    Checkpoint,
    PreImage,
    RevertPlan,
)
from untitled3000.core.paths import path_key
from untitled3000.core.textfile import TextFormat
from untitled3000.ui.agent_changes import work

CP = Checkpoint("cp-1764800000000-0123456789ab", 1_764_800_000_000, "/p", "fix it", "prompt")
CP2 = Checkpoint("cp-1764800001000-0123456789ab", 1_764_800_001_000, "/p", "", "manual")


def _pre(exists: bool | None = True, where: str = "history", reason: str = "") -> PreImage:
    kind = "unknown" if exists is None else "disk"
    place: Any = where if exists else ""
    return PreImage(kind, exists, "0" * 64 if exists else None, 1, place, reason=reason)


def _change(
    path: Path | str, kind: str = "modified", pre: PreImage | None = None, digest: str | None = None
) -> Change:
    return Change(str(path), kind, pre or _pre(), CP.id, digest)  # type: ignore[arg-type]


def _sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


# -- the model --------------------------------------------------------------------------------
def test_notes() -> None:
    assert ar.notes(enabled=True, has_checkpoint=False, truncated=True, history_enabled=False) == [
        ar.NO_CHECKPOINT
    ]
    got = ar.notes(
        enabled=False, has_checkpoint=True, truncated=True, history_enabled=False, max_files=1000
    )
    assert got[0] == ar.DISABLED and "More than 1000 files" in got[1] and got[2] == ar.HISTORY_OFF
    assert ar.notes(enabled=True, has_checkpoint=True, truncated=False, history_enabled=True) == []


def test_model_rows_selection_and_actions() -> None:
    m = ar.PaneModel(root="/p")
    assert m.checkpoint is None
    assert not any(
        v for k, v in m.enabled_actions().items() if k not in ("new_checkpoint", "refresh")
    )
    m.set_checkpoints([CP2, CP])
    assert m.checkpoint == CP2  # the newest by default
    m.selected_cp = CP.id
    m.set_checkpoints([CP2, CP])
    assert m.checkpoint == CP  # a choice stays while it exists
    m.set_checkpoints([CP2, CP], follow_newest=True)
    assert m.checkpoint == CP2
    rows = [
        ar.row_for(_change("/p/b.py"), "/p", (3, 1)),
        ar.row_for(_change("/p/a.py", pre=_pre(None, reason="not known")), "/p", None),
    ]
    m.set_rows(rows, truncated=False, history_enabled=True)
    assert [r.rel for r in m.rows] == ["a.py", "b.py"]
    m.selected = path_key("/p/a.py")
    on = m.enabled_actions()
    assert on["accept_file"] and not on["revert_file"] and on["revert_all"]
    wire = m.wire()
    assert wire["selected"] == "/p/a.py" and wire["checkpoint"] == CP2.id
    assert wire["rows"][0]["state"] == "no revert: not known"
    assert wire["rows"][1]["added"] == 3 and wire["rows"][1]["removed"] == 1
    m.failures[path_key("/p/b.py")] = "locked"
    assert m.wire()["rows"][1] == {**m.wire()["rows"][1], "state": "locked", "failed": True}
    m.busy = "Reverting…"
    assert not any(m.enabled_actions().values())
    m.set_rows([], truncated=False, history_enabled=True)
    assert m.selected is None and m.failures == {} and m.wire()["empty"]


def test_checkpoint_text_and_label() -> None:
    text = ar.checkpoint_text(CP, now_ms=CP.time_ms)
    assert text.endswith(" · before a prompt · fix it") and text.count(":") == 2
    assert "-" in ar.checkpoint_text(CP, now_ms=CP.time_ms + 3 * 86_400_000)  # a date


def test_parse_command_refuses_unknown_paths_and_actions() -> None:
    known = {path_key("/p/a.py"): "/p/a.py"}
    assert ar.parse_command({"type": "open", "path": "/p/a.py"}, known) == ar.PageCommand(
        "open", "/p/a.py"
    )
    assert ar.parse_command({"type": "open", "path": "/etc/passwd"}, known) is None
    assert ar.parse_command({"type": "action", "name": "revert_all"}, known) is not None
    assert ar.parse_command({"type": "action", "name": "rm -rf"}, known) is None
    assert ar.parse_command({"type": "save", "path": "/p/a.py"}, known) == ar.PageCommand(
        "save", "/p/a.py"
    )
    assert ar.parse_command({"type": "save"}, known) is None
    assert ar.parse_command({"type": "save", "path": "/etc/passwd"}, known) is None
    assert ar.parse_command({"type": "checkpoint", "id": CP.id}, known) == ar.PageCommand(
        "checkpoint", None, CP.id
    )
    assert ar.parse_command({"type": "menu", "x": 1, "y": True}, known) is None
    assert ar.parse_command("nope", known) is None


def test_a_row_whose_tab_has_the_checkpoints_text_says_so() -> None:
    row = ar.FileRow(path="/p/a.py", rel="a.py", kind="modified", added=1, removed=1)
    plain = row.wire()
    assert plain["in_tab"] is False and plain["state"] == ""
    wired = row.wire(in_tab=True)
    assert wired["in_tab"] is True and wired["state"] == ar.IN_TAB and not wired["failed"]
    # a failure is what the row shows, not "in the tab"
    failed = row.wire("locked", in_tab=True)
    assert failed["state"] == "locked" and failed["failed"] and failed["in_tab"] is False
    m = ar.PaneModel(root="/p")
    m.set_rows([row], truncated=False, history_enabled=True)
    assert m.wire()["rows"][0]["in_tab"] is False
    m.in_tab = {path_key("/p/a.py")}
    assert m.wire()["rows"][0]["state"] == ar.IN_TAB


def test_summary_counts_the_tabs_saved_by_a_revert() -> None:
    assert ar.revert_summary(1, 0, 0, 0, saved=1) == (
        "Agent changes: 1 reverted, 1 saved from an open tab"
    )
    assert ar.revert_summary(0, 0, 0, 0, saved=2) == "Agent changes: 2 saved from open tabs"
    # a saved tab is something done: the single failure is not the whole story
    assert ar.revert_status(0, 0, 0, {"/p/a.py": "locked"}, saved=1) == ar.revert_summary(
        0, 0, 0, 1, saved=1
    )


def test_summaries() -> None:
    assert (
        ar.revert_summary(2, 1, 0, 1)
        == "Agent changes: 2 reverted, 1 deleted, 1 failed (see the Agent changes pane)"
    )
    assert ar.revert_summary(0, 0, 0, 0) == "Agent changes: nothing to revert"
    assert ar.delete_question(1).startswith("1 file created")
    assert ar.text_format(b"\xef\xbb\xbfx", None, "utf-8") == TextFormat("utf-8", True)
    assert ar.text_format(None, None, "utf-8") == TextFormat()


# -- the work -----------------------------------------------------------------------------------
class Store:
    def __init__(self, plans: dict[str, RevertPlan] | None = None) -> None:
        self.plans = plans or {}
        self.accepted: list[tuple[str, bytes | None]] = []
        self.planned_with: list[bytes | None] = []
        self.change: Change | None = None
        self.pre: bytes | None = b"a\nb\n"

    async def accept(self, cp: Any, path: str, data: bytes | None, **_kw: Any) -> bool:
        self.accepted.append((path, data))
        return True

    async def revert_plan(self, change: Change, current: bytes | None) -> RevertPlan:
        self.planned_with.append(current)
        return self.plans[change.path]

    async def checkpoints(self, root: Any) -> list[Checkpoint]:
        return [CP]

    async def changes(self, cp: Any, **_kw: Any) -> ChangeSet:
        assert self.change is not None
        return ChangeSet(cp, changes=(self.change,))

    async def pre_image_bytes(self, change: Change) -> bytes | None:
        return self.pre


def test_accept_files_takes_only_what_was_listed(tmp_path: Path) -> None:
    a, b = tmp_path / "a.txt", tmp_path / "b.txt"
    a.write_bytes(b"new a")
    b.write_bytes(b"changed again")
    store: Any = Store()
    failed = asyncio.run(
        work.accept_files(
            store, CP, [_change(a, digest=_sha(b"new a")), _change(b, digest=_sha(b"listed b"))]
        )  # type: ignore[arg-type]
    )
    assert store.accepted == [(str(a), b"new a")]
    assert failed == [(str(b), REASON_STALE)]


def test_plan_reverts_uses_the_buffer_else_the_disk(tmp_path: Path) -> None:
    a, b = tmp_path / "a.txt", tmp_path / "b.txt"
    a.write_bytes(b"disk a")
    store = Store({str(a): RevertPlan("write", b"old"), str(b): RevertPlan("none", reason="x")})
    targets = [work.Target(_change(a), ("buffer ą", TextFormat("cp1250"))), work.Target(_change(b))]
    planned = asyncio.run(work.plan_reverts(store, targets))  # type: ignore[arg-type]
    assert store.planned_with == ["buffer ą".encode("cp1250"), None]
    assert [p.plan.action for p in planned] == ["write", "none"]


class TabStore(Store):
    """A store that plans as the real one: ``none`` (stale) unless the bytes about to be
    replaced are what the change was listed with. ``fresh``: the file listed again."""

    def __init__(self, fresh: Change | None) -> None:
        super().__init__()
        self.fresh = fresh
        self.listed_with: list[Any] = []

    async def revert_plan(self, change: Change, current: bytes | None) -> RevertPlan:
        self.planned_with.append(current)
        if change.current_digest != (None if current is None else _sha(current)):
            return RevertPlan("none", reason=REASON_STALE)
        return RevertPlan("write", b"before")

    async def changes(self, cp: Any, **kw: Any) -> ChangeSet:
        self.listed_with.append(kw.get("current"))
        return ChangeSet(cp, changes=(self.fresh,) if self.fresh is not None else ())


def test_a_tab_with_unsaved_edits_is_planned_with_its_own_text(tmp_path: Path) -> None:
    """Marcin, 2026-12-07: a hunk reverted in the file's tab (not saved), then *Revert all*
    "did nothing" — the change was listed with the disk's bytes, the tab held other text,
    and the plan was ``none``. The tab is what a revert replaces: the file is listed again
    with the tab's text."""
    a = tmp_path / "a.txt"
    listed = _change(a, digest=_sha(b"agent"))
    fresh = _change(a, digest=_sha(b"mine"))
    store = TabStore(fresh)
    target = work.Target(listed, ("mine", TextFormat()), dirty=True)
    (p,) = asyncio.run(work.plan_reverts(store, [target], CP))  # type: ignore[arg-type]
    assert p.plan == RevertPlan("write", b"before") and p.target.change is fresh
    assert p.target.buffer == ("mine", TextFormat()) and p.current == b"mine"
    assert store.listed_with == [{a: b"mine"}]


def test_a_tab_that_already_has_the_checkpoints_text_says_so(tmp_path: Path) -> None:
    a = tmp_path / "a.txt"
    store = TabStore(None)  # listed with the tab's text: no change left
    target = work.Target(_change(a, digest=_sha(b"agent")), ("before", TextFormat()), dirty=True)
    (p,) = asyncio.run(work.plan_reverts(store, [target], CP))  # type: ignore[arg-type]
    assert p.plan == RevertPlan("none", reason=ar.TAB_AT_CHECKPOINT)


def test_only_a_tab_with_unsaved_edits_is_planned_again(tmp_path: Path) -> None:
    a = tmp_path / "a.txt"
    a.write_bytes(b"changed again")
    listed = _change(a, digest=_sha(b"agent"))
    store = TabStore(_change(a, digest=_sha(b"x")))
    targets = [
        work.Target(listed, ("x", TextFormat())),  # a saved tab: the file changed meanwhile
        work.Target(listed),  # not open
    ]
    planned = asyncio.run(work.plan_reverts(store, targets, CP))  # type: ignore[arg-type]
    assert [p.plan.reason for p in planned] == [REASON_STALE, REASON_STALE]
    # no checkpoint to list since (or another one than the change's): the plan stays
    dirty = work.Target(listed, ("x", TextFormat()), dirty=True)
    for cp in (None, CP2):
        (p,) = asyncio.run(work.plan_reverts(store, [dirty], cp))  # type: ignore[arg-type]
        assert p.plan.reason == REASON_STALE
    assert store.listed_with == []


def test_revert_status_names_the_reason_of_a_single_file() -> None:
    why = {r"\\wsl.localhost\Ubuntu\home\me\p\views\api.py": ar.TAB_AT_CHECKPOINT}
    assert ar.revert_status(0, 0, 0, why) == (
        f"Agent changes: api.py not reverted: {ar.TAB_AT_CHECKPOINT}"
    )
    assert ar.revert_status(0, 0, 0, {"/p/a.py": "locked"}) == (
        "Agent changes: a.py not reverted: locked"
    )
    # more than one file, or something was done: the counts (the reasons are in the rows)
    assert ar.revert_status(1, 0, 0, {"/p/a.py": "locked"}) == ar.revert_summary(1, 0, 0, 1)
    assert ar.revert_status(0, 0, 0, {"/p/a.py": "x", "/p/b.py": "y"}) == (
        ar.revert_summary(0, 0, 0, 2)
    )
    assert ar.revert_status(2, 0, 0, {}, in_tabs=1) == ar.revert_summary(2, 0, 0, 0, in_tabs=1)


class History:
    """A fake local history: ``keeps`` False = off / too big (nothing kept)."""

    def __init__(self, keeps: bool = True) -> None:
        self.keeps = keeps
        self.kept: list[tuple[Path, bytes]] = []

    async def snapshot(self, path: Path, data: bytes, reason: str) -> Any:
        assert reason == "revert"
        if not self.keeps:
            return None
        if self.kept and self.kept[-1] == (path, data):
            return None  # the same bytes as the newest version: already kept
        self.kept.append((path, data))
        return f"id-{len(self.kept)}"

    async def timeline(self, path: Path) -> list[Any]:
        n = len(self.kept)
        return [type("E", (), {"id": f"id-{n}"})()] if self.keeps and n else []

    async def read(self, snapshot_id: str) -> bytes | None:
        return self.kept[int(snapshot_id[3:]) - 1][1]


def test_apply_on_disk_backs_up_writes_and_checks(tmp_path: Path) -> None:
    a = tmp_path / "sub" / "a.txt"
    a.parent.mkdir()
    a.write_bytes(b"agent")
    h = History()
    p = work.Planned(work.Target(_change(a)), RevertPlan("write", b"before"), b"agent")
    assert asyncio.run(work.apply_on_disk(p, h)) is None
    assert a.read_bytes() == b"before" and h.kept == [(a, b"agent")]
    # the file changed after the plan: nothing written
    a.write_bytes(b"user edit")
    assert asyncio.run(work.apply_on_disk(p, h)) == REASON_STALE
    assert a.read_bytes() == b"user edit"
    # a "none" plan is never acted on
    none = work.Planned(work.Target(_change(a)), RevertPlan("none", reason="gone"), b"user edit")
    assert asyncio.run(work.apply_on_disk(none, h)) == "gone"


def test_an_existing_identical_version_counts_as_the_backup(tmp_path: Path) -> None:
    a = tmp_path / "a.txt"
    a.write_bytes(b"agent")
    h = History()
    h.kept.append((a, b"agent"))
    p = work.Planned(work.Target(_change(a)), RevertPlan("write", b"before"), b"agent")
    assert asyncio.run(work.apply_on_disk(p, h)) is None and a.read_bytes() == b"before"


def test_no_backup_no_write_unless_the_user_agreed(tmp_path: Path) -> None:
    a = tmp_path / "a.txt"
    a.write_bytes(b"agent")
    p = work.Planned(work.Target(_change(a)), RevertPlan("write", b"before"), b"agent")
    assert asyncio.run(work.apply_on_disk(p, History(keeps=False))) == work.NO_BACKUP
    assert a.read_bytes() == b"agent"
    assert asyncio.run(work.apply_on_disk(p, History(keeps=False), without_backup=True)) is None
    assert a.read_bytes() == b"before"


def test_a_permanent_delete_needs_the_users_agreement(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setattr(work, "_trash", lambda _path: False)  # no recycle bin
    new = tmp_path / "new.txt"
    new.write_bytes(b"agent made it")
    d = work.Planned(
        work.Target(_change(new, "added", _pre(False))), RevertPlan("delete"), b"agent made it"
    )
    h = History()
    assert asyncio.run(work.apply_on_disk(d, h)) == work.NO_BACKUP and new.exists()
    assert asyncio.run(work.apply_on_disk(d, h, without_backup=True)) is None
    assert not new.exists() and h.kept[0] == (new, b"agent made it")


def test_apply_on_disk_restores_a_deleted_file_and_trashes_an_added_one(
    tmp_path: Path, monkeypatch: Any
) -> None:
    gone = tmp_path / "deep" / "gone.txt"
    p = work.Planned(work.Target(_change(gone, "deleted")), RevertPlan("write", b"back"), None)
    assert asyncio.run(work.apply_on_disk(p, History(keeps=False))) is None  # nothing replaced
    assert gone.read_bytes() == b"back"
    trashed: list[Path] = []

    def trash(path: Path) -> bool:
        trashed.append(path)
        path.unlink()
        return True

    monkeypatch.setattr(work, "_trash", trash)
    new = tmp_path / "new.txt"
    new.write_bytes(b"agent made it")
    d = work.Planned(
        work.Target(_change(new, "added", _pre(False))), RevertPlan("delete"), b"agent made it"
    )
    assert asyncio.run(work.apply_on_disk(d, History())) is None
    assert trashed == [new] and not new.exists()


def _cp(n: int, origin: str, session: str = "", label: str = "") -> Checkpoint:
    t = 1_764_800_000_000 + n * 1000
    return Checkpoint(f"cp-{t}-0123456789ab", t, "/p", label, origin, session)  # type: ignore[arg-type]


def test_default_checkpoint_is_the_first_prompt_of_the_newest_session() -> None:
    """The failure of 2026-12-07: Claude Code reported a background subagent's hand-back as
    a prompt, its checkpoint became the default start and the list was empty. The default
    start is the first prompt of the conversation, whatever prompts follow."""
    p1, e1 = _cp(1, "prompt", "A", "plan it"), _cp(2, "turn_end", "A")
    p2, e2 = _cp(3, "prompt", "A", "yes, do it"), _cp(4, "turn_end", "A")
    p3, e3 = _cp(5, "prompt", "A", "(a subagent reported back)"), _cp(6, "turn_end", "A")
    assert ar.default_checkpoint([e1, p1]) == p1
    assert ar.default_checkpoint([e3, p3, e2, p2, e1, p1]) == p1
    # another claude (a restart, another terminal): its first prompt starts a new list
    q1, q2 = _cp(7, "prompt", "B"), _cp(9, "prompt", "B")
    assert ar.default_checkpoint([q1, e3, p3, e2, p2, e1, p1]) == q1
    assert ar.default_checkpoint([q2, _cp(8, "turn_end", "B"), q1, e3, p3, p2, p1]) == q1
    # two sessions taking turns: the newest prompt's session, from its first prompt on
    assert ar.default_checkpoint([_cp(10, "prompt", "A"), q2, q1, p3, p2, p1]) == p1
    # a manual checkpoint is a start the user set: the newest thing, or inside the session
    manual = _cp(4, "manual")
    assert ar.default_checkpoint([manual, p2, e1, p1]) == manual
    assert ar.default_checkpoint([e3, p3, manual, p2, e1, p1]) == manual
    assert ar.default_checkpoint([q1, manual, p2, e1, p1]) == q1  # ... not before it began
    # checkpoints of an older build carry no tag: each prompt is its own start
    old1, old2 = _cp(1, "prompt"), _cp(3, "prompt")
    assert ar.default_checkpoint([_cp(4, "turn_end"), old2, old1]) == old2
    assert ar.default_checkpoint([p3, old2, old1]) == p3


def test_the_since_box_offers_the_prompts_and_names_the_start() -> None:
    p1, e1 = _cp(1, "prompt", "A", "plan it"), _cp(2, "turn_end", "A")
    p2, e2 = _cp(3, "prompt", "A", "yes, do it"), _cp(4, "turn_end", "A")
    cps = [e2, p2, e1, p1]
    assert ar.chooser(cps, p1) == [p2, p1]
    assert ar.chooser(cps, e1) == [p2, e1, p1]  # the one chosen stays visible
    assert ar.chooser([e2, e1], None) == [e2, e1]  # nothing else to offer
    m = ar.PaneModel(root="/p")
    m.set_checkpoints(cps)
    wire = m.wire(now_ms=p1.time_ms)
    assert wire["checkpoint"] == p1.id
    assert [c["id"] for c in wire["checkpoints"]] == [p2.id, p1.id]
    texts = [c["text"] for c in wire["checkpoints"]]
    assert texts[1].endswith(f"plan it · {ar.SESSION_START}")
    assert ar.SESSION_START not in texts[0]
    m.set_checkpoints([e1, p1])  # one prompt: the start is the newest prompt, no mark
    assert ar.SESSION_START not in m.wire(now_ms=p1.time_ms)["checkpoints"][0]["text"]


def test_prompts_nobody_typed_are_named_not_quoted() -> None:
    hand_back = '<agent-message from="ae9b9d1c3c7d972a7">\n[Subagent hand-back] done'
    assert ar.prompt_label(hand_back) == "(a subagent reported back)"
    task = "<task-notification>\n<task-id>b1</task-id> finished"
    assert ar.prompt_label(task) == "(a background task finished)"
    assert ar.prompt_label("  fix <agent-message parsing") == "fix <agent-message parsing"


def test_default_checkpoint_is_the_start_of_the_last_exchange(tmp_path: Path) -> None:
    """After a turn the newest checkpoint is its turn_end one (nothing changed since): by
    default the pane lists since the prompt before it — the turn's changes."""
    end = Checkpoint("cp-1764800002000-0123456789ab", 1_764_800_002_000, "/p", "", "turn_end")
    assert ar.default_checkpoint([end, CP]) == CP
    assert ar.default_checkpoint([end, CP2, CP]) == CP2  # a manual one starts one too
    assert ar.default_checkpoint([end]) == end
    assert ar.default_checkpoint([]) is None
    m = ar.PaneModel(root="/p")
    m.set_checkpoints([end, CP])
    assert m.checkpoint == CP and m.wire()["checkpoint"] == CP.id
    m.selected_cp = end.id
    m.set_checkpoints([end, CP])
    assert m.checkpoint == end  # a choice stays
    store = Store()
    store.change = _change(tmp_path / "a.txt")
    store.checkpoints = lambda _root: _async([end, CP])  # type: ignore[method-assign]
    _cps, cs, _rows = asyncio.run(work.list_rows(store, tmp_path, None, "utf-8"))  # type: ignore[arg-type]
    assert cs is not None and cs.checkpoint == CP  # the list and the model agree


async def _async(v: Any) -> Any:
    return v


def test_before_missing_says_why_and_takes_the_revert() -> None:
    gone = _change("/p/a.py", pre=_pre(True))  # a history pre-image, its bytes unreadable
    assert ar.before_missing(gone, None) == REASON_GONE
    assert ar.before_missing(gone, b"x") == ""
    assert ar.before_missing(_change("/p/n.py", "added", _pre(False)), None) == ""
    assert ar.before_missing(_change("/p/u.py", pre=_pre(None)), None) == REASON_UNKNOWN
    assert ar.before_missing(_change("/p/u.py", pre=_pre(None, reason="why")), None) == "why"
    row = ar.row_for(gone, "/p", None, ar.before_missing(gone, None))
    assert not row.revertible and row.why == REASON_GONE
    assert row.wire()["state"] == f"no revert: {REASON_GONE}"


def test_list_rows_marks_a_pre_image_that_cannot_be_read(tmp_path: Path) -> None:
    """A checkpoint of 0.8.0 whose snapshot id (``_noproject:15``) never resolves: listed,
    no counts, no revert, the reason shown — never counted as a whole new file."""
    f = tmp_path / "a.txt"
    f.write_bytes(b"a\nB\nc\n")
    store = Store()
    store.change = _change(f)  # type: ignore[attr-defined]
    store.pre = None
    _cps, _cs, rows = asyncio.run(work.list_rows(store, tmp_path, None, "utf-8"))  # type: ignore[arg-type]
    assert (rows[0].added, rows[0].removed, rows[0].revertible) == (None, None, False)
    assert rows[0].why == REASON_GONE


def test_list_rows_counts_lines(tmp_path: Path) -> None:
    f = tmp_path / "a.txt"
    f.write_bytes(b"a\nB\nc\n")
    store = Store()
    store.change = _change(f)  # type: ignore[attr-defined]
    cps, cs, rows = asyncio.run(work.list_rows(store, tmp_path, None, "utf-8"))  # type: ignore[arg-type]
    assert cps == [CP] and cs is not None
    assert (rows[0].rel, rows[0].added, rows[0].removed) == ("a.txt", 2, 1)


def test_one_failing_file_does_not_lose_the_others(tmp_path: Path) -> None:
    a, b = tmp_path / "a.txt", tmp_path / "b.txt"
    a.write_bytes(b"agent a")
    b.write_bytes(b"agent b")

    class Flaky(History):
        async def snapshot(self, path: Path, data: bytes, reason: str) -> Any:
            if path == a:
                raise ZeroDivisionError("odd failure")
            return await super().snapshot(path, data, reason)

    todo = [
        work.Planned(work.Target(_change(a)), RevertPlan("write", b"old a"), b"agent a"),
        work.Planned(work.Target(_change(b)), RevertPlan("write", b"old b"), b"agent b"),
    ]
    results = asyncio.run(work.apply_all(todo, Flaky()))
    assert [why for _p, why in results] == [work.NO_BACKUP, None]  # a: no copy, not written
    assert a.read_bytes() == b"agent a" and b.read_bytes() == b"old b"


def test_an_unexpected_error_is_that_files_failure(tmp_path: Path, monkeypatch: Any) -> None:
    a, b = tmp_path / "a.txt", tmp_path / "b.txt"
    a.write_bytes(b"x")
    b.write_bytes(b"y")
    real = work.apply_on_disk

    async def boom(p: Any, history: Any, *, without_backup: bool = False) -> Any:
        if p.target.change.path == str(a):
            raise KeyError("boom")
        return await real(p, history, without_backup=without_backup)

    monkeypatch.setattr(work, "apply_on_disk", boom)
    todo = [
        work.Planned(work.Target(_change(a)), RevertPlan("write", b"1"), b"x"),
        work.Planned(work.Target(_change(b)), RevertPlan("write", b"2"), b"y"),
    ]
    results = asyncio.run(work.apply_all(todo, History()))
    assert results[0][1] == "'boom'" and results[1][1] is None and b.read_bytes() == b"2"


def test_a_read_only_or_changed_tab_is_not_reverted_into() -> None:
    assert ar.buffer_refusal(read_only=True, planned_text="a", text_now="a") == ar.READ_ONLY
    assert ar.buffer_refusal(read_only=False, planned_text="a", text_now="b") == (
        ar.CHANGED_WHILE_PLANNED
    )
    assert ar.buffer_refusal(read_only=False, planned_text="a", text_now="a") is None


def test_accept_goes_to_the_checkpoint_the_changes_were_listed_against() -> None:
    c = _change("/p/a.py")  # listed against CP
    assert ar.accept_target(CP, CP, [c]) == (CP, "")
    assert ar.accept_target(CP, CP2, [c]) == (None, ar.LIST_OUTDATED)  # the chooser moved on
    other = Change("/p/b.py", "modified", _pre(), CP2.id)
    assert ar.accept_target(CP, CP, [c, other]) == (None, ar.LIST_OUTDATED)
    assert ar.accept_target(None, CP, [c])[0] is None


def test_the_file_commands_are_off_while_the_pane_is_busy() -> None:
    from types import SimpleNamespace

    from untitled3000.ui.agent_changes import commands as cmds

    rv = SimpleNamespace(
        model=ar.PaneModel(),
        change_for=lambda: _change("/p/a.py"),
        active_source=lambda: SimpleNamespace(until=None),
        ranged=lambda: False,
        tab_mismatch=lambda: False,
        by_key={"x": 1},
    )
    ext = SimpleNamespace(has=lambda n: n == "agent_changes", get=lambda n: rv)
    ctx: Any = SimpleNamespace(window=SimpleNamespace(ext=ext, project_root=Path("/p")))
    assert cmds._has_target(ctx) and cmds._in_agent_diff(ctx)
    rv.model.busy = "Reverting…"
    assert not cmds._has_target(ctx) and not cmds._in_agent_diff(ctx)
    rv.model.busy = ""
    assert cmds._can_change(ctx) and cmds._has_changes(ctx)
    rv.ranged = lambda: True  # the list shows a turn: greyed out, open diff still works
    assert not cmds._can_change(ctx) and not cmds._has_changes(ctx) and cmds._has_target(ctx)
    rv.ranged, rv.tab_mismatch = lambda: False, lambda: True
    assert not cmds._can_change(ctx)
    rv.active_source = lambda: SimpleNamespace(until=object())  # a turn's tab
    assert not cmds._in_agent_diff(ctx)


def test_messages_name_the_real_cause() -> None:
    assert ar.none_reason(REASON_STALE, dirty_tab=True) == ar.DIRTY_TAB
    assert ar.none_reason(REASON_STALE, dirty_tab=False) == REASON_STALE
    assert ar.none_reason("", dirty_tab=False) == ar.REVERT_NOTHING
    got = ar.revert_summary(3, 0, 0, 0, in_tabs=2)
    assert got == "Agent changes: 3 reverted (2 in open tabs: changed in the editor, not saved)"


def test_scan_and_note_scans_since_the_newest_checkpoint() -> None:
    from untitled3000.services.agent_changes.scan import ScanResult

    class NoteStore:
        def __init__(self, cps: list[Checkpoint]) -> None:
            self.cps, self.notes = cps, []

        async def checkpoints(self, _root: Any) -> list[Checkpoint]:
            return self.cps

        def note_changed(self, root: Any, *paths: Any, checkpoint_id: str = "") -> None:
            self.notes.append((root, paths, checkpoint_id))

    asked: list[int] = []

    async def scan(since: int) -> ScanResult:
        asked.append(since)
        return ScanResult(("/p/a.py",), False, "walk")

    store: Any = NoteStore([CP2, CP])  # newest first
    got = asyncio.run(work.scan_and_note(store, Path("/p"), scan))
    assert got == work.ScanOutcome(CP2.id, False, 1)
    assert asked == [CP2.time_ms] and store.notes == [(Path("/p"), ("/p/a.py",), CP2.id)]
    empty: Any = NoteStore([])
    assert asyncio.run(work.scan_and_note(empty, Path("/p"), scan)) == work.ScanOutcome(None)
    assert asked == [CP2.time_ms]  # no checkpoint: nothing to scan since


def test_the_tab_title_carries_the_number_of_files() -> None:
    assert ar.tab_title(0) == "Agent changes"
    assert ar.tab_title(3) == "Agent changes (3)"
    assert ar.tab_title(-1) == "Agent changes"


def test_the_console_is_marked_only_while_it_is_covered_and_wants_the_user() -> None:
    assert ar.console_marked("done", True) and ar.console_marked("waiting", True)
    assert not ar.console_marked("", True)  # Claude Code works again
    assert not ar.console_marked("done", False)  # the console is in view


def test_the_tour_travels_in_the_state_and_its_command_is_validated() -> None:
    from untitled3000.core.agent_review import PaneModel, parse_command

    m = PaneModel()
    assert m.wire()["tour"] is None
    m.tour = {"summary": "s", "attention": [], "steps": [], "current": None}
    assert m.wire()["tour"]["summary"] == "s"
    assert parse_command({"type": "tour", "index": 2}, {}).index == 2  # type: ignore[union-attr]
    for bad in (-1, True, "1", 5000, None):
        assert parse_command({"type": "tour", "index": bad}, {}) is None
