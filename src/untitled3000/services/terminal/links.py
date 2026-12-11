r"""File links in terminal output — the pure half (no wx, no file system).

:func:`find_links` finds what *may* be a file reference in one (logical) terminal line:

* a Python traceback frame — ``File "path", line 12``;
* a ``file:`` URL — ``file:///home/me/x.py``, optionally ``#L12`` / ``:12:3``;
* a path with a position — ``path:12``, ``path:12:3``, ``path(12)``, ``path(12,3)``,
  ``path#L12`` (compilers, linters, grep, pytest, Claude Code) — absolute (``C:\x``,
  ``\\server\share\x``, ``/x``) or relative (``src/x.py``, ``./x``, ``x.py``);
* a bare path with a file extension or a separator (``feeds/views.py``).

``http(s)://`` URLs are never file links. Whether a candidate really is a link is decided by
the caller: the path is mapped the way the terminal sees the file system (a WSL terminal
prints Linux paths, a compose terminal container paths) and only an existing file becomes a
link — checked off the GUI thread, cached (``ui/terminal/manager.py``).

Checking a path on a network share means connecting to its server (on Windows SMB, which
also offers the user's credentials), so :func:`host_paths` never returns a path on a share
(``\\server\share\…``, ``file://server/…``, ``\\?\UNC\…``) or a device path
(``\\.\pipe\…``): a program's output must not make the editor contact a server when the
mouse passes over a line. Allowed: WSL (``\\wsl.localhost``, ``\\wsl$``) and the shares
the terminal itself works on (``trusted``: the project's, the terminal folder's).

Positions are string indices into the line (``end`` exclusive); lines / columns 1-based as
printed (``0`` = none).
"""

from __future__ import annotations

import os
import posixpath
import re
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import unquote

from untitled3000.core.paths import IS_WINDOWS, PathMapper, PathNotMappable

if TYPE_CHECKING:
    from untitled3000.core.docker import ContainerMapper

MAX_LINE = 4096  # characters of a line that are searched
MAX_LINKS = 64  # candidates per line

_TRACEBACK = re.compile(r'File "(?P<path>[^"\r\n]+)", line (?P<line>\d+)')
_URL = re.compile(r"\b[a-zA-Z][a-zA-Z0-9+.\-]*://[^\s\"'<>`]+")
_SEG = r"[\w.\-@+$%=~,]"
_PATH = re.compile(
    r"(?P<path>"
    r"(?:[A-Za-z]:[\\/]|\\\\|/|~[\\/]|\.{1,2}[\\/])?"  # drive, UNC, root, home, ./ ../
    rf"(?:{_SEG}+[\\/])*{_SEG}+"
    r")"
    r"(?:"
    r":(?P<line>\d+)(?::(?P<col>\d+))?"
    r"|\((?P<pline>\d+)(?:,\s*(?P<pcol>\d+))?\)"
    r"|#L(?P<hline>\d+)(?:-\d+)?"
    r")?"
)
_EXT = re.compile(r"\.[A-Za-z_][A-Za-z0-9_+\-]{0,11}$")
_STRIP = ".,;:"
#: Hosts of network paths that stay on this computer: WSL's file system.
LOCAL_SHARE_HOSTS = ("wsl.localhost", "wsl$")


@dataclass(frozen=True, slots=True)
class LinkMatch:
    start: int
    end: int
    path: str  # as printed (a file: URL already decoded to its path)
    line: int = 0
    col: int = 0


def _int(*values: str | None) -> int:
    for v in values:
        if v:
            return int(v)
    return 0


def _looks_like_file(path: str, has_position: bool) -> bool:
    if not path or path in (".", "..", "~") or path.isdigit():
        return False
    last = re.split(r"[\\/]", path.rstrip("\\/"))[-1]
    has_sep = any(c in path for c in "\\/")
    if has_position:
        return bool(last) and (has_sep or "." in last)
    return bool(last) and _EXT.search(last) is not None and not last.startswith(".")


def find_links(text: str) -> list[LinkMatch]:
    """File-link candidates in ``text`` (one logical line), in order, never overlapping."""
    text = text[:MAX_LINE]
    out: list[LinkMatch] = []
    taken: list[tuple[int, int]] = []

    def free(a: int, b: int) -> bool:
        return all(b <= s or a >= e for s, e in taken)

    def add(m: LinkMatch) -> None:
        if len(out) < MAX_LINKS and free(m.start, m.end):
            out.append(m)
            taken.append((m.start, m.end))

    for m in _TRACEBACK.finditer(text):
        add(LinkMatch(m.start(), m.end(), m.group("path"), int(m.group("line"))))
    for m in _URL.finditer(text):
        url = m.group(0).rstrip(_STRIP + ")]}")
        if url[:5].lower() == "file:":
            path, line, col = _file_url(url)
            if path:
                add(LinkMatch(m.start(), m.start() + len(url), path, line, col))
        taken.append((m.start(), m.start() + len(url)))  # http(s) etc.: never a file
    for m in _PATH.finditer(text):
        path = m.group("path")
        line = _int(m.group("line"), m.group("pline"), m.group("hline"))
        col = _int(m.group("col"), m.group("pcol"))
        start, end = m.start(), m.end()
        if not line:
            stripped = path.rstrip(_STRIP)
            end -= len(path) - len(stripped)
            path = stripped
        if start > 0 and text[start - 1] in "\\/:":
            continue  # the middle of something else (a URL host, a drive we skipped)
        if _looks_like_file(path, bool(line)):
            add(LinkMatch(start, end, path, line, col))
    out.sort(key=lambda lm: lm.start)
    return out


def host_paths(
    path: str,
    *,
    mapper: PathMapper,
    cwds: Sequence[str] = (),
    container: ContainerMapper | None = None,
    container_cwd: str = "",
    trusted: Sequence[str | os.PathLike[str]] = (),
    windows: bool = IS_WINDOWS,
) -> list[Path]:
    """The editor paths a printed ``path`` may mean, most likely first (none: it cannot be
    a file the editor can open).

    * a compose terminal (``container``): a container path — relative ones against
      ``container_cwd`` — through the service's bind mounts;
    * otherwise the terminal's :class:`PathMapper` (WSL: Linux → ``\\\\wsl.localhost``
      paths; identity elsewhere), relative paths against each of ``cwds`` (as the terminal
      sees them: its start folder, the project root).

    Paths on a network share or a device are left out — checking them would contact the
    server — except WSL paths and those on the share of a ``trusted`` folder
    (:func:`may_probe`; Windows only)."""
    out: list[Path] = []
    if container is not None:
        p = path.replace("\\", "/")
        if not p.startswith("/"):
            if not container_cwd:
                return []
            p = posixpath.join(container_cwd, p)
        found = container.to_editor(p)
        if found is not None:
            out.append(found)
    else:
        for cwd in [*cwds] or [None]:
            try:
                host = mapper.to_host(path, cwd=cwd)
            except PathNotMappable, ValueError:
                continue
            if host not in out:
                out.append(host)
    shares = {s for s in (remote_share(os.fspath(t)) for t in trusted) if s}
    return [p for p in out if may_probe(str(p), shares, windows=windows)]


def remote_share(path: str) -> str | None:
    r"""The share ``\\host\share`` (case-folded) a Windows path lies on, whatever its
    spelling (``//host/share/x``, ``\\?\UNC\host\share\x``); ``""`` for a device or another
    namespace (``\\.\pipe\x``, ``\\?\Volume{…}\x``); ``None`` for a local path (``C:\x``,
    ``\\?\C:\x``, a relative or a POSIX path)."""
    s = path.replace("/", "\\")
    if not s.startswith("\\\\"):
        return None
    if s[2:4] in ("?\\", ".\\"):
        rest = s[4:]
        if len(rest) >= 2 and rest[1] == ":" and rest[0].isalpha():
            return None
        if rest[:4].upper() != "UNC\\":
            return ""
        s = "\\\\" + rest[4:]
    host, _, tail = s[2:].partition("\\")
    if not host:
        return ""
    share = tail.split("\\", 1)[0]
    return f"\\\\{host}\\{share}".casefold()


def may_probe(
    path: str, trusted_shares: Collection[str] = (), *, windows: bool = IS_WINDOWS
) -> bool:
    r"""Whether looking at ``path`` on disk stays on this computer: anything but a network
    or a device path (Windows only); WSL paths (``\\wsl.localhost\…``, ``\\wsl$\…``) and
    paths on one of ``trusted_shares`` (:func:`remote_share` values) are fine too."""
    if not windows:
        return True
    share = remote_share(path)
    if share is None:
        return True
    if not share:
        return False
    host = share[2:].split("\\", 1)[0]
    return host in LOCAL_SHARE_HOSTS or share in trusted_shares


def _file_url(url: str) -> tuple[str, int, int]:
    rest = url[5:]
    line = col = 0
    frag = ""
    if "#" in rest:
        rest, frag = rest.split("#", 1)
    m = re.match(r"^L(\d+)", frag)
    if m:
        line = int(m.group(1))
    else:
        m = re.search(r":(\d+)(?::(\d+))?$", rest)
        if m:
            line, col = int(m.group(1)), _int(m.group(2))
            rest = rest[: m.start()]
    if rest.startswith("//"):
        host, _, p = rest[2:].partition("/")
        p = "/" + p
        if host and host.lower() != "localhost":
            return "//" + unquote(host) + unquote(p), line, col
    else:
        p = rest
    p = unquote(p)
    if re.match(r"^/[A-Za-z]:(/|$)", p):
        p = p[1:]
    return p, line, col
