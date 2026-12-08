r"""Well-known locations (config, data, logs, sessions, plugins) and path helpers.

Uses platformdirs so the same code works on Windows and Linux. Setting the environment
variable ``U3K_HOME`` puts everything under one directory (tests, portable mode).

Path helpers: :func:`normalize_path`, :func:`path_key` (stable dict key, case-folded on
Windows) and :func:`classify_path` (``local`` vs ``remote`` — decides native file watching vs
polling, ARCHITECTURE §9a).

WSL: the files of a Linux distribution are reached through ``\\wsl.localhost\<distro>\…``
(the older alias ``\\wsl$\<distro>\…`` points to the same place). :func:`normalize_path` maps
every spelling to the canonical ``\\wsl.localhost`` form so sessions, the recent-projects
list and open tabs see one path; :func:`wsl_parts` / :func:`wsl_path` take such paths apart
and build them; :func:`display_name` gives a distribution root a readable name.

Paths from another system (a container, a board, a plugin backend, a debug adapter):
:func:`safe_join` joins one under a root without letting a segment replace the root (a
drive, a server share, ``..``, a Windows device name); :func:`foreign_unc` tells a path that
reaches another computer or a device.
"""

from __future__ import annotations

import ntpath
import os
import posixpath
import re
import sys
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import platformdirs

from untitled3000 import platform
from untitled3000.platform import IS_WINDOWS, DriveType

type PathClass = Literal["local", "remote"]

APP_NAME = "Untitled3000"

WSL_HOST = "wsl.localhost"  # canonical host of WSL paths (Windows 10 21H2+, Windows 11)
_WSL_HOSTS = frozenset({"wsl.localhost", "wsl$"})


@dataclass(frozen=True, slots=True)
class AppPaths:
    config_dir: Path
    data_dir: Path
    log_dir: Path

    @property
    def user_settings(self) -> Path:
        return self.config_dir / "settings.jsonc"

    @property
    def user_keymap(self) -> Path:
        return self.config_dir / "keymap.jsonc"

    @property
    def syntax_settings_dir(self) -> Path:
        return self.config_dir / "syntax"

    @property
    def sessions_dir(self) -> Path:
        return self.data_dir / "sessions"

    @property
    def plugins_dir(self) -> Path:
        return self.data_dir / "plugins"

    @property
    def state_file(self) -> Path:
        return self.data_dir / "state.json"

    @property
    def default_layout(self) -> Path:
        """Global default pane layout (AUI perspective): saved from the no-project window,
        seeds projects without their own layout (ARCHITECTURE §11)."""
        return self.data_dir / "layout" / "default.perspective"

    def ensure(self) -> AppPaths:
        for d in (self.config_dir, self.data_dir, self.log_dir):
            d.mkdir(parents=True, exist_ok=True)
        return self


def default_paths() -> AppPaths:
    home = os.environ.get("U3K_HOME")
    if home:
        root = Path(home)
        return AppPaths(config_dir=root / "config", data_dir=root / "data", log_dir=root / "logs")
    return AppPaths(
        config_dir=Path(platformdirs.user_config_dir(APP_NAME, appauthor=False, roaming=True)),
        data_dir=Path(platformdirs.user_data_dir(APP_NAME, appauthor=False, roaming=True)),
        log_dir=Path(platformdirs.user_log_dir(APP_NAME, appauthor=False)),
    )


def cache_dir() -> Path:
    r"""Rebuildable caches (e.g. the Python packages copied out of Docker containers):
    ``<U3K_HOME>/cache``, else the platform's user cache folder —
    ``%LOCALAPPDATA%\Untitled3000\Cache``, ``~/.cache/Untitled3000``,
    ``~/Library/Caches/Untitled3000``. Deleting it loses nothing that cannot be rebuilt."""
    home = os.environ.get("U3K_HOME")
    if home:
        return Path(home) / "cache"
    return Path(platformdirs.user_cache_dir(APP_NAME, appauthor=False))


def shell_command_dir() -> Path:
    r"""Where **Application: Install 'u3k' Command in PATH** writes the ``u3k`` launcher:
    ``<U3K_HOME>/bin``, else ``%LOCALAPPDATA%\Untitled3000\bin`` on Windows (added to the
    user ``PATH``) and ``~/.local/bin`` on Linux / macOS (the usual folder for user
    commands; the user's shell must have it on ``PATH``)."""
    home = os.environ.get("U3K_HOME")
    if home:
        return Path(home) / "bin"
    if IS_WINDOWS:
        return Path(platformdirs.user_data_dir(APP_NAME, appauthor=False, roaming=False)) / "bin"
    return Path.home() / ".local" / "bin"


def package_data_dir() -> Path:
    """Directory with shipped defaults (settings, keymap, menus, themes).

    Also right in a PyInstaller build: modules there get a ``__file__`` inside the bundle
    (``<app>/_internal/untitled3000/core/paths.pyc``) and ``data/`` is bundled next to them.
    """
    return Path(__file__).resolve().parent.parent / "data"


def is_frozen() -> bool:
    """True inside a PyInstaller build (the installed app), False when run from source."""
    return bool(getattr(sys, "frozen", False)) and hasattr(sys, "_MEIPASS")


def docs_dir() -> Path:
    """The documentation (``docs/``): the repository's folder when run from source, the
    bundled copy (``<app>/_internal/docs``, ``Contents/Resources/docs``) in an installed
    build."""
    if is_frozen():
        return Path(vars(sys)["_MEIPASS"]) / "docs"
    # src/untitled3000/core/paths.py → repository root
    return Path(__file__).resolve().parents[3] / "docs"


def normalize_path(path: str | os.PathLike[str]) -> Path:
    r"""Absolute, normalised path without resolving symlinks (stable key for sessions).

    On Windows WSL paths get one canonical spelling: ``\\wsl$\Ubuntu\x\``,
    ``//wsl.localhost/Ubuntu/x`` and ``\\?\UNC\wsl$\Ubuntu\x`` all become
    ``\\wsl.localhost\Ubuntu\x`` (the distribution name keeps its spelling; :func:`path_key`
    folds its case like the rest of a Windows path). Pure string work, no file system access.
    """
    s = os.fspath(path)
    if IS_WINDOWS:
        wsl = wsl_parts(s)
        if wsl is not None:
            return wsl_path(*wsl)
    return Path(os.path.normpath(os.path.abspath(s)))


def wsl_parts(path: str | os.PathLike[str]) -> tuple[str, str] | None:
    r"""``(distro, linux_path)`` of a WSL path, ``None`` for anything else.

    Accepts ``\\wsl.localhost\<distro>\…`` and ``\\wsl$\<distro>\…`` with either kind of
    slash and the ``\\?\UNC\`` long-path prefix; the host is case-insensitive. ``linux_path``
    is absolute and normalised (``/``, ``/home/me``; ``..`` never climbs above ``/``).
    """
    s = os.fspath(path).replace("/", "\\")
    if s[:8].upper() == "\\\\?\\UNC\\":
        s = "\\\\" + s[8:]
    elif s[:2] != "\\\\" or s[2:4] in ("?\\", ".\\"):
        return None
    parts = s[2:].split("\\")
    if len(parts) < 2 or parts[0].casefold() not in _WSL_HOSTS or not parts[1]:
        return None
    rest = "/".join(p for p in parts[2:] if p)
    return parts[1], posixpath.normpath("/" + rest)


def wsl_path(distro: str, linux_path: str = "/") -> Path:
    r"""Windows path of ``linux_path`` inside WSL distribution ``distro``, canonical form:
    ``wsl_path("Ubuntu", "/home/me")`` → ``\\wsl.localhost\Ubuntu\home\me``; the root of
    the distribution keeps its trailing backslash (``\\wsl.localhost\Ubuntu\``)."""
    rest = posixpath.normpath("/" + linux_path.replace("\\", "/")).strip("/")
    return Path(f"\\\\{WSL_HOST}\\{distro}\\" + rest.replace("/", "\\"))


def is_wsl_path(path: str | os.PathLike[str]) -> bool:
    return wsl_parts(path) is not None


def is_unc_path(path: str | os.PathLike[str]) -> bool:
    r"""``path`` is spelled as a network (UNC) path: ``\\server\share\...``, the WSL forms
    ``\\wsl.localhost\...`` / ``\\wsl$\...`` and ``\\?\UNC\server\share``, with either kind
    of slash. ``\\?\C:\...`` and device paths (``\\.\pipe\x``) are not. Pure string
    analysis: no file system access and no drive type query (a mapped drive ``Z:\`` is not
    recognised here)."""
    s = os.fspath(path).replace("/", "\\")
    if s[:2] != "\\\\":
        return False
    if s[2:4] in ("?\\", ".\\"):
        return s[4:8].upper() == "UNC\\"
    return True


def display_name(path: str | os.PathLike[str]) -> str:
    r"""Short human name of a folder: its last component; for a WSL distribution root the
    distribution (``Ubuntu-22.04``); for a drive or another share root the whole path."""
    p = Path(path)
    if p.name:
        return p.name
    wsl = wsl_parts(p)
    if wsl is not None and wsl[1] == "/":
        return wsl[0]
    return str(p)


def path_key(path: str | os.PathLike[str], *, case_insensitive: bool = IS_WINDOWS) -> str:
    r"""Stable dictionary key for a path: normalised, case-folded where the OS ignores case.

    ``C:\Work\Proj\`` and ``c:\work\proj`` give the same key on Windows.
    """
    s = str(normalize_path(path))
    return s.casefold() if case_insensitive else s


def human_size(n: int, *, binary: bool = False) -> str:
    """``n`` bytes for a label: ``53.5 MB`` (powers of 1000, ``2 kB``, ``2.50 GB``) or, with
    ``binary``, powers of 1024 (``5 B``, ``2.0 KB``, ``3.0 MB``)."""
    if binary:
        size = float(n)
        for unit in ("B", "KB", "MB"):
            if size < 1024 or unit == "MB":
                return f"{n} B" if unit == "B" else f"{size:.1f} {unit}"
            size /= 1024
    if n < 1000 * 1000:
        return f"{n / 1000:.0f} kB"
    if n < 1000 * 1000 * 1000:
        return f"{n / 1e6:.1f} MB"
    return f"{n / 1e9:.2f} GB"


def key_inside(key: str, root_key: str) -> bool:
    """``key`` is ``root_key`` or below it (both :func:`path_key` values)."""
    return key == root_key or key.startswith(root_key.rstrip(r"\/") + os.sep)


def is_inside(path: str | os.PathLike[str], folder: str | os.PathLike[str]) -> bool:
    """``path`` is ``folder`` or lies below it (lexically; case-insensitive on Windows)."""
    return key_inside(path_key(path), path_key(folder))


def is_broad_folder(
    folder: str | os.PathLike[str], home: str | os.PathLike[str] | None = None
) -> bool:
    r"""The home folder, a folder above it, or a drive / file system / share root — too much
    to give a language server as the workspace of one loose file: it would index all of it
    (review W-20). In WSL: ``/``, ``/home``, ``/home/<user>`` and ``/root``."""
    p = normalize_path(folder)
    wsl = wsl_parts(p)
    if wsl is not None:
        parts = [s for s in wsl[1].split("/") if s]
        return (
            not parts or parts in (["home"], ["root"]) or (len(parts) == 2 and parts[0] == "home")
        )
    if p.parent == p:
        return True  # C:\, /, \\server\share\
    try:
        h = normalize_path(home if home is not None else Path.home())
    except RuntimeError:  # no home folder known
        return False
    key = path_key(p)
    return key == path_key(h) or any(key == path_key(a) for a in h.parents)


#: Names whose presence makes a folder the root of a project of its own: a file from outside
#: the window's project below such a folder gets that folder's language servers (its own
#: ``.venv``, ``pyproject.toml`` …) rather than the window project's.
PROJECT_MARKERS: tuple[str, ...] = (
    ".venv",
    "pyproject.toml",
    "setup.py",
    "setup.cfg",
    "package.json",
    "Cargo.toml",
    "go.mod",
    ".git",
    ".untitled/project.json",
)
#: Folders of installed dependencies and toolchains: a file below one of them (a definition
#: in a library, the standard library's sources) is no project of its own even though its
#: package has a marker (``node_modules/x/package.json``, the Rust sources' ``Cargo.toml``).
LIBRARY_FOLDERS = frozenset(
    {"site-packages", "dist-packages", "node_modules", "typeshed-fallback", ".rustup", ".cargo"}
)


def find_project_folder(
    folder: str | os.PathLike[str],
    *,
    exists: Callable[[str], bool] = os.path.exists,
    home: str | os.PathLike[str] | None = None,
) -> Path | None:
    """The nearest of ``folder`` and the folders above it holding one of
    :data:`PROJECT_MARKERS`; the walk stops before the first :func:`is_broad_folder` (the
    home folder, a drive root …, never returned). None below a :data:`LIBRARY_FOLDERS`
    folder. Blocking (one ``stat`` per marker and folder): call it off the GUI thread."""
    p = normalize_path(folder)
    if any(part.casefold() in LIBRARY_FOLDERS for part in p.parts):
        return None
    while not is_broad_folder(p, home):
        if any(exists(os.path.join(p, m)) for m in PROJECT_MARKERS):
            return p
        if p.parent == p:
            break
        p = p.parent
    return None


def classify_path(
    path: str | os.PathLike[str],
    *,
    drive_type: Callable[[str], DriveType] = platform.drive_type,
) -> PathClass:
    r"""``remote`` for paths whose change notifications cannot be trusted, else ``local``.

    Remote: UNC shares (``\\server\share``, ``\\?\UNC\server\share``) including WSL
    (``\\wsl.localhost\<distro>``, ``\\wsl$\<distro>``), and drive letters that ``drive_type``
    reports as ``remote`` (mapped network drives). Removable/unknown drives count as local.
    Pure string analysis plus one ``drive_type`` call — never touches the file system, so it
    is safe on the GUI thread. ``drive_type`` is injectable for tests.
    """
    s = os.fspath(path)
    if s[:2] in ("\\\\", "//"):
        s = s.replace("/", "\\")
        if s[2:4] in ("?\\", ".\\"):  # \\?\... long path / \\.\... device namespace
            rest = s[4:]
            if rest[:4].upper() == "UNC\\":
                return "remote"
            if len(rest) >= 2 and rest[1] == ":" and rest[0].isalpha():
                return _classify_drive(rest[0], drive_type)
            return "local"  # \\?\Volume{guid}\, \\.\pipe\, ...
        return "remote"
    if len(s) >= 2 and s[1] == ":" and s[0].isalpha():
        return _classify_drive(s[0], drive_type)
    if IS_WINDOWS:  # relative or drive-relative (\foo): resolve against the cwd's drive
        absolute = os.path.abspath(s)
        if absolute[:2] == "\\\\" or absolute[1:2] == ":":
            return classify_path(absolute, drive_type=drive_type)
        return "local"
    return "remote" if drive_type(s) == "remote" else "local"


def _classify_drive(letter: str, drive_type: Callable[[str], DriveType]) -> PathClass:
    return "remote" if drive_type(f"{letter.upper()}:\\") == "remote" else "local"


# ------------------------------------------------------------------ paths from elsewhere
_WIN_BAD = re.compile(r'[<>:"\\|?*\x00-\x1f]')
_WIN_RESERVED = re.compile(r"^(con|prn|aux|nul|com[0-9¹²³]|lpt[0-9¹²³])(\..*)?$", re.IGNORECASE)


def windows_safe(part: str) -> bool:
    """A file / folder name Windows can store (no ``<>:"\\|?*``, control characters, device
    names such as ``nul.txt``, trailing dots or spaces)."""
    return bool(part) and not (
        _WIN_BAD.search(part) or _WIN_RESERVED.match(part) or part[-1] in ". "
    )


def safe_parts(rel: str, *, windows: bool = IS_WINDOWS) -> list[str] | None:
    r"""The segments of ``rel`` — a ``/``-separated path from another system, relative to some
    root there — or ``None`` when one of them could leave the root it is joined to: ``..``,
    NUL, and on Windows every name Windows reads as something else (``C:`` a drive,
    ``\\host\share`` a server, ``con.py`` a device; see :func:`windows_safe`). Empty and
    ``.`` segments are dropped (``[]`` = the root itself)."""
    parts = [p for p in rel.split("/") if p not in ("", ".")]
    for p in parts:
        if p == ".." or "\0" in p or (windows and not windows_safe(p)):
            return None
    return parts


def safe_join(root: str | os.PathLike[str], rel: str, *, windows: bool = IS_WINDOWS) -> Path | None:
    r"""``root`` joined with ``rel`` (see :func:`safe_parts`), or ``None`` when a segment of
    ``rel`` could replace or leave ``root``. Use it for every path that comes from a
    container, a board, a plugin backend or a debug adapter:
    ``Path("C:/p").joinpath("\\\\evil\\s\\x.py")`` is ``\\evil\s\x.py``, and opening that
    connects to the server with the user's credentials."""
    parts = safe_parts(rel, windows=windows)
    if parts is None:
        return None
    return Path(root).joinpath(*parts)


def is_windows_path(p: str) -> bool:
    r"""``p`` is spelled like a Windows path: a drive (``C:``) or a UNC / device path
    (``\host``, ``//host``). Decides which rules a path from another system follows."""
    return (len(p) >= 2 and p[1] == ":") or p.startswith(("\\\\", "//"))


def rel_under(
    path: str,
    root: str,
    *,
    windows: bool | None = None,
    case_sensitive: bool | None = None,
) -> str | None:
    r"""``path`` relative to ``root`` with ``/`` separators (``""`` = the root itself),
    ``None`` when ``path`` is not inside it. Both are normalised first (``..`` resolved) and
    compared name by name, so ``/ab`` is not under ``/a``. ``windows`` picks the rules (default:
    :func:`is_windows_path` of either argument); ``case_sensitive`` defaults to False for
    Windows paths and True for POSIX ones. WSL UNC paths are compared by distribution (case
    insensitive) and Linux path. Purely lexical: no file system access."""
    wp, wr = wsl_parts(path), wsl_parts(root)
    if wp is not None or wr is not None:
        if wp is None or wr is None or wp[0].casefold() != wr[0].casefold():
            return None
        return rel_under(wp[1], wr[1], windows=False, case_sensitive=case_sensitive)
    if windows is None:
        windows = is_windows_path(root) or is_windows_path(path)
    mod, sep = (ntpath, "\\") if windows else (posixpath, "/")
    fold = not (case_sensitive if case_sensitive is not None else not windows)
    p_parts = mod.normpath(path).split(sep)
    r_parts = mod.normpath(root).rstrip(sep).split(sep)
    if len(p_parts) < len(r_parts):
        return None
    # name by name: casefold() may change a name's length ("Straße" -> "strasse")
    for a, b in zip(p_parts, r_parts, strict=False):
        if (a.casefold() != b.casefold()) if fold else (a != b):
            return None
    rest = p_parts[len(r_parts) :]
    return "/".join(rest) if rest != [""] else ""


def foreign_unc(path: str | os.PathLike[str], *, windows: bool = IS_WINDOWS) -> bool:
    r"""On Windows: ``path`` reaches another computer or a device — ``\\host\share\…``,
    ``//host/…``, ``\\?\UNC\host\…``, ``\\.\pipe\…``, ``\\.\COM3``. WSL paths
    (``\\wsl.localhost\…``, ``\\wsl$\…``) and long local paths (``\\?\C:\…``) are not
    foreign. Always ``False`` elsewhere (``//x`` is a local path on POSIX)."""
    if not windows:
        return False
    s = os.fspath(path).replace("/", "\\")
    if s[:2] != "\\\\" or wsl_parts(s) is not None:
        return False
    if s[2:4] == "?\\":
        rest = s[4:]
        return not (len(rest) >= 3 and rest[0].isalpha() and rest[1:3] == ":\\")
    return True


def openable_from_remote(
    path: str | os.PathLike[str],
    roots: Iterable[str | os.PathLike[str] | None] = (),
    *,
    windows: bool = IS_WINDOWS,
) -> bool:
    r"""May the editor open ``path``, a file name another program reported (a debug adapter's
    stack frame — the adapter may run in a container the user does not control)? Yes unless
    it is :func:`foreign_unc` and outside every one of ``roots`` (the project, the
    configuration's local roots: a project on a share keeps working)."""
    if not foreign_unc(path, windows=windows):
        return True
    p = ntpath.normcase(ntpath.normpath(os.fspath(path)))
    for root in roots:
        if not root:
            continue
        r = ntpath.normcase(ntpath.normpath(os.fspath(root))).rstrip("\\")
        if p == r or p.startswith(r + "\\"):
            return True
    return False


# == protocol paths (host <-> claude target) =================================================
class PathNotMappable(ValueError):
    """A path that has no counterpart on the other side (another distribution, a network
    share inside a WSL target, a relative path without a working directory …)."""


@dataclass(frozen=True, slots=True)
class PathMapper:
    r"""Translates paths between the editor (host) and the ``claude`` process (target).

    ``distro=None`` is the identity mapper (Windows, Linux and macOS targets: ``claude``
    sees the same file system as the editor; paths are only normalised). For a WSL target:

    * ``to_target``: ``\\wsl.localhost\<distro>\home\me\p`` and ``\\wsl$\<distro>\…`` (any
      slash, ``\\?\UNC\`` prefix, any host case) → ``/home/me/p``; a Windows drive path
      ``C:\Work\x`` → ``/mnt/c/Work/x`` (WSL's automount; ``mount_root`` when
      ``/etc/wsl.conf`` moves it); another distribution, a network share or a drive path
      whose ``..`` climbs above the drive's root (``C:\..\etc``) →
      :class:`PathNotMappable`.
    * ``to_host``: ``/home/me/p`` → ``\\wsl.localhost\<distro>\home\me\p`` (canonical form);
      ``/mnt/c/Work/x`` → ``C:\Work\x``; relative paths are taken relative to ``cwd``.
      A path that already is a host path is accepted as well — a ``claude`` in WSL sends
      ``openDiff`` paths as Windows paths for a ``runningInWindows`` lock: a UNC path of
      this distribution (any spelling) → canonical UNC, another distribution →
      :class:`PathNotMappable`, ``C:\…`` → normalised.

    ``..`` is resolved lexically and never climbs above ``/``. Pure string work — no file
    system access, safe on the GUI thread.
    """

    distro: str | None = None
    mount_root: str = "/mnt"

    @property
    def identity(self) -> bool:
        return self.distro is None

    def to_target(self, path: str | os.PathLike[str]) -> str:
        """The path as ``claude`` must see it (protocol messages, lock file)."""
        s = os.fspath(path)
        if self.distro is None:
            return str(normalize_host_path(s))
        parts = wsl_parts(s)
        if parts is not None:
            if parts[0].casefold() != self.distro.casefold():
                raise PathNotMappable(f"{s} is in WSL distribution {parts[0]}, not {self.distro}")
            return parts[1]
        drive = _drive_path(s)
        if drive is None:
            raise PathNotMappable(f"{s} is not reachable from WSL distribution {self.distro}")
        letter, rest = drive
        rest = posixpath.normpath(rest) if rest else "."
        if rest == ".." or rest.startswith("../"):  # C:\..\etc would become /etc
            raise PathNotMappable(f"{s} leaves the root of drive {letter.upper()}:")
        root = self.mount_root.strip("/")
        return posixpath.normpath(f"/{root}/{letter.lower()}/{rest}".replace("//", "/"))

    def to_host(self, path: str, *, cwd: str | None = None) -> Path:
        """The editor's path of a path ``claude`` sent (relative ones against ``cwd``, a
        target path)."""
        if self.distro is None:
            if not _is_absolute_host(path):
                if cwd is None:
                    raise PathNotMappable(f"relative path {path!r} without a working directory")
                path = os.path.join(cwd, path)
            return normalize_host_path(path)
        parts = wsl_parts(path)
        if parts is not None:
            if parts[0].casefold() != self.distro.casefold():
                raise PathNotMappable(
                    f"{path} is in WSL distribution {parts[0]}, not {self.distro}"
                )
            return wsl_path(self.distro, parts[1])
        drive = _drive_path(path)
        if drive is not None:
            letter, rest = drive
            return Path(
                f"{letter.upper()}:\\" + posixpath.normpath("/" + rest)[1:].replace("/", "\\")
            )
        p = path.replace("\\", "/")
        if not p.startswith("/"):
            if cwd is None:
                raise PathNotMappable(f"relative path {path!r} without a working directory")
            p = posixpath.join(cwd, p)
        p = posixpath.normpath("/" + p.lstrip("/"))
        root = posixpath.normpath("/" + self.mount_root.strip("/"))
        prefix = root.rstrip("/") + "/"
        if p.startswith(prefix):
            first, _, rest = p[len(prefix) :].partition("/")
            if len(first) == 1 and first.isalpha():
                return Path(f"{first.upper()}:\\" + rest.replace("/", "\\"))
        return wsl_path(self.distro, p)


def normalize_host_path(path: str) -> Path:
    # like normalize_path, but WSL paths get their canonical spelling on any OS
    parts = wsl_parts(path)
    return wsl_path(*parts) if parts is not None else normalize_path(path)


def _drive_path(s: str) -> tuple[str, str] | None:
    r"""``("C", "Work/x")`` for ``C:\Work\x`` / ``C:/Work/x`` / ``\\?\C:\Work\x``."""
    t = s.replace("/", "\\")
    if t[:4] == "\\\\?\\":
        t = t[4:]
    drive, rest = ntpath.splitdrive(t)
    if len(drive) != 2 or drive[1] != ":" or not drive[0].isalpha():
        return None
    return drive[0], rest.replace("\\", "/").strip("/")


def _is_absolute_host(path: str) -> bool:
    return os.path.isabs(path) or wsl_parts(path) is not None or _drive_path(path) is not None
