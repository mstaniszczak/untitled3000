"""GUI scenarios of the mip commands against a fake package site (no network, no board):
pick a package in the quick panel, files land in ``lib/`` of the sync root, the project.json
records them, remove / restore / list; an untrusted folder asks before it restores."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

from tests.ui.conftest import pump, wait_project

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "services" / "micropython"))
from mip_helpers import FakeSite

FILES = {"aioble/__init__.py": b"print('aioble')\n", "aioble/core.py": b"X = 1\n"}


@pytest.fixture
def site() -> FakeSite:
    s = FakeSite()
    s.add_index(["aioble", "unittest"])
    s.add_package("aioble", FILES, flavour="py", version="0.6.3")
    return s


@pytest.fixture
def project(u3k: Any, site: FakeSite, tmp_path: Path) -> Path:
    root = tmp_path / "demo"
    (root / ".untitled").mkdir(parents=True)
    (root / ".untitled" / "project.json").write_text(
        '{\n  // keep me\n  "micropython": {"sync_root": "firmware"}\n}\n', encoding="utf-8"
    )
    u3k.open_folder(root)
    wait_project(u3k)
    u3k.micropython.packages().http = site
    return root


def recorded(root: Path) -> list[dict[str, Any]]:
    from untitled3000.core import jsonc

    text = (root / ".untitled" / "project.json").read_text(encoding="utf-8")
    return jsonc.loads(text)["micropython"].get("packages", [])


def status(u3k: Any) -> str:
    return u3k.status.GetStatusText(0)


def pick(u3k: Any, query: str, payload: str) -> None:
    qp = u3k.quick_panel()
    assert pump(lambda: qp.IsShown(), timeout=5)
    qp.input.SetValue(query)
    assert pump(lambda: (it := qp.selected_item()) is not None and it.payload == payload)
    qp._accept()


def test_install_from_the_picker_then_list_remove(u3k, project: Path, monkeypatch) -> None:
    from untitled3000.ui.micropython import dialogs

    shown: list[str] = []
    monkeypatch.setattr(dialogs, "show_text", lambda parent, title, text: shown.append(text))
    lib = project / "firmware" / "lib"
    u3k.run_command("micropython.install_package")
    pick(u3k, "aiob", "aioble")
    assert pump(lambda: (lib / "aioble" / "core.py").is_file(), timeout=10)
    assert pump(lambda: "installed aioble 0.6.3" in status(u3k), timeout=5), status(u3k)
    assert "(2 files in lib/)" in status(u3k) and "Sync Project" in status(u3k)
    assert shown and "no board was connected" in shown[-1]  # .py chosen: said so
    (pkg,) = recorded(project)
    assert pkg["name"] == "aioble" and set(pkg["files"]) == set(FILES)
    assert "// keep me" in (project / ".untitled" / "project.json").read_text(encoding="utf-8")
    # the index was fetched once, only https URLs were used
    assert site_requests_ok(u3k)

    shown.clear()
    (lib / "aioble" / "core.py").write_text("X = 2\n", encoding="utf-8")
    u3k.run_command("micropython.list_packages")
    assert pump(lambda: bool(shown), timeout=5)
    assert "aioble 0.6.3" in shown[0] and "changed: lib/aioble/core.py" in shown[0]

    confirms: list[str] = []
    monkeypatch.setattr(dialogs, "confirm", lambda p, m, *, action="OK": confirms.append(m) or True)
    shown.clear()
    u3k.run_command("micropython.remove_package")
    pick(u3k, "aioble", "aioble")
    assert pump(lambda: recorded(project) == [], timeout=10)
    assert confirms and "Remove aioble" in confirms[0]
    assert not (lib / "aioble" / "__init__.py").exists()
    assert (lib / "aioble" / "core.py").read_text(encoding="utf-8") == "X = 2\n"  # changed: kept
    assert pump(lambda: bool(shown) and "lib/aioble/core.py" in shown[0], timeout=5)


def site_requests_ok(u3k: Any) -> bool:
    site = u3k.micropython.packages().http
    return all(r.startswith("https://") for r in site.requests) and (
        sum(r.endswith("/index.json") for r in site.requests) == 1
    )


def test_install_from_another_source_and_restore_in_a_trusted_folder(
    u3k, project: Path, site: FakeSite, monkeypatch
) -> None:
    from untitled3000.ui.micropython import dialogs

    site.put_json(
        "https://raw.githubusercontent.com/org/repo/HEAD/pkg/package.json",
        {"v": 1, "urls": [["demo/main.py", "main.py"]]},
    )
    site.put("https://raw.githubusercontent.com/org/repo/HEAD/pkg/main.py", b"print(1)\n")
    monkeypatch.setattr(dialogs, "ask_text", lambda parent, prompt, value="": "github:org/repo/pkg")
    monkeypatch.setattr(dialogs, "show_text", lambda *a: None)
    u3k.run_command("micropython.install_package")
    pick(u3k, "other", "other")
    target = project / "firmware" / "lib" / "demo" / "main.py"
    assert pump(lambda: target.is_file(), timeout=10)
    (pkg,) = recorded(project)
    assert pkg["source"] == "github:org/repo/pkg/package.json"
    # lose the file, restore it (the recorded hash is checked)
    target.unlink()
    asked: list[str] = []
    monkeypatch.setattr(dialogs, "confirm", lambda p, m, *, action="OK": asked.append(m) or True)
    u3k.run_command("micropython.restore_packages")
    assert pump(lambda: target.is_file(), timeout=10)
    assert target.read_bytes() == b"print(1)\n"
    assert asked == []  # a trusted folder is not asked


def test_restore_in_an_untrusted_folder_asks_and_can_be_declined(
    u3k, project: Path, site: FakeSite, monkeypatch
) -> None:
    from untitled3000.ui.micropython import dialogs

    u3k.app.trust.store.untrust(project.parent)  # the fixtures trust tmp_path
    assert not u3k.app.trust.is_trusted(project)
    (project / ".untitled" / "project.json").write_text(
        json.dumps(
            {
                "micropython": {
                    "sync_root": "firmware",
                    "packages": [
                        {
                            "name": "evil",
                            "version": "1",
                            "source": "https://example.org/evil/package.json",
                            "files": {"x.py": "a" * 64},
                        }
                    ],
                }
            }
        ),
        encoding="utf-8",
    )
    asked: list[str] = []
    monkeypatch.setattr(dialogs, "confirm", lambda p, m, *, action="OK": asked.append(m) or False)
    u3k.run_command("micropython.restore_packages")
    assert pump(lambda: bool(asked), timeout=5)
    assert "not trusted" in asked[0] and "https://example.org/evil/package.json" in asked[0]
    pump(lambda: False, timeout=0.5)
    assert site.requests == []  # declined: nothing was downloaded
    assert not (project / "firmware" / "lib").exists()


def test_without_a_project_nothing_happens(u3k, site: FakeSite) -> None:
    assert u3k.project_root is None
    ctl = u3k.micropython.packages()
    ctl.http = site
    ctl.install()
    assert "open a project folder" in status(u3k)
    assert site.requests == []
