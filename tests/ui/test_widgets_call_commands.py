"""Guard: a button / menu / key handler in ``ui/`` that runs a command by a literal id names a
command that exists (so a renamed or removed command cannot silently leave a dead button), and
the features the code review listed as "no named command" are commands."""

from __future__ import annotations

import ast
import importlib.util
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
UI = ROOT / "src" / "untitled3000" / "ui"
ID = re.compile(r"[a-z_]+\.[a-z_0-9.]+")


def _registry_ids() -> set[str]:
    spec = importlib.util.spec_from_file_location("gen_docs", ROOT / "tools" / "gen_docs.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["gen_docs"] = mod
    spec.loader.exec_module(mod)
    reg, _ = mod._registry_and_keymap()
    return {c.id for c in reg.all()}


def command_id_literals(source: str, ids: set[str], areas: set[str]) -> list[tuple[int, str]]:
    """``(line, text)`` of every command-id-shaped string literal (``area.verb_object``, the
    area one that exists) inside the arguments of any call in ``source`` that is not a
    registered command. Reaches literals inside tuples, lists, dicts and lambdas of the
    arguments, so ``run("x.y")`` helpers, menu tables and ``command_call`` are all covered."""
    found: list[tuple[int, str]] = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call):
            continue
        for arg in [*node.args, *(k.value for k in node.keywords)]:
            for c in ast.walk(arg):
                if (
                    isinstance(c, ast.Constant)
                    and isinstance(c.value, str)
                    and ID.fullmatch(c.value)
                    and c.value.split(".")[0] in areas
                    and c.value not in ids
                ):
                    found.append((c.lineno, c.value))
    return found


def _not_a_command(text: str, defaults: str) -> bool:
    """Dotted strings that are not command ids: file names, prefixes and setting keys (the
    last part of a setting key is a key of ``default_settings.jsonc``)."""
    last = text.rsplit(".", 1)[-1]
    return last in ("json", "html") or text.endswith(("_", ".")) or f'"{last}' in defaults


def _unknown_ids() -> list[str]:
    ids = _registry_ids()
    areas = {i.split(".")[0] for i in ids}
    from untitled3000.core.paths import package_data_dir

    defaults = (package_data_dir() / "default_settings.jsonc").read_text(encoding="utf-8")
    out: list[str] = []
    for path in sorted(UI.rglob("*.py")):
        for line, text in command_id_literals(path.read_text(encoding="utf-8"), ids, areas):
            if _not_a_command(text, defaults) and text not in ids:
                continue
            out.append(f"{path.name}:{line} {text}")
    return out


def test_command_ids_in_ui_calls_exist() -> None:
    assert _unknown_ids() == []


def test_the_scan_finds_a_typo() -> None:
    ids = {"debug.edit_watch", "terminal.copy"}
    areas = {"debug", "terminal"}
    src = (
        "def f(frame, run):\n"
        "    frame.run_command('debug.edit_watch')\n"
        "    run('terminal.cpoy')\n"  # through a local closure
        "    table = dict(a=('debug.edit_wacth', lambda: 1))\n"  # inside a tuple in a keyword
        "    g(['terminal.copy', 'debug.remove_watch'])\n"  # inside a list
        "    h('os.path')\n"  # not a command area: ignored
    )
    assert command_id_literals(src, ids, areas) == [
        (3, "terminal.cpoy"),
        (4, "debug.edit_wacth"),
        (5, "debug.remove_watch"),
    ]


def test_review_listed_features_are_commands() -> None:
    ids = _registry_ids()
    wanted = {
        "terminal.copy", "terminal.paste", "terminal.select_all", "terminal.next",
        "terminal.previous", "debug.edit_watch", "debug.remove_watch",
        "debug.remove_all_watches", "debug.set_variable_value", "debug.set_exception_filter",
        "debug.set_exception_condition", "micropython.open_device_file",
        "micropython.download_device_file", "micropython.upload_files",
        "micropython.new_device_folder", "micropython.rename_device_file",
        "micropython.delete_device_file", "micropython.refresh_device_files",
        "sidebar.open", "sidebar.copy_path", "sidebar.reveal", "file.reload_from_disk",
        "file.keep_my_version", "file.show_disk_diff",
    }  # fmt: skip
    assert wanted - ids == set()


def test_sidebar_menu_entries_are_command_ids() -> None:
    ids = _registry_ids()
    text = (UI / "sidebar.py").read_text(encoding="utf-8")
    used = set(re.findall(r'\("[^"]+", "([a-z_]+\.[a-z_.]+)"\)', text))
    assert used and used - ids == set()
