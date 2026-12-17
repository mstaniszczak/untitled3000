"""Review threads on an agent diff tab (``docs/dev/review-assist.md``, "Agent review threads").

:class:`AgentThreads` gives the diff page of an :class:`~untitled3000.ui.diffview.agent.AgentDiff`
the thread UI the page already has for merge requests: ``threads`` / ``orphans`` in ``init`` and
the ops ``comment`` / ``reply`` / ``resolve``. A message is never kept before it is sent: the
page's composer text goes to the window's prompt box (``ThreadsHost.ask``), and only when the
prompt went out to a Claude Code the thread is created / extended and armed for the agent's
reply (``ThreadStore.arm``). Nothing here imports wx.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from untitled3000.core import history_ui
from untitled3000.core.diffdoc import DiffDocument
from untitled3000.core.review import threads as T

if TYPE_CHECKING:
    from untitled3000.services.review.thread_store import ThreadStore
    from untitled3000.ui.diffview.agent import AgentDiff
    from untitled3000.ui.diffview.controller import DiffController, MenuItem

log = logging.getLogger(__name__)

#: ``caps`` an agent diff adds: comments on any line of the document, across hunks, resolve
CAPS = {"comment": True, "commentOutsideHunks": True, "rangeAcrossHunks": True, "resolve": True}
NO_TERMINAL = "Commenting needs a Claude Code terminal in this window (Claude: start one)"
AUTHORS = {"user": "You", "agent": "Claude"}


class ThreadsHost(Protocol):
    """What the thread UI needs from the window (``ui/diffview/tab.py``)."""

    @property
    def store(self) -> ThreadStore: ...

    @property
    def root(self) -> Path | None: ...

    def unavailable(self) -> str:
        """Why a comment cannot be sent now ("" when it can)."""
        ...

    def ask(
        self,
        path: Path,
        draft: T.ThreadPrompt,
        body: str,
        delivered: Callable[[str, str, str], None],
    ) -> None:
        """Open the prompt box with ``draft.text()`` + ``body``; when the prompt went out call
        ``delivered(typed text, terminal id, window scope)``."""
        ...


def rows_range(doc: DiffDocument, first: int, last: int) -> tuple[str, int, list[str]] | None:
    """``(side, first line, the lines' text)`` of document rows ``first``..``last``: the new
    side when any row has a new line (the removed rows between are left out), else the old
    side. None: a gap or nothing to comment on."""
    lo, hi = sorted((first, last))
    rows = doc.rows[lo : hi + 1]
    if not rows or any(r.kind == "gap" for r in rows):
        return None
    side = "new" if any(r.new is not None for r in rows) else "old"
    pairs = [(r.new if side == "new" else r.old, r.text) for r in rows]
    picked = [(n, t) for n, t in pairs if n is not None]
    if not picked:
        return None
    nums = [n for n, _ in picked]
    if nums != list(range(nums[0], nums[0] + len(nums))):
        return None
    return side, nums[0], [t for _, t in picked]


def side_lines(text: str | None) -> list[str] | None:
    return [x.removesuffix("\r") for x in text.split("\n")] if text is not None else None


def _iso(t: int) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


class AgentThreads:
    """The thread side of one agent diff tab."""

    def __init__(self, ctl: DiffController, source: AgentDiff, host: ThreadsHost) -> None:
        self.ctl = ctl
        self.source = source
        self.host = host
        self.loaded_for: str | None = None
        ctl.ops.update(
            {"comment": self._on_comment, "reply": self._on_reply, "resolve": self._on_resolve}
        )
        ctl.init_extras.append(self.init_fields)
        ctl.menu_extras.append(self.menu_items)

    # -- identity ------------------------------------------------------------------------------
    @property
    def rel(self) -> str | None:
        root = self.host.root
        if root is None:
            return None
        try:
            return self.source.file.resolve().relative_to(root.resolve()).as_posix()
        except ValueError, OSError:
            return None

    def scope(self) -> T.Scope:
        src = self.source
        return T.Scope("agent", src.checkpoint.id, src.until.id if src.until else None)

    def where(self) -> str:
        return "checkpoint at " + history_ui.short_time(self.source.checkpoint.time_ms)

    def _own(self, th: T.Thread) -> bool:
        s, mine = th.scope, self.scope()
        return s.kind == "agent" and (s.checkpoint, s.until) == (mine.checkpoint, mine.until)

    # -- what the page shows -------------------------------------------------------------------
    def load(self) -> None:
        """Read the project's thread files (once, off the GUI thread), then show them."""
        root = self.host.root
        if root is None:
            return
        store = self.host.store

        async def read() -> None:
            await asyncio.to_thread(store.ensure_loaded, root)

        def done(_: object) -> None:
            self.send_threads()

        def failed(exc: BaseException) -> None:
            log.warning("review threads: loading failed: %s", exc)

        self.ctl.host.run(read(), done, failed)

    def wire_threads(self) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        doc, loaded, rel = self.ctl.doc, self.ctl.loaded, self.rel
        if doc is None or loaded is None or rel is None or self.host.root is None:
            return [], []
        old, new = side_lines(loaded.old_text), side_lines(loaded.new_text)
        threads: list[dict[str, Any]] = []
        orphans: list[dict[str, Any]] = []
        for th in self.host.store.threads(self.host.root, rel):
            lines = new if th.side == "new" else old
            p = T.place(th, lines)
            own = self._own(th)
            placed = p.kind in ("placed", "moved")
            if not placed and not (own and p.kind == "outdated"):
                if own or th.scope.kind == "file":
                    item = self._wire(th, None, None, None, th.start, th.end)
                    item["excerpt"] = "\n".join(
                        ("+" if th.side == "new" else "-") + ln for ln in th.lines
                    )
                    orphans.append(item)
                continue
            if not placed and not own:
                continue
            row = doc.row_of(th.side, p.start)  # type: ignore[arg-type]
            end_row = doc.row_of(th.side, p.end)  # type: ignore[arg-type]
            if row is None or end_row is None:
                item = self._wire(th, None, None, None, th.start, th.end)
                item["excerpt"] = "\n".join(
                    ("+" if th.side == "new" else "-") + ln for ln in th.lines
                )
                orphans.append(item)
                continue
            current = p.current if p.kind == "outdated" else None
            threads.append(
                self._wire(th, end_row, row if row != end_row else None, current, p.start, p.end)
            )
        return threads, orphans

    def _wire(
        self,
        th: T.Thread,
        row: int | None,
        start_row: int | None,
        current: Sequence[str] | None,
        start: int,
        end: int,
    ) -> dict[str, Any]:
        from untitled3000.ui.diffview.review import comment_html

        comments: list[dict[str, Any]] = []
        for m in th.messages:
            body = m.text
            if m.about is not None:
                where = f"{m.about[0]}:{m.about[1]}" + (
                    f"-{m.about[2]}" if m.about[2] != m.about[1] else ""
                )
                body = f"*(about {where})*\n\n{body}"
            comments.append(
                {
                    "id": m.id,
                    "author": AUTHORS.get(m.author, m.author),
                    "time": _iso(m.t),
                    "edited": False,
                    "html": comment_html(body),
                    "body": m.text,
                    "pending": False,
                    "canEdit": False,
                    "canDelete": False,
                    "suggestions": [],
                }
            )
        if current is not None:
            code = "```\n" + "\n".join(current) + "\n```"
            comments.append(
                {
                    "id": "now",
                    "author": "The code changed",
                    "time": None,
                    "edited": False,
                    "html": comment_html("Now:\n\n" + code),
                    "pending": False,
                    "canEdit": False,
                    "canDelete": False,
                    "suggestions": [],
                }
            )
        return {
            "id": th.id,
            "row": row,
            "startRow": start_row,
            "side": th.side,
            "line": end,
            "startLine": start if start != end else None,
            "outdated": current is not None,
            "resolved": th.resolved,
            "collapsed": th.resolved,
            "canReply": True,
            "canResolve": True,
            "comments": comments,
        }

    def init_fields(self) -> dict[str, Any]:
        threads, orphans = self.wire_threads()
        return {"threads": threads, "orphans": orphans, "caps": dict(CAPS)}

    def send_threads(self) -> None:
        """The store changed (a message was sent, the agent replied, resolve): the page
        shows the threads again."""
        if self.ctl.closed:
            return
        threads, orphans = self.wire_threads()
        self.ctl.send({"op": "threads", "threads": threads, "orphans": orphans})

    # -- ops -----------------------------------------------------------------------------------
    def _fail(self, req: Any, text: str) -> None:
        if isinstance(req, int) and not isinstance(req, bool):
            self.ctl._result(req, False, text)  # pyright: ignore[reportPrivateUsage]
        else:
            self.ctl.host.status(text)

    def _ok(self, req: Any) -> None:
        self.ctl._result(req, True)  # pyright: ignore[reportPrivateUsage]

    def _on_comment(self, msg: dict[str, Any]) -> None:
        req = msg.get("req")
        doc, rel, root = self.ctl.doc, self.rel, self.host.root
        body = msg.get("body")
        first, last = msg.get("startRow"), msg.get("endRow")
        if doc is None or rel is None or root is None:
            self._fail(req, "The diff is not loaded yet")
            return
        if not isinstance(body, str) or not body.strip():
            self._fail(req, "The comment is empty")
            return
        if not isinstance(first, int) or not isinstance(last, int):
            self._fail(req, "No lines to comment on")
            return
        why = self.host.unavailable()
        if why:
            self._fail(req, why)
            return
        got = rows_range(doc, first, last)
        if got is None:
            self._fail(req, "Cannot comment here: pick lines of the diff, not a gap")
            return
        side, start, lines = got
        if len(lines) > T.MAX_ANCHOR_LINES:
            self._fail(req, f"At most {T.MAX_ANCHOR_LINES} lines can be commented on")
            return
        tid = self.host.store.new_id()
        draft = T.ThreadPrompt(
            tid, rel, side, start, start + len(lines) - 1, (), self.where(), new=True
        )
        scope = self.scope()

        def delivered(typed: str, terminal: str, window: str) -> None:
            store = self.host.store
            th = T.make_thread(
                tid,
                "comment",
                rel,
                scope,
                side,
                start,
                lines,
                T.Message("m" + tid[1:6], "user", int(time.time()), typed),
            )
            try:
                store.create(root, th)
            except Exception as e:
                self.ctl.host.status(str(e))
                return
            store.arm(tid, terminal, window)
            self.send_threads()
            self._changed()

        self.host.ask(self.source.file, draft, body.strip(), delivered)
        self._ok(req)

    def _on_reply(self, msg: dict[str, Any]) -> None:
        req = msg.get("req")
        body = msg.get("body")
        tid = msg.get("thread")
        th = self.host.store.get(tid) if isinstance(tid, str) else None
        if th is None:
            self._fail(req, "The thread is gone (reloaded)")
            return
        if not isinstance(body, str) or not body.strip():
            self._fail(req, "The reply is empty")
            return
        why = self.host.unavailable()
        if why:
            self._fail(req, why)
            return
        draft = T.ThreadPrompt(
            th.id, th.path, th.side, th.start, th.end, tuple(th.messages), self.where(), new=False
        )

        def delivered(typed: str, terminal: str, window: str) -> None:
            store = self.host.store
            try:
                store.add_message(th.id, "user", typed)
            except Exception as e:
                self.ctl.host.status(str(e))
                return
            store.arm(th.id, terminal, window)
            self.send_threads()
            self._changed()

        self.host.ask(self.source.file, draft, body.strip(), delivered)
        self._ok(req)

    def _on_resolve(self, msg: dict[str, Any]) -> None:
        req = msg.get("req")
        tid = msg.get("thread")
        if not isinstance(tid, str) or self.host.store.get(tid) is None:
            self._fail(req, "The thread is gone (reloaded)")
            return
        self.host.store.set_resolved(tid, bool(msg.get("value")))
        self._ok(req)
        self.send_threads()
        self._changed()

    def _changed(self) -> None:
        """Tell the other tabs and the Agent changes list (counts)."""
        notify = getattr(self.host, "changed", None)
        if callable(notify):
            notify()

    # -- menu / commands -----------------------------------------------------------------------
    def menu_items(self, rows: list[int] | None) -> list[MenuItem]:
        return [("Comment…", self.comment_selection)]

    def comment_selection(self) -> None:
        """``diff.comment_selection``: the page opens its composer on the selection."""
        why = self.host.unavailable()
        if why:
            self.ctl.host.status(why)
            return
        self.ctl.send({"op": "compose"})

    def markdown_of(self, thread_id: str) -> str | None:
        th = self.host.store.get(thread_id)
        if th is None:
            return None
        loaded = self.ctl.loaded
        lines = (
            side_lines(loaded.new_text if th.side == "new" else loaded.old_text) if loaded else None
        )
        p = T.place(th, lines)
        cur = list(p.current) if p.kind == "outdated" else None
        return T.to_markdown(th, where=self.where(), outdated=cur)


def attach(ctl: DiffController, host: ThreadsHost) -> AgentThreads | None:
    """The thread side for ``ctl`` when its source is an agent diff."""
    from untitled3000.ui.diffview.agent import AgentDiff

    src = ctl.source
    if not isinstance(src, AgentDiff):
        return None
    threads = AgentThreads(ctl, src, host)
    threads.load()
    return threads
