"""File associations of the Windows installer and the "Set as Default Editor" command.

The installer (``packaging/windows/untitled3000.iss``, task ``associations``) offers the
editor in Explorer's *Open with* list and in *Settings → Default apps* for the text and code
types below. It never makes the editor the default program of anything: choosing that is the
user's decision (the ``Set as Default Editor`` command opens the Windows page for it).

Pure logic only; the registry and the Settings app are in ``untitled3000.platform``.
"""

from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import quote

from untitled3000.core.syntax import SYNTAXES

#: the ProgId the installer registers (``HKCU\Software\Classes\<ProgId>``)
PROG_ID = "Untitled3000.File"
#: the value in ``HKCU\Software\RegisteredApplications``; Windows' Default apps page finds
#: the app's capabilities by it (and ``registeredAppUser=`` takes it)
REGISTERED_NAME = "Untitled3000"
#: where the ``Capabilities`` key lives (``HKCU``), what ``RegisteredApplications`` points to
CAPABILITIES_KEY = r"Software\Untitled3000\Capabilities"

#: Types of ``core/syntax.py`` that are left out: the scripts of Windows itself (batch files,
#: PowerShell) and ``.pyw`` (a Python program without a console). They are meant to run on a
#: double click; making an editor their default program would break that for every one of
#: them. ``.py`` and ``.js`` stay on purpose: the user may make the editor their default.
#: ``.mts`` is left out for another reason: it is also a camcorder video extension (``.MTS``).
RUN_ON_DOUBLE_CLICK = frozenset({"bat", "cmd", "ps1", "psm1", "psd1", "pyw", "mts"})

#: Types the installer keeps offering although no built-in syntax has them any more: C and
#: C++ moved to the ``cpp`` language pack in 0.10.0 (the installer cannot know which packs
#: will be installed, and dropping them would take the editor out of *Open with* on upgrade).
EXTRA_EXTENSIONS = frozenset({"c", "cc", "cpp", "cxx", "h", "hh", "hpp", "hxx", "ino"})


def associated_extensions() -> tuple[str, ...]:
    """The extensions (no dot, lower case, sorted) the installer registers: every extension
    of ``core.syntax`` except ``RUN_ON_DOUBLE_CLICK``, plus ``EXTRA_EXTENSIONS``.
    ``untitled3000.iss`` carries the same list (``AssocExts``); ``tests/test_packaging.py``
    keeps the two equal."""
    found = {ext.lower() for s in SYNTAXES for ext in s.extensions}
    return tuple(sorted((found | EXTRA_EXTENSIONS) - RUN_ON_DOUBLE_CLICK))


#: ``ms-settings:defaultapps?registeredAppUser=`` appeared with Windows 11 22H2 (build 22621;
#: with the 2023-04 cumulative update): an older Windows shows the general page
APP_PAGE_MIN_BUILD = 22621
_GENERAL_PAGE = "ms-settings:defaultapps"


@dataclass(frozen=True, slots=True)
class DefaultAppsAction:
    """What the command does: open ``uri`` in the Settings app, or show ``message``."""

    uri: str | None = None
    message: str | None = None


def defaults_page_uri(build: int) -> str:
    """The Settings URI for choosing default apps: this app's page where Windows supports it
    (``registeredAppUser`` = our name in ``HKCU\\Software\\RegisteredApplications``), else
    the general Default apps page."""
    if build >= APP_PAGE_MIN_BUILD:
        return f"{_GENERAL_PAGE}?registeredAppUser={quote(REGISTERED_NAME, safe='')}"
    return _GENERAL_PAGE


def default_apps_action(*, windows: bool, registered: bool, build: int) -> DefaultAppsAction:
    """Decide what ``app.set_default_editor`` does. ``registered``: Windows knows this
    installation as an app that can open text files (Setup's task *Offer … in Open with*)."""
    if not windows:
        return DefaultAppsAction(
            message="Choosing the default editor is done in the operating system's own "
            "settings; this command only supports Windows."
        )
    if not registered:
        return DefaultAppsAction(
            message="This copy of Untitled 3000 is not registered with Windows, so it is not "
            "offered as a default app. Install it with the setup program and keep the task "
            "'Offer Untitled 3000 for text and code files' ticked (the portable zip and runs "
            "from source never register)."
        )
    return DefaultAppsAction(uri=defaults_page_uri(build))
