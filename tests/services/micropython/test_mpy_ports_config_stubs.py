from __future__ import annotations

from pathlib import Path

import pytest

from untitled3000.core import jsonc
from untitled3000.core.paths import package_data_dir
from untitled3000.core.settings import Settings, parse_settings_object
from untitled3000.services.micropython import (
    DeviceInfo,
    PortError,
    PortInfo,
    Target,
    open_link,
    resolve_port,
    settings_from,
    stub_advice,
    target_from,
)
from untitled3000.services.micropython.ports import guess_board
from untitled3000.services.micropython.stubs import board_name


def test_guess_board() -> None:
    assert guess_board(0x2E8A, 0x0005) == ("Raspberry Pi Pico (MicroPython)", 95)
    assert guess_board(0x2E8A, 0x1234)[1] == 80
    assert guess_board(0xF055, 0x9802)[1] == 100
    assert guess_board(0x10C4, 0xEA60)[1] == 60
    assert guess_board(0x1234, 0x5678) == (None, 20)
    assert guess_board(None, None) == (None, 0)


def _port(dev: str, vid: int | None = None, pid: int | None = None) -> PortInfo:
    board, score = guess_board(vid, pid)
    return PortInfo(dev, "desc", vid, pid, board=board, score=score)


def test_resolve_port() -> None:
    ports = [_port("COM1"), _port("COM3", 0x1234, 1), _port("COM7", 0x2E8A, 5)]
    assert resolve_port("auto", ports) == "COM7"
    assert resolve_port("", ports) == "COM7"
    assert resolve_port("COM9", ports) == "COM9"
    assert resolve_port("auto", [_port("COM1"), _port("COM3", 0x1234, 1)]) == "COM3"
    assert resolve_port("auto", [_port("COM1")]) is None
    assert resolve_port("auto", [PortInfo("fake:x", "f", score=90)]) is None


def test_port_info_label() -> None:
    p = _port("COM7", 0x2E8A, 5)
    assert p.likely_micropython and p.usb_id == "2e8a:0005"
    assert p.label == "COM7 — Raspberry Pi Pico (MicroPython) (2e8a:0005)"
    assert PortInfo("COM1", "Communications Port").label == "COM1 — Communications Port"


def test_open_link_errors() -> None:
    with pytest.raises(PortError, match="no such fake"):
        open_link("fake:nobody")
    with pytest.raises(PortError, match="socket://host:port"):
        open_link("socket://nohost")
    with pytest.raises(PortError):
        open_link("socket://127.0.0.1:1")  # nothing listens
    with pytest.raises(PortError):
        open_link("COM250")


def test_settings_defaults_match_the_shipped_file() -> None:
    data = parse_settings_object(jsonc.load(package_data_dir() / "default_settings.jsonc"))
    s = Settings()
    s.set_layer("default", data)
    shipped = settings_from(s.get)
    assert shipped == settings_from(lambda k, d: d)
    assert shipped.baudrate == 115200 and shipped.run_timeout is None
    target = target_from(s.get)
    assert target == target_from(lambda k, d: d)
    assert target.name == "default" and target.port == "auto" and target.board == ""
    assert "typings/" in target.sync_exclude


def test_settings_project_overrides_and_validation(tmp_path: Path) -> None:
    values = {
        "micropython.port": "COM5",
        "micropython.baudrate": "fast",
        "micropython.run_timeout_s": 30,
    }
    project = {"sync_root": "firmware", "device_root": "/app", "sync_exclude": "*.md", "port": 7}
    s = settings_from(lambda k, d: values.get(k, d), project)
    t = target_from(lambda k, d: values.get(k, d), project)
    assert t.port == "COM5"  # project value of the wrong type → the user value stays
    assert s.baudrate == 115200
    assert s.run_timeout == 30.0
    assert t.sync_exclude == ("*.md",)
    assert t.local_root(tmp_path) == tmp_path / "firmware"
    m = t.mapper(tmp_path, stdin_path=tmp_path / "x.py")
    assert m.to_local("/app/lib/a.py") == tmp_path / "firmware" / "lib" / "a.py"
    assert m.to_local("<stdin>") == tmp_path / "x.py"
    assert Target().local_root(tmp_path) == tmp_path


def test_board_setting_user_and_project_override() -> None:
    assert target_from(lambda k, d: d).board == ""
    assert target_from(lambda k, d: "esp32s3" if k == "micropython.board" else d).board == (
        "esp32s3"
    )
    user = lambda k, d: "esp32s3" if k == "micropython.board" else d  # noqa: E731
    assert target_from(user, {"board": "pico"}).board == "pico"  # the project wins
    assert target_from(user, {"board": 3}).board == "esp32s3"  # wrong type: user value stays
    assert target_from(user, {"board": ""}).board == ""  # "" in the project = detect again


def test_board_written_where_the_project_reads_it(tmp_path: Path) -> None:
    """``micropython.select_board`` edits the project file's ``"micropython"`` object (the
    comments stay) and ``Project`` reads the value back as the project override."""
    from untitled3000.core.project import load_project_config
    from untitled3000.services.settings_writer import write_setting

    f = tmp_path / ".untitled" / "project.json"
    f.parent.mkdir()
    f.write_text('{\n  // mine\n  "micropython": {"port": "COM7"}\n}\n', encoding="utf-8")
    assert write_setting(f, ["micropython", "board"], "esp32s3", scope="user")
    text = f.read_text(encoding="utf-8")
    assert "// mine" in text and '"port": "COM7"' in text
    cfg, err = load_project_config(f)
    assert err is None and cfg.micropython == {"port": "COM7", "board": "esp32s3"}
    assert target_from(lambda k, d: d, cfg.micropython).board == "esp32s3"
    assert write_setting(f, ["micropython", "board"], "", scope="user")  # "" = detect again
    assert target_from(lambda k, d: "pico", load_project_config(f)[0].micropython).board == ""
    new = tmp_path / "other.json"  # a missing file / section is created
    assert write_setting(new, ["micropython", "board"], "s3", scope="user")
    assert load_project_config(new)[0].micropython == {"board": "s3"}


def _info(platform: str, machine: str, version: tuple[int, int, int] = (1, 24, 1)) -> DeviceInfo:
    return DeviceInfo("micropython", version, machine, platform, has_hashlib=True)


def test_stub_advice() -> None:
    a = stub_advice(_info("rp2", "Raspberry Pi Pico W with RP2040"))
    assert a.package == "micropython-rp2-stubs"
    assert a.requirement == "micropython-rp2-stubs==1.24.*"
    assert a.board_package == "micropython-rp2-rpi_pico_w-stubs"
    assert any("--target typings" in c for c in a.install_commands)
    assert a.pyright_settings["basedpyright"]["analysis"]["stubPath"] == "typings"
    assert "micropython-rp2-stubs==1.24.*" in a.text and "sync_exclude" in a.text
    b = stub_advice(_info("pyboard", "PYBv1.1 with STM32F405RG", (1, 22, 0)))
    assert b.package == "micropython-stm32-stubs" and b.version == "1.22"
    assert b.board_package == "micropython-stm32-pybv11-stubs"
    c = stub_advice(_info("esp32", "Generic ESP32S3 module with ESP32S3"))
    assert c.board_package == "micropython-esp32-esp32_generic_s3-stubs"
    d = stub_advice(_info("renesas-ra", "Some RA board"))
    assert d.package == "micropython-renesas_ra-stubs" and d.board_package is None


def test_board_names() -> None:
    assert board_name("Raspberry Pi Pico2 with RP2350") == "rpi_pico2"
    assert board_name("Raspberry Pi Pico 2 W with RP2350") == "rpi_pico2_w"
    assert board_name("Raspberry Pi Pico with RP2040") == "rpi_pico"
    assert board_name("Generic ESP32 module with ESP32") == "esp32_generic"
    assert board_name("unknown") is None


def test_port_pattern_matches_the_name_literally() -> None:
    """Review: a Windows device path (COM10 and up) went into list_ports.grep as a regex."""
    import re

    from untitled3000.services.micropython.ports import port_pattern

    for name in ("COM3", r"\\.\COM10", "/dev/ttyUSB0", "a+b(1)"):
        assert re.search(port_pattern(name), name, re.I), name
    assert not re.search(port_pattern("COM1"), "COM10", re.I)


def test_targets_today_one_implicit_target(caplog: pytest.LogCaptureFixture) -> None:
    from untitled3000.services.micropython import active_target, targets_from

    targets = targets_from(lambda k, d: d)
    assert len(targets) == 1 and targets[0].name == "default"
    assert targets[0].sync_exclude and targets[0].device_root == "/"
    assert not targets[0].mpy_compile and targets[0].mpy_exclude == ("main.py", "boot.py")
    assert active_target(targets) is targets[0]
    assert active_target(targets, "elsewhere") is targets[0]  # unknown name: the first one
    # a "targets" key is not read yet; a stray one changes nothing
    assert targets_from(lambda k, d: d, {"targets": [{"name": "x"}]}) == targets
    with caplog.at_level("WARNING"):
        t = target_from(
            lambda k, d: d,
            {"sync_root": 5, "device_root": None, "mpy_opt_level": 9, "mpy_compile": "yes"},
        )
    assert t == targets[0]  # every invalid value keeps today's fallback
    assert caplog.text.count("invalid value") == 4
    assert target_from(lambda k, d: d, {"mpy_opt_level": 2}).compile_options.opt_level == 2
