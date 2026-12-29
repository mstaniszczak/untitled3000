"""Downloading MicroPython firmware from micropython.org (the optional path of "Flash
Firmware…"; "Choose a file" stays the default).

Two steps, both only on a user action: :func:`list_firmware` reads the board's download page
(``https://micropython.org/download/<BOARD>/``, a fixed host) and :func:`download_firmware`
fetches one file of it. The site publishes **no checksums**, so what protects the user is, in
this order: TLS to the fixed host (https only, redirects only to the same host), the size cap
(:data:`~untitled3000.core.mpy_flash.MAX_FIRMWARE_BYTES`), the image checks of
:func:`~untitled3000.services.micropython.flash.validate_firmware` (run by the dialog on the
cached file like on any chosen file) and a **sha256 pinned in the cache** at the first
download: the file is kept as ``<cache>/mpy-firmware/<BOARD>/<file>`` next to
``<file>.sha256``; a cached file is reused only while it still has the pinned hash, else it is
dropped and fetched again. The hash is shown to the user (:func:`checks_text`).

The HTTP layer is a seam (:class:`Http`): tests pass a fake, nothing here is imported by core.
Everything is blocking — run it with ``asyncio.to_thread`` (:func:`list_firmware_async`,
:func:`download_firmware_async`), never on the GUI thread.
"""

from __future__ import annotations

import asyncio
import hashlib
import http.client
import logging
import os
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from http.client import HTTPMessage
from pathlib import Path
from typing import IO, Protocol

from untitled3000.core import mpy_firmware_index as index
from untitled3000.core.mpy_boards import Board
from untitled3000.core.mpy_firmware_index import FirmwareFile
from untitled3000.core.mpy_flash import MAX_FIRMWARE_BYTES
from untitled3000.core.paths import cache_dir
from untitled3000.services.micropython.flash.models import FlashCancel
from untitled3000.services.net import https_context

log = logging.getLogger(__name__)

CACHE_DIR = "mpy-firmware"  # under the user cache folder
TIMEOUT_S = 20.0
CHUNK = 64 * 1024
USER_AGENT = "Untitled3000-firmware-download"

type ChunkCallback = Callable[[int, int | None], None]  # bytes so far, total (None: unknown)


class DownloadError(Exception):
    """A readable reason (network, size, layout …); ``layout`` marks "the page is not what we
    know": the caller offers the page in the browser instead."""

    def __init__(self, message: str, *, layout: bool = False) -> None:
        super().__init__(message)
        self.layout = layout


class Http(Protocol):
    """``get`` returns the body of ``url`` (https only); more than ``max_bytes`` raises
    :class:`DownloadError`; ``on_chunk`` reports progress; ``cancel`` is polled between chunks."""

    def get(
        self,
        url: str,
        *,
        max_bytes: int,
        on_chunk: ChunkCallback | None = None,
        cancel: FlashCancel | None = None,
    ) -> bytes: ...


class _SameHostHttpsRedirects(urllib.request.HTTPRedirectHandler):
    """Follow a redirect only to https on the fixed host (never to http, never elsewhere)."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: HTTPMessage,
        newurl: str,
    ) -> urllib.request.Request | None:
        if not index.is_official_url(newurl):
            raise DownloadError(f"refused a redirect away from {index.HOST}: {newurl}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class UrllibHttp:
    """The real :class:`Http` (stdlib urllib, TLS with the system's certificates)."""

    def _opener(self) -> urllib.request.OpenerDirector:  # a seam for tests
        return urllib.request.build_opener(
            _SameHostHttpsRedirects, urllib.request.HTTPSHandler(context=https_context())
        )

    def get(
        self,
        url: str,
        *,
        max_bytes: int,
        on_chunk: ChunkCallback | None = None,
        cancel: FlashCancel | None = None,
    ) -> bytes:
        if not index.is_official_url(url):
            raise DownloadError(f"only https://{index.HOST}/ is allowed: {url}")
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        try:
            with self._opener().open(req, timeout=TIMEOUT_S) as resp:
                total = _length(resp.headers.get("Content-Length"))
                if total is not None and total > max_bytes:
                    raise DownloadError(
                        f"the file is too big ({total // 2**20} MB, the limit is "
                        f"{max_bytes // 2**20} MB)"
                    )
                body = bytearray()
                while chunk := resp.read(CHUNK):
                    if cancel is not None and cancel.cancelled:
                        raise DownloadError("cancelled")
                    body += chunk
                    if len(body) > max_bytes:
                        raise DownloadError(
                            f"the file is too big (the limit is {max_bytes // 2**20} MB)"
                        )
                    if on_chunk is not None:
                        on_chunk(len(body), total)
                if total is not None and len(body) != total:
                    raise DownloadError(
                        f"the download was cut short ({len(body)} of {total} bytes)"
                    )
                return bytes(body)
        except DownloadError:
            raise
        except urllib.error.HTTPError as e:
            raise DownloadError(f"{index.HOST} answered {e.code} {e.reason}") from e
        except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError) as e:
            raise DownloadError(f"could not reach {index.HOST}: {getattr(e, 'reason', e)}") from e


def _length(value: str | None) -> int | None:
    try:
        n = int(value) if value is not None else None
    except ValueError:
        return None
    return n if n is not None and n >= 0 else None


# -- the list -------------------------------------------------------------------------------------
def list_firmware(board: Board, http: Http) -> list[FirmwareFile]:
    """The files of ``board``'s page that suit it (newest first). Raises :class:`DownloadError`
    — with ``layout=True`` when the page has no link of the known shape."""
    if not board.firmware_board:
        raise DownloadError(f"{board.name} has no board page on micropython.org", layout=True)
    try:
        url = index.page_url(board.firmware_board)
    except index.BadBoardName as e:
        raise DownloadError(str(e), layout=True) from e
    body = http.get(url, max_bytes=index.MAX_PAGE_BYTES)
    html = body.decode("utf-8", errors="replace")
    files = index.for_board(index.parse_download_page(html, board.firmware_board), board)
    if not files:
        raise DownloadError(
            "No firmware links of the expected shape were found on the download page: its "
            "layout may have changed.",
            layout=True,
        )
    return files


async def list_firmware_async(board: Board, http: Http | None = None) -> list[FirmwareFile]:
    return await asyncio.to_thread(list_firmware, board, http or UrllibHttp())


# -- the file -------------------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class DownloadedFirmware:
    path: Path
    sha256: str
    size: int
    url: str
    cached: bool  # reused from the cache: the pinned hash still matched, nothing was fetched
    dropped: str = ""  # why an earlier cached copy was thrown away ("" = none)


def cache_path(file: FirmwareFile, root: Path | None = None) -> Path:
    base = root if root is not None else cache_dir()
    return base / CACHE_DIR / file.board / file.filename


def _pin_path(path: Path) -> Path:
    return path.with_name(path.name + ".sha256")


def _sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(CHUNK):
            h.update(chunk)
    return h.hexdigest()


def _read_pin(path: Path) -> str:
    try:
        text = _pin_path(path).read_text(encoding="ascii").split()[0]
    except OSError, IndexError, UnicodeDecodeError:
        return ""
    return (
        text.lower() if len(text) == 64 and all(c in "0123456789abcdefABCDEF" for c in text) else ""
    )


def download_firmware(
    file: FirmwareFile,
    http: Http,
    *,
    root: Path | None = None,
    on_chunk: ChunkCallback | None = None,
    cancel: FlashCancel | None = None,
) -> DownloadedFirmware:
    """The file in the cache: reused when its pinned sha256 still matches, else downloaded
    (https, fixed host, size-capped), written atomically and pinned. ``root``: the cache base
    (default the user cache folder). Raises :class:`DownloadError`."""
    url = file.url
    if not index.is_official_firmware_url(url):  # cannot happen for a parsed file; belt and braces
        raise DownloadError(f"not an official firmware address: {url}")
    dest = cache_path(file, root)
    dropped = ""
    if dest.is_file():
        pin = _read_pin(dest)
        try:
            have = _sha256_of(dest)
        except OSError:
            have = ""
        if pin and have == pin:
            return DownloadedFirmware(dest, have, dest.stat().st_size, url, cached=True)
        dropped = "the cached copy no longer matched its pinned hash" if pin else (
            "the cached copy had no pinned hash"
        )  # fmt: skip
        _remove(dest)
        _remove(_pin_path(dest))
    data = http.get(url, max_bytes=MAX_FIRMWARE_BYTES, on_chunk=on_chunk, cancel=cancel)
    if not data:
        raise DownloadError("the downloaded file is empty")
    if cancel is not None and cancel.cancelled:
        raise DownloadError("cancelled")
    digest = hashlib.sha256(data).hexdigest()
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(dest.name + ".part")
        tmp.write_bytes(data)
        os.replace(tmp, dest)
        _pin_path(dest).write_text(f"{digest}  {dest.name}\n", encoding="ascii")
    except OSError as e:
        _remove(dest.with_name(dest.name + ".part"))
        _remove(_pin_path(dest))
        _remove(dest)
        raise DownloadError(f"could not save the file in the cache: {e.strerror or e}") from e
    return DownloadedFirmware(dest, digest, len(data), url, cached=False, dropped=dropped)


def _remove(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        log.warning("firmware cache: could not remove %s", path)


async def download_firmware_async(
    file: FirmwareFile,
    http: Http | None = None,
    *,
    root: Path | None = None,
    on_chunk: ChunkCallback | None = None,
    cancel: FlashCancel | None = None,
) -> DownloadedFirmware:
    return await asyncio.to_thread(
        download_firmware, file, http or UrllibHttp(), root=root, on_chunk=on_chunk, cancel=cancel
    )


def checks_text(done: DownloadedFirmware) -> str:
    """What protected this file, for the dialog (the site publishes no checksum)."""
    where = "from the cache" if done.cached else "downloaded"
    lines = [
        f"{where.capitalize()}: {done.path.name} ({done.size / 1024 / 1024:.1f} MB).",
        f"Checks: https to {index.HOST}; size within the {MAX_FIRMWARE_BYTES // 2**20} MB limit; "
        "the image checks below.",
        f"sha256 {done.sha256} - pinned in the cache"
        + (" earlier and still the same" if done.cached else " now")
        + "; micropython.org publishes no checksum to compare with.",
    ]
    if done.dropped:
        lines.append(f"A cached copy was replaced: {done.dropped}.")
    return "\n".join(lines)
