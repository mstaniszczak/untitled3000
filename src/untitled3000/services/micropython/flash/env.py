"""The managed esptool environment: a private virtual environment with esptool pinned to
:data:`ESPTOOL_VERSION`, built with the bundled uv on first use.

It reuses the plugin-environment machinery (:class:`~untitled3000.services.plugin_env.PluginEnvs`
— uv location, the project's variables dropped, uv's Python downloads kept out of the user's
folders, kill-on-cancel, nothing half-built left behind) with a folder of its own:
``<user cache>/mpy-tools/esptool/<key>/`` — a cache (deleting it only costs a rebuild). The
key hashes the requirement, so another pin builds a new environment and removes the old one.
esptool is GPL-2.0-or-later: it is only ever *run* as a separate program from there, never
imported by the editor or bundled with it. Never a system-wide install, never the project's
environment.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from pathlib import Path

from untitled3000.core.paths import cache_dir
from untitled3000.core.plugin_env import EnvSpec
from untitled3000.services.micropython.tool_env import ManagedToolEnv
from untitled3000.services.plugin_env import UvLocator

log = logging.getLogger(__name__)

#: The ONE place the esptool version is pinned (exact; the newest stable at the time of
#: pinning). Bump it deliberately: the CLI spelling in ``core/mpy_flash.py`` and the output
#: parser are checked against this version.
ESPTOOL_VERSION = "5.7.0"
TOOLS_DIR = "mpy-tools"  # under the user cache folder
ENV_NAME = "esptool"


class FlashEnvError(Exception):
    """The esptool environment could not be prepared; ``str()`` is a readable reason
    (offline, uv missing …). Calling :meth:`EsptoolEnv.ensure` again retries."""


class EsptoolEnv(ManagedToolEnv):
    """The esptool environment under ``root`` (default ``<cache>/mpy-tools``).

    ``uv`` finds uv (default: :func:`~untitled3000.services.plugin_env.find_uv`); ``python``
    / ``env`` / ``version`` are passed to :class:`PluginEnvs` (tests: a fake uv);
    ``esptool_version`` overrides the pin (tests)."""

    env_name = ENV_NAME
    module = "esptool"

    def __init__(
        self,
        root: Path | None = None,
        *,
        uv: UvLocator | None = None,
        python: str | None = None,
        env: Mapping[str, str] | None = None,
        esptool_version: str = ESPTOOL_VERSION,
    ) -> None:
        super().__init__(
            root if root is not None else cache_dir() / TOOLS_DIR, uv=uv, python=python, env=env
        )
        self.esptool_version = esptool_version

    @property
    def spec(self) -> EnvSpec:
        return EnvSpec((f"esptool=={self.esptool_version}",))

    async def ensure(self, progress: Callable[[str], None] | None = None) -> list[str]:
        """Make the environment ready (build it when needed) and return the argv prefix that
        runs esptool: ``[<env python>, "-m", "esptool"]``. ``progress`` gets uv's lines.
        Raises :class:`FlashEnvError`; cancelling the task kills uv and removes the
        half-built folder. Concurrent calls (also from other instances over the same root)
        build once."""

        def fail(reason: str) -> FlashEnvError:
            if reason == no_python:
                return FlashEnvError(no_python)
            return FlashEnvError(
                f"Could not prepare esptool {self.esptool_version}: {reason}. "
                "Check the connection and try again."
            )

        no_python = "The esptool environment has no interpreter."
        return await self._build(
            progress,
            preparing=f"Preparing esptool {self.esptool_version} (first use)…",
            fail=fail,
            no_python=no_python,
        )
