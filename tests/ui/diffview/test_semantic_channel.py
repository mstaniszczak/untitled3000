"""The real semantic diff provider through the review assist's channel, without a window:
a :class:`DiffController` with a fake page and host, the real ``AsyncRuntime`` — the page
gets the cosmetic hunk folded with its badge, the real change plain."""

from __future__ import annotations

import time
from collections.abc import Callable, Coroutine, Iterator
from pathlib import Path
from typing import Any

import pytest

from tests.ui.diffview.test_annotations_channel import TextSource
from tests.ui.diffview.test_controller import FakeHost
from untitled3000.core.async_bridge import AsyncRuntime, run_async
from untitled3000.services.review import ProviderRegistry
from untitled3000.services.review.semantic import ORDER, SemanticProvider, SemanticSettings
from untitled3000.ui.diffview.annotations import AnnotationChannel
from untitled3000.ui.diffview.controller import DiffController

BODY = "".join(f"    x{i} = a+{i}\n" for i in range(20))
OLD = "def f(a):\n" + BODY + "    return a\n"
# hunk 0: formatting only; hunk 1: a real change
NEW = OLD.replace("x0 = a+0", "x0 = a + 0").replace("x19 = a+19", "x19 = a-19")


@pytest.fixture(scope="module")
def runtime() -> Iterator[AsyncRuntime]:
    rt = AsyncRuntime("semantic-channel-tests").start()
    yield rt
    rt.shutdown()


@pytest.fixture(autouse=True)
def _home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("U3K_HOME", str(tmp_path / "u3k-home"))


def open_tab(
    runtime: AsyncRuntime, provider: SemanticProvider
) -> tuple[list[dict[str, Any]], FakeHost]:
    host = FakeHost(runtime)
    sent: list[dict[str, Any]] = []
    source = TextSource(OLD, NEW)
    ctl = DiffController(source, lambda m: sent.append(m) or True, host)
    registry = ProviderRegistry()
    registry.register(provider, order=ORDER)

    def submit(
        coro: Coroutine[Any, Any, Any],
        ok: Callable[[Any], None],
        err: Callable[[BaseException], None],
    ) -> Any:
        return run_async(runtime, host.dispatcher, coro, on_done=ok, on_error=err)

    AnnotationChannel(ctl, registry, submit, enabled=lambda: True)
    ctl.page_ready()
    ctl.refresh(keep=False)
    return sent, host


def annotated(sent: list[dict[str, Any]], host: FakeHost) -> list[dict[str, Any]]:
    """The annotations the page has (init field, else the last ``annotations`` message)."""
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        host.dispatcher.run_pending()
        late = [m for m in sent if m.get("op") == "annotations"]
        if late:
            return late[-1]["hunks"]
        init = next((m for m in sent if m.get("op") == "init"), None)
        if init is not None and init.get("annotations"):
            return init["annotations"]
        time.sleep(0.01)
    raise AssertionError("no annotations")


def test_cosmetic_hunk_folded_real_change_plain(runtime: AsyncRuntime) -> None:
    sent, host = open_tab(runtime, SemanticProvider())
    hunks = annotated(sent, host)
    assert len(hunks) == 1
    (h,) = hunks
    assert h["hunk"] == 0
    assert [b["kind"] for b in h["badges"]] == ["cosmetic"]
    assert h["collapsed"].startswith("cosmetic: ") and h["collapsed"].endswith(" lines")
    assert h["reviewed"] is None and h["actions"] == []


def test_label_only_without_collapse(runtime: AsyncRuntime) -> None:
    sent, host = open_tab(runtime, SemanticProvider(SemanticSettings(collapse=False)))
    (h,) = annotated(sent, host)
    assert h["collapsed"] is None and h["badges"][0]["text"] == "cosmetic"
