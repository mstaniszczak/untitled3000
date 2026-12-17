#!/usr/bin/env bash
# The GUI tests on Linux and macOS, one process per test file.
#
# A native crash (SIGSEGV) kills the whole pytest process and with it the report of every
# test after it; one process per file keeps a crash to its file, and the summary names it
# with the exit code (139 = SIGSEGV). Exit code 5 (no GUI test in the file) is not a failure.
#
# Linux: each file under its own dbus session and Xvfb. macOS (the tag / by-hand job): the
# runner's own display, same per-file runs (a crash in one process lost the rest there too).
set -u
run_file() {
    if command -v xvfb-run > /dev/null; then
        dbus-run-session -- xvfb-run -a -s "-screen 0 1920x1080x24" uv run pytest -m gui "$1"
    else
        uv run pytest -m gui "$1"
    fi
}
failed=()
# the folders inside tests/ui too (tests/ui/diffview)
for f in $(find tests/ui -name 'test_*.py' | sort); do
    echo "::group::$f"
    run_file "$f"
    rc=$?
    echo "::endgroup::"
    if [ "$rc" -ne 0 ] && [ "$rc" -ne 5 ]; then
        failed+=("$f (exit $rc)")
        echo "::error file=$f::GUI tests failed (exit $rc)"
    fi
done
if [ "${#failed[@]}" -gt 0 ]; then
    printf 'Failed GUI test files:\n'
    printf '  %s\n' "${failed[@]}"
    exit 1
fi
echo "All GUI test files passed."
