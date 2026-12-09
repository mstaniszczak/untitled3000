"""The Agent changes pane's by-risk work (``ui/agent_changes/risk.py``) without a window: a
fake store, real files, the real provider and rules."""

from __future__ import annotations

import asyncio
import threading
from pathlib import Path

import pytest

from untitled3000.core.agent_changes import Change, PreImage
from untitled3000.services.review.risk import RiskProvider
from untitled3000.services.review.semantic import SemanticProvider
from untitled3000.services.review.state_store import ReviewService, ReviewStore
from untitled3000.ui.agent_changes import risk as pane_risk


class FakeStore:
    def __init__(self, before: dict[str, bytes | None]) -> None:
        self.before = before

    async def pre_image_bytes(self, change: Change) -> bytes | None:
        return self.before.get(change.path)


def change(path: Path, *, existed: bool = True) -> Change:
    pre = PreImage("history", exists=existed)
    return Change(str(path), "modified" if existed else "added", pre, "cp1")


@pytest.fixture(autouse=True)
def _home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("U3K_HOME", str(tmp_path / "u3k-home"))


def provider(tmp_path: Path, root: Path) -> RiskProvider:
    service = ReviewService(ReviewStore(tmp_path / "review"), lambda: [root])
    return RiskProvider(service, SemanticProvider())


def test_triage_lists_hunks_with_their_class(tmp_path: Path) -> None:
    root = tmp_path / "shop"
    (root / "pkg").mkdir(parents=True)
    api = root / "pkg" / "api.py"
    api.write_text("def load(a, b):\n    return a\n", encoding="utf-8")
    run = root / "pkg" / "run.py"
    run.write_text("import subprocess\nsubprocess.run(1)\n", encoding="utf-8")
    fmt = root / "pkg" / "fmt.py"
    fmt.write_text("x = a + b\n", encoding="utf-8")
    new = root / "pkg" / "new.py"
    new.write_text("y = 1\n", encoding="utf-8")
    store = FakeStore(
        {
            str(api): b"def load(a):\n    return a\n",
            str(run): b"import subprocess\n",
            str(fmt): b"x = a+b\n",
            str(new): None,
        }
    )
    changes = [change(api), change(run), change(fmt), change(new, existed=False)]
    out = asyncio.run(
        pane_risk.triage(
            store,  # pyright: ignore[reportArgumentType]
            changes,
            str(root),
            "system",
            provider(tmp_path, root),
            threading.Event(),
        )
    )
    got = {(r.rel, r.kind) for r in out.refs}
    assert ("pkg/api.py", "api") in got
    assert ("pkg/run.py", "sensitive") in got
    assert ("pkg/fmt.py", "cosmetic") in got
    assert ("pkg/new.py", "logic") in got
    assert (out.files, out.skipped) == (4, 0)


def test_unknown_content_before_is_skipped_and_counted(tmp_path: Path) -> None:
    root = tmp_path / "shop"
    root.mkdir()
    f = root / "a.py"
    f.write_text("x = 1\n", encoding="utf-8")
    store = FakeStore({str(f): None})
    out = asyncio.run(
        pane_risk.triage(
            store,  # pyright: ignore[reportArgumentType]
            [change(f)],  # existed, but no bytes: the left side is unknown
            str(root),
            "system",
            provider(tmp_path, root),
            threading.Event(),
        )
    )
    assert (out.files, out.skipped, out.refs) == (0, 1, [])


def test_a_stopped_or_out_of_time_run_does_not_analyse(tmp_path: Path) -> None:
    root = tmp_path / "shop"
    root.mkdir()
    f = root / "a.py"
    f.write_text("x = 2\n", encoding="utf-8")
    store = FakeStore({str(f): b"x = 1\n"})
    stop = threading.Event()
    stop.set()
    prov = provider(tmp_path, root)
    args = (store, [change(f)], str(root), "system", prov, stop)
    out = asyncio.run(pane_risk.triage(*args))  # pyright: ignore[reportArgumentType]
    assert (out.files, out.refs) == (0, [])
    late = asyncio.run(
        pane_risk.triage(
            store,  # pyright: ignore[reportArgumentType]
            [change(f)],
            str(root),
            "system",
            prov,
            threading.Event(),
            budget=-1,
        )
    )
    assert (late.files, late.skipped) == (0, 1)


def test_a_binary_file_is_skipped_and_counted(tmp_path: Path) -> None:
    root = tmp_path / "shop"
    root.mkdir()
    f = root / "a.bin"
    f.write_bytes(b"\x00\x01\x02abc")
    store = FakeStore({str(f): b"\x00\x01\x02abd"})
    out = asyncio.run(
        pane_risk.triage(
            store,  # pyright: ignore[reportArgumentType]
            [change(f)],
            str(root),
            "system",
            provider(tmp_path, root),
            threading.Event(),
        )
    )
    assert (out.files, out.skipped) == (0, 1)


def test_the_signature_follows_the_content_not_the_counts(tmp_path: Path) -> None:
    import os

    root = tmp_path / "shop"
    root.mkdir()
    f = root / "a.py"
    f.write_text("x = 1\n", encoding="utf-8")
    prov = provider(tmp_path, root)
    c = change(f)
    first = pane_risk.signature([c], "cp1", str(root), prov)
    assert pane_risk.signature([c], "cp1", str(root), prov) == first
    f.write_text("x = run(1)\n", encoding="utf-8")  # one line changed either way: same counts
    os.utime(f, ns=(5, 5))
    assert pane_risk.signature([c], "cp1", str(root), prov) != first
    assert pane_risk.signature([c], "cp2", str(root), prov) != first
    (root / ".untitled").mkdir()
    (root / ".untitled" / "project.json").write_text("{}", encoding="utf-8")
    assert pane_risk.signature([c], "cp1", str(root), prov) != first


def test_a_click_on_a_replaced_list_is_ignored() -> None:
    from types import SimpleNamespace

    from untitled3000.core.review.triage import HunkRef

    said: list[str] = []
    opened: list[tuple[str, int, str]] = []
    review = SimpleNamespace(
        frame=SimpleNamespace(set_status_message=said.append),
        open_diff=lambda path, reveal_line, reveal_side: opened.append(
            (path, reveal_line, reveal_side)
        ),
    )
    view = pane_risk.RiskView(review)  # pyright: ignore[reportArgumentType]
    view.shown = [HunkRef("/p/a.py", "a.py", 0, "logic", 4, 5, "new", "r")]
    view.list_gen = 3
    view.open(0, 2)  # an older list
    assert opened == [] and said
    view.open(0, 3)
    assert opened == [("/p/a.py", 4, "new")]
    view.open(5, 3)  # no such item
    assert len(opened) == 1
