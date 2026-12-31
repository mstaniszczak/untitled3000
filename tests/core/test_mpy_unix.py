"""core/mpy_unix: the docker run line and the binary / WSL command line (no process)."""

from __future__ import annotations

from pathlib import Path

import pytest

from untitled3000.core import mpy_unix as unix

P = Path(__file__).resolve().parents[2] / "demo-project"  # never touched: paths only
TOOLS = Path(__file__).resolve().parents[2] / "demo-cache" / "mpy-unix"
OTHER = Path(__file__).resolve().parents[2] / "demo-other"


def layout(sync: Path = P / "firmware", files: tuple[Path, ...] = (P / "tests" / "test_a.py",)):
    return unix.container_layout(P, sync, files, TOOLS, cli_path=lambda p: p)


def test_docker_line_is_sealed() -> None:
    args = unix.docker_run_args(layout(), "img@sha256:abc", "u3k-x")
    assert args[:2] == ["run", "--rm"]
    for pair in (("--network", "none"), ("--cap-drop", "ALL"), ("--name", "u3k-x")):
        assert args[args.index(pair[0]) + 1] == pair[1]
    assert "--read-only" in args and "--platform" not in args
    mounts = [a for a in args if a.startswith("type=bind")]
    assert all(m.endswith(",readonly") for m in mounts) and len(mounts) == 2
    assert f"type=bind,source={P},target=/proj,readonly" in mounts
    i = args.index("img@sha256:abc")
    assert args[i - 2 : i + 1] == ["--entrypoint", "micropython", "img@sha256:abc"]
    tail = args[i + 1 :]
    assert tail[0] == "/u3k/unix_runner.py"
    assert tail[1:] == [
        "--path", "/proj/firmware", "--path", "/proj/firmware/lib", "--path", "/u3k/lib",
        "--files", "/u3k/files.txt",
    ]  # fmt: skip
    assert layout().files == ("/proj/tests/test_a.py",) and "/proj/tests/test_a.py" not in args
    assert args[args.index("-w") + 1] == "/proj/firmware"


def test_arm_hosts_ask_for_amd64() -> None:
    args = unix.docker_run_args(layout(), "i", "n", emulated=True)
    assert args[args.index("--platform") + 1] == "linux/amd64"


def test_sync_root_outside_the_project_is_refused() -> None:
    with pytest.raises(unix.UnixError, match="not inside the project"):
        layout(sync=OTHER / "fw")
    with pytest.raises(unix.UnixError, match="not inside the project"):
        unix.command_layout(
            P, OTHER, (P / "tests" / "test_a.py",), TOOLS, words=["wsl", "-e", "micropython"]
        )


def test_image_and_pull_policy() -> None:
    args = unix.docker_run_args(layout(), "img", "n", token="tk")
    assert args[args.index("--pull") + 1] == "never"
    assert args[args.index("img") + 2 : args.index("img") + 4] == ["--token", "tk"]
    for bad in ("-v", "--privileged", "a b", ""):
        with pytest.raises(unix.UnixError):
            unix.docker_run_args(layout(), bad, "n")


def test_file_outside_the_project_is_refused() -> None:
    with pytest.raises(unix.UnixError):
        layout(files=(OTHER / "test_x.py",))


def test_mount_source_with_comma_is_quoted() -> None:
    assert unix._mount_arg("/a,b", "/proj") == 'type=bind,"source=/a,b",target=/proj,readonly'


def test_test_glob_stays_inside() -> None:
    assert unix.valid_test_glob(" tests/test_*.py ") == "tests/test_*.py"
    for bad in ("", "/abs/*.py", "../x/*.py", "C:/x/*.py", "a/../../b"):
        with pytest.raises(unix.UnixError):
            unix.valid_test_glob(bad)


def test_wsl_command_maps_drive_paths() -> None:
    words = unix.command_words("wsl -e micropython")
    assert words == ["wsl", "-e", "micropython"] and unix.is_wsl_command(words)
    assert unix.wsl_mnt_path("C:\\Users\\me\\x") == "/mnt/c/Users/me/x"
    with pytest.raises(unix.UnixError):
        unix.wsl_mnt_path("\\\\wsl.localhost\\Ubuntu\\home\\me")


def test_command_runner_needs_posix_paths_and_wsl_dash_e() -> None:
    files = (P / "tests" / "test_a.py",)
    if not str(P).startswith("/"):  # Windows: a native micropython.exe is not supported
        with pytest.raises(unix.UnixError, match="native Windows"):
            unix.command_layout(P, P, files, TOOLS, words=["micropython"])
    with pytest.raises(unix.UnixError, match="-e"):
        unix.command_layout(P, P, files, TOOLS, words=["wsl", "micropython"])


def test_binary_command_line() -> None:
    lay = unix.Layout(
        "/s", "/t/unix_runner.py", ("/s/tests/test_a.py",), ("/s", "/s/lib", "/t/lib"), "/t/f.txt"
    )
    argv = unix.command_argv(["micropython"], lay, token="tk")
    assert argv == [
        "micropython", "/t/unix_runner.py", "--token", "tk",
        "--path", "/s", "--path", "/s/lib", "--path", "/t/lib", "--files", "/t/f.txt",
    ]  # fmt: skip


def test_quoted_program_path() -> None:
    assert unix.command_words('"C:\\Program Files\\mp\\micropython.exe" -X') == [
        "C:\\Program Files\\mp\\micropython.exe",
        "-X",
    ]
    assert unix.command_words("") == ["micropython"]
