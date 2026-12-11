"""The GUI-thread side of the diagnostics provider (``ui/review_diagnostics.py``): snapshots,
the loop-to-GUI hand-off, the debounce that keeps typing cheap, checkpoint records."""

from __future__ import annotations

import asyncio
import queue
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from tests.core.test_review_diagnostics import diag
from untitled3000.core.async_bridge import ManualDispatcher
from untitled3000.core.diagnostics import DiagnosticStore
from untitled3000.core.uris import uri_key
from untitled3000.services.lsp.uris import path_to_uri
from untitled3000.ui.review_diagnostics import DEBOUNCE, DiagnosticsSource


class FakeView:
    def __init__(self, path: Path, text: str, *, served: bool = True) -> None:
        self.buffer = SimpleNamespace(path=path, syntax="python")
        self.lsp_doc = object() if served else None
        self.change_counter = 1
        self.text = text

    def GetLength(self) -> int:
        return len(self.text.encode())

    def GetText(self) -> str:
        return self.text


class World:
    """An app with one project (its store), one window and the GUI-thread dispatcher."""

    def __init__(self, root: Path, dispatcher: Any = None) -> None:
        self.root = root
        self.dispatcher = dispatcher or ManualDispatcher()
        self.store = DiagnosticStore()
        self.extra = DiagnosticStore()
        self.views: list[FakeView] = []
        self.proj = SimpleNamespace(store=self.store, docs={}, ready_at=1.0, progress={}, root=root)
        self.handled = True
        hub = SimpleNamespace(
            projects={"p": self.proj},
            enabled=lambda: True,
            handles=lambda lang, path=None: self.handled,
            project_of=lambda r: self.proj if r == root else None,
        )
        frame = SimpleNamespace(
            lsp=SimpleNamespace(extra_stores=[self.extra]), all_views=lambda: self.views
        )
        frame.__bool__ = lambda: True  # type: ignore[attr-defined]
        self.app = SimpleNamespace(
            lsp=hub,
            windows=[frame],
            dispatcher=self.dispatcher,
            settings=SimpleNamespace(get=lambda k, d=None: d),
        )
        self.changes = 0
        self.source = DiagnosticsSource(
            self.app, lambda: setattr(self, "changes", self.changes + 1)
        )

    def uri(self, name: str = "a.py") -> str:
        return path_to_uri(self.root / name)

    def publish(
        self, name: str = "a.py", *lines: int, store: DiagnosticStore | None = None
    ) -> None:
        (self.store if store is None else store).set(
            self.uri(name), "srv", [diag(n, f"m{n}") for n in lines]
        )


def test_snapshot_merges_the_stores_and_the_open_tab(tmp_path: Path) -> None:
    w = World(tmp_path)
    path = tmp_path / "a.py"
    w.publish("a.py", 3)
    w.publish("a.py", 5, store=w.extra)
    w.views.append(FakeView(path, "text\n"))
    snap = w.source.snapshot(path)
    assert sorted(d.message for d in snap.diagnostics) == ["m3", "m5"]
    assert snap.text == "text\n" and snap.stamp == 1 and snap.checked and not snap.wanted


def test_a_file_that_is_not_open_has_no_text_and_may_be_wanted(tmp_path: Path) -> None:
    w = World(tmp_path)
    snap = w.source.snapshot(tmp_path / "b.py")
    assert snap.text is None and snap.stamp is None and not snap.checked and snap.wanted
    w.handled = False
    assert not w.source.snapshot(tmp_path / "b.py").wanted
    # an open tab no server has: nothing is promised
    w.views.append(FakeView(tmp_path / "c.py", "", served=False))
    snap = w.source.snapshot(tmp_path / "c.py")
    assert not snap.checked and not snap.wanted


def test_take_runs_the_snapshot_on_the_gui_thread_for_a_caller_on_the_loop(
    tmp_path: Path,
) -> None:
    jobs: queue.Queue[Any] = queue.Queue()
    gui: dict[str, int] = {}

    class Dispatcher(ManualDispatcher):
        def post(self, fn: Any) -> None:
            jobs.put(fn)

    w = World(tmp_path, Dispatcher())
    w.publish("a.py", 2)
    seen: list[int] = []
    real = w.source.snapshot

    def snapshot(*a: Any, **k: Any) -> Any:
        seen.append(threading.get_ident())
        return real(*a, **k)

    w.source.snapshot = snapshot  # type: ignore[method-assign]

    def gui_thread() -> None:
        gui["id"] = threading.get_ident()
        jobs.get(timeout=5)()

    t = threading.Thread(target=gui_thread)
    t.start()
    snap = asyncio.run(w.source.take(tmp_path / "a.py", None))
    t.join()
    assert snap is not None and len(snap.diagnostics) == 1
    assert seen == [gui["id"]] and seen[0] != threading.get_ident()


def test_a_gui_that_never_answers_gives_none(tmp_path: Path, monkeypatch: Any) -> None:
    import untitled3000.ui.review_diagnostics as mod

    monkeypatch.setattr(mod, "TAKE_TIMEOUT", 0.05)

    class Dispatcher(ManualDispatcher):
        def post(self, fn: Any) -> None:  # the GUI is gone
            pass

    w = World(tmp_path, Dispatcher())
    assert asyncio.run(w.source.take(tmp_path / "a.py", None)) is None


def test_typing_in_an_unwatched_file_arms_nothing(tmp_path: Path) -> None:
    w = World(tmp_path)
    w.source.snapshot(tmp_path / "shown.py")
    for _ in range(50):  # a keystroke: the squiggles of the edited file shift
        w.source.stores_changed({uri_key(w.uri("other.py"))})
    assert w.dispatcher._timers == []  # type: ignore[attr-defined]
    assert w.changes == 0


def test_edits_of_a_shown_file_are_debounced_and_rerun_only_on_a_real_change(
    tmp_path: Path,
) -> None:
    w = World(tmp_path)
    path = tmp_path / "a.py"
    w.publish("a.py", 3)
    view = FakeView(path, "x\n")
    w.views.append(view)
    w.source.snapshot(path)  # a provider run: now watched
    key = uri_key(w.uri())

    for _ in range(30):
        w.source.stores_changed({key})
    assert len(w.dispatcher._timers) == 1  # type: ignore[attr-defined]
    w.dispatcher.advance(DEBOUNCE + 0.01)
    assert w.changes == 0  # nothing really changed

    view.change_counter = 2  # the buffer was edited
    w.source.stores_changed({key})
    w.dispatcher.advance(DEBOUNCE + 0.01)
    assert w.changes == 1
    w.source.snapshot(path)  # the rerun takes the new state
    w.source.stores_changed({key})
    w.dispatcher.advance(DEBOUNCE + 0.01)
    assert w.changes == 1

    w.publish("a.py", 3, 9)  # the server found one more
    w.source.stores_changed({key})
    w.dispatcher.advance(DEBOUNCE + 0.01)
    assert w.changes == 2


def test_the_watch_list_is_bounded_and_can_be_dropped(tmp_path: Path) -> None:
    w = World(tmp_path)
    for i in range(200):
        w.source.snapshot(tmp_path / f"f{i}.py")
    assert len(w.source.watched) == 128
    w.source.forget()
    assert not w.source.watched


def test_a_record_keeps_the_diagnostics_and_the_files_checked_then(tmp_path: Path) -> None:
    w = World(tmp_path)
    w.publish("a.py", 3)
    w.proj.docs[uri_key(w.uri("open.py"))] = object()
    w.source.record("cp-1", tmp_path)
    w.publish("a.py", 3, 9)  # later the store changes: the record must not
    w.publish("c.py", 1)
    rec = w.source.records.get("cp-1")
    assert rec is not None
    assert [d.message for d in w.source.snapshot(tmp_path / "a.py", "cp-1").before or ()] == ["m3"]
    assert w.source.snapshot(tmp_path / "open.py", "cp-1").before == ()  # looked at, clean
    assert w.source.snapshot(tmp_path / "c.py", "cp-1").before is None  # not checked then
    assert w.source.snapshot(tmp_path / "a.py", "cp-9").before is None  # no such record
    assert w.source.snapshot(tmp_path / "a.py").before is None


def test_open_files_count_as_checked_only_when_the_servers_were_ready(tmp_path: Path) -> None:
    w = World(tmp_path)
    w.proj.docs[uri_key(w.uri("open.py"))] = object()
    w.proj.progress = {"x": 1}  # still indexing
    w.source.record("cp-1", tmp_path)
    assert w.source.snapshot(tmp_path / "open.py", "cp-1").before is None
