"""The agent's review guide on the service side: the store (bounded, per terminal / turn),
the tool (transport-neutral ``handle``) and the annotation provider in a real channel run
(``run_provider`` + ``merge``): notes land on hunks, go outdated, respect the setting."""

from __future__ import annotations

import asyncio
import dataclasses
import os
from pathlib import Path

import pytest

from untitled3000.core.diffdoc import from_texts
from untitled3000.core.paths import PathMapper
from untitled3000.core.review.annotations import facts_of, merge
from untitled3000.core.review.guide import Guide
from untitled3000.services.review import ProviderRegistry, run_provider
from untitled3000.services.review import guide_tool as T
from untitled3000.services.review.guide_provider import GuideProvider
from untitled3000.services.review.guides import MAX_TERMINALS, MAX_TURNS, GuideStore

OLD = "".join(f"line {i}\n" for i in range(1, 41))
NEW = OLD.replace("line 5\n", "line five\n").replace("line 30\n", "line thirty\nextra\n")


def context(root: Path, store: GuideStore, **kw: object) -> T.GuideContext:
    return T.GuideContext(root, PathMapper().to_host, str(root), "t1", store, **kw)  # type: ignore[arg-type]


def project(tmp_path: Path, text: str = NEW) -> Path:
    root = tmp_path / "demo"
    (root / "src").mkdir(parents=True)
    (root / "src" / "a.py").write_text(text, encoding="utf-8", newline="")
    return root


def call(args: object, ctx: T.GuideContext) -> T.ToolResult:
    return asyncio.run(T.handle(args, ctx))


# -- the store ---------------------------------------------------------------------------------
def test_the_store_keeps_the_latest_guide_per_terminal_and_one_per_turn(tmp_path: Path) -> None:
    s = GuideStore()
    a = s.put(tmp_path, "t1", Guide("a"))
    b = s.put(tmp_path, "t1", Guide("b"), turn="cp-1")
    c = s.put(tmp_path, "t1", Guide("c"), turn="cp-2")
    assert [g.guide.summary for g in s.guides()] == ["c", "b"]  # a was replaced by b
    assert s.newest(tmp_path) is c
    assert s.newest(tmp_path, turn="cp-1") is b
    assert s.newest(tmp_path, turn="cp-9") is c
    assert a not in s.guides()
    assert s.newest(tmp_path / "other") is None


def test_the_store_is_bounded(tmp_path: Path) -> None:
    s = GuideStore()
    for i in range(MAX_TURNS + 10):
        s.put(tmp_path, "t1", Guide(f"g{i}"), turn=f"cp-{i}")
    assert len(s.guides()) == MAX_TURNS
    for i in range(MAX_TERMINALS + 5):
        s.put(tmp_path / f"p{i}", f"t{i}", Guide("x"))
    assert len({g.terminal for g in s.guides()}) <= MAX_TERMINALS


def test_dropping_a_terminal_forgets_its_guides(tmp_path: Path) -> None:
    s = GuideStore()
    s.put(tmp_path, "t1", Guide("a"), turn="cp-1")
    s.put(tmp_path, "t2", Guide("b"))
    assert s.drop_terminal("t1") and not s.drop_terminal("t1")
    assert [g.guide.summary for g in s.guides()] == ["b"]


# -- the tool ----------------------------------------------------------------------------------
def test_the_definition_says_when_to_call_it() -> None:
    d = T.definition()
    assert d["name"] == "submit_review_guide"
    assert "end of a turn that changed files" in d["description"]
    assert d["inputSchema"]["required"] == ["summary"]


def test_a_good_call_is_kept_and_answered_briefly(tmp_path: Path) -> None:
    root, store, got = project(tmp_path), GuideStore(), []
    ctx = context(root, store, received=got.append)
    r = call(
        {
            "summary": "s",
            "notes": [
                {"path": "src/a.py", "start": 5, "text": "five"},
                {"path": "src/a.py", "start": 30, "end": 31, "text": "thirty"},
            ],
        },
        ctx,
    )
    assert r == T.ToolResult("Review guide received: 2 notes on 1 file.")
    assert len(got) == 1 and got[0].terminal == "t1"
    assert store.newest(root) is got[0]
    assert all(n.digest for n in got[0].guide.notes)  # anchored on the file as it is


def test_a_bad_call_keeps_nothing_and_says_what_is_wrong(tmp_path: Path) -> None:
    root, store = project(tmp_path), GuideStore()
    r = call(
        {"summary": "s", "notes": [{"path": "../x.py", "start": 1, "text": "t"}]},
        context(root, store),
    )
    assert r.is_error and "notes[0].path" in r.text and "outside the project" in r.text
    assert store.guides() == []
    assert call("nonsense", context(root, store)).is_error


def test_a_turn_counts_only_when_it_is_a_checkpoint(tmp_path: Path) -> None:
    root, store = project(tmp_path), GuideStore()

    async def turns(_root: Path) -> list[str]:
        return ["cp-1-aaaaaaaaaaaa"]

    ctx = context(root, store, turns=turns)
    call({"summary": "known", "turn": "cp-1-aaaaaaaaaaaa"}, ctx)
    call({"summary": "unknown", "turn": "cp-2-bbbbbbbbbbbb"}, ctx)
    assert store.newest(root, turn="cp-1-aaaaaaaaaaaa").guide.summary == "known"  # type: ignore[union-attr]
    assert store.newest(root).guide.summary == "unknown"  # type: ignore[union-attr]


def test_a_file_outside_the_project_is_never_read(tmp_path: Path) -> None:
    root = project(tmp_path)
    secret = tmp_path / "secret.txt"
    secret.write_text("x", encoding="utf-8")
    assert T.read_text(secret, root) is None
    link = root / "link.txt"
    try:
        os.symlink(secret, link)
    except OSError, NotImplementedError:
        return
    assert T.read_text(link, root) is None  # a link out of the project
    assert T.read_text(root / "src" / "a.py", root) == NEW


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


def run(provider: GuideProvider, f):
    async def go():
        return await run_provider(provider, f)

    return asyncio.run(go())


def test_the_provider_puts_the_notes_on_the_hunks_and_marks_them_outdated(tmp_path: Path) -> None:
    root, store = project(tmp_path), GuideStore()
    call(
        {"summary": "s", "notes": [{"path": "src/a.py", "start": 5, "text": "five"}]},
        context(root, store),
    )
    provider = GuideProvider(store)
    reg = ProviderRegistry()
    reg.register(provider, order=30)
    f = facts(root / "src" / "a.py")
    merged = merge([("guide", run(provider, f) or ())], len(f.hunks))
    assert [m.hunk for m in merged] == [0]
    n = merged[0].notes[0]
    assert (n.author, n.text, n.outdated) == ("agent", "Line 5: five", False)
    # the agent edits the hunk later: the same note is outdated now
    later = facts(root / "src" / "a.py", NEW.replace("line five\n", "line FIVE\n"))
    merged = merge([("guide", run(provider, later) or ())], len(later.hunks))
    assert merged[0].notes[0].outdated is True


def test_the_provider_has_nothing_for_other_files_or_when_off(tmp_path: Path) -> None:
    root, store = project(tmp_path), GuideStore()
    call(
        {"summary": "s", "notes": [{"path": "src/a.py", "start": 5, "text": "five"}]},
        context(root, store),
    )
    assert run(GuideProvider(store), facts(root / "src" / "other.py")) == ()
    assert run(GuideProvider(store, lambda: False), facts(root / "src" / "a.py")) == ()
    detached = dataclasses.replace(facts(root / "src" / "a.py"), worktree=None)
    assert run(GuideProvider(store), detached) == ()


def test_a_repeated_note_of_a_newer_guide_is_shown_once(tmp_path: Path) -> None:
    root, store = project(tmp_path), GuideStore()
    ctx = context(root, store)
    note = {"path": "src/a.py", "start": 5, "text": "five"}
    call({"summary": "1", "notes": [note]}, ctx)
    call({"summary": "2", "notes": [note, {**note, "start": 30, "text": "t"}]}, ctx)
    got = run(GuideProvider(store), facts(root / "src" / "a.py"))
    assert got is not None and sum(len(a.notes) for a in got) == 2


def test_the_store_has_a_byte_budget_and_evicts_the_oldest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from untitled3000.services.review import guides

    monkeypatch.setattr(guides, "MAX_BUDGET", 1000)
    s = GuideStore()
    for i in range(5):
        s.put(tmp_path, f"t{i}", Guide("x" * 400))
    kept = [g.terminal for g in s.guides()]
    assert kept == ["t4", "t3"]  # newest first; the older ones were evicted
    s.put(tmp_path, "t9", Guide("y" * 5000))  # larger than the budget: it alone stays
    assert [g.terminal for g in s.guides()] == ["t9"]


def test_the_tour_never_follows_another_terminals_guide(tmp_path: Path) -> None:
    s = GuideStore()
    mine = s.put(tmp_path, "t1", Guide("mine"))
    other = s.put(tmp_path, "t2", Guide("other"), turn="cp-9")
    assert s.for_terminal(tmp_path, "t1") is mine
    assert s.for_terminal(tmp_path, "t3") is None
    assert s.for_terminal(tmp_path, "t1", turn="cp-9") is other  # an exact checkpoint match
    assert s.for_terminal(tmp_path, "t1", turn="cp-8") is mine


def test_two_windows_with_the_same_project_and_terminal_do_not_share_guides(
    tmp_path: Path,
) -> None:
    s = GuideStore()
    a = s.put(tmp_path, "t1", Guide("in w1"), scope="w1")
    b = s.put(tmp_path, "t1", Guide("in w2"), scope="w2")
    assert a.scope == "w1" and b.scope == "w2"
    assert s.for_terminal(tmp_path, "t1", scope="w1") is a
    assert s.for_terminal(tmp_path, "t1", scope="w2") is b
    assert s.for_terminal(tmp_path, "t1", scope="w3") is None
    assert s.newest(tmp_path, scope="w1") is a
    assert s.newest(tmp_path) is b  # no scope: any window
    c = s.put(tmp_path, "t1", Guide("again in w1"), scope="w1")  # replaces only w1's
    assert {g.id for g in s.guides()} == {b.id, c.id}
    assert s.drop_terminal("t1", tmp_path, scope="w1")
    assert s.for_terminal(tmp_path, "t1", scope="w1") is None
    assert s.for_terminal(tmp_path, "t1", scope="w2") is b  # the other window keeps its guide
    assert not s.drop_terminal("t1", tmp_path, scope="w1")


def test_the_tool_keeps_the_guide_in_the_scope_of_its_window(tmp_path: Path) -> None:
    root = project(tmp_path)
    store = GuideStore()
    assert not call({"summary": "x"}, context(root, store, scope="w7")).is_error
    assert store.for_terminal(root, "t1", scope="w7") is not None
    assert store.for_terminal(root, "t1", scope="w8") is None


def test_a_checkpoint_match_is_shared_by_the_windows_of_a_project(tmp_path: Path) -> None:
    s = GuideStore()
    other = s.put(tmp_path, "t1", Guide("w2"), turn="cp-1", scope="w2")
    assert s.for_terminal(tmp_path, "t1", turn="cp-1", scope="w1") is other


def test_dropping_a_terminal_of_one_project_keeps_the_others(tmp_path: Path) -> None:
    s = GuideStore()
    s.put(tmp_path / "a", "t1", Guide("a"))
    s.put(tmp_path / "b", "t1", Guide("b"))
    assert s.drop_terminal("t1", tmp_path / "a")
    assert [g.guide.summary for g in s.guides()] == ["b"]
