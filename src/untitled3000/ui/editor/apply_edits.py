"""The one editor-side applier of multi-range edits (see ``core/multi_edit.py``)."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from typing import TYPE_CHECKING

from untitled3000.core.multi_edit import Edit, Sel, plan_edits

if TYPE_CHECKING:
    from untitled3000.ui.editor.view import EditorView


def apply_edits(
    view: EditorView,
    edits: Iterable[Edit],
    selections: Sequence[Sel] | None = None,
    main: int = 0,
) -> list[Sel]:
    """Apply ``edits`` (UTF-8 byte offsets) to ``view`` as one undo action, from the end of
    the document backwards, with the changes handed to ``on_text_changed`` as one batch.

    ``selections`` (``(anchor, caret)`` pairs, positions before the edits) are remapped by
    the rules of ``plan_edits`` and set afterwards, ``main`` indexing the list; the remapped
    list is returned. ``None`` leaves the selections to Scintilla (what it does for a
    ``ReplaceTarget``). Overlapping edits raise ``OverlapError`` before anything is touched.
    Uses ``SetTargetRange`` / ``ReplaceTarget`` only — never the
    main-selection-only ``ReplaceSelection`` / ``AddText``.
    """
    plan = plan_edits(edits, selections or ())
    if plan.steps:
        with view.undo_group(), view.batched_text_changes():
            for start, end, text in plan.steps:
                if start != end or text:
                    view.SetTargetRange(start, end)
                    view.ReplaceTarget(text)
        if selections:
            view.set_selections(list(plan.selections), main)
    return list(plan.selections)
