"""Pull / merge request files in the diff view: the :class:`ChangeRequestFile` source and
the :class:`ReviewController` (review threads, replies, resolve, suggestions + apply, new
comments, the pending review, "viewed") — ``docs/dev/diffview.md``, "Review (W4)".

No wx here: the controller talks to the window through :class:`ReviewHost` (the tab
implements it with the frame, the forge hub and the review pane; tests with a fake) and to
the page through the :class:`~.controller.DiffController` it attaches to (``ops``,
``init_extras``, ``menu_extras``, ``text_view``). Forge calls are coroutines for the
AsyncRuntime loop; results come back on the GUI thread.

* **Load** (:meth:`ChangeRequestFile.load`, one coroutine): the change request again (after
  the first load: a newer head is shown), the file's texts — old at the merge base (GitHub
  ``git merge-base base head``; GitLab ``diff_refs.base_sha``), new at the head — the host's
  hunks (``ChangedFile.patch``), the file's threads, the viewer's pending review, the
  viewed mark, whether the branch is checked out, and every comment rendered. Commits that
  are not local → texts None → a hunks-only document plus a *Fetch* notice.
* **Expanding gaps** (:meth:`ReviewController.expand_gap`): with the commits missing the
  document shows only the host's hunks; the page's *load more lines* controls fetch the file
  at the head commit once (:meth:`~untitled3000.services.forge.ForgeRepo.file_at_head`,
  kept by the source), check it against the hunks and rebuild the document with the lines
  of the gap as context rows (``core.diffdoc``, *Expanding gaps*). Refusals (binary, too
  large, not the file of the diff, not found) are said once per head and not asked again.
* **Threads** are placed on the document's rows like ``services.forge.patch.place_threads``
  (GitHub: the last line of ``diff_hunk`` must equal the row's text; GitLab: same version,
  else the commented line's text from git); the others are orphans with an excerpt.
* **Operations** run through :meth:`ReviewHost.forge_run`; afterwards the threads are read
  again (``threads`` + ``review`` messages) and the window's forge state is told
  (:meth:`ReviewHost.forge_changed`). Every request gets exactly one ``result``.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable, Coroutine, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from untitled3000.core import diffview as rules
from untitled3000.core.diffdoc import count_lines, expand_step, head_matches, lines_after
from untitled3000.core.gitdiff import DiffLine
from untitled3000.core.patch_lines import RangeError
from untitled3000.core.review_lines import find_diff_line
from untitled3000.core.textfile import looks_binary
from untitled3000.services.forge import ForgeException
from untitled3000.services.forge.provider import together
from untitled3000.ui.diffview.sources import Loaded, caps, decode_pair

if TYPE_CHECKING:
    from untitled3000.core.diffdoc import DiffDocument, Row
    from untitled3000.core.gitdiff import Hunk
    from untitled3000.services.forge import (
        ChangedFile,
        ChangeRequest,
        Comment,
        ForgeRepo,
        LineEdit,
        PendingReview,
        ReviewThread,
    )
    from untitled3000.services.forge.models import Suggestion, ViewedState
    from untitled3000.ui.diffview.controller import DiffController, MenuItem

log = logging.getLogger(__name__)

KIND = "pr"  # DiffSource.kind of a change request's file
EXCERPT_LINES = 6  # diff lines of an orphan's excerpt
VERDICTS = ("comment", "approve", "request_changes")


def comment_html(body: str) -> str:
    """Comment Markdown (someone else's text) → HTML for the page with
    ``RenderOptions(untrusted=True)``: raw HTML escaped, links only http / https / mailto,
    no images loaded. **Every** comment / preview HTML the diff view sends goes through
    here."""
    from untitled3000.core.markdown.render import RenderOptions, render

    if not body.strip():
        return ""
    return render(body, options=RenderOptions(untrusted=True)).html


def noun(provider: str) -> str:
    return "merge request" if provider == "gitlab" else "pull request"


def _short(exc: BaseException) -> str:
    from untitled3000.ui.forge.model import classify_error

    try:
        text = classify_error(exc).message
    except Exception:
        text = ""
    text = text or str(exc).strip() or type(exc).__name__
    return text.splitlines()[0][:300]


# -- the source --------------------------------------------------------------------------------
@dataclass(slots=True)
class ReviewData:
    """What a change request's diff shows besides the texts (see the module docstring)."""

    cr: ChangeRequest
    file: ChangedFile
    threads: list[ReviewThread] = field(default_factory=list)
    pending: PendingReview | None = None
    viewed: ViewedState | None = None
    texts: dict[str, str | None] = field(default_factory=dict)  # GitLab: commented lines
    missing: bool = False  # the commits are not in the local repository
    html: dict[str, str] = field(default_factory=dict)  # comment body → HTML


def _of_file(threads: Sequence[ReviewThread], f: ChangedFile) -> list[ReviewThread]:
    paths = {f.path, f.old_path} - {None}
    return [t for t in threads if t.path in paths]


async def _render_all(threads: Sequence[ReviewThread], known: dict[str, str]) -> dict[str, str]:
    bodies = {c.body for t in threads for c in t.comments}

    def work() -> dict[str, str]:
        return {b: known.get(b) or comment_html(b) for b in bodies}

    return await asyncio.to_thread(work)


class ChangeRequestFile:
    """One file of a pull / merge request (``DiffSource``). Read-only: no staging."""

    kind = KIND
    live = False  # follows the forge state (ReviewController), not the repository

    def __init__(self, repo: ForgeRepo, cr: ChangeRequest, file: ChangedFile) -> None:
        self.repo = repo
        self.cr = cr
        self.file = file
        self.path = file.path
        self.data: ReviewData | None = None
        self.loads = 0
        #: the (base, head) commits ``file`` is the diff of, None = not known
        self._file_at: tuple[str, str] | None = self._commits(cr)
        self.fetch_first = False  # the next load fetches the commits first (*Fetch*)
        #: the file at the head commit, fetched to expand gaps: (head sha, text)
        self.head_file: tuple[str, str] | None = None
        #: why that file cannot be had: (head sha, message) — asked only once per head
        self.head_error: tuple[str, str] | None = None
        #: gap key → lines loaded into the gap (``core.diffdoc.expand_step``)
        self.expanded: dict[int, tuple[int, int]] = {}

    @property
    def key(self) -> tuple[str, ...]:
        r = self.repo
        return (
            KIND,
            str(r.git.root),
            r.kind,
            r.ref.host,
            r.ref.path,
            str(self.cr.number),
            self.path,
        )

    def suffix(self) -> str:
        return self.cr.ref

    def label(self) -> str:
        n = noun(self.cr.provider)
        return f"{n[:1].upper()}{n[1:]} {self.cr.ref}: {self.cr.title}"

    def worktree_path(self) -> Path | None:
        return self.repo.git.abspath(self.path)

    async def patch_text(self) -> str:
        from untitled3000.services.forge.patch import patch_text

        return patch_text([self.file])

    async def apply(self, op: str, selection: Any, fd: Any) -> str:
        raise ValueError(f"{self.cr.ref} is read-only here")

    @staticmethod
    def _commits(cr: ChangeRequest) -> tuple[str, str] | None:
        return (cr.base_sha, cr.head_sha) if cr.base_sha and cr.head_sha else None

    async def _read_sides(
        self, cr: ChangeRequest, f: ChangedFile
    ) -> tuple[bool, bytes | None, bytes | None]:
        """Whether the commits are missing locally, and the file before / after."""
        repo = self.repo
        mb = await repo.merge_base(cr)
        if mb is None:
            return True, None, None

        async def side(commit: str, path: str, absent: bool) -> bytes | None:
            return None if absent else await repo.git.show(commit, path)

        old_b, new_b = await together(
            side(mb, f.old_path or f.path, f.status == "added"),
            side(cr.head_sha, f.path, f.status == "deleted"),
        )
        return False, old_b, new_b

    async def _read_review(
        self, cr: ChangeRequest, f: ChangedFile
    ) -> tuple[list[ReviewThread], PendingReview | None, dict[str, str | None], dict[str, str]]:
        """The file's threads, the pending review, the commented lines' texts and the
        comments' HTML."""
        every, pending = await self.repo.review_state(cr)
        threads = _of_file(every, f)
        old = self.data
        texts, html = await together(
            self.repo.commented_lines(cr, threads),
            _render_all(threads, old.html if old is not None else {}),
        )
        return threads, pending, texts, html

    async def _read_viewed(self, cr: ChangeRequest, f: ChangedFile) -> ViewedState | None:
        try:
            return (await self.repo.viewed_files(cr)).get(f.path, "unviewed")
        except Exception as e:  # unsupported / failed: no checkbox
            log.info("diff view: viewed state of %s: %s", f.path, e)
            return None

    async def load(self, *, encoding: str | None, fallback: str) -> Loaded:
        repo = self.repo
        cr, f = self.cr, self.file
        if self.fetch_first:
            self.fetch_first = False
            await repo.fetch_change_request(cr)
        if not self.loads and not (cr.base_sha and cr.head_sha):
            cr = await repo.recheck(cr)  # a list item (GitLab): the diff refs
        elif self.loads:  # the change request again: a newer head is shown
            cr = await repo.recheck(cr)
            at = self._commits(cr)
            if at is None or at != self._file_at:
                files = await repo.files(cr)
                found = next((x for x in files if self.path in (x.path, x.old_path)), None)
                if found is None:
                    raise ValueError(f"{self.path} is no longer changed in {cr.ref}")
                f = found
                self._file_at = at
        self.loads += 1
        self.cr, self.file = cr, f
        # Side by side: each is one or more git / CLI processes (inside WSL about a second
        # each), one after the other they add up to most of the time to open the diff.
        (
            (missing, old_b, new_b),
            (threads, pending, texts, html),
            viewed,
        ) = await together(
            self._read_sides(cr, f), self._read_review(cr, f), self._read_viewed(cr, f)
        )
        old_text, new_text, enc = decode_pair(old_b, new_b, encoding, fallback)
        if f.status == "added" and not missing:
            old_text = ""
        if f.status == "deleted" and not missing:
            new_text = ""
        fd = f.diff()
        patch_only = missing and fd is not None and not f.binary
        expand: dict[int, tuple[int, int]] = {}
        if patch_only:
            if self.head_file is not None and self.head_file[0] == cr.head_sha:
                new_text, enc = self.head_file[1], "utf-8"  # the hunks are UTF-8 text
                expand = dict(self.expanded)
            else:  # a newer head: what was loaded belongs to another version
                self.head_file = None
                self.expanded.clear()
                if self.head_error is not None and self.head_error[0] != cr.head_sha:
                    self.head_error = None
        facts: dict[str, Any] = {
            "path": f.path,
            "oldPath": f.old_path if f.old_path and f.old_path != f.path else None,
            "status": f.status,
            "binary": f.binary,
        }
        if f.binary:
            for k, b in (("oldSize", old_b), ("newSize", new_b)):
                if b is not None:
                    facts[k] = len(b)
        computed = fd is None and not f.binary and not missing  # too large for the host
        self.data = ReviewData(cr, f, threads, pending, viewed, texts, missing, html)
        is_open = cr.is_open
        here = self.worktree_path()
        detail = self.label()
        if fd is None and not f.binary:
            detail += " — the host sends no diff for this file (too large)"
        return Loaded(
            old_text,
            new_text,
            fd if not computed else None,
            enc,
            facts,
            caps(
                comment=is_open and fd is not None,
                commentOutsideHunks=repo.comments_outside_diff,
                suggest=is_open,
                review=is_open,
                resolve=True,
                viewed=viewed is not None,
                applySuggestion=is_open,
                openInEditor=here is not None and here.exists(),
            ),
            computed=computed,
            detail=detail,
            extra=self.data,
            patch_only=patch_only,
            expand=expand,
        )


# -- threads on rows (pure) --------------------------------------------------------------------
def commented_text(t: ReviewThread) -> str | None:
    from untitled3000.services.forge.patch import commented_text as ct

    return ct(t)


def place(
    doc: DiffDocument, t: ReviewThread, head_sha: str, texts: dict[str, str | None]
) -> tuple[int | None, int | None, str]:
    """``(row, start_row, reason)`` of thread ``t`` in ``doc`` (row None: an orphan) — the
    rules of ``services.forge.patch.place_threads`` on the document's rows."""
    from untitled3000.core.diffdoc import anchor

    line = t.line if t.line is not None else t.original_line
    if not line:
        return None, None, "the comment is on the whole file"
    start_line = t.start_line if t.line is not None else t.original_start_line
    a = anchor(doc, t.side, line, t.start_side, start_line)
    if a is None:
        return None, None, "the commented line is not in this diff"
    expect = commented_text(t)
    if expect is None and t.id in texts:
        expect = texts[t.id]
        if expect is None:
            return None, None, "the commented version is not available locally"
    if expect is not None:
        if doc.rows[a.row].text != expect:
            return None, None, "the commented line is not in this diff any more"
        return a.row, a.start_row, ""
    p = t.position
    if p is not None and p.head_sha and head_sha and p.head_sha != head_sha:
        return None, None, "made on another version of the change request"
    if p is None and t.outdated:
        return None, None, "outdated"
    return a.row, a.start_row, ""


def excerpt(t: ReviewThread, texts: dict[str, str | None]) -> str:
    """An orphan's original lines: the end of GitHub's ``diff_hunk``, else GitLab's
    commented line."""
    if t.diff_hunk:
        rows = [r.removesuffix("\r") for r in t.diff_hunk.split("\n")]
        rows = [r for r in rows if r and not r.startswith(("@@", "\\"))]
        return "\n".join(rows[-EXCERPT_LINES:])
    text = texts.get(t.id)
    if text is not None:
        return ("-" if t.side == "old" else "+") + text
    return ""


def _iso(c: Comment) -> str | None:
    d = c.created
    return d.isoformat().replace("+00:00", "Z") if d is not None else None


def _row_diff_line(
    row: Row, hunks: Sequence[Hunk], outside: bool
) -> tuple[DiffLine, int | None] | None:
    """The host's diff line shown by ``row`` (+ its hunk), or for an unchanged line
    outside the hunks a context line (``outside``: GitLab); None: not commentable."""
    if row.kind == "gap":
        return None
    side = "old" if row.kind == "-" else "new"
    line = row.old if side == "old" else row.new
    if line is None:
        return None
    ref = find_diff_line(hunks, line, side)
    if ref is not None:
        return ref.line, ref.hunk
    if outside and row.old is not None and row.new is not None:
        return DiffLine(" ", row.text.encode("utf-8", "surrogateescape"), row.old, row.new), None
    return None


def comment_range(
    doc: DiffDocument, hunks: Sequence[Hunk], first: int, last: int, *, outside: bool
) -> tuple[DiffLine, DiffLine | None]:
    """The host diff lines a new comment on rows ``first..last`` is for: ``(end, start)``
    (start None: one line). Raises :class:`RangeError` (``not_in_diff`` /
    ``crosses_hunks``) when the host would refuse it."""
    a, b = sorted((first, last))
    picked: list[tuple[DiffLine, int | None]] = []
    for r in range(max(a, 0), min(b, len(doc.rows) - 1) + 1):
        dl = _row_diff_line(doc.rows[r], hunks, outside)
        if dl is not None:
            picked.append(dl)
    if not picked:
        raise RangeError(
            "not_in_diff",
            "these lines cannot be commented on"
            + ("" if outside else " (GitHub accepts the changed lines and the lines around them)"),
        )
    hunk = picked[0][1]
    if any(h != hunk for _dl, h in picked):
        raise RangeError(
            "crosses_hunks", "a multi-line comment must stay within one hunk of the diff"
        )
    start, end = picked[0][0], picked[-1][0]
    return end, (start if len(picked) > 1 else None)


def _git_lines(text: str | None) -> list[str] | None:
    """``text`` split like git does (a lone CR is no line end for it)."""
    return text.split("\n") if text is not None else None


def _new_lines(lines: list[str] | None, first: int, last: int) -> list[str]:
    if lines is None:
        return []
    return [ln.removesuffix("\r") for ln in lines[first - 1 : last]]


# -- the controller ----------------------------------------------------------------------------
class ReviewHost(Protocol):
    """What the review part needs from the window (``ui/diffview/tab.py``)."""

    def forge_run(
        self,
        coro: Coroutine[Any, Any, Any],
        on_done: Callable[[Any], None],
        on_error: Callable[[BaseException], None],
    ) -> None:
        """Run a forge coroutine on the loop; callbacks on the GUI thread."""
        ...

    def forge_changed(self, cr: ChangeRequest) -> None:
        """An operation changed ``cr`` on the host: the window's forge state reloads."""
        ...

    def open_thread(self, cr: ChangeRequest, thread: ReviewThread) -> None:
        """*Open in Review Pane* of an orphan thread."""
        ...

    def open_link(self, url: str) -> None: ...

    def buffer_text(self, path: Path) -> str | None:
        """The text of ``path``'s open editor tab (None: not open)."""
        ...

    def apply_local(
        self, path: Path, edit: LineEdit, expect: str | None, done: Callable[[str | None], None]
    ) -> None:
        """Apply ``edit`` to ``path`` in the editor (opened when needed) as one undo step;
        ``expect``: the buffer text the edit was computed for (None: the file on disk).
        ``done(error)``: None when applied."""
        ...

    def show_text(self, cr: ChangeRequest, file: ChangedFile, threads: list[ReviewThread]) -> None:
        """*Diff as Text*: the change request's text diff tab with its comments."""
        ...


class _HeadMoved(Exception):
    pass


class _Refused(ForgeException):
    """The file at the head commit cannot be shown in the diff (a message for the user)."""


class ReviewController:
    """The review side of one change request's diff tab (see the module docstring)."""

    def __init__(self, ctl: DiffController, source: ChangeRequestFile, host: ReviewHost) -> None:
        self.ctl = ctl
        self.source = source
        self.host = host
        self.noted_head = ""  # the newer head the status bar mentioned already
        self.synced_at = 0.0  # time.monotonic() when the threads were last read
        self.reloads = 0  # thread reloads finished (tests)
        self._reloading = False
        self._again = False
        self._expanding = False  # the file at the head is being fetched
        ctl.ops.update(
            {
                "comment": self._on_comment,
                "reply": self._on_reply,
                "resolve": self._on_resolve,
                "edit": self._on_edit,
                "delete": self._on_delete,
                "applySuggestion": self._on_apply,
                "review": self._on_review,
                "viewed": self._on_viewed,
                "render": self._on_render,
                "openThread": self._on_open_thread,
                "link": self._on_link,
                "action": self._on_action,
                "expandGap": self._on_expand_gap,
            }
        )
        ctl.init_extras.append(self.init_fields)
        ctl.menu_extras.append(self.menu_items)
        ctl.text_view = self.as_text

    # -- state ---------------------------------------------------------------------------------
    @property
    def data(self) -> ReviewData | None:
        """The review data of the *shown* document (its rows, ``file.hunks()`` and head
        belong together; a newer load is used once its ``init`` is sent)."""
        shown = self.ctl.loaded
        extra = shown.extra if shown is not None else None
        return extra if isinstance(extra, ReviewData) else None

    @property
    def repo(self) -> ForgeRepo:
        return self.source.repo

    def _thread(self, tid: Any) -> ReviewThread | None:
        d = self.data
        return next((t for t in d.threads if t.id == tid), None) if d is not None else None

    def _comment(self, cid: Any) -> tuple[ReviewThread, Comment] | None:
        d = self.data
        if d is None:
            return None
        for t in d.threads:
            for c in t.comments:
                if c.id == cid:
                    return t, c
        return None

    # -- what the page shows -------------------------------------------------------------------
    def init_fields(self) -> dict[str, Any]:
        d = self.data
        if d is None:
            return {}
        self.synced_at = time.monotonic()
        threads, orphans = self.wire_threads()
        out: dict[str, Any] = {
            "threads": threads,
            "orphans": orphans,
            "review": self.wire_review(),
            "viewed": self.wire_viewed(),
        }
        if d.missing:
            out["notice"] = {
                "text": f"The commits of {d.cr.ref} are not in your repository, so only the "
                "changed parts are shown.",
                "action": {"id": "fetch", "label": "Fetch Commits"},
            }
            if self.can_expand():
                out["notice"]["text"] += " The arrows on the gaps load more lines from the host."
        return out

    def wire_review(self) -> dict[str, Any] | None:
        d = self.data
        if d is None or not d.cr.is_open:
            return None
        verdicts = [v for v in VERDICTS if v != "request_changes" or self.repo.can_request_changes]
        p = d.pending
        return {
            "pending": p is not None,
            "count": p.comments_count if p is not None else 0,
            "verdicts": verdicts,
            "provider": d.cr.provider,
        }

    def wire_viewed(self) -> dict[str, Any] | None:
        d = self.data
        if d is None or d.viewed is None:
            return None
        return {"value": d.viewed, "local": self.repo.viewed_local}

    def wire_threads(self) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        d, doc = self.data, self.ctl.doc
        if d is None or doc is None:
            return [], []
        threads: list[dict[str, Any]] = []
        orphans: list[dict[str, Any]] = []
        new_lines: list[str] | None = None  # split once, for the first suggestion shown
        for t in d.threads:
            row, start, _reason = place(doc, t, d.cr.head_sha, d.texts)
            if row is not None and new_lines is None and _has_suggestions(t):
                loaded = self.ctl.loaded
                new_lines = _git_lines(loaded.new_text if loaded is not None else None)
            item = self._wire_thread(t, row, start, new_lines if row is not None else None)
            if row is None:
                item["excerpt"] = excerpt(t, d.texts)
                orphans.append(item)
            else:
                threads.append(item)
        return threads, orphans

    def _wire_thread(
        self, t: ReviewThread, row: int | None, start: int | None, new_lines: list[str] | None
    ) -> dict[str, Any]:
        d = self.data
        assert d is not None
        is_open = d.cr.is_open
        line = t.line if t.line is not None else t.original_line
        start_line = t.start_line if t.line is not None else t.original_start_line
        applicable = (
            is_open
            and row is not None
            and t.side == "new"
            and not t.outdated
            and t.line is not None
        )
        comments: list[dict[str, Any]] = []
        for c in t.comments:
            sugg: list[dict[str, Any]] = []
            for i, s in enumerate(c.suggestions):
                old: list[str] = []
                if row is not None and t.side == "new" and line is not None:
                    a, b = _suggestion_range(s, start_line, line)
                    old = _new_lines(new_lines, a, b)
                sugg.append(
                    {
                        "index": i,
                        "old": old,
                        "new": list(_suggestion_lines(s)),
                        "canApply": applicable and not s.applied,
                    }
                )
            comments.append(
                {
                    "id": c.id,
                    "author": c.author,
                    "time": _iso(c),
                    "edited": c.edited,
                    "html": d.html.get(c.body) if c.body in d.html else comment_html(c.body),
                    "body": c.body,
                    "pending": c.pending,
                    "canEdit": c.viewer_can_edit,
                    "canDelete": c.viewer_can_delete,
                    "suggestions": sugg,
                }
            )
        return {
            "id": t.id,
            "row": row,
            "startRow": start,
            "side": t.side,
            "line": line,
            "startLine": start_line,
            "outdated": t.outdated,
            "resolved": t.resolved,
            "collapsed": t.resolved,
            "canReply": t.viewer_can_reply and is_open,
            "canResolve": t.resolvable and t.viewer_can_resolve,
            "comments": comments,
        }

    def send_threads(self) -> None:
        threads, orphans = self.wire_threads()
        self.ctl.send({"op": "threads", "threads": threads, "orphans": orphans})
        self.ctl.send({"op": "review", "review": self.wire_review()})

    # -- reloading -----------------------------------------------------------------------------
    def reload_threads(self) -> None:
        """Read the threads, the pending review and the change request's head again (after
        an operation, a forge state reload); then ``threads`` + ``review``. A newer head is
        mentioned once in the status bar (*Diff: Refresh* shows it)."""
        d = self.data
        if d is None or self.ctl.closed:
            return
        if self._reloading:
            self._again = True
            return
        self._reloading = True
        repo, cr, f = self.repo, d.cr, d.file

        async def work() -> tuple[str, list[ReviewThread], PendingReview | None, dict[str, Any]]:
            fresh, (every, pending) = await together(repo.recheck(cr), repo.review_state(cr))
            threads = _of_file(every, f)
            if not fresh.is_open:
                pending = None
            texts = await repo.commented_lines(cr, threads)
            html = await _render_all(threads, d.html)
            return fresh.head_sha, threads, pending, {"texts": texts, "html": html}

        def done(res: tuple[str, list[ReviewThread], PendingReview | None, dict[str, Any]]) -> None:
            self._reloading = False
            head, threads, pending, extra = res
            cur = self.data
            if cur is not None and not self.ctl.closed:
                cur.threads, cur.pending = threads, pending
                cur.texts, cur.html = extra["texts"], extra["html"]
                self.synced_at = time.monotonic()
                self.reloads += 1
                self.send_threads()
                if head and head not in (cur.cr.head_sha, self.noted_head):
                    self.noted_head = head
                    self.ctl.host.status(
                        f"{cur.cr.ref} has new commits: this diff is older (Diff: Refresh "
                        "updates it)"
                    )
            self._next()

        def failed(exc: BaseException) -> None:
            self._reloading = False
            log.info("diff view: reloading the threads failed: %s", exc)
            self._next()

        self.host.forge_run(work(), done, failed)

    def _next(self) -> None:
        if self._again:
            self._again = False
            self.reload_threads()

    def forge_reloaded(self, last_load: float) -> None:
        """The window's forge state reloaded (``last_load``, ``time.monotonic()``): read
        the threads again when that was after the last read."""
        if last_load > self.synced_at:
            self.reload_threads()

    # -- helpers -------------------------------------------------------------------------------
    def _result(self, req: Any, ok: bool, error: str | None = None, **kw: bool) -> None:
        self.ctl._result(req, ok, error, **kw)  # pyright: ignore[reportPrivateUsage]

    def _fail(self, req: Any, text: str) -> None:
        if isinstance(req, int) and not isinstance(req, bool):
            self._result(req, False, text)
        else:
            self.ctl.host.status(text)

    def _run(
        self,
        req: Any,
        coro: Coroutine[Any, Any, Any],
        message: str | Callable[[Any], str],
        *,
        then: Callable[[Any], None] | None = None,
        reload: bool = True,
    ) -> None:
        """Run a forge operation: ``result`` + the status message, then the threads again."""
        d = self.data
        cr = d.cr if d is not None else self.source.cr

        def done(value: Any) -> None:
            self._result(req, True)
            text = message(value) if callable(message) else message
            if text:
                self.ctl.host.status(text)
            if then is not None:
                then(value)
            if reload:
                self.reload_threads()
            self.host.forge_changed(cr)

        def failed(exc: BaseException) -> None:
            if isinstance(exc, _HeadMoved):
                self._fail(req, str(exc))
                self.ctl.refresh(keep=True)
                return
            text = _short(exc)
            self._fail(req, text)
            if reload:
                self.reload_threads()

        self.host.forge_run(coro, done, failed)

    def _open_cr(self, req: Any) -> ReviewData | None:
        d = self.data
        if d is None:
            self._fail(req, "The diff is not loaded yet")
            return None
        if not d.cr.is_open:
            self._fail(req, f"{d.cr.ref} is {d.cr.state}")
            return None
        return d

    async def _review_for(self, cr: ChangeRequest, mode: Any) -> PendingReview | None:
        if mode != "review":
            return None
        return await self.repo.pending_review(cr) or await self.repo.start_review(cr)

    # -- new comments --------------------------------------------------------------------------
    def _on_comment(self, msg: dict[str, Any]) -> None:
        req = msg.get("req")
        d = self._open_cr(req)
        doc = self.ctl.doc
        if d is None or doc is None:
            return
        body = msg.get("body")
        first, last = msg.get("startRow"), msg.get("endRow")
        if not isinstance(body, str) or not body.strip():
            self._fail(req, "The comment is empty")
            return
        if not isinstance(first, int) or not isinstance(last, int):
            self._fail(req, "No lines to comment on")
            return
        try:
            end, start = comment_range(
                doc, d.file.hunks(), first, last, outside=self.repo.comments_outside_diff
            )
        except RangeError as e:
            self._fail(req, f"Cannot comment here: {e.message}")
            return
        from untitled3000.services.forge import parse_suggestions, position_from_diff

        if (end.kind == "-" or (start is not None and start.kind == "-")) and parse_suggestions(
            body
        ):
            self._fail(
                req,
                "A suggested change replaces lines of the new version — comment on added or "
                "unchanged lines for it",
            )
            return
        pos = position_from_diff(d.cr, d.file, end, start)
        cr, repo, mode = d.cr, self.repo, msg.get("mode")

        async def op() -> Any:
            fresh = await repo.recheck(cr)
            if fresh.head_sha != cr.head_sha:
                raise _HeadMoved(
                    f"{cr.ref} has new commits since this diff was loaded, so the line may not "
                    "be where it was. Nothing was posted; the diff is being updated."
                )
            review = await self._review_for(cr, mode)
            return await repo.add_comment(cr, pos, body, review=review)

        self._run(
            req, op(), "Comment added to your review" if mode == "review" else "Comment posted"
        )

    def comment_selection(self) -> None:
        """``diff.comment_selection``: the page opens its composer on the selection."""
        if not self.ctl.caps.get("comment"):
            self.ctl.host.status("Comments are not possible here")
            return
        self.ctl.send({"op": "compose"})

    # -- threads -------------------------------------------------------------------------------
    def _on_reply(self, msg: dict[str, Any]) -> None:
        req = msg.get("req")
        d = self._open_cr(req)
        if d is None:
            return
        t = self._thread(msg.get("thread"))
        body = msg.get("body")
        if t is None:
            self._fail(req, "The thread is gone (reloaded)")
            return
        if not t.viewer_can_reply:
            self._fail(req, "You cannot reply to this thread")
            return
        if not isinstance(body, str) or not body.strip():
            self._fail(req, "The reply is empty")
            return
        cr, repo, mode = d.cr, self.repo, msg.get("mode")

        async def op() -> Any:
            return await repo.reply(cr, t, body, review=await self._review_for(cr, mode))

        self._run(req, op(), "Reply added to your review" if mode == "review" else "Reply posted")

    def _on_resolve(self, msg: dict[str, Any]) -> None:
        req = msg.get("req")
        d = self.data
        t = self._thread(msg.get("thread"))
        if d is None or t is None:
            self._fail(req, "The thread is gone (reloaded)")
            return
        if not (t.resolvable and t.viewer_can_resolve):
            self._fail(req, "You cannot resolve this thread")
            return
        value = bool(msg.get("value"))
        word = "Resolved" if value else "Unresolved"
        self._run(req, self.repo.set_resolved(d.cr, t, value), f"{word} the conversation")

    def _on_edit(self, msg: dict[str, Any]) -> None:
        req = msg.get("req")
        d = self.data
        found = self._comment(msg.get("comment"))
        body = msg.get("body")
        if d is None or found is None:
            self._fail(req, "The comment is gone (reloaded)")
            return
        _t, c = found
        if not c.viewer_can_edit:
            self._fail(req, "You cannot edit this comment")
            return
        if not isinstance(body, str) or not body.strip():
            self._fail(req, "The comment is empty")
            return
        self._run(req, self.repo.edit_comment(d.cr, c, body), "Comment edited")

    def _on_delete(self, msg: dict[str, Any]) -> None:
        req = msg.get("req")
        d = self.data
        found = self._comment(msg.get("comment"))
        if d is None or found is None:
            self._fail(req, "The comment is gone (reloaded)")
            return
        _t, c = found
        if not c.viewer_can_delete:
            self._fail(req, "You cannot delete this comment")
            return
        excerpt_text = c.body.strip().replace("\n", " ")
        if len(excerpt_text) > 200:
            excerpt_text = excerpt_text[:199] + "…"
        if not self.ctl.host.confirm(f"Delete your comment?\n\n{excerpt_text}", "Delete"):
            self._result(req, False, cancelled=True)
            return
        self._run(req, self.repo.delete_comment(d.cr, c), "Comment deleted")

    def _on_open_thread(self, msg: dict[str, Any]) -> None:
        d = self.data
        t = self._thread(msg.get("thread"))
        if d is not None and t is not None:
            self.host.open_thread(d.cr, t)

    def _on_link(self, msg: dict[str, Any]) -> None:
        url = msg.get("url")
        if isinstance(url, str) and url:
            self.host.open_link(url)

    # -- suggestions ---------------------------------------------------------------------------
    def _on_apply(self, msg: dict[str, Any]) -> None:
        req = msg.get("req")
        d = self._open_cr(req)
        if d is None:
            return
        t = self._thread(msg.get("thread"))
        found = self._comment(msg.get("comment"))
        index = msg.get("index", 0)
        if t is None or found is None or found[0].id != t.id:
            self._fail(req, "The suggestion is gone (reloaded)")
            return
        c = found[1]
        if not _is_int(index) or not 0 <= index < len(c.suggestions):
            self._fail(req, "There is no such suggestion")
            return
        if t.side != "new" or t.path is None:
            self._fail(req, "Suggestions apply to lines of the new version only")
            return
        if c.suggestions[index].applied:
            self._fail(req, "The suggestion is applied already")
            return
        repo, cr = self.repo, d.cr
        path = repo.git.abspath(t.path)
        if not inside(repo.git.root, path):  # the path comes from the forge
            self._fail(req, f"{t.path} is outside the repository")
            return
        buffer = self.host.buffer_text(path)

        async def check() -> LineEdit | None:
            if not await repo.checked_out(cr):
                return None
            return await repo.suggestion_edit(cr, t, c, index=index, text=buffer)

        def checked(edit: LineEdit | None) -> None:
            if edit is None:
                self._commit_suggestion(req, d, t, c, index)
                return
            target = repo.git.abspath(edit.path)  # the edit's own file
            if target != path:  # computed against another file's buffer: not applied
                self._fail(req, f"The suggestion maps to {edit.path} — apply it there by hand")
                return
            self._apply_locally(req, target, edit, buffer, c)

        self.host.forge_run(check(), checked, lambda e: self._fail(req, _short(e)))

    def _apply_locally(
        self, req: Any, path: Path, edit: LineEdit, buffer: str | None, c: Comment
    ) -> None:
        if not edit.exact and not self.ctl.host.confirm(
            "The commented code changed since the suggestion was made (or the comment is "
            f"outdated).\n\nReplace lines {edit.start}-{edit.end} of "
            f"{rules.base_name(edit.path)} anyway?",
            "Apply",
        ):
            self._result(req, False, cancelled=True)
            return

        def done(error: str | None) -> None:
            if error:
                self._fail(req, error)
                return
            self._result(req, True)
            self.ctl.host.status(
                f"Applied {c.author}'s suggestion to {rules.base_name(edit.path)} (lines "
                f"{edit.start}-{edit.end}) — review and commit it"
            )

        self.host.apply_local(path, edit, buffer, done)

    def _commit_suggestion(
        self, req: Any, d: ReviewData, t: ReviewThread, c: Comment, index: int
    ) -> None:
        cr = d.cr
        if t.outdated or t.line is None:
            self._fail(
                req,
                "The commented code changed since the suggestion was made — check out the "
                "branch to apply it by hand",
            )
            return
        where = cr.source_branch or "the source branch"
        if cr.cross_repository and cr.source_repository:
            where = f"{cr.source_repository}:{where}"
        message = f"Apply suggestion from {c.author}" if c.author else "Apply suggestion"
        if not self.ctl.host.confirm(
            f"{cr.ref} is not checked out here, so the suggestion is committed on "
            f"{'GitLab' if cr.provider == 'gitlab' else 'GitHub'}:\n\n"
            f"Branch: {where}\nCommit message: {message}\n\n"
            "(Check out the branch to apply it in the editor instead.)",
            "Commit",
        ):
            self._result(req, False, cancelled=True)
            return

        def committed(sha: str) -> str:
            return f"Committed the suggestion to {where} ({rules.short_oid(sha)})"

        self._run(
            req,
            self.repo.commit_suggestion(cr, t, c, index, message),
            committed,
            then=lambda _sha: self.ctl.refresh(keep=True),
            reload=False,
        )

    # -- the pending review --------------------------------------------------------------------
    def _on_review(self, msg: dict[str, Any]) -> None:
        req = msg.get("req")
        d = self._open_cr(req)
        if d is None:
            return
        repo, cr = self.repo, d.cr
        action = msg.get("action")
        if action == "start":
            if d.pending is not None:
                self._fail(
                    req, f"A review is pending already ({d.pending.comments_count} comments)"
                )
                return
            self._run(req, repo.start_review(cr), "Review started")
        elif action == "submit":
            verdict = msg.get("verdict", "comment")
            body = msg.get("body") or ""
            review = self.wire_review()
            if review is None or verdict not in review["verdicts"] or not isinstance(body, str):
                self._fail(req, f"Cannot submit with {verdict!r}")
                return
            if d.pending is None and verdict != "approve" and not body.strip():
                self._fail(req, "A review without pending comments needs a text")
                return

            async def submit() -> tuple[str, ...]:
                pending = await repo.pending_review(cr)
                return await repo.submit_review(cr, pending, verdict, body)  # type: ignore[arg-type]

            word = {"approve": "Approved", "request_changes": "Requested changes on"}.get(
                str(verdict), "Reviewed"
            )

            def message(warnings: tuple[str, ...]) -> str:
                text = f"{word} {cr.ref}"
                return f"{text} — {'; '.join(warnings)}" if warnings else text

            self._run(req, submit(), message)
        elif action == "discard":
            pending = d.pending
            if pending is None:
                self._fail(req, "No pending review")
                return
            n = pending.comments_count
            if not self.ctl.host.confirm(
                f"Discard your pending review on {cr.ref} and its {n} comment(s)?", "Discard"
            ):
                self._result(req, False, cancelled=True)
                return
            self._run(req, repo.discard_review(cr, pending), "Review discarded")
        else:
            self._fail(req, f"Unknown review action {action!r}")

    def unapprove(self) -> None:
        d = self.data
        if d is None or not self.repo.can_unapprove:
            return
        self._run(None, self.repo.unapprove(d.cr), f"Approval of {d.cr.ref} revoked")

    # -- viewed --------------------------------------------------------------------------------
    def _on_viewed(self, msg: dict[str, Any]) -> None:
        self.set_viewed(bool(msg.get("value")), req=msg.get("req"))

    def toggle_viewed(self) -> None:
        """``diff.toggle_viewed``: the page shows the new state at once."""
        d = self.data
        if d is None or d.viewed is None:
            self.ctl.host.status("This diff has no Viewed mark")
            return
        value = d.viewed != "viewed"
        self.ctl.send(
            {"op": "viewed", "viewed": {"value": "viewed" if value else "unviewed",
                                        "local": self.repo.viewed_local}}
        )  # fmt: skip
        self.set_viewed(value)

    def set_viewed(self, value: bool, *, req: Any = None) -> None:
        d = self.data
        if d is None or d.viewed is None:
            self._fail(req, "This diff has no Viewed mark")
            return
        prev = d.viewed
        new: ViewedState = "viewed" if value else "unviewed"
        cr, path = d.cr, d.file.path

        def done(_r: Any) -> None:
            d.viewed = new
            self._result(req, True)
            self.ctl.send({"op": "viewed", "viewed": self.wire_viewed()})

        def failed(exc: BaseException) -> None:
            d.viewed = prev
            self._fail(req, _short(exc))
            if req is None:
                self.ctl.send({"op": "viewed", "viewed": self.wire_viewed()})

        self.host.forge_run(self.repo.set_viewed(cr, path, value), done, failed)

    # -- other page messages -------------------------------------------------------------------
    def _on_render(self, msg: dict[str, Any]) -> None:
        req, body = msg.get("req"), msg.get("body")
        if not isinstance(body, str):
            self._fail(req, "Nothing to preview")
            return

        def done(html: str) -> None:
            self.ctl.send({"op": "rendered", "req": req, "html": html})
            self._result(req, True)

        self.ctl.host.run(
            asyncio.to_thread(comment_html, body), done, lambda e: self._fail(req, _short(e))
        )

    def _on_action(self, msg: dict[str, Any]) -> None:
        req = msg.get("req")
        if msg.get("id") == "fetch":
            self.fetch(req)
        else:
            self._fail(req, f"Unknown action {msg.get('id')!r}")

    def fetch(self, req: Any = None) -> None:
        """*Fetch Commits*: the change request's head and target branch, then the diff
        again (whole texts now)."""
        d = self.data
        cr = d.cr if d is not None else self.source.cr
        self.ctl.host.status(f"Fetching the commits of {cr.ref}…")
        self.source.fetch_first = True
        self._result(req, True)
        self.ctl.refresh(keep=True)

    # -- expanding gaps ------------------------------------------------------------------------
    def can_expand(self) -> bool:
        """The shown document has gaps that *load more lines* can fill."""
        doc, loaded = self.ctl.doc, self.ctl.loaded
        return (
            loaded is not None
            and loaded.patch_only
            and doc is not None
            and any(r.kind == "gap" and r.gap_key >= 0 for r in doc.rows)
        )

    def _on_expand_gap(self, msg: dict[str, Any]) -> None:
        row = msg.get("row")
        self.expand_gap(row if _is_int(row) else None, msg.get("how"), msg.get("req"))

    def expand_at_cursor(self, how: str) -> None:
        """``diff.expand_gap`` & co.: the gap row at the cursor, else the next one below
        it, else the first."""
        doc = self.ctl.doc
        if doc is None or not self.can_expand():
            self.ctl.host.status("No gaps to load lines into")
            return
        gaps = [i for i, r in enumerate(doc.rows) if r.kind == "gap" and r.gap_key >= 0]
        at = self.ctl.cursor if self.ctl.cursor is not None else -1
        self.expand_gap(next((i for i in gaps if i >= at), gaps[0]), how)

    def expand_gap(self, row: int | None, how: Any, req: Any = None) -> None:
        """Load lines into the gap shown by ``row``: ``how`` is ``"down"`` / ``"up"`` (ten
        lines from the hunk above / below) or ``"all"``. The file at the head commit comes
        from the host once (kept by the source); every refusal answers ``req`` (or the
        status bar) with its reason."""
        d, doc, loaded = self.data, self.ctl.doc, self.ctl.loaded
        if d is None or doc is None or loaded is None or not loaded.patch_only:
            self._fail(req, "Lines can only be loaded while just the changed parts are shown")
            return
        if how not in ("down", "up", "all"):
            self._fail(req, "Nothing to load")
            return
        if row is None or not 0 <= row < len(doc.rows) or doc.rows[row].gap_key < 0:
            self._fail(req, "There is no gap to load lines into here")
            return
        if self._expanding:
            self._fail(req, "Still loading lines…")
            return
        r = doc.rows[row]
        fd = d.file.diff()
        if fd is None:
            self._fail(req, "The host sent no diff for this file")
            return
        src, key, sha, patch = self.source, r.gap_key, d.cr.head_sha, d.file.patch
        if src.head_error is not None and src.head_error[0] == sha:
            self._fail(req, src.head_error[1])
            return

        def current() -> bool:
            """The tab still shows the head and the file diff the lines were asked for."""
            now = self.data
            return now is not None and now.cr.head_sha == sha and now.file.patch == patch

        def apply(text: str) -> None:
            remaining = r.gap if r.gap >= 0 else lines_after(fd, count_lines(text))
            state = expand_step(
                src.expanded.get(key, (0, 0)),
                how,
                remaining,
                above=r.gap_above,
                below=r.gap_below,
            )
            src.expanded[key] = state
            latest = self.ctl.latest
            if latest is not None:
                self.ctl.latest = replace(latest, new_text=text, expand=dict(src.expanded))
            self._result(req, True)
            self.ctl.refresh(keep=True, reload=False)

        if src.head_file is not None and src.head_file[0] == sha:
            apply(src.head_file[1])
            return
        self._expanding = True
        self.ctl.send({"op": "busy", "text": "Loading lines…"})
        repo, cr, path, max_lines = self.repo, d.cr, d.file.path, self.ctl.max_lines()

        async def work() -> str:
            data = await repo.file_at_head(cr, path)
            if looks_binary(data):
                raise _Refused(f"{path} is a binary file")
            text = data.decode("utf-8", "replace").removeprefix("\ufeff")
            if count_lines(text) > max_lines:
                raise _Refused(
                    f"{path} has more than {max_lines} lines (setting diff.max_lines): "
                    "fetch the commits instead"
                )
            if not head_matches(text, fd):
                raise _Refused(
                    f"{path} at the head commit is not the file this diff was made from (the "
                    f"branch of {cr.ref} may have moved): Diff: Refresh loads the new diff"
                )
            return text

        def done(text: str) -> None:
            self._expanding = False
            self.ctl.send({"op": "busy", "text": None})
            if self.ctl.closed or not current():
                # another head was loaded meanwhile: these lines belong to the old one
                self._fail(req, "The change request changed meanwhile: try again")
                return
            src.head_file = (sha, text)
            apply(text)

        def failed(exc: BaseException) -> None:
            self._expanding = False
            self.ctl.send({"op": "busy", "text": None})
            text = _short(exc)
            # permanent for this head: refused for good (not a transient or fixable failure:
            # not logged in, tool missing, host error)
            if (isinstance(exc, _Refused) or type(exc) is ForgeException) and current():
                src.head_error = (sha, text)
            log.info("diff view: loading lines of %s failed: %s", path, exc)
            self._fail(req, text)

        self.host.forge_run(work(), done, failed)

    # -- menu / text ---------------------------------------------------------------------------
    def menu_items(self, rows: list[int] | None) -> list[MenuItem]:
        d = self.data
        items: list[MenuItem] = []
        if d is None:
            return items
        if self.ctl.caps.get("comment"):
            items.append(("Comment…", self.comment_selection))
        if d.viewed is not None:
            items.append(("Unmark Viewed" if d.viewed == "viewed" else "Mark as Viewed",
                          self.toggle_viewed))  # fmt: skip
        if d.missing:
            items.append(("Fetch Commits", lambda: self.fetch()))
        if self.repo.can_unapprove and d.cr.is_open:
            items.append(("Revoke My Approval", self.unapprove))
        return items

    def as_text(self) -> None:
        d = self.data
        if d is None:
            self.host.show_text(self.source.cr, self.source.file, [])
        else:
            self.host.show_text(d.cr, d.file, list(d.threads))


def inside(root: Path, path: Path) -> bool:
    """``path`` is in the repository at ``root`` (``..`` / absolute parts resolved)."""
    try:
        return path.resolve().is_relative_to(root.resolve())
    except OSError, ValueError:
        return False


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _suggestion_range(s: Suggestion, start_line: int | None, line: int) -> tuple[int, int]:
    from untitled3000.services.forge.suggestions import suggestion_range

    return suggestion_range(s, start_line, line)


def _has_suggestions(t: ReviewThread) -> bool:
    return any(c.suggestions for c in t.comments)


def _suggestion_lines(s: Suggestion) -> tuple[str, ...]:
    from untitled3000.services.forge.suggestions import suggestion_lines

    return suggestion_lines(s)


def attach(ctl: DiffController, host: ReviewHost) -> ReviewController | None:
    """The review side for ``ctl`` when its source is a change request's file."""
    src = ctl.source
    if isinstance(src, ChangeRequestFile):
        return ReviewController(ctl, src, host)
    return None


__all__ = [
    "ChangeRequestFile",
    "ReviewController",
    "ReviewData",
    "ReviewHost",
    "attach",
    "comment_html",
    "comment_range",
    "place",
]
