"""The ``"debug"`` settings section as a typed value (defaults = ``default_settings.jsonc``)."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, fields
from typing import Any

log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class DebugSettings:
    just_my_code: bool = True
    stop_on_entry: bool = False
    show_return_values: bool = True
    console_max_lines: int = 10000
    adapter_timeout_s: float = 30.0
    request_timeout_s: float = 10.0
    # C / C++ (services/dap/native.py); "" = find it (PATH, then the LLVM install folders)
    lldb_dap_path: str = ""
    lldb_python_dir: str = ""  # folder with the python3XY.dll liblldb needs (Windows)
    gdb_path: str = ""
    # PHP / Node.js (services/dap/web.py); "" = php / node on PATH
    php_path: str = ""
    node_path: str = ""


def settings_from(get: Callable[[str, Any], Any]) -> DebugSettings:
    """Read ``debug.*`` with ``get(key, default)`` (e.g. ``Settings.get``); values of the
    wrong type (or negative numbers) are logged and replaced by the default."""
    defaults = DebugSettings()
    values: dict[str, Any] = {}
    for f in fields(DebugSettings):
        default = getattr(defaults, f.name)
        v = get(f"debug.{f.name}", default)
        if isinstance(default, bool):
            ok = isinstance(v, bool)
        elif isinstance(default, str):
            ok = isinstance(v, str)
        elif isinstance(default, float):
            ok = isinstance(v, int | float) and not isinstance(v, bool) and v > 0
            v = float(v) if ok else v
        else:
            ok = isinstance(v, int) and not isinstance(v, bool) and v >= 0
        if not ok:
            log.warning("debug.%s: invalid value %r, using %r", f.name, v, default)
            v = default
        values[f.name] = v
    return DebugSettings(**values)
