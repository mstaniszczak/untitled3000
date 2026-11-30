r"""Plugin manager service: install / update / check / remove user plugins (ARCHITECTURE §10).

Git is the mechanism, there is no marketplace:

* **install** — ``git clone --depth 1 --branch <ref>`` into a staging folder inside
  ``<user data>/plugins/``; ``ref`` = the **newest semver tag** by default (``v1.2.3`` /
  ``1.2.3``, pre-releases skipped), an explicit tag or branch only when asked for — never
  the moving HEAD of the default branch. Without git: the tag / branch **zip archive** of a
  GitHub / GitLab repository (or a direct ``….zip`` URL) is downloaded and unpacked. The
  staging folder is validated (manifest, name, ``min_editor_version``, entry module) and
  only then renamed to ``plugins/<name>``; on any failure it is deleted — nothing is left
  behind.
* **monorepo plugins** (``subdir``: the plugin's folder in a repository of several plugins,
  versioned by per-plugin tags ``<tag_prefix><version>``, e.g. ``vim/v1.2.3``) — a separate
  clone per plugin: ``git clone --filter=blob:none --no-checkout --depth 1 --branch <tag>``
  into staging, ``sparse-checkout`` of the folder, ``checkout``; the folder is validated
  (its name must be the plugin's name) and **moved up** to ``plugins/<name>``, the rest of
  the clone is deleted. So every plugin folder looks the same (``plugins/<name>/plugin.json``)
  whatever repository it came from, and the host loads it unchanged. Without git: the tag's
  zip archive, its ``<top>/<subdir>``. The installed commit is recorded (``commit``) since
  the plugin folder is then no git work tree.
* **update** — the same into a fresh staging folder (validated first), then swapped with
  the old folder: a broken update never replaces a working plugin.
* **check** — ``git ls-remote --tags`` (no working tree is touched), the plugin's tags
  (its prefix) compared as semver with the installed tag; a branch install compares the
  branch's remote commit with the installed one. Zip installs ask the GitHub / GitLab tags
  API (anonymous HTTPS).

Everything here is ``async`` and runs on the AsyncRuntime loop (blocking file work goes to
the loop's executor); the UI (``ui/plugins/manager.py``) delivers results to the GUI
thread. wx-free.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import io
import json
import logging
import os
import secrets
import shutil
import stat
import urllib.parse
import urllib.request
import zipfile
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath

from untitled3000.core.plugin_imports import ForbiddenImport, scan_plugin
from untitled3000.core.plugin_manifest import Manifest, ManifestError, validate_plugin_dir
from untitled3000.core.plugin_source import (
    changelog_url,
    default_prefix,
    hosted_repo,
    is_newer_tag,
    newest_tag,
    tag_version,
    version_tags,
)
from untitled3000.core.plugin_store import InstalledPlugin, RefKind
from untitled3000.services.git import GitError, GitNotFound, GitRunner
from untitled3000.services.git.runner import NETWORK_TIMEOUT

log = logging.getLogger(__name__)

STAGING_PREFIX = ".staging-"
OLD_PREFIX = ".old-"
MAX_ARCHIVE_BYTES = 50 * 1024 * 1024
HTTP_TIMEOUT = 60.0
API_PAGE_SIZE = 100  # tags per page of the GitHub / GitLab API
API_PAGES = 10  # pages read at most (1000 tags)


class PluginInstallError(Exception):
    """An install / update failed; ``str()`` is a readable reason for the UI."""


@dataclass(frozen=True, slots=True)
class InstallResult:
    entry: InstalledPlugin
    manifest: Manifest
    warnings: tuple[str, ...] = ()  # forbidden imports, manifest warnings


@dataclass(frozen=True, slots=True)
class UpdateInfo:
    name: str
    current: str  # installed tag, or the short local commit of a branch install
    latest: str  # newest tag, or the short remote commit of the branch
    kind: RefKind = "tag"
    tag_prefix: str = ""  # the plugin's tag prefix (display: tags without it)
    changelog: str | None = None  # web page of the plugin's CHANGELOG.md at ``latest``


type Fetch = Callable[[str], bytes]  # blocking download (tests inject one)


@dataclass(frozen=True, slots=True)
class _Source:
    url: str
    subdir: str = ""
    tag_prefix: str = ""


def _now() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


# -- URLs ------------------------------------------------------------------------------------
def archive_url(url: str, ref: str, kind: RefKind) -> str | None:
    """The zip archive of ``ref`` of a GitHub / GitLab repository (None: unknown host)."""
    hosted = hosted_repo(url)
    if hosted is None:
        return None
    host, path = hosted
    q = urllib.parse.quote(ref, safe="")
    if host == "github.com":
        where = "tags" if kind != "branch" else "heads"
        return f"https://github.com/{path}/archive/refs/{where}/{q}.zip"
    project = path.rsplit("/", 1)[-1]
    return f"https://gitlab.com/{path}/-/archive/{q}/{project}-{q}.zip"


def tags_api_url(url: str) -> str | None:
    """The anonymous tags API of a GitHub / GitLab repository (update checks without git)."""
    hosted = hosted_repo(url)
    if hosted is None:
        return None
    host, path = hosted
    if host == "github.com":
        return f"https://api.github.com/repos/{path}/tags?per_page=100"
    return (
        f"https://gitlab.com/api/v4/projects/{urllib.parse.quote(path, safe='')}"
        "/repository/tags?per_page=100"
    )


def is_direct_archive(url: str) -> bool:
    return urllib.parse.urlparse(url).path.lower().endswith(".zip")


def default_fetch(url: str) -> bytes:
    """Download ``url`` (http(s) or file://); refuses more than :data:`MAX_ARCHIVE_BYTES`."""
    req = urllib.request.Request(url, headers={"User-Agent": "untitled3000-plugin-manager"})
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
        data = resp.read(MAX_ARCHIVE_BYTES + 1)
    if len(data) > MAX_ARCHIVE_BYTES:
        raise PluginInstallError(f"download larger than {MAX_ARCHIVE_BYTES // 2**20} MB")
    return data


# -- file helpers (blocking) -----------------------------------------------------------------
def force_rmtree(path: Path) -> None:
    """Delete a folder even with read-only files in it (git objects on Windows)."""

    def onexc(fn: Callable[..., object], p: str, exc: BaseException) -> None:
        if isinstance(exc, FileNotFoundError):
            return
        try:
            os.chmod(p, stat.S_IWRITE)
            fn(p)
        except FileNotFoundError:
            pass

    if path.exists():
        shutil.rmtree(path, onexc=onexc)


def cleanup_staging(plugins_dir: Path) -> None:
    """Remove leftovers of an interrupted install / update (editor killed meanwhile)."""
    try:
        children = list(plugins_dir.iterdir())
    except OSError:
        return
    for p in children:
        if p.is_dir() and p.name.startswith((STAGING_PREFIX, OLD_PREFIX)):
            with contextlib.suppress(OSError):
                force_rmtree(p)


def _staging(plugins_dir: Path) -> Path:
    plugins_dir.mkdir(parents=True, exist_ok=True)
    return plugins_dir / f"{STAGING_PREFIX}{secrets.token_hex(4)}"


def unpack_zip(data: bytes, dest: Path) -> None:
    """Unpack an archive into ``dest``; a single top folder (``repo-1.2.3/``, as GitHub /
    GitLab archives have) is stripped. Paths escaping ``dest`` are refused."""
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as e:
        raise PluginInstallError(f"not a zip archive: {e}") from None
    names = [n for n in zf.namelist() if n and not n.endswith("/")]
    if not names:
        raise PluginInstallError("the archive is empty")
    tops = {PurePosixPath(n).parts[0] for n in zf.namelist() if n}
    strip = len(tops) == 1 and not any(len(PurePosixPath(n).parts) == 1 for n in names)
    dest.mkdir(parents=True, exist_ok=True)
    root = dest.resolve()
    for info in zf.infolist():
        parts = PurePosixPath(info.filename).parts
        if strip:
            parts = parts[1:]
        if not parts or info.is_dir():
            continue
        if any(p in ("..", "") or ":" in p for p in parts) or info.filename.startswith("/"):
            raise PluginInstallError(f"unsafe path in the archive: {info.filename}")
        target = dest.joinpath(*parts)
        if not target.resolve().is_relative_to(root):
            raise PluginInstallError(f"unsafe path in the archive: {info.filename}")
        target.parent.mkdir(parents=True, exist_ok=True)
        with zf.open(info) as src, open(target, "wb") as out:
            shutil.copyfileobj(src, out)


def _finish(
    staging: Path,
    plugins_dir: Path,
    *,
    editor_version: str,
    expected_name: str | None,
    replace_existing: bool,
    subdir: str = "",
) -> tuple[Manifest, list[ForbiddenImport]]:
    """Validate the plugin in ``staging`` (or its folder ``subdir``) and move it to
    ``plugins/<name>`` (blocking). With ``subdir`` only that folder moves (up); the rest of
    ``staging`` is left for the caller to delete."""
    source = staging.joinpath(*PurePosixPath(subdir).parts) if subdir else staging
    if not source.is_dir():
        raise PluginInstallError(f"the repository has no folder {subdir!r}")
    manifest = validate_plugin_dir(
        source, editor_version=editor_version, expected_name=expected_name
    )
    if subdir and manifest.name != source.name:
        raise PluginInstallError(
            f"the folder {subdir!r} must be named after its plugin {manifest.name!r}"
        )
    forbidden = scan_plugin(source)
    staging = source
    final = plugins_dir / manifest.name
    if final.exists():
        if not replace_existing:
            raise PluginInstallError(
                f"a plugin named {manifest.name!r} is already installed "
                f"(uninstall it first, or update it)"
            )
        old = plugins_dir / f"{OLD_PREFIX}{secrets.token_hex(4)}"
        final.rename(old)
        try:
            staging.rename(final)
        except OSError:
            old.rename(final)  # put the working version back
            raise
        with contextlib.suppress(OSError):
            force_rmtree(old)
    else:
        staging.rename(final)
    return manifest, forbidden


def _warnings(manifest: Manifest, forbidden: list[ForbiddenImport]) -> tuple[str, ...]:
    out = list(manifest.warnings)
    out += [f"{f} — v1 plugins may import only the stdlib and untitled3000.api" for f in forbidden]
    return tuple(out)


# -- the manager -----------------------------------------------------------------------------
class PluginManager:
    """Install / update / check user plugins in ``plugins_dir``. ``runner`` is the app's
    GitRunner (its command log shows what ran); ``fetch`` downloads archives."""

    def __init__(
        self,
        plugins_dir: Path,
        runner: GitRunner,
        *,
        editor_version: str,
        fetch: Fetch = default_fetch,
    ) -> None:
        self.plugins_dir = plugins_dir
        self.runner = runner
        self.editor_version = editor_version
        self.fetch = fetch

    async def _blocking[T](self, fn: Callable[..., T], *args: object) -> T:
        return await asyncio.get_running_loop().run_in_executor(None, fn, *args)

    async def git_available(self) -> bool:
        try:
            self.runner.executable()
        except GitNotFound:
            return False
        return True

    # -- remote queries ----------------------------------------------------------------------
    async def remote_tags(self, url: str) -> list[str]:
        """Tag names of the remote repository (``git ls-remote --tags``)."""
        out = await self.runner.run(
            ["ls-remote", "--tags", "--refs", "--", url], cwd=None, timeout=NETWORK_TIMEOUT
        )
        tags = []
        for line in out.text.splitlines():
            _, _, ref = line.partition("\t")
            if ref.startswith("refs/tags/"):
                tags.append(ref.removeprefix("refs/tags/"))
        return tags

    async def remote_branch_commit(self, url: str, branch: str) -> str | None:
        out = await self.runner.run(
            ["ls-remote", "--heads", "--", url, f"refs/heads/{branch}"],
            cwd=None,
            timeout=NETWORK_TIMEOUT,
        )
        for line in out.text.splitlines():
            sha, _, ref = line.partition("\t")
            if ref == f"refs/heads/{branch}":
                return sha.strip()
        return None

    async def api_tags(self, url: str) -> list[str]:
        """Tag names through the GitHub / GitLab API (zip installs, no git); follows the
        pages of a repository with many tags (a monorepo), at most :data:`API_PAGES`."""
        api = tags_api_url(url)
        if api is None:
            raise PluginInstallError(f"cannot list the tags of {url} without git")
        names: list[str] = []
        for page in range(1, API_PAGES + 1):
            page_url = api if page == 1 else f"{api}&page={page}"
            data = await self._blocking(self.fetch, page_url)
            try:
                items = json.loads(data.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as e:
                raise PluginInstallError(f"unexpected answer from {page_url}: {e}") from None
            if not isinstance(items, list):
                raise PluginInstallError(f"unexpected answer from {page_url}")
            names += [str(i["name"]) for i in items if isinstance(i, dict) and "name" in i]
            if len(items) < API_PAGE_SIZE:
                break
        return names

    async def repo_tags(self, url: str, *, use_git: bool) -> list[str]:
        return await self.remote_tags(url) if use_git else await self.api_tags(url)

    async def resolve_ref(
        self,
        url: str,
        ref: str | None,
        kind: RefKind | None,
        *,
        use_git: bool,
        tag_prefix: str = "",
    ) -> tuple[str, RefKind]:
        """What to install: an explicit tag / branch, else the plugin's newest version tag
        (its ``tag_prefix``)."""
        if ref:
            return ref, kind or "tag"
        tags = await self.repo_tags(url, use_git=use_git)
        best = newest_tag(tags, tag_prefix)
        if best is None:
            example = f"{tag_prefix}v1.2.3"
            raise PluginInstallError(
                f"{url} has no version tags ({example}); give a tag or a branch explicitly"
            )
        return best, "tag"

    async def versions(self, entry: InstalledPlugin) -> list[str]:
        """The version tags of an installed plugin, newest first (pre-releases included) —
        what *Choose Version* offers."""
        if not entry.repo_url or entry.source == "local" or is_direct_archive(entry.repo_url):
            raise PluginInstallError(f"{entry.name} has no repository to choose a version from")
        use_git = entry.source == "git" and await self.git_available()
        try:
            tags = await self.repo_tags(entry.repo_url, use_git=use_git)
        except GitError as e:
            raise PluginInstallError(f"cannot read {entry.repo_url}: {_short(e)}") from None
        return version_tags(tags, entry.tag_prefix)

    # -- install / update --------------------------------------------------------------------
    async def install(
        self,
        url: str,
        *,
        ref: str | None = None,
        kind: RefKind | None = None,
        subdir: str = "",
        tag_prefix: str | None = None,
        expected_name: str | None = None,
        replace_existing: bool = False,
    ) -> InstallResult:
        """Install the plugin at ``url`` (git URL, local path, or a ``.zip`` URL); with
        ``subdir`` the plugin in that folder of a monorepo, versioned by tags
        ``<tag_prefix><version>`` (default prefix: the folder's name + ``/``)."""
        url = url.strip()
        if not url:
            raise PluginInstallError("no URL given")
        prefix = default_prefix(subdir) if tag_prefix is None else tag_prefix
        src = _Source(url, subdir, prefix)
        await self._blocking(cleanup_staging, self.plugins_dir)
        if is_direct_archive(url):
            return await self._install_zip(
                src, url, "", "", expected_name=expected_name, replace_existing=replace_existing
            )
        use_git = await self.git_available()
        if not use_git and hosted_repo(url) is None:
            raise PluginInstallError(
                "git was not found (setting git.path / PATH) and the URL is not a GitHub / "
                "GitLab repository or a .zip archive"
            )
        try:
            ref, kind = await self.resolve_ref(url, ref, kind, use_git=use_git, tag_prefix=prefix)
        except GitError as e:
            raise PluginInstallError(f"cannot read {url}: {_short(e)}") from None
        if not use_git:
            zurl = archive_url(url, ref, kind)
            assert zurl is not None
            return await self._install_zip(
                src, zurl, ref, kind, expected_name=expected_name, replace_existing=replace_existing
            )
        staging = _staging(self.plugins_dir)
        try:
            commit = await self._clone(src, ref, staging)
            manifest, forbidden = await self._finish(
                staging, expected_name, replace_existing, subdir
            )
        except BaseException:
            await self._blocking(force_rmtree, staging)
            raise
        if subdir:  # the plugin's folder moved up; the rest of the clone goes
            await self._blocking(force_rmtree, staging)
        entry = InstalledPlugin(
            manifest.name,
            repo_url=url,
            ref=ref,
            ref_kind=kind,
            version=manifest.version,
            enabled=True,
            source="git",
            installed=_now(),
            subdir=subdir,
            tag_prefix=prefix,
            commit=commit,
        )
        return InstallResult(entry, manifest, _warnings(manifest, forbidden))

    async def _clone(self, src: _Source, ref: str, staging: Path) -> str:
        """Clone ``ref`` into ``staging`` (only the plugin's folder of a monorepo: a blobless
        shallow clone + sparse checkout); the commit it is at."""
        sparse = ["--filter=blob:none", "--no-checkout"] if src.subdir else []
        try:
            await self.runner.run(
                [
                    "-c",
                    "advice.detachedHead=false",
                    "clone",
                    "--quiet",
                    *sparse,
                    "--depth",
                    "1",
                    "--branch",
                    ref,
                    "--",
                    src.url,
                    str(staging),
                ],
                cwd=None,
                write=True,
                timeout=NETWORK_TIMEOUT,
            )
            if src.subdir:
                await self.runner.run(
                    ["sparse-checkout", "set", "--no-cone", f"/{src.subdir}/"],
                    cwd=staging,
                    write=True,
                )
                await self.runner.run(
                    ["checkout", "--quiet"], cwd=staging, write=True, timeout=NETWORK_TIMEOUT
                )
        except GitError as e:
            raise PluginInstallError(f"git clone of {ref} failed: {_short(e)}") from None
        try:
            out = await self.runner.run(["rev-parse", "HEAD"], cwd=staging)
        except GitError:
            return ""
        return out.text.strip()

    async def _finish(
        self, staging: Path, expected_name: str | None, replace_existing: bool, subdir: str = ""
    ) -> tuple[Manifest, list[ForbiddenImport]]:
        try:
            return await self._blocking(
                lambda: _finish(
                    staging,
                    self.plugins_dir,
                    editor_version=self.editor_version,
                    expected_name=expected_name,
                    replace_existing=replace_existing,
                    subdir=subdir,
                )
            )
        except ManifestError as e:
            raise PluginInstallError("invalid plugin: " + "; ".join(e.problems)) from None

    async def _install_zip(
        self,
        src: _Source,
        zurl: str,
        ref: str,
        kind: RefKind,
        *,
        expected_name: str | None,
        replace_existing: bool,
    ) -> InstallResult:
        try:
            data = await self._blocking(self.fetch, zurl)
        except PluginInstallError:
            raise
        except Exception as e:
            raise PluginInstallError(f"download of {zurl} failed: {e}") from None
        staging = _staging(self.plugins_dir)
        try:
            await self._blocking(unpack_zip, data, staging)
            manifest, forbidden = await self._finish(
                staging, expected_name, replace_existing, src.subdir
            )
        except BaseException:
            await self._blocking(force_rmtree, staging)
            raise
        if src.subdir:
            await self._blocking(force_rmtree, staging)
        entry = InstalledPlugin(
            manifest.name,
            repo_url=src.url,
            ref=ref,
            ref_kind=kind,
            version=manifest.version,
            enabled=True,
            source="zip",
            installed=_now(),
            subdir=src.subdir,
            tag_prefix=src.tag_prefix,
        )
        return InstallResult(entry, manifest, _warnings(manifest, forbidden))

    async def update(
        self,
        entry: InstalledPlugin,
        to_ref: str | None = None,
        *,
        kind: RefKind | None = None,
        pinned: bool | None = None,
    ) -> InstallResult:
        """Move ``entry`` to ``to_ref`` (default: the newest tag / the branch's tip) — a
        fresh staging install swapped in only when it is valid. ``kind``: what ``to_ref``
        is (default: the entry's kind); ``pinned``: the new record's pin (default: kept)."""
        if not entry.repo_url:
            raise PluginInstallError(f"{entry.name} was installed by hand; it has no source URL")
        kind = kind or entry.ref_kind or "tag"
        ref = to_ref or (entry.ref if kind == "branch" else None)
        result = await self.install(
            entry.repo_url,
            ref=ref,
            kind=kind,
            subdir=entry.subdir,
            tag_prefix=entry.tag_prefix,
            expected_name=entry.name,
            replace_existing=True,
        )
        keep_pin = entry.pinned if pinned is None else pinned
        return replace(result, entry=replace(result.entry, enabled=entry.enabled, pinned=keep_pin))

    # -- update check ------------------------------------------------------------------------
    async def check(self, entry: InstalledPlugin) -> UpdateInfo | None:
        """An available update of ``entry`` (None: up to date / nothing to compare)."""
        if not entry.repo_url or entry.source == "local" or is_direct_archive(entry.repo_url):
            return None
        if entry.ref_kind == "branch":
            if entry.source != "git":
                return None
            remote = await self.remote_branch_commit(entry.repo_url, entry.ref)
            local = entry.commit or await self.local_commit(entry.name)
            if remote and local and remote != local:
                return UpdateInfo(
                    entry.name,
                    local[:10],
                    remote[:10],
                    "branch",
                    changelog=changelog_url(entry.repo_url, entry.subdir, entry.ref),
                )
            return None
        prefix = entry.tag_prefix
        current = tag_version(entry.ref, prefix)
        if current is None:
            return None
        use_git = entry.source == "git" and await self.git_available()
        tags = await self.repo_tags(entry.repo_url, use_git=use_git)
        best = newest_tag(tags, prefix, include_prerelease=current.is_prerelease)
        if best is not None and is_newer_tag(best, entry.ref, prefix):
            return UpdateInfo(
                entry.name,
                entry.ref,
                best,
                "tag",
                tag_prefix=prefix,
                changelog=changelog_url(entry.repo_url, entry.subdir, best),
            )
        return None

    async def check_all(
        self, entries: list[InstalledPlugin]
    ) -> tuple[list[UpdateInfo], list[tuple[str, str]]]:
        """``(updates, errors)`` for every entry; one failing remote never stops the rest."""

        async def one(e: InstalledPlugin) -> UpdateInfo | BaseException | None:
            try:
                return await self.check(e)
            except Exception as exc:
                return exc

        results = await asyncio.gather(*(one(e) for e in entries))
        updates: list[UpdateInfo] = []
        errors: list[tuple[str, str]] = []
        for e, r in zip(entries, results, strict=True):
            if isinstance(r, BaseException):
                errors.append((e.name, _short(r)))
            elif r is not None:
                updates.append(r)
        return updates, errors

    async def local_commit(self, name: str) -> str | None:
        try:
            out = await self.runner.run(["rev-parse", "HEAD"], cwd=self.plugins_dir / name)
        except GitError, OSError:
            return None
        return out.text.strip() or None

    # -- removal -----------------------------------------------------------------------------
    async def remove(self, name: str, *, to_trash: Callable[[Path], None] | None) -> None:
        """Delete ``plugins/<name>`` — to the Recycle Bin with ``to_trash`` (falls back to
        deleting it when that fails, e.g. no Recycle Bin on the drive)."""
        path = self.plugins_dir / name
        if not path.exists():
            return

        def work() -> None:
            if to_trash is not None:
                try:
                    to_trash(path)
                    if not path.exists():
                        return
                except OSError as e:
                    log.warning("moving %s to the Recycle Bin failed: %s", path, e)
            force_rmtree(path)

        await self._blocking(work)


def _short(exc: BaseException) -> str:
    text = str(exc).strip()
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if not lines:
        return type(exc).__name__
    # git errors: the "fatal: …" line is the useful one
    for ln in lines:
        if ln.lstrip().startswith(("fatal:", "error:")):
            return ln.strip()
    return lines[0] if len(lines) == 1 else " ".join(lines[:3])
