"""The macOS build: ``packaging/bundle_manifest.py`` (nothing changes in the bundle after
signing) and the order of the steps in ``packaging/build_macos.sh`` (the final signature
comes after every run from the bundle; the dmg is checked mounted read-only)."""

from __future__ import annotations

import importlib.util
import os
import re
import sys
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "packaging" / "build_macos.sh"


@pytest.fixture(scope="module")
def bm() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "u3k_bundle_manifest", ROOT / "packaging" / "bundle_manifest.py"
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _bundle(tmp_path: Path) -> Path:
    app = tmp_path / "Untitled 3000.app"
    (app / "Contents" / "MacOS").mkdir(parents=True)
    (app / "Contents" / "MacOS" / "untitled3000").write_bytes(b"\xcf\xfa\xed\xfe binary")
    lib = app / "Contents" / "Resources" / "tools" / "python" / "lib" / "python3.12"
    lib.mkdir(parents=True)
    (lib / "os.py").write_text("import abc\n", encoding="utf-8")
    (app / "Contents" / "Info.plist").write_text("<plist/>\n", encoding="utf-8")
    return app


def test_unchanged_bundle_matches(bm: ModuleType, tmp_path: Path) -> None:
    app = _bundle(tmp_path)
    out = tmp_path / "m.json"
    assert bm.main(["write", str(app), str(out)]) == 0
    assert bm.main(["compare", str(app), str(out)]) == 0
    manifest, _ = bm.scan(app)
    assert manifest["Contents/Info.plist"]["type"] == "file"
    assert manifest["Contents/MacOS"] == {"type": "dir"}
    assert "Contents/Resources/tools/python/lib/python3.12/os.py" in manifest


def test_every_kind_of_change_is_reported(
    bm: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    app = _bundle(tmp_path)
    out = tmp_path / "m.json"
    bm.write(app, out)
    lib = app / "Contents" / "Resources" / "tools" / "python" / "lib" / "python3.12"
    (lib / "__pycache__").mkdir()
    (lib / "__pycache__" / "os.cpython-312.pyc").write_bytes(b"pyc")
    (app / "Contents" / "Info.plist").write_text("<plist>changed</plist>\n", encoding="utf-8")
    (app / "Contents" / "MacOS" / "untitled3000").unlink()
    capsys.readouterr()
    assert bm.main(["compare", str(app), str(out)]) == 1
    text = capsys.readouterr().out
    pyc = "Contents/Resources/tools/python/lib/python3.12/__pycache__/os.cpython-312.pyc"
    assert f"added: {pyc}" in text
    assert "removed: Contents/MacOS/untitled3000" in text
    assert "changed: Contents/Info.plist" in text
    assert "2 added, 1 removed, 1 changed" in text


def test_remove_added_cleans_up_what_the_runs_wrote(
    bm: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    app = _bundle(tmp_path)
    out = tmp_path / "m.json"
    bm.write(app, out)
    cache = app / "Contents" / "Resources" / "tools" / "node" / ".cache" / "deep"
    cache.mkdir(parents=True)
    (cache / "x.bin").write_bytes(b"x")
    (cache.parent / "y.bin").write_bytes(b"y")
    assert bm.main(["compare", str(app), str(out), "--remove-added"]) == 0
    text = capsys.readouterr().out
    assert "warning: removed, written into the bundle by a run: Contents/Resources/tools" in text
    assert not (app / "Contents" / "Resources" / "tools" / "node").exists()
    assert bm.main(["compare", str(app), str(out)]) == 0
    # a changed file of the build is never "cleaned up": it still fails
    (app / "Contents" / "Info.plist").write_text("x", encoding="utf-8")
    assert bm.main(["compare", str(app), str(out), "--remove-added"]) == 1


@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")
def test_symlinks_are_recorded_not_followed(bm: ModuleType, tmp_path: Path) -> None:
    app = _bundle(tmp_path)
    (app / "Contents" / "Frameworks").symlink_to("MacOS")
    manifest, _ = bm.scan(app)
    assert manifest["Contents/Frameworks"] == {"type": "link", "target": "MacOS"}
    assert "Contents/Frameworks/untitled3000" not in manifest


def test_names_are_nfc_normalised(bm: ModuleType, tmp_path: Path) -> None:
    app = _bundle(tmp_path)
    (app / "Contents" / "Resources" / "café.txt").write_text("x", encoding="utf-8")
    manifest, _ = bm.scan(app)
    assert "Contents/Resources/café.txt" in manifest  # as an HFS+ image lists it too


def test_missing_bundle_is_an_error(bm: ModuleType, tmp_path: Path) -> None:
    assert bm.main(["compare", str(tmp_path / "nope.app"), str(tmp_path / "m.json")]) == 1


# -- build_macos.sh -------------------------------------------------------------------------------
LINES = SCRIPT.read_text(encoding="utf-8").splitlines()
#: a line that starts a program from inside the bundle (the app, or the tools' checks)
RUNS = r'"\$APP/Contents/MacOS/untitled3000" --|bundle_tools\.py "\$TOOLS" --check-only'


def _lines(pattern: str) -> list[int]:
    rx = re.compile(pattern)
    return [
        i for i, line in enumerate(LINES) if rx.search(line) and not line.lstrip().startswith("#")
    ]


def test_the_final_signature_comes_after_every_run_from_the_bundle() -> None:
    sign_calls = _lines(r"^sign_app --timestamp")
    assert len(sign_calls) == 2, "one signature for the runs, the final one after them"
    runs = _lines(RUNS)
    assert len(runs) == 4  # --check-only, --bench-startup, --self-test twice
    assert sign_calls[0] < min(runs) and max(runs) < sign_calls[1]
    (unchanged,) = _lines(r"bundle_manifest\.py compare \"\$APP\"")
    assert max(runs) < unchanged < sign_calls[1]
    (signed_manifest,) = _lines(r"bundle_manifest\.py write \"\$APP\" \"\$MANIFEST_SIGNED\"")
    (dmg_copy,) = _lines(r"^ditto \"\$APP\"")
    assert sign_calls[1] < signed_manifest < dmg_copy


def test_every_run_from_the_bundle_writes_no_bytecode() -> None:
    script = SCRIPT.read_text(encoding="utf-8")
    assert "PYTHONDONTWRITEBYTECODE=1" in script and "PYTHONPYCACHEPREFIX=" in script
    runs = _lines(RUNS + r'|bundle_tools\.py "\$TOOLS"')
    assert len(runs) == 5  # the tools' assembly too
    for i in runs:  # `env "${NOWRITE[@]}" …` on the line or the one it continues
        assert 'env "${NOWRITE[@]}"' in LINES[i - 1] + LINES[i], LINES[i]


def test_the_dmg_is_checked_mounted_read_only() -> None:
    script = SCRIPT.read_text(encoding="utf-8")
    assert "hdiutil attach -nobrowse -readonly" in script
    assert 'codesign --verify --deep --strict --verbose=2 "$DMG_APP"' in script
    assert 'bundle_manifest.py compare "$DMG_APP" "$MANIFEST_SIGNED"' in script
    # ad-hoc: Gatekeeper's verdict is information only (it rejects an ad-hoc signature)
    info = [
        ln for ln in script.splitlines() if ln.lstrip().startswith("spctl ") and "|| true" in ln
    ]
    assert len(info) == 1 and "--type execute" in info[0]


# -- Developer ID signature and notarisation ---------------------------------------------------
TEXT = SCRIPT.read_text(encoding="utf-8")


def _function(name: str) -> str:
    start = TEXT.index(f"\n{name}() {{\n")
    return TEXT[start : TEXT.index("\n}\n", start)]


def test_the_identity_signature_has_hardened_runtime_timestamp_and_no_deep() -> None:
    body = _function("sign_app_identity")
    signs = [ln for ln in body.splitlines() if "codesign" in ln and "--sign" in ln]
    assert len(signs) == 2  # nested bundles, the app (each Mach-O file: below)
    for ln in signs:
        assert "--options runtime" in ln and '"$stamp"' in ln, ln
        assert "--deep" not in ln, ln
    assert 'args=(--force --sign "$SIGN_ID" --options runtime "$stamp")' in body
    assert 'codesign "${args[@]}" "$f"' in body
    assert '--entitlements "$ENT_DIR/entitlements.plist" "$APP"' in body
    # the signature for the runs has no secure timestamp (speed), the final one has
    assert "sign_app --timestamp=none" in TEXT and "sign_app --timestamp\n" in TEXT
    # --deep signs only on the ad-hoc path; everything else with it is a verification
    for ln in LINES:
        if "--deep" in ln and "codesign" in ln and "--sign" in ln:
            assert "--sign -" in ln, ln
    assert "sign_app_adhoc" in _function("sign_app")
    assert "--deep" not in _function("sign_app_identity").replace("--verify --deep", "")


def test_the_identity_build_notarises_staples_and_requires_spctl() -> None:
    assert 'codesign --force --sign "$SIGN_ID" --timestamp "$DMG"' in TEXT
    assert '"${NOTARY[@]}" submit "$DMG"' in TEXT and "--wait" in TEXT and "--timeout" in TEXT
    assert '"${NOTARY[@]}" log "$NOTARY_ID"' in TEXT  # on a verdict other than Accepted
    assert '!= "Accepted"' in TEXT
    assert 'stapler staple "$DMG"' in TEXT and 'stapler validate "$DMG"' in TEXT
    app = 'spctl --assess --type execute -vv "$DMG_APP" || die'
    dmg = "spctl --assess --type open --context context:primary-signature -vv"
    assert app in TEXT and dmg in TEXT
    assert TEXT.index("stapler validate") < TEXT.index("hdiutil attach -nobrowse")
    assert TEXT.index("hdiutil attach -nobrowse") < TEXT.index(dmg)
    for var in ("U3K_NOTARY_KEY", "U3K_NOTARY_KEY_ID", "U3K_NOTARY_ISSUER"):
        assert f"${{{var}:-}}" in TEXT  # checked before the long build starts
    assert TEXT.index("U3K_NOTARY_ISSUER:-") < TEXT.index('step "uv sync"')


def test_the_entitlements_files_hold_only_the_chosen_keys() -> None:
    import plistlib

    prefix = "com.apple.security.cs."
    chosen = {
        "entitlements.plist": {"allow-unsigned-executable-memory"},
        "entitlements-python.plist": {
            "allow-unsigned-executable-memory",
            "disable-library-validation",
        },
        "entitlements-node.plist": {"allow-jit", "allow-unsigned-executable-memory"},
    }
    folder = ROOT / "packaging" / "macos"
    assert {p.name for p in folder.glob("*.plist")} == set(chosen)
    for name, keys in chosen.items():
        data = plistlib.loads((folder / name).read_bytes())
        assert data == {prefix + k: True for k in keys}, name
    # every file the script names exists, each executable gets its own
    for name in re.findall(r'"\$ENT_DIR/([\w.-]+)"', TEXT):
        assert name in chosen, name
    ent = _function("entitlements_for")
    assert "Contents/MacOS/untitled3000" in ent and "$TOOLS/node/node" in ent
    assert "$TOOLS/python/bin/python3" in ent


def test_the_script_parses_with_bash() -> None:
    import shutil
    import subprocess

    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("no bash")
    done = subprocess.run([bash, "-n", str(SCRIPT)], capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
