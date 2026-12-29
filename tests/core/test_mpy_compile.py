"""Pure parts of compiling .py to .mpy at sync."""

from __future__ import annotations

from pathlib import Path

from untitled3000.core import mpy_compile
from untitled3000.core.mpy_compile import MpyCompileOptions, graft, mpy_rel, select_sources
from untitled3000.core.mpy_sync import LocalFile, RemoteFile, make_plan
from untitled3000.services.micropython.config import settings_from


def test_wants_and_default_excludes() -> None:
    o = MpyCompileOptions(True)
    assert o.wants("lib/x.py") and o.wants("app.py")
    assert not o.wants("main.py") and not o.wants("boot.py")
    assert o.wants("lib/main.py")  # only the root main.py / boot.py are special
    assert not o.wants("data.json") and not o.wants("x.mpy")
    custom = MpyCompileOptions(True, ("tests/**", "*_cfg.py"))
    assert not custom.wants("tests/a/b.py") and not custom.wants("wifi_cfg.py")
    assert not custom.wants("main.py")  # the board starts these as source, whatever exclude says
    assert not MpyCompileOptions(True, ()).wants("boot.py")
    assert mpy_rel("lib/x.py") == "lib/x.mpy"


def test_sources_skip_modules_that_have_an_mpy() -> None:
    local = {r: LocalFile(r, Path(r), 1) for r in ("a.py", "b.py", "b.mpy", "main.py")}
    assert select_sources(local, MpyCompileOptions(True)) == ["a.py"]


def test_header_check_names_both_versions() -> None:
    ok = b"M\x06\x03rest"
    assert mpy_compile.check_header(ok, 6) is None
    bad = mpy_compile.check_header(ok, 5)
    assert bad is not None and "format 6" in bad and "format 5" in bad
    assert mpy_compile.check_header(b"junk", 6) is not None
    assert mpy_compile.check_header(ok, None) is not None
    h = mpy_compile.parse_header(b"M\x06" + bytes([3 | (10 << 2)]))
    assert h is not None and (h.version, h.sub_version, h.arch_index) == (6, 3, 10)


def test_cache_name_depends_on_source_tool_and_level() -> None:
    a = mpy_compile.cache_name(b"x = 1\n", "v1.29", None)
    assert a == mpy_compile.cache_name(b"x = 1\n", "v1.29", None)
    assert len({a, mpy_compile.cache_name(b"x = 2\n", "v1.29", None)}) == 2
    assert mpy_compile.cache_name(b"x = 1\n", "v1.28", None) != a
    assert mpy_compile.cache_name(b"x = 1\n", "v1.29", 3) != a


def test_parse_error() -> None:
    err = (
        "Traceback (most recent call last):\n"
        '  File "lib/x.py", line 7\nSyntaxError: invalid syntax\n'
    )
    assert mpy_compile.parse_error(err) == (7, "SyntaxError: invalid syntax")
    assert mpy_compile.parse_error("") == (None, "mpy-cross failed")


def test_graft_and_plan_remove_the_stale_source(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_bytes(b"A = 1\n")
    (tmp_path / "main.py").write_bytes(b"import a\n")
    out = tmp_path / "cache.mpy"
    out.write_bytes(b"M\x06\x03zz")
    local = {
        "a.py": LocalFile("a.py", tmp_path / "a.py", 6),
        "main.py": LocalFile("main.py", tmp_path / "main.py", 9),
    }
    new, superseded = graft(local, {"a.py": out})
    assert sorted(new) == ["a.mpy", "main.py"] and superseded == {"a.py": "a.mpy"}
    assert new["a.mpy"].source == "a.py" and new["a.mpy"].size == 5
    remote = {"a.py": RemoteFile("a.py", 6), "main.py": RemoteFile("main.py", 9)}
    plan = make_plan(new, remote, local_root=tmp_path, remote_hashes={}, superseded=superseded)
    by = {i.rel: i for i in plan.items}
    assert by["a.mpy"].action == "upload" and by["a.mpy"].source == "a.py"
    assert by["a.py"].action == "delete" and "a.mpy" in by["a.py"].reason
    assert by["main.py"].action in ("upload", "unchanged")
    guarded = make_plan(
        new,
        remote,
        local_root=tmp_path,
        remote_hashes={},
        superseded=superseded,
        is_excluded=lambda r: r == "a.py",
    )
    assert "a.py" not in {i.rel for i in guarded.items}  # protected board files stay


def test_the_stale_source_is_deleted_only_with_its_mpy(tmp_path: Path) -> None:
    out = tmp_path / "c.mpy"
    out.write_bytes(b"M\x06\x03zz")
    local = {"a.mpy": LocalFile("a.mpy", out, 5, source="a.py")}
    remote = {"a.py": RemoteFile("a.py", 6)}
    plan = make_plan(
        local, remote, local_root=tmp_path, remote_hashes={}, superseded={"a.py": "a.mpy"}
    )
    [stale] = plan.deletes
    assert stale.replaced_by == "a.mpy"
    # the .mpy is already on the board (unchanged): the delete stays valid
    same = make_plan(
        local,
        {**remote, "a.mpy": RemoteFile("a.mpy", 5)},
        local_root=tmp_path,
        remote_hashes={"a.mpy": __import__("hashlib").sha256(out.read_bytes()).digest()},
        superseded={"a.py": "a.mpy"},
    )
    assert [i.rel for i in same.deletes] == ["a.py"] and [i.rel for i in same.unchanged] == [
        "a.mpy"
    ]
    # the target cannot be uploaded (a directory of that name): the source is kept
    blocked_dir = make_plan(
        local,
        remote,
        local_root=tmp_path,
        remote_hashes={},
        remote_dirs={"a.mpy"},
        superseded={"a.py": "a.mpy"},
    )
    assert not blocked_dir.deletes


def test_a_source_that_did_not_compile_keeps_the_boards_mpy(tmp_path: Path) -> None:
    (tmp_path / "x.py").write_bytes(b"x =\n")
    local = {"x.py": LocalFile("x.py", tmp_path / "x.py", 4)}
    remote = {"x.mpy": RemoteFile("x.mpy", 99), "gone.mpy": RemoteFile("gone.mpy", 9)}
    plan = make_plan(
        local,
        remote,
        local_root=tmp_path,
        remote_hashes={},
        delete_remote=True,
        blocked={"x.py": "compile error"},
    )
    assert [i.rel for i in plan.deletes] == ["gone.mpy"]  # x.mpy is not "missing locally"
    assert "x.mpy" in {i.rel for i in plan.kept}


def test_blocked_files_are_conflicts_never_uploads(tmp_path: Path) -> None:
    (tmp_path / "bad.py").write_bytes(b"x =\n")
    local = {"bad.py": LocalFile("bad.py", tmp_path / "bad.py", 4)}
    plan = make_plan(local, {}, local_root=tmp_path, blocked={"bad.py": "compile error, line 1"})
    assert not plan.uploads and plan.conflicts[0].reason == "compile error, line 1"


def test_settings_are_read_in_one_place() -> None:
    s = settings_from(lambda k, d: d)
    o = s.compile_options
    assert not o.enabled and o.exclude == ("main.py", "boot.py") and o.opt_level is None
    s = settings_from(
        lambda k, d: d,
        {"mpy_compile": True, "mpy_exclude": ["lib/**"], "mpy_opt_level": 3},
    )
    assert s.compile_options == MpyCompileOptions(True, ("lib/**",), 3)
    bad = settings_from(lambda k, d: d, {"mpy_opt_level": 9})
    assert bad.compile_options.opt_level is None
