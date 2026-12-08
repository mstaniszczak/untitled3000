r"""Where a bridge endpoint listens and where it announces itself, per target environment.

A :class:`Placement` is the answer for one environment (``windows``, ``posix`` or one WSL
distribution): the bind / connect host (from :func:`~untitled3000.core.claude_target.
choose_transport`), the lock directory ``claude`` scans, extra lock-file fields, the
``PathMapper``, and whether the address must be checked from inside the distribution
after binding (NAT: the Windows firewall may drop the connections).

A :class:`Placer` computes it. :class:`DefaultPlacer`:

* ``windows`` / ``posix`` — loopback, ``~/.claude/ide`` (always scanned by ``claude``,
  also when ``CLAUDE_CONFIG_DIR`` is set — verified, 2.1.332), synchronously
  (:meth:`Placer.place_now`);
* ``wsl`` — :meth:`Placer.place` asks :data:`untitled3000.services.wsl_env.ENVIRONMENT`
  (``detect(distro, boot=True)``: the distribution's ``$HOME``, networking mode and the
  Windows host address); ``WslNetwork.transport()`` decides the address (NAT: the host
  address only, mirrored: 127.0.0.1); the lock goes into the distribution's
  ``~/.claude/ide`` through ``\\wsl.localhost``. Later targets of the same distribution are
  placed synchronously from the detection cache.

Facts and measurements: ``docs/dev/wsl-networking.md``.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from untitled3000.core.claude_target import LOOPBACK, ClaudeTarget, lock_dir
from untitled3000.core.paths import PathMapper

if TYPE_CHECKING:
    from untitled3000.core.wsl_env import WslNetwork
    from untitled3000.services.wsl_env import WslEnvironment


class PlacementError(RuntimeError):
    """The target cannot reach the editor (``str(e)`` is the reason, shown to the user)."""


@dataclass(frozen=True, slots=True)
class Placement:
    key: str  # "windows" | "posix" | "wsl:<distro>" — one endpoint per key and workspace
    bind_host: str
    connect_host: str
    lock_dir: Path
    mapper: PathMapper
    reason: str = ""
    #: fields merged into the lock file's JSON (beyond lock_file_content's)
    lock_extra: Mapping[str, Any] = field(default_factory=dict)
    #: WSL distribution to test the bound address from (NAT: the firewall may block it)
    check_from: str | None = None


def env_key(target: ClaudeTarget) -> str:
    return f"wsl:{target.distro}" if target.kind == "wsl" else target.kind


class Placer(Protocol):
    def place_now(self, target: ClaudeTarget) -> Placement | None:
        """The placement when it is known without I/O (GUI thread), else ``None``."""
        ...

    async def place(self, target: ClaudeTarget) -> Placement:
        """The placement (AsyncRuntime loop; may run programs). :class:`PlacementError`
        when ``claude`` could not reach the editor from there."""
        ...


#: Test hook: lock files go under this directory instead of the real home directories
#: (``<dir>/.claude/ide`` for local targets, ``<dir>/wsl/<distro>/.claude/ide`` for WSL), so
#: automated runs never touch the user's ``~/.claude`` (set by the GUI test fixture).
ENV_TEST_HOME = "U3K_CLAUDE_HOME"


class DefaultPlacer:
    """See the module docstring. ``home`` overrides the Windows / posix home directory,
    ``environ`` the environment :data:`ENV_TEST_HOME` is read from, ``environment`` the WSL
    detection (tests use all three)."""

    def __init__(
        self,
        *,
        home: Path | None = None,
        environ: Mapping[str, str] | None = None,
        environment: WslEnvironment | None = None,
    ) -> None:
        self.environ = environ if environ is not None else os.environ
        test_home = self.environ.get(ENV_TEST_HOME) or None
        self.test_home = Path(test_home) if test_home else None
        self.home = home if home is not None else self.test_home
        self._environment = environment

    @property
    def environment(self) -> WslEnvironment:
        if self._environment is None:
            from untitled3000.services.wsl_env import ENVIRONMENT

            self._environment = ENVIRONMENT
        return self._environment

    def place_now(self, target: ClaudeTarget) -> Placement | None:
        if target.kind == "wsl":
            assert target.distro is not None
            net = self.environment.cached(target.distro)
            return None if net is None else self._wsl_placement(target, net)
        return Placement(
            env_key(target),
            LOOPBACK,
            LOOPBACK,
            lock_dir(target, home=self.home),
            target.mapper,
            "local process",
        )

    async def place(self, target: ClaudeTarget) -> Placement:
        now = self.place_now(target)
        if now is not None:
            return now
        assert target.distro is not None
        net = await self.environment.detect(target.distro, boot=True)
        return self._wsl_placement(target, net)

    def _wsl_placement(self, target: ClaudeTarget, net: WslNetwork) -> Placement:
        t = net.transport()
        if not t.ok:
            raise PlacementError(t.reason)
        assert t.bind_host is not None and t.connect_host is not None
        assert target.distro is not None
        if self.test_home is not None:
            where = self.test_home / "wsl" / target.distro / ".claude" / "ide"
        elif net.home:
            where = lock_dir(target, linux_home=net.home)
        else:
            raise PlacementError(f"WSL {target.distro}: its home directory is unknown")
        return Placement(
            env_key(target),
            t.bind_host,
            t.connect_host,
            where,
            target.mapper,
            t.reason,
            check_from=target.distro if t.bind_host != LOOPBACK else None,
        )
