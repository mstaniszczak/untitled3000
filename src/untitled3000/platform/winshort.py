"""The 8.3 short form of a Windows path (``GetShortPathNameW``), for batch files whose folder
name holds characters ``cmd.exe`` would run (``&``, ``^`` …). Import only on Windows."""

from __future__ import annotations

import ctypes
import sys


def short_path(path: str) -> str | None:
    """The short path of the existing ``path``; ``None`` off Windows, for a path that does not
    exist, or when the volume has no short names (the result would be the long path)."""
    if sys.platform != "win32":
        return None
    fn = ctypes.WinDLL("kernel32", use_last_error=True).GetShortPathNameW  # type: ignore[attr-defined]
    fn.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint32]
    fn.restype = ctypes.c_uint32
    size = 1024
    for _ in range(2):
        buf = ctypes.create_unicode_buffer(size)
        n = fn(path, buf, size)
        if n == 0:
            return None
        if n < size:
            return buf.value
        size = n + 1
    return None
