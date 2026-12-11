"""The coverage provider (``services/review/coverage.py``): finding the report, marks and
badges on real files, staleness, caching, links, settings and the registration."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from untitled3000.core.diffdoc import from_texts
from untitled3000.core.review.annotations import DiffFacts, facts_of, merge
from untitled3000.core.settings import Settings, parse_settings_object
from untitled3000.services.review import ProviderRegistry, run_provider
from untitled3000.services.review import coverage as svc
from untitled3000.services.review.coverage import CoverageProvider, CoverageSettings, settings_of

FIXTURES = Path(__file__).parent.parent.parent / "fixtures" / "coverage"
OLD = "\n".join(f"line{i}" for i in range(1, 17)) + "\n"
# the fixture report: lines 11 and 16 of shop/cart.py are missing, 4 6 7 8 10 12 15 ran
NEW = OLD.replace("line10\nline11\nline12", "NEW10\nNEW11\nNEW12").replace("line16", "NEW16")
CART = "shop/cart.py"


class Project:
    """A project folder with a changed ``shop/cart.py`` and a provider reading it."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.file = root / "shop" / "cart.py"
        self.file.parent.mkdir(parents=True)
        self.file.write_text(NEW, encoding="utf-8", newline="")
        self.provider = CoverageProvider(lambda p: root if p is not None else None)

    def facts(self, path: str = CART, **kw: Any) -> DiffFacts:
        worktree = kw.pop("worktree", self.file)
        new = kw.pop("new", NEW)
        return facts_of(
            from_texts(OLD, new),
            path=path,
            kind="working",
            worktree=worktree,
            old_text=OLD,
            new_text=new,
            **kw,
        )

    def report(self, rel: str = "coverage.json", source: str = "coverage.json") -> Path:
        target = self.root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes((FIXTURES / source).read_bytes())
        return target

    def run(self, f: DiffFacts | None = None) -> Any:
        f = f or self.facts()
        return asyncio.run(run_provider(self.provider, f))


@pytest.fixture
def proj(tmp_path: Path) -> Project:
    return Project(tmp_path / "demo")


@pytest.fixture(autouse=True)
def tests_ran_before_the_file(monkeypatch: pytest.MonkeyPatch) -> None:
    """The fixture reports are older than a file made now: tests that do not care about
    staleness say the file was saved before the tests started."""
    monkeypatch.setattr(svc, "started_of", lambda *_a: time.time() + 3600)


def marks_of(result: Any, f: DiffFacts) -> list[tuple[int, int, str]]:
    return [
        (m.first, m.last, m.kind)
        for h in merge([("coverage", result)], 99, f.hunks)
        for m in h.marks
    ]


def test_marks_and_the_badge_of_the_changed_lines_no_test_ran(proj: Project) -> None:
    proj.report()
    f = proj.facts()
    result = proj.run(f)
    assert marks_of(result, f) == [(11, 11, "uncovered"), (16, 16, "uncovered")]
    (badge,) = [b for a in result for b in a.badges]
    # changed: 10 11 12 16 (the report lists all four); missing 11 16
    assert badge.text == "2 of 4 changed lines not covered" and badge.kind == "coverage"


def test_the_xml_report_gives_the_same(proj: Project) -> None:
    proj.report("coverage.xml", "coverage.xml")
    f = proj.facts()
    assert marks_of(proj.run(f), f) == [(11, 11, "uncovered"), (16, 16, "uncovered")]


def test_nothing_without_a_report_and_the_file_is_never_read(
    proj: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def boom(_f: DiffFacts) -> bool:
        raise AssertionError("the file was read")

    monkeypatch.setattr(svc, "new_side_is_file", boom)
    assert proj.run() == ()


def test_nothing_when_the_diff_does_not_show_the_file(proj: Project) -> None:
    proj.report()
    assert proj.run(proj.facts(new=NEW.replace("NEW12", "other"))) == ()  # not the file on disk
    assert proj.run(proj.facts(worktree=None)) == ()
    f = proj.facts()
    assert (
        proj.run(
            facts_of(
                from_texts(OLD, NEW),
                path=CART,
                kind="commit",
                worktree=proj.file,
                old_text=OLD,
                new_text=None,
            )
        )
        == ()
    )
    assert marks_of(proj.run(f), f)  # still there for the file itself


def test_a_hunks_only_document_says_nothing(proj: Project) -> None:
    proj.report()
    f = proj.facts()
    from dataclasses import replace

    assert proj.run(replace(f, complete=False)) == ()


def test_the_report_of_a_run_beats_an_older_one_and_loses_to_a_newer_one(proj: Project) -> None:
    root_report = proj.report()
    run_report = proj.report(".untitled/local/coverage/coverage.json")
    # the run's report says nothing was missing: the file is "covered"
    doc = json.loads(run_report.read_bytes())
    doc["files"] = {"shop\\cart.py": {"executed_lines": [10, 11, 12, 16], "missing_lines": []}}
    run_report.write_text(json.dumps(doc), encoding="utf-8")
    now = time.time()
    os.utime(root_report, (now - 100, now - 100))
    os.utime(run_report, (now, now))
    f = proj.facts()
    assert proj.run(f) == ()  # the newer one, all covered
    os.utime(root_report, (now + 50, now + 50))
    assert marks_of(proj.run(f), f) == [(11, 11, "uncovered"), (16, 16, "uncovered")]


def test_the_setting_names_the_report_relative_to_the_project_or_absolute(
    proj: Project, tmp_path: Path
) -> None:
    proj.report("reports/cov.json")
    f = proj.facts()
    assert proj.run(f) == ()  # not a standard place
    proj.provider.settings = CoverageSettings("reports/cov.json")
    assert marks_of(proj.run(f), f)
    outside = tmp_path / "elsewhere.json"
    outside.write_bytes((FIXTURES / "coverage.json").read_bytes())
    proj.provider.settings = CoverageSettings(str(outside))
    assert marks_of(proj.run(f), f)
    # a name that does not exist falls back to the standard places
    proj.provider.settings = CoverageSettings("nope.json")
    assert proj.run(f) == ()
    proj.report()
    assert marks_of(proj.run(f), f)


def link_dir(link: Path, target: Path) -> None:
    """A symbolic link, or on Windows (no privilege) a junction; skips the test if neither."""
    try:
        os.symlink(target, link, target_is_directory=True)
    except OSError, NotImplementedError:
        if sys.platform != "win32":
            pytest.skip("no symbolic links here")
        done = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)], capture_output=True, check=False
        )
        if done.returncode != 0:
            pytest.skip("no junctions here")


def test_a_report_that_is_a_link_is_not_followed(proj: Project, tmp_path: Path) -> None:
    secret = tmp_path / "secret.json"
    secret.write_bytes((FIXTURES / "coverage.json").read_bytes())
    try:
        os.symlink(secret, proj.root / "coverage.json")
    except OSError, NotImplementedError:
        pytest.skip("no symbolic links here")
    assert proj.run() == ()


def test_a_report_behind_a_linked_folder_is_not_followed(proj: Project, tmp_path: Path) -> None:
    other = tmp_path / "other"
    (other / "coverage").mkdir(parents=True)
    (other / "coverage" / "coverage.json").write_bytes((FIXTURES / "coverage.json").read_bytes())
    (proj.root / ".untitled").mkdir()
    link_dir(proj.root / ".untitled" / "local", other)
    assert (proj.root / ".untitled" / "local" / "coverage" / "coverage.json").is_file()
    assert proj.run() == ()
    # a named report behind a linked folder is the user's own choice (machine scope setting)


def test_a_report_that_is_not_a_regular_file_is_left_alone(proj: Project) -> None:
    (proj.root / "coverage.json").mkdir()
    assert proj.run() == ()


def make(proj: Project, rel: str) -> DiffFacts:
    path = proj.root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(NEW, encoding="utf-8", newline="")
    return proj.facts(rel, worktree=path)


def test_a_file_that_is_not_in_the_report_where_the_report_looks(proj: Project) -> None:
    proj.report()  # lists shop/cart.py and shop/__init__.py
    (a,) = proj.run(make(proj, "shop/new.py"))
    assert a.hunk == 0 and a.badges[0].text == "not in the coverage data" and not a.marks
    assert "why" not in a.badges[0].tooltip and "no test imported" not in a.badges[0].tooltip


def test_no_badge_where_reports_normally_do_not_look_or_for_tests(proj: Project) -> None:
    proj.report()
    assert proj.run(make(proj, "scripts/tool.py")) == ()  # no file of the report is in scripts/
    assert proj.run(make(proj, "manage.py")) == ()  # nor in the root
    for rel in ("shop/test_new.py", "shop/new_test.py", "shop/conftest.py", "shop/tests/x.py"):
        assert proj.run(make(proj, rel)) == ()
    assert proj.run(make(proj, "shop/notes.txt")) == ()  # only a Python file


def test_a_file_of_the_root_has_a_badge_when_the_report_lists_a_root_file(proj: Project) -> None:
    doc = {"files": {"setup.py": {"executed_lines": [1], "missing_lines": []}}}
    (proj.root / "coverage.json").write_text(json.dumps(doc), encoding="utf-8")
    assert proj.run(make(proj, "manage.py"))[0].badges[0].text == "not in the coverage data"
    assert proj.run(make(proj, "shop/new.py")) == ()


def test_a_report_with_two_files_of_the_name_gives_no_answer(proj: Project) -> None:
    doc = {
        "files": {
            "/a/shop/cart.py": {"executed_lines": [], "missing_lines": [11]},
            "/b/shop/cart.py": {"executed_lines": [], "missing_lines": [12]},
        }
    }
    (proj.root / "coverage.json").write_text(json.dumps(doc), encoding="utf-8")
    assert proj.run() == ()  # not even "not in the coverage data"


def test_a_linux_report_of_a_docker_project(proj: Project) -> None:
    text = (
        (FIXTURES / "coverage.json").read_text(encoding="utf-8").replace("shop\\\\", "/app/shop/")
    )
    (proj.root / "coverage.json").write_text(text, encoding="utf-8")
    f = proj.facts()
    # nothing vouches for "/app" yet: the project has no other file the report lists
    assert proj.run(f) == ()
    (proj.root / "shop" / "__init__.py").write_text("", encoding="utf-8")
    assert marks_of(proj.run(f), f) == [(11, 11, "uncovered"), (16, 16, "uncovered")]


def test_garbage_in_the_report_says_nothing(proj: Project) -> None:
    (proj.root / "coverage.json").write_bytes(b"\xff\x00 not json {")
    assert proj.run() == ()
    (proj.root / "coverage.xml").write_bytes(b'<!DOCTYPE x [<!ENTITY a "b">]><coverage/>')
    assert proj.run() == ()


# -- stale ---------------------------------------------------------------------------------------
def test_a_file_saved_after_the_tests_started_is_stale(
    proj: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.undo()  # the real started_of
    report = proj.report(".untitled/local/coverage/coverage.json")
    info = report.with_name("run.json")
    f = proj.facts()
    mtime = proj.file.stat().st_mtime
    info.write_text(json.dumps({"started": mtime + 10}), encoding="utf-8")
    result = proj.run(f)
    assert {k for _, _, k in marks_of(result, f)} == {"uncovered"}
    assert "older" not in result[0].badges[0].text
    info.write_text(json.dumps({"started": mtime - 10}), encoding="utf-8")
    result = proj.run(f)
    assert {k for _, _, k in marks_of(result, f)} == {"uncovered-stale"}
    assert result[0].badges[0].text == "2 of 4 not covered, data older than file"


def test_a_naive_time_stamp_is_not_used_but_one_with_a_zone_is(
    proj: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.undo()
    report = proj.report()  # meta.timestamp is naive local time: ignored
    f = proj.facts()
    now = time.time()
    os.utime(proj.file, (now - 100, now - 100))
    os.utime(report, (now, now))  # the modification time, after the file
    assert {k for _, _, k in marks_of(proj.run(f), f)} == {"uncovered"}
    os.utime(report, (now - 500, now - 500))
    assert {k for _, _, k in marks_of(proj.run(f), f)} == {"uncovered-stale"}
    # with a zone the stamp counts, whatever the modification time says
    doc = json.loads(report.read_bytes())
    doc["meta"]["timestamp"] = "2001-01-01T00:00:00+00:00"
    report.write_text(json.dumps(doc), encoding="utf-8")
    os.utime(report, (now + 500, now + 500))
    assert {k for _, _, k in marks_of(proj.run(f), f)} == {"uncovered-stale"}
    doc["meta"]["timestamp"] = "2150-01-01T00:00:00+00:00"
    report.write_text(json.dumps(doc), encoding="utf-8")
    os.utime(report, (now - 500, now - 500))
    assert {k for _, _, k in marks_of(proj.run(f), f)} == {"uncovered"}


def test_run_json_counts_only_next_to_the_editors_own_report(
    proj: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.undo()
    report = proj.report()
    now = time.time()
    os.utime(proj.file, (now - 100, now - 100))
    os.utime(report, (now, now))  # not stale by the report's modification time
    # a run.json beside a report of the project root is somebody else's file
    report.with_name("run.json").write_text(json.dumps({"started": now - 1000}), encoding="utf-8")
    f = proj.facts()
    assert {k for _, _, k in marks_of(proj.run(f), f)} == {"uncovered"}


@pytest.mark.parametrize(
    "bad",
    ['{"started": "x"}', '{"started": true}', "[1]", "{", '{"started": 1e999}', '{"started": -5}'],
)
def test_a_bad_run_json_is_ignored(
    proj: Project, bad: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.undo()
    report = proj.report(".untitled/local/coverage/coverage.json")
    report.with_name("run.json").write_text(bad, encoding="utf-8")
    now = time.time()
    os.utime(report, (now, now))
    os.utime(proj.file, (now - 100, now - 100))
    doc = json.loads(report.read_bytes())
    doc["meta"]["timestamp"] = "nonsense"
    report.write_text(json.dumps(doc), encoding="utf-8")
    os.utime(report, (now, now))
    f = proj.facts()
    assert {k for _, _, k in marks_of(proj.run(f), f)} == {"uncovered"}


# -- cache ---------------------------------------------------------------------------------------
def test_a_report_is_parsed_again_only_when_it_changed(proj: Project) -> None:
    report = proj.report()
    proj.run()
    proj.run()
    assert proj.provider.reports.parses == 1
    st = report.stat()
    report.write_bytes(report.read_bytes() + b" ")  # another size
    os.utime(report, ns=(st.st_atime_ns, st.st_mtime_ns))
    proj.run()
    assert proj.provider.reports.parses == 2


def test_the_cache_keeps_two_reports(proj: Project) -> None:
    reports = svc._Reports(svc.CACHE_SIZE)  # pyright: ignore[reportPrivateUsage]
    assert svc.CACHE_SIZE == 2
    for i in range(4):
        p = proj.report(f"r{i}.json")
        reports.get(p, p.stat())
    assert len(reports._data) == 2  # pyright: ignore[reportPrivateUsage]


def test_several_tabs_asking_at_once_wait_for_one_parse(proj: Project) -> None:
    import threading

    path = proj.report()
    reports = svc._Reports(2)  # pyright: ignore[reportPrivateUsage]
    start = threading.Barrier(6)
    got: list[tuple[Any, bool]] = []

    def ask() -> None:
        start.wait()
        got.append(reports.get(path, path.stat()))

    threads = [threading.Thread(target=ask) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert reports.parses == 1 and len(got) == 6
    assert sum(1 for _, parsed in got if parsed) == 1
    assert len({id(r) for r, _ in got}) == 1


def test_a_report_over_the_size_cap_is_not_read(
    proj: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    from untitled3000.core.review import coverage as cov

    proj.report()
    monkeypatch.setattr(cov, "MAX_BYTES", 100)
    assert proj.run() == ()


# -- settings and registration -------------------------------------------------------------------
def test_settings_snapshot() -> None:
    s = Settings()
    s.set_layer("default", parse_settings_object({}))
    assert settings_of(s.get) == CoverageSettings("")
    s.set_layer("user", parse_settings_object({"review": {"coverage_file": " out/c.xml "}}))
    assert settings_of(s.get) == CoverageSettings("out/c.xml")
    s.set_layer("user", parse_settings_object({"review": {"coverage_file": 5}}))
    assert settings_of(s.get) == CoverageSettings("")


def test_the_setting_has_machine_scope_and_an_empty_default() -> None:
    import re

    from untitled3000.core.settings_scope import is_machine_key

    assert is_machine_key("review.coverage_file")
    text = (Path(svc.__file__).parents[2] / "data" / "default_settings.jsonc").read_text(
        encoding="utf-8"
    )
    assert re.search(r'"coverage_file":\s*"",', text)


class FakeWatcher:
    def __init__(self) -> None:
        self.files: list[Path] = []
        self.dropped: list[Path] = []

    def watch_file(self, path: Path) -> None:
        self.files.append(path)

    def unwatch_file(self, path: Path) -> None:
        self.dropped.append(path)


class FakeState:
    def __init__(self, roots: list[Path]) -> None:
        self.roots = roots

    def open_root(self, worktree: Path | None) -> Path | None:
        for r in self.roots:
            if worktree is not None and r in (worktree, *worktree.parents):
                return r
        return None


class FakeIndex:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.listeners: list[Any] = []


class FakeApp:
    def __init__(self, roots: list[Path] | None = None) -> None:
        self.settings = Settings()
        self.settings.set_layer("default", parse_settings_object({}))
        self.watcher = FakeWatcher()
        self.review_state = FakeState(roots or [])
        self._review_providers: ProviderRegistry | None = None
        self.indexes: dict[str, FakeIndex] = {}
        self.index_listeners: list[Any] = []


class Ev:
    def __init__(self, path: Path) -> None:
        self.path = path


def installed(app: FakeApp) -> tuple[ProviderRegistry, CoverageProvider]:
    from untitled3000.ui.review_assist import install_coverage

    reg = app._review_providers = ProviderRegistry()
    install_coverage(app, reg)
    provider = reg.get("coverage")
    assert isinstance(provider, CoverageProvider)
    return reg, provider


def test_install_registers_order_70_and_watches_nothing_without_a_setting(tmp_path: Path) -> None:
    app = FakeApp([tmp_path / "demo"])
    reg, provider = installed(app)
    assert provider.id == "coverage" and [p.id for p in reg.providers()] == ["coverage"]
    assert app.watcher.files == [] and provider.watched is None
    seen: list[str | None] = []
    reg.subscribe(seen.append)
    app.settings.set_layer("user", parse_settings_object({"editor": {"font_size": 20}}))
    assert seen == [] and app.watcher.files == []
    app.settings.set_layer("user", parse_settings_object({"review": {"coverage_file": "x.json"}}))
    assert seen == ["coverage"] and provider.settings.file == "x.json"
    assert app.watcher.files == []  # relative: inside the project


def test_a_project_reports_arrive_through_its_tree_events_and_nothing_is_watched(
    tmp_path: Path,
) -> None:
    root = tmp_path / "demo"
    app = FakeApp([root])
    old = app.indexes["a"] = FakeIndex(root)  # a project that is open already
    reg, _provider = installed(app)
    new = FakeIndex(tmp_path / "other")  # one made later
    app.index_listeners[0](new.root, new)
    seen: list[str | None] = []
    reg.subscribe(seen.append)
    old.listeners[0](Ev(root / "coverage.xml"))
    assert seen == ["coverage"]
    old.listeners[0](Ev(root / "coverage.json"))
    old.listeners[0](Ev(root / "src" / "coverage.json"))  # not the project's root
    old.listeners[0](Ev(root / "other.json"))
    assert seen == ["coverage", "coverage"]
    new.listeners[0](Ev(new.root / "coverage.json"))
    assert seen == ["coverage"] * 3
    assert app.watcher.files == []


def test_a_report_outside_every_project_is_watched_one_at_a_time(tmp_path: Path) -> None:
    from untitled3000.ui.review_assist import coverage_disk_event

    app = FakeApp([tmp_path / "demo"])
    reg, provider = installed(app)
    seen: list[str | None] = []
    reg.subscribe(seen.append)
    one, two = tmp_path / "elsewhere" / "a.json", tmp_path / "elsewhere" / "b.json"
    app.settings.set_layer("user", parse_settings_object({"review": {"coverage_file": str(one)}}))
    assert app.watcher.files == [one] and app.watcher.dropped == []
    coverage_disk_event(app, one)
    coverage_disk_event(app, two)
    assert seen == ["coverage", "coverage"]  # the setting's change, then the event
    app.settings.set_layer("user", parse_settings_object({"review": {"coverage_file": str(two)}}))
    assert app.watcher.files == [one, two] and app.watcher.dropped == [one]
    inside = tmp_path / "demo" / "out" / "c.json"  # inside a project: no watch of its own
    app.settings.set_layer(
        "user", parse_settings_object({"review": {"coverage_file": str(inside)}})
    )
    assert app.watcher.dropped == [one, two] and provider.watched is None
    app.settings.set_layer("user", parse_settings_object({}))
    assert app.watcher.files == [one, two]


def test_a_disk_event_before_the_first_diff_tab_does_nothing(tmp_path: Path) -> None:
    from untitled3000.ui.review_assist import coverage_disk_event

    coverage_disk_event(FakeApp(), tmp_path / "coverage.json")
