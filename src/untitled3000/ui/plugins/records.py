"""What the plugin host knows about one plugin: :class:`PluginRecord` (state, manifest,
runtime, contributions), the lifecycle states and the module package names
(``ui/plugins/host.py`` re-exports them).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from untitled3000.core.disposable import DisposableGroup
from untitled3000.core.plugin_env import EnvSpec
from untitled3000.core.plugin_manifest import Manifest

if TYPE_CHECKING:
    from untitled3000.ui.plugins.wx_runtime import PluginRuntime


USER_PACKAGE = "u3k_plugins"
BUILTIN_PACKAGE = "untitled3000.plugins"

type State = Literal["inactive", "active", "failed", "disabled", "invalid", "env_missing"]
#: states whose contributions (commands, keys, menus) are registered
CONTRIBUTING: tuple[State, ...] = ("inactive", "env_missing")


def builtin_plugins_dir() -> Path:
    return Path(__file__).resolve().parents[2] / "plugins"


@dataclass(eq=False)
class PluginRecord:
    name: str
    path: Path
    builtin: bool
    manifest: Manifest | None = None
    state: State = "inactive"
    error: str = ""  # why it is invalid / failed
    runtime: PluginRuntime | None = None
    contributions: DisposableGroup = field(default_factory=DisposableGroup)
    impls: dict[str, Callable[..., Any]] = field(default_factory=dict)
    reported: bool = False  # an error was shown in the status bar already
    # invalid (also) because a pack of ``requires_packs`` is missing: loaded again when it arrives
    waits_for_packs: bool = False
    contributed: bool = False
    env_spec: EnvSpec | None = None  # what its Python environment is built from
    # conflicts with other language packs (API 1.8.0): shown in Manage Installed Plugins
    notes: list[str] = field(default_factory=list)

    @property
    def title(self) -> str:
        return self.manifest.title if self.manifest else self.name

    @property
    def version(self) -> str:
        return self.manifest.version if self.manifest else ""

    @property
    def package(self) -> str:
        return f"{BUILTIN_PACKAGE if self.builtin else USER_PACKAGE}.{self.name}"

    @property
    def owner(self) -> str:
        return f"plugin:{self.name}"
