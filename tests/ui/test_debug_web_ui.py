"""GUI end to end with PHP (Xdebug) and Node.js through the editor's own debug adapters:
the built-in configurations of a composer / npm project, breakpoint margin, stop marks,
panes, console, step, exit code. Marker ``dap_integration``; skipped without the runtime."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from tests.ui.conftest import pump
from untitled3000.ui.debug import gutter
from untitled3000.ui.editor.styling import MARGIN_DEBUG

pytestmark = pytest.mark.dap_integration

TIMEOUT = 30.0
PHP = """\
<?php
function scale(int $v, int $k): int {
    $r = $v * $k;
    return $r;
}
$total = 0;
for ($i = 0; $i < 4; $i++) {
    $total += scale($i, 10);
}
echo "suma $total\\n";
exit(5);
"""
JS = """\
// the same program, on the same lines
function scale(v, k) {
  const r = v * k;
  return r;
}
let total = 0;
for (let i = 0; i < 4; i++) {
  total += scale(i, 10);
}
console.log("suma", total);
process.exitCode = 5;
"""


def _has_xdebug() -> bool:
    php = shutil.which("php")
    if php is None:
        return False
    try:
        out = subprocess.run([php, "-m"], capture_output=True, text=True, timeout=20).stdout
    except OSError, subprocess.SubprocessError:
        return False
    return "xdebug" in out.lower()


def _texts(tree: Any, item: Any = None) -> list[str]:
    item = item if item is not None else tree.GetRootItem()
    out: list[str] = []
    child, cookie = tree.GetFirstChild(item)
    while child.IsOk():
        out.append(tree.GetItemText(child))
        out += _texts(tree, child)
        child, cookie = tree.GetNextChild(item, cookie)
    return out


def _debug(u3k: Any, root: Path, name: str, config: str, variable: str, watch: str) -> str:
    """Stop in ``scale`` of ``root / name`` (line 3), look around, step, run to the end;
    returns the console text."""
    u3k.workspace.load(root)
    path = (root / name).resolve()
    u3k.open_file(path)
    assert pump(lambda: u3k.find_view(path) is not None)
    view = u3k.find_view(path)
    assert view.GetMarginWidth(MARGIN_DEBUG) > 0  # without any breakpoint yet
    view.GotoLine(2)  # r = v * k
    assert u3k.run_command("debug.toggle_breakpoint")
    dbg = u3k.debug
    assert u3k.run_command("debug.start", {"name": config})  # a built-in configuration
    assert pump(lambda: dbg.stopped, timeout=TIMEOUT)
    assert pump(lambda: dbg.exec_mark is not None and dbg.exec_mark[1] == 2)
    assert pump(lambda: gutter.ENABLED in gutter.markers_on(view, 2))
    assert pump(lambda: any("scale" in t for t in _texts(dbg.panes.stack.tree)), timeout=10)
    variables = dbg.panes.variables
    assert pump(lambda: f"{variable} = 0" in _texts(variables.vt.tree), timeout=10)
    dbg.add_watch(watch)
    assert pump(
        lambda: any(f"{watch} = 10" in t for t in _texts(dbg.panes.watch.vt.tree)), timeout=10
    )
    assert u3k.run_command("debug.step_over")
    assert pump(lambda: dbg.stopped and dbg.exec_mark is not None and dbg.exec_mark[1] == 3)
    assert u3k.run_command("debug.remove_all_breakpoints")  # else it stops 3 more times
    assert u3k.run_command("debug.start")  # F5 while paused = continue
    assert pump(lambda: dbg.sstate == "terminated", timeout=TIMEOUT)
    return dbg.panes.console.text()


@pytest.mark.skipif(not _has_xdebug(), reason="php with Xdebug missing")
def test_debug_a_php_script(u3k, tmp_path: Path) -> None:
    root = tmp_path / "phpapp"
    root.mkdir()
    (root / "composer.json").write_text("{}", encoding="utf-8")
    (root / "app.php").write_bytes(PHP.encode("utf-8"))
    text = _debug(u3k, root, "app.php", "PHP: Current File", "$v", "$v + $k")
    assert "suma 60" in text and "exit code 5" in text


@pytest.mark.skipif(shutil.which("node") is None, reason="node missing")
def test_debug_a_node_script(u3k, tmp_path: Path) -> None:
    root = tmp_path / "nodeapp"
    root.mkdir()
    (root / "package.json").write_text("{}", encoding="utf-8")
    (root / "app.js").write_bytes(JS.encode("utf-8"))
    text = _debug(u3k, root, "app.js", "Node: Current File", "v", "v + k")
    assert "suma 60" in text and "exit code 5" in text
