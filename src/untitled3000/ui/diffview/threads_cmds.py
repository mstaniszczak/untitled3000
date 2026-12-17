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
        tab.controller.refresh(keep=True)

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
