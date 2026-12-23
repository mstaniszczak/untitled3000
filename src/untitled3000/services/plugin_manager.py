r"""Plugin manager service: install / update / check / remove user plugins (ARCHITECTURE §10).

Git is the mechanism, there is no marketplace:

* **install** — ``git clone --depth 1 --branch <ref>`` into a staging folder inside
  ``<user data>/plugins/``; ``ref`` = the **newest semver tag** by default (``v1.2.3`` /
  ``1.2.3``, pre-releases skipped), an explicit tag or branch only when asked for — never
  the moving HEAD of the default branch. Without git: the tag / branch **zip archive** of a
  GitHub / GitLab repository (or a direct ``….zip`` URL) is downloaded (``https://`` only,
  :func:`default_fetch`; a ``file:`` archive is read from disk) and unpacked (size and
  entry limits, :func:`unpack_zip`). The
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
import hashlib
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
from collections.abc import Callable, Collection
from dataclasses import dataclass, replace
from http.client import HTTPMessage
from pathlib import Path, PurePosixPath
from typing import IO

from untitled3000.core.plugin_env import requirement_modules
from untitled3000.core.plugin_imports import ForbiddenImport, scan_plugin
from untitled3000.core.plugin_manifest import Manifest, ManifestError, validate_plugin_dir
from untitled3000.core.plugin_permissions import not_accepted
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
from untitled3000.services.git.runner import DEFAULT_TIMEOUT, NETWORK_TIMEOUT, GitOutput

log = logging.getLogger(__name__)

STAGING_PREFIX = ".staging-"
OLD_PREFIX = ".old-"
MAX_ARCHIVE_BYTES = 50 * 1024 * 1024  # a downloaded / local archive
MAX_UNPACKED_BYTES = 200 * 1024 * 1024  # all files of an archive, unpacked
MAX_ARCHIVE_ENTRIES = 20_000  # entries (files and folders) of an archive
HTTP_TIMEOUT = 60.0
API_PAGE_SIZE = 100  # tags per page of the GitHub / GitLab API
API_PAGES = 10  # pages read at most (1000 tags)
_CHUNK = 1024 * 1024


class PluginInstallError(Exception):
    """An install / update failed; ``str()`` is a readable reason for the UI."""


class CodeChanged(PluginInstallError):
    """The recorded ref now holds other code than the install recorded (a moved tag, a
    replaced archive). Nothing was installed; installing again with
    ``expect=(ref, new)`` accepts the new code."""

    def __init__(self, url: str, ref: str, old: str, new: str) -> None:
        self.url, self.ref, self.old, self.new = url, ref, old, new
        what = f"the tag {ref}" if ref else "the archive"
        super().__init__(
            f"{what} of {url} now holds different code: {short_digest(old)} → "
            f"{short_digest(new)} (it was moved or replaced since it was installed)"
        )


class PermissionsNeeded(PluginInstallError):
    """The plugin asks for permissions (``plugin.json`` ``"permissions"``, API 1.6.0) the
    user has not accepted for it. Nothing was installed / replaced; installing again with
    ``permissions`` including them (and ``expect=(ref, digest)``: the very code that was
    looked at, when it is a tag) accepts them."""

    def __init__(
        self, name: str, version: str, permissions: tuple[str, ...], ref: str = "", digest: str = ""
    ) -> None:
        self.name, self.version, self.permissions = name, version, permissions
        self.ref, self.digest = ref, digest
        super().__init__(
            f"{name} {version} asks for the permission {', '.join(permissions)}, not accepted"
        )

    @property
    def expect(self) -> tuple[str, str] | None:
        return (self.ref, self.digest) if self.ref and self.digest else None


def short_digest(digest: str) -> str:
    """``0123456789`` of a commit, ``sha256:0123456789`` of a tree hash (display)."""
    kind, sep, value = digest.partition(":")
    return f"{kind}:{value[:10]}" if sep else digest[:10]


def tree_hash(folder: Path) -> str:
    """``sha256:<hex>`` of the files under ``folder`` (blocking): their relative paths
    and contents, in sorted order — what a zip install records instead of a commit."""
    h = hashlib.sha256()
    files = sorted((p.relative_to(folder).as_posix(), p) for p in folder.rglob("*") if p.is_file())
    for rel, path in files:
        data = path.read_bytes()
        h.update(f"{rel}\0{len(data)}\0".encode())
        h.update(data)
    return f"sha256:{h.hexdigest()}"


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


def is_local_archive(url: str) -> bool:
    """``url`` is a ``file:`` URI (an archive the user chose on their own disk)."""
    return url.strip().lower().startswith("file:")


def _too_big() -> PluginInstallError:
    return PluginInstallError(f"archive larger than {MAX_ARCHIVE_BYTES // 2**20} MB")


class _HttpsOnlyRedirects(urllib.request.HTTPRedirectHandler):
    """Follow a redirect only to another ``https://`` address (never down to ``http``)."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: HTTPMessage,
        newurl: str,
    ) -> urllib.request.Request | None:
        if urllib.parse.urlsplit(newurl).scheme.lower() != "https":
            raise PluginInstallError(f"refused a redirect to a non-HTTPS address: {newurl}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def default_fetch(url: str) -> bytes:
    """Download ``url`` — ``https://`` only, redirects only to ``https://`` too; refuses
    more than :data:`MAX_ARCHIVE_BYTES`."""
    if urllib.parse.urlsplit(url).scheme.lower() != "https":
        raise PluginInstallError(f"only https:// downloads are allowed: {url}")
    req = urllib.request.Request(url, headers={"User-Agent": "untitled3000-plugin-manager"})
    opener = urllib.request.build_opener(_HttpsOnlyRedirects)
    with opener.open(req, timeout=HTTP_TIMEOUT) as resp:
        data = resp.read(MAX_ARCHIVE_BYTES + 1)
    if len(data) > MAX_ARCHIVE_BYTES:
        raise _too_big()
    return data


def read_local_archive(url: str) -> bytes:
    """The bytes of a ``file:`` archive (blocking); refuses more than
    :data:`MAX_ARCHIVE_BYTES`."""
    parts = urllib.parse.urlsplit(url.strip())
    if parts.netloc not in ("", "localhost"):
        raise PluginInstallError(f"not a local file: {url}")
    path = Path(urllib.request.url2pathname(parts.path))
    try:
        with open(path, "rb") as f:
            data = f.read(MAX_ARCHIVE_BYTES + 1)
    except OSError as e:
        raise PluginInstallError(f"cannot read {path}: {e.strerror or e}") from None
    if len(data) > MAX_ARCHIVE_BYTES:
        raise _too_big()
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


def cleanup_staging(plugins_dir: Path, keep: frozenset[str] = frozenset()) -> None:
    """Remove leftovers of an interrupted install / update (editor killed meanwhile) —
    never the folders in ``keep`` (names of installs still under way)."""
    try:
        children = list(plugins_dir.iterdir())
    except OSError:
        return
    for p in children:
        if p.name in keep:
            continue
        if p.is_dir() and p.name.startswith((STAGING_PREFIX, OLD_PREFIX)):
            with contextlib.suppress(OSError):
                force_rmtree(p)


def _staging(plugins_dir: Path, active: set[str] | None = None) -> Path:
    """A new staging folder's path; its name and the name of the ``.old-`` folder the
    swap may make (:func:`_old_of`) go into ``active`` while the operation runs."""
    plugins_dir.mkdir(parents=True, exist_ok=True)
    path = plugins_dir / f"{STAGING_PREFIX}{secrets.token_hex(4)}"
    if active is not None:
        active |= {path.name, _old_of(path).name}
    return path


def _old_of(staging: Path) -> Path:
    """Where the replaced plugin folder waits during the swap of ``staging`` (same token)."""
    return staging.with_name(OLD_PREFIX + staging.name.removeprefix(STAGING_PREFIX))


def unpack_zip(data: bytes, dest: Path) -> None:
    """Unpack an archive into ``dest``; a single top folder (``repo-1.2.3/``, as GitHub /
    GitLab archives have) is stripped. Paths escaping ``dest`` are refused, and so are
    archives of more than :data:`MAX_ARCHIVE_ENTRIES` entries or
    :data:`MAX_UNPACKED_BYTES` unpacked (the declared sizes are checked first, the bytes
    really written while copying)."""
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as e:
        raise PluginInstallError(f"not a zip archive: {e}") from None
    infos = zf.infolist()
    if len(infos) > MAX_ARCHIVE_ENTRIES:
        raise PluginInstallError(f"the archive has more than {MAX_ARCHIVE_ENTRIES} entries")
    too_big = f"the archive unpacks to more than {MAX_UNPACKED_BYTES // 2**20} MB"
    if sum(i.file_size for i in infos) > MAX_UNPACKED_BYTES:
        raise PluginInstallError(too_big)
    names = [n for n in zf.namelist() if n and not n.endswith("/")]
    if not names:
        raise PluginInstallError("the archive is empty")
    tops = {PurePosixPath(n).parts[0] for n in zf.namelist() if n}
    strip = len(tops) == 1 and not any(len(PurePosixPath(n).parts) == 1 for n in names)
    dest.mkdir(parents=True, exist_ok=True)
    root = dest.resolve()
    budget = MAX_UNPACKED_BYTES
    for info in infos:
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
            while chunk := src.read(min(_CHUNK, budget + 1)):
                budget -= len(chunk)
                if budget < 0:  # the header lied about the size
                    raise PluginInstallError(too_big)
                out.write(chunk)


def _finish(
    staging: Path,
    plugins_dir: Path,
    *,
    editor_version: str,
    expected_name: str | None,
    replace_existing: bool,
    subdir: str = "",
    permissions: Collection[str] = (),
) -> tuple[Manifest, list[ForbiddenImport]]:
    """Validate the plugin in ``staging`` (or its folder ``subdir``) and move it to
    ``plugins/<name>`` (blocking). With ``subdir`` only that folder moves (up); the rest of
    ``staging`` is left for the caller to delete. A manifest asking for a permission not in
    ``permissions`` raises :class:`PermissionsNeeded` before anything moves."""
    source = staging.joinpath(*PurePosixPath(subdir).parts) if subdir else staging
    if not source.is_dir():
        raise PluginInstallError(f"the repository has no folder {subdir!r}")
    manifest = validate_plugin_dir(
        source, editor_version=editor_version, expected_name=expected_name
    )
    missing = not_accepted(manifest.permissions, permissions)
    if missing:
        raise PermissionsNeeded(manifest.name, manifest.version, missing)
    if subdir and manifest.name != source.name:
        raise PluginInstallError(
            f"the folder {subdir!r} must be named after its plugin {manifest.name!r}"
        )
    forbidden = scan_plugin(
        source,
        own=requirement_modules(manifest.requires),
        skip=[b.package for b in manifest.backends],
    )
    old = _old_of(staging)
    staging = source
    final = plugins_dir / manifest.name
    if final.exists():
        if not replace_existing:
            raise PluginInstallError(
                f"a plugin named {manifest.name!r} is already installed "
                f"(uninstall it first, or update it)"
            )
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
        # staging / old folders of operations under way: cleanup_staging leaves them alone
        # (Update all runs several installs at once)
        self._active: set[str] = set()

    async def _blocking[T](self, fn: Callable[..., T], *args: object) -> T:
        return await asyncio.get_running_loop().run_in_executor(None, fn, *args)

    async def _git(
        self,
        args: list[str],
        *,
        cwd: Path | None = None,
        write: bool = False,
        timeout: float | None = None,
    ) -> GitOutput:
        """Run git for the manager. Never in the editor's current folder (whose
        ``.git/config`` could name programs): ``cwd`` None = the plugins folder itself, for
        commands that need no repository (``ls-remote``, ``clone``). Git never looks for a
        repository above the plugins folder (``GIT_CEILING_DIRECTORIES``), and the folder
        is the editor's own (``own``: no trust check). The executable is the runner's
        absolute path (``core.programs.which`` / ``git.path``)."""
        if cwd is None:
            await self._blocking(lambda: self.plugins_dir.mkdir(parents=True, exist_ok=True))
            where, ceiling = self.plugins_dir, self.plugins_dir.parent
        else:
            where, ceiling = cwd, self.plugins_dir
        return await self.runner.run(
            args,
            cwd=where,
            write=write,
            timeout=timeout if timeout is not None else DEFAULT_TIMEOUT,
            env={"GIT_CEILING_DIRECTORIES": os.fspath(ceiling)},
            own=True,
        )

    async def git_available(self) -> bool:
        try:
            self.runner.executable()
        except GitNotFound:
            return False
        return True

    # -- remote queries ----------------------------------------------------------------------
    async def remote_tags(self, url: str) -> list[str]:
        """Tag names of the remote repository (``git ls-remote --tags``)."""
        out = await self._git(["ls-remote", "--tags", "--refs", "--", url], timeout=NETWORK_TIMEOUT)
        tags = []
        for line in out.text.splitlines():
            _, _, ref = line.partition("\t")
            if ref.startswith("refs/tags/"):
                tags.append(ref.removeprefix("refs/tags/"))
        return tags

    async def remote_branch_commit(self, url: str, branch: str) -> str | None:
        out = await self._git(
            ["ls-remote", "--heads", "--", url, f"refs/heads/{branch}"], timeout=NETWORK_TIMEOUT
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
            except (ValueError, RecursionError) as e:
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
        expect: tuple[str, str] | None = None,
        permissions: Collection[str] = (),
    ) -> InstallResult:
        """Install the plugin at ``url`` (git URL, local path, or a ``.zip`` URL); with
        ``subdir`` the plugin in that folder of a monorepo, versioned by tags
        ``<tag_prefix><version>`` (default prefix: the folder's name + ``/``).

        ``expect = (ref, digest)``: the code ``ref`` held when it was installed — a commit
        (git) or a :func:`tree_hash` (zip). When the install resolves to that ref and the
        code differs, :class:`CodeChanged` is raised before anything is installed (a branch
        moves by design and is never checked; a digest of the other kind cannot be
        compared).

        ``permissions``: what the user accepted (API 1.6.0). A manifest asking for more
        raises :class:`PermissionsNeeded` before anything is installed; the new record
        lists the manifest's permissions (all accepted then)."""
        url = url.strip()
        if not url:
            raise PluginInstallError("no URL given")
        prefix = default_prefix(subdir) if tag_prefix is None else tag_prefix
        src = _Source(url, subdir, prefix)
        await self._blocking(cleanup_staging, self.plugins_dir, frozenset(self._active))
        if is_direct_archive(url):
            return await self._install_zip(
                src,
                url,
                "",
                "",
                expected_name=expected_name,
                replace_existing=replace_existing,
                expect=expect,
                permissions=permissions,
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
                src,
                zurl,
                ref,
                kind,
                expected_name=expected_name,
                replace_existing=replace_existing,
                expect=expect,
                permissions=permissions,
            )
        staging = _staging(self.plugins_dir, self._active)
        commit = ""
        try:
            commit = await self._clone(src, ref, staging)
            _check_expected(url, ref, kind, commit, expect)
            manifest, forbidden = await self._finish(
                staging, expected_name, replace_existing, subdir, permissions
            )
        except PermissionsNeeded as e:
            if kind == "tag":
                e.ref, e.digest = ref, commit
            await self._blocking(force_rmtree, staging)
            raise
        except BaseException:
            await self._blocking(force_rmtree, staging)
            raise
        finally:
            self._active -= {staging.name, _old_of(staging).name}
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
            permissions=manifest.permissions,
        )
        return InstallResult(entry, manifest, _warnings(manifest, forbidden))

    async def _clone(self, src: _Source, ref: str, staging: Path) -> str:
        """Clone ``ref`` into ``staging`` (only the plugin's folder of a monorepo: a blobless
        shallow clone + sparse checkout); the commit it is at."""
        sparse = ["--filter=blob:none", "--no-checkout"] if src.subdir else []
        try:
            await self._git(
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
                write=True,
                timeout=NETWORK_TIMEOUT,
            )
            if src.subdir:
                await self._git(
                    ["sparse-checkout", "set", "--no-cone", f"/{src.subdir}/"],
                    cwd=staging,
                    write=True,
                )
                await self._git(
                    ["checkout", "--quiet"], cwd=staging, write=True, timeout=NETWORK_TIMEOUT
                )
        except GitError as e:
            raise PluginInstallError(f"git clone of {ref} failed: {_short(e)}") from None
        try:
            out = await self._git(["rev-parse", "HEAD"], cwd=staging)
        except GitError:
            return ""
        return out.text.strip()

    async def _finish(
        self,
        staging: Path,
        expected_name: str | None,
        replace_existing: bool,
        subdir: str = "",
        permissions: Collection[str] = (),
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
                    permissions=permissions,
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
        expect: tuple[str, str] | None = None,
        permissions: Collection[str] = (),
    ) -> InstallResult:
        read = read_local_archive if is_local_archive(zurl) else self.fetch
        try:
            data = await self._blocking(read, zurl)
        except PluginInstallError:
            raise
        except Exception as e:
            raise PluginInstallError(f"download of {zurl} failed: {e}") from None
        staging = _staging(self.plugins_dir, self._active)
        tree = ""
        try:
            await self._blocking(unpack_zip, data, staging)
            folder = staging.joinpath(*PurePosixPath(src.subdir).parts)
            tree = await self._blocking(tree_hash, folder) if folder.is_dir() else ""
            _check_expected(src.url, ref, kind, tree, expect)
            manifest, forbidden = await self._finish(
                staging, expected_name, replace_existing, src.subdir, permissions
            )
        except PermissionsNeeded as e:
            if kind == "tag":
                e.ref, e.digest = ref, tree
            await self._blocking(force_rmtree, staging)
            raise
        except BaseException:
            await self._blocking(force_rmtree, staging)
            raise
        finally:
            self._active -= {staging.name, _old_of(staging).name}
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
            tree=tree,
            permissions=manifest.permissions,
        )
        return InstallResult(entry, manifest, _warnings(manifest, forbidden))

    async def update(
        self,
        entry: InstalledPlugin,
        to_ref: str | None = None,
        *,
        kind: RefKind | None = None,
        pinned: bool | None = None,
        expect: tuple[str, str] | None = None,
        permissions: Collection[str] | None = None,
    ) -> InstallResult:
        """Move ``entry`` to ``to_ref`` (default: the newest tag / the branch's tip) — a
        fresh staging install swapped in only when it is valid. ``kind``: what ``to_ref``
        is (default: the entry's kind); ``pinned``: the new record's pin (default: kept).
        Installing the entry's own tag again checks its recorded code (:func:`recorded`;
        ``expect`` overrides it: the user accepted new code). ``permissions``: what the user
        accepted (default: what the entry records) — a version asking for more raises
        :class:`PermissionsNeeded` before the old one is replaced."""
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
            expect=expect if expect is not None else recorded(entry),
            permissions=entry.permissions if permissions is None else permissions,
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
            out = await self._git(["rev-parse", "HEAD"], cwd=self.plugins_dir / name)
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


def recorded(entry: InstalledPlugin) -> tuple[str, str] | None:
    """``(ref, digest)`` of the code ``entry`` was installed from (``install``'s
    ``expect``); None when nothing was recorded or the ref is a branch (it moves)."""
    digest = entry.commit if entry.source == "git" else entry.tree
    if not digest or entry.ref_kind == "branch":
        return None
    return entry.ref, digest


def _check_expected(
    url: str, ref: str, kind: RefKind, digest: str, expect: tuple[str, str] | None
) -> None:
    if expect is None or kind == "branch" or not digest:
        return
    want_ref, want = expect
    if want_ref != ref or want.startswith("sha256:") != digest.startswith("sha256:"):
        return  # another ref (an update), or a commit vs a tree hash: nothing to compare
    if want != digest:
        raise CodeChanged(url, ref, want, digest)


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
