"""Packaging prerequisites: one version everywhere, bundled resources found when frozen,
the ``-m`` mode of an installed build, the installer version spellings."""

from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path
from types import ModuleType

import pytest

import untitled3000
from untitled3000.__main__ import command_line_paths, python_module_request
from untitled3000.core import paths, shell_command
from untitled3000.core.launch import LaunchError

ROOT = Path(__file__).resolve().parents[1]


def _versions() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "u3k_versions", ROOT / "packaging" / "versions.py"
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod  # dataclasses look the module up
    spec.loader.exec_module(mod)
    return mod


def test_package_version_matches_pyproject() -> None:
    assert untitled3000.__version__ == _versions().project_version()


def test_version_read_directly_matches_importlib_metadata() -> None:
    """The quick dist-info read (review W-30) finds what ``importlib.metadata`` finds."""
    from importlib.metadata import version

    assert untitled3000._installed_version() == version("untitled3000")  # pyright: ignore[reportPrivateUsage]


def test_version_reads_the_first_dist_info_on_the_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, second = tmp_path / "a", tmp_path / "b"
    for d, v in ((first, "9.8.7"), (second, "1.0.0")):
        info = d / f"untitled3000-{v}.dist-info"
        info.mkdir(parents=True)
        (info / "METADATA").write_text(
            f"Metadata-Version: 2.4\nName: untitled3000\nVersion: {v}\n\nVersion: body\n",
            encoding="utf-8",
        )
    monkeypatch.setattr(sys, "path", [str(tmp_path / "missing"), str(first), str(second)])
    assert untitled3000._installed_version() == "9.8.7"  # pyright: ignore[reportPrivateUsage]


def test_version_falls_back_to_importlib_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    info = tmp_path / "untitled3000-1.0.dist-info"
    info.mkdir()
    (info / "METADATA").write_text("Name: untitled3000\n", encoding="utf-8")  # no Version
    monkeypatch.setattr(sys, "path", [str(tmp_path)])
    monkeypatch.setattr(untitled3000, "_metadata_version", lambda: "from-metadata")
    assert untitled3000._installed_version() == "from-metadata"  # pyright: ignore[reportPrivateUsage]
    monkeypatch.setattr(sys, "path", [])
    assert untitled3000._installed_version() == "from-metadata"  # pyright: ignore[reportPrivateUsage]


@pytest.mark.parametrize(
    ("semver", "windows", "debian", "mac"),
    [
        ("0.0.1", "0.0.1.65535", "0.0.1", "0.0.1"),
        ("1.2.3-rc.1", "1.2.3.4001", "1.2.3~rc.1", "1.2.3"),
        ("1.2.3-beta.2", "1.2.3.3002", "1.2.3~beta.2", "1.2.3"),
        ("1.2.3-alpha", "1.2.3.2000", "1.2.3~alpha", "1.2.3"),
        ("2.0.0-dev.7+g1234", "2.0.0.1007", "2.0.0~dev.7", "2.0.0"),
    ],
)
def test_installer_version_spellings(semver: str, windows: str, debian: str, mac: str) -> None:
    v = _versions().parse(semver)
    assert (v.windows, v.debian, v.mac_short) == (windows, debian, mac)
    assert "+" not in v.semver


def test_windows_quad_sorts_like_semver() -> None:
    order = ["1.0.0-dev.1", "1.0.0-alpha.1", "1.0.0-beta.1", "1.0.0-rc.1", "1.0.0-rc.2", "1.0.0"]
    quads = [_versions().parse(s).quad for s in order]
    assert quads == sorted(quads) and len(set(quads)) == len(quads)


def test_rejects_non_semver() -> None:
    with pytest.raises(ValueError):
        _versions().parse("1.2")


def test_docs_dir_from_source_and_frozen(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    assert not paths.is_frozen()
    assert (paths.docs_dir() / "README.md").is_file()
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)
    assert paths.is_frozen()
    assert paths.docs_dir() == tmp_path / "docs"


def test_bundled_resources_exist() -> None:
    data = paths.package_data_dir()
    for name in ("default_settings.jsonc", "default_keymap.jsonc", "preview/shell.html"):
        assert (data / name).is_file(), name
    assert (data / "icons" / "untitled3000-256.png").is_file()
    assert (ROOT / "packaging" / "icons" / "untitled3000.ico").is_file()
    assert (ROOT / "packaging" / "icons" / "untitled3000.icns").read_bytes()[:4] == b"icns"


def test_python_module_request() -> None:
    adapter = ["-m", "debugpy.adapter", "--log-stderr"]
    assert python_module_request(adapter, frozen=True) == ("debugpy.adapter", ["--log-stderr"])
    assert python_module_request(adapter, frozen=False) is None  # from source: never
    assert python_module_request(["-m", "os"], frozen=True) is None  # allow-list only
    assert python_module_request(["file.py"], frozen=True) is None
    assert python_module_request([], frozen=True) is None


def test_frozen_build_never_uses_itself_as_the_debuggee_python(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from untitled3000.services.dap import python as dap_python

    monkeypatch.setattr(dap_python, "is_frozen", lambda: True)
    with pytest.raises(LaunchError, match="no Python interpreter"):
        dap_python.resolve_interpreter(None, search_path="")


ISS = ROOT / "packaging" / "windows" / "untitled3000.iss"


def _iss_sections() -> dict[str, list[str]]:
    sections: dict[str, list[str]] = {}
    current = ""
    for raw in ISS.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line.startswith("[") and line.endswith("]"):
            current = line[1:-1].lower()
            sections.setdefault(current, [])
        elif line and not line.startswith(";"):
            sections.setdefault(current, []).append(line)
    return sections


def test_installer_never_touches_user_data() -> None:
    r"""Settings, sessions and plugins live in %APPDATA%\Untitled3000: no update or
    uninstall may delete them — only the install folder is ever cleaned."""
    text = ISS.read_text(encoding="utf-8").lower()
    forbidden = ("{userappdata}", "{localappdata}", "{commonappdata}", "{%appdata", "{app}\\..")
    for constant in forbidden:
        assert constant not in text, constant
    sections = _iss_sections()
    for name in ("installdelete", "uninstalldelete"):
        for entry in sections.get(name, []):
            target = entry.split("Name:", 1)[1].split(";", 1)[0].strip().strip('"')
            assert target.startswith("{app}\\"), entry
    code = "\n".join(sections.get("code", [])).lower()
    assert "deltree" not in code and "deletefile" not in code


def test_installer_identity_is_fixed() -> None:
    """Updates install over the previous version only while the AppId stays the same."""
    text = ISS.read_text(encoding="utf-8")
    assert '#define AppGuid "5DE9F773-1987-4EA1-8451-EA42A1DCD859"' in text
    assert "AppId={{{#AppGuid}}" in text
    assert "PrivilegesRequired=lowest" in text
    assert "PrivilegesRequiredOverridesAllowed" not in text  # one install scope only
    from untitled3000 import platform

    assert f'#define AppMutexName "{platform.APP_MUTEX}"' in text


def test_installer_does_not_pass_redirection_guard_to_the_editor() -> None:
    """Inno Setup 6.7+ enables RedirectionGuard in Setup by default and, without elevation,
    every program Setup starts inherits it — the editor from "Launch Untitled 3000" could
    then not follow the user's junctions (a project .venv's uv launcher → uv's Python link:
    "uv trampoline failed to spawn Python child process"). It must stay off."""
    setup = _iss_sections()["setup"]
    assert "RedirectionGuard=no" in setup
    run = _iss_sections()["run"]
    # the release smoke test's self-test started by Setup, only on request
    assert any("--self-test" in e and "Check: SelfTestRequested" in e for e in run)


def test_development_version_spellings() -> None:
    v = _versions().parse("0.2.0.dev0")  # PEP 440, the version between releases
    assert v.fields() == {
        "semver": "0.2.0-dev.0",
        "windows": "0.2.0.1000",
        "debian": "0.2.0~dev.0",
        "mac_short": "0.2.0",
        "mac_build": "0.2.0",
    }
    assert _versions().parse("0.2.0.dev0").quad < _versions().parse("0.2.0").quad


def test_every_source_folder_is_a_regular_package() -> None:
    """A folder of modules without ``__init__.py`` is a namespace package, which PyInstaller's
    ``collect_submodules`` skips: a module only imported by name at run time (a subsystem)
    was missing from the built app."""
    src = Path(__file__).resolve().parents[1] / "src" / "untitled3000"
    missing = [
        str(d.relative_to(src))
        for d in [src, *src.rglob("*")]
        if d.is_dir()
        and d.name != "__pycache__"
        and any(d.glob("*.py"))
        and not (d / "__init__.py").exists()
    ]
    assert missing == []


def test_command_line_paths_are_taken_from_the_current_folder(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """``u3k .`` / ``u3k src/x.py`` from a terminal: relative to the terminal's folder."""
    monkeypatch.chdir(tmp_path)
    got = command_line_paths([".", "src/x.py", str(tmp_path / "abs.md")])
    assert got == [tmp_path, tmp_path / "src" / "x.py", tmp_path / "abs.md"]
    assert all(p.is_absolute() for p in got)


def test_installer_u3k_task() -> None:
    r"""Task "shellcommand" (checked by default): {app}\bin\u3k.cmd + {app}\bin on the user
    PATH, added / removed in [Code]; an update without the task removes the launcher."""
    s = _iss_sections()
    task = next(t for t in s["tasks"] if t.startswith('Name: "shellcommand"'))
    assert "unchecked" not in task
    assert "ChangesEnvironment=yes" in s["setup"]
    assert (
        r'Source: "u3k.cmd"; DestDir: "{app}\bin"; Flags: ignoreversion; Tasks: shellcommand'
        in s["files"]
    )
    assert r'Type: files; Name: "{app}\bin\u3k.cmd"' in s["installdelete"]
    code = "\n".join(s["code"])
    assert r"ExpandConstant('{app}\bin')" in code
    assert "WizardIsTaskSelected('shellcommand')" in code
    assert "usPostUninstall" in code and "RemoveFromUserPath" in code


def test_installer_u3k_launcher_matches_the_editor() -> None:
    """packaging/windows/u3k.cmd is shell_command.SETUP_LAUNCHER (regenerate it from there),
    and it starts the exe the installer installs."""
    launcher = ISS.parent / "u3k.cmd"
    text = launcher.read_bytes().decode("utf-8").replace("\r\n", "\n")
    assert text == shell_command.SETUP_LAUNCHER.replace("\r\n", "\n")
    assert f'#define AppExe "{shell_command.WINDOWS_EXE}"' in ISS.read_text(encoding="utf-8")


# --- file associations (task "associations") -------------------------------------------------


def _iss_assoc_extensions() -> list[str]:
    match = re.search(r'^#define AssocExts "([^"]*)"', ISS.read_text(encoding="utf-8"), re.M)
    assert match, "untitled3000.iss has no AssocExts list"
    return match.group(1).split(",")


def _registry_lines() -> list[str]:
    return _iss_sections()["registry"]


def test_installer_extension_list_follows_syntax_and_exclusions() -> None:
    """One list: the installer's equals ``core.file_associations`` (the extensions of
    ``core/syntax.py`` less what Windows runs on a double click)."""
    from untitled3000.core import file_associations as fa
    from untitled3000.core.syntax import SYNTAXES

    listed = _iss_assoc_extensions()
    assert listed == sorted(listed) and len(set(listed)) == len(listed)
    assert tuple(listed) == fa.associated_extensions()
    known = {ext for s in SYNTAXES for ext in s.extensions}
    assert set(listed) <= known | fa.EXTRA_EXTENSIONS  # nothing unknown, but C / C++ (a pack)
    assert not known & fa.EXTRA_EXTENSIONS  # a stale extra would hide a syntax of its own
    assert {"c", "cpp", "h", "hpp"} <= set(listed)  # kept for the cpp pack (0.10.0)
    assert not set(listed) & fa.RUN_ON_DOUBLE_CLICK
    for ext in ("bat", "cmd", "ps1", "psm1", "psd1", "pyw"):
        assert ext not in listed, ext
    assert "py" in listed and "js" in listed  # on purpose
    # every excluded type is one the editor knows (a stale exclusion would hide a typo)
    assert known >= fa.RUN_ON_DOUBLE_CLICK


def test_associations_task_is_ticked_by_default_and_openwith_stays_unticked() -> None:
    tasks = {
        line.split('"')[1]: line for line in _iss_sections()["tasks"] if line.startswith("Name:")
    }
    assert "unchecked" not in tasks["associations"]
    assert "unchecked" in tasks["openwith"]  # as before
    assert "unchecked" not in tasks["shellcommand"]
    assert "Description:" in tasks["associations"]


def test_associations_never_set_the_default_program() -> None:
    assert not any("UserChoice" in x for x in _registry_lines())
    code = "\n".join(_iss_sections()["code"])
    assert "RegWrite" not in code.split("procedure RemoveAssociations;", 1)[1].split("\nend;", 1)[0]
    # the per-extension lines come from the #sub macro (section "" = before [Setup])
    per_ext = [
        line
        for line in (*_registry_lines(), *_iss_sections().get("", []))
        if "Software\\Classes\\." in line
    ]
    assert per_ext
    for line in per_ext:
        if line.startswith("Root:"):
            # only under .ext\OpenWithProgids, as a value named after the ProgId
            assert "\\OpenWithProgids" in line and 'ValueName: "{#ProgId}"' in line, line


def test_associations_remove_values_one_by_one_never_shared_keys() -> None:
    """``OpenWithProgids``, ``FileAssociations``, ``SupportedTypes`` and
    ``RegisteredApplications`` hold other programs' values too: only ``uninsdeletevalue``."""
    shared = ("\\OpenWithProgids", "RegisteredApplications", "\\SupportedTypes")
    for line in _registry_lines():
        if any(s in line for s in shared):
            assert "uninsdeletekey" not in line, line
            assert "uninsdeletevalue" in line, line
    code = "\n".join(_iss_sections()["code"])
    remove = code.split("procedure RemoveAssociations;", 1)[1].split("\nend;", 1)[0]
    assert "RegDeleteValue(HKCU, 'Software\\Classes\\.' + " in remove  # per extension
    assert "'Software\\RegisteredApplications', '{#RegisteredName}')" in remove
    for call in re.findall(r"RegDeleteKeyIncludingSubkeys\(HKCU, ([^)]*)\)", remove):
        assert "RegisteredApplications'" not in call and "\\.'" not in call, call
        assert call.rstrip("'").endswith(("{#ProgId}", "Untitled3000", "\\SupportedTypes")), call


def test_applications_entry_is_written_by_either_task() -> None:
    """``Applications\\untitled3000.exe`` is shared by ``openwith`` and ``associations``."""
    apps = [x for x in _registry_lines() if "Classes\\Applications\\{#AppExe}" in x]
    base = [x for x in apps if "SupportedTypes" not in x]
    assert len(base) == 2
    for line in base:
        assert "Tasks: openwith associations" in line, line
    for line in apps:
        if "SupportedTypes" in line:
            assert line.endswith("Tasks: associations"), line
    # ... and with neither the update removes it
    code = "\n".join(_iss_sections()["code"])
    assert (
        "not WizardIsTaskSelected('associations') and not WizardIsTaskSelected('openwith')" in code
    )
    # ... but only a key Setup wrote, never the one Windows makes for the user's own choice
    entry = code.split("procedure RemoveApplicationsEntry;", 1)[1].split("\nend;", 1)[0]
    assert "'FriendlyAppName', Name)" in entry and "(Name = '{#AppName}')" in entry
    assert code.count("'Software\\Classes\\Applications\\{#AppExe}')") == 1
    assert "'Software\\Classes\\Applications\\{#AppExe}')" in entry


def test_every_association_entry_belongs_to_the_task() -> None:
    mine = ("{#ProgId}", "{#CapabilitiesKey}", "Software\\Untitled3000", "RegisteredApplications")
    for line in _registry_lines():
        if any(m in line for m in mine):
            assert "Tasks: associations" in line, line
    # the per-extension lines come from the #sub macro (section "" = before [Setup])
    macro = "\n".join(_iss_sections().get("", []))
    assert macro.count("Tasks: associations") == 3
    assert "#for {Rest = AssocExts" in "\n".join(_registry_lines())
