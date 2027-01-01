"""Result types of the git service (immutable dataclasses, plain values, thread-safe).

Paths are repository-relative with ``/`` separators, decoded from UTF-8 with
``surrogateescape`` (so a non-UTF-8 name on POSIX survives the round trip back to git).
State letters follow ``git status --porcelain=v2``: ``.`` unchanged, ``M`` modified, ``T``
type changed, ``A`` added, ``D`` deleted, ``R`` renamed, ``C`` copied, ``U`` unmerged.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, NamedTuple

type EntryKind = Literal["ordinary", "renamed", "copied", "unmerged", "untracked", "ignored"]
type ConflictKind = Literal[
    "both_deleted",  # DD
    "added_by_us",  # AU
    "deleted_by_them",  # UD
    "added_by_them",  # UA
    "deleted_by_us",  # DU
    "both_added",  # AA
    "both_modified",  # UU
]
type OperationKind = Literal["merge", "rebase", "am", "cherry_pick", "revert", "bisect"]

ZERO_OID_CHARS = frozenset("0")


@dataclass(frozen=True, slots=True)
class SubmoduleState:
    commit_changed: bool  # the submodule's HEAD differs from the recorded commit
    modified: bool  # tracked changes inside
    untracked: bool  # untracked files inside


@dataclass(frozen=True, slots=True)
class StatusEntry:
    path: str
    kind: EntryKind
    index: str = "."  # X: staged state ("?" untracked, "!" ignored)
    worktree: str = "."  # Y: unstaged state
    orig_path: str | None = None  # renamed / copied: the source path
    score: int | None = None  # rename / copy similarity (percent)
    conflict: ConflictKind | None = None
    submodule: SubmoduleState | None = None
    mode_head: str | None = None  # octal, e.g. "100644"
    mode_index: str | None = None
    mode_worktree: str | None = None
    oid_head: str | None = None
    oid_index: str | None = None

    @property
    def staged(self) -> bool:
        """Has changes in the index (relative to HEAD)."""
        return self.kind not in ("unmerged", "untracked", "ignored") and self.index != "."

    @property
    def unstaged(self) -> bool:
        """Has worktree changes relative to the index (untracked counts)."""
        if self.kind == "untracked":
            return True
        return self.kind not in ("unmerged", "ignored") and self.worktree != "."

    @property
    def conflicted(self) -> bool:
        return self.kind == "unmerged"

    @property
    def intent_to_add(self) -> bool:
        """``git add -N``: the index has an empty placeholder."""
        return self.kind == "ordinary" and self.index == "." and self.worktree == "A"


@dataclass(frozen=True, slots=True)
class BranchStatus:
    oid: str | None = None  # None before the first commit
    head: str | None = None  # branch name; None when detached
    upstream: str | None = None  # e.g. "origin/main"
    ahead: int | None = None  # None without upstream (or upstream gone)
    behind: int | None = None

    @property
    def detached(self) -> bool:
        return self.head is None

    @property
    def initial(self) -> bool:
        """No commit yet (unborn branch)."""
        return self.oid is None


@dataclass(frozen=True, slots=True)
class Status:
    branch: BranchStatus
    entries: tuple[StatusEntry, ...]
    stash_count: int = 0
    _by_path: dict[str, StatusEntry] = field(
        default_factory=dict, init=False, repr=False, compare=False
    )

    def __post_init__(self) -> None:
        self._by_path.update((e.path, e) for e in self.entries)

    def get(self, path: str) -> StatusEntry | None:
        return self._by_path.get(path)

    @property
    def staged(self) -> list[StatusEntry]:
        return [e for e in self.entries if e.staged]

    @property
    def unstaged(self) -> list[StatusEntry]:
        """Tracked changes not staged + untracked files."""
        return [e for e in self.entries if e.unstaged]

    @property
    def conflicted(self) -> list[StatusEntry]:
        return [e for e in self.entries if e.conflicted]

    @property
    def untracked(self) -> list[StatusEntry]:
        return [e for e in self.entries if e.kind == "untracked"]

    @property
    def clean(self) -> bool:
        return not any(e.kind != "ignored" for e in self.entries)


@dataclass(frozen=True, slots=True)
class Branch:
    name: str  # short name: "main", "origin/main"
    ref: str  # full ref: "refs/heads/main"
    oid: str
    remote: str | None = None  # remote-tracking branches: the remote's name
    current: bool = False
    upstream: str | None = None  # short name of the upstream ("origin/main")
    upstream_ref: str | None = None
    ahead: int | None = None
    behind: int | None = None
    upstream_gone: bool = False  # configured upstream no longer exists
    subject: str = ""
    author: str = ""
    date: int = 0  # committer date, unix seconds
    worktree: str | None = None  # path of the worktree that has it checked out
    symref: str | None = None  # "refs/remotes/origin/HEAD" → its target

    @property
    def is_remote(self) -> bool:
        return self.remote is not None


@dataclass(frozen=True, slots=True)
class Remote:
    name: str
    fetch_url: str = ""
    push_url: str = ""


@dataclass(frozen=True, slots=True)
class Commit:
    oid: str
    parents: tuple[str, ...]
    author_name: str
    author_email: str
    author_time: int  # unix seconds
    committer_name: str
    committer_email: str
    committer_time: int
    subject: str

    @property
    def short_oid(self) -> str:
        return self.oid[:7]


@dataclass(frozen=True, slots=True)
class BlameCommit:
    oid: str
    author: str = ""
    author_mail: str = ""  # with angle brackets as git prints it: "<a@b>"
    author_time: int = 0
    author_tz: str = ""  # "+0100"
    committer: str = ""
    committer_mail: str = ""
    committer_time: int = 0
    committer_tz: str = ""
    summary: str = ""
    previous_oid: str | None = None
    previous_path: str | None = None
    boundary: bool = False  # the root commit / range boundary

    @property
    def uncommitted(self) -> bool:
        """Lines not committed yet (``--contents`` / worktree changes): all-zero oid."""
        return set(self.oid) <= ZERO_OID_CHARS


@dataclass(frozen=True, slots=True)
class BlameLine:
    line: int  # 0-based line in the blamed text
    orig_line: int  # 0-based line in the commit's version of the file
    commit: BlameCommit
    filename: str  # path in that commit (differs after renames)

    @property
    def oid(self) -> str:
        return self.commit.oid

    @property
    def uncommitted(self) -> bool:
        return self.commit.uncommitted


@dataclass(frozen=True, slots=True)
class PushRef:
    flag: str  # " " fast-forward, "+" forced, "-" deleted, "*" new, "!" rejected, "=" up to date
    local_ref: str
    remote_ref: str
    summary: str

    @property
    def rejected(self) -> bool:
        return self.flag == "!"


@dataclass(frozen=True, slots=True)
class PushResult:
    url: str
    refs: tuple[PushRef, ...]
    messages: str = ""  # non-progress stderr (server messages, hints)


@dataclass(frozen=True, slots=True)
class PickResult:
    """What a cherry-pick / revert (or its continue / skip) ended in. ``state``: ``"done"``
    (a commit was made), ``"conflict"`` (stopped: ``conflicted`` lists the paths; a
    cherry-pick whose changes are in HEAD already stops with none) — the operation is in
    progress then, ``continue`` / ``abort`` finish it. ``mainline``: ``-m 1`` was used (the
    commit is a merge: the change against its first parent)."""

    operation: Literal["cherry_pick", "revert"]
    state: Literal["done", "conflict"]
    conflicted: tuple[str, ...] = ()
    head: str | None = None  # the new HEAD when done
    mainline: bool = False
    message: str = ""  # git's own words


@dataclass(frozen=True, slots=True)
class MergeState:
    operation: OperationKind | None  # None = no operation in progress
    conflicted: tuple[str, ...] = ()
    head_name: str | None = None  # rebase: the branch being rebased ("refs/heads/x")
    onto: str | None = None  # rebase: oid it is rebased onto
    step: int | None = None  # rebase / am: current step (1-based)
    total: int | None = None  # rebase / am: number of steps

    @property
    def in_progress(self) -> bool:
        return self.operation is not None


@dataclass(frozen=True, slots=True)
class RepoWatch:
    """What the UI should watch to notice repository state changes (index, HEAD, refs …).

    Worktree files are watched by the UI anyway (file tree / open buffers); a change there
    also calls for a (debounced) status refresh.
    """

    files: tuple[Path, ...]  # individual files (may not exist yet)
    dirs: tuple[Path, ...]  # directory trees (refs, rebase state)


# ---------------------------------------------------------------------------- history

type RefKind = Literal["head", "branch", "remote", "tag", "other"]


class RefLabel(NamedTuple):
    """One ref pointing at a logged commit (``%D`` with ``--decorate=full``)."""

    kind: RefKind  # "head": a detached HEAD; "other": refs/stash, refs/notes/… (name = refs/…)
    name: str  # short: "main", "origin/main", "v1.0", "HEAD"
    current: bool = False  # HEAD is this branch ("HEAD -> main") or the detached HEAD itself


class LogRow(NamedTuple):
    """One commit of the history list. A tuple on purpose: 200 000 of them stay small
    (names, e-mails and parents are shared strings; times are plain ints)."""

    oid: str
    parents: tuple[str, ...]  # rewritten parents when the log is filtered by path
    author: str
    author_email: str
    author_time: int  # unix seconds
    committer: str
    committer_email: str
    committer_time: int
    subject: str
    refs: tuple[RefLabel, ...] = ()

    @property
    def short_oid(self) -> str:
        return self.oid[:7]


@dataclass(frozen=True, slots=True)
class RefInfo:
    """A branch, remote-tracking branch or tag (``for-each-ref``)."""

    full: str  # "refs/heads/feature/x"
    name: str  # "feature/x", "origin/main", "v1.0"
    kind: RefKind  # "branch" | "remote" | "tag"
    oid: str  # the commit it points at (an annotated tag: the tagged commit)
    upstream: str = ""  # short name of the upstream of a local branch
    current: bool = False  # the checked-out branch
    symref: str = ""  # "origin/main" for refs/remotes/origin/HEAD (an alias, not a branch)
    annotated: bool = False  # a tag object, not a lightweight tag

    @property
    def remote(self) -> str:
        """``"origin"`` for ``origin/main`` (remote-tracking refs only)."""
        return self.name.split("/", 1)[0] if self.kind == "remote" else ""


@dataclass(frozen=True, slots=True)
class RefSnapshot:
    refs: tuple[RefInfo, ...]
    head_oid: str | None  # None on an unborn branch
    head_branch: str | None  # None: detached (or unborn without a name)
    detached: bool


@dataclass(slots=True)
class RefNode:
    """A node of the grouped ref tree (:func:`~untitled3000.services.git.history.group_refs`):
    a folder (``ref`` None: "Local", "origin", "feature") or a leaf (``ref`` set)."""

    name: str  # the part shown: "Local", "origin", "feature", "x"
    path: str  # unique key: "local", "remote/origin", "local/feature/x"
    ref: RefInfo | None = None
    children: list[RefNode] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class ChangedFile:
    """One file of a commit (``git show --name-status -M``)."""

    status: str  # "A", "M", "D", "R", "C", "T" (the score is split off)
    path: str  # the new path
    old_path: str | None = None  # renames and copies
    score: int | None = None  # similarity in percent (renames and copies)
