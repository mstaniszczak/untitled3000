"""Command lines for running MicroPython tests on the unix port (pure; no I/O).

Two ways to get a ``micropython`` that runs on this computer; **Docker leads**:

* ``docker`` — ``docker run`` of the official ``micropython/unix`` image: no network
  (``--network none``), the project and the tools folder mounted read-only, a read-only root
  file system with a ``/tmp``, no capabilities. Needs nothing installed besides Docker.
* ``command`` — a ``micropython`` binary on ``PATH`` (Linux / macOS), or inside WSL:
  ``wsl -e micropython`` (a drive path ``C:\\x`` is passed as ``/mnt/c/x``).

Either way the interpreter runs ``unix_runner.py`` (shipped as
``data/micropython/unix_runner.py.txt``), copied into the **tools folder**
``<user cache>/mpy-unix/`` together with ``lib/unittest``, which the unix port does not ship.
It gets ``--path <folder>`` entries (the sync root, its ``lib/``, the tools ``lib/``) and the
test files. See :mod:`untitled3000.core.mpy_unittest` for the output.
"""

from __future__ import annotations

import ntpath
import posixpath
import shlex
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from untitled3000.core.mpy_paths import DevicePathMapper
from untitled3000.core.paths import is_windows_path, rel_under, wsl_parts

#: ``micropython/unix`` v1.29.0 (the newest release when this was written), pinned by the digest
#: of its linux/amd64 image: what runs is exactly what was looked at.
DEFAULT_IMAGE = (
    "micropython/unix@sha256:aadc87c67a1156849cdc5bc1d77665c94ef8c10c8be046c5f7c2fc7dbc0a8941"
)
DEFAULT_COMMAND = "micropython"
DEFAULT_TEST_GLOB = "tests/test_*.py"
RUNNERS = ("docker", "command")
DEFAULT_RUNNER = "docker"
PLATFORM = "linux/amd64"  # the only architecture the image is published for

PROJECT_DIR = "/proj"  # in the container: the project folder (read-only)
TOOLS_DIR = "/u3k"  # in the container: the tools folder (read-only)
RUNNER_FILE = "unix_runner.py"
UNITTEST_PACKAGE = "unittest"
MAX_TEST_FILES = 500


class UnixError(ValueError):
    """The run cannot be set up (``str(e)`` is a one-line, user-presentable reason)."""


@dataclass(frozen=True, slots=True)
class Layout:
    """Where the folders of a run are for the program that runs them.

    ``sync``: the sync root, ``lib`` entries and the tools ``lib`` go on ``sys.path`` in that
    order; ``runner``: ``unix_runner.py``; ``files``: the test files (all in the program's own
    spelling of the paths); ``mounts``: ``(source, target)`` of a container run, else empty;
    ``mappers``: container (or program) path → local file, for tracebacks."""

    sync: str
    runner: str
    files: tuple[str, ...]
    paths: tuple[str, ...]
    list_file: str = ""  # the file that lists ``files`` (a long list does not fit argv)
    mounts: tuple[tuple[str, str], ...] = ()
    mappers: tuple[DevicePathMapper, ...] = ()


def clean_runner(value: object) -> str:
    return value if isinstance(value, str) and value in RUNNERS else DEFAULT_RUNNER


def valid_test_glob(pattern: str) -> str:
    """The test glob, relative to the project and inside it; :class:`UnixError` otherwise."""
    p = pattern.strip().replace("\\", "/")
    if not p:
        raise UnixError("micropython.test_glob is empty")
    if p.startswith("/") or (len(p) > 1 and p[1] == ":") or ".." in p.split("/"):
        raise UnixError(f"micropython.test_glob must stay inside the project: {pattern}")
    return p


# -- docker ----------------------------------------------------------------------------------
def container_layout(
    project: Path,
    sync: Path,
    files: Sequence[Path],
    tools: Path,
    *,
    cli_path: Callable[[str], str],
    list_name: str = "files.txt",
) -> Layout:
    """The folders as the container sees them. ``cli_path`` turns a local folder into the
    spelling the docker CLI mounts (``core.docker.cli_path``: the identity on the host, the
    Linux path for a project inside WSL). A sync root or a test file outside the project folder
    is refused."""
    sync_rel = rel_under(str(sync), str(project))
    if sync_rel is None:
        raise UnixError(f"micropython.sync_root {sync} is not inside the project folder")
    mounts = [(cli_path(str(project)), PROJECT_DIR), (cli_path(str(tools)), TOOLS_DIR)]
    mappers = [DevicePathMapper(project, PROJECT_DIR)]
    sync_c = posixpath.join(PROJECT_DIR, sync_rel) if sync_rel else PROJECT_DIR
    out_files: list[str] = []
    for f in files:
        rel = rel_under(str(f), str(project))
        if not rel:
            raise UnixError(f"{f} is outside the project folder")
        out_files.append(posixpath.join(PROJECT_DIR, rel))
    paths = (sync_c, posixpath.join(sync_c, "lib"), posixpath.join(TOOLS_DIR, "lib"))
    return Layout(
        sync_c,
        posixpath.join(TOOLS_DIR, RUNNER_FILE),
        tuple(out_files),
        paths,
        posixpath.join(TOOLS_DIR, list_name),
        tuple(mounts),
        tuple(mappers),
    )


def _mount_arg(source: str, target: str) -> str:
    """``--mount`` value; a source with a comma or quote is quoted like a CSV field (the
    way docker reads it)."""
    if "," in source or '"' in source:
        source = '"source=' + source.replace('"', '""') + '"'
        return f"type=bind,{source},target={target},readonly"
    return f"type=bind,source={source},target={target},readonly"


def check_image(image: str) -> str:
    """The image reference; one that could be read as an option (``-v``) or has blanks is
    refused."""
    img = image.strip()
    if not img or img.startswith("-") or any(c.isspace() for c in img):
        raise UnixError(f"micropython.unix_image {image!r} is not an image name")
    return img


def docker_run_args(
    layout: Layout, image: str, name: str, *, emulated: bool = False, token: str = ""
) -> list[str]:
    """``docker run`` arguments (without the leading ``docker``). ``emulated``: the host is
    not amd64, the image runs under emulation (``--platform linux/amd64``). The image is never
    pulled by ``run`` (``--pull never``): downloading is a question the user answers."""
    image = check_image(image)
    args = [
        "run",
        "--rm",
        "--pull",
        "never",
        "--name",
        name,
        "--network",
        "none",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--read-only",
        "--tmpfs",
        "/tmp",
    ]
    if emulated:
        args += ["--platform", PLATFORM]
    for source, target in layout.mounts:
        args += ["--mount", _mount_arg(source, target)]
    args += ["-w", layout.sync, "--entrypoint", "micropython", image, layout.runner]
    if token:
        args += ["--token", token]
    for p in layout.paths:
        args += ["--path", p]
    return [*args, "--files", layout.list_file]


# -- binary ----------------------------------------------------------------------------------
def command_words(command: str) -> list[str]:
    """``micropython.unix_command`` as words (``wsl -e micropython``); quotes group a
    program path with spaces."""
    text = command.strip() or DEFAULT_COMMAND
    try:
        words = shlex.split(text, posix="\\" not in text)  # a Windows path keeps its backslashes
    except ValueError as e:
        raise UnixError(f"micropython.unix_command: {e}") from None
    return [w.strip('"') for w in words] or [DEFAULT_COMMAND]


def is_wsl_command(words: Sequence[str]) -> bool:
    prog = ntpath.basename(words[0]).lower() if words else ""
    return prog in ("wsl", "wsl.exe")


def wsl_mnt_path(path: str) -> str:
    r"""``C:\Users\me\x`` → ``/mnt/c/Users/me/x`` (a drive path; the distribution has the
    drive mounted there). :class:`UnixError` for anything else (a UNC / WSL path)."""
    if wsl_parts(path) is not None or not is_windows_path(path) or path[1:2] != ":":
        raise UnixError(
            f"{path} cannot be given to WSL: only folders on a drive (C:\\…) can; "
            "for a project inside WSL use the docker runner"
        )
    rest = path[2:].replace("\\", "/")
    return posixpath.normpath(f"/mnt/{path[0].lower()}/{rest.lstrip('/')}")


def command_layout(
    project: Path,
    sync: Path,
    files: Sequence[Path],
    tools: Path,
    *,
    words: Sequence[str],
    list_name: str = "files.txt",
) -> Layout:
    """The folders as a ``micropython`` binary on this computer (or in WSL) sees them."""
    wsl = is_wsl_command(words)

    def spell(p: Path) -> str:
        return wsl_mnt_path(str(p)) if wsl else str(p)

    if wsl and not {"-e", "--exec"} & set(words[1:]):
        raise UnixError(
            "micropython.unix_command: use `wsl -e micropython` (without -e the shell "
            "of the distribution would run the arguments)"
        )
    if wsl and wsl_parts(project) is not None:
        raise UnixError("a project inside WSL needs the docker runner (or a Linux editor)")
    for f in files:
        if rel_under(str(f), str(project)) is None:
            raise UnixError(f"{f} is outside the project folder")
    if rel_under(str(sync), str(project)) is None:
        raise UnixError(f"micropython.sync_root {sync} is not inside the project folder")
    sync_s = spell(sync)
    if not sync_s.startswith("/"):
        raise UnixError(
            "a native Windows micropython.exe is not supported: use the docker runner or "
            "`wsl -e micropython` (the runner and its tracebacks use POSIX paths)"
        )
    mappers = (DevicePathMapper(project, spell(project)),)
    return Layout(
        sync_s,
        spell(tools / RUNNER_FILE),
        tuple(spell(f) for f in files),
        (sync_s, posixpath.join(sync_s, "lib"), spell(tools / "lib")),
        spell(tools / list_name),
        (),
        mappers,
    )


def command_argv(words: Sequence[str], layout: Layout, *, token: str = "") -> list[str]:
    """The program and its arguments for the binary route."""
    argv = [*words, layout.runner]
    if token:
        argv += ["--token", token]
    for p in layout.paths:
        argv += ["--path", p]
    return [*argv, "--files", layout.list_file]
