"""``core.mpy_packages``: specs, URLs, package.json validation, path safety, the
dependency walk and the project.json records (pure; recorded shapes in tests/fixtures/mip)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from untitled3000.core import mpy_packages as mp
from untitled3000.core.mpy_packages import PackageError, PackageNotFound

FIXTURES = Path(__file__).parent.parent / "fixtures" / "mip"
IDX = mp.DEFAULT_INDEX


def fixture(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


class Fetcher:
    """fetch_json over a url → JSON map; a missing url is a 404."""

    def __init__(self, docs: dict[str, Any]) -> None:
        self.docs = docs
        self.calls: list[str] = []

    def __call__(self, url: str) -> Any:
        self.calls.append(url)
        if url not in self.docs:
            raise PackageNotFound(url)
        return self.docs[url]


# -- specs ----------------------------------------------------------------------------------
def test_parse_index_specs() -> None:
    assert mp.parse_spec("aioble") == mp.PackageSpec("index", name="aioble")
    s = mp.parse_spec(" umqtt.simple@1.4.0 ")
    assert (s.kind, s.name, s.version) == ("index", "umqtt.simple", "1.4.0")
    assert s.text == "umqtt.simple@1.4.0"


@pytest.mark.parametrize(
    "text",
    [
        "",
        "  ",
        "../x",
        "a b",
        "a/b",
        "name@",
        "name@..",
        "-x",
        "http://x.org/p.json",
        "ftp://x/p.json",
    ],
)
def test_parse_rejects(text: str) -> None:
    with pytest.raises(PackageError):
        mp.parse_spec(text)


def test_parse_git_and_url_specs() -> None:
    s = mp.parse_spec("github:org/repo")
    assert (s.kind, s.url, s.version) == ("json", "github:org/repo/package.json", None)
    s = mp.parse_spec("github:org/repo/sub/dir@v1.2")
    assert (s.url, s.version) == ("github:org/repo/sub/dir/package.json", "v1.2")
    assert mp.parse_spec("gitlab:o/r/x.py").kind == "file"
    assert mp.parse_spec("codeberg:o/r/x.mpy@main").version == "main"
    assert mp.parse_spec("github:o/r/p.json").url == "github:o/r/p.json"
    assert mp.parse_spec("https://example.com/pkg").url == "https://example.com/pkg/package.json"
    assert mp.parse_spec("https://example.com/p.json").kind == "json"
    assert mp.parse_spec("https://example.com/a/b.py").kind == "file"


@pytest.mark.parametrize(
    "text",
    [
        "github:org",
        "github:org/repo/../x",
        "github:org/repo/a b",
        "github:o/r@..",
        "https://u:p@h/x.json",
        "https:///x.json",
        "github:/r/p",
    ],
)
def test_parse_rejects_bad_remote(text: str) -> None:
    with pytest.raises(PackageError):
        mp.parse_spec(text)


def test_rewrite_url_like_mpremote() -> None:
    assert (
        mp.rewrite_url("github:org/repo/a/b.py")
        == "https://raw.githubusercontent.com/org/repo/HEAD/a/b.py"
    )
    assert (
        mp.rewrite_url("github:org/repo/a/b.py", "v1")
        == "https://raw.githubusercontent.com/org/repo/v1/a/b.py"
    )
    assert (
        mp.rewrite_url("gitlab:org/repo/a.py", "dev")
        == "https://gitlab.com/org/repo/-/raw/dev/a.py"
    )
    assert (
        mp.rewrite_url("codeberg:org/repo/a.py", "main")
        == "https://codeberg.org/api/v1/repos/org/repo/raw/a.py?ref=main"
    )
    assert mp.rewrite_url("https://x.org/a.py") == "https://x.org/a.py"
    with pytest.raises(PackageError, match="http"):
        mp.rewrite_url("http://x.org/a.py")


def test_index_urls() -> None:
    assert (
        mp.index_package_url(IDX, "aioble", None, "6")
        == "https://micropython.org/pi/v2/package/6/aioble/latest.json"
    )
    assert mp.index_package_url(IDX, "x", "1.0", "py").endswith("/package/py/x/1.0.json")
    assert mp.index_file_url(IDX, "82cb9af7") == "https://micropython.org/pi/v2/file/82/82cb9af7"


def test_mpy_flavour() -> None:
    assert mp.mpy_flavour(6) == "6"
    assert mp.mpy_flavour(None) == "py"
    assert mp.mpy_flavour(0) == "py"
    assert mp.mpy_flavour(6, no_mpy=True) == "py"
    assert mp.mpy_flavour(0x0A06) == "6"  # the raw _mpy value: the low byte


def test_index_url_must_be_https() -> None:
    assert mp.check_index_url("https://example.org/pi/v2/ ") == "https://example.org/pi/v2"
    for bad in ("http://example.org/v2", "file:///x", "example.org", "https://u@h/x"):
        with pytest.raises(PackageError):
            mp.check_index_url(bad)


# -- target paths ---------------------------------------------------------------------------
@pytest.mark.parametrize("path", ["aioble/core.mpy", "x.py", "a/b/c/d.py", "umqtt/simple.py"])
def test_good_paths(path: str) -> None:
    assert mp.check_target_path(path) == path


@pytest.mark.parametrize(
    "path",
    [
        "",
        "/etc/passwd",
        "../x.py",
        "a/../../x.py",
        "a/./b.py",
        "a//b.py",
        "a\\b.py",
        "C:/x.py",
        "C:x.py",
        "a/b:c.py",
        "con.py",
        "a/NUL",
        "a/com1.txt",
        "a.",
        "a /b",
        "x\x00y",
        "a/" + "b/" * 20 + "c",
        "x" * 300,
        "\\\\server\\share\\x",
        5,
        None,
    ],
)
def test_bad_paths(path: object) -> None:
    with pytest.raises(PackageError):
        mp.check_target_path(path)


# -- package.json ---------------------------------------------------------------------------
def test_validate_recorded_jsons() -> None:
    pj = mp.validate_package_json(fixture("aioble-latest.json"))
    assert pj.version == "0.6.3"
    assert pj.hashes[0] == ("aioble/__init__.mpy", "82cb9af7")
    pj = mp.validate_package_json(fixture("git-package.json"))
    assert pj.urls[0] == ("demo/main.py", "code/main.py")
    assert pj.deps == (("unittest", "latest"),)


@pytest.mark.parametrize(
    "doc",
    [
        [],
        {"v": 2},
        {"hashes": []},
        {"v": 1, "hashes": "x"},
        {"v": 1, "hashes": [["a.py"]]},
        {"v": 1, "hashes": [["a.py", "zz"]]},
        {"v": 1, "hashes": [["a.py", "abc"]]},
        {"v": 1, "hashes": [["../a.py", "82cb9af7"]]},
        {"v": 1, "hashes": [["/a.py", "82cb9af7"]]},
        {"v": 1, "hashes": [["C:/a.py", "82cb9af7"]]},
        {"v": 1, "urls": [["..\\a.py", "x"]]},
        {"v": 1, "urls": [["a.py", 5]]},
        {"v": 1, "deps": [["../x", "latest"]]},
        {"v": 1, "deps": [["x", "bad version"]]},
        {"v": 1, "deps": [["x"]]},
        {"v": 1, "hashes": [[f"f{i}.py", "82cb9af7"] for i in range(400)]},
    ],
)
def test_validate_rejects(doc: object) -> None:
    with pytest.raises(PackageError):
        mp.validate_package_json(doc)


def test_hash_matches() -> None:
    import hashlib

    data = b"hello"
    h = hashlib.sha256(data).hexdigest()
    assert mp.hash_matches(data, h[:8])
    assert mp.hash_matches(data, h.upper()[:8])
    assert not mp.hash_matches(b"hellO", h[:8])


# -- resolve --------------------------------------------------------------------------------
def u(name: str, flavour: str = "6", version: str = "latest") -> str:
    return mp.index_package_url(IDX, name, None if version == "latest" else version, flavour)


def test_resolve_index_package() -> None:
    f = Fetcher({u("aioble"): fixture("aioble-latest.json")})
    plan = mp.resolve(mp.parse_spec("aioble"), fetch_json=f, mpy=6)
    (pkg,) = plan.packages
    assert (pkg.name, pkg.version, pkg.mpy, pkg.source) == ("aioble", "0.6.3", "6", f"index:{IDX}")
    assert pkg.files[0] == mp.PlannedFile(
        "aioble/__init__.mpy", "https://micropython.org/pi/v2/file/82/82cb9af7", "82cb9af7"
    )
    assert f.calls == [u("aioble")]


def test_resolve_unknown_board_uses_py() -> None:
    f = Fetcher({u("unittest", "py"): fixture("unittest-py-latest.json")})
    plan = mp.resolve(mp.parse_spec("unittest"), fetch_json=f, mpy=None)
    assert plan.files[0].path == "unittest/__init__.py"
    assert plan.packages[0].mpy == "py"


def test_resolve_falls_back_to_py_when_flavour_missing() -> None:
    f = Fetcher({u("unittest", "py"): fixture("unittest-py-latest.json")})
    plan = mp.resolve(mp.parse_spec("unittest"), fetch_json=f, mpy=7)
    assert f.calls == [u("unittest", "7"), u("unittest", "py")]
    assert plan.packages[0].mpy == "py"


def test_resolve_missing_package() -> None:
    with pytest.raises(PackageNotFound):
        mp.resolve(mp.parse_spec("nope"), fetch_json=Fetcher({}), mpy=6)


def test_resolve_git_package_with_relative_urls_and_deps() -> None:
    docs = {
        "https://raw.githubusercontent.com/org/repo/v2/pkg/package.json": fixture(
            "git-package.json"
        ),
        u("unittest", "6"): fixture("unittest-6-latest.json"),
    }
    f = Fetcher(docs)
    plan = mp.resolve(mp.parse_spec("github:org/repo/pkg@v2"), fetch_json=f, mpy=6)
    assert [p.name for p in plan.packages] == ["unittest", "pkg"]  # dependencies first
    pkg = plan.packages[1]
    assert pkg.source == "github:org/repo/pkg/package.json@v2"
    assert pkg.version == "v2"
    assert pkg.files == (
        mp.PlannedFile(
            "demo/main.py", "https://raw.githubusercontent.com/org/repo/v2/pkg/code/main.py"
        ),
        mp.PlannedFile(
            "demo/util.py", "https://raw.githubusercontent.com/org/repo/v2/code/util.py"
        ),
    )


def test_resolve_single_file() -> None:
    plan = mp.resolve(mp.parse_spec("github:o/r/dir/tool.py@main"), fetch_json=Fetcher({}))
    assert plan.files == [
        mp.PlannedFile("tool.py", "https://raw.githubusercontent.com/o/r/main/dir/tool.py")
    ]
    assert plan.packages[0].name == "tool"


def test_resolve_refuses_http_and_bad_relative_urls() -> None:
    def doc(urls: list[list[str]]) -> dict[str, Any]:
        return {"https://x.org/p/package.json": {"v": 1, "urls": urls}}

    spec = mp.parse_spec("https://x.org/p")
    for urls in ([["a.py", "http://x.org/a.py"]], [["a.py", "../a.py"]], [["a.py", "sub\\a.py"]]):
        with pytest.raises(PackageError):
            mp.resolve(spec, fetch_json=Fetcher(doc(urls)))
    ok = mp.resolve(spec, fetch_json=Fetcher(doc([["a.py", "src/a.py"]])))
    assert ok.files[0].url == "https://x.org/p/src/a.py"


def test_resolve_cycle_is_walked_once() -> None:
    docs = {
        u("a"): {"v": 1, "hashes": [["a.py", "aaaaaaaa"]], "deps": [["b", "latest"]]},
        u("b"): {"v": 1, "hashes": [["b.py", "bbbbbbbb"]], "deps": [["a", "latest"]]},
    }
    plan = mp.resolve(mp.parse_spec("a"), fetch_json=Fetcher(docs), mpy=6)
    assert [p.name for p in plan.packages] == ["b", "a"]


def test_resolve_shared_dependency_is_taken_once() -> None:
    docs = {
        u("top"): {"v": 1, "hashes": [], "deps": [["l", "latest"], ["r", "latest"]]},
        u("l"): {"v": 1, "deps": [["base", "latest"]]},
        u("r"): {"v": 1, "deps": [["base", "latest"]]},
        u("base"): {"v": 1, "hashes": [["base.py", "cccccccc"]]},
    }
    plan = mp.resolve(mp.parse_spec("top"), fetch_json=Fetcher(docs), mpy=6)
    assert [p.name for p in plan.packages] == ["base", "l", "r", "top"]


def test_resolve_depth_cap() -> None:
    docs = {u(f"p{i}"): {"v": 1, "deps": [[f"p{i + 1}", "latest"]]} for i in range(30)}
    with pytest.raises(PackageError, match="deeper"):
        mp.resolve(mp.parse_spec("p0"), fetch_json=Fetcher(docs), mpy=6)


def test_resolve_package_count_cap() -> None:
    n = mp.MAX_PACKAGES + 5
    docs: dict[str, Any] = {u("root"): {"v": 1, "deps": [[f"d{i}", "latest"] for i in range(n)]}}
    docs.update({u(f"d{i}"): {"v": 1} for i in range(n)})
    with pytest.raises(PackageError, match="too many"):
        mp.resolve(mp.parse_spec("root"), fetch_json=Fetcher(docs), mpy=6)


def test_resolve_same_path_from_two_sources() -> None:
    docs = {
        u("a"): {"v": 1, "hashes": [["x.py", "aaaaaaaa"]], "deps": [["b", "latest"]]},
        u("b"): {"v": 1, "hashes": [["x.py", "bbbbbbbb"]]},
    }
    with pytest.raises(PackageError, match=r"lib/x\.py"):
        mp.resolve(mp.parse_spec("a"), fetch_json=Fetcher(docs), mpy=6)


def test_resolve_malicious_package_json() -> None:
    docs = {u("evil"): {"v": 1, "urls": [["../../outside.py", "https://x.org/a.py"]]}}
    with pytest.raises(PackageError):
        mp.resolve(mp.parse_spec("evil"), fetch_json=Fetcher(docs), mpy=6)


def test_resolve_uses_the_spec_index() -> None:
    other = "https://mirror.example.org/v2"
    spec = mp.PackageSpec("index", name="x", index=other)
    f = Fetcher(
        {mp.index_package_url(other, "x", None, "py"): {"v": 1, "hashes": [["x.py", "aaaaaaaa"]]}}
    )
    plan = mp.resolve(spec, fetch_json=f, index=IDX)
    assert plan.files[0].url == "https://mirror.example.org/v2/file/aa/aaaaaaaa"


# -- records --------------------------------------------------------------------------------
SHA = "a" * 64


def test_records_round_trip_and_replace() -> None:
    raw = [
        {
            "name": "aioble",
            "version": "0.6.3",
            "source": f"index:{IDX}",
            "files": {"aioble/a.mpy": SHA},
            "mpy": "6",
        },
        {"name": "aioble", "version": "0.7", "source": f"index:{IDX}", "files": {}},
    ]
    recs, problems = mp.parse_records(raw)
    assert problems == []
    assert [(r.name, r.version) for r in recs] == [("aioble", "0.7")]
    again, _ = mp.parse_records(mp.records_to_json(recs))
    assert again == recs
    r = mp.PackageRecord("x", "1", f"index:{IDX}", {"x.py": SHA})
    assert mp.with_record(recs, r)[-1] == r
    assert mp.without_record(mp.with_record(recs, r), "x") == recs


def test_records_malicious_entries_are_skipped() -> None:
    good = {"name": "ok", "version": "1", "source": "github:o/r/p", "files": {"ok.py": SHA}}
    raw = [
        {**good, "name": "../x"},
        {**good, "name": "evil", "files": {"../../x.py": SHA}},
        {**good, "name": "evil2", "files": {"/etc/x": SHA}},
        {**good, "name": "evil3", "files": {"C:/x": SHA}},
        {**good, "name": "nohash", "files": {"x.py": "abc"}},
        {**good, "name": "nosrc", "source": 5},
        "string",
        good,
    ]
    recs, problems = mp.parse_records(raw)
    assert [r.name for r in recs] == ["ok"]
    assert len(problems) == 7
    assert mp.parse_records(None) == ([], [])
    assert mp.parse_records("x")[1]


def test_record_spec_pins_version() -> None:
    r = mp.PackageRecord("aioble", "0.6.3", f"index:{IDX}")
    assert r.spec() == mp.PackageSpec("index", name="aioble", version="0.6.3", index=IDX)
    g = mp.PackageRecord("p", "v2", "github:o/r/p/package.json@v2")
    assert g.spec().url == "github:o/r/p/package.json" and g.spec().version == "v2"
    with pytest.raises(PackageError):
        mp.PackageRecord("p", "", "index:http://x.org/v2").spec()


# -- index ----------------------------------------------------------------------------------
def test_parse_and_search_index() -> None:
    index = mp.parse_index(fixture("index.json"))
    assert set(index) == {"aioble", "unittest", "umqtt.simple"}
    assert index["aioble"].flavours == ("6", "py")
    assert index["aioble"].version == "0.6.3"
    assert [e.name for e in mp.search_index(index, "mqtt")] == ["umqtt.simple"]
    assert [e.name for e in mp.search_index(index, "u")] == ["umqtt.simple", "unittest"]
    assert len(mp.search_index(index, "")) == 3
    with pytest.raises(PackageError):
        mp.parse_index({"v": 1, "packages": []})
    with pytest.raises(PackageError):
        mp.parse_index([])


# -- review fixes ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "path",
    [
        "com1 .py",
        "COM1.txt.py",
        "a/Aux .x",
        "COM\u00b9",
        "lpt\u00b2.py",
        "CONIN$",
        "conout$.txt",
        "a\u202eb.py",
        "x\u2066y",
        "nul. ",
        "dir/\u202a/x.py",
    ],
)
def test_more_unsafe_names(path: str) -> None:
    with pytest.raises(PackageError):
        mp.check_target_path(path)


def test_default_names_are_always_valid_record_names() -> None:
    for text in (
        "https://example.org/my%20pkg/_pkg",
        "https://example.org/\u00e9t\u00e9/package.json",
        "github:org/repo/__x__/package.json",
        "https://example.org/..%2f/x.py",
        "https://example.org/-/",
    ):
        spec = mp.parse_spec(text)
        assert mp._NAME.match(mp.default_name(spec)), text
    assert mp.default_name(mp.parse_spec("github:org/repo/pkg")) == "pkg"


def test_nested_404_is_an_error_not_a_silent_fallback() -> None:
    docs = {
        u("top"): {"v": 1, "hashes": [["top.mpy", "aaaaaaaa"]], "deps": [["base", "latest"]]},
        u("top", "py"): {"v": 1, "hashes": [["top.py", "bbbbbbbb"]]},  # no deps: the old fallback
    }
    with pytest.raises(PackageNotFound):
        mp.resolve(mp.parse_spec("top"), fetch_json=Fetcher(docs), mpy=6)


def test_a_dependency_may_exist_only_as_py() -> None:
    docs = {
        u("top"): {"v": 1, "deps": [["base", "latest"]]},
        u("base", "py"): {"v": 1, "hashes": [["base.py", "cccccccc"]]},
    }
    plan = mp.resolve(mp.parse_spec("top"), fetch_json=Fetcher(docs), mpy=6)
    assert [(p.name, p.mpy) for p in plan.packages] == [("base", "py"), ("top", "6")]


def test_pins_replace_latest_for_dependencies() -> None:
    docs = {
        u("top"): {"v": 1, "deps": [["base", "latest"]]},
        u("base", version="1.0.0"): {"v": 1, "hashes": [["base.mpy", "cccccccc"]]},
    }
    plan = mp.resolve(mp.parse_spec("top"), fetch_json=Fetcher(docs), mpy=6, pins={"base": "1.0.0"})
    assert plan.packages[0].name == "base"


def test_paths_that_differ_only_in_case_or_nest_into_a_file() -> None:
    def plan(paths: list[str]) -> None:
        doc = {"v": 1, "hashes": [[p, "aaaaaaaa"] for p in paths]}
        mp.resolve(mp.parse_spec("x"), fetch_json=Fetcher({u("x"): doc}), mpy=6)

    plan(["a.py", "b/c.py"])
    with pytest.raises(PackageError, match="letter case"):
        plan(["Lib.py", "lib.py"])
    with pytest.raises(PackageError, match="also a folder"):
        plan(["a", "a/b.py"])
    with pytest.raises(PackageError, match="also a folder"):
        plan(["A", "a/b.py"])


def test_update_raw_records_keeps_what_it_does_not_own() -> None:
    odd = {"name": "x y", "files": 1}
    keep = {"name": "keep", "version": "1", "source": "s", "files": {}, "future": True}
    old = {"name": "a", "version": "1", "source": "s", "files": {}, "extra": [1]}
    raw: list[Any] = [odd, old, "text", keep]
    new = mp.PackageRecord("a", "2", "s", {"a.py": "a" * 64})
    new_b = mp.PackageRecord("b", "1", "s")
    out = mp.update_raw_records(raw, {"a": new, "b": new_b})
    assert out[0] is odd and out[2] == "text" and out[3] is keep
    assert out[1]["version"] == "2" and out[1]["extra"] == [1]
    assert out[4]["name"] == "b"
    assert mp.update_raw_records(raw, {"a": None}) == [odd, "text", keep]
