"""The agent changes review store: checkpoints and pre-images (async, wx-free).

See docs/dev/agent-changes.md. The pure model is ``core/agent_changes.py``.

* **Pre-images live in local history** (``LocalHistory.snapshot(..., "agent",
  checkpoint_id=...)``). When history keeps nothing (off, or the file is binary / too big
  for it) they are kept in memory, bounded (:data:`MEMORY_BUDGET`, ``history.max_file_kb``
  per file) and gone after a restart; ``AgentChanges.history_enabled`` /
  ``ChangeSet.history_enabled`` tell the UI. A file whose bytes are kept nowhere is still
  compared by its SHA-256, it just cannot be reverted.
* **Checkpoints** are small JSON files (``core.agent_changes.to_doc``), one per checkpoint,
  placed by the rules local history uses: ``<project>/.untitled/local/agent-changes/`` when
  the project may keep state (``LocalState.store_dir``: eligible, no failed write, no link /
  junction on the way), else ``<data>/agent-changes/<project-id>/``. A checkpoint written
  into a project is **signed** with the session signer (``LocalState.signer``); a file
  there that does not verify (copied in, committed by someone, edited) is ignored — never
  listed, never deleted — and every value of a file that does is checked again
  (``core.agent_changes.from_doc``).
* **Git facts**: ``git status`` of the project's repository — and of every repository
  nested inside the project folder (``repos.nested_repos``, bounded) — is recorded with each
  checkpoint (the git service's runner; nothing is written to a repository): a file the
  innermost repository holding it did not list was clean, its pre-image is the blob at
  that repository's commit.

Threading: every public coroutine must run on the ``AsyncRuntime`` loop. The model is
changed on one writer thread (FIFO: a note and a checkpoint are applied in the order they
were asked) under a lock; a listing's or a checkpoint's files are read and hashed on a few
threads of its own, other file work runs on the loop's default executor, git on the loop,
local history on its own threads. :meth:`AgentChanges.note_changed` is a plain
method, cheap and safe from any thread. No public call raises for an I/O problem (logged,
answered with a neutral result); a wrong argument value raises ``ValueError``.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import threading
import time
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path
from typing import Any

from pathspec import GitIgnoreSpec

from untitled3000 import platform
from untitled3000.core import agent_changes as ac
from untitled3000.core import history_policy as hp
from untitled3000.core.agent_changes import (
    Change,
    ChangeSet,
    Checkpoint,
    CheckpointData,
    FileRecord,
    GitFacts,
    Origin,
    PreImage,
    PreImageKind,
    RevertPlan,
)
from untitled3000.core.async_bridge import DaemonThreadPool
from untitled3000.core.jsonstore import atomic_write_bytes, load_json
from untitled3000.core.paths import default_paths, is_wsl_path, rel_under
from untitled3000.core.project_state import AGENT_CHANGES_DIR, SIGNATURE_KEY, LocalState
from untitled3000.core.settings import Settings
from untitled3000.platform import IS_WINDOWS
from untitled3000.services.agent_changes import blobs
from untitled3000.services.agent_changes.blobs import BlobRef, ByteCache, CommitTree, TreeEntry
from untitled3000.services.agent_changes.repos import RepoScan, nested_repos
from untitled3000.services.git import GitException, GitRepo, GitRunner, GitTimeout, discover
from untitled3000.services.git.parsers import parse_status_v2
from untitled3000.services.local_history import LocalHistory

log = logging.getLogger(__name__)

#: the local-history reason of every version the review keeps
REASON = "agent"
#: pre-images kept in memory when local history keeps nothing (all projects together)
MEMORY_BUDGET = 64 * 1024 * 1024
#: what a new checkpoint reads to record exact pre-images: the files of the previous
#: checkpoint (changed ones first), then the files git lists as changed or untracked
CAPTURE_MAX_FILES = 200
CAPTURE_MAX_BYTES = 32 * 1024 * 1024
#: a current file bigger than this is not hashed: it counts as changed
HASH_LIMIT = 256 * 1024 * 1024
#: a checkpoint file bigger than this is not read
MAX_DOC_BYTES = 16 * 1024 * 1024
#: ... in the project folder (anyone can put files there); a bigger one is written to the
#: data folder instead
PROJECT_DOC_BYTES = 4 * 1024 * 1024
#: checkpoints loaded per place and project (the newest ones that verify)
LOAD_MAX_FILES = 200
#: work bound of one listing: files looked at and bytes read (a project folder full of
#: files that do not verify cannot stall the load; they never count as loaded ones)
LOAD_SCAN_FILES = 2000
LOAD_SCAN_BYTES = 64 * 1024 * 1024
#: mixed into the signed body: a signature of another kind of state never verifies here
SIGN_CONTEXT_KEY = "u3k-sign-context"
SIGN_CONTEXT = "untitled3000 agent-changes checkpoint v1"
STATUS_TIMEOUT = 30.0
#: a git blob bigger than this is not read as a pre-image (unknown, with a reason)
GIT_BLOB_LIMIT = 32 * 1024 * 1024
#: concurrent git / history look-ups of one ``changes`` / ``prefetch`` call
RESOLVE_CONCURRENCY = 8
#: threads reading and hashing the files of a listing or a checkpoint
IO_THREADS = 8
#: files a checkpoint reads ahead of the one whose turn it is
CAPTURE_AHEAD = 2 * IO_THREADS
#: the listing of a whole commit: more output, or longer, and its files are asked for one
#: by one; a listing that failed is not tried again for a while
TREE_MAX_OUTPUT = 8 * 1024 * 1024
TREE_TIMEOUT = 20.0
TREE_RETRY_S = 60.0
#: reading many blobs with one process: the stored bytes (a bigger file is read alone) and
#: files of one, its output (a filter can make a small blob huge), how many run at a time
#: (all callers together), and how often what one left unanswered is tried together again
BATCH_BYTES = 8 * 1024 * 1024
BATCH_FILES = 500
BATCH_OUTPUT = 32 * 1024 * 1024
BATCH_CONCURRENCY = 4
BATCH_ROUNDS = 3
#: characters of folder names on one ``ls-files`` command line
FOLDER_ARGS_CHARS = 8000
#: the nested repositories found in a project are reused by checkpoints for this long
NESTED_TTL_S = 60.0
#: ... a search that failed, timed out or hit a bound only for this long
NESTED_RETRY_S = 10.0
#: the search for nested repositories ends this long after it began (it runs alongside the
#: project repository's status)
SEARCH_BUDGET_S = 6.0
#: the nested repositories' statuses end this long after they began (after the search);
#: what is not done by then is recorded as incomplete. Search + statuses stay well under
#: the prompt gate (``ui/agent_changes/hooks.GATE_TIMEOUT_S``, 20 s)
NESTED_BUDGET_S = 8.0
#: ... per repository (``rev-parse``, ``status``, ``ls-files`` of untracked folders)
NESTED_STATUS_TIMEOUT = 8.0
#: nested repositories whose status runs at the same time
NESTED_CONCURRENCY = 4
#: paths named in one log line about noted files
NOTE_LOG_FILES = 8

type FindRepos = Callable[[str, Sequence[str]], Awaitable[RepoScan]]


def agent_changes_dir() -> Path:
    """``<data dir>/agent-changes`` (``U3K_HOME`` aware)."""
    return default_paths().data_dir / AGENT_CHANGES_DIR


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class _Skip:
    """A file a checkpoint does not capture (too big, unreadable, a folder)."""


SKIP = _Skip()


def _missing(path: str) -> bool:
    """``path`` really does not exist: not even a link pointing nowhere (blocking)."""
    try:
        os.lstat(path)
    except FileNotFoundError, NotADirectoryError:
        return True
    except OSError, ValueError:
        return False
    return False


def escapes(path: str, root: str) -> bool:
    """``path`` (through links / junctions on the way) really lies outside ``root``
    (blocking). A path that cannot be resolved counts as outside."""
    try:
        real = os.path.realpath(path)
        base = os.path.realpath(root)
    except OSError, ValueError:
        return True
    return rel_under(real, base) is None and ac.file_key(real) != ac.file_key(base)


def _read_capped(path: str, max_bytes: int, root: str | None = None) -> bytes | _Skip | None:
    """The bytes of ``path``, None when it does not exist, :data:`SKIP` when it is not a
    regular file, a dangling link, a link leading outside ``root``, unreadable or bigger
    than ``max_bytes`` (blocking)."""
    try:
        st = os.stat(path)
    except FileNotFoundError, NotADirectoryError:
        return None if _missing(path) else SKIP
    except OSError, ValueError:
        return SKIP
    if not os.path.isfile(path) or st.st_size > max_bytes:
        return SKIP
    if root is not None and escapes(path, root):
        return SKIP
    try:
        with open(path, "rb") as f:
            data = f.read(max_bytes + 1)
    except FileNotFoundError:
        return None
    except OSError:
        return SKIP
    return SKIP if len(data) > max_bytes else data


def digest_file(path: str) -> str | None:
    """SHA-256 of the file at ``path`` (blocking); None: it does not exist (or is a folder);
    :data:`~untitled3000.core.agent_changes.UNHASHED`: unreadable or over :data:`HASH_LIMIT`."""
    try:
        st = os.stat(path)
    except FileNotFoundError, NotADirectoryError:
        return None if _missing(path) else ac.UNHASHED  # a dangling link is not "absent"
    except OSError, ValueError:
        return ac.UNHASHED
    if os.path.isdir(path):
        return None
    if st.st_size > HASH_LIMIT:
        return ac.UNHASHED
    h = hashlib.sha256()
    try:
        with open(path, "rb") as f:
            while chunk := f.read(1024 * 1024):
                h.update(chunk)
    except FileNotFoundError:
        return None
    except OSError:
        return ac.UNHASHED
    return h.hexdigest()


def case_insensitive_fs(root: str) -> bool:
    """Whether the file system holding ``root`` ignores case (blocking). Windows: yes,
    except a project inside WSL (a Linux file system); elsewhere probed: a
    folder on the way spelled with swapped case names the same folder (a default macOS
    volume) or not (Linux, a case-sensitive volume)."""
    if IS_WINDOWS:
        return not is_wsl_path(root)
    p = Path(root)
    for q in (p, *p.parents):
        swapped = q.name.swapcase()
        if q.name and swapped != q.name:
            try:
                return os.path.samefile(q, q.with_name(swapped))
            except OSError, ValueError:
                return False
    return False


def _partial_clone(common_dir: Path) -> bool:
    """The repository may lack objects (``git clone --filter``): asking for the size of one
    it lacks makes git download it (blocking)."""
    try:
        with open(common_dir / "config", "rb") as f:
            return b"partialclone" in f.read(1024 * 1024).lower()
    except OSError:
        return False


def _folder_args(folders: Sequence[str]) -> list[list[str]]:
    """``folders`` in groups that fit a command line."""
    out: list[list[str]] = []
    room = 0
    for f in folders:
        if not out or len(f) > room:
            out.append([])
            room = FOLDER_ARGS_CHARS
        out[-1].append(f)
        room -= len(f)
    return out


def _same(a: str | os.PathLike[str], b: str | os.PathLike[str]) -> bool:
    return ac.file_key(a) == ac.file_key(b)


def _dump(doc: Mapping[str, Any]) -> bytes:
    # ensure_ascii: a POSIX file name that is no valid UTF-8 (surrogate escapes) survives
    return json.dumps(doc, ensure_ascii=True, separators=(",", ":")).encode("ascii")


def _log_bad(path: Path, reason: str) -> None:
    """A checkpoint file that cannot be read is left where it is (it may not be ours)."""
    log.warning("agent changes: %s ignored: %s", path, reason)


@dataclass(frozen=True, slots=True)
class _NoFile:
    """A commit holds no file to read at a path: it is proven not there (``reason`` ""), or
    it cannot be told (``reason``)."""

    reason: str = ""

    @property
    def pre_image(self) -> PreImage:
        return PreImage.unknown(self.reason) if self.reason else PreImage.absent("git_blob")


@dataclass(frozen=True, slots=True)
class _NoTree:
    """A commit that cannot be listed: not worth trying again for ``retry_s`` seconds, for
    commit ``head`` ("": for any of the repository)."""

    retry_s: float
    head: str = ""


@dataclass(frozen=True, slots=True)
class _File:
    """The file to read for pre-image ``index`` of a list: ``name`` at commit ``head``."""

    index: int
    head: str
    name: str
    entry: TreeEntry


@dataclass
class _Chain:
    """The checkpoints of one project, oldest first, and the files holding them."""

    root: str
    items: list[CheckpointData] = field(default_factory=lambda: [])
    files: dict[str, list[Path]] = field(default_factory=lambda: {})
    repo: GitRepo | None = None
    repo_known: bool = False
    fold: bool | None = None  # the project's file system ignores case (None: not probed)
    # file_key(nested repository root) -> its repository now (None: not one any more)
    repos: dict[str, GitRepo | None] = field(default_factory=lambda: {})
    nested: tuple[str, ...] | None = None  # nested repository roots found (None: not yet)
    nested_until: float = 0.0  # reused until then (monotonic)
    nested_exclude: tuple[str, ...] = ()  # history.exclude of that search

    def index(self, checkpoint_id: str) -> int | None:
        for i, d in enumerate(self.items):
            if d.checkpoint.id == checkpoint_id:
                return i
        return None


@dataclass(frozen=True, slots=True)
class _Row:
    key: str
    path: str
    base: FileRecord
    base_owner: CheckpointData
    target: FileRecord | None = None
    target_owner: CheckpointData | None = None


class AgentChanges:
    """Checkpoints and pre-images of the agent changes review (see the module docs)."""

    def __init__(
        self,
        history: LocalHistory,
        *,
        base_dir: Path | None = None,
        local_state: LocalState | None = None,
        git_runner: GitRunner | None = None,
        keep: Callable[[], int] = lambda: ac.DEFAULT_KEEP,
        max_files: int = ac.MAX_FILES,
        memory_budget: int = MEMORY_BUDGET,
        is_redirected: Callable[[str | os.PathLike[str]], bool] = platform.is_redirected,
        clock: Callable[[], int] = lambda: int(time.time() * 1000),
        find_repos: FindRepos = nested_repos,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        """``history``: the editor's local history (pre-images go there; its limits and
        exclusion list apply). ``local_state``: decides which projects keep their
        checkpoints in their own folder (None: all in ``base_dir``, default
        ``<data>/agent-changes``). ``git_runner``: git facts at a checkpoint (None: none).
        ``keep()``: checkpoints kept per project, read at every new checkpoint.
        ``find_repos(root, history_exclude)``: the repositories nested in a project."""
        self.history = history
        self.base_dir = base_dir if base_dir is not None else agent_changes_dir()
        self._local = local_state
        self._runner = git_runner
        self._keep = keep
        self._max_files = max_files
        self._memory_budget = memory_budget
        self._is_redirected = is_redirected
        self._clock = clock
        self._find_repos = find_repos
        self._monotonic = monotonic
        #: ``on_pruned(root, ids)``: checkpoints were dropped (any thread; must not block)
        self.on_pruned: Callable[[str, set[str]], None] | None = None
        self._lock = threading.Lock()
        self._chains: dict[str, _Chain] = {}  # file_key(root) -> chain
        self._cp_locks: dict[str, asyncio.Lock] = {}  # file_key(root) -> checkpoint order
        self._owner: dict[str, str] = {}  # checkpoint id -> file_key(root)
        self._memory: dict[str, bytes] = {}  # digest -> bytes
        self._memory_bytes = 0
        self._pending: dict[str, int] = {}  # digest -> stores not yet in a record
        self._dirty: set[str] = set()
        self._flush_queued = False
        self._last_saved = 0
        self._spec: tuple[tuple[str, ...], GitIgnoreSpec] | None = None
        self._warned: set[str] = set()
        # (file_key, digest) of pre-images whose last read failed (git error / time-out)
        self._read_failed: set[tuple[str, str]] = set()
        # what git was asked before (loop thread; see ``blobs``)
        self._bytes = ByteCache()
        self._trees = blobs.TreeCache()
        self._tree_loads: dict[blobs.CommitKey, asyncio.Event] = {}  # commits being listed
        # not listed until (monotonic); commit "": no commit of that repository
        self._no_tree: dict[blobs.CommitKey, float] = {}
        # file_key(root) -> pre-images of the project are being looked for
        self._resolve_locks: dict[str, asyncio.Lock] = {}
        self._prefetch_lock = asyncio.Lock()
        self._batches = asyncio.Semaphore(BATCH_CONCURRENCY)
        self._writer = DaemonThreadPool(1, name="u3k-agent-changes")
        self._file_pool = DaemonThreadPool(IO_THREADS, name="u3k-agent-files")

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        history: LocalHistory,
        *,
        local_state: LocalState | None = None,
        git_runner: GitRunner | None = None,
        base_dir: Path | None = None,
    ) -> AgentChanges:
        return cls(
            history,
            base_dir=base_dir,
            local_state=local_state,
            git_runner=git_runner,
            keep=lambda: ac.keep_from(settings.get),
        )

    def shutdown(self) -> None:
        """Stop the threads (call :meth:`flush` first to keep the last notes)."""
        self._writer.shutdown(wait=False)
        self._file_pool.shutdown(wait=False)

    @property
    def history_enabled(self) -> bool:
        """Local history keeps versions: pre-images survive a restart. False: revert is
        limited (memory only)."""
        try:
            return self.history.limits().enabled
        except Exception:
            log.exception("agent changes: reading the history limits failed")
            return False

    @property
    def max_files(self) -> int:
        """Files one checkpoint tracks (beyond: ``ChangeSet.truncated``)."""
        return self._max_files

    @property
    def history_exclude(self) -> tuple[str, ...]:
        """``history.exclude``: the paths the review never tracks (gitignore-style)."""
        try:
            return tuple(self.history.limits().exclude)
        except Exception:
            log.exception("agent changes: reading the history limits failed")
            return ()

    # ------------------------------------------------------------------ plumbing

    async def _w[T](self, fn: Callable[[], T]) -> T:
        """``fn`` on the writer thread (the only thread that loads chains)."""
        return await asyncio.get_running_loop().run_in_executor(self._writer, fn)

    async def _io[T](self, fn: Callable[[], T]) -> T:
        return await asyncio.get_running_loop().run_in_executor(None, fn)

    def _file_io[T](self, fn: Callable[[], T]) -> asyncio.Future[T]:
        """``fn`` on the threads for a project's files: a few at a time, whoever asks."""
        return asyncio.get_running_loop().run_in_executor(self._file_pool, fn)

    def _warn_once(self, what: str, exc: BaseException) -> None:
        if what not in self._warned:
            self._warned.add(what)
            log.warning("agent changes: %s: %s", what, exc)

    def _spec_now(self) -> GitIgnoreSpec | None:
        try:
            limits = self.history.limits()
        except Exception:
            log.exception("agent changes: reading the history limits failed")
            return None
        cached = self._spec
        if cached is None or cached[0] != limits.exclude:
            cached = (limits.exclude, hp.compile_exclude(limits.exclude))
            self._spec = cached
        return cached[1]

    def _max_file_bytes(self) -> int:
        try:
            return self.history.limits().max_file_bytes
        except Exception:
            return 0

    def _keep_now(self) -> int:
        try:
            return max(1, int(self._keep()))
        except Exception:
            log.exception("agent changes: reading agent_changes.keep_checkpoints failed")
            return ac.DEFAULT_KEEP

    def _data_of(self, checkpoint_id: str) -> CheckpointData | None:
        """The checkpoint's data (call with the lock held)."""
        key = self._owner.get(checkpoint_id)
        chain = self._chains.get(key) if key is not None else None
        if chain is None:
            return None
        i = chain.index(checkpoint_id)
        return chain.items[i] if i is not None else None

    def _chain_of(self, checkpoint_id: str) -> _Chain | None:
        with self._lock:
            key = self._owner.get(checkpoint_id)
            return self._chains.get(key) if key is not None else None

    # ------------------------------------------------------------------ places

    def _project_dir(self, root: str, *, writing: bool) -> Path | None:
        if self._local is None:
            return None
        try:
            return self._local.store_dir(Path(root), AGENT_CHANGES_DIR, writing=writing)
        except Exception:
            log.exception("agent changes: choosing the store location failed")
            return None

    def _data_dir(self, root: str) -> Path:
        return self.base_dir / hp.project_id(root)

    # ------------------------------------------------------------------ loading (writer)

    def _chain_sync(self, root: str) -> _Chain:
        """The project's chain, loaded from disk on first use (writer thread only)."""
        key = ac.file_key(root)
        with self._lock:
            chain = self._chains.get(key)
        if chain is not None:
            return chain
        loaded = self._load_sync(root)
        chain = _Chain(root)
        ordered = sorted(
            loaded.values(), key=lambda v: (v[0].checkpoint.time_ms, v[0].checkpoint.id)
        )
        with self._lock:
            chain.items = [d for d, _ in ordered]
            chain.files = {d.checkpoint.id: paths for d, paths in ordered}
            for d in chain.items:
                self._owner[d.checkpoint.id] = key
            self._chains[key] = chain
        return chain

    def _load_sync(self, root: str) -> dict[str, tuple[CheckpointData, list[Path]]]:
        """Every checkpoint of ``root`` on disk (the project's folder first, then the data
        folder); one found in both places: the copy saved last wins."""
        found: dict[str, tuple[CheckpointData, list[Path]]] = {}
        places: list[tuple[Path, bool]] = []
        proj = self._project_dir(root, writing=False)
        if proj is not None:
            places.append((proj, True))
        places.append((self._data_dir(root), False))
        for folder, foreign in places:
            loaded, budget = 0, LOAD_SCAN_BYTES
            for f in self._listing(folder):
                if loaded >= LOAD_MAX_FILES or budget <= 0:
                    break
                try:
                    size = f.lstat().st_size
                except OSError:
                    continue
                budget -= size
                if size > (PROJECT_DOC_BYTES if foreign else MAX_DOC_BYTES) or budget < 0:
                    continue
                data = self._read_doc(f, root, foreign=foreign)
                if data is None or f.stem != data.checkpoint.id:
                    continue
                loaded += 1
                cur = found.get(data.checkpoint.id)
                if cur is None:
                    found[data.checkpoint.id] = (data, [f])
                else:
                    best = data if data.saved_ms > cur[0].saved_ms else cur[0]
                    found[data.checkpoint.id] = (best, [*cur[1], f])
        return found

    @staticmethod
    def _listing(folder: Path) -> list[Path]:
        try:
            names = os.listdir(folder)
        except OSError:
            return []
        ids = [n[:-5] for n in names if n.endswith(".json") and ac.valid_checkpoint_id(n[:-5])]
        ids.sort(key=lambda i: (ac.id_time(i), i), reverse=True)
        return [folder / f"{i}.json" for i in ids[:LOAD_SCAN_FILES]]

    def _read_doc(self, f: Path, root: str, *, foreign: bool) -> CheckpointData | None:
        """A checkpoint file. ``foreign`` (in the project folder): no link / junction, and
        signed by this installation — anything else is not ours and ignored."""
        if foreign and self._is_redirected(f):
            log.warning("agent changes: %s is a link or junction: ignored", f)
            return None
        limit = PROJECT_DOC_BYTES if foreign else MAX_DOC_BYTES
        doc = load_json(f, max_bytes=limit, max_depth=8, on_bad=_log_bad)
        if doc is None:
            return None
        if foreign and (
            self._local is None
            or not isinstance(doc, dict)
            or not self._local.signer.verify({**doc, SIGN_CONTEXT_KEY: SIGN_CONTEXT})  # pyright: ignore[reportUnknownArgumentType]
        ):
            log.info("agent changes: %s was not written by this editor: ignored", f)
            return None
        return ac.from_doc(doc, root, max_files=self._max_files)

    # ------------------------------------------------------------------ writing (writer)

    def _mark(self, checkpoint_id: str) -> None:
        """The checkpoint changed: write it soon (one write per burst)."""
        with self._lock:
            self._dirty.add(checkpoint_id)
            if self._flush_queued:
                return
            self._flush_queued = True
        try:
            self._writer.submit(self._flush_sync)
        except RuntimeError:  # shut down
            with self._lock:
                self._flush_queued = False

    def _saved_stamp(self) -> int:
        self._last_saved = max(self._clock(), self._last_saved + 1)
        return self._last_saved

    def _flush_sync(self) -> None:
        jobs: list[tuple[_Chain, str, dict[str, Any]]] = []
        with self._lock:
            self._flush_queued = False
            ids = sorted(self._dirty)
            self._dirty.clear()
            for i in ids:
                key = self._owner.get(i)
                chain = self._chains.get(key) if key is not None else None
                data = self._data_of(i)
                if chain is None or data is None:
                    continue
                data.saved_ms = self._saved_stamp()
                jobs.append((chain, i, ac.to_doc(data)))
        for chain, i, doc in jobs:
            try:
                self._write_sync(chain, i, doc)
            except Exception:
                log.exception("agent changes: writing checkpoint %s failed", i)

    def _write_sync(self, chain: _Chain, checkpoint_id: str, doc: dict[str, Any]) -> None:
        """Write one checkpoint: signed into the project's folder when it may keep state,
        else (no signature, a write failed, a link) into the data folder."""
        root = chain.root
        name = f"{checkpoint_id}.json"
        target: Path | None = None
        proj = self._project_dir(root, writing=True)
        if proj is not None and self._local is not None:
            sig = self._local.signer.sign({**doc, SIGN_CONTEXT_KEY: SIGN_CONTEXT})
            body = _dump({**doc, SIGNATURE_KEY: sig}) if sig is not None else b""
            if sig is not None and len(body) <= PROJECT_DOC_BYTES:
                f = proj / name
                try:
                    self._local.ensure(Path(root), AGENT_CHANGES_DIR)
                    if self._is_redirected(f):
                        raise OSError(f"{f} is a link or junction: not written")
                    atomic_write_bytes(f, body)
                    target = f
                except OSError as e:
                    # the project folder cannot be written: the data folder from now on
                    self._local.failed(Path(root), e)
        if target is None:
            f = self._data_dir(root) / name
            try:
                atomic_write_bytes(f, _dump(doc))
                target = f
            except OSError as e:
                self._warn_once(f"cannot write {f.parent}", e)
                return
        with self._lock:
            paths = chain.files.setdefault(checkpoint_id, [])
            if target not in paths:
                paths.append(target)

    def _prune_sync(self, chain: _Chain) -> int:
        """Drop all but the newest ``keep()`` checkpoints and delete their files."""
        keep = self._keep_now()
        with self._lock:
            drop = set(ac.prune_plan([d.checkpoint for d in chain.items], keep))
            if not drop:
                return 0
            chain.items = [d for d in chain.items if d.checkpoint.id not in drop]
            doomed = [f for i in drop for f in chain.files.pop(i, [])]
            for i in drop:
                self._owner.pop(i, None)
                self._dirty.discard(i)
            self._gc_memory_locked()
        for f in doomed:
            try:
                f.unlink()  # a link (put there meanwhile) is removed, not followed
            except FileNotFoundError:
                pass
            except OSError as e:
                log.warning("agent changes: cannot delete %s: %s", f, e)
        if self.on_pruned is not None:
            try:
                self.on_pruned(chain.root, set(drop))
            except Exception:
                log.exception("agent changes: the prune listener failed")
        return len(drop)

    def _memory_users_locked(self) -> dict[str, int]:
        """digest -> time of the newest checkpoint whose record keeps it in memory."""
        newest: dict[str, int] = {}
        for chain in self._chains.values():
            for d in chain.items:
                t = d.checkpoint.time_ms
                for r in d.files.values():
                    if r.pre is not None and r.pre.where == "memory" and r.pre.digest:
                        newest[r.pre.digest] = max(newest.get(r.pre.digest, t), t)
        return newest

    def _gc_memory_locked(self) -> None:
        """Free bytes no record (and no store on its way into one) uses any more."""
        used = self._memory_users_locked()
        for digest in [d for d in self._memory if d not in used and d not in self._pending]:
            self._memory_bytes -= len(self._memory.pop(digest))

    def _evict_locked(self, need: int, before_ms: int) -> None:
        """Make room for ``need`` more bytes: unused bytes first, then the bytes of the
        oldest checkpoints, only those older than ``before_ms`` (their pre-images then read
        as lost)."""
        self._gc_memory_locked()
        if self._memory_bytes + need <= self._memory_budget:
            return
        users = self._memory_users_locked()
        for digest in sorted(users, key=lambda k: users[k]):
            if self._memory_bytes + need <= self._memory_budget or users[digest] >= before_ms:
                break
            if digest in self._memory and digest not in self._pending:
                self._memory_bytes -= len(self._memory.pop(digest))

    def _settle(self, pres: Iterable[PreImage]) -> None:
        """The stores of ``pres`` reached their records (or failed to): free what is unused."""
        with self._lock:
            for pre in pres:
                if pre.where == "memory" and pre.digest in self._pending:
                    left = self._pending[pre.digest] - 1
                    if left > 0:
                        self._pending[pre.digest] = left
                    else:
                        del self._pending[pre.digest]
            self._gc_memory_locked()

    # ------------------------------------------------------------------ pre-images

    def _remember(self, digest: str, data: bytes, time_ms: int) -> bool:
        """Keep ``data`` in memory for a checkpoint of ``time_ms`` (within
        ``history.max_file_kb`` and the budget, making room from older checkpoints)."""
        per_file = self._max_file_bytes()
        with self._lock:
            if len(data) > per_file or len(data) > self._memory_budget:
                return False
            if digest not in self._memory:
                self._evict_locked(len(data), time_ms)
                if self._memory_bytes + len(data) > self._memory_budget:
                    return False
                self._memory[digest] = data
                self._memory_bytes += len(data)
            self._pending[digest] = self._pending.get(digest, 0) + 1
            return True

    async def _store(
        self,
        cp: Checkpoint,
        path: str,
        data: bytes,
        kind: PreImageKind,
        *,
        encoding_info: Mapping[str, Any] | None = None,
        history: bool = True,
    ) -> PreImage:
        """Keep ``data`` as a pre-image of ``path``: in local history (``history`` and it is
        on and takes the file), else in memory, else nowhere (digest only)."""
        digest = _sha(data)
        if history and self.history_enabled:
            try:
                sid = await self.history.snapshot(
                    path, data, REASON, checkpoint_id=cp.id, encoding_info=encoding_info
                )
            except Exception:
                log.exception("agent changes: keeping a version failed")
                sid = None
            if sid is not None:
                return PreImage(kind, True, digest, len(data), "history", snapshot_id=sid)
        if self._remember(digest, data, cp.time_ms):
            return PreImage(kind, True, digest, len(data), "memory")
        return PreImage(kind, True, digest, len(data), "", reason=ac.REASON_NOT_KEPT)

    def _present(self, pre: PreImage) -> PreImage:
        """``pre`` as the UI sees it: memory that is gone (a restart) cannot be restored."""
        if pre.where == "memory":
            with self._lock:
                there = pre.digest in self._memory
            if not there:
                return replace(pre, where="", reason=ac.REASON_LOST)
        return pre

    async def _image_bytes(self, checkpoint_id: str, pre: PreImage, path: str) -> bytes | None:
        """The bytes of ``pre``, checked against its size and digest (those in the byte
        cache are kept under their digest: they are what was recorded)."""
        if pre.exists is not True or pre.digest is None:
            return None
        data: bytes | None = None
        cached = self._bytes.get(pre.digest)
        failed_key = (ac.file_key(path), pre.digest)
        try:
            if pre.where == "memory":
                with self._lock:
                    data = self._memory.get(pre.digest)
            elif pre.where == "history" and pre.snapshot_id is not None:
                data = cached if cached is not None else await self.history.read(pre.snapshot_id)
            elif pre.where == "git" and pre.git_oid is not None and pre.git_path is not None:
                repo = await self._git_source(checkpoint_id, pre, path)
                if repo is not None:
                    # the stored size first: a blob over the cap is never read into memory
                    entry = await self._tree_entry(repo, pre.git_oid, pre.git_path)
                    if (
                        entry is not None
                        and entry.type == "blob"
                        and entry.size is not None
                        and entry.size <= GIT_BLOB_LIMIT
                    ):
                        data = cached
                        if data is None:
                            data = await self._show_checked_out(repo, pre.git_oid, pre.git_path)
        except GitException as e:
            log.info("agent changes: reading a git blob failed: %s", e)
            self._read_failed.add(failed_key)
            return None
        except Exception:
            log.exception("agent changes: reading a pre-image failed")
            self._read_failed.add(failed_key)
            return None
        self._read_failed.discard(failed_key)
        if data is None or len(data) != pre.size:
            return None  # gone (pruned) or not what was recorded
        if data is cached:  # kept under its digest
            return data
        got = data
        if await self._io(lambda: _sha(got)) != pre.digest:
            return None
        if pre.where != "memory":
            self._bytes.put(pre.digest, got)
        return got

    async def _git_source(self, checkpoint_id: str, pre: PreImage, path: str) -> GitRepo | None:
        """The repository to read the git pre-image ``pre`` of ``path`` from: only the one
        the facts were taken in (the one holding the file now), and only that repository's
        commit at the checkpoint. None: it cannot be read from git any more."""
        chain = self._chain_of(checkpoint_id)
        with self._lock:
            owner = self._data_of(checkpoint_id)
        found = owner.git_for(path) if owner is not None else None
        if chain is None or owner is None or found is None or pre.git_oid != found[0].head:
            return None
        repo = await self._repo_for(chain, owner, found[0])
        return repo if repo is not None and _same(repo.root, found[0].repo_root) else None

    async def prefetch(self, changes: Sequence[Change]) -> None:
        """Read the pre-images (and recorded targets) of ``changes`` into the byte cache
        with as few git processes as possible, so that showing them
        (:meth:`pre_image_bytes`, :meth:`target_bytes`) is fast. At most what the cache
        holds, the first ones first. Best effort: never raises, what it could not read is
        read when it is asked for. One at a time: a second call finds what the first read."""
        try:
            async with self._prefetch_lock:
                await self._prefetch(changes)
        except Exception:
            log.exception("agent changes: reading pre-images ahead failed")

    async def _prefetch(self, changes: Sequence[Change]) -> None:
        wanted: dict[str, tuple[str, PreImage, str]] = {}  # digest -> checkpoint, image, path
        room = self._bytes.budget
        for c in changes:
            images = [(c.checkpoint_id, c.pre_image)]
            if c.target is not None and c.target_checkpoint_id is not None:
                images.append((c.target_checkpoint_id, c.target))
            for cp_id, pre in images:
                if pre.exists is not True or pre.digest is None or pre.digest in wanted:
                    continue
                cost = ByteCache.cost(pre.size or 0)
                if pre.where not in ("history", "git") or cost > room:
                    continue
                room -= cost
                wanted[pre.digest] = (cp_id, pre, c.path)
        # (looked up: the ones there already become the newest, nothing here pushes them out)
        todo = {d: v for d, v in wanted.items() if self._bytes.get(d) is None}
        gate = asyncio.Semaphore(RESOLVE_CONCURRENCY)

        async def from_history(digest: str, snapshot_id: str) -> None:
            async with gate:
                data = await self.history.read(snapshot_id)
            if data is not None and await self._io(lambda: _sha(data)) == digest:
                self._bytes.put(digest, data)

        await asyncio.gather(
            self._prefetch_git([v for v in todo.values() if v[1].where == "git"], set(todo), gate),
            *(
                from_history(d, pre.snapshot_id)
                for d, (_, pre, _) in todo.items()
                if pre.where == "history" and pre.snapshot_id is not None
            ),
        )

    async def _prefetch_git(
        self, images: list[tuple[str, PreImage, str]], digests: set[str], gate: asyncio.Semaphore
    ) -> None:
        """The git part of :meth:`prefetch`, by the same rules as :meth:`_image_bytes`."""

        async def find(cp_id: str, pre: PreImage, path: str) -> tuple[GitRepo, BlobRef] | None:
            if pre.git_oid is None or pre.git_path is None:
                return None
            try:
                async with gate:
                    repo = await self._git_source(cp_id, pre, path)
                    if repo is None:
                        return None
                    entry = await self._tree_entry(repo, pre.git_oid, pre.git_path)
            except GitException as e:
                log.info("agent changes: looking for a git blob failed: %s", e)
                return None
            ref = blobs.batch_ref(entry, pre.git_path, BATCH_BYTES) if entry is not None else None
            return (repo, ref) if ref is not None else None

        # one file of every repository first: that finds the repository for the others
        firsts: dict[str, tuple[str, PreImage, str]] = {}
        with self._lock:
            for image in images:
                owner = self._data_of(image[0])
                at = owner.git_for(image[2]) if owner is not None else None
                if at is not None:
                    firsts.setdefault(ac.file_key(at[0].repo_root), image)
        await asyncio.gather(*(find(*image) for image in firsts.values()))
        refs: dict[str, tuple[GitRepo, dict[BlobRef, None]]] = {}
        for got in await asyncio.gather(*(find(*image) for image in images)):
            if got is not None:
                refs.setdefault(ac.file_key(got[0].root), (got[0], {}))[1][got[1]] = None

        def take(_ref: BlobRef, digest: str, data: bytes) -> None:
            if digest in digests:
                self._bytes.put(digest, data)

        await asyncio.gather(
            *(self._read_blobs(repo, list(some), take) for repo, some in refs.values())
        )

    # ------------------------------------------------------------------ git

    async def _folds(self, chain: _Chain) -> bool:
        """The project's file system ignores case (probed once, off the loop)."""
        if chain.fold is None:
            chain.fold = await self._io(lambda: case_insensitive_fs(chain.root))
        return chain.fold

    async def _repo(self, chain: _Chain, *, refresh: bool = False) -> GitRepo | None:
        """The repository holding the project (loop thread; cached per project)."""
        if self._runner is None:
            return None
        if chain.repo_known and not refresh:
            return chain.repo
        try:
            loc = await discover(chain.root, self._runner)
        except Exception as e:
            log.info("agent changes: no git repository for %s: %s", chain.root, e)
            loc = None
        chain.repo = GitRepo(self._runner, *loc) if loc is not None else None
        chain.repo_known = True
        return chain.repo

    async def _repo_at(
        self, chain: _Chain, repo_root: str, *, refresh: bool = False
    ) -> GitRepo | None:
        """The repository whose top is ``repo_root`` (a nested one; cached per project).
        None: there is none now (no repository, or ``repo_root`` lies in another one)."""
        if self._runner is None:
            return None
        key = ac.file_key(repo_root)
        if not refresh and key in chain.repos:
            return chain.repos[key]
        try:
            loc = await discover(repo_root, self._runner)
        except Exception as e:
            log.info("agent changes: no git repository at %s: %s", repo_root, e)
            loc = None
        repo = (
            GitRepo(self._runner, *loc) if loc is not None and _same(loc.root, repo_root) else None
        )
        chain.repos[key] = repo
        return repo

    async def _repo_for(
        self, chain: _Chain, owner: CheckpointData, git: GitFacts
    ) -> GitRepo | None:
        """The repository to read ``git``'s blobs from: the project's (the one ``discover``
        finds for the project root) for the root facts, else the nested one."""
        if git is owner.git:
            return await self._repo(chain)
        return await self._repo_at(chain, git.repo_root)

    async def _nested_roots(self, chain: _Chain, timeout: float) -> tuple[str, ...]:
        """The repositories nested in the project, found again when the last search is older
        than :data:`NESTED_TTL_S` — :data:`NESTED_RETRY_S` when it failed, was cut short by
        ``timeout`` or hit a bound — or ``history.exclude`` changed since."""
        now = self._monotonic()
        exclude = self.history_exclude
        if (
            chain.nested is not None
            and now < chain.nested_until
            and chain.nested_exclude == exclude
        ):
            return chain.nested
        try:
            async with asyncio.timeout(max(0.0, timeout)):
                found = await self._find_repos(chain.root, exclude)
        except TimeoutError:
            log.info("agent changes: looking for repositories in %s took too long", chain.root)
            found = RepoScan((), False)
        except Exception:
            log.exception("agent changes: looking for repositories in %s failed", chain.root)
            found = RepoScan((), False)
        spec = self._spec_now()
        roots = tuple(
            dict.fromkeys(
                hp.display_path(r)
                for r in found.roots
                if ac.tracked_rel(hp.display_path(r), chain.root, spec) is not None
            )
        )[: ac.MAX_NESTED_REPOS]
        if not found.complete:
            log.info("agent changes: the search for repositories in %s is incomplete", chain.root)
        chain.nested, chain.nested_exclude = roots, exclude
        chain.nested_until = now + (NESTED_TTL_S if found.complete else NESTED_RETRY_S)
        return roots

    async def _git_facts(
        self, chain: _Chain
    ) -> tuple[GitFacts | None, tuple[GitFacts, ...], list[tuple[GitFacts, list[str]]]]:
        """``git status`` now of the project's repository and of the repositories nested in
        the project: the facts to keep (root, nested) and, per repository, the paths of
        changed / untracked files (repository-relative) worth capturing. The project
        repository's status runs alongside the search and the nested statuses (each with its
        own bound). A nested repository whose status cannot be had in time is recorded with
        incomplete facts: nothing vouches for its files (never the outer repository). A linked
        worktree of the project's own repository is no separate one: skipped."""
        if self._runner is None:
            return None, (), []
        known = chain.repo
        finding = asyncio.ensure_future(self._repo(chain, refresh=True))

        async def find_top() -> GitRepo | None:
            return await finding

        async def outer() -> tuple[GitFacts, list[str]] | None:
            return await self._fresh_status(known, find_top)

        async def inner() -> list[tuple[GitFacts, list[str]]]:
            roots, top_repo = await asyncio.gather(
                self._nested_roots(chain, SEARCH_BUDGET_S), find_top()
            )
            if top_repo is not None:
                roots = tuple(r for r in roots if not _same(r, top_repo.root))
            loop = asyncio.get_running_loop()
            deadline = loop.time() + NESTED_BUDGET_S
            gate = asyncio.Semaphore(NESTED_CONCURRENCY)

            def linked(repo: GitRepo | None) -> bool:
                """A linked worktree of the project's repository."""
                return (
                    repo is not None
                    and top_repo is not None
                    and _same(repo.common_dir, top_repo.common_dir)
                )

            async def nested(root: str) -> tuple[GitFacts, list[str]] | None:
                got: tuple[GitFacts, list[str]] | None = None
                skip = False

                async def find() -> GitRepo | None:
                    nonlocal skip
                    repo = await self._repo_at(chain, root, refresh=True)
                    skip = linked(repo)
                    return None if skip else repo

                async with gate:
                    left = min(NESTED_STATUS_TIMEOUT, deadline - loop.time())
                    before = chain.repos.get(ac.file_key(root))
                    if linked(before):
                        before = None
                    try:
                        async with asyncio.timeout(max(0.0, left)):
                            got = await self._fresh_status(before, find)
                    except TimeoutError:
                        log.info("agent changes: git status of %s took too long", root)
                    except Exception:
                        log.exception("agent changes: git status of %s failed", root)
                if skip:
                    return None
                if got is None or not _same(got[0].repo_root, root):
                    return GitFacts(root, None, (), complete=False), []
                return got

            done = await asyncio.gather(*(nested(r) for r in roots))
            return [d for d in done if d is not None]

        try:
            root_got, inner_got = await asyncio.gather(outer(), inner())
        finally:
            finding.cancel()
        top = root_got[0] if root_got is not None else None
        captures = ([root_got] if root_got is not None else []) + inner_got
        return top, tuple(f for f, _ in inner_got), captures

    async def _fresh_status(
        self, known: GitRepo | None, find: Callable[[], Awaitable[GitRepo | None]]
    ) -> tuple[GitFacts, list[str]] | None:
        """The status of the repository ``find()`` finds now. ``known``: the one found last
        time — its status is asked for meanwhile, and counts when it is still the one."""
        early = asyncio.ensure_future(self._status(known)) if known is not None else None
        try:
            repo = await find()
            if repo is None:
                return None
            if (
                early is not None
                and known is not None
                and _same(repo.root, known.root)
                and _same(repo.git_dir, known.git_dir)
                and _same(repo.common_dir, known.common_dir)
            ):
                return await early
            return await self._status(repo)
        finally:
            if early is not None and not early.done():
                early.cancel()
                await asyncio.wait([early])  # its git is gone when this returns

    async def _status(self, repo: GitRepo) -> tuple[GitFacts, list[str]] | None:
        """``git status`` of ``repo`` now: its facts and the paths of changed / untracked
        files (repository-relative) worth capturing. None: it failed."""
        try:
            out = await repo.git(
                "status",
                "--porcelain=v2",
                "-z",
                "--branch",
                "--untracked-files=normal",
                "--ignored=matching",
                timeout=STATUS_TIMEOUT,
            )
            st = parse_status_v2(out.stdout)
        except GitException as e:
            log.info("agent changes: git status failed in %s: %s", repo.root, e)
            return None
        except Exception:
            log.exception("agent changes: git status failed")
            return None
        dirty, complete = ac.git_dirty((e.path, e.orig_path) for e in st.entries)
        capture = [
            e.path
            for e in st.entries
            if e.kind != "ignored" and not e.path.endswith("/") and e.submodule is None
        ]
        # a staged rename / copy (``git mv a b``): the old path too — a rename deletes it
        capture += [
            e.orig_path
            for e in st.entries
            if e.orig_path and e.submodule is None and e.orig_path not in capture
        ]
        # a wholly untracked folder is listed as "dir/": its files are captured too
        folders = [e.path for e in st.entries if e.kind == "untracked" and e.path.endswith("/")]
        for some in _folder_args(folders):
            if len(capture) >= CAPTURE_MAX_FILES:
                break
            try:
                out = await repo.git(
                    "ls-files",
                    "-z",
                    "--others",
                    "--exclude-standard",
                    "--",
                    *(":(literal)" + folder for folder in some),
                    timeout=STATUS_TIMEOUT,
                )
            except GitException as e:
                log.info("agent changes: listing %s failed: %s", ", ".join(some), e)
                continue
            for raw in out.stdout.split(b"\0"):
                if raw and len(capture) < CAPTURE_MAX_FILES:
                    capture.append(raw.decode("utf-8", "surrogateescape"))
        facts = GitFacts(hp.display_path(repo.root), st.branch.oid, dirty, complete)
        return facts, capture

    async def _commit_tree(self, repo: GitRepo, head: str) -> CommitTree | None:
        """Everything in commit ``head``, listed with one process and kept; None: it cannot
        be had so (no such commit, too much, too slow, a partial clone): ask per path."""
        key = (ac.file_key(repo.root), head)
        while True:
            tree = self._trees.tree(key)
            if tree is not None:
                return tree
            now, never = self._monotonic(), float("-inf")
            if now < max(self._no_tree.get(k, never) for k in (key, (key[0], ""))):
                return None
            loading = self._tree_loads.get(key)
            if loading is None:
                break
            await loading.wait()  # (one that was cancelled leaves it to the next)
        done = self._tree_loads[key] = asyncio.Event()
        try:
            tree = await self._load_tree(repo, head)
            if isinstance(tree, CommitTree):
                self._trees.add_tree(key, tree)
                return tree
            if len(self._no_tree) >= blobs.ENTRIES_KEPT:
                self._no_tree.clear()
            self._no_tree[key[0], tree.head] = self._monotonic() + tree.retry_s
            return None
        finally:
            del self._tree_loads[key]
            done.set()

    async def _load_tree(self, repo: GitRepo, head: str) -> CommitTree | _NoTree:
        if await self._io(lambda: _partial_clone(repo.common_dir)):
            return _NoTree(float("inf"))  # the sizes of all files: each would be downloaded
        try:
            out = await repo.runner.run(
                ["ls-tree", "-r", "-t", "-z", "-l", f"{head}^{{commit}}"],
                cwd=repo.root,
                timeout=TREE_TIMEOUT,
                max_output=TREE_MAX_OUTPUT,
            )
        except GitException as e:
            log.info("agent changes: listing commit %s of %s failed: %s", head, repo.root, e)
            return _NoTree(TREE_RETRY_S, "" if isinstance(e, GitTimeout) else head)
        if out.cut:
            log.info("agent changes: commit %s of %s is too big to list", head, repo.root)
            return _NoTree(float("inf"))
        if out.stdout and not out.stdout.endswith(b"\0"):  # a name missing here = "absent"
            log.warning("agent changes: the listing of commit %s is cut short", head)
            return _NoTree(TREE_RETRY_S, head)
        return await self._io(lambda: CommitTree(out.stdout))

    async def _commit_exists(self, repo: GitRepo, head: str) -> bool:
        """``head`` is a commit of the repository. Raises :class:`GitException`."""
        if await self._commit_tree(repo, head) is not None:
            return True
        ok = await repo.git("cat-file", "-e", f"{head}^{{commit}}", ok=(0, 1, 128))
        return ok.returncode == 0

    async def _tree_entry(self, repo: GitRepo, head: str, rel: str) -> TreeEntry | None:
        """The entry named exactly ``rel`` in commit ``head`` (``blob``, ``tree``,
        ``commit`` = a submodule's gitlink; size for blobs), None: no such entry. Raises
        :class:`GitException`."""
        key = (ac.file_key(repo.root), head)
        entry = self._trees.entry(key, rel)
        if entry is not None:
            return entry
        tree = await self._commit_tree(repo, head)
        if tree is not None:
            entry = tree.entry(rel)
        else:
            out = await repo.git("ls-tree", "-z", "-l", head, "--", rel)
            entry = blobs.find_entry(out.stdout, rel)
        if entry is not None:
            self._trees.add_entry(key, rel, entry)
        return entry

    async def _case_variant(
        self, repo: GitRepo, head: str, parent: str, rel: str
    ) -> tuple[str, TreeEntry] | None:
        """An entry of folder ``parent`` at ``head`` whose name differs from ``rel`` only in
        case (case-insensitive file systems only). Raises :class:`GitException`."""
        tree = await self._commit_tree(repo, head)
        if tree is None:
            args = ["ls-tree", "-z", "-l", head]
            if parent:
                args += ["--", parent + "/"]
            out = await repo.git(*args)
            tree = await self._io(lambda: CommitTree(out.stdout))
        return tree.variant(parent, rel)

    async def _locate(
        self, repo: GitRepo, head: str, rel: str, *, fold: bool
    ) -> _NoFile | tuple[str, TreeEntry]:
        """The file ``rel`` of commit ``head`` (which exists): its name there and its entry,
        a blob that may be read. "The file did not exist" is concluded only from a positive
        check: the nearest existing folder above ``rel`` is a folder of that commit (not a
        submodule) holding no such name — on a case-insensitive file system (``fold``) no
        name differing only in case either. Anything else (a submodule, a blob over
        :data:`GIT_BLOB_LIMIT`) gives a reason, never "absent". Raises
        :class:`GitException`."""
        name = rel
        entry = await self._tree_entry(repo, head, rel)
        if entry is None:
            parts = rel.split("/")
            for i in range(len(parts) - 1, -1, -1):
                folder = "/".join(parts[:i])
                above = (
                    await self._tree_entry(repo, head, folder)
                    if folder
                    else TreeEntry("tree", None)
                )
                if above is None:
                    parent = "/".join(parts[: i - 1])
                    if fold and await self._case_variant(repo, head, parent, folder):
                        # the folder is there, spelled differently: cannot tell
                        return _NoFile(ac.REASON_GIT_UNREADABLE)
                    continue  # missing too: look further up
                if above.type != "tree":  # a submodule (or a file) on the way
                    return _NoFile(ac.REASON_GIT_SUBMODULE)
                if fold and i == len(parts) - 1:
                    variant = await self._case_variant(repo, head, folder, rel)
                    if variant is not None:
                        name, entry = variant
                        break
                return _NoFile()
        if entry is None:
            return _NoFile()
        if entry.type != "blob":
            return _NoFile(ac.REASON_GIT_SUBMODULE)
        if entry.size is None or entry.size > GIT_BLOB_LIMIT:
            return _NoFile(ac.REASON_TOO_BIG)
        return name, entry

    async def _locate_all(
        self, repo: GitRepo, head: str, rels: Sequence[str], gate: asyncio.Semaphore, *, fold: bool
    ) -> list[_NoFile | tuple[str, TreeEntry]]:
        """:meth:`_locate` of every one of ``rels``; a git error gives a reason."""
        unreadable = _NoFile(ac.REASON_GIT_UNREADABLE)
        try:
            async with gate:
                exists = await self._commit_exists(repo, head)
        except GitException as e:
            log.info("agent changes: git commit %s of %s: %s", head, repo.root, e)
            exists = False
        if not exists:
            return [unreadable] * len(rels)

        async def one(rel: str) -> _NoFile | tuple[str, TreeEntry]:
            try:
                async with gate:
                    return await self._locate(repo, head, rel, fold=fold)
            except GitException as e:
                log.info("agent changes: git blob of %s: %s", rel, e)
                return unreadable

        return list(await asyncio.gather(*(one(r) for r in rels)))

    async def _read_blobs(
        self,
        repo: GitRepo,
        refs: Sequence[BlobRef],
        take: Callable[[BlobRef, str, bytes], None],
    ) -> None:
        """Read ``refs`` (``blobs.batch_ref``) with as few processes as their size allows:
        ``take(ref, SHA-256, bytes)`` for each one read. The others (git did not answer, a
        filter failed) are the caller's to read one by one (:meth:`_show_checked_out`)."""
        try:
            config = await self._checkout_config(repo)
        except GitException as e:
            log.info("agent changes: reading git blobs of %s failed: %s", repo.root, e)
            return

        async def read(some: list[BlobRef]) -> list[BlobRef]:
            """One process; returns the refs worth another one."""
            async with self._batches:
                try:
                    got = await repo.read_blobs(
                        [(r.oid, r.path) for r in some], config=config, max_output=BATCH_OUTPUT
                    )
                except GitException as e:
                    log.info("agent changes: reading git blobs of %s failed: %s", repo.root, e)
                    return []
                digests = await self._io(lambda: {i: _sha(data) for i, data in got.items()})
                for i, data in got.items():
                    take(some[i], digests[i], data)
            left = [r for i, r in enumerate(some) if i not in got]
            return left[1:]  # the first one is what it stopped at

        todo = list(refs)
        for _ in range(BATCH_ROUNDS):
            if not todo:
                return
            parts = blobs.chunks(todo, BATCH_BYTES, BATCH_FILES)
            todo = [r for left in await asyncio.gather(*(read(p) for p in parts)) for r in left]

    async def _checkout_config(self, repo: GitRepo) -> dict[str, str] | None:
        """Settings to read blobs with so that they come out as the checkout's own git
        writes them (``cat-file --filters``). A repository on a WSL path was checked out by
        the Linux git of the distribution; when Git for Windows reads it (``git.wsl_mode``
        "windows", or the fallback) it converts like a Linux git: ``core.eol=lf`` and
        ``core.autocrlf`` = the repository's own value, else false — the Windows system /
        global ``autocrlf`` does not apply; ``.gitattributes`` (``eol=crlf``, ``-text``,
        filters) still does. None: as it is. Raises :class:`GitException`."""
        runner = self._runner
        if (
            runner is None
            or not is_wsl_path(repo.root)
            or await runner.wsl_target(repo.root) is not None
        ):
            return None
        local = await repo.git("config", "--local", "--get", "core.autocrlf", ok=(0, 1))
        value = local.stdout.decode("utf-8", "replace").strip() if local.returncode == 0 else ""
        return {"core.eol": "lf", "core.autocrlf": value or "false"}

    async def _show_checked_out(self, repo: GitRepo, head: str, name: str) -> bytes | None:
        """The blob of ``name`` at ``head`` as the checkout's own git writes it
        (:meth:`_checkout_config`). None: git could not (e.g. a required smudge filter
        failed). Raises :class:`GitException`."""
        config = await self._checkout_config(repo)
        return await repo.show(head, name, filters=True, config=config)

    # ------------------------------------------------------------------ resolving

    async def _resolve_all(
        self, chain: _Chain, wanted: Sequence[tuple[CheckpointData, str]]
    ) -> list[PreImage]:
        """The content of noted files at their checkpoints (``(owner, path)``), found
        afterwards: the git blob when the innermost repository holding the file said it was
        clean then (``git_blob``; not in that commit = it did not exist), else the newest
        local-history version at or before the checkpoint whose reason says it was the
        file's content on disk (``core.agent_changes.BASELINE_REASONS``: ``history``), else
        ``unknown``. Git is asked about all of them together."""
        gate = asyncio.Semaphore(RESOLVE_CONCURRENCY)
        from_git = await self._git_pre_images(chain, wanted, gate)

        async def one(i: int, owner: CheckpointData, path: str) -> PreImage:
            pre = from_git.get(i, PreImage.unknown())
            if pre.known:
                return pre
            async with gate:
                return await self._history_pre_image(owner, path) or pre

        return list(await asyncio.gather(*(one(i, o, p) for i, (o, p) in enumerate(wanted))))

    async def _history_pre_image(self, owner: CheckpointData, path: str) -> PreImage | None:
        try:
            limit = owner.checkpoint.time_ms
            entry = next(
                (
                    e
                    for e in await self.history.timeline(path)
                    if e.time_ms <= limit and e.reason in ac.BASELINE_REASONS
                ),
                None,
            )
            data = await self.history.read(entry.id) if entry is not None else None
        except Exception:
            log.exception("agent changes: reading local history failed")
            return None
        if entry is None or data is None or _sha(data) != entry.blob:
            return None
        self._bytes.put(entry.blob, data)
        return PreImage("history", True, entry.blob, len(data), "history", snapshot_id=entry.id)

    async def _git_pre_images(
        self,
        chain: _Chain,
        wanted: Sequence[tuple[CheckpointData, str]],
        gate: asyncio.Semaphore,
    ) -> dict[int, PreImage]:
        """Index in ``wanted`` → what git says (possibly unknown, with a reason); not there:
        git does not vouch for the file. One listing per commit and, usually, one process
        for all the blobs of a repository."""
        if self._runner is None:
            return {}
        fold = await self._folds(chain)
        # (the project's own repository?, file_key(root)) -> commit -> (index, path there)
        asked: dict[tuple[bool, str], dict[str | None, list[tuple[int, str]]]] = {}
        facts: dict[tuple[bool, str], tuple[CheckpointData, GitFacts]] = {}
        for i, (owner, path) in enumerate(wanted):
            found = owner.git_for(path)
            if found is None or not found[0].clean(found[1], fold=fold):
                continue
            git, rel = found
            key = (git is owner.git, ac.file_key(git.repo_root))
            facts.setdefault(key, (owner, git))
            asked.setdefault(key, {}).setdefault(git.head, []).append((i, rel))
        out: dict[int, PreImage] = {}

        async def ask(key: tuple[bool, str]) -> None:
            owner, git = facts[key]
            repo = await self._repo_for(chain, owner, git)
            if repo is None or not _same(repo.root, git.repo_root):
                return
            files: list[_File] = []

            async def locate(head: str, items: list[tuple[int, str]]) -> None:
                rels = [rel for _, rel in items]
                places = await self._locate_all(repo, head, rels, gate, fold=fold)
                for (i, _), place in zip(items, places, strict=True):
                    if isinstance(place, _NoFile):
                        out[i] = place.pre_image
                    else:
                        files.append(_File(i, head, *place))

            for i, _ in asked[key].get(None, []):  # no commit yet and not untracked
                out[i] = PreImage.absent("git_blob")
            await asyncio.gather(*(locate(h, v) for h, v in asked[key].items() if h is not None))
            out.update(await self._read_files(repo, files, gate))

        await asyncio.gather(*(ask(key) for key in asked))
        return out

    async def _read_files(
        self, repo: GitRepo, files: Sequence[_File], gate: asyncio.Semaphore
    ) -> dict[int, PreImage]:
        """``_File.index`` → its ``git_blob`` pre-image; the bytes stay in the cache."""
        refs = {f.index: blobs.batch_ref(f.entry, f.name, BATCH_BYTES) for f in files}
        read: dict[BlobRef, tuple[str, int]] = {}

        def take(ref: BlobRef, digest: str, data: bytes) -> None:
            self._bytes.put(digest, data)
            read[ref] = (digest, len(data))

        together = list(dict.fromkeys(r for r in refs.values() if r is not None))
        if len(together) > 1:
            await self._read_blobs(repo, together, take)

        async def one(f: _File) -> PreImage:
            ref = refs[f.index]
            got = read.get(ref) if ref is not None else None
            if got is None:
                try:
                    async with gate:
                        data = await self._show_checked_out(repo, f.head, f.name)
                except GitException as e:
                    log.info("agent changes: git blob of %s: %s", f.name, e)
                    data = None
                if data is None:
                    return PreImage.unknown(ac.REASON_GIT_UNREADABLE)
                content = data
                got = (await self._io(lambda: _sha(content)), len(content))
                self._bytes.put(got[0], content)
            digest, size = got
            return PreImage("git_blob", True, digest, size, "git", git_oid=f.head, git_path=f.name)

        pres = await asyncio.gather(*(one(f) for f in files))
        return {f.index: pre for f, pre in zip(files, pres, strict=True)}

    def _store_resolved(self, found: list[tuple[str, str, PreImage]]) -> None:
        touched: set[str] = set()
        with self._lock:
            for cp_id, key, pre in found:
                data = self._data_of(cp_id)
                if data is not None and data.resolve(key, pre):
                    touched.add(cp_id)
        for cp_id in touched:
            self._mark(cp_id)

    # ------------------------------------------------------------------ API

    async def new_checkpoint(
        self,
        project_root: str | os.PathLike[str],
        *,
        label: str = "",
        origin: Origin = "manual",
        session: str = "",
        before: Callable[[], Awaitable[object]] | None = None,
    ) -> Checkpoint:
        """Take a checkpoint of the project now and make it the newest: record ``git
        status``, and the exact content (``disk``) of the files of the previous checkpoint
        and of the files git lists as changed or untracked (bounded). Hand the prompt to the
        agent only after this returned — a file the agent changes meanwhile would be
        captured changed. Older checkpoints beyond ``agent_changes.keep_checkpoints`` are
        pruned. ``session``: the agent session it belongs to (``Checkpoint.session``; a
        value that is no tag is dropped).

        Checkpoints of one project are taken one at a time, in the order of the calls.
        ``before()`` is awaited first, in that order too: no other checkpoint of the project
        is taken until it returned, so the newest checkpoint stays the newest while it runs
        (the scan of a project without file events, whose notes must belong to the range
        ending at this checkpoint). It must be bounded and must not take a checkpoint of the
        same project (it would wait for itself); when it raises, no checkpoint is taken."""
        if origin not in ac.ORIGINS:
            raise ValueError(f"unknown checkpoint origin {origin!r}")
        root = hp.display_path(project_root)
        # one at a time per project, in the order of the calls (asyncio.Lock is FIFO): a
        # checkpoint takes its time from the chain, so a second one must not read the chain
        # before the first is published (equal or swapped times would glue turns together)
        async with self._cp_locks.setdefault(ac.file_key(root), asyncio.Lock()):
            if before is not None:
                await before()
            return await self._new_checkpoint_locked(root, label, origin, session)

    def checkpoint_pending(self, project_root: str | os.PathLike[str]) -> bool:
        """A checkpoint of the project is being taken (with its ``before``) or waits for its
        turn now (loop thread)."""
        lock = self._cp_locks.get(ac.file_key(hp.display_path(project_root)))
        return lock is not None and lock.locked()

    async def _new_checkpoint_locked(
        self, root: str, label: str, origin: Origin, session: str
    ) -> Checkpoint:
        started = self._monotonic()
        chain = await self._w(lambda: self._chain_sync(root))
        with self._lock:
            last = chain.items[-1].checkpoint.time_ms if chain.items else 0
        t = max(self._clock(), last + 1)
        cp = Checkpoint(
            ac.new_checkpoint_id(t),
            t,
            root,
            label[: ac.MAX_LABEL_CHARS],
            origin,
            session if ac.valid_session(session) else "",
        )
        git, nested, dirty = await self._git_facts(chain)
        fold = await self._folds(chain) if dirty else False
        plan = await self._w(lambda: self._capture_plan(chain, dirty, fold=fold))
        data = CheckpointData(cp, git, nested=nested)
        data.files.update(await self._capture(cp, [(key, path) for key, path, _ in plan]))

        def publish() -> None:
            try:
                self._publish(chain, data)
            finally:
                self._settle(r.pre for r in data.files.values() if r.pre is not None)

        await self._w(publish)
        facts = [g for g in (git, *nested) if g is not None]
        log.info(
            "agent changes: checkpoint %s (%s%s) of %s: %d files captured, git facts of %d"
            " repositories (%d incomplete), %.1f s",
            cp.id,
            cp.origin,
            f", session {cp.session}" if cp.session else "",
            root,
            len(data.files),
            len(facts),
            sum(1 for g in facts if not g.complete),
            self._monotonic() - started,
        )
        return cp

    async def _capture(
        self, cp: Checkpoint, plan: Sequence[tuple[str, str]]
    ) -> dict[str, FileRecord]:
        """Read and keep the files of ``plan`` (``(key, path)``, the important ones first)
        as ``cp``'s ``disk`` pre-images: in its order until :data:`CAPTURE_MAX_BYTES` are
        read, several at a time, the first ones being kept while the next are read."""
        max_file = self._max_file_bytes()
        reads: list[asyncio.Future[bytes | _Skip | None]] = []  # of the first files
        kept: list[tuple[str, str, asyncio.Future[PreImage] | None]] = []
        total = 0
        try:
            for i, (key, path) in enumerate(plan):
                if total >= CAPTURE_MAX_BYTES:
                    break
                for _, ahead in plan[len(reads) : i + CAPTURE_AHEAD]:
                    read = partial(_read_capped, ahead, max_file, cp.project_root)
                    reads.append(self._file_io(read))
                got = await reads[i]
                if isinstance(got, _Skip):
                    continue
                if got is None:
                    kept.append((key, path, None))
                    continue
                total += len(got)
                # stored again even when an older checkpoint holds the same bytes: that one
                # can be pruned (local history keeps one copy of equal content anyway)
                store = asyncio.ensure_future(self._store(cp, path, got, "disk"))
                kept.append((key, path, store))
            return {
                key: FileRecord(path, PreImage.absent("disk") if store is None else await store)
                for key, path, store in kept
            }
        finally:  # what is still under way: read too far ahead, or cancelled
            for f in (*reads, *(store for _, _, store in kept if store is not None)):
                f.cancel()

    async def capture_before_write(
        self,
        project_root: str | os.PathLike[str],
        path: str | os.PathLike[str],
        *,
        deadline: float | None = None,
    ) -> bool:
        """An agent is about to write ``path`` (its tool said so, before the write): read
        the file now as its content at the project's newest checkpoint (kind ``source``;
        absent = the agent creates it) and note it as changed. A file that cannot be read
        (too big, not a regular file, a link leading outside the project) is noted only: its
        content is looked for when the changes are listed — and so is one read too late:
        ``deadline`` (``time.monotonic()``) is when the agent stops waiting and writes, and
        content read after it may be the new one already. True: the content was kept."""
        root = hp.display_path(project_root)
        p = hp.display_path(path)
        if ac.tracked_rel(p, root, self._spec_now()) is None:
            return False
        max_file = self._max_file_bytes()
        got = await self._io(lambda: _read_capped(p, max_file, root))
        kept = False
        if deadline is not None and self._monotonic() >= deadline:
            log.warning("agent changes: %s was read too late to be its content before the write", p)
        elif not isinstance(got, _Skip):
            kept = await self.record_pre_image(root, p, got, "source")
        self.note_changed(root, p)
        return kept

    def _note_from_status(
        self,
        prev: CheckpointData,
        dirty: list[tuple[GitFacts, list[str]]],
        spec: GitIgnoreSpec | None,
        *,
        fold: bool,
    ) -> None:
        """Note against the previous checkpoint the files git lists as changed / untracked
        now that it vouched for as clean then (lock held): they changed while it was the
        newest. That is what a project without file events (WSL, a share) cannot see
        otherwise — a deleted file (the scan finds modified files only), a file moved with
        its old time — and a late watcher event is caught too. Only for a repository with
        the same commit at both checkpoints (after a commit git compares with another one).
        The new checkpoint's ``_mark`` writes ``prev`` too (``_dirty``; ``_mark`` itself
        takes the lock)."""
        root = prev.checkpoint.project_root
        noted: list[str] = []
        for facts, rels in dirty:
            for rel in rels:
                parts = rel.split("/")
                if not all(parts):
                    continue
                path = hp.display_path(Path(facts.repo_root).joinpath(*parts))
                then = prev.git_for(path)
                if then is None:
                    continue
                old, old_rel = then
                if (
                    not _same(old.repo_root, facts.repo_root)
                    or old.head is None
                    or old.head != facts.head
                    or not old.clean(old_rel, fold=fold)
                    or ac.tracked_rel(path, root, spec) is None
                ):
                    continue
                key = ac.file_key(path)
                if key not in prev.files or not prev.files[key].noted:
                    prev.note(key, path, self._max_files)
                    noted.append(path)
        if noted:
            log.info(
                "agent changes: %d files git lists as changed noted against %s (%s): %s",
                len(noted),
                prev.checkpoint.id,
                prev.checkpoint.origin,
                ", ".join(noted[:NOTE_LOG_FILES]) + (" ..." if len(noted) > NOTE_LOG_FILES else ""),
            )
            self._dirty.add(prev.checkpoint.id)

    def _capture_plan(
        self, chain: _Chain, dirty: list[tuple[GitFacts, list[str]]], *, fold: bool = False
    ) -> list[tuple[str, str, PreImage | None]]:
        """What a new checkpoint reads: every file of the previous one (changed ones first,
        with its pre-image there for reuse), then the changed / untracked files git lists in
        each repository (the project's first, then the nested ones). First the changes git
        shows since the previous checkpoint are noted there (:meth:`_note_from_status`)."""
        spec = self._spec_now()
        out: list[tuple[str, str, PreImage | None]] = []
        seen: set[str] = set()
        with self._lock:
            prev = chain.items[-1] if chain.items else None
            if prev is not None:
                self._note_from_status(prev, dirty, spec, fold=fold)
            records = sorted(prev.files.items(), key=lambda kv: not kv[1].noted) if prev else []
            for key, rec in records:
                out.append((key, rec.path, rec.pre))
                seen.add(key)
        for git, rels in dirty:
            for rel in rels:
                parts = rel.split("/")
                if not all(parts):
                    continue
                path = hp.display_path(Path(git.repo_root).joinpath(*parts))
                key = ac.file_key(path)
                if key in seen or ac.tracked_rel(path, chain.root, spec) is None:
                    continue
                out.append((key, path, None))
                seen.add(key)
                if len(out) >= CAPTURE_MAX_FILES:
                    return out
        return out[:CAPTURE_MAX_FILES]

    def _publish(self, chain: _Chain, data: CheckpointData) -> None:
        key = ac.file_key(chain.root)
        with self._lock:
            chain.items.append(data)
            chain.items.sort(key=lambda d: (d.checkpoint.time_ms, d.checkpoint.id))
            self._owner[data.checkpoint.id] = key
        self._mark(data.checkpoint.id)
        self._prune_sync(chain)

    def note_changed(
        self,
        project_root: str | os.PathLike[str],
        *paths: str | os.PathLike[str],
        checkpoint_id: str | None = None,
    ) -> None:
        """A watcher (or the editor) saw ``paths`` change on disk: noted against the
        project's newest checkpoint, their pre-image is found when the changes are listed.
        ``checkpoint_id``: against that checkpoint instead, while it exists (a scan for the
        changes since it, which was the newest when the scan began). Any thread; returns at
        once (applied in order on the writer thread). Paths outside the project, in its
        local state or ``.git`` folder, or excluded by ``history.exclude`` are ignored."""
        try:
            root = hp.display_path(project_root)
            items = [hp.display_path(p) for p in paths]
        except (ValueError, OSError, TypeError) as e:
            log.info("agent changes: note ignored: %s", e)
            return
        if not items:
            return
        with contextlib.suppress(RuntimeError):  # shut down
            self._writer.submit(self._note_sync, root, items, checkpoint_id)

    def _note_sync(self, root: str, paths: list[str], checkpoint_id: str | None = None) -> None:
        try:
            chain = self._chain_sync(root)
            spec = self._spec_now()
            with self._lock:
                if not chain.items:
                    return
                at = chain.index(checkpoint_id) if checkpoint_id is not None else None
                data = chain.items[at if at is not None else -1]  # pruned: the newest
                overflow = data.overflow
                fresh: list[str] = []
                for p in paths:
                    if ac.tracked_rel(p, root, spec) is not None:
                        key = ac.file_key(p)
                        before = data.files.get(key)
                        data.note(key, p, self._max_files)
                        if data.files.get(key) is not before:
                            fresh.append(p)
                changed = bool(fresh) or data.overflow != overflow
            if changed:  # a file noted again (a scan finds it every time) writes nothing
                log.info(
                    "agent changes: %d changed files noted against %s (%s)%s: %s",
                    len(fresh),
                    data.checkpoint.id,
                    data.checkpoint.origin,
                    ", over the file limit" if data.overflow else "",
                    ", ".join(fresh[:NOTE_LOG_FILES])
                    + (" ..." if len(fresh) > NOTE_LOG_FILES else ""),
                )
                self._mark(data.checkpoint.id)
        except Exception:
            log.exception("agent changes: noting a change failed")

    async def record_pre_image(
        self,
        project_root: str | os.PathLike[str],
        path: str | os.PathLike[str],
        data: bytes | None,
        kind: PreImageKind = "source",
        *,
        as_of_ms: int | None = None,
        encoding_info: Mapping[str, Any] | None = None,
    ) -> bool:
        """``data`` is ``path``'s content before a change (None: the file did not exist),
        from ``kind``: ``source`` (the agent's protocol, e.g. the old side of a proposed
        diff), ``buffer`` (the editor's clean buffer), ``disk`` (read by the caller). Kept
        for the project's newest checkpoint when it describes the file there: before a
        change of the file was noted, or with ``as_of_ms`` (when the content was the
        file's, e.g. a clean buffer's last load / save) not after the checkpoint; and only
        when nothing better is known (``core.agent_changes.RANK``). True: kept."""
        if kind not in ac.RECORDABLE:
            raise ValueError(f"not a recordable pre-image kind: {kind!r}")
        root = hp.display_path(project_root)
        p = hp.display_path(path)
        key = ac.file_key(p)

        def check() -> Checkpoint | None:
            chain = self._chain_sync(root)
            if ac.tracked_rel(p, root, self._spec_now()) is None:
                return None
            with self._lock:
                if not chain.items:
                    return None
                newest = chain.items[-1]
                return newest.checkpoint if newest.would_record(key, kind, as_of_ms) else None

        target = await self._w(check)
        if target is None:
            return False
        pre = (
            PreImage.absent(kind)
            if data is None
            else await self._store(target, p, data, kind, encoding_info=encoding_info)
        )

        def apply() -> bool:
            with self._lock:
                d = self._data_of(target.id)
                ok = d is not None and d.record(
                    key, p, pre, as_of_ms=as_of_ms, max_files=self._max_files
                )
            self._settle([pre])
            if ok:
                self._mark(target.id)
            return ok

        return await self._w(apply)

    async def changes(
        self,
        checkpoint: Checkpoint,
        *,
        until: Checkpoint | None = None,
        current: Mapping[str | os.PathLike[str], bytes | None] | None = None,
        paths: Collection[str | os.PathLike[str]] | None = None,
    ) -> ChangeSet:
        """The files changed since ``checkpoint`` (until the checkpoint ``until`` of the same
        project, None = now), sorted by path. "Now" is the disk, read and hashed off the
        loop — or ``current`` (path → bytes, None = absent) for the files the caller knows.
        A file changed and changed back is not listed. Pre-images found on the way (git,
        history) are kept. An unknown checkpoint (pruned meanwhile) gives an empty set.
        ``paths``: look at these files only (None: all of them)."""
        try:
            return await self._changes(checkpoint, until, current, paths)
        except Exception:
            log.exception("agent changes: listing the changes failed")
            return ChangeSet(checkpoint, until, history_enabled=self.history_enabled)

    async def _changes(
        self,
        checkpoint: Checkpoint,
        until: Checkpoint | None,
        current: Mapping[str | os.PathLike[str], bytes | None] | None,
        paths: Collection[str | os.PathLike[str]] | None,
    ) -> ChangeSet:
        hist = self.history_enabled
        only = None if paths is None else {ac.file_key(p) for p in paths}

        def plan() -> tuple[_Chain, list[_Row], bool] | None:
            chain = self._chain_sync(checkpoint.project_root)
            with self._lock:
                start = chain.index(checkpoint.id)
                if start is None:
                    return None
                stop: int | None = None
                if until is not None:
                    stop = chain.index(until.id)
                    if stop is None or stop <= start:
                        return None
                rows: list[_Row] = []
                cands = ac.candidates(chain.items, start, stop)
                for key, path in sorted(cands.items()):
                    if only is not None and key not in only:
                        continue
                    base = ac.record_at(chain.items, start, key)
                    if base is None:  # cannot happen: a candidate has a record in range
                        continue
                    tgt = ac.record_at(chain.items, stop, key) if stop is not None else None
                    rows.append(
                        _Row(
                            key,
                            path,
                            base[1],
                            chain.items[base[0]],
                            tgt[1] if tgt else None,
                            chain.items[tgt[0]] if tgt else None,
                        )
                    )
                truncated = any(d.overflow for d in chain.items[start:stop])
                return chain, rows, truncated

        planned = await self._w(plan)
        if planned is None:
            return ChangeSet(checkpoint, until, history_enabled=hist)
        chain, rows, truncated = planned
        given = {ac.file_key(k): v for k, v in (current or {}).items()}
        need = [r for r in rows if r.target is None and r.key not in given]
        hashed = await asyncio.gather(*(self._file_io(partial(digest_file, r.path)) for r in need))
        digests = {r.key: d for r, d in zip(need, hashed, strict=True)}
        for k, v in given.items():
            digests[k] = None if v is None else _sha(v)

        pres = await self._pre_images(chain, rows)

        def row(r: _Row) -> Change | None:
            base = pres[r.base_owner.checkpoint.id, r.key]
            target: PreImage | None = None
            if r.target is not None and r.target_owner is not None:
                target = pres[r.target_owner.checkpoint.id, r.key]
                cur = (
                    ac.UNHASHED
                    if not target.known
                    else (target.digest or ac.UNHASHED)
                    if target.exists is True
                    else None
                )
            else:
                cur = digests.get(r.key, ac.UNHASHED)
            kind = ac.change_kind(base, cur)
            if kind is None:
                return None
            return Change(
                r.path,
                kind,
                self._present(base),
                r.base_owner.checkpoint.id,
                cur if target is None else None,
                self._present(target) if target is not None else None,
                r.target_owner.checkpoint.id if r.target_owner is not None else None,
                until is not None,
            )

        out = [c for c in map(row, rows) if c is not None]
        if current is None and paths is None:  # the pane's listing (a diff tab names its file)
            log.info(
                "agent changes: since %s (%s)%s: %d of %d tracked files differ%s",
                checkpoint.id,
                checkpoint.origin,
                f" until {until.id}" if until is not None else "",
                len(out),
                len(rows),
                ", truncated" if truncated else "",
            )
        return ChangeSet(
            checkpoint,
            until,
            tuple(out[: self._max_files]),
            truncated or len(out) > self._max_files,
            hist,
        )

    async def _pre_images(
        self, chain: _Chain, rows: Sequence[_Row]
    ) -> dict[tuple[str, str], PreImage]:
        """``(checkpoint id, key)`` → the pre-image, of every record of ``rows``; those found
        only now are kept. One listing of a project looks for them at a time: one that
        waited finds what the other one found."""
        out: dict[tuple[str, str], PreImage] = {}
        todo: dict[tuple[str, str], tuple[CheckpointData, str]] = {}
        for r in rows:
            for rec, owner in ((r.base, r.base_owner), (r.target, r.target_owner)):
                if rec is None or owner is None:
                    continue
                at = (owner.checkpoint.id, r.key)
                if rec.pre is not None and rec.pre.known:
                    out[at] = rec.pre
                else:
                    todo[at] = (owner, rec.path)
        if not todo:
            return out
        async with self._resolve_locks.setdefault(ac.file_key(chain.root), asyncio.Lock()):
            with self._lock:
                for at, (owner, _) in list(todo.items()):
                    rec = owner.files.get(at[1])
                    if rec is not None and rec.pre is not None and rec.pre.known:
                        out[at] = rec.pre  # found while this one waited
                        del todo[at]
            found = await self._resolve_all(chain, list(todo.values()))
            out.update(zip(todo, found, strict=True))
            known = [(*at, pre) for at, pre in zip(todo, found, strict=True) if pre.known]
            if known:
                await self._w(lambda: self._store_resolved(known))
        return out

    async def revert_plan(self, change: Change, current: bytes | None) -> RevertPlan:
        """How to revert ``change`` — the one call a revert goes through. ``current``: the
        bytes the caller is about to overwrite (None: the file does not exist now); when they
        are not what the change was listed with, the plan is ``none`` (refresh the review).
        ``write`` carries the pre-image bytes, read now and checked against their digest;
        ``delete`` means the file did not exist at the checkpoint; ``none`` has a reason
        (unknown, gone: pruned history / memory after a restart, a range, nothing to do)."""
        try:
            chain = self._chain_of(change.checkpoint_id)
            if chain is None:
                return RevertPlan("none", reason=ac.REASON_GONE)
            root = chain.root
            if await self._io(lambda: escapes(change.path, root)):
                return RevertPlan("none", reason=ac.REASON_OUTSIDE)
            digest = None if current is None else await self._io(lambda: _sha(current))
            decided = ac.plan_revert(change, digest)
            if decided is not None:
                return decided
            data = await self._image_bytes(change.checkpoint_id, change.pre_image, change.path)
        except Exception:
            log.exception("agent changes: planning a revert failed")
            return RevertPlan("none", reason=ac.REASON_GONE)
        if data is None:
            return RevertPlan("none", reason=ac.REASON_GONE)
        return RevertPlan("write", data, stale_risk=change.pre_image.kind == "history")

    async def pre_image_bytes(self, change: Change) -> bytes | None:
        """The bytes of ``change.pre_image`` for *showing* the diff (checked against its
        digest). None: the file did not exist, the pre-image is unknown, or its bytes are
        gone. Never use it to revert: :meth:`revert_plan` tells these cases apart and checks
        that the file is still what was listed."""
        return await self._image_bytes(change.checkpoint_id, change.pre_image, change.path)

    def read_failed(self, change: Change) -> bool:
        """The last read of ``change``'s pre-image failed (a git error or time-out, an
        exception) rather than finding its bytes gone: worth another try (any thread)."""
        digest = change.pre_image.digest
        if digest is None:
            return False
        return (ac.file_key(change.path), digest) in self._read_failed

    async def target_bytes(self, change: Change) -> bytes | None:
        """The bytes of ``change.target`` (a range's end); None as for
        :meth:`pre_image_bytes`, and when the change ends at the disk (``target`` None:
        read the file)."""
        if change.target is None or change.target_checkpoint_id is None:
            return None
        return await self._image_bytes(change.target_checkpoint_id, change.target, change.path)

    async def accept(
        self,
        checkpoint: Checkpoint,
        path: str | os.PathLike[str],
        new_baseline: bytes | None,
        *,
        encoding_info: Mapping[str, Any] | None = None,
    ) -> bool:
        """The user accepts (part of) the change of ``path``: its baseline at ``checkpoint``
        becomes ``new_baseline`` — the current text for the whole file, the old text with
        the accepted hunks applied for some of them; None = the file no longer exists
        (accepting a deletion). The file leaves the review once the disk equals the
        baseline. A baseline equal to the file on disk is kept in local history; a merged
        text that never was on disk only in memory (it is no version of the file), its
        digest always. True: done."""
        root = checkpoint.project_root
        p = hp.display_path(path)
        key = ac.file_key(p)

        def check() -> bool:
            chain = self._chain_sync(root)
            if ac.tracked_rel(p, root, self._spec_now()) is None:
                return False
            with self._lock:
                return chain.index(checkpoint.id) is not None

        if not await self._w(check):
            return False
        if new_baseline is None:
            pre = PreImage.absent("accepted")
        else:
            on_disk = await self._io(lambda: digest_file(p))
            pre = await self._store(
                checkpoint,
                p,
                new_baseline,
                "accepted",
                encoding_info=encoding_info,
                history=on_disk == _sha(new_baseline),
            )

        def apply() -> bool:
            with self._lock:
                d = self._data_of(checkpoint.id)
                ok = d is not None and d.accept(key, p, pre, self._max_files)
            self._settle([pre])  # frees the bytes the accepted baseline replaced
            if ok:
                self._mark(checkpoint.id)
            return ok

        return await self._w(apply)

    async def checkpoints(self, project_root: str | os.PathLike[str]) -> list[Checkpoint]:
        """The project's checkpoints, newest first."""
        root = hp.display_path(project_root)

        def work() -> list[Checkpoint]:
            chain = self._chain_sync(root)
            with self._lock:
                return [d.checkpoint for d in reversed(chain.items)]

        try:
            return await self._w(work)
        except Exception:
            log.exception("agent changes: listing checkpoints failed")
            return []

    async def prune(self, project_root: str | os.PathLike[str]) -> int:
        """Drop the project's checkpoints beyond ``agent_changes.keep_checkpoints`` now (also
        done after every new checkpoint). Their local-history versions stay; history prunes
        them by its own rules. Returns how many were dropped."""
        root = hp.display_path(project_root)
        return await self._w(lambda: self._prune_sync(self._chain_sync(root)))

    async def flush(self) -> None:
        """Write every changed checkpoint now (at exit, in tests)."""
        await self._w(self._flush_sync)

    def wait_idle(self, timeout: float) -> bool:
        """Block until the writer finished what was asked so far (at exit; any thread but
        the writer). True: done in time."""
        try:
            fut = self._writer.submit(self._flush_sync)
        except RuntimeError:
            return True
        with contextlib.suppress(Exception):
            fut.result(timeout=max(0.0, timeout))
            return True
        return False
