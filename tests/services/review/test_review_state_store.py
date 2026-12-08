"""The reviewed state on disk (``services/review/state_store.py``): file per project, atomic
write, a corrupt / oversized / foreign file starts empty and keeps a ``.bak``, the age and
size caps, saving off the calling thread, one state for every diff of the same content."""

from __future__ import annotations

import asyncio
import json
import os
import threading
from pathlib import Path

import pytest

from untitled3000.core import history_policy as hp
from untitled3000.core.diffdoc import from_texts
from untitled3000.core.gitdiff import FileDiff
from untitled3000.core.review.annotations import DiffFacts, facts_of
from untitled3000.core.review.state import MAX_MARKS, Mark, ReviewState, hunk_key
from untitled3000.services.review import state_store as ss
from untitled3000.services.review.reviewed import ReviewedProvider, set_hunks
from untitled3000.services.review.state_store import ReviewService, ReviewStore

NOW = 1_000_000_000.0


def store(tmp_path: Path, now: float = NOW) -> ReviewStore:
    return ReviewStore(tmp_path / "review", clock=lambda: now)


def service(tmp_path: Path, root: Path, **kw: object) -> ReviewService:
    return ReviewService(store(tmp_path), lambda: [root], **kw)  # type: ignore[arg-type]


def diff_facts(
    root: Path, *, rel: str = "src/a.py", kind: str = "working", path: str = ""
) -> DiffFacts:
    old = "a\nb\nc\nd\ne\nf\ng\nh\ni\nj\nk\nl\n"
    new = old.replace("b\n", "B\n").replace("k\n", "K\n")
    doc = from_texts(old, new)
    return facts_of(
        doc,
        path=path or rel,
        kind=kind,
        worktree=root / rel,
        old_text=old,
        new_text=new,
    )


# -- the files ----------
def test_missing_file_is_an_empty_state(tmp_path: Path) -> None:
    assert len(store(tmp_path).load("p1")) == 0


def test_save_and_load_round_trip(tmp_path: Path) -> None:
    s = store(tmp_path)
    st = ReviewState()
    st.mark("a" * 32, "x.py", NOW)
    s.save("p1", st)
    back = s.load("p1")
    assert back.get("a" * 32) == Mark(int(NOW), "x.py")
    assert s.path("p1") == tmp_path / "review" / "p1.json"
    # no temp file is left behind
    assert [p.name for p in (tmp_path / "review").iterdir()] == ["p1.json"]


def test_a_corrupt_file_starts_empty_and_keeps_a_bak(tmp_path: Path) -> None:
    s = store(tmp_path)
    s.path("p1").parent.mkdir(parents=True)
    s.path("p1").write_text("{not json", encoding="utf-8")
    assert len(s.load("p1")) == 0
    assert not s.path("p1").exists()
    assert s.path("p1").with_name("p1.json.bak").read_text(encoding="utf-8") == "{not json"
    st = ReviewState()
    st.mark("a" * 32, "x", NOW)
    s.save("p1", st)  # the next save does not destroy the evidence
    assert s.path("p1").with_name("p1.json.bak").exists()
    assert len(s.load("p1")) == 1


@pytest.mark.parametrize("text", ['{"version": 7, "hunks": {}}', "[1, 2]", '{"hunks": {}}'])
def test_a_foreign_file_is_kept_aside(tmp_path: Path, text: str) -> None:
    s = store(tmp_path)
    s.path("p1").parent.mkdir(parents=True)
    s.path("p1").write_text(text, encoding="utf-8")
    assert len(s.load("p1")) == 0
    assert s.path("p1").with_name("p1.json.bak").read_text(encoding="utf-8") == text


def test_an_oversized_file_is_not_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ss, "MAX_FILE_BYTES", 100)
    s = store(tmp_path)
    s.path("p1").parent.mkdir(parents=True)
    s.path("p1").write_text(json.dumps({"version": 1, "hunks": {}, "pad": "x" * 500}), "utf-8")
    assert len(s.load("p1")) == 0
    assert s.path("p1").with_name("p1.json.bak").exists()


def test_old_marks_are_pruned_on_load(tmp_path: Path) -> None:
    old, fresh = "a" * 32, "b" * 32
    s = store(tmp_path)
    st = ReviewState({old: Mark(int(NOW) - 100 * 86400), fresh: Mark(int(NOW) - 86400)})
    s.save("p1", st)
    assert list(s.load("p1")) == [fresh]


def test_the_size_cap_applies_on_load(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ss, "MAX_MARKS", 3)
    s = store(tmp_path)
    s.save("p1", ReviewState({f"{i:032x}": Mark(int(NOW) - 100 + i) for i in range(6)}))
    assert list(s.load("p1")) == [f"{i:032x}" for i in (3, 4, 5)]
    assert MAX_MARKS >= 10_000  # the real cap is generous


# -- the service ----------
def test_locate_uses_the_project_root_and_its_id(tmp_path: Path) -> None:
    root = tmp_path / "proj"
    svc = service(tmp_path, root)
    assert svc.locate(root / "src" / "a.py", "ignored") == (hp.project_id(root), "src/a.py")
    # not under any root: the id of "no project" and the source's own path
    assert svc.locate(tmp_path / "other" / "b.py", "b.py") == (hp.NOPROJECT_ID, "b.py")
    assert svc.locate(None, "x\\y.py") == (hp.NOPROJECT_ID, "x/y.py")


def test_set_reviewed_needs_a_loaded_state(tmp_path: Path) -> None:
    svc = service(tmp_path, tmp_path)
    with pytest.raises(ValueError, match="not loaded"):
        svc.set_reviewed("p", "f", ["a" * 32], True)


def test_marks_reach_the_disk_on_a_worker_thread(tmp_path: Path) -> None:
    svc = service(tmp_path, tmp_path)
    svc.load("p1")
    wrote: list[str] = []
    real = svc.store.save

    def save(project: str, st: ReviewState) -> None:
        wrote.append(threading.current_thread().name)
        real(project, st)

    svc.store.save = save  # type: ignore[method-assign]
    assert svc.set_reviewed("p1", "f.py", ["a" * 32, "b" * 32], True) == 2
    assert svc.set_reviewed("p1", "f.py", ["a" * 32], True) == 0  # already marked
    svc.flush()
    assert wrote and all(n.startswith("review-state") for n in wrote)
    assert threading.current_thread().name not in wrote
    assert set(store(tmp_path).load("p1")) == {"a" * 32, "b" * 32}
    assert svc.set_reviewed("p1", "f.py", ["a" * 32], False) == 1
    svc.shutdown()
    assert set(store(tmp_path).load("p1")) == {"b" * 32}


def test_a_burst_of_marks_is_a_few_writes(tmp_path: Path) -> None:
    svc = service(tmp_path, tmp_path)
    svc.load("p1")
    gate = threading.Event()
    n = 0
    real = svc.store.save

    def save(project: str, st: ReviewState) -> None:
        nonlocal n
        n += 1
        gate.wait(5)
        real(project, st)

    svc.store.save = save  # type: ignore[method-assign]
    for i in range(50):
        svc.set_reviewed("p1", "f", [f"{i:032x}"], True)
    gate.set()
    svc.shutdown()
    assert n <= 3
    assert len(store(tmp_path).load("p1")) == 50


def test_changed_is_called_when_marks_change(tmp_path: Path) -> None:
    calls: list[int] = []
    svc = service(tmp_path, tmp_path, changed=lambda: calls.append(1))
    svc.load("p")
    svc.set_reviewed("p", "f", ["a" * 32], True)
    svc.set_reviewed("p", "f", ["a" * 32], True)  # nothing changed
    assert calls == [1]
    svc.shutdown()


def test_marked_refreshes_old_marks_in_use(tmp_path: Path) -> None:
    s = store(tmp_path)
    k = "a" * 32
    s.save("p", ReviewState({k: Mark(int(NOW) - 30 * 86400, "f")}))
    svc = ReviewService(s, lambda: [])
    svc.load("p")
    assert svc.marked("p", [k, "b" * 32]) == [True, False]
    svc.shutdown()
    assert s.load("p").get(k) == Mark(int(NOW), "f")


def test_prune_is_explicit(tmp_path: Path) -> None:
    svc = service(tmp_path, tmp_path)
    svc.load("p")
    svc.set_reviewed("p", "f", ["a" * 32, "b" * 32], True)
    assert svc.prune("p", {"a" * 32}) == 1
    svc.shutdown()
    assert list(store(tmp_path).load("p")) == ["a" * 32]


def test_states_load_once_off_the_calling_thread(tmp_path: Path) -> None:
    svc = service(tmp_path, tmp_path)
    store(tmp_path).save("p", ReviewState({"a" * 32: Mark(int(NOW))}))
    threads: list[str] = []
    real = svc.store.load

    def load(project: str) -> ReviewState:
        threads.append(threading.current_thread().name)
        return real(project)

    svc.store.load = load  # type: ignore[method-assign]

    async def both() -> tuple[ReviewState, ReviewState]:
        return await asyncio.gather(svc.state("p"), svc.state("p"))

    a, b = asyncio.run(both())
    assert a is b and "a" * 32 in a
    assert len(threads) == 1 and threads[0] != threading.current_thread().name
    svc.shutdown()


# -- one state for every diff of the same content ----------
def test_the_same_hunk_has_one_key_in_every_diff(tmp_path: Path) -> None:
    root = tmp_path / "proj"
    svc = service(tmp_path, root)
    provider = ReviewedProvider(svc)
    working = diff_facts(root, kind="working")
    # an agent source names the file by its base name only: the key still follows the
    # file's place under the project root
    agent = diff_facts(root, kind="agent", path="a.py")
    assert svc.locate(agent.worktree, agent.path) == svc.locate(working.worktree, working.path)

    async def run() -> None:
        before = await provider.annotate(working)
        assert [a.reviewed for a in before] == [False, False]
        assert [a.hunk for a in before] == [0, 1]
        set_hunks(svc, working, [working.hunks[1]], True)
        for facts in (working, agent):
            anns = await provider.annotate(facts)
            assert [a.reviewed for a in anns] == [False, True]
            assert anns[1].actions[0].id == "unmark" and anns[0].actions[0].id == "mark"

    asyncio.run(run())
    svc.shutdown()
    pid = hp.project_id(root)
    keys = store(tmp_path).load(pid)
    h = working.hunks[1]
    assert list(keys) == [hunk_key("src/a.py", h.removed, h.added)]
    assert keys.get(next(iter(keys))) == Mark(int(NOW), "src/a.py")


def test_a_changed_hunk_is_unreviewed_again(tmp_path: Path) -> None:
    root = tmp_path / "proj"
    svc = service(tmp_path, root)
    provider = ReviewedProvider(svc)
    facts = diff_facts(root)

    async def run() -> None:
        await provider.annotate(facts)
        set_hunks(svc, facts, list(facts.hunks), True)
        assert [a.reviewed for a in await provider.annotate(facts)] == [True, True]
        old = "a\nb\nc\nd\ne\nf\ng\nh\ni\nj\nk\nl\n"
        edited = old.replace("b\n", "B2\n").replace("k\n", "K\n")  # the first hunk changed
        again = facts_of(
            from_texts(old, edited),
            path="src/a.py",
            kind="working",
            worktree=root / "src/a.py",
            old_text=old,
            new_text=edited,
        )
        assert [a.reviewed for a in await provider.annotate(again)] == [False, True]

    asyncio.run(run())
    svc.shutdown()


def test_hunks_with_no_changed_line_get_nothing(tmp_path: Path) -> None:
    svc = service(tmp_path, tmp_path)
    provider = ReviewedProvider(svc)
    facts = diff_facts(tmp_path)
    assert asyncio.run(provider.annotate(DiffFacts("a", "working", None, None, None, ()))) == []
    assert facts.hunks and len(asyncio.run(provider.annotate(facts))) == len(facts.hunks)
    svc.shutdown()


def test_the_action_marks_and_unmarks(tmp_path: Path) -> None:
    root = tmp_path / "proj"
    changed: list[int] = []
    svc = service(tmp_path, root, changed=lambda: changed.append(1))
    provider = ReviewedProvider(svc)
    facts = diff_facts(root)

    async def run() -> None:
        assert (
            await provider.on_action("mark", facts.hunks[0], None, facts) == "Hunk marked reviewed"
        )
        assert [a.reviewed for a in await provider.annotate(facts)] == [True, False]
        assert (
            await provider.on_action("unmark", facts.hunks[0], None, facts)
            == "Hunk marked unreviewed"
        )
        assert [a.reviewed for a in await provider.annotate(facts)] == [False, False]
        with pytest.raises(ValueError):
            await provider.on_action("nope", facts.hunks[0], None, facts)

    asyncio.run(run())
    assert changed == [1, 1]
    svc.shutdown()


def test_the_commit_warning_counts_staged_hunks_with_the_diff_tabs_keys(tmp_path: Path) -> None:
    from untitled3000.core.gitdiff import parse_diff
    from untitled3000.services.review.reviewed import unreviewed_staged

    root = tmp_path / "proj"
    svc = service(tmp_path, root)
    facts = diff_facts(root)  # the same file the diff tab shows: hunks "B" and "K"
    patch = (
        b"diff --git a/src/a.py b/src/a.py\n--- a/src/a.py\n+++ b/src/a.py\n"
        b"@@ -1,5 +1,5 @@\n a\n-b\n+B\n c\n d\n e\n"
        b"@@ -9,4 +9,4 @@\n i\n j\n-k\n+K\n l\n"
        b"diff --git a/img.png b/img.png\nBinary files a/img.png and b/img.png differ\n"
    )
    diffs = parse_diff(patch)

    async def run() -> None:
        assert await unreviewed_staged(svc, diffs, root) == (2, 2)
        await ReviewedProvider(svc).annotate(facts)
        set_hunks(svc, facts, [facts.hunks[0]], True)  # marked in the diff tab
        assert await unreviewed_staged(svc, diffs, root) == (1, 2)
        assert await unreviewed_staged(svc, [], root) == (0, 0)

    asyncio.run(run())
    svc.shutdown()


# -- the repository is the project ----------
def test_keys_follow_the_git_repository_not_the_open_roots(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "pkg").mkdir()
    (repo / "pkg" / "a.py").write_text("x\n", encoding="utf-8")
    file = repo / "pkg" / "a.py"
    expect = (hp.project_id(repo.resolve()), "pkg/a.py")
    for roots in ([], [repo], [repo / "pkg"], [repo / "pkg", repo]):
        svc = ReviewService(store(tmp_path), lambda roots=roots: roots)
        assert svc.locate(file, "a.py") == expect, roots
    # a file that is gone (a deleted file's diff) still lands in the same place
    svc = ReviewService(store(tmp_path), lambda: [])
    assert svc.locate(repo / "pkg" / "gone.py", "x") == (expect[0], "pkg/gone.py")


def test_outside_git_the_deepest_open_root_is_used(tmp_path: Path) -> None:
    root = tmp_path / "plain"
    (root / "sub").mkdir(parents=True)
    (root / "sub" / "b.py").write_text("x\n", encoding="utf-8")
    svc = ReviewService(store(tmp_path), lambda: [root, root / "sub"])
    assert svc.locate(root / "sub" / "b.py", "b.py") == (
        hp.project_id((root / "sub").resolve()),
        "b.py",
    )


@pytest.mark.skipif(os.name != "nt", reason="Windows spells paths in any case")
def test_the_on_disk_case_is_used_on_windows(tmp_path: Path) -> None:
    repo = tmp_path / "Repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "Pkg").mkdir()
    (repo / "Pkg" / "A.py").write_text("x\n", encoding="utf-8")
    svc = ReviewService(store(tmp_path), lambda: [])
    shout = Path(str(repo).upper()) / "PKG" / "A.PY"
    assert svc.locate(shout, "a.py") == svc.locate(repo / "Pkg" / "A.py", "a.py")
    assert svc.locate(shout, "a.py")[1] == "Pkg/A.py"


# -- an unreadable file is never overwritten ----------
def test_a_read_error_is_retried(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    s = store(tmp_path)
    s.save("p", ReviewState({"a" * 32: Mark(int(NOW))}))
    monkeypatch.setattr(ss.time, "sleep", lambda _s: None)
    real = Path.open
    fails = [2]

    def flaky(self: Path, *a: object, **k: object):  # type: ignore[no-untyped-def]
        if self.name == "p.json" and fails[0] > 0:
            fails[0] -= 1
            raise PermissionError("sharing violation")
        return real(self, *a, **k)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "open", flaky)
    assert "a" * 32 in s.load("p")


def test_an_unreadable_file_makes_the_project_read_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = store(tmp_path)
    s.save("p", ReviewState({"a" * 32: Mark(int(NOW))}))
    before = s.path("p").read_bytes()
    monkeypatch.setattr(ss.time, "sleep", lambda _s: None)
    real = Path.open
    locked = [True]

    def locked_open(self: Path, *a: object, **k: object):  # type: ignore[no-untyped-def]
        if self.name == "p.json" and locked[0]:
            raise PermissionError("sharing violation")
        return real(self, *a, **k)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "open", locked_open)
    svc = ReviewService(s, lambda: [])
    svc.load("p")
    assert svc.set_reviewed("p", "f", ["b" * 32], True) == 1  # works in memory
    svc.flush()
    locked[0] = False
    assert s.path("p").read_bytes() == before  # the real marks were not wiped
    svc.shutdown()
    assert s.path("p").read_bytes() == before


# -- shutdown ----------
def test_flush_is_bounded_and_goes_through_the_worker(tmp_path: Path) -> None:
    svc = service(tmp_path, tmp_path)
    svc.load("p")
    gate = threading.Event()
    threads: list[str] = []
    real = svc.store.save

    def slow(project: str, st: ReviewState) -> None:
        threads.append(threading.current_thread().name)
        gate.wait(5)
        real(project, st)

    svc.store.save = slow  # type: ignore[method-assign]
    svc.set_reviewed("p", "f", ["a" * 32], True)
    assert svc.flush(timeout=0.2) is False  # the rest of shutdown can go on
    gate.set()
    assert svc.flush(timeout=5) is True
    assert threads and all(n.startswith("review-state") for n in threads)
    svc.shutdown()


# -- two editor processes ----------
def test_two_processes_merge_their_marks(tmp_path: Path) -> None:
    a, b = service(tmp_path, tmp_path), service(tmp_path, tmp_path)
    a.load("p")
    b.load("p")
    k1, k2 = "1" * 32, "2" * 32
    a.set_reviewed("p", "f", [k1], True)
    a.flush()
    b.set_reviewed("p", "f", [k2], True)  # b never saw k1
    b.flush()
    assert set(store(tmp_path).load("p")) == {k1, k2}
    a.set_reviewed("p", "f", [k1], False)  # an unmark is not undone by the merge
    a.flush()
    assert set(store(tmp_path).load("p")) == {k2}
    b.set_reviewed("p", "f", [k2], False)
    b.flush()
    assert set(store(tmp_path).load("p")) == set()
    a.shutdown()
    b.shutdown()


def test_the_newer_time_wins_in_a_merge(tmp_path: Path) -> None:
    k = "1" * 32
    s = store(tmp_path)
    s.save("p", ReviewState({k: Mark(int(NOW) + 500, "newer")}))
    svc = service(tmp_path, tmp_path)
    svc.load("p")
    svc.loaded("p").mark(k, "older", NOW)  # type: ignore[union-attr]
    svc._schedule("p")
    svc.flush()
    assert s.load("p").get(k) == Mark(int(NOW) + 500, "newer")
    svc.shutdown()


# -- the commit warning: the same keys as the diff tab ------
def _tab_facts(
    root: Path, name: str, old: bytes, new: bytes, patch: bytes, fallback: str
) -> tuple[FileDiff, DiffFacts]:
    """The facts the diff tab makes of a staged file (its own decoding)."""
    from untitled3000.core.diffdoc import from_hunks
    from untitled3000.core.gitdiff import parse_diff
    from untitled3000.ui.diffview.sources import decode_pair

    fd = parse_diff(patch)[0]
    old_text, new_text, enc = decode_pair(old, new, None, fallback)
    doc = from_hunks(old_text, new_text, fd, encoding=enc)
    facts = facts_of(
        doc, path=name, kind="staged", worktree=root / name, old_text=old_text, new_text=new_text
    )
    return fd, facts


@pytest.mark.parametrize(
    ("label", "old", "new", "fallback"),
    [
        ("cp1250", b"a\n", "zażółć\n".encode("cp1250"), "cp1250"),
        ("latin-1", b"a\n", "café\n".encode("latin-1"), "latin-1"),
        ("bom", b"a\n", b"\xef\xbb\xbfcaf\xc3\xa9\n", "cp1250"),
        ("utf-8", b"a\n", "café\n".encode(), "cp1250"),
    ],
)
def test_the_commit_warning_decodes_like_the_diff_tab(
    tmp_path: Path, label: str, old: bytes, new: bytes, fallback: str
) -> None:
    from untitled3000.services.review.reviewed import unreviewed_staged

    patch = b"diff --git a/f.txt b/f.txt\n--- a/f.txt\n+++ b/f.txt\n@@ -1 +1 @@\n-a\n+" + new
    fd, facts = _tab_facts(tmp_path, "f.txt", old, new, patch, fallback)
    svc = service(tmp_path, tmp_path)

    async def read_index(path: str) -> bytes | None:
        return new

    async def run() -> None:
        await ReviewedProvider(svc).annotate(facts)
        set_hunks(svc, facts, list(facts.hunks), True)  # marked in the diff tab
        got = await unreviewed_staged(svc, [fd], tmp_path, read_index=read_index, fallback=fallback)
        assert got == (0, 1), label

    asyncio.run(run())
    svc.shutdown()


def test_the_commit_warning_skips_a_huge_diff_and_obeys_cancel(tmp_path: Path) -> None:
    import threading as th

    from untitled3000.core.gitdiff import parse_diff
    from untitled3000.services.review.reviewed import unreviewed_staged

    patch = b"diff --git a/f b/f\n--- a/f\n+++ b/f\n@@ -1 +1 @@\n-a\n+" + b"b" * 100 + b"\n"
    fds = parse_diff(patch)
    svc = service(tmp_path, tmp_path)
    assert asyncio.run(unreviewed_staged(svc, fds, tmp_path, max_bytes=50)) is None
    assert asyncio.run(unreviewed_staged(svc, fds, tmp_path)) == (1, 1)
    stop = th.Event()
    stop.set()  # the worker stops at once: nothing counted
    assert asyncio.run(unreviewed_staged(svc, fds, tmp_path, cancel=stop)) == (0, 0)
    svc.shutdown()
