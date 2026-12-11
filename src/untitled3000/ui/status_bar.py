"""The status bar of a window: field layout, per-tab fields, messages, clicks.

One :class:`StatusBarController` per editor window: the main window's
(``MainFrame.status_ctl``; the wx bar itself stays ``window.status``) and one per floating
window (``StatusBarController(window, area)``: its bar is created in the area's host, without
the subsystems' fields). The per-tab fields show the current tab of the controller's own
area. ``MainFrame`` keeps thin delegating methods for the public names
(``set_status_message`` …) that subsystems, plugins and tests use: messages go to the bar of
the active area, the LSP / git / review fields to every bar.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import TYPE_CHECKING

import wx

from untitled3000.core.async_bridge import Cancellable
from untitled3000.core.status_layout import fit_bar
from untitled3000.ui.deferred import post_alive

if TYPE_CHECKING:
    from untitled3000.ui.editor.view import EditorView
    from untitled3000.ui.editor_area import EditorArea
    from untitled3000.ui.main_frame import MainFrame

log = logging.getLogger(__name__)

# the built-in fields; subsystems add theirs after them (frame.ext.status: MicroPython board,
# debug session …; ui/extensions.py). The widths and the names below are one list in two
# places: to reorder the fields move both entries. The message field is the one with -1;
# it may stand anywhere (the layout finds it by that width)
STATUS_FIELDS = (-1, 120, 120, 100, 120, 50, 100, 230, 160)
(
    SB_MESSAGE,
    SB_POSITION,
    SB_SELECTION,
    SB_INDENT,
    SB_ENCODING,
    SB_EOL,
    SB_SYNTAX,
    SB_LSP,
    SB_GIT,
) = range(len(STATUS_FIELDS))
REVIEW_SEPARATOR = "  ·  "  # between the git branch and the pull / merge request (SB_GIT)

# a polite status notice waits this long after another message before replacing it
POLITE_WAIT_S = 3.0


def _syntax_name(syntax_id: str) -> str:
    from untitled3000.core.syntax import get_syntax

    return get_syntax(syntax_id).name


#: the default style without ``wxSTB_SHOW_TIPS``: wx asserts when a tooltip is set by hand
#: (``on_motion``) on a bar that shows the tips of its own
BAR_STYLE = wx.STB_DEFAULT_STYLE & ~wx.STB_SHOW_TIPS


class StatusBarController:
    """Creates the window's status bar and owns everything shown in it. ``area``: a
    floating window's editor area (the bar goes into its host); None: the main window's."""

    def __init__(self, window: MainFrame, area: EditorArea | None = None) -> None:
        self.window = window
        self.area = area
        self.timer: Cancellable | None = None
        self.set_at = 0.0  # time.monotonic() of the last status message
        self.action: tuple[str, Callable[[], object]] | None = None  # clickable message
        self.git_text = ""  # SB_GIT = branch (+ the branch's pull / merge request)
        self.review_text = ""
        self.widths: list[int] = []
        self.fitted: list[int] = []  # what SetStatusWidths got
        self.refit_pending = False
        if area is None:
            self.bar = window.CreateStatusBar(window.ext.status.count(), style=BAR_STYLE)
            window.ext.status.attach(
                self.bar,
                relayout=self.apply_widths,
                run_command=lambda cid: window.run_command(cid, None, "menu"),
            )
        else:  # a floating window: the built-in fields only (the subsystems' stay in main)
            self.bar = area.host.CreateStatusBar(len(STATUS_FIELDS), style=BAR_STYLE)
        self.bar.Bind(wx.EVT_LEFT_UP, self.on_click)
        self.bar.Bind(wx.EVT_MOTION, self.on_motion)
        self.bar.Bind(wx.EVT_SIZE, self.on_size)

    @property
    def alive(self) -> bool:
        """The window (and the floating host) can still show messages."""
        if self.window.closing or not self.window:
            return False
        return self.area is None or self.area.alive

    def view(self) -> EditorView | None:
        """The current tab of this bar's area."""
        area = self.area if self.area is not None else self.window.areas.main
        return area.active_view()

    def close(self) -> None:
        """The window is closing: the pending message timer must not fire."""
        if self.timer is not None:
            self.timer.cancel()

    # -- fields -----------------------------------------------------------------------------
    def set_lsp(self, text: str) -> None:
        if self.bar.GetStatusText(SB_LSP) != text:
            self.bar.SetStatusText(text, SB_LSP)

    def set_git(self, text: str) -> None:
        """Branch field of the status bar (click → switch branch)."""
        self.git_text = text
        self._show_git_field()

    def set_review(self, text: str) -> None:
        """The current branch's pull / merge request, after the branch in the git field
        (click → menu: switch branch / show it in the Code Review pane / browser)."""
        self.review_text = text
        self._show_git_field()

    def _show_git_field(self) -> None:
        git, review = self.git_text, self.review_text
        text = REVIEW_SEPARATOR.join(t for t in (git, review) if t)
        if self.bar.GetStatusText(SB_GIT) == text:
            return
        self.apply_widths(text)
        self.bar.SetStatusText(text, SB_GIT)

    def apply_widths(self, git_text: str | None = None) -> None:
        widths: list[int] = list(STATUS_FIELDS)
        text = git_text if git_text is not None else self.bar.GetStatusText(SB_GIT)
        if self.review_text and text:
            need = self.bar.GetTextExtent(text)[0] + 24
            widths[SB_GIT] = max(STATUS_FIELDS[SB_GIT], min(need, 520))
        if self.area is None:
            widths += self.window.ext.status.widths()  # the subsystems' fields
        self.widths = widths  # as asked for; the bar may get them narrower
        self.fit_widths()

    def fit_widths(self, *, follow_up: bool = True) -> None:
        """Give the requested widths to the bar so that the message field (status messages,
        errors, the chord prompt) keeps room in a narrow window; the bar's own spacing
        (field gaps, borders, size grip) is measured from the message field's drawn width
        (core/status_layout). Where the native bar lays the fields out only after it has
        processed the change, one more fit runs once events have been handled."""
        bar = self.bar
        before = self.fitted
        self.fitted = fit_bar(
            self.widths,
            bar.GetClientSize().width,
            lambda: bar.GetFieldRect(SB_MESSAGE).width,
            bar.SetStatusWidths,
            self.fitted,
        )
        if follow_up and self.fitted != before and not self.refit_pending:
            self.refit_pending = True
            post_alive(self.window.app.dispatcher, self.window, self._refit_widths)

    def _refit_widths(self) -> None:
        self.refit_pending = False
        if self.alive:  # the window may be gone
            self.fit_widths(follow_up=False)  # one follow-up, never a chain

    def on_size(self, evt: wx.SizeEvent) -> None:
        evt.Skip()
        self.fit_widths()  # the requested widths are cached: only re-fit

    def update(self) -> None:
        """The per-tab fields: position, selection, indentation, encoding, EOL, syntax."""
        window = self.window
        if window.closing or window.IsBeingDeleted() or not self.alive:
            return  # AUI fires page-changed while tearing down; the status bar is gone
        view = self.view()
        if view is None:
            # only the per-tab fields: the LSP / git / review fields and the subsystems' are
            # not per tab (a new floating window's bar was seeded with them)
            for i in range(SB_POSITION, SB_LSP):
                if self.bar.GetStatusText(i):
                    self.bar.SetStatusText("", i)
            return
        pos = view.GetCurrentPos()
        line = view.LineFromPosition(pos) + 1
        col = view.GetColumn(pos) + 1
        n = view.GetSelections()
        if n > 1:
            sel = f"{n} selections"
        else:
            a, c = view.GetSelectionNAnchor(0), view.GetSelectionNCaret(0)
            if a == c:
                sel = ""
            else:
                chars = view.CountCharacters(min(a, c), max(a, c))
                lines = abs(view.LineFromPosition(c) - view.LineFromPosition(a)) + 1
                sel = f"{chars} chars" if lines == 1 else f"{lines} lines, {chars} chars"
        b = view.buffer
        indent = (
            f"Tab Size: {view.GetTabWidth()}"
            if view.GetUseTabs()
            else f"Spaces: {view.GetIndent()}"
        )
        values = {
            SB_POSITION: f"Line {line}, Column {col}",
            SB_SELECTION: sel,
            SB_INDENT: indent,
            SB_ENCODING: b.fmt.encoding_label + (" ⚠" if b.lossy else ""),
            SB_EOL: b.fmt.eol_name,
            SB_SYNTAX: _syntax_name(b.syntax) + (" (large file)" if view.is_large() else ""),
        }
        for field, text in values.items():
            if self.bar.GetStatusText(field) != text:
                self.bar.SetStatusText(text, field)

    # -- messages ---------------------------------------------------------------------------
    def set_action(
        self,
        message: str,
        action: Callable[[], object],
        timeout: float = 60.0,
        *,
        polite: bool = False,
    ) -> None:
        """A status message that runs ``action`` when clicked (while it is shown), e.g.
        "2 plugins have updates — click to update". ``polite``: a background notice that
        waits until a message shown less than :data:`POLITE_WAIT_S` ago has had its time,
        instead of replacing it (e.g. the settings notice must not hide "fix its syntax
        error first")."""
        if polite and self._fresh():
            self._defer_polite(message, action, timeout, tries=10)
            return
        self.set_message(message, timeout=timeout)
        self.action = (message, action)

    def _fresh(self) -> bool:
        return bool(self.bar.GetStatusText(SB_MESSAGE)) and (
            time.monotonic() - self.set_at < POLITE_WAIT_S
        )

    def _defer_polite(
        self, message: str, action: Callable[[], object], timeout: float, tries: int
    ) -> None:
        def again() -> None:
            if not self.alive:
                return
            if self._fresh() and tries > 1:
                self._defer_polite(message, action, timeout, tries - 1)
                return
            self.set_message(message, timeout=timeout)
            self.action = (message, action)

        self.window.app.dispatcher.call_later(POLITE_WAIT_S, again)

    def set_message(self, message: str, timeout: float = 4.0) -> None:
        if not self.alive:
            # a late answer (a review submitted, a request finished) after the window began
            # closing: its status bar may already be gone (GTK crashed on it)
            return
        self.action = None
        self.set_at = time.monotonic()
        self.bar.SetStatusText(message, SB_MESSAGE)
        if self.timer is not None:
            self.timer.cancel()
        if message and timeout:
            self.timer = self.window.app.dispatcher.call_later(
                timeout, lambda: self._clear(message)
            )

    def _clear(self, message: str) -> None:
        if self.alive and self.bar.GetStatusText(SB_MESSAGE) == message:
            self.bar.SetStatusText("", SB_MESSAGE)

    def show_error(self, message: str) -> None:
        log.error(message)
        if self.alive:
            self.set_message(f"⚠ {message}", timeout=10)
            wx.Bell()

    def on_motion(self, evt: wx.MouseEvent) -> None:
        """The tooltip of the subsystem field under the mouse (``StatusFields.set_tip``)."""
        evt.Skip()
        if self.area is not None:
            return
        tip = self.window.ext.status.tip_at(evt.GetPosition())
        current = self.bar.GetToolTipText()
        if tip != current:
            if tip:
                self.bar.SetToolTip(tip)
            else:
                self.bar.UnsetToolTip()

    # -- clicks -----------------------------------------------------------------------------
    def on_click(self, evt: wx.MouseEvent) -> None:
        """Click on encoding / EOL / syntax fields opens the matching picker."""
        evt.Skip()
        window, bar = self.window, self.bar
        pos = evt.GetPosition()
        action = self.action
        if (
            action is not None
            and bar.GetFieldRect(SB_MESSAGE).Contains(pos)
            and bar.GetStatusText(SB_MESSAGE) == action[0]
        ):
            self.set_message("")
            post_alive(window.app.dispatcher, window, action[1])
            return
        if bar.GetFieldRect(SB_GIT).Contains(pos):
            if self.review_text:
                self._git_field_menu(pos)
            elif bar.GetStatusText(SB_GIT):
                post_alive(
                    window.app.dispatcher,
                    window,
                    window.run_command,
                    "git.checkout_branch",
                    None,
                    "menu",
                )
            return
        if bar.GetFieldRect(SB_LSP).Contains(pos):
            menu = wx.Menu()
            for label, cmd in window.lsp.status_menu():
                item = menu.Append(wx.ID_ANY, label)
                menu.Bind(wx.EVT_MENU, lambda e, c=cmd: window.run_command(c, None, "menu"), item)
            bar.PopupMenu(menu, pos)
            menu.Destroy()
            return
        if self.area is None and window.ext.status.click(pos):  # the subsystems' fields
            return
        for field in (SB_ENCODING, SB_EOL, SB_SYNTAX, SB_INDENT):
            # wxPython returns a Rect here (not the C++ (bool, rect) pair)
            if bar.GetFieldRect(field).Contains(pos):
                break
        else:
            return
        if self.view() is None:
            return
        if self.area is not None:  # the click activates the window: the commands act there
            window.focus_area(self.area)
        if field == SB_ENCODING:
            menu = wx.Menu()
            for label, cmd in (
                ("Reopen with Encoding…", "file.reopen_with_encoding"),
                ("Save with Encoding…", "file.save_with_encoding"),
            ):
                item = menu.Append(wx.ID_ANY, label)
                menu.Bind(wx.EVT_MENU, lambda e, c=cmd: window.run_command(c, None, "menu"), item)
            bar.PopupMenu(menu, pos)
            menu.Destroy()
        elif field == SB_EOL:
            post_alive(
                window.app.dispatcher,
                window,
                window.run_command,
                "file.set_line_endings",
                None,
                "menu",
            )
        elif field == SB_SYNTAX:
            post_alive(
                window.app.dispatcher, window, window.run_command, "view.set_syntax", None, "menu"
            )
        elif field == SB_INDENT:
            post_alive(
                window.app.dispatcher,
                window,
                window.run_command,
                "view.set_indentation",
                None,
                "menu",
            )

    def _git_field_menu(self, pos: wx.Point) -> None:
        """Branch + pull / merge request field: what to do."""
        window = self.window
        menu = wx.Menu()
        ref = self.review_text.split(" ", 1)[0]
        entries: list[tuple[str, Callable[[], object]]] = [
            (f"Show {ref} in the Code Review Pane", lambda: window.forge.show_pane(current=True)),
            (f"Open {ref} in the Browser", lambda: window.run_command("forge.open_in_browser")),
        ]
        if self.git_text:
            entries.append(("Switch Branch…", lambda: window.run_command("git.checkout_branch")))
        for label, fn in entries:
            item = menu.Append(wx.ID_ANY, label)
            menu.Bind(
                wx.EVT_MENU, lambda e, f=fn: post_alive(window.app.dispatcher, window, f), item
            )
        self.bar.PopupMenu(menu, pos)
        menu.Destroy()
