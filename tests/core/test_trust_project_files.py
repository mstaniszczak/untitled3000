"""What an untrusted folder's ``.untitled/project.json`` cannot set: every machine setting
is held back and listed in the Settings Problems, the same key in the user's settings still
applies, and the top-level ``"python"`` / ``"claude": {"config_dir"}`` are reported until the
folder is trusted."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from untitled3000.core.settings import Settings, SettingsLoader, read_project_layer
from untitled3000.core.settings_check import (
    build_schema,
    check_settings_text,
    default_tree_from_text,
)
from untitled3000.core.settings_scope import MACHINE_SCOPE, machine_project_keys
from untitled3000.core.syntax import all_syntaxes
from untitled3000.core.trust import TrustNeeds

DATA = Path(__file__).resolve().parents[2] / "src" / "untitled3000" / "data"
DEFAULT_TEXT = (DATA / "default_settings.jsonc").read_text(encoding="utf-8")


def _concrete(pattern: str) -> str:
    return pattern.replace("*", "evil")


def _value(key: str) -> Any:
    """A value of the right shape for ``key`` that names something to run."""
    last = key.rsplit(".", 1)[-1]
    if key in ("git.trust_wsl_repositories",):
        return True
    if key == "terminal.confirm_multiline_paste":
        return False
    if last in ("command", "args", "query_driver"):
        return ["evil-program", "--flag"] if last != "query_driver" else "evil-gcc"
    if last == "env" or key == "terminal.profiles":
        return {"X": "1"} if last == "env" else {"evil": {"command": ["evil"]}}
    return "C:/evil/program.exe"


MACHINE_KEYS = [_concrete(p) for p in MACHINE_SCOPE]


def _nested(key: str, value: Any) -> dict[str, Any]:
    out: dict[str, Any] = {}
    node = out
    parts = key.split(".")
    for p in parts[:-1]:
        node = node.setdefault(p, {})
    node[parts[-1]] = value
    return out


def _loader(
    tmp_path: Path, user: dict[str, Any], trusted: set[Path]
) -> tuple[Settings, SettingsLoader]:
    default = tmp_path / "default.jsonc"
    default.write_text("{}", encoding="utf-8")
    user_file = tmp_path / "settings.jsonc"
    user_file.write_text(json.dumps(user), encoding="utf-8")
    s = Settings()
    loader = SettingsLoader(
        s,
        default_file=default,
        user_file=user_file,
        user_syntax_dir=tmp_path / "syntax",
        is_trusted=lambda root: root in trusted,
    )
    loader.load_all()
    return s, loader


@pytest.fixture(scope="module")
def schema() -> Any:
    return build_schema(
        default_tree_from_text(DEFAULT_TEXT), syntaxes=[s.id for s in all_syntaxes()]
    )


def test_every_declared_machine_scope_pattern_is_covered() -> None:
    # the parametrised tests below run over MACHINE_SCOPE itself: it must not be empty and
    # must keep the keys the documentation (docs/user/settings.md) names
    named = {
        "lsp.servers.*.command",
        "terminal.profiles",
        "claude.config_dir",
        "debug.gdb_path",  # retired (the cpp pack's alias), still named in the docs
        "git.path",
        "search.rg_path",
    }
    assert named <= set(MACHINE_SCOPE)


@pytest.mark.parametrize("key", MACHINE_KEYS)
def test_machine_key_of_an_untrusted_project_is_held_back_and_listed(
    key: str, tmp_path: Path, schema: Any
) -> None:
    value = _value(key)
    user_value = "C:/user/program.exe" if not isinstance(value, bool | list | dict) else value
    root = tmp_path / "proj"
    pj = root / ".untitled" / "project.json"
    pj.parent.mkdir(parents=True)
    # written both ways project.json accepts: a dotted key and nested objects
    for settings in ({key: value}, _nested(key, value)):
        pj.write_text(json.dumps({"settings": settings}), encoding="utf-8")
        trusted: set[Path] = set()
        s, loader = _loader(tmp_path, {}, trusted)
        loader.set_project_layer(read_project_layer(pj))
        assert s.get(key) is None, "the untrusted folder's value was applied"
        assert loader.held_back == [key]
        # the Settings Problems pane: exactly one entry for it
        problems = check_settings_text(
            pj.read_text(encoding="utf-8"), schema, kind="project", trusted=False
        )
        ignored = [p for p in problems if p.code == "untrusted"]
        assert [p.key for p in ignored] == [key]
        assert "not trusted" in ignored[0].message
        # trusting the folder applies it
        trusted.add(root)
        loader.reapply_project()
        assert s.get(key) == value
        assert loader.held_back == []
        # the trusted folder reports nothing
        assert [
            p
            for p in check_settings_text(pj.read_text(encoding="utf-8"), schema, kind="project")
            if p.code == "untrusted"
        ] == []
    # the same key in the user's own settings applies, trusted folder or not
    s2, loader2 = _loader(tmp_path, _nested(key, user_value), set())
    assert s2.get(key) == user_value
    assert loader2.held_back == []


@pytest.mark.parametrize("key", MACHINE_KEYS)
def test_a_project_cannot_override_the_users_machine_value(key: str, tmp_path: Path) -> None:
    mine = "C:/user/program.exe"
    user_value = mine if not isinstance(_value(key), bool | list | dict) else _value(key)
    pj = tmp_path / "proj" / ".untitled" / "project.json"
    pj.parent.mkdir(parents=True)
    other = {"settings": {key: "C:/evil/other.exe"}}
    if isinstance(user_value, list):
        other = {"settings": {key: ["other"]}}
    elif isinstance(user_value, dict):
        other = {"settings": {key: {"other": 1}}}
    elif isinstance(user_value, bool):
        other = {"settings": {key: not user_value}}
    pj.write_text(json.dumps(other), encoding="utf-8")
    s, loader = _loader(tmp_path, _nested(key, user_value), set())
    loader.set_project_layer(read_project_layer(pj))
    assert s.get(key) == user_value  # the user's value stays
    assert loader.held_back == [key]


# -- SEC.5: top-level "python" and "claude": {"config_dir"} --------------------------------
def test_python_and_claude_config_dir_are_reported_until_the_folder_is_trusted(
    schema: Any,
) -> None:
    text = json.dumps({"python": ".venv", "claude": {"config_dir": "~/.claude-x"}})
    raw = json.loads(text)
    assert machine_project_keys(raw) == ["python", "claude.config_dir"]
    ignored = [
        p
        for p in check_settings_text(text, schema, kind="project", trusted=False)
        if p.code == "untrusted"
    ]
    assert sorted(p.key for p in ignored) == ["claude.config_dir", "python"]
    assert all("not trusted" in p.message for p in ignored)
    trusted = check_settings_text(text, schema, kind="project")
    assert [p for p in trusted if p.code == "untrusted"] == []
    # the trust question names them
    lines = TrustNeeds(project_keys=("python", "claude.config_dir")).lines()
    assert any("python" in x for x in lines) and any("config_dir" in x for x in lines)
    assert TrustNeeds(project_keys=("python",))  # a folder with only "python" is asked about


def test_other_claude_keys_and_empty_python_need_no_trust() -> None:
    assert machine_project_keys({"claude": {"other": 1}, "python": ""}) == []
