"""Import check of MicroPython files in the editor: squiggles and Problems rows for imports
the board's firmware, ``lib/`` and the project cannot satisfy, and the "Install ... with mip"
quick fix.

:class:`ImportChecks` (one per window, ``frame.micropython.imports``) runs
:func:`~untitled3000.core.mpy_imports.check_imports` for the Python files **under the sync
root** of a MicroPython project: every file when ``sync_root`` is set, else only a file that
imports ``machine`` or has a ``# board:`` comment; never a ``.pyi`` or a file the sync's own
exclude rules leave out. Its diagnostics
go into the **same store as the pin checks** (``PinChecks.store``; source ``micropython``,
server key :data:`SERVER`), so Problems, squiggles, F8 and the status counts need nothing new.

* What an import is checked against: the module list of the board (``DeviceBridge.board_modules``:
  read from the stored copy at connect, or by ``micropython.read_board_modules``; the board is
  never asked here) - warnings, for a file of the list's own port or with no board of its own;
  else the built-in list of the file's port - hints, "approximate". Plus ``lib/`` and the sync
  root only (what reaches the board; read in the background each run, so an install shows at
  once).
* The GUI thread only takes the text and applies the result; parsing and listing folders run
  through ``AsyncRuntime.run_blocking``. Typing is debounced like the pin checks (two quiet
  ticks); open, save, tab switch, a board / module-list / settings / project change check at
  once. A result whose key is no longer current is dropped.
* The quick fix (``LspBridge.add_native_actions``): "Install <package> with mip" when the
  package index **already fetched this session** has the name, else "Search the package index
  for <name>..." - both run ``micropython.install_package``. Nothing is downloaded to decide a
  diagnostic.
* ``micropython.check_imports`` (user setting, ``project.json`` override) = off: diagnostics
  are cleared and nothing runs.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from untitled3000.core.async_bridge import Cancellable, run_async
from untitled3000.core.disposable import Disposable
from untitled3000.core.events import (
    ActiveViewChanged,
    BufferClosed,
    BufferOpened,
    BufferSaved,
    ProjectConfigChanged,
    SettingsChanged,
)
from untitled3000.core.mpy_pin_sched import RunKey, Settle, is_current, needs_run
from untitled3000.core.paths import path_key
from untitled3000.ui.lsp.bridge import view_uri

if TYPE_CHECKING:
    import concurrent.futures

    from untitled3000.core.diagnostics import Diagnostic
    from untitled3000.ui.editor.view import EditorView
    from untitled3000.ui.micropython.bridge import DeviceBridge

log = logging.getLogger(__name__)

SERVER = "micropython-imports"  # the server key in the shared store (pins use "micropython")
TICK_S = 0.25
SETTING = "micropython.check_imports"


@dataclass(frozen=True, slots=True)
class _Project:
    """What the project's ``project.json`` and the settings say (read in the background)."""

    sync_root: Path | None  # None: no project folder
    check: bool
    explicit_root: bool  # ``sync_root`` was set: every file under it is the board's
    excludes: tuple[str, ...] = ()  # the sync's own exclude rules (project + sync_exclude)


@dataclass(slots=True)
class _State:
    view: EditorView
    uri: str
    key: RunKey | None = None
    running: bool = False


@dataclass(frozen=True, slots=True)
class _Job:
    text: str
    sync_root: Path
    rel: str | None  # the file relative to the sync root (posix), None: unsaved
    excludes: tuple[str, ...]
    modules: frozenset[str] | None
    label: str
    port: str


def _work(job: _Job) -> tuple[bool, list[Diagnostic]]:
    """(stale, diagnostics) - off the GUI thread: parses the text, lists the folders."""
    from untitled3000.core.mpy_imports import ImportEnv, check_imports, collect_imports
    from untitled3000.core.mpy_sync import make_rules
    from untitled3000.services.micropython.imports import local_module_names

    scan = collect_imports(job.text)
    if scan.stale:
        return True, []
    if not scan.refs:
        return False, []
    if job.rel is not None and make_rules(job.sync_root, job.excludes).is_ignored(job.rel, False):
        return False, []  # the sync leaves this file out: it never reaches the board
    local = local_module_names(job.sync_root)
    env = ImportEnv(modules=job.modules, local=local, label=job.label, port=job.port)
    return False, [d.to_diagnostic() for d in check_imports(scan, env)]


class ImportChecks:
    def __init__(self, bridge: DeviceBridge) -> None:
        assert bridge.pins is not None, "the import check shares the pin checks' store"
        self.bridge = bridge
        self.frame = bridge.frame
        self.app = bridge.app
        self.store = bridge.pins.store
        self.closed = False
        self._states: dict[int, _State] = {}
        self._generation = 0
        self._project: _Project | None = None
        self._project_key: str | None = None
        self._timer: Cancellable | None = None
        self._settle = Settle(2)
        self._enabled = True
        bus = self.app.bus
        self._subs: list[Disposable] = [
            bus.on(ActiveViewChanged, self._on_view_event, owner="window"),
            bus.on(BufferOpened, self._on_view_event, owner="window"),
            bus.on(BufferSaved, self._on_saved, owner="window"),
            bus.on(BufferClosed, self._on_closed, owner="window"),
            bus.on(SettingsChanged, self._on_settings, owner="window"),
            bus.on(ProjectConfigChanged, self._on_project_config, owner="window"),
            bridge.on_board_changed(self._on_board_changed),
            bridge.on_modules_changed(self._on_modules_changed),
            bridge.on_target_changed(self._on_target_changed),
            self.frame.lsp.add_native_actions(self),
        ]

    # ------------------------------------------------------------------ public API

    def enabled(self) -> bool:
        """``micropython.check_imports``: the project's value over the user's."""
        proj = self._project
        if proj is not None:
            return proj.check  # already the user's value with the project's on top
        v = self.app.settings.get(SETTING, True)
        return v if isinstance(v, bool) else True

    def check(self, view: EditorView) -> None:
        """Check ``view`` now unless its text, board and sources were checked already."""
        if self.closed or not view:
            return
        bid = view.buffer.id
        proj = self._project
        if proj is None:
            self._load_project()  # the result checks the active view again
            return
        if not self.enabled() or view.buffer.syntax != "python" or not self._in_scope(view, proj):
            self._drop(bid)
            return
        st = self._states.get(bid)
        if st is not None and st.running:
            return
        res = self.bridge.board_for(view)
        key = RunKey(bid, view.change_counter, res.board, self._generation)
        if st is not None and not needs_run(st.key, key):
            return
        if st is None:
            st = self._states[bid] = _State(view, view_uri(view))
        st.view = view
        self._start(st, key, res.board, res.source, proj)

    def check_all(self) -> None:
        """Every open Python file again (the module list / project changed)."""
        self._generation += 1
        for view in self.frame.views():
            if view.buffer.syntax == "python":
                self.check(view)

    # ------------------------------------------------------------------ scope

    def _in_scope(self, view: EditorView, proj: _Project) -> bool:
        path = view.buffer.path
        if path is None or proj.sync_root is None:
            return False
        if not Path(path_key(path)).is_relative_to(Path(path_key(proj.sync_root))):
            return False
        if path.suffix.lower() == ".pyi":  # stubs (the editor's own typings/) are not run
            return False
        if proj.explicit_root:
            return True
        from untitled3000.core.mpy_board_resolve import board_comment, imports_machine

        head = self.bridge._head_text(view)
        return imports_machine(head) or board_comment(head) is not None

    # ------------------------------------------------------------------ running

    def _start(self, st: _State, key: RunKey, board_id: str, source: str, proj: _Project) -> None:
        from untitled3000.core.mpy_imports import MAX_CHARS, port_of

        view = st.view
        st.key = key
        if view.GetLength() > MAX_CHARS or proj.sync_root is None:
            self._apply(st, True, [])
            return
        text = view.GetText()
        if "import" not in text:  # cheap: nothing to check, no worker
            self._apply(st, False, [])
            return
        known = self.bridge.board_modules
        file_port = port_of(board_id)
        # the board's list serves a file of its own port, or one with no board of its own
        # (the default); a file for another board gets that port's approximate list
        if known is not None and known.port and file_port != known.port and source != "default":
            known = None
        path = view.buffer.path
        rel = None
        if path is not None:
            try:
                rel = path.relative_to(proj.sync_root).as_posix()
            except ValueError:
                rel = None
        job = _Job(
            text,
            proj.sync_root,
            rel,
            proj.excludes,
            known.names if known else None,
            known.label if known else "",
            known.port if known and known.port else file_port,
        )
        st.running = True
        try:
            fut = self.app.runtime.run_blocking(_work, job)
        except RuntimeError:  # the background loop is gone (shutting down)
            st.running = False
            return
        bid = key.buffer

        def done(f: concurrent.futures.Future[tuple[bool, list[Diagnostic]]]) -> None:
            if f.cancelled():
                return
            self.app.dispatcher.post(lambda: self._arrived(bid, key, f))

        fut.add_done_callback(done)

    def _arrived(
        self, bid: int, key: RunKey, fut: concurrent.futures.Future[tuple[bool, list[Diagnostic]]]
    ) -> None:
        st = self._states.get(bid)
        if self.closed or st is None:
            return
        st.running = False
        view = st.view
        if not view or not self.enabled():
            return
        exc = fut.exception()
        if exc is not None:
            log.warning("import check failed: %r", exc)
            return
        current = RunKey(
            bid, view.change_counter, self.bridge.board_for(view).board, self._generation
        )
        if not is_current(key, current):
            st.key = None  # the text / board moved: the next tick checks again
            return
        stale, diags = fut.result()
        self._apply(st, stale, diags)

    def _apply(self, st: _State, stale: bool, diags: list[Diagnostic]) -> None:
        view = st.view
        old_uri, st.uri = st.uri, view_uri(view)
        if old_uri != st.uri:
            self.store.set(old_uri, SERVER, [])  # an untitled tab saved under a name
        if not stale:  # a text that does not parse keeps the (shifted) squiggles
            self.store.set(st.uri, SERVER, [replace(d, server=SERVER) for d in diags])

    def _drop(self, bid: int) -> None:
        st = self._states.pop(bid, None)
        if st is not None:
            self.store.set(st.uri, SERVER, [])

    # ------------------------------------------------------------------ the debounce timer

    def _arm(self) -> None:
        if self._timer is not None or self.closed or not self.enabled():
            return
        self._timer = self.app.dispatcher.call_later(TICK_S, self._tick)

    def _tick(self) -> None:
        self._timer = None
        if self.closed or not self.enabled():
            return
        view = self.frame.active_view()
        if view is None or view.buffer.syntax != "python":
            self._settle.reset()
            return  # an event arms the timer again
        counter = view.change_counter
        if self._settle.feed((view.buffer.id, counter)):
            st = self._states.get(view.buffer.id)
            if st is None or st.key is None or st.key.counter != counter:
                self.check(view)
        self._arm()

    # ------------------------------------------------------------------ events

    def _check_active(self) -> None:
        view = self.frame.active_view()
        if view is not None:
            self.check(view)
            self._arm()

    def _on_view_event(self, ev: Any) -> None:
        self._load_project()  # the project folder may have changed (cheap when it did not)
        self._check_active()

    def _on_saved(self, ev: BufferSaved) -> None:
        st = self._states.get(ev.buffer_id)
        if st is not None:
            st.key = None  # a save may rename the file (untitled -> py): check again
        self._check_active()

    def _on_closed(self, ev: BufferClosed) -> None:
        self._drop(ev.buffer_id)

    def _on_board_changed(self, view: EditorView | None, res: Any) -> None:
        if view is not None:
            self.check(view)

    def _on_modules_changed(self) -> None:
        self.check_all()

    def _on_target_changed(self) -> None:
        self._project_key = None  # the active target's sync root / excludes apply
        self._load_project()

    def _on_settings(self, ev: SettingsChanged) -> None:
        if any(k == "micropython" or k.startswith("micropython.") for k in ev.keys):
            self._project_key = None  # sync_root may have changed
            self._load_project()

    def _on_project_config(self, ev: ProjectConfigChanged) -> None:
        root = self.frame.project_root
        if root is not None and path_key(root) == path_key(ev.root):
            self._project_key = None
            self._load_project()  # also: a package was installed into lib/

    def _settings_changed(self) -> None:
        now = self.enabled()
        if now != self._enabled:
            self._enabled = now
            if not now:
                for bid in list(self._states):
                    self._drop(bid)
                self.store.clear_server(SERVER)
        if now:
            self.check_all()

    # ------------------------------------------------------------------ project.json

    def _load_project(self) -> None:
        """The sync root and ``check_imports`` of the project (read in the background)."""
        root = self.frame.project_root
        if root is None:
            if self._project is None or self._project.sync_root is not None:
                self._project_key = None
                self._project = _Project(None, True, False)
                self._settings_changed()
            return
        key = path_key(root)
        if key == self._project_key:
            return
        self._project_key = key
        path = root / ".untitled" / "project.json"
        snap = self.app.settings.get("micropython")
        section = dict(snap) if isinstance(snap, dict) else {}
        active = self.bridge.active_target_name()  # read here: the worker takes no bridge state

        async def read() -> _Project:
            from untitled3000.core.project import load_project_config
            from untitled3000.services.micropython import settings_from, target_from

            cfg, _err = await asyncio.to_thread(load_project_config, path)

            def get(k: str, default: Any) -> Any:
                return section.get(k.split(".", 1)[1], default)

            s = settings_from(get, cfg.micropython)
            t = target_from(get, cfg.micropython, active)
            return _Project(
                t.local_root(root),
                s.check_imports,
                bool(t.sync_root.strip()),
                (*cfg.exclude, *t.sync_exclude),
            )

        def done(value: _Project) -> None:
            if self.closed or self._project_key != key:
                return
            self._project = value
            self._settings_changed()

        try:
            run_async(
                self.app.runtime,
                self.app.dispatcher,
                read(),
                on_done=done,
                on_error=lambda e: log.debug("check_imports: project.json not read: %r", e),
            )
        except RuntimeError:
            self._project_key = None

    # ------------------------------------------------------------------ quick fix

    def code_actions(
        self, view: EditorView, start: int, end: int
    ) -> list[tuple[str, Callable[[], None]]]:
        """ "Install <package> with mip" for the flagged imports touching the selection."""
        if self.closed or view.buffer.id not in self._states:
            return []
        from untitled3000.core.mpy_imports import CODE

        a, b = view.pos_of(start), view.pos_of(end)
        out: list[tuple[str, Callable[[], None]]] = []
        seen: set[str] = set()
        for d in self.store.get(view_uri(view)):
            if d.code != CODE or d.server != SERVER:
                continue
            if not (d.range.start <= b and a <= d.range.end):
                continue
            module = str(d.raw.get("module", ""))
            top = str(d.raw.get("top", ""))
            if not top or top in seen:
                continue
            seen.add(top)
            out.append(self._action(module, top))
        return out

    def _action(self, module: str, top: str) -> tuple[str, Callable[[], None]]:
        from untitled3000.core import mpy_packages as mp
        from untitled3000.services.micropython.mip import cached_index

        index = self.app.settings.get("micropython.mip_index", mp.DEFAULT_INDEX)
        entries = cached_index(index if isinstance(index, str) else mp.DEFAULT_INDEX)
        if entries is not None:
            for name in (module, top):
                if name in entries:
                    return (
                        f"Install {name} with mip",
                        lambda n=name: self._install(n),
                    )
        return (
            f'Search the package index for "{top}"…',
            lambda: self._install(None),
        )

    def _install(self, spec: str | None) -> None:
        self.frame.run_command(
            "micropython.install_package", {"spec": spec} if spec else None, "quick-fix"
        )

    # ------------------------------------------------------------------ lifetime

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        t, self._timer = self._timer, None
        if t is not None:
            t.cancel()
        for s in self._subs:
            s.dispose()
        self._subs.clear()
        self._states.clear()


__all__ = ["SERVER", "SETTING", "ImportChecks"]
