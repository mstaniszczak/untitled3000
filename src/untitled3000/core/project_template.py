"""The commented ``.untitled/project.json`` that *Project: Open Project Settings* and
*Docker: Configure Project…* create when a project has none (pure: no file system, no wx).

Every key the editor reads is listed — the ones that matter for the project active, the
others commented out with what they do — so the file documents itself
(docs/user/project-json.md lists the same keys). The ``"docker"`` section is filled from
what the caller found: the compose services (``docker compose config``), a guess for the
default service and the test command, and whether the compose file is in the project or
must be named (``compose_files``, e.g. in a separate deployment repository).
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class DockerTemplate:
    """What the ``"docker"`` section is filled with."""

    services: tuple[str, ...] = ()  # from docker compose config; () = unknown
    service: str = ""  # the suggested default service ("" = leave it commented out)
    test_command: str = "pytest"
    compose_files: tuple[str, ...] = ()  # compose's own files in the project ("" = none found)
    problem: str = ""  # why the services are unknown (docker not running …)


def guess_test_command(files: Sequence[str]) -> str:
    """``pytest`` for a pytest project (``pytest.ini``, ``conftest.py``, ``pyproject.toml``,
    ``tox.ini``, ``setup.cfg``), ``python manage.py test`` for a Django project without
    pytest, else ``pytest``. ``files``: names in the project folder."""
    names = set(files)
    if names & {"pytest.ini", "conftest.py"}:
        return "pytest"
    if "manage.py" in names and not names & {"pyproject.toml", "tox.ini", "setup.cfg"}:
        return "python manage.py test"
    return "pytest"


def _q(value: object) -> str:
    return json.dumps(value, ensure_ascii=False)


def docker_section(t: DockerTemplate) -> list[str]:
    """The lines of ``"docker": {…}`` (indented by two spaces, trailing comma)."""
    out = ['  "docker": {']
    if t.services:
        out.append(f"    // services in the compose file: {', '.join(t.services)}")
    elif t.problem:
        out.append(f"    // the services could not be read ({t.problem}) — press Refresh in")
        out.append(
            "    // the Docker pane after saving; the service names are in your compose file"
        )
    service_line = (
        "the default service: Open Shell, Run Tests, debugging and the container's Python "
        "packages use it"
    )
    if t.service:
        out.append(f"    {_q('service')}: {_q(t.service)}, // {service_line}")
    else:
        out.append(f'    // "service": "web", // {service_line}')
    out.append(
        f"    {_q('test_command')}: {_q(t.test_command)}, // what Docker: Run Tests in "
        "Container runs (in the project's folder inside the container)"
    )
    if t.compose_files:
        listed = ", ".join(_q(f) for f in t.compose_files)
        out.append(
            f'    // "compose_files": [{listed}], // found in the project (compose picks them '
            "itself); name files only to use others"
        )
    else:
        out.append(
            '    // "compose_files": ["../deploy/docker-compose.yml"], // no compose file in '
            "the project: name it — relative to the project, absolute or ~/…; it may live in "
            "another folder or repository (several = merged in this order)"
        )
    out += [
        '    // "project_directory": "../deploy", // compose --project-directory: the folder '
        "relative paths in the compose file start from (default: the first compose file's "
        "folder)",
        '    // "env_files": ["../deploy/.env"], // compose --env-file: variables for the '
        "compose file itself (default: .env in the project directory)",
        '    // "project_name": "shop", // compose -p: the compose project name (default: the '
        "project directory's name) — use the one your scripts use, to see the same "
        "containers",
        '    // "profiles": ["dev"], // compose profiles to enable',
        "  },",
    ]
    return out


def docker_member_source(t: DockerTemplate) -> str:
    """The ``"docker"`` object of :func:`docker_section` as JSONC source for
    ``jsonc_edit.add_member`` (``{`` … ``}``, two spaces per level)."""
    inner = docker_section(t)[1:-1]
    return "\n".join(["{", *(line[2:] for line in inner), "}"])


def add_docker_section(text: str, t: DockerTemplate) -> tuple[str, int]:
    """An existing project.json ``text`` with the ``"docker"`` section of ``t`` added at the
    end of the object — the comments and layout of the rest kept — and the offset of
    ``"docker"``. Raises :class:`~untitled3000.core.jsonc.JsoncError` for a file that does
    not parse (or is not an object)."""
    from untitled3000.core.jsonc_edit import add_member

    return add_member(text, "docker", docker_member_source(t))


def project_template(*, docker: DockerTemplate | None = None) -> str:
    """The whole file (JSONC, LF line endings, ends with a newline)."""
    lines = [
        "// Project configuration of Untitled 3000 — every key is optional; saving applies it",
        "// at once. All keys: docs/user/project-json.md (Help → User Guide).",
        "{",
        '  // "name": "my-project", // shown in the title bar and the project list '
        "(default: the folder name)",
        '  // "exclude": ["node_modules", "dist"], // hidden from the Files pane, Goto Anything '
        "and Find in Files (gitignore patterns; .gitignore is used anyway)",
        '  // "python": ".venv", // the Python that runs and debugs the project: a venv '
        "folder, an interpreter path or a command (default: .venv / venv, then python on PATH)",
        '  // "settings": {"editor": {"tab_size": 4}}, // settings for this project (any '
        "setting; they win over your user settings)",
        '  // "syntax": {"python": {"editor": {"rulers": [88]}}}, // per-syntax settings for '
        "this project",
        '  // "terminal": {"default_profile": "wsl", "claude_profile": "claude"}, // the '
        "terminal profiles new terminals / Claude Code use here",
        '  // "micropython": {"sync_root": "esp32"}, // MicroPython: sync root, device root, '
        "port … for this project",
        '  // "review": {"critical_paths": ["src/auth/**"], "sensitive_calls": ["send_email"]}, '
        "// risk triage: files and calls that always count as sensitive (they only raise a "
        "hunk's risk)",
    ]
    if docker is not None:
        lines += docker_section(docker)
    else:
        lines.append(
            '  // "docker": {"service": "web", "compose_files": ["compose.yaml"]}, // docker '
            "compose: Docker: Configure Project… writes this section"
        )
    lines.append("}")
    return "\n".join(lines) + "\n"
