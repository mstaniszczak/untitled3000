from __future__ import annotations

import json
from pathlib import Path

from untitled3000.core.docker import read_project_docker


def test_reads_the_docker_section(tmp_path: Path) -> None:
    cfg = tmp_path / ".untitled"
    cfg.mkdir()
    (cfg / "project.json").write_text(
        json.dumps({"docker": {"service": "web"}, "other": 1}), encoding="utf-8"
    )
    raw, docker = read_project_docker(tmp_path)
    assert raw["other"] == 1
    assert docker.service == "web"


def test_a_project_without_a_file_has_defaults(tmp_path: Path) -> None:
    raw, docker = read_project_docker(tmp_path)
    assert raw == {}
    assert docker.service == ""
