from __future__ import annotations

import glob
import os
import shutil
from collections.abc import Iterator

import pytest

from tests import _memory_guard

#: Fixtures that open wx windows (``tests/ui/conftest.py``); a test using one of them — or a
#: fixture that depends on one — is a ``gui`` test (``item.fixturenames`` is the closure).
GUI_FIXTURES = frozenset({"wx_app", "u3k"})

#: before any test can allocate: a runaway test fails with MemoryError instead of
#: exhausting the machine's memory (tests/_memory_guard.py)
_MEMORY_CAP = _memory_guard.install()


def pytest_report_header() -> str | None:
    return _MEMORY_CAP


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers",
        "gui: opens wx windows (set automatically for tests using the wx_app / u3k fixtures); "
        'deselected by default (addopts -m "not gui"): run them with -m gui, '
        'everything with -m "gui or not gui"',
    )
    config.addinivalue_line(
        "markers",
        "gui_focus: a gui test that needs real window activation / keyboard focus: its "
        "windows are shown normally (they may take the focus), not quietly "
        "(U3K_TEST_QUIET_WINDOWS, tests/ui/conftest.py); gui_focus(platforms=(...)) limits "
        "that to the named sys.platform values",
    )
    config.addinivalue_line(
        "markers",
        "wsl_integration: runs programs inside a running WSL distribution "
        "(skipped without one; deselect with -m 'not wsl_integration')",
    )
    config.addinivalue_line(
        "markers",
        "wsl_e2e: the agent changes review end to end against a temp project inside a WSL "
        "distribution (opt-in: set U3K_TEST_WSL_DISTRO=<distro>; the project lives under the "
        "distribution's /tmp/u3k-e2e-<random> and is removed afterwards)",
    )
    config.addinivalue_line(
        "markers",
        "docker_integration: talks to a real Docker engine (opt-in: set U3K_TEST_DOCKER=1); "
        "tests that build or start something use only a temp copy of "
        "tests/fixtures/docker_sample under a unique compose project name and remove it "
        "afterwards (down --rmi local -v) — nothing else is touched",
    )


@pytest.hookimpl(tryfirst=True)  # before pytest's own -m deselection sees the items
def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Mark every test that opens wx windows ``gui`` (``uv run pytest`` leaves them out)."""
    for item in items:
        uses_wx = not GUI_FIXTURES.isdisjoint(getattr(item, "fixturenames", ()))
        if uses_wx or item.get_closest_marker("gui_focus") is not None:
            item.add_marker(pytest.mark.gui)


_FORGE_TOKENS = (
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "GH_ENTERPRISE_TOKEN",
    "GITHUB_ENTERPRISE_TOKEN",
    "GITLAB_TOKEN",
    "GLAB_TOKEN",
    "OAUTH_TOKEN",
)


@pytest.fixture(autouse=True)
def _no_real_forge_login(
    request: pytest.FixtureRequest,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Never the developer's GitHub / GitLab login in tests: a real gh / glab reached by
    mistake finds an empty config directory and no token (the fakes ignore all of this).
    Only the opt-in ``forge_integration`` tests (U3K_TEST_REAL_FORGE=1) keep the login."""
    if request.node.get_closest_marker("forge_integration") is not None:
        return
    home = tmp_path_factory.mktemp("forge-cli-home")
    monkeypatch.setenv("GH_CONFIG_DIR", str(home / "gh"))
    monkeypatch.setenv("GLAB_CONFIG_DIR", str(home / "glab"))
    for name in _FORGE_TOKENS:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def _no_plugin_machine_keys() -> Iterator[None]:
    """The registry of plugins' machine settings is process-wide: each test starts and ends
    with none (core.settings_scope.set_plugin_machine_keys)."""
    from untitled3000.core import settings_scope

    for name in settings_scope.plugin_machine_keys():
        settings_scope.set_plugin_machine_keys(name, ())
    yield
    for name in settings_scope.plugin_machine_keys():
        settings_scope.set_plugin_machine_keys(name, ())


@pytest.fixture(autouse=True)
def _plugin_api_deprecations_default(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The sink for retired Plugin API names is process-wide (a plugin host installs one):
    each test starts and ends with the default sink, nothing seen, ``warn`` mode."""
    from untitled3000.api import _deprecation

    monkeypatch.delenv(_deprecation.ENV_VAR, raising=False)
    _deprecation.set_sink(None)
    yield
    _deprecation.set_sink(None)


def find_rg() -> str | None:
    """ripgrep for tests: ``U3K_TEST_RG`` → PATH → a winget install (not always on PATH)."""
    env = os.environ.get("U3K_TEST_RG")
    if env:
        return env if os.path.isfile(env) else None
    found = shutil.which("rg")
    if found:
        return found
    local = os.environ.get("LOCALAPPDATA")
    if local:
        pattern = os.path.join(
            local, "Microsoft", "WinGet", "Packages", "BurntSushi.ripgrep.MSVC_*", "*", "rg.exe"
        )
        hits = sorted(glob.glob(pattern))
        if hits:
            return hits[-1]
    return None


@pytest.fixture(scope="session")
def rg_exe() -> str:
    rg = find_rg()
    if rg is None:
        pytest.skip("ripgrep (rg) not found")
    return rg
