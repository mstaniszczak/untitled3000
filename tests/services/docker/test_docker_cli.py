"""services/docker: DockerCli against the fake docker (tests/fake_docker.py)."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

import pytest

from untitled3000.services.docker import DockerCli, DockerError

FAKE = Path(__file__).resolve().parents[2] / "fake_docker.py"

VERSION = json.dumps({"Client": {"Version": "28.4.0"}, "Server": {"Version": "28.4.0"}})
CONFIG = json.dumps(
    {
        "name": "shop",
        "services": {
            "web": {
                "image": "shop-web",
                "volumes": [{"type": "bind", "source": "/src", "target": "/app"}],
            }
        },
    }
)
PS = json.dumps({"Name": "shop-web-1", "Service": "web", "State": "running"}) + "\n"


def fake(
    tmp_path: Path, responses: dict[str, Any], *, extra: dict[str, Any] | None = None
) -> DockerCli:
    state = tmp_path / "docker-state.json"
    state.write_text(
        json.dumps({"responses": responses, "calls": str(tmp_path / "calls.jsonl")}),
        encoding="utf-8",
    )
    return DockerCli(tmp_path, docker=[sys.executable, str(FAKE), str(state)], **(extra or {}))


def calls(tmp_path: Path) -> list[list[str]]:
    path = tmp_path / "calls.jsonl"
    if not path.exists():
        return []
    return [json.loads(line)["args"] for line in path.read_text(encoding="utf-8").splitlines()]


def run[T](coro: Any) -> Any:
    return asyncio.run(coro)


def test_detect_ok(tmp_path: Path) -> None:
    cli = fake(
        tmp_path,
        {
            "version --format json": {"stdout": VERSION},
            "compose version --short": {"stdout": "2.39.4-desktop.1\n"},
        },
    )
    info = run(cli.detect())
    assert (
        info.ok and info.server_version == "28.4.0" and info.compose_version == "2.39.4-desktop.1"
    )


def test_detect_engine_down(tmp_path: Path) -> None:
    down = json.dumps({"Client": {"Version": "28.4.0"}, "Server": None})
    msg = "Cannot connect to the Docker daemon at unix:///var/run/docker.sock.\n"
    cli = fake(tmp_path, {"version --format json": {"stdout": down, "stderr": msg, "rc": 1}})
    info = run(cli.detect())
    assert info.cli and not info.engine and not info.ok
    assert info.problem.startswith("Cannot connect to the Docker daemon")


def test_detect_without_compose(tmp_path: Path) -> None:
    cli = fake(tmp_path, {"version --format json": {"stdout": VERSION}})
    info = run(cli.detect())
    assert info.engine and not info.ok and "compose" in info.problem


def test_detect_without_docker(tmp_path: Path) -> None:
    cli = DockerCli(tmp_path, docker=["definitely-not-a-docker-cli-u3k"])
    info = run(cli.detect())
    assert not info.cli and "not found" in info.problem


def test_config_ps_and_compose_files(tmp_path: Path) -> None:
    cli = fake(
        tmp_path,
        {
            "compose config --format json": {"stdout": CONFIG},
            "compose ps --all --format json": {"stdout": PS},
        },
        extra={"compose_files": ["compose.yaml", "debug.override.yaml"], "profiles": ["dev"]},
    )
    project = run(cli.config())
    assert project.name == "shop" and project.service_names == ["web"]
    assert [c.name for c in run(cli.ps())] == ["shop-web-1"]
    assert calls(tmp_path)[0] == [
        "compose",
        "-f",
        "compose.yaml",
        "-f",
        "debug.override.yaml",
        "--profile",
        "dev",
        "config",
        "--format",
        "json",
    ]


def test_failure_carries_the_first_line(tmp_path: Path) -> None:
    cli = fake(tmp_path, {"compose up -d web": {"stderr": "no such service: web\nmore\n", "rc": 1}})
    with pytest.raises(DockerError) as e:
        run(cli.compose("up", "-d", "web"))
    assert str(e.value) == "docker compose up failed: no such service: web"
    assert e.value.returncode == 1
    out = run(cli.compose("up", "-d", "web", check=False))
    assert out.returncode == 1


def test_stream_and_kill_on_leave(tmp_path: Path) -> None:
    cli = fake(
        tmp_path,
        {"compose logs -f web": {"lines": ["one", "two", "three"], "delay": 0.01, "forever": True}},
    )

    async def take(n: int) -> list[str]:
        got: list[str] = []
        async for batch in cli.stream(cli.compose_args("logs", "-f", "web")):
            got += batch
            if len(got) >= n:
                break  # leaving the loop kills the (endless) process
        return got

    got = run(asyncio.wait_for(take(5), 20))
    assert got[:3] == ["one", "two", "three"] and all(x == "three" for x in got[3:])


def test_stream_bytes_is_binary_safe(tmp_path: Path) -> None:
    blob = bytes(range(256)) * 1000 + b"\r\n\x00\x1a end"  # CR LF, NUL, ^Z survive unchanged
    (tmp_path / "blob.bin").write_bytes(blob)
    cli = fake(tmp_path, {"cp c1:/x -": {"stdout_file": str(tmp_path / "blob.bin")}})

    async def read() -> bytes:
        return b"".join([c async for c in cli.stream_bytes(["cp", "c1:/x", "-"], chunk_size=4096)])

    assert run(read()) == blob


def test_stream_bytes_failure_carries_stderr(tmp_path: Path) -> None:
    msg = "Error response from daemon: Could not find the file /nope in container c1\n"
    cli = fake(tmp_path, {"cp c1:/nope -": {"stderr": msg, "rc": 1}})

    async def read() -> list[bytes]:
        return [c async for c in cli.stream_bytes(["cp", "c1:/nope", "-"])]

    with pytest.raises(DockerError) as e:
        run(read())
    assert str(e.value) == f"docker cp c1:/nope failed: {msg.strip()}" and e.value.returncode == 1


def test_stream_bytes_kills_on_leave(tmp_path: Path) -> None:
    cli = fake(tmp_path, {"logs -f c1": {"lines": ["x" * 100], "delay": 0.01, "forever": True}})

    async def take() -> int:
        n = 0
        async for chunk in cli.stream_bytes(["logs", "-f", "c1"]):
            n += len(chunk)
            if n > 1000:
                break  # the endless process is killed
        return n

    assert run(asyncio.wait_for(take(), 20)) > 1000


def test_stream_merges_stderr_and_checks_the_exit_code(tmp_path: Path) -> None:
    cli = fake(
        tmp_path,
        {
            "compose up -d web": {"lines": ["#1 building"], "stderr": " Container web  Started\n"},
            "compose pull web": {"stderr": "pull access denied\n", "rc": 18},
        },
    )

    async def collect(args: list[str], **kw: Any) -> list[str]:
        got: list[str] = []
        async for batch in cli.stream(cli.compose_args(*args), **kw):
            got += batch
        return got

    assert run(collect(["up", "-d", "web"], merge_stderr=True, check=True)) == [
        "#1 building",
        " Container web  Started",
    ]
    assert run(collect(["up", "-d", "web"])) == ["#1 building"]  # stdout only
    assert run(collect(["pull", "web"])) == []  # no check: the exit code is not an error
    with pytest.raises(DockerError) as e:
        run(collect(["pull", "web"], merge_stderr=True, check=True))
    assert e.value.returncode == 18


def test_stream_without_docker(tmp_path: Path) -> None:
    cli = DockerCli(tmp_path, docker=["definitely-not-a-docker-cli-u3k"])

    async def go() -> None:
        async for _batch in cli.stream(["compose", "events", "--json"]):
            pass

    with pytest.raises(DockerError, match="not found"):
        run(go())


def test_for_project_takes_files_and_profiles(tmp_path: Path) -> None:
    from untitled3000.core.docker import ProjectDocker

    cfg = ProjectDocker("web", ("compose.yaml", "compose.dev.yaml"), ("dev",))
    cli = DockerCli.for_project(tmp_path, cfg, docker=["docker"])
    assert cli.compose_args("ps") == [  # relative to the project, as absolute paths
        "compose",
        "-f",
        str(tmp_path / "compose.yaml"),
        "-f",
        str(tmp_path / "compose.dev.yaml"),
        "--profile",
        "dev",
        "ps",
    ]
    assert DockerCli.for_project(tmp_path).compose_args("ps") == ["compose", "ps"]


def test_configured_cli_from_settings_and_project_json(tmp_path: Path) -> None:
    from untitled3000.services.docker import configured_cli, docker_command

    assert docker_command("") is None and docker_command("  ") is None
    assert docker_command(" C:/Docker/docker.exe ") == ["C:/Docker/docker.exe"]
    project = {"docker": {"service": "web", "compose_files": ["a.yaml"], "profiles": ["dev"]}}
    cli = configured_cli(tmp_path, docker_path="/usr/local/bin/docker", project=project)
    assert cli.docker == ("/usr/local/bin/docker",)
    a = str(tmp_path / "a.yaml")
    assert cli.compose_args("ps") == ["compose", "-f", a, "--profile", "dev", "ps"]
    fake_cmd = configured_cli(tmp_path, docker_path="/x/docker", docker=["py", "fake.py"])
    assert fake_cmd.docker == ("py", "fake.py")  # an explicit command wins (tests)
    assert configured_cli(tmp_path).docker == ("docker",)


REAL_COMPOSE = """services:
  web:
    image: python:3.12-slim
    working_dir: /app
    volumes:
      - ./app:/app
    ports:
      - "127.0.0.1:5678:5678"
"""


@pytest.mark.docker_integration
def test_real_docker_detect_and_config(tmp_path: Path) -> None:
    """Opt-in (U3K_TEST_DOCKER=1): detect + compose config against the real engine — reads
    only, nothing is started or pulled."""
    import os

    if os.environ.get("U3K_TEST_DOCKER") != "1":
        pytest.skip("set U3K_TEST_DOCKER=1 to talk to the real Docker engine")
    (tmp_path / "app").mkdir()
    (tmp_path / "compose.yaml").write_text(REAL_COMPOSE, encoding="utf-8")
    cli = DockerCli(tmp_path)
    info = run(cli.detect())
    assert info.ok, info.problem
    web = run(cli.config()).service("web")
    assert web is not None and web.binds[0].target == "/app"
    assert web.ports[0].host_ip == "127.0.0.1"


def test_command_label_names_the_compose_command() -> None:
    """Review: errors read "docker compose -f failed" (the first two arguments)."""
    from untitled3000.services.docker.cli import command_label

    assert command_label(["compose", "-f", "a.yml", "-f", "b.yml", "up", "-d", "web"]) == (
        "docker compose up"
    )
    assert command_label(["compose", "--project-directory", "/x", "--profile", "p", "ps"]) == (
        "docker compose ps"
    )
    assert command_label(["compose", "--file=a.yml", "logs"]) == "docker compose logs"
    assert command_label(["compose", "-f"]) == "docker compose"
    assert command_label(["exec", "ctr", "cat"]) == "docker exec ctr"
    assert command_label([]) == "docker"


@pytest.mark.parametrize("stdout", ["[]", '{"Client": "28", "Server": 3}', "[" * 200_000])
def test_detect_survives_any_json_shape(tmp_path: Path, stdout: str) -> None:
    cli = fake(tmp_path, {"version --format json": {"stdout": stdout}})
    info = run(cli.detect())
    assert not info.ok
