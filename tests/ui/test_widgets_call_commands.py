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


def _literal_ids() -> list[tuple[str, int, str]]:
    """``(file, line, id)`` of every string literal command id passed as the first argument of
    ``run_command(...)`` / ``command_call(frame, ...)`` in ``ui/``."""
    found: list[tuple[str, int, str]] = []
    for path in sorted(UI.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            name = (
                node.func.attr
                if isinstance(node.func, ast.Attribute)
                else getattr(node.func, "id", "")
            )
            index = {"run_command": 0, "command_call": 1}.get(name)
            if index is None or len(node.args) <= index:
                continue
            arg = node.args[index]
            if (
                isinstance(arg, ast.Constant)
                and isinstance(arg.value, str)
                and ID.fullmatch(arg.value)
            ):
                found.append((path.name, node.lineno, arg.value))
    return found


def test_literal_command_ids_in_ui_exist() -> None:
    ids = _registry_ids()
    missing = [f"{f}:{n} {c}" for f, n, c in _literal_ids() if c not in ids]
    assert missing == []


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
