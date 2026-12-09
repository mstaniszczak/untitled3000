from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from tests.import_fixtures import make_install

from untitled3000.core import jsonc
from untitled3000.core.importers import plan as P
from untitled3000.core.importers import resources
from untitled3000.core.keymap import load_bindings, parse_bindings
from untitled3000.core.paths import AppPaths, package_data_dir
from untitled3000.core.settings import Settings, SettingsLoader
from untitled3000.core.theme import load_theme

DATA = package_data_dir()


# -- locating and indexing ---------------------------------------------------------------------
@pytest.mark.skipif(sys.platform != "win32", reason="Windows folders (built with the native Path)")
def test_candidate_folders_on_windows(tmp_path: Path) -> None:
    env = {"APPDATA": "C:\\Users\\me\\AppData\\Roaming", "ProgramFiles": "C:\\Program Files"}
    win = resources.candidate_data_dirs(env, "win32", tmp_path)
    assert win[0] == Path("C:\\Users\\me\\AppData\\Roaming\\Sublime Text")
    assert win[1].name == "Sublime Text 3"
    assert resources.candidate_app_dirs(env, "win32")[0] == Path("C:\\Program Files\\Sublime Text")


def test_candidate_folders_per_platform(tmp_path: Path) -> None:
    linux = resources.candidate_data_dirs({}, "linux", tmp_path)
    assert linux[0] == tmp_path / ".config" / "sublime-text"
    xdg = resources.candidate_data_dirs({"XDG_CONFIG_HOME": str(tmp_path / "x")}, "linux", tmp_path)
    assert xdg[0] == tmp_path / "x" / "sublime-text"
    mac = resources.candidate_data_dirs({}, "darwin", tmp_path)
    assert mac[0] == tmp_path / "Library" / "Application Support" / "Sublime Text"
    assert resources.platform_name("darwin") == "OSX"
    assert resources.platform_name("linux") == "Linux"
    assert resources.platform_name("win32") == "Windows"


def test_locate(tmp_path: Path) -> None:
    data, app = make_install(tmp_path)
    env = {"APPDATA": str(tmp_path), "ProgramFiles": str(tmp_path / "Program Files")}
    found = resources.locate(env=env, system="win32", home=tmp_path)
    assert found == resources.SourceInstall(data, app)
    assert found is not None and found.user_dir == data / "Packages" / "User"
    # explicit folders win; a portable install keeps its data in "Data"
    portable = tmp_path / "portable"
    (portable / "Data" / "Packages").mkdir(parents=True)
    got = resources.locate(data_dir=portable, app_dir=app, env={}, system="win32", home=tmp_path)
    assert got == resources.SourceInstall(portable / "Data", app)
    assert resources.locate(env={}, system="linux", home=tmp_path / "nobody") is None


def test_scan_and_precedence(tmp_path: Path) -> None:
    data, app = make_install(tmp_path)
    index = resources.scan(resources.SourceInstall(data, app))
    names = index.names()
    assert "Packages/User/Preferences.sublime-settings" in names
    assert "Packages/Fancy Theme/Fancy.sublime-color-scheme" in names
    assert "Packages/Color Scheme - Test/Tiny.tmTheme" in names
    # the installed package replaced the bundled one of the same name
    assert "Packages/Fancy Theme/Old.sublime-color-scheme" not in names
    assert not any(n.endswith("README.md") for n in names)
    assert index.read_text("Packages/Fancy Theme/Fancy.sublime-color-scheme").startswith("{")
    assert "sublime-package > Fancy" in index.location(
        "Packages/Fancy Theme/Fancy.sublime-color-scheme"
    )
    # a bare file name is found in any package, the defining package before User
    assert (
        index.find("Fancy.sublime-color-scheme")
        == "Packages/Fancy Theme/Fancy.sublime-color-scheme"
    )
    assert index.find("tiny.TMTHEME") == "Packages/Color Scheme - Test/Tiny.tmTheme"
    assert index.find("Packages\\Color Scheme - Test\\Tiny.tmTheme") is not None
    assert index.find("Nope.sublime-color-scheme") is None
    with pytest.raises(resources.ImportSourceError):
        index.read_bytes("Packages/X/y")


def test_loose_files_override_zip_members(tmp_path: Path) -> None:
    data, app = make_install(tmp_path)
    loose = data / "Packages" / "Fancy Theme"
    loose.mkdir()
    (loose / "Fancy.sublime-color-scheme").write_text('{"name": "Loose"}', encoding="utf-8")
    index = resources.scan(resources.SourceInstall(data, app))
    assert "Loose" in index.read_text("Packages/Fancy Theme/Fancy.sublime-color-scheme")


def test_broken_zip_is_reported(tmp_path: Path) -> None:
    data, app = make_install(tmp_path)
    (data / "Installed Packages" / "Broken.sublime-package").write_bytes(b"not a zip")
    index = resources.scan(resources.SourceInstall(data, app))
    assert any("Broken" in e for e in index.errors)


def test_sublime_json_allows_raw_tabs_in_strings() -> None:
    assert resources.loads('{"a": "x\ty", } // c') == {"a": "x\ty"}
    assert resources.loads("// nothing") is None
    with pytest.raises(jsonc.JsoncError):
        resources.loads("{")


def test_list_schemes(tmp_path: Path) -> None:
    data, app = make_install(tmp_path)
    index = resources.scan(resources.SourceInstall(data, app))
    assert P.list_schemes(index) == [
        ("Packages/Fancy Theme/Fancy.sublime-color-scheme", "Fancy Theme"),
        ("Packages/User/My Scheme.sublime-color-scheme", "User"),
        ("Packages/Color Scheme - Test/Tiny.tmTheme", "Color Scheme - Test"),
    ]


# -- plans -------------------------------------------------------------------------------------
@pytest.fixture
def env(tmp_path: Path) -> dict[str, Any]:
    data, app = make_install(tmp_path / "source")
    paths = AppPaths(
        tmp_path / "u3k" / "config", tmp_path / "u3k" / "data", tmp_path / "u3k" / "log"
    )
    paths.ensure()
    index = resources.scan(resources.SourceInstall(data, app))
    targets = P.targets_for(paths, DATA / "default_settings.jsonc")
    base = jsonc.load(DATA / "themes" / "untitled-dark.jsonc")
    defaults = load_bindings(DATA / "default_keymap.jsonc", source="default")
    return {"paths": paths, "index": index, "targets": targets, "base": base, "defaults": defaults}


def build(env: dict[str, Any], **kw: Any) -> P.ImportPlan:
    kw.setdefault("base_theme", env["base"])
    kw.setdefault("existing_bindings", env["defaults"])
    return P.build_plan(env["index"], env["targets"], **kw)


def effective(paths: AppPaths) -> Settings:
    s = Settings()
    loader = SettingsLoader(
        s,
        default_file=DATA / "default_settings.jsonc",
        user_file=paths.user_settings,
        user_syntax_dir=paths.syntax_settings_dir,
    )
    loader.load_all()
    assert loader.errors == []
    return s


def test_settings_plan_writes_nothing_until_applied(env: dict[str, Any]) -> None:
    paths: AppPaths = env["paths"]
    plan = build(env, parts=["settings"])
    assert not paths.user_settings.exists()
    titles = [c.title for c in plan.changes]
    assert titles == ["Settings", "Theme Fancy", "Python settings"]
    text = plan.preview_text()
    assert "editor.font_size = 13  (default: 11)   ← font_size: 13" in text
    assert 'theme = "sublime-fancy"' in text
    assert "ignored_packages" in text and "Sublime packages" in text
    assert "my_plugin_setting" in text
    assert "LSP.sublime-settings" in text  # a package's settings, not a syntax
    assert "editor.translate_tabs_to_spaces = true" in text  # already in effect
    assert "Already in effect" in text
    assert list(paths.config_dir.rglob("*")) == []


def test_apply_settings_plan(env: dict[str, Any]) -> None:
    paths: AppPaths = env["paths"]
    result = P.apply_plan(build(env, parts=["settings"]))
    assert result.backups == []
    s = effective(paths)
    assert s.get("editor.font_size") == 13
    assert s.get("editor.font_face") == "JetBrains Mono"
    assert s.get("editor.rulers") == [80, 100]
    assert s.get("editor.show_whitespace") is False
    assert s.get("editor.trim_trailing_whitespace_on_save") is True
    assert s.get("theme") == "sublime-fancy"
    assert s.get("editor.rulers", syntax="python") == [88]
    text = paths.user_settings.read_text(encoding="utf-8")
    assert "// from Sublime: font_size" in text
    assert (paths.syntax_settings_dir / "python.jsonc").is_file()
    theme = load_theme(paths.config_dir / "themes" / "sublime-fancy.jsonc")
    assert theme.name == "Fancy (Sublime)"
    assert theme.ui["caret"] == "#ff0000"  # from the User override of the scheme
    assert theme.scope("comment").fg == "#999999"
    # importing again changes nothing
    again = build(env, parts=["settings"])
    assert again.is_empty, again.preview_text()
    assert "Nothing to write" in again.preview_text()


def test_existing_user_settings_are_merged_and_backed_up(env: dict[str, Any]) -> None:
    paths: AppPaths = env["paths"]
    original = '// mine\n{\n  "editor": { "font_size": 15, "word_wrap": true }, // keep\n}\n'
    paths.user_settings.write_text(original, encoding="utf-8")
    plan = build(env, parts=["settings"])
    assert "editor.font_size = 13  (yours: 15)" in plan.preview_text()
    now = datetime(2026, 11, 28, 15, 30, 0)
    result = P.apply_plan(plan, now=now)
    bak = paths.config_dir / "settings.jsonc.sublime-backup-20261128-153000"
    assert bak in result.backups
    assert bak.read_text(encoding="utf-8") == original
    text = paths.user_settings.read_text(encoding="utf-8")
    assert text.startswith("// mine\n") and "// keep" in text
    assert effective(paths).get("editor.word_wrap") is True
    assert effective(paths).get("editor.font_size") == 13


def test_backup_names_do_not_collide(tmp_path: Path) -> None:
    target = tmp_path / "keymap.jsonc"
    target.write_text("[]", encoding="utf-8")
    now = datetime(2026, 1, 2, 3, 4, 5)
    first = P.backup_path(target, now)
    first.write_text("older backup", encoding="utf-8")
    plan = P.ImportPlan("x", changes=[P.FileChange(target, "[]", "[1]\n", "Key bindings")])
    result = P.apply_plan(plan, now=now)
    assert result.backups == [first.with_name(first.name + "-1")]
    assert first.read_text(encoding="utf-8") == "older backup"


def test_apply_refuses_when_a_file_changed_since_the_preview(env: dict[str, Any]) -> None:
    paths: AppPaths = env["paths"]
    plan = build(env, parts=["settings"])
    paths.user_settings.write_text("{}", encoding="utf-8")
    with pytest.raises(P.PlanConflict):
        P.apply_plan(plan)
    assert not (paths.config_dir / "themes").exists()  # nothing written


def test_broken_user_settings_stop_the_import(env: dict[str, Any]) -> None:
    env["paths"].user_settings.write_text("{ broken", encoding="utf-8")
    with pytest.raises(resources.ImportSourceError, match="fix your settings first"):
        build(env, parts=["settings"])


def test_keymap_plan(env: dict[str, Any]) -> None:
    paths: AppPaths = env["paths"]
    paths.user_keymap.write_text(
        '// mine\n[\n  { "keys": ["f1"], "command": "app.about" },\n]\n', encoding="utf-8"
    )
    plan = build(env, parts=["keymap"])
    [change] = plan.changes
    text = plan.preview_text()
    assert "ctrl+alt+d" in text
    assert "already bound like this in the default keymap" in text  # ctrl+d
    assert "no equivalent for the command 'build'" in text
    assert "spell_check" in text or "with these args" in text
    assert "regex_contains" in text
    P.apply_plan(plan)
    after = paths.user_keymap.read_text(encoding="utf-8")
    assert after.startswith("// mine\n")
    assert "// --- imported from Sublime Text (Default (Windows).sublime-keymap) ---" in after
    bindings = parse_bindings(jsonc.loads(after), source="user")
    cmds = [b.command for b in bindings]
    assert cmds[0] == "app.about"
    assert "editor.insert_line_before" in cmds
    assert "palette.show_commands" in cmds
    [goto] = [b for b in bindings if b.command == "goto.anything"]
    assert goto.when == "(syntax == 'python' || syntax == 'javascript')"
    assert ("alt+shift+/",) in [b.keys for b in bindings]
    assert change.before is not None


def test_keymap_plan_for_another_platform_and_missing_files(env: dict[str, Any]) -> None:
    # the fake install has Windows' keymap and this platform's: ask for a third one
    other = next(p for p in ("Linux", "OSX") if p != resources.platform_name())
    plan = build(env, parts=["keymap"], platform=other)
    assert plan.is_empty
    assert any(f"Default ({other}).sublime-keymap" in n for n in plan.notes)


def test_color_scheme_plan_activates_the_theme(env: dict[str, Any]) -> None:
    paths: AppPaths = env["paths"]
    plan = build(env, parts=["color_scheme"], scheme="Packages/Color Scheme - Test/Tiny.tmTheme")
    assert plan.theme == "sublime-tiny"
    assert [c.title for c in plan.changes] == ["Settings", "Theme Tiny"]
    P.apply_plan(plan)
    assert effective(paths).get("theme") == "sublime-tiny"
    theme = load_theme(paths.config_dir / "themes" / "sublime-tiny.jsonc")
    assert theme.ui["background"] == "#000000"
    again = build(env, parts=["color_scheme"], scheme="Tiny.tmTheme")
    assert again.is_empty
    assert any("already up to date" in n for n in again.notes)
    assert any("already active" in n for n in again.notes)


def test_unknown_scheme_is_skipped(env: dict[str, Any]) -> None:
    plan = build(env, parts=["color_scheme"], scheme="Nope.sublime-color-scheme")
    assert plan.is_empty
    assert "not found" in plan.preview_text()


def test_broken_scheme_is_reported(env: dict[str, Any], tmp_path: Path) -> None:
    user = env["index"].install.user_dir
    (user / "Bad.sublime-color-scheme").write_text("{ nope", encoding="utf-8")
    index = resources.scan(env["index"].install)
    plan = P.build_plan(
        index,
        env["targets"],
        parts=["color_scheme"],
        scheme="Bad.sublime-color-scheme",
        base_theme=env["base"],
    )
    assert plan.is_empty
    assert "cannot read" in plan.preview_text()


def test_no_preferences(env: dict[str, Any]) -> None:
    user = env["index"].install.user_dir
    for f in user.glob("*.sublime-settings"):
        f.unlink()
    index = resources.scan(env["index"].install)
    plan = P.build_plan(index, env["targets"], parts=["settings"], base_theme=env["base"])
    assert plan.is_empty
    assert any("no Packages/User/Preferences" in n for n in plan.notes)


def test_platform_preferences_override_the_general_ones(env: dict[str, Any]) -> None:
    user = env["index"].install.user_dir
    (user / "Preferences (Windows).sublime-settings").write_text(
        '{"font_size": 16}', encoding="utf-8"
    )
    index = resources.scan(env["index"].install)
    plan = P.build_plan(index, env["targets"], parts=["settings"], base_theme=env["base"])
    assert "editor.font_size = 16" in plan.preview_text()


def test_two_sublime_syntaxes_for_one_of_ours_share_one_file(env: dict[str, Any]) -> None:
    user = env["index"].install.user_dir
    (user / "JavaScript.sublime-settings").write_text('{"tab_size": 2}', encoding="utf-8")
    (user / "JSX.sublime-settings").write_text('{"rulers": [100]}', encoding="utf-8")
    index = resources.scan(env["index"].install)
    plan = P.build_plan(index, env["targets"], parts=["settings"], base_theme=env["base"])
    [js] = [c for c in plan.changes if c.path.name == "javascript.jsonc"]
    assert js.title == "JSX settings + JavaScript"
    P.apply_plan(plan)
    s = effective(env["paths"])
    assert s.get("editor.tab_size", syntax="javascript") == 2
    assert s.get("editor.rulers", syntax="javascript") == [100]
