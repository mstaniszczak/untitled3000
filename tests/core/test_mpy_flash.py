"""core/mpy_flash.py: esptool plan, firmware checks, output parser, failure messages, UF2 drives."""

from __future__ import annotations

import struct
from pathlib import Path

import pytest

from untitled3000.core import mpy_flash as f
from untitled3000.core.mpy_boards import BOARDS


def uf2(blocks: int = 3, family: int | None = 0xE48BFF56, *, bad_block: int | None = None) -> bytes:
    out = b""
    for i in range(blocks):
        flags = f.UF2_FLAG_FAMILY if family is not None else 0
        start1 = 0 if i == bad_block else f.UF2_MAGIC_START1
        head = struct.pack(
            "<IIIIIIII",
            f.UF2_MAGIC_START0,
            start1,
            flags,
            0x10000000 + i * 256,
            256,
            i,
            blocks,
            family or 0,
        )
        out += head + bytes(476) + struct.pack("<I", f.UF2_MAGIC_END)
    return out


# -- plan ---------------------------------------------------------------------------------------
def test_plan_write_only() -> None:
    steps = f.plan_esptool(BOARDS["esp32"], "COM5", "C:/fw/a.bin", erase=False, baud=921600)
    assert [s.args for s in steps] == [
        (
            "--chip",
            "esp32",
            "--port",
            "COM5",
            "--baud",
            "921600",
            "write-flash",
            "0x1000",
            str(Path("C:/fw/a.bin").resolve()),
        )
    ]
    assert steps[0].phase == "writing"


def test_plan_erase_then_write_uses_board_offset() -> None:
    steps = f.plan_esptool(BOARDS["esp32s3"], "/dev/ttyACM0", "fw.bin", erase=True)
    assert [s.phase for s in steps] == ["erasing", "writing"]
    assert steps[0].args[-1] == "erase-flash"
    assert steps[1].args[-3:] == ("write-flash", "0x0", str(Path("fw.bin").resolve()))
    assert "esp32s3" in steps[1].args and str(f.DEFAULT_BAUD) in steps[1].args


def test_plan_rejects_bad_input() -> None:
    with pytest.raises(ValueError, match="esptool"):
        f.plan_esptool(BOARDS["rp2040"], "COM5", "a.uf2", erase=False)
    with pytest.raises(ValueError, match="port"):
        f.plan_esptool(BOARDS["esp32"], " ", "a.bin", erase=False)
    with pytest.raises(ValueError, match="baud"):
        f.plan_esptool(BOARDS["esp32"], "COM5", "a.bin", erase=False, baud=0)


@pytest.mark.parametrize(
    "port", ["", "  ", "-h", "--port", "@args.txt", "COM5\n--baud", "COM\x005"]
)
def test_plan_rejects_dangerous_ports(port: str) -> None:
    with pytest.raises(ValueError, match="port"):
        f.plan_esptool(BOARDS["esp32"], port, "a.bin", erase=False)


def test_plan_passes_the_firmware_as_an_absolute_path() -> None:
    steps = f.plan_esptool(BOARDS["esp32"], "COM5", "-weird.bin", erase=False)
    path = Path(steps[0].args[-1])
    assert path.is_absolute() and path.name == "-weird.bin"


def test_flash_method() -> None:
    assert f.flash_method(BOARDS["esp32c3"]) == "esptool"
    assert f.flash_method(BOARDS["rp2040w"]) == "uf2"


# -- firmware checks ----------------------------------------------------------------------------
def test_bin_ok_and_magic_warning() -> None:
    esp = BOARDS["esp32"]
    assert f.check_firmware(esp, "fw.BIN", 1000, b"\xe9\x03").ok
    check = f.check_firmware(esp, "fw.bin", 1000, b"MZ\x90")
    assert check.ok and "0xE9" in check.warnings[0]


@pytest.mark.parametrize(
    ("name", "size", "needle"),
    [
        ("fw.bin", 0, "empty"),
        ("fw.bin", f.MAX_FIRMWARE_BYTES + 1, "too big"),
        ("fw.uf2", 100, "needs a .bin"),
        ("fw.hex", 100, "needs a .bin"),
    ],
)
def test_bin_errors(name: str, size: int, needle: str) -> None:
    check = f.check_firmware(BOARDS["esp32"], name, size, b"\xe9")
    assert not check.ok and needle in check.errors[0]


def test_uf2_wrong_extension() -> None:
    check = f.check_firmware(BOARDS["rp2040"], "C:\\x\\fw.bin", 100, b"")
    assert not check.ok and "needs a .uf2" in check.errors[0] and "fw.bin" in check.errors[0]


def test_uf2_ok() -> None:
    data = uf2()
    assert f.check_firmware(BOARDS["rp2040"], "pico.uf2", len(data), data) == f.FirmwareCheck()


def test_uf2_structure_errors() -> None:
    rp = BOARDS["rp2040"]
    data = uf2()
    assert "multiple of 512" in f.check_firmware(rp, "a.uf2", 1000, data[:1000]).errors[0]
    bad = uf2(bad_block=1)
    assert "block 1" in f.check_firmware(rp, "a.uf2", len(bad), bad).errors[0]


def test_uf2_wrong_family_is_named() -> None:
    data = uf2(family=0xC47E5767)
    check = f.check_firmware(BOARDS["rp2040"], "a.uf2", len(data), data)
    assert not check.ok and "ESP32-S3" in check.errors[0]
    rp2350 = uf2(family=0xE48BFF59)
    assert "RP2350" in f.check_firmware(BOARDS["rp2040"], "a.uf2", len(rp2350), rp2350).errors[0]


def test_uf2_without_family_is_a_warning() -> None:
    data = uf2(family=None)
    check = f.check_firmware(BOARDS["rp2040"], "a.uf2", len(data), data)
    assert check.ok and check.warnings


# -- progress parser ----------------------------------------------------------------------------
def test_uf2_with_mixed_families_is_rejected() -> None:
    mixed = uf2(2) + uf2(1, family=0xC47E5767)
    check = f.check_firmware(BOARDS["rp2040"], "x.uf2", len(mixed), mixed)
    assert not check.ok and "mixes" in check.errors[0]
    # two RP families (one of them not accepted for the RP2040) are mixed too
    rp = uf2(2) + uf2(1, family=0xE48BFF59)
    assert not f.check_firmware(BOARDS["rp2040"], "x.uf2", len(rp), rp).ok


def test_progress_streams_do_not_interleave_in_a_line() -> None:
    p = f.EsptoolProgress()
    p.feed("Writing at 0x00001000... (1", "stdout")
    p.feed("Warning: something\n", "stderr")
    events = p.feed("0 %)\n", "stdout")
    assert [(e.phase, e.percent) for e in events] == [("writing", 10.0)]
    assert "Warning: something" in p.tail


def test_progress_reports_connecting_again_in_the_next_step() -> None:
    p = f.EsptoolProgress()
    assert p.feed("Connecting....") and not p.feed("..")
    p.next_step()
    assert [e.phase for e in p.feed("Connecting....")] == ["connecting"]


def feed_all(p: f.EsptoolProgress, text: str, size: int = 7) -> list[f.ProgressEvent]:
    out: list[f.ProgressEvent] = []
    data = text.encode()
    for i in range(0, len(data), size):  # split anywhere, also inside UTF-8 characters
        out += p.feed(data[i : i + size])
    return out + p.finish()


V4_OUTPUT = (
    "esptool.py v4.7\nSerial port COM5\nConnecting....___\nChip is ESP32-D0WDQ6\n"
    "Changing baud rate to 460800\nChanged.\nConfiguring flash size...\n"
    "Compressed 1234 bytes to 800...\n"
    "Writing at 0x00001000... (10 %)\rWriting at 0x00002000... (55 %)\r"
    "Writing at 0x00003000... (100 %)\n"
    "Wrote 1234 bytes (800 compressed) at 0x00001000 in 1.0 seconds\n"
    "Hash of data verified.\n\nLeaving...\nHard resetting via RTS pin...\n"
)


def test_progress_v4_style() -> None:
    p = f.EsptoolProgress()
    events = feed_all(p, V4_OUTPUT)
    phases = [e.phase for e in events]
    assert phases[0] == "connecting"
    assert phases.index("writing") < phases.index("verifying") < phases.index("resetting")
    writing = [e.percent for e in events if e.phase == "writing" and e.percent is not None]
    assert writing == sorted(writing) and 10 in writing and 55 in writing and 100 in writing
    assert "Hash of data verified." in p.tail and "Writing at" not in p.tail


def test_progress_v5_style_percent_with_bar() -> None:
    p = f.EsptoolProgress()
    events = feed_all(
        p,
        "Writing at 0x00001000 \u2501\u2501\u2501\u257a   25.5% 4096/16384\n"
        "Writing at 0x00002000 \u2501\u2501\u2501\u2501\u2501 100.0% 16384/16384\n",
    )
    assert [(e.phase, e.percent) for e in events] == [("writing", 25.5), ("writing", 100.0)]


def test_progress_connecting_from_partial_line_and_erase() -> None:
    p = f.EsptoolProgress()
    assert [e.phase for e in p.feed("Connecting....")] == ["connecting"]
    assert p.feed("_____") == []  # no repeat
    events = p.feed("\nErasing flash memory (this may take a while)...\nChip erase completed\n")
    assert [(e.phase, e.percent) for e in events] == [("erasing", None), ("erasing", 100.0)]


def test_progress_ignores_unknown_and_ansi() -> None:
    p = f.EsptoolProgress()
    assert p.feed("\x1b[32mSomething odd\x1b[0m\n\n   \n") == []
    assert p.tail == "Something odd"


def test_tail_is_bounded() -> None:
    p = f.EsptoolProgress(tail_lines=3)
    p.feed("".join(f"line {i}\n" for i in range(10)))
    assert p.tail.splitlines() == ["line 7", "line 8", "line 9"]


# -- failures -----------------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("output", "code"),
    [
        ("A fatal error occurred: Failed to connect to ESP32: No serial data received.", "connect"),
        ("A fatal error occurred: Timed out waiting for packet header", "connect"),
        ("Could not open COM5, the port is busy or doesn't exist.\n(PermissionError(13,", "port"),
        ("A fatal error occurred: This chip is ESP32-S3, not ESP32. Wrong chip argument?", "chip"),
        ("Lost connection, retrying...", "link"),
        ("A fatal error occurred: something new", "other"),
        ("", "other"),
    ],
)
def test_classify_failure(output: str, code: str) -> None:
    problem = f.classify_failure(output, 2)
    assert problem.code == code and problem.message
    if code == "chip" and "S3" in output:
        assert "ESP32-S3" in problem.message
    if output.endswith("something new"):
        assert "something new" in problem.message and "exit code 2" in problem.message


# -- UF2 drives ---------------------------------------------------------------------------------
INFO = "UF2 Bootloader v3.0\nModel: Raspberry Pi RP2\nBoard-ID: RPI-RP2\n"


def test_parse_info_and_find() -> None:
    drive = f.parse_uf2_info("E:\\", INFO)
    assert (drive.model, drive.board_id, drive.version) == ("Raspberry Pi RP2", "RPI-RP2", "v3.0")
    assert drive.is_rp2040 and "E:" in drive.label
    drives = f.find_uf2_drives([("C:\\", None), ("E:\\", INFO), ("F:\\", "")])
    assert [d.path for d in drives] == ["E:\\", "F:\\"]


def test_drives_for_board() -> None:
    pico = f.parse_uf2_info("E:\\", INFO)
    feather = f.parse_uf2_info("F:\\", "Model: Feather M4\nBoard-ID: SAMD51J19A-Feather-v0\n")
    rp2350 = f.parse_uf2_info("G:\\", "Model: Raspberry Pi RP2350\nBoard-ID: RP2350\n")
    assert [d.path for d in f.drives_for_board(BOARDS["rp2040"], [pico, feather, rp2350])] == [
        "E:\\"
    ]


# -- RP2350 UF2 files, new ESP chips ------------------------------------------------------------
ABS, DATA, ARM_S, RISCV = 0xE48BFF57, 0xE48BFF58, 0xE48BFF59, 0xE48BFF5A
RP2350_BOARDS = ("rp2350", "rp2350w")


def check_uf2_for(board: str, *parts: bytes) -> f.FirmwareCheck:
    data = b"".join(parts)
    return f.check_firmware(BOARDS[board], "fw.uf2", len(data), data)


@pytest.mark.parametrize("board", RP2350_BOARDS)
def test_rp2350_file_is_absolute_plus_one_family(board: str) -> None:
    # the shape of the real RPI_PICO2 files: one absolute block, then the image
    assert check_uf2_for(board, uf2(1, ABS), uf2(5, ARM_S)) == f.FirmwareCheck()
    assert check_uf2_for(board, uf2(1, ABS), uf2(5, RISCV)) == f.FirmwareCheck()
    assert check_uf2_for(board, uf2(1, ABS), uf2(1, DATA), uf2(5, ARM_S)) == f.FirmwareCheck()
    assert check_uf2_for(board, uf2(5, ARM_S)) == f.FirmwareCheck()  # no absolute block: fine


@pytest.mark.parametrize("board", RP2350_BOARDS)
def test_rp2350_board_rejects_other_files(board: str) -> None:
    rp2040 = check_uf2_for(board, uf2(3))
    assert not rp2040.ok and "RP2040" in rp2040.errors[0] and "not for RP2350" in rp2040.errors[0]
    only_abs = check_uf2_for(board, uf2(2, ABS))
    assert not only_abs.ok and "no RP2350 image" in only_abs.errors[0]
    both = check_uf2_for(board, uf2(1, ABS), uf2(2, ARM_S), uf2(2, RISCV))
    assert not both.ok and "mixes" in both.errors[0]
    esp = check_uf2_for(board, uf2(1, ABS), uf2(2, 0xC47E5767))
    assert not esp.ok and "ESP32-S3" in esp.errors[0]


def test_rp2040_board_rejects_an_rp2350_file_clearly() -> None:
    check = check_uf2_for("rp2040", uf2(1, ABS), uf2(4, ARM_S))
    assert not check.ok and "RP2350 (ARM)" in check.errors[0] and "mixes" not in check.errors[0]
    assert "absolute" not in check.errors[0]
    riscv = check_uf2_for("rp2040w", uf2(1, ABS), uf2(4, RISCV))
    assert "RISC-V" in riscv.errors[0]
    stray = check_uf2_for("rp2040", uf2(1, ABS), uf2(4))  # RP2040 image with an absolute block
    assert not stray.ok and "absolute" in stray.errors[0]
    assert not check_uf2_for("rp2040", uf2(2, ABS)).ok


def test_uf2_family_names() -> None:
    assert f.UF2_FAMILIES[ABS] == "RP2 (absolute)" and f.UF2_FAMILIES[0xE48BFF5B]


def test_plan_new_esp_boards() -> None:
    def args(board: str) -> tuple[str, ...]:
        return f.plan_esptool(BOARDS[board], "COM5", "fw.bin", erase=False)[-1].args

    fw = str(Path("fw.bin").resolve())
    base = ("--port", "COM5", "--baud", str(f.DEFAULT_BAUD), "write-flash")
    assert args("esp32c6") == ("--chip", "esp32c6", *base, "0x0", fw)
    assert args("esp32c5") == ("--chip", "esp32c5", *base, "0x2000", fw)
    assert args("esp8266") == ("--chip", "esp8266", *base, "--flash-size", "detect", "0x0", fw)
    assert f.flash_method(BOARDS["esp8266"]) == "esptool"
    assert f.flash_method(BOARDS["rp2350w"]) == "uf2"
    # the erase step has no write options
    erase = f.plan_esptool(BOARDS["esp8266"], "COM5", "fw.bin", erase=True)[0]
    assert erase.args[-1] == "erase-flash" and "--flash-size" not in erase.args


def esp_image(chip_id: int | None, size: int = 16) -> bytes:
    head = bytes([0xE9, 4, 2, 0x40]) + bytes(8)
    return (head + (chip_id or 0).to_bytes(2, "little") + bytes(size))[:size]


@pytest.mark.parametrize(
    ("board", "chip_id"),
    [
        ("esp32", 0),
        ("esp32s2", 2),
        ("esp32c3", 5),
        ("esp32s3", 9),
        ("esp32c6", 13),
        ("esp32c5", 23),
    ],
)
def test_esp_image_chip_id(board: str, chip_id: int) -> None:
    data = esp_image(chip_id)
    assert f.check_firmware(BOARDS[board], "fw.bin", 1000, data) == f.FirmwareCheck()


def test_esp_image_for_another_chip_is_an_error() -> None:
    data = esp_image(13)  # an ESP32-C6 image
    check = f.check_firmware(BOARDS["esp32c5"], "ESP32_GENERIC_C6.bin", 1000, data)
    assert not check.ok and "ESP32-C6" in check.errors[0] and "ESP32-C5" in check.errors[0]
    unknown = f.check_firmware(BOARDS["esp32"], "fw.bin", 1000, esp_image(99))
    assert not unknown.ok and "chip id 99" in unknown.errors[0]


def test_esp8266_image_is_checked_for_the_marker_only() -> None:
    assert f.check_firmware(BOARDS["esp8266"], "fw.bin", 1000, esp_image(13)).ok
    assert f.check_firmware(BOARDS["esp8266"], "fw.bin", 1000, esp_image(0)).warnings == ()
    assert f.check_firmware(BOARDS["esp8266"], "fw.bin", 1000, b"MZ" + bytes(14)).warnings


def test_drives_for_rp2350_boards() -> None:
    pico = f.parse_uf2_info("E:\\", INFO)
    pico2 = f.parse_uf2_info("G:\\", "Model: Raspberry Pi RP2350\nBoard-ID: RP2350\n")
    feather = f.parse_uf2_info("F:\\", "Model: Feather M4\nBoard-ID: SAMD51J19A-Feather-v0\n")
    assert pico2.is_rp2350 and not pico2.is_rp2040 and not pico.is_rp2350
    for board in RP2350_BOARDS:
        got = f.drives_for_board(BOARDS[board], [pico, feather, pico2])
        assert [d.path for d in got] == ["G:\\"]


def test_uf2_cut_at_a_block_boundary_is_rejected() -> None:
    whole = uf2(6)
    check = f.check_firmware(BOARDS["rp2040"], "a.uf2", 3 * 512, whole[: 3 * 512])
    assert not check.ok and "incomplete" in check.errors[0] and "cut short" in check.errors[0]
    cut = uf2(1, ABS) + uf2(6, ARM_S)[: 3 * 512]
    assert not check_uf2_for("rp2350", cut).ok
    assert check_uf2_for("rp2040", whole) == f.FirmwareCheck()


def test_uf2_count_may_include_the_absolute_block() -> None:
    # files whose numBlocks counts every block of the file, the absolute one too
    image = bytearray(uf2(5, ARM_S))
    for i in range(5):
        struct.pack_into("<I", image, i * 512 + 24, 6)
    absolute = bytearray(uf2(1, ABS))
    struct.pack_into("<I", absolute, 24, 6)
    assert check_uf2_for("rp2350", bytes(absolute), bytes(image)) == f.FirmwareCheck()
    short = bytes(absolute) + bytes(image)[: 4 * 512]  # one block missing: 5 of 6
    assert not check_uf2_for("rp2350", short).ok
