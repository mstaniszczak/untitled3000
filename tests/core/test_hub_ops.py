from __future__ import annotations

import asyncio
import time

import pytest

from untitled3000.core.async_bridge import AsyncRuntime, ManualDispatcher
from untitled3000.core.hub_ops import ReloadGate, run_operation


@pytest.fixture
def runtime():
    rt = AsyncRuntime().start()
    yield rt
    rt.shutdown()


def test_gate_runs_once_then_again() -> None:
    g = ReloadGate()
    assert g.request() is True
    g.start()
    assert g.request() is False  # one is running: remembered
    assert g.request() is False
    g.end()
    assert g.running is False
    assert g.take_again() is True  # one more run, however many asked
    assert g.take_again() is False
    assert g.request() is True


def test_gate_finish_without_request() -> None:
    g = ReloadGate()
    g.start()
    assert g.finish() is False
    assert g.running is False


def test_operation_finishes_once_before_the_result(runtime: AsyncRuntime) -> None:
    d = ManualDispatcher()
    order: list[str] = []

    async def work() -> int:
        return 3

    fut, finish = run_operation(
        runtime,
        d,
        work(),
        finish=lambda: order.append("finish"),
        on_done=lambda r: order.append(f"done {r}"),
        on_error=lambda e: order.append("error"),
    )
    fut.result(2)
    time.sleep(0.02)
    d.run_pending()
    finish()  # e.g. a cancel after the end: no second finish
    assert order == ["finish", "done 3"]


def test_operation_error_and_early_finish(runtime: AsyncRuntime) -> None:
    d = ManualDispatcher()
    order: list[str] = []

    async def fail() -> None:
        raise ValueError("no")

    fut, finish = run_operation(
        runtime,
        d,
        fail(),
        finish=lambda: order.append("finish"),
        on_done=None,
        on_error=lambda e: order.append(f"error {e}"),
    )
    with pytest.raises(ValueError):
        fut.result(2)
    time.sleep(0.02)
    finish()  # ended by someone else first
    d.run_pending()
    assert order == ["finish", "error no"]


def test_cancelled_operation_is_silent_until_finished_by_hand(runtime: AsyncRuntime) -> None:
    d = ManualDispatcher()
    order: list[str] = []

    async def forever() -> None:
        await asyncio.sleep(10)

    fut, finish = run_operation(
        runtime,
        d,
        forever(),
        finish=lambda: order.append("finish"),
        on_done=lambda r: order.append("done"),
        on_error=lambda e: order.append("error"),
    )
    time.sleep(0.05)
    assert fut.cancel()
    time.sleep(0.05)
    d.run_pending()
    assert order == []
    finish()
    finish()
    assert order == ["finish"]
