"""Run the fake adapter behind a TCP listener: ``python tcp_wrap.py <port> <config.json>
[delay_s|die]`` — waits ``delay_s`` (the client must retry), listens on 127.0.0.1:<port>,
serves one connection with fake_adapter.py; ``die`` exits with code 7 before listening."""

from __future__ import annotations

import runpy
import socket
import sys
import time
import types
from pathlib import Path

port, cfg = int(sys.argv[1]), sys.argv[2]
extra = sys.argv[3] if len(sys.argv) > 3 else "0"
if extra == "die":
    sys.stderr.write("toy adapter: cannot start\n")
    sys.exit(7)
time.sleep(float(extra))
srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
srv.bind(("127.0.0.1", port))
srv.listen(1)
conn, _ = srv.accept()
rf, wf = conn.makefile("rb"), conn.makefile("wb")
sys.stdin = types.SimpleNamespace(buffer=rf)  # type: ignore[assignment]
sys.stdout = types.SimpleNamespace(buffer=wf, flush=wf.flush, write=lambda s: None)  # type: ignore[assignment]
fake = str(Path(__file__).with_name("fake_adapter.py"))
sys.argv = [fake, cfg]
runpy.run_path(fake, run_name="__main__")
