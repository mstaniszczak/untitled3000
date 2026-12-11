"""The agent changes review model (core/agent_changes.py): pure decisions and the file format."""

from __future__ import annotations

import copy
import hashlib
from pathlib import Path
from typing import Any

import pytest

from untitled3000.core import agent_changes as ac
from untitled3000.core import history_policy as hp
from untitled3000.core.paths import normalize_path
from untitled3000.platform import IS_WINDOWS

D1 = hashlib.sha256(b"one").hexdigest()
D2 = hashlib.sha256(b"two").hexdigest()


@pytest.fixture
def root(tmp_path: Path) -> str:
    return str(normalize_path(tmp_path / "proj"))


def cp(root: str, t: int = 1000, origin: ac.Origin = "manual") -> ac.Checkpoint:
    return ac.Checkpoint(ac.new_checkpoint_id(t, "0" * 12), t, root, "label", origin)


def disk(digest: str = D1) -> ac.PreImage:
    return ac.PreImage("disk", True, digest, 3, "history", snapshot_id="0123456789abcdef-p:4")


def f(root: str, name: str) -> str:
    return str(Path(root) / name)


# ------------------------------------------------------------------ change kinds


def test_change_kind() -> None:
    known = disk()
    assert ac.change_kind(known, D1) is None  # changed back
    assert ac.change_kind(known, D2) == "modified"
    assert ac.change_kind(known, ac.UNHASHED) == "modified"
    assert ac.change_kind(known, None) == "deleted"
    new = ac.PreImage.absent("git_blob")
    assert ac.change_kind(new, D1) == "added"
    assert ac.change_kind(new, None) is None  # created and removed again
    unknown = ac.PreImage.unknown()
    assert ac.change_kind(unknown, D1) == "modified"
    assert ac.change_kind(unknown, None) is None  # no evidence it ever existed


def test_revertible() -> None:
    assert disk().revertible
    assert ac.PreImage.absent("source").revertible  # revert = delete
    assert not ac.PreImage.unknown().revertible
    assert not ac.PreImage("disk", True, D1, 3, "", reason=ac.REASON_NOT_KEPT).revertible


def test_rank_order() -> None:
    assert ac.better("disk", "source") and ac.better("source", "buffer")
    assert ac.better("buffer", "git_blob") and ac.better("git_blob", "history")
    assert ac.better("history", "unknown") and not ac.better("history", "git_blob")
    assert ac.better("accepted", "disk") and not ac.better("disk", "accepted")


# ------------------------------------------------------------------ records


def test_first_pre_image_kept_unless_a_better_one_arrives(root: str) -> None:
    data = ac.CheckpointData(cp(root))
    k, p = "k", f(root, "a.txt")
    buf = ac.PreImage("buffer", True, D1, 3, "memory")
    src = ac.PreImage("source", True, D2, 3, "memory")
    assert data.record(k, p, buf)
    assert data.record(k, p, src)  # better kind, not noted yet
    assert not data.record(k, p, buf)  # worse
    assert data.files[k].pre == src


def test_after_a_note_only_content_from_before_the_checkpoint_counts(root: str) -> None:
    data = ac.CheckpointData(cp(root, 1000))
    k, p = "k", f(root, "a.txt")
    assert data.note(k, p)
    src = ac.PreImage("source", True, D1, 3, "memory")
    assert not data.record(k, p, src)  # the file changed already: not its old content
    assert not data.record(k, p, src, as_of_ms=1001)
    assert data.record(k, p, src, as_of_ms=999)  # a buffer in sync since before
    assert data.files[k].noted and data.files[k].pre == src


def test_resolve_keeps_only_known_and_better(root: str) -> None:
    data = ac.CheckpointData(cp(root))
    data.note("k", f(root, "a"))
    assert not data.resolve("k", ac.PreImage.unknown())
    hist = ac.PreImage("history", True, D1, 3, "history", snapshot_id="_noproject:1")
    assert data.resolve("k", hist)
    assert not data.resolve("k", hist)
    blob = ac.PreImage("git_blob", True, D2, 3, "git", git_oid="a" * 40, git_path="a")
    assert data.resolve("k", blob)
    assert not data.resolve("missing", blob)


def test_accept_replaces_everything(root: str) -> None:
    data = ac.CheckpointData(cp(root))
    data.record("k", f(root, "a"), disk())
    data.note("k", f(root, "a"))
    acc = ac.PreImage("accepted", True, D2, 3, "memory")
    assert data.accept("k", f(root, "a"), acc)
    assert data.files["k"].pre == acc and data.files["k"].noted
    assert not data.record("k", f(root, "a"), disk(), as_of_ms=0)  # never replaced


def test_file_limit_sets_overflow(root: str) -> None:
    data = ac.CheckpointData(cp(root))
    assert data.note("a", f(root, "a"), max_files=2)
    assert data.note("b", f(root, "b"), max_files=2)
    assert data.note("a", f(root, "a"), max_files=2)  # known: fine
    assert not data.note("c", f(root, "c"), max_files=2)
    assert not data.record("c", f(root, "c"), disk(), max_files=2)
    assert data.overflow and set(data.files) == {"a", "b"}


# ------------------------------------------------------------------ chain


def test_record_at_takes_the_earliest_record_at_or_after(root: str) -> None:
    a, b, c = (ac.CheckpointData(cp(root, t)) for t in (1, 2, 3))
    b.record("k", f(root, "x"), disk(D1))
    c.record("k", f(root, "x"), disk(D2))
    chain = [a, b, c]
    assert ac.record_at(chain, 0, "k") == (1, b.files["k"])  # unchanged while a was newest
    assert ac.record_at(chain, 2, "k") == (2, c.files["k"])
    assert ac.record_at(chain, 0, "other") is None
    assert ac.candidates(chain, 0) == {"k": f(root, "x")}
    assert ac.candidates(chain, 0, 1) == {}
    assert ac.candidates(chain, 1, 2) == {"k": f(root, "x")}


def test_prune_plan_keeps_the_newest() -> None:
    cps = [ac.Checkpoint(ac.new_checkpoint_id(t, f"{t:012x}"), t, "r") for t in (5, 1, 3, 4, 2)]
    drop = ac.prune_plan(cps, 2)
    assert sorted(ac.id_time(i) for i in drop) == [1, 2, 3]
    assert ac.prune_plan(cps, 0) == ac.prune_plan(cps, 1)


@pytest.mark.parametrize(
    ("value", "want"),
    [(None, 100), (5, 5), (0, 1), (10**9, ac.MAX_KEEP), (True, 100), ("3", 100), (2.7, 2)],
)
def test_keep_from_settings(value: object, want: int) -> None:
    def get(key: str, default: Any) -> Any:
        assert key == ac.KEEP_SETTING
        return default if value is None else value

    assert ac.keep_from(get) == want


def test_tracked_rel(root: str) -> None:
    spec = hp.compile_exclude(hp.DEFAULT_EXCLUDE)
    assert ac.tracked_rel(f(root, "src/a.py"), root, spec) == "src/a.py"
    assert ac.tracked_rel(root, root, spec) is None
    assert ac.tracked_rel(str(Path(root).parent / "other.py"), root, spec) is None
    assert ac.tracked_rel(f(root, ".untitled/local/agent-changes/x.json"), root, spec) is None
    assert ac.tracked_rel(f(root, "sub/.git/config"), root, None) is None
    assert ac.tracked_rel(f(root, "node_modules/x/index.js"), root, spec) is None
    assert ac.tracked_rel(f(root, "node_modules/x/index.js"), root, None) == (
        "node_modules/x/index.js"
    )


def test_git_facts_clean() -> None:
    dirty, complete = ac.git_dirty(
        [("src/a.py", None), ("new.py", "old.py"), ("build/", None), ("sub", None)]
    )
    assert complete and dirty == ("src/a.py", "new.py", "old.py", "build/", "sub")
    g = ac.GitFacts("r", "a" * 40, dirty)
    assert g.clean("src/b.py") and g.clean("README")
    assert not g.clean("src/a.py") and not g.clean("old.py") and not g.clean("new.py")
    assert not g.clean("build/out/x.o") and not g.clean("sub/file")
    assert not g.clean("")
    assert not ac.GitFacts("r", None, (), complete=False).clean("x")
    many = [(f"f{i}", None) for i in range(ac.MAX_GIT_ENTRIES + 1)]
    assert ac.git_dirty(many) == ((), False)


def test_checkpoint_ids() -> None:
    i = ac.new_checkpoint_id(1234)
    assert ac.valid_checkpoint_id(i) and ac.id_time(i) == 1234
    assert ac.new_checkpoint_id(1234) != i
    for bad in ("cp-1-xyz", "../cp-1-000000000000", "cp-1-000000000000.json", 5, None):
        assert not ac.valid_checkpoint_id(bad)
    assert ac.id_time("nope") == 0


def test_session_tag_round_trip_and_older_documents(root: str) -> None:
    """The agent session a checkpoint belongs to is an optional key of its file: written
    only when set, read as "" from an older build's file, dropped when it is not a tag."""
    plain = ac.to_doc(ac.CheckpointData(cp(root)))
    assert "session" not in plain
    tagged = ac.Checkpoint(ac.new_checkpoint_id(5, "0" * 12), 5, root, "l", "prompt", "t1-0a1b2c3d")
    doc = ac.to_doc(ac.CheckpointData(tagged))
    assert doc["session"] == "t1-0a1b2c3d"
    back = ac.from_doc(doc, root)
    assert back is not None and back.checkpoint == tagged
    old = ac.from_doc(plain, root)
    assert old is not None and old.checkpoint.session == ""
    for bad in ("", "a b", "x" * (ac.MAX_SESSION_CHARS + 1), "a/b", 5, None, ["t"]):
        assert not ac.valid_session(bad)
        doc["session"] = bad
        got = ac.from_doc(copy.deepcopy(doc), root)
        assert got is not None and got.checkpoint.session == ""  # the checkpoint is kept
    assert ac.valid_session("terminal-1.a:b_c")


# ------------------------------------------------------------------ file format


def sample(root: str) -> ac.CheckpointData:
    data = ac.CheckpointData(
        cp(root, 1700000000000, "turn_end"),
        ac.GitFacts(root, "b" * 40, ("a.txt", "build/"), True),
        saved_ms=1700000000001,
    )
    data.record(ac.file_key(f(root, "a.txt")), f(root, "a.txt"), disk())
    data.note(ac.file_key(f(root, "b.txt")), f(root, "b.txt"))
    data.record(ac.file_key(f(root, "c.txt")), f(root, "c.txt"), ac.PreImage.absent("source"))
    blob = ac.PreImage("git_blob", True, D2, 3, "git", git_oid="c" * 40, git_path="d/e.txt")
    data.record(ac.file_key(f(root, "d/e.txt")), f(root, "d/e.txt"), blob)
    lost = ac.PreImage("buffer", True, D1, 3, "", reason=ac.REASON_NOT_KEPT)
    data.record(ac.file_key(f(root, "g.txt")), f(root, "g.txt"), lost)
    return data


def test_doc_round_trip(root: str) -> None:
    data = sample(root)
    doc = ac.to_doc(data)
    back = ac.from_doc(doc, root)
    assert back is not None
    assert back.checkpoint == data.checkpoint and back.git == data.git
    assert back.files == data.files and back.saved_ms == data.saved_ms
    assert ac.from_doc(copy.deepcopy(doc), root.upper() if IS_WINDOWS else root) is not None


def _broken(doc: dict[str, Any], change: str) -> Any:
    d = copy.deepcopy(doc)
    exec(change, {"d": d})
    return d


@pytest.mark.parametrize(
    "change",
    [
        "d['format'] = 'x'",
        "d['version'] = 2",
        "d['id'] = '../../evil'",
        "d['time_ms'] = -1",
        "d['time_ms'] = '5'",
        "d['root'] = 'C:/elsewhere' if d['root'][1] == ':' else '/elsewhere'",
        "d['origin'] = 'cron'",
        "d['label'] = 5",
        "d['files'] = 'x'",
        "d['files'][0]['path'] = d['root'] + '/../outside.txt'",
        "d['files'][0]['path'] = '//server/share/x.txt'",
        "d['files'][0]['noted'] = 'yes'",
        "d['files'][0]['pre']['kind'] = 'magic'",
        "d['files'][0]['pre']['digest'] = 'xyz'",
        "d['files'][0]['pre']['snapshot_id'] = '../index.db:1'",
        "d['files'][0]['pre']['where'] = 'cloud'",
        "d['files'][0]['pre']['size'] = -4",
        "del d['files'][0]['pre']['snapshot_id']",
        "d['files'][0]['pre']['digest'] = None",
        "d['files'][3]['pre']['git_path'] = '../../etc/passwd'",
        "d['files'][3]['pre']['git_oid'] = '--upload-pack=x'",
        "d['files'][2]['pre']['where'] = 'memory'",
        "d['git']['dirty'] = [5]",
        "d['git']['head'] = 'HEAD'",
        "d['git']['repo_root'] = '/somewhere/else'",
        "d['git']['complete'] = 1",
        "d['overflow'] = 'no'",
        "d['saved_ms'] = None",
        "d['files'] = [d['files'][0]] * 3",
    ],
)
def test_from_doc_rejects_bad_values(root: str, change: str) -> None:
    doc = ac.to_doc(sample(root))
    assert ac.from_doc(doc, root, max_files=5) is not None
    assert ac.from_doc(_broken(doc, change), root, max_files=2 if "* 3" in change else 5) is None


def nested_sample(root: str, outer: bool = False) -> ac.CheckpointData:
    data = sample(root)
    if not outer:
        data.git = None  # the project folder is no repository
    data.nested = (
        ac.GitFacts(f(root, "parcels"), "d" * 40, ("new.txt",), True),
        ac.GitFacts(f(root, "util"), None, (), False),  # its status failed
    )
    return data


def test_nested_facts_round_trip_and_old_documents(root: str) -> None:
    for outer in (False, True):
        data = nested_sample(root, outer)
        doc = ac.to_doc(data)
        assert doc["version"] == ac.VERSION == 1 and len(doc["nested_git"]) == 2
        back = ac.from_doc(doc, root)
        assert back is not None and back.git == data.git and back.nested == data.nested
        # a build that does not know the list reads the document as before
        old = {k: v for k, v in doc.items() if k != "nested_git"}
        prev = ac.from_doc(old, root)
        assert prev is not None and prev.nested == () and prev.files == data.files
    # no nested repositories: the document is exactly the old one
    assert "nested_git" not in ac.to_doc(sample(root))


@pytest.mark.parametrize(
    "change",
    [
        "d['nested_git'] = 'x'",
        "d['nested_git'] = [None]",
        "d['nested_git'][0]['repo_root'] = d['root']",
        "d['nested_git'][0]['repo_root'] = d['root'] + '/../elsewhere'",
        "d['nested_git'][0]['repo_root'] = '/somewhere/else'",
        "d['nested_git'][0]['repo_root'] = '//server/share/x'",
        "d['nested_git'][1]['repo_root'] = d['nested_git'][0]['repo_root']",
        "d['nested_git'][0]['head'] = '--upload-pack=x'",
        "d['nested_git'][0]['dirty'] = [5]",
        "d['nested_git'][0]['complete'] = 'yes'",
        "d['nested_git'] = d['nested_git'] * 17",
        "d['nested_git'][0]['repo_root'] = d['git']['repo_root']",
    ],
)
def test_from_doc_rejects_bad_nested_facts(root: str, change: str) -> None:
    doc = ac.to_doc(nested_sample(root, outer=True))
    assert ac.from_doc(doc, root) is not None
    assert ac.from_doc(_broken(doc, change), root) is None


def test_git_for_picks_the_innermost_repository(root: str) -> None:
    data = nested_sample(root, outer=True)
    data.nested = (
        *data.nested,
        ac.GitFacts(f(root, "parcels/vendor/lib"), "e" * 40, (), True),
    )
    git = data.git
    assert git is not None
    par, user, lib = data.nested
    assert data.git_for(f(root, "top.txt")) == (git, "top.txt")
    assert data.git_for(f(root, "parcels/src/a.py")) == (par, "src/a.py")
    assert data.git_for(f(root, "parcels/vendor/lib/x.c")) == (lib, "x.c")
    # an incomplete nested repository still wins: the outer one never vouches for its files
    got = data.git_for(f(root, "util/b.txt"))
    assert got == (user, "b.txt") and not user.clean("b.txt")
    assert data.git_for(f(root, "parcels")) == (git, "parcels")
    data.git = None
    assert data.git_for(f(root, "top.txt")) is None
    assert data.git_for(str(Path(root).parent / "x.txt")) is None


@pytest.mark.parametrize("doc", [None, [], "x", 5, {"format": ac.FORMAT}])
def test_from_doc_never_raises(root: str, doc: object) -> None:
    assert ac.from_doc(doc, root) is None


def test_from_doc_caps_text(root: str) -> None:
    doc = ac.to_doc(sample(root))
    doc["label"] = "x" * 10_000
    doc["files"][0]["pre"]["reason"] = "y" * 10_000
    back = ac.from_doc(doc, root)
    assert back is not None and len(back.checkpoint.label) == ac.MAX_LABEL_CHARS
    assert max(len(r.pre.reason) for r in back.files.values() if r.pre) == ac.MAX_REASON_CHARS


def test_git_facts_case_folding() -> None:
    g = ac.GitFacts("r", "a" * 40, ("Src/A.py",))
    assert g.clean("src/a.py")  # a case-sensitive file system: another file
    assert not g.clean("src/a.py", fold=True)
    assert not g.clean("Src/A.py") and not g.clean("SRC/a.PY", fold=True)


def _change(pre: ac.PreImage, current: str | None = D2, **kw: Any) -> ac.Change:
    return ac.Change("p", "modified", pre, "cp", current, **kw)


def test_unknown_is_not_absent() -> None:
    u = ac.PreImage.unknown()
    assert u.exists is None and not u.revertible
    assert ac.change_kind(u, None) is None and ac.change_kind(u, D1) == "modified"


def _reason(plan: ac.RevertPlan | None) -> str:
    assert plan is not None and plan.action == "none"
    return plan.reason


def test_plan_revert() -> None:
    plan = ac.plan_revert
    assert plan(_change(disk()), D2) is None  # read the bytes, then write
    assert plan(_change(disk()), D1) == ac.RevertPlan("none", reason=ac.REASON_STALE)
    assert _reason(plan(_change(disk()), None)) == ac.REASON_STALE  # deleted meanwhile
    unhashed = _change(disk(), ac.UNHASHED)
    assert _reason(plan(unhashed, ac.UNHASHED)) == ac.REASON_STALE
    assert plan(_change(ac.PreImage.absent("source")), D2) == ac.RevertPlan("delete")
    assert plan(_change(ac.PreImage.unknown("why")), D2) == ac.RevertPlan("none", reason="why")
    kept_nowhere = ac.PreImage("disk", True, D1, 1, "", reason=ac.REASON_NOT_KEPT)
    assert _reason(plan(_change(kept_nowhere), D2)) == ac.REASON_NOT_KEPT
    ranged = _change(disk(), None, target=disk(D2), target_checkpoint_id="cp2")
    assert _reason(plan(ranged, None)) == ac.REASON_RANGE
    # a range that ends at the disk (no target) is a range all the same
    to_disk = _change(disk(), D2, ranged=True)
    assert _reason(plan(to_disk, D2)) == ac.REASON_RANGE


WSL_ROOT = r"\\wsl.localhost\Ubuntu\home\me\p"


def test_file_key_keeps_the_case_of_wsl_files() -> None:
    def key(path: str, windows: bool = True) -> str:
        return ac.file_key(path, windows=windows)

    assert key(WSL_ROOT + r"\Foo.txt") != key(WSL_ROOT + r"\foo.txt")
    assert key(r"C:\P\Foo.txt") == key(r"C:\p\foo.txt")
    assert key("/p/Foo.txt", windows=False) != key("/p/foo.txt", windows=False)


@pytest.mark.skipif(not IS_WINDOWS, reason="WSL paths are Windows paths")
def test_two_wsl_files_differing_in_case_stay_two_records() -> None:
    wsl = str(normalize_path(WSL_ROOT))
    data = ac.CheckpointData(cp(wsl), None)
    for name in ("Foo.txt", "foo.txt"):
        data.record(ac.file_key(f(wsl, name)), f(wsl, name), disk())
    assert len(data.files) == 2
    back = ac.from_doc(ac.to_doc(data), wsl)
    assert back is not None and back.files == data.files
