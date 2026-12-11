"""File associations: the extension list, the Settings page URI and what the command does."""

from __future__ import annotations

import pytest

from untitled3000.core import file_associations as fa


def test_extensions_are_syntax_types_without_the_ones_windows_runs() -> None:
    exts = fa.associated_extensions()
    assert exts == tuple(sorted(set(exts)))
    assert all(e == e.lower() and not e.startswith(".") for e in exts)
    for offered in ("py", "pyi", "md", "json", "toml", "txt", "cpp", "html"):
        assert offered in exts, offered
    for never in ("bat", "cmd", "ps1", "psm1", "psd1", "pyw", "js"):
        assert never not in exts, never


def test_app_page_needs_windows_11_22h2() -> None:
    page = fa.defaults_page_uri(fa.APP_PAGE_MIN_BUILD)
    assert page == "ms-settings:defaultapps?registeredAppUser=Untitled3000"
    assert fa.defaults_page_uri(26200) == page
    assert fa.defaults_page_uri(19045) == "ms-settings:defaultapps"  # Windows 10
    assert fa.defaults_page_uri(0) == "ms-settings:defaultapps"


def test_registered_name_is_a_safe_uri_value() -> None:
    assert fa.REGISTERED_NAME.isalnum()  # nothing to escape in the query string


def test_command_opens_the_page_when_registered() -> None:
    action = fa.default_apps_action(windows=True, registered=True, build=26200)
    assert action.uri == "ms-settings:defaultapps?registeredAppUser=Untitled3000"
    assert action.message is None
    older = fa.default_apps_action(windows=True, registered=True, build=19045)
    assert older.uri == "ms-settings:defaultapps"


@pytest.mark.parametrize(
    ("windows", "registered", "word"),
    [(False, False, "only supports Windows"), (True, False, "not registered")],
)
def test_command_says_why_it_cannot(windows: bool, registered: bool, word: str) -> None:
    action = fa.default_apps_action(windows=windows, registered=registered, build=26200)
    assert action.uri is None
    assert action.message is not None and word in action.message


def test_never_registered_off_windows() -> None:
    action = fa.default_apps_action(windows=False, registered=True, build=26200)
    assert action.uri is None  # the registry answer is irrelevant elsewhere
