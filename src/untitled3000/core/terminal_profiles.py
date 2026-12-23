r"""Terminal profiles and which one a project starts (pure: no wx, no file system).

A **profile** (setting ``terminal.profiles.<id>``) is what a new terminal runs: a program
(the first of ``command`` found on ``PATH``) + ``args``, a working folder, extra environment
variables, a name and an icon. ``kind`` adds behaviour:

* ``shell`` — run the command (PowerShell, bash, Python …);
* ``wsl`` — a shell inside WSL: for a project **inside WSL** the login shell of *that*
  distribution in the project's Linux folder (``wsl.exe -d <distro> --cd <linux cwd>``,
  through :func:`~untitled3000.core.claude_target.launch_spec`); elsewhere ``wsl.exe``
  (the default distribution) in the project folder, or ``distro`` when set;
* ``claude`` — Claude Code: the real ``claude`` CLI, a
  :class:`~untitled3000.core.claude_target.ClaudeTarget` the IDE bridge can find; for a
  project inside WSL the distribution's own ``claude`` through the login shell (so an npm /
  nvm / native install on the login ``PATH`` is found);
* ``compose`` — a shell (or ``args``: a command) inside a docker compose service:
  ``docker compose exec -w <container folder> <service> bash`` (``sh`` when the image has
  no bash; ``compose run --rm`` when the service is not running). The service and folder
  are only known after asking docker (``compose config`` / ``ps``), so the Docker support
  resolves such a profile into a :class:`ComposeLaunch` (:func:`compose_command`) before
  :func:`plan_launch`; it runs where the project lives (inside the project's distribution
  for a project inside WSL), in the project folder (the compose project).

``run_in`` overrides where a profile runs: ``auto`` (above), ``windows`` (a Windows program
even for a WSL project) or ``wsl`` (inside ``distro`` even for a project on a Windows drive,
cwd through ``/mnt/<drive>``).

**Which profile a new terminal starts** (:func:`default_profile_id`): the project's
``.untitled/project.json`` ``"terminal": {"default_profile": …}`` → for a project inside
WSL the ``wsl`` profile → the setting ``terminal.default_profile`` → ``powershell`` on
Windows, ``shell`` elsewhere. Claude Code commands use :func:`claude_profile_id`
(``"terminal": {"claude_profile": …}``, then ``terminal.claude_profile``).
"""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from untitled3000.core.claude_hooks import HOOK_TOKEN_ENV, claude_argv, has_settings_flag
from untitled3000.core.claude_target import ClaudeTarget, LaunchSpec, launch_spec, make_target
from untitled3000.core.paths import wsl_parts
from untitled3000.platform import IS_MACOS, IS_WINDOWS

if TYPE_CHECKING:
    from untitled3000.core.docker import ContainerMapper

type ProfileKind = Literal["shell", "wsl", "claude", "compose"]
type RunIn = Literal["auto", "windows", "wsl"]
type ComposeMode = Literal["exec", "run"]

KINDS: tuple[ProfileKind, ...] = ("shell", "wsl", "claude", "compose")

#: What a compose terminal runs without ``args``: bash, or sh when the image has no bash
#: (``python:*-slim`` has bash, ``alpine`` only sh).
SHELL_FALLBACK = (
    "sh",
    "-c",
    "if command -v bash >/dev/null 2>&1; then exec bash; else exec sh; fi",
)
PLATFORMS = ("windows", "linux", "macos")
log = logging.getLogger(__name__)
_ID = re.compile(r"^[a-z0-9_]+$")

#: Environment variables a terminal never inherits from the editor: ours, and those that
#: would make a ``claude`` started here believe it runs inside another IDE or inside
#: another Claude Code session (the editor may have been started from one).
DROPPED_ENV_PREFIXES = ("U3K_", "VSCODE_")
DROPPED_ENV = frozenset(
    {
        "TERM_PROGRAM",
        "TERM_PROGRAM_VERSION",
        # another IDE's terminal (Claude Code 2.1.332 then thinks it runs in VS Code /
        # Cursor / JetBrains: names that IDE, installs its extension, prefers its diffs …)
        "CURSOR_TRACE_ID",
        "TERMINAL_EMULATOR",
        "__CFBUNDLEIDENTIFIER",
        # a Claude Code session the editor was started from (its IDE connection, its
        # identity as a parent session)
        "CLAUDECODE",
        "CLAUDE_CODE_ENTRYPOINT",
        "CLAUDE_CODE_SSE_PORT",
        "CLAUDE_CODE_IDE_HOST_OVERRIDE",
        "ENABLE_IDE_INTEGRATION",
        "CLAUDE_CODE_SESSION_ID",
        "CLAUDE_CODE_CHILD_SESSION",
        "CLAUDE_CODE_CHILD_NOTES_DIR",
        "CLAUDE_CODE_MESSAGING_SOCKET",
        "CLAUDE_CODE_MESSAGING_TOKEN",
        "CLAUDE_CODE_SESSION_ATTENDED",
        "CLAUDE_PID",
        "WEBVIEW2_USER_DATA_FOLDER",
    }
)
TERMINAL_ENV = {"TERM": "xterm-256color", "COLORTERM": "truecolor"}


def current_platform() -> str:
    return "windows" if IS_WINDOWS else "macos" if IS_MACOS else "linux"


@dataclass(frozen=True, slots=True)
class Profile:
    id: str
    name: str
    kind: ProfileKind = "shell"
    command: tuple[str, ...] = ()  # alternatives: the first one found wins
    args: tuple[str, ...] = ()
    cwd: str = ""
    env: Mapping[str, str] = field(default_factory=dict)
    icon: str = ""
    platforms: tuple[str, ...] = ()
    run_in: RunIn = "auto"
    distro: str = ""
    enabled: bool = True
    service: str = ""  # compose: the service ("" = the project's default service)

    def available_on(self, platform: str) -> bool:
        return self.enabled and (not self.platforms or platform in self.platforms)

    @property
    def label(self) -> str:
        return f"{self.icon} {self.name}" if self.icon else self.name


def _strs(v: Any) -> tuple[str, ...]:
    if isinstance(v, str):
        return (v,) if v else ()
    if isinstance(v, list | tuple):
        return tuple(str(x) for x in v if isinstance(x, str | int | float) and str(x))
    return ()


def parse_profiles(obj: Any) -> tuple[dict[str, Profile], list[str]]:
    """``terminal.profiles`` (``{id: {…}}``) → profiles by id, plus readable problems
    (a broken entry is skipped, never fatal)."""
    out: dict[str, Profile] = {}
    errors: list[str] = []
    if not isinstance(obj, dict):
        return out, ["terminal.profiles must be an object of profiles"]
    for pid, raw in obj.items():
        where = f"terminal.profiles.{pid}"
        if not isinstance(pid, str) or not _ID.match(pid):
            errors.append(f"{where}: ids are lower-case letters, digits and _")
            continue
        if not isinstance(raw, dict):
            errors.append(f"{where}: must be an object")
            continue
        kind = raw.get("kind", "shell")
        if kind not in KINDS:
            errors.append(f"{where}.kind: one of {', '.join(KINDS)}")
            continue
        run_in = raw.get("run_in", "auto")
        if run_in not in ("auto", "windows", "wsl"):
            errors.append(f"{where}.run_in: auto, windows or wsl")
            run_in = "auto"
        env = raw.get("env") or {}
        if not isinstance(env, dict):
            errors.append(f"{where}.env: must be an object")
            env = {}
        command = _strs(raw.get("command"))
        if not command and kind == "shell":
            errors.append(f"{where}.command: missing")
            continue
        # unknown names stay in the tuple: a profile for "linx" alone is offered nowhere,
        # never everywhere (an empty list means everywhere)
        platforms = tuple(p.strip().lower() for p in _strs(raw.get("platforms")))
        unknown = [p for p in platforms if p not in PLATFORMS]
        if unknown:
            errors.append(
                f"{where}.platforms: unknown {', '.join(unknown)} (use {', '.join(PLATFORMS)})"
            )
        out[pid] = Profile(
            id=pid,
            name=str(raw.get("name") or pid),
            kind=kind,
            command=command,
            args=_strs(raw.get("args")),
            cwd=str(raw.get("cwd") or ""),
            env={str(k): str(v) for k, v in env.items() if v is not None},
            icon=str(raw.get("icon") or ""),
            platforms=platforms,
            run_in=run_in,
            distro=str(raw.get("distro") or ""),
            enabled=raw.get("enabled", True) is not False,
            service=str(raw.get("service") or "").strip(),
        )
    return out, errors


def available(profiles: Mapping[str, Profile], platform: str | None = None) -> list[Profile]:
    """The profiles offered on ``platform`` (the profile picker, in settings order)."""
    plat = platform or current_platform()
    return [p for p in profiles.values() if p.available_on(plat)]


def command_profile(profile: Profile, argv: Sequence[str], folder: Path) -> Profile:
    """``profile`` made to run the program ``argv`` (a program and its arguments, never a
    shell line) instead of its shell: where it would run stays — a WSL profile, or a folder
    inside WSL, runs it in the distribution; the environment, working folder and ``run_in``
    are the profile's; it runs in ``folder`` whatever working folder the profile names. For
    ``compose`` profiles the resolver takes ``command`` instead."""
    if not argv:
        raise ValueError("no command to run")
    run_in = profile.run_in
    if profile.kind == "wsl" and run_in == "auto":
        run_in = "wsl" if wsl_parts(folder) is not None or profile.distro else "windows"
    return replace(
        profile,
        kind="shell",
        command=(argv[0],),
        args=tuple(argv[1:]),
        cwd=str(folder),
        run_in=run_in,
    )


def _project_terminal(project: Mapping[str, Any] | None) -> dict[str, Any]:
    """The ``terminal`` object of a project.json (dotted top-level keys accepted too)."""
    if not project:
        return {}
    section = project.get("terminal")
    out = dict(section) if isinstance(section, dict) else {}
    for key in ("default_profile", "claude_profile"):
        dotted = project.get(f"terminal.{key}")
        if isinstance(dotted, str):
            out[key] = dotted
    return out


def default_profile_id(
    profiles: Mapping[str, Profile],
    *,
    project_root: str | os.PathLike[str] | None,
    project: Mapping[str, Any] | None = None,
    user_default: str = "",
    platform: str | None = None,
) -> str | None:
    """The profile a new terminal of this project starts (module docstring); ``None`` when
    no profile is available at all."""
    plat = platform or current_platform()

    def ok(pid: Any) -> bool:
        return isinstance(pid, str) and pid in profiles and profiles[pid].available_on(plat)

    chosen = _project_terminal(project).get("default_profile")
    if ok(chosen):
        return chosen
    if project_root is not None and plat == "windows" and wsl_parts(project_root) is not None:
        wsl = next((p.id for p in available(profiles, plat) if p.kind == "wsl"), None)
        if wsl is not None:
            return wsl
    if ok(user_default):
        return user_default
    for pid in ("powershell",) if plat == "windows" else ("shell",):
        if ok(pid):
            return pid
    shells = [p for p in available(profiles, plat) if p.kind not in ("claude", "compose")]
    first = shells[0] if shells else next(iter(available(profiles, plat)), None)
    return first.id if first is not None else None


def claude_profile_id(
    profiles: Mapping[str, Profile],
    *,
    project: Mapping[str, Any] | None = None,
    user_default: str = "claude",
    platform: str | None = None,
) -> str | None:
    """The Claude Code profile of this project (``None``: there is none)."""
    plat = platform or current_platform()
    for pid in (_project_terminal(project).get("claude_profile"), user_default, "claude"):
        if isinstance(pid, str) and pid in profiles and profiles[pid].available_on(plat):
            return pid
    return next((p.id for p in available(profiles, plat) if p.kind == "claude"), None)


# == Claude Code's configuration folder =======================================================
CONFIG_DIR_ENV = "CLAUDE_CONFIG_DIR"


def claude_config_dir(
    profile: Profile, *, project: Mapping[str, Any] | None = None, user_setting: str = ""
) -> str:
    """``CLAUDE_CONFIG_DIR`` for a Claude Code terminal, unexpanded (``""`` = leave Claude
    Code's default / the inherited variable alone): the profile's own ``env`` → the
    project's ``.untitled/project.json`` ``"claude": {"config_dir": …}`` → the setting
    ``claude.config_dir``."""
    own = profile.env.get(CONFIG_DIR_ENV)
    if own:
        return own
    if project:
        section = project.get("claude")
        value = section.get("config_dir") if isinstance(section, dict) else None
        if not isinstance(value, str):
            value = project.get("claude.config_dir")
        if isinstance(value, str) and value.strip():
            return value.strip()
    return user_setting.strip()


def needs_home(value: str) -> bool:
    return value == "~" or value.startswith(("~/", "~\\"))


def expand_home(value: str, home: str, *, posix: bool) -> str:
    """``~`` / ``~/x`` / ``~\\x`` → under ``home`` (where ``claude`` runs: the Windows home,
    or the Linux ``$HOME`` inside WSL — Claude Code wants an absolute path and expands
    nothing itself); anything else unchanged."""
    if not needs_home(value):
        return value
    rest = value[2:]
    if posix:
        rest = rest.replace("\\", "/")
        return home.rstrip("/") + ("/" + rest if rest else "")
    return str(Path(home) / rest) if rest else home


def with_config_dir(profile: Profile, config_dir: str) -> Profile:
    """``profile`` with ``CLAUDE_CONFIG_DIR`` (already expanded) in its environment."""
    if not config_dir:
        return profile
    from dataclasses import replace

    return replace(profile, env={**profile.env, CONFIG_DIR_ENV: config_dir})


# == launching ===============================================================================
def terminal_env(base: Mapping[str, str]) -> dict[str, str]:
    """The editor's environment as a terminal inherits it (:data:`DROPPED_ENV` removed,
    ``TERM`` / ``COLORTERM`` for xterm.js)."""
    out = {
        k: v
        for k, v in base.items()
        if k.upper() not in DROPPED_ENV and not k.upper().startswith(DROPPED_ENV_PREFIXES)
    }
    out.update(TERMINAL_ENV)
    return out


def _expand(value: str, env: Mapping[str, str]) -> str:
    def sub(m: re.Match[str]) -> str:
        name = m.group(1) or m.group(2)
        return env.get(name, "")

    return re.sub(r"\$\{(\w+)\}|\$(\w+)", sub, value)


def program_candidates(profile: Profile, env: Mapping[str, str]) -> list[str]:
    """``command`` alternatives with ``$VAR`` / ``${VAR}`` expanded (``$SHELL``); empty
    results dropped."""
    out = []
    for c in profile.command:
        v = _expand(c, env).strip()
        if v and v not in out:
            out.append(v)
    return out


def resolve_cwd(profile: Profile, folder: Path, project_root: Path | None) -> Path:
    """The folder a terminal opens in: the profile's ``cwd`` (``~`` expanded, relative to
    the project) or ``folder`` (the project folder or the folder it was opened from)."""
    if not profile.cwd:
        return folder
    p = Path(os.path.expanduser(profile.cwd))
    if not p.is_absolute() and wsl_parts(str(p)) is None:
        p = (project_root or folder) / p
    return p


# == compose =================================================================================
@dataclass(frozen=True, slots=True)
class ComposeLaunch:
    """A ``compose`` profile resolved for one terminal: ``program`` + ``args`` is the whole
    command line (``docker compose … exec -w /app web sh -c …``)."""

    service: str
    args: tuple[str, ...]  # everything after the program
    program: str = "docker"  # looked up on PATH for host projects; "docker" inside WSL
    workdir: str = ""  # the container folder ("" = the service's own)
    mode: ComposeMode = "exec"
    title: str = ""  # the terminal tab's label
    #: container path → editor path (the service's bind mounts; terminal links)
    paths: ContainerMapper | None = None
    container_cwd: str = ""  # where the shell starts inside the container ("" = unknown)


def compose_command(
    compose_args: Sequence[str],
    service: str,
    command: Sequence[str] = (),
    *,
    workdir: str = "",
    mode: ComposeMode = "exec",
    env: Mapping[str, str] | None = None,
    no_tty: bool = False,
    name: str = "",
    no_deps: bool = False,
) -> list[str]:
    """The docker arguments of a compose terminal (after the ``docker`` program).

    ``compose_args`` is the ``compose [-f …] [--profile …]`` head
    (``DockerCli.compose_args()``); ``mode`` ``exec`` runs in the service's running
    container, ``run`` in a new one removed afterwards (``run --rm``: the service is not
    running); ``command`` defaults to :data:`SHELL_FALLBACK`; ``env`` goes into the
    container (``-e NAME=value``); ``workdir`` = ``-w`` (``""`` = the service's
    ``working_dir``). For a command that is not a terminal: ``no_tty`` = ``-T`` (output
    through pipes); ``name`` = ``--name`` and ``no_deps`` = ``--no-deps`` of a ``run`` (a
    one-off container we can find again; the service's dependencies are not started)."""
    if not service:
        raise ValueError("a compose terminal needs a service")
    out = [*compose_args, "exec"] if mode == "exec" else [*compose_args, "run", "--rm"]
    if mode == "run":
        if name:
            out += ["--name", name]
        if no_deps:
            out.append("--no-deps")
    if no_tty:
        out.append("-T")
    if workdir:
        out += ["-w", workdir]
    for k, v in (env or {}).items():
        out += ["-e", f"{k}={v}"]
    return [*out, service, *(command or SHELL_FALLBACK)]


def compose_workdir(
    mapper: ContainerMapper | None, folder: str | os.PathLike[str] | None, working_dir: str = ""
) -> str:
    """``-w`` of a compose terminal: the container path of ``folder`` (the current folder)
    when a bind mount covers it, else the service's ``working_dir`` (``""`` = none)."""
    if mapper is not None and folder is not None:
        inside = mapper.to_container(folder)
        if inside:
            return inside
    return working_dir


@dataclass(frozen=True, slots=True)
class LaunchPlan:
    """How one terminal starts: its target (where it runs) and the PTY launch."""

    profile: Profile
    target: ClaudeTarget
    spec: LaunchSpec

    @property
    def is_claude(self) -> bool:
        return self.profile.kind == "claude"


def plan_launch(
    profile: Profile,
    *,
    terminal_id: str,
    project_root: Path | None,
    folder: Path,
    base_env: Mapping[str, str],
    program: str | None = None,
    target: ClaudeTarget | None = None,
    env_via: Literal["argv", "wslenv"] = "argv",
    is_windows: bool = IS_WINDOWS,
    compose: ComposeLaunch | None = None,
) -> LaunchPlan:
    """The launch of ``profile``.

    ``program`` is the command already looked up on ``PATH`` (the caller's job — it reads
    the file system); without it the first alternative is used. ``target`` is the latest
    version of a Claude Code target (completed by the IDE bridge: its environment is merged
    in by :func:`~untitled3000.core.claude_target.launch_spec`); otherwise the target is
    made here (:func:`plan_target`). ``compose`` is the resolved command of a ``compose``
    profile (required for that kind; ``program`` is then its looked-up docker). Raises
    ``ValueError`` for impossible combinations (e.g. ``run_in: "wsl"`` without a
    distribution on a Windows drive).
    """
    if profile.kind == "compose" and compose is None:
        raise ValueError(
            f"profile {profile.id!r}: no compose service chosen — use Docker: Open Shell…"
        )
    if target is None:
        target = plan_target(
            profile,
            terminal_id=terminal_id,
            project_root=project_root,
            folder=folder,
            is_windows=is_windows,
        )
    env = {**terminal_env(base_env)}
    if compose is not None and profile.kind == "compose":
        # the profile's env went into the container (compose_command's -e)
        exe = compose.program if target.kind == "wsl" else (program or compose.program)
        argv_c = [exe, *compose.args]
        spec = launch_spec(target, argv_c, base_env=env, env_via=env_via)
        return LaunchPlan(profile, target, spec)
    candidates = program_candidates(profile, base_env)
    exe = program or (candidates[0] if candidates else None)
    args, secret = claude_hook_args(profile, target)
    if target.kind == "wsl":
        if profile.kind == "wsl" and not profile.args:
            argv: list[str] | None = None  # the distribution's login shell
        elif profile.kind == "wsl":
            argv = list(profile.args)
        else:
            if exe is None:
                raise ValueError(f"profile {profile.id!r} has no command")
            argv = [exe, *args]
        spec = launch_spec(
            target, argv, base_env=env, env=profile.env, env_via=env_via, secret_env=secret
        )
        return LaunchPlan(profile, target, spec)
    if exe is None:
        exe = "wsl.exe" if profile.kind == "wsl" else None
    if exe is None:
        raise ValueError(f"profile {profile.id!r} has no command")
    spec = launch_spec(target, [exe, *args], base_env=env, env=profile.env, secret_env=secret)
    return LaunchPlan(profile, target, spec)


_own_settings_logged: set[str] = set()


def claude_hook_args(profile: Profile, target: ClaudeTarget) -> tuple[list[str], dict[str, str]]:
    """The profile's arguments and the secret variables of the launch: for a Claude Code
    profile whose bridge endpoint has a listener, what the listener serves is passed after
    them (:func:`~untitled3000.core.claude_hooks.claude_argv`: the hooks and the permission
    through ``--settings``, the review guide's MCP server through ``--mcp-config``) and its
    token in ``U3K_HOOK_TOKEN``. A profile passing its own ``--settings`` keeps it, without
    ours (logged once per profile); its ``--mcp-config`` flags stay next to ours."""
    args = list(profile.args)
    ep = target.bridge
    if profile.kind != "claude" or ep is None or not ep.hooks_port:
        return args, {}
    if has_settings_flag(args) and profile.id not in _own_settings_logged:
        _own_settings_logged.add(profile.id)
        log.info(
            "terminal profile %r passes its own --settings: no Claude Code hooks for the "
            "agent changes review (checkpoints only for prompts the editor sends) and the "
            "review guide's tool is not pre-allowed",
            profile.id,
        )
    own = has_settings_flag(args)
    hooks = ep.hooks_events and not own
    if not hooks and not ep.guide:
        return args, {}
    argv = claude_argv(
        args, ep.connect_host, ep.hooks_port, target.terminal_id, hooks=hooks, guide=ep.guide
    )
    return argv, {HOOK_TOKEN_ENV: ep.hooks_token}


def plan_target(
    profile: Profile,
    *,
    terminal_id: str,
    project_root: Path | None,
    folder: Path,
    is_windows: bool = IS_WINDOWS,
) -> ClaudeTarget:
    """Where ``profile`` runs for this project (``make_target``; module docstring). A
    ``compose`` terminal starts in the project folder — the compose project — whatever
    folder it was opened from (that one becomes the container's ``-w``)."""
    if profile.kind == "compose" and project_root is not None and not profile.cwd:
        folder = project_root
    cwd = resolve_cwd(profile, folder, project_root)
    root = project_root or folder
    distro = profile.distro or None
    if not is_windows:
        return make_target(root, terminal_id, cwd=cwd, kind="posix", is_windows=False)
    in_wsl = wsl_parts(cwd) is not None
    if profile.run_in == "windows":
        return make_target(root, terminal_id, cwd=cwd, kind="windows", is_windows=True)
    if profile.run_in == "wsl":
        if not in_wsl and not distro:
            raise ValueError(f'profile {profile.id!r}: run_in "wsl" needs a distro here')
        return make_target(root, terminal_id, cwd=cwd, kind="wsl", distro=distro, is_windows=True)
    # auto
    if profile.kind == "shell":
        return make_target(root, terminal_id, cwd=cwd, kind="windows", is_windows=True)
    if in_wsl:
        return make_target(root, terminal_id, cwd=cwd, kind="wsl", is_windows=True)
    if profile.kind == "wsl" and distro:
        return make_target(root, terminal_id, cwd=cwd, kind="wsl", distro=distro, is_windows=True)
    return make_target(root, terminal_id, cwd=cwd, kind="windows", is_windows=True)
