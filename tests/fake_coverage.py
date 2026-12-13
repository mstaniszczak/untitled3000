"""A stand-in for ``python -m coverage run -m pytest`` (or ``... run manage.py test``) /
``coverage combine`` / ``coverage json`` (run as ``python fake_coverage.py <the arguments after
the interpreter>``): the tests of ``services/review/coverage_run.py`` never run a real suite.
Behaviour comes from the environment: ``FAKE_PROBE_OUT`` (stdout of the import probe),
``FAKE_PROBE_RC``,
``FAKE_RUN_RC`` (pytest's exit code), ``FAKE_PARALLEL`` (write ``.coverage.<n>`` files),
``FAKE_COMBINE_RC``, ``FAKE_JSON_RC``, ``FAKE_JSON_NOFILE``, ``FAKE_FILES`` (JSON: the report's
``files``), ``FAKE_HANG`` (``probe`` / ``run``
/ ``combine`` / ``json``: block, with a child process that appends to ``FAKE_BEAT``),
``FAKE_BAD_BYTES`` (the run prints bytes that are not UTF-8). Every call is logged to
``FAKE_LOG`` (one JSON list of arguments per line)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from untitled3000.core.review import coverage_command as cc
from untitled3000.services.review.coverage_run import PlainTarget, _needs_pytest, _tests_args  # pyright: ignore[reportPrivateUsage]

FAKE = Path(__file__).resolve()


@dataclass
class FakeTarget(PlainTarget):
    """A ``coverage_run.Target`` that runs the fake script instead of ``<python> <args>``."""

    tmp: Path
    mode: dict[str, str] = field(default_factory=dict)
    python: str = "py"
    where: str = "the fake python"
    cwd: str | None = None
    command: cc.CoverageCommand | None = None  # review.coverage_test_command, as a local target

    @property
    def needs_pytest(self) -> bool:
        return _needs_pytest(self.command)

    def tests_args(self, extra: Sequence[str]) -> list[str]:
        return _tests_args(self.command, extra)

    def launch(
        self, args: Sequence[str], env: Mapping[str, str]
    ) -> tuple[list[str], dict[str, str]]:
        full = {
            **os.environ,
            "FAKE_LOG": str(self.tmp / "calls.log"),
            "FAKE_BEAT": str(self.tmp / "beat.txt"),
            **self.mode,
            **env,
        }
        return [sys.executable, str(FAKE), *args], full

    def path(self, host: Path) -> str:
        return str(host)

    def calls(self) -> list[list[str]]:
        log = self.tmp / "calls.log"
        return (
            [json.loads(x) for x in log.read_text(encoding="utf-8").splitlines()]
            if log.exists()
            else []
        )


def beat(path: str) -> str:
    return f"import time\nwhile True:\n    open({path!r}, 'a').write('x'); time.sleep(0.05)\n"


def hang(step: str) -> None:
    if os.environ.get("FAKE_HANG") != step:
        return
    subprocess.Popen([sys.executable, "-c", beat(os.environ["FAKE_BEAT"])])
    print("hanging", flush=True)
    time.sleep(600)


def main(args: list[str]) -> int:
    env = os.environ
    with open(env["FAKE_LOG"], "a", encoding="utf-8") as f:
        f.write(json.dumps(args) + "\n")
    data = Path(env.get("COVERAGE_FILE", ".coverage"))
    if args[:1] == ["-c"]:
        hang("probe")
        print(env.get("FAKE_PROBE_OUT", ""))
        return int(env.get("FAKE_PROBE_RC", "0"))
    if args[:3] == ["-m", "coverage", "run"]:
        print("collected 3 items", flush=True)
        if env.get("FAKE_BAD_BYTES"):
            sys.stdout.flush()
            sys.stdout.buffer.write(b"caf\xe9 \xff\xfe\n")
            sys.stdout.buffer.flush()
        hang("run")
        if env.get("FAKE_PARALLEL"):
            for n in (1, 2):
                data.with_name(f"{data.name}.host.{n}").write_text("part", encoding="utf-8")
        else:
            data.write_text("data", encoding="utf-8")
        print("done", file=sys.stderr)
        return int(env.get("FAKE_RUN_RC", "0"))
    if args[:3] == ["-m", "coverage", "combine"]:
        hang("combine")
        parts = [p for p in data.parent.iterdir() if p.name.startswith(data.name + ".")]
        data.write_text("combined of " + ",".join(sorted(p.name for p in parts)), encoding="utf-8")
        for p in parts:
            p.unlink()
        return int(env.get("FAKE_COMBINE_RC", "0"))
    if args[:3] == ["-m", "coverage", "json"]:
        hang("json")
        assert "--fail-under=0" in args and "-i" in args
        out = Path(args[args.index("-o") + 1])
        if not env.get("FAKE_JSON_NOFILE"):
            files = json.loads(env.get("FAKE_FILES", "{}"))
            out.write_text(
                json.dumps({"files": files, "data": data.read_text(encoding="utf-8")}),
                encoding="utf-8",
            )
        return int(env.get("FAKE_JSON_RC", "0"))
    print("unexpected", args, file=sys.stderr)
    return 99


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
