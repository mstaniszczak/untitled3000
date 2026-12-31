"""Install micropython-lib packages (mip) into ``lib/`` of the sync root, on this computer.

Like ``mpremote mip install``, but host-side: the files are written to
``<sync root>/lib/<path>`` and the normal sync (``micropython.sync``) uploads them, so the
board needs no network. What was installed is recorded in ``.untitled/project.json``
(``"micropython": {"packages": [{name, version, source, files: {path: sha256}, mpy}]}``);
``restore`` installs that list again and checks every file against its recorded hash.

Rules (see ``core/mpy_packages.py`` for the format side):

* **https only** — a plain ``http://`` URL, also as a redirect target, is refused.
* **Caps**: per file / per package / per install, per JSON document, per index; a total
  time per request on top of the socket timeout.
* **Hashes**: a file of the index must match the sha256 prefix the package.json publishes
  (content-addressed); files from ``github:`` / URL sources have no published hash, so the
  sha256 of what was installed is recorded and enforced on restore.
* **Paths**: every target is under ``lib/`` (checked twice: the path text, then the resolved
  location, which also catches a symlink that leads out); nothing is written outside it.
* **Nothing is overwritten that the editor does not own**: a file that exists, differs from
  the new content and is not the recorded file of the same package makes the install fail
  before anything is written; ``remove`` deletes only unchanged files and reports the rest.
* Nothing runs by itself: every operation is a user command (a project from an untrusted
  folder only lists its recorded packages until the user asks).

The HTTP layer is injectable (:class:`Http`); tests use a fake. All blocking work runs in a
worker thread, the API is coroutines for the ``AsyncRuntime`` loop.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import http.client
import json
import logging
import os
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from untitled3000.core import mpy_packages as mp
from untitled3000.core.jsonstore import atomic_write_bytes
from untitled3000.core.mpy_packages import (
    IndexEntry,
    PackageError,
    PackageNotFound,
    PackageRecord,
    PackageSpec,
    Plan,
)
from untitled3000.services.micropython.errors import MpyError
from untitled3000.services.net import https_context

log = logging.getLogger(__name__)

MAX_FILE_BYTES = 1024 * 1024
MAX_PACKAGE_BYTES = 4 * 1024 * 1024
MAX_TOTAL_BYTES = 16 * 1024 * 1024
MAX_JSON_BYTES = 256 * 1024
MAX_INDEX_BYTES = 4 * 1024 * 1024
SOCKET_TIMEOUT_S = 15.0
REQUEST_DEADLINE_S = 60.0
MAX_REDIRECTS = 5
USER_AGENT = "Untitled3000-mip"
PROJECT_FILE = (".untitled", "project.json")


class MipError(MpyError):
    """A package could not be installed / removed (the message says why)."""


# == HTTP =====================================================================================
class Http(Protocol):
    """Blocking GET of an https URL (the service runs it in a worker thread). Raises
    :class:`~untitled3000.core.mpy_packages.PackageNotFound` for a 404 and
    :class:`MipError` for everything else that is not a body of at most ``max_bytes``."""

    def get(self, url: str, *, max_bytes: int, cancel: threading.Event) -> bytes: ...


class _HttpsOnlyRedirects(urllib.request.HTTPRedirectHandler):
    max_redirections = MAX_REDIRECTS

    def redirect_request(
        self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str
    ) -> Any:
        if not newurl.lower().startswith("https://"):
            raise MipError(f"{req.full_url} redirects to a URL that is not https: {newurl}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class UrllibHttp:
    """The real HTTP layer: https only (also after redirects), size cap, timeouts."""

    def __init__(self) -> None:
        self._opener: urllib.request.OpenerDirector | None = None

    def _build(self) -> urllib.request.OpenerDirector:
        if self._opener is None:
            opener = urllib.request.OpenerDirector()
            for h in (
                urllib.request.ProxyHandler(),  # system / environment proxies
                urllib.request.HTTPSHandler(context=https_context()),
                _HttpsOnlyRedirects(),
                urllib.request.HTTPDefaultErrorHandler(),
                urllib.request.HTTPErrorProcessor(),
                urllib.request.UnknownHandler(),
            ):
                opener.add_handler(h)
            self._opener = opener
        return self._opener

    def get(self, url: str, *, max_bytes: int, cancel: threading.Event) -> bytes:
        if not url.lower().startswith("https://"):
            raise MipError(f"{url}: only https is allowed")
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT}, method="GET")
        deadline = time.monotonic() + REQUEST_DEADLINE_S
        try:
            with self._build().open(req, timeout=SOCKET_TIMEOUT_S) as resp:
                return read_body(url, resp, max_bytes, cancel, deadline)
        except urllib.error.HTTPError as e:
            e.close()
            if e.code == 404:
                raise PackageNotFound(f"not found: {url}") from e
            raise MipError(f"{url}: HTTP {e.code} {e.reason}") from e
        except urllib.error.URLError as e:
            raise MipError(f"{url}: {e.reason}") from e
        except TimeoutError as e:
            raise MipError(f"{url}: timed out") from e
        except http.client.HTTPException as e:  # IncompleteRead, BadStatusLine, InvalidURL ...
            raise MipError(f"{url}: {type(e).__name__}: {e}") from e
        except OSError as e:
            raise MipError(f"{url}: {e.strerror or e}") from e
        except ValueError as e:  # a URL that does not parse (bad port ...)
            raise MipError(f"{url}: {e}") from e


def read_body(
    url: str, resp: Any, max_bytes: int, cancel: threading.Event, deadline: float
) -> bytes:
    """The body of ``resp`` (``.headers``, ``.read(n)``): refuses a ``Content-Length`` over
    ``max_bytes``, stops at ``max_bytes`` while streaming, at ``cancel`` and at ``deadline``
    (a ``time.monotonic()`` value)."""
    length = resp.headers.get("Content-Length")
    if length and length.isdigit() and int(length) > max_bytes:
        raise MipError(f"{url}: larger than {max_bytes} bytes")
    chunks: list[bytes] = []
    got = 0
    while True:
        if cancel.is_set():
            raise MipError("cancelled")
        if time.monotonic() > deadline:
            raise MipError(f"{url}: too slow")
        chunk = resp.read(64 * 1024)
        if not chunk:
            return b"".join(chunks)
        got += len(chunk)
        if got > max_bytes:
            raise MipError(f"{url}: larger than {max_bytes} bytes")
        chunks.append(chunk)


# == results ==================================================================================
@dataclass(slots=True)
class InstallResult:
    records: list[PackageRecord] = field(default_factory=list)  # the packages now recorded
    written: list[str] = field(default_factory=list)  # paths in lib/ that were written
    unchanged: list[str] = field(default_factory=list)  # already there with the same content
    removed: list[str] = field(default_factory=list)  # files of an older version taken away
    kept: list[str] = field(default_factory=list)  # old files left alone (changed / shared)


@dataclass(slots=True)
class RemoveResult:
    removed: list[str] = field(default_factory=list)
    kept: list[str] = field(default_factory=list)  # changed since the install, or shared
    missing: list[str] = field(default_factory=list)  # already gone
    unknown: list[str] = field(default_factory=list)  # names that are not installed


@dataclass(slots=True)
class PackageStatus:
    """A recorded package and how its files in ``lib/`` look now."""

    record: PackageRecord
    modified: list[str] = field(default_factory=list)  # there, but not what was installed
    missing: list[str] = field(default_factory=list)


@dataclass(slots=True)
class IndexCache:
    """The index, fetched once per session and index URL (a failure is not cached)."""

    by_url: dict[str, dict[str, IndexEntry]] = field(default_factory=dict)


_SHARED_CACHE = IndexCache()


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def project_file(root: Path) -> Path:
    return root.joinpath(*PROJECT_FILE)


def lib_dir(sync_root: Path) -> Path:
    """``lib/`` under the local sync root: where packages go."""
    return sync_root / mp.LIB_DIR


# == the service ==============================================================================
class Mip:
    """Install / remove / restore packages of one project. ``index`` = the package index
    (``micropython.mip_index``); ``http`` is injectable for tests."""

    def __init__(
        self,
        *,
        http: Http | None = None,
        index: str = mp.DEFAULT_INDEX,
        cache: IndexCache | None = None,
    ) -> None:
        # checked when an operation needs it: remove / list / restore of recorded packages
        # work with a bad ``micropython.mip_index``
        self.index = index.strip().rstrip("/")
        self.http: Http = http or UrllibHttp()
        self.cache = cache if cache is not None else _SHARED_CACHE

    def index_url(self) -> str:
        """The package index URL (https only); :class:`MipError` when the setting is bad."""
        try:
            return mp.check_index_url(self.index)
        except PackageError as e:
            raise MipError(f"micropython.mip_index: {e}") from e

    # ---------------------------------------------------------------- the index

    async def index_entries(self) -> dict[str, IndexEntry]:
        """``index.json`` as name → entry, fetched once per session."""
        index = self.index_url()
        hit = self.cache.by_url.get(index)
        if hit is not None:
            return hit
        cancel = threading.Event()
        try:
            raw = await asyncio.to_thread(
                self.http.get, f"{index}/index.json", max_bytes=MAX_INDEX_BYTES, cancel=cancel
            )
            entries = mp.parse_index(_loads(raw, "the package index"))
        except PackageNotFound as e:
            raise MipError(f"the package index was not found at {index}") from e
        except PackageError as e:
            raise MipError(str(e)) from e
        except asyncio.CancelledError:
            cancel.set()
            raise
        self.cache.by_url[index] = entries
        return entries

    async def find_in_index(self, name: str) -> IndexEntry | None:
        """The index entry called ``name`` (``None``: not in the index). Cached; the one
        lookup the import check uses."""
        return (await self.index_entries()).get(name)

    async def search(self, query: str, limit: int = 50) -> list[IndexEntry]:
        return mp.search_index(await self.index_entries(), query, limit)

    # ---------------------------------------------------------------- install

    async def install(
        self,
        spec: PackageSpec | str,
        *,
        root: Path,
        sync_root: Path | None = None,
        mpy: int | None = None,
        no_mpy: bool = False,
        progress: Callable[[str], None] | None = None,
        target: str | None = None,
    ) -> InstallResult:
        """Install ``spec`` and its dependencies into ``lib/`` of ``sync_root`` (default:
        the project ``root``) and record them in the project's ``project.json``. ``mpy`` is
        the board's bytecode version (``None``: unknown → ``.py`` files). ``target``: the
        name of the project target whose package list is used (see :func:`_read_project`)."""
        try:
            parsed = mp.parse_spec(spec) if isinstance(spec, str) else spec
        except PackageError as e:
            raise MipError(str(e)) from e
        if parsed.kind == "index" and parsed.index is None:
            self.index_url()  # the setting matters here (not for restore / remove / list)
        return await self._run(
            root,
            lambda cancel: self._install_blocking(
                parsed, root, sync_root or root, mpy, no_mpy, None, progress, cancel, target
            ),
        )

    async def fetch_to(
        self,
        spec: PackageSpec | str,
        dest: Path,
        *,
        progress: Callable[[str], None] | None = None,
    ) -> list[str]:
        """Download ``spec`` and its dependencies as ``.py`` files into the folder ``dest``
        (``dest/<package path>``), for the host to use itself (the unix port's ``unittest``):
        nothing is recorded in a project and no project is touched. Same https-only, size,
        hash and path checks as an install. Returns the files written (relative to ``dest``)."""
        try:
            parsed = mp.parse_spec(spec) if isinstance(spec, str) else spec
        except PackageError as e:
            raise MipError(str(e)) from e
        if parsed.kind == "index" and parsed.index is None:
            self.index_url()
        cancel = threading.Event()

        def work() -> list[str]:
            say = progress or (lambda _t: None)
            say(f"Resolving {parsed.display_name}…")
            plan = mp.resolve(
                parsed,
                fetch_json=self._fetch_json(cancel),
                index=self.index,
                no_mpy=True,
            )
            blobs = self._download(plan, None, say, cancel)
            if cancel.is_set():
                raise MipError("cancelled")
            dest.mkdir(parents=True, exist_ok=True)
            real = Path(os.path.realpath(dest))
            written: list[str] = []
            for pkg in plan.packages:
                for f in pkg.files:
                    target = _safe_target(dest, real, f.path)
                    try:
                        atomic_write_bytes(target, blobs[(pkg.name, f.path)])
                    except OSError as e:
                        raise MipError(f"cannot write {target}: {e.strerror or e}") from e
                    written.append(f.path)
            return written

        try:
            return await asyncio.to_thread(work)
        except PackageError as e:
            raise MipError(str(e)) from e
        except asyncio.CancelledError:
            cancel.set()
            raise

    async def restore(
        self,
        *,
        root: Path,
        sync_root: Path | None = None,
        progress: Callable[[str], None] | None = None,
        target: str | None = None,
    ) -> InstallResult:
        """Install every recorded package again (missing files only) and verify each file
        against its recorded sha256. Nothing is written when one file differs."""
        return await self._run(
            root,
            lambda cancel: self._restore_blocking(
                root, sync_root or root, progress, cancel, target
            ),
        )

    async def remove(
        self,
        names: list[str],
        *,
        root: Path,
        sync_root: Path | None = None,
        target: str | None = None,
    ) -> RemoveResult:
        """Delete the files of the recorded packages ``names`` that are unchanged, drop the
        records; a changed file stays (and is reported)."""
        return await self._run(
            root, lambda _c: self._remove_blocking(names, root, sync_root or root, target)
        )

    async def list_packages(
        self, *, root: Path, target: str | None = None
    ) -> tuple[list[PackageRecord], list[str]]:
        """The recorded packages and the problems found in the list (entries skipped)."""
        return await asyncio.to_thread(_read_records, root, target)

    async def check_installed(
        self, *, root: Path, sync_root: Path | None = None, target: str | None = None
    ) -> list[PackageStatus]:
        """Every recorded package with its changed / missing files (blocking reads in a
        worker thread; nothing is downloaded)."""

        def work() -> list[PackageStatus]:
            lib = _checked_lib(root, sync_root or root)
            out: list[PackageStatus] = []
            for rec in _read_records(root, target)[0]:
                st = PackageStatus(rec)
                for path, digest in rec.files.items():
                    cur = _file_sha(lib, path)
                    if cur is None:
                        st.missing.append(path)
                    elif cur != digest:
                        st.modified.append(path)
                out.append(st)
            return out

        try:
            return await asyncio.to_thread(work)
        except PackageError as e:
            raise MipError(str(e)) from e

    async def _run[T](self, root: Path, work: Callable[[threading.Event], T]) -> T:
        """``work(cancel)`` in a worker thread, one at a time per project folder (also
        across :class:`Mip` instances, e.g. two windows): project.json is read, changed
        and written back."""
        cancel = threading.Event()

        def guarded() -> T:
            with _project_lock(root, cancel):
                return work(cancel)

        try:
            return await asyncio.to_thread(guarded)
        except PackageError as e:
            raise MipError(str(e)) from e
        except asyncio.CancelledError:
            cancel.set()
            raise

    # ---------------------------------------------------------------- blocking parts

    def _fetch_json(self, cancel: threading.Event) -> mp.FetchJson:
        def fetch(url: str) -> Any:
            return _loads(self.http.get(url, max_bytes=MAX_JSON_BYTES, cancel=cancel), url)

        return fetch

    def _install_blocking(
        self,
        spec: PackageSpec,
        root: Path,
        sync_root: Path,
        mpy: int | None,
        no_mpy: bool,
        pinned: dict[str, PackageRecord] | None,
        progress: Callable[[str], None] | None,
        cancel: threading.Event,
        target: str | None = None,
    ) -> InstallResult:
        _checked_lib(root, sync_root)  # before anything is fetched
        records, _problems = _read_records(root, target)  # also: a broken project.json fails here
        say = progress or (lambda _t: None)
        say(f"Resolving {spec.display_name}…")
        pins = {n: r.version for n, r in (pinned or {}).items() if r.source.startswith("index:")}
        plan = mp.resolve(
            spec,
            fetch_json=self._fetch_json(cancel),
            index=self.index,
            mpy=mpy,
            no_mpy=no_mpy,
            pins=pins,
        )
        blobs = self._download(plan, pinned, say, cancel)
        if cancel.is_set():
            raise MipError("cancelled")
        return self._apply(plan, blobs, records, root, sync_root, target)

    def _restore_blocking(
        self,
        root: Path,
        sync_root: Path,
        progress: Callable[[str], None] | None,
        cancel: threading.Event,
        target: str | None = None,
    ) -> InstallResult:
        lib = _checked_lib(root, sync_root)
        records, problems = _read_records(root, target)
        if problems:
            raise MipError("; ".join(problems))
        pinned = {r.name: r for r in records}
        total = InstallResult()
        for rec in records:
            if all(_file_sha(lib, p) == h for p, h in rec.files.items()):
                total.unchanged.extend(rec.files)
                continue
            res = self._install_blocking(
                rec.spec(),
                root,
                sync_root,
                int(rec.mpy) if rec.mpy.isdigit() else None,
                False,
                pinned,
                progress,
                cancel,
                target,
            )
            for a, b in (
                (total.written, res.written),
                (total.unchanged, res.unchanged),
                (total.removed, res.removed),
                (total.kept, res.kept),
            ):
                a.extend(b)
        total.records, _ = _read_records(root, target)
        return total

    def _download(
        self,
        plan: Plan,
        pinned: dict[str, PackageRecord] | None,
        say: Callable[[str], None],
        cancel: threading.Event,
    ) -> dict[tuple[str, str], bytes]:
        """Every file of the plan, verified: (package, path) → bytes. Nothing is written.
        ``pinned`` (restore): the plan may only hold recorded packages with recorded files,
        and every file must hash to what was recorded."""
        blobs: dict[tuple[str, str], bytes] = {}
        by_url: dict[str, bytes] = {}
        total = 0
        for pkg in plan.packages:
            size = 0
            rec = pinned.get(pkg.name) if pinned is not None else None
            if pinned is not None:
                if rec is None:
                    raise MipError(f"{pkg.name} is not in the recorded package list")
                extra = [f.path for f in pkg.files if f.path not in rec.files]
                if extra:
                    raise MipError(
                        f"{pkg.name} now has files that were not recorded "
                        f"({', '.join(extra[:3])}{'…' if len(extra) > 3 else ''}): "
                        "the source changed; nothing was installed"
                    )
            for f in pkg.files:
                say(f"Downloading {f.path}…")
                data = by_url.get(f.url)
                if data is None:
                    data = self.http.get(f.url, max_bytes=MAX_FILE_BYTES, cancel=cancel)
                    by_url[f.url] = data
                size += len(data)
                total += len(data)
                if size > MAX_PACKAGE_BYTES or total > MAX_TOTAL_BYTES:
                    raise MipError(f"{pkg.name} is larger than the installer allows")
                if f.short_hash is not None and not mp.hash_matches(data, f.short_hash):
                    raise MipError(
                        f"{f.path}: the downloaded file does not match its published hash"
                    )
                if rec is not None and sha256_hex(data) != rec.files[f.path]:
                    raise MipError(
                        f"{f.path}: differs from the recorded copy (the source changed); "
                        "nothing was installed"
                    )
                blobs[(pkg.name, f.path)] = data
        return blobs

    def _apply(
        self,
        plan: Plan,
        blobs: dict[tuple[str, str], bytes],
        records: list[PackageRecord],
        root: Path,
        sync_root: Path,
        target_name: str | None = None,
    ) -> InstallResult:
        lib = _checked_lib(root, sync_root)
        lib_real = Path(os.path.realpath(lib))
        known = {r.name: r for r in records}
        # 1. targets and conflicts (nothing is written when one file is in the way)
        targets: dict[tuple[str, str], Path] = {}
        conflicts: list[str] = []
        for pkg in plan.packages:
            for f in pkg.files:
                target = _safe_target(lib, lib_real, f.path)
                targets[(pkg.name, f.path)] = target
                if target.is_symlink() or target.is_dir():
                    conflicts.append(f.path)
                elif target.is_file():
                    cur = _sha_of(target)
                    new = sha256_hex(blobs[(pkg.name, f.path)])
                    mine = known.get(pkg.name)
                    ok = cur == new or (mine is not None and cur == mine.files.get(f.path))
                    if not ok:
                        conflicts.append(f.path)
        if conflicts:
            shown = ", ".join(f"lib/{c}" for c in conflicts[:5]) + (
                "…" if len(conflicts) > 5 else ""
            )
            raise MipError(
                f"{shown} exists and is not an unchanged file of this package; "
                "move or delete it, then install again"
            )
        # 2. write
        result = InstallResult()
        updates: dict[str, PackageRecord | None] = {}
        for pkg in plan.packages:
            files: dict[str, str] = {}
            for f in pkg.files:
                data = blobs[(pkg.name, f.path)]
                target = targets[(pkg.name, f.path)]
                digest = sha256_hex(data)
                files[f.path] = digest
                if target.is_file() and _sha_of(target) == digest:
                    result.unchanged.append(f.path)
                    continue
                try:
                    atomic_write_bytes(target, data, user_file=True)
                except OSError as e:
                    raise MipError(f"cannot write lib/{f.path}: {e.strerror or e}") from e
                result.written.append(f.path)
            rec = PackageRecord(pkg.name, pkg.version, pkg.source, files, pkg.mpy)
            # files of the older version of this package that the new one no longer has
            old = known.get(pkg.name)
            if old is not None:
                shared = {p for r in records if r.name != pkg.name for p in r.files}
                for p, h in old.files.items():
                    if p in files:
                        continue
                    if p in shared or _file_sha(lib, p) not in (h, None):
                        result.kept.append(p)
                    else:
                        _delete_file(lib, p)
                        result.removed.append(p)
            updates[pkg.name] = rec
            result.records.append(rec)
        _write_records(root, updates, target_name)
        return result

    def _remove_blocking(
        self, names: list[str], root: Path, sync_root: Path, target: str | None = None
    ) -> RemoveResult:
        lib = _checked_lib(root, sync_root)
        records, _problems = _read_records(root, target)
        by_name = {r.name: r for r in records}
        res = RemoveResult()
        left = list(records)
        updates: dict[str, PackageRecord | None] = {}
        for name in names:
            rec = by_name.get(name)
            if rec is None:
                res.unknown.append(name)
                continue
            left = mp.without_record(left, name)
            updates[name] = None
            shared = {p for r in left for p in r.files}
            for path, digest in rec.files.items():
                cur = _file_sha(lib, path)
                if cur is None:
                    res.missing.append(path)
                elif cur != digest or path in shared:
                    res.kept.append(path)
                else:
                    _delete_file(lib, path)
                    res.removed.append(path)
        if updates and len(left) != len(records):
            _write_records(root, updates, target)
        return res


# == files and project.json ===================================================================
def _loads(raw: bytes, what: str) -> Any:
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as e:
        raise MipError(f"{what} is not valid JSON") from e


def _sha_of(path: Path) -> str | None:
    try:
        return sha256_hex(path.read_bytes())
    except OSError:
        return None


def _safe_target(lib: Path, lib_real: Path, rel: str) -> Path:
    """``lib/<rel>`` after both checks: the text (:func:`check_target_path`) and the real
    location (no symlink in the way that leads out of ``lib/``)."""
    mp.check_target_path(rel)
    target = lib.joinpath(*rel.split("/"))
    real = Path(os.path.realpath(target))
    if real != lib_real and lib_real not in real.parents:
        raise MipError(f"lib/{rel} would be written outside lib/")
    return target


def _inside(lib_real: Path, path: Path) -> bool:
    """``path`` resolves (symlinks, junctions) to a place inside ``lib_real``."""
    real = Path(os.path.realpath(path))
    return real != lib_real and lib_real in real.parents


def _checked_lib(root: Path, sync_root: Path) -> Path:
    """``<sync_root>/lib`` when it really lies inside the project folder ``root`` (an
    absolute or ``../`` ``micropython.sync_root`` from a project file must not make the
    installer write or delete elsewhere), else :class:`MipError`."""
    lib = lib_dir(sync_root)
    root_real = Path(os.path.realpath(root))
    lib_real = Path(os.path.realpath(lib))
    if lib_real == root_real or root_real not in lib_real.parents:
        raise MipError(
            f"packages would go to {lib}, which is not inside the project folder {root}. "
            "Set micropython.sync_root to a folder inside the project."
        )
    return lib


def _file_sha(lib: Path, rel: str) -> str | None:
    """sha256 of ``lib/<rel>``; ``None`` when it is missing, not a regular file, or reached
    through a link that leaves ``lib/``."""
    if not mp.is_safe_target_path(rel):
        return None
    p = lib.joinpath(*rel.split("/"))
    if p.is_symlink() or not p.is_file() or not _inside(Path(os.path.realpath(lib)), p):
        return None
    return _sha_of(p)


def _delete_file(lib: Path, rel: str) -> None:
    """Delete ``lib/<rel>`` and the folders it leaves empty (never ``lib/`` itself)."""
    mp.check_target_path(rel)
    lib_real = Path(os.path.realpath(lib))
    p = lib.joinpath(*rel.split("/"))
    if not _inside(lib_real, p):
        raise MipError(f"lib/{rel} is not inside lib/: not deleted")
    try:
        p.unlink()
    except OSError as e:
        raise MipError(f"cannot delete lib/{rel}: {e.strerror or e}") from e
    parent = p.parent
    while parent != lib and lib in parent.parents and _inside(lib_real, parent):
        try:
            parent.rmdir()  # only when empty
        except OSError:
            break
        parent = parent.parent


_LOCKS: dict[str, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()


@contextlib.contextmanager
def _project_lock(root: Path, cancel: threading.Event) -> Iterator[None]:
    """One writer per project folder in this process (all windows, all :class:`Mip`
    objects); waits politely and gives up when cancelled."""
    from untitled3000.core.paths import path_key

    with _LOCKS_GUARD:
        lock = _LOCKS.setdefault(path_key(root), threading.Lock())
    while not lock.acquire(timeout=0.1):
        if cancel.is_set():
            raise MipError("cancelled")
    try:
        yield
    finally:
        lock.release()


def _read_section(root: Path) -> dict[str, Any]:
    from untitled3000.core.project import load_project_config

    cfg, err = load_project_config(project_file(root))
    if err:
        raise MipError(f".untitled/project.json: {err}")
    return cfg.micropython


def _read_project(root: Path, target: str | None = None) -> Any:
    """The recorded ``packages`` of ``target`` (a project target with its own ``packages``
    list; every other target and the flat project use ``micropython.packages``)."""
    from untitled3000.services.micropython.config import packages_value

    return packages_value(_read_section(root), target)


def _read_records(root: Path, target: str | None = None) -> tuple[list[PackageRecord], list[str]]:
    return mp.parse_records(_read_project(root, target))


def _write_records(
    root: Path, updates: dict[str, PackageRecord | None], target: str | None = None
) -> None:
    """Apply ``updates`` to the package list of project.json: only those records change;
    entries this version cannot read and unknown keys stay as they are, and so do the file's
    comments and layout. With several targets the list of the active target is written to
    its own entry (``targets[i].packages``; a target without one starts from the flat list);
    that rewrites the ``targets`` array, so comments inside it are not kept."""
    from untitled3000.services.micropython.config import packages_value, with_target_value
    from untitled3000.services.settings_writer import write_setting

    section = _read_section(root)
    raw = packages_value(section, target)
    if raw is not None and not isinstance(raw, list):
        raise MipError("micropython.packages in .untitled/project.json is not a list")
    merged = mp.update_raw_records(raw or [], updates)
    targets = with_target_value(section, target, "packages", merged)
    path = ["micropython", "packages"] if targets is None else ["micropython", "targets"]
    try:
        write_setting(
            project_file(root), path, merged if targets is None else targets, scope="user"
        )
    except (OSError, ValueError) as e:
        raise MipError(f"cannot update .untitled/project.json: {e}") from e


def write_target_key(root: Path, key: str, value: Any, target: str | None) -> bool:
    """Set ``micropython.<key>`` of ``.untitled/project.json`` (blocking; call in a worker): in
    the entry of ``target`` when the file lists a target of that name, else the flat key.
    Read-modify-write against the file as it is now, under the lock of the package writer —
    so an edit made meanwhile (by hand, by another window) is kept. False: nothing changed."""
    from untitled3000.services.micropython.config import with_target_value
    from untitled3000.services.settings_writer import write_setting

    with _project_lock(root, threading.Event()):
        targets = with_target_value(_read_section(root), target, key, value)
        path = ["micropython", key] if targets is None else ["micropython", "targets"]
        try:
            return write_setting(
                project_file(root), path, value if targets is None else targets, scope="user"
            )
        except (OSError, ValueError) as e:
            raise MipError(f"cannot update .untitled/project.json: {e}") from e


# == module-level lookup (the import check calls this) ========================================
async def find_in_index(
    name: str, *, index: str = mp.DEFAULT_INDEX, http: Http | None = None
) -> IndexEntry | None:
    """The micropython-lib index entry called ``name`` or ``None``; the index is fetched
    once per session (shared cache) — for the import check's "Install with mip" action."""
    return await Mip(http=http, index=index).find_in_index(name)


def cached_index(index: str = mp.DEFAULT_INDEX) -> dict[str, IndexEntry] | None:
    """The package index **already fetched this session** (name -> entry), else ``None``.
    Nothing is downloaded here: the import check offers an install only for what is known."""
    try:
        url = mp.check_index_url(index.strip().rstrip("/"))
    except PackageError:
        return None
    return _SHARED_CACHE.by_url.get(url)


__all__ = [
    "Http",
    "IndexCache",
    "InstallResult",
    "Mip",
    "MipError",
    "PackageStatus",
    "RemoveResult",
    "UrllibHttp",
    "cached_index",
    "find_in_index",
    "lib_dir",
    "project_file",
]
