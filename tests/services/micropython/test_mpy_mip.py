"""services/micropython/mip: install / remove / restore into lib/, hashes, caps, path safety,
project.json records, the index cache. A fake site; nothing touches the network."""

from __future__ import annotations

import asyncio
import json
import os
import urllib.request
from collections.abc import Coroutine
from pathlib import Path
from typing import Any

import pytest
from tests.fake_mip_site import IDX, FakeSite

from untitled3000.core import mpy_packages as mp
from untitled3000.services.micropython import mip
from untitled3000.services.micropython.mip import Mip, MipError

AIOBLE = {
    "aioble/__init__.mpy": b"\x06init",
    "aioble/core.mpy": b"\x06core",
    "aioble/device.mpy": b"\x06device",
}


def run[T](coro: Coroutine[Any, Any, T]) -> T:
    return asyncio.run(coro)


@pytest.fixture
def site() -> FakeSite:
    s = FakeSite()
    s.add_package("aioble", AIOBLE, version="0.6.3")
    s.add_package(
        "aioble",
        {k.replace(".mpy", ".py"): b"py" + v for k, v in AIOBLE.items()},
        flavour="py",
        version="0.6.3",
    )
    return s


@pytest.fixture
def root(tmp_path: Path) -> Path:
    r = tmp_path / "project"
    r.mkdir()
    return r


def make(site: FakeSite, **kw: Any) -> Mip:
    return Mip(http=site, cache=mip.IndexCache(), **kw)


def project_json(root: Path) -> dict[str, Any]:
    from untitled3000.core import jsonc

    return jsonc.loads((root / ".untitled" / "project.json").read_text(encoding="utf-8"))


def lib_files(root: Path) -> set[str]:
    lib = root / "lib"
    return (
        {p.relative_to(lib).as_posix() for p in lib.rglob("*") if p.is_file()}
        if lib.exists()
        else set()
    )


def link_dir(target: Path, link: Path) -> None:
    """``link`` pointing at ``target`` (as ``os.symlink``): a symlink, or a junction on
    Windows without the privilege; skips the test when neither works."""
    try:
        os.symlink(target, link, target_is_directory=True)
        return
    except OSError, NotImplementedError:
        pass
    if os.name == "nt":
        import subprocess

        r = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)], capture_output=True, check=False
        )
        if r.returncode == 0:
            return
    pytest.skip("neither symlinks nor junctions are available")


# -- install --------------------------------------------------------------------------------
def test_install_writes_lib_and_records(site: FakeSite, root: Path) -> None:
    res = run(make(site).install("aioble", root=root, mpy=6))
    assert lib_files(root) == set(AIOBLE)
    assert (root / "lib" / "aioble" / "core.mpy").read_bytes() == b"\x06core"
    assert sorted(res.written) == sorted(AIOBLE)
    (pkg,) = project_json(root)["micropython"]["packages"]
    assert (pkg["name"], pkg["version"], pkg["source"], pkg["mpy"]) == (
        "aioble",
        "0.6.3",
        f"index:{IDX}",
        "6",
    )
    assert set(pkg["files"]) == set(AIOBLE)
    assert all(len(h) == 64 for h in pkg["files"].values())


def test_install_unknown_board_gets_py_files(site: FakeSite, root: Path) -> None:
    run(make(site).install("aioble", root=root, mpy=None))
    assert lib_files(root) == {"aioble/__init__.py", "aioble/core.py", "aioble/device.py"}


def test_install_under_sync_root(site: FakeSite, root: Path) -> None:
    run(make(site).install("aioble", root=root, sync_root=root / "firmware", mpy=6))
    assert (root / "firmware" / "lib" / "aioble" / "core.mpy").is_file()
    assert (root / ".untitled" / "project.json").is_file()


def test_packages_are_recorded_per_target(site: FakeSite, root: Path) -> None:
    f = root / ".untitled" / "project.json"
    f.parent.mkdir()
    f.write_text(
        '{"micropython": {"targets": [{"name": "esp", "sync_root": "esp"},'
        ' {"name": "pico", "sync_root": "pico"}]}}',
        encoding="utf-8",
    )
    run(make(site).install("aioble", root=root, sync_root=root / "esp", mpy=6, target="esp"))
    section = project_json(root)["micropython"]
    esp, pico = section["targets"]
    assert [p["name"] for p in esp["packages"]] == ["aioble"]
    assert "packages" not in pico and "packages" not in section
    assert esp["sync_root"] == "esp"  # the rest of the entry stays
    assert (root / "esp" / "lib" / "aioble" / "core.mpy").is_file()
    listed, _ = run(make(site).list_packages(root=root, target="esp"))
    assert [r.name for r in listed] == ["aioble"]
    assert run(make(site).list_packages(root=root, target="pico"))[0] == []
    res = run(make(site).remove(["aioble"], root=root, sync_root=root / "esp", target="esp"))
    assert res.removed and project_json(root)["micropython"]["targets"][0]["packages"] == []


def test_target_without_own_packages_starts_from_the_flat_list(site: FakeSite, root: Path) -> None:
    f = root / ".untitled" / "project.json"
    f.parent.mkdir()
    f.write_text(
        '{"micropython": {"packages": [{"name": "old", "version": "1", "source": "index:'
        + IDX
        + '", "files": {}}], "targets": [{"name": "a"}]}}',
        encoding="utf-8",
    )
    assert [r.name for r in run(make(site).list_packages(root=root, target="a"))[0]] == ["old"]
    run(make(site).install("aioble", root=root, mpy=6, target="a"))
    section = project_json(root)["micropython"]
    assert [p["name"] for p in section["packages"]] == ["old"]  # the flat list is untouched
    assert [p["name"] for p in section["targets"][0]["packages"]] == ["old", "aioble"]


def test_project_json_comments_and_keys_are_kept(site: FakeSite, root: Path) -> None:
    f = root / ".untitled" / "project.json"
    f.parent.mkdir()
    f.write_text(
        '{\n  // my project\n  "name": "demo",\n  "micropython": {"port": "COM7"}, // keep\n'
        '  "custom": {"a": 1}\n}\n',
        encoding="utf-8",
    )
    run(make(site).install("aioble", root=root, mpy=6))
    text = f.read_text(encoding="utf-8")
    assert "// my project" in text and "// keep" in text
    data = project_json(root)
    assert data["name"] == "demo" and data["custom"] == {"a": 1}
    assert data["micropython"]["port"] == "COM7"
    assert data["micropython"]["packages"][0]["name"] == "aioble"


def test_dependencies_are_installed_and_recorded(site: FakeSite, root: Path) -> None:
    site.add_package("base", {"base.mpy": b"base"})
    site.add_package("top", {"top.mpy": b"top"}, deps=(("base", "latest"),))
    res = run(make(site).install("top", root=root, mpy=6))
    assert lib_files(root) == {"top.mpy", "base.mpy"}
    assert [r.name for r in res.records] == ["base", "top"]
    assert [p["name"] for p in project_json(root)["micropython"]["packages"]] == ["base", "top"]


def test_dependency_cycle_installs_once(site: FakeSite, root: Path) -> None:
    site.add_package("a", {"a.mpy": b"a"}, deps=(("b", "latest"),))
    site.add_package("b", {"b.mpy": b"b"}, deps=(("a", "latest"),))
    run(make(site).install("a", root=root, mpy=6))
    assert lib_files(root) == {"a.mpy", "b.mpy"}


def test_hash_mismatch_writes_nothing(site: FakeSite, root: Path) -> None:
    h = mp.index_file_url(
        IDX, __import__("hashlib").sha256(AIOBLE["aioble/core.mpy"]).hexdigest()[:8]
    )
    site.put(h, b"tampered")
    with pytest.raises(MipError, match="hash"):
        run(make(site).install("aioble", root=root, mpy=6))
    assert not (root / "lib").exists()
    assert not (root / ".untitled" / "project.json").exists()


def test_oversize_file_is_refused(site: FakeSite, root: Path) -> None:
    site.add_package("big", {"big.py": b"x" * (mip.MAX_FILE_BYTES + 1)})
    with pytest.raises(MipError, match="larger"):
        run(make(site).install("big", root=root, mpy=6))
    assert not (root / "lib").exists()


def test_package_total_cap(site: FakeSite, root: Path) -> None:
    n = mip.MAX_PACKAGE_BYTES // mip.MAX_FILE_BYTES + 1
    site.add_package("many", {f"f{i}.py": bytes([i]) * (mip.MAX_FILE_BYTES - 10) for i in range(n)})
    with pytest.raises(MipError, match="larger"):
        run(make(site).install("many", root=root, mpy=6))


def test_http_spec_and_http_in_package_are_refused(site: FakeSite, root: Path) -> None:
    with pytest.raises(MipError, match="https"):
        run(make(site).install("http://example.org/pkg/package.json", root=root))
    site.put_json(
        "https://example.org/p/package.json",
        {"v": 1, "urls": [["a.py", "http://example.org/a.py"]]},
    )
    with pytest.raises(MipError, match="http"):
        run(make(site).install("https://example.org/p", root=root))
    assert not (root / "lib").exists()


def test_redirect_to_http_is_refused() -> None:
    handler = mip._HttpsOnlyRedirects()
    req = urllib.request.Request("https://example.org/a")
    with pytest.raises(MipError, match="not https"):
        handler.redirect_request(req, None, 302, "Found", {}, "http://example.org/b")
    ok = handler.redirect_request(req, None, 302, "Found", {}, "https://example.org/b")
    assert ok is not None and ok.full_url == "https://example.org/b"


def test_real_http_layer_refuses_plain_http() -> None:
    import threading

    with pytest.raises(MipError, match="https"):
        mip.UrllibHttp().get("http://example.org/x", max_bytes=10, cancel=threading.Event())


def test_malicious_package_json_cannot_leave_lib(
    site: FakeSite, root: Path, tmp_path: Path
) -> None:
    for evil in (
        "../../outside.py",
        "/abs/outside.py",
        "C:/outside.py",
        "a/../../outside.py",
        "..\\o.py",
    ):
        site.put_json(
            f"{IDX}/package/6/evil/latest.json",
            {"v": 1, "urls": [[evil, "https://example.org/a.py"]]},
        )
        site.put("https://example.org/a.py", b"x = 1\n")
        with pytest.raises(MipError):
            run(make(site).install("evil", root=root, mpy=6))
    assert not (tmp_path / "outside.py").exists()
    assert not (root / "lib").exists()


def test_symlink_in_lib_cannot_lead_out(site: FakeSite, root: Path, tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "lib").mkdir()
    link_dir(outside, root / "lib" / "aioble")
    with pytest.raises(MipError, match="outside lib"):
        run(make(site).install("aioble", root=root, mpy=6))
    assert list(outside.iterdir()) == []


def test_untracked_file_in_the_way_is_not_overwritten(site: FakeSite, root: Path) -> None:
    p = root / "lib" / "aioble" / "core.mpy"
    p.parent.mkdir(parents=True)
    p.write_bytes(b"my own")
    with pytest.raises(MipError, match=r"lib/aioble/core\.mpy"):
        run(make(site).install("aioble", root=root, mpy=6))
    assert p.read_bytes() == b"my own"
    assert not (root / "lib" / "aioble" / "device.mpy").exists()  # nothing was written


def test_identical_existing_file_is_fine(site: FakeSite, root: Path) -> None:
    p = root / "lib" / "aioble" / "core.mpy"
    p.parent.mkdir(parents=True)
    p.write_bytes(AIOBLE["aioble/core.mpy"])
    res = run(make(site).install("aioble", root=root, mpy=6))
    assert res.unchanged == ["aioble/core.mpy"]


def test_reinstall_new_version_replaces_and_drops_old_files(site: FakeSite, root: Path) -> None:
    run(make(site).install("aioble", root=root, mpy=6))
    new = {"aioble/__init__.mpy": b"\x06init2", "aioble/extra.mpy": b"e"}
    site.add_package("aioble", new, version="0.7.0")
    res = run(make(site).install("aioble@0.7.0", root=root, mpy=6))
    assert lib_files(root) == set(new)
    assert sorted(res.removed) == ["aioble/core.mpy", "aioble/device.mpy"]
    (pkg,) = project_json(root)["micropython"]["packages"]
    assert pkg["version"] == "0.7.0"


def test_reinstall_keeps_changed_old_file(site: FakeSite, root: Path) -> None:
    run(make(site).install("aioble", root=root, mpy=6))
    (root / "lib" / "aioble" / "device.mpy").write_bytes(b"edited")
    site.add_package("aioble", {"aioble/__init__.mpy": b"n"}, version="0.7.0")
    res = run(make(site).install("aioble@0.7.0", root=root, mpy=6))
    assert res.kept == ["aioble/device.mpy"]
    assert (root / "lib" / "aioble" / "device.mpy").read_bytes() == b"edited"


def test_broken_project_json_fails_before_downloading(site: FakeSite, root: Path) -> None:
    f = root / ".untitled" / "project.json"
    f.parent.mkdir()
    f.write_text("{ not json", encoding="utf-8")
    with pytest.raises(MipError, match=r"project\.json"):
        run(make(site).install("aioble", root=root, mpy=6))
    assert site.requests == []
    assert f.read_text(encoding="utf-8") == "{ not json"


def test_unknown_package(site: FakeSite, root: Path) -> None:
    with pytest.raises(MipError, match="not found"):
        run(make(site).install("nothing", root=root, mpy=6))


# -- git / url sources, restore -------------------------------------------------------------
GH_JSON = "https://raw.githubusercontent.com/org/repo/v2/pkg/package.json"
GH_FILE = "https://raw.githubusercontent.com/org/repo/v2/pkg/code/main.py"


@pytest.fixture
def gh(site: FakeSite) -> FakeSite:
    site.put_json(GH_JSON, {"v": 1, "urls": [["demo/main.py", "code/main.py"]]})
    site.put(GH_FILE, b"print('hi')\n")
    return site


def test_github_install_records_hashes_and_restore_enforces_them(gh: FakeSite, root: Path) -> None:
    m = make(gh)
    run(m.install("github:org/repo/pkg@v2", root=root))
    (pkg,) = project_json(root)["micropython"]["packages"]
    assert pkg["source"] == "github:org/repo/pkg/package.json@v2"
    import hashlib

    assert pkg["files"] == {"demo/main.py": hashlib.sha256(b"print('hi')\n").hexdigest()}
    target = root / "lib" / "demo" / "main.py"
    target.unlink()
    gh.put(GH_FILE, b"print('evil')\n")  # the branch moved under us
    with pytest.raises(MipError, match="differs from the recorded"):
        run(make(gh).restore(root=root))
    assert not target.exists()
    gh.put(GH_FILE, b"print('hi')\n")
    res = run(make(gh).restore(root=root))
    assert target.read_bytes() == b"print('hi')\n" and res.written == ["demo/main.py"]


def test_restore_leaves_complete_packages_alone(site: FakeSite, root: Path) -> None:
    run(make(site).install("aioble", root=root, mpy=6))
    site.requests.clear()
    res = run(make(site).restore(root=root))
    assert site.requests == [] and res.written == []
    (root / "lib" / "aioble" / "core.mpy").unlink()
    res = run(make(site).restore(root=root))
    assert res.written == ["aioble/core.mpy"]
    assert (root / "lib" / "aioble" / "core.mpy").read_bytes() == b"\x06core"


def test_restore_uses_the_recorded_flavour(site: FakeSite, root: Path) -> None:
    run(make(site).install("aioble", root=root, mpy=6))
    for p in (root / "lib").rglob("*.mpy"):
        p.unlink()
    run(make(site).restore(root=root))
    assert lib_files(root) == set(AIOBLE)  # .mpy again, not .py


def test_restore_refuses_modified_file(site: FakeSite, root: Path) -> None:
    run(make(site).install("aioble", root=root, mpy=6))
    (root / "lib" / "aioble" / "core.mpy").write_bytes(b"edited")
    (root / "lib" / "aioble" / "device.mpy").unlink()
    with pytest.raises(MipError, match=r"core\.mpy"):
        run(make(site).restore(root=root))
    assert not (root / "lib" / "aioble" / "device.mpy").exists()


def test_restore_refuses_a_list_with_unsafe_paths(
    site: FakeSite, root: Path, tmp_path: Path
) -> None:
    f = root / ".untitled" / "project.json"
    f.parent.mkdir()
    f.write_text(
        json.dumps(
            {
                "micropython": {
                    "packages": [
                        {
                            "name": "evil",
                            "version": "",
                            "source": "github:o/r/p",
                            "files": {"../../outside.py": "a" * 64},
                        }
                    ]
                }
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(MipError, match=r"micropython\.packages"):
        run(make(site).restore(root=root))
    assert site.requests == []


# -- remove ---------------------------------------------------------------------------------
def test_remove_deletes_unchanged_and_prunes_folders(site: FakeSite, root: Path) -> None:
    run(make(site).install("aioble", root=root, mpy=6))
    res = run(make(site).remove(["aioble"], root=root))
    assert sorted(res.removed) == sorted(AIOBLE) and res.kept == []
    assert (root / "lib").is_dir() and lib_files(root) == set()
    assert not (root / "lib" / "aioble").exists()
    assert project_json(root)["micropython"]["packages"] == []


def test_remove_keeps_changed_file_and_reports(site: FakeSite, root: Path) -> None:
    run(make(site).install("aioble", root=root, mpy=6))
    (root / "lib" / "aioble" / "core.mpy").write_bytes(b"mine")
    (root / "lib" / "aioble" / "device.mpy").unlink()
    res = run(make(site).remove(["aioble", "ghost"], root=root))
    assert res.kept == ["aioble/core.mpy"]
    assert res.missing == ["aioble/device.mpy"]
    assert res.unknown == ["ghost"]
    assert (root / "lib" / "aioble" / "core.mpy").read_bytes() == b"mine"
    assert project_json(root)["micropython"]["packages"] == []


def test_remove_keeps_file_shared_with_another_package(site: FakeSite, root: Path) -> None:
    site.add_package("one", {"shared.mpy": b"s", "one.mpy": b"1"})
    site.add_package("two", {"shared.mpy": b"s"})
    run(make(site).install("one", root=root, mpy=6))
    run(make(site).install("two", root=root, mpy=6))
    res = run(make(site).remove(["one"], root=root))
    assert res.removed == ["one.mpy"] and res.kept == ["shared.mpy"]
    assert (root / "lib" / "shared.mpy").is_file()


def test_list_packages(site: FakeSite, root: Path) -> None:
    assert run(make(site).list_packages(root=root)) == ([], [])
    run(make(site).install("aioble", root=root, mpy=6))
    recs, problems = run(make(site).list_packages(root=root))
    assert [r.name for r in recs] == ["aioble"] and problems == []


# -- the index ------------------------------------------------------------------------------
def test_index_is_fetched_once_and_cached(site: FakeSite) -> None:
    site.add_index(["aioble", "unittest"])
    m = make(site)

    async def go() -> None:
        assert (await m.find_in_index("aioble")).name == "aioble"  # type: ignore[union-attr]
        assert await m.find_in_index("nothing") is None
        assert [e.name for e in await m.search("test")] == ["unittest"]

    run(go())
    assert site.requests == [f"{IDX}/index.json"]


def test_index_failure_is_not_cached(site: FakeSite) -> None:
    m = make(site)
    with pytest.raises(MipError):
        run(m.find_in_index("aioble"))
    site.add_index(["aioble"])
    assert run(m.find_in_index("aioble")) is not None


def test_module_level_find_in_index(site: FakeSite) -> None:
    site.add_index(["aioble"])
    mip._SHARED_CACHE.by_url.clear()
    assert run(mip.find_in_index("aioble", http=site)) is not None
    assert run(mip.find_in_index("zzz", http=site)) is None
    assert site.requests.count(f"{IDX}/index.json") == 1
    mip._SHARED_CACHE.by_url.clear()


def test_bad_index_setting_only_matters_for_install_and_search(site: FakeSite, root: Path) -> None:
    run(make(site).install("aioble", root=root, mpy=6))
    bad = make(site, index="http://example.org/v2")
    with pytest.raises(MipError, match="mip_index"):
        run(bad.install("aioble", root=root, mpy=6))
    with pytest.raises(MipError, match="mip_index"):
        run(bad.search("x"))
    (root / "lib" / "aioble" / "core.mpy").unlink()
    res = run(bad.restore(root=root))  # index packages restore from their recorded index
    assert res.written == ["aioble/core.mpy"]
    assert run(bad.check_installed(root=root))
    assert run(bad.list_packages(root=root))[0]
    assert run(bad.remove(["aioble"], root=root)).removed


def test_check_installed_reports_changed_and_missing(site: FakeSite, root: Path) -> None:
    run(make(site).install("aioble", root=root, mpy=6))
    (root / "lib" / "aioble" / "core.mpy").write_bytes(b"edited")
    (root / "lib" / "aioble" / "device.mpy").unlink()
    (st,) = run(make(site).check_installed(root=root))
    assert st.record.name == "aioble"
    assert st.modified == ["aioble/core.mpy"] and st.missing == ["aioble/device.mpy"]


# -- the sync root must stay inside the project ---------------------------------------------
@pytest.mark.parametrize("where", ["abs", "dotdot"])
def test_sync_root_outside_the_project_is_refused(
    site: FakeSite, root: Path, tmp_path: Path, where: str
) -> None:
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    sync = outside if where == "abs" else root / ".." / "elsewhere"
    victim = outside / "lib" / "aioble" / "core.mpy"
    victim.parent.mkdir(parents=True)
    victim.write_bytes(AIOBLE["aioble/core.mpy"])
    m = make(site)
    with pytest.raises(MipError, match="not inside the project"):
        run(m.install("aioble", root=root, sync_root=sync, mpy=6))
    with pytest.raises(MipError, match="not inside the project"):
        run(m.restore(root=root, sync_root=sync))
    with pytest.raises(MipError, match="not inside the project"):
        run(m.remove(["aioble"], root=root, sync_root=sync))
    with pytest.raises(MipError, match="not inside the project"):
        run(m.check_installed(root=root, sync_root=sync))
    assert site.requests == [] and victim.is_file()


def test_lib_that_is_a_link_out_of_the_project_is_refused(
    site: FakeSite, root: Path, tmp_path: Path
) -> None:
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    link_dir(outside, root / "lib")
    with pytest.raises(MipError, match="not inside the project"):
        run(make(site).install("aioble", root=root, mpy=6))
    assert list(outside.iterdir()) == []


# -- records this version cannot read are kept ----------------------------------------------
def test_unreadable_entries_and_unknown_keys_survive_install_and_remove(
    site: FakeSite, root: Path
) -> None:
    f = root / ".untitled" / "project.json"
    f.parent.mkdir()
    weird = {"name": "_odd name", "version": 3, "source": None, "files": 5}
    future = {
        "name": "aioble",
        "version": "0.1",
        "source": f"index:{IDX}",
        "files": {},
        "future_key": {"x": 1},
    }
    f.write_text(
        json.dumps({"micropython": {"packages": [weird, future, "text"]}}), encoding="utf-8"
    )
    run(make(site).install("aioble", root=root, mpy=6))
    items = project_json(root)["micropython"]["packages"]
    assert items[0] == weird and items[2] == "text"
    assert items[1]["future_key"] == {"x": 1} and items[1]["version"] == "0.6.3"
    run(make(site).remove(["aioble"], root=root))
    assert project_json(root)["micropython"]["packages"] == [weird, "text"]


def test_a_source_with_an_odd_name_is_recorded_under_a_valid_one(
    site: FakeSite, root: Path
) -> None:
    site.put_json(
        "https://example.org/my%20pkg/_pkg/package.json", {"v": 1, "urls": [["a.py", "a.py"]]}
    )
    site.put("https://example.org/my%20pkg/_pkg/a.py", b"A = 1\n")
    run(make(site).install("https://example.org/my%20pkg/_pkg", root=root))
    (rec,) = mp.parse_records(project_json(root)["micropython"]["packages"])[0]
    assert rec.name == "pkg"
    run(make(site).install("https://example.org/my%20pkg/_pkg", root=root))  # again: still read
    assert [r.name for r in run(make(site).list_packages(root=root))[0]] == ["pkg"]


# -- restore enforces the pins --------------------------------------------------------------
def test_restore_refuses_files_that_were_not_recorded(gh: FakeSite, root: Path) -> None:
    run(make(gh).install("github:org/repo/pkg@v2", root=root))
    (root / "lib" / "demo" / "main.py").unlink()
    gh.put_json(
        GH_JSON, {"v": 1, "urls": [["demo/main.py", "code/main.py"], ["demo/evil.py", "code/e.py"]]}
    )
    gh.put("https://raw.githubusercontent.com/org/repo/v2/pkg/code/e.py", b"x\n")
    with pytest.raises(MipError, match="not recorded"):
        run(make(gh).restore(root=root))
    assert lib_files(root) == set()


def test_restore_resolves_dependencies_at_the_recorded_version(site: FakeSite, root: Path) -> None:
    site.add_package("base", {"base.mpy": b"v1"}, version="1.0.0")
    site.add_package("top", {"top.mpy": b"top"}, deps=(("base", "latest"),))
    run(make(site).install("top", root=root, mpy=6))
    (root / "lib" / "base.mpy").unlink()
    site.add_package("base", {"base.mpy": b"v2"}, version="2.0.0")  # latest moved on
    res = run(make(site).restore(root=root))
    assert (root / "lib" / "base.mpy").read_bytes() == b"v1"
    assert res.written == ["base.mpy"]


def test_restore_refuses_an_unrecorded_dependency(site: FakeSite, root: Path) -> None:
    site.add_package("top", {"top.mpy": b"top"})
    run(make(site).install("top", root=root, mpy=6))
    (root / "lib" / "top.mpy").unlink()
    site.add_package("extra", {"extra.mpy": b"e"})
    site.add_package("top", {"top.mpy": b"top"}, deps=(("extra", "latest"),))
    with pytest.raises(MipError, match="not in the recorded"):
        run(make(site).restore(root=root))
    assert lib_files(root) == set()


# -- links inside lib/ ----------------------------------------------------------------------
def test_remove_does_not_follow_a_link_out_of_lib(
    site: FakeSite, root: Path, tmp_path: Path
) -> None:
    run(make(site).install("aioble", root=root, mpy=6))
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / "core.mpy").write_bytes(AIOBLE["aioble/core.mpy"])
    import shutil

    shutil.rmtree(root / "lib" / "aioble")
    link_dir(outside, root / "lib" / "aioble")
    res = run(make(site).remove(["aioble"], root=root))
    assert (outside / "core.mpy").is_file()
    assert res.removed == []


# -- cancel and the per-project lock --------------------------------------------------------
def test_cancel_before_writing(site: FakeSite, root: Path) -> None:
    import threading

    m = make(site)
    cancel = threading.Event()
    real_get = site.get

    def get(url: str, *, max_bytes: int, cancel: threading.Event) -> bytes:
        data = real_get(url, max_bytes=max_bytes, cancel=cancel)
        cancel.set()  # cancelled during the last download
        return data

    m.http = type("H", (), {"get": staticmethod(get)})()  # type: ignore[assignment]
    with pytest.raises(MipError, match="cancelled"):
        m._install_blocking(mp.parse_spec("aioble"), root, root, 6, False, None, None, cancel)
    assert not (root / "lib").exists()


def test_two_instances_share_the_project_lock(site: FakeSite, root: Path) -> None:
    import threading

    inside: list[int] = []
    peak = [0]
    gate = threading.Lock()

    def slow(url: str, *, max_bytes: int, cancel: threading.Event) -> bytes:
        return site.get(url, max_bytes=max_bytes, cancel=cancel)

    a, b = make(site), make(site)
    orig = mip._write_records

    def watched(r: Path, updates: Any, target: str | None = None) -> None:
        with gate:
            inside.append(1)
            peak[0] = max(peak[0], len(inside))
        import time

        time.sleep(0.15)
        orig(r, updates, target)
        with gate:
            inside.pop()

    mip._write_records = watched  # type: ignore[assignment]
    try:

        async def both() -> None:
            await asyncio.gather(
                a.install("aioble", root=root, mpy=6), b.install("aioble@0.6.3", root=root, mpy=6)
            )

        run(both())
    finally:
        mip._write_records = orig  # type: ignore[assignment]
    assert peak[0] == 1
    del slow


# -- the real HTTP reader -------------------------------------------------------------------
class FakeResponse:
    def __init__(self, body: bytes, headers: dict[str, str] | None = None) -> None:
        import io

        self.headers = headers or {}
        self._io = io.BytesIO(body)

    def read(self, n: int) -> bytes:
        return self._io.read(n)


def read(
    resp: FakeResponse, max_bytes: int, *, deadline: float | None = None, cancel: Any = None
) -> bytes:
    import threading
    import time

    return mip.read_body(
        "https://example.org/x",
        resp,
        max_bytes,
        cancel or threading.Event(),
        deadline if deadline is not None else time.monotonic() + 30,
    )


def test_reader_returns_the_body_up_to_the_cap() -> None:
    assert read(FakeResponse(b"x" * 1000), 1000) == b"x" * 1000
    assert read(FakeResponse(b""), 10) == b""


def test_reader_refuses_a_content_length_over_the_cap_without_reading() -> None:
    resp = FakeResponse(b"x" * 10, {"Content-Length": "999999"})
    with pytest.raises(MipError, match="larger"):
        read(resp, 100)
    assert resp._io.tell() == 0


def test_reader_stops_a_stream_that_exceeds_the_cap() -> None:
    with pytest.raises(MipError, match="larger"):
        read(FakeResponse(b"x" * 200_000), 100_000)  # no Content-Length (chunked)


def test_reader_honours_deadline_and_cancel() -> None:
    import threading
    import time

    with pytest.raises(MipError, match="too slow"):
        read(FakeResponse(b"x" * 10), 100, deadline=time.monotonic() - 1)
    ev = threading.Event()
    ev.set()
    with pytest.raises(MipError, match="cancelled"):
        read(FakeResponse(b"x" * 10), 100, cancel=ev)


def test_http_errors_become_mip_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    import http.client
    import threading

    class Opener:
        def __init__(self, exc: BaseException) -> None:
            self.exc = exc

        def open(self, *a: Any, **k: Any) -> Any:
            raise self.exc

    for exc in (
        http.client.IncompleteRead(b"x"),
        http.client.BadStatusLine("junk"),
        ValueError("Port could not be cast to integer value"),
        ConnectionResetError("reset"),
    ):
        h = mip.UrllibHttp()
        monkeypatch.setattr(h, "_build", lambda exc=exc: Opener(exc))
        with pytest.raises(MipError):
            h.get("https://example.org:99999999/x", max_bytes=10, cancel=threading.Event())


def test_the_opener_has_proxy_support(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
    opener = mip.UrllibHttp()._build()
    handlers: Any = getattr(opener, "handlers")  # noqa: B009
    assert any(type(h).__name__ == "ProxyHandler" for h in handlers)


def _targets_file(root: Path, text: str) -> Path:
    f = root / ".untitled" / "project.json"
    f.parent.mkdir(exist_ok=True)
    f.write_text(text, encoding="utf-8")
    return f


def test_write_target_key_keeps_an_edit_made_meanwhile(root: Path) -> None:
    f = _targets_file(
        root,
        '{"micropython": {"targets": [{"name": "esp", "board": "esp32"},'
        ' {"name": "pico", "extra": {"k": 1}}]}}',
    )
    # the editor's cached copy is old: another target was added by hand since
    f.write_text(
        '{"micropython": {"targets": [{"name": "esp", "board": "esp32"},'
        ' {"name": "pico", "extra": {"k": 1}}, {"name": "new", "port": "COM9"}]}}',
        encoding="utf-8",
    )
    assert mip.write_target_key(root, "board", "rp2", "PICO")  # a case variant of the name
    targets = project_json(root)["micropython"]["targets"]
    assert [t["name"] for t in targets] == ["esp", "pico", "new"]
    assert targets[1] == {"name": "pico", "extra": {"k": 1}, "board": "rp2"}  # unknown keys stay
    assert targets[2]["port"] == "COM9" and targets[0]["board"] == "esp32"


def test_write_target_key_without_a_matching_target_writes_the_flat_key(root: Path) -> None:
    _targets_file(root, '{"micropython": {"targets": [{"name": "esp"}]}}')
    assert mip.write_target_key(root, "board", "pico", "gone")
    assert mip.write_target_key(root, "board", "pico", None) is False  # same text
    section = project_json(root)["micropython"]
    assert section["board"] == "pico" and "board" not in section["targets"][0]
