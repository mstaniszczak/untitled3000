"""The code shared by the managed tool environments (esptool, mpy-cross).

Each tool lives in a private virtual environment of its own under ``<user cache>/mpy-tools/``,
built with the bundled uv on first use through the plugin-environment machinery
(:class:`~untitled3000.services.plugin_env.PluginEnvs`). :class:`ManagedToolEnv` holds what
both need: the root folder, the ``PluginEnvs`` wiring, the on-disk check (``info`` /
``ready``), a lock per (event loop, root) so two instances over one folder never build into
or delete each other's environment, and the build step with its error mapping. The tools are
only ever *run* as separate programs, never imported.
"""

from __future__ import annotations

import asyncio
import logging
import weakref
from collections.abc import Callable, Mapping
from pathlib import Path

from untitled3000.core.paths import path_key
from untitled3000.core.plugin_env import EnvSpec
from untitled3000.services.plugin_env import EnvError, EnvInfo, PluginEnvs, UvLocator, find_uv

log = logging.getLogger(__name__)

_locks: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[str, asyncio.Lock]] = (
    weakref.WeakKeyDictionary()
)


def root_lock(root: Path) -> asyncio.Lock:
    """The lock of the environment folder ``root`` on the running event loop."""
    per_loop = _locks.setdefault(asyncio.get_running_loop(), {})
    return per_loop.setdefault(path_key(root), asyncio.Lock())


class ManagedToolEnv:
    """Base of one managed environment: subclasses set ``env_name`` / ``module`` and
    provide ``spec`` (the pinned requirement) and ``ensure`` (which calls :meth:`_build`)."""

    env_name: str = ""  # the folder / name under ``root``
    module: str = ""  # ``python -m <module>`` runs the tool

    def __init__(
        self,
        root: Path,
        *,
        uv: UvLocator | None = None,
        python: str | None = None,
        env: Mapping[str, str] | None = None,
    ) -> None:
        self.root = root
        self._envs = PluginEnvs(
            root,
            uv=uv if uv is not None else (lambda: find_uv()),
            python=python,
            env=env,
        )

    @property
    def spec(self) -> EnvSpec:
        raise NotImplementedError

    def info(self) -> EnvInfo:
        """The environment as it is on disk now (cheap, blocking); ``ready`` False when it
        has to be (re)built — first use, another pin, an interrupted build."""
        return self._envs.info(self.env_name, self.spec)

    @property
    def ready(self) -> bool:
        return self.info().ready

    async def _build(
        self,
        progress: Callable[[str], None] | None,
        *,
        preparing: str,
        fail: Callable[[str], Exception],
        no_python: Exception,
    ) -> list[str]:
        """Make the environment ready (build it when needed) and return the argv prefix
        ``[<python>, "-m", module]``. A failed build raises ``fail(str(error))``, a missing
        interpreter raises the ready-made ``no_python``; cancelling kills uv and removes the
        half-built folder. Concurrent calls over the same root build once."""
        async with root_lock(self.root):
            info = await asyncio.to_thread(self.info)
            if not info.ready:
                if progress is not None:
                    progress(preparing)
                self.root.mkdir(parents=True, exist_ok=True)
                try:
                    info = await self._envs.ensure(self.env_name, self.root, self.spec, progress)
                except EnvError as e:
                    log.warning("%s environment: %s", self.env_name, e)
                    raise fail(str(e)) from None
            if info.python is None:
                raise no_python
            return [str(info.python), "-m", self.module]

    async def remove(self) -> None:
        """Delete the environment (it is rebuilt on the next use)."""
        async with root_lock(self.root):
            await self._envs.remove(self.env_name)
