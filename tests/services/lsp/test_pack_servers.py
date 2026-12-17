"""Language servers of language packs (API 1.8.0) in the LSP service: the wire language
id from ``lsp_ids``, ``extends``, project folders searched first, ``install_hint``,
``trusted_only``, and a quiet partial override of a disabled pack's server."""

from __future__ import annotations

import logging
import sys
from pathlib import Path
from typing import Any

import pytest

from untitled3000.core.language_packs import ServerContribution, ToolCommand, ToolPaths
from untitled3000.core.pack_tools import PACK_SERVERS, PackServer
from untitled3000.core.syntax import REGISTRY, SyntaxDef
from untitled3000.services.lsp.manager import missing_message
from untitled3000.services.lsp.servers import (
    ServerSpec,
    resolve_command,
    specs_from_settings,
    wire_language_id,
)

IS_WINDOWS = sys.platform == "win32"


@pytest.fixture
def typescript_pack() -> Any:
    """A pack splits TypeScript off the editor's one JavaScript syntax."""
    ts = SyntaxDef(
        id="typescript",
        name="TypeScript",
        extensions=("ts", "tsx", "mts", "cts"),
        extends="javascript",
        lsp_ids=(("tsx", "typescriptreact"),),
    )
    d = REGISTRY.register(ts, "ts_pack")
    yield ts
    d.dispose()


def test_wire_ids_come_from_the_syntax(typescript_pack: SyntaxDef) -> None:
    assert wire_language_id("typescript", "file:///p/a.ts") == "typescript"
    assert wire_language_id("typescript", "file:///p/a.TSX") == "typescriptreact"
    assert wire_language_id("javascript", "file:///p/a.jsx") == "javascriptreact"
    assert wire_language_id("toy_unknown", "file:///p/a.toy") == "toy_unknown"


def test_a_server_for_javascript_serves_a_pack_language_that_extends_it(
    typescript_pack: SyntaxDef,
) -> None:
    user = ServerSpec(name="mine", command=("x",), languages=("javascript",))
    assert user.handles("typescript", "file:///p/a.ts")
    assert user.serves_syntax("typescript")
    other = ServerSpec(name="css", command=("x",), languages=("css",))
    assert not other.handles("typescript", "file:///p/a.ts")
    assert not other.serves_syntax("typescript")


def test_project_dirs_are_searched_first_and_only_when_trusted(tmp_path: Path) -> None:
    vendor = tmp_path / "vendor" / "bin"
    vendor.mkdir(parents=True)
    name = "toy-ls.exe" if IS_WINDOWS else "toy-ls"
    (vendor / name).write_bytes(b"")
    if not IS_WINDOWS:
        (vendor / name).chmod(0o755)
    none = str(tmp_path / "none")
    found = resolve_command(
        ["toy-ls"], tmp_path, search_path=none, trusted=True, project_dirs=("vendor/bin",)
    )
    assert found is not None and Path(found[0]).parent == vendor
    assert (
        resolve_command(
            ["toy-ls"], tmp_path, search_path=none, trusted=False, project_dirs=("vendor/bin",)
        )
        is None
    )


def test_install_hint_replaces_the_generic_advice() -> None:
    msg = missing_message("toy_ls", "toy-ls", "install it with `toyup add ls`")
    assert (
        msg
        == "toy-ls not found — install it with `toyup add ls`, or set lsp.servers.toy_ls.command"
    )


def test_a_partial_override_of_a_missing_pack_server_is_quiet(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING):
        specs = specs_from_settings({"toy_ls": {"enabled": False}})
    assert all(s.name != "toy_ls" for s in specs)
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_pack_server_metadata_is_registered_by_name() -> None:
    spec = ServerContribution(
        name="toy_ls",
        command=ToolCommand({"*": ("toy-ls",)}, ()),
        languages=("toy",),
        install_hint="toyup add ls",
    )
    d = PACK_SERVERS.register(
        "toy_ls", PackServer("toy_pack", ToolPaths("node", "python", "/p"), spec), "toy_pack"
    )
    try:
        meta = PACK_SERVERS.get("toy_ls")
        assert meta is not None and meta.spec.install_hint == "toyup add ls"
        assert meta.spec.trusted_only  # the default for a pack's server
    finally:
        d.dispose()


def test_the_fixture_packs_server_publishes_problems(tmp_path: Path) -> None:
    """tests/plugin_fixtures/toy_pack/server.py (used by the GUI scenarios) speaks LSP."""
    from lsp_helpers import Recorder

    from untitled3000.core.async_bridge import AsyncRuntime
    from untitled3000.services.lsp.events import DiagnosticsEvent
    from untitled3000.services.lsp.manager import LspManager
    from untitled3000.services.lsp.uris import path_to_uri

    server = Path(__file__).parents[2] / "plugin_fixtures" / "toy_pack" / "server.py"
    spec = ServerSpec(name="toy_ls", command=(sys.executable, str(server)), languages=("toy",))
    rt = AsyncRuntime("toy-ls").start()
    rec = Recorder()
    m = LspManager(rt, tmp_path, [spec], rec, trusted=True)
    try:
        m.open(path_to_uri(tmp_path / "a.toy"), "toy", "one error\n")
        ev = rec.wait(DiagnosticsEvent, lambda e: len(e.diagnostics) == 1, 20)
        assert ev.diagnostics[0]["message"] == "toy error"
    finally:
        m.stop().result(20)
        rt.shutdown()
