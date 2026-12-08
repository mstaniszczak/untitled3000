"""The real TypeScript 7 server (``tsc --lsp --stdio``) through the manager.

Skipped unless ``U3K_TEST_TSC_DIR`` names a folder with ``npm install typescript`` done in it
(its ``node_modules/.bin`` is searched). Diagnostics arrive by pull (``textDocument/diagnostic``).
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from lsp_helpers import Recorder

from untitled3000.core.async_bridge import AsyncRuntime
from untitled3000.services.lsp.events import DiagnosticsEvent, ServerStateEvent
from untitled3000.services.lsp.manager import LspManager
from untitled3000.services.lsp.servers import ServerSpec
from untitled3000.services.lsp.uris import path_to_uri

pytestmark = pytest.mark.lsp_integration

TSC_DIR = os.environ.get("U3K_TEST_TSC_DIR")
TIMEOUT = 60


@pytest.mark.skipif(not TSC_DIR, reason="U3K_TEST_TSC_DIR is not set")
def test_real_tsc_reports_diagnostics_by_pull_and_hovers(
    runtime: AsyncRuntime, recorder: Recorder, tmp_path: Path
) -> None:
    assert TSC_DIR is not None
    (tmp_path / "tsconfig.json").write_text(
        '{"compilerOptions": {"strict": true, "allowJs": true, "checkJs": true}}'
    )
    files = {
        "a.ts": "const x: number = 's';\nfunction f(a: number) { return a; }\n",
        "c.js": "/** @type {number} */\nlet z = 's';\n",
    }
    spec = ServerSpec("typescript", ("tsc", "--lsp", "--stdio"), ("javascript",))
    search = str(Path(TSC_DIR) / "node_modules" / ".bin")
    m = LspManager(runtime, tmp_path, [spec], recorder, search_path=search, trusted=True)
    try:
        for name, text in files.items():
            (tmp_path / name).write_text(text)
            m.open(path_to_uri(tmp_path / name), "javascript", text)
        recorder.wait(ServerStateEvent, lambda e: e.state == "running", TIMEOUT)
        for name in files:
            uri = path_to_uri(tmp_path / name)
            ev = recorder.wait(
                DiagnosticsEvent, lambda e, u=uri: e.uri == u and bool(e.diagnostics), TIMEOUT
            )
            assert "not assignable" in ev.diagnostics[0]["message"]
        hover = m.hover(path_to_uri(tmp_path / "a.ts"), {"line": 1, "character": 10}).result(
            TIMEOUT
        )
        assert hover is not None and "function f(a: number): number" in str(hover)
    finally:
        m.stop().result(TIMEOUT)
