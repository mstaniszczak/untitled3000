"""GUI tests of "MicroPython: Flash Firmware…": the controller against a fake esptool
(``tests/fake_esptool.py``), a fake uv (the esptool environment), a temp folder as the BOOTSEL
drive and the fake board (the session that is closed before and reopened after the flash).
Nothing here touches a real port, a real board, the network or a real uv.

Marked ``gui`` (run on CI / on purpose: ``uv run pytest tests/ui -m gui -k flash``).
"""

from __future__ import annotations

import itertools
import json
import struct
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import wx

from tests.fake_firmware_http import BASE, FakeHttp, esp_image, page, rp2350_uf2
from tests.fake_micropython import FakeBoard
from tests.ui.conftest import pump
from untitled3000.core import mpy_flash, mpy_flash_ui
from untitled3000.services.micropython import register_fake

pytestmark = pytest.mark.gui

TESTS = Path(__file__).resolve().parents[1]
FAKE_UV = TESTS / "fake_uv.py"
FAKE_ESPTOOL = TESTS / "fake_esptool.py"
_names = itertools.count(1)


@pytest.fixture(autouse=True)
def _free_lock() -> Iterator[None]:
    yield
    mpy_flash_ui.LOCK._owner = None  # pyright: ignore[reportPrivateUsage]


@pytest.fixture
def board() -> Iterator[FakeBoard]:
    b = FakeBoard(files={"/boot.py": "", "/data.txt": "hello\n"}, reset_delay=0.2)
    b.test_port = f"fake:fl{next(_names)}"  # type: ignore[attr-defined]
    unregister = register_fake(b.test_port.split(":", 1)[1], b)  # type: ignore[attr-defined]
    yield b
    unregister()
    b.close()


class Rig:
    """The window with its flash controller wired to the fakes, and what the UI said."""

    def __init__(self, frame: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from untitled3000.services.micropython.flash import EsptoolEnv
        from untitled3000.ui.micropython import dialogs

        self.frame = frame
        self.tmp = tmp_path
        self.messages: list[str] = []
        self.questions: list[str] = []
        self.failures: list[dict[str, Any]] = []
        self.answer = True
        self.retry = False
        self.esptool_log = tmp_path / "esptool.jsonl"
        monkeypatch.setenv("FAKE_ESPTOOL_LOG", str(self.esptool_log))
        monkeypatch.setenv("FAKE_UV_LOG", str(tmp_path / "uv.jsonl"))
        self.ctl = frame.micropython.flash_controller()
        self.ctl.env = EsptoolEnv(
            tmp_path / "cache" / "mpy-tools",
            uv=lambda: [sys.executable, str(FAKE_UV)],
            env={"UV_CACHE_DIR": str(tmp_path / "uv-cache")},
        )
        self.ctl.esptool_cmd = [sys.executable, str(FAKE_ESPTOOL)]
        monkeypatch.setattr(
            frame,
            "set_status_action",
            lambda m, a, timeout=60.0, polite=False: self.messages.append(m),
        )
        monkeypatch.setattr(
            frame, "set_status_message", lambda m, timeout=4.0: self.messages.append(m)
        )
        monkeypatch.setattr(frame, "show_error", lambda m: self.messages.append(m))

        def confirm(parent: Any, message: str, *, action: str = "OK") -> bool:
            self.questions.append(message)
            return self.answer

        def failure(parent: Any, message: str, hint: str, log: str, *, retry: bool = False) -> bool:
            self.failures.append({"message": message, "hint": hint, "log": log, "retry": retry})
            return False

        monkeypatch.setattr(dialogs, "confirm", confirm)
        monkeypatch.setattr(dialogs, "show_flash_failure", failure)
        self.dialogs = dialogs

    @property
    def bridge(self) -> Any:
        return self.frame.micropython

    def esptool_calls(self) -> list[list[str]]:
        if not self.esptool_log.exists():
            return []
        lines = self.esptool_log.read_text(encoding="utf-8").splitlines()
        return [json.loads(ln) for ln in lines]

    def say(self, needle: str) -> bool:
        return any(needle in m for m in self.messages)

    def finished(self) -> bool:
        return not self.ctl.active and self.ctl.last_result is not None


@pytest.fixture
def rig(u3k, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Rig:
    return Rig(u3k, tmp_path, monkeypatch)


def connect(frame: Any, board: FakeBoard) -> Any:
    from untitled3000.core.settings import parse_settings_object

    mp = {"port": board.test_port, "reconnect_auto_s": 0}  # type: ignore[attr-defined]
    frame.app.settings.set_layer("user", parse_settings_object({"micropython": mp}))
    assert frame.run_command("micropython.connect")
    br = frame.micropython
    assert pump(lambda: br.state == "connected" and not br.busy, timeout=10), br.state
    return br


def bin_file(tmp: Path) -> Path:
    p = tmp / "fw.bin"
    p.write_bytes(b"\xe9" + bytes(2000))
    return p


def uf2_file(tmp: Path) -> Path:
    out = b""
    for i in range(20):
        head = struct.pack(
            "<IIIIIIII",
            mpy_flash.UF2_MAGIC_START0,
            mpy_flash.UF2_MAGIC_START1,
            mpy_flash.UF2_FLAG_FAMILY,
            0x10000000 + i * 256,
            256,
            i,
            20,
            0xE48BFF56,
        )
        out += head + bytes(476) + struct.pack("<I", mpy_flash.UF2_MAGIC_END)
    p = tmp / "pico.uf2"
    p.write_bytes(out)
    return p


def request(rig: Rig, board: FakeBoard, **kw: Any) -> Any:
    from untitled3000.ui.micropython.flash import FlashRequest

    return FlashRequest("esp32", bin_file(rig.tmp), port=board.test_port, **kw)  # type: ignore[attr-defined]


def available(frame: Any, command_id: str) -> bool:
    info = frame.app.registry.get(command_id)
    return info is not None and frame.app.registry.is_available(
        info, frame.command_context("api", None)
    )


# ------------------------------------------------------------------------------ tests


def test_commands_exist_and_cancel_is_disabled_when_idle(rig: Rig) -> None:
    frame = rig.frame
    assert available(frame, "micropython.flash_firmware")
    assert not available(frame, "micropython.cancel_flash")
    assert frame.command_context("api", None).keys.get("micropython_flashing") is False


def test_esp_flash_closes_the_session_and_reconnects(rig: Rig, board: FakeBoard) -> None:
    br = connect(rig.frame, board)
    req = request(rig, board)
    rig.ctl.begin(req)
    assert br.flashing
    assert not available(rig.frame, "micropython.flash_firmware")  # one flash at a time
    assert available(rig.frame, "micropython.cancel_flash")
    assert rig.frame.command_context("api", None).keys["micropython_flashing"] is True
    assert pump(rig.finished, timeout=30), rig.messages
    assert rig.ctl.last_result.ok, rig.ctl.last_result
    assert pump(lambda: br.state == "connected", timeout=15), br.state  # REPL is back
    assert not br.flashing
    assert rig.say("Flashing ESP32 (WROOM, DevKitC):") and rig.say("flashed")
    calls = rig.esptool_calls()
    assert calls and "write-flash" in calls[-1] and "esp32" in calls[-1]
    assert "erase-flash" not in {a for c in calls for a in c}


def test_other_operations_refuse_while_flashing(rig: Rig, board: FakeBoard, monkeypatch) -> None:
    monkeypatch.setenv("FAKE_ESPTOOL_MODE", "slow")
    br = connect(rig.frame, board)
    rig.ctl.begin(request(rig, board))
    assert pump(lambda: rig.ctl.phase == "writing", timeout=30), rig.ctl.phase
    br.repl_send("1+1\r")
    br.run_source("print(1)", None, "x.py")
    br.connect()
    assert sum("being flashed" in m for m in rig.messages) >= 3, rig.messages
    assert br.session is not None and not br.session.connected  # released for esptool
    rig.ctl.request_cancel()
    assert pump(rig.finished, timeout=20)


def test_erase_option_runs_erase_first(rig: Rig, board: FakeBoard) -> None:
    rig.ctl.begin(request(rig, board, erase=True))
    assert pump(rig.finished, timeout=30), rig.messages
    flat = [c for c in rig.esptool_calls()]
    assert "erase-flash" in flat[0] and "write-flash" in flat[1]


def test_failure_shows_the_log_and_the_hint(rig: Rig, board: FakeBoard, monkeypatch) -> None:
    monkeypatch.setenv("FAKE_ESPTOOL_MODE", "connect")
    rig.ctl.begin(request(rig, board))
    assert pump(lambda: bool(rig.failures), timeout=30), rig.messages
    (f,) = rig.failures
    assert "Failed to connect" in f["log"]
    assert "BOOT" in f["hint"] and "data" in f["hint"]
    assert not f["retry"]
    assert not rig.ctl.active
    assert rig.ctl.last_result.status == "failed"


def test_environment_failure_offers_retry(rig: Rig, board: FakeBoard, monkeypatch) -> None:
    monkeypatch.setenv("FAKE_UV_FAIL", "any")
    rig.ctl.begin(request(rig, board))
    assert pump(lambda: bool(rig.failures), timeout=30), rig.messages
    assert rig.failures[0]["retry"] and "esptool" in rig.failures[0]["message"]
    assert not rig.ctl.active


def test_cancel_asks_and_stops(rig: Rig, board: FakeBoard, monkeypatch) -> None:
    monkeypatch.setenv("FAKE_ESPTOOL_MODE", "slow")
    rig.ctl.begin(request(rig, board))
    assert pump(lambda: rig.ctl.phase == "writing", timeout=30), rig.ctl.phase
    rig.answer = False  # "no": keeps flashing
    assert rig.frame.run_command("micropython.cancel_flash")
    assert "without" in rig.questions[-1]
    assert rig.ctl.active
    rig.answer = True
    assert rig.frame.run_command("micropython.cancel_flash")
    assert pump(rig.finished, timeout=20)
    assert rig.ctl.last_result.status == "cancelled"
    assert "without working firmware" in rig.ctl.last_result.message
    assert not rig.ctl.active and not rig.bridge.flashing


def test_start_confirms_with_board_port_and_erase(rig: Rig, board: FakeBoard, monkeypatch) -> None:
    req = request(rig, board, erase=True)
    monkeypatch.setattr(rig.dialogs, "flash_firmware", lambda parent, ctl: req)
    rig.answer = False
    assert rig.frame.run_command("micropython.flash_firmware")
    (q,) = rig.questions
    assert "ESP32" in q and board.test_port in q and "erases all files" in q  # type: ignore[attr-defined]
    assert not rig.ctl.active and rig.esptool_calls() == []  # declined: nothing ran


def test_uf2_copy_to_the_bootsel_drive(rig: Rig, tmp_path: Path) -> None:
    from untitled3000.ui.micropython.flash import FlashRequest

    drive = tmp_path / "RPI-RP2"
    drive.mkdir()
    (drive / "INFO_UF2.TXT").write_text(
        "UF2 Bootloader v3.0\nModel: Raspberry Pi RP2\nBoard-ID: RPI-RP2\n", encoding="utf-8"
    )
    fw = uf2_file(tmp_path)
    rig.ctl.drive_roots = lambda: [str(drive)]
    rig.ctl.begin(FlashRequest("rp2040", fw, drive=str(drive)))
    assert pump(rig.finished, timeout=20), rig.messages
    assert rig.ctl.last_result.ok
    assert (drive / "pico.uf2").read_bytes() == fw.read_bytes()
    assert rig.esptool_calls() == []  # no esptool for a Pico
    assert rig.say("Raspberry Pi Pico") or rig.say("flashed")


def test_closing_the_window_asks_while_flashing(rig: Rig, board: FakeBoard, monkeypatch) -> None:
    monkeypatch.setenv("FAKE_ESPTOOL_MODE", "slow")
    assert rig.frame.ext.close_warnings() == []
    rig.ctl.begin(request(rig, board))
    assert pump(lambda: rig.ctl.phase == "writing", timeout=30), rig.ctl.phase
    warnings = rig.frame.ext.close_warnings()
    assert warnings and "board without" in warnings[0]
    rig.ctl.close()  # what the bridge does once the user confirmed the close
    assert not rig.ctl.active


def test_dialog_preselects_board_and_validates_the_file(rig: Rig, board: FakeBoard) -> None:
    from untitled3000.ui.micropython.flash import FlashDialog

    br = connect(rig.frame, board)
    rig.ctl.drive_roots = lambda: []
    dlg = FlashDialog(rig.frame, rig.ctl)
    try:
        board_now = dlg.selected_board()
        assert board_now is not None and board_now.id == "rp2040"  # from the connected device
        assert not dlg.flash_button.IsEnabled()
        dlg.board.SetSelection(1 + [b.id for b in dlg._boards].index("esp32"))  # pyright: ignore[reportPrivateUsage]
        dlg._board_changed()  # pyright: ignore[reportPrivateUsage]
        assert pump(lambda: dlg.port.GetValue() != "", timeout=10)  # the connected port
        assert br.port in dlg.port.GetValue() or board.test_port in dlg.port.GetValue()  # type: ignore[attr-defined]
        dlg.firmware.SetValue(str(rig.tmp / "missing.bin"))
        assert pump(lambda: "Cannot read" in dlg.check.GetLabel(), timeout=10), dlg.check.GetLabel()
        assert not dlg.flash_button.IsEnabled()
        dlg.firmware.SetValue(str(bin_file(rig.tmp)))
        assert pump(lambda: dlg.flash_button.IsEnabled(), timeout=10), dlg.reason.GetLabel()
        req = dlg.build_request()
        assert req is not None and req.board == "esp32" and req.baud == 460800 and not req.erase
        dlg.erase.SetValue(True)
        dlg.baud.SetSelection(1)
        again = dlg.build_request()
        assert again is not None and again.erase and again.baud == 115200
    finally:
        dlg.Destroy()


def test_dialog_preselects_nothing_for_the_default_fallback(rig: Rig) -> None:
    from untitled3000.ui.micropython.flash import FlashDialog

    dlg = FlashDialog(rig.frame, rig.ctl)
    try:
        assert dlg.selected_board() is None  # not connected, no setting: only the default
        assert not dlg.flash_button.IsEnabled()
        assert "board" in dlg.reason.GetLabel()
    finally:
        dlg.Destroy()


def test_dialog_for_a_pico_lists_the_bootsel_drive(rig: Rig, tmp_path: Path) -> None:
    from untitled3000.ui.micropython.flash import FlashDialog

    drive = tmp_path / "RPI-RP2"
    drive.mkdir()
    (drive / "INFO_UF2.TXT").write_text("Model: Raspberry Pi RP2\nBoard-ID: RPI-RP2\n")
    roots: list[str] = []
    rig.ctl.drive_roots = lambda: list(roots)
    dlg = FlashDialog(rig.frame, rig.ctl)
    try:
        dlg.board.SetSelection(1 + [b.id for b in dlg._boards].index("rp2040"))  # pyright: ignore[reportPrivateUsage]
        dlg._board_changed()  # pyright: ignore[reportPrivateUsage]
        assert pump(lambda: "BOOTSEL" in dlg.drive_help.GetLabel(), timeout=10)  # none yet: help
        roots.append(str(drive))
        dlg.refresh_drives.Command(wx.CommandEvent(wx.wxEVT_BUTTON))
        assert pump(lambda: dlg.drive.GetCount() == 1, timeout=10)
        dlg.firmware.SetValue(str(uf2_file(tmp_path)))
        assert pump(lambda: dlg.flash_button.IsEnabled(), timeout=10), dlg.reason.GetLabel()
        req = dlg.build_request()
        assert req is not None and req.drive == str(drive) and req.port == ""
        assert not dlg.esp_panel.IsShown() and dlg.uf2_panel.IsShown()
    finally:
        dlg.Destroy()


# -- the optional firmware download (the fake HTTP layer; nothing touches the network) ------------
PICO2_PAGE = f"{BASE}/download/RPI_PICO2/"
PICO2_ARM = f"{BASE}/resources/firmware/RPI_PICO2-20260824-v1.29.0.uf2"
PICO2_RISCV = f"{BASE}/resources/firmware/RPI_PICO2-RISCV-20260824-v1.29.0.uf2"


def drive_download_dialog(dlg: Any, ready: Any, act: Any, *, limit: float = 20.0) -> list[str]:
    """While the Download dialog is modal: once ``ready(sub)`` holds run ``act(sub)``. Returns
    a list that is non-empty when the dialog was never ready (and was closed for it)."""
    import time

    problems: list[str] = []
    deadline = time.monotonic() + limit
    done = False

    def poll() -> None:
        nonlocal done
        sub = dlg.download_dialog
        if sub is None:
            wx.CallLater(30, poll)
            return
        if ready(sub) and not done:
            done = True
            act(sub)
        elif time.monotonic() > deadline:
            problems.append(f"download dialog never ready: {sub.status.GetLabel()!r}")
            sub.EndModal(wx.ID_CANCEL)
        elif not done:
            wx.CallLater(30, poll)

    wx.CallLater(30, poll)
    return problems


def click(button: wx.Button) -> None:
    button.Command(wx.CommandEvent(wx.wxEVT_BUTTON, button.GetId()))


def pico2_dialog(rig: Rig, tmp_path: Path, http: FakeHttp) -> Any:
    from untitled3000.ui.micropython.flash import FlashDialog

    rig.ctl.http = http
    rig.ctl.firmware_cache = tmp_path / "fwcache"
    rig.ctl.drive_roots = lambda: []
    dlg = FlashDialog(rig.frame, rig.ctl)
    dlg.board.SetSelection(1 + [b.id for b in dlg._boards].index("rp2350"))  # pyright: ignore[reportPrivateUsage]
    dlg._board_changed()  # pyright: ignore[reportPrivateUsage]
    return dlg


def test_download_button_needs_a_board(rig: Rig) -> None:
    from untitled3000.ui.micropython.flash import FlashDialog

    dlg = FlashDialog(rig.frame, rig.ctl)
    try:
        assert dlg.selected_board() is None and not dlg.download.IsEnabled()
        dlg.board.SetSelection(1 + [b.id for b in dlg._boards].index("esp8266"))  # pyright: ignore[reportPrivateUsage]
        dlg._board_changed()  # pyright: ignore[reportPrivateUsage]
        assert dlg.download.IsEnabled()
    finally:
        dlg.Destroy()


def test_download_a_pico2_variant_and_use_it(rig: Rig, tmp_path: Path) -> None:
    drive = tmp_path / "RP2350"
    drive.mkdir()
    (drive / "INFO_UF2.TXT").write_text("Model: Raspberry Pi RP2350\nBoard-ID: RP2350\n")
    http = FakeHttp(
        {
            PICO2_PAGE: page("RPI_PICO2"),
            PICO2_ARM: rp2350_uf2(),
            PICO2_RISCV: rp2350_uf2(riscv=True),
        }
    )
    dlg = pico2_dialog(rig, tmp_path, http)
    rig.ctl.drive_roots = lambda: [str(drive)]
    try:
        click(dlg.refresh_drives)
        assert pump(lambda: dlg.drive.GetCount() == 1, timeout=10)
        seen: dict[str, Any] = {}

        def ready(sub: Any) -> bool:
            return sub.release.GetCount() > 0 and sub.download_button.IsEnabled()

        def act(sub: Any) -> None:
            seen["releases"] = [sub.release.GetString(i) for i in range(sub.release.GetCount())]
            seen["variants"] = [sub.variant.GetString(i) for i in range(sub.variant.GetCount())]
            seen["variant_shown"] = sub.variant.IsShown()
            sub.variant.SetSelection(1)  # RISC-V
            click(sub.download_button)

        problems = drive_download_dialog(dlg, ready, act)
        click(dlg.download)  # modal: returns when the sub dialog closed
        assert not problems, problems
        assert seen["releases"][0].startswith("v1.29.0") and "stable" in seen["releases"][0]
        assert not any("preview" in r for r in seen["releases"])  # previews are opt-in
        assert seen["variants"] == ["Standard", "RISC-V"] and seen["variant_shown"]
        cached = (
            tmp_path
            / "fwcache"
            / "mpy-firmware"
            / "RPI_PICO2"
            / "RPI_PICO2-RISCV-20260824-v1.29.0.uf2"
        )
        assert dlg.firmware.GetValue() == str(cached) and cached.read_bytes() == rp2350_uf2(True)
        assert http.log == [PICO2_PAGE, PICO2_RISCV]  # only on the click, the chosen file only
        assert (
            "sha256" in dlg.source_note.GetLabel() and "no checksum" in dlg.source_note.GetLabel()
        )
        assert pump(lambda: dlg.flash_button.IsEnabled(), timeout=10), dlg.reason.GetLabel()
        assert "looks right" in dlg.check.GetLabel()
        req = dlg.build_request()
        assert req is not None and req.board == "rp2350" and req.firmware == cached
        assert req.drive == str(drive)
        dlg.firmware.SetValue(str(tmp_path / "other.uf2"))  # a chosen file: no download note
        assert dlg.source_note.GetLabel() == ""
    finally:
        dlg.Destroy()


def test_download_for_the_wrong_chip_is_refused_by_the_file_checks(
    rig: Rig, tmp_path: Path
) -> None:
    from untitled3000.ui.micropython.flash import FlashDialog

    c5_page = f"{BASE}/download/ESP32_GENERIC_C5/"
    c5_file = f"{BASE}/resources/firmware/ESP32_GENERIC_C5-20260824-v1.29.0.bin"
    html = b'<a href="/resources/firmware/ESP32_GENERIC_C5-20260824-v1.29.0.bin">c5</a>'
    http = FakeHttp({c5_page: html, c5_file: esp_image(13)})  # the site's file is a C6 image
    rig.ctl.http = http
    rig.ctl.firmware_cache = tmp_path / "fwcache"
    dlg = FlashDialog(rig.frame, rig.ctl)
    try:
        dlg.board.SetSelection(1 + [b.id for b in dlg._boards].index("esp32c5"))  # pyright: ignore[reportPrivateUsage]
        dlg._board_changed()  # pyright: ignore[reportPrivateUsage]
        problems = drive_download_dialog(
            dlg, lambda sub: sub.download_button.IsEnabled(), lambda sub: click(sub.download_button)
        )
        click(dlg.download)
        assert not problems, problems
        assert pump(lambda: "image for the ESP32-C6" in dlg.check.GetLabel(), timeout=10), (
            dlg.check.GetLabel()
        )
        assert not dlg.flash_button.IsEnabled()
    finally:
        dlg.Destroy()


def test_changed_page_layout_offers_the_page_in_the_browser(
    rig: Rig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from untitled3000.ui import external

    opened: list[str] = []
    monkeypatch.setattr(external, "open_external", lambda url, *a, **k: opened.append(url))
    http = FakeHttp({PICO2_PAGE: page("CHANGED_LAYOUT")})
    dlg = pico2_dialog(rig, tmp_path, http)
    try:
        seen: dict[str, Any] = {}

        def act(sub: Any) -> None:
            seen["status"] = " ".join(sub.status.GetLabel().split())  # GTK wraps with newlines
            seen["download"] = sub.download_button.IsEnabled()
            click(sub.page_button)
            sub.EndModal(wx.ID_CANCEL)

        problems = drive_download_dialog(dlg, lambda sub: "layout" in sub.status.GetLabel(), act)
        click(dlg.download)
        assert not problems, problems
        assert "layout" in seen["status"] and "open the page" in seen["status"]
        assert seen["download"] is False
        assert opened == [PICO2_PAGE]
        assert http.log == [PICO2_PAGE]  # no guessed URL was tried
        assert dlg.firmware.GetValue() == ""
    finally:
        dlg.Destroy()


def test_a_failed_download_says_why_and_changes_nothing(rig: Rig, tmp_path: Path) -> None:
    http = FakeHttp({PICO2_PAGE: page("RPI_PICO2")})  # the file itself answers 404
    dlg = pico2_dialog(rig, tmp_path, http)
    try:
        seen: dict[str, Any] = {}

        def act(sub: Any) -> None:
            click(sub.download_button)

            def after() -> None:
                seen["status"] = " ".join(sub.status.GetLabel().split())  # GTK wraps with newlines
                seen["again"] = sub.download_button.IsEnabled()
                sub.EndModal(wx.ID_CANCEL)

            def wait() -> None:
                if "failed" in sub.status.GetLabel():
                    after()
                else:
                    wx.CallLater(30, wait)

            wx.CallLater(30, wait)

        problems = drive_download_dialog(dlg, lambda sub: sub.download_button.IsEnabled(), act)
        click(dlg.download)
        assert not problems, problems
        assert "failed" in seen["status"] and "404" in seen["status"] and seen["again"]
        assert dlg.firmware.GetValue() == ""
        assert not (tmp_path / "fwcache").exists()
    finally:
        dlg.Destroy()


def test_download_button_stays_off_for_an_invalid_page_name(rig: Rig) -> None:
    from untitled3000.core.mpy_boards import BOARDS, register
    from untitled3000.core.mpy_boards.data import RP2350
    from untitled3000.ui.micropython.flash import FlashDialog

    register({**RP2350, "id": "badpage", "aliases": (), "firmware_board": "no good/name"})
    try:
        dlg = FlashDialog(rig.frame, rig.ctl)
        try:
            dlg.board.SetSelection(1 + [b.id for b in dlg._boards].index("badpage"))  # pyright: ignore[reportPrivateUsage]
            dlg._board_changed()  # pyright: ignore[reportPrivateUsage]
            assert not dlg.download.IsEnabled()
            dlg._download()  # pyright: ignore[reportPrivateUsage]  # a no-op, no exception
        finally:
            dlg.Destroy()
    finally:
        BOARDS.pop("badpage", None)
