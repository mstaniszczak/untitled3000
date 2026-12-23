"""``core.project_scripts``: the scripts of package.json and composer.json."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from untitled3000.core import project_scripts as ps
from untitled3000.core.project_scripts import (
    Script,
    composer_scripts,
    nearest_dir,
    node_manager,
    node_scripts,
    project_scripts,
)


def _write(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def test_node_scripts_run_with_npm_by_default(tmp_path: Path) -> None:
    _write(tmp_path / "package.json", {"scripts": {"build": "vite  build", "test": "vitest"}})
    assert node_scripts(tmp_path) == [
        Script("build", "npm", ("npm", "run", "build"), "vite build", tmp_path),
        Script("test", "npm", ("npm", "run", "test"), "vitest", tmp_path),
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
    assert [(s.argv, s.detail) for s in composer_scripts(tmp_path)] == [
        (("composer", "run-script", "auto-scripts"), "cache:clear"),
        (("composer", "run-script", "cs"), "php-cs-fixer fix && @lint"),
        (("composer", "run-script", "lint"), "Static analysis"),
    ]


def test_scripts_of_the_manifest_nearest_to_the_file(tmp_path: Path) -> None:
    _write(tmp_path / "package.json", {"scripts": {"root": "x"}})
    _write(tmp_path / "composer.json", {"scripts": {"test": "phpunit"}})
    _write(tmp_path / "web" / "package.json", {"scripts": {"dev": "encore dev"}})
    (tmp_path / "web" / "src").mkdir()
    (tmp_path / "web" / "src" / "app.js").write_text("", "utf-8")
    got = project_scripts(tmp_path / "web" / "src" / "app.js", tmp_path)
    # the nearest package.json (web/), the nearest composer.json (the project's)
    assert [(s.title, s.folder) for s in got] == [
        ("npm run dev", tmp_path / "web"),
        ("composer run-script test", tmp_path),
    ]
    # no file / a file outside the project: the project folder's
    assert [s.name for s in project_scripts(None, tmp_path)] == ["root", "test"]
    outside = tmp_path.parent / "elsewhere.txt"
    assert [s.name for s in project_scripts(outside, tmp_path)] == ["root", "test"]
    assert project_scripts(tmp_path, None) == []


def test_nearest_dir_stops_at_the_project_folder(tmp_path: Path) -> None:
    root = tmp_path / "proj"
    (root / "a" / "b").mkdir(parents=True)
    _write(tmp_path / "package.json", {"scripts": {"up": "x"}})  # above the project
    assert nearest_dir(root / "a" / "b", root, "package.json") is None
    _write(root / "a" / "package.json", {})
    assert nearest_dir(root / "a" / "b", root, "package.json") == root / "a"


def test_broken_or_odd_files_give_no_scripts_and_a_message(tmp_path: Path) -> None:
    problems: list[str] = []
    assert project_scripts(tmp_path, tmp_path, problems) == []
    assert problems == []  # no manifest: nothing to say
    (tmp_path / "package.json").write_text("{not json", "utf-8")
    _write(tmp_path / "composer.json", ["a list"])
    assert project_scripts(tmp_path, tmp_path, problems) == []
    assert len(problems) == 2
    assert problems[0].startswith("package.json: not valid JSON")
    assert problems[1] == "composer.json: not a JSON object"
    _write(tmp_path / "package.json", {"scripts": {"ok": "x", "": "y", "bad": 3}})
    _write(tmp_path / "composer.json", {"scripts": "nope"})
    assert [s.name for s in project_scripts(tmp_path, tmp_path)] == ["ok"]


def test_a_huge_manifest_is_not_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write(tmp_path / "package.json", {"scripts": {"ok": "x"}})
    monkeypatch.setattr(ps, "MAX_BYTES", 5)
    problems: list[str] = []
    assert node_scripts(tmp_path, problems) == []
    assert "not read" in problems[0]


def test_names_that_cannot_go_on_a_command_line_are_left_out(tmp_path: Path) -> None:
    """``npm run --prefix=/x`` / ``composer run-script --working-dir=/x``: a script name is
    put on a command line, so one that starts with ``-`` is not offered or run; a line
    break cannot be passed to a program."""
    _write(
        tmp_path / "package.json",
        {"scripts": {"--prefix=/tmp/x": "a", "build": "b", " ": "c", "a\nb": "d"}},
    )
    _write(tmp_path / "composer.json", {"scripts": {"-d": "a", " --version": "b", "test": "c"}})
    assert [s.name for s in project_scripts(tmp_path, tmp_path)] == ["build", "test"]


def test_odd_names_stay_one_argument(tmp_path: Path) -> None:
    """Nothing goes through a shell: a name with shell characters is one argv element."""
    name = "x; rm -rf / && echo $HOME `id` | y"
    _write(tmp_path / "package.json", {"scripts": {name: "x"}})
    assert node_scripts(tmp_path)[0].argv == ("npm", "run", name)


def test_composer_values_other_than_a_string_or_a_list_of_strings_are_skipped(
    tmp_path: Path,
) -> None:
    _write(
        tmp_path / "composer.json",
        {
            "scripts": {
                "a": "x",
                "b": ["y", "@a"],
                "c": {"d": "e"},
                "d": 3,
                "e": ["y", 1],
                "f": None,
            }
        },
    )
    assert [s.name for s in composer_scripts(tmp_path)] == ["a", "b"]  # "c" is an object
    _write(
        tmp_path / "composer.json",
        {"scripts": {"auto-scripts": {"cache:clear": "symfony-cmd", "assets:install": "x"}}},
    )
    assert [(s.name, s.detail) for s in composer_scripts(tmp_path)] == [
        ("auto-scripts", "cache:clear, assets:install")
    ]


def test_the_lock_file_above_the_manifest_names_the_manager(tmp_path: Path) -> None:
    """pnpm / yarn workspaces keep the lock file at the workspace root."""
    _write(tmp_path / "package.json", {"scripts": {}})
    (tmp_path / "pnpm-lock.yaml").write_text("", "utf-8")
    pkg = tmp_path / "packages" / "ui"
    _write(pkg / "package.json", {"scripts": {"build": "x"}})
    assert node_scripts(pkg)[0].runner == "npm"  # without the project folder: this folder only
    assert node_scripts(pkg, None, tmp_path)[0].argv == ("pnpm", "run", "build")
    # the nearest folder that names a manager wins
    (pkg / "yarn.lock").write_text("", "utf-8")
    assert node_scripts(pkg, None, tmp_path)[0].runner == "yarn"
    (pkg / "yarn.lock").unlink()
    _write(pkg / "package.json", {"scripts": {"build": "x"}, "packageManager": "bun@1.2.0"})
    assert node_scripts(pkg, None, tmp_path)[0].runner == "bun"
    # a parent's packageManager field counts too; above the project folder nothing does
    (tmp_path / "pnpm-lock.yaml").unlink()
    _write(pkg / "package.json", {"scripts": {"build": "x"}})
    _write(tmp_path / "package.json", {"packageManager": "yarn@4.0.0"})
    assert node_scripts(pkg, None, tmp_path)[0].runner == "yarn"
    assert project_scripts(pkg, tmp_path)[0].runner == "yarn"
    assert node_scripts(pkg, None, tmp_path / "packages")[0].runner == "npm"


def test_a_deeply_nested_manifest_is_a_message_and_the_others_still_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # how deep the JSON decoder goes before RecursionError depends on the platform's stack
    # (Linux parsed far deeper than Windows), so the decoder is made to give up here
    real = json.loads

    def loads(text: str, *args: object, **kwargs: object) -> object:
        if text.startswith("[[["):
            raise RecursionError("maximum recursion depth exceeded")
        return real(text, *args, **kwargs)  # pyright: ignore[reportArgumentType]

    monkeypatch.setattr(ps.json, "loads", loads)
    (tmp_path / "package.json").write_text("[" * 100000, "utf-8")
    _write(tmp_path / "composer.json", {"scripts": {"test": "phpunit"}})
    problems: list[str] = []
    got = project_scripts(tmp_path, tmp_path, problems)
    assert [s.name for s in got] == ["test"]
    assert problems == ["package.json: nested too deeply"]
