"""services/micropython/flash/download.py against the fake HTTP layer: the page list, the cache
with its pinned sha256, the size cap, the refusals. No network."""

from __future__ import annotations

import hashlib
import urllib.request
from pathlib import Path

import pytest
from tests.fake_firmware_http import BASE, FakeHttp, esp_image, page, rp2350_uf2

from untitled3000.core import mpy_firmware_index as ix
from untitled3000.core.mpy_boards import BOARDS
from untitled3000.core.mpy_flash import MAX_FIRMWARE_BYTES
from untitled3000.services.micropython.flash import (
    DownloadError,
    UrllibHttp,
    download_firmware,
    list_firmware,
    validate_firmware_sync,
)
from untitled3000.services.micropython.flash.download import (
    _SameHostHttpsRedirects,  # pyright: ignore[reportPrivateUsage]
    cache_path,
    checks_text,
)
from untitled3000.services.micropython.flash.models import FlashCancel

PICO2_PAGE = f"{BASE}/download/RPI_PICO2/"
FILE = ix.FirmwareFile("RPI_PICO2", "", "20260824", "1.29.0", "", "uf2")


def http_with_pico2() -> FakeHttp:
    return FakeHttp({PICO2_PAGE: page("RPI_PICO2"), FILE.url: rp2350_uf2()})


def test_list_firmware_reads_the_board_page() -> None:
    http = http_with_pico2()
    files = list_firmware(BOARDS["rp2350"], http)
    assert http.log == [PICO2_PAGE]
    assert files[3].filename == "RPI_PICO2-20260824-v1.29.0.uf2" and len(files) == 7


def test_list_firmware_esp8266_keeps_bin_files() -> None:
    http = FakeHttp({f"{BASE}/download/ESP8266_GENERIC/": page("ESP8266_GENERIC")})
    files = list_firmware(BOARDS["esp8266"], http)
    assert all(f.ext == "bin" for f in files) and any(f.variant == "FLASH_1M" for f in files)


def test_changed_layout_is_flagged_for_the_browser_fallback() -> None:
    http = FakeHttp({PICO2_PAGE: page("CHANGED_LAYOUT")})
    with pytest.raises(DownloadError) as exc:
        list_firmware(BOARDS["rp2350"], http)
    assert exc.value.layout and "layout" in str(exc.value)


def test_network_errors_are_not_layout_errors() -> None:
    http = FakeHttp({PICO2_PAGE: DownloadError("could not reach micropython.org: offline")})
    with pytest.raises(DownloadError) as exc:
        list_firmware(BOARDS["rp2350"], http)
    assert not exc.value.layout and "offline" in str(exc.value)
    with pytest.raises(DownloadError, match="404"):
        list_firmware(BOARDS["rp2350"], FakeHttp())


def test_download_writes_the_cache_and_pins_the_hash(tmp_path: Path) -> None:
    http = http_with_pico2()
    seen: list[tuple[int, int | None]] = []
    got = download_firmware(FILE, http, root=tmp_path, on_chunk=lambda n, t: seen.append((n, t)))
    data = rp2350_uf2()
    assert (
        got.path
        == tmp_path / "mpy-firmware" / "RPI_PICO2" / FILE.filename
        == cache_path(FILE, tmp_path)
    )
    assert got.path.read_bytes() == data and got.size == len(data) and not got.cached
    assert got.sha256 == hashlib.sha256(data).hexdigest()
    pin = got.path.with_name(got.path.name + ".sha256").read_text()
    assert pin.split()[0] == got.sha256
    assert seen and seen[-1] == (len(data), len(data))
    assert not list(got.path.parent.glob("*.part"))
    # the cached file passes the same image checks as any chosen file
    assert validate_firmware_sync(BOARDS["rp2350"], got.path).ok
    assert not validate_firmware_sync(BOARDS["rp2040"], got.path).ok


def test_second_use_comes_from_the_cache_without_the_network(tmp_path: Path) -> None:
    http = http_with_pico2()
    first = download_firmware(FILE, http, root=tmp_path)
    again = download_firmware(FILE, http, root=tmp_path)
    assert http.log.count(FILE.url) == 1  # not fetched twice
    assert again.cached and again.sha256 == first.sha256
    text = checks_text(again)
    assert "from the cache" in text.lower() and first.sha256 in text and "no checksum" in text
    assert "https" in text and "32 MB" in text
    assert "now" in checks_text(first)


def test_a_changed_cached_file_is_dropped_and_fetched_again(tmp_path: Path) -> None:
    http = http_with_pico2()
    first = download_firmware(FILE, http, root=tmp_path)
    first.path.write_bytes(first.path.read_bytes() + b"tampered")
    again = download_firmware(FILE, http, root=tmp_path)
    assert not again.cached and "pinned hash" in again.dropped
    assert again.path.read_bytes() == rp2350_uf2() and http.log.count(FILE.url) == 2
    assert "replaced" in checks_text(again)
    # a file without a pin is not trusted either
    again.path.with_name(again.path.name + ".sha256").unlink()
    third = download_firmware(FILE, http, root=tmp_path)
    assert not third.cached and "no pinned hash" in third.dropped


def test_oversize_empty_and_failed_downloads_leave_nothing(tmp_path: Path) -> None:
    big = FakeHttp({FILE.url: bytes(MAX_FIRMWARE_BYTES + 1)})
    with pytest.raises(DownloadError, match="too big"):
        download_firmware(FILE, big, root=tmp_path)
    with pytest.raises(DownloadError, match="empty"):
        download_firmware(FILE, FakeHttp({FILE.url: b""}), root=tmp_path)
    with pytest.raises(DownloadError, match="404"):
        download_firmware(FILE, FakeHttp(), root=tmp_path)
    assert not cache_path(FILE, tmp_path).exists()
    assert not list(tmp_path.rglob("*.sha256"))


def test_cancel_stops_before_anything_is_cached(tmp_path: Path) -> None:
    cancel = FlashCancel()
    http = http_with_pico2()
    http.on_get = lambda url: cancel.cancel()
    with pytest.raises(DownloadError, match="cancelled"):
        download_firmware(FILE, http, root=tmp_path, cancel=cancel)
    assert not cache_path(FILE, tmp_path).exists()


def test_the_cache_folder_defaults_to_the_user_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("U3K_HOME", str(tmp_path))
    got = download_firmware(FILE, http_with_pico2())
    assert got.path == tmp_path / "cache" / "mpy-firmware" / "RPI_PICO2" / FILE.filename


def test_esp_download_is_validated_like_a_chosen_file(tmp_path: Path) -> None:
    file = ix.FirmwareFile("ESP32_GENERIC_C5", "", "20260824", "1.29.0", "", "bin")
    http = FakeHttp({file.url: esp_image(23)})
    got = download_firmware(file, http, root=tmp_path)
    assert validate_firmware_sync(BOARDS["esp32c5"], got.path).ok
    wrong = validate_firmware_sync(BOARDS["esp32c6"], got.path)
    assert not wrong.ok and "ESP32-C5" in wrong.errors[0]


def test_the_real_http_refuses_other_hosts_and_http() -> None:
    real = UrllibHttp()
    for url in (
        "http://micropython.org/download/RPI_PICO2/",
        "https://example.com/download/",
        "https://micropython.org.example.com/x",
        "ftp://micropython.org/x",
    ):
        with pytest.raises(DownloadError, match="only https"):
            real.get(url, max_bytes=1000)


# -- the real UrllibHttp.get with a stubbed opener ---------------------------------------------
class _Resp:
    def __init__(self, body: bytes, length: int | str | None = "auto", step: int = 10) -> None:
        self.body, self.pos, self.step = body, 0, step
        n = len(body) if length == "auto" else length
        self.headers = {} if n is None else {"Content-Length": str(n)}
        self.reads = 0

    def read(self, amt: int = -1) -> bytes:
        self.reads += 1
        chunk = self.body[self.pos : self.pos + min(amt, self.step)]
        self.pos += len(chunk)
        return chunk

    def __enter__(self) -> _Resp:
        return self

    def __exit__(self, *a: object) -> None:
        return None


class _Opener:
    def __init__(self, resp: _Resp) -> None:
        self.resp = resp
        self.opened: list[str] = []

    def open(self, req: urllib.request.Request, timeout: float) -> _Resp:
        self.opened.append(req.full_url)
        return self.resp


def http_with(resp: _Resp, monkeypatch: pytest.MonkeyPatch) -> tuple[UrllibHttp, _Opener]:
    opener = _Opener(resp)
    real = UrllibHttp()
    monkeypatch.setattr(real, "_opener", lambda: opener)
    return real, opener


URL = f"{BASE}/resources/firmware/RPI_PICO2-20260824-v1.29.0.uf2"


def test_real_get_reads_chunks_and_reports_progress(monkeypatch: pytest.MonkeyPatch) -> None:
    real, opener = http_with(_Resp(b"x" * 95), monkeypatch)
    seen: list[tuple[int, int | None]] = []
    assert real.get(URL, max_bytes=1000, on_chunk=lambda n, t: seen.append((n, t))) == b"x" * 95
    assert seen[0] == (10, 95) and seen[-1] == (95, 95) and opener.opened == [URL]


def test_real_get_without_length_accepts_the_body(monkeypatch: pytest.MonkeyPatch) -> None:
    real, _ = http_with(_Resp(b"abc", length=None), monkeypatch)
    assert real.get(URL, max_bytes=100) == b"abc", asked


def test_real_get_oversize_with_and_without_length(monkeypatch: pytest.MonkeyPatch) -> None:
    real, _ = http_with(_Resp(b"x" * 50, length=5000), monkeypatch)  # announced too big
    with pytest.raises(DownloadError, match="too big"):
        real.get(URL, max_bytes=1000)
    resp = _Resp(b"x" * 5000, length=None, step=100)  # no Content-Length: stops while reading
    real, _ = http_with(resp, monkeypatch)
    with pytest.raises(DownloadError, match="too big"):
        real.get(URL, max_bytes=1000)
    assert resp.pos <= 1100  # it did not read the rest


def test_real_get_a_short_body_is_cut_short(monkeypatch: pytest.MonkeyPatch) -> None:
    real, _ = http_with(_Resp(b"x" * 40, length=100), monkeypatch)  # early EOF, no IncompleteRead
    with pytest.raises(DownloadError, match="cut short"):
        real.get(URL, max_bytes=1000)


def test_a_cut_short_download_is_never_cached(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real, _ = http_with(_Resp(rp2350_uf2()[:2048], length=len(rp2350_uf2())), monkeypatch)
    with pytest.raises(DownloadError, match="cut short"):
        download_firmware(FILE, real, root=tmp_path)
    assert not cache_path(FILE, tmp_path).exists() and not list(tmp_path.rglob("*.sha256"))


def test_real_get_cancel_between_chunks(monkeypatch: pytest.MonkeyPatch) -> None:
    resp = _Resp(b"x" * 100)
    real, _ = http_with(resp, monkeypatch)
    cancel = FlashCancel()
    seen: list[int] = []

    def on_chunk(n: int, total: int | None) -> None:
        seen.append(n)
        if n >= 30:
            cancel.cancel()

    with pytest.raises(DownloadError, match="cancelled"):
        real.get(URL, max_bytes=1000, on_chunk=on_chunk, cancel=cancel)
    assert seen[-1] < 100 and resp.pos < 100


def test_real_get_maps_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    real = UrllibHttp()

    class Bad:
        def open(self, req: object, timeout: float) -> None:
            raise urllib.error.URLError("offline")

    monkeypatch.setattr(real, "_opener", lambda: Bad())
    with pytest.raises(DownloadError, match=r"could not reach micropython\.org: offline"):
        real.get(URL, max_bytes=10)


@pytest.mark.parametrize(
    "target",
    [
        "http://micropython.org/download/x",
        "https://example.com/download/x",
        "https://micropython.org.example.com/download/x",
        "https://micropython.org:8443/download/x",
        "https://user@micropython.org/download/x",
        "https://micropython.org./download/x",
        "https://example.com\\@micropython.org/download/x",
        "https://micropython.org/other/x",
        "https://micropython.org/",
    ],
)
def test_redirects_and_urls_must_be_exactly_the_host(target: str) -> None:
    handler = _SameHostHttpsRedirects()
    req = urllib.request.Request(URL)
    with pytest.raises(DownloadError, match="refused a redirect"):
        handler.redirect_request(req, None, 302, "Found", {}, target)  # type: ignore[arg-type]
    with pytest.raises(DownloadError, match="only https"):
        UrllibHttp().get(target, max_bytes=10)


def test_a_redirect_through_a_real_opener(monkeypatch: pytest.MonkeyPatch) -> None:
    import io
    import urllib.response

    asked: list[str] = []

    class Stub(urllib.request.BaseHandler):
        handler_order = 100  # before the real HTTPSHandler: nothing may reach the network

        def https_open(self, req: urllib.request.Request) -> urllib.response.addinfourl:
            asked.append(req.full_url)
            if req.full_url == URL:
                hdrs = {"Location": "https://micropython.org/resources/firmware/moved.uf2"}
                return _reply(302, "Found", hdrs, req.full_url)
            if req.full_url.endswith("moved.uf2"):
                return _reply(200, "OK", {"Content-Length": "3"}, req.full_url, b"abc")
            return _reply(302, "Found", {"Location": "https://evil.example/x"}, req.full_url)

    def _reply(
        code: int, msg: str, hdrs: dict[str, str], url: str, body: bytes = b""
    ) -> urllib.response.addinfourl:
        import email.message

        m = email.message.Message()
        for k, v in hdrs.items():
            m[k] = v
        r = urllib.response.addinfourl(io.BytesIO(body), m, url, code)
        r.msg = msg  # type: ignore[attr-defined]
        return r

    real = UrllibHttp()
    monkeypatch.setattr(
        real, "_opener", lambda: urllib.request.build_opener(_SameHostHttpsRedirects, Stub)
    )
    assert real.get(URL, max_bytes=100) == b"abc", asked
    assert asked == [URL, "https://micropython.org/resources/firmware/moved.uf2"]
    asked.clear()
    with pytest.raises(DownloadError, match="refused a redirect"):
        real.get(f"{BASE}/resources/firmware/other.uf2", max_bytes=100)


def test_a_failed_cache_write_leaves_no_part_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    def boom(*a: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(DownloadError, match="could not save"):
        download_firmware(FILE, http_with_pico2(), root=tmp_path)
    assert list(tmp_path.rglob("*")) == [] or all(p.is_dir() for p in tmp_path.rglob("*"))


def test_a_bad_board_page_name_is_a_layout_error() -> None:
    from dataclasses import replace

    bad = replace(BOARDS["rp2350"], firmware_board="not a name/")
    with pytest.raises(DownloadError) as exc:
        list_firmware(bad, FakeHttp())
    assert exc.value.layout
