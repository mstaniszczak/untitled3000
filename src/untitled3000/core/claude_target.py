r"""The seam between the integrated terminal and the Claude Code IDE bridge (pure, no wx).

The terminal starts the real ``claude`` CLI; the bridge (an MCP server on a local
WebSocket) is what that CLI talks to. Both sides meet in this module, so neither has to
know the other's internals (ARCHITECTURE §9b "The seam"):

* :class:`ClaudeTarget` — one ``claude`` process the terminal started (or is about to
  start): project, terminal id, pid, where it runs (Windows, a WSL distribution, or a
  native Linux / macOS host), the bridge endpoint it should use and the lock file that
  announces it. Created by the terminal **before** the process is spawned
  (:func:`make_target`), registered in a :class:`TargetRegistry`, completed by the bridge
  (:meth:`ClaudeTarget.with_bridge`) and by the terminal (:meth:`ClaudeTarget.with_pid`).
* :class:`PathMapper` — every path that crosses the protocol (open file, diffs,
  at-mentions, diagnostics, workspace folders) goes through the target's mapper: UNC
  ``\\wsl.localhost\<distro>\…`` / ``\\wsl$\<distro>\…`` ↔ Linux paths for WSL, identity
  elsewhere. Built on :mod:`untitled3000.core.paths` like the git transport.
* :func:`bridge_env` + :func:`launch_spec` — how the bridge's environment reaches
  ``claude``: the PTY environment block on Windows / Linux / macOS; into WSL either
  ``env K=V …`` on the ``wsl.exe --exec`` command line or ``WSLENV``.
* :func:`lock_dir` / :func:`lock_file_path` / :func:`lock_file_content` — where the lock
  file goes and what it contains, as far as it is known.
* :func:`choose_transport` — which address the bridge binds and ``claude`` connects to
  (loopback, or the Windows host address of a NAT-mode WSL VM — never ``0.0.0.0``).
  Detecting the WSL networking mode and that address: :mod:`untitled3000.core.wsl_env` +
  :mod:`untitled3000.services.wsl_env` (``WslNetwork.transport()``).
* :class:`PromptSink` — how the action UI hands a prompt to a running ``claude``: "type
  this when it is idle at its prompt", else queue or refuse. Interface only.

**What Claude Code does — verified against 2.1.332** (:data:`VERIFIED_CLAUDE_VERSION`;
its bundled JavaScript, identical in the Windows and the Linux build, plus end-to-end
probes: a throwaway WebSocket server, a lock file in a temporary ``CLAUDE_CONFIG_DIR``,
``claude`` started in a pseudo terminal without credentials, so it could not send a model
request; details in ``docs/dev/wsl-networking.md``). The IDE protocol is not documented for
third-party editors, so re-check these when the pinned version changes:

* **Lock directories scanned**: ``$CLAUDE_CONFIG_DIR/ide`` (default ``~/.claude/ide``)
  **and**, when ``CLAUDE_CONFIG_DIR`` is set, ``~/.claude/ide`` as well — so
  ``~/.claude/ide`` is always scanned. A ``claude`` inside WSL also scans
  ``$USERPROFILE/.claude/ide`` (converted to ``/mnt/<drive>/…``; asked from
  ``powershell.exe`` when the variable is missing) and ``/mnt/c/Users/*/.claude/ide``
  (every Windows user, hard-coded ``/mnt/c``). Every ``*.lock`` file, newest first
  (re-read 2026-11-29: the bundle's ``ICo()``).
* **What the model can use**: of the IDE's tools only ``getDiagnostics`` and
  ``executeCode`` — every other ``mcp__ide__*`` tool is filtered out; ``openFile`` is never
  called. ``openDiff`` is called by Claude Code itself in the permission question of an
  Edit / Write (global config ``diffTool`` ``"auto"``, any connected IDE), followed by
  ``close_tab`` after every answer (``docs/dev/claude-bridge.md``).
* **Lock fields read**: ``workspaceFolders``, ``pid``, ``ideName`` (display only),
  ``transport`` (``"ws"`` → ``ws://<host>:<port>``, anything else → legacy SSE
  ``http://<host>:<port>/sse``), ``runningInWindows`` (``true`` = the IDE runs on Windows),
  ``authToken``; the port comes from the file name. No host field exists.
* **Host**: ``CLAUDE_CODE_IDE_HOST_OVERRIDE`` when set; else ``127.0.0.1`` — except for a
  ``claude`` inside WSL reading a lock with ``runningInWindows: true``: then the default
  gateway (``ip route show | grep -i default``) if a TCP connect to ``gateway:port``
  succeeds within 500 ms, else ``127.0.0.1``.
* **Connection**: WebSocket to ``/`` with subprotocol ``mcp`` and the header
  ``X-Claude-Code-Ide-Authorization: <authToken>``; then MCP ``initialize`` (protocol
  ``2025-11-25``), ``notifications/initialized``, a notification ``ide_connected``
  ``{"pid": <claude's pid>}`` and ``tools/list``. Proxies: loopback bypasses
  ``HTTPS_PROXY``; any other host (the NAT host address) goes through it unless listed in
  ``NO_PROXY``.
* **Choosing the IDE**: ``claude`` auto-connects when ``CLAUDE_CODE_SSE_PORT`` is set (or
  ``CLAUDE_CODE_AUTO_CONNECT_IDE=true`` / the ``autoConnectIde`` setting / a VS Code or
  JetBrains terminal); it polls for up to 30 s for exactly one matching lock. The lock
  whose port equals ``CLAUDE_CODE_SSE_PORT`` matches regardless of its folders; otherwise
  a workspace folder must contain the cwd (Linux paths matched; UNC folders in a
  ``runningInWindows`` lock did not match in the probe).
* **pid / stale locks**: before searching, ``claude`` *deletes* lock files it considers
  stale — unreadable ones, and those whose ``pid`` is not alive **outside WSL**; inside
  WSL a dead (= Windows) pid is fine if the port answers on the host chosen above. So a
  ``claude`` in a NAT-mode distribution deletes Windows-side locks whose bridge only
  listens on 127.0.0.1: the bridge must re-create its lock file when it disappears.
* ``ENABLE_IDE_INTEGRATION`` is not read by 2.1.332 (kept: harmless, the official
  integrations set it). ``CLAUDE_CODE_SSE_PORT`` is removed from the environment of the
  commands ``claude`` runs.
* With ``runningInWindows: true`` a ``claude`` in WSL converts the file path of
  ``openDiff`` to a Windows path (``wslpath -w`` → ``\\wsl.localhost\<distro>\…``) — the
  bridge must accept host paths too (:meth:`PathMapper.to_host` does).

Still unknown (``UNVERIFIED`` below): the ``-i`` login shell and non-POSIX login shells;
mirrored networking end to end (not testable on a NAT machine — derived from the code).
"""

from __future__ import annotations

import ipaddress
import json
import ntpath
import os
import posixpath
import shlex
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal, Protocol

from untitled3000.core.disposable import Disposable

# PathMapper / PathNotMappable moved to core.paths; re-exported here until 0.10.0.
from untitled3000.core.paths import (
    PathMapper,
    PathNotMappable,  # noqa: F401
    normalize_host_path,
    path_key,
    rel_under,
    wsl_parts,
    wsl_path,
)
from untitled3000.core.wsl import WSL_EXE_ENV
from untitled3000.platform import IS_WINDOWS

#: Where ``claude`` runs: a Windows process, inside a WSL distribution (the editor runs on
#: Windows), or a native process on Linux / macOS.
type EnvKind = Literal["windows", "wsl", "posix"]

LOOPBACK = "127.0.0.1"

#: The Claude Code version the facts in this module were checked against.
VERIFIED_CLAUDE_VERSION = "2.1.332"

# -- environment variables (verified in 2.1.332) --------------------------------------------
#: The bridge's port: ``claude`` auto-connects and picks the lock file with this port.
ENV_PORT = "CLAUDE_CODE_SSE_PORT"
#: Set by the official integrations; not read by 2.1.332 (harmless).
ENV_ENABLE = "ENABLE_IDE_INTEGRATION"
#: The host ``claude`` connects to for every lock file (beats its own choice).
ENV_HOST_OVERRIDE = "CLAUDE_CODE_IDE_HOST_OVERRIDE"
#: ``true`` = auto-connect without ``CLAUDE_CODE_SSE_PORT``; ``false`` = never.
ENV_AUTO_CONNECT = "CLAUDE_CODE_AUTO_CONNECT_IDE"
#: Claude Code's configuration directory (default ``~/.claude``); lock files are read
#: from ``$CLAUDE_CONFIG_DIR/ide`` **and** ``~/.claude/ide``.
ENV_CONFIG_DIR = "CLAUDE_CONFIG_DIR"

#: Lock files live in ``<home>/.claude/ide/<port>.lock`` (always scanned).
LOCK_SUBDIR = (".claude", "ide")
LOCK_TRANSPORT = "ws"
#: Lock-file flag: the IDE runs on Windows (a ``claude`` inside WSL then tries the
#: distribution's default gateway, tolerates the invisible pid, converts paths).
LOCK_RUNNING_IN_WINDOWS = "runningInWindows"
#: Where a ``claude`` inside WSL also looks for lock files: ``/mnt/c/Users/<user>/.claude/ide``
#: for every Windows user (hard-coded ``/mnt/c``, regardless of the automount root).
WSL_WINDOWS_USERS = "/mnt/c/Users"
IDE_NAME = "Untitled 3000"
#: Header of the WebSocket handshake that carries the lock file's ``authToken``
#: (``claude`` sends it as ``X-Claude-Code-Ide-Authorization``; HTTP header names are
#: case-insensitive).
AUTH_HEADER = "x-claude-code-ide-authorization"
#: WebSocket subprotocol ``claude`` offers (the bridge should accept it).
WS_SUBPROTOCOL = "mcp"


# == the target ==============================================================================
@dataclass(frozen=True, slots=True)
class BridgeEndpoint:
    """Where the bridge listens (``bind_host``) and what ``claude`` connects to
    (``connect_host``) — see :func:`choose_transport`. The token never appears in reprs or
    in the environment; it is written to the lock file only."""

    port: int
    auth_token: str = field(repr=False)
    bind_host: str = LOOPBACK
    connect_host: str = LOOPBACK
    #: the Claude Code hook listener on the same hosts (``core/claude_hooks.py``); None =
    #: no hooks for this launch (``agent_changes.cli_hooks`` off)
    hooks_port: int | None = None
    hooks_token: str = field(default="", repr=False)
    #: what the listener serves: the hook events (``agent_changes.cli_hooks``) and / or the
    #: MCP endpoint of the agent's review guide (``review.agent_guide``); ``claude`` gets the
    #: flags of what is on (``core.claude_hooks.claude_argv``)
    hooks_events: bool = True
    guide: bool = False


@dataclass(frozen=True, slots=True)
class ClaudeTarget:
    r"""One ``claude`` process started by the terminal.

    * ``project_root`` / ``cwd`` — editor paths (``cwd`` = the folder the terminal opens in:
      the project root or a folder inside it);
    * ``terminal_id`` — the terminal's id for the PTY (unique per window);
    * ``kind`` — ``windows`` | ``wsl`` | ``posix``; for ``wsl`` also ``distro`` and
      ``linux_cwd`` (the cwd as the distribution sees it);
    * ``pid`` — of the spawned process, once known;
    * ``bridge`` / ``lock_file`` — filled in by the bridge before the spawn;
    * ``mapper`` — translates every protocol path (:class:`PathMapper`);
    * ``config_dir`` — ``CLAUDE_CONFIG_DIR`` of the launch as configured (the profile's env
      → ``.untitled/project.json`` → ``claude.config_dir``, unexpanded: ``~/.claude-cp``),
      or the editor's own variable when ``config_inherited``; ``""`` = Claude Code's
      default folder (:func:`config_dir_label`).

    Immutable: ``with_pid`` / ``with_bridge`` return updated copies; the
    :class:`TargetRegistry` holds the current one.
    """

    project_root: Path
    terminal_id: str
    kind: EnvKind
    cwd: Path
    mapper: PathMapper
    distro: str | None = None
    linux_cwd: str | None = None
    pid: int | None = None
    bridge: BridgeEndpoint | None = None
    lock_file: Path | None = None
    config_dir: str = ""
    config_inherited: bool = False

    def __post_init__(self) -> None:
        if self.kind == "wsl":
            if not self.distro or not self.linux_cwd or self.mapper.distro != self.distro:
                raise ValueError("a WSL target needs a distro, a Linux cwd and its mapper")
        elif self.distro is not None or not self.mapper.identity:
            raise ValueError(f"a {self.kind} target has no WSL distribution")

    @property
    def target_cwd(self) -> str:
        """The working directory as ``claude`` sees it."""
        return self.linux_cwd if self.linux_cwd is not None else str(self.cwd)

    @property
    def workspace_folders(self) -> list[str]:
        """``workspaceFolders`` of the lock file: the project root as the target sees it."""
        return [self.mapper.to_target(self.project_root)]

    def with_pid(self, pid: int | None) -> ClaudeTarget:
        return replace(self, pid=pid)

    def with_bridge(self, bridge: BridgeEndpoint | None, lock_file: Path | None) -> ClaudeTarget:
        return replace(self, bridge=bridge, lock_file=lock_file)


def config_dir_label(target: ClaudeTarget) -> str:
    """Which configuration folder (login, settings) that ``claude`` uses, for the tab's
    tool tip and *Claude: Show Bridge Status*: ``config: ~/.claude-cp``,
    ``config: D:\\cc (inherited)``, ``config: default (~/.claude)``."""
    if not target.config_dir:
        return "config: default (~/.claude)"
    return f"config: {target.config_dir}" + (" (inherited)" if target.config_inherited else "")


def make_target(
    project_root: str | os.PathLike[str],
    terminal_id: str,
    *,
    cwd: str | os.PathLike[str] | None = None,
    kind: EnvKind | None = None,
    distro: str | None = None,
    mount_root: str = "/mnt",
    is_windows: bool = IS_WINDOWS,
) -> ClaudeTarget:
    r"""The target for a Claude Code (or shell) profile started in ``cwd`` (default: the
    project root).

    Without ``kind`` the location decides: a WSL path (``\\wsl.localhost\<distro>\…``,
    ``\\wsl$\<distro>\…``) → ``wsl`` in **that** distribution (never wsl.exe's default),
    anything else → ``windows`` on Windows, ``posix`` elsewhere. Overrides (from the
    project's settings): ``kind="windows"`` runs the Windows ``claude`` even on a WSL path;
    ``kind="wsl"`` with ``distro`` runs a Windows-drive project inside that distribution
    (cwd via ``/mnt/<drive>``). Inconsistent combinations raise :class:`ValueError`.
    """
    root = normalize_host_path(os.fspath(project_root))
    where = normalize_host_path(os.fspath(cwd)) if cwd is not None else root
    in_wsl = wsl_parts(where)
    if kind is None:
        kind = "posix" if not is_windows else "wsl" if in_wsl is not None else "windows"
    if kind == "posix" and is_windows:
        raise ValueError("posix targets exist only on Linux / macOS")
    if kind in ("windows", "wsl") and not is_windows:
        raise ValueError(f"{kind} targets exist only on Windows")
    if kind != "wsl":
        if distro is not None:
            raise ValueError(f"a {kind} target has no WSL distribution")
        return ClaudeTarget(root, terminal_id, kind, where, PathMapper())
    if in_wsl is not None:
        if distro is not None and distro.casefold() != in_wsl[0].casefold():
            raise ValueError(f"{where} is in WSL distribution {in_wsl[0]}, not {distro}")
        distro = in_wsl[0]
    if not distro:
        raise ValueError("a WSL target outside a WSL path needs a distribution")
    mapper = PathMapper(distro, mount_root)
    return ClaudeTarget(
        root, terminal_id, "wsl", where, mapper, distro=distro, linux_cwd=mapper.to_target(where)
    )


class TargetRegistry:
    """The live targets of a window, by terminal id — where the bridge finds the ``claude``
    processes the terminal started (and the action UI the target of a project).

    The terminal adds a target before spawning, updates it (pid, bridge) and removes it
    when the process ends. Listeners get ``(old, new)``: ``old is None`` on
    add, ``new is None`` on remove. GUI thread only.

    **The active target** of a project (:meth:`active_for`) is the Claude Code the editor
    talks to when a project has several: the one whose terminal was focused or that an
    action used last (:meth:`set_active`), else the newest. Selections and at-mentions go
    to it only; ``on_active_change(listener(project_root))`` follows it.
    """

    def __init__(self) -> None:
        self._targets: dict[str, ClaudeTarget] = {}
        self._listeners: list[Callable[[ClaudeTarget | None, ClaudeTarget | None], None]] = []
        self._active: dict[str, str] = {}  # project key → terminal id
        self._active_listeners: list[Callable[[Path], None]] = []

    def add(self, target: ClaudeTarget) -> None:
        if target.terminal_id in self._targets:
            raise ValueError(f"terminal {target.terminal_id!r} already has a target")
        self._targets[target.terminal_id] = target
        self._notify(None, target)

    def update(self, target: ClaudeTarget) -> None:
        old = self._targets.get(target.terminal_id)
        if old is None:
            raise KeyError(target.terminal_id)
        self._targets[target.terminal_id] = target
        self._notify(old, target)

    def remove(self, terminal_id: str) -> ClaudeTarget | None:
        old = self._targets.pop(terminal_id, None)
        if old is not None:
            key = path_key(old.project_root)
            was_active = self._active.get(key) == terminal_id
            if was_active:
                del self._active[key]
            self._notify(old, None)
            if was_active or self.for_project(old.project_root):
                self._notify_active(old.project_root)
        return old

    # -- the active target ------------------------------------------------------------------
    def set_active(self, terminal_id: str) -> bool:
        """Make this target its project's active one (its terminal was focused, an action
        used it); ``True`` when that changed anything."""
        t = self._targets.get(terminal_id)
        if t is None:
            return False
        key = path_key(t.project_root)
        if self._active.get(key) == terminal_id:
            return False
        self._active[key] = terminal_id
        self._notify_active(t.project_root)
        return True

    def chosen_for(self, root: str | os.PathLike[str] | None) -> ClaudeTarget | None:
        """The target explicitly made active in this project (``None``: none chosen yet or
        it ended)."""
        if root is None:
            return None
        tid = self._active.get(path_key(normalize_host_path(os.fspath(root))))
        return self._targets.get(tid) if tid is not None else None

    def active_for(self, root: str | os.PathLike[str] | None) -> ClaudeTarget | None:
        """The project's active target: the chosen one, else the newest (``None``: the
        project has none)."""
        chosen = self.chosen_for(root)
        if chosen is not None:
            return chosen
        mine = self.for_project(root)
        return mine[-1] if mine else None

    def on_active_change(self, listener: Callable[[Path], None]) -> Disposable:
        self._active_listeners.append(listener)

        def remove() -> None:
            if listener in self._active_listeners:
                self._active_listeners.remove(listener)

        return Disposable(remove)

    def _notify_active(self, root: Path) -> None:
        for fn in list(self._active_listeners):
            fn(root)

    def get(self, terminal_id: str) -> ClaudeTarget | None:
        return self._targets.get(terminal_id)

    def all(self) -> list[ClaudeTarget]:
        return list(self._targets.values())

    def for_project(self, root: str | os.PathLike[str] | None) -> list[ClaudeTarget]:
        """Targets of one project, oldest first."""
        if root is None:
            return []
        key = path_key(normalize_host_path(os.fspath(root)))
        return [t for t in self._targets.values() if path_key(t.project_root) == key]

    def on_change(
        self, listener: Callable[[ClaudeTarget | None, ClaudeTarget | None], None]
    ) -> Disposable:
        self._listeners.append(listener)

        def remove() -> None:
            if listener in self._listeners:
                self._listeners.remove(listener)

        return Disposable(remove)

    def _notify(self, old: ClaudeTarget | None, new: ClaudeTarget | None) -> None:
        for fn in list(self._listeners):
            fn(old, new)


# == environment and command lines ===========================================================
def bridge_env(target: ClaudeTarget) -> dict[str, str]:
    """Environment that makes ``claude`` connect to the target's bridge without ``/ide``:
    ``CLAUDE_CODE_SSE_PORT`` (selects our lock file and turns auto-connect on) +
    ``ENABLE_IDE_INTEGRATION=true``; for a WSL target also
    ``CLAUDE_CODE_IDE_HOST_OVERRIDE=<connect_host>`` — without it ``claude`` guesses the
    host (the default gateway for a ``runningInWindows`` lock, which in mirrored mode is
    the LAN router) and falls back to 127.0.0.1. Empty without a bridge. Never contains
    the auth token (``claude`` reads it from the lock file)."""
    if target.bridge is None:
        return {}
    env = {ENV_PORT: str(target.bridge.port), ENV_ENABLE: "true"}
    if target.kind == "wsl":
        env[ENV_HOST_OVERRIDE] = target.bridge.connect_host
    return env


#: Runs ``argv`` (``"$@"``) through the user's login shell inside WSL, so the PATH set up in
#: ``~/.profile`` / ``~/.bashrc`` applies (``claude`` installed via npm / nvm or the native
#: installer is usually only on that PATH; ``wsl.exe --exec`` starts no shell at all).
#: ``sh -c LOGIN_SCRIPT u3k claude …`` → ``$SHELL -l -i -c 'exec "$0" "$@"' claude …``.
#: UNVERIFIED: ``-i`` (needed for an nvm set up in ``~/.bashrc``) and non-POSIX login
#: shells (fish has no ``$0`` / ``"$@"``).
LOGIN_SCRIPT = 'exec "${SHELL:-/bin/sh}" -l -i -c \'exec "$0" "$@"\' "$@"'


def wslenv(names: Iterable[str], existing: str | None = None) -> str:
    """``WSLENV`` value forwarding ``names`` from the Windows environment into WSL
    (``NAME/u``: only Windows → WSL), appended to ``existing`` entries without duplicates."""
    entries = [e for e in (existing or "").split(":") if e]
    have = {e.split("/", 1)[0] for e in entries}
    for name in names:
        if name not in have:
            entries.append(f"{name}/u")
            have.add(name)
    return ":".join(entries)


@dataclass(frozen=True, slots=True)
class LaunchSpec:
    """What the terminal hands to the PTY: argv, the complete environment block and the
    cwd of the spawned process (``None`` = inherit; WSL targets get their Linux cwd from
    ``--cd``). ``display`` is a readable command line for logs / titles."""

    argv: tuple[str, ...]
    env: dict[str, str]
    cwd: Path | None
    display: str


def launch_spec(
    target: ClaudeTarget,
    argv: Sequence[str] | None,
    *,
    base_env: Mapping[str, str],
    env: Mapping[str, str] | None = None,
    wsl_exe: str = "wsl.exe",
    env_via: Literal["argv", "wslenv"] = "argv",
    login: bool = True,
    secret_env: Mapping[str, str] | None = None,
) -> LaunchSpec:
    """The PTY launch of ``argv`` (a Claude Code or shell profile) for ``target``.

    ``env`` (the profile's variables) and :func:`bridge_env` are merged over ``base_env``.

    * ``windows`` / ``posix``: ``argv`` unchanged, the variables in the environment block,
      cwd = ``target.cwd``.
    * ``wsl``: ``wsl.exe -d <distro> --cd <linux cwd> --exec …``. Windows variables do not
      reach Linux programs, so ours cross either as ``env K=V …`` on the command line
      (``env_via="argv"``, the mechanism the git transport uses) or through ``WSLENV``
      (``"wslenv"``). ``login`` runs ``argv`` through the login shell
      (:data:`LOGIN_SCRIPT`). ``argv=None`` = the distribution's login shell itself
      (``wsl.exe -d <distro> --cd <cwd>``; variables via ``WSLENV``). ``WSL_UTF8=1`` keeps
      wsl.exe's own messages readable in the terminal.

    ``secret_env`` (the hook token) never goes on a command line: the environment block,
    for WSL forwarded with ``WSLENV`` whatever ``env_via`` says.
    """
    extra = {**(env or {}), **bridge_env(target)}
    secret = dict(secret_env or {})
    if target.kind != "wsl":
        if not argv:
            raise ValueError("a non-WSL launch needs a command")
        block = {**base_env, **extra, **secret}
        return LaunchSpec(tuple(argv), block, target.cwd, shlex.join(argv))
    assert target.distro is not None and target.linux_cwd is not None
    head = [wsl_exe, "-d", target.distro, "--cd", target.linux_cwd]
    block = {**base_env, **WSL_EXE_ENV}
    shown = ["wsl.exe", "-d", target.distro, "--cd", target.linux_cwd]
    if argv is None or env_via == "wslenv":
        if extra:
            block.update(extra)
            block["WSLENV"] = wslenv(extra, base_env.get("WSLENV"))
        pairs: list[str] = []
    else:
        pairs = [f"{k}={v}" for k, v in extra.items()]
    if secret:
        block.update(secret)
        block["WSLENV"] = wslenv(secret, block.get("WSLENV"))
    if argv is None:
        return LaunchSpec(tuple(head), block, None, shlex.join(shown))
    tail = ["sh", "-c", LOGIN_SCRIPT, "u3k", *argv] if login else list(argv)
    full = [*head, "--exec", *(["env", *pairs] if pairs else []), *tail]
    return LaunchSpec(tuple(full), block, None, shlex.join([*shown, *argv]))


# == lock file ===============================================================================
def lock_dir(
    target: ClaudeTarget,
    *,
    home: str | os.PathLike[str] | None = None,
    linux_home: str | None = None,
    config_dir: str | None = None,
) -> Path:
    r"""Directory ``claude`` scans for lock files, as an editor path.

    * ``windows`` — ``%USERPROFILE%\.claude\ide`` (``home`` defaults to ``Path.home()``);
    * ``posix`` — ``~/.claude/ide``;
    * ``wsl`` — the distribution's ``~/.claude/ide`` through
      ``\\wsl.localhost\<distro>\…``; ``linux_home`` is the distribution user's ``$HOME``
      (asked inside the distribution — not here, it may boot it:
      ``services.wsl_env.WslEnvironment.detect(distro).home``).

    ``config_dir`` (the value of ``CLAUDE_CONFIG_DIR`` in ``claude``'s environment; a Linux
    path for WSL) replaces ``~/.claude``. Not needed: ``claude`` scans ``~/.claude/ide`` even
    when ``CLAUDE_CONFIG_DIR`` points elsewhere (verified, 2.1.332).

    A ``claude`` inside WSL would also find a lock in the Windows user's
    ``%USERPROFILE%\.claude\ide`` (it scans ``/mnt/c/Users/*/.claude/ide``), but the
    distribution's own directory does not depend on the automount and is invisible to
    Windows ``claude`` processes (which would otherwise list it in ``/ide``).
    """
    if target.kind == "wsl":
        assert target.distro is not None
        if config_dir is None:
            if not linux_home or not linux_home.startswith("/"):
                raise ValueError("a WSL lock directory needs the distribution's $HOME")
            config_dir = posixpath.join(linux_home, LOCK_SUBDIR[0])
        return wsl_path(target.distro, posixpath.join(config_dir, LOCK_SUBDIR[1]))
    base = Path(config_dir) if config_dir else Path(home or Path.home()) / LOCK_SUBDIR[0]
    return base / LOCK_SUBDIR[1]


def lock_file_path(
    target: ClaudeTarget,
    port: int,
    *,
    home: str | os.PathLike[str] | None = None,
    linux_home: str | None = None,
    config_dir: str | None = None,
) -> Path:
    """``<lock dir>/<port>.lock`` (see :func:`lock_dir`)."""
    d = lock_dir(target, home=home, linux_home=linux_home, config_dir=config_dir)
    return d / f"{port}.lock"


def lock_file_content(
    target: ClaudeTarget,
    *,
    editor_pid: int,
    ide_name: str = IDE_NAME,
    running_in_windows: bool | None = None,
) -> dict[str, Any]:
    """The lock file's JSON object: ``pid`` (the editor's process), ``workspaceFolders``
    (as the target sees them: Linux paths for WSL), ``ideName``, ``transport`` (``"ws"``),
    ``authToken`` and, for a WSL target, ``runningInWindows: true`` (all verified,
    2.1.332; there is no host field).

    ``runningInWindows`` (default: ``True`` for ``wsl`` targets, absent otherwise) makes a
    ``claude`` inside WSL keep the lock although it cannot see the editor's pid (it checks
    the port instead), try the distribution's gateway as the host when
    ``CLAUDE_CODE_IDE_HOST_OVERRIDE`` is not set (a ``claude`` the user started by hand), and
    send ``openDiff`` paths as Windows paths. Outside WSL ``claude`` ignores it and deletes
    a lock whose ``pid`` is not alive — ``editor_pid`` must be a live editor process.
    """
    if target.bridge is None:
        raise ValueError("the target has no bridge endpoint yet")
    data: dict[str, Any] = {
        "pid": editor_pid,
        "workspaceFolders": target.workspace_folders,
        "ideName": ide_name,
        "transport": LOCK_TRANSPORT,
        "authToken": target.bridge.auth_token,
    }
    if running_in_windows is None:
        running_in_windows = target.kind == "wsl"
    if running_in_windows:
        data[LOCK_RUNNING_IN_WINDOWS] = True
    return data


def lock_file_text(
    target: ClaudeTarget,
    *,
    editor_pid: int,
    ide_name: str = IDE_NAME,
    running_in_windows: bool | None = None,
) -> str:
    return json.dumps(
        lock_file_content(
            target, editor_pid=editor_pid, ide_name=ide_name, running_in_windows=running_in_windows
        )
    )


# == transport ===============================================================================
#: WSL networking modes as ``wslinfo --networking-mode`` reports them (``None`` = unknown).
type NetworkingMode = Literal["nat", "mirrored", "virtioproxy", "none"]


@dataclass(frozen=True, slots=True)
class Transport:
    """Decision of :func:`choose_transport`: ``bind_host`` / ``connect_host`` are ``None``
    when ``claude`` cannot reach the editor (``reason`` says why — tell the user)."""

    bind_host: str | None
    connect_host: str | None
    reason: str

    @property
    def ok(self) -> bool:
        return self.bind_host is not None


def choose_transport(
    kind: EnvKind,
    *,
    networking_mode: str | None = None,
    host_ip: str | None = None,
) -> Transport:
    """Where the bridge listens and what ``claude`` connects to. The auth token is
    mandatory in every case.

    ===========================  =====================================================
    target                       decision
    ===========================  =====================================================
    windows / posix              127.0.0.1 (same machine)
    wsl, ``mirrored``            127.0.0.1 (shared by Windows and the VM)
    wsl, ``none``                unreachable (the distribution has no network)
    wsl, ``nat`` / other / None  ``host_ip`` = the Windows host's address on the WSL
                                 virtual network (the VM's default gateway), bound on
                                 that interface only; unreachable without a usable one
    ===========================  =====================================================

    A usable ``host_ip`` is a unicast address — never ``0.0.0.0`` / ``::`` (all
    interfaces), loopback (not reachable from a NAT VM), multicast or broadcast.
    Detecting the mode and the address: ``core.wsl_env.WslNetwork.transport()``.

    Measured (NAT, Windows 11 26200 / WSL 3.0.1): a Windows listener on 127.0.0.1 is
    refused from inside the distribution; on the host address it is reachable only when
    the Windows firewall has an inbound allow rule for the editor (otherwise the connect
    times out) — the first ``listen()`` there shows Windows' "allow this app" prompt. The
    ``connect_host`` reaches ``claude`` as ``CLAUDE_CODE_IDE_HOST_OVERRIDE``
    (:func:`bridge_env`); Claude Code's own choice for a ``runningInWindows`` lock (the
    default gateway, else 127.0.0.1) is the same address in NAT mode.
    """
    if kind != "wsl":
        return Transport(LOOPBACK, LOOPBACK, "local process")
    mode = (networking_mode or "").strip().lower() or None
    if mode == "mirrored":
        return Transport(LOOPBACK, LOOPBACK, "WSL mirrored networking shares 127.0.0.1")
    if mode == "none":
        return Transport(None, None, "the WSL distribution has no networking")
    label = mode or "unknown"
    if not host_ip:
        return Transport(None, None, f"WSL {label} networking: the Windows host address is unknown")
    try:
        ip = ipaddress.ip_address(host_ip.strip())
    except ValueError:
        return Transport(None, None, f"not an IP address: {host_ip!r}")
    bad = (
        ip.is_unspecified
        or ip.is_loopback
        or ip.is_multicast
        or (ip.version == 4 and int(ip) == 0xFFFFFFFF)
    )
    if bad:
        return Transport(None, None, f"{ip} cannot be used as the WSL host address")
    return Transport(str(ip), str(ip), f"WSL {label} networking: the Windows host address")


# == prompt injection ========================================================================
type SendStatus = Literal["sent", "queued", "refused", "input"]
#: What to do when Claude Code's input already holds text: ``refuse`` (answer ``input``
#: with the text, the caller asks the user), ``replace`` it, or ``append`` to it.
type InputMode = Literal["refuse", "replace", "append"]
type PromptEventKind = Literal["queued", "sent", "expired", "cancelled", "dropped", "failed"]


@dataclass(frozen=True, slots=True)
class SendResult:
    """``sent`` (typed into the PTY now), ``queued`` (Claude Code is busy: typed once it is
    idle at its prompt again — ``replaced`` when this prompt took the place of an older
    waiting one), ``input`` (Claude Code's input already holds ``draft``; nothing was
    typed) or ``refused`` (``reason``: no such terminal, process ended, a dialog is open,
    busy and queueing not allowed …)."""

    status: SendStatus
    reason: str = ""
    draft: str = ""
    replaced: bool = False


@dataclass(frozen=True, slots=True)
class WaitingPrompt:
    """The one prompt waiting for a busy Claude Code (per terminal)."""

    terminal_id: str
    text: str
    queued_at: float
    expires_at: float


@dataclass(frozen=True, slots=True)
class PromptEvent:
    """What happened to a waiting prompt: ``queued``, ``sent`` (typed after all),
    ``expired``, ``cancelled`` or ``dropped`` (``reason``: the input was not empty any more,
    a newer prompt replaced it, the process ended …); ``failed``: a prompt answered ``sent``
    was not typed after all (``reason``: Claude Code's input could not be cleared)."""

    kind: PromptEventKind
    terminal_id: str
    reason: str = ""


class PromptSink(Protocol):
    """The terminal's side of prompt injection — the only way the action UI reaches a
    running ``claude``.

    ``send_when_idle`` types ``text`` (a trailing line break = press Enter: submit) into the
    target's PTY only while ``claude`` is idle at its prompt with an **empty** input (one
    bracketed paste, never interleaved with its own input handling). While it is busy
    (working, still printing, starting) the text waits (``queue=True``; at most one prompt
    per terminal — a new one replaces it; it expires) or is refused. Text already in its
    input is never mixed with ours unless ``if_input`` says so. Implementations live with
    the terminal; GUI thread only, never blocks.
    """

    def send_when_idle(
        self,
        target: ClaudeTarget,
        text: str,
        *,
        queue: bool = True,
        if_input: InputMode = "refuse",
    ) -> SendResult: ...


class RefusingPromptSink:
    """A :class:`PromptSink` without a terminal: refuses everything (before the terminal
    exists, and for tests of the action UI)."""

    def __init__(self, reason: str = "no terminal is running Claude Code") -> None:
        self.reason = reason
        self.calls: list[tuple[str, str]] = []

    def send_when_idle(
        self,
        target: ClaudeTarget,
        text: str,
        *,
        queue: bool = True,
        if_input: InputMode = "refuse",
    ) -> SendResult:
        self.calls.append((target.terminal_id, text))
        return SendResult("refused", self.reason)


def mention_ref(
    target: ClaudeTarget,
    path: str | os.PathLike[str],
    line_start: int | None = None,
    line_end: int | None = None,
) -> str:
    """The ``@path#L12-30`` reference Claude Code itself puts into its input for an
    ``at_mentioned`` notification (2.1.332: the path relative to its working directory,
    ``#L<a>`` for one line, 1-based) — typed as part of a prompt it attaches those lines.
    ``line_start`` / ``line_end`` are 0-based and inclusive; none = the whole file. Paths
    outside the working directory stay absolute (as ``claude`` sees them); a path with
    white space is quoted (``@"a b.py"``). :class:`PathNotMappable` when the target cannot
    see the file."""
    full = target.mapper.to_target(path)
    cwd = target.target_cwd
    if target.kind in ("wsl", "posix"):
        rel = posixpath.relpath(full, cwd) if _inside(full, cwd, posixpath) else full
    else:
        rel = ntpath.relpath(full, cwd) if _inside(full, cwd, ntpath) else full
        rel = rel.replace("\\", "/")
    if any(c.isspace() for c in rel):
        rel = '"' + rel.replace('"', "") + '"'
    if line_start is None:
        return f"@{rel}"
    a = line_start + 1
    b = max(line_start, line_end if line_end is not None else line_start) + 1
    return f"@{rel}#L{a}" if a == b else f"@{rel}#L{a}-{b}"


def _inside(path: str, folder: str, mod: Any) -> bool:
    return rel_under(path, folder, windows=mod is ntpath) is not None
