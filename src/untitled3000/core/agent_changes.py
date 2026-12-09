"""Agent changes review: the pure model (wx-free, no I/O). See docs/dev/agent-changes.md.

When an AI agent edits files, the editor takes a **checkpoint** first; the review lists the
files changed since a checkpoint and compares each with its **pre-image** — its content at
the checkpoint. The service (``services/agent_changes``) does the disk, git and local
history work; everything that can be decided from values alone lives here:

* :class:`Checkpoint`, :class:`PreImage`, :class:`FileRecord`, :class:`GitFacts`,
  :class:`CheckpointData` (one checkpoint with its records), :class:`Change`,
  :class:`ChangeSet`.
* **The chain.** A project's checkpoints form one sequence, oldest first. Changes are
  always noted against the *newest* checkpoint, so a file without a record in checkpoint N
  did not change while N was the newest: its content at N is the content of the earliest
  record at or after N (:func:`record_at`), or — with no record at all — what is on disk
  now. That gives "since checkpoint N" and "between checkpoints N and M" alike.
* **Pre-image kinds** (where the bytes come from), best first (:data:`RANK`): ``disk``
  (read by the store when the checkpoint was taken), ``source`` (the agent's protocol gave
  the old text), ``buffer`` (the editor's buffer, in sync with the disk), ``git_blob`` (git
  said the file was clean at the checkpoint), ``history`` (the newest local-history version
  before the checkpoint: may be stale), ``unknown`` (listed, no revert). ``accepted`` is a
  baseline the user accepted. ``PreImage.exists`` False = the file did not exist (a new
  file: revert means delete).
* Limits: :data:`MAX_FILES` per checkpoint, the local-history exclusion list
  (``history.exclude``, :func:`tracked_rel`), :func:`keep_from` (``agent_changes.
  keep_checkpoints``) and :func:`prune_plan`.
* The checkpoint file format (:func:`to_doc` / :func:`from_doc`, :data:`FORMAT` version
  :data:`VERSION`): every value read back is checked, the file may come from a project
  folder someone else filled.
"""

from __future__ import annotations

import os
import re
import secrets
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any, Literal, cast

from pathspec import GitIgnoreSpec

from untitled3000.core import history_policy as hp
from untitled3000.core.paths import is_wsl_path, path_key, rel_under, safe_parts
from untitled3000.core.project_state import is_local_state_rel
from untitled3000.platform import IS_WINDOWS

type Origin = Literal["prompt", "manual", "turn_end"]
#: why a checkpoint was taken: the editor handed a prompt to an agent, the user asked for
#: one, the agent finished a turn
ORIGINS: tuple[Origin, ...] = ("prompt", "manual", "turn_end")

type ChangeKind = Literal["added", "modified", "deleted"]

type PreImageKind = Literal[
    "disk", "source", "buffer", "git_blob", "history", "accepted", "unknown"
]
PRE_IMAGE_KINDS: tuple[PreImageKind, ...] = (
    "disk",
    "source",
    "buffer",
    "git_blob",
    "history",
    "accepted",
    "unknown",
)
#: which pre-image describes a file's content at a checkpoint best, best first: when two
#: describe it, the better one is kept (``accepted`` is the user's word: never replaced)
RANK: tuple[PreImageKind, ...] = ("disk", "source", "buffer", "git_blob", "history", "unknown")
#: the kinds a caller hands over (``AgentChanges.record_pre_image``)
RECORDABLE: tuple[PreImageKind, ...] = ("disk", "source", "buffer")

type Where = Literal["history", "memory", "git", ""]
#: where the bytes of a pre-image are kept: a local-history snapshot, the process's memory
#: (history off or the file skipped by it; gone after a restart), a git object, nowhere
#: (only the digest is known: compared, never restored)
WHERES: tuple[Where, ...] = ("history", "memory", "git", "")

#: local-history reasons whose versions were the file's content on disk, so one may serve as
#: a pre-image: ``save`` (the content a save replaced, and the saved bytes) and ``agent``
#: (this review's own versions: captured from disk, the agent's old text, a clean buffer, a
#: baseline accepted as it was on disk). Not ``reload`` (may be a dirty buffer's text, never
#: saved) nor ``revert`` (may be a buffer's text kept before a restore).
BASELINE_REASONS: tuple[str, ...] = ("save", "agent")
#: most files one checkpoint tracks (notes + records); beyond it the review is truncated
MAX_FILES = 1000
#: checkpoints kept per project (setting ``agent_changes.keep_checkpoints``). A turn takes
#: two (its prompt, its end) and the pane lists since the first prompt of the agent session
#: by default: a session longer than half of this loses its oldest turns from that list
KEEP_SETTING = "agent_changes.keep_checkpoints"
DEFAULT_KEEP = 100
MAX_KEEP = 1000
MAX_LABEL_CHARS = 200
#: most characters of a checkpoint's session tag (:attr:`Checkpoint.session`)
MAX_SESSION_CHARS = 80
MAX_REASON_CHARS = 256
#: most repository paths git's status at a checkpoint keeps; more = the facts are incomplete
MAX_GIT_ENTRIES = 5000
#: most repositories nested inside a project whose facts one checkpoint keeps
MAX_NESTED_REPOS = 32

FORMAT = "u3k-agent-checkpoint"
VERSION = 1

_ID = re.compile(r"cp-(\d{1,16})-([0-9a-f]{12})")
_SESSION = re.compile(rf"[A-Za-z0-9._:-]{{1,{MAX_SESSION_CHARS}}}")
_DIGEST = re.compile(r"[0-9a-f]{64}")
_OID = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
#: ``<store id>:<row>`` of local history (``LOCAL_SUFFIX`` = ``-p``)
_SNAPSHOT_ID = re.compile(rf"(?:[0-9a-f]{{16}}(?:-p)?|{hp.NOPROJECT_ID}):\d{{1,18}}")

#: a current content that could not be hashed (too big, unreadable): never equal to anything
UNHASHED = "?"

#: why a pre-image cannot be restored (shown to the user)
REASON_UNKNOWN = (
    "the content before the change is unknown"
    " (no local history version, and git does not vouch for it)"
)
REASON_GIT_UNREADABLE = (
    "git could not give the content at the checkpoint (a filter failed, or the commit is gone)"
)
REASON_GIT_SUBMODULE = "the file is inside a submodule: its content at the checkpoint is unknown"
REASON_TOO_BIG = "the content before the change is too big to read"
REASON_RANGE = "a change between two checkpoints is not reverted: review it since a checkpoint"
REASON_STALE = "the file changed since the list was made: refresh the review"
REASON_GONE = "the content before the change is no longer available"
REASON_READ_FAILED = (
    "the content before the change could not be read just now (git failed or took too long):"
    " refresh to try again"
)
REASON_NOTHING = "nothing to revert"
REASON_OUTSIDE = "the file is a link to a place outside the project: not reverted"
REASON_NOT_KEPT = "the content before the change was not kept (too big, or local history is off)"
REASON_LOST = (
    "local history is off: the content before the change was kept in memory only"
    " and is gone (a restart, or room made for newer checkpoints)"
)


# --------------------------------------------------------------------------- values


@dataclass(frozen=True, slots=True)
class Checkpoint:
    id: str
    time_ms: int  # UTC, ms since the epoch
    project_root: str  # normalised display spelling
    label: str = ""
    origin: Origin = "manual"
    #: which agent session took it (an opaque tag: one per conversation of an agent in one
    #: of the editor's terminals; "" = none, e.g. a manual checkpoint or one of an older
    #: build). The review lists by default since the first prompt of the newest session.
    session: str = ""


def valid_session(v: object) -> bool:
    """``v`` may be a checkpoint's session tag."""
    return isinstance(v, str) and _SESSION.fullmatch(v) is not None


@dataclass(frozen=True, slots=True)
class PreImage:
    """A file's content at a checkpoint: where it comes from (``kind``), whether the file
    existed, the SHA-256 of its bytes and where those bytes are kept."""

    kind: PreImageKind
    exists: bool | None = True  # False: the file did not exist; None: unknown (``unknown``)
    digest: str | None = None  # SHA-256 hex of the bytes (exists only)
    size: int | None = None
    where: Where = ""
    snapshot_id: str | None = None  # where == "history"
    git_oid: str | None = None  # where == "git": the commit at the checkpoint
    git_path: str | None = None  # where == "git": repository-relative "/" path
    reason: str = ""  # why it is unknown / cannot be restored (shown to the user)

    @staticmethod
    def absent(kind: PreImageKind) -> PreImage:
        """The file did not exist (``kind`` says who knows)."""
        return PreImage(kind, exists=False)

    @staticmethod
    def unknown(reason: str = REASON_UNKNOWN) -> PreImage:
        return PreImage("unknown", exists=None, reason=reason)

    @property
    def known(self) -> bool:
        return self.kind != "unknown"

    @property
    def revertible(self) -> bool:
        """A hint for the UI: a revert should be possible — the file did not exist (revert
        = delete) or its bytes are kept somewhere. Whether they still are (pruned history,
        memory after a restart) only the revert plan (``AgentChanges.revert_plan``) knows."""
        if not self.known:
            return False
        return self.exists is False or self.where != ""


@dataclass(frozen=True, slots=True)
class FileRecord:
    """What one checkpoint knows of a file: its pre-image (None: not resolved yet) and
    whether a change of it was seen while the checkpoint was the newest."""

    path: str  # normalised display spelling
    pre: PreImage | None = None
    noted: bool = False


@dataclass(frozen=True)
class GitFacts:
    """``git status`` of the project's repository when the checkpoint was taken: the commit
    (``head``; None before the first commit) and every repository-relative path git listed
    as changed, staged, untracked or ignored (``dir/`` = everything below it). A path git did
    not list was *clean*: its content was the blob at ``head``. ``complete`` False: the list
    was cut short, nothing counts as clean."""

    repo_root: str
    head: str | None
    dirty: tuple[str, ...] = ()
    complete: bool = True
    _set: frozenset[str] = field(default=frozenset(), init=False, repr=False, compare=False)
    _folded: frozenset[str] = field(default=frozenset(), init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        names = frozenset(d.rstrip("/") for d in self.dirty)
        object.__setattr__(self, "_set", names)
        object.__setattr__(self, "_folded", frozenset(n.casefold() for n in names))

    def clean(self, rel: str, *, fold: bool = False) -> bool:
        """Git vouched for ``rel``'s content at the checkpoint (it and no folder above it
        was listed). ``fold``: the file system ignores case (Windows, a default macOS
        volume): a listed name in another case is the same file."""
        if not self.complete or not rel:
            return False
        names = self._folded if fold else self._set
        parts = (rel.casefold() if fold else rel).split("/")
        return not any("/".join(parts[: i + 1]) in names for i in range(len(parts)))


@dataclass
class CheckpointData:
    """One checkpoint with its file records (``files``: store key → record) and the git
    facts taken with it: ``git`` of the repository holding the project root, ``nested`` of
    the repositories found inside the project (a file's facts: :meth:`git_for`).
    ``overflow``: more than :data:`MAX_FILES` files were seen. ``saved_ms``: when its file
    was last written (the newer copy wins when one checkpoint is found in two places). Not
    thread-safe: the service guards it."""

    checkpoint: Checkpoint
    git: GitFacts | None = None
    files: dict[str, FileRecord] = field(default_factory=lambda: {})
    overflow: bool = False
    saved_ms: int = 0
    nested: tuple[GitFacts, ...] = ()

    def git_for(self, path: str) -> tuple[GitFacts, str] | None:
        """The facts of the innermost repository holding ``path`` and ``path`` relative to
        it; None: no repository with facts holds it. A nested repository's facts always win
        over the outer one's — also when they are incomplete (its status failed): then
        nothing vouches for its files, never the outer repository."""
        best: tuple[GitFacts, str] | None = None
        for g in (self.git, *self.nested):
            if g is None:
                continue
            rel = rel_under(path, g.repo_root)
            if rel and (best is None or rel.count("/") < best[1].count("/")):
                best = (g, rel)
        return best

    def _room(self, key: str, max_files: int) -> bool:
        if key in self.files:
            return True
        if len(self.files) >= max_files:
            self.overflow = True
            return False
        return True

    def note(self, key: str, path: str, max_files: int = MAX_FILES) -> bool:
        """A change of ``path`` was seen while this checkpoint was the newest. False: over
        the file limit (``overflow`` is set)."""
        if not self._room(key, max_files):
            return False
        cur = self.files.get(key)
        if cur is None:
            self.files[key] = FileRecord(path, None, noted=True)
        elif not cur.noted:
            self.files[key] = replace(cur, noted=True)
        return True

    def would_record(self, key: str, kind: PreImageKind, as_of_ms: int | None) -> bool:
        """Whether :meth:`record` would keep a pre-image of ``kind`` for ``key``."""
        cur = self.files.get(key)
        if cur is None:
            return True
        if cur.noted and (as_of_ms is None or as_of_ms > self.checkpoint.time_ms):
            # changed already: content handed over now is not the checkpoint's any more
            return False
        return cur.pre is None or better(kind, cur.pre.kind)

    def record(
        self,
        key: str,
        path: str,
        pre: PreImage,
        *,
        as_of_ms: int | None = None,
        max_files: int = MAX_FILES,
    ) -> bool:
        """Keep ``pre`` as the file's content at this checkpoint when it describes it and
        nothing better is known: before a change of the file was noted, or — once one was —
        only when ``as_of_ms`` (the content was the file's at that time, e.g. a clean
        buffer's last load / save) is not after the checkpoint. True: kept."""
        if not self._room(key, max_files) or not self.would_record(key, pre.kind, as_of_ms):
            return False
        cur = self.files.get(key)
        self.files[key] = FileRecord(path, pre, noted=cur.noted if cur is not None else False)
        return True

    def resolve(self, key: str, pre: PreImage) -> bool:
        """A lazily found pre-image (git / history) of a record that had none (or a worse
        one). ``unknown`` is never kept: it is looked for again next time."""
        cur = self.files.get(key)
        if cur is None or not pre.known:
            return False
        if cur.pre is not None and not better(pre.kind, cur.pre.kind):
            return False
        self.files[key] = replace(cur, pre=pre)
        return True

    def accept(self, key: str, path: str, pre: PreImage, max_files: int = MAX_FILES) -> bool:
        """The user accepted ``pre`` as the file's new baseline (whole file or some hunks):
        replaces whatever was known."""
        if not self._room(key, max_files):
            return False
        cur = self.files.get(key)
        self.files[key] = FileRecord(path, pre, noted=cur.noted if cur is not None else False)
        return True


def file_key(path: str | os.PathLike[str], *, windows: bool = IS_WINDOWS) -> str:
    """The key of a file or project root in the review store: :func:`path_key`, case-folded
    on Windows except under WSL (``\\wsl.localhost\\…``, a Linux file system where
    ``Foo.txt`` and ``foo.txt`` are two files). Other systems keep the case: a
    case-insensitive volume on macOS gives one record per spelling the agent used, which
    all read the same file — never two files merged into one record."""
    return path_key(path, case_insensitive=windows and not is_wsl_path(path))


def better(new: PreImageKind, old: PreImageKind) -> bool:
    """``new`` describes a checkpoint's content better than ``old`` (:data:`RANK`;
    ``accepted`` is never replaced this way)."""
    if old == "accepted":
        return False
    if new == "accepted":
        return True
    return RANK.index(new) < RANK.index(old)


@dataclass(frozen=True, slots=True)
class Change:
    """One file of the review. ``pre_image``: its content at the review's checkpoint (held
    by the record of checkpoint ``checkpoint_id`` — pass it back to read the bytes or
    accept). ``target``: its content at the range's end checkpoint (``until``), None = the
    file on disk now (``current_digest``; None = it does not exist)."""

    path: str
    kind: ChangeKind
    pre_image: PreImage
    checkpoint_id: str
    current_digest: str | None = None
    target: PreImage | None = None
    target_checkpoint_id: str | None = None
    #: listed for a range (``until`` given): never accepted or reverted, whatever ``target``
    #: says (None = the range ends at the disk)
    ranged: bool = False

    @property
    def revertible(self) -> bool:
        return self.pre_image.revertible


@dataclass(frozen=True, slots=True)
class ChangeSet:
    """The review of ``checkpoint`` (up to ``until``, None = now). ``truncated``: more files
    changed than are tracked / listed. ``history_enabled`` False: local history is off, so
    pre-images live in memory only — revert is limited (gone after a restart)."""

    checkpoint: Checkpoint | None
    until: Checkpoint | None = None
    changes: tuple[Change, ...] = ()
    truncated: bool = False
    history_enabled: bool = True

    def __iter__(self) -> Iterator[Change]:
        return iter(self.changes)

    def __len__(self) -> int:
        return len(self.changes)


type RevertAction = Literal["write", "delete", "none"]


@dataclass(frozen=True, slots=True)
class RevertPlan:
    """What a revert of one change does — the only thing the UI acts on: ``write`` ``data``
    (the verified pre-image) to the file, ``delete`` the file (it did not exist at the
    checkpoint), or ``none`` (``reason`` says why: unknown, gone, the file changed since
    the list was made …). ``stale_risk``: the pre-image is a local-history version that may
    predate edits made outside the editor — ask before writing it."""

    action: RevertAction
    data: bytes | None = None
    reason: str = ""
    stale_risk: bool = False


# --------------------------------------------------------------------------- decisions


def change_kind(pre: PreImage, current: str | None) -> ChangeKind | None:
    """How a file whose content at the checkpoint is ``pre`` differs from content with
    digest ``current`` (None: the file does not exist; :data:`UNHASHED`: unknown). None =
    no change: equal content (a file changed and changed back), or absent at both ends. A
    file with an ``unknown`` pre-image is listed only while it exists (nothing says it
    existed before: a temporary file the agent removed again is not listed)."""
    if not pre.known:
        return None if current is None else "modified"
    if pre.exists is False:
        return None if current is None else "added"
    if current is None:
        return "deleted"
    if pre.digest is not None and pre.digest == current:
        return None
    return "modified"


def plan_revert(change: Change, current: str | None) -> RevertPlan | None:
    """The revert of ``change`` decided from values: ``current`` is the digest of what the
    caller is about to overwrite (None: the file does not exist). It must be what
    :class:`Change` was listed with (``current_digest``), else the file changed meanwhile.
    None: the pre-image's bytes are needed (``write``, once they are read and verified)."""
    pre = change.pre_image
    if change.target is not None or change.ranged:
        return RevertPlan("none", reason=REASON_RANGE)
    if not pre.known:
        return RevertPlan("none", reason=pre.reason or REASON_UNKNOWN)
    if current != change.current_digest or current == UNHASHED:
        return RevertPlan("none", reason=REASON_STALE)
    if pre.exists is False:
        if current is None:
            return RevertPlan("none", reason=REASON_NOTHING)
        return RevertPlan("delete")
    if pre.where == "":
        return RevertPlan("none", reason=pre.reason or REASON_GONE)
    return None


def record_at(
    chain: Sequence[CheckpointData], index: int, key: str
) -> tuple[int, FileRecord] | None:
    """The record holding ``key``'s content at ``chain[index]``: the earliest one at or after
    ``index`` (no record in between = no change seen meanwhile). None: no record — the file
    is unchanged since then (its content is what is on disk now)."""
    for i in range(max(index, 0), len(chain)):
        rec = chain[i].files.get(key)
        if rec is not None:
            return i, rec
    return None


def candidates(
    chain: Sequence[CheckpointData], start: int, stop: int | None = None
) -> dict[str, str]:
    """Store key → path of every file with a record in ``chain[start:stop]`` (stop None =
    up to the newest): the files that may differ between checkpoint ``start`` and the
    range's end."""
    out: dict[str, str] = {}
    for data in chain[start:stop]:
        for key, rec in data.files.items():
            out.setdefault(key, rec.path)
    return out


def tracked_rel(path: str, root: str, spec: GitIgnoreSpec | None) -> str | None:
    """``path`` relative to ``root`` (``/`` separators) when the review tracks it: inside the
    project, not the project folder itself, not in its local state folder or a ``.git``
    folder, not matched by the local-history exclusion list (``spec``:
    :func:`~untitled3000.core.history_policy.compile_exclude` of ``history.exclude``)."""
    rel = rel_under(path, root)
    if not rel:
        return None
    if is_local_state_rel(rel) or any(p.casefold() == ".git" for p in rel.split("/")):
        return None
    if spec is not None and hp.is_excluded(spec, rel):
        return None
    return rel


def keep_from(get: Callable[[str, Any], Any]) -> int:
    """``agent_changes.keep_checkpoints`` through ``get(key, default)``: 1 … :data:`MAX_KEEP`
    (a wrong type gives the default)."""
    v = get(KEEP_SETTING, DEFAULT_KEEP)
    if isinstance(v, bool) or not isinstance(v, int | float):
        return DEFAULT_KEEP
    return max(1, min(MAX_KEEP, int(v)))


def prune_plan(checkpoints: Iterable[Checkpoint], keep: int) -> list[str]:
    """Ids of the checkpoints to drop: all but the ``keep`` newest."""
    ordered = sorted(checkpoints, key=lambda c: (c.time_ms, c.id), reverse=True)
    return [c.id for c in ordered[max(keep, 1) :]]


def new_checkpoint_id(time_ms: int, token: str | None = None) -> str:
    """``cp-<time ms>-<12 hex>``: unique, sortable by time, safe as a file name."""
    return f"cp-{time_ms}-{token if token is not None else secrets.token_hex(6)}"


def valid_checkpoint_id(v: object) -> bool:
    return isinstance(v, str) and _ID.fullmatch(v) is not None


def id_time(checkpoint_id: str) -> int:
    """The time in a valid checkpoint id (0 for anything else)."""
    m = _ID.fullmatch(checkpoint_id)
    return int(m.group(1)) if m else 0


def git_dirty(entries: Iterable[tuple[str, str | None]]) -> tuple[tuple[str, ...], bool]:
    """The paths of ``git status`` entries (``(path, orig_path)``) as :class:`GitFacts`
    keeps them, and whether they all fit (:data:`MAX_GIT_ENTRIES`)."""
    out: list[str] = []
    for path, orig in entries:
        out.append(path)
        if orig:
            out.append(orig)
        if len(out) > MAX_GIT_ENTRIES:
            return (), False
    return tuple(out), True


# --------------------------------------------------------------------------- file format


def _pre_doc(pre: PreImage) -> dict[str, Any]:
    d: dict[str, Any] = {"kind": pre.kind, "exists": pre.exists}
    for k in ("digest", "size", "snapshot_id", "git_oid", "git_path"):
        v = getattr(pre, k)
        if v is not None:
            d[k] = v
    if pre.where:
        d["where"] = pre.where
    if pre.reason:
        d["reason"] = pre.reason
    return d


def _git_doc(g: GitFacts) -> dict[str, Any]:
    return {
        "repo_root": g.repo_root,
        "head": g.head,
        "dirty": list(g.dirty),
        "complete": g.complete,
    }


def to_doc(data: CheckpointData) -> dict[str, Any]:
    """The JSON document of a checkpoint (format :data:`FORMAT`, :data:`VERSION`). The facts
    of nested repositories go to the optional ``nested_git`` list (written only when there
    are some): a build that does not know it ignores it and reads ``git`` as before. The
    same holds for the optional ``session`` tag."""
    cp = data.checkpoint
    git = _git_doc(data.git) if data.git is not None else None
    nested = {"nested_git": [_git_doc(g) for g in data.nested]} if data.nested else {}
    session = {"session": cp.session} if cp.session else {}
    return {
        "format": FORMAT,
        "version": VERSION,
        "id": cp.id,
        "time_ms": cp.time_ms,
        "root": cp.project_root,
        "label": cp.label,
        "origin": cp.origin,
        **session,
        "git": git,
        **nested,
        "files": [
            {"path": r.path, "noted": r.noted, "pre": _pre_doc(r.pre) if r.pre else None}
            for r in data.files.values()
        ],
        "overflow": data.overflow,
        "saved_ms": data.saved_ms,
    }


def _opt_str(d: Mapping[str, Any], k: str, pattern: re.Pattern[str] | None = None) -> str | None:
    v = d.get(k)
    if v is None:
        return None
    if not isinstance(v, str) or (pattern is not None and pattern.fullmatch(v) is None):
        raise ValueError(k)
    return v


def _int(v: object) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _pre_from(d: object) -> PreImage:
    if not isinstance(d, dict):
        raise ValueError("pre")
    m = cast(dict[str, Any], d)
    kind = m.get("kind")
    exists = m.get("exists")
    where = m.get("where", "")
    if kind not in PRE_IMAGE_KINDS or where not in WHERES:
        raise ValueError("pre")
    if not (isinstance(exists, bool) and kind != "unknown") and not (
        exists is None and kind == "unknown"
    ):
        raise ValueError("pre: exists")
    size = m.get("size")
    if size is not None and not (_int(size) and size >= 0):
        raise ValueError("size")
    reason = m.get("reason", "")
    if not isinstance(reason, str):
        raise ValueError("reason")
    git_path = _opt_str(m, "git_path")
    if git_path is not None and (len(git_path) > hp.MAX_PATH_CHARS or not safe_parts(git_path)):
        raise ValueError("git_path")
    pre = PreImage(
        kind=cast(PreImageKind, kind),
        exists=cast(bool | None, exists),
        digest=_opt_str(m, "digest", _DIGEST),
        size=cast(int | None, size),
        where=cast(Where, where),
        snapshot_id=_opt_str(m, "snapshot_id", _SNAPSHOT_ID),
        git_oid=_opt_str(m, "git_oid", _OID),
        git_path=git_path,
        reason=reason[:MAX_REASON_CHARS],
    )
    stored = pre.exists is True
    if (
        (pre.where == "history" and pre.snapshot_id is None)
        or (pre.where == "git" and (pre.git_oid is None or pre.git_path is None))
        or (pre.where != "" and not stored)
        or (stored and pre.digest is None)
    ):
        raise ValueError("pre: inconsistent")
    return pre


def _git_from(d: object, root: str, *, nested: bool = False) -> GitFacts | None:
    """``git`` (the repository holding the project root: its root contains the project or
    lies in it) or, ``nested``, one entry of ``nested_git`` (its root lies strictly inside the
    project, a safe path there)."""
    if d is None and not nested:
        return None
    if not isinstance(d, dict):
        raise ValueError("git")
    m = cast(dict[str, Any], d)
    repo_root = m.get("repo_root")
    dirty = m.get("dirty")
    complete = m.get("complete")
    if (
        not isinstance(repo_root, str)
        or len(repo_root) > hp.MAX_PATH_CHARS
        or not isinstance(dirty, list)
        or len(cast(list[Any], dirty)) > MAX_GIT_ENTRIES
        or not isinstance(complete, bool)
    ):
        raise ValueError("git")
    items = cast(list[Any], dirty)
    if not all(isinstance(x, str) and 0 < len(x) <= hp.MAX_PATH_CHARS for x in items):
        raise ValueError("git: dirty")
    if nested:
        # a repository found inside the project: nowhere else (a blob is read from it)
        if not rel_under(repo_root, root) or not hp.safe_entry_path(repo_root, root):
            raise ValueError("nested_git: repo_root")
    # the repository holds the project (or is inside it): anything else is not this project's
    elif rel_under(root, repo_root) is None and rel_under(repo_root, root) is None:
        raise ValueError("git: repo_root")
    return GitFacts(repo_root, _opt_str(m, "head", _OID), tuple(cast(list[str], items)), complete)


def _nested_from(v: object, root: str, outer: GitFacts | None) -> tuple[GitFacts, ...]:
    """``nested_git``: absent = none; at most :data:`MAX_NESTED_REPOS` entries, each root
    inside the project and listed once (not the outer repository's root either)."""
    if v is None:
        return ()
    if not isinstance(v, list) or len(cast(list[Any], v)) > MAX_NESTED_REPOS:
        raise ValueError("nested_git")
    out: list[GitFacts] = []
    seen = {file_key(outer.repo_root)} if outer is not None else set[str]()
    for item in cast(list[Any], v):
        g = _git_from(item, root, nested=True)
        if g is None:  # cannot happen: a nested entry is never None
            raise ValueError("nested_git")
        k = file_key(g.repo_root)
        if k in seen:
            raise ValueError("nested_git: twice")
        seen.add(k)
        out.append(g)
    return tuple(out)


def from_doc(doc: object, root: str, *, max_files: int = MAX_FILES) -> CheckpointData | None:
    """The checkpoint in ``doc`` (parsed JSON) of the project ``root``, or None when it is
    not a valid checkpoint document of this format and version, belongs to another project
    folder, or any value fails its check: ids and digests by pattern, snapshot ids of local
    history only, every file path inside ``root`` (``history_policy.safe_entry_path``: no
    ``..``, UNC / device spelling, drive switch …), git paths as safe relative parts,
    sizes and counts bounded. Never raises."""
    try:
        return _from_doc(doc, root, max_files)
    except ValueError, TypeError, KeyError, RecursionError:
        return None


def _from_doc(doc: object, root: str, max_files: int) -> CheckpointData | None:
    if not isinstance(doc, dict):
        return None
    m = cast(dict[str, Any], doc)
    if m.get("format") != FORMAT or m.get("version") != VERSION:
        return None
    cid, time_ms, doc_root = m.get("id"), m.get("time_ms"), m.get("root")
    label, origin = m.get("label", ""), m.get("origin")
    if (
        not valid_checkpoint_id(cid)
        or not hp.valid_time(time_ms)
        or not isinstance(doc_root, str)
        or file_key(doc_root) != file_key(root)
        or not isinstance(label, str)
        or origin not in ORIGINS
    ):
        return None
    files_raw = m.get("files")
    if not isinstance(files_raw, list) or len(cast(list[Any], files_raw)) > max_files:
        return None
    files: dict[str, FileRecord] = {}
    for item in cast(list[Any], files_raw):
        if not isinstance(item, dict):
            return None
        f = cast(dict[str, Any], item)
        path, noted, pre = f.get("path"), f.get("noted"), f.get("pre")
        if not isinstance(noted, bool) or not hp.safe_entry_path(path, root):
            return None
        p = cast(str, path)
        if rel_under(p, root) is None:
            return None
        files[file_key(p)] = FileRecord(p, _pre_from(pre) if pre is not None else None, noted)
    overflow, saved_ms = m.get("overflow", False), m.get("saved_ms", 0)
    if not isinstance(overflow, bool) or not hp.valid_time(saved_ms):
        return None
    session = m.get("session", "")
    cp = Checkpoint(
        id=cast(str, cid),
        time_ms=cast(int, time_ms),
        project_root=root,
        label=label[:MAX_LABEL_CHARS],
        origin=cast(Origin, origin),
        # a tag that is not one is dropped, not a reason to lose the checkpoint
        session=cast(str, session) if valid_session(session) else "",
    )
    git = _git_from(m.get("git"), root)
    nested = _nested_from(m.get("nested_git"), root, git)
    return CheckpointData(cp, git, files, overflow, cast(int, saved_ms), nested)
