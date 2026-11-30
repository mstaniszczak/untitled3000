"""Plugin manager service against local bare repositories (file:// URLs — no network; the
real plugins repository only with ``U3K_TEST_NETWORK_PLUGINS=1``)."""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import Coroutine, Iterator
from pathlib import Path
from typing import Any

import pytest
from tests.plugin_helpers import (
    GIT,
    MonoRepo,
    PluginRepo,
    copy_fixture,
    isolated_git_env,
    sh,
    zip_of,
)

from untitled3000.core.plugin_store import InstalledPlugin
from untitled3000.services import plugin_manager as pm
from untitled3000.services.git import GitRunner
from untitled3000.services.plugin_manager import PluginInstallError, PluginManager


def run[T](coro: Coroutine[Any, Any, T]) -> T:
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def _git_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    if GIT is None:
        pytest.skip("git not found")
    for k, v in isolated_git_env(tmp_path / "gitcfg").items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("U3K_HOME", str(tmp_path / "home"))


@pytest.fixture
def plugins_dir(tmp_path: Path) -> Path:
    return tmp_path / "home" / "data" / "plugins"


@pytest.fixture
def manager(plugins_dir: Path) -> PluginManager:
    return PluginManager(plugins_dir, GitRunner(), editor_version="0.0.1")


@pytest.fixture
def repo(tmp_path: Path) -> Iterator[PluginRepo]:
    r = PluginRepo(tmp_path / "remote", "sample_tools")
    r.publish("1.0.0")
    r.publish("1.1.0")
    r.publish("2.0.0-rc.1")
    yield r


def leftovers(plugins_dir: Path) -> list[str]:
    return sorted(p.name for p in plugins_dir.iterdir()) if plugins_dir.exists() else []


def version_in(path: Path) -> str:
    return json.loads((path / "plugin.json").read_text(encoding="utf-8"))["version"]


def test_install_takes_the_newest_release_tag(
    manager: PluginManager, repo: PluginRepo, plugins_dir: Path
) -> None:
    assert run(manager.remote_tags(repo.url)) == ["v1.0.0", "v1.1.0", "v2.0.0-rc.1"]
    res = run(manager.install(repo.url))
    e = res.entry
    assert (e.name, e.ref, e.ref_kind, e.version, e.source) == (
        "sample_tools",
        "v1.1.0",
        "tag",
        "1.1.0",
        "git",
    )
    assert e.repo_url == repo.url and e.installed
    assert leftovers(plugins_dir) == ["sample_tools"]
    assert version_in(plugins_dir / "sample_tools") == "1.1.0"
    assert res.warnings == ()


def test_install_explicit_tag_and_branch(
    manager: PluginManager, repo: PluginRepo, plugins_dir: Path
) -> None:
    res = run(manager.install(repo.url, ref="v1.0.0"))
    assert res.entry.ref == "v1.0.0" and res.manifest.version == "1.0.0"
    with pytest.raises(PluginInstallError, match="already installed"):
        run(manager.install(repo.url, ref="v1.1.0"))
    assert leftovers(plugins_dir) == ["sample_tools"]
    repo.publish("3.0.0-dev", tag=None, branch="develop")
    res = run(manager.install(repo.url, ref="develop", kind="branch", replace_existing=True))
    assert (res.entry.ref, res.entry.ref_kind, res.manifest.version) == (
        "develop",
        "branch",
        "3.0.0-dev",
    )


def test_no_version_tags(manager: PluginManager, tmp_path: Path, plugins_dir: Path) -> None:
    r = PluginRepo(tmp_path / "remote", "sample_tools")
    r.publish("1.0.0", tag="latest")
    with pytest.raises(PluginInstallError, match="no version tags"):
        run(manager.install(r.url))
    assert leftovers(plugins_dir) == []


def test_bad_url(manager: PluginManager, tmp_path: Path, plugins_dir: Path) -> None:
    with pytest.raises(PluginInstallError, match="cannot read"):
        run(manager.install((tmp_path / "nothing.git").as_uri()))
    with pytest.raises(PluginInstallError, match="no URL"):
        run(manager.install("  "))
    assert leftovers(plugins_dir) == []


def test_invalid_manifest_leaves_nothing_behind(
    manager: PluginManager, tmp_path: Path, plugins_dir: Path
) -> None:
    r = PluginRepo(tmp_path / "remote", "bad_manifest")
    r.publish("1.0.0")  # a valid version, the rest stays broken
    with pytest.raises(PluginInstallError, match="invalid plugin") as e:
        run(manager.install(r.url))
    assert '"entry"' in str(e.value)
    assert leftovers(plugins_dir) == []  # the staging clone is gone too


def test_too_new_plugin_is_refused(
    manager: PluginManager, tmp_path: Path, plugins_dir: Path
) -> None:
    r = PluginRepo(tmp_path / "remote", "sample_tools")
    r.publish("1.0.0", min_editor_version="99.0.0")
    with pytest.raises(PluginInstallError, match=r"needs Untitled 3000 99\.0\.0"):
        run(manager.install(r.url))
    assert leftovers(plugins_dir) == []


def test_forbidden_imports_are_warnings(manager: PluginManager, tmp_path: Path) -> None:
    r = PluginRepo(tmp_path / "remote", "forbidden")
    r.publish("0.1.0")
    res = run(manager.install(r.url))
    assert any("untitled3000.core" in w for w in res.warnings)


def test_check_and_update(manager: PluginManager, repo: PluginRepo, plugins_dir: Path) -> None:
    entry = run(manager.install(repo.url)).entry
    assert run(manager.check(entry)) is None  # v1.1.0 is the newest release
    repo.publish("1.2.0", edit={"helpers.py": "def greet(g, n):\n    return 'v1.2'\n"})
    info = run(manager.check(entry))
    assert info is not None and (info.current, info.latest, info.kind) == (
        "v1.1.0",
        "v1.2.0",
        "tag",
    )
    res = run(manager.update(replace_enabled(entry, False), info.latest))
    assert res.entry.ref == "v1.2.0" and not res.entry.enabled  # keeps enabled state
    assert "v1.2" in (plugins_dir / "sample_tools" / "helpers.py").read_text(encoding="utf-8")
    assert leftovers(plugins_dir) == ["sample_tools"]
    assert run(manager.check(res.entry)) is None


def replace_enabled(e: InstalledPlugin, enabled: bool) -> InstalledPlugin:
    from dataclasses import replace

    return replace(e, enabled=enabled)


def test_broken_update_keeps_the_working_version(
    manager: PluginManager, repo: PluginRepo, plugins_dir: Path
) -> None:
    entry = run(manager.install(repo.url)).entry
    repo.publish("1.3.0", entry="gone:activate")
    with pytest.raises(PluginInstallError, match="entry module"):
        run(manager.update(entry))
    assert version_in(plugins_dir / "sample_tools") == "1.1.0"
    assert leftovers(plugins_dir) == ["sample_tools"]


def test_prerelease_pin_sees_prereleases(manager: PluginManager, repo: PluginRepo) -> None:
    entry = run(manager.install(repo.url, ref="v2.0.0-rc.1")).entry
    assert run(manager.check(entry)) is None
    repo.publish("2.0.0-rc.2")
    info = run(manager.check(entry))
    assert info is not None and info.latest == "v2.0.0-rc.2"


def test_branch_install_update_check(manager: PluginManager, repo: PluginRepo) -> None:
    entry = run(manager.install(repo.url, ref="main", kind="branch")).entry
    assert run(manager.check(entry)) is None
    repo.publish("1.5.0", tag=None)
    info = run(manager.check(entry))
    assert info is not None and info.kind == "branch" and info.current != info.latest
    res = run(manager.update(entry))
    assert res.manifest.version == "1.5.0" and res.entry.ref == "main"


def test_check_all_collects_errors(
    manager: PluginManager, repo: PluginRepo, tmp_path: Path
) -> None:
    good = run(manager.install(repo.url, ref="v1.0.0")).entry
    gone = InstalledPlugin(
        "gone", repo_url=(tmp_path / "x.git").as_uri(), ref="v1.0.0", ref_kind="tag", source="git"
    )
    local = InstalledPlugin("mine", source="local")
    updates, errors = run(manager.check_all([good, gone, local]))
    assert [u.name for u in updates] == ["sample_tools"]
    assert [n for n, _ in errors] == ["gone"]


def test_remove(manager: PluginManager, repo: PluginRepo, plugins_dir: Path) -> None:
    run(manager.install(repo.url))
    trashed: list[Path] = []

    def trash(p: Path) -> None:
        trashed.append(p)
        pm.force_rmtree(p)  # the clone has read-only git objects

    run(manager.remove("sample_tools", to_trash=trash))
    assert trashed == [plugins_dir / "sample_tools"] and leftovers(plugins_dir) == []
    run(manager.install(repo.url))
    run(manager.remove("sample_tools", to_trash=None))
    assert leftovers(plugins_dir) == []


# -- zip fallback ----------------------------------------------------------------------------
def test_direct_zip_url(manager: PluginManager, tmp_path: Path, plugins_dir: Path) -> None:
    src = copy_fixture("sample_tools", tmp_path / "src", version="1.4.0")
    archive = tmp_path / "sample.zip"
    archive.write_bytes(zip_of(src))
    res = run(manager.install(archive.as_uri()))
    assert (res.entry.source, res.entry.ref, res.manifest.version) == ("zip", "", "1.4.0")
    assert (plugins_dir / "sample_tools" / "main.py").is_file()
    assert run(manager.check(res.entry)) is None  # a plain archive has nothing to compare


def test_zip_fallback_without_git(plugins_dir: Path, tmp_path: Path) -> None:
    src = copy_fixture("sample_tools", tmp_path / "src", version="1.1.0")
    fetched: list[str] = []

    def fetch(url: str) -> bytes:
        fetched.append(url)
        if "api.github.com" in url:
            return json.dumps(
                [{"name": "v1.0.0"}, {"name": "v1.1.0"}, {"name": "nightly"}]
            ).encode()
        return zip_of(src, top="sample-1.1.0")

    no_git = GitRunner(str(tmp_path / "no-such-git.exe"))
    mgr = PluginManager(plugins_dir, no_git, editor_version="0.0.1", fetch=fetch)
    res = run(mgr.install("https://github.com/someone/sample-plugin"))
    assert fetched == [
        "https://api.github.com/repos/someone/sample-plugin/tags?per_page=100",
        "https://github.com/someone/sample-plugin/archive/refs/tags/v1.1.0.zip",
    ]
    assert (res.entry.source, res.entry.ref, res.entry.ref_kind) == ("zip", "v1.1.0", "tag")
    assert leftovers(plugins_dir) == ["sample_tools"]
    # the update check of a zip install uses the API too
    fetched.clear()
    assert run(mgr.check(res.entry)) is None
    assert fetched == ["https://api.github.com/repos/someone/sample-plugin/tags?per_page=100"]
    with pytest.raises(PluginInstallError, match="git was not found"):
        run(mgr.install("https://example.com/x.git"))


def test_unpack_zip_refuses_escaping_paths(tmp_path: Path) -> None:
    import io
    import zipfile

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("top/plugin.json", "{}")
        zf.writestr("top/../../evil.txt", "x")
    with pytest.raises(PluginInstallError, match="unsafe"):
        pm.unpack_zip(buf.getvalue(), tmp_path / "out")
    assert not (tmp_path / "evil.txt").exists()
    with pytest.raises(PluginInstallError, match="not a zip"):
        pm.unpack_zip(b"nope", tmp_path / "out2")


def test_url_helpers() -> None:
    assert pm.hosted_repo("https://github.com/me/repo.git") == ("github.com", "me/repo")
    assert pm.hosted_repo("git@gitlab.com:group/sub/proj.git") == ("gitlab.com", "group/sub/proj")
    assert pm.hosted_repo("https://example.com/me/repo") is None
    assert (
        pm.archive_url("https://github.com/me/repo", "v1.0.0", "tag")
        == "https://github.com/me/repo/archive/refs/tags/v1.0.0.zip"
    )
    assert (
        pm.archive_url("https://github.com/me/repo", "dev", "branch")
        == "https://github.com/me/repo/archive/refs/heads/dev.zip"
    )
    assert (
        pm.archive_url("https://gitlab.com/g/proj", "v1.0.0", "tag")
        == "https://gitlab.com/g/proj/-/archive/v1.0.0/proj-v1.0.0.zip"
    )
    assert pm.tags_api_url("https://gitlab.com/g/proj") == (
        "https://gitlab.com/api/v4/projects/g%2Fproj/repository/tags?per_page=100"
    )


def test_cleanup_staging(plugins_dir: Path) -> None:
    (plugins_dir / ".staging-abc" / "x").mkdir(parents=True)
    (plugins_dir / ".old-def").mkdir()
    (plugins_dir / "keep").mkdir()
    pm.cleanup_staging(plugins_dir)
    assert leftovers(plugins_dir) == ["keep"]


# -- monorepo plugins: a folder per plugin, per-plugin tags <plugin>/vX.Y.Z -------------------
@pytest.fixture
def mono(tmp_path: Path) -> MonoRepo:
    r = MonoRepo(tmp_path / "remote")
    r.publish("sample_tools", "1.0.0")
    r.publish("boom", "1.0.0")
    r.publish("sample_tools", "1.1.0")
    r.publish("boom", "2.0.0")  # another plugin's newer tags never count
    r.publish("sample_tools", "2.0.0-rc.1")
    return r


def test_monorepo_install_takes_the_plugins_newest_tag(
    manager: PluginManager, mono: MonoRepo, plugins_dir: Path
) -> None:
    res = run(manager.install(mono.url, subdir="sample_tools"))
    e = res.entry
    assert (e.name, e.ref, e.ref_kind, e.version, e.source) == (
        "sample_tools",
        "sample_tools/v1.1.0",
        "tag",
        "1.1.0",
        "git",
    )
    assert (e.subdir, e.tag_prefix) == ("sample_tools", "sample_tools/")
    tagged = sh(mono.work, "rev-parse", "sample_tools/v1.1.0^{commit}").strip()
    assert e.commit == tagged
    # the plugin's folder is moved up: plugins/<name>/plugin.json, nothing else of the repo
    folder = plugins_dir / "sample_tools"
    assert leftovers(plugins_dir) == ["sample_tools"]
    assert sorted(p.name for p in folder.iterdir()) == ["helpers.py", "main.py", "plugin.json"]
    assert version_in(folder) == "1.1.0"


def test_monorepo_explicit_tag_nested_folder_and_prefix(
    manager: PluginManager, tmp_path: Path, plugins_dir: Path
) -> None:
    r = MonoRepo(tmp_path / "remote")
    r.publish("sample_tools", "1.0.0", folder="plugins/sample_tools")
    r.publish("sample_tools", "1.1.0", folder="plugins/sample_tools", tag="st-v{version}")
    res = run(manager.install(r.url, subdir="plugins/sample_tools", ref="sample_tools/v1.0.0"))
    assert (res.entry.ref, res.manifest.version, res.entry.subdir) == (
        "sample_tools/v1.0.0",
        "1.0.0",
        "plugins/sample_tools",
    )
    assert (plugins_dir / "sample_tools" / "plugin.json").is_file()
    # an own prefix (prefix:st-) for tags that are not <folder>/…
    res = run(
        manager.install(
            r.url, subdir="plugins/sample_tools", tag_prefix="st-", replace_existing=True
        )
    )
    assert (res.entry.ref, res.entry.tag_prefix, res.manifest.version) == (
        "st-v1.1.0",
        "st-",
        "1.1.0",
    )
    assert leftovers(plugins_dir) == ["sample_tools"]


def test_monorepo_check_update_downgrade_and_versions(
    manager: PluginManager, mono: MonoRepo, plugins_dir: Path
) -> None:
    entry = run(manager.install(mono.url, subdir="sample_tools")).entry
    assert run(manager.check(entry)) is None
    mono.publish("boom", "5.0.0")
    assert run(manager.check(entry)) is None  # boom/v5.0.0 is not ours
    new_helpers = "def greet(g, n):\n    return 'v1.2'\n"
    mono.publish("sample_tools", "1.2.0", edit={"helpers.py": new_helpers})
    info = run(manager.check(entry))
    assert info is not None
    assert (info.current, info.latest, info.kind, info.tag_prefix) == (
        "sample_tools/v1.1.0",
        "sample_tools/v1.2.0",
        "tag",
        "sample_tools/",
    )
    assert info.changelog is None  # a local repository has no web page
    res = run(manager.update(entry, info.latest))
    assert res.entry.ref == "sample_tools/v1.2.0" and res.entry.subdir == "sample_tools"
    assert "v1.2" in (plugins_dir / "sample_tools" / "helpers.py").read_text(encoding="utf-8")
    assert leftovers(plugins_dir) == ["sample_tools"]
    assert run(manager.versions(res.entry)) == [
        "sample_tools/v2.0.0-rc.1",
        "sample_tools/v1.2.0",
        "sample_tools/v1.1.0",
        "sample_tools/v1.0.0",
    ]
    # downgrade + pin; a later update keeps the pin unless told otherwise
    old = run(manager.update(res.entry, "sample_tools/v1.0.0", pinned=True))
    assert (old.entry.ref, old.manifest.version, old.entry.pinned) == (
        "sample_tools/v1.0.0",
        "1.0.0",
        True,
    )
    again = run(manager.update(old.entry))
    assert again.entry.ref == "sample_tools/v1.2.0" and again.entry.pinned


def test_monorepo_folder_must_be_named_after_its_plugin(
    manager: PluginManager, tmp_path: Path, plugins_dir: Path
) -> None:
    r = MonoRepo(tmp_path / "remote")
    r.publish("sample_tools", "1.0.0", folder="other")
    with pytest.raises(PluginInstallError, match="must be named after its plugin"):
        run(manager.install(r.url, subdir="other"))
    with pytest.raises(PluginInstallError, match="no folder 'nope'"):
        run(manager.install(r.url, subdir="nope", ref="other/v1.0.0"))
    with pytest.raises(PluginInstallError, match=r"no version tags \(nope/v1\.2\.3\)"):
        run(manager.install(r.url, subdir="nope"))
    assert leftovers(plugins_dir) == []


def test_monorepo_branch_install_compares_commits(
    manager: PluginManager, mono: MonoRepo, plugins_dir: Path
) -> None:
    entry = run(manager.install(mono.url, subdir="sample_tools", ref="main", kind="branch")).entry
    assert entry.commit and not (plugins_dir / "sample_tools" / ".git").exists()
    assert run(manager.check(entry)) is None
    mono.publish("sample_tools", "1.5.0", tag=None)
    info = run(manager.check(entry))
    assert info is not None and info.kind == "branch" and info.current == entry.commit[:10]
    res = run(manager.update(entry))
    assert res.manifest.version == "1.5.0" and res.entry.commit != entry.commit


def test_monorepo_zip_fallback_without_git(plugins_dir: Path, tmp_path: Path) -> None:
    work = tmp_path / "mono"
    copy_fixture("sample_tools", work / "sample_tools", version="1.1.0")
    copy_fixture("boom", work / "boom", version="3.0.0")
    (work / "README.md").write_text("# plugins\n", encoding="utf-8")
    fetched: list[str] = []

    def fetch(url: str) -> bytes:
        fetched.append(url)
        if "api.github.com" in url:
            names = ["boom/v3.0.0", "sample_tools/v1.1.0", "sample_tools/v1.0.0", "v9.0.0"]
            return json.dumps([{"name": n} for n in names]).encode()
        return zip_of(work, top="plugins-sample_tools-v1.1.0")

    no_git = GitRunner(str(tmp_path / "no-such-git.exe"))
    mgr = PluginManager(plugins_dir, no_git, editor_version="0.0.1", fetch=fetch)
    res = run(mgr.install("https://github.com/someone/plugins", subdir="sample_tools"))
    assert fetched == [
        "https://api.github.com/repos/someone/plugins/tags?per_page=100",
        "https://github.com/someone/plugins/archive/refs/tags/sample_tools%2Fv1.1.0.zip",
    ]
    e = res.entry
    assert (e.source, e.ref, e.subdir, e.tag_prefix, e.commit) == (
        "zip",
        "sample_tools/v1.1.0",
        "sample_tools",
        "sample_tools/",
        "",
    )
    assert leftovers(plugins_dir) == ["sample_tools"]
    assert not (plugins_dir / "sample_tools" / "README.md").exists()
    assert run(mgr.check(e)) is None
    assert run(mgr.versions(e)) == ["sample_tools/v1.1.0", "sample_tools/v1.0.0"]


def test_api_tags_follow_pages(plugins_dir: Path) -> None:
    fetched: list[str] = []

    def fetch(url: str) -> bytes:
        fetched.append(url)
        n = 100 if "&page=" not in url else 3
        return json.dumps([{"name": f"p/v1.{len(fetched)}.{i}"} for i in range(n)]).encode()

    mgr = PluginManager(plugins_dir, GitRunner("nope"), editor_version="0.0.1", fetch=fetch)
    tags = run(mgr.api_tags("https://github.com/a/b"))
    assert len(tags) == 103
    assert fetched == [
        "https://api.github.com/repos/a/b/tags?per_page=100",
        "https://api.github.com/repos/a/b/tags?per_page=100&page=2",
    ]


# -- the real plugins repository (opt-in: U3K_TEST_NETWORK_PLUGINS=1) --------------------------
REAL_REPO = "https://github.com/mstaniszczak/untitled3000-plugins"


def _network() -> None:
    if os.environ.get("U3K_TEST_NETWORK_PLUGINS") != "1":
        pytest.skip("set U3K_TEST_NETWORK_PLUGINS=1 to install from the real plugins repository")


def test_real_monorepo_install_with_git(plugins_dir: Path) -> None:
    _network()
    mgr = PluginManager(plugins_dir, GitRunner(), editor_version="99.0.0")
    res = run(mgr.install(REAL_REPO, subdir="vim"))
    assert res.entry.ref.startswith("vim/v") and res.entry.tag_prefix == "vim/"
    assert (plugins_dir / "vim" / "plugin.json").is_file()
    assert leftovers(plugins_dir) == ["vim"]
    assert "vim/v0.1.0" in run(mgr.versions(res.entry))
    assert run(mgr.check(res.entry)) is None
    old = run(mgr.update(res.entry, "vim/v0.1.0"))
    assert old.entry.ref == "vim/v0.1.0" and version_in(plugins_dir / "vim") == "0.1.0"


def test_real_monorepo_zip_fallback(plugins_dir: Path, tmp_path: Path) -> None:
    _network()
    no_git = GitRunner(str(tmp_path / "no-such-git.exe"))
    mgr = PluginManager(plugins_dir, no_git, editor_version="99.0.0")
    res = run(mgr.install(REAL_REPO, subdir="black_format", ref="black_format/v0.1.0"))
    assert res.entry.source == "zip" and res.manifest.name == "black_format"
    assert leftovers(plugins_dir) == ["black_format"]
    assert "black_format/v0.1.0" in run(mgr.versions(res.entry))
