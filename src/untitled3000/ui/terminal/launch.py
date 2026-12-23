"""Starting a terminal's process (docs/dev/terminal.md): resolving its profile off the GUI
thread, the launch hooks of a Claude Code terminal (the IDE bridge), and spawning the
process once the page reported the terminal's size. Part of the terminal manager;
:class:`~untitled3000.ui.terminal.manager.TerminalManager` keeps ``add_profile_resolver``
and ``add_launch_hook`` and delegates here.

GUI thread only.
"""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Callable, Coroutine
from pathlib import Path
from typing import TYPE_CHECKING, Any

from untitled3000 import platform
from untitled3000.core.async_bridge import run_async
from untitled3000.core.claude_target import ClaudeTarget
from untitled3000.core.disposable import Disposable
from untitled3000.ui.terminal.model import Terminal

if TYPE_CHECKING:
    from untitled3000.core.terminal_profiles import ComposeLaunch, Profile
    from untitled3000.ui.terminal.manager import TerminalManager

log = logging.getLogger(__name__)

DEFAULT_SIZE = (100, 30)

#: ``launch hook(target, proceed)``: called before a Claude Code process is spawned; call
#: ``proceed()`` once (synchronously or later) when the target is complete.
type LaunchHook = Callable[[ClaudeTarget, Callable[[], None]], None]
#: ``await resolver(profile, root, folder, options)`` -> the :class:`ComposeLaunch` of a
#: profile whose command is only known after asking another tool (kind ``compose``: the
#: Docker support); runs on the AsyncRuntime loop, may raise (the terminal then fails with
#: the message).
type ProfileResolver = Callable[
    [Profile, Path | None, Path, dict[str, Any]], Coroutine[Any, Any, ComposeLaunch]
]


class Launcher:
    """Resolves and starts the terminals of manager ``m``."""

    def __init__(self, manager: TerminalManager) -> None:
        self.m = manager
        self.hooks: list[LaunchHook] = []
        self.resolvers: dict[str, ProfileResolver] = {}

    def add_profile_resolver(self, kind: str, resolver: ProfileResolver) -> Disposable:
        """Resolve profiles of ``kind`` (``compose``) before they start (the type
        :data:`ProfileResolver`); one resolver per kind."""
        if kind in self.resolvers:
            raise ValueError(f"a resolver for {kind!r} profiles exists already")
        self.resolvers[kind] = resolver

        def remove() -> None:
            self.resolvers.pop(kind, None)

        return Disposable(remove)

    def size_hint(self) -> tuple[int, int]:
        for t in self.m.terminals.values():
            if t.size is not None:
                return t.size
        return DEFAULT_SIZE

    def resolve(self, t: Terminal, profile_id: str | None) -> None:
        profiles = self.m.profiles()
        user_default = str(self.m.setting("default_profile", "") or "")
        user_claude = str(self.m.setting("claude_profile", "claude") or "claude")
        env = dict(os.environ)
        root, folder = t.root, t.folder
        # an untrusted folder's project.json does not choose Claude Code's configuration
        # folder (its hooks run programs): core.settings_scope.MACHINE_PROJECT_KEYS
        trusted = self.m.app.trust.is_trusted(root)

        def work() -> tuple[Profile, ClaudeTarget, str | None]:
            from untitled3000.core.project import load_project_config
            from untitled3000.core.terminal_profiles import (
                claude_config_dir,
                claude_profile_id,
                command_profile,
                default_profile_id,
                plan_target,
                program_candidates,
            )
            from untitled3000.services.terminal.pty import find_program

            project: dict[str, Any] = {}
            if root is not None:
                cfg, _err = load_project_config(root / ".untitled" / "project.json")
                project = (
                    cfg.raw if trusted else {k: v for k, v in cfg.raw.items() if k != "claude"}
                )
            if profile_id is not None:
                pid: str | None = profile_id
            elif t.want_claude:
                pid = claude_profile_id(profiles, project=project, user_default=user_claude)
            else:
                pid = default_profile_id(
                    profiles, project_root=root, project=project, user_default=user_default
                )
            if pid is None or pid not in profiles:
                raise ValueError(f"no terminal profile {pid or ''!r}".replace(" ''", ""))
            profile = profiles[pid]
            if t.command and profile.kind != "compose":  # a compose profile runs it in its service
                profile = command_profile(profile, t.command, folder)
            target = plan_target(profile, terminal_id=t.id, project_root=root, folder=folder)
            if profile.kind == "claude":
                config_dir[0] = claude_config_dir(
                    profile, project=project, user_setting=user_config_dir
                )
            program = None
            if target.kind != "wsl" and profile.kind not in resolvers:
                for cand in program_candidates(profile, env):
                    program = find_program(cand, env)
                    if program is not None:
                        break
            return profile, target, program

        resolvers = dict(self.resolvers)
        user_config_dir = str(self.m.app.settings.get("claude.config_dir", "") or "")
        config_dir = [""]  # the profile's CLAUDE_CONFIG_DIR, unexpanded

        async def job() -> tuple[Profile, ClaudeTarget, str | None, ComposeLaunch | None]:
            from untitled3000.core.terminal_profiles import (
                expand_home,
                needs_home,
                with_config_dir,
            )
            from untitled3000.services.terminal.pty import find_program

            profile, target, program = await asyncio.to_thread(work)
            wanted = config_dir[0]
            if wanted and needs_home(wanted):
                if target.kind == "wsl":  # "~" is the Linux home of that distribution
                    from untitled3000.services.wsl_env import ENVIRONMENT

                    assert target.distro is not None
                    net = await ENVIRONMENT.detect(target.distro, boot=True)
                    if not net.home:
                        raise ValueError(
                            f"claude.config_dir {wanted!r}: the home folder in "
                            f"{target.distro} is unknown — use an absolute Linux path"
                        )
                    wanted = expand_home(wanted, net.home, posix=True)
                else:
                    home = str(Path.home())
                    wanted = expand_home(wanted, home, posix=target.kind == "posix")
            profile = with_config_dir(profile, wanted)
            resolver = resolvers.get(profile.kind)
            if profile.kind == "compose" and resolver is None:
                raise ValueError("compose profiles need the Docker support")
            if resolver is None:
                return profile, target, program, None
            options = t.options
            if t.command:  # what a compose terminal runs in its service
                options = {**options, "command": list(t.command)}
            launch = await resolver(profile, root, folder, options)
            if target.kind != "wsl":
                program = await asyncio.to_thread(find_program, launch.program, env)
            return profile, target, program, launch

        run_async(
            self.m.app.runtime,
            self.m.dispatcher,
            job(),
            on_done=lambda r: self._resolved(t, *r, config_dir=config_dir[0]),
            on_error=lambda e: self.m._fail(t, str(e) or type(e).__name__),
        )

    def _resolved(
        self,
        t: Terminal,
        profile: Profile,
        target: ClaudeTarget,
        program: str | None,
        compose: ComposeLaunch | None = None,
        *,
        config_dir: str = "",
    ) -> None:
        if self.m.closed or t.id not in self.m.terminals or t.state != "resolving":
            return
        if profile.kind == "claude":  # for the tab's tool tip and the bridge status
            from dataclasses import replace

            from untitled3000.core.terminal_profiles import CONFIG_DIR_ENV

            inherited = "" if target.kind == "wsl" else os.environ.get(CONFIG_DIR_ENV, "")
            shown = config_dir or inherited
            target = replace(
                target, config_dir=shown, config_inherited=bool(shown) and not config_dir
            )
        t.profile, t.target, t.program, t.compose = profile, target, program, compose
        if compose is not None and not t.title:
            t.title = compose.title
        if target.kind != "wsl" and program is None and profile.kind != "wsl":
            names = compose.program if compose else ", ".join(profile.command) or profile.name
            hint = ""
            if profile.kind == "claude":
                from untitled3000.core.claude_presence import host_install_hint

                hint = host_install_hint(profile.id)
            elif compose is not None:
                hint = " — install Docker (Docker Desktop) or set docker.docker_path"
            self.m._fail(t, f"{names}: not found on PATH{hint}")
            return
        t.state = "waiting"
        if profile.kind == "claude":
            from untitled3000.services.terminal.prompt import (
                DEFAULT_BUSY_PATTERN,
                DEFAULT_CHIP_PATTERN,
                DEFAULT_NOT_READY_PATTERN,
                DEFAULT_PROMPT_PATTERN,
                IdleTracker,
            )

            t.idle = IdleTracker(
                quiet=float(self.m.setting("claude.quiet_ms", 700)) / 1000.0,
                busy_pattern=str(self.m.setting("claude.busy_pattern", DEFAULT_BUSY_PATTERN)),
                prompt_pattern=str(self.m.setting("claude.prompt_pattern", DEFAULT_PROMPT_PATTERN)),
                not_ready_pattern=str(
                    self.m.setting("claude.not_ready_pattern", DEFAULT_NOT_READY_PATTERN)
                ),
                chip_pattern=str(
                    self.m.setting("claude.context_chip_pattern", DEFAULT_CHIP_PATTERN)
                ),
            )
            if self.m.view is not None:
                self.m.view.call("create", t.id, {"watch": True})
            if self.m.targets.get(t.id) is None:
                self.m.targets.add(target)
            hooks = list(self.hooks)
            t.hooks_pending = len(hooks)
            if hooks:
                timeout = float(self.m.setting("claude.bridge_timeout_s", 5))
                t.hook_timer = self.m.dispatcher.call_later(timeout, lambda: self._hooks_done(t))
            for hook in hooks:
                done = [False]

                def proceed(t: Terminal = t, done: list[bool] = done) -> None:
                    if done[0]:
                        return
                    done[0] = True
                    t.hooks_pending -= 1
                    if t.hooks_pending <= 0:
                        self._hooks_done(t)

                try:
                    hook(self.m.targets.get(t.id) or target, proceed)
                except Exception:
                    log.exception("terminal: launch hook failed")
                    proceed()
        self.m.refresh()
        self.maybe_spawn(t)

    def _hooks_done(self, t: Terminal) -> None:
        t.hooks_pending = 0
        if t.hook_timer is not None:
            t.hook_timer.cancel()
            t.hook_timer = None
        self.maybe_spawn(t)

    def maybe_spawn(self, t: Terminal) -> None:
        if self.m.closed or t.state != "waiting" or t.size is None or t.hooks_pending > 0:
            return
        profile = t.profile
        assert profile is not None
        from untitled3000.core.terminal_profiles import plan_launch
        from untitled3000.services.terminal.session import TerminalProcess

        target = t.target
        if profile.kind == "claude":
            target = self.m.targets.get(t.id) or target  # completed by the bridge
        try:
            plan = plan_launch(
                profile,
                terminal_id=t.id,
                project_root=t.root,
                folder=t.folder,
                base_env=platform.user_environment(),
                program=t.program,
                target=target,
                env_via="wslenv"
                if self.m.setting("claude.env_via", "argv") == "wslenv"
                else "argv",
                compose=t.compose,
            )
        except ValueError as e:
            self.m._fail(t, str(e))
            return
        t.plan = plan
        cols, rows = t.size
        spec = plan.spec
        log.info("terminal %s: %s", t.id, spec.display)
        t.process = TerminalProcess(
            spec.argv,
            env=spec.env,
            cwd=str(spec.cwd) if spec.cwd is not None else None,
            post=self.m.dispatcher.post,
            cols=cols,
            rows=rows,
            on_started=lambda pid: self.m._started(t, pid),
            on_output=lambda text: self.m._output(t, text),
            on_exit=lambda code, err: self.m._exited(t, code, err),
            spawner=self.m.spawner(),
        )
        t.state = "running"
        t.process.start()
        self.m.refresh()

    def add_launch_hook(self, hook: LaunchHook) -> Disposable:
        """``hook(target, proceed)`` runs before every Claude Code process is spawned (after
        its target was added to the registry); the spawn waits until every hook called
        ``proceed()`` — at most ``terminal.claude.bridge_timeout_s`` seconds."""
        self.hooks.append(hook)

        def remove() -> None:
            if hook in self.hooks:
                self.hooks.remove(hook)

        return Disposable(remove)
