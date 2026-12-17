"""The list commands of the review threads of an agent diff tab (no wx: a window-like and a
tab-like object, so tests drive them without a window)."""

from __future__ import annotations

from typing import Any

from untitled3000.core.review import threads as T


def _items(tab: Any) -> list[Any]:
    from untitled3000.ui.palette import QuickItem

    th = tab.threads
    root = th.host.root
    rel = th.rel
    if root is None or rel is None:
        return []
    found = th.host.store.threads(root, rel)
    found.sort(key=lambda t: (t.resolved, -t.updated))
    out = []
    for t in found:
        last = t.messages[-1]
        who = "Claude" if last.author == "agent" else "You"
        state = "resolved" if t.resolved else "open"
        out.append(
            QuickItem(
                f"{t.path}:{t.span}  [{state}]",
                hint=f"{len(t.messages)} messages",
                payload=t,
                detail=f"{who}: {last.text.splitlines()[0][:100] if last.text else ''}",
            )
        )
    return out


def show_threads(frame: Any, tab: Any) -> None:
    """Pick a thread of ``tab``; the page jumps to its lines."""
    items = _items(tab)
    if not items:
        frame.set_status_message("This diff has no review threads")
        return

    def chosen(item: Any) -> None:
        t: T.Thread = item.payload
        tab.controller.reveal(t.side, t.start)

    frame.quick_panel().show(items, chosen, placeholder="Review threads of this diff")


def copy_thread(frame: Any, tab: Any) -> None:
    """Pick a thread of ``tab``; its Markdown goes to the clipboard."""
    items = _items(tab)
    if not items:
        frame.set_status_message("This diff has no review threads")
        return

    def chosen(item: Any) -> None:
        text = tab.threads.markdown_of(item.payload.id)
        if text is None:
            frame.set_status_message("The thread is gone")
            return
        tab.controller.host.copy(text)
        frame.set_status_message("Thread copied as Markdown")

    frame.quick_panel().show(items, chosen, placeholder="Copy which thread as Markdown?")


def pick(rows: list[tuple[int, Any]], row: int, direction: int) -> Any | None:
    """The first of ``rows`` ``(row, thread)`` (document order) after ``row`` (``direction``
    > 0) or the last before it; None: there is none that way."""
    if direction >= 0:
        return next((t for r, t in rows if r > row), None)
    return next((t for r, t in reversed(rows) if r < row), None)


def goto_thread(frame: Any, tab: Any, direction: int) -> None:
    """Move the cursor of ``tab`` to the next / previous open thread of the diff (wrapping)."""
    shown, _orphans = tab.threads.wire_threads()
    rows = sorted((t["row"], t) for t in shown if not t["resolved"] and t["row"] is not None)
    if not rows:
        frame.set_status_message("No open review threads in this diff")
        return
    cursor = tab.controller.cursor
    target = pick(rows, cursor if cursor is not None else -1, direction)
    wrapped = target is None
    if target is None:
        target = rows[0][1] if direction >= 0 else rows[-1][1]
    tab.controller.reveal(target["side"], target["line"])
    pos = [t for _, t in rows].index(target) + 1
    frame.set_status_message(
        f"Review thread {pos} of {len(rows)}" + (" (wrapped)" if wrapped else "")
    )
