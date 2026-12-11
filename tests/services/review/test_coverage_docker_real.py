"""Opt-in test of the coverage run in a container on the **real** Docker engine
(``U3K_TEST_DOCKER=1``, marker ``docker_integration``; the Linux CI job sets it): a small
project is built and run under a unique compose project name (``u3k-test-<random>``) and removed
afterwards. A run in a one-off container and in the running one, the report with names relative
to the project, and a cancel that really ends the tests (and the one-off container) inside the
container. Never touches other containers or images."""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import time
from collections.abc import Coroutine, Iterator
from pathlib import Path
from typing import Any

import pytest

from untitled3000.core import project_state
from untitled3000.core.review import coverage as core_coverage
from untitled3000.services.docker import DockerCli
from untitled3000.services.review import coverage_docker as cd
from untitled3000.services.review import coverage_run as cr

pytestmark = pytest.mark.docker_integration

WIPE = "rm -rf /work/* /work/.[!.]* 2>/dev/null; true"
SLOW = (
    "import time\n\n\ndef test_slow():\n"
    "    while True:\n"
    "        with open('/work/beat.txt', 'a') as f:\n"
    "            f.write('x')\n"
    "        time.sleep(0.1)\n"
)
#: lists the processes of the container whose command line has the word (the word is split so
#: that this program's own command line does not match)
FIND = (
    "import os;w=b'test_'+b'slow';"
    "print(len([p for p in os.listdir('/proc') if p.isdigit() and "
    "w in open('/proc/'+p+'/cmdline','rb').read()]))"
)


def _opt_in() -> None:
    if os.environ.get("U3K_TEST_DOCKER") != "1":
        pytest.skip("set U3K_TEST_DOCKER=1 to run on the real engine")


def run[T](coro: Coroutine[Any, Any, T]) -> T:
    return asyncio.run(asyncio.wait_for(coro, 900))


class Project:
    def __init__(self, root: Path, name: str) -> None:
        self.root, self.name = root, name
        self.cli = DockerCli(root, env={"COMPOSE_PROJECT_NAME": name})
        self.out = project_state.local_dir(root) / cr.SUBDIR

    def go(
        self, command: str, *, stop_after: float | None = None, mode: str = "auto"
    ) -> cr.Outcome:
        async def main() -> cr.Outcome:
            settings = cd.DockerSettings(run_mode=mode, test_command=command)
            target = await cd.resolve_docker_target(self.root, [], settings)
            self.out.mkdir(parents=True, exist_ok=True)
            stop = asyncio.Event()
            if stop_after is not None:
                asyncio.get_running_loop().call_later(stop_after, stop.set)
            return await cr.run_coverage(target, self.out, [], emit=lambda _c, _t: None, stop=stop)

        return run(main())

    def beat(self) -> Path:
        return self.root / "beat.txt"

    def in_container(self, *args: str) -> str:
        out = run(self.cli.compose("exec", "-T", "py", *args, timeout=60))
        return out.stdout.decode().strip()  # pyright: ignore[reportAttributeAccessIssue]


@pytest.fixture
def project(tmp_path: Path) -> Iterator[Project]:
    _opt_in()
    root = tmp_path / "demo"
    (root / "tests").mkdir(parents=True)
    (root / ".untitled").mkdir()
    (root / "Dockerfile").write_text(
        "FROM python:3.12-alpine\nRUN pip install --no-cache-dir coverage pytest\n",
        encoding="utf-8",
    )
    (root / "compose.yaml").write_text(
        "services:\n  py:\n    build: .\n    command: sleep 3600\n"
        "    volumes: ['.:/work']\n    working_dir: /work\n",
        encoding="utf-8",
    )
    (root / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (root / "tests" / "test_ok.py").write_text(
        "import sys\nsys.path.insert(0, '/work')\nimport app\n\n\n"
        "def test_ok():\n    assert app.add(1, 2) == 3\n",
        encoding="utf-8",
    )
    (root / "tests" / "test_slow.py").write_text(SLOW, encoding="utf-8")
    name = f"u3k-test-{secrets.token_hex(4)}"
    (root / ".untitled" / "project.json").write_text(
        json.dumps({"docker": {"service": "py", "project_name": name}}), encoding="utf-8"
    )
    p = Project(root, name)
    info = run(p.cli.detect())
    if not info.ok:
        pytest.skip(f"Docker is not usable here: {info.problem}")
    try:
        run(p.cli.compose("build", timeout=600))
        yield p
    finally:
        # root-owned files of the container stay in the bind mount: empty it from inside
        run(
            p.cli.compose(
                "run", "--rm", "--no-deps", "-T", "py", "sh", "-c", WIPE, timeout=120, check=False
            )
        )
        run(
            p.cli.compose(
                "down", "--rmi", "local", "-v", "--remove-orphans", timeout=180, check=False
            )
        )


def _one_off_containers(p: Project) -> str:
    out = run(p.cli.run(["ps", "-a", "--filter", "name=u3k-cov-", "--format", "{{.Names}}"]))
    return out.stdout.decode().strip()  # pyright: ignore[reportAttributeAccessIssue]


def _report_is_relative(p: Project) -> None:
    report = core_coverage.parse_json((p.out / cr.REPORT).read_bytes())
    assert report is not None
    status, _data = core_coverage.lookup(report, "app.py", str(p.root))
    assert status == "found", list(report.files)


def test_run_and_cancel_in_a_one_off_container_and_in_the_running_one(project: Project) -> None:
    p = project
    # 1. the service is down: one-off containers (compose run --rm --no-deps), removed again
    out = p.go("pytest -q tests/test_ok.py")
    assert out == cr.Outcome("report", tests_ok=True), out
    _report_is_relative(p)
    assert _one_off_containers(p) == ""

    out = p.go("pytest -q tests/test_slow.py", stop_after=15.0)
    assert out.kind == "cancelled"
    assert _one_off_containers(p) == ""  # removed by its name
    time.sleep(0.5)
    size = p.beat().stat().st_size
    time.sleep(1.0)
    assert p.beat().stat().st_size == size  # nothing keeps writing

    # 2. the service runs: docker exec into it
    run(p.cli.compose("up", "-d", "py", timeout=120))
    p.beat().unlink()
    out = p.go("python -m pytest -q tests/test_ok.py")
    assert out == cr.Outcome("report", tests_ok=True), out
    _report_is_relative(p)

    started = time.monotonic()
    out = p.go("pytest -q tests/test_slow.py", stop_after=15.0)
    assert out.kind == "cancelled" and time.monotonic() - started < 40
    assert p.in_container("python", "-c", FIND) == "0"  # the tests are gone from the container
    size = p.beat().stat().st_size
    time.sleep(1.0)
    assert p.beat().stat().st_size == size
    # the container itself was not touched
    assert p.in_container("python", "-c", "print('alive')") == "alive"
