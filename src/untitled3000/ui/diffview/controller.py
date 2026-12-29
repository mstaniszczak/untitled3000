"""The diff tab's logic: the page protocol, loading, staging, refresh (no wx).

:class:`DiffController` owns one :class:`~.sources.DiffSource`, the loaded texts, the
current :class:`~untitled3000.core.diffdoc.DiffDocument` and what the page reported
(cursor, selection, layout). It talks to the page through ``send(msg)`` and to the window
through a :class:`DiffHost` (the tab implements it with the frame, tests with a fake), so
the protocol runs without a window — ``tests/ui/diffview/test_controller.py`` feeds it the
page's JSON messages against real temporary repositories.

Flow: :meth:`DiffController.refresh` loads the source and builds the document + its wire
form off the GUI thread; then the syntax runs are computed (:meth:`DiffHost.style`, on
the GUI thread in slices). When they are ready within :data:`STYLE_WAIT` the ``init``
carries them, otherwise ``init`` goes without runs and a ``styles`` message follows.

The shown state is one unit: the document, the :class:`~.sources.Loaded` it was built
from (``loaded.fd`` for staging, the texts, a change request's review data) and ``caps``
switch together when ``init`` is sent; a newer load waits in :class:`Built` until then.
Every ``init`` carries a ``version``; the page echoes it in the messages that name rows
(:data:`VERSIONED_OPS`) and the host refuses one for a document it no longer shows
("The diff changed — try again") instead of applying old rows to a new document.

Every request of the page (a message with ``req``) gets exactly one ``result``. Extra ops
go to :attr:`DiffController.ops` (the review ops of ``review.py``; an extra op replaces a
built-in one of the same name, e.g. ``link``); unknown ones are ignored (logged once; a
request among them is answered with an error).
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable, Coroutine, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from untitled3000.core import diffview as rules
from untitled3000.core.async_bridge import Cancellable
from untitled3000.core.diffdoc import DiffDocument, from_hunks, from_texts
from untitled3000.core.hunk_restore import change_rows_in, hunk_rows

if TYPE_CHECKING:
    from untitled3000.ui.diffview.annotations import AnnotationChannel, Run
    from untitled3000.ui.diffview.sources import BufferEdit, DiffSource, Loaded

log = logging.getLogger(__name__)

STYLE_WAIT = 0.15  # s: send init without syntax runs when styling takes longer
REFRESH_DELAY = 0.3  # s: debounce of repository / save notifications
LAYOUTS = ("unified", "split")
NAV_WHAT = ("change", "comment", "hunk")
FIND_ACTIONS = ("show", "next", "prev", "close")
#: page messages that name rows / lines of the shown document: they carry the ``version``
#: of the ``init`` they refer to and are refused for another one
VERSIONED_OPS = frozenset(
    {
        "stage",
        "unstage",
        "discard",
        "comment",
        "cursor",
        "selection",
        "menu",
        "open",
        "expandGap",
        "hunkAction",
        *rules.ROW_OPS,
    }
)
STALE = "The diff changed — try again"

type MenuItem = tuple[str, Callable[[], None] | None]  # label (None callback: disabled)


@dataclass(slots=True)
class StyleResult:
    """Syntax runs of both texts: ``styles`` (the page's style table), each side's runs per
    line (None: that side was not styled)."""

    styles: list[dict[str, Any]]
    old: Sequence[list[tuple[int, int, int]] | None] | None
    new: Sequence[list[tuple[int, int, int]] | None] | None


class DiffHost(Protocol):
    """What the controller needs from the window (``ui/diffview/tab.py``)."""

    def run(
        self,
        coro: Coroutine[Any, Any, Any],
        on_done: Callable[[Any], None],
        on_error: Callable[[BaseException], None],
        *,
        write: bool = False,
    ) -> None:
        """Run ``coro`` on the async loop; callbacks on the GUI thread. ``write``: it
        changes the repository (its status is refreshed afterwards)."""
        ...

    def later(self, delay: float, fn: Callable[[], None]) -> Cancellable: ...

    def setting(self, key: str, default: Any = None, *, syntax: str | None = None) -> Any: ...

    def syntax_of(self, path: str) -> str: ...

    def encoding_of(self, path: Path | None) -> str | None:
        """The encoding of ``path``'s open tab (None: not open)."""
        ...

    def confirm(self, message: str, action: str) -> bool: ...

    def status(self, text: str) -> None: ...

    def copy(self, text: str) -> None: ...

    def open_file(self, path: Path, line: int, column: int) -> None:
        """``path`` in the editor at 1-based ``line``, UTF-8 byte ``column``."""
        ...

    def open_text(self, title: str, text: str, syntax: str, line: int) -> None:
        """A read-only text tab (the old version of a deleted file, *Diff as Text*)."""
        ...

    def popup_menu(self, items: list[MenuItem], x: int, y: int) -> None: ...

    def apply_buffer(
        self,
        edit: BufferEdit,
        on_done: Callable[[], None],
        on_error: Callable[[BaseException], None],
    ) -> None:
        """Make the file's editor buffer the text of ``edit`` — **on the GUI thread**, one
        undo step, nothing written to disk; a file that is not open is opened first. Refused
        (``on_error`` with a readable message) when the buffer is not the text the edit was
        computed from or is a preview. Exactly one of the callbacks runs, on the GUI thread."""
        ...

    def style(
        self,
        syntax: str,
        old: str | None,
        new: str | None,
        done: Callable[[StyleResult | None], None],
    ) -> Cancellable | None:
        """Syntax runs of both texts (None: none — no lexer, too big, failed)."""
        ...

    def title_changed(self) -> None: ...


@dataclass(slots=True)
class Built:
    """A document, its wire form and caps — and the load they were built from (shown
    together: staging uses ``loaded.fd`` with ``doc``'s hunk / line indexes)."""

    doc: DiffDocument
    wire: dict[str, Any]
    caps: dict[str, bool]
    loaded: Loaded


def build(
    loaded: Loaded,
    *,
    ignore_whitespace: bool,
    max_lines: int,
    word_diff: bool,
) -> Built:
    """The document of ``loaded`` and its wire form (pure; runs off the GUI thread)."""
    caps = dict(loaded.caps)
    fd = loaded.fd
    if (
        loaded.file.get("binary")
        or loaded.file.get("unavailable")
        or (fd is not None and fd.binary)
    ):
        # binary, or one side cannot be read (the page says why: ``file.unavailable``)
        doc = DiffDocument((), (), (), True)
    elif ignore_whitespace and not loaded.patch_only and (fd is not None or loaded.computed):
        doc = rules.without_staging(
            from_texts(loaded.old_text, loaded.new_text, ignore_whitespace=True)
        )
        caps["lines"] = False
    elif loaded.computed:
        doc = from_texts(loaded.old_text, loaded.new_text)
    elif fd is None:
        doc = DiffDocument((), (), (), True)
    else:
        doc = from_hunks(
            loaded.old_text,
            loaded.new_text,
            fd,
            max_lines=max_lines,
            encoding=loaded.encoding,
            expand=loaded.expand if loaded.patch_only else None,
            open_end=loaded.patch_only,
        )
        if not caps.get("lines"):
            doc = rules.without_staging(doc)
    return Built(doc, doc.to_wire(word_diff=word_diff, expandable=loaded.patch_only), caps, loaded)


async def _build_async(loaded: Loaded, **kw: Any) -> Built:
    return await asyncio.to_thread(lambda: build(loaded, **kw))


@dataclass(slots=True)
class _Pending:
    """An init waiting for its syntax runs and the review annotations (at most
    :data:`STYLE_WAIT`; what comes later follows in ``styles`` / ``annotations``)."""

    built: Built
    keep: bool
    gen: int
    sent: bool = False
    timer: Cancellable | None = None
    job: Cancellable | None = None
    extra: dict[str, Any] = field(default_factory=dict)
    styled: bool = False  # the syntax runs are there (``style``; None: no runs)
    style: StyleResult | None = None
    styles_sent: bool = False  # the runs went out (in the init or a ``styles`` message)
    run: Run | None = None  # the review annotations of this document (None: none)


class DiffController:
    def __init__(
        self,
        source: DiffSource,
        send: Callable[[dict[str, Any]], bool],
        host: DiffHost,
        *,
        layout: str | None = None,
        ignore_whitespace: bool | None = None,
    ) -> None:
        self.source = source
        self._send_fn = send
        self.host = host
        lay = layout or str(host.setting("diff.layout", "unified"))
        self.layout = lay if lay in LAYOUTS else "unified"
        if ignore_whitespace is None:
            ignore_whitespace = bool(host.setting("diff.ignore_whitespace", False))
        self.ignore_whitespace = ignore_whitespace
        self.syntax = host.syntax_of(source.path)
        # the shown state (switched together in _send_init)
        self.loaded: Loaded | None = None  # what ``doc`` was built from
        self.doc: DiffDocument | None = None  # the document the page shows
        self.caps: dict[str, bool] = {}
        self.version = 0  # of the shown document: the page echoes it (VERSIONED_OPS)
        self.latest: Loaded | None = None  # the newest load (shown or not yet)
        self.cursor: int | None = None  # the page's cursor row
        self.selection: list[int] | None = None  # the page's selected rows
        self.ready = False  # the page can take messages
        self.closed = False
        self.busy = False
        self.loads = 0  # documents built (tests)
        self.inits = 0  # init messages sent (tests)
        self.last_init: dict[str, Any] | None = None
        #: extra page ops (W4: comment, reply, resolve …) → handler(msg)
        self.ops: dict[str, Callable[[dict[str, Any]], None]] = {}
        #: extra fields of every init (W4: threads, orphans, review, viewed, caps)
        self.init_extras: list[Callable[[], dict[str, Any]]] = []
        #: extra entries of the context menu (W4: Comment…), given the rows it acts on
        self.menu_extras: list[Callable[[list[int] | None], list[MenuItem]]] = []
        #: *Diff as Text* of the source (W4: the change request's text tab with comments)
        self.text_view: Callable[[], None] | None = None
        #: the review assist's per-hunk annotations (``annotations.py``; None: none)
        self.annotations: AnnotationChannel | None = None
        self._gen = 0
        self._loading = False
        self._again: bool | None = None  # a refresh asked for while loading (keep?)
        self._pending: _Pending | None = None
        self._init_msg: dict[str, Any] | None = None  # the last init (re-sent on a reload)
        self._refresh_timer: Cancellable | None = None
        self._reveal: tuple[str, int] | None = None
        self._unknown: set[str] = set()
        self._handlers: dict[str, Callable[[dict[str, Any]], None]] = {
            "open": self._on_open,
            "stage": self._on_stage,
            "unstage": self._on_stage,
            "discard": self._on_stage,
            "layout": self._on_layout,
            "ignoreWhitespace": self._on_ignore_whitespace,
            "cursor": self._on_cursor,
            "selection": self._on_selection,
            "menu": self._on_menu,
            "copy": self._on_copy,
            "status": self._on_status,
            "link": lambda _m: None,  # WebPage's navigation rules handle links
            **dict.fromkeys(rules.ROW_OPS, self._on_row_op),
        }

    # -- titles ------------------------------------------------------------------------------
    def title(self) -> str:
        return rules.tab_title(self.source.path, self.source.suffix())

    def tooltip(self) -> str:
        label = self.source.label()
        return f"{label}\n{self.source.path}" if label else self.source.path

    # -- page --------------------------------------------------------------------------------
    def send(self, msg: dict[str, Any]) -> bool:
        if self.closed:
            return False
        return self._send_fn(msg)

    def page_ready(self) -> None:
        """The page (re)loaded: it gets the current document again."""
        self.ready = True
        if self._init_msg is not None:
            msg = dict(self._init_msg, keepPosition=False)
            if self.annotations is not None and "annotations" in msg:
                # what the providers said since the init was made: an ``annotations`` message
                # that went out before the page was ready is dropped there (no init yet)
                msg["annotations"] = self._init_msg["annotations"] = self.annotations.resend()
            self.send(msg)
            self._send_reveal()

    def close(self) -> None:
        self.closed = True
        for c in (self._refresh_timer,):
            if c is not None:
                c.cancel()
        p = self._pending
        if p is not None:
            self._cancel_pending(p)
        self._pending = None
        if self.annotations is not None:
            self.annotations.close()

    def on_message(self, msg: Any) -> None:
        """A ``u3k.post`` from the page."""
        if self.closed or not isinstance(msg, dict):
            return
        op = msg.get("op")
        if not isinstance(op, str):
            return
        handler = self.ops.get(op) or self._handlers.get(op)  # extra ops win (W4: link)
        if handler is not None and op in VERSIONED_OPS and not self._is_shown(msg):
            log.debug("diff view: %s for version %r, showing %d", op, msg["version"], self.version)
            if op not in ("cursor", "selection"):  # those come again for the new version
                self._fail(msg.get("req"), STALE)
            return
        if handler is None:
            if op not in self._unknown:
                self._unknown.add(op)
                log.info("diff view: unknown op %r from the page", op)
            if "req" in msg:
                self._result(msg.get("req"), False, f"{op} is not supported here")
            return
        handler(msg)

    def _is_shown(self, msg: dict[str, Any]) -> bool:
        """``msg`` refers to the shown document (no ``version``: taken as the shown one)."""
        v = msg.get("version")
        return v is None or (isinstance(v, int) and not isinstance(v, bool) and v == self.version)

    def _result(
        self, req: Any, ok: bool, error: str | None = None, *, cancelled: bool = False
    ) -> None:
        if isinstance(req, bool) or not isinstance(req, int):
            return
        out: dict[str, Any] = {"op": "result", "req": req, "ok": ok}
        if error:
            out["error"] = error
        if cancelled:
            out["cancelled"] = True
        self.send(out)

    # -- loading -----------------------------------------------------------------------------
    def schedule_refresh(self, delay: float = REFRESH_DELAY) -> None:
        """Refresh after ``delay`` (debounced: repository changes, saves)."""
        if self.closed:
            return
        if self._refresh_timer is not None:
            self._refresh_timer.cancel()

        def fire() -> None:
            self._refresh_timer = None
            self.refresh(keep=True)

        self._refresh_timer = self.host.later(delay, fire)

    def refresh(self, *, keep: bool = True, reload: bool = True) -> None:
        """Load the source again (``reload``) or only rebuild the document (ignore
        whitespace), then send ``init`` (``keep``: the page keeps its position)."""
        if self.closed:
            return
        if self._loading:
            self._again = bool(self._again) or keep
            return
        self._loading = True
        self._gen += 1
        gen = self._gen
        opts = {
            "ignore_whitespace": self.ignore_whitespace,
            "max_lines": self.max_lines(),
            "word_diff": bool(self.host.setting("diff.word_diff", True)),
        }

        base = self.latest

        async def work() -> Built:
            loaded = base
            if reload or loaded is None:
                fallback = str(self.host.setting("files.fallback_encoding", "system") or "system")
                path = self.source.worktree_path()
                loaded = await self.source.load(
                    encoding=self.host.encoding_of(path), fallback=fallback
                )
            return await _build_async(loaded, **opts)

        def done(built: Built) -> None:
            self._loading = False
            if self.closed or gen != self._gen:
                return
            self.latest = built.loaded  # shown with its document in _send_init
            self.loads += 1
            self.host.title_changed()
            if self._again is not None:  # asked again while loading: the newer state wins
                again, self._again = self._again, None
                self.refresh(keep=again or keep)
                return
            self._start_init(built, keep, gen)

        def failed(exc: BaseException) -> None:
            self._loading = False
            if self.closed:
                return
            log.warning("diff view: loading %s failed: %s", self.source.path, exc)
            self.host.status(f"Diff of {rules.base_name(self.source.path)}: {_short(exc)}")
            if self._again is not None:
                again, self._again = self._again, None
                self.refresh(keep=again)

        self.host.run(work(), done, failed)

    def max_lines(self) -> int:
        v = self.host.setting("diff.max_lines", 50_000)
        return v if isinstance(v, int) and not isinstance(v, bool) and v > 0 else 50_000

    def _cancel_pending(self, p: _Pending) -> None:
        for c in (p.timer, p.job):
            if c is not None:
                c.cancel()
        p.timer = p.job = None
        if not p.sent and self.annotations is not None:
            self.annotations.drop(p.run)

    def _start_init(self, built: Built, keep: bool, gen: int) -> None:
        old = self._pending
        if old is not None:
            self._cancel_pending(old)
        p = _Pending(built, keep, gen)
        self._pending = p
        if self.annotations is not None:
            p.run = self.annotations.start(built, lambda: self._part_ready(p))
        loaded = built.loaded
        if (
            not built.doc.rows
            or max(_lines(loaded.old_text), _lines(loaded.new_text)) > self.max_lines()
        ):
            p.styled = True  # no syntax runs for this one
        if p.styled and self._annotated(p):
            self._finish_init(p)
            return
        started = time.monotonic()

        def styled(res: StyleResult | None) -> None:
            if p is not self._pending or self.closed:
                return
            p.job = None
            p.styled, p.style = True, res
            log.debug("diff view: styled in %.0f ms", (time.monotonic() - started) * 1000)
            self._part_ready(p)

        def timeout() -> None:
            p.timer = None
            if p is self._pending and not p.sent:
                self._finish_init(p)  # with what is there; the rest follows

        p.timer = self.host.later(STYLE_WAIT, timeout)
        if not p.styled:
            p.job = self.host.style(self.syntax, loaded.old_text, loaded.new_text, styled)

    def _annotated(self, p: _Pending) -> bool:
        return p.run is None or p.run.complete

    def _part_ready(self, p: _Pending) -> None:
        """The syntax runs or the annotations of ``p`` arrived."""
        if p is not self._pending or self.closed:
            return
        if not p.sent:
            if p.styled and self._annotated(p):
                self._finish_init(p)
            return
        # the init went without them: the runs follow (the annotation channel sends its own)
        if p.styled and not p.styles_sent:
            p.styles_sent = True
            runs = self._runs(p)
            if runs:
                styles = p.style.styles if p.style is not None else []
                self.send({"op": "styles", "styles": styles, "runs": rules.runs_message(runs)})
        if p.styled:
            self._pending = None

    def _runs(self, p: _Pending) -> dict[int, list[tuple[int, int, int]]]:
        res = p.style
        if res is None:
            return {}
        return rules.runs_for_rows(p.built.doc, res.old, res.new)

    def _finish_init(self, p: _Pending) -> None:
        """Send ``p``'s init with what is there (runs, annotations)."""
        if p.timer is not None:
            p.timer.cancel()
            p.timer = None
        styles: list[dict[str, Any]] = []
        if p.styled:
            p.styles_sent = True
            runs = self._runs(p)
            if p.style is not None:
                styles = p.style.styles
            rules.apply_runs(p.built.wire, runs)
        self._send_init(p, styles)
        if self._pending is p and p.styled:
            self._pending = None

    def _send_init(self, p: _Pending, styles: list[dict[str, Any]]) -> None:
        p.sent = True
        loaded = p.built.loaded
        # the shown state switches as one: rows / hunks of the page's messages from now on
        # index this document and its load
        self.doc, self.loaded, self.caps = p.built.doc, loaded, dict(p.built.caps)
        self.version += 1
        self.cursor = None  # the page reports both again for this version
        self.selection = None
        file = dict(loaded.file)
        file["tabSize"] = _int(self.host.setting("editor.tab_size", 4, syntax=self.syntax), 4)
        file["language"] = self.syntax
        msg: dict[str, Any] = {
            "op": "init",
            "title": self.title(),
            "source": {
                "kind": self.source.kind,
                "label": self.source.label(),
                "detail": loaded.detail or self.source.path,
            },
            "file": file,
            "layout": self.layout,
            "ignoreWhitespace": self.ignore_whitespace,
            "wordDiff": bool(self.host.setting("diff.word_diff", True)),
            "minimap": bool(self.host.setting("diff.minimap", True)),
            "caps": self.caps,
            "doc": p.built.wire,
            "styles": styles,
            "threads": [],
            "orphans": [],
            "review": None,
            "viewed": None,
            "keepPosition": p.keep and self.inits > 0,
            "version": self.version,
        }
        if self.annotations is not None:  # the review assist (``docs/dev/review-assist.md``)
            msg["annotations"] = self.annotations.shown(p.run, self.version)
        for extra in self.init_extras:
            fields = extra()
            caps = fields.pop("caps", None)
            msg.update(fields)
            if isinstance(caps, dict):
                self.caps.update(caps)
        msg["caps"] = self.caps
        self._init_msg = msg
        self.inits += 1
        self.last_init = msg
        if self.ready:
            self.send(msg)
            self._send_reveal()

    # -- host → page -------------------------------------------------------------------------
    def reveal(self, side: str, line: int) -> None:
        """Move the page's cursor to ``line`` of ``side`` (after the next init when the
        document is not there yet). Lines not in the document are skipped quietly."""
        self._reveal = (side, line)
        if self.doc is not None and self.ready and self._init_msg is not None:
            self._send_reveal()

    def _send_reveal(self) -> None:
        if self._reveal is None or self.doc is None:
            return
        side, line = self._reveal
        self._reveal = None
        if self.doc.row_of("old" if side == "old" else "new", line) is not None:
            self.send({"op": "reveal", "side": side, "line": line})

    def nav(self, what: str, direction: int) -> None:
        if what in NAV_WHAT:
            self.send({"op": "nav", "what": what, "dir": 1 if direction >= 0 else -1})

    def find(self, action: str) -> None:
        """``find.show`` / ``find.next`` / ``find.prev`` on a diff tab: the page's find bar
        (the page searches its own model: it is virtualised)."""
        if action in FIND_ACTIONS:
            self.send({"op": "find", "action": action})

    def set_layout(self, layout: str | None = None) -> None:
        """``diff.toggle_layout`` (None: the other one)."""
        if layout is None:
            layout = "split" if self.layout == "unified" else "unified"
        if layout not in LAYOUTS:
            return
        self.layout = layout
        if self._init_msg is not None:
            self._init_msg["layout"] = layout
        self.send({"op": "layout", "layout": layout})

    def set_minimap(self, value: bool) -> None:
        """``diff.minimap`` changed: the page shows / hides its strip, and a page that loads
        again (``page_ready``) gets the new value with the cached ``init``."""
        value = bool(value)
        if self._init_msg is not None:
            self._init_msg["minimap"] = value
        self.send({"op": "minimap", "value": value})

    def set_ignore_whitespace(self, value: bool | None = None) -> None:
        """``diff.toggle_ignore_whitespace`` / the page's checkbox: rebuild the document."""
        value = not self.ignore_whitespace if value is None else bool(value)
        if value == self.ignore_whitespace:
            return
        self.ignore_whitespace = value
        self.refresh(keep=True, reload=False)

    # -- page → host -------------------------------------------------------------------------
    def _on_layout(self, msg: dict[str, Any]) -> None:
        lay = msg.get("layout")
        if lay in LAYOUTS:
            self.layout = lay
            if self._init_msg is not None:
                self._init_msg["layout"] = lay

    def _on_ignore_whitespace(self, msg: dict[str, Any]) -> None:
        self.set_ignore_whitespace(bool(msg.get("value")))

    def _on_cursor(self, msg: dict[str, Any]) -> None:
        r = msg.get("row")
        n = len(self.doc.rows) if self.doc is not None else 0
        self.cursor = r if isinstance(r, int) and not isinstance(r, bool) and 0 <= r < n else None

    def _on_selection(self, msg: dict[str, Any]) -> None:
        n = len(self.doc.rows) if self.doc is not None else 0
        self.selection = rules.range_rows(msg.get("rows"), n)

    def _on_status(self, msg: dict[str, Any]) -> None:
        text = msg.get("text")
        if isinstance(text, str):
            self.host.status(text[:200])

    def _on_copy(self, msg: dict[str, Any]) -> None:
        text = msg.get("text")
        if isinstance(text, str) and text:
            self.host.copy(text)

    def _on_open(self, msg: dict[str, Any]) -> None:
        side = msg.get("side")
        line = msg.get("line")
        col = msg.get("column", 0)
        if side not in ("old", "new") or isinstance(line, bool) or not isinstance(line, int):
            return
        self.open_in_editor(side, line, col if isinstance(col, int) and col > 0 else 0)

    def open_in_editor(
        self, side: str | None = None, line: int | None = None, column: int = 0
    ) -> None:
        """Double-click / Enter / F12: the file in the editor at the line (an old-side line
        maps to the nearest new line); the old version of a deleted file in a text tab."""
        doc, loaded = self.doc, self.loaded
        if doc is None or loaded is None:
            return
        if side is None or line is None:  # the command: the cursor row
            r = self.cursor if self.cursor is not None else (self.selection or [None])[0]
            row = doc.rows[r] if r is not None and 0 <= r < len(doc.rows) else None
            if row is None or row.kind == "gap":
                row = next((x for x in doc.rows if x.kind != "gap"), None)
            if row is None:
                self.host.status("Nothing to open")
                return
            if row.kind == "-" or row.new is None:
                side, line = "old", row.old or 1
            else:
                side, line = "new", row.new
        path = self.source.worktree_path()
        name = rules.base_name(self.source.path)
        if loaded.new_text is None or not self.caps.get("openInEditor") or path is None:
            text = loaded.old_text if side == "old" or loaded.new_text is None else loaded.new_text
            if text is None:
                self.host.status(f"{name} has no text to open")
                return
            which = "old" if text is loaded.old_text else "new"
            self.host.open_text(f"{name} ({which})", text, self.syntax, line)
            return
        target = rules.open_line(doc, side, line) if side == "old" else line
        if target is None:
            target = 1
        col = 0
        if side == "new" and column:
            r = doc.row_of("new", target)
            if r is not None:
                col = rules.utf16_to_utf8_column(doc.rows[r].text, column)
        self.host.open_file(path, max(1, target), col)

    # -- staging -----------------------------------------------------------------------------
    def _on_stage(self, msg: dict[str, Any]) -> None:
        op = msg["op"]
        req = msg.get("req")
        n = len(self.doc.rows) if self.doc is not None else 0
        if msg.get("file") is True:
            self.stage(op, whole=True, req=req)
        elif "rows" in msg:
            rows = rules.rows_of(msg.get("rows"), n)
            if rows is None:
                self._fail(req, "No stageable lines selected")
                return
            self.stage(op, rows=rows, req=req)
        else:
            hunk = msg.get("hunk")
            if isinstance(hunk, bool) or not isinstance(hunk, int):
                self._fail(req, "No hunk to " + op)
                return
            self.stage(op, hunk=hunk, req=req)

    def _fail(self, req: Any, text: str) -> None:
        if isinstance(req, int) and not isinstance(req, bool):
            self._result(req, False, text)
        else:
            self.host.status(text)

    def stage_selection(self, op: str) -> None:
        """``diff.stage_selection`` & co.: the selected rows, else the hunk at the cursor."""
        doc = self.doc
        if doc is None:
            return
        if self.selection:
            self.stage(op, rows=self.selection)
            return
        h = rules.hunk_at_row(doc, self.cursor) if self.cursor is not None else None
        if h is None:
            self.host.status("No hunk at the cursor")
            return
        self.stage(op, hunk=h)

    def stage(
        self,
        op: str,
        *,
        rows: list[int] | None = None,
        hunk: int | None = None,
        whole: bool = False,
        req: Any = None,
    ) -> None:
        """Stage / unstage / discard (``op``) rows, a hunk or the whole file."""
        doc, loaded = self.doc, self.loaded
        if op not in rules.STAGE_OPS:
            self._fail(req, f"Unknown operation {op}")
            return
        if doc is None or loaded is None:
            self._fail(req, "The diff is not loaded yet")
            return
        if not self.caps.get(op):
            self._fail(req, f"Cannot {op} here")
            return
        if self.busy:
            self._fail(req, "Still busy with the last operation")
            return
        selection: dict[int, Any] | None = None
        if not whole:
            if rows is not None:
                if not self.caps.get("lines"):
                    self._fail(req, "Lines cannot be staged one by one here")
                    return
                selection = rules.selection_for(doc, rows=rows)
                if selection is None:
                    self._fail(req, "No stageable lines selected")
                    return
            else:
                selection = rules.selection_for(doc, hunk=hunk)
                if selection is None:
                    self._fail(req, "No stageable hunk there")
                    return
        if op == "discard":
            question = rules.discard_question(
                self.source.path,
                whole=whole,
                untracked=loaded.file.get("status") == "?",
                lines=rows is not None,
            )
            if not self.host.confirm(question, "Delete" if "DELETE" in question else "Discard"):
                self._result(req, False, cancelled=True)
                return
        self.busy = True
        verb = {"stage": "Staging…", "unstage": "Unstaging…", "discard": "Discarding…"}[op]
        self.send({"op": "busy", "text": verb})

        def done(message: str) -> None:
            self.busy = False
            self.send({"op": "busy", "text": None})
            self._result(req, True)
            self.host.status(message)
            self.refresh(keep=True)

        def failed(exc: BaseException) -> None:
            self.busy = False
            self.send({"op": "busy", "text": None})
            text = _short(exc)
            self._result(req, False, text)
            if req is None:
                self.host.status(text)
            self.refresh(keep=True)

        self.host.run(self.source.apply(op, selection, loaded.fd), done, failed, write=True)

    # -- row operations (restore; later accept / revert) -------------------------------------
    def _on_row_op(self, msg: dict[str, Any]) -> None:
        op, req = msg["op"], msg.get("req")
        n = len(self.doc.rows) if self.doc is not None else 0
        if "rows" in msg:
            rows = rules.rows_of(msg.get("rows"), n)
            if rows is None:
                self._fail(req, "No lines selected")
                return
            self.apply_rows(op, rows=rows, req=req)
            return
        hunk = msg.get("hunk")
        if isinstance(hunk, bool) or not isinstance(hunk, int):
            self._fail(req, "No hunk to " + op)
            return
        self.apply_rows(op, hunk=hunk, req=req)

    def apply_selection(self, op: str) -> None:
        """The commands (``history.restore_hunk``): the selected rows, else the hunk at the
        cursor."""
        doc = self.doc
        if doc is None:
            self.host.status("The diff is not loaded yet")
        elif self.selection:
            self.apply_rows(op, rows=self.selection)
        elif self.cursor is not None and (h := rules.hunk_at_row(doc, self.cursor)) is not None:
            self.apply_rows(op, hunk=h)
        else:
            self.host.status("Click a line of the hunk (or select lines) first")

    def apply_rows(
        self,
        op: str,
        *,
        rows: list[int] | None = None,
        hunk: int | None = None,
        req: Any = None,
    ) -> None:
        """A row operation (``rules.ROW_OPS``) on ``rows`` or on a whole document hunk: the
        source turns the change rows into a :class:`~.sources.BufferEdit` (async, off the GUI
        thread), the host applies it to the buffer on the GUI thread, then the diff reloads
        (``sync_buffer`` first, so the source sees the new buffer text)."""
        doc, loaded = self.doc, self.loaded
        if op not in rules.ROW_OPS:
            self._fail(req, f"Unknown operation {op}")
            return
        if doc is None or loaded is None:
            self._fail(req, "The diff is not loaded yet")
            return
        plan = getattr(self.source, "apply_rows", None)
        if plan is None or not self.caps.get(op):
            self._fail(req, f"Cannot {op} here")
            return
        if self.busy:
            self._fail(req, "Still busy with the last operation")
            return
        if rows is None:
            rows = list(hunk_rows(doc, -1 if hunk is None else hunk))
        chosen = change_rows_in(doc, rows)
        if not chosen:
            self._fail(req, "No changed lines there")
            return
        _verb, busy, past = rules.ROW_OPS[op]
        self.busy = True
        self.send({"op": "busy", "text": busy})

        def end(error: str | None, message: str = "") -> None:
            self.busy = False
            self.send({"op": "busy", "text": None})
            self._result(req, error is None, error)
            if error is None:
                self.host.status(message or past)
            else:
                # the status bar / the page's toast are gone in a moment: keep it in the log
                log.info(
                    "diff tab %s: %s of %d rows failed: %s", self.title(), op, len(chosen), error
                )
                if req is None:
                    self.host.status(error)
            self._sync_source()  # the buffer is what the new document is built from
            self.refresh(keep=True)

        def planned(edit: BufferEdit) -> None:
            self.host.apply_buffer(
                edit, lambda: end(None, edit.message), lambda exc: end(_short(exc))
            )

        # the source decides by the open tab (its text, or none: the file on disk): take it
        # now, not from the last load — the file may have been opened or closed since
        self._sync_source()
        self.host.run(plan(op, doc, loaded, chosen), planned, lambda exc: end(_short(exc)))

    def _sync_source(self) -> None:
        sync = getattr(self.source, "sync_buffer", None)
        if sync is not None:
            sync()

    # -- menu --------------------------------------------------------------------------------
    def _on_menu(self, msg: dict[str, Any]) -> None:
        x, y = msg.get("x"), msg.get("y")
        if not isinstance(x, int) or not isinstance(y, int):
            return
        r = msg.get("row")
        n = len(self.doc.rows) if self.doc is not None else 0
        inside = self.selection is not None and r in self.selection
        if isinstance(r, int) and not isinstance(r, bool) and 0 <= r < n and not inside:
            self.cursor = r
        self.host.popup_menu(self.menu_items(), x, y)

    def menu_items(self) -> list[MenuItem]:
        """The context menu: stage / unstage / discard (selection or hunk), open, copy."""
        doc = self.doc
        items: list[MenuItem] = []
        if doc is None:
            return items
        sel = self.selection
        what = "Selected Lines" if sel else "Hunk"
        h = None
        if sel:
            target = rules.selection_for(doc, rows=sel) if self.caps.get("lines") else None
            changed = change_rows_in(doc, sel)
        else:
            h = rules.hunk_at_row(doc, self.cursor) if self.cursor is not None else None
            target = rules.selection_for(doc, hunk=h) if h is not None else None
            changed = change_rows_in(doc, hunk_rows(doc, h)) if h is not None else []
        for op, label in (("stage", "Stage"), ("unstage", "Unstage"), ("discard", "Discard")):
            if self.caps.get(op):
                fn = (lambda o=op: self.stage_selection(o)) if target is not None else None
                items.append((f"{label} {what}" + ("…" if op == "discard" else ""), fn))
        for op, (verb, _busy, _past) in rules.ROW_OPS.items():
            if self.caps.get(op):
                fn = (lambda o=op: self.apply_selection(o)) if changed else None
                items.append((f"{verb} {what}", fn))
        for extra in self.menu_extras:
            items.extend(extra(sel))
        if items:
            items.append(("-", None))
        items.append(("Open in Editor", lambda: self.open_in_editor()))
        rows = sel or ([self.cursor] if self.cursor is not None else [])
        text = rules.rows_text(doc, rows)
        items.append(("Copy", (lambda: self.host.copy(text)) if text else None))
        return items

    # -- text --------------------------------------------------------------------------------
    def as_text(self) -> None:
        """``diff.as_text``: the diff as a unified text tab (today's view)."""
        if self.text_view is not None:
            self.text_view()
            return
        name = rules.base_name(self.source.path)
        suffix = self.source.suffix()
        title = f"{name} ({suffix or 'diff'})"

        def show(text: str) -> None:
            self.host.open_text(title, text or "(no changes)\n", "diff", 1)

        self.host.run(self.source.patch_text(), show, lambda e: self.host.status(_short(e)))


def _lines(text: str | None) -> int:
    return text.count("\n") + 1 if text else 0


def _int(v: Any, default: int) -> int:
    return v if isinstance(v, int) and not isinstance(v, bool) and v > 0 else default


def _short(exc: BaseException) -> str:
    """The first line of an error for the status bar / a toast."""
    text = str(exc).strip() or type(exc).__name__
    return text.splitlines()[0][:300]
