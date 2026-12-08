"""The reviewed-state provider (order 10 of ``docs/dev/review-assist.md``): every hunk of a
diff gets its content key, whether the user marked it reviewed, and the action *Mark
reviewed* / *Mark unreviewed*. The marks live in :class:`~.state_store.ReviewService`.

No wx. ``annotate`` / ``on_action`` run on the async loop; the commands call
:func:`set_hunks` (what ``on_action`` calls too) on the GUI thread.
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from untitled3000.core.diffdoc import line_text
from untitled3000.core.gitdiff import FileDiff
from untitled3000.core.review.annotations import DiffFacts, HunkAction, HunkAnnotation, HunkFacts
from untitled3000.core.textfile import decode_bytes
from untitled3000.services.review.state_store import ReviewService

PROVIDER_ID = "reviewed"
MARK = "mark"
UNMARK = "unmark"
MARK_ACTION = HunkAction(MARK, "Mark reviewed", "Mark this hunk as reviewed")
UNMARK_ACTION = HunkAction(UNMARK, "Mark unreviewed", "Mark this hunk as not reviewed again")


def hunk_keys(service: ReviewService, facts: DiffFacts) -> tuple[str, list[str | None]]:
    """``(project id, one content key per hunk)`` of ``facts``; ``None`` for a hunk that
    changes no line (nothing to review)."""
    project, rel = service.locate(facts.worktree, facts.path)
    keys: list[str | None] = [
        service.key_of(rel, h.removed, h.added) if h.removed or h.added else None
        for h in facts.hunks
    ]
    return project, keys


def set_hunks(
    service: ReviewService, facts: DiffFacts, hunks: Sequence[HunkFacts], value: bool
) -> int:
    """Mark / unmark ``hunks`` of the diff ``facts`` (the state must be loaded): how many
    changed. The one function behind the page's action buttons and the ``review.*``
    commands."""
    _project, rel = service.locate(facts.worktree, facts.path)
    keys = [service.key_of(rel, h.removed, h.added) for h in hunks if h.removed or h.added]
    return set_keys(service, facts, keys, value)


def set_keys(service: ReviewService, facts: DiffFacts, keys: Sequence[str], value: bool) -> int:
    """Mark / unmark hunks of the diff ``facts`` by their content ``keys`` (what the
    provider returned): how many changed. No hashing — cheap on the GUI thread."""
    project, rel = service.locate(facts.worktree, facts.path)
    return service.set_reviewed(project, rel, keys, value)


class ReviewedProvider:
    """``AnnotationProvider`` + ``ActionProvider`` of the reviewed state."""

    def __init__(self, service: ReviewService) -> None:
        self.service = service

    @property
    def id(self) -> str:
        return PROVIDER_ID

    async def annotate(self, facts: DiffFacts) -> Sequence[HunkAnnotation]:
        if not facts.hunks:
            return []
        project, keys = hunk_keys(self.service, facts)
        await self.service.state(project)
        real = [k for k in keys if k is not None]
        marked = dict(zip(real, self.service.marked(project, real), strict=True))
        out: list[HunkAnnotation] = []
        for h, key in zip(facts.hunks, keys, strict=True):
            if key is None:
                continue
            done = marked[key]
            out.append(
                HunkAnnotation(
                    h.index,
                    key=key,
                    reviewed=done,
                    actions=(UNMARK_ACTION if done else MARK_ACTION,),
                )
            )
        return out

    async def on_action(
        self, action: str, hunk: HunkFacts, key: str | None, facts: DiffFacts
    ) -> str | None:
        if action not in (MARK, UNMARK):
            raise ValueError("Unknown action")
        project, _keys = hunk_keys(self.service, facts)
        await self.service.state(project)
        value = action == MARK
        set_hunks(self.service, facts, [hunk], value)
        return "Hunk marked reviewed" if value else "Hunk marked unreviewed"


#: a staged diff with more changed bytes than this is not checked (the commit warning)
MAX_STAGED_BYTES = 5 * 1024 * 1024


def too_large(diffs: Sequence[FileDiff], max_bytes: int = MAX_STAGED_BYTES) -> bool:
    """``diffs`` carry more line bytes than ``max_bytes``: not worth hashing."""
    return sum(len(ln.content) for fd in diffs for h in fd.hunks for ln in h.lines) > max_bytes


@dataclass(frozen=True, slots=True)
class FileKeys:
    """The content keys of one file's hunks, in the diff's order: ``None`` for a hunk that
    changes no line. ``project`` is the review project the file belongs to."""

    path: str
    project: str
    keys: tuple[str | None, ...]


async def diff_hunk_keys(
    service: ReviewService,
    diffs: Sequence[FileDiff],
    repo_root: Path,
    *,
    read: Callable[[str], Awaitable[bytes | None]] | None = None,
    fallback: str = "system",
    cancel: threading.Event | None = None,
) -> list[FileKeys]:
    """The content keys of the hunks of git's parsed diffs ``diffs`` (repository at
    ``repo_root``) — the one implementation behind the commit warning and the editor's
    marks. They are the keys the diff tab gives the same hunks: same project-relative path
    and the same decoding of the lines. A file with non-ASCII changed lines is decoded with
    the encoding the diff tab would detect for it: ``read(path)`` gives the bytes of the
    file's new side (the index, the working file); ``fallback`` is
    ``files.fallback_encoding``. Binary files are left out. Hashing runs on a worker thread
    that stops when ``cancel`` is set (the files done so far are returned)."""
    encodings: dict[str, str] = {}
    for fd in diffs:
        if fd.binary or read is None:
            continue
        if any(not ln.content.isascii() for h in fd.hunks for ln in h.lines if ln.kind != " "):
            data = await read(fd.path)
            encodings[fd.path] = decode_bytes(data, fallback)[1] if data else "utf-8"

    def keys_of() -> list[FileKeys]:
        out: list[FileKeys] = []
        for fd in diffs:
            if cancel is not None and cancel.is_set():
                break
            if fd.binary:
                continue
            enc = encodings.get(fd.path, "utf-8")
            project, rel = service.locate(repo_root.joinpath(*fd.path.split("/")), fd.path)
            keys: list[str | None] = []
            for h in fd.hunks:
                removed = [line_text(ln, enc) for ln in h.lines if ln.kind == "-"]
                added = [line_text(ln, enc) for ln in h.lines if ln.kind == "+"]
                keys.append(service.key_of(rel, removed, added) if removed or added else None)
            out.append(FileKeys(fd.path, project, tuple(keys)))
        return out

    return await asyncio.to_thread(keys_of)


def unmarked_indices(service: ReviewService, f: FileKeys) -> list[int]:
    """The indices of the hunks of ``f`` not marked reviewed (the project's state must be
    loaded). Set lookups only: no git, no hashing — cheap enough for the GUI thread."""
    real = [k for k in f.keys if k is not None]
    marked = iter(service.marked(f.project, real))
    return [i for i, k in enumerate(f.keys) if k is not None and not next(marked)]


async def file_hunk_keys(
    service: ReviewService,
    fd: FileDiff,
    repo_root: Path,
    *,
    read: Callable[[str], Awaitable[bytes | None]] | None = None,
    fallback: str = "system",
    cancel: threading.Event | None = None,
    max_bytes: int = MAX_STAGED_BYTES,
) -> FileKeys | None:
    """The keys of one file's hunks (see :func:`diff_hunk_keys`); None: the diff is too
    large to check, or there is nothing to key (binary, no hunk, cancelled)."""
    if fd.binary or not fd.hunks or too_large([fd], max_bytes):
        return None
    files = await diff_hunk_keys(
        service, [fd], repo_root, read=read, fallback=fallback, cancel=cancel
    )
    return files[0] if files else None


async def unreviewed_hunks(
    service: ReviewService,
    fd: FileDiff,
    repo_root: Path,
    *,
    read: Callable[[str], Awaitable[bytes | None]] | None = None,
    fallback: str = "system",
    cancel: threading.Event | None = None,
    max_bytes: int = MAX_STAGED_BYTES,
) -> list[int] | None:
    """The indices (into ``fd.hunks``) of the hunks of one file's diff that are not marked
    reviewed. None: the diff is too large to check. The project's state is loaded off the
    GUI thread."""
    if fd.binary or not fd.hunks:
        return []
    if too_large([fd], max_bytes):
        return None
    f = await file_hunk_keys(
        service, fd, repo_root, read=read, fallback=fallback, cancel=cancel, max_bytes=max_bytes
    )
    if f is None:  # cancelled
        return []
    await service.state(f.project)
    return unmarked_indices(service, f)


async def unreviewed_staged(
    service: ReviewService,
    diffs: Sequence[FileDiff],
    repo_root: Path,
    *,
    read_index: Callable[[str], Awaitable[bytes | None]] | None = None,
    fallback: str = "system",
    cancel: threading.Event | None = None,
    max_bytes: int = MAX_STAGED_BYTES,
) -> tuple[int, int] | None:
    """``(unreviewed, total)`` hunks of the staged diff ``diffs`` (``git diff --cached`` of
    the repository at ``repo_root``), for the commit warning; None when the diff is bigger
    than ``max_bytes`` (too large to check).

    The keys are the ones the diff tab gives the same hunks: same hunks, same project-relative
    path and the same decoding of the lines — a file with non-ASCII changed lines is decoded
    with the encoding the diff tab would detect for it (``read_index(path)`` gives the staged
    file's bytes; ``fallback`` is ``files.fallback_encoding``). Hashing runs on a worker
    thread that stops when ``cancel`` is set; a project's state is loaded off the GUI
    thread."""
    if too_large(diffs, max_bytes):
        return None
    files = await diff_hunk_keys(
        service, diffs, repo_root, read=read_index, fallback=fallback, cancel=cancel
    )
    by_project: dict[str, list[str]] = {}
    for f in files:
        by_project.setdefault(f.project, []).extend(k for k in f.keys if k is not None)
    unreviewed = total = 0
    for project, keys in by_project.items():
        await service.state(project)
        done, count = service.counts(project, keys)
        unreviewed += count - done
        total += count
    return unreviewed, total
