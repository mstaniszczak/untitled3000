"""tools/homebrew_cask.py: the Homebrew cask the release workflow writes into the tap."""

from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[1]
SHA = "ab" * 32


@pytest.fixture(scope="module")
def hc() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "homebrew_cask", ROOT / "tools" / "homebrew_cask.py"
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_render_fills_version_and_checksum(hc: ModuleType) -> None:
    text = hc.render("0.11.1", SHA)
    assert 'version "0.11.1"' in text and f'sha256 "{SHA}"' in text
    assert "@VERSION@" not in text and "@SHA256@" not in text
    assert text.endswith("end\n") and "\r" not in text


def test_the_cask_matches_the_package(hc: ModuleType) -> None:
    text = hc.render("1.2.3", SHA)
    spec = (ROOT / "packaging" / "untitled3000.spec").read_text(encoding="utf-8")
    app = re.search(r'^APP_NAME = "([^"]+)"', spec, re.MULTILINE)
    bundle = re.search(r'^BUNDLE_ID = "([^"]+)"', spec, re.MULTILINE)
    assert app and bundle
    assert f'app "{app.group(1)}.app"' in text
    assert bundle.group(1) in text  # the zap paths name the bundle id
    # the asset name of the release workflow's macOS build
    assert "untitled3000-#{version}-macos-arm64.dmg" in text
    assert "untitled3000-${{ needs.check.outputs.version }}-macos-arm64.dmg" in (
        ROOT / ".github" / "workflows" / "release.yml"
    ).read_text(encoding="utf-8")
    assert "depends_on arch: :arm64" in text
    # no minimum version: 11.0 is below what Homebrew itself runs on (redundant, and the
    # `">= :big_sur"` form is not documented)
    assert "depends_on :macos\n" in text and "big_sur" not in text
    assert "strategy :github_latest" in text


def test_zap_lists_only_folders_the_app_uses(hc: ModuleType) -> None:
    from untitled3000.core import paths

    text = hc.render("1.2.3", SHA)
    for folder in ("Application Support", "Caches", "Logs"):
        assert f"~/Library/{folder}/{paths.APP_NAME}" in text


@pytest.mark.parametrize(
    "version",
    [
        "",
        "0.11",
        "v0.11.1",
        "0.11.1.dev0",
        "0.12.0-rc1",
        "1.0.0+b1",
        "01.2.3",
        "1.2.3\n",
        "\u0661.\u0662.\u0663",
    ],
)
def test_a_version_that_is_not_a_release_is_refused(hc: ModuleType, version: str) -> None:
    with pytest.raises(ValueError, match=r"X\.Y\.Z"):
        hc.render(version, SHA)


@pytest.mark.parametrize(
    "sha", ["", "ab" * 31, "ab" * 33, "AB" * 32, "zz" * 32, SHA + "\n", "\u0661" * 64]
)
def test_a_checksum_that_is_not_64_hex_is_refused(hc: ModuleType, sha: str) -> None:
    with pytest.raises(ValueError, match="sha256"):
        hc.render("0.11.1", sha)


def test_cli_writes_the_file_with_lf(hc: ModuleType, tmp_path: Path) -> None:
    out = tmp_path / "Casks" / "untitled3000.rb"
    assert (
        hc.main(["render", "--version", "0.11.1", "--sha256", SHA.upper(), "--output", str(out)])
        == 0
    )
    assert out.read_bytes() == hc.render("0.11.1", SHA).encode("utf-8")


def test_cli_refuses_bad_input(
    hc: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "x.rb"
    assert (
        hc.main(["render", "--version", "0.12.0-rc1", "--sha256", SHA, "--output", str(out)]) == 1
    )
    assert not out.exists()
    assert "X.Y.Z" in capsys.readouterr().err
