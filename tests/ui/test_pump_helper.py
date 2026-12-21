"""The tests' own ``pump``: a file that a save is replacing cannot be opened on Windows for a
moment (seen on the CI runner), which is "not yet"; a refusal that lasts is an error."""

from __future__ import annotations

from typing import Any

import pytest

from tests.ui.conftest import pump

pytestmark = pytest.mark.gui


def test_a_file_locked_for_a_moment_is_asked_again(wx_app: Any) -> None:
    calls: list[int] = []

    def until() -> bool:
        calls.append(1)
        if len(calls) < 3:
            raise PermissionError(13, "Permission denied")
        return True

    assert pump(until, timeout=5)
    assert len(calls) == 3


def test_a_file_that_stays_locked_fails(wx_app: Any) -> None:
    def until() -> bool:
        raise PermissionError(13, "Permission denied")

    with pytest.raises(PermissionError):
        pump(until, timeout=0.1)
