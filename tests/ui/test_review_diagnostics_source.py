"""The GUI-thread side of the diagnostics provider (``ui/review_diagnostics.py``): snapshots,
the loop-to-GUI hand-off, the debounce that keeps typing cheap, checkpoint records."""

from __future__ import annotations

import asyncio
import queue
import threading
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from tests.core.test_review_diagnostics import diag
from untitled3000.core.async_bridge import ManualDispatcher
from untitled3000.core.diagnostics import DiagnosticStore
from untitled3000.core.uris import uri_key
from untitled3000.services.lsp.uris import path_to_uri
from untitled3000.services.lsp.uris import uri_key as lsp_key
from untitled3000.ui.review_diagnostics import DEBOUNCE, DiagnosticsSource


class FakeView:
    def __init__(self, path: Path, text: str, *, proj: Any = None) -> None:
        self.buffer = SimpleNamespace(path=path, syntax="python")
        # served by the project ``proj`` (None: no language server has the file)
        self.lsp_doc = SimpleNamespace(project=proj, uri=path_to_uri(path)) if proj else None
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
        #: the servers that have checked the current text of every open document
        self.checked_by: frozenset[str] = frozenset({"srv"})
        self.proj = SimpleNamespace(
            store=self.store,
            docs={},
            root=root,
            manager=SimpleNamespace(checked_by=lambda uri: self.checked_by),
        )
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
        self,
        name: str = "a.py",
        *lines: int,
        store: DiagnosticStore | None = None,
        server: str = "srv",
    ) -> None:
        (self.store if store is None else store).set(
            self.uri(name), server, [replace(diag(n, f"m{n}"), server=server) for n in lines]
        )

    def open(self, name: str, text: str = "x\n") -> FakeView:
        """A tab of ``name`` the project's servers have."""
        view = FakeView(self.root / name, text, proj=self.proj)
        self.views.append(view)
        self.proj.docs[lsp_key(self.uri(name))] = view  # not the stores' kind of key
        return view


def test_snapshot_merges_the_stores_and_the_open_tab(tmp_path: Path) -> None:
    w = World(tmp_path)
    path = tmp_path / "a.py"
    w.publish("a.py", 3)
    w.publish("a.py", 5, store=w.extra)
    w.open("a.py", "text\n")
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
    w.views.append(FakeView(tmp_path / "c.py", ""))
    snap = w.source.snapshot(tmp_path / "c.py")
    assert not snap.checked and not snap.wanted


def test_checked_and_clean_needs_an_open_document(tmp_path: Path) -> None:
    w = World(tmp_path)
    w.publish("a.py")  # an empty list for a file that is not open says nothing
    snap = w.source.snapshot(tmp_path / "a.py")
    assert not snap.checked and snap.wanted
    w.publish("a.py", 3)
    assert w.source.snapshot(tmp_path / "a.py").checked
    w.open("b.py")
    assert w.source.snapshot(tmp_path / "b.py").checked
    w.checked_by = frozenset()
    assert not w.source.snapshot(tmp_path / "b.py").checked


def test_the_marks_stay_while_a_server_works_on_the_new_text(tmp_path: Path) -> None:
    w = World(tmp_path)
    w.open("a.py")
    w.publish("a.py", 3)
    w.checked_by = frozenset()  # an edit: the squiggles stay in the editor, and here
    assert len(w.source.snapshot(tmp_path / "a.py").diagnostics) == 1


def test_the_owner_of_an_open_document_wins_and_other_stores_are_deduplicated(
    tmp_path: Path,
) -> None:
    w = World(tmp_path)
    other = SimpleNamespace(
        store=DiagnosticStore(), docs={}, manager=SimpleNamespace(checked_by=lambda u: frozenset())
    )
    w.app.lsp.projects["q"] = other
    other.store.set(w.uri(), "srv", [replace(diag(9, "from the other project"), server="srv")])
    w.publish("a.py", 3)
    w.open("a.py")
    assert [d.message for d in w.source.snapshot(tmp_path / "a.py").diagnostics] == ["m3"]
    w.views.clear()  # closed: both projects report; the same problem is told once
    other.store.set(
        w.uri(),
        "srv",
        [
            replace(diag(3, "m3"), server="srv"),
            replace(diag(9, "from the other project"), server="srv"),
        ],
    )
    messages = sorted(d.message for d in w.source.snapshot(tmp_path / "a.py").diagnostics)
    assert messages == ["from the other project", "m3"]


def test_views_are_found_by_path_key(tmp_path: Path) -> None:
    w = World(tmp_path)
    w.open("a.py")
    other = tmp_path / "sub" / ".." / "a.py"
    assert w.source.snapshot(other).stamp == 1


def test_the_text_is_reused_while_a_run_holds_it_and_buffer_unchanged(tmp_path: Path) -> None:
    w = World(tmp_path)
    view = w.open("a.py", "x\n")
    first = w.source.snapshot(tmp_path / "a.py")
    assert w.source.texts == 1
    assert w.source.snapshot(tmp_path / "a.py").text is first.text and w.source.texts == 1
    view.change_counter = 2
    assert w.source.snapshot(tmp_path / "a.py").text == "x\n" and w.source.texts == 2
    del first
    import gc

    gc.collect()  # weakly held: nobody holds the old one any more
    assert len(w.source._texts) <= 1  # pyright: ignore[reportPrivateUsage]


def test_watched_keeps_no_text(tmp_path: Path) -> None:
    w = World(tmp_path)
    w.open("a.py", "big text\n")
    w.source.snapshot(tmp_path / "a.py")
    ((_, snap),) = w.source.watched.values()
    assert snap.text is None and snap.before is None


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


def settle(w: World, shown: set[str]) -> None:
    """One debounce pass with ``shown`` as the files the diff tabs show."""
    w.source.shown = lambda: shown  # type: ignore[method-assign]
    w.dispatcher.advance(DEBOUNCE + 0.01)


def test_edits_of_a_shown_file_are_debounced_and_one_change_is_one_run(
    tmp_path: Path,
) -> None:
    w = World(tmp_path)
    path = tmp_path / "a.py"
    w.publish("a.py", 3)
    view = w.open("a.py")
    key = uri_key(w.uri())
    w.source.snapshot(path)  # a provider run: now watched
    w.source.shown = lambda: {key}  # type: ignore[method-assign]

    for _ in range(30):
        w.source.stores_changed({key})
    assert len(w.dispatcher._timers) == 1  # type: ignore[attr-defined]
    w.dispatcher.advance(DEBOUNCE + 0.01)
    assert w.changes == 0  # nothing really changed

    view.change_counter = 2  # the buffer was edited
    w.source.stores_changed({key})
    w.dispatcher.advance(DEBOUNCE + 0.01)
    assert w.changes == 1
    # no rerun happened here (a fake registry): the next pass must not report it again
    w.source.stores_changed({key})
    w.dispatcher.advance(DEBOUNCE + 0.01)
    assert w.changes == 1

    w.publish("a.py", 3, 9)  # the server found one more
    w.source.stores_changed({key})
    w.dispatcher.advance(DEBOUNCE + 0.01)
    assert w.changes == 2


def test_a_file_no_diff_tab_shows_any_more_is_dropped_and_never_reruns(tmp_path: Path) -> None:
    w = World(tmp_path)
    path = tmp_path / "a.py"
    w.publish("a.py", 3)
    view = w.open("a.py")
    key = uri_key(w.uri())
    w.source.snapshot(path)
    w.source.stores_changed({key})
    settle(w, {key})  # one pass: the tab's run is no longer "new"
    w.source.stores_changed({key})
    view.change_counter = 5  # typed in the file, its diff tab is gone
    settle(w, set())
    assert w.changes == 0 and not w.source.watched
    w.source.stores_changed({key})  # nothing is watched: nothing is armed
    assert w.dispatcher._timers == []  # type: ignore[attr-defined]


def test_a_failing_pass_does_not_escape_and_close_cancels_the_timer(tmp_path: Path) -> None:
    w = World(tmp_path)
    w.publish("a.py", 3)
    w.source.snapshot(tmp_path / "a.py")
    key = uri_key(w.uri())

    def boom() -> set[str]:
        raise RuntimeError("a destroyed view")

    w.source.shown = boom  # type: ignore[method-assign]
    w.source.stores_changed({key})
    w.dispatcher.advance(DEBOUNCE + 0.01)  # must not raise
    assert w.changes == 0
    w.source.stores_changed({key})
    w.source.close()
    w.dispatcher.advance(DEBOUNCE + 0.01)
    assert w.changes == 0 and not w.source.watched


def test_the_watch_list_is_bounded_and_can_be_dropped(tmp_path: Path) -> None:
    w = World(tmp_path)
    for i in range(200):
        w.source.snapshot(tmp_path / f"f{i}.py")
    assert len(w.source.watched) == 128
    w.source.forget()
    assert not w.source.watched


def test_a_record_keeps_what_was_published_and_the_files_checked_then(tmp_path: Path) -> None:
    w = World(tmp_path)
    w.publish("a.py", 3)
    w.open("clean.py")  # its server answered: nothing found
    w.source.record("cp-1", tmp_path, "s1", "prompt")
    w.publish("a.py", 3, 9)  # later the store changes: the record must not
    w.publish("c.py", 1)
    assert [d.message for d in w.source.snapshot(tmp_path / "a.py", "cp-1").before or ()] == ["m3"]
    assert w.source.snapshot(tmp_path / "clean.py", "cp-1").before == ()
    assert w.source.snapshot(tmp_path / "c.py", "cp-1").before is None  # not checked then
    assert w.source.snapshot(tmp_path / "a.py", "cp-9").before is None  # no such record
    assert w.source.snapshot(tmp_path / "a.py").before is None


def test_a_file_opened_just_before_the_prompt_is_not_checked_until_published(
    tmp_path: Path,
) -> None:
    w = World(tmp_path)
    w.open("open.py")
    w.publish("open.py", 3)  # shown, but for an older text
    w.checked_by = frozenset()  # no server has answered for the current one yet
    w.source.record("cp-1", tmp_path)
    assert w.source.snapshot(tmp_path / "open.py", "cp-1").before is None


def test_a_server_that_had_not_answered_at_the_checkpoint_makes_no_claim(tmp_path: Path) -> None:
    w = World(tmp_path)
    w.open("a.py")
    w.publish("a.py", 3)
    w.source.record("cp-1", tmp_path)  # "slow" is still working on the file
    assert len(w.source.snapshot(tmp_path / "a.py", "cp-1").before or ()) == 1
    w.publish("a.py", 7, server="slow")  # an old problem, told late
    assert w.source.snapshot(tmp_path / "a.py", "cp-1").before is None


def test_a_closed_file_without_diagnostics_is_not_known_to_be_clean(tmp_path: Path) -> None:
    w = World(tmp_path)
    w.publish("a.py")  # what many servers publish when the file is closed
    w.source.record("cp-1", tmp_path)
    w.publish("a.py", 3)  # opened again: its old problems are back
    assert w.source.snapshot(tmp_path / "a.py", "cp-1").before is None


def test_extra_stores_count_as_checked_in_a_record(tmp_path: Path) -> None:
    w = World(tmp_path)
    w.publish("s.json", 1, store=w.extra)
    w.source.record("cp-1", tmp_path)
    assert len(w.source.snapshot(tmp_path / "s.json", "cp-1").before or ()) == 1


def test_checkpoint_taken_records_prompts_and_manual_ones_but_not_turn_ends(
    tmp_path: Path,
) -> None:
    from untitled3000.core.agent_changes import Checkpoint
    from untitled3000.ui.review_assist import checkpoint_taken

    w = World(tmp_path)
    w.app._review_diagnostics = w.source  # type: ignore[attr-defined]
    for i, origin in enumerate(("prompt", "manual", "turn_end")):
        cp = Checkpoint(f"cp-{i}", 1, str(tmp_path), "", origin, "s1")  # type: ignore[arg-type]
        checkpoint_taken(w.app, cp, tmp_path)
    assert [w.source.records.get(f"cp-{i}") is not None for i in range(3)] == [True, True, False]


class FakeBridgeFrame:
    def __init__(self, source: Any) -> None:
        self.app = SimpleNamespace(
            _review_diagnostics=source,
            dispatcher=SimpleNamespace(post_latest=lambda *_a: None, post=lambda _f: None),
        )

    def all_views(self) -> list[Any]:
        return []


def test_the_lsp_bridge_tells_the_source_which_files_changed(tmp_path: Path) -> None:
    from untitled3000.ui.lsp.bridge import LspBridge

    seen: list[set[str]] = []
    source = SimpleNamespace(stores_changed=lambda keys: seen.append(set(keys)))
    bridge = object.__new__(LspBridge)
    bridge.frame = FakeBridgeFrame(source)  # type: ignore[assignment]
    bridge.extra_stores = []
    bridge.counted_stores = []
    uri = path_to_uri(tmp_path / "a.py")
    w_proj: Any = SimpleNamespace()
    bridge._diagnostics_changed(w_proj, frozenset({uri}))  # pyright: ignore[reportPrivateUsage]
    bridge._extra_changed(frozenset({uri}))  # pyright: ignore[reportPrivateUsage]
    assert seen == [{uri}, {uri}]
    bridge.frame.app._review_diagnostics = None  # no diff tab asked yet: nothing to tell  # type: ignore[attr-defined]
    bridge._diagnostics_changed(w_proj, frozenset({uri}))  # pyright: ignore[reportPrivateUsage]
    assert len(seen) == 2
