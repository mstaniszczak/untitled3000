"""Navigation: go to definition / declaration / …, references (a quick panel with preview)
and opening a target (``ui/lsp/features.py`` keeps the entry points). A plugin's definition
providers (API 1.2.0) are asked next to the server."""

from __future__ import annotations

import logging
import os
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from untitled3000.core.providers import Stamp, Target, is_stale, merge_targets
from untitled3000.core.textpos import Span, span_from_lsp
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
        found = self.bridge.plugin_providers("definition", view) if kind == "definition" else []
        entries = [e for e in found if not e.fallback]
        fallbacks = [e for e in found if e.fallback]  # asked last, when nothing was found
        if doc is None and not found:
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
        got: dict[str, Any] = {"lsp": None, "exc": None, "answers": [], "shown": False}

        def finish() -> None:
            if any(waiting.values()) or got["shown"]:
                return
            if not view or is_stale(stamp, self._stamp(view, False)):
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
            if not targets and fallbacks and "fallback" not in got:
                ask_fallbacks()
                return
            got["shown"] = True
            if exc is not None and not targets:
                self._report(label.title(), exc)
                return
            if exc is not None:
                log.info("%s: %s", label, exc)
            self._show_targets(targets, f"No {label} found", label)

        def ask_fallbacks() -> None:
            """Nobody found a target: ask the fallback providers (API 1.9.0)."""
            waiting["fallback"] = True

            def fallback_done(answers: list[Any]) -> None:
                if self._goto_run is fb_run:
                    self._goto_run = None
                waiting["fallback"] = False
                got["answers"] = [*got["answers"], *answers]
                got["fallback"] = True
                finish()

            fb_run = self._plugin_run(fallbacks, view, offset, fallback_done)
            self._goto_run = fb_run
            fb_run.start()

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
        if not any(waiting.values()):  # only fallback providers, or all answered at once
            finish()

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
