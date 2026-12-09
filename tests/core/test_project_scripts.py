"""``core.project_scripts``: the scripts of package.json and composer.json."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from untitled3000.core.project_scripts import (
    Script,
    composer_scripts,
    node_manager,
    node_scripts,
    read_scripts,
)


def _write(path: Path, data: object) -> None:
    path.write_text(json.dumps(data), encoding="utf-8")


def test_node_scripts_run_with_npm_by_default(tmp_path: Path) -> None:
    _write(tmp_path / "package.json", {"scripts": {"build": "vite  build", "test": "vitest"}})
    assert node_scripts(tmp_path) == [
        Script("build", "npm", ("npm", "run", "build"), "vite build"),
        Script("test", "npm", ("npm", "run", "test"), "vitest"),
    ]
    assert node_scripts(tmp_path)[0].title == "npm run build"


@pytest.mark.parametrize(
    ("lock", "manager"),
    [
        ("pnpm-lock.yaml", "pnpm"),
        ("yarn.lock", "yarn"),
        ("bun.lock", "bun"),
        ("bun.lockb", "bun"),
        ("package-lock.json", "npm"),
    ],
)
def test_the_lock_file_names_the_package_manager(tmp_path: Path, lock: str, manager: str) -> None:
    _write(tmp_path / "package.json", {"scripts": {"dev": "x"}, "packageManager": "yarn@4.0.0"})
    (tmp_path / lock).write_text("", "utf-8")
    assert node_manager(tmp_path) == manager
    assert node_scripts(tmp_path)[0].argv == (manager, "run", "dev")


def test_package_manager_field_without_a_lock_file(tmp_path: Path) -> None:
    assert node_manager(tmp_path, {"packageManager": "pnpm@9.1.0+sha512.abc"}) == "pnpm"
    assert node_manager(tmp_path, {"packageManager": "deno@2"}) == "npm"
    assert node_manager(tmp_path, {"packageManager": 3}) == "npm"


def test_composer_scripts_without_the_event_hooks(tmp_path: Path) -> None:
    _write(
        tmp_path / "composer.json",
        {
            "scripts": {
                "auto-scripts": {"cache:clear": "symfony-cmd"},
                "post-install-cmd": ["@auto-scripts"],
                "post-update-cmd": ["@auto-scripts"],
                "cs": ["php-cs-fixer fix", "@lint"],
                "lint": "phpstan analyse",
            },
            "scripts-descriptions": {"lint": "Static analysis"},
        },
    )
    assert composer_scripts(tmp_path) == [
        Script("auto-scripts", "composer", ("composer", "run-script", "auto-scripts"), ""),
        Script("cs", "composer", ("composer", "run-script", "cs"), "php-cs-fixer fix && @lint"),
        Script("lint", "composer", ("composer", "run-script", "lint"), "Static analysis"),
    ]


def test_read_scripts_lists_node_then_composer(tmp_path: Path) -> None:
    _write(tmp_path / "package.json", {"scripts": {"dev": "encore dev"}})
    _write(tmp_path / "composer.json", {"scripts": {"test": "phpunit"}})
    assert [s.title for s in read_scripts(tmp_path)] == ["npm run dev", "composer run-script test"]
    assert read_scripts(None) == []


def test_broken_or_odd_files_give_no_scripts(tmp_path: Path) -> None:
    assert read_scripts(tmp_path) == []
    (tmp_path / "package.json").write_text("{not json", "utf-8")
    _write(tmp_path / "composer.json", ["a list"])
    assert read_scripts(tmp_path) == []
    _write(tmp_path / "package.json", {"scripts": {"ok": "x", "": "y", "bad": 3}})
    _write(tmp_path / "composer.json", {"scripts": "nope"})
    assert [s.name for s in read_scripts(tmp_path)] == ["ok"]


def test_names_that_would_be_read_as_options_are_left_out(tmp_path: Path) -> None:
    """``npm run --prefix=/x`` / ``composer run-script --working-dir=/x``: a script name is
    put on a command line, so one that starts with ``-`` is not offered or run."""
    _write(tmp_path / "package.json", {"scripts": {"--prefix=/tmp/x": "a", "build": "b", " ": "c"}})
    _write(tmp_path / "composer.json", {"scripts": {"-d": "a", " --version": "b", "test": "c"}})
    assert [s.name for s in read_scripts(tmp_path)] == ["build", "test"]
