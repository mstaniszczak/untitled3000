#!/usr/bin/env bash
# Build Untitled 3000 for macOS: "Untitled 3000.app" in a .dmg (ad-hoc code signature, or a
# Developer ID signature + notarisation with U3K_SIGN_IDENTITY).
#
#   bash packaging/build_macos.sh 2>&1 | tee build/macos-build.log
#
# Run on the Mac itself or on the release workflow's macos-latest runner
# (.github/workflows/release.yml); Apple silicon first, an Intel Mac produces an x86_64
# build. The whole procedure, prerequisites and what to send back when it fails:
# docs/dev/packaging.md, section "macOS".
#
# Steps: checks -> uv sync (wxPython has macOS arm64 wheels on PyPI) -> PyInstaller (.app with
# Info.plist, icon, bundle id) -> bundled tools (ruff, basedpyright + Node.js, standalone
# Python, ripgrep, uv: packaging/bundle_tools.py) into Contents/Resources/tools -> ad-hoc code
# signature of every Mach-O file in them, then of the app (so that they can run) -> each
# tool runs -> --self-test of the built app (once more with PATH=/usr/bin:/bin: the language
# servers must be the bundled ones); no run writes into the bundle -> the bundle checked
# against a manifest taken before the runs -> the FINAL signature (tools, then the app),
# verified: the last change to the bundle -> hdiutil .dmg (the app + an Applications link)
# -> the dmg mounted read-only: signature of the app inside verified, its files compared
# with the manifest of the signed app -> dist/untitled3000-<version>-macos-<arch>.dmg
#
# With a Developer ID identity every Mach-O file is signed one by one (hardened runtime,
# secure timestamp, the entitlements of packaging/macos/), the app last and without --deep;
# the dmg is signed, notarised (notarytool), stapled, and spctl must accept the app and the dmg.
#
# Environment:
#   U3K_SKIP_SELFTEST=1   do not start the built app
#   U3K_STARTUP_LIMIT_MS  the built app's first idle (--bench-startup) must come within this
#                         (default 4500: three times the 1.5 s budget, a cold CI start)
#   U3K_NO_TOOLS=1        leave the bundled tools out (quick test build)
#   U3K_SIGN_IDENTITY     a "Developer ID Application: ..." identity instead of ad-hoc ("-");
#                         needs the three U3K_NOTARY_* variables (the build stops at once without)
#   U3K_NOTARY_KEY        path of the App Store Connect API key (.p8) for notarytool
#   U3K_NOTARY_KEY_ID     its key id
#   U3K_NOTARY_ISSUER     the issuer id of the team's API keys
#   U3K_NOTARY_TIMEOUT    how long to wait for Apple's verdict (default 30m)
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

step() { printf '\n\033[36m==> %s\033[0m\n' "$*"; }
die() { printf '\033[31merror: %s\033[0m\n' "$*" >&2; exit 1; }

step "Checks"
[ "$(uname -s)" = Darwin ] || die "run this on macOS"
ARCH="$(uname -m)"  # arm64 or x86_64
case "$ARCH" in arm64 | x86_64) ;; *) die "unsupported architecture $ARCH" ;; esac
if [ "$ARCH" = x86_64 ] && [ "$(sysctl -n sysctl.proc_translated 2>/dev/null || echo 0)" = 1 ]; then
    die "this shell runs under Rosetta: open a native (arm64) terminal"
fi
sw_vers
xcode-select -p >/dev/null 2>&1 || die "Xcode Command Line Tools missing: run  xcode-select --install"
export PATH="$PATH:$HOME/.local/bin:$HOME/.cargo/bin"  # uv's installer puts it there
command -v uv >/dev/null || die "uv not found: curl -LsSf https://astral.sh/uv/install.sh | sh"
command -v hdiutil >/dev/null || die "hdiutil not found"
echo "arch $ARCH, uv $(uv --version)"
SIGN_ID="${U3K_SIGN_IDENTITY:--}"
REAL_SIGN=0
if [ "$SIGN_ID" != "-" ]; then
    # Fail before the long build, not after it: everything the signature and Apple need.
    REAL_SIGN=1
    case "$SIGN_ID" in "Developer ID Application: "*) ;; *) die "U3K_SIGN_IDENTITY is not a \"Developer ID Application: ...\" identity" ;; esac
    security find-identity -v -p codesigning | grep -qF "\"$SIGN_ID\"" \
        || die "the identity \"$SIGN_ID\" is not in the keychain search list"
    [ -n "${U3K_NOTARY_KEY:-}" ] && [ -f "$U3K_NOTARY_KEY" ] \
        || die "signing needs notarisation: U3K_NOTARY_KEY must name the API key (.p8) file"
    [ -n "${U3K_NOTARY_KEY_ID:-}" ] || die "signing needs notarisation: U3K_NOTARY_KEY_ID is not set"
    [ -n "${U3K_NOTARY_ISSUER:-}" ] || die "signing needs notarisation: U3K_NOTARY_ISSUER is not set"
    xcrun notarytool --version >/dev/null 2>&1 || die "xcrun notarytool not found (Xcode 13 or newer)"
    xcrun --find stapler >/dev/null 2>&1 || die "xcrun stapler not found"
    echo "signing identity: $SIGN_ID (hardened runtime, timestamp, notarisation)"
fi

step "uv sync"
uv sync --locked  # the editor's Python: .python-version
PY="$ROOT/.venv/bin/python"
"$PY" -c "import platform, wx, wx.stc, wx.html2; print('wxPython', wx.version(), platform.machine())"

VERSION="$("$PY" packaging/versions.py semver)"
echo "version $VERSION"

BUILD="$ROOT/build/macos"
APP="$BUILD/dist/Untitled 3000.app"

# Everything after the first signature runs programs from inside the bundle. A signature
# seals every file of the .app: one written later (a __pycache__ of the bundled Python's
# stdlib or pip, a Node / ruff cache) breaks the seal, and Gatekeeper then calls the
# downloaded app "damaged". So Python never writes bytecode, Node and ruff keep their caches
# in a temporary folder, and the final signature is made after the last run anyway.
RUNTMP="$(mktemp -d "${TMPDIR:-/tmp}/u3k-build.XXXXXX")"
NOWRITE=(
    PYTHONDONTWRITEBYTECODE=1
    PYTHONPYCACHEPREFIX="$RUNTMP/pycache"
    NODE_DISABLE_COMPILE_CACHE=1
    NODE_COMPILE_CACHE="$RUNTMP/node-compile-cache"
    RUFF_CACHE_DIR="$RUNTMP/ruff-cache"
)
MACHO_LIST="$BUILD/macho-files"  # the bundled tools' Mach-O files, NUL-separated
MANIFEST_RUNS="$BUILD/manifest-before-runs.json"
MANIFEST_SIGNED="$BUILD/manifest-signed.json"
MNT=""  # the dmg's mount point while it is attached

cleanup() {
    if [ -n "$MNT" ]; then
        hdiutil detach "$MNT" -quiet || hdiutil detach "$MNT" -force -quiet || true
        rmdir "$MNT" 2>/dev/null || true
        MNT=""
    fi
    rm -rf "$RUNTMP"
}
trap cleanup EXIT

step "PyInstaller"
rm -rf "$BUILD"
"$PY" -m PyInstaller --noconfirm --clean --log-level WARN \
    --distpath "$BUILD/dist" --workpath "$BUILD/work" packaging/untitled3000.spec
[ -x "$APP/Contents/MacOS/untitled3000" ] || die "PyInstaller did not produce $APP"
/usr/libexec/PlistBuddy -c "Print :CFBundleIdentifier" -c "Print :CFBundleShortVersionString" \
    "$APP/Contents/Info.plist"

TOOLS="$APP/Contents/Resources/tools"
if [ "${U3K_NO_TOOLS:-}" != 1 ]; then
    step "Bundled tools (ruff, basedpyright, Node.js, Python, ripgrep, uv)"
    BEFORE="$(du -sm "$APP" | cut -f1)"
    # Contents/Resources: _MEIPASS is Contents/Frameworks, core.bundled looks next to it
    env "${NOWRITE[@]}" "$PY" packaging/bundle_tools.py "$TOOLS" \
        --cache "$ROOT/build/tools-cache" --no-check
    echo "app ${BEFORE} MB -> $(du -sm "$APP" | cut -f1) MB with the tools"
fi

ENT_DIR="$ROOT/packaging/macos"

# The entitlements file of a Mach-O executable of the bundle (none for the rest: dylibs,
# extension modules, ruff / rg / uv). Why each one is there: the comments in the files and
# docs/dev/packaging.md, "Code signing (macOS)".
entitlements_for() {
    case "$1" in
        "$APP/Contents/MacOS/untitled3000") echo "$ENT_DIR/entitlements.plist" ;;
        "$TOOLS/node/node") echo "$ENT_DIR/entitlements-node.plist" ;;
        "$TOOLS/python/bin/python3"*) echo "$ENT_DIR/entitlements-python.plist" ;;
    esac
}

# A Developer ID signature, inside out: every Mach-O file of the app (PyInstaller's
# Frameworks, the bundled tools) one by one, then nested bundles (a .framework, deepest
# first), the app last. Hardened runtime always; $1 = the timestamp option: the signature
# for the runs from the bundle uses --timestamp=none (hundreds of calls to Apple's timestamp
# server twice would only slow the build down), the final one a secure --timestamp. No
# --deep: Apple advises against it for the signature that is shipped.
sign_app_identity() {
    local stamp="$1" signed=0 f ent d
    local -a args
    while IFS= read -r -d '' f; do
        case "$(file -b "$f")" in *Mach-O*) ;; *) continue ;; esac
        args=(--force --sign "$SIGN_ID" --options runtime "$stamp")
        ent="$(entitlements_for "$f")"
        [ -z "$ent" ] || args+=(--entitlements "$ent")
        codesign "${args[@]}" "$f"
        signed=$((signed + 1))
    done < <(find "$APP" -type f -print0)
    echo "signed $signed Mach-O files in $APP"
    [ "$signed" -gt 0 ] || die "no Mach-O files found in the app"
    while IFS= read -r -d '' d; do
        codesign --force --sign "$SIGN_ID" --options runtime "$stamp" "$d"
    done < <(find "$APP/Contents" -type d \( -name '*.framework' -o -name '*.bundle' -o -name '*.app' \) -print0 \
        | sort -z -r)
    codesign --force --sign "$SIGN_ID" --options runtime "$stamp" \
        --entitlements "$ENT_DIR/entitlements.plist" "$APP"
    codesign --verify --deep --strict --verbose=2 "$APP" || die "invalid signature: $APP"
    codesign --verify --strict --verbose=1 "$APP/Contents/MacOS/untitled3000" \
        || die "bad signature: the main executable"
    if [ -d "$TOOLS" ]; then
        local exe
        for exe in node/node ruff/ruff rg/rg uv/uv python/bin/python3; do
            codesign --verify --strict --verbose=1 "$TOOLS/$exe" || die "bad signature: $exe"
        done
    fi
}

# The signature (ad-hoc, or U3K_SIGN_IDENTITY) of the bundled tools' Mach-O files one by
# one, then of the whole app; verified: the build stops on an invalid signature.
sign_app() {
    if [ "$REAL_SIGN" = 1 ]; then
        sign_app_identity "$1"
        return
    fi
    sign_app_adhoc
}

sign_app_adhoc() {
    if [ -d "$TOOLS" ]; then
        # The bundled programs (node, ruff, rg, uv, the Python interpreter and every .so / .dylib
        # of it) are loose Mach-O files in Contents/Resources: `codesign --deep` does not look
        # there, so each one is signed by itself first (the app's seal then covers them).
        local signed=0 f
        while IFS= read -r -d '' f; do
            codesign --force --sign - "$f"
            signed=$((signed + 1))
        done < "$MACHO_LIST"
        echo "signed $signed Mach-O files in $TOOLS"
        [ "$signed" -gt 0 ] || die "no Mach-O files found in the bundled tools"
    fi
    codesign --force --deep --sign - "$APP"
    codesign --verify --deep --strict --verbose=2 "$APP" || die "invalid signature: $APP"
    if [ -d "$TOOLS" ]; then
        local exe
        for exe in node/node ruff/ruff rg/rg uv/uv python/bin/python3; do
            codesign --verify --strict --verbose=1 "$TOOLS/$exe" || die "bad signature: $exe"
        done
    fi
}

step "Code signature (${U3K_SIGN_IDENTITY:-ad-hoc}) for the runs from the bundle"
# Apple silicon refuses to run unsigned code: this signature lets the tools and the app run
# below. It is not the one shipped: see "Final code signature".
if [ -d "$TOOLS" ]; then
    xattr -cr "$TOOLS"  # no quarantine / Finder attributes from the downloads
    : > "$MACHO_LIST"
    while IFS= read -r -d '' f; do
        case "$(file -b "$f")" in
            *Mach-O*) printf '%s\0' "$f" >> "$MACHO_LIST" ;;
        esac
    done < <(find "$TOOLS" -type f -print0)
fi
[ "$REAL_SIGN" != 1 ] || xattr -cr "$APP"  # extended attributes make codesign refuse ("detritus")
sign_app --timestamp=none
"$PY" packaging/bundle_manifest.py write "$APP" "$MANIFEST_RUNS"

if [ -d "$TOOLS" ]; then
    step "Bundled tools: run each one (ruff, node, python, rg, uv, LSP handshakes)"
    env "${NOWRITE[@]}" "$PY" packaging/bundle_tools.py "$TOOLS" --check-only
fi

if [ "${U3K_SKIP_SELFTEST:-}" != 1 ]; then
    step "Self-test of the built app (temporary U3K_HOME)"
    HOME3K="$(mktemp -d)"
    START_OUT="$(env "${NOWRITE[@]}" U3K_HOME="$HOME3K" "$APP/Contents/MacOS/untitled3000" --bench-startup)" \
        || die "--bench-startup of the built app failed"
    printf '%s\n' "$START_OUT"
    START_MS="$(printf '%s\n' "$START_OUT" | sed -n 's/^startup_to_idle_ms \([0-9][0-9]*\).*/\1/p' | head -n 1)"
    [ -n "$START_MS" ] || die "--bench-startup printed no startup_to_idle_ms"
    LIMIT_MS="${U3K_STARTUP_LIMIT_MS:-4500}"
    [ "$START_MS" -le "$LIMIT_MS" ] \
        || die "the built app took $START_MS ms to its first idle (limit $LIMIT_MS ms, U3K_STARTUP_LIMIT_MS)"
    echo "started in $START_MS ms (limit $LIMIT_MS ms)"
    env "${NOWRITE[@]}" U3K_HOME="$HOME3K" "$APP/Contents/MacOS/untitled3000" --self-test \
        || die "self-test failed"
    rm -rf "$HOME3K"
    if [ -d "$TOOLS" ]; then
        step "Self-test with PATH=/usr/bin:/bin (as started from Finder)"
        # The app adds Homebrew / ~/.local/bin itself (platform.extend_tool_path): a ruff or
        # basedpyright installed there wins over the bundled one, which is correct.
        HOME3K="$(mktemp -d)"
        LOG="$HOME3K.log"
        env "${NOWRITE[@]}" PATH=/usr/bin:/bin U3K_HOME="$HOME3K" \
            "$APP/Contents/MacOS/untitled3000" --self-test \
            | tee "$LOG" || die "self-test with a minimal PATH failed"
        if grep -qE 'SELFTEST lsp ok .*basedpyright running \(bundled\).*ruff running \(bundled\)' "$LOG"; then
            echo "language servers: the bundled basedpyright + ruff"
        else
            echo "note: the language servers above are not the bundled ones (installed in Homebrew or ~/.local/bin?)"
        fi
        rm -rf "$HOME3K" "$LOG"
    fi
fi

step "Bundle unchanged by the runs"
# Whatever the runs still wrote into the bundle is listed and removed (never part of the
# build); a removed or changed file of the build stops it.
"$PY" packaging/bundle_manifest.py compare "$APP" "$MANIFEST_RUNS" --remove-added \
    || die "the runs changed files of the bundle (see above)"

step "Final code signature (${U3K_SIGN_IDENTITY:-ad-hoc}): the last change to the bundle"
sign_app --timestamp
codesign --display --verbose=2 "$APP" 2>&1
if [ "$REAL_SIGN" = 1 ]; then
    SIGNED_INFO="$(codesign --display --verbose=4 "$APP" 2>&1)"
    grep -Eq 'flags=0x[0-9a-f]+\(.*runtime' <<< "$SIGNED_INFO" || die "the app lacks the hardened runtime flag"
    grep -q '^Timestamp=' <<< "$SIGNED_INFO" || die "the app's signature has no secure timestamp"
    grep -q '^TeamIdentifier=' <<< "$SIGNED_INFO" || die "the app's signature has no team identifier"
    echo "entitlements of the main executable:"
    codesign --display --entitlements - --xml "$APP" 2>&1 || true
fi
"$PY" packaging/bundle_manifest.py write "$APP" "$MANIFEST_SIGNED"

step "DMG"
mkdir -p "$ROOT/dist"
DMG="$ROOT/dist/untitled3000-$VERSION-macos-$ARCH.dmg"
STAGE="$BUILD/dmg"
rm -rf "$STAGE" "$DMG"
mkdir -p "$STAGE"
ditto "$APP" "$STAGE/Untitled 3000.app"
ln -s /Applications "$STAGE/Applications"
# hdiutil now and then fails with "Resource busy" right after the files were written (seen on
# CI runners): try a few times
for attempt in 1 2 3 4 5; do
    if hdiutil create -volname "Untitled 3000" -srcfolder "$STAGE" -ov -format UDZO "$DMG"; then
        break
    fi
    [ "$attempt" -lt 5 ] || die "hdiutil create failed $attempt times"
    echo "hdiutil create failed (attempt $attempt): retrying in 10 s"
    sleep 10
done
hdiutil verify "$DMG"

if [ "$REAL_SIGN" = 1 ]; then
    step "DMG: signature, notarisation, staple"
    codesign --force --sign "$SIGN_ID" --timestamp "$DMG"
    codesign --verify --verbose=2 "$DMG" || die "invalid signature: $DMG"
    NOTARY=(xcrun notarytool)
    NOTARY_AUTH=(--key "$U3K_NOTARY_KEY" --key-id "$U3K_NOTARY_KEY_ID" --issuer "$U3K_NOTARY_ISSUER")
    SUBMIT_JSON="$RUNTMP/notary-submit.json"
    # --wait returns when Apple has a verdict (or the timeout is over); a rejection may or
    # may not set the exit status, so the verdict is read from the JSON, never from `$?`.
    "${NOTARY[@]}" submit "$DMG" "${NOTARY_AUTH[@]}" --wait --timeout "${U3K_NOTARY_TIMEOUT:-30m}" \
        --output-format json > "$SUBMIT_JSON" || echo "notarytool submit exited with status $?"
    cat "$SUBMIT_JSON"
    NOTARY_ID="$("$PY" -c 'import json,sys; print(json.load(open(sys.argv[1])).get("id", ""))' "$SUBMIT_JSON" 2>/dev/null || true)"
    NOTARY_STATUS="$("$PY" -c 'import json,sys; print(json.load(open(sys.argv[1])).get("status", ""))' "$SUBMIT_JSON" 2>/dev/null || true)"
    if [ "$NOTARY_STATUS" != "Accepted" ]; then
        if [ -n "$NOTARY_ID" ]; then
            echo "notarisation log of $NOTARY_ID:"
            "${NOTARY[@]}" log "$NOTARY_ID" "${NOTARY_AUTH[@]}" || true
        fi
        die "notarisation of the dmg failed (status: ${NOTARY_STATUS:-none}; submission ${NOTARY_ID:-unknown}): see the log above"
    fi
    xcrun stapler staple "$DMG" || die "stapler staple failed"
    xcrun stapler validate "$DMG" || die "stapler validate failed"
    hdiutil verify "$DMG"
fi

step "DMG check: the app inside it, mounted read-only"
# What a user gets: a valid signature, and byte for byte the bundle signed above (no file
# added, removed or changed on the way into the image).
MNT="$(mktemp -d "${TMPDIR:-/tmp}/u3k-dmg.XXXXXX")"
for attempt in 1 2 3 4 5; do
    if hdiutil attach -nobrowse -readonly -noautoopen -mountpoint "$MNT" "$DMG"; then
        break
    fi
    [ "$attempt" -lt 5 ] || die "hdiutil attach failed $attempt times"
    echo "hdiutil attach failed (attempt $attempt): retrying in 10 s"
    sleep 10
done
DMG_APP="$MNT/Untitled 3000.app"
[ -d "$DMG_APP" ] || die "no Untitled 3000.app in $DMG"
[ -L "$MNT/Applications" ] || die "no Applications link in $DMG"
codesign --verify --deep --strict --verbose=2 "$DMG_APP" || die "invalid signature inside $DMG"
"$PY" packaging/bundle_manifest.py compare "$DMG_APP" "$MANIFEST_SIGNED" \
    || die "the app inside $DMG differs from the signed one"
if [ "$REAL_SIGN" = 1 ]; then
    # Gatekeeper's own verdict, as on a user's Mac: a Developer ID app inside a notarised dmg
    echo "spctl assessment of the app:"
    spctl --assess --type execute -vv "$DMG_APP" || die "spctl rejects the app inside $DMG"
else
    # Information only: Gatekeeper rejects an ad-hoc signed, not notarised app, which is why
    # users clear the download's quarantine flag (docs/user/install.md, "macOS").
    echo "spctl assessment (information only; an ad-hoc signature is expected to be rejected):"
    spctl --assess --type execute -vv "$DMG_APP" 2>&1 || true
fi
hdiutil detach "$MNT" || hdiutil detach "$MNT" -force
rmdir "$MNT" 2>/dev/null || true
MNT=""

if [ "$REAL_SIGN" = 1 ]; then
    echo "spctl assessment of the dmg:"
    spctl --assess --type open --context context:primary-signature -vv "$DMG" \
        || die "spctl rejects $DMG"
fi

step "Done"
ls -lh "$DMG"
if [ "$REAL_SIGN" = 1 ]; then
    echo "Signed with a Developer ID, notarised and stapled: open the .dmg, drag \"Untitled 3000\" onto Applications."
else
    echo "Install: open the .dmg, drag \"Untitled 3000\" onto Applications (replaces an older copy), then"
    echo "  xattr -dr com.apple.quarantine \"/Applications/Untitled 3000.app\""
fi
