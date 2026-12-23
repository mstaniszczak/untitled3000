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


# -- install ---------------------------------------------------------------------------------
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
    try:
        os.symlink(outside, root / "lib" / "aioble", target_is_directory=True)
    except OSError, NotImplementedError:
        pytest.skip("symlinks are not available")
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


# -- git / url sources, restore ---------------------------------------------------------------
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


def test_restore_ignores_malicious_records(site: FakeSite, root: Path, tmp_path: Path) -> None:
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


# -- remove ------------------------------------------------------------------------------------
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


# -- the index ---------------------------------------------------------------------------------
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


def test_custom_index_must_be_https() -> None:
    with pytest.raises(mp.PackageError):
        Mip(index="http://example.org/v2")


def test_check_installed_reports_changed_and_missing(site: FakeSite, root: Path) -> None:
    run(make(site).install("aioble", root=root, mpy=6))
    (root / "lib" / "aioble" / "core.mpy").write_bytes(b"edited")
    (root / "lib" / "aioble" / "device.mpy").unlink()
    (st,) = run(make(site).check_installed(root=root))
    assert st.record.name == "aioble"
    assert st.modified == ["aioble/core.mpy"] and st.missing == ["aioble/device.mpy"]
