"""RP2040 / RP2350 (and other UF2) boards: find the BOOTSEL drive, copy the ``.uf2`` file to it."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from collections.abc import Iterable
from pathlib import Path

from untitled3000 import platform
from untitled3000.core import mpy_flash
from untitled3000.core.mpy_boards import Board
from untitled3000.core.mpy_flash import INFO_FILE, Uf2Drive
from untitled3000.core.paths import path_key
from untitled3000.services.micropython.flash.firmware import validate_firmware
from untitled3000.services.micropython.flash.models import (
    FlashCancel,
    FlashProgress,
    FlashResult,
    ProgressCallback,
    SessionHook,
)

log = logging.getLogger(__name__)

CHUNK = 64 * 1024
BOOTSEL_HELP = (
    "Hold the BOOTSEL button while plugging the board in (or press RESET while holding "
    "BOOTSEL); a drive named RPI-RP2 (Pico) or RP2350 (Pico 2) appears."
)


def read_candidates(roots: Iterable[str]) -> list[tuple[str, str | None]]:
    """``(root, text of INFO_UF2.TXT or None)`` for each root (blocking: touches the
    volumes)."""
    out: list[tuple[str, str | None]] = []
    for root in roots:
        try:
            text: str | None = (Path(root) / INFO_FILE).read_text(
                encoding="utf-8", errors="replace"
            )
        except OSError:
            text = None
        out.append((root, text))
    return out


def list_uf2_drives_sync(roots: Iterable[str] | None = None) -> list[Uf2Drive]:
    """The BOOTSEL drives mounted now (blocking; ``roots``: tests, else the OS's)."""
    found = roots if roots is not None else platform.removable_roots()
    return mpy_flash.find_uf2_drives(read_candidates(found))


async def list_uf2_drives(roots: Iterable[str] | None = None) -> list[Uf2Drive]:
    """:func:`list_uf2_drives_sync` in a worker thread."""
    return await asyncio.to_thread(list_uf2_drives_sync, roots)


class _Copy:
    """The outcome of the copy thread."""

    def __init__(self) -> None:
        self.cancelled = False
        self.error = ""
        self.done = False  # every byte was written
        self.changed = False  # the file is not the one that was validated


_busy_drives: set[str] = set()  # accessed on the loop thread only


def copy_firmware(
    firmware: Path,
    target: Path,
    cancel: FlashCancel | None,
    report: ProgressCallback | None,
    chunk: int = CHUNK,
    expect: tuple[int, int] | None = None,
) -> _Copy:
    """Blocking copy of ``firmware`` to ``target`` in ``chunk`` pieces, ``report`` at each.
    Cancelled: the partial file is removed (best effort). The target is opened unbuffered, so
    a ``write()`` / ``flush()`` error means data did not arrive: a failure. Only what happens
    after the last byte was written and flushed (``fsync``, the close: the board rebooted and
    the drive vanished) is tolerated. ``expect``: the ``(size, mtime_ns)`` the file had when it
    was validated; another state now = nothing is written, ``changed`` is set."""
    result = _Copy()
    written = 0
    try:
        st = firmware.stat()
        size = st.st_size
        if expect is not None and expect != (st.st_size, st.st_mtime_ns):
            result.changed = True
            result.error = "the firmware file changed"
            return result
        with firmware.open("rb") as src, target.open("wb", buffering=0) as dst:
            while block := src.read(chunk):
                if cancel is not None and cancel.cancelled:
                    result.cancelled = True
                    break
                view = memoryview(block)
                while view:
                    n = dst.write(view)
                    if not n:
                        raise OSError("the drive accepted no data")
                    view = view[n:]
                written += len(block)
                if report is not None:
                    pct = 100.0 * written / size if size else 100.0
                    report(FlashProgress("writing", min(pct, 100.0), "Copying"))
            if not result.cancelled:
                dst.flush()
                result.done = written >= size
                with contextlib.suppress(OSError):  # the drive may be gone already
                    os.fsync(dst.fileno())
    except OSError as e:
        # only the close of a board that already rebooted is no failure
        if not (result.done and not result.cancelled):
            result.done = False
            result.error = e.strerror or str(e)
    if result.cancelled:
        with contextlib.suppress(OSError):
            target.unlink()
    return result


async def flash_uf2(
    board: Board,
    firmware: Path,
    drive: Path | str,
    *,
    progress: ProgressCallback | None = None,
    cancel: FlashCancel | None = None,
    before: SessionHook | None = None,
    after: SessionHook | None = None,
    chunk: int = CHUNK,
) -> FlashResult:
    """Copy ``firmware`` (a ``.uf2``) to the BOOTSEL ``drive`` (its root) in a worker
    thread; ``progress`` is called on the loop thread. The board reboots when the last
    block arrives, so the drive vanishing right after the copy is success; an error while
    writing is a failure. ``before`` / ``after``: as in :func:`flash_esp` (the device
    session; a board in BOOTSEL mode has no MicroPython port, so ``before`` is usually
    unnecessary — but ``after`` is a good moment to wait for the board and reconnect).

    Never raises for flashing problems (cancelling the task re-raises). One copy per drive at
    a time (a second gets a failed result)."""
    root = Path(drive)
    key = path_key(root)
    if key in _busy_drives:
        return FlashResult("failed", f"{root} is already being flashed.")
    _busy_drives.add(key)
    try:
        return await _flash_uf2(board, firmware, root, progress, cancel, before, after, chunk)
    except Exception as e:
        log.exception("flash: UF2 copy failed unexpectedly")
        return FlashResult("failed", f"Copying to {root} failed: {e}.")
    finally:
        _busy_drives.discard(key)


def _file_state(path: Path) -> tuple[int, int]:
    st = path.stat()
    return st.st_size, st.st_mtime_ns


async def _flash_uf2(
    board: Board,
    firmware: Path,
    root: Path,
    progress: ProgressCallback | None,
    cancel: FlashCancel | None,
    before: SessionHook | None,
    after: SessionHook | None,
    chunk: int,
) -> FlashResult:
    try:
        state = await asyncio.to_thread(_file_state, firmware)
    except OSError as e:
        return FlashResult("failed", f"Cannot read the firmware file: {e.strerror or e}.")
    check = await validate_firmware(board, firmware)
    if not check.ok:
        return FlashResult("failed", " ".join(check.errors))
    if not await asyncio.to_thread((root / INFO_FILE).is_file):
        return FlashResult(
            "failed",
            f"{root} is not a BOOTSEL drive (no {INFO_FILE}). " + BOOTSEL_HELP,
            warnings=check.warnings,
        )
    loop = asyncio.get_running_loop()

    def report(ev: FlashProgress) -> None:  # from the worker thread
        if progress is not None:
            with contextlib.suppress(RuntimeError):  # the loop is closed: nobody listens
                loop.call_soon_threadsafe(_deliver, progress, ev)

    try:  # ``after`` runs whenever ``before`` was started, even if it failed half-way
        if before is not None:
            try:
                await before()
            except Exception as e:
                log.exception("flash: closing the device session failed")
                return FlashResult("failed", f"Could not release the board: {e}")
        target = root / firmware.name
        res = await asyncio.to_thread(copy_firmware, firmware, target, cancel, report, chunk, state)
    finally:
        if after is not None:
            try:
                await asyncio.shield(after())
            except Exception:
                log.exception("flash: reopening the device session failed")
    if res.cancelled:
        return FlashResult(
            "cancelled",
            "Cancelled: the copy was stopped. The board is still in BOOTSEL mode — copy "
            "the file again to finish.",
            warnings=check.warnings,
        )
    if res.changed:
        return FlashResult(
            "failed",
            "The firmware file changed while it was being prepared: nothing was copied. Try again.",
            warnings=check.warnings,
        )
    if not res.done:
        return FlashResult(
            "failed",
            f"Copying to {root} failed: {res.error or 'unknown error'}. Unplug the board, "
            "hold BOOTSEL and plug it in again to retry.",
            warnings=check.warnings,
        )
    if progress is not None:
        progress(FlashProgress("resetting", None, "The board restarts"))
    return FlashResult(
        "ok",
        "Firmware copied. The board restarts: check that the drive disappeared.",
        warnings=check.warnings,
    )


def _deliver(progress: ProgressCallback, ev: FlashProgress) -> None:
    try:
        progress(ev)
    except Exception:
        log.exception("flash progress callback failed")
