r"""Windows file associations: is this copy registered, open the Default apps page.
Import only on Windows. Read-only: Setup writes the registration; nothing here changes it.

Tests never call this module — they fake the two ``untitled3000.platform`` wrappers.
"""

from __future__ import annotations

import os
import winreg

from untitled3000.core.file_associations import PROG_ID, REGISTERED_NAME


def _read(subkey: str, name: str = "") -> str | None:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey) as key:
            value, _kind = winreg.QueryValueEx(key, name)
    except OSError:
        return None
    return value if isinstance(value, str) else None


def is_registered(exe: str) -> bool:
    """Setup's task registered *this* executable: ``RegisteredApplications`` names us and the
    ProgId opens files with ``exe`` (another installation or a portable copy elsewhere does
    not count)."""
    if _read(r"Software\RegisteredApplications", REGISTERED_NAME) is None:
        return False
    command = _read(rf"Software\Classes\{PROG_ID}\shell\open\command")
    if not command:
        return False
    return command.lower().startswith(f'"{os.path.normpath(exe)}"'.lower())


def open_settings(uri: str) -> None:
    """Open an ``ms-settings:`` page (the Settings app starts; this does not wait)."""
    os.startfile(uri)  # type: ignore[attr-defined]
