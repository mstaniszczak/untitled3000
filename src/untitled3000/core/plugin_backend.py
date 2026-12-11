"""Plugin backends (API 1.2.0), the pure part: restart policy, the runner's command line,
``ctx.backend(...)`` arguments against ``plugin.json``, the project's interpreter, and how
the backend's paths map to the editor's (:class:`BackendPaths`, API 1.3.0).

The process side (``api/backend_runtime``), the protocol and the lifecycle are described in
``docs/dev/plugin-backends.md``; ``services/plugin_backend.py`` runs it. Test vectors:
``tests/vectors/plugin_backend/``.
"""

from __future__ import annotations

import hashlib
import ntpath
import posixpath
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass
from pathlib import PurePath, PurePosixPath, PureWindowsPath
from typing import Any

from untitled3000.core.paths import PathMapper, PathNotMappable, safe_parts, wsl_parts
from untitled3000.core.plugin_manifest import NAME_RE, BackendContribution

# protocol (JSON-RPC 2.0 notifications besides the plugin's own methods)
READY = "$/ready"  # backend → editor: setup() returned
PROGRESS = "$/progress"  # backend → editor: {"id": request id, "value": …}
SHUTDOWN = "$/shutdown"  # editor → backend: stop now
CANCEL = "$/cancelRequest"  # editor → backend: {"id": request id}

# lifecycle
MAX_CRASHES = 3  # crashes within CRASH_WINDOW_S before the backend is given up
CRASH_WINDOW_S = 60.0
RESTART_BACKOFF_S = 0.5  # the first restart's delay, doubled for each recent crash
STOP_GRACE_S = 2.0  # after $/shutdown, before the process tree is killed

ENVS = ("plugin", "project")


@dataclass(frozen=True, slots=True)
class CrashDecision:
    """What to do after a crash: ``crashes`` = the crash times still counted (oldest first,
    this one included); ``delay`` = restart after that many seconds, None = give up."""

    crashes: tuple[float, ...]
    delay: float | None


def after_crash(
    crashes: Sequence[float],
    now: float,
    *,
    max_crashes: int = MAX_CRASHES,
    window: float = CRASH_WINDOW_S,
    backoff: float = RESTART_BACKOFF_S,
) -> CrashDecision:
    """A crash at ``now`` after the earlier ``crashes``: crashes older than ``window``
    seconds are forgotten; the ``max_crashes``-th within the window gives up, earlier ones
    restart after ``backoff * 2 ** (n - 1)`` seconds (n = crashes counted)."""
    kept = (*(t for t in crashes if now - t <= window), now)
    if len(kept) >= max_crashes:
        return CrashDecision(kept, None)
    return CrashDecision(kept, backoff * 2 ** (len(kept) - 1))


def runner_argv(
    python: Sequence[str],
    runner: str,
    *,
    plugin_dir: str,
    module: str,
    name: str,
    args: Sequence[str] = (),
) -> list[str]:
    """The command line that starts a backend: ``python`` (an interpreter, or a prefix such
    as ``wsl.exe -d Ubuntu -- python3``), the runner folder, then its options."""
    out = [*python, runner, "--plugin-dir", plugin_dir, "--module", module, "--name", name]
    if args:
        out += ["--", *args]
    return out


class BackendArgsError(ValueError):
    """``ctx.backend(...)`` was called with arguments that cannot work."""


@dataclass(frozen=True, slots=True)
class BackendRequest:
    """What ``ctx.backend(...)`` asks for, checked (:func:`check_backend`)."""

    name: str
    module: str
    env: str
    args: tuple[str, ...]
    restart: bool


def check_backend(
    name: Any,
    module: Any,
    env: Any,
    args: Any,
    restart: Any,
    declared: Collection[BackendContribution] = (),
) -> BackendRequest:
    """``ctx.backend(name, module=…, env=…, args=…, restart=…)`` against the backends the
    plugin's ``plugin.json`` declares; raises :class:`BackendArgsError` (``TypeError`` for a
    value of the wrong type) with a message for the plugin author."""
    if not isinstance(name, str) or not NAME_RE.match(name):
        raise BackendArgsError(
            f"backend name {name!r}: use lower case letters, digits and _ (starting with a letter)"
        )
    if env not in ENVS:
        raise BackendArgsError(f'env must be "plugin" or "project", not {env!r}')
    if isinstance(args, str) or not all(isinstance(a, str) for a in args):
        raise TypeError("args must be a list of strings")
    if not isinstance(restart, bool):
        raise TypeError(f"restart must be a bool, not {type(restart).__name__}")
    decl = next((b for b in declared if b.name == name), None)
    if module is None:
        if decl is None:
            raise BackendArgsError(
                f"backend {name!r}: give module=… (plugin.json declares no backend of that name)"
            )
        module = decl.module
    if not isinstance(module, str) or not all(p.isidentifier() for p in module.split(".")):
        raise BackendArgsError(f"module {module!r} must be a module name like 'backend.server'")
    if decl is not None:
        if module != decl.module:
            raise BackendArgsError(
                f"backend {name!r}: plugin.json declares module {decl.module!r}, not {module!r}"
            )
        if env not in decl.envs:
            raise BackendArgsError(
                f"backend {name!r}: plugin.json allows env {' / '.join(decl.envs)}, not {env!r}"
            )
    return BackendRequest(name, module, env, tuple(args), restart)


# -- the project's interpreter ---------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class PythonChoice:
    """Where the project's Python is: ``path`` (a file), or ``command`` (a name to look up
    on PATH); ``error`` (``"not_found"``: the configured one does not exist,
    ``"no_project_python"``: nothing configured and no ``.venv`` / ``venv``); ``source``:
    ``"config"`` or ``"venv"``."""

    path: str | None = None
    command: str | None = None
    source: str = ""
    error: str | None = None


def _pure(windows: bool) -> type[PurePath]:
    return PureWindowsPath if windows else PurePosixPath


def venv_python_path(venv: str, *, windows: bool) -> str:
    """The interpreter inside a virtual environment folder."""
    P = _pure(windows)
    return str(P(venv) / "Scripts" / "python.exe") if windows else str(P(venv) / "bin" / "python")


def python_candidates(root: str, configured: Any, *, windows: bool) -> list[str]:
    """The paths :func:`project_python` asks about (whether each is a file or a folder)."""
    P = _pure(windows)
    if isinstance(configured, dict):
        configured = configured.get("interpreter")  # pyright: ignore[reportUnknownMemberType]
    out: list[str] = []
    if isinstance(configured, str) and configured.strip():
        p = P(configured.strip())
        p = p if p.is_absolute() else P(root) / p
        out += [str(p), venv_python_path(str(p), windows=windows)]
    for name in (".venv", "venv"):
        out.append(venv_python_path(str(P(root) / name), windows=windows))
    return out


def project_python(
    root: str,
    configured: Any,
    *,
    files: Collection[str],
    dirs: Collection[str],
    windows: bool,
) -> PythonChoice:
    """The project interpreter for ``env: "project"``: ``project.json`` ``"python"``
    (``configured``: a path to an interpreter or a venv folder — relative to ``root`` — or
    a command name, or ``{"interpreter": …}``), else ``<root>/.venv``, else ``<root>/venv``.
    Never anything else (no ``PATH`` fallback: a backend must not run in a Python the
    project did not choose). ``files`` / ``dirs``: the paths that exist."""
    P = _pure(windows)
    if isinstance(configured, dict):
        configured = configured.get("interpreter")  # pyright: ignore[reportUnknownMemberType]
    if isinstance(configured, str) and configured.strip():
        value = configured.strip()
        has_dir = "/" in value or (windows and ("\\" in value or ":" in value))
        p = P(value)
        if has_dir or str(P(root) / value) in dirs:
            if not p.is_absolute():
                p = P(root) / p
            if str(p) in dirs:
                exe = venv_python_path(str(p), windows=windows)
                return PythonChoice(exe, source="config") if exe in files else _missing()
            return PythonChoice(str(p), source="config") if str(p) in files else _missing()
        return PythonChoice(command=value, source="config")
    for name in (".venv", "venv"):
        exe = venv_python_path(str(P(root) / name), windows=windows)
        if exe in files:
            return PythonChoice(exe, source="venv")
    return PythonChoice(error="no_project_python")


def _missing() -> PythonChoice:
    return PythonChoice(error="not_found", source="config")


# -- transports (env "project": a WSL distribution, a Docker container) -----------------------
COPY_ROOT = "/tmp/u3k-plugins"  # the old shared location (vectors); see COPY_SCRIPT
COMPLETE_MARKER = ".complete"  # written last: a copy without it is incomplete

#: The shell script (``sh -c COPY_SCRIPT u3k <plugin> <hash> check|install``) that keeps the
#: copies of the runner + a backend's package inside a WSL distribution / a container, run
#: as the user the backend runs as. The copies live in a folder of that user only:
#: ``$HOME/.cache/u3k-plugins`` (``/tmp/u3k-plugins-<uid>`` when there is no writable home),
#: made with ``umask 077`` and refused unless it belongs to the user and nobody else may
#: write to it. ``check`` prints ``dest:<folder>`` and, for a finished copy whose files
#: all belong to the user, are no symbolic links and are not group / world writable,
#: ``sha256sum`` lines of its files (:func:`verify_copy` compares them with the expected
#: hash); a copy that fails that is deleted. ``install`` unpacks a tar stream from stdin
#: (``tar -o``: owned by the user) into a fresh temporary folder, removes group / world
#: write access, adds :data:`COMPLETE_MARKER` and moves it into place.
COPY_SCRIPT = r"""set -eu
umask 077
plugin=$1 digest=$2 mode=$3
uid=$(id -u)
if [ -n "${HOME:-}" ] && [ "$HOME" != / ] && [ -d "$HOME" ] && [ -w "$HOME" ]; then
  base=$HOME/.cache/u3k-plugins
else
  base=/tmp/u3k-plugins-$uid
fi
mkdir -p "$base/$plugin"
mine() {
  set -- $(ls -ldn "$1")
  [ "$3" = "$uid" ] || return 1
  case $1 in ?????w????*|????????w?*) return 1;; esac
}
for d in "$base" "$base/$plugin"; do
  [ ! -L "$d" ] && mine "$d" || { echo "not private: $d" >&2; exit 3; }
done
dest=$base/$plugin/$digest
echo "dest:$dest"
if [ "$mode" = check ]; then
  bad=x
  if [ -d "$dest" ] && [ -f "$dest/.complete" ]; then
    bad=$(find "$dest" \( ! -user "$uid" -o -type l -o -perm -020 -o -perm -002 \) -print)
  fi
  if [ -z "$bad" ]; then
    cd "$dest" && find . -type f ! -name .complete -exec sha256sum {} +
  else
    rm -rf "$dest"
    echo missing
  fi
  exit 0
fi
tmp=$dest.tmp.$$
rm -rf "$tmp"
mkdir -p "$tmp"
(umask 022 && tar -x -o -f - -C "$tmp")  # files 0644, folders 0755
chmod -R go-w "$tmp"
: > "$tmp/.complete"
rm -rf "$dest"
mv "$tmp" "$dest"
"""


def parse_copy_answer(text: str) -> tuple[str | None, list[tuple[str, str]] | None]:
    """``(folder, [(relative path, sha256 hex)] or None)`` from :data:`COPY_SCRIPT`'s
    output; None as the listing: no usable copy there (``missing``, or unreadable)."""
    dest: str | None = None
    files: list[tuple[str, str]] = []
    usable = True
    for line in text.splitlines():
        if line.startswith("dest:"):
            dest = line[5:]
        elif line.strip() == "missing":
            usable = False
        elif line.strip():
            digest, sep, path = line.partition("  ")
            if not sep or len(digest) != 64 or not path.startswith("./"):
                usable = False
                continue
            files.append((path[2:], digest.lower()))
    return dest, (files if usable and dest else None)


def verify_copy(listing: list[tuple[str, str]] | None, digest: str) -> bool:
    """The files listed by ``check`` are exactly the copy named ``digest``
    (:func:`content_hash`)."""
    return listing is not None and content_hash(listing) == digest


def backend_transport(
    *,
    in_wsl: bool,
    python_configured: bool,
    docker_service: str,
    has_venv: bool,
    compose_present: bool,
) -> str | None:
    """Where an ``env: "project"`` backend runs: ``"local"``, ``"wsl"`` (the project is
    inside a WSL distribution) or ``"docker"`` (in a container of the project's compose
    setup); None = no project Python. In order: ``project.json`` ``"python"`` (this machine
    / the distribution) → ``project.json`` ``"docker": {"service": …}`` → a ``.venv`` /
    ``venv`` in the project → a compose file → none."""
    here = "wsl" if in_wsl else "local"
    if python_configured:
        return here
    if docker_service:
        return "docker"
    if has_venv:
        return here
    if compose_present:
        return "docker"
    return None


def content_hash(files: Iterable[tuple[str, str]]) -> str:
    """The name of a copy of the runner + a backend package: 16 hex digits of SHA-256 over
    the sorted ``(relative POSIX path, SHA-256 hex of the content)`` pairs — another content
    gives another folder, so a copy is made again only when something changed."""
    h = hashlib.sha256()
    for path, digest in sorted(files):
        h.update(f"{path}\0{digest}\n".encode())
    return h.hexdigest()[:16]


def copy_target(plugin: str, digest: str, base: str = COPY_ROOT) -> str:
    """The folder of a copy below ``base``: ``<base>/<plugin>/<hash>``
    (``backend_runtime/``, ``plugin/<package>``, :data:`COMPLETE_MARKER`). The transports
    use the per-user folder :data:`COPY_SCRIPT` chooses."""
    return f"{base}/{plugin}/{digest}"


# -- paths: the editor's side ↔ the backend's side (API 1.3.0) --------------------------------
@dataclass(frozen=True, slots=True)
class BackendPaths:
    r"""How a backend sees the editor's files (``Backend.local_path`` / ``remote_path``).

    * ``"local"``: the same file system — paths are only normalised;
    * ``"wsl"``: inside WSL distribution ``distro`` — ``\\wsl.localhost\<distro>\home\me``
      ↔ ``/home/me``, ``C:\Work`` ↔ ``/mnt/c/Work`` (``mount_root`` when ``/etc/wsl.conf``
      moves the drives);
    * ``"docker"``: in a container, through its bind ``mounts`` — ``(editor folder,
      container folder)`` pairs; the most specific one wins, paths outside every mount have
      no counterpart.

    ``windows``: the editor's paths follow Windows rules (``\`` separators, drive letters,
    case-insensitive). ``cwd``: the backend's working directory in its own spelling —
    relative paths it reports are taken relative to it. Pure string work, no file system
    access."""

    kind: str = "local"
    cwd: str | None = None
    windows: bool = False
    distro: str | None = None
    mount_root: str = "/mnt"
    mounts: tuple[tuple[str, str], ...] = ()

    def to_local(self, remote: str) -> str | None:
        """The editor's path of a path the backend uses (None: no counterpart)."""
        if not _plain(remote):
            return None
        if self.kind == "wsl":
            try:
                return str(PathMapper(self.distro, self.mount_root).to_host(remote, cwd=self.cwd))
            except PathNotMappable:
                return None
        if self.kind == "docker":
            p = remote if remote.startswith("/") else posixpath.join(self.cwd or "/", remote)
            p = posixpath.normpath(p)
            best: tuple[int, str | None] | None = None
            for local, container in self.mounts:
                rest = _under(p, posixpath.normpath(container), posixpath, fold=False)
                if rest is not None and (best is None or len(container) > best[0]):
                    best = (len(container), self._join(local, rest))
            return best[1] if best else None  # best[1] None: an unsafe name (see _join)
        return self._editor(remote)

    def to_remote(self, local: str) -> str | None:
        """The backend's path of an editor path (None: the backend cannot reach it)."""
        if not _plain(local):
            return None
        if self.kind == "wsl":
            try:
                return PathMapper(self.distro, self.mount_root).to_target(local)
            except PathNotMappable:
                return None
        if self.kind == "docker":
            path = self._editor(local)
            if path is None:
                return None
            best: tuple[int, str] | None = None
            for host, container in self.mounts:
                root = self._editor(host)
                rest = _under(path, root, self._mod, fold=self.windows) if root else None
                if rest is not None and (best is None or len(root or "") > best[0]):
                    joined = posixpath.join(container, rest) if rest else container
                    best = (len(root or ""), posixpath.normpath(joined))
            return best[1] if best else None
        return self._editor(local)

    @property
    def _mod(self) -> Any:
        return ntpath if self.windows else posixpath

    def _editor(self, path: str) -> str | None:
        """An editor path, absolute (relative: against ``cwd``) and normalised."""
        mod = self._mod
        parts = wsl_parts(path) if self.windows else None
        if parts is not None:  # one spelling: \\wsl.localhost\<distro>\…
            return "\\\\wsl.localhost\\" + parts[0] + "\\" + parts[1].strip("/").replace("/", "\\")
        absolute = mod.isabs(path) and (not self.windows or bool(ntpath.splitdrive(path)[0]))
        if not absolute:
            if self.cwd is None:
                return None
            path = mod.join(self.cwd, path)
        return mod.normpath(path)

    def _join(self, root: str, rest: str) -> str | None:
        r"""``root`` + a container's relative path; ``None`` when a segment would leave
        ``root`` (``..``; on Windows a drive, ``\\host\share``, a device name: see
        :func:`~untitled3000.core.paths.safe_parts`)."""
        parts = safe_parts(rest, windows=self.windows)
        if parts is None:
            return None
        if not parts:
            return root
        if self.windows:
            return ntpath.join(root, "\\".join(parts))
        return posixpath.join(root, *parts)


def _plain(path: object) -> bool:
    return isinstance(path, str) and bool(path) and "\0" not in path


def _under(path: str, root: str, mod: Any, *, fold: bool) -> str | None:
    """``path`` relative to ``root`` (POSIX separators; "" = the root itself), None when it
    is not inside."""
    sep = "\\" if mod is ntpath else "/"
    base = root.rstrip(sep)
    if not base:  # the file system's root
        return path[1:].replace("\\", "/") if path.startswith(sep) else None
    # compared name by name: casefold() may change a name's length ("Straße" → "strasse")
    p_parts, r_parts = path.split(sep), base.split(sep)
    if len(p_parts) < len(r_parts):
        return None
    for a, b in zip(p_parts, r_parts, strict=False):
        if (a.casefold() != b.casefold()) if fold else (a != b):
            return None
    rest = p_parts[len(r_parts) :]
    return "/".join(rest).replace("\\", "/") if rest != [""] else ""
