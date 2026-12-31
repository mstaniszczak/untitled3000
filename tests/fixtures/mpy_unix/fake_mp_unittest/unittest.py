# A minimal stand-in for micropython-lib's unittest (python-stdlib/unittest 0.11), for testing
# the runner under CPython: only the SHAPES the runner relies on, not CPython's semantics.
#  - TestSuite.addTest(cls) / run(result); run_suite runs `dir()` names that start with "test"
#  - TestResult: failures / errors (current_test, ex_str), skipped (current_test, reason),
#    counters. Shapes as micropython-lib master (checked 2026-12-31): for a test that fails
#    outside a subTest, current_test is (name, <the CLASS OBJECT>); inside subTest it is
#    (name, "(Suite.Name)") + (" [msg]",) / (" (k=v)",) extras
#  - subTest returns a context whose __exit__ records the failure in the result and swallows it
#  - expectedFailure swallows the exception, else raises AssertionError("unexpected success")
#  - SkipTest(Exception); skip() replaces the function by one that raises SkipTest
import io
import sys
import traceback


class SkipTest(Exception):
    pass


__test_result__ = None
__current_test__ = None


def _capture(exc):
    buf = io.StringIO()
    sys.print_exception(exc, buf)
    return buf.getvalue()


def _handle(current_test, result, exc):
    ex_str = _capture(exc)
    if isinstance(exc, AssertionError):
        result.failuresNum += 1
        result.failures.append((current_test, ex_str))
    else:
        result.errorsNum += 1
        result.errors.append((current_test, ex_str))


class SubtestContext:
    def __init__(self, msg=None, params=None):
        self.msg = msg
        self.params = params

    def __enter__(self):
        pass

    def __exit__(self, *exc_info):
        if exc_info[0] is not None:
            details = __current_test__
            if self.msg:
                details += (" [%s]" % self.msg,)
            if self.params:
                details += (" (%s)" % ", ".join("%s=%s" % kv for kv in self.params.items()),)
            _handle(details, __test_result__, exc_info[1])
        return True


class TestCase:
    def __init__(self):
        self._cleanups = []

    def addCleanup(self, fn, *args):
        self._cleanups.append((fn, args))

    def doCleanups(self):
        while self._cleanups:
            fn, args = self._cleanups.pop()
            fn(*args)

    def subTest(self, msg=None, **params):
        return SubtestContext(msg=msg, params=params)

    def skipTest(self, reason):
        raise SkipTest(reason)

    def assertEqual(self, a, b, msg=None):
        if not a == b:
            raise AssertionError(msg or "%r != %r" % (a, b))

    def assertTrue(self, x, msg=None):
        if not x:
            raise AssertionError(msg or "Expected %r to be True" % (x,))


def skip(msg):
    def decor(fun):
        def inner(self):
            raise SkipTest(msg)

        return inner

    return decor


def expectedFailure(test):
    def inner(*args, **kwargs):
        try:
            test(*args, **kwargs)
        except Exception:
            pass
        else:
            raise AssertionError("unexpected success")

    return inner


class TestResult:
    def __init__(self):
        self.errorsNum = self.failuresNum = self.skippedNum = self.testsRun = 0
        self.errors = []
        self.failures = []
        self.skipped = []

    def wasSuccessful(self):
        return self.errorsNum == 0 and self.failuresNum == 0


def run_suite(c, result):
    global __test_result__, __current_test__
    __test_result__ = result
    o = c()
    set_up_class = getattr(c, "setUpClass", lambda: None)
    tear_down_class = getattr(c, "tearDownClass", lambda: None)
    set_up = getattr(o, "setUp", lambda: None)
    tear_down = getattr(o, "tearDown", lambda: None)
    set_up_class()
    try:
        for name in dir(o):
            if not name.startswith("test"):
                continue
            m = getattr(o, name)
            if not callable(m):
                continue
            __current_test__ = (name, "(%s)" % c.__name__)  # what SubtestContext sees
            current = (name, c)  # what the except paths store
            result.testsRun += 1
            print("%s (%s) ..." % __current_test__, end="")
            try:
                set_up()
                try:
                    m()
                finally:
                    tear_down()
                    o.doCleanups()
                print(" ok")
            except SkipTest as e:
                result.skippedNum += 1
                result.skipped.append((current, e.args[0]))
                print(" skipped")
            except Exception as ex:
                _handle(current, result, ex)
                print(" FAIL")
    finally:
        tear_down_class()


class TestSuite:
    def __init__(self, name=""):
        self._tests = []

    def addTest(self, cls):
        self._tests.append(cls)

    def run(self, result):
        for c in self._tests:
            run_suite(c, result)
        return result


_unused = traceback
