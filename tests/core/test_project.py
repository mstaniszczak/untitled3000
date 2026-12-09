from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from untitled3000.core.project import Project, RecentProjects, window_title
from untitled3000.platform import IS_WINDOWS


def write_config(root: Path, text: str) -> Path:
    cfg = root / ".untitled" / "project.json"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(text, encoding="utf-8")
    return cfg


def test_project_without_config(tmp_path: Path) -> None:
    root = tmp_path / "my-app"
    root.mkdir()
    p = Project.open(root)
    assert p.root == root
    assert p.display_name == "my-app"
    assert not p.has_config
    assert p.config_error is None
    assert p.config.exclude == []
    assert p.config.settings == {}
    assert p.config_path == root / ".untitled" / "project.json"
    assert p.launch_path == root / ".untitled" / "launch.json"


def test_project_review_rules(tmp_path: Path) -> None:
    from untitled3000.core.review.risk import rules_from

    write_config(
        tmp_path,
        '{"review": {"critical_paths": ["src/auth/**"], "sensitive_calls": "send_email", "x": 1}}',
    )
    rules = rules_from(Project.open(tmp_path).config.review)
    assert rules.critical_paths == ("src/auth/**",)
    assert rules.sensitive_calls == ("send_email",)
    assert rules.test_paths == ()
    write_config(tmp_path, '{"review": [1]}')
    assert Project.open(tmp_path).config.review == {}


def test_project_config_jsonc_and_unknown_keys(tmp_path: Path) -> None:
    write_config(
        tmp_path,
        """{
          // comment
          "name": "Ząb Project",
          "exclude": ["build/", "*.log",],
          "python": {"venv": ".venv"},
          "lsp": {"python": {"server": "basedpyright"}},
          "micropython": {"port": "COM3"},
          "settings": {"editor": {"tab_size": 2}},
          "syntax": {"python": {"editor": {"tab_size": 4}}},
          "my_plugin": {"x": 1},
        }""",
    )
    p = Project.open(tmp_path)
    assert p.config_error is None
    assert p.display_name == "Ząb Project"
    assert p.config.exclude == ["build/", "*.log"]
    assert p.config.python == {"venv": ".venv"}
    assert p.config.lsp == {"python": {"server": "basedpyright"}}
    assert p.config.micropython == {"port": "COM3"}
    assert p.config.settings == {"editor": {"tab_size": 2}}
    assert p.config.syntax == {"python": {"editor": {"tab_size": 4}}}
    assert p.config.get("my_plugin") == {"x": 1}
    assert p.config.raw["my_plugin"] == {"x": 1}


def test_project_config_wrong_types_fall_back(tmp_path: Path) -> None:
    write_config(tmp_path, '{"name": 5, "exclude": "dist", "lsp": [1], "settings": "x"}')
    p = Project.open(tmp_path)
    assert p.display_name == tmp_path.name
    assert p.config.exclude == ["dist"]
    assert p.config.lsp == {}
    assert p.config.settings == {}


def test_project_config_broken_file(tmp_path: Path) -> None:
    write_config(tmp_path, '{"name": ')
    p = Project.open(tmp_path)
    assert p.config_error is not None
    assert p.display_name == tmp_path.name
    write_config(tmp_path, "[1, 2]")
    p.reload_config()
    assert p.config_error is not None and "object" in p.config_error
    write_config(tmp_path, '{"name": "fixed"}')
    p.reload_config()
    assert p.config_error is None
    assert p.display_name == "fixed"


def test_project_empty_config_file(tmp_path: Path) -> None:
    write_config(tmp_path, "// nothing yet\n")
    p = Project.open(tmp_path)
    assert p.config_error is None
    assert p.has_config


def test_recent_projects_mru_dedupe_and_persist(tmp_path: Path) -> None:
    store = tmp_path / "data" / "recent_projects.json"
    rp = RecentProjects(store).load()
    assert rp.items() == []
    a, b, c = tmp_path / "a", tmp_path / "b", tmp_path / "c"
    rp.add(a)
    rp.add(b)
    rp.add(c)
    rp.add(str(a) + "/")  # trailing slash → same project, moves to front
    assert rp.items() == [a, c, b]
    assert a in rp
    rp.remove(c)
    assert rp.items() == [a, b]
    rp.save()

    again = RecentProjects(store).load()
    assert again.items() == [a, b]
    assert json.loads(store.read_text(encoding="utf-8"))["version"] == 1


def test_recent_projects_case_insensitive_on_windows(tmp_path: Path) -> None:
    rp = RecentProjects(tmp_path / "r.json")
    rp.add(tmp_path / "Proj")
    rp.add(tmp_path / "proj")
    assert len(rp) == (1 if IS_WINDOWS else 2)
    assert rp.items()[0].name == "proj"  # latest spelling wins


@pytest.mark.skipif(not IS_WINDOWS, reason="WSL paths are Windows UNC paths")
def test_recent_projects_wsl_roundtrip(tmp_path: Path) -> None:
    store = tmp_path / "recent_projects.json"
    canonical = Path(r"\\wsl.localhost\Ubuntu-22.04\home\me\proj")
    root = Path("\\\\wsl.localhost\\Ubuntu-22.04\\")
    # an older file: \\wsl$ spellings, a trailing backslash, a duplicate in another spelling
    store.write_text(
        json.dumps(
            {
                "version": 1,
                "projects": [
                    "\\\\wsl$\\Ubuntu-22.04\\home\\me\\proj\\",
                    "\\\\wsl$\\Ubuntu-22.04",
                    "//wsl.localhost/ubuntu-22.04/home/me/proj",
                ],
            }
        ),
        encoding="utf-8",
    )
    rp = RecentProjects(store).load()
    assert [str(p) for p in rp.items()] == [str(canonical), str(root)]
    assert r"\\wsl$\UBUNTU-22.04\home\me\proj" in rp
    assert rp.stored_spellings()[0] == "\\\\wsl$\\Ubuntu-22.04\\home\\me\\proj\\"
    rp.add(r"\\wsl$\Ubuntu-22.04")  # alias of an existing entry → moves to the front
    assert [str(p) for p in rp.items()] == [str(root), str(canonical)]
    rp.save()
    assert json.loads(store.read_text(encoding="utf-8"))["projects"] == [
        str(root),
        str(canonical),
    ]
    assert RecentProjects(store).load().items() == [root, canonical]


def test_recent_projects_max_items(tmp_path: Path) -> None:
    rp = RecentProjects(tmp_path / "r.json", max_items=50)
    for i in range(60):
        rp.add(tmp_path / f"p{i}")
    items = rp.items()
    assert len(items) == 50
    assert items[0].name == "p59"
    assert items[-1].name == "p10"


def test_recent_projects_corrupt_file(tmp_path: Path) -> None:
    store = tmp_path / "r.json"
    store.write_text("{not json", encoding="utf-8")
    rp = RecentProjects(store).load()
    assert rp.items() == []
    assert (tmp_path / "r.json.bak").exists()
    x = "C:/x" if sys.platform == "win32" else "/x"
    store.write_text(f'{{"projects": [1, "", null, "{x}"]}}', encoding="utf-8")
    assert RecentProjects(store).load().items() == [Path(x)]


def test_window_title_starts_with_the_project_folder_name(tmp_path: Path) -> None:
    root = tmp_path / "tutor"
    file = str(root / "app" / "main.py")
    assert window_title(root, file) == f"tutor: {file} — Untitled 3000"
    assert window_title(root, file, dirty=True) == f"tutor: {file} ● — Untitled 3000"
    assert window_title(root) == "tutor — Untitled 3000"
    assert window_title(None, "untitled-1") == "untitled-1 — Untitled 3000"
    assert window_title(None) == "Untitled 3000"
