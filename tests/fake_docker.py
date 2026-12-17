"""A fake ``docker`` CLI for tests: ``[python, fake_docker.py, <state.json>, …args]``.

The state file (written by the test) maps a command key to a response::

    {"responses": {"version --format json": {"stdout": "...", "stderr": "", "rc": 0},
                   "compose config --format json": {...},
                   "compose logs -f web": {"lines": ["a", "b"], "delay": 0.05}},
     "calls": "<path of a JSONL file that records every call>"}

The key is the arguments joined by spaces, after dropping compose's own ``-f <file>`` /
``--profile <p>`` / ``--project-directory <d>`` / ``--env-file <e>`` / ``-p <name>`` pairs;
a missing key answers rc 1 "unknown command". ``lines`` + ``delay`` stream output line by
line (``"forever": true`` keeps the last line repeating — for ``-f`` streams that
must be killed; ``"hold": s`` keeps the stream open that long after the lines, like a
``logs -f`` waiting for more); ``"stdout_file": <path>`` writes that file's bytes unchanged
(binary output such as ``cp <ctr>:<path> -``, a tar archive; with ``"chunk": n,
"delay": s`` slowly). Used
by the Docker support tests; never talks to a real engine.

``"matches"`` is a list of responses tried in order when no key is equal: ``{"contains": "<text>",
…}`` answers every command whose arguments (joined by spaces) contain the text, for commands that
carry a long program text or a random name. ``"files": {path: text}`` in a response writes those
files before it answers (what ``coverage json -o`` would make).
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path


def _key(args: list[str]) -> str:
    """Arguments joined by spaces, without compose's own options (``-f``, ``--profile``,
    ``--project-directory``, ``--env-file``, ``-p`` — only those right after ``compose``,
    not e.g. ``logs -f``)."""
    if args[:1] != ["compose"]:
        return " ".join(args)
    rest = args[1:]
    own = ("-f", "--file", "--profile", "--project-directory", "--env-file", "-p")
    while len(rest) >= 2 and rest[0] in own:
        rest = rest[2:]
    return " ".join(["compose", *rest])


_LOCK_AT = 1 << 30  # far past any call log


def append_line(path: str, line: str) -> None:
    """Append one line, safe against the other fake processes writing at the same time.

    Windows appends by seeking to the end and then writing, so two processes could write at
    the same offset and leave a torn line; there a byte far past the data is locked around
    the write (Windows allows locks beyond the end of a file), so readers are never blocked."""
    data = (line + "\n").encode("utf-8")
    with open(path, "ab") as f:
        if sys.platform != "win32":
            f.write(data)  # O_APPEND: one small write is atomic
            return
        import msvcrt

        f.seek(_LOCK_AT)
        msvcrt.locking(f.fileno(), msvcrt.LK_LOCK, 1)  # retries for ~10 s
        try:
            f.write(data)  # "ab": always at the end, wherever the position is
            f.flush()
        finally:
            f.seek(_LOCK_AT)
            msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)


def read_lines(path: Path) -> list[str]:
    """The complete lines (a line still being written has no newline yet)."""
    if not path.exists():
        return []
    return path.read_text(encoding="utf-8").split("\n")[:-1]


def main(argv: list[str]) -> int:
    state = json.loads(Path(argv[0]).read_text(encoding="utf-8"))
    args = argv[1:]
    calls = state.get("calls")
    if calls:
        append_line(calls, json.dumps({"args": args}))
    key = _key(args)
    if args[:1] == ["exec"] and "-T" in args[: args.index("python") if "python" in args else None]:
        sys.stderr.write("unknown shorthand flag: 'T' in -T\n")  # it is ``compose exec``'s
        return 125
    resp = state.get("responses", {}).get(key)
    if resp is None:
        resp = next((m for m in state.get("matches", []) if m["contains"] in key), None)
    if resp is None:
        sys.stderr.write(f"unknown command: docker {' '.join(args)}\n")
        return 1
    for name, text in resp.get("files", {}).items():
        Path(name).write_text(text, encoding="utf-8")
    if "lines" in resp:
        delay = float(resp.get("delay", 0))
        lines = list(resp["lines"])
        while True:
            for line in lines:
                sys.stdout.write(line + "\n")
                sys.stdout.flush()
                time.sleep(delay)
            if not resp.get("forever"):
                break
            lines = lines[-1:]
        time.sleep(float(resp.get("hold", 0)))
    if "stdout_file" in resp:
        sys.stdout.flush()
        data = Path(resp["stdout_file"]).read_bytes()
        step = int(resp.get("chunk", 0)) or len(data) or 1
        for i in range(0, len(data), step):  # "chunk" + "delay": a slow binary stream
            sys.stdout.buffer.write(data[i : i + step])
            sys.stdout.buffer.flush()
            time.sleep(float(resp.get("delay", 0)))
    sys.stdout.write(resp.get("stdout", ""))
    sys.stderr.write(resp.get("stderr", ""))
    return int(resp.get("rc", 0))


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
