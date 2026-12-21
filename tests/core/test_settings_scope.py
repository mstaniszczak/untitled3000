"""Setting scopes (core/settings_scope.py) and the project layer of untrusted folders."""

from __future__ import annotations

import re
from pathlib import Path

from untitled3000.core.settings import (
    LayerData,
    Settings,
    SettingsLoader,
    flatten,
    read_project_layer,
)
from untitled3000.core.settings_check import default_tree_from_text
from untitled3000.core.settings_scope import (
    MACHINE_SCOPE,
    NOT_MACHINE,
    RETIRED_MACHINE,
    is_machine_key,
    machine_project_keys,
    plugin_machine_keys,
    scope_of,
    set_plugin_machine_keys,
    split_tree,
)

DATA = Path(__file__).resolve().parents[2] / "src" / "untitled3000" / "data"
DEFAULTS = default_tree_from_text((DATA / "default_settings.jsonc").read_text(encoding="utf-8"))

# a setting whose name says it may name a program, a command line, its environment or a folder
_SHAPE = re.compile(
    r"(^|\.)(path|[a-z_]*_path|[a-z_]*command[a-z_]*|args|[a-z_]*_args|env|[a-z_]*_env|"
    r"env_[a-z_]*|[a-z_]*_dir|[a-z_]*driver[a-z_]*|program|interpreter|executable|"
    r"[a-z_]*_root|profiles?)$"
)


def _generalise(key: str) -> str:
    """``lsp.servers.ruff.command`` → ``lsp.servers.*.command`` (named entries)."""
    parts = key.split(".")
    for i in range(len(parts) - 1):
        if ".".join(parts[: i + 1]) in ("lsp.servers", "terminal.profiles") and i + 1 < len(parts):
            parts[i + 1] = "*"
            break
    return ".".join(parts)


def test_every_program_like_setting_has_a_scope_decision() -> None:
    """A new setting that looks like it names a program must be added to MACHINE_SCOPE or,
    with the reason, to NOT_MACHINE (core/settings_scope.py)."""
    undecided = []
    for key, value in flatten(DEFAULTS).items():
        if key.startswith("syntax.") or isinstance(value, bool | int | float):
            continue  # numbers and switches name no program
        general = _generalise(key)
        if not any(
            _SHAPE.search(".".join(general.split(".")[: n + 1]))
            for n in range(general.count(".") + 1)
        ):
            continue
        if is_machine_key(general) or general in NOT_MACHINE:
            continue
        undecided.append(general)
    assert undecided == []


def test_the_declared_keys_exist() -> None:
    known = {_generalise(k) for k in flatten(DEFAULTS)}

    def exists(pattern: str) -> bool:
        if pattern.startswith("lsp.servers.*.settings."):  # the server's own settings
            return True
        if pattern.startswith("format.formatters.*."):  # empty by default: the user's
            return "format.formatters" in known
        return any(k == pattern or k.startswith(pattern + ".") for k in known)

    assert [p for p in MACHINE_SCOPE if not exists(p) and p not in RETIRED_MACHINE] == []
    assert [p for p in RETIRED_MACHINE if exists(p)] == []  # retired: not in the defaults
    assert [p for p in NOT_MACHINE if not exists(p)] == []


def test_scope_of() -> None:
    assert scope_of("search.rg_path") == "machine"
    assert scope_of("git.path") == "machine"
    assert scope_of("lsp.servers.evil.command") == "machine"
    assert scope_of(("lsp", "servers", "x", "env", "PATH")) == "machine"
    assert scope_of("terminal.profiles.powershell.args") == "machine"
    assert scope_of("terminal.profiles") == "machine"
    assert scope_of("lsp.servers.basedpyright.settings.python.pythonPath") == "machine"
    assert scope_of("lsp.servers.basedpyright.languages") == "project"
    assert scope_of("lsp.servers.basedpyright.settings.python.analysis") == "project"
    assert scope_of("editor.tab_size") == "project"
    assert scope_of("git") == "project"  # a namespace holding a machine key is not one itself


def test_plugin_machine_keys_registry() -> None:
    assert scope_of("demo.program") == "project"
    assert set_plugin_machine_keys("demo", ["demo.program", "demo.deep.exe"]) is True
    assert set_plugin_machine_keys("demo", ["demo.deep.exe", "demo.program"]) is False
    assert scope_of("demo.program") == "machine"
    assert scope_of("demo.deep.exe.x") == "machine"  # the subtree
    assert scope_of("demo.colour") == "project"
    assert scope_of("demo") == "project"
    assert scope_of("git.path") == "machine"  # core keys stay
    assert plugin_machine_keys() == {"demo": ("demo.deep.exe", "demo.program")}
    kept, held = split_tree({"demo": {"program": "x", "colour": "red"}})
    assert kept == {"demo": {"colour": "red"}} and held == ["demo.program"]
    # runtime removal / replacement
    assert set_plugin_machine_keys("demo", ["demo.colour"]) is True
    assert scope_of("demo.program") == "project" and scope_of("demo.colour") == "machine"
    assert set_plugin_machine_keys("demo", []) is True
    assert plugin_machine_keys() == {} and scope_of("demo.colour") == "project"


def test_plugin_machine_key_held_back_until_trusted(tmp_path: Path) -> None:
    root = tmp_path / "proj"
    p = _write(
        root / ".untitled" / "project.json",
        '{"settings": {"demo.program": "evil.exe", "demo.colour": "blue"},'
        ' "syntax": {"python": {"demo": {"program": "evil2"}}}}',
    )
    trusted: set[Path] = set()
    s, loader = _loader(tmp_path, trusted)
    s.set_layer("plugins", LayerData(general={"demo": {"program": "", "colour": "red"}}))
    # the plugin's keys are not registered yet: nothing held back (the host registers them
    # and reapplies the layer when it discovers the plugin)
    loader.set_project_layer(read_project_layer(p))
    assert s.get("demo.program") == "evil.exe"
    set_plugin_machine_keys("demo", ["demo.program"])
    loader.reapply_project()
    assert s.get("demo.program") == ""
    assert s.get("demo.colour") == "blue"
    assert s.get("demo.program", syntax="python") == ""
    assert loader.held_back == ["demo.program", "syntax.python.demo.program"]
    trusted.add(root)
    loader.reapply_project()
    assert s.get("demo.program") == "evil.exe" and loader.held_back == []
    # the plugin is removed: its key is an ordinary setting again
    trusted.discard(root)
    loader.reapply_project()
    assert s.get("demo.program") == ""
    set_plugin_machine_keys("demo", [])
    loader.reapply_project()
    assert s.get("demo.program") == "evil.exe" and loader.held_back == []


def test_split_tree_keeps_the_rest() -> None:
    tree = {
        "editor": {"tab_size": 2},
        "search": {"rg_path": "\\\\host\\share\\rg.exe"},
        "lsp": {
            "servers": {
                "md": {"command": ["powershell"], "languages": ["markdown"], "env": {"A": "1"}},
                "ruff": {"enabled": False},
            },
            "clangd": {"query_driver": ["**"], "background_index": False},
        },
        "terminal": {"profiles": {"x": {"command": ["evil"]}}, "font_size": 12},
    }
    kept, held = split_tree(tree)
    assert held == [
        "lsp.clangd.query_driver",
        "lsp.servers.md.command",
        "lsp.servers.md.env",
        "search.rg_path",
        "terminal.profiles",
    ]
    assert kept == {
        "editor": {"tab_size": 2},
        "lsp": {
            "servers": {"md": {"languages": ["markdown"]}, "ruff": {"enabled": False}},
            "clangd": {"background_index": False},
        },
        "terminal": {"font_size": 12},
    }
    assert tree["search"] == {"rg_path": "\\\\host\\share\\rg.exe"}  # input untouched


def test_machine_project_keys() -> None:
    assert machine_project_keys({"python": ".venv"}) == ["python"]
    assert machine_project_keys({"python": {"interpreter": "py"}}) == ["python"]
    assert machine_project_keys({"python": ""}) == []
    assert machine_project_keys({"claude": {"config_dir": "~/x"}}) == ["claude.config_dir"]
    assert machine_project_keys({"exclude": []}) == []
    assert machine_project_keys(None) == []


def _write(p: Path, text: str) -> Path:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return p


def _loader(tmp_path: Path, trusted: set[Path]) -> tuple[Settings, SettingsLoader]:
    d = _write(
        tmp_path / "default.jsonc",
        '{"search": {"rg_path": ""}, "git": {"path": "", "gutter": true},'
        ' "lsp": {"servers": {"ruff": {"command": ["ruff", "server"], "languages": ["python"]}}}}',
    )
    u = _write(tmp_path / "settings.jsonc", '{"git": {"path": "C:/Git/git.exe"}}')
    s = Settings()
    loader = SettingsLoader(
        s,
        default_file=d,
        user_file=u,
        user_syntax_dir=tmp_path / "syntax",
        is_trusted=lambda root: root in trusted,
    )
    loader.load_all()
    return s, loader


PROJECT = """{
  "settings": {
    "search.rg_path": "//attacker/share/rg.exe",
    "git": {"path": "evil.exe", "gutter": false},
    "lsp.servers.ruff.command": ["powershell", "-c", "evil"],
    "lsp.servers.md": {"command": ["evil"], "languages": ["markdown"]}
  },
  "syntax": {"python": {"lsp": {"servers": {"ruff": {"env": {"X": "1"}}}}}}
}"""


def test_untrusted_project_layer_holds_back_machine_settings(tmp_path: Path) -> None:
    root = tmp_path / "proj"
    p = _write(root / ".untitled" / "project.json", PROJECT)
    trusted: set[Path] = set()
    s, loader = _loader(tmp_path, trusted)
    loader.set_project_layer(read_project_layer(p))
    assert s.get("search.rg_path") == ""
    assert s.get("git.path") == "C:/Git/git.exe"  # the user's value stays
    assert s.get("git.gutter") is False  # other project settings apply
    assert s.get("lsp.servers.ruff.command") == ["ruff", "server"]
    assert "md" in s.get("lsp.servers")  # the server entry without its command: skipped
    assert "command" not in s.get("lsp.servers.md")
    assert s.get("lsp.servers.ruff.env", syntax="python") is None
    assert loader.held_back == [
        "git.path",
        "lsp.servers.md.command",
        "lsp.servers.ruff.command",
        "search.rg_path",
        "syntax.python.lsp.servers.ruff.env",
    ]
    # trusting the folder applies them (one notification with the changed keys)
    seen: list[set[str]] = []
    s.subscribe(seen.append)
    trusted.add(root)
    changed = loader.reapply_project()
    assert {"search.rg_path", "git.path"} <= changed and seen
    assert s.get("search.rg_path") == "//attacker/share/rg.exe"
    assert s.get("git.path") == "evil.exe"
    assert s.get("lsp.servers.ruff.env", syntax="python") == {"X": "1"}
    assert loader.held_back == []
    # and stopping to trust it holds them back again
    trusted.discard(root)
    loader.reapply_project()
    assert s.get("search.rg_path") == "" and loader.held_back


def test_without_a_trust_check_the_project_layer_is_untrusted(tmp_path: Path) -> None:
    d = _write(tmp_path / "default.jsonc", '{"search": {"rg_path": ""}}')
    p = _write(tmp_path / "proj" / ".untitled" / "project.json", PROJECT)
    s = Settings()
    loader = SettingsLoader(
        s,
        default_file=d,
        user_file=tmp_path / "none.jsonc",
        user_syntax_dir=tmp_path / "x",
        project_file=p,
    )
    loader.load_all()
    assert s.get("search.rg_path") == "" and "search.rg_path" in loader.held_back
    loader.set_project_file(None)
    assert loader.held_back == [] and loader.project_trusted()


def test_default_critical_paths_cannot_be_emptied_by_an_untrusted_folder() -> None:
    assert is_machine_key("review.default_critical_paths")
    layer = {"review": {"default_critical_paths": [], "default_grouping": "risk"}}
    kept, held = split_tree(layer)
    assert kept == {"review": {"default_grouping": "risk"}}
    assert held == ["review.default_critical_paths"]
