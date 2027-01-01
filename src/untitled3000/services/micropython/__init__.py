"""MicroPython device service: port discovery, a REPL session per board, run / filesystem /
sync / reset operations, and a fake board for tests.

wx-free. Serial I/O runs on one device thread per session; the API is coroutines for the
AsyncRuntime loop plus thread-safe REPL input. See ``docs/dev/micropython.md``.
"""

from untitled3000.services.micropython.config import (
    MicroPythonSettings,
    Target,
    active_target,
    settings_from,
    target_from,
    targets_from,
)
from untitled3000.services.micropython.errors import (
    DeviceDisconnected,
    DeviceTimeout,
    MpyError,
    NotConnected,
    OperationCancelled,
    PortError,
    ProtocolError,
    RemoteError,
    RemoteOSError,
)
from untitled3000.services.micropython.events import (
    BusyEvent,
    ConnectionState,
    ConnectionStateEvent,
    MountStateEvent,
    MpyEvent,
    OutputEvent,
    OutputStream,
    TransferProgressEvent,
)
from untitled3000.services.micropython.models import (
    DeviceInfo,
    ExecResult,
    PortInfo,
    RemoteEntry,
    RunResult,
    SyncFailure,
    SyncResult,
)
from untitled3000.services.micropython.ports import (
    list_ports,
    list_ports_async,
    open_link,
    register_fake,
    resolve_port,
)
from untitled3000.services.micropython.session import DeviceSession
from untitled3000.services.micropython.stubs import StubAdvice, stub_advice

__all__ = [
    "BusyEvent",
    "ConnectionState",
    "ConnectionStateEvent",
    "DeviceDisconnected",
    "DeviceInfo",
    "DeviceSession",
    "DeviceTimeout",
    "ExecResult",
    "MicroPythonSettings",
    "MountStateEvent",
    "MpyError",
    "MpyEvent",
    "NotConnected",
    "OperationCancelled",
    "OutputEvent",
    "OutputStream",
    "PortError",
    "PortInfo",
    "ProtocolError",
    "RemoteEntry",
    "RemoteError",
    "RemoteOSError",
    "RunResult",
    "StubAdvice",
    "SyncFailure",
    "SyncResult",
    "Target",
    "TransferProgressEvent",
    "active_target",
    "list_ports",
    "list_ports_async",
    "open_link",
    "register_fake",
    "resolve_port",
    "settings_from",
    "stub_advice",
    "target_from",
    "targets_from",
]
