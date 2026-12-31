"""Pure helpers of the MicroPython UI (wx-free, unit-tested): REPL key routing and the
bytes sent for keys / pastes, the status bar text, the edit-on-device cache layout, the
per-project port memory, sync plan filtering."""

from __future__ import annotations

import dataclasses
import os
import re
import threading
from collections.abc import Collection
from pathlib import Path
from typing import TYPE_CHECKING, Any

from untitled3000.core.jsonstore import atomic_write_json, load_json
from untitled3000.core.paths import path_key, windows_safe

if TYPE_CHECKING:
    from untitled3000.core.mpy_sync import SyncPlan
    from untitled3000.services.micropython import DeviceInfo, TransferProgressEvent

# ---------------------------------------------------------------------------- REPL keys

# Bytes for named keys (VT100, what MicroPython's line editor understands).
KEY_BYTES: dict[str, bytes] = {
    "enter": b"\r",
    "backspace": b"\x08",
    "tab": b"\t",  # board-side completion
    "delete": b"\x1b[3~",
    "up": b"\x1b[A",  # board-side history
    "down": b"\x1b[B",
    "right": b"\x1b[C",
    "left": b"\x1b[D",
    "home": b"\x1b[H",
    "end": b"\x1b[F",
    "ctrl+d": b"\x04",  # soft reset (at an empty prompt) / end of paste mode
    "ctrl+e": b"\x05",  # paste mode (at an empty prompt)
    "ctrl+u": b"\x15",  # delete to the start of the line (emacs keys builds)
}

# Ctrl combinations the REPL handles itself (sent to the board or local clipboard actions);
# every other Ctrl / Alt combination goes through the editor's key map (global shortcuts).
REPL_CTRL_KEYS: frozenset[str] = frozenset(
    {
        "ctrl+c",  # copy the selection, else interrupt (KeyboardInterrupt)
        "ctrl+d",
        "ctrl+e",
        "ctrl+u",
        "ctrl+a",  # select all (local: Ctrl+A at an empty prompt would enter the raw REPL)
        "ctrl+l",  # clear the pane (local)
        "ctrl+v",
        "ctrl+shift+v",
        "shift+insert",
        "ctrl+shift+c",
        "ctrl+insert",
    }
)


def split_key(key: str) -> tuple[frozenset[str], str]:
    """``"ctrl+shift+c"`` → ({"ctrl", "shift"}, "c"); handles the ``+`` key itself."""
    if key == "+":
        return frozenset(), "+"
    if key.endswith("++"):
        return frozenset(key[:-2].split("+")), "+"
    *mods, main = key.split("+")
    return frozenset(mods), main


def repl_owns_key(key: str) -> bool:
    """True when a key pressed in the REPL pane must reach the pane instead of the editor's
    key map: every key without Ctrl / Alt (typing, Enter, Backspace, arrows, Tab, Home / End,
    Page Up / Down, Shift+arrows), except F1-F24 and Escape, plus :data:`REPL_CTRL_KEYS`."""
    mods, main = split_key(key)
    if mods <= {"shift"}:
        if main == "escape":
            return False
        return not (len(main) > 1 and main[0] == "f" and main[1:].isdigit())
    return key in REPL_CTRL_KEYS


def prompt_state(line: str) -> tuple[bool, bool]:
    """``(at_prompt, has_input)`` for the terminal's cursor line: ``>>> `` / ``... `` /
    ``=== `` (paste mode) prompts, and whether something is typed after it."""
    for p in (">>> ", "... ", "=== "):
        if line.startswith(p):
            return True, bool(line[len(p) :].strip())
    if line in (">>>", "...", "==="):
        return True, False
    return False, False


PASTE_RUN_LIMIT = 4096  # characters: longer pastes are run with raw-paste flow control


def paste_bytes(text: str, cursor_line: str) -> bytes:
    """What to send for pasted ``text``.

    One line: typed as is. Several lines at a prompt: MicroPython's paste mode (Ctrl+E …
    Ctrl+D; a line already typed is cleared with Ctrl+C first, which at a prompt only
    clears the line) so indentation is kept and the block runs as a whole. Not at a prompt
    (a program reads ``input()``): typed, lines ended with Enter.
    """
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if "\n" not in text.rstrip("\n"):
        return text.rstrip("\n").encode("utf-8") + (b"\r" if text.endswith("\n") else b"")
    at_prompt, has_input = prompt_state(cursor_line)
    body = text.replace("\n", "\r").encode("utf-8")
    if not at_prompt:
        return body
    if cursor_line.startswith("=== "):  # already in paste mode
        return body
    return (b"\x03" if has_input else b"") + b"\x05" + body + b"\x04"


# ------------------------------------------------------------------------- status bar

_SHORT_BOARD = {
    "esp32": "ESP32",
    "esp8266": "ESP8266",
    "rp2": "RP2",
    "pyboard": "pyboard",
    "samd": "SAMD",
    "nrf": "nRF",
    "mimxrt": "i.MX RT",
    "renesas-ra": "Renesas RA",
}


def short_board(info: DeviceInfo | None) -> str:
    """``ESP32`` / ``RP2`` … for the status bar (``"board"`` before the board was probed)."""
    if info is None:
        return "board"
    machine = info.machine or ""
    if "pico" in machine.lower():
        return "Pico 2" if "pico 2" in machine.lower() or "pico2" in machine.lower() else "Pico"
    for chip in ("ESP32-S3", "ESP32-S2", "ESP32-C3", "ESP32-C6"):
        if chip.lower() in machine.lower():
            return chip
    return _SHORT_BOARD.get(info.platform, info.platform or "board")


def progress_text(ev: TransferProgressEvent) -> str:
    """``sync 3/7 · 40%`` / ``upload main.py 40%``."""
    pct = int(ev.done * 100 / ev.total) if ev.total else 100
    if ev.operation == "sync" or ev.file_count > 1:
        if ev.overall_total:
            pct = int(ev.overall_done * 100 / ev.overall_total)
        return f"{ev.operation} {min(ev.file_index + 1, ev.file_count)}/{ev.file_count} · {pct}%"
    name = ev.path.rsplit("/", 1)[-1]
    return f"{ev.operation} {name} {pct}%"


def status_text(
    state: str,
    *,
    info: DeviceInfo | None = None,
    port: str = "",
    busy: str = "",
    progress: str = "",
    running: str = "",
    reconnecting: bool = False,
    lost: bool = False,
) -> str:
    """The device field of the status bar."""
    where = f" {port}" if port else ""
    if reconnecting:
        return f"⟳ reconnecting{where}…"
    if state == "connecting":
        return f"⟳ connecting{where}…"
    if state == "resetting":
        return f"⟳ resetting {short_board(info)}…"
    if state != "connected":
        return "⚠ board disconnected" if lost else "○ no board"
    if running:
        return f"▶ {running}{' · ' + port if port else ''}"
    if progress:
        return f"⟳ {progress}"
    if busy and busy.split(" ", 1)[0] not in _QUIET_OPS:
        return f"⟳ {busy}"
    return f"⚡ {short_board(info)}{' · ' + port if port else ''}"


# quick operations that would only make the status field flicker
_QUIET_OPS = frozenset({"ls", "stat", "probe", "exec", "eval", "hash", "connect", "walk"})


# ------------------------------------------------------------------- edit on device


def port_slug(port: str) -> str:
    """A folder name for a port: ``COM5`` → ``COM5``, ``fake:demo`` → ``fake_demo``."""
    return re.sub(r"[^A-Za-z0-9._-]+", "_", port).strip("_.") or "board"


def board_key(port: str, unique_id: str = "") -> str:
    """The edit-on-device cache folder of a board: the port, plus the board's
    ``machine.unique_id()`` when it has one — another board on the same port after a
    restart must not receive a tab saved for the first one."""
    slug = port_slug(port)
    uid = re.sub(r"[^0-9a-f]+", "", unique_id.lower())[:32]
    return f"{slug}-{uid}" if uid else slug


def same_board(key: str, port: str, unique_id: str = "") -> bool:
    """An edit-on-device copy under ``key`` belongs to the board connected on ``port``
    (with ``unique_id``). A copy made without an id matches by port only when the
    connected board has no id either."""
    return key == board_key(port, unique_id)


def cache_path(root: Path, port: str, device_path: str) -> Path:
    r"""Local copy of board file ``device_path`` for editing: ``<root>/<port>/<path>``.
    Raises ValueError for board names Windows cannot store (on every system, so a copy
    behaves the same everywhere): ``<>:"\|?*``, trailing dots / spaces and device names
    such as ``nul``, ``con.py``, ``com3`` (opening one would open the device)."""
    from untitled3000.core.mpy_paths import normpath

    parts = [p for p in normpath(device_path).split("/") if p]
    if not parts:
        raise ValueError("not a file: /")
    for p in parts:
        if p in (".", "..") or not windows_safe(p):
            raise ValueError(f"cannot store {device_path!r} as a local file (name {p!r})")
    return root.joinpath(port_slug(port), *parts)


def cache_device_path(root: Path, local: str | os.PathLike[str]) -> tuple[str, str] | None:
    """``(board key, device_path)`` when ``local`` is an edit-on-device copy, else None."""
    try:
        rel = os.path.relpath(os.path.abspath(local), os.path.abspath(root))
    except ValueError:  # another drive
        return None
    if rel == "." or rel.startswith(".."):
        return None
    parts = rel.replace(os.sep, "/").split("/")
    if len(parts) < 2:
        return None
    return parts[0], "/" + "/".join(parts[1:])


# --------------------------------------------------------------------- port memory


class PortMemory:
    """Local state of a project on this machine (``<user data>/micropython.json``; not in
    ``.untitled/project.json``, which may be committed — COM numbers and the board in front of
    you differ between computers): the port chosen in the port picker, per project and per
    target, and the active target of the project. Blocking file I/O: call :meth:`get` /
    :meth:`remember` / :meth:`active` / :meth:`set_active` off the GUI thread."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._ports: dict[str, str] | None = None
        self._active: dict[str, str] = {}

    def _data(self) -> dict[str, str]:
        if self._ports is None:
            raw = load_json(self.path)
            ports = raw.get("ports") if isinstance(raw, dict) else None
            self._ports = (
                {k: v for k, v in ports.items() if isinstance(k, str) and isinstance(v, str)}
                if isinstance(ports, dict)
                else {}
            )
            act = raw.get("active_target") if isinstance(raw, dict) else None
            self._active = (
                {k: v for k, v in act.items() if isinstance(k, str) and isinstance(v, str)}
                if isinstance(act, dict)
                else {}
            )
        return self._ports

    @staticmethod
    def _key(project_root: Path | None, target: str | None = None) -> str:
        """The project's key; a named target other than the implicit one has its own (the
        implicit target keeps the project key: nothing to migrate)."""
        key = path_key(project_root) if project_root is not None else "<no project>"
        if target is None or target.casefold() == "default":
            return key
        return f"{key}\n{target.casefold()}"

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        data: dict[str, Any] = {"ports": self._data()}
        if self._active:
            data["active_target"] = self._active
        atomic_write_json(self.path, data)

    def get(self, project_root: Path | None, target: str | None = None) -> str | None:
        with self._lock:
            return self._data().get(self._key(project_root, target))

    def remember(
        self, project_root: Path | None, port: str | None, target: str | None = None
    ) -> None:
        """Store ``port`` (None / ``"auto"``: forget → the settings decide again)."""
        with self._lock:
            data = self._data()
            key = self._key(project_root, target)
            if port in (None, "", "auto"):
                if data.pop(key, None) is None:
                    return
            else:
                if data.get(key) == port:
                    return
                data[key] = str(port)
            self._save()

    def active(self, project_root: Path | None) -> str | None:
        """The name of the target chosen for the project (``None``: never chosen)."""
        with self._lock:
            self._data()
            return self._active.get(self._key(project_root))

    def set_active(self, project_root: Path | None, name: str | None) -> None:
        with self._lock:
            self._data()
            key = self._key(project_root)
            if name is None:
                if self._active.pop(key, None) is None:
                    return
            else:
                if self._active.get(key) == name:
                    return
                self._active[key] = name
            self._save()


# ------------------------------------------------------------------------- sync plans


def filter_plan(plan: SyncPlan, keep: Collection[str]) -> SyncPlan:
    """``plan`` with only the uploads / deletes whose ``rel`` is in ``keep`` (the rest of
    the items stay for the summary); directories nobody needs are not created."""
    dropped = {i.rel for i in plan.items if i.action == "upload" and i.rel not in keep}
    items = tuple(
        i
        for i in plan.items
        if (i.action not in ("upload", "delete") or i.rel in keep)
        and not (i.replaced_by is not None and i.replaced_by in dropped)
    )
    uploads = [i.device_path for i in items if i.action == "upload"]
    mkdirs = tuple(
        d for d in plan.mkdirs if any(u.startswith(d.rstrip("/") + "/") for u in uploads)
    )
    return dataclasses.replace(plan, items=items, mkdirs=mkdirs)


def describe_sync(result: Any) -> str:
    """One line for the status bar / REPL after a sync (``SyncResult``)."""
    parts = [f"{len(result.uploaded)} uploaded"]
    if result.deleted:
        parts.append(f"{len(result.deleted)} deleted")
    if result.failed:
        parts.append(
            f"{len(result.failed)} failed ({result.failed[0].path}: {result.failed[0].error})"
        )
    if result.cancelled:
        parts.append(f"cancelled, {len(result.skipped)} skipped")
    return "Sync: " + ", ".join(parts) + f" in {result.duration:.1f} s"
