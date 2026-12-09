"""Navigation: go to definition / declaration / …, references (a quick panel with preview),
opening a target, and C / C++ header <-> source (``ui/lsp/features.py`` keeps the entry
points). A plugin's definition providers (API 1.2.0) are asked next to the server."""

from __future__ import annotations

import concurrent.futures
import logging
import os
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from untitled3000.core.providers import Stamp, Target, is_stale, merge_targets
from untitled3000.core.textpos import Pos, Span, span_from_lsp
from untitled3000.services.lsp.uris import uri_to_path
from untitled3000.ui.lsp.helpers import _pos, _select_payload, line_text
from untitled3000.ui.palette import QuickItem

if TYPE_CHECKING:
    from untitled3000.ui.editor.view import EditorView
    from untitled3000.ui.lsp.bridge import LspBridge, ViewDoc
    from untitled3000.ui.main_frame import MainFrame
    from untitled3000.ui.plugins.providers import ProviderRun

log = logging.getLogger(__name__)


class Navigation:
    def __init__(
        self,
        frame: MainFrame,
        bridge: LspBridge,
        doc: Callable[[EditorView | None], ViewDoc | None],
        note_starting: Callable[[ViewDoc], None],
        stamp: Callable[[EditorView, bool], Stamp],
        settled: Callable[..., None],
        plugin_run: Callable[..., ProviderRun],
        report: Callable[[str, BaseException], None],
        when_done: Callable[..., None],
    ) -> None:
        self.frame = frame
        self.bridge = bridge
        self._doc = doc
        self._note_starting = note_starting
        self._stamp = stamp
        self._settled = settled
        self._plugin_run = plugin_run
        self._report = report
        self._when_done = when_done
        self._goto_run: ProviderRun | None = None  # … their definition providers

    # -- navigation -------------------------------------------------------------------------
    def goto(self, view: EditorView, kind: str = "definition") -> None:
        """Jump to the ``kind`` (definition, declaration …) of the symbol at the caret; for
        definitions the plugins' providers (API 1.2.0) are asked too and their targets
        merged with the language server's. Answers are dropped once the caret moved, the
        text changed or another tab became active."""
        doc = self._doc(view)
        entries = self.bridge.plugin_providers("definition", view) if kind == "definition" else []
        builtin = kind == "definition" and self._builtin_applies(view)
        if doc is None and not entries and not builtin:
            self.frame.set_status_message("No language server for this tab")
            return
        if doc is not None:
            self._note_starting(doc)
        offset = view.GetCurrentPos()
        label = kind.replace("_", " ")
        stamp = self._stamp(view, False)
        if self._goto_run is not None:
            self._goto_run.cancel()
            self._goto_run = None
        waiting = {"lsp": doc is not None, "plugins": bool(entries)}
        got: dict[str, Any] = {"lsp": None, "exc": None, "answers": []}

        def finish() -> None:
            if any(waiting.values()) or not view or is_stale(stamp, self._stamp(view, False)):
                return
            if self.frame.active_view() is not view:
                return
            exc = got["exc"]
            plugin_targets = [
                Target(
                    str(loc.path),
                    loc.line,
                    loc.column,
                    loc.title,
                    a.entry.plugin,
                    a.entry.seq,
                    ("chars", loc.path, loc.line, loc.column),
                )
                for a in got["answers"]
                for loc in a.value
            ]
            targets = merge_targets(
                self._lsp_targets(got["lsp"] or []),
                plugin_targets,
                case_sensitive=os.name != "nt",
            )
            if not targets and builtin:
                # nothing from the server / the plugins (or none of them): the built-in
                # lookup reads the project's files (core/definitions)
                if exc is not None:
                    log.info("%s: %s", label, exc)
                self._builtin_goto(view, offset, stamp, label)
                return
            if exc is not None and not targets:
                self._report(label.title(), exc)
                return
            if exc is not None:
                log.info("%s: %s", label, exc)
            self._show_targets(targets, f"No {label} found", label)

        if doc is not None:

            def lsp_done(result: Any, exc: BaseException | None) -> None:
                waiting["lsp"] = False
                got["lsp"], got["exc"] = result, exc
                finish()

            request = getattr(doc.manager, kind)
            self._settled(request(doc.uri, _pos(view.pos_of(offset))), lsp_done)
        if entries:

            def plugins_done(answers: list[Any]) -> None:
                if self._goto_run is run:
                    self._goto_run = None
                waiting["plugins"] = False
                got["answers"] = answers
                finish()

            run = self._plugin_run(entries, view, offset, plugins_done)
            self._goto_run = run
            run.start()
        if not any(waiting.values()):
            finish()

    # -- built-in definitions (core/definitions) ----------------------------------------------
    def _builtin_applies(self, view: EditorView) -> bool:
        from untitled3000.core import definitions

        if not definitions.supports(view.buffer.syntax) or view.is_large():
            return False
        return bool(view.setting("lsp.builtin_definitions", True))

    def _builtin_goto(self, view: EditorView, offset: int, stamp: Stamp, label: str) -> None:
        """Ask the built-in lookup in a worker thread; show its targets if the tab, the
        text and the caret are still the same."""
        from untitled3000.core import definitions
        from untitled3000.core.async_bridge import run_async
        from untitled3000.ui.plugins.wx_positions import to_char

        root = self.frame.project_root
        path = view.buffer.path
        req = definitions.Request(
            syntax=view.buffer.syntax,
            text=view.GetText(),
            offset=to_char(view, offset),
            path=str(path) if path is not None else None,
            root=str(root) if root is not None else None,
        )
        self.frame.set_status_message(f"Looking for the {label}…")

        async def work() -> list[definitions.Location]:
            import asyncio

            loop = asyncio.get_running_loop()
            return await loop.run_in_executor(None, definitions.find_definitions, req)

        def found(locs: list[definitions.Location]) -> None:
            if not self.frame or not view or is_stale(stamp, self._stamp(view, False)):
                return
            if self.frame.active_view() is not view:
                return
            self.frame.set_status_message("")
            self._show_targets(_builtin_targets(locs), f"No {label} found", label)

        def failed(exc: BaseException) -> None:
            log.warning("built-in %s lookup failed: %s", label, exc)
            if self.frame:
                self.frame.set_status_message(f"No {label} found")

        app = self.frame.app
        run_async(app.runtime, app.dispatcher, work(), on_done=found, on_error=failed)

    def references(self, view: EditorView) -> None:
        doc = self._doc(view)
        if doc is None:
            self.frame.set_status_message("No language server for this tab")
            return
        self._note_starting(doc)
        pos = view.pos_of(view.GetCurrentPos())
        fut = doc.manager.references(doc.uri, _pos(pos), True)
        self._when_done(
            fut,
            lambda locs: self._show_locations(locs, "No references found", "references"),
            "References",
        )

    def _location_rows(self, locations: Sequence[Any]) -> list[tuple[Path, Span]]:
        out: list[tuple[Path, Span]] = []
        for loc in locations or []:
            path = uri_to_path(loc.get("uri", ""))
            if path is not None:
                out.append((path, span_from_lsp(loc.get("range"))))
        return out

    def _lsp_targets(self, locations: Sequence[Any]) -> list[Target]:
        return [
            Target(
                str(path),
                span.start.line,
                span.start.col,
                payload=("pos", path, span.start, span.end),
            )
            for path, span in self._location_rows(locations)
        ]

    def _show_locations(self, locations: Sequence[Any], empty: str, what: str) -> None:
        self._show_targets(self._lsp_targets(locations), empty, what)

    def _show_targets(self, targets: Sequence[Target], empty: str, what: str) -> None:
        """None → ``empty`` in the status bar; one → open it; several → a list with
        preview (a plugin's ``title`` first, the place as its hint)."""
        if not targets:
            self.frame.set_status_message(empty)
            return
        if len(targets) == 1:
            self._jump(targets[0].payload)
            return
        items: list[QuickItem] = []
        for t in targets:
            path = t.payload[1]
            where = f"{self._rel(path)}:{t.line + 1}"
            if t.title:
                items.append(QuickItem(t.title, where, t.payload))
            else:
                items.append(QuickItem(where, self._line_preview(path, t.line), t.payload))
        self._pick(items, f"{len(items)} {what}")

    def _jump(self, payload: tuple[Any, ...]) -> None:
        """Open a target: ``("pos", path, start, end)`` (a language server's, UTF-8 columns)
        or ``("chars", path, line, column)`` (a plugin's, character column)."""
        if payload[0] == "pos":
            _, path, a, b = payload
            self.frame.open_at(path, a, b)
            return

        def arrive(v: EditorView) -> None:
            _select_payload(v, payload)
            v.SetFocus()

        self.frame.open_file(Path(payload[1]), then=arrive)

    def _pick(self, items: list[QuickItem], placeholder: str) -> None:
        frame = self.frame
        origin = frame.active_view()
        state = (origin, origin.selections(), origin.GetFirstVisibleLine()) if origin else None

        def preview(item: QuickItem | None) -> None:
            if item is None or item.payload is None or item.payload[0] not in ("pos", "chars"):
                return
            payload = item.payload
            frame.open_preview(Path(payload[1]), then=lambda v: _select_payload(v, payload))

        def chosen(item: QuickItem) -> None:
            if item.payload is None:
                return
            payload = item.payload

            def arrive(v: EditorView) -> None:
                _select_payload(v, payload)
                v.SetFocus()

            frame.commit_preview(Path(payload[1]), then=arrive)

        def cancelled() -> None:
            frame.close_preview()
            if state is not None and state[0]:
                view, sels, top = state
                frame.focus_view(view)
                view.set_selections(sels)
                view.SetFirstVisibleLine(top)

        frame.quick_panel().show(
            items, chosen, placeholder=placeholder, on_highlight=preview, on_cancel=cancelled
        )

    def _rel(self, path: Path) -> str:
        root = self.frame.project_root
        if root is not None:
            try:
                return str(path.relative_to(root))
            except ValueError:
                pass
        return str(path)

    def _line_preview(self, path: Path, line: int) -> str:
        for view in self.frame.all_views():
            if view.buffer.path == path:
                return line_text(view, line).strip()[:80]
        return ""

    # -- C / C++: header ↔ source -----------------------------------------------------------
    def switch_header_source(self, view: EditorView) -> None:
        """Open the header of a source file (or the source of a header): clangd's answer
        first; without one (no server, no answer, error) a file of the same name next to it
        or in the paired folder (``include`` ↔ ``src``)."""
        path = view.buffer.path
        if path is None:
            self.frame.set_status_message("Switch header/source: save the file first")
            return
        doc = self._doc(view)
        if doc is None:
            self._switch_by_name(path)
            return
        fut = doc.manager.switch_source_header(doc.uri)

        def done(f: concurrent.futures.Future[Any]) -> None:
            if f.cancelled():
                return
            uri = f.result() if f.exception() is None else None
            if f.exception() is not None:
                log.info("switchSourceHeader failed: %s", f.exception())

            def run() -> None:
                if not self.frame:
                    return
                target = uri_to_path(uri) if isinstance(uri, str) else None
                if target is not None:
                    self.frame.open_file(target)
                else:
                    self._switch_by_name(path)

            self.frame.app.dispatcher.post(run)

        fut.add_done_callback(done)

    def _switch_by_name(self, path: Path) -> None:
        from untitled3000.core.async_bridge import run_async
        from untitled3000.core.cpp import counterpart_candidates, find_counterpart

        if not counterpart_candidates(path):
            self.frame.set_status_message("Switch header/source: not a C / C++ file")
            return

        async def work() -> Path | None:
            import asyncio

            return await asyncio.get_running_loop().run_in_executor(None, find_counterpart, path)

        def found(target: Path | None) -> None:
            if not self.frame:
                return
            if target is None:
                self.frame.set_status_message(f"No header / source file found for {path.name}")
            else:
                self.frame.open_file(target)

        app = self.frame.app
        run_async(app.runtime, app.dispatcher, work(), on_done=found)


def _builtin_targets(locs: Sequence[Any]) -> list[Target]:
    """``core.definitions.Location`` → targets (UTF-8 columns: the language servers'
    payload), the same line once."""
    out: list[Target] = []
    seen: set[tuple[str, int]] = set()
    for loc in locs:
        key = (os.path.normcase(loc.path), loc.line)
        if key in seen:
            continue
        seen.add(key)
        start = Pos(loc.line, loc.col)
        end = Pos(loc.line, loc.end_col) if loc.end_col is not None else start
        out.append(
            Target(
                loc.path, loc.line, loc.col, loc.title, payload=("pos", Path(loc.path), start, end)
            )
        )
    return out
