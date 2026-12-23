"""The scripts a project declares: ``package.json`` and ``composer.json`` ``"scripts"``.

:func:`project_scripts` lists them, each with the command that runs it (*Terminal: Run Project
Script…* starts that command in a terminal):

* ``package.json`` — ``<manager> run <name>``; the manager is the one whose lock file lies
  next to it (``pnpm-lock.yaml``, ``yarn.lock``, ``bun.lock`` / ``bun.lockb``), else the
  ``"packageManager"`` field, else npm.
* ``composer.json`` — ``composer run-script <name>``. Composer's event hooks
  (``post-install-cmd`` …) are left out: Composer runs those itself.

Blocking (reads a few small files; callers run it off the GUI thread), no wx.

A script runs in the folder of the manifest that declares it: :func:`project_scripts` takes
the ``package.json`` and the ``composer.json`` nearest to a file, looking from the file's
folder up to the project folder.

Nothing here goes through a shell: ``Script.argv`` is a list handed to the terminal's PTY as
it is. A name that a package manager could read as an option (leading ``-``) or that holds
a control character is not offered at all.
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
    folder: Path | None = None  # where it runs: the folder of the manifest that declares it

    @property
    def title(self) -> str:
        return " ".join(self.argv)


def _load(path: Path, problems: list[str] | None = None) -> dict[str, Any]:
    """The JSON object of ``path``; ``{}`` when it is missing, too large, broken or not an
    object (the last three add a readable line to ``problems``)."""

    def bad(why: str) -> dict[str, Any]:
        if problems is not None:
            problems.append(f"{path.name}: {why}")
        return {}

    try:
        if path.stat().st_size > MAX_BYTES:
            return bad(f"larger than {MAX_BYTES // (1024 * 1024)} MB, not read")
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return {}
    except RecursionError:
        return bad("nested too deeply")
    except json.JSONDecodeError as e:
        return bad(f"not valid JSON ({e.msg}, line {e.lineno})")
    except (OSError, ValueError) as e:
        return bad(f"cannot be read ({e})")
    return data if isinstance(data, dict) else bad("not a JSON object")


def _declared_manager(package: dict[str, Any]) -> str | None:
    declared = package.get("packageManager")
    if isinstance(declared, str):  # "pnpm@9.1.0+sha512…"
        name = declared.split("@", 1)[0].strip().lower()
        if name in NODE_MANAGERS:
            return name
    return None


def node_manager(
    root: Path, package: dict[str, Any] | None = None, project_root: Path | None = None
) -> str:
    """The package manager of the Node project in ``root`` (module docstring). Workspaces
    (pnpm, yarn) keep the lock file above the package: with ``project_root`` the folders from
    ``root`` up to it are looked at, the nearest one that names a manager wins."""
    folders = [root]
    if project_root is not None and root != project_root:
        try:
            root.relative_to(project_root)
            folders = [root, *root.parents[: len(root.relative_to(project_root).parts)]]
        except ValueError:
            pass
    for folder in folders:
        for lock, manager in NODE_LOCK_FILES:
            if (folder / lock).is_file():
                return manager
        own = package if folder == root and package is not None else None
        if own is None:
            own = _load(folder / "package.json")
        manager = _declared_manager(own)
        if manager:
            return manager
    return "npm"


def _one_line(value: Any) -> str:
    if isinstance(value, str):
        return " ".join(value.split())
    if isinstance(value, list):
        return " && ".join(_one_line(v) for v in value if isinstance(v, str))
    return ""


def _runnable(name: object) -> bool:
    """A script name that can go on a command line: a name that starts with ``-`` would be
    read by the package manager as one of its own options (``npm run --prefix=…``); a
    control character (a line break …) cannot be passed to a program at all."""
    return (
        isinstance(name, str)
        and bool(name.strip())
        and not name.lstrip().startswith("-")
        and name.isprintable()
    )


def node_scripts(
    root: Path, problems: list[str] | None = None, project_root: Path | None = None
) -> list[Script]:
    package = _load(root / "package.json", problems)
    scripts = package.get("scripts")
    if not isinstance(scripts, dict):
        return []
    manager = node_manager(root, package, project_root)
    return [
        Script(name, manager, (manager, "run", name), _one_line(command), root)
        for name, command in scripts.items()
        if _runnable(name) and isinstance(command, str)
    ]


def _composer_form(command: object) -> bool:
    """Composer's forms of a script: one command (a string) or a list of strings."""
    return isinstance(command, str) or (
        isinstance(command, list) and all(isinstance(c, str) for c in command)
    )


def composer_scripts(root: Path, problems: list[str] | None = None) -> list[Script]:
    composer = _load(root / "composer.json", problems)
    scripts = composer.get("scripts")
    if not isinstance(scripts, dict):
        return []
    described = composer.get("scripts-descriptions")
    described = described if isinstance(described, dict) else {}
    out: list[Script] = []
    for name, command in scripts.items():
        if not _runnable(name) or name in COMPOSER_EVENTS:
            continue
        flex = name == "auto-scripts" and isinstance(command, dict)  # Symfony Flex's object form
        if not flex and not _composer_form(command):
            continue
        about = described.get(name)
        if isinstance(about, str) and about:
            detail = about
        elif flex:
            detail = ", ".join(str(k) for k in command)  # type: ignore[union-attr]
        else:
            detail = _one_line(command)
        out.append(Script(name, "composer", ("composer", "run-script", name), detail, root))
    return out


def nearest_dir(start: Path, root: Path, filename: str) -> Path | None:
    """The folder with a file called ``filename`` nearest to ``start``: ``start`` itself, then
    its parents up to ``root`` (inclusive). A ``start`` outside ``root`` looks in ``root``
    only."""
    try:
        start.relative_to(root)
    except ValueError:
        start = root
    for folder in (start, *start.parents):
        if (folder / filename).is_file():
            return folder
        if folder == root:
            break
    return None


def project_scripts(
    start: Path | None, root: Path | None, problems: list[str] | None = None
) -> list[Script]:
    """The scripts of the ``package.json`` and the ``composer.json`` nearest to ``start`` (a
    folder, or a file: its folder; ``None``: ``root``), up to the project folder ``root``:
    Node ones first, then Composer's. Each script knows the folder it runs in. A manifest
    that cannot be read adds a line to ``problems``."""
    if root is None:
        return []
    here = root if start is None else start
    if not here.is_dir():
        here = here.parent
    node = nearest_dir(here, root, "package.json")
    composer = nearest_dir(here, root, "composer.json")
    return [
        *(node_scripts(node, problems, root) if node else []),
        *(composer_scripts(composer, problems) if composer else []),
    ]
