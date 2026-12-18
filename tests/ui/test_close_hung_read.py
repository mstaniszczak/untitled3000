"""FILE.29: closing the window while a read hangs (an unreachable network share): the close
does not wait for it and the application's shutdown completes within the close budget."""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from tests.ui.conftest import pump
from untitled3000.ui import documents

CLOSE_BUDGET_S = 5.0  # far below what waiting for a never-returning read would take


@pytest.fixture
def hung(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[threading.Event, threading.Event]]:
    """``(reading, gate)``: set ``reading`` when a patched read starts; it blocks until
    ``gate`` (released in teardown, so no thread outlives the test)."""
    reading, gate = threading.Event(), threading.Event()
    try:
        yield reading, gate
    finally:
        gate.set()


def _close_and_shutdown(u3k: Any) -> float:
    started = time.monotonic()
    for w in list(u3k.app.windows):
        w.Close()
    pump(lambda: False, timeout=0.05)
    u3k.app.shutdown()
    return time.monotonic() - started


@pytest.mark.parametrize("kind", ["open", "reload"])
def test_close_does_not_wait_for_a_hung_read(
    u3k: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    hung: tuple[threading.Event, threading.Event],
    kind: str,
) -> None:
    reading, gate = hung
    p = tmp_path / "remote.txt"
    p.write_bytes(b"v1\n")
    if kind == "open":
        real = documents.read_text_file

        def slow(*args: Any, **kwargs: Any) -> Any:
            reading.set()
            gate.wait(60)  # "never" returns
            return real(*args, **kwargs)

        monkeypatch.setattr(documents, "read_text_file", slow)
        u3k.open_file(p)
    else:
        u3k.open_file(p)
        assert pump(lambda: u3k.find_view(p) is not None)
        real_as = documents.read_text_file_as

        def slow_as(*args: Any, **kwargs: Any) -> Any:
            reading.set()
            gate.wait(60)
            return real_as(*args, **kwargs)

        monkeypatch.setattr(documents, "read_text_file_as", slow_as)
        p.write_bytes(b"v2 from elsewhere\n")  # the watcher reloads silently
    assert pump(reading.is_set, timeout=8)

    runtime = u3k.app.runtime
    assert _close_and_shutdown(u3k) < CLOSE_BUDGET_S
    assert not u3k.app.windows
    assert not runtime.running  # the loop thread ended although a read is still blocked
    blocked = [t for t in threading.enumerate() if t.is_alive() and not t.daemon]
    assert all("pool" not in t.name for t in blocked)  # the stuck worker cannot keep us alive
    gate.set()


@pytest.mark.gui
def test_shutdown_leaves_no_review_thread_worker(u3k: Any, tmp_path: Path) -> None:
    from untitled3000.core.review import threads as T

    store = u3k.app.review_threads
    root = tmp_path / "proj"
    root.mkdir()
    store.create(
        root,
        T.make_thread(
            store.new_id(),
            "comment",
            "a.py",
            T.Scope("agent", "cp-1-aaaa"),
            "new",
            1,
            ["x"],
            T.Message("m00001", "user", 1_700_000_000, "why?"),
            now=1_700_000_000,
        ),
    )
    u3k.app.shutdown()
    assert not [t for t in threading.enumerate() if t.name.startswith("review-threads")]
