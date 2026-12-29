# Runs test modules with MicroPython's unittest on the unix port (Untitled 3000:
# "MicroPython: Run Tests"). It is MicroPython code, not CPython: it is copied to the
# cache folder and run as `micropython unix_runner.py [--path <folder>]... <test file>...`.
#
# unittest.main() always exits 0 and prints no stable format, so this script runs the
# TestCase classes itself and prints one machine-readable line per test:
#
#   U3K-RESULT {"id": ..., "file": ..., "outcome": "passed|failed|error|skipped",
#               "message": ..., "traceback": ..., "duration": <seconds>}
#   U3K-SUMMARY {"ran": n, "failed": n, "errors": n, "skipped": n, "files": n}
#
# Exit code: 0 = all passed, 1 = a test failed or errored (or a file could not be loaded).
import io
import sys
import time

try:
    import json
except ImportError:  # a build without json cannot report; say so
    print("U3K-FATAL the json module is missing in this MicroPython build")
    sys.exit(3)

try:
    import unittest
except ImportError as _e:
    print("U3K-FATAL unittest is not available: %s" % (_e,))
    sys.exit(3)


def _ticks():
    try:
        return time.ticks_ms()
    except AttributeError:
        return int(time.time() * 1000)


def _elapsed(start):
    try:
        return time.ticks_diff(_ticks(), start) / 1000
    except AttributeError:
        return (_ticks() - start) / 1000


def emit(rec):
    sys.stdout.write("U3K-RESULT " + json.dumps(rec) + "\n")


def traceback_text(exc):
    buf = io.StringIO()
    sys.print_exception(exc, buf)
    return buf.getvalue()


def describe(exc):
    name = type(exc).__name__
    text = str(exc)
    return "%s: %s" % (name, text) if text else name


class Counts:
    def __init__(self):
        self.ran = 0
        self.failed = 0
        self.errors = 0
        self.skipped = 0
        self.files = 0


def record(counts, test_id, path, outcome, message="", tb="", duration=0.0):
    counts.ran += 1
    if outcome == "failed":
        counts.failed += 1
    elif outcome == "error":
        counts.errors += 1
    elif outcome == "skipped":
        counts.skipped += 1
    emit(
        {
            "id": test_id,
            "file": path,
            "outcome": outcome,
            "message": message,
            "traceback": tb,
            "duration": duration,
        }
    )


def run_test(counts, cls, name, test_id, path):
    start = _ticks()
    inst = cls()
    expect_fail = False
    try:
        method = getattr(inst, name)
        expect_fail = bool(getattr(method, "__unittest_expecting_failure__", False))
        set_up = getattr(inst, "setUp", None)
        if set_up is not None:
            set_up()
        try:
            method()
        finally:
            tear_down = getattr(inst, "tearDown", None)
            if tear_down is not None:
                tear_down()
    except unittest.SkipTest as e:
        reason = e.args[0] if e.args else ""
        record(counts, test_id, path, "skipped", str(reason), "", _elapsed(start))
        return
    except Exception as e:
        if expect_fail:
            record(counts, test_id, path, "skipped", "expected failure", "", _elapsed(start))
            return
        outcome = "failed" if isinstance(e, AssertionError) else "error"
        record(counts, test_id, path, outcome, describe(e), traceback_text(e), _elapsed(start))
        return
    if expect_fail:
        record(counts, test_id, path, "failed", "unexpected success", "", _elapsed(start))
    else:
        record(counts, test_id, path, "passed", "", "", _elapsed(start))


def run_class(counts, cls, modname, path):
    names = sorted(n for n in dir(cls) if n.startswith("test"))
    names = [n for n in names if callable(getattr(cls, n))]
    if not names:
        return
    set_up_class = getattr(cls, "setUpClass", None)
    try:
        if set_up_class is not None:
            set_up_class()
    except unittest.SkipTest as e:
        for n in names:
            test_id = "%s.%s.%s" % (modname, cls.__name__, n)
            record(counts, test_id, path, "skipped", str(e.args[0] if e.args else ""))
        return
    except Exception as e:
        test_id = "%s.%s.setUpClass" % (modname, cls.__name__)
        record(counts, test_id, path, "error", describe(e), traceback_text(e))
        return
    for n in names:
        run_test(counts, cls, n, "%s.%s.%s" % (modname, cls.__name__, n), path)
    tear_down_class = getattr(cls, "tearDownClass", None)
    try:
        if tear_down_class is not None:
            tear_down_class()
    except Exception as e:
        test_id = "%s.%s.tearDownClass" % (modname, cls.__name__)
        record(counts, test_id, path, "error", describe(e), traceback_text(e))


def run_file(counts, path):
    folder, _, base = path.rpartition("/")
    modname = base[:-3] if base.endswith(".py") else base
    added = False
    if folder and folder not in sys.path:
        sys.path.insert(0, folder)
        added = True
    try:
        sys.modules.pop(modname, None)
    except AttributeError:
        pass
    counts.files += 1
    try:
        try:
            module = __import__(modname)
        except Exception as e:
            record(counts, modname, path, "error", describe(e), traceback_text(e))
            return
        for attr in sorted(dir(module)):
            obj = getattr(module, attr)
            if (
                isinstance(obj, type)
                and obj is not unittest.TestCase
                and issubclass(obj, unittest.TestCase)
            ):
                run_class(counts, obj, modname, path)
    finally:
        if added:
            try:
                sys.path.remove(folder)
            except ValueError:
                pass
        try:
            del sys.modules[modname]
        except (KeyError, AttributeError):
            pass


def main(args):
    # --path <folder> (repeatable): folders put in front of sys.path, in the order given
    paths = []
    n = 0
    while n < len(args):
        if args[n] == "--path" and n + 1 < len(args):
            sys.path.insert(n // 2, args[n + 1])
            n += 2
        else:
            paths.append(args[n])
            n += 1
    counts = Counts()
    for path in paths:
        run_file(counts, path)
    summary = {
        "ran": counts.ran,
        "failed": counts.failed,
        "errors": counts.errors,
        "skipped": counts.skipped,
        "files": counts.files,
    }
    sys.stdout.write("U3K-SUMMARY " + json.dumps(summary) + "\n")
    sys.exit(1 if counts.failed or counts.errors else 0)


main(sys.argv[1:])
