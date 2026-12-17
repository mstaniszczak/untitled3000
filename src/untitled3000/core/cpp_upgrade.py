"""The upgrade path from the built-in C / C++ support of 0.9 to the ``cpp`` language pack
(0.10.0).

Opening a C / C++ file without the pack gets the usual pack offer
(``ui/plugins/pack_offers.py``). When the user had C / C++ configured, its text says
:data:`MESSAGE` instead: what they used is a plugin now. "Configured" means one of:

* a setting of the old built-in support in the user or project layer: ``lsp.clangd.*``,
  ``lsp.servers.clangd``, ``debug.lldb_dap_path`` / ``lldb_python_dir`` / ``gdb_path``,
  or per-syntax settings of ``cpp`` (``"syntax": {"cpp": …}``, ``syntax/cpp.jsonc``)
  (:func:`settings_use_cpp`);
* a project ``launch.json`` with an ``lldb-dap`` or ``gdb`` configuration
  (:func:`launch_uses_native`, :func:`launch_file_uses_native`).

Nothing is installed without the user's click. Pure functions; the one that reads
``launch.json`` reads at most :data:`MAX_LAUNCH_BYTES` and runs in a worker. No wx.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from untitled3000.core import jsonc
from untitled3000.core.project import CONFIG_DIR, LAUNCH_FILE
from untitled3000.core.settings import flatten

PACK = "cpp"
MESSAGE = "C / C++ support is a plugin now"
NATIVE_TYPES = frozenset({"lldb-dap", "gdb"})
#: settings of 0.9's built-in C / C++ support (a key or the start of one)
OLD_KEYS = (
    "lsp.clangd",
    "lsp.servers.clangd",
    "debug.lldb_dap_path",
    "debug.lldb_python_dir",
    "debug.gdb_path",
)
MAX_LAUNCH_BYTES = 1024 * 1024


def settings_use_cpp(layers: Iterable[Any]) -> bool:
    """True when a settings layer (``LayerData``: ``general`` tree, ``syntax`` sections)
    sets a key of :data:`OLD_KEYS` or has settings for the syntax ``cpp``."""
    for layer in layers:
        syntax = getattr(layer, "syntax", None)
        if isinstance(syntax, Mapping) and syntax.get(PACK):
            return True
        general = getattr(layer, "general", None)
        if not isinstance(general, Mapping):
            continue
        for key in flatten(dict(general)):
            if any(key == k or key.startswith(k + ".") for k in OLD_KEYS):
                return True
            if key == f"syntax.{PACK}" or key.startswith(f"syntax.{PACK}."):
                return True
    return False


def launch_uses_native(text: str) -> bool:
    """True when a ``launch.json`` text has a configuration of type ``lldb-dap`` / ``gdb``
    (False for a file that does not parse)."""
    try:
        data = jsonc.loads(text)
    except jsonc.JsoncError:
        return False
    configs = data.get("configurations") if isinstance(data, dict) else None
    if not isinstance(configs, list):
        return False
    return any(isinstance(c, dict) and c.get("type") in NATIVE_TYPES for c in configs)


def launch_file_uses_native(root: Path) -> bool:
    """:func:`launch_uses_native` of the project's ``.untitled/launch.json`` (False when it
    is missing, unreadable or larger than :data:`MAX_LAUNCH_BYTES`). Blocking: run it in a
    worker."""
    path = root / CONFIG_DIR / LAUNCH_FILE
    try:
        if path.stat().st_size > MAX_LAUNCH_BYTES:
            return False
        text = path.read_text(encoding="utf-8-sig")
    except OSError, UnicodeDecodeError:
        return False
    return launch_uses_native(text)
