"""A fake ``uv`` for the plugin environment tests: ``[sys.executable, fake_uv.py, ...]``.

It understands just what ``services/plugin_env.py`` runs and fakes it quickly, offline:

* ``venv <dir> --python <p>`` — ``pyvenv.cfg``, an (empty) interpreter file and an empty
  site-packages in the layout of this OS / this Python's ``major.minor``;
* ``pip install --python <venv python> -r <file>`` — per requirement a package
  ``<name>/__init__.py`` (``VERSION = "fake"``) and a ``<name>-1.0.dist-info`` in the
  site-packages of that environment (found from the interpreter's path);
* ``sync --frozen … --project <dir>`` (``UV_PROJECT_ENVIRONMENT``) — the packages named
  ``name = "…"`` in ``<dir>/uv.lock``;
* ``pip list --python <p> --format json`` — the dist-infos of that environment;
* ``--version``.

Switches (environment variables): ``FAKE_UV_FAIL`` = a subcommand (``venv``, ``pip
install``, ``sync``, ``pip list``) or ``any`` → an offline-like error, exit 2;
``FAKE_UV_FAIL_TEXT`` = the error text to print instead;
``FAKE_UV_SLEEP`` = seconds to wait first (cancellation tests); ``FAKE_UV_LOG`` = a file
that gets one JSON line per call (``{"argv": […], "env": UV_PROJECT_ENVIRONMENT}``).
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path

WINDOWS = os.name == "nt"
VERSION = f"{sys.version_info.major}.{sys.version_info.minor}"


def opt(args: list[str], name: str) -> str:
    return args[args.index(name) + 1]


def layout(venv: Path) -> tuple[Path, Path]:
    if WINDOWS:
        return venv / "Scripts" / "python.exe", venv / "Lib" / "site-packages"
    return venv / "bin" / "python", venv / "lib" / f"python{VERSION}" / "site-packages"


def venv_of(python: str) -> Path:
    return Path(python).parent.parent


def install(venv: Path, names: list[str]) -> None:
    _, site = layout(venv)
    site.mkdir(parents=True, exist_ok=True)
    for name in names:
        mod = re.sub(r"[-.]", "_", name).lower()
        (site / mod).mkdir(exist_ok=True)
        (site / mod / "__init__.py").write_text('VERSION = "fake"\n', encoding="utf-8")
        info = site / f"{mod}-1.0.dist-info"
        info.mkdir(exist_ok=True)
        (info / "METADATA").write_text(
            f"Metadata-Version: 2.1\nName: {name}\nVersion: 1.0\n", encoding="utf-8"
        )
        print(f" + {name}==1.0", file=sys.stderr)


def requirement_name(line: str) -> str | None:
    m = re.match(r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)", line)
    return m.group(1) if m else None


def main(args: list[str]) -> int:
    log = os.environ.get("FAKE_UV_LOG")
    if log:
        with open(log, "a", encoding="utf-8") as f:
            entry = {"argv": args, "env": os.environ.get("UV_PROJECT_ENVIRONMENT")}
            if os.environ.get("UV_NO_BUILD"):
                entry["no_build"] = os.environ["UV_NO_BUILD"]
            f.write(json.dumps(entry) + "\n")
    if args[:1] == ["--version"]:
        print("uv 0.0.0-fake")
        return 0
    command = " ".join(args[:2]) if args[:1] == ["pip"] else args[0]
    print(f"Resolving ({command})", file=sys.stderr, flush=True)
    time.sleep(float(os.environ.get("FAKE_UV_SLEEP", "0")))
    if os.environ.get("FAKE_UV_FAIL") in (command, "any"):
        if os.environ.get("FAKE_UV_FAIL_TEXT"):
            print(os.environ["FAKE_UV_FAIL_TEXT"], file=sys.stderr)
            return 2
        print(
            "error: Failed to fetch: `https://pypi.org/simple/requests/`\n"
            "  Caused by: Request failed after 3 retries\n"
            "  Caused by: dns error: failed to lookup address information",
            file=sys.stderr,
        )
        return 2
    if command == "venv":
        venv = Path(args[1])
        python, site = layout(venv)
        python.parent.mkdir(parents=True, exist_ok=True)
        python.write_bytes(b"")
        site.mkdir(parents=True, exist_ok=True)
        (venv / "pyvenv.cfg").write_text(f"version_info = {VERSION}\n", encoding="utf-8")
        print(f"Creating virtual environment at: {venv}", file=sys.stderr)
        return 0
    if command == "pip install":
        venv = venv_of(opt(args, "--python"))
        lines = Path(opt(args, "-r")).read_text(encoding="utf-8").splitlines()
        install(venv, [n for n in map(requirement_name, lines) if n])
        print(f"Installed {len(lines)} packages", file=sys.stderr)
        return 0
    if command == "sync":
        project = Path(opt(args, "--project"))
        venv = Path(os.environ["UV_PROJECT_ENVIRONMENT"])
        lock = (project / "uv.lock").read_text(encoding="utf-8")
        install(venv, re.findall(r'^name = "([^"]+)"', lock, re.MULTILINE))
        return 0
    if command == "pip list":
        _, site = layout(venv_of(opt(args, "--python")))
        items = []
        for info in sorted(site.glob("*.dist-info")) if site.is_dir() else []:
            meta = (info / "METADATA").read_text(encoding="utf-8")
            name = re.search(r"^Name: (.+)$", meta, re.MULTILINE)
            items.append({"name": name.group(1) if name else info.name, "version": "1.0"})
        print(json.dumps(items))
        return 0
    print(f"error: fake uv does not know {args}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
