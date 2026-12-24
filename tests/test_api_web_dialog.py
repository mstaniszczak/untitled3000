"""``await dialog`` (api.WebDialog.__await__): cancelling the awaiting task must not
cancel the dialog's own future — the dialog would be marked done while still open."""

from __future__ import annotations

import asyncio
import concurrent.futures
from collections.abc import Generator
from typing import Any

import pytest

from untitled3000 import api


class _Dialog:
    def __init__(self) -> None:
        self.fut: concurrent.futures.Future[Any] = concurrent.futures.Future()

    def future(self) -> concurrent.futures.Future[Any]:
        return self.fut

    def __await__(self) -> Generator[Any, None, Any]:
        return api.WebDialog.__await__(self)  # pyright: ignore[reportArgumentType]


def test_a_timeout_does_not_cancel_the_dialogs_future() -> None:
    dialog = _Dialog()

    async def main() -> None:
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(dialog, 0.01)

    asyncio.run(main())
    assert not dialog.fut.cancelled() and not dialog.fut.done()


def test_the_result_still_arrives() -> None:
    dialog = _Dialog()

    async def main() -> Any:
        asyncio.get_running_loop().call_later(0.01, dialog.fut.set_result, {"ok": 1})
        return await dialog

    assert asyncio.run(main()) == {"ok": 1}


# == WebDialog is a Pending (API 1.11.0) =========================================================
def test_a_web_dialog_is_a_pending_and_still_a_surface() -> None:
    assert issubclass(api.WebDialog, api.Pending)
    assert issubclass(api.WebDialog, api.WebSurface)


def test_then_takes_on_error_like_every_pending() -> None:
    import inspect

    params = inspect.signature(api.WebDialog.then).parameters
    assert list(params) == ["self", "fn", "on_error"]
    assert params["on_error"].default is None


def test_await_stays_the_shielded_one_not_the_pendings() -> None:
    assert api.WebDialog.__await__ is not api.Pending.__await__
    assert "shield" in __import__("inspect").getsource(api.WebDialog.__await__)
