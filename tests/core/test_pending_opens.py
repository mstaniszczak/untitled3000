"""Open requests for a path that is still being read are merged, never dropped (D-24)."""

from __future__ import annotations

from typing import Any

from untitled3000.core.pending_opens import OpenRequest, PendingOpens, merge


def test_first_request_starts_the_read_later_ones_wait() -> None:
    p = PendingOpens()
    assert p.add("a", OpenRequest())
    assert not p.add("a", OpenRequest())
    assert p.add("b", OpenRequest())
    assert "a" in p
    assert p.pop("a") is not None
    assert "a" not in p and p.pop("a") is None


def test_preview_then_real_open_gives_a_real_focused_tab_and_both_callbacks() -> None:
    """Goto Anything: Enter while the preview of the file is still loading."""
    calls: list[tuple[str, Any]] = []
    p = PendingOpens()
    p.add(
        "f",
        OpenRequest(
            focus=False, select=True, preview=True, then=lambda v: calls.append(("shown", v))
        ),
    )
    p.add("f", OpenRequest(focus=True, select=True, then=lambda v: calls.append(("jump", v))))
    merged = p.pop("f")
    assert merged is not None
    assert (merged.focus, merged.select, merged.preview) == (True, True, False)
    assert merged.then is not None
    merged.then("view")
    assert calls == [("shown", "view"), ("jump", "view")]


def test_only_previews_stay_a_preview_and_no_callback_is_none() -> None:
    m = merge([OpenRequest(focus=False, preview=True), OpenRequest(focus=False, preview=True)])
    assert m.preview and not m.focus and m.then is None
    assert not merge([]).preview


def test_a_failing_callback_does_not_stop_the_others() -> None:
    calls: list[str] = []

    def boom(_v: Any) -> None:
        raise RuntimeError("plugin bug")

    m = merge([OpenRequest(then=boom), OpenRequest(then=lambda _v: calls.append("ran"))])
    assert m.then is not None
    m.then(object())
    assert calls == ["ran"]


def test_every_requests_error_callback_runs_and_one_failing_does_not_stop_the_rest() -> None:
    seen: list[Any] = []

    def broken(exc: BaseException) -> None:
        raise RuntimeError("callback bug")

    p = PendingOpens()
    p.add("f", OpenRequest(on_error=seen.append))
    p.add("f", OpenRequest(on_error=broken))
    p.add("f", OpenRequest())  # no one listens here
    p.add("f", OpenRequest(on_error=lambda e: seen.append(("second", e))))
    merged = p.pop("f")
    assert merged is not None and merged.on_error is not None
    boom = FileNotFoundError("gone")
    merged.on_error(boom)
    assert seen == [boom, ("second", boom)]


def test_no_error_callback_is_none() -> None:
    assert merge([OpenRequest(), OpenRequest(then=print)]).on_error is None
