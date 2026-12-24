"""micropython-lib packages (mip), resolved on this computer. Pure, wx-free, no I/O.

The editor installs a package like ``mpremote mip install`` does, but the files go into
``lib/`` under the project's sync root and reach the board through the normal sync (the
board needs no network). This module is the part that has no side effects:

* :func:`parse_spec` — ``name``, ``name@version``, ``github:org/repo[/path][@ref]`` (also
  ``gitlab:`` and ``codeberg:``), ``https://…/package.json`` / ``….py`` / ``….mpy`` / a folder
  (``/package.json`` is appended). Plain ``http://`` is refused.
* URLs exactly as mpremote 1.29 builds them: a package of the index is
  ``{index}/package/{mpy}/{name}/{version}.json`` and its files ``{index}/file/{h[:2]}/{h}``;
  relative ``urls`` of a package.json are relative to the folder of that package.json.
* :func:`validate_package_json` — the ``v`` 1 format (``hashes`` / ``urls`` / ``deps``);
  every target path is checked by :func:`check_target_path`: relative, forward slashes, no
  ``..``, no drive, no Windows device names — a path from a package (or from a project.json
  record) can never leave ``lib/``.
* :func:`resolve` — the dependency walk (cycle guard, depth / package / file caps) over an
  injected ``fetch_json``; it returns the :class:`Plan` (files with their URLs and, for the
  index, the published short sha256) that the fetcher
  (``services/micropython/mip.py``) downloads.
* :class:`PackageRecord` — what ``.untitled/project.json`` keeps under
  ``"micropython": {"packages": […]}`` (``name``, ``version``, ``source``, ``files`` →
  sha256, ``mpy``), read defensively: an entry that is not valid is reported and skipped.
* :func:`parse_index` / :class:`IndexEntry` — ``index.json`` (``v`` 2), for the picker.

``mpy`` is the board's bytecode version (``sys.implementation._mpy & 0xFF``, 6 on current
firmware) or ``None`` (no board / unknown): :func:`mpy_flavour` turns it into the index's
``"6"`` or ``"py"``.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal
from urllib.parse import quote, urlsplit

DEFAULT_INDEX = "https://micropython.org/pi/v2"
LIB_DIR = "lib"

#: caps (a package of the index has up to ~20 files and a few dependencies)
MAX_DEPTH = 8
MAX_PACKAGES = 40
MAX_FILES_PER_PACKAGE = 300
MAX_FILES_TOTAL = 800
MAX_PATH_LENGTH = 200
MAX_PATH_SEGMENTS = 12

PROVIDERS = ("github:", "gitlab:", "codeberg:")
_HOSTS = {
    "codeberg:": "codeberg.org/api/v1/repos/{}/{}/raw/{p}?ref={}",
    "github:": "raw.githubusercontent.com/{}/{}/{}/{p}",
    "gitlab:": "gitlab.com/{}/{}/-/raw/{}/{p}",
}

_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
_VERSION = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$")
_REF = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/+-]{0,99}$")
_OWNER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,99}$")
_URL_PATH_SEGMENT = re.compile(r"^[A-Za-z0-9._~%+@=-]+$")
_SHORT_HASH = re.compile(r"^[0-9a-f]{8,64}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_RESERVED = frozenset(
    {"con", "prn", "aux", "nul", "conin$", "conout$"}
    | {f"{dev}{d}" for dev in ("com", "lpt") for d in "123456789\u00b9\u00b2\u00b3"}
)
#: bidirectional controls and marks: a path that reads differently from what it is
_BIDI = frozenset(
    {chr(c) for c in range(0x202A, 0x202F)}
    | {chr(c) for c in range(0x2066, 0x206A)}
    | {"\u200e", "\u200f", "\u061c"}
)


class PackageError(ValueError):
    """A package, spec, path or package.json that is not acceptable."""


class PackageNotFound(PackageError):
    """The package (or its JSON) does not exist (HTTP 404): lets :func:`resolve` fall back
    from the ``.mpy`` flavour to ``.py``."""


# == target paths =============================================================================
def check_target_path(path: object) -> str:
    """``path`` (a file inside ``lib/``: ``aioble/core.mpy``) when it is safe, else
    :class:`PackageError`: a non-empty string of at most :data:`MAX_PATH_LENGTH` characters
    and :data:`MAX_PATH_SEGMENTS` segments, forward slashes only, relative (no leading
    ``/``, no drive or ``:``), no empty / ``.`` / ``..`` segment, no control characters, no
    segment that Windows treats specially (device names, a trailing dot or space)."""
    if not isinstance(path, str) or not path:
        raise PackageError(f"a target path must be a non-empty string, not {path!r}")
    shown = repr(path[:60])
    if len(path) > MAX_PATH_LENGTH:
        raise PackageError(f"target path {shown}… is too long")
    if "\\" in path:
        raise PackageError(f"target path {shown}: use / instead of \\")
    if path.startswith("/"):
        raise PackageError(f"target path {shown} is absolute")
    parts = path.split("/")
    if len(parts) > MAX_PATH_SEGMENTS:
        raise PackageError(f"target path {shown} is nested too deeply")
    for seg in parts:
        if seg in ("", ".", ".."):
            raise PackageError(f"target path {shown} has an empty, '.' or '..' segment")
        if any(ord(c) < 0x20 or ord(c) == 0x7F for c in seg) or any(c in '<>:"|?*' for c in seg):
            raise PackageError(f"target path {shown} has a character that is not allowed")
        if any(c in _BIDI for c in seg):
            raise PackageError(f"target path {shown} has a character that is not allowed")
        base = seg.split(".")[0].rstrip(" .").casefold()
        if seg != seg.rstrip(" .") or base in _RESERVED:
            raise PackageError(f"target path {shown} has a name Windows does not allow")
    return path


def is_safe_target_path(path: object) -> bool:
    try:
        check_target_path(path)
    except PackageError:
        return False
    return True


# == specs and URLs ===========================================================================
type SpecKind = Literal["index", "json", "file"]


@dataclass(frozen=True, slots=True)
class PackageSpec:
    """What the user asked for. ``index``: ``name`` (+ ``version``) from the index
    (``index`` = its URL, or the default one when ``None``). ``json`` / ``file``: ``url``
    is the package.json / the single file (``github:…`` or ``https://…``, no ``@ref``),
    ``version`` the ref (branch / tag) or ``None`` (the default branch)."""

    kind: SpecKind
    name: str = ""
    version: str | None = None
    url: str = ""
    index: str | None = None

    @property
    def text(self) -> str:
        """The spec as the user would type it again."""
        if self.kind == "index":
            return self.name + (f"@{self.version}" if self.version else "")
        return self.url + (f"@{self.version}" if self.version and "://" not in self.url else "")

    @property
    def display_name(self) -> str:
        return self.name or default_name(self)


def check_https_url(url: str, *, what: str = "URL") -> str:
    """``url`` when it is a plain ``https://host/…`` URL (no user info, no fragment), else
    :class:`PackageError` (``http://`` is refused by name)."""
    if url.lower().startswith("http://"):
        raise PackageError(f"{what} {url!r} uses http: only https is allowed")
    try:
        parts = urlsplit(url)
        host = parts.hostname
    except ValueError as e:
        raise PackageError(f"{what} {url!r} is not a valid URL") from e
    if parts.scheme != "https" or not host:
        raise PackageError(f"{what} {url!r} must be an https:// URL")
    if "@" in parts.netloc or parts.fragment or any(c.isspace() or ord(c) < 0x20 for c in url):
        raise PackageError(f"{what} {url!r} is not allowed (user info, fragment or spaces)")
    return url


def check_index_url(url: str) -> str:
    """The package index base URL, without a trailing slash (https only)."""
    url = url.strip().rstrip("/")
    return check_https_url(url, what="package index")


def _check_provider(url: str) -> None:
    """``github:org/repo[/path]`` has an owner, a repository and a safe path."""
    prefix = next(p for p in PROVIDERS if url.startswith(p))
    parts = url[len(prefix) :].split("/")
    if len(parts) < 3 or not _OWNER.match(parts[0]) or not _OWNER.match(parts[1]):
        raise PackageError(f"{url!r}: expected {prefix}owner/repository/path")
    for seg in parts[2:]:
        if seg in ("", ".", "..") or not _URL_PATH_SEGMENT.match(seg):
            raise PackageError(f"{url!r}: the path has a part that is not allowed ({seg!r})")


def parse_spec(text: str) -> PackageSpec:
    """The spec a user typed (see the module docs). Raises :class:`PackageError`."""
    s = text.strip()
    if not s:
        raise PackageError("empty package name")
    if s.lower().startswith("http://"):
        raise PackageError(f"{s!r} uses http: only https is allowed")
    ext = (".py", ".mpy", ".json")
    if s.startswith(PROVIDERS):
        url, sep, tail = s.rpartition("@")
        if not sep:
            url, tail = s, ""
        ref = tail or None
        if ref is not None and (not _REF.match(ref) or ".." in ref):
            raise PackageError(f"{s!r}: {ref!r} is not a valid branch or tag")
        if not url.endswith(ext):
            url = url.rstrip("/") + "/package.json"
        _check_provider(url)
        if url.endswith((".py", ".mpy")):
            return PackageSpec("file", url=url, version=ref)
        return PackageSpec("json", url=url, version=ref)
    if s.lower().startswith("https://"):
        check_https_url(s)
        if s.endswith((".py", ".mpy")):
            return PackageSpec("file", url=s)
        return PackageSpec(
            "json", url=s if s.endswith(".json") else s.rstrip("/") + "/package.json"
        )
    name, sep, version = s.partition("@")
    if not _NAME.match(name):
        raise PackageError(f"{name!r} is not a valid package name")
    if sep and not _VERSION.match(version):
        raise PackageError(f"{version!r} is not a valid package version")
    return PackageSpec("index", name=name, version=version or None)


def rewrite_url(url: str, ref: str | None = None) -> str:
    """``github:org/repo/path`` (also ``gitlab:`` / ``codeberg:``) → the https URL of the
    raw file at ``ref`` (``HEAD`` when ``None``), like mpremote; an ``https://`` URL stays;
    ``http://`` and anything else is refused."""
    for provider, fmt in _HOSTS.items():
        if url.startswith(provider):
            _check_provider(url)
            c = url[len(provider) :].split("/")
            r = ref or "HEAD"
            if provider == "codeberg:":
                r = quote(r, safe="/")
            return "https://" + fmt.format(c[0], c[1], r, p="/".join(c[2:]))
    return check_https_url(url)


def index_package_url(index: str, name: str, version: str | None, flavour: str) -> str:
    """``{index}/package/{mpy}/{name}/{version}.json`` (``latest`` without a version)."""
    return f"{index}/package/{flavour}/{name}/{version or 'latest'}.json"


def index_file_url(index: str, short_hash: str) -> str:
    """``{index}/file/{h[:2]}/{h}``."""
    return f"{index}/file/{short_hash[:2]}/{short_hash}"


def mpy_flavour(mpy: int | None, *, no_mpy: bool = False) -> str:
    """The index flavour for a board: ``"6"`` style from its bytecode version, ``"py"`` when
    unknown (``None`` / 0), or ``no_mpy``."""
    if no_mpy or not mpy or mpy < 0:
        return "py"
    return str(mpy & 0xFF) if mpy > 0xFF else str(mpy)


def valid_name(raw: str) -> str:
    """``raw`` as a package name the records accept: ASCII letters, digits, ``.``, ``_``
    and ``-``, starting with a letter or digit (anything else becomes ``-``); ``package``
    when nothing is left."""
    name = re.sub(r"[^A-Za-z0-9._-]+", "-", raw).strip("-._")[:100]
    return name if _NAME.match(name) else "package"


def default_name(spec: PackageSpec) -> str:
    """A name for a package that has none: the folder of its package.json, else the
    repository, else the file name without its extension (always a valid record name)."""
    if spec.kind == "index":
        return spec.name
    url = spec.url.split("?", 1)[0]
    parts = [p for p in url.replace("://", "/").split("/")[1:] if p]
    if spec.kind == "file":
        return valid_name(parts[-1].rsplit(".", 1)[0]) if parts else "package"
    if len(parts) >= 2 and parts[-1] == "package.json":
        return valid_name(parts[-2])
    return valid_name(parts[-1].rsplit(".", 1)[0]) if parts else "package"


# == package.json =============================================================================
@dataclass(frozen=True, slots=True)
class PackageJson:
    version: str
    hashes: tuple[tuple[str, str], ...] = ()  # (target path, short sha256)
    urls: tuple[tuple[str, str], ...] = ()  # (target path, url as written)
    deps: tuple[tuple[str, str], ...] = ()  # (package, version)


def _pairs(value: object, what: str) -> list[tuple[str, str]]:
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > MAX_FILES_PER_PACKAGE:
        raise PackageError(
            f"package.json: {what!r} must be a list of at most {MAX_FILES_PER_PACKAGE} pairs"
        )
    out: list[tuple[str, str]] = []
    for item in value:
        if (
            not isinstance(item, (list, tuple))
            or len(item) != 2
            or not isinstance(item[0], str)
            or not isinstance(item[1], str)
        ):
            raise PackageError(f"package.json: every entry of {what!r} must be [string, string]")
        out.append((item[0], item[1]))
    return out


def validate_package_json(data: object) -> PackageJson:
    """A package.json (``v`` 1) as a :class:`PackageJson`; every target path is checked."""
    if not isinstance(data, Mapping):
        raise PackageError("package.json is not a JSON object")
    if data.get("v") != 1:
        raise PackageError(f"package.json: unsupported format version {data.get('v')!r}")
    hashes = _pairs(data.get("hashes"), "hashes")
    urls = _pairs(data.get("urls"), "urls")
    deps = _pairs(data.get("deps"), "deps")
    if len(hashes) + len(urls) > MAX_FILES_PER_PACKAGE:
        raise PackageError(f"package.json lists more than {MAX_FILES_PER_PACKAGE} files")
    for path, h in hashes:
        check_target_path(path)
        if not _SHORT_HASH.match(h):
            raise PackageError(f"package.json: {h!r} is not a sha256 hash prefix")
    for path, _url in urls:
        check_target_path(path)
    for name, version in deps:
        if not _NAME.match(name) or not (version == "latest" or _VERSION.match(version)):
            raise PackageError(f"package.json: bad dependency {[name, version]!r}")
    version = data.get("version")
    return PackageJson(
        version if isinstance(version, str) and len(version) <= 64 else "",
        tuple(hashes),
        tuple(urls),
        tuple(deps),
    )


def hash_matches(data: bytes, short_hash: str) -> bool:
    """``data``'s sha256 starts with ``short_hash`` (the index publishes 8 hex digits)."""
    import hashlib

    return hashlib.sha256(data).hexdigest().startswith(short_hash.lower())


# == resolving ================================================================================
@dataclass(frozen=True, slots=True)
class PlannedFile:
    path: str  # relative to lib/
    url: str  # https URL to download
    short_hash: str | None = None  # the index's published prefix (verified); None: no hash


@dataclass(frozen=True, slots=True)
class PlannedPackage:
    name: str
    version: str
    source: str  # "index:<index url>" or the spec (github:…, https://…)
    mpy: str  # "6" / "py": the flavour that was resolved
    files: tuple[PlannedFile, ...]


@dataclass(frozen=True, slots=True)
class Plan:
    packages: tuple[PlannedPackage, ...]

    @property
    def files(self) -> list[PlannedFile]:
        return [f for p in self.packages for f in p.files]


def index_source(index: str) -> str:
    return f"index:{index}"


#: ``fetch_json(url)`` → parsed JSON; raises :class:`PackageNotFound` for a 404
type FetchJson = Callable[[str], Any]


def _collisions(files: list[PlannedFile]) -> None:
    """No two files whose names differ only in case (they would be one file on Windows and
    macOS), and no path that is a folder prefix of another (``a`` and ``a/b``)."""
    seen: dict[str, str] = {}
    for f in files:
        key = f.path.casefold()
        if key in seen and seen[key] != f.path:
            raise PackageError(f"lib/{f.path} and lib/{seen[key]} differ only in letter case")
        seen[key] = f.path
    keys = set(seen)
    for key in keys:
        parts = key.split("/")
        for i in range(1, len(parts)):
            if "/".join(parts[:i]) in keys:
                outer = seen["/".join(parts[:i])]
                raise PackageError(f"lib/{outer} is a file and also a folder of lib/{seen[key]}")


def resolve(
    spec: PackageSpec,
    *,
    fetch_json: FetchJson,
    index: str = DEFAULT_INDEX,
    mpy: int | None = None,
    no_mpy: bool = False,
    pins: Mapping[str, str] | None = None,
) -> Plan:
    """Walk ``spec`` and its dependencies. Packages come dependencies first. A package seen
    before (a cycle or a shared dependency) is taken once. ``pins`` (name → version): a
    dependency on the index named there is taken at that version, not at the one the
    package.json asks for (restore). The ``.mpy`` flavour falls back to ``py`` only when the
    package's *own* JSON is a 404; a missing dependency is an error. Raises
    :class:`PackageError`: a bad package.json, a depth over :data:`MAX_DEPTH`, more than
    :data:`MAX_PACKAGES` packages / :data:`MAX_FILES_TOTAL` files, one target path from two
    different sources, names that differ only in case, a file that is also a folder."""
    idx = check_index_url(spec.index or index)
    flavour = mpy_flavour(mpy, no_mpy=no_mpy)
    pinned = dict(pins or {})
    seen: set[tuple[str, str, str]] = set()
    out: list[PlannedPackage] = []
    owners: dict[str, tuple[str, str, str | None]] = {}  # casefolded path → (path, url, hash)

    def add(pkg: PlannedPackage) -> None:
        for f in pkg.files:
            prev = owners.get(f.path.casefold())
            if prev is not None and prev[0] != f.path:
                raise PackageError(f"lib/{f.path} and lib/{prev[0]} differ only in letter case")
            if prev is not None and prev != (f.path, f.url, f.short_hash):
                raise PackageError(f"two packages want to write lib/{f.path}")
            owners[f.path.casefold()] = (f.path, f.url, f.short_hash)
        if len(out) >= MAX_PACKAGES or len(owners) > MAX_FILES_TOTAL:
            raise PackageError(
                f"the dependencies are too many (more than {MAX_PACKAGES} packages "
                f"or {MAX_FILES_TOTAL} files)"
            )
        out.append(pkg)

    def build(
        doc: Any, json_url: str, ref: str | None, name: str, source: str, fl: str, depth: int
    ) -> None:
        pj = validate_package_json(doc)
        base = json_url.rpartition("/")[0]
        files: list[PlannedFile] = [PlannedFile(p, index_file_url(idx, h), h) for p, h in pj.hashes]
        for p, u in pj.urls:
            if u.startswith(PROVIDERS) or u.lower().startswith(("https://", "http://")):
                full = u
            else:
                if "\\" in u or any(seg == ".." for seg in u.split("/")):
                    raise PackageError(f"package.json: relative URL {u!r} is not allowed")
                full = f"{base}/{u}" if base else u
            files.append(PlannedFile(p, rewrite_url(full, ref)))
        for dep, dep_version in pj.deps:  # dependencies first
            visit_index(dep, pinned.get(dep) or dep_version, depth + 1)
        add(PlannedPackage(name, pj.version or (ref or ""), source, fl, tuple(files)))

    def visit_index(name: str, version: str | None, depth: int) -> None:
        if depth > MAX_DEPTH:
            raise PackageError(f"the dependencies are nested deeper than {MAX_DEPTH} levels")
        key = ("index", name, version or "latest")
        if key in seen:
            return
        seen.add(key)
        try:
            ref = None if version in (None, "latest") else version
            url = index_package_url(idx, name, version, flavour)
            fl = flavour
            try:
                doc = fetch_json(rewrite_url(url, ref))
            except PackageNotFound:
                if flavour == "py":
                    raise
                fl = "py"
                url = index_package_url(idx, name, version, "py")
                doc = fetch_json(rewrite_url(url, ref))
            build(doc, url, ref, name, index_source(idx), fl, depth)
        except BaseException:
            seen.discard(key)
            raise

    if spec.kind == "index":
        visit_index(spec.name, pinned.get(spec.name) or spec.version, 0)
    elif spec.kind == "json":
        seen.add(("json", spec.url, spec.version or ""))
        url = rewrite_url(spec.url, spec.version)
        build(fetch_json(url), spec.url, spec.version, default_name(spec), spec.text, "", 0)
    else:
        name = default_name(spec)
        target = spec.url.rsplit("/", 1)[-1]
        check_target_path(target)
        out.append(
            PlannedPackage(
                name,
                spec.version or "",
                spec.text,
                "",
                (PlannedFile(target, rewrite_url(spec.url, spec.version)),),
            )
        )
    plan = Plan(tuple(out))
    _collisions(plan.files)
    return plan


# == records in project.json ==================================================================
@dataclass(frozen=True, slots=True)
class PackageRecord:
    """One installed package, as ``.untitled/project.json`` keeps it."""

    name: str
    version: str
    source: str
    files: Mapping[str, str] = field(default_factory=dict)  # path in lib/ → sha256 (hex)
    mpy: str = ""  # "6" / "py": the flavour of the files ("" = unknown)

    def to_json(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "name": self.name,
            "version": self.version,
            "source": self.source,
            "files": dict(sorted(self.files.items())),
        }
        if self.mpy:
            d["mpy"] = self.mpy
        return d

    def spec(self) -> PackageSpec:
        """The spec that installs this package again (the same version / ref)."""
        if self.source.startswith("index:"):
            return PackageSpec(
                "index",
                name=self.name,
                version=self.version or None,
                index=check_index_url(self.source[len("index:") :]),
            )
        return parse_spec(self.source)


def parse_records(value: object) -> tuple[list[PackageRecord], list[str]]:
    """The ``packages`` list of project.json → (valid records, problems). An entry that is
    not a valid record (or whose paths could leave ``lib/``) is skipped and reported; a
    later entry of the same name replaces an earlier one."""
    if value is None:
        return [], []
    if not isinstance(value, list):
        return [], ["micropython.packages is not a list"]
    records: dict[str, PackageRecord] = {}
    problems: list[str] = []
    for i, item in enumerate(value):
        try:
            rec = _record(item)
        except PackageError as e:
            problems.append(f"micropython.packages[{i}]: {e}")
            continue
        records[rec.name] = rec
    return list(records.values()), problems


def _record(item: object) -> PackageRecord:
    if not isinstance(item, Mapping):
        raise PackageError("not an object")
    name, version, source = item.get("name"), item.get("version", ""), item.get("source")
    if not isinstance(name, str) or not _NAME.match(name):
        raise PackageError(f"bad name {name!r}")
    if not isinstance(version, str) or len(version) > 64:
        raise PackageError(f"{name}: bad version")
    if not isinstance(source, str) or not source or len(source) > 500:
        raise PackageError(f"{name}: bad source")
    mpy = item.get("mpy", "")
    if not isinstance(mpy, str) or len(mpy) > 8:
        raise PackageError(f"{name}: bad mpy")
    files = item.get("files", {})
    if not isinstance(files, Mapping) or len(files) > MAX_FILES_TOTAL:
        raise PackageError(f"{name}: bad files")
    clean: dict[str, str] = {}
    for path, digest in files.items():
        check_target_path(path)
        if not isinstance(digest, str) or not _SHA256.match(digest):
            raise PackageError(f"{name}: bad sha256 for {path!r}")
        clean[path] = digest
    return PackageRecord(name, version, source, clean, mpy)


def update_raw_records(raw: list[Any], updates: Mapping[str, PackageRecord | None]) -> list[Any]:
    """The raw ``packages`` list of project.json with the records in ``updates`` (name →
    record, or ``None`` to remove) applied. Every other entry stays exactly as it is: also
    one that failed validation, and keys this version does not know inside a record that is
    replaced. A replaced record keeps its place; a new one goes to the end."""
    out: list[Any] = []
    done: set[str] = set()
    for item in raw:
        name = item.get("name") if isinstance(item, Mapping) else None
        if not isinstance(name, str) or name not in updates:
            out.append(item)
            continue
        rec = updates[name]
        if rec is None or name in done:
            continue
        done.add(name)
        extra = {
            k: v for k, v in item.items() if k not in ("name", "version", "source", "files", "mpy")
        }
        out.append({**rec.to_json(), **extra})
    for name, rec in updates.items():
        if rec is not None and name not in done:
            out.append(rec.to_json())
    return out


def records_to_json(records: list[PackageRecord]) -> list[dict[str, Any]]:
    return [r.to_json() for r in records]


def with_record(records: list[PackageRecord], rec: PackageRecord) -> list[PackageRecord]:
    """``records`` with ``rec`` added, or replacing the record of the same name in place."""
    out = list(records)
    for i, r in enumerate(out):
        if r.name == rec.name:
            out[i] = rec
            return out
    out.append(rec)
    return out


def without_record(records: list[PackageRecord], name: str) -> list[PackageRecord]:
    return [r for r in records if r.name != name]


# == the index ================================================================================
@dataclass(frozen=True, slots=True)
class IndexEntry:
    name: str
    version: str = ""
    description: str = ""
    author: str = ""
    license: str = ""
    path: str = ""  # folder in micropython-lib
    flavours: tuple[str, ...] = ()  # mpy flavours that have this package ("6", "py")


def parse_index(data: object) -> dict[str, IndexEntry]:
    """``index.json`` (``v`` 2) → name → :class:`IndexEntry`; entries without a valid name
    are skipped."""
    if not isinstance(data, Mapping) or data.get("v") != 2:
        raise PackageError("the package index has an unsupported format")
    packages = data.get("packages")
    if not isinstance(packages, list):
        raise PackageError("the package index has no package list")
    out: dict[str, IndexEntry] = {}
    for p in packages:
        if not isinstance(p, Mapping):
            continue
        name = p.get("name")
        if not isinstance(name, str) or not _NAME.match(name):
            continue

        def s(key: str, p: Mapping[str, Any] = p) -> str:
            v = p.get(key)
            return v if isinstance(v, str) else ""

        versions = p.get("versions")
        out[name] = IndexEntry(
            name,
            s("version"),
            s("description"),
            s("author"),
            s("license"),
            s("path"),
            tuple(sorted(str(k) for k in versions)) if isinstance(versions, Mapping) else (),
        )
    return out


def search_index(index: Mapping[str, IndexEntry], query: str, limit: int = 50) -> list[IndexEntry]:
    """Entries whose name or description contains ``query`` (case-insensitive), names that
    start with it first, then alphabetical."""
    q = query.strip().lower()
    hits = [e for e in index.values() if q in e.name.lower() or q in e.description.lower()]
    hits.sort(key=lambda e: (not e.name.lower().startswith(q), q not in e.name.lower(), e.name))
    return hits[:limit]
