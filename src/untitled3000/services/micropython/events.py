"""Events a :class:`~.session.DeviceSession` sends to its sink (small frozen dataclasses).

The sink is called **on the asyncio loop thread** (the AsyncRuntime loop the session was
connected from), in the order the device thread produced them; the UI wraps it with
``dispatcher.post``. Output text is decoded incrementally (a UTF-8 character split across
two reads is never garbled) and keeps the board's ``\\r\\n`` and terminal control
sequences (backspace, ``ESC [ K`` …) — the REPL pane is a small terminal.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from untitled3000.services.micropython.models import DeviceInfo

type ConnectionState = Literal["disconnected", "connecting", "connected", "resetting"]
type OutputStream = Literal["repl", "stdout", "stderr"]


@dataclass(frozen=True, slots=True)
class ConnectionStateEvent:
    """``connecting`` → ``connected`` (``info`` set when the board was probed) →
    ``disconnected``. ``resetting`` while waiting for the board after a hard reset.
    ``unexpected``: the connection broke (cable pulled, board crashed) — ``message`` says
    why; the UI offers "Reconnect" (``session.connect()`` again)."""

    port: str
    state: ConnectionState
    info: DeviceInfo | None = None
    message: str = ""
    unexpected: bool = False


@dataclass(frozen=True, slots=True)
class OutputEvent:
    """Text from the board.

    ``repl``: the interactive REPL (echo of typed text, prompts, results, output of
    programs started from the REPL or from ``main.py``). ``stdout`` / ``stderr``: output
    of :meth:`DeviceSession.run` (``stderr`` is the traceback).
    """

    port: str
    text: str
    stream: OutputStream


@dataclass(frozen=True, slots=True)
class BusyEvent:
    """An operation took the board (``busy=True``: the REPL is paused, typed text is held
    back) or released it (``busy=False``: the REPL is live again)."""

    port: str
    busy: bool
    operation: str  # "ls /", "upload /main.py", "sync", "run main.py", ...


@dataclass(frozen=True, slots=True)
class TransferProgressEvent:
    """Progress of an upload / download (throttled to ~20 per second per file).

    ``done`` / ``total``: bytes of the current file; ``file_index`` (0-based) of
    ``file_count`` files; ``overall_done`` / ``overall_total``: bytes of the whole sync.
    """

    port: str
    operation: Literal["upload", "download", "sync"]
    path: str  # board path of the current file
    done: int
    total: int
    file_index: int = 0
    file_count: int = 1
    overall_done: int = 0
    overall_total: int = 0


@dataclass(frozen=True, slots=True)
class MountStateEvent:
    """A local folder is mounted on the board (``mounted``: ``root`` is the folder,
    ``mount_point`` the board path it appears at, ``writable``) or the mount ended
    (``mounted=False``; ``message`` says why when the user did not ask for it: the board was
    reset, the connection closed)."""

    port: str
    mounted: bool
    root: str = ""
    writable: bool = False
    mount_point: str = ""
    message: str = ""


type MpyEvent = (
    ConnectionStateEvent | OutputEvent | BusyEvent | TransferProgressEvent | MountStateEvent
)
