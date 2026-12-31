"""Sync plan: which local files to upload to a MicroPython board (and which to delete there).

The plan is computed from two listings (pure :func:`make_plan`):

* local files under the sync root (:func:`scan_local`: honours the project's ignore rules
  — built-in names, project ``exclude``, ``.gitignore`` — plus ``micropython.sync_exclude``),
* board files under the device root (size, and a SHA-256 computed *on the board* for the
  files whose sizes match; boards without ``hashlib`` compare sizes only and the plan says
  so: ``compare == "size"``, reason :data:`SAME_SIZE_UNVERIFIED`).

Board files that the same rules exclude are never deleted. Deleting board files that are
missing locally happens only with ``delete_remote=True``.

Relative paths use ``/`` and are relative to the sync root / device root.
"""

from __future__ import annotations

import hashlib
import os
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from untitled3000.core import mpy_paths
from untitled3000.core.ignore import IgnoreRules
from untitled3000.core.mpy_budget import FlashEstimate, FlashFacts, estimate_flash
from untitled3000.core.mpy_secret_scan import SecretHit
from untitled3000.core.paths import human_size as _human_size

type SyncAction = Literal["upload", "unchanged", "delete", "keep", "conflict"]
type CompareMode = Literal["sha256", "size"]

NEW = "new"
SIZE_DIFFERS = "size differs"
CONTENT_DIFFERS = "content differs"
SAME_CONTENT = "same content"
SAME_SIZE_UNVERIFIED = "same size (not verified: the board has no hashlib)"
FORCED = "forced"
ONLY_ON_DEVICE = "only on the board"
MISSING_LOCALLY = "missing locally"
STALE_SOURCE = "replaced by the compiled {}"
DIR_ON_DEVICE = "a directory with this name exists on the board"
FILE_ON_DEVICE = "a file with this name exists on the board (needed as a directory)"


@dataclass(frozen=True, slots=True)
class LocalFile:
    rel: str
    path: Path
    size: int
    source: str | None = None  # the ``.py`` this compiled ``.mpy`` was made from
    # a file built in memory at sync (the board secrets): its content (never shown by repr)
    # and the plan's label, e.g. "generated, 2 values"; ``path`` is not a real file then
    data: bytes | None = field(default=None, repr=False)
    generated: str = ""


@dataclass(frozen=True, slots=True)
class GeneratedFile:
    """A board file built in memory at sync (``rel`` relative to the sync root / device
    root): the board secrets file. ``label`` is what the plan shows next to the name."""

    rel: str
    data: bytes = field(repr=False)
    label: str


@dataclass(frozen=True, slots=True)
class SecretFile:
    """A local ``.py`` file with string literals that look like passwords."""

    rel: str
    path: Path
    hits: tuple[SecretHit, ...]


@dataclass(frozen=True, slots=True)
class CompileProblem:
    """A source file mpy-cross refused (``line`` is 1-based)."""

    rel: str
    path: Path
    line: int | None
    message: str
    end_col: int = 0  # UTF-8 byte width of that source line (the squiggle's end)

    def reason(self) -> str:
        where = f"line {self.line}: " if self.line else ""
        return f"compile error, {where}{self.message}"


@dataclass(frozen=True, slots=True)
class RemoteFile:
    rel: str
    size: int


@dataclass(frozen=True, slots=True)
class SyncItem:
    rel: str
    action: SyncAction
    reason: str
    local_path: Path | None
    device_path: str
    size: int  # local size for uploads, board size otherwise
    old_size: int | None = None  # size on the board before an upload replaces it
    source: str | None = None  # the ``.py`` a compiled ``.mpy`` comes from (plan: ``x.py → x.mpy``)
    replaced_by: str | None = (
        None  # a stale ``x.py``: the ``x.mpy`` that must be on the board first
    )
    data: bytes | None = field(default=None, repr=False)  # generated content (see LocalFile)
    generated: str = ""  # non-empty: built at sync, not a local file (plan: ``rel (label)``)


@dataclass(frozen=True, slots=True)
class SyncPlan:
    local_root: Path
    device_root: str
    items: tuple[SyncItem, ...]
    mkdirs: tuple[str, ...] = ()  # board directories to create, parents first
    compare: CompareMode = "sha256"
    excluded_remote: tuple[str, ...] = ()  # board files the exclude rules protect
    budget: FlashFacts | None = None  # the board's file system (None = unknown)
    problems: tuple[CompileProblem, ...] = ()  # sources mpy-cross refused (listed as conflicts)
    notes: tuple[str, ...] = ()  # lines the plan shows as they are (never a secret value)
    secret_files: tuple[SecretFile, ...] = ()  # sources that look like they hold a password

    def _with(self, action: SyncAction) -> tuple[SyncItem, ...]:
        return tuple(i for i in self.items if i.action == action)

    @property
    def uploads(self) -> tuple[SyncItem, ...]:
        return self._with("upload")

    @property
    def deletes(self) -> tuple[SyncItem, ...]:
        return self._with("delete")

    @property
    def unchanged(self) -> tuple[SyncItem, ...]:
        return self._with("unchanged")

    @property
    def kept(self) -> tuple[SyncItem, ...]:
        return self._with("keep")

    @property
    def conflicts(self) -> tuple[SyncItem, ...]:
        return self._with("conflict")

    @property
    def upload_bytes(self) -> int:
        return sum(i.size for i in self.uploads)

    @property
    def is_noop(self) -> bool:
        """Nothing to upload or delete."""
        return not self.uploads and not self.deletes

    def flash_estimate(self) -> FlashEstimate | None:
        """The board's file-system use after this plan (``None`` when the board did not
        report its size). Follows the items, so a filtered plan gets its own figure."""
        if self.budget is None:
            return None
        return estimate_flash(
            [(i.size, i.old_size) for i in self.uploads],
            [i.size for i in self.deletes],
            new_dirs=len(self.mkdirs),
            board=self.budget,
        )

    def summary(self) -> str:
        """``2 to upload (1.4 KB), 1 to delete, 5 unchanged, 1 only on the board``."""
        parts = []
        if self.uploads:
            parts.append(f"{len(self.uploads)} to upload ({human_size(self.upload_bytes)})")
        if self.deletes:
            parts.append(f"{len(self.deletes)} to delete")
        if self.unchanged:
            parts.append(f"{len(self.unchanged)} unchanged")
        if self.kept:
            parts.append(f"{len(self.kept)} only on the board")
        if self.conflicts:
            parts.append(f"{len(self.conflicts)} conflicts")
        if not parts:
            return "nothing to sync"
        text = ", ".join(parts)
        if self.compare == "size":
            text += " (compared by size only)"
        return text


def human_size(n: int) -> str:
    return _human_size(n, binary=True)


def make_rules(
    root: str | os.PathLike[str],
    excludes: Sequence[str] = (),
    *,
    use_ignore_files: bool = True,
) -> IgnoreRules:
    """Ignore rules for the sync root: built-ins + ``excludes`` (project ``exclude`` and
    ``micropython.sync_exclude``, gitignore syntax) + ``.gitignore`` files."""
    return IgnoreRules(root, excludes, use_ignore_files=use_ignore_files)


def scan_local(
    root: str | os.PathLike[str], rules: IgnoreRules | None = None
) -> dict[str, LocalFile]:
    """Files under ``root`` not ignored by ``rules`` (blocking: run in a worker thread).
    Symlinked directories are not followed."""
    base = Path(root)
    out: dict[str, LocalFile] = {}
    stack: list[tuple[str, str]] = [(os.fspath(base), "")]
    while stack:
        abs_dir, rel_dir = stack.pop()
        try:
            it = os.scandir(abs_dir)
        except OSError:
            continue
        with it:
            for e in it:
                try:
                    is_dir = e.is_dir(follow_symlinks=False)
                    is_file = not is_dir and e.is_file()
                except OSError:
                    continue
                if not is_dir and not is_file:
                    continue
                if rules is not None and rules.is_ignored_entry(rel_dir, e.name, is_dir):
                    continue
                rel = f"{rel_dir}/{e.name}" if rel_dir else e.name
                if is_dir:
                    stack.append((e.path, rel))
                    continue
                try:
                    size = e.stat().st_size
                except OSError:
                    continue
                out[rel] = LocalFile(rel, Path(e.path), size)
    return dict(sorted(out.items()))


def sha256_file(path: str | os.PathLike[str]) -> bytes:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(1 << 16):
            h.update(chunk)
    return h.digest()


def files_to_hash(local: Mapping[str, LocalFile], remote: Mapping[str, RemoteFile]) -> list[str]:
    """Paths present on both sides with equal sizes — the only ones worth hashing."""
    return sorted(r for r, lf in local.items() if (rf := remote.get(r)) and rf.size == lf.size)


def make_plan(
    local: Mapping[str, LocalFile],
    remote: Mapping[str, RemoteFile],
    *,
    local_root: str | os.PathLike[str],
    device_root: str = "/",
    remote_dirs: Collection[str] = (),
    local_hashes: Mapping[str, bytes] | None = None,
    remote_hashes: Mapping[str, bytes | None] | None = None,
    delete_remote: bool = False,
    is_excluded: Callable[[str], bool] | None = None,
    force: bool = False,
    root_exists: bool = True,
    budget: FlashFacts | None = None,
    superseded: Mapping[str, str] | None = None,
    blocked: Mapping[str, str] | None = None,
    problems: Sequence[CompileProblem] = (),
    notes: Sequence[str] = (),
    secret_files: Sequence[SecretFile] = (),
) -> SyncPlan:
    """Compare the listings.

    ``remote_dirs``: board directories (relative to ``device_root``) that exist.
    ``remote_hashes``: SHA-256 of board files (None = the board cannot hash → compare by
    size). ``local_hashes`` may be partial; missing ones are computed from the files.
    ``is_excluded(rel)``: board files to leave alone (never deleted, not listed).
    ``force``: upload every local file. ``root_exists``: False when ``device_root`` itself
    is missing on the board (it is then created first).
    ``superseded``: ``x.py`` -> ``x.mpy`` for sources that were compiled: the stale ``x.py``
    on the board is deleted (the interpreter would import it instead of the ``.mpy``).
    ``blocked``: local rel -> reason; such files are listed as conflicts and never uploaded.
    """
    compare: CompareMode = "size" if remote_hashes is None else "sha256"
    hashes = dict(local_hashes or {})
    root_dir = mpy_paths.normpath(device_root)
    dirs = set(remote_dirs)
    items: list[SyncItem] = []
    for rel, lf in local.items():
        dev = mpy_paths.join(root_dir, rel)
        rf = remote.get(rel)
        if blocked and rel in blocked and lf.data is None:
            items.append(SyncItem(rel, "conflict", blocked[rel], lf.path, dev, lf.size))
            continue
        path = None if lf.data is not None else lf.path  # a generated file is no local file
        if rel in dirs:
            items.append(
                SyncItem(
                    rel,
                    "conflict",
                    DIR_ON_DEVICE,
                    path,
                    dev,
                    lf.size,
                    source=lf.source,
                    generated=lf.generated,
                )
            )
            continue
        blocker = next((p for p in _parents(rel) if p in remote), None)
        if blocker is not None:
            items.append(
                SyncItem(
                    rel,
                    "conflict",
                    FILE_ON_DEVICE,
                    path,
                    dev,
                    lf.size,
                    source=lf.source,
                    generated=lf.generated,
                )
            )
            continue
        if lf.data is not None:
            items.append(_generated_item(lf, dev, rf, force, remote_hashes, hashes))
            continue
        if rf is None:
            items.append(SyncItem(rel, "upload", NEW, lf.path, dev, lf.size, source=lf.source))
        elif force:
            items.append(SyncItem(rel, "upload", FORCED, lf.path, dev, lf.size, rf.size, lf.source))
        elif rf.size != lf.size:
            items.append(
                SyncItem(rel, "upload", SIZE_DIFFERS, lf.path, dev, lf.size, rf.size, lf.source)
            )
        elif remote_hashes is None:
            items.append(
                SyncItem(
                    rel, "unchanged", SAME_SIZE_UNVERIFIED, lf.path, dev, lf.size, source=lf.source
                )
            )
        else:
            theirs = remote_hashes.get(rel)
            ours = hashes.get(rel)
            if ours is None:
                ours = hashes[rel] = sha256_file(lf.path)
            if theirs is not None and theirs == ours:
                items.append(
                    SyncItem(
                        rel, "unchanged", SAME_CONTENT, lf.path, dev, lf.size, source=lf.source
                    )
                )
            else:
                items.append(
                    SyncItem(
                        rel, "upload", CONTENT_DIFFERS, lf.path, dev, lf.size, rf.size, lf.source
                    )
                )
    excluded: list[str] = []
    acted = {i.rel: i.action for i in items}
    for rel, rf in remote.items():
        if rel in local:
            continue
        if is_excluded is not None and is_excluded(rel):
            excluded.append(rel)
            continue
        dev = mpy_paths.join(root_dir, rel)
        target = superseded.get(rel) if superseded else None
        if target is not None and acted.get(target) in ("upload", "unchanged"):
            reason = STALE_SOURCE.format(target)
            items.append(SyncItem(rel, "delete", reason, None, dev, rf.size, replaced_by=target))
        elif (
            blocked
            and rel.endswith(".mpy")
            and rel[:-4] + ".py" in blocked
            and rel[:-4] + ".py" in local
        ):
            # the source did not compile: the board's compiled copy stays as it is
            items.append(SyncItem(rel, "keep", ONLY_ON_DEVICE, None, dev, rf.size))
        elif delete_remote and target is None:
            items.append(SyncItem(rel, "delete", MISSING_LOCALLY, None, dev, rf.size))
        else:
            items.append(SyncItem(rel, "keep", ONLY_ON_DEVICE, None, dev, rf.size))
    mkdirs: list[str] = []
    seen: set[str] = set()
    for it in items:
        if it.action != "upload":
            continue
        for p in reversed(_parents(it.rel)):
            if p not in dirs and p not in seen:
                seen.add(p)
                mkdirs.append(p)
    mkdirs.sort(key=lambda p: (p.count("/"), p))
    items.sort(key=lambda i: i.rel)
    dev_dirs = [mpy_paths.join(root_dir, d) for d in mkdirs]
    if not root_exists and any(i.action == "upload" for i in items):
        chain: list[str] = []
        cur = root_dir
        while cur != "/":
            chain.append(cur)
            cur = mpy_paths.parent(cur)
        dev_dirs = chain[::-1] + dev_dirs
    return SyncPlan(
        Path(local_root),
        root_dir,
        tuple(items),
        tuple(dev_dirs),
        compare,
        tuple(sorted(excluded)),
        budget,
        tuple(problems),
        tuple(notes),
        tuple(secret_files),
    )


def _generated_item(
    lf: LocalFile,
    dev: str,
    rf: RemoteFile | None,
    force: bool,
    remote_hashes: Mapping[str, bytes | None] | None,
    hashes: dict[str, bytes],
) -> SyncItem:
    """The plan item of a file built in memory (compared like a local file, by its content)."""
    assert lf.data is not None
    rel = lf.rel

    def item(action: SyncAction, reason: str, old: int | None = None) -> SyncItem:
        return SyncItem(
            rel, action, reason, None, dev, lf.size, old, None, None, lf.data, lf.generated
        )

    if rf is None:
        return item("upload", NEW)
    if force:
        return item("upload", FORCED, rf.size)
    if rf.size != lf.size:
        return item("upload", SIZE_DIFFERS, rf.size)
    if remote_hashes is None:
        return item("unchanged", SAME_SIZE_UNVERIFIED)
    ours = hashes.get(rel) or hashlib.sha256(lf.data).digest()
    if remote_hashes.get(rel) == ours:
        return item("unchanged", SAME_CONTENT)
    return item("upload", CONTENT_DIFFERS, rf.size)


def _parents(rel: str) -> list[str]:
    """``a/b/c.py`` → ``["a/b", "a"]`` (deepest first)."""
    out: list[str] = []
    cut = rel.rfind("/")
    while cut > 0:
        rel = rel[:cut]
        out.append(rel)
        cut = rel.rfind("/")
    return out
