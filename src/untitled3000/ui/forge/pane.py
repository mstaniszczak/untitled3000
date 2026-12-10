"""Code Review pane (dockable AUI pane ``review``; caption "Pull Requests" / "Merge
Requests" by provider): the repository's pull / merge requests and the selected one's
details.

Header (provider · repository, or why code review is not available with the CLI's hint),
filter (open / waiting for my review / mine / review requested / assigned / closed /
merged), refresh, Create…; the list (the **current branch's** pull / merge request first,
marked ●, then the ones **waiting for my review** — bold, marked ◆, from the review inbox
``ui/forge/inbox.py`` — then the rest of the page; "Load more" for the next page);
actions (Open in Browser, Check Out, Ready / Draft, Merge…); the details page
(``wx.html``): state, branches, reviewers and approvals, checks / pipeline with links, the
description rendered from Markdown, every review
thread (also outdated ones: *open* goes to the line they were made on) with reply /
resolve links, and the conversation with "add a comment".

Controls are created on first show (startup budget); ``wx.html`` is imported then.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
from typing import TYPE_CHECKING, Any, cast

import wx

from untitled3000.core.external_urls import is_external_url
from untitled3000.core.theme import Theme
from untitled3000.ui.editor.styling import colour
from untitled3000.ui.forge import LazyModule

if TYPE_CHECKING:
    from untitled3000.services.forge import ChangedFile, ChangeRequest, Comment, ReviewThread
    from untitled3000.services.forge.models import ListFilter
    from untitled3000.services.forge.reviews import WaitingReview
    from untitled3000.ui.forge import dialogs, model
    from untitled3000.ui.forge.bridge import ForgeBridge
    from untitled3000.ui.forge.hub import ForgeState
    from untitled3000.ui.forge.model import Colours, PaneFilter
    from untitled3000.ui.main_frame import MainFrame

else:
    dialogs = LazyModule("untitled3000.ui.forge.dialogs")
    model = LazyModule("untitled3000.ui.forge.model")

log = logging.getLogger(__name__)

PLACEHOLDER = -1  # item data of the "Loading…" row
LIST_CACHE_SIZE = 32  # (repository, filter) lists kept for showing at once


def _render_markdown(text: str) -> str:
    """A description written by anyone who can open a pull request: no raw HTML, no images,
    links only to the web / e-mail (``RenderOptions(untrusted=True)``)."""
    from untitled3000.core.markdown.render import RenderOptions, render

    return render(text, options=RenderOptions(untrusted=True)).html if text.strip() else ""


class ReviewPane(wx.Panel):
    def __init__(self, parent: wx.Window, frame: MainFrame) -> None:
        super().__init__(parent)
        self.frame = frame
        self._built = False
        self._theme: Theme | None = None
        self.filter: PaneFilter = "open"
        self.saved_filter: PaneFilter = "open"  # what the session keeps (``model.filter_to_save``)
        self.rows: list[ChangeRequest] = []  # the loaded page (shown_rows() orders it)
        self.waiting: set[int] = set()  # numbers shown as waiting for my review
        self.cursor: str | None = None  # next page
        self.selected: ChangeRequest | None = None  # with full details once loaded
        self.threads: list[ReviewThread] = []  # of ``selected``
        self.comments: list[Comment] = []
        self.files: list[ChangedFile] | None = None  # of ``selected``; None = loading
        self.html = ""  # the details page shown (tests)
        # the key of this pane's own action links (model.action_href): remote text never has it
        self.nonce = secrets.token_urlsafe(12).replace("-", "x").replace("_", "y")
        self._body_html = ""  # the selected one's description as HTML
        self.loading_list = False
        self.list_loaded = False  # the list was loaded for the shown repository and filter
        self.list_error: str | None = None  # why loading the shown filter failed
        self._error_more = False  # the failed load was "Load more"
        # (repository key, filter) -> (rows, next page, generation): shown at once when the
        # filter is chosen again while a fresh answer loads (stale-while-revalidate)
        self._cache: dict[tuple[str, str], tuple[list[ChangeRequest], str | None, int]] = {}
        self.loading_details = False
        self._fs_key: str | None = None
        self._fs_version = -1
        self._list_gen = 0
        self._details_gen = 0
        self._want: int | None = None  # number to select once the list is loaded
        self._caption = ""
        self._colours: Colours = model.Colours()
        self.loads = model.LoadTracker()  # what the spinner shows (details of a row / the list)
        self._spin_frame = 0
        self._spin_rows: list[tuple[int, str]] = []  # (row, text after the spinner)
        self._row_info: list[tuple[int, str, str]] = []  # per row: number, symbol + ref, ref
        self._timer: wx.Timer | None = None  # runs only while ``_spin_rows`` is not empty

    @property
    def bridge(self) -> ForgeBridge:
        return self.frame.forge

    @property
    def built(self) -> bool:
        return self._built

    # -- building ---------------------------------------------------------------------------
    def ensure_built(self) -> None:
        if self._built:
            return
        self._built = True
        import wx.html

        self.Freeze()
        self.header = wx.StaticText(self, label="")
        self.header.SetFont(self.header.GetFont().Bold())
        self.hint = wx.StaticText(self, label="")
        self.choice = wx.Choice(self, choices=[label for _, label in model.FILTERS])
        self.choice.SetSelection(
            next((i for i, (f, _) in enumerate(model.FILTERS) if f == self.filter), 0)
        )
        self.choice.Bind(wx.EVT_CHOICE, self._on_filter)
        self.buttons: dict[str, wx.Button] = {}
        top = wx.BoxSizer(wx.HORIZONTAL)
        top.Add(self.choice, 1, wx.RIGHT, 2)
        for name, label, tip in (
            ("refresh", "↻", "Reload the list and the details"),
            ("create", "Create…", "Create a pull / merge request from the current branch"),
        ):
            top.Add(self._button(name, label, tip), 0, wx.LEFT, 2)
        self.list = wx.ListCtrl(
            self, style=wx.LC_REPORT | wx.LC_SINGLE_SEL | wx.BORDER_NONE, size=(-1, 150)
        )
        for i, (title, width) in enumerate(
            (("", 52), ("Title", 220), ("Author", 80), ("Updated", 80))
        ):
            self.list.InsertColumn(i, title, width=width)
        self.list.Bind(wx.EVT_LIST_ITEM_SELECTED, self._on_selected)
        self._timer = wx.Timer(self)
        self.Bind(wx.EVT_TIMER, self._on_tick, self._timer)
        self.Bind(wx.EVT_WINDOW_DESTROY, self._on_destroy)
        self.note = wx.StaticText(self, label="")
        self.retry = wx.Button(self, label="Retry", style=wx.BU_EXACTFIT)
        self.retry.SetToolTip("Load this list again")
        self.retry.Bind(wx.EVT_BUTTON, lambda e: self.retry_list())
        self.retry.Hide()
        note_row = wx.BoxSizer(wx.HORIZONTAL)
        note_row.Add(self.note, 1, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 4)
        note_row.Add(self.retry, 0, wx.ALIGN_CENTER_VERTICAL)
        self.more = wx.Button(self, label="Load more", style=wx.BU_EXACTFIT)
        self.more.Bind(wx.EVT_BUTTON, lambda e: self.load_list(more=True))
        self.more.Hide()
        acts = wx.BoxSizer(wx.HORIZONTAL)
        for name, label, tip in (
            ("browser", "Browser", "Open the selected one in the browser"),
            ("checkout", "Check Out", "Check out its branch (asks when you have changes)"),
            ("draft", "Draft", "Mark it ready for review / convert it to a draft"),
            ("merge", "Merge…", "Merge it (asks for the method)"),
        ):
            acts.Add(self._button(name, label, tip), 0, wx.RIGHT, 2)
        self.details = wx.html.HtmlWindow(self, style=wx.html.HW_SCROLLBAR_AUTO | wx.BORDER_NONE)
        self.details.Bind(wx.html.EVT_HTML_LINK_CLICKED, self._on_link)
        s = wx.BoxSizer(wx.VERTICAL)
        s.Add(self.header, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.TOP, 6)
        s.Add(self.hint, 0, wx.EXPAND | wx.LEFT | wx.RIGHT, 6)
        s.Add(top, 0, wx.EXPAND | wx.ALL, 3)
        s.Add(note_row, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 6)
        s.Add(self.list, 1, wx.EXPAND)
        s.Add(self.more, 0, wx.ALL, 2)
        s.Add(acts, 0, wx.EXPAND | wx.ALL, 3)
        s.Add(self.details, 2, wx.EXPAND)
        self.SetSizer(s)
        if self._theme is not None:
            self.apply_theme(self._theme)
        self.Thaw()
        self.state_changed()

    def _button(self, name: str, label: str, tip: str) -> wx.Button:
        b = wx.Button(self, label=label, style=wx.BU_EXACTFIT)
        b.SetToolTip(tip)
        b.Bind(wx.EVT_BUTTON, lambda e, n=name: self.on_button(n))
        self.buttons[name] = b
        return b

    def apply_theme(self, theme: Theme) -> None:
        self._theme = theme
        bg = theme.color("chrome_background", theme.color("background"))
        fg = theme.color("chrome_foreground", theme.color("foreground"))
        self._colours = model.Colours(
            fg=theme.color("foreground"),
            bg=theme.color("background"),
            dim=theme.color("palette_hint", "#8b949e"),
            link=theme.color("review_link", "#58a6ff"),
            ok=theme.color("git_added", "#3fb950"),
            bad=theme.color("git_deleted", "#f85149"),
            warn=theme.color("diagnostic_warning", "#d29922"),
            box=theme.color("review_background", theme.color("line_highlight", "#2a2d2e")),
        )
        if not self._built:
            return
        self.SetBackgroundColour(colour(bg))
        for w in (self.header, self.hint, self.note):
            w.SetBackgroundColour(colour(bg))
            w.SetForegroundColour(colour(fg))
        self._show_note()
        tree_bg = theme.color("sidebar_background", bg)
        self.list.SetBackgroundColour(colour(tree_bg))
        self.list.SetForegroundColour(colour(theme.color("sidebar_foreground", fg)))
        self._show_details()

    # -- state ------------------------------------------------------------------------------
    @property
    def fs(self) -> ForgeState | None:
        return self.bridge.fs

    def update_caption(self) -> None:
        fs = self.fs
        waiting = len(self.bridge.inbox.waiting_here()) if fs is not None and fs.ok else 0
        title = model.pane_title(fs.kind if fs is not None else None, waiting)
        if title != self._caption:
            self._caption = title
            p = self.frame.panes.pane("review")
            if p.IsOk():
                p.Caption(title)
                self.frame.panes.update()

    def state_changed(self) -> None:
        """The window's forge state changed (opened, current branch's PR, threads …)."""
        if not self._built:
            return
        fs = self.fs
        self.update_caption()
        self._show_header()
        key = fs.key if fs is not None and fs.ok else None
        if key != self._fs_key:
            self._fs_key = key
            # replies still in flight belong to the previous repository
            self._list_gen += 1
            self._details_gen += 1
            self.loading_list = self.loading_details = False
            self.loads.clear()
            self._fs_version = fs.version if fs is not None else -1
            self.rows, self.cursor, self.selected = [], None, None
            self.list_loaded = False
            self.list_error = None
            self.threads, self.comments, self.files = [], [], None
            self._fill_list()
            if key is not None and self.bridge.pane_shown():
                self.load_list()
            self._show_details()
            return
        if fs is not None and fs.version != self._fs_version:
            self._fs_version = fs.version
            self._fill_list()  # the current branch's one may have changed
            sel = self.selected
            if sel is not None and fs.current is not None and fs.current.number == sel.number:
                self.load_details(sel.number)

    def selection_for(self, fs: ForgeState) -> ChangeRequest | None:
        """The selected change request, only when it belongs to ``fs``'s repository."""
        return self.selected if fs.ok and fs.key == self._fs_key else None

    def _show_header(self) -> None:
        fs = self.fs
        hint = ""
        if fs is None:
            text = "No git repository in this window"
            if not self.bridge.hub.enabled():
                text = "Code review is turned off (forge.enabled)"
        elif fs.ok and fs.repo is not None:
            text = f"{model.provider_name(fs.kind)} · {fs.repo.ref.path}"
            if fs.busy:
                hint = fs.busy
            elif fs.error:
                hint = f"Refresh failed: {fs.error}"
            elif fs.pending is not None:
                hint = f"Your pending review: {fs.pending.comments_count} comment(s)"
        elif fs.status in ("idle", "opening"):
            text = "Loading…"
        elif fs.problem is not None:
            text, hint = fs.problem.message, fs.problem.hint
        else:
            text = "Code review is not available"
        if self.header.GetLabel() != text:
            self.header.SetLabel(text)
        if self.hint.GetLabel() != hint:
            self.hint.SetLabel(hint)
            self.hint.Wrap(max(120, self.GetClientSize().width - 12))
        ok = fs is not None and fs.ok
        for name in ("create", "refresh"):
            self.buttons[name].Enable(ok or name == "refresh")
        self.choice.Enable(ok)
        self.Layout()

    def header_text(self) -> str:
        return f"{self.header.GetLabel()}\n{self.hint.GetLabel()}".strip() if self._built else ""

    def sync(self) -> None:
        """Shown: load the list if it is not loaded yet."""
        if not self._built:
            return
        self.state_changed()
        self._refresh_spinner()  # the timer stopped while the pane was hidden
        fs = self.fs
        if (
            fs is not None
            and fs.ok
            and not self.list_loaded
            and not self.loading_list
            and self.list_error is None  # no retry loop: Retry / the refresh / the filter
        ):
            self.load_list()

    def reload(self) -> None:
        if not self._built:
            return
        self.load_list()
        if self.selected is not None:
            self.load_details(self.selected.number)

    def after_operation(self) -> None:
        if self._built and self.bridge.pane_shown():
            self.reload()

    # -- list -------------------------------------------------------------------------------
    def inbox_changed(self) -> None:
        """The review inbox has a new answer: caption, waiting rows."""
        if not self._built:
            return
        self.update_caption()
        if self.filter == "waiting":
            self.load_list()
        else:
            self._fill_list()

    def set_filter(self, name: PaneFilter, *, shortcut: bool = False) -> None:
        idx = next((i for i, (f, _) in enumerate(model.FILTERS) if f == name), 0)
        if self._built:
            self.choice.SetSelection(idx)
        self.filter = model.FILTERS[idx][0]
        self.saved_filter = model.filter_to_save(self.saved_filter, self.filter, shortcut=shortcut)
        self.load_list()

    def restore_filter(self, value: object) -> None:
        """The filter of the project's session (``Session.misc``; None / unknown: *Open*).
        Loads the list only when the filter changed and the pane already shows one."""
        name = model.parse_filter(value)
        self.saved_filter = name
        if name == self.filter:
            return
        if self._built:
            self.set_filter(name)
        else:
            self.filter = name

    def _on_filter(self, evt: wx.CommandEvent) -> None:
        self.filter = model.FILTERS[max(0, self.choice.GetSelection())][0]
        self.saved_filter = self.filter
        self.load_list()

    def load_list(self, *, more: bool = False) -> None:
        """Load the list for the filter (``more``: the next page). A filter loaded before
        shows its last rows at once, marked "Updating…", until the fresh answer comes; a
        failed load empties the list and says why, with Retry. Answers of a request that
        is no longer the latest are not shown (``_list_gen``)."""
        fs = self.fs
        if not self._built or fs is None or not fs.ok or fs.repo is None:
            return
        repo = fs.repo
        self._list_gen += 1
        gen = self._list_gen
        fs_key = fs.key
        filt = self.filter
        key = (fs.key, filt)
        self.list_error = None
        if filt == "waiting":  # the review inbox's answer: no request
            self.loads.list_filter = None
            self.loading_list = False
            self.list_loaded = True
            self.rows = [w.change_request() for w in self.bridge.inbox.waiting_here()]
            self.cursor = None
            self._fill_list()
            if self._want is not None:
                want, self._want = self._want, None
                self.select_number(want)
            return
        cursor = self.cursor if more else None
        if not more:
            cached = self._cache.get(key)
            self.rows, self.cursor = (list(cached[0]), cached[1]) if cached else ([], None)
            self.list_loaded = cached is not None
        self.loading_list = True
        ltok = self.loads.start_list(filt)
        self._fill_list()

        def done(page: Any) -> None:
            self.loads.finish_list(ltok)
            if not self:
                return
            if fs_key != self._fs_key:  # a reply for another repository
                return
            items = list(page.items)
            if not more:
                old = self._cache.get(key)
                if old is None or old[2] < gen:  # a newer answer for the filter wins
                    self._remember(key, items, page.next_cursor, gen)
            if gen != self._list_gen:
                return
            self.loading_list = False
            self.list_loaded = True
            if more:
                known = {r.number for r in self.rows}
                self.rows = self.rows + [c for c in items if c.number not in known]
                self._remember(key, self.rows, page.next_cursor, gen)
            else:
                self.rows = items
            self.cursor = page.next_cursor
            self._fill_list()
            want = self._want
            if want is not None:
                self._want = None
                self.select_number(want)
            elif self.selected is None and not more:
                cur = self.fs.current if self.fs is not None else None
                if cur is not None:
                    self.select_number(cur.number)

        def failed(exc: BaseException) -> None:
            self.loads.finish_list(ltok)
            if gen != self._list_gen or not self or fs_key != self._fs_key:
                return
            self.loading_list = False
            problem = model.classify_error(exc)
            self.list_error = " ".join(t for t in (problem.message, problem.hint) if t)
            self._error_more = more
            if not more:  # never the rows of another filter or an older answer
                self._cache.pop(key, None)
                self.rows, self.cursor = [], None
                self.list_loaded = False
            self._fill_list()
            self.bridge.report(exc, what="Loading the list")

        self.bridge.hub.run(
            fs,
            repo.list_change_requests(cast("ListFilter", filt), cursor=cursor),
            on_done=done,
            on_error=failed,
            reload=False,
            what="Loading the list",
        )

    def _remember(
        self, key: tuple[str, str], rows: list[ChangeRequest], cursor: str | None, gen: int
    ) -> None:
        self._cache.pop(key, None)
        self._cache[key] = (list(rows), cursor, gen)
        while len(self._cache) > LIST_CACHE_SIZE:
            del self._cache[next(iter(self._cache))]

    def retry_list(self) -> None:
        """The note's Retry: load the failed list (or its next page) again."""
        self.load_list(more=self._error_more and self.cursor is not None)

    def note_text(self) -> str:
        """The line above the list (tests): "Loading…", "Updating…", an error, "No …"."""
        return self.note.GetLabel() if self._built and self.note.IsShown() else ""

    def _inbox_state(self, fs: Any) -> tuple[bool, str | None]:
        """(still waiting for the review inbox's first answer, its problem for this
        repository's host) for the *Waiting for my review* filter."""
        snap = self.bridge.inbox.snapshot
        if snap is None:
            return True, None
        ref = fs.repo.ref if fs.repo is not None else None
        for src in snap.sources:
            if ref is not None and src.host == ref.host and not src.ok:
                return False, src.error or "the review requests could not be checked"
        if not snap.sources and snap.hint:
            return False, snap.hint
        return False, None

    def _show_note(self) -> None:
        if not self._built:
            return
        fs = self.fs
        ok = fs is not None and fs.ok
        text = ""
        if fs is not None and fs.ok and (self.list_loaded or self.loading_list or self.list_error):
            loading, error = self.loading_list, self.list_error
            if self.filter == "waiting":
                # this list is the review inbox's answer: until it has one (a first poll of
                # a project inside WSL takes many seconds) say so — never "nothing waiting"
                loading, error = self._inbox_state(fs)
            text = model.list_note(
                fs.kind,
                self.filter,
                loading=loading,
                # the filter's own rows: the current branch's one is always shown
                shown=sum(not current for _, current in self.shown_rows()),
                error=error,
            )
        if self.note.GetLabel() != text:
            self.note.SetLabel(text)
            self.note.Wrap(max(120, self.GetClientSize().width - 70))
        if self._theme is not None:
            name = "diagnostic_error" if self.list_error is not None else "palette_hint"
            self.note.SetForegroundColour(colour(self._theme.color(name, "#8b949e")))
        self.note.Show(bool(text))
        self.retry.Show(ok and self.list_error is not None)
        self.Layout()

    def waiting_here(self) -> list[WaitingReview]:
        return self.bridge.inbox.waiting_here()

    def shown_rows(self) -> list[tuple[ChangeRequest, bool]]:
        """(change request, is the current branch's) in list order: the current one first,
        then the ones waiting for my review (newest update first; with the *Open* / *Review
        requested* filters also those the page lacks), then the rest of the page."""
        from untitled3000.services.forge.reviews import merge_items

        fs = self.fs
        cur = fs.current if fs is not None and fs.ok else None
        waiting = self.waiting_here()
        rows, numbers = merge_items(
            self.rows, waiting, add_missing=self.filter in ("open", "review_requested")
        )
        self.waiting = numbers
        out: list[tuple[ChangeRequest, bool]] = []
        if cur is not None:
            out.append((cur, True))
        out.extend((c, False) for c in rows if cur is None or c.number != cur.number)
        return out

    def _fill_list(self) -> None:
        if not self._built:
            return
        lst = self.list
        lst.Freeze()
        lst.DeleteAllItems()
        bold = lst.GetFont().Bold()
        sel_index = -1
        info: list[tuple[int, str, str]] = []  # (number, first column, number's text)
        rows = self.shown_rows()
        for i, (cr, current) in enumerate(self.shown_rows()):
            waiting = cr.number in self.waiting
            mark = "● " if current else "◆ " if waiting else ""
            lst.InsertItem(i, mark + cr.ref)
            info.append((cr.number, mark + cr.ref, cr.ref))
            lst.SetItem(i, 1, model.list_label(cr).removeprefix(cr.ref + " "))
            lst.SetItem(i, 2, cr.author)
            lst.SetItem(i, 3, model.relative_time(cr.updated))
            lst.SetItemData(i, cr.number)
            if current or waiting:
                lst.SetItemFont(i, bold)
            if self.selected is not None and cr.number == self.selected.number:
                sel_index = i
        if self._list_placeholder(len(rows)):  # nothing of this list yet: say so in the table
            i = len(rows)
            lst.InsertItem(i, model.spinner_text(self._spin_frame, ""))
            lst.SetItem(i, 1, "Loading…")
            lst.SetItemData(i, PLACEHOLDER)
            info.append((PLACEHOLDER, "", ""))
        if sel_index >= 0:
            lst.SetItemState(sel_index, wx.LIST_STATE_SELECTED, wx.LIST_STATE_SELECTED)
        lst.Thaw()
        self._row_info = info
        self._spin_rows = []
        self._refresh_spinner()
        self.more.Show(self.cursor is not None)
        self._show_note()

    def _list_placeholder(self, shown: int) -> bool:
        """A "Loading…" row: the list loads and has no rows of its own yet (the current
        branch's row does not count: it is there whatever the filter)."""
        fs = self.fs
        if fs is None or not fs.ok or self.rows or self.list_error is not None:
            return False
        if self.filter == "waiting":
            return self._inbox_state(fs)[0]
        return self.loads.list_filter == self.filter and not self.list_loaded

    # -- spinner (one timer, running only while a row shows it) ------------------------------
    def _refresh_spinner(self) -> None:
        """Put the spinner on the row loading now (and the symbol back on the one that
        was), then start / stop the timer: it runs only while a row spins and the pane is
        visible. Rows are updated in place (no rebuild: the selection stays)."""
        if not self._built or self._timer is None:
            return
        num = self.loads.details_number
        old = {i for i, _ in self._spin_rows}
        new: list[tuple[int, str]] = []
        for i, (number, text, ref) in enumerate(self._row_info):
            if number in (PLACEHOLDER, num):
                new.append((i, ref))
            elif i in old and i < self.list.GetItemCount():
                self.list.SetItem(i, 0, text)
        self._spin_rows = new
        for i, ref in new:
            self.list.SetItem(i, 0, model.spinner_text(self._spin_frame, ref))
        if new and self.IsShownOnScreen():
            if not self._timer.IsRunning():
                self._timer.Start(90)
        elif self._timer.IsRunning():
            self._timer.Stop()

    def _on_tick(self, evt: wx.TimerEvent) -> None:
        if not self or not self._spin_rows or not self.IsShownOnScreen():
            if self._timer is not None:
                self._timer.Stop()
            return
        self._spin_frame += 1
        for i, rest in self._spin_rows:
            if i < self.list.GetItemCount():
                self.list.SetItem(i, 0, model.spinner_text(self._spin_frame, rest))

    def _on_destroy(self, evt: wx.WindowDestroyEvent) -> None:
        if evt.GetEventObject() is self and self._timer is not None:
            self._timer.Stop()
        evt.Skip()

    def list_texts(self) -> list[str]:
        """What the list shows (tests): ``"● #7 Title"``, ``"◆ #9 Title"`` (waiting)."""
        if not self._built:
            return []
        n = self.list.GetItemCount()
        return [f"{self.list.GetItemText(i, 0)} {self.list.GetItemText(i, 1)}" for i in range(n)]

    def select_number(self, number: int, *, reload: bool = False) -> None:
        """Select ``number`` in the list (loading its details); a change request not in the
        list (e.g. just created) is fetched and put first."""
        if not self._built:
            self._want = number
            return
        if reload and self.loading_list:
            self._want = number
        rows = self.shown_rows()
        idx = next((i for i, (c, _) in enumerate(rows) if c.number == number), -1)
        if idx < 0:
            if reload:
                self._want = number
                self.load_list()
            else:
                self.load_details(number)
            return
        self.list.SetItemState(idx, wx.LIST_STATE_SELECTED, wx.LIST_STATE_SELECTED)
        self.list.EnsureVisible(idx)
        if self.selected is None or self.selected.number != number or reload:
            self.selected = rows[idx][0]
            self.load_details(number)

    def _on_selected(self, evt: wx.ListEvent) -> None:
        number = int(self.list.GetItemData(evt.GetIndex()))
        if number == PLACEHOLDER:
            return
        if self.selected is not None and self.selected.number == number:
            return
        cr = next((c for c, _ in self.shown_rows() if c.number == number), None)
        self.selected = cr
        self.load_details(number)

    # -- details ----------------------------------------------------------------------------
    def load_details(self, number: int) -> None:
        fs = self.fs
        if not self._built or fs is None or not fs.ok or fs.repo is None:
            return
        repo = fs.repo
        self._details_gen += 1
        gen = self._details_gen
        fs_key = fs.key
        self.loading_details = True
        dtok = self.loads.start_details(number)
        self._refresh_spinner()

        async def work() -> tuple[Any, ...]:
            from untitled3000.services.forge.provider import together

            full = await repo.get(number)
            # side by side: each CLI call costs a process start (inside WSL a wsl.exe one)
            threads, comments, files, body = await together(
                repo.threads(full),
                repo.comments(full),
                repo.cached_files(full),
                asyncio.to_thread(_render_markdown, full.body),
            )
            return full, threads, comments, body, files

        def done(result: tuple[Any, ...]) -> None:
            self._details_loaded(dtok)
            if gen != self._details_gen or not self or fs_key != self._fs_key:
                return
            self.loading_details = False
            full, threads, comments, body, files = result
            self.selected = full
            self.threads, self.comments = list(threads), list(comments)
            self.files = list(files)
            self._body_html = body
            self._show_details()

        shown = (
            self.selected if self.selected is not None and self.selected.number == number else None
        )

        def failed(exc: BaseException) -> None:
            self._details_loaded(dtok)
            if gen != self._details_gen or fs_key != self._fs_key:
                return
            self.loading_details = False
            self.bridge.report(exc, what="Loading the details", cr=shown)

        self.bridge.hub.run(
            fs,
            work(),
            on_done=done,
            on_error=failed,
            reload=False,
            what="Loading the details",
            cr=shown,
        )

    def _details_loaded(self, token: int) -> None:
        """A details load ended (done, failed or stale): the spinner leaves its row when
        ``token`` is still the latest load."""
        if self.loads.finish_details(token) and self:
            self._refresh_spinner()

    def _show_details(self) -> None:
        if not self._built:
            return
        fs = self.fs
        cr = self.selected
        if fs is not None and not fs.ok and fs.problem is not None:
            page = model.message_html(fs.problem.message, fs.problem.hint, self._colours)
        elif cr is None:
            msg = "Select a pull / merge request." if fs is not None and fs.ok else ""
            page = model.message_html(msg, "", self._colours)
        else:
            cur = fs is not None and fs.current is not None and fs.current.number == cr.number
            page = model.details_html(
                cr,
                self.threads,
                self.comments,
                body_html=self._body_html,
                colours=self._colours,
                current=cur,
                files=self.files,
                nonce=self.nonce,
            )
        self.html = page
        self.details.SetPage(page)
        self._sync_buttons()

    def _sync_buttons(self) -> None:
        cr = self.selected
        has = cr is not None
        is_open = cr is not None and cr.is_open
        self.buttons["browser"].Enable(has)
        self.buttons["checkout"].Enable(is_open)
        self.buttons["merge"].Enable(is_open)
        self.buttons["draft"].Enable(is_open)
        self.buttons["draft"].SetLabel("Ready" if cr is not None and cr.draft else "Draft")

    # -- actions ----------------------------------------------------------------------------
    def on_button(self, name: str) -> None:
        b = self.bridge
        cr = self.selected
        if name == "refresh":
            b.refresh()
        elif name == "create":
            b.create()
        elif cr is None:
            return
        elif name == "browser":
            b.open_in_browser(cr)
        elif name == "checkout":
            b.checkout(cr)
        elif name == "draft":
            b.set_draft(cr, not cr.draft)
        elif name == "merge":
            b.merge(cr)

    def _on_link(self, evt: Any) -> None:
        self.click_link(evt.GetLinkInfo().GetHref())

    def click_link(self, href: str) -> None:
        b = self.bridge
        fs, cr = self.fs, self.selected
        if not href.startswith("u3k:"):
            if is_external_url(href):
                dialogs.open_url(href)
            elif href:  # a file, a share, another scheme, a footnote anchor: never the shell
                log.warning("forge: refused link %r", href)
            return
        own = f"u3k:{self.nonce}:"
        if not href.startswith(own):  # not one of this page's own action links
            log.warning("forge: refused link %r", href)
            return
        if fs is None or cr is None:
            return
        parts = ["u3k", *href[len(own) :].split(":")]
        try:
            if parts[1] == "general":
                b.general_comment(fs, cr)
            elif parts[1] == "thread":
                t = self.threads[int(parts[2])]
                act = parts[3]
                if act == "open":
                    b.open_thread(fs, cr, t)
                elif act == "reply":
                    b.reply(fs, cr, t)
                elif act == "resolve":
                    b.set_resolved(fs, cr, t, not t.resolved)
            elif parts[1] == "file" and self.files is not None:
                f = self.files[int(parts[2])]
                if parts[3] == "open":
                    b.open_changed_file(fs, cr, f)
                elif parts[3] == "diff":
                    b.show_diff(cr, f, threads=self.threads)
            elif parts[1] == "comment":
                c = self.comments[int(parts[2])]
                if parts[3] == "edit":
                    b.edit(fs, cr, c)
                elif parts[3] == "delete":
                    b.delete(fs, cr, c)
        except IndexError, ValueError:
            log.warning("bad link %r", href)
