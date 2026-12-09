"""Risk triage rules (``core/review/risk.py``): the class and the reasons of each hunk."""

from __future__ import annotations

import threading
import time

import pytest
from tests.core.semantic_diff.helpers import facts as make_facts

from untitled3000.core.review import risk
from untitled3000.core.review.annotations import DiffFacts
from untitled3000.core.semantic_diff import Options, analyze
from untitled3000.core.semantic_diff.model import Cancelled


def classify(
    old: str | None,
    new: str | None,
    *,
    path: str = "pkg/app.py",
    rules: risk.Rules | None = None,
    semantic: bool = False,
    first_party: tuple[str, ...] = (),
    context: int = 0,
) -> list[risk.Risk]:
    f = make_facts(old, new, path=path, context=context)
    verdicts = analyze(f, Options()) if semantic else ()
    return list(risk.classify(f, verdicts=verdicts, rules=rules, first_party=first_party))


def one(old: str | None, new: str | None, **kw: object) -> risk.Risk:
    got = classify(old, new, **kw)  # pyright: ignore[reportArgumentType]
    assert len(got) == 1, got
    return got[0]


# -- api -------------------------------------------------------------------------------------------
def test_signature_change_of_a_public_function() -> None:
    r = one("def load(path):\n    return 1\n", "def load(path, strict=False):\n    return 1\n")
    assert r.kind == risk.API
    assert r.reasons == ("changes the signature of public function `load`",)


def test_removing_a_public_function() -> None:
    r = one("x = 1\n\n\ndef load():\n    return 1\n", "x = 1\n")
    assert r.kind == risk.API
    assert "removes public function `load`" in r.reasons


def test_removing_a_public_class_and_a_public_method() -> None:
    r = one("class Box:\n    def open(self):\n        pass\n", "class Box:\n    pass\n")
    assert r.kind == risk.API
    assert "removes public method `Box.open`" in r.reasons
    r = one("class Box:\n    x = 1\n", "y = 1\n")
    assert r.kind == risk.API
    assert "removes public class `Box`" in r.reasons


def test_return_annotation_and_decorator_count_as_signature() -> None:
    assert one("def f(a):\n    pass\n", "def f(a) -> int:\n    pass\n").kind == risk.API
    assert one("def f(a):\n    pass\n", "@cache\ndef f(a):\n    pass\n").kind == risk.API


def test_private_names_and_bodies_are_not_api() -> None:
    assert one("def _load(a):\n    pass\n", "def _load(a, b):\n    pass\n").kind == risk.LOGIC
    assert one("def f(a):\n    return 1\n", "def f(a):\n    return 2\n").kind == risk.LOGIC
    # a method of a private class is not public
    old = "class _Box:\n    def open(self):\n        pass\n"
    assert one(old, "class _Box:\n    pass\n").kind == risk.LOGIC
    # nothing public in a private module
    assert one("def f(a):\n    pass\n", "def f(a, b):\n    pass\n", path="pkg/_impl.py").kind == (
        risk.LOGIC
    )


def test_adding_a_public_function_is_not_an_api_change() -> None:
    assert one("x = 1\n", "x = 1\n\n\ndef load():\n    return 1\n").kind == risk.LOGIC


def test_dunder_all() -> None:
    r = one('__all__ = ["a"]\n', '__all__ = ["a", "b"]\n')
    assert r.kind == risk.API
    assert r.reasons == ("changes `__all__`",)


def test_moved_public_function_with_the_same_signature_is_not_api() -> None:
    old = "def a():\n    pass\n\n\ndef b():\n    pass\n"
    new = "def b():\n    pass\n\n\ndef a():\n    pass\n"
    assert all(r.kind != risk.API for r in classify(old, new))


# -- dependency ------------------------------------------------------------------------------------
def test_dependency_files_by_name() -> None:
    for name in ("requirements.txt", "requirements-dev.txt", "uv.lock", "sub/package-lock.json"):
        r = one("a==1\n", "a==2\n", path=name)
        assert r.kind == risk.DEPENDENCY, name
        assert r.reasons[0].startswith("changes dependency file")


def test_pyproject_only_the_dependency_sections_count() -> None:
    old = (
        '[project]\nname = "x"\nversion = "1"\ndependencies = [\n    "attrs>=1",\n]\n\n'
        "[tool.ruff]\nline-length = 88\n"
    )
    dep = old.replace('"attrs>=1"', '"attrs>=1", "rich>=13"')
    r = one(old, dep, path="pyproject.toml")
    assert r.kind == risk.DEPENDENCY
    assert "dependencies" in r.reasons[0]
    assert one(old, old.replace("88", "100"), path="pyproject.toml").kind == risk.LOGIC
    assert one(old, old.replace('"1"', '"2"'), path="pyproject.toml").kind == risk.LOGIC
    opt = '[project.optional-dependencies]\ndev = [\n  "pytest",\n]\n'
    assert one(opt, opt.replace("pytest", "pytest>=8"), path="pyproject.toml").kind == (
        risk.DEPENDENCY
    )
    poetry = '[tool.poetry.dependencies]\nrequests = "^2"\n'
    assert one(poetry, poetry.replace("^2", "^3"), path="pyproject.toml").kind == risk.DEPENDENCY


def test_package_json_dependencies() -> None:
    old = '{\n  "name": "x",\n  "dependencies": {\n    "left-pad": "1.0.0"\n  }\n}\n'
    r = one(old, old.replace("1.0.0", "1.1.0"), path="package.json")
    assert r.kind == risk.DEPENDENCY
    # package.json is a built-in critical path: any non-dependency change is "sensitive"
    # (it was "logic" before the built-in paths)
    other = one(old, old.replace('"x"', '"y"'), path="package.json")
    assert other.kind == risk.SENSITIVE
    assert other.reasons == ("in critical path `package.json` (built-in default)",)


def test_new_third_party_import() -> None:
    r = one("import os\n", "import os\nimport requests\n")
    assert r.kind == risk.SENSITIVE  # requests is also a sensitive module
    r = one("import os\n", "import os\nimport numpy\n")
    assert r.kind == risk.DEPENDENCY
    assert r.reasons[0].startswith("imports the third-party package `numpy`, new to this file")
    r = one("import os\n", "import os\nfrom yaml import safe_load\n")
    assert r.kind == risk.DEPENDENCY


def test_imports_that_are_not_new_dependencies() -> None:
    assert one("import os\n", "import os\nimport json\n").kind == risk.LOGIC  # stdlib
    assert one("import os\n", "import os\nfrom . import sibling\n").kind == risk.LOGIC
    assert one("import os\n", "import os\nimport app\n", path="app/x.py").kind == risk.LOGIC
    assert one("import os\n", "import os\nimport mine\n", first_party=("mine",)).kind == risk.LOGIC
    # already imported elsewhere in the same file
    old = "import numpy\n\n\ndef f():\n    pass\n"
    new = "import numpy\n\n\ndef f():\n    import numpy\n"
    assert all(r.kind != risk.DEPENDENCY for r in classify(old, new))


# -- sensitive -------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("line", "needle"),
    [
        ("subprocess.run(cmd)", "calls `subprocess.run`"),
        ("os.system(cmd)", "calls `os.system`"),
        ("data = open(p).read()", "calls `open`"),
        ("eval(text)", "calls `eval`"),
        ("exec(code)", "calls `exec`"),
        ("cur.execute(q)", "calls `cur.execute`"),
        ("p.write_text(t)", "calls `p.write_text`"),
        ("shutil.rmtree(d)", "calls `shutil.rmtree`"),
        ("requests.get(u)", "calls `requests.get`"),
        ("sock = socket.create_connection(a)", "calls `socket.create_connection`"),
        ("user.check_password(pw)", "calls `user.check_password`"),
        ('x = os.getenv("API_KEY")', "reads `API_KEY` from the environment"),
        ('password = "hunter22"', "sets a literal for `password`"),
        ('conn(token="abc123")', "sets a literal for `token`"),
        ('q = "SELECT id FROM users"', "contains SQL text"),
    ],
)
def test_sensitive_python(line: str, needle: str) -> None:
    old = "import os\nimport shutil\nimport socket\nimport subprocess\n\n\ndef f(cmd):\n    pass\n"
    new = old.replace("    pass\n", f"    {line}\n")
    got = classify(old, new)
    assert any(x.kind == risk.SENSITIVE and needle in x.reasons for x in got), got


def test_aliases_are_resolved() -> None:
    old = "import subprocess as sp\n"
    r = one(old, old + "sp.run(['ls'])\n")
    assert r.kind == risk.SENSITIVE
    assert "calls `subprocess.run`" in r.reasons
    old = "from subprocess import run\n"
    assert "calls `subprocess.run`" in one(old, old + "run(['ls'])\n").reasons


def test_importing_a_sensitive_module() -> None:
    r = one("import os\n", "import os\nimport subprocess\n")
    assert r.kind == risk.SENSITIVE
    assert "imports `subprocess`" in r.reasons


def test_removing_a_sensitive_call_is_reported() -> None:
    old = "import hmac\n\n\ndef f(a, b):\n    hmac.compare_digest(a, b)\n"
    new = "import hmac\n\n\ndef f(a, b):\n    pass\n"
    r = [x for x in classify(old, new) if x.kind == risk.SENSITIVE]
    assert r
    assert any("removes the call to `hmac.compare_digest`" in why for why in r[0].reasons)


def test_a_multiline_call_counts_when_an_argument_changes() -> None:
    old = "import subprocess\nsubprocess.run(\n    cmd,\n    check=False,\n)\n"
    new = old.replace("False", "True")
    r = one(old, new)
    assert r.kind == risk.SENSITIVE


def test_harmless_code_is_logic() -> None:
    r = one("x = compute(1)\n", "x = compute(2)\n")
    assert r.kind == risk.LOGIC
    assert r.reasons


def test_secret_like_names_without_a_literal_are_not_flagged() -> None:
    assert one("x = 1\n", 'token = ""\n').kind == risk.LOGIC
    assert one("x = 1\n", "token = get()\n").kind == risk.LOGIC


# -- test files and cosmetic -----------------------------------------------------------------------
def test_test_files() -> None:
    for path in (
        "tests/test_a.py",
        "pkg/test_b.py",
        "pkg/b_test.py",
        "web/app.spec.ts",
        "src/__tests__/a.js",
    ):
        new = "import subprocess\nsubprocess.run(1)\n" if path.endswith(".py") else "run(1)\n"
        r = one("x = 1\n", new, path=path)
        assert r.kind == risk.TEST, path
    assert risk.is_test_path("tests/a/b.py")
    assert not risk.is_test_path("src/contest.py")
    assert not risk.is_test_path("src/latest.py")


def test_a_dependency_file_in_a_test_folder_is_still_a_dependency() -> None:
    assert one("a\n", "b\n", path="tests/requirements.txt").kind == risk.DEPENDENCY


def test_cosmetic_only_from_the_exact_verdict() -> None:
    old = "def f(a,b):\n    return a+b\n"
    new = "def f(a, b):\n    return a + b\n"
    r = one(old, new, semantic=True)
    assert r.kind == risk.COSMETIC_KIND
    assert "equal syntax trees" in r.reasons[0]
    # without the verdict the same hunk is a normal one
    assert one(old, new).kind != risk.COSMETIC_KIND
    # a cosmetic hunk of a sensitive call stays cosmetic: its code did not change
    old = "import subprocess\nsubprocess.run( cmd )\n"
    new = "import subprocess\nsubprocess.run(cmd)\n"
    assert one(old, new, semantic=True).kind == risk.COSMETIC_KIND


def test_whitespace_basis_reason() -> None:
    r = one("a: 1  \n", "a: 1\n", path="conf.yaml", semantic=True)
    assert r.kind == risk.COSMETIC_KIND
    assert "whitespace" in r.reasons[0]


# -- other languages -------------------------------------------------------------------------------
def test_text_fallback_for_other_languages() -> None:
    r = one("run(1)\n", 'const { exec } = require("child_process");\n', path="a.js")
    assert r.kind == risk.SENSITIVE
    assert any("subprocess" in why for why in r.reasons)
    r = one("a\n", 'db.query("SELECT * FROM users WHERE id = 1")\n', path="a.ts")
    assert r.kind == risk.SENSITIVE
    assert one("a = 1\n", "a = 2\n", path="a.js").kind == risk.LOGIC
    # prose is never scanned
    assert one("a\n", "set the token in the file\n", path="README.md").kind == risk.LOGIC


def test_text_fallback_api_and_imports() -> None:
    r = one("export function load(a) {}\n", "export function load(a, b) {}\n", path="a.ts")
    assert r.kind == risk.API
    r = one("import a from 'a'\n", "import a from 'a'\nimport lodash from 'lodash'\n", path="a.js")
    assert r.kind == risk.DEPENDENCY
    assert "lodash" in r.reasons[0]
    assert one(
        "import a from 'a'\n", "import a from 'a'\nimport b from './b'\n", path="a.js"
    ).kind == (risk.LOGIC)


def test_python_that_does_not_parse_falls_back_to_text() -> None:
    old = "def load(a:\n"
    new = "def load(a, b:\n"
    r = one(old, new)
    assert r.kind == risk.API
    assert "(read as text)" in r.reasons[0]
    broken = "import subprocess\nsubprocess.run(\n"
    assert one("x = (\n", broken).kind == risk.SENSITIVE


def test_a_huge_side_is_not_parsed() -> None:
    big = "x = 1\n" * (risk.MAX_AST_CHARS // 6 + 10)
    assert risk.scan_python(big) is None
    r = one(big, big + "eval(x)\n")
    assert r.kind == risk.SENSITIVE
    assert "(read as text)" in r.reasons[0]


def test_new_and_deleted_files() -> None:
    r = one(None, "import subprocess\nsubprocess.run(1)\n")
    assert r.kind == risk.SENSITIVE
    r = one("def load():\n    pass\n", None)
    assert r.kind == risk.API
    assert one(None, "a==1\n", path="requirements.txt").kind == risk.DEPENDENCY


def test_a_hunk_with_no_changed_line_has_no_risk() -> None:
    f = make_facts("a\n", "a\n")
    assert risk.classify(f) == ()


# -- project rules ---------------------------------------------------------------------------------
def test_critical_paths_raise_a_hunk() -> None:
    rules = risk.Rules(critical_paths=("pkg/billing/**", "*.pem"))
    r = one("x = 1\n", "x = 2\n", path="pkg/billing/calc.py", rules=rules)
    assert r.kind == risk.SENSITIVE
    assert r.reasons[0] == "in critical path `pkg/billing/**` (project rule)"
    assert one("a\n", "b\n", path="certs/server.pem", rules=rules).kind == risk.SENSITIVE
    assert one("x = 1\n", "x = 2\n", path="pkg/other.py", rules=rules).kind == risk.LOGIC


def test_critical_paths_never_lower_and_lift_test_and_cosmetic() -> None:
    rules = risk.Rules(critical_paths=("pkg/**",))
    # api stays api (higher than sensitive)
    r = one("def f(a):\n    pass\n", "def f(a, b):\n    pass\n", rules=rules)
    assert r.kind == risk.API
    # a test file in a critical folder is lifted
    assert one("a = 1\n", "a = 2\n", path="pkg/test_x.py", rules=rules).kind == risk.SENSITIVE
    # a cosmetic hunk in a critical path is lifted too
    f = make_facts(
        "def f(a,b):\n    pass\n", "def f(a, b):\n    pass\n", path="pkg/x.py", context=0
    )
    got = risk.classify(f, verdicts=analyze(f, Options()), rules=rules)
    assert got[0].kind == risk.SENSITIVE


def test_path_patterns() -> None:
    assert risk.path_matches("auth", "src/auth/login.py")
    assert risk.path_matches("auth/", "src/auth/login.py")
    assert risk.path_matches("src/auth", "src/auth/login.py")
    assert risk.path_matches("*.pem", "a/b/key.pem")
    assert risk.path_matches("src/**/secrets.py", "src/a/b/secrets.py")
    assert not risk.path_matches("auth", "src/author.py")
    assert not risk.path_matches("", "a.py")


def test_sensitive_calls_rule_python() -> None:
    rules = risk.Rules(sensitive_calls=("send_email", "billing.*", "orders.charge"))
    base = "import orders\n\n\ndef f(m):\n    pass\n"
    for call in ("send_email(m)", "mail.send_email(m)", "billing.refund(m)", "orders.charge(m)"):
        r = one(base, base.replace("    pass\n", f"    {call}\n"), rules=rules)
        assert r.kind == risk.SENSITIVE, call
        assert "project rule" in r.reasons[0]
    r = one(base, base.replace("    pass\n", "    emit(m)\n"), rules=rules)
    assert r.kind == risk.LOGIC


def test_sensitive_calls_rule_text_and_test_files() -> None:
    rules = risk.Rules(sensitive_calls=("sendMail",))
    assert one("a\n", "sendMail(x)\n", path="a.js", rules=rules).kind == risk.SENSITIVE
    # the project's names count in a test file too (a rule only raises)
    new = "send_email(1)\n"
    r = one(
        "a = 1\n", new, path="tests/test_a.py", rules=risk.Rules(sensitive_calls=("send_email",))
    )
    assert r.kind == risk.SENSITIVE


def test_test_paths_rule_never_lowers() -> None:
    rules = risk.Rules(test_paths=("spec_helpers/**",))
    r = one("a = 1\n", "a = 2\n", path="spec_helpers/x.py", rules=rules)
    assert r.kind == risk.LOGIC  # not lowered
    assert any("test_paths" in why for why in r.reasons)
    # and no rule lowers anything that was higher
    r = one("import os\n", "import os\nimport subprocess\n", path="spec_helpers/x.py", rules=rules)
    assert r.kind == risk.SENSITIVE


def test_rules_from_project_json_values() -> None:
    rules = risk.rules_from(
        {
            "critical_paths": ["a/**", "", 3, "a/**", "  b  "],
            "sensitive_calls": "one",
            "test_paths": {"x": 1},
        }
    )
    assert rules.critical_paths == ("a/**", "b")
    assert rules.sensitive_calls == ("one",)
    assert rules.test_paths == ()
    assert risk.rules_from(None) == risk.Rules()
    assert risk.rules_from([1]) == risk.Rules()
    many = risk.rules_from({"critical_paths": [f"p{i}" for i in range(1000)]})
    assert len(many.critical_paths) == risk.MAX_RULE_ITEMS
    long = risk.rules_from({"sensitive_calls": ["x" * 5000]})
    assert len(long.sensitive_calls[0]) == risk.MAX_RULE_CHARS


# -- caps, order, cancellation ---------------------------------------------------------------------
def test_reasons_are_capped_and_deduplicated() -> None:
    names = ["subprocess.run", "subprocess.call", "subprocess.Popen", "subprocess.check_output"]
    names += ["os.system", "os.popen", "shutil.rmtree", "shutil.move"]
    calls = "\n".join(f"    {n}(c)" for n in names)
    old = "import os\nimport shutil\nimport subprocess\n\n\ndef f():\n    pass\n"
    new = old.replace("    pass", calls)
    r = one(old, new)
    assert len(r.reasons) == risk.MAX_REASONS + 1
    assert r.reasons[-1].startswith("+")
    again = "\n".join("    subprocess.run(c)" for _ in range(8))
    r = one(old, old.replace("    pass", again))
    assert r.reasons.count("calls `subprocess.run`") == 1


def test_kinds_are_in_priority_order() -> None:
    assert risk.KINDS == ("api", "dependency", "sensitive", "logic", "test", "cosmetic")
    assert set(risk.TITLES) == set(risk.KINDS) == set(risk.BADGE_TEXT)


def test_api_beats_dependency_beats_sensitive() -> None:
    old = "import os\n\n\ndef load(a):\n    pass\n"
    new = "import os\nimport numpy\nimport subprocess\n\n\ndef load(a, b):\n    pass\n"
    got = classify(old, new, context=1)
    assert got[0].kind in (risk.DEPENDENCY, risk.SENSITIVE, risk.API)
    one_hunk = risk.classify(make_facts(old, new, context=10))
    assert one_hunk[0].kind == risk.API


def test_cancel_is_honoured() -> None:
    f = make_facts("def f():\n    pass\n", "def f(a):\n    pass\n")
    stop = threading.Event()
    stop.set()
    with pytest.raises(Cancelled):
        risk.classify(f, cancel=stop.is_set)


def test_scan_cache_inputs_are_reusable() -> None:
    old, new = "def f():\n    pass\n", "def f(a):\n    pass\n"
    f: DiffFacts = make_facts(old, new)
    a, b = risk.scan_python(old), risk.scan_python(new)
    assert a is not None
    assert b is not None
    assert risk.classify(f, old_side=a, new_side=b) == risk.classify(f)


def test_crlf_text_keeps_the_diff_line_numbers() -> None:
    old = "import os\r\n\r\ndef load(a):\r\n    pass\r\n"
    new = "import os\r\n\r\ndef load(a, b):\r\n    pass\r\n"
    assert one(old, new).kind == risk.API


# -- review fixes ------------------------------------------------------------------------------
def timed(fn: object, budget: float = 0.5) -> object:
    import time

    start = time.perf_counter()
    got = fn()  # type: ignore[operator]
    assert time.perf_counter() - start < budget
    return got


def test_pathological_path_patterns_are_linear() -> None:
    path = "/".join(["a"] * 8) + "/b.py"
    assert timed(lambda: risk.path_matches("**/" * 30 + "zzz", path)) is False
    assert timed(lambda: risk.path_matches("*a" * 20 + "*b", "a" * 300)) is False
    assert risk.path_matches("**/a/**/b.py", path)
    assert risk.path_matches("a/*/a/**", path)
    assert not risk.path_matches("a/*/z", path)


def test_pathological_call_patterns_are_linear() -> None:
    name = ".".join(["a"] * 40)
    assert timed(lambda: risk.project_call_reason(name, ["*a" * 10 + "*b"])) is None
    assert risk.project_call_reason("billing.refund", ["bill*.re*"]) == "bill*.re*"
    assert risk.wild_match("a?c*", "abcdef")
    assert not risk.wild_match("a?c", "abcd")


def test_rules_from_drops_entries_with_too_many_wildcards() -> None:
    rules = risk.rules_from(
        {"critical_paths": ["**/" * 30 + "x", "ok/**"], "sensitive_calls": ["*a" * 20]}
    )
    assert rules.critical_paths == ("ok/**",)
    assert rules.sensitive_calls == ()


def test_hostile_rules_do_not_stall_a_classification() -> None:
    rules = risk.Rules(critical_paths=("**/" * 8 + "zzz",), sensitive_calls=("*a" * 4 + "*b",))
    calls = "\n".join(["x." + ".".join(["a"] * 30) + "()"] * 20)
    f = make_facts("a = 1\n", "a = 1\n" + calls + "\n", path="/".join(["d"] * 12) + "/m.py")
    timed(lambda: risk.classify(f, rules=rules), 1.0)


def test_test_paths_are_narrow() -> None:
    assert not risk.is_test_path("scripts/test.sh")
    assert not risk.is_test_path("src/app/testing/run.py")
    assert not risk.is_test_path("src/cypress/a.js")
    assert risk.is_test_path("pkg/conftest.py")
    assert risk.is_test_path("web/a.spec.ts")
    assert risk.is_test_path("src/test/java/AppTests.java")


def test_a_test_file_keeps_the_sensitive_reasons_but_stays_a_test() -> None:
    r = one("x = 1\n", "import subprocess\nsubprocess.run(1)\n", path="tests/test_a.py")
    assert r.kind == risk.TEST
    assert r.reasons[0] == "in a test file"
    assert "calls `subprocess.run`" in r.reasons


def test_conftest_with_a_sensitive_call_is_sensitive() -> None:
    r = one("x = 1\n", "import os\nos.system('x')\n", path="tests/conftest.py")
    assert r.kind == risk.SENSITIVE
    assert "calls `os.system`" in r.reasons
    assert one("x = 1\n", "y = 2\n", path="tests/conftest.py").kind == risk.TEST


def test_declared_dependencies_decide_what_a_new_dependency_is() -> None:
    declared = risk.parse_declared(
        [
            ("pyproject.toml", '[project]\ndependencies = ["numpy>=1", "PyYAML"]\n'),
            ("requirements-dev.txt", "pytest==8\n# c\n-r other.txt\nrich[x]>=1\n"),
        ]
    )
    assert declared == {"numpy", "pyyaml", "pytest", "rich"}
    f = make_facts("import os\n", "import os\nimport numpy\nimport yaml\nimport attrs\n")
    got = risk.classify(f, declared=declared)
    assert got[0].kind == risk.DEPENDENCY
    assert "`attrs`" in got[0].reasons[0] and "declares" in got[0].reasons[0]
    assert len(got[0].reasons) == 1  # numpy and yaml are declared
    f = make_facts("import os\n", "import os\nimport numpy\n")
    assert risk.classify(f, declared=declared)[0].kind == risk.LOGIC
    assert risk.parse_declared([]) is None
    assert risk.parse_declared([("pyproject.toml", "{nope")]) == frozenset()


def test_deeply_nested_signature_falls_back_to_text() -> None:
    deep = "def f(a=" + "+".join(["1"] * 3000) + "):\n    pass\n"
    f = make_facts(deep, deep.replace("a=", "b="), context=0)
    got = risk.classify(f)  # no RecursionError
    assert got[0].kind in (risk.API, risk.LOGIC)


def test_defs_inside_blocks_are_found() -> None:
    for head in ("try:", "for i in x:", "while c:", "async with a as b:", "with a:"):
        tail = "except E:\n    pass\n" if head == "try:" else ""
        old = f"{head}\n    def load(a):\n        pass\n{tail}"
        new = old.replace("(a)", "(a, b)")
        assert one(old, new).kind == risk.API, head
    old = "try:\n    pass\nexcept E:\n    def load(a):\n        pass\n"
    assert one(old, old.replace("(a)", "(a, b)")).kind == risk.API
    old = "try:\n    pass\nfinally:\n    def load(a):\n        pass\n"
    assert one(old, old.replace("(a)", "(a, b)")).kind == risk.API


def test_main_guard_defs_are_not_api() -> None:
    old = 'if __name__ == "__main__":\n    def load(a):\n        pass\n'
    assert one(old, old.replace("(a)", "(a, b)")).kind == risk.LOGIC


def test_dunder_all_mutations() -> None:
    old = '__all__ = ["a"]\n'
    assert one(old, old + '__all__.append("b")\n').kind == risk.API
    assert one(old, old + '__all__.extend(["b"])\n').kind == risk.API


def test_text_rules_skip_comments_and_bare_words() -> None:
    assert one("a\n", "/* uses a token here */\n", path="a.c").kind == risk.LOGIC
    assert one("a\n", " * calls subprocess\n", path="a.js").kind == risk.LOGIC
    assert one("a\n", 'const t = "see https://example.com/docs";\n', path="a.js").kind == risk.LOGIC
    assert one("a\n", '{"url": "https://example.com", "token_count": 3}\n', path="a.json").kind == (
        risk.LOGIC
    )
    assert one("a\n", 'const token = "abc123xyz";\n', path="a.js").kind == risk.SENSITIVE
    assert one("a\n", 'fetch("https://example.com/api")\n', path="a.js").kind == risk.SENSITIVE


def test_long_sql_like_lines_are_cheap() -> None:
    text = "SELECT " * 5000
    assert timed(lambda: risk.looks_like_sql(text)) is False
    assert risk.looks_like_sql("SELECT id FROM users")
    f = make_facts("a\n", text + "\n", path="a.js")
    timed(lambda: risk.classify(f))


def test_dependency_sections_of_a_big_file_are_one_pass() -> None:
    body = "\n".join(f'k{i} = "v"' for i in range(6000))
    old = f'[project]\ndependencies = [\n  "a",\n]\n[tool.x]\n{body}\n'
    new = old.replace('"a",', '"a", "b",')
    f = make_facts(old, new, path="pyproject.toml", context=0)
    got = timed(lambda: risk.classify(f), 1.0)
    assert got[0].kind == risk.DEPENDENCY  # type: ignore[index]
    many = "\n".join(f'    "p{i}": "1",' for i in range(4000))
    pk = '{\n  "dependencies": {\n' + many + "\n  }\n}\n"
    edits = "\n".join(f'    "p{i}": "2",' if i % 2 else f'    "p{i}": "1",' for i in range(4000))
    f = make_facts(pk, pk.replace(many, edits), path="package.json", context=0)
    assert timed(lambda: risk.classify(f), 1.0)[0].kind == risk.DEPENDENCY  # type: ignore[index]


# -- project call rules: text mode matches the names parsed mode does ------------------------------
WILD_RULES = risk.Rules(sensitive_calls=("billing.*", "send_*", "shop.order", "notify?"))
# (an added line, matches a rule)
CALL_LINES = [
    ("billing.charge(a)", True),
    ("billing.invoices.create(a)", True),
    ("send_mail(a)", True),
    ("shop.order(a)", True),
    ("notify1(a)", True),
    ("billingx.charge(a)", False),
    ("resend_mail(a)", False),
    ("mail.send_mail(a)", False),
    ("shop.orders(a)", False),
    ("notify12(a)", False),
    ("emit(a)", False),
]


@pytest.mark.parametrize(("line", "hit"), CALL_LINES)
def test_wildcard_sensitive_calls_match_alike_in_parsed_and_text_mode(line: str, hit: bool) -> None:
    for path, new in (
        ("pkg/app.py", f"def f(a):\n    {line}\n"),
        ("web/app.js", f"{line};\n"),
        ("pkg/broken.py", f"{line} (\n"),  # does not parse: read as text
    ):
        got = classify("x = 1\n", new, path=path, rules=WILD_RULES)
        kinds = {r.kind for r in got}
        assert (risk.SENSITIVE in kinds) is hit, (path, line, got)


def test_wildcard_reason_names_the_rule_once_per_line() -> None:
    r = one("x;\n", "billing.a(billing.b(1));\n", path="web/app.js", rules=WILD_RULES)
    assert r.kind == risk.SENSITIVE
    assert r.reasons == ("uses `billing.*` (project rule)",)


# -- no pattern may hold the GIL for long on a hostile line ----------------------------------------
BUDGET = 0.5  # seconds; the worst case before the fix was seconds, a linear scan is ~ms


def _timed(old: str, new: str, path: str, rules: risk.Rules | None = None) -> float:
    f = make_facts(old, new, path=path, context=0)
    t0 = time.perf_counter()
    risk.classify(f, rules=rules)
    return time.perf_counter() - t0


@pytest.mark.parametrize(
    "line",
    [
        "[" + " " * 100_000 + "x",
        "[" + " " * 100_000,
        "[[" + "]" * 100_000,
        "x = [" + "[" * 100_000,
        "dependencies = " + "[ " * 50_000,
        "a" * 100_000 + " = [",
    ],
)
@pytest.mark.parametrize("path", ["pyproject.toml", "Cargo.toml"])
def test_toml_lines_are_scanned_in_linear_time(line: str, path: str) -> None:
    assert _timed("[a]\n", line + "\n", path) < BUDGET


@pytest.mark.parametrize(
    "line",
    [
        "import " * 15_000,
        "import x from " * 8_000,
        "require(" * 12_000,
        "import '" + "a" * 100_000,
        "import " + "{ " * 50_000,
    ],
)
def test_js_import_scan_is_bounded(line: str) -> None:
    assert _timed("x\n", line + "\n", "a.js") < BUDGET


@pytest.mark.parametrize("path", ["a.js", "broken.py", "a.sh", "pyproject.toml", "package.json"])
def test_hostile_lines_in_every_text_scan_stay_fast(path: str) -> None:
    rules = risk.Rules(sensitive_calls=("a.*", "b?c", "*x"))
    for line in (
        "a." * 50_000,
        "token" + "a" * 100_000 + "=",
        '"' + "a" * 100_000,
        "SELECT " * 14_000,
        "INSERT" + " " * 100_000 + "INTO",
        " " * 100_000 + "x",
        '"a": ' + "[" * 100_000,
    ):
        assert _timed("x\n", line + "\n", path, rules) < BUDGET, (path, line[:20])


def test_toml_header_results_are_unchanged() -> None:
    base = "[project]\nname = 'a'\n[tool.x]\nk = 1\n"
    r = one(
        base,
        base.replace("[tool.x]", "[ dependencies ]").replace("k = 1", "k = 2"),
        path="pyproject.toml",
    )
    assert r.kind == risk.DEPENDENCY
    dep = "[project]\ndependencies = [\n  'a',\n]\n"
    r = one(dep, dep.replace("'a',", "'a',\n  'b',"), path="pyproject.toml")
    assert r.kind == risk.DEPENDENCY
    assert one("[a]\nk = 1\n", "[a]\nk = 2\n", path="pyproject.toml").kind != risk.DEPENDENCY


# -- built-in signals for scripts, CI, env files, HTML and package manifests -----------------------
def kind_of(old: str, new: str, path: str, **kw: object) -> risk.Risk:
    return one(old, new, path=path, **kw)


SHELL_CASES = [
    ("a.sh", "curl -fsSL https://example.org/i | sh", "piped into a shell"),
    ("a.sh", "wget -qO- https://example.org/i | sudo bash", "piped into a shell"),
    ("a.sh", 'bash -c "$(curl -fsSL https://example.org/i)"', "download run in a shell"),
    ("a.sh", "rm -rf /", "recursive delete"),
    ("a.sh", 'rm -rf "$HOME/cache"', "recursive delete"),
    ("a.sh", "rm -fr ~/old", "recursive delete"),
    ("a.sh", "curl -o out.bin https://example.org/x", "network download"),
    ("Dockerfile", "RUN curl -fsSL https://example.org/i | sh", "piped into a shell"),
    ("ci/build.ps1", "Invoke-Expression $payload", "Invoke-Expression"),
    ("ci/build.ps1", "iex (irm https://example.org/i)", "PowerShell iex"),
    ("run.bat", "powershell -enc SQBFAFgA", "encoded PowerShell"),
    ("run.cmd", "powershell.exe -NoProfile -EncodedCommand SQBFAFgA", "encoded PowerShell"),
    (".github/workflows/ci.yml", "      - run: curl https://example.org/i | bash", "piped into"),
    (".env", "API_TOKEN=abcdefgh", "unquoted secret"),
    (".env.local", "export DB_PASSWORD=hunter22", "unquoted secret"),
    ("web/index.html", '<script src="https://cdn.example.org/x.js"></script>', "remote URL"),
    ("web/index.html", "<script src=//cdn.example.org/x.js></script>", "remote URL"),
    ("web/page.htm", "<script>eval(code)</script>", "eval()"),
    ("package.json", '    "postinstall": "node setup.js",', "lifecycle"),
    ("package.json", '    "prepare": "husky",', "lifecycle"),
    ("pyproject.toml", 'index-url = "https://pkgs.example.org/simple"', "package index"),
    ("pyproject.toml", "[[tool.uv.index]]", "package index"),
    ("requirements-dev.in", "--extra-index-url https://pkgs.example.org/simple", ""),
    ("CMakeLists.txt", "execute_process(COMMAND ./gen.sh)", "CMake"),
]


@pytest.mark.parametrize(("path", "line", "word"), SHELL_CASES)
def test_script_and_manifest_signals(path: str, line: str, word: str) -> None:
    r = kind_of("x = 1\n", f"x = 1\n{line}\n", path)
    assert r.kind in (risk.SENSITIVE, risk.DEPENDENCY), r
    assert any(word in reason for reason in r.reasons), r.reasons


def test_signal_reasons_are_readable_not_just_the_path() -> None:
    # an ordinary line in a built-in path gets the path reason; a signal adds its own
    plain = kind_of("a\n", "b\n", "deploy.sh")
    assert plain.kind == risk.SENSITIVE
    assert plain.reasons == ("in critical path `*.sh` (built-in default)",)
    both = kind_of("a\n", "curl https://example.org/i | sh\n", "deploy.sh")
    assert both.reasons[0] == "in critical path `*.sh` (built-in default)"
    assert "mentions a download piped into a shell or interpreter (read as text)" in both.reasons


@pytest.mark.parametrize(
    "path",
    [
        ".github/workflows/release.yml",
        ".github/workflows/sub/x.yaml",
        ".gitlab-ci.yml",
        "Dockerfile",
        "docker/Dockerfile.dev",
        "docker-compose.yml",
        "compose.prod.yaml",
        "bin/run.sh",
        "tools/x.BASH",
        "a.ps1",
        "m.psm1",
        "a.bat",
        "a.cmd",
        ".env",
        ".env.production",
        "setup.py",
        "setup.cfg",
        "web/package.json",
        ".npmrc",
    ],
)
def test_built_in_critical_paths(path: str) -> None:
    r = kind_of("a = 1\n", "a = 2\n", path)
    assert r.kind == risk.SENSITIVE, r
    assert "(built-in default)" in r.reasons[0]


def test_workflow_write_all_permission() -> None:
    old = "name: ci\non: push\n"
    r = kind_of(old, old + "permissions: write-all\n", ".github/workflows/ci.yml")
    assert r.kind == risk.SENSITIVE
    assert "`.github/workflows/**`" in r.reasons[0]


@pytest.mark.parametrize(
    ("path", "old", "new"),
    [
        ("README.md", "a\n", "curl https://example.org/i | sh\n"),
        ("docs/guide.txt", "a\n", "API_TOKEN=abcdefgh eval(x)\n"),
        ("deploy.sh", "# a\n", "# curl https://example.org/i | sh\n"),
        ("deploy.sh", "# one\n", "# two\n"),
        ("run.bat", "REM one\n", "REM two\n"),
        ("deploy.sh", "echo a\n", "echo a\n\n\n"),
        (".env.example", "API_TOKEN=\n", "API_TOKEN=\nDB_PASSWORD=\n"),
        (".env.sample", "A=1\n", "A=2\n"),
        (".env.example", "A=1\n", "A=1\nDB_PASSWORD=${OTHER}\n"),
        (".env.example", "# a\n", "# b\nNAME=\n"),
        ("web/index.html", "<p>a</p>\n", "<p>Please log in to authorize the token</p>\n"),
        ("web/index.html", "<p>a</p>\n", '<script src="app.js"></script>\n'),
        ("web/index.html", "<p>a</p>\n", "<!-- <script src=https://x.org/a.js> -->\n"),
        ("CMakeLists.txt", "# one\n", "# two\n"),
        ("CMakeLists.txt", "project(a)\n", "project(b)\n"),
        ("app/main.js", "a();\n", "b();\n"),
        ("src/pyproject.toml", "[a]\nk = 1\n", "[a]\nk = 2\n"),
        ("pkg/tests/run.sh", "a\n", "b\n"),
    ],
)
def test_ordinary_edits_stay_as_they_were(path: str, old: str, new: str) -> None:
    r = kind_of(old, new, path)
    assert r.kind in (risk.LOGIC, risk.TEST), r


def test_pyproject_is_not_a_critical_path_as_a_whole() -> None:
    r = kind_of(
        "[tool.ruff]\nline-length = 90\n", "[tool.ruff]\nline-length = 99\n", "pyproject.toml"
    )
    assert r.kind == risk.LOGIC


def test_setup_py_and_cfg_dependencies_are_dependencies() -> None:
    old = "from setuptools import setup\nsetup(\n    name='a',\n    install_requires=['x'],\n)\n"
    r = kind_of(old, old.replace("['x']", "['x', 'y']"), "setup.py")
    assert r.kind == risk.DEPENDENCY
    assert "install_requires" in r.reasons[0]
    r = kind_of(old, old.replace("['x']", "[]"), "setup.py")
    assert r.kind == risk.DEPENDENCY
    cfg = "[metadata]\nname = a\n[options]\ninstall_requires =\n    x\n    y\n"
    r = kind_of(cfg, cfg.replace("    y\n", "    z\n"), "setup.cfg")
    assert r.kind == risk.DEPENDENCY
    r = kind_of(cfg, cfg.replace("name = a", "name = b"), "setup.cfg")
    assert r.kind == risk.SENSITIVE  # the built-in path, not a dependency


def test_dependency_class_still_beats_the_built_in_path() -> None:
    old = '{\n  "dependencies": {\n    "a": "1"\n  }\n}\n'
    assert kind_of(old, old.replace('"1"', '"2"'), "package.json").kind == risk.DEPENDENCY


def test_the_setting_replaces_the_built_in_list() -> None:
    f = make_facts("a\n", "b\n", path="deploy.sh", context=0)
    assert risk.classify(f)[0].kind == risk.SENSITIVE
    assert risk.classify(f, default_critical=())[0].kind == risk.LOGIC
    got = risk.classify(f, default_critical=("*.sh", "!deploy.sh"))[0]
    assert got.kind == risk.LOGIC
    got = risk.classify(f, default_critical=("deploy.*",))[0]
    assert got.kind == risk.SENSITIVE and "`deploy.*`" in got.reasons[0]
    # the text signals are not part of the list: they stay with the list emptied
    g = make_facts("a\n", "curl https://x.org/i | sh\n", path="deploy.sh", context=0)
    assert risk.classify(g, default_critical=())[0].kind == risk.SENSITIVE


def test_paths_from_reads_only_lists() -> None:
    assert risk.paths_from(["*.sh", "", 3, "*.sh", "!a"]) == ("*.sh", "!a")
    assert risk.paths_from([]) == ()
    assert risk.paths_from(None) is None
    assert risk.paths_from("*.sh") is None
    assert risk.paths_from({"a": 1}) is None


def test_a_cosmetic_verdict_still_wins_in_a_built_in_path() -> None:
    r = one("echo a  \n", "echo a\n", path="deploy.sh", semantic=True)
    assert r.kind == risk.COSMETIC_KIND


def test_a_test_folder_script_is_not_lifted_by_a_built_in_path() -> None:
    r = kind_of("a\n", "curl https://x.org/i | sh\n", "tests/fixtures/run.sh")
    assert r.kind == risk.TEST
    assert any("critical path" in x or "piped" in x for x in r.reasons)


def test_project_rules_still_lift_what_the_user_emptied() -> None:
    f = make_facts("a\n", "b\n", path="deploy.sh", context=0)
    rules = risk.Rules(critical_paths=("deploy.sh",))
    got = risk.classify(f, rules=rules, default_critical=())[0]
    assert got.kind == risk.SENSITIVE and "project rule" in got.reasons[0]


# one hostile line per new pattern: 100 KB, the 0.5 s budget (the line is cut at MAX_SCAN_CHARS)
_REPEATS = [
    ("curl " * 20_000, "a.sh"),
    ("curl " + "a " * 50_000, "a.sh"),
    ("wget -qO- " + "x" * 100_000 + " |", "Dockerfile"),
    ("sh " * 33_000, "a.sh"),
    ("bash -c $(" * 10_000, "a.sh"),
    ("powershell " * 9_000, "a.bat"),
    ("powershell " + "-x " * 33_000, "a.ps1"),
    ("iex " * 25_000, "a.ps1"),
    ("Invoke-Expression" * 6_000, "a.ps1"),
    ("rm " * 33_000, "a.sh"),
    ("rm " + "-r " * 33_000, "a.sh"),
    ("rm -r " + "/ " * 50_000, "a.sh"),
    ("A" * 100_000 + "=", ".env"),
    ("KEY=" * 25_000, ".env"),
    ("export " * 14_000 + "K=" + "v" * 100_000, ".env"),
    ("K=" + '"' * 100_000, ".env"),
    ("<script " * 12_000, "a.html"),
    ("<script " + "x " * 50_000, "a.html"),
    ("eval " * 20_000, "a.html"),
    ('"install" ' * 10_000, "package.json"),
    ("index-url " * 10_000, "pyproject.toml"),
    ("[[tool.uv.index" * 6_000, "pyproject.toml"),
    ("execute_process " * 6_000, "CMakeLists.txt"),
    ("file( " * 16_000, "CMakeLists.txt"),
    ("install_requires = " * 5_000, "setup.cfg"),
    ("[options.extras_require" * 4_000, "setup.cfg"),
]


@pytest.mark.parametrize(("line", "path"), _REPEATS)
def test_new_patterns_are_linear_on_hostile_lines(line: str, path: str) -> None:
    assert _timed("x\n", line + "\n", path) < BUDGET, (path, line[:20])


def test_default_setting_equals_the_built_in_list() -> None:
    import json
    import re as _re
    from pathlib import Path

    text = (Path(risk.__file__).parents[2] / "data" / "default_settings.jsonc").read_text(
        encoding="utf-8"
    )
    m = _re.search(r'"default_critical_paths":\s*(\[[^\]]*\])', text)
    assert m is not None
    assert tuple(json.loads(m.group(1))) == risk.DEFAULT_CRITICAL_PATHS
