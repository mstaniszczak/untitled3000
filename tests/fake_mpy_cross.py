"""A fake ``mpy-cross`` for the compile tests: ``[sys.executable, fake_mpy_cross.py, <args>]``.

Understands ``--version``, ``-o <out>``, ``-s <name>``, ``-O<n>`` and a source path. A source
that does not parse (CPython ``compile``) gives the mpy-cross style error (``File "<name>",
line N`` + the error, exit 1); otherwise the output is a ``.mpy`` header (``M``, format
version, sub-version 3 / no native code) followed by the source bytes reversed.

Switches (environment variables): ``FAKE_MPY_FORMAT`` = the format version written (default
6); ``FAKE_MPY_LOG`` = a file that gets one JSON line per call (its argv).
"""

from __future__ import annotations

import json
import os
import sys


def main(args: list[str]) -> int:
    log = os.environ.get("FAKE_MPY_LOG")
    if log:
        with open(log, "a", encoding="utf-8") as f:
            f.write(json.dumps(args) + "\n")
    fmt = int(os.environ.get("FAKE_MPY_FORMAT", "6"))
    if "--version" in args:
        print(f"MicroPython v1.29.0 on 2026-08-24; mpy-cross emitting mpy v{fmt}.3")
        return 0
    out = args[args.index("-o") + 1]
    name = args[args.index("-s") + 1] if "-s" in args else args[-1]
    src = args[-1]
    with open(src, "rb") as f:
        data = f.read()
    try:
        compile(data, name, "exec")
    except SyntaxError as e:
        sys.stderr.write(f'  File "{name}", line {e.lineno}\nSyntaxError: {e.msg}\n')
        return 1
    with open(out, "wb") as f:
        f.write(b"M" + bytes([fmt, 3]) + data[::-1])
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
