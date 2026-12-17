"""Value hover while stopped (mouse dwell, call tip)."""

from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING

from untitled3000.ui.debug.model import (
    HOVER_MAX,
    hover_expression,
    hoverable_selection,
)
from untitled3000.ui.editor import tips

if TYPE_CHECKING:
    from untitled3000.services.dap import (
        EvaluateResult,
    )
    from untitled3000.ui.editor.view import EditorView

from untitled3000.ui.debug.host import (
    BridgeHost,
    when_done,
)
from untitled3000.ui.debug.views import ViewHook

log = logging.getLogger(__name__)


class HoverMixin(BridgeHost):
    """Hover of the debugger bridge."""

    # == hover ===============================================================================
    def _ensure_dwell(self, view: EditorView) -> None:
        hook: ViewHook | None = view.debug_doc
        if hook is None or not view or not self.setting("hover", True):
            return
        delay = int(self.app.settings.get("lsp.hover_delay_ms", 500) or 500)
        view.acquire_dwell("debug", delay)
        hook.dwell_set = True

    def _release_dwell(self) -> None:
        for v in self.frame.all_views():
            hook: ViewHook | None = v.debug_doc
            if hook is not None and hook.dwell_set:
                hook.dwell_set = False
                if v:
                    v.release_dwell("debug")

    def _hover_start(self, view: EditorView, pos: int) -> None:
        self._hover_gen += 1
        if not self.stopped or pos < 0 or not self.setting("hover", True):
            log.debug(
                "debug hover skipped: stopped=%s pos=%s setting=%s",
                self.stopped,
                pos,
                self.setting("hover", True),
            )
            return
        if self._manager is None or self.frame_id is None:
            log.debug("debug hover skipped: no session / frame (frame_id=%s)", self.frame_id)
            return
        expr = self.expression_at(view, pos)
        if expr is None:
            log.debug("debug hover skipped: no expression at %s", pos)
            return
        text, start = expr
        gen = self._hover_gen
        asked = time.monotonic()
        log.debug("debug hover: evaluate %r in frame %s", text, self.frame_id)

        def ok(r: EvaluateResult) -> None:
            ms = (time.monotonic() - asked) * 1000
            if gen != self._hover_gen or not view or not view.IsShownOnScreen():
                log.debug(
                    "debug hover of %r dropped after %.0f ms: mouse moved on / view hidden",
                    text,
                    ms,
                )
                return
            value = r.result if len(r.result) <= HOVER_MAX else r.result[:HOVER_MAX] + "…"
            tip = f"{text} = {value}"
            lsp_text = self._lsp_hover_text(view)
            self._hover = (view, tip)
            tips.define(view, self.app.theme)
            tips.show(view, start, f"{tip}\n\n{lsp_text}" if lsp_text else tip)
            log.debug(
                "debug hover of %r shown after %.0f ms (LSP text: %s, tip active: %s)",
                text,
                ms,
                bool(lsp_text),
                view.CallTipActive(),
            )

        when_done(
            self.app.dispatcher,
            self._manager.evaluate(text, self.frame_id, "hover"),
            ok,
            lambda e: log.debug("debug hover of %r failed: %s", text, e),
        )

    def expression_at(self, view: EditorView, pos: int) -> tuple[str, int] | None:
        """The selection under ``pos``, else the dotted name there → (text, byte offset).
        A selection counts only when it is a name with attributes / simple indexes
        (:func:`~.model.hoverable_selection`): a hover never evaluates a call."""
        for a, c in view.selections():
            lo, hi = min(a, c), max(a, c)
            if lo <= pos < hi and view.LineFromPosition(lo) == view.LineFromPosition(hi):
                text = view.GetTextRange(lo, hi).strip()
                return (text, lo) if hoverable_selection(text) else None
        line = view.LineFromPosition(pos)
        start = view.PositionFromLine(line)
        text = view.GetLine(line).rstrip("\r\n")
        col = len(view.GetTextRange(start, pos))
        found = hover_expression(text, col)
        if found is None:
            return None
        expr, c0, _c1 = found
        return expr, start + len(text[:c0].encode("utf-8"))

    def _lsp_hover_text(self, view: EditorView) -> str:
        features = getattr(self.frame.lsp, "_features", None)
        if features is None:
            return ""
        getter = getattr(features, "hover_text_for", None)
        return (getter(view) or "") if getter is not None else ""

    def hover_prefix(self, view: EditorView) -> str:
        """Hook for the LSP hover: the debugger value shown for ``view`` (or "")."""
        if self._hover is not None and self._hover[0] is view and self.stopped:
            return self._hover[1]
        return ""

    def _hover_end(self, view: EditorView) -> None:
        self._hover_gen += 1
        if self._hover is not None and self._hover[0] is view:
            self._hover = None
            if view:
                tips.hide(view)

    def _hide_hover(self) -> None:
        self._hover_gen += 1
        hv, self._hover = self._hover, None
        if hv is not None and hv[0]:
            tips.hide(hv[0])

    def hide_popups(self) -> None:
        """Project switch / window deactivated: the hover tip is a separate window."""
        self._hide_hover()
