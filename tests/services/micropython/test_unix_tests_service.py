"""services/micropython/unix_tests: test discovery, the tools folder (unittest fetched with a
fake package site), the docker route against the fake docker, cancel, problems. No Docker, no
network, no real MicroPython."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

import pytest
from tests.fake_docker import read_lines
from tests.fake_mip_site import FakeSite

from untitled3000.core import mpy_unittest as ut
from untitled3000.core.mpy_unix import DEFAULT_IMAGE
from untitled3000.services.docker import DockerCli
from untitled3000.services.micropython import unix_tests as svc
from untitled3000.services.micropython.config import settings_from
from untitled3000.services.micropython.mip import Mip

FAKE = Path(__file__).resolve().parents[2] / "fake_docker.py"
RECORDED = (
    Path(__file__).resolve().parents[1].parent / "fixtures/mpy_unix/run_output.txt"
).read_text(encoding="utf-8")


@pytest.fixture
def project(tmp_path: Path) -> Path:
    root = tmp_path / "demo"
    (root / "tests" / "sub").mkdir(parents=True)
    for name in ("tests/test_a.py", "tests/test_b.py", "tests/sub/test_c.py", "tests/helper.py"):
        (root / name).write_text("X = 1\n", encoding="utf-8")
    return root


def fake_docker(
    tmp_path: Path, responses: dict[str, Any], matches: list[Any]
) -> tuple[DockerCli, Path]:
    state = tmp_path / "docker-state.json"
    calls = tmp_path / "calls.jsonl"
    state.write_text(
        json.dumps({"responses": responses, "matches": matches, "calls": str(calls)}),
        encoding="utf-8",
    )
    return DockerCli(tmp_path, docker=[sys.executable, str(FAKE), str(state)]), calls


def site() -> FakeSite:
    s = FakeSite()
    s.add_index(["unittest"])
    s.add_package("unittest", {"unittest/__init__.py": b"# unittest\n"}, flavour="py")
    return s


def test_discover_matches_the_glob_inside_the_project(project: Path, tmp_path: Path) -> None:
    got = svc.discover(project, "tests/test_*.py")
    assert [p.name for p in got] == ["test_a.py", "test_b.py"]
    assert [p.name for p in svc.discover(project, "tests/**/test_*.py")] == [
        "test_c.py",  # sorted by path: tests/sub/ comes first
        "test_a.py",
        "test_b.py",
    ]
    for bad in ("../x/*.py", "/etc/*.py", ""):
        with pytest.raises(svc.UnixTestError):
            svc.discover(project, bad)
    with pytest.raises(svc.UnixTestError, match="no test files"):
        svc.discover(project, "nothing/*.py")


def test_tools_folder_downloads_unittest_once(tmp_path: Path) -> None:
    tools = tmp_path / "tools"
    fake = site()
    said: list[str] = []

    async def go() -> tuple[bool, bool]:
        mip = Mip(http=fake)
        a = await svc.prepare_tools(mip, tools, say=said.append)
        n = len(fake.requests)
        b = await svc.prepare_tools(mip, tools, say=said.append)
        assert len(fake.requests) == n  # the second time nothing is fetched
        return a, b

    assert asyncio.run(go()) == (True, False)
    assert (tools / "lib" / "unittest" / "__init__.py").read_bytes() == b"# unittest\n"
    assert (tools / "unix_runner.py").read_bytes() == svc.runner_source()
    assert any("Downloading unittest" in s for s in said)
    assert all(u.startswith("https://") for u in fake.requests)


def test_download_failure_is_a_readable_error(tmp_path: Path) -> None:
    empty = FakeSite()
    with pytest.raises(svc.UnixTestError, match="unittest could not be downloaded"):
        asyncio.run(svc.prepare_tools(Mip(http=empty), tmp_path / "t"))


def request(project: Path, cli: DockerCli, tools: Path, **kw: Any) -> svc.Request:
    files = tuple(svc.discover(project, "tests/test_*.py"))
    return svc.Request(
        project, project, files, "docker", DEFAULT_IMAGE, "micropython", cli, tools, **kw
    )


def test_docker_run_streams_results_and_never_pulls(project: Path, tmp_path: Path) -> None:
    lines = RECORDED.splitlines()
    cli, calls = fake_docker(
        tmp_path,
        {f"image inspect --format {{{{.Id}}}} {DEFAULT_IMAGE}": {"stdout": "sha256:1\n"}},
        [{"contains": "--entrypoint micropython", "lines": lines, "rc": 1}],
    )
    seen: list[ut.ParsedLine] = []
    report = asyncio.run(svc.run_tests(request(project, cli, tmp_path / "tools"), seen.append))
    assert report.exit_code == 1 and report.summary is not None and not report.ok
    assert [r.outcome for r in report.results][:2] == ["passed", "failed"]
    # the failing frame is mapped from /proj back to the project
    assert report.results[1].path == project / "tests" / "test_math.py"
    assert [p.kind for p in seen].count("result") == 5
    keys = [" ".join(json.loads(x)["args"]) for x in read_lines(calls)]
    run = next(k for k in keys if k.startswith("run "))
    assert "--network none" in run and "--name u3k-mpy-" in run and "readonly" in run
    assert not any(k.startswith("pull") for k in keys)
    assert keys[-1].startswith("kill u3k-mpy-")  # the container is made sure to be gone


def test_missing_image_raises_instead_of_pulling(project: Path, tmp_path: Path) -> None:
    cli, calls = fake_docker(
        tmp_path,
        {
            f"image inspect --format {{{{.Id}}}} {DEFAULT_IMAGE}": {
                "rc": 1,
                "stderr": "Error response from daemon: No such image: x\n",
            }
        },
        [],
    )
    with pytest.raises(svc.ImageMissing) as e:
        asyncio.run(svc.run_tests(request(project, cli, tmp_path / "t"), lambda _l: None))
    assert e.value.image == DEFAULT_IMAGE
    assert not any(
        " ".join(json.loads(x)["args"]).startswith(("run", "pull")) for x in read_lines(calls)
    )


def test_engine_down_is_not_mistaken_for_a_missing_image(project: Path, tmp_path: Path) -> None:
    cli, _ = fake_docker(
        tmp_path,
        {
            f"image inspect --format {{{{.Id}}}} {DEFAULT_IMAGE}": {
                "rc": 1,
                "stderr": "Cannot connect to the Docker daemon at npipe\n",
            }
        },
        [],
    )
    with pytest.raises(svc.UnixTestError, match="Cannot connect"):
        asyncio.run(svc.image_present(cli, DEFAULT_IMAGE))


def test_pull_streams_progress(tmp_path: Path) -> None:
    cli, _ = fake_docker(tmp_path, {"pull img": {"lines": ["layer 1", "done"]}}, [])
    got: list[str] = []
    asyncio.run(svc.pull_image(cli, "img", got.append))
    assert got == ["layer 1", "done"]


def test_cancelling_kills_the_container(project: Path, tmp_path: Path) -> None:
    cli, calls = fake_docker(
        tmp_path,
        {f"image inspect --format {{{{.Id}}}} {DEFAULT_IMAGE}": {"stdout": "x\n"}},
        [
            {
                "contains": "--entrypoint micropython",
                "lines": ["tick"],
                "forever": True,
                "delay": 0.02,
            }
        ],
    )

    async def go() -> None:
        got: list[ut.ParsedLine] = []
        task = asyncio.ensure_future(
            svc.run_tests(request(project, cli, tmp_path / "t"), got.append)
        )
        for _ in range(200):
            if got:
                break
            await asyncio.sleep(0.05)
        assert got
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(go())
    keys = [" ".join(json.loads(x)["args"]) for x in read_lines(calls)]
    assert keys[-1].startswith("kill u3k-mpy-")


def test_command_runner_needs_the_program(project: Path, tmp_path: Path) -> None:
    req = svc.Request(
        project,
        project,
        (project / "tests" / "test_a.py",),
        "command",
        "",
        "no-such-micropython-xyz",
    )
    with pytest.raises(svc.UnixTestError, match="was not found"):
        asyncio.run(svc.run_tests(req, lambda _l: None))


def test_problems_have_the_failing_line(tmp_path: Path) -> None:
    f = tmp_path / "test_x.py"
    f.write_text("import unittest\n\n    self.fail()\n", encoding="utf-8")
    r = ut.MpyTestResult("test_x.T.t", str(f), 3, ut.FAILED, "AssertionError: x", path=f)
    ok = ut.MpyTestResult("test_x.T.u", str(f), 0, ut.PASSED, path=f)
    gone = ut.MpyTestResult("m.T.v", "/c/x.py", 4, ut.ERROR, "boom")  # no local file: no row
    out = svc.problems_for([r, ok, gone])
    (diag,) = out[f]
    assert tuple(diag.range.start) == (2, 4) and tuple(diag.range.end) == (2, 15)
    assert diag.message == "test_x.T.t: AssertionError: x" and diag.server == svc.PROBLEMS_SERVER
    assert list(out) == [f]


def test_junit_file_is_written_under_untitled_local(project: Path) -> None:
    path = svc.write_junit(project, ut.parse_output(RECORDED).results)
    assert path == project / ".untitled" / "local" / "mpy-tests.xml"
    assert path.read_bytes().startswith(b"<?xml")


def test_machine_settings_do_not_come_from_the_project_object() -> None:
    st = settings_from(
        lambda _k, d: d,
        {
            "unix_command": "evil",
            "unix_runner": "command",
            "unix_image": "x",
            "test_glob": "t/*.py",
        },
    )
    assert st.unix_command == "micropython" and st.unix_runner == "docker"
    assert st.unix_image == DEFAULT_IMAGE and st.test_glob == "t/*.py"
