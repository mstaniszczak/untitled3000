"""services/micropython/flash: the esptool environment (fake uv), flashing with a fake esptool,
the UF2 copy to a temp folder acting as the BOOTSEL drive. No board, no serial port, no
network, no real uv."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import struct
import subprocess
import sys
import threading
from collections.abc import Coroutine
from pathlib import Path
from typing import Any

import pytest

from untitled3000 import platform
from untitled3000.core import mpy_flash
from untitled3000.core.mpy_boards import BOARDS
from untitled3000.services.micropython.flash import (
    ESPTOOL_VERSION,
    EsptoolEnv,
    FlashCancel,
    FlashEnvError,
    FlashProgress,
    flash_esp,
    flash_uf2,
    list_uf2_drives,
    validate_firmware,
)
from untitled3000.services.micropython.flash.uf2 import copy_firmware

TESTS = Path(__file__).resolve().parents[2]
FAKE_UV = TESTS / "fake_uv.py"
FAKE_ESPTOOL = TESTS / "fake_esptool.py"
FAKE_CMD = [sys.executable, str(FAKE_ESPTOOL)]
ESP = BOARDS["esp32"]
RP = BOARDS["rp2040"]


def run[T](coro: Coroutine[Any, Any, T]) -> T:
    return asyncio.run(coro)


@pytest.fixture
def uv_log(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    log = tmp_path / "uv.jsonl"
    monkeypatch.setenv("FAKE_UV_LOG", str(log))
    return log


@pytest.fixture
def env(tmp_path: Path, uv_log: Path) -> EsptoolEnv:
    return EsptoolEnv(
        tmp_path / "cache" / "mpy-tools",
        uv=lambda: [sys.executable, str(FAKE_UV)],
        env={"UV_CACHE_DIR": str(tmp_path / "uv-cache")},
    )


@pytest.fixture
def esp_log(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    log = tmp_path / "esptool.jsonl"
    monkeypatch.setenv("FAKE_ESPTOOL_LOG", str(log))
    return log


@pytest.fixture
def bin_file(tmp_path: Path) -> Path:
    p = tmp_path / "fw.bin"
    p.write_bytes(b"\xe9" + bytes(2000))
    return p


def esptool_calls(log: Path) -> list[list[str]]:
    if not log.exists():
        return []
    return [json.loads(ln) for ln in log.read_text(encoding="utf-8").splitlines()]


def uf2_bytes(blocks: int = 40, family: int = 0xE48BFF56) -> bytes:
    out = b""
    for i in range(blocks):
        head = struct.pack(
            "<IIIIIIII",
            mpy_flash.UF2_MAGIC_START0,
            mpy_flash.UF2_MAGIC_START1,
            mpy_flash.UF2_FLAG_FAMILY,
            0x10000000 + i * 256,
            256,
            i,
            blocks,
            family,
        )
        out += head + bytes(476) + struct.pack("<I", mpy_flash.UF2_MAGIC_END)
    return out


# -- the environment ------------------------------------------------------------------------------
def test_env_is_built_once_with_the_pin(env: EsptoolEnv, uv_log: Path) -> None:
    assert not env.ready
    lines: list[str] = []
    cmd = run(env.ensure(lines.append))
    assert (
        cmd[1:] == ["-m", "esptool"] and Path(cmd[0]).parent.parent.parent == env.root / "esptool"
    )
    assert lines[0].startswith(f"Preparing esptool {ESPTOOL_VERSION}")
    assert env.ready
    reqs = next((env.root / "esptool").glob("*/u3k-requirements.txt"))
    assert reqs.read_text(encoding="utf-8").strip() == f"esptool=={ESPTOOL_VERSION}"
    before = uv_log.read_text(encoding="utf-8")
    assert run(env.ensure()) == cmd  # kept: uv not run again
    assert uv_log.read_text(encoding="utf-8") == before


def test_env_for_another_pin_is_rebuilt(env: EsptoolEnv, tmp_path: Path) -> None:
    run(env.ensure())
    other = EsptoolEnv(
        env.root,
        uv=lambda: [sys.executable, str(FAKE_UV)],
        env={"UV_CACHE_DIR": str(tmp_path / "uv-cache")},
        esptool_version="9.9.9",
    )
    assert not other.ready
    run(other.ensure())
    keys = [d.name for d in (env.root / "esptool").iterdir()]
    assert len(keys) == 1 and other.ready and not env.ready  # the old one is gone


def test_env_failure_is_readable_and_retry_works(
    env: EsptoolEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_UV_FAIL", "any")
    with pytest.raises(FlashEnvError, match=r"Could not prepare esptool.*try again"):
        run(env.ensure())
    assert not env.ready
    monkeypatch.delenv("FAKE_UV_FAIL")
    assert run(env.ensure())
    assert env.ready


def test_env_without_uv(tmp_path: Path) -> None:
    with pytest.raises(FlashEnvError, match="uv was not found"):
        run(EsptoolEnv(tmp_path / "unused-root", uv=lambda: None).ensure())


def test_two_instances_over_one_root_build_once(
    env: EsptoolEnv, tmp_path: Path, uv_log: Path
) -> None:
    run(env.ensure())
    one_build = len(uv_log.read_text(encoding="utf-8").splitlines())
    shutil.rmtree(env.root)
    uv_log.unlink()
    twin = EsptoolEnv(
        env.root / ".." / "mpy-tools",  # the same folder, spelled differently
        uv=lambda: [sys.executable, str(FAKE_UV)],
        env={"UV_CACHE_DIR": str(tmp_path / "uv-cache")},
    )

    async def go() -> None:
        await asyncio.gather(env.ensure(), twin.ensure())

    run(go())
    assert len(uv_log.read_text(encoding="utf-8").splitlines()) == one_build


def test_env_build_can_be_cancelled(env: EsptoolEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAKE_UV_SLEEP", "30")

    async def go() -> None:
        task = asyncio.ensure_future(env.ensure())
        await asyncio.sleep(1.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    run(go())
    assert not env.ready
    assert not any((env.root / "esptool").glob("*")) if (env.root / "esptool").exists() else True


# -- flashing with a fake esptool -----------------------------------------------------------------
def flash(env: EsptoolEnv, firmware: Path, **kw: Any) -> tuple[Any, list[FlashProgress]]:
    events: list[FlashProgress] = []
    result = run(
        flash_esp(
            ESP,
            kw.pop("port", "COM7"),
            firmware,
            env=env,
            progress=events.append,
            esptool_cmd=FAKE_CMD,
            **kw,
        )
    )
    return result, events


def test_flash_ok_streams_progress(env: EsptoolEnv, bin_file: Path, esp_log: Path) -> None:
    result, events = flash(env, bin_file, baud=115200)
    assert result.ok and "restarts" in result.message
    argv = esptool_calls(esp_log)[0]
    assert argv[:7] == ["--chip", "esp32", "--port", "COM7", "--baud", "115200", "write-flash"]
    assert argv[7:] == ["0x1000", str(bin_file.resolve())]
    percents = [e.percent for e in events if e.phase == "writing" and e.percent is not None]
    assert 5 in percents and 40 in percents and percents[-1] == 100
    phases = [e.phase for e in events]
    assert phases.index("writing") < phases.index("verifying") < phases.index("resetting")
    assert "Hash of data verified." in result.log


@pytest.mark.parametrize("port", ["-h", "@file", "", "COM7\r\n"])
def test_flash_with_a_dangerous_port_never_reaches_esptool(
    env: EsptoolEnv, bin_file: Path, esp_log: Path, port: str
) -> None:
    result, _ = flash(env, bin_file, port=port)
    assert result.status == "failed" and "port" in result.message
    assert not esptool_calls(esp_log)


def test_flash_with_erase_runs_two_steps(env: EsptoolEnv, bin_file: Path, esp_log: Path) -> None:
    result, events = flash(env, bin_file, erase=True)
    assert result.ok
    calls = esptool_calls(esp_log)
    assert [c[6] for c in calls] == ["erase-flash", "write-flash"]
    assert {e.steps for e in events} == {2} and {e.step for e in events} == {1, 2}
    assert any(e.phase == "erasing" for e in events)


def test_flash_uses_the_managed_env_when_no_override(env: EsptoolEnv, bin_file: Path) -> None:
    prep: list[FlashProgress] = []
    # the fake uv's interpreter is an empty file: running it fails, but the env was built
    result = run(flash_esp(ESP, "COM7", bin_file, env=env, progress=prep.append))
    assert env.ready and prep[0].phase == "preparing"
    assert result.status == "failed" and "esptool" in result.message


@pytest.mark.parametrize(
    ("mode", "needle"),
    [
        ("connect", "BOOT"),
        ("busy", "serial port could not be opened"),
        ("wrong_chip", "not the chip"),
    ],
)
def test_flash_failures_are_mapped(
    env: EsptoolEnv, bin_file: Path, monkeypatch: pytest.MonkeyPatch, mode: str, needle: str
) -> None:
    monkeypatch.setenv("FAKE_ESPTOOL_MODE", mode)
    result, _ = flash(env, bin_file)
    assert result.status == "failed" and needle in result.message
    assert "fatal error" in result.log or "Could not open" in result.log


def test_flash_rejects_a_bad_file_before_anything_runs(
    env: EsptoolEnv, tmp_path: Path, esp_log: Path
) -> None:
    bad = tmp_path / "fw.uf2"
    bad.write_bytes(b"x")
    result, _ = flash(env, bad)
    assert result.status == "failed" and "needs a .bin" in result.message
    missing, _ = flash(env, tmp_path / "nope.bin")
    assert missing.status == "failed" and "Cannot read" in missing.message
    assert not esptool_calls(esp_log)


def test_flash_warns_about_a_strange_image(env: EsptoolEnv, tmp_path: Path) -> None:
    odd = tmp_path / "odd.bin"
    odd.write_bytes(b"MZ" + bytes(100))
    result, _ = flash(env, odd)
    assert result.ok and result.warnings


def test_session_hooks_run_around_the_flash_even_on_failure(
    env: EsptoolEnv, bin_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    order: list[str] = []

    async def before() -> None:
        order.append("before")

    async def after() -> None:
        order.append("after")

    monkeypatch.setenv("FAKE_ESPTOOL_MODE", "connect")
    result, _ = flash(env, bin_file, before=before, after=after)
    assert result.status == "failed" and order == ["before", "after"]
    # a file the check rejects: the session is not touched at all
    order.clear()
    bad = bin_file.with_suffix(".hex")
    bad.write_bytes(b"1")
    result, _ = flash(env, bad, before=before, after=after)
    assert result.status == "failed" and order == []


def test_after_runs_when_before_fails_half_way(env: EsptoolEnv, bin_file: Path) -> None:
    order: list[str] = []

    async def before() -> None:
        order.append("before")
        raise RuntimeError("closed, then boom")

    async def after() -> None:
        order.append("after")

    result, _ = flash(env, bin_file, before=before, after=after)
    assert result.status == "failed" and "Could not release" in result.message
    assert order == ["before", "after"]


def test_after_runs_when_the_task_is_cancelled_inside_before(
    env: EsptoolEnv, bin_file: Path
) -> None:
    order: list[str] = []

    async def before() -> None:
        order.append("before")
        await asyncio.sleep(30)

    async def after() -> None:
        order.append("after")

    async def go() -> None:
        task = asyncio.ensure_future(
            flash_esp(
                ESP, "COM7", bin_file, env=env, esptool_cmd=FAKE_CMD, before=before, after=after
            )
        )
        await asyncio.sleep(0.3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    run(go())
    assert order == ["before", "after"]


def test_uf2_after_runs_when_before_fails(drive: Path, uf2_file: Path) -> None:
    order: list[str] = []

    async def before() -> None:
        order.append("before")
        raise RuntimeError("boom")

    async def after() -> None:
        order.append("after")

    result = run(flash_uf2(RP, uf2_file, drive, before=before, after=after))
    assert result.status == "failed" and order == ["before", "after"]


def test_cancel_while_writing_kills_esptool_and_warns(
    env: EsptoolEnv, bin_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_ESPTOOL_MODE", "slow")
    cancel = FlashCancel()
    seen: list[FlashProgress] = []
    after_called: list[int] = []

    def on_progress(ev: FlashProgress) -> None:
        seen.append(ev)
        if ev.phase == "writing" and ev.percent == 5:
            threading.Timer(0.0, cancel.cancel).start()  # from another thread

    async def after() -> None:
        after_called.append(1)

    async def go() -> Any:
        return await asyncio.wait_for(
            flash_esp(
                ESP,
                "COM7",
                bin_file,
                env=env,
                progress=on_progress,
                cancel=cancel,
                esptool_cmd=FAKE_CMD,
                after=after,
            ),
            20,
        )

    result = run(go())
    assert result.status == "cancelled" and "without working firmware" in result.message
    assert after_called == [1]


def test_cancel_while_connecting_changes_nothing(
    env: EsptoolEnv, bin_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_ESPTOOL_MODE", "slow_connect")
    cancel = FlashCancel()

    def on_progress(ev: FlashProgress) -> None:
        if ev.phase == "connecting" and ev.text == "Connecting":
            cancel.cancel()

    result = run(
        asyncio.wait_for(
            flash_esp(
                ESP,
                "COM7",
                bin_file,
                env=env,
                progress=on_progress,
                cancel=cancel,
                esptool_cmd=FAKE_CMD,
            ),
            20,
        )
    )
    assert result.status == "cancelled" and "nothing was written" in result.message


def test_cancel_after_the_erase_does_not_start_the_write(
    env: EsptoolEnv, bin_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from untitled3000.services.micropython.flash import esp

    cancel = FlashCancel()
    calls: list[list[str]] = []

    async def fake_run_one(argv: Any, run_env: Any, parser: Any, emit: Any, c: Any) -> int:
        calls.append(list(argv))
        emit([mpy_flash.ProgressEvent("erasing", 100.0, "Erasing")])
        cancel.cancel()  # the erase finished, the user cancels right after
        return 0

    monkeypatch.setattr(esp, "_run_one", fake_run_one)
    result, _ = flash(env, bin_file, erase=True, cancel=cancel)
    assert result.status == "cancelled" and "without working firmware" in result.message
    assert len(calls) == 1 and "erase-flash" in calls[0]


def test_cancel_before_any_step_spawns_nothing(
    env: EsptoolEnv, bin_file: Path, esp_log: Path
) -> None:
    cancel = FlashCancel()
    cancel.cancel()
    result, _ = flash(env, bin_file, cancel=cancel)
    assert result.status == "cancelled" and "nothing was written" in result.message
    assert not esptool_calls(esp_log)


def test_cancel_during_the_env_build_stops_it(
    env: EsptoolEnv, bin_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_UV_SLEEP", "30")
    cancel = FlashCancel()
    threading.Timer(1.0, cancel.cancel).start()  # from another thread

    async def go() -> Any:
        return await asyncio.wait_for(flash_esp(ESP, "COM7", bin_file, env=env, cancel=cancel), 20)

    result = run(go())
    assert result.status == "cancelled" and "board was not touched" in result.message
    assert not env.ready
    tools = env.root / "esptool"
    assert not tools.exists() or not any(tools.glob("*"))


def test_one_flash_per_port(
    env: EsptoolEnv, bin_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_ESPTOOL_MODE", "slow_connect")
    cancel = FlashCancel()

    async def go() -> tuple[Any, Any, Any]:
        first = asyncio.ensure_future(
            flash_esp(ESP, "com7", bin_file, env=env, cancel=cancel, esptool_cmd=FAKE_CMD)
        )
        await asyncio.sleep(0.3)
        second = await flash_esp(ESP, "COM7", bin_file, env=env, esptool_cmd=FAKE_CMD)
        other = None
        cancel.cancel()
        return await first, second, other

    first, second, _ = run(go())
    assert second.status == "failed" and "already being flashed" in second.message
    assert first.status == "cancelled"
    # the port is free again afterwards
    monkeypatch.setenv("FAKE_ESPTOOL_MODE", "ok")
    assert flash(env, bin_file)[0].ok


# -- UF2 -----------------------------------------------------------------------------------------
INFO = "UF2 Bootloader v3.0\nModel: Raspberry Pi RP2\nBoard-ID: RPI-RP2\n"


@pytest.fixture
def drive(tmp_path: Path) -> Path:
    d = tmp_path / "RPI-RP2"
    d.mkdir()
    (d / "INFO_UF2.TXT").write_text(INFO, encoding="utf-8")
    return d


@pytest.fixture
def uf2_file(tmp_path: Path) -> Path:
    p = tmp_path / "pico.uf2"
    p.write_bytes(uf2_bytes())
    return p


def test_list_uf2_drives(drive: Path, tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    drives = run(list_uf2_drives([str(plain), str(drive), str(tmp_path / "gone")]))
    assert [d.path for d in drives] == [str(drive)]
    assert drives[0].is_rp2040 and drives[0].version == "v3.0"


def test_platform_roots_are_strings() -> None:
    roots = platform.removable_roots()
    assert isinstance(roots, list) and all(isinstance(r, str) for r in roots)


def test_uf2_copy_ok_with_progress(drive: Path, uf2_file: Path) -> None:
    events: list[FlashProgress] = []
    result = run(flash_uf2(RP, uf2_file, drive, progress=events.append, chunk=4096))
    assert result.ok
    assert (drive / "pico.uf2").read_bytes() == uf2_file.read_bytes()
    percents = [e.percent or 0.0 for e in events if e.phase == "writing"]
    assert percents == sorted(percents) and percents[-1] == 100 and len(percents) > 2
    assert events[-1].phase == "resetting"


def test_uf2_refuses_a_folder_that_is_no_bootsel_drive(tmp_path: Path, uf2_file: Path) -> None:
    result = run(flash_uf2(RP, uf2_file, tmp_path))
    assert result.status == "failed" and "BOOTSEL" in result.message


def test_uf2_refuses_the_wrong_family_and_extension(drive: Path, tmp_path: Path) -> None:
    s3 = tmp_path / "s3.uf2"
    s3.write_bytes(uf2_bytes(family=0xC47E5767))
    result = run(flash_uf2(RP, s3, drive))
    assert result.status == "failed" and "ESP32-S3" in result.message
    assert not (drive / "s3.uf2").exists()
    binary = tmp_path / "x.bin"
    binary.write_bytes(b"\xe9")
    assert "needs a .uf2" in run(flash_uf2(RP, binary, drive)).message


class _CancelAfterTheFirstReport(FlashCancel):
    """The copy thread checks the token before every chunk. From the second check on it waits
    (bounded) until the loop has delivered the first progress report, which cancels: on a fast
    disk the copy could otherwise finish before the loop runs the callback."""

    def __init__(self) -> None:
        super().__init__()
        self.reported = threading.Event()
        self.checks = 0

    @property
    def cancelled(self) -> bool:
        self.checks += 1
        if self.checks > 1:
            self.reported.wait(10)
        return super().cancelled


def test_uf2_cancel_removes_the_partial_file(drive: Path, uf2_file: Path) -> None:
    cancel = _CancelAfterTheFirstReport()

    def on_progress(ev: FlashProgress) -> None:
        cancel.cancel()
        cancel.reported.set()

    result = run(flash_uf2(RP, uf2_file, drive, progress=on_progress, cancel=cancel, chunk=512))
    assert result.status == "cancelled" and "BOOTSEL" in result.message
    assert not (drive / "pico.uf2").exists()


def test_uf2_error_mid_copy_is_a_failure(
    drive: Path, uf2_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_open = Path.open

    class Dying:
        def __init__(self, f: Any) -> None:
            self.f, self.n = f, 0

        def __enter__(self) -> Dying:
            return self

        def __exit__(self, *a: object) -> None:
            self.f.close()

        def write(self, data: bytes) -> int:
            self.n += 1
            if self.n == 3:
                raise OSError(5, "The device is not ready")
            return self.f.write(data)

        def __getattr__(self, name: str) -> Any:
            return getattr(self.f, name)

    def fake_open(self: Path, mode: str = "r", *a: Any, **kw: Any) -> Any:
        f = real_open(self, mode, *a, **kw)
        return Dying(f) if mode == "wb" else f

    monkeypatch.setattr(Path, "open", fake_open)
    result = run(flash_uf2(RP, uf2_file, drive, chunk=1024))
    assert result.status == "failed" and "not ready" in result.message


def _patch_target_open(monkeypatch: pytest.MonkeyPatch, **fail: Any) -> None:
    """Make the file opened for writing fail: ``fail_write_at`` (n-th write), ``fail_flush``,
    ``fail_close`` (all with an OSError)."""
    real_open = Path.open

    class Flaky:
        def __init__(self, f: Any) -> None:
            self.f, self.n = f, 0

        def __enter__(self) -> Flaky:
            return self

        def __exit__(self, *a: object) -> None:
            self.f.close()
            if fail.get("fail_close"):
                raise OSError(19, "No such device")

        def write(self, data: Any) -> int:
            self.n += 1
            if self.n == fail.get("fail_write_at"):
                raise OSError(5, "The device is not ready")
            return self.f.write(data)

        def flush(self) -> None:
            if fail.get("fail_flush"):
                raise OSError(5, "The device is not ready")
            self.f.flush()

        def __getattr__(self, name: str) -> Any:
            return getattr(self.f, name)

    def fake_open(self: Path, mode: str = "r", *a: Any, **kw: Any) -> Any:
        f = real_open(self, mode, *a, **kw)
        return Flaky(f) if mode == "wb" else f

    monkeypatch.setattr(Path, "open", fake_open)


def test_uf2_drive_vanishing_after_the_last_byte_is_success(
    tmp_path: Path, uf2_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def gone(fd: int) -> None:
        raise OSError(19, "No such device")

    monkeypatch.setattr(os, "fsync", gone)
    _patch_target_open(monkeypatch, fail_close=True)
    out = tmp_path / "out.uf2"
    res = copy_firmware(uf2_file, out, None, None)
    assert res.done and not res.error and not res.cancelled


def test_uf2_failing_last_write_is_a_failure(
    tmp_path: Path, uf2_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    blocks = -(-len(uf2_file.read_bytes()) // 4096)  # the last write
    _patch_target_open(monkeypatch, fail_write_at=blocks)
    res = copy_firmware(uf2_file, tmp_path / "out.uf2", None, None, chunk=4096)
    assert not res.done and "not ready" in res.error


def test_uf2_failing_final_flush_is_a_failure(
    tmp_path: Path, uf2_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_target_open(monkeypatch, fail_flush=True)
    res = copy_firmware(uf2_file, tmp_path / "out.uf2", None, None)
    assert not res.done and "not ready" in res.error


def test_uf2_success_message_asks_to_check_the_restart(drive: Path, uf2_file: Path) -> None:
    result = run(flash_uf2(RP, uf2_file, drive))
    assert result.ok and "disappeared" in result.message


def test_uf2_one_copy_per_drive(drive: Path, uf2_file: Path) -> None:
    async def go() -> tuple[Any, Any]:
        gate = asyncio.Event()

        async def before() -> None:
            await gate.wait()

        first = asyncio.ensure_future(flash_uf2(RP, uf2_file, drive, before=before))
        await asyncio.sleep(0.3)
        second = await flash_uf2(RP, uf2_file, drive)
        gate.set()
        return await first, second

    first, second = run(go())
    assert second.status == "failed" and "already being flashed" in second.message
    assert first.ok
    assert run(flash_uf2(RP, uf2_file, drive)).ok  # free again


def test_uf2_file_changed_after_validation_is_not_copied(
    drive: Path, uf2_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from untitled3000.services.micropython.flash import uf2

    real = uf2.validate_firmware

    async def validate_then_touch(board: Any, path: Path) -> Any:
        check = await real(board, path)
        stat = path.stat()
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 5_000_000_000))
        return check

    monkeypatch.setattr(uf2, "validate_firmware", validate_then_touch)
    result = run(flash_uf2(RP, uf2_file, drive))
    assert result.status == "failed" and "changed" in result.message
    assert not (drive / "pico.uf2").exists()


def test_uf2_never_raises_for_a_vanished_file(tmp_path: Path, drive: Path) -> None:
    result = run(flash_uf2(RP, tmp_path / "gone.uf2", drive))
    assert result.status == "failed"
    res = copy_firmware(tmp_path / "gone.uf2", tmp_path / "out.uf2", None, None)
    assert not res.done and res.error


def test_uf2_unexpected_error_is_a_failed_result(
    drive: Path, uf2_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from untitled3000.services.micropython.flash import uf2

    def boom(*a: object, **kw: object) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(uf2, "copy_firmware", boom)
    result = run(flash_uf2(RP, uf2_file, drive))
    assert result.status == "failed" and "boom" in result.message


def test_cancel_after_the_loop_closed_does_not_raise() -> None:
    cancel = FlashCancel()
    loop = asyncio.new_event_loop()
    cancel._loop, cancel._event = loop, asyncio.Event()
    loop.close()
    cancel.cancel()
    assert cancel.cancelled


def test_validate_firmware_reads_uf2_whole(uf2_file: Path) -> None:
    assert run(validate_firmware(RP, uf2_file)).ok
    corrupt = uf2_file.with_name("bad.uf2")
    data = bytearray(uf2_file.read_bytes())
    data[512 * 5 + 508] ^= 0xFF
    corrupt.write_bytes(bytes(data))
    assert "block 5" in run(validate_firmware(RP, corrupt)).errors[0]


@pytest.mark.skipif(
    not os.environ.get("U3K_TEST_REAL_UV"), reason="real uv + PyPI download: U3K_TEST_REAL_UV=1"
)
def test_real_uv_builds_a_working_esptool_env(tmp_path: Path) -> None:
    from untitled3000.services.plugin_env import find_uv

    real = EsptoolEnv(
        tmp_path / "mpy-tools", env={"UV_CACHE_DIR": str(tmp_path / "uv-cache")}, uv=find_uv
    )
    cmd = run(real.ensure())
    out = subprocess.run([*cmd, "version"], capture_output=True, text=True, check=False)
    assert ESPTOOL_VERSION in out.stdout + out.stderr
