"""Projects (a folder + optional ``.untitled/`` config) and the recent-projects list.

``<root>/.untitled/project.json`` is JSONC and entirely optional; every key is optional:

* ``name`` — display name (default: the folder name)
* ``exclude`` — list of gitignore-style patterns hidden from the sidebar/index/search
* ``python`` — the project interpreter: a path / command / venv folder, or ``{"interpreter": …}``
  (used by the debugger, ``services/dap/python.py``; more keys for the Python plugin later)
* ``lsp``, ``micropython`` — per-feature objects, passed through to their services
* ``review`` — the risk triage rules (:func:`untitled3000.core.review.risk.rules_from`):
  ``critical_paths``, ``sensitive_calls``, ``test_paths`` (lists of strings; they only raise
  a hunk's risk and run nothing, so an untrusted folder's apply too)
* ``settings``, ``syntax`` — the project settings layer (read by ``core.settings``)

Unknown keys are kept in :attr:`ProjectConfig.raw` so plugins can read their own sections.
A broken file never prevents opening the folder: the error is kept in
:attr:`Project.config_error` and defaults are used.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from untitled3000.core import jsonc
from untitled3000.core.jsonstore import atomic_write_json, load_json
from untitled3000.core.paths import display_name, normalize_path, path_key

log = logging.getLogger(__name__)

CONFIG_DIR = ".untitled"
CONFIG_FILE = "project.json"
LAUNCH_FILE = "launch.json"


def exclude_patterns(value: Any) -> list[str]:
    """The patterns of a project's ``"exclude"`` value: a list of strings (other items are
    ignored) or one string; anything else means none. The one reading of the key — the
    sidebar, the index, search, MicroPython sync and plugin watches all use it."""
    if isinstance(value, str):
        return [value]
    return [x for x in value if isinstance(x, str)] if isinstance(value, list) else []


@dataclass(slots=True)
class ProjectConfig:
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def name(self) -> str | None:
        v = self.raw.get("name")
        return (v.strip() or None) if isinstance(v, str) else None

    @property
    def exclude(self) -> list[str]:
        return exclude_patterns(self.raw.get("exclude"))

    @property
    def python(self) -> Any:
        return self.raw.get("python")

    @property
    def lsp(self) -> dict[str, Any]:
        return self._obj("lsp")

    @property
    def micropython(self) -> dict[str, Any]:
        return self._obj("micropython")

    @property
    def review(self) -> dict[str, Any]:
        return self._obj("review")

    @property
    def settings(self) -> dict[str, Any]:
        return self._obj("settings")

    @property
    def syntax(self) -> dict[str, Any]:
        return self._obj("syntax")

    def get(self, key: str, default: Any = None) -> Any:
        """Any top-level key, including ones this class does not know (plugin sections)."""
        return self.raw.get(key, default)

    def _obj(self, key: str) -> dict[str, Any]:
        v = self.raw.get(key)
        return v if isinstance(v, dict) else {}


@dataclass(slots=True)
class Project:
    root: Path
    config: ProjectConfig = field(default_factory=ProjectConfig)
    config_error: str | None = None

    @classmethod
    def open(cls, root: str | os.PathLike[str]) -> Project:
        """Project for folder ``root`` with its config loaded (blocking file read; on a network
        share call it from the executor)."""
        p = cls(normalize_path(root))
        p.reload_config()
        return p

    @property
    def key(self) -> str:
        return path_key(self.root)

    @property
    def config_dir(self) -> Path:
        return self.root / CONFIG_DIR

    @property
    def config_path(self) -> Path:
        return self.config_dir / CONFIG_FILE

    @property
    def launch_path(self) -> Path:
        return self.config_dir / LAUNCH_FILE

    @property
    def has_config(self) -> bool:
        return self.config_path.is_file()

    @property
    def display_name(self) -> str:
        return self.config.name or self.root.name or str(self.root)

    def reload_config(self) -> None:
        """(Re)read ``project.json``. Missing file → defaults; broken file → defaults + error."""
        self.config, self.config_error = load_project_config(self.config_path)


APP_NAME = "Untitled 3000"


def window_title(
    project_root: Path | None, where: str | None = None, *, dirty: bool = False
) -> str:
    """The main window's title: ``"<project>: <file> ● — Untitled 3000"``.

    ``project_root`` contributes only its folder name (:func:`display_name`), so windows of
    different projects can be told apart in the taskbar; ``where`` is the active tab's path
    (or its name when unsaved), ``dirty`` adds the unsaved-changes dot.
    """
    head = display_name(project_root) if project_root is not None else ""
    if where:
        head = f"{head}: {where}" if head else where
        if dirty:
            head += " ●"
    return f"{head} — {APP_NAME}" if head else APP_NAME


def load_project_config(path: Path) -> tuple[ProjectConfig, str | None]:
    try:
        data = jsonc.load(path)
    except FileNotFoundError:
        return ProjectConfig(), None
    except (OSError, UnicodeDecodeError, jsonc.JsoncError) as e:
        log.warning("project config %s: %s", path, e)
        return ProjectConfig(), str(e)
    if data is None:
        return ProjectConfig(), None
    if not isinstance(data, dict):
        msg = f"{path}: must contain an object"
        log.warning(msg)
        return ProjectConfig(), msg
    return ProjectConfig(data), None


class RecentProjects:
    r"""Most-recently-used project folders (newest first), persisted as JSON.

    Deduplicated by :func:`~untitled3000.core.paths.path_key` (case-insensitive on Windows;
    ``\\wsl$`` and ``\\wsl.localhost`` spellings of a WSL folder are one entry); the spelling
    of the latest :meth:`add` wins. Not thread-safe: use from the GUI thread.
    """

    VERSION = 1

    def __init__(self, path: Path, *, max_items: int = 50) -> None:
        self.path = path
        self.max_items = max_items
        self._items: list[Path] = []
        self._stored: list[str] = []

    def load(self) -> RecentProjects:
        data = load_json(self.path)
        raw = data.get("projects") if isinstance(data, dict) else None
        self._stored = [e for e in raw if isinstance(e, str) and e] if isinstance(raw, list) else []
        self._items = []
        for entry in reversed(self._stored):
            self._push(normalize_path(entry))  # older files may hold wsl$ spellings
        return self

    def stored_spellings(self) -> list[str]:
        """The project paths exactly as :meth:`load` read them (before normalisation), for
        :meth:`~untitled3000.core.session.SessionStore.adopt_legacy_keys`."""
        return list(self._stored)

    def save(self) -> None:
        atomic_write_json(
            self.path, {"version": self.VERSION, "projects": [str(p) for p in self._items]}
        )

    def items(self) -> list[Path]:
        return list(self._items)

    def __len__(self) -> int:
        return len(self._items)

    def __contains__(self, root: object) -> bool:
        if not isinstance(root, str | os.PathLike):
            return False
        key = path_key(root)
        return any(path_key(p) == key for p in self._items)

    def add(self, root: str | os.PathLike[str]) -> None:
        self._push(normalize_path(root))

    def remove(self, root: str | os.PathLike[str]) -> None:
        key = path_key(root)
        self._items = [p for p in self._items if path_key(p) != key]

    def clear(self) -> None:
        self._items = []

    def _push(self, root: Path) -> None:
        key = path_key(root)
        self._items = [root, *(p for p in self._items if path_key(p) != key)]
        del self._items[self.max_items :]
