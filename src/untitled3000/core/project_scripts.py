"""The scripts a project declares: ``package.json`` and ``composer.json`` ``"scripts"``.

:func:`read_scripts` lists them, each with the command that runs it (*Terminal: Run Project
Script…* starts that command in a terminal):

* ``package.json`` — ``<manager> run <name>``; the manager is the one whose lock file lies
  next to it (``pnpm-lock.yaml``, ``yarn.lock``, ``bun.lock`` / ``bun.lockb``), else the
  ``"packageManager"`` field, else npm.
* ``composer.json`` — ``composer run-script <name>``. Composer's event hooks
  (``post-install-cmd`` …) are left out: Composer runs those itself.

Blocking (reads two small files), no wx.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

#: lock file → the package manager that wrote it (the first one found wins)
NODE_LOCK_FILES = (
    ("pnpm-lock.yaml", "pnpm"),
    ("yarn.lock", "yarn"),
    ("bun.lock", "bun"),
    ("bun.lockb", "bun"),
    ("package-lock.json", "npm"),
)
NODE_MANAGERS = ("npm", "pnpm", "yarn", "bun")
#: https://getcomposer.org/doc/articles/scripts.md#event-names
COMPOSER_EVENTS = frozenset(
    {
        "pre-install-cmd", "post-install-cmd", "pre-update-cmd", "post-update-cmd",
        "pre-status-cmd", "post-status-cmd", "pre-archive-cmd", "post-archive-cmd",
        "pre-autoload-dump", "post-autoload-dump", "post-root-package-install",
        "post-create-project-cmd", "pre-operations-exec", "pre-pool-create",
        "pre-dependencies-solving", "post-dependencies-solving", "pre-package-install",
        "post-package-install", "pre-package-update", "post-package-update",
        "pre-package-uninstall", "post-package-uninstall", "init", "command",
        "pre-file-download", "post-file-download", "pre-command-run",
    }
)  # fmt: skip
MAX_BYTES = 4 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class Script:
    name: str
    runner: str  # "npm", "pnpm", "yarn", "bun", "composer"
    argv: tuple[str, ...]  # the command that runs it, e.g. ("npm", "run", "build")
    detail: str  # what the project wrote for it (one line)

    @property
    def title(self) -> str:
        return " ".join(self.argv)


def _load(path: Path) -> dict[str, Any]:
    """The JSON object of ``path``; ``{}`` when it is missing, too large or not an object."""
    try:
        if path.stat().st_size > MAX_BYTES:
            return {}
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except OSError, ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def node_manager(root: Path, package: dict[str, Any] | None = None) -> str:
    """The package manager of the Node project in ``root`` (module docstring)."""
    for lock, manager in NODE_LOCK_FILES:
        if (root / lock).is_file():
            return manager
    declared = (package or {}).get("packageManager")
    if isinstance(declared, str):  # "pnpm@9.1.0+sha512…"
        name = declared.split("@", 1)[0].strip().lower()
        if name in NODE_MANAGERS:
            return name
    return "npm"


def _one_line(value: Any) -> str:
    if isinstance(value, str):
        return " ".join(value.split())
    if isinstance(value, list):
        return " && ".join(_one_line(v) for v in value if isinstance(v, str))
    return ""


def _runnable(name: object) -> bool:
    """A script name that can go on a command line: a name that starts with ``-`` would be
    read by the package manager as one of its own options (``npm run --prefix=…``)."""
    return isinstance(name, str) and bool(name.strip()) and not name.lstrip().startswith("-")


def node_scripts(root: Path) -> list[Script]:
    package = _load(root / "package.json")
    scripts = package.get("scripts")
    if not isinstance(scripts, dict):
        return []
    manager = node_manager(root, package)
    return [
        Script(name, manager, (manager, "run", name), _one_line(command))
        for name, command in scripts.items()
        if _runnable(name) and isinstance(command, str)
    ]


def composer_scripts(root: Path) -> list[Script]:
    composer = _load(root / "composer.json")
    scripts = composer.get("scripts")
    if not isinstance(scripts, dict):
        return []
    described = composer.get("scripts-descriptions")
    described = described if isinstance(described, dict) else {}
    out: list[Script] = []
    for name, command in scripts.items():
        if not _runnable(name) or name in COMPOSER_EVENTS:
            continue
        about = described.get(name)
        detail = about if isinstance(about, str) and about else _one_line(command)
        out.append(Script(name, "composer", ("composer", "run-script", name), detail))
    return out


def read_scripts(root: Path | None) -> list[Script]:
    """Every script of the project in ``root``: Node ones first, then Composer's."""
    if root is None:
        return []
    return [*node_scripts(root), *composer_scripts(root)]
