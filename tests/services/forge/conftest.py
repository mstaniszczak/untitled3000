"""Fixtures for the forge tests: fake gh / glab, temporary git repositories, isolation."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from forge_helpers import Scenario, isolated_git_env, make_scenario, run
from tests.fake_forge import FakeForgeCli

from untitled3000.services.forge import ForgeRepo, ForgeService


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers",
        "forge_integration: read-only tests against the real gh CLI (deselect with -m)",
    )


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("U3K_HOME", str(tmp_path / "u3k-home"))


@pytest.fixture(scope="session", autouse=True)
def _git_isolation(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    with pytest.MonkeyPatch.context() as mp:
        for k, v in isolated_git_env(tmp_path_factory.mktemp("gitcfg")).items():
            mp.setenv(k, v)
        for k in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GH_REPO", "GH_HOST"):
            mp.delenv(k, raising=False)
        yield


@pytest.fixture
def gh_fake(tmp_path: Path) -> FakeForgeCli:
    return FakeForgeCli(tmp_path / "fake-gh", "gh").login("github.com", "alice")


@pytest.fixture
def gl_fake(tmp_path: Path) -> FakeForgeCli:
    return FakeForgeCli(tmp_path / "fake-glab", "glab").login("gitlab.com", "alice")


@pytest.fixture
def service(gh_fake: FakeForgeCli, gl_fake: FakeForgeCli) -> ForgeService:
    return ForgeService(gh_argv=gh_fake.argv, glab_argv=gl_fake.argv)


@pytest.fixture
def gh_scenario(tmp_path: Path) -> Scenario:
    return make_scenario(tmp_path / "work", "https://github.com/acme/widgets.git")


@pytest.fixture
def gl_scenario(tmp_path: Path) -> Scenario:
    return make_scenario(tmp_path / "work", "git@gitlab.com:acme/tools/widgets.git")


@pytest.fixture
def gh_repo(service: ForgeService, gh_scenario: Scenario) -> ForgeRepo:
    return run(service.open(gh_scenario.git))


@pytest.fixture
def gl_repo(service: ForgeService, gl_scenario: Scenario) -> ForgeRepo:
    return run(service.open(gl_scenario.git))
