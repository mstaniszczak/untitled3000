"""Applying a ``WorkspaceEdit`` (rename, code action, server ``workspace/applyEdit``): the
GUI side of ``core/workspace_edit.py``. Open tabs get one undo step each, closed files
inside the project are edited on disk off the GUI thread. ``LspFeatures`` delegates here.
"""

from __future__ import annotations

import functools
import logging
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from untitled3000.core.edit_preview import build_previews, fingerprint, select
from untitled3000.core.edit_preview_session import PreviewRequest
from untitled3000.core.paths import path_key
from untitled3000.core.text_edits import WorkspaceEditPlan, plan_workspace_edit, to_replacements
from untitled3000.core.workspace_edit import (
    DECLINED,
    STALE,
    ClosedText,
    DiskEdit,
    EditRefused,
    FileTarget,
    Origin,
    RestoreReport,
    closed_unchanged,
    file_targets,
    needs_confirmation,
    prepare_disk_edits,
    read_closed_texts,
    refusal,
    restore_disk_edits,
    write_disk_edits,
)
from untitled3000.services.lsp.uris import uri_to_path
from untitled3000.ui.editor.apply_edits import apply_edits
from untitled3000.ui.lsp.edit_undo import remember

if TYPE_CHECKING:
    from untitled3000.ui.editor.view import EditorView
    from untitled3000.ui.main_frame import MainFrame

log = logging.getLogger(__name__)

Replacement = tuple[int, int, str]

#: ``(path_key, path, view)`` of every tab an applied edit changed, and the files written on
#: disk: what ``ui/lsp/edit_undo.py`` needs to undo the edit
type OnApplied = Callable[[list[tuple[str, Path, EditorView]], list[DiskEdit]], None]


def open_views(frame: MainFrame) -> dict[str, EditorView]:
    """Open files of every window, by ``path_key`` (``frame``'s tabs first)."""
    out: dict[str, EditorView] = {}
    windows = [frame, *(w for w in frame.app.windows if w is not frame)]
    for w in windows:
        if not w:
            continue
        for v in w.all_views():
            if v and v.buffer.path is not None:
                out.setdefault(path_key(v.buffer.path), v)
    return out


def trim_replacement(view: EditorView, start: int, end: int, text: str) -> Replacement:
    """Shrink a replacement to the part that really changes (formatters often replace the
    whole document) so carets, folds and markers outside it stay put."""
    old = view.GetTextRangeRaw(start, end)
    new = text.encode("utf-8")
    p = 0
    limit = min(len(old), len(new))
    while p < limit and old[p] == new[p]:
        p += 1
    s = 0
    while s < limit - p and old[len(old) - 1 - s] == new[len(new) - 1 - s]:
        s += 1
    # never split a UTF-8 character (a continuation byte at the cut means we are inside one)
    while p > 0 and p < len(new) and new[p] & 0xC0 == 0x80:
        p -= 1
    while s > 0 and new[len(new) - s] & 0xC0 == 0x80:
        s -= 1
    return start + p, end - s, new[p : len(new) - s].decode("utf-8", errors="replace")


def apply_replacements(view: EditorView, reps: Sequence[Replacement]) -> None:
    """Apply ``(start, end, text)`` byte replacements (sorted descending) as one undo step."""
    if not reps:
        return
    if len(reps) == 1:
        reps = [trim_replacement(view, *reps[0])]
    # ascending for the helper: insertions at one position end up in the order listed by
    # ``to_replacements`` (it hands them over reversed)
    apply_edits(view, reversed(reps))


class WorkspaceEdits:
    """Applies workspace edits for one window (``frame``); ``rel`` shortens a path for
    messages."""

    def __init__(self, frame: MainFrame, rel: Callable[[Path], str]) -> None:
        self.frame = frame
        self._rel = rel

    def open_views(self) -> dict[str, EditorView]:
        """Open files of every window, by ``path_key`` (this window's tab first)."""
        return open_views(self.frame)

    def apply(
        self,
        edit: Any,
        *,
        origin: Origin = "user",
        root: Path | None = None,
        snapshot: dict[str, tuple[int, int]] | None = None,
        stamps: dict[str, int | None] | None = None,
        title: str = "",
        server: str | None = None,
        rerun: Callable[[], None] | None = None,
        on_done: Callable[[bool, str | None, int], None] | None = None,
    ) -> None:
        """Apply a ``WorkspaceEdit`` as a whole or not at all (``core/workspace_edit.py``):
        open files get one undo step each, closed files inside the project ``root`` are
        edited on disk (read and written off the GUI thread, keeping their encoding and line
        endings; written files are restored when a later one fails).

        ``origin="user"``: rename / a code action the user picked — ``snapshot`` (taken when
        the request started) must still match the touched tabs. ``origin="server"``:
        ``workspace/applyEdit`` — ``stamps`` (from the manager) must match; disk writes need
        a trusted folder. Either origin: an edit of several files opens the Edit Preview pane
        (``ui/lsp/edit_preview.py``; ``on_done`` runs when the user decides, ``server``: the
        language server that asked, ``rerun``: asks it again when the preview went stale);
        one file with a ``needsConfirmation`` annotation asks in a dialog.
        ``on_done(ok, failure, files)`` runs on the GUI thread, maybe before this returns."""

        def finish(ok: bool, failure: str | None = None, files: int = 0) -> None:
            if on_done is not None:
                on_done(ok, failure, files)

        try:
            plan = plan_workspace_edit(edit)
            targets = file_targets(plan)
        except (ValueError, KeyError, TypeError, EditRefused) as e:
            finish(False, str(e))
            return
        if not targets:
            finish(True)
            return
        views = self.open_views()
        trusted = root is not None and self.frame.app.trust.is_trusted(root)
        reason = refusal(targets, views, root, origin=origin, trusted=trusted)
        if reason is not None:
            log.warning("workspace edit refused (%s): %s", origin, reason)
            finish(False, reason)
            return
        if len(targets) > 1:
            self._preview(
                plan, targets, views, origin, root, snapshot, stamps, title, server, rerun, finish
            )
            return
        if needs_confirmation(plan, targets, origin):
            from untitled3000.ui import dialogs

            names = "\n".join(f"  {self._rel(t.path)}" for t in targets[:15])
            who = f"{title}: " if title else ""
            notes = [a.label for a in plan.annotations.values() if a.needs_confirmation]
            note = f"\n\n{'; '.join(n for n in notes if n)}" if any(notes) else ""
            question = f"{who}change {len(targets)} file(s)?\n\n{names}{note}"
            if not dialogs.confirm(self.frame, question, action="Apply"):
                finish(False, DECLINED)
                return
        self._run(targets, views, root, snapshot, stamps, finish)

    def _run(
        self,
        targets: list[FileTarget],
        views: dict[str, EditorView],
        root: Path | None,
        snapshot: dict[str, tuple[int, int]] | None,
        stamps: dict[str, int | None] | None,
        finish: Callable[..., None],
        on_applied: OnApplied | None = None,
        expected: dict[str, bytes] | None = None,
    ) -> None:
        """Check freshness, then apply: tabs as one undo step each, closed files on disk.
        ``on_applied`` runs (before ``finish``) once everything is written; ``expected``:
        the digests of the closed files' bytes a preview showed (see ``prepare_disk_edits``)."""
        stale = self._stale_views(targets, views, snapshot, stamps)
        if stale is not None:
            finish(False, stale)
            return
        opened = [(t, views[t.key]) for t in targets if t.key in views]
        closed = [t for t in targets if t.key not in views]
        for t, view in opened:  # overlapping edits fail here, before anything changes
            try:
                to_replacements(view, t.batches[0])
            except ValueError as e:
                finish(False, f"{t.path.name}: {e}")
                return
        taken = {t.key: (view, view.buffer.id, view.change_counter) for t, view in opened}
        if not closed:
            failure = self._apply_to_views(opened)
            if failure is None and on_applied is not None:
                on_applied(_changed_tabs(opened, taken), [])
            finish(failure is None, failure, len(targets))
            return
        if root is None:  # refusal() keeps closed files inside a root
            finish(False, "files that are not open are edited only inside a project")
            return
        self._edit_closed_files(
            closed, root, opened, taken, finish, len(targets), on_applied, expected
        )

    # -- the preview of an edit of several files --------------------------------------------
    def _preview(
        self,
        plan: WorkspaceEditPlan,
        targets: list[FileTarget],
        views: dict[str, EditorView],
        origin: Origin,
        root: Path | None,
        snapshot: dict[str, tuple[int, int]] | None,
        stamps: dict[str, int | None] | None,
        title: str,
        server: str | None,
        rerun: Callable[[], None] | None,
        finish: Callable[..., None],
    ) -> None:
        """Read the texts (closed files off the GUI thread), build the previews off it too,
        then show them in the Edit Preview pane; Apply / Cancel come back through the
        request's callbacks."""
        import asyncio

        from untitled3000.core.async_bridge import run_async

        stale = self._stale_views(targets, views, snapshot, stamps)
        if stale is not None:
            finish(False, stale)
            return
        app = self.frame.app
        project = self.frame.project_root  # the preview is dropped if this changes meanwhile
        fallback = str(app.settings.get("files.fallback_encoding", "system"))
        # open tabs: their text and the (buffer id, change counter) it belongs to
        tabs = {
            t.key: (views[t.key], views[t.key].buffer.id, views[t.key].change_counter)
            for t in targets
            if t.key in views
        }
        tab_texts = {key: view.GetText() for key, (view, _bid, _n) in tabs.items()}
        closed = [t for t in targets if t.key not in views]
        if closed and root is None:  # refusal() keeps closed files inside a root
            finish(False, "files that are not open are edited only inside a project")
            return

        def work() -> tuple[list[Any], dict[str, ClosedText]]:
            snaps: dict[str, ClosedText] = {}
            if closed and root is not None:
                snaps = read_closed_texts(closed, root, fallback_encoding=fallback)
            texts = dict(tab_texts)
            texts.update({k: s.text for k, s in snaps.items()})
            return build_previews(targets, texts), snaps

        async def build() -> tuple[list[Any], dict[str, ClosedText]]:
            return await asyncio.get_running_loop().run_in_executor(None, work)

        def failed(exc: BaseException) -> None:
            if isinstance(exc, EditRefused):
                finish(False, str(exc))
            else:
                log.error("edit preview failed", exc_info=exc)
                finish(False, str(exc) or type(exc).__name__)

        def built(result: tuple[list[Any], dict[str, ClosedText]]) -> None:
            if not self.frame:
                finish(False, "the window was closed")
                return
            if any(
                not view or (view.buffer.id, view.change_counter) != (bid, n)
                for view, bid, n in tabs.values()
            ):  # typed in a tab while the previews were built
                finish(False, STALE)
                return
            if self.frame.project_root != project:
                finish(False, DECLINED)
                return
            previews, snaps = result
            notes = tuple(
                a.label for a in plan.annotations.values() if a.needs_confirmation and a.label
            )
            request = PreviewRequest(
                title=title,
                plan=plan,
                targets=tuple(targets),
                previews=tuple(previews),
                root=root,
                origin=origin,
                apply=lambda keys: self._apply_preview(
                    request, keys, tabs, snaps, root, snapshot, stamps, finish
                ),
                cancel=lambda reason: finish(False, reason),
                rerun=rerun,
                server=server,
                notes=notes,
                project=project,
            )
            self.frame.edit_preview.show(request)

        run_async(app.runtime, app.dispatcher, build(), on_done=built, on_error=failed)

    def _apply_preview(
        self,
        request: PreviewRequest,
        keys: frozenset[str],
        tabs: dict[str, tuple[EditorView, int, int]],
        snaps: dict[str, ClosedText],
        root: Path | None,
        snapshot: dict[str, tuple[int, int]] | None,
        stamps: dict[str, int | None] | None,
        finish: Callable[..., None],
    ) -> None:
        """Apply the checked files of ``request``: first prove that nothing it was built
        from changed (tabs: buffer id + change counter, or the text of a file opened since;
        closed files: size + mtime, else the hash of their bytes — read off the GUI thread);
        a stale file changes nothing and is named in the pane."""
        import asyncio

        from untitled3000.core.async_bridge import run_async

        pane = self.frame.edit_preview
        try:
            targets = file_targets(select(request.plan, keys))
        except EditRefused as e:
            pane.dismiss(request)
            finish(False, str(e))
            return
        views = self.open_views()
        stale = self._preview_stale_tab(request, targets, views, tabs)
        if stale is not None:
            pane.mark_stale(request, stale)
            return
        trusted = root is not None and self.frame.app.trust.is_trusted(root)
        reason = refusal(targets, views, root, origin=request.origin, trusted=trusted)
        if reason is not None:
            pane.dismiss(request)
            finish(False, reason)
            return
        checks = [(t, snaps[t.key]) for t in targets if t.key not in views and t.key in snaps]
        app = self.frame.app

        left_out = len(request.previews) - len(targets)
        digests = {k: s.digest for k, s in snaps.items()}

        def done(ok: bool, failure: str | None = None, files: int = 0) -> None:
            if (
                not ok
                and failure is not None
                and failure.endswith(STALE)
                and pane.is_current(request)
            ):  # nothing was written: the pane names the file and offers Refresh
                pane.mark_stale(request, failure)
                return
            pane.dismiss(request)
            if ok and left_out and request.origin == "server":
                # the server asked for all of it: it must not think it got it
                plural = "file" if left_out == 1 else "files"
                finish(False, f"partially applied: the user left out {left_out} {plural}", files)
                return
            finish(ok, failure, files)

        def proceed() -> None:
            views_now = self.open_views()  # typing may have gone on during the disk check
            stale_tab = self._preview_stale_tab(request, targets, views_now, tabs)
            if stale_tab is not None:
                pane.mark_stale(request, stale_tab)
                return
            if self.frame.project_root != request.project:  # switched while we checked
                pane.dismiss(request)
                finish(False, DECLINED)
                return
            request.committed = True  # past the point of no return: no more Cancel
            self._run(
                targets,
                views_now,
                root,
                snapshot,
                stamps,
                done,
                on_applied=lambda tabs, disk: _remember(
                    self.frame, request.title, len(targets), tabs, disk, request.project
                ),
                expected=digests,
            )

        if not checks:
            proceed()
            return

        async def check() -> list[str]:
            def read() -> list[str]:
                return [t.path.name for t, snap in checks if not closed_unchanged(snap)]

            return await asyncio.get_running_loop().run_in_executor(None, read)

        def checked(changed: list[str]) -> None:
            if not self.frame or not pane.is_current(request):
                return
            if changed:
                pane.mark_stale(request, f"{changed[0]}: {STALE}")
            else:
                proceed()

        def failed(exc: BaseException) -> None:
            log.error("edit preview check failed", exc_info=exc)
            if self.frame and pane.is_current(request):
                pane.mark_stale(request, str(exc) or type(exc).__name__)

        run_async(app.runtime, app.dispatcher, check(), on_done=checked, on_error=failed)

    def _preview_stale_tab(
        self,
        request: PreviewRequest,
        targets: Sequence[FileTarget],
        views: dict[str, EditorView],
        tabs: dict[str, tuple[EditorView, int, int]],
    ) -> str | None:
        """The first tab (or file that is a tab now) that differs from what the preview was
        built from."""
        by_key = {p.key: p for p in request.previews}
        for t in targets:
            view = views.get(t.key)
            was = tabs.get(t.key)
            if was is not None:
                same = (
                    view is not None
                    and bool(view)
                    and (view.buffer.id, view.change_counter) == (was[1], was[2])
                )
            elif view is not None:  # opened since: its text must be the one that was read
                same = fingerprint(view.GetText()) == by_key[t.key].fingerprint
            else:
                continue  # closed then and now: checked against the disk
            if not same:
                return f"{t.path.name}: {STALE}"
        return None

    def _stale_views(
        self,
        targets: Sequence[FileTarget],
        views: dict[str, EditorView],
        snapshot: dict[str, tuple[int, int]] | None,
        stamps: dict[str, int | None] | None,
    ) -> str | None:
        """Why the touched tabs no longer hold the text the edit was computed for."""
        stamp_of = {}
        for uri, stamp in (stamps or {}).items():
            path = uri_to_path(uri)
            if path is not None:
                stamp_of[path_key(path)] = stamp
        for t in targets:
            view = views.get(t.key)
            if view is None:
                continue
            if snapshot is not None and t.key in snapshot:
                fresh = snapshot[t.key] == (view.buffer.id, view.change_counter)
            elif stamps is not None and t.key in stamp_of:
                stamp = stamp_of[t.key]
                fresh = stamp is None or stamp == view.change_counter
            else:  # not open when asked: the server meant the file on disk
                fresh = not view.IsModified()
            if not fresh:
                return f"{t.path.name}: {STALE}"
        return None

    def _apply_to_views(self, opened: Sequence[tuple[FileTarget, EditorView]]) -> str | None:
        """Each tab's edits as one undo step; on a failure every tab is undone again."""
        applied: list[EditorView] = []
        for t, view in opened:
            before = view.change_counter
            try:
                with view.undo_group():
                    for batch in t.batches:
                        apply_replacements(view, to_replacements(view, batch))
            except ValueError as e:
                if view.change_counter != before:
                    view.Undo()
                for v in reversed(applied):
                    v.Undo()
                return f"{t.path.name}: {e}"
            if view.change_counter != before:
                applied.append(view)
        return None

    def _edit_closed_files(
        self,
        closed: list[FileTarget],
        root: Path,
        opened: list[tuple[FileTarget, EditorView]],
        taken: dict[str, tuple[EditorView, int, int]],
        finish: Callable[..., None],
        files: int,
        on_applied: OnApplied | None = None,
        expected: dict[str, bytes] | None = None,
    ) -> None:
        """Read and edit the closed files off the GUI thread, then (still fresh) write them,
        then the tabs; a tab that changed meanwhile puts the files back."""
        import asyncio

        from untitled3000.core.async_bridge import run_async

        app = self.frame.app
        fallback = str(app.settings.get("files.fallback_encoding", "system"))
        CLOSED = "the window was closed"

        def still_fresh() -> bool:
            return all(
                bool(v) and (v.buffer.id, v.change_counter) == (bid, n)
                for v, bid, n in taken.values()
            )

        async def prepare() -> list[DiskEdit]:
            loop = asyncio.get_running_loop()
            return await loop.run_in_executor(
                None,
                functools.partial(
                    prepare_disk_edits,
                    closed,
                    root,
                    fallback_encoding=fallback,
                    expected=expected,
                ),
            )

        async def write(disk: list[DiskEdit]) -> None:
            await asyncio.get_running_loop().run_in_executor(None, write_disk_edits, disk)

        async def restore(disk: list[DiskEdit]) -> RestoreReport:
            return await asyncio.get_running_loop().run_in_executor(None, restore_disk_edits, disk)

        def failed(exc: BaseException) -> None:
            if isinstance(exc, EditRefused):
                finish(False, str(exc))
            else:
                log.error("workspace edit failed", exc_info=exc)
                finish(False, str(exc) or type(exc).__name__)

        def prepared(disk: list[DiskEdit]) -> None:
            if not self.frame:
                finish(False, CLOSED)
                return
            if not still_fresh():
                finish(False, STALE)
                return

            def written(_: None) -> None:
                if not self.frame:
                    failure = CLOSED
                elif not still_fresh():
                    failure = STALE
                else:
                    failure = self._apply_to_views(opened)
                if failure is None:
                    if on_applied is not None:
                        on_applied(_changed_tabs(opened, taken), disk)
                    finish(True, None, files)
                    return

                def restored(report: RestoreReport) -> None:
                    extra = f"; {report.describe()}" if report else ""
                    finish(False, failure + extra)

                run_async(
                    app.runtime, app.dispatcher, restore(disk), on_done=restored, on_error=failed
                )

            run_async(app.runtime, app.dispatcher, write(disk), on_done=written, on_error=failed)

        run_async(app.runtime, app.dispatcher, prepare(), on_done=prepared, on_error=failed)


def _remember(
    frame: MainFrame,
    title: str,
    files: int,
    tabs: list[tuple[str, Path, EditorView]],
    disk: list[DiskEdit],
    project: Path | None,
) -> None:
    remember(frame, title, files, tabs, disk, project)


def _changed_tabs(
    opened: Sequence[tuple[FileTarget, EditorView]],
    taken: dict[str, tuple[EditorView, int, int]],
) -> list[tuple[str, Path, EditorView]]:
    """The tabs the edit really changed (a tab whose text stayed the same has no undo step)."""
    return [(t.key, t.path, v) for t, v in opened if v.change_counter != taken[t.key][2]]
