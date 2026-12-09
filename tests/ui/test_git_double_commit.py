"""GIT.5: a second Commit click while a commit runs starts no second ``git commit``; a running
fetch keeps its "Fetching…" label when a commit ends, and Cancel stops the fetch, not the
commit (real window and repository; the commit and the fetch are fakes the test controls)."""

from __future__ import annotations

import asyncio
import threading
from pathlib import Path
from typing import Any

import pytest

from tests.ui.conftest import pump
from tests.ui.test_git_ui import (  # noqa: F401  (fixtures + helpers)
    _git_isolation,
    open_doc,
    repo,
    sh,
    state_of,
    wait_status,
    write,
)

FAKE_OID = "a" * 40


class FakeCommit:
    """Replaces ``GitRepo.commit``: counts the calls, finishes when ``release`` is set."""

    def __init__(self) -> None:
        self.calls = 0
        self.release = threading.Event()
        self.cancelled = False

    def __call__(self, message: str | None, *, amend: bool = False) -> Any:
        self.calls += 1

        async def run() -> str:
            try:
                while not self.release.is_set():
                    await asyncio.sleep(0.01)
            except asyncio.CancelledError:
                self.cancelled = True
                raise
            return FAKE_OID

        return run()


@pytest.fixture
def staged(
    u3k: Any,
    repo: Path,  # noqa: F811  (the fixture imported above)
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[Any, FakeCommit]:
    write(repo / "a.txt", "changed\n")
    open_doc(u3k, repo / "a.txt")
    sh(repo, "add", "-A")
    st = wait_status(u3k, repo, lambda s: bool(s.staged))
    fake = FakeCommit()
    monkeypatch.setattr(st.repo, "commit", fake)
    return st, fake


def test_second_commit_click_starts_no_second_commit(u3k: Any, staged: tuple[Any, Any]) -> None:
    st, fake = staged
    try:
        u3k.git.commit(st, "first")
        assert st.running("Committing…")
        u3k.git.commit(st, "first")  # the impatient second click
        u3k.git.commit(st, "first")
        assert "already committing" in u3k.status.GetStatusText(0)
        # the commit starts after the count of unreviewed staged hunks (off the GUI thread)
        assert pump(lambda: fake.calls == 1)
    finally:
        fake.release.set()
    assert pump(lambda: not st.running("Committing…"))
    assert fake.calls == 1


def test_fetch_keeps_its_label_when_the_commit_ends(u3k: Any, staged: tuple[Any, Any]) -> None:
    st, fake = staged
    u3k.app.git.run(st, asyncio.sleep(30), label="Fetching…", cancellable=True)
    assert st.busy == "Fetching…"
    u3k.git.commit(st, "while fetching")
    assert st.busy == "Committing…"  # the newest operation
    fake.release.set()
    assert pump(lambda: not st.running("Committing…"))
    assert st.busy == "Fetching…"  # not cleared by the commit's end
    assert st.op_future is not None and not st.op_future.done()
    u3k.git.cancel()
    assert st.busy is None


def test_cancel_stops_the_fetch_not_the_commit(u3k: Any, staged: tuple[Any, Any]) -> None:
    st, fake = staged
    u3k.app.git.run(st, asyncio.sleep(30), label="Fetching…", cancellable=True)
    fetch = st.op_future
    assert fetch is not None
    u3k.git.commit(st, "while fetching")
    assert st.busy == "Committing…"
    try:
        u3k.git.cancel()
        assert fetch.cancelled()
        assert st.running("Committing…") and not st.running("Fetching…")
        assert not fake.cancelled
    finally:
        fake.release.set()
    assert pump(lambda: not st.running("Committing…"))
    assert not fake.cancelled
    assert pump(lambda: "Committed" in u3k.status.GetStatusText(0))
    assert state_of(u3k, st.root) is st
