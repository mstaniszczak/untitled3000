"""The C / C++ upgrade path's rules (core/cpp_upgrade.py): which settings and launch.json
files mean "the user had C / C++ configured"."""

from __future__ import annotations

from pathlib import Path

import pytest

from untitled3000.core import cpp_upgrade
from untitled3000.core.settings import LayerData


@pytest.mark.parametrize(
    "general",
    [
        {"lsp": {"clangd": {"path": "C:/LLVM/bin/clangd.exe"}}},
        {"lsp.clangd.query_driver": ["**/gcc"]},  # a dotted key in a project file
        {"lsp": {"clangd": {}}},
        {"lsp": {"servers": {"clangd": {"enabled": False}}}},
        {"debug": {"lldb_dap_path": "/opt/llvm/bin/lldb-dap"}},
        {"debug": {"lldb_python_dir": "C:/Python310"}},
        {"debug": {"gdb_path": "xtensa-esp32-elf-gdb"}},
        {"syntax": {"cpp": {"editor": {"tab_size": 2}}}},
    ],
)
def test_old_cpp_settings_count(general: dict[str, object]) -> None:
    assert cpp_upgrade.settings_use_cpp([LayerData(general)])


@pytest.mark.parametrize(
    "general",
    [
        {},
        {"lsp": {"servers": {"basedpyright": {"enabled": False}}}},
        {"lsp": {"clangd_extra": 1}},  # only whole key segments
        {"debug": {"just_my_code": False, "gdb": 1}},
        {"syntax": {"python": {"editor": {"tab_size": 2}}}},
    ],
)
def test_other_settings_do_not(general: dict[str, object]) -> None:
    assert not cpp_upgrade.settings_use_cpp([LayerData(general)])


def test_a_syntax_file_and_any_layer_count() -> None:
    assert cpp_upgrade.settings_use_cpp([LayerData(), LayerData({}, {"cpp": {"x": 1}})])
    assert not cpp_upgrade.settings_use_cpp([LayerData({}, {"cpp": {}})])  # an empty file
    assert not cpp_upgrade.settings_use_cpp([])


@pytest.mark.parametrize(
    ("text", "native"),
    [
        ('{"configurations": [{"name": "a", "type": "lldb-dap"}]}', True),
        ('{"configurations": [{"name": "a"}, {"name": "b", "type": "gdb"},]} // c', True),
        ('{"configurations": [{"name": "a", "type": "python"}]}', False),
        ('{"configurations": "lldb-dap"}', False),
        ('["lldb-dap"]', False),
        ("{not json", False),
        ("", False),
    ],
)
def test_launch_uses_native(text: str, native: bool) -> None:
    assert cpp_upgrade.launch_uses_native(text) is native


def test_launch_file_uses_native(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert not cpp_upgrade.launch_file_uses_native(tmp_path)  # no .untitled/launch.json
    path = tmp_path / ".untitled" / "launch.json"
    path.parent.mkdir()
    path.write_bytes(b'\xef\xbb\xbf{"configurations": [{"name": "a", "type": "gdb"}]}')
    assert cpp_upgrade.launch_file_uses_native(tmp_path)  # a BOM is fine
    path.write_bytes(b"\xff\xfe not utf-8")
    assert not cpp_upgrade.launch_file_uses_native(tmp_path)
    path.write_text('{"configurations": [{"name": "a", "type": "gdb"}]}', encoding="utf-8")
    monkeypatch.setattr(cpp_upgrade, "MAX_LAUNCH_BYTES", 10)
    assert not cpp_upgrade.launch_file_uses_native(tmp_path)  # too large: not read
