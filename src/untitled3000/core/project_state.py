r"""Per-project local state in the project folder: ``<project>/.untitled/local/``.

What lives there (ARCHITECTURE §7, docs/dev/sessions.md)::

    .untitled/local/.gitignore                 "*": the folder ignores itself (never committed)
    .untitled/local/session.json               the project's session (layout, tabs, carets ...)
    .untitled/local/plugin-storage/<p>.json    plugins' per-project storage (trusted folders)
    .untitled/local/history/                   local history of the project's files
    .untitled/local/agent-changes/             checkpoints of the agent changes review

Hot-exit buffers (``<data>/sessions/<key>/buffers/``), the no-project session, the global
default layout and the trusted-folders list stay in the user data folder.

**Where** (:class:`LocalState`): a project folder hosts its state when it is *eligible* —
a local path (:func:`~untitled3000.core.paths.classify_path`: not a share, not WSL, not a
mapped network drive; the layout keeper saves often) and not a broad folder (a drive root,
the home folder) — and no write into it failed in this process. Otherwise the user data
folder is used exactly as before (:meth:`LocalState.failed` logs the fallback once).

**Self-ignoring folder** (:func:`ensure_local_dir`): before every write the editor makes
sure ``.untitled/local/.gitignore`` exists (``*`` ignores everything in the folder, the
``.gitignore`` too), so git never shows the folder and the project's own ``.gitignore`` is
never touched. The editor's ignore rules hide it from the file tree, the index, Find in
Files and file watching (``core/ignore.py``: :data:`LOCAL_REL`).

**Signed sessions** (:class:`StateSigner`): a session the editor writes into a project
carries an HMAC of its content made with a random key kept in the user data folder
(``project-state.key``). A session that does not verify (a file someone committed into a
repository, a project copied from another computer) is *foreign*: in a folder that is not
trusted it is restored only as views (:func:`sanitize_foreign`).

Pure logic plus small blocking helpers (call those off the GUI thread); wx-free.
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import logging
import math
import os
import re
import secrets
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from untitled3000 import platform
from untitled3000.core.jsonstore import atomic_write_text
from untitled3000.core.paths import (
    PathClass,
    classify_path,
    is_broad_folder,
    is_inside,
    is_unc_path,
    is_wsl_path,
    normalize_path,
    path_key,
    rel_under,
    safe_parts,
)
from untitled3000.core.project import CONFIG_DIR
from untitled3000.platform import IS_WINDOWS

if TYPE_CHECKING:
    from untitled3000.core.session import Session, ViewState

log = logging.getLogger(__name__)

LOCAL_DIR = "local"
#: the local state folder relative to the project root (``/`` separators)
LOCAL_REL = f"{CONFIG_DIR}/{LOCAL_DIR}"
GITIGNORE = ".gitignore"
GITIGNORE_TEXT = "# Untitled 3000: local editor state, never committed\n*\n"
SESSION_FILE = "session.json"
PLUGIN_STORAGE_DIR = "plugin-storage"
HISTORY_DIR = "history"  # local history (services/local_history)
#: the files SQLite uses for the history index (none may be a link / junction)
HISTORY_DB_FILES = ("index.db", "index.db-wal", "index.db-shm", "index.db-journal")
AGENT_CHANGES_DIR = "agent-changes"  # agent changes review checkpoints (services/agent_changes)
KEY_FILE = "project-state.key"
SIGNATURE_KEY = "signature"
BUFFERS_KEY = "buffers_key"
_SIG_PREFIX = "hmac-sha256:"
#: an invalid key file younger than this may be another process's create in progress
KEY_SETTLE_S = 10.0
_KEY_HEX = re.compile(r"^[0-9a-f]{64}$")
#: session keys (``core.session.session_key``): a slug and a hash, or the scratch key
_SESSION_KEY = re.compile(r"^(?:[a-z0-9-]{1,32}-[0-9a-f]{10}|__scratch__)$")


# --- locations --------------------------------------------------------------------------------


def local_dir(root: str | os.PathLike[str]) -> Path:
    """``<root>/.untitled/local`` (no file system access)."""
    return normalize_path(root) / CONFIG_DIR / LOCAL_DIR


def is_local_state_path(path: str | os.PathLike[str], root: str | os.PathLike[str]) -> bool:
    """``path`` is the local state folder of project ``root`` or lies inside it (lexical)."""
    return is_inside(path, local_dir(root))


def is_local_state_rel(rel: str) -> bool:
    """``rel`` (relative to a project root, ``/`` separators) is :data:`LOCAL_REL` or below
    it. Case-sensitive, like the other ignore rules."""
    rel = rel.strip("/")
    return rel == LOCAL_REL or rel.startswith(LOCAL_REL + "/")


def eligible(
    root: str | os.PathLike[str] | None,
    *,
    path_class: Callable[[str | os.PathLike[str]], PathClass] = classify_path,
    home: str | os.PathLike[str] | None = None,
) -> bool:
    """May ``root`` hold its own local state? A local folder, or a folder inside WSL (this
    machine's disk, although ``classify_path`` calls it remote because its change
    notifications cannot be trusted), that is not a broad one (drive root, the home folder
    or above it; in WSL ``/``, ``/home``, ``/home/<user>``, ``/root``). No file system
    access (``classify_path`` asks the drive type only), safe on the GUI thread."""
    if root is None:
        return False
    try:
        # WSL paths (\\wsl.localhost\...) exist on Windows only
        here = path_class(root) == "local" or (IS_WINDOWS and is_wsl_path(root))
        return here and not is_broad_folder(root, home)
    except OSError, ValueError:
        return False


def state_dirs(root: str | os.PathLike[str], *sub: str) -> list[Path]:
    """``.untitled``, ``.untitled/local`` and ``sub`` below it: every folder a project's
    state passes through (no file system access)."""
    d = normalize_path(root) / CONFIG_DIR
    out = [d, d / LOCAL_DIR]
    for part in sub:
        out.append(out[-1] / part)
    return out


def redirected_dir(
    root: str | os.PathLike[str],
    *sub: str,
    is_redirected: Callable[[str | os.PathLike[str]], bool] = platform.is_redirected,
) -> Path | None:
    """The first folder of :func:`state_dirs` that is a symbolic link, a junction or another
    redirecting reparse point (``platform.is_redirected``), None when none is. A repository
    can ship such a link (git stores symlinks); the editor would then read and write state
    somewhere else entirely. One ``lstat`` per folder (blocking, cheap on a local disk)."""
    for d in state_dirs(root, *sub):
        if is_redirected(d):
            return d
    return None


def ensure_local_dir(
    root: str | os.PathLike[str],
    *sub: str,
    is_redirected: Callable[[str | os.PathLike[str]], bool] = platform.is_redirected,
) -> Path:
    """Create ``.untitled/local/`` (and ``sub`` folders below it) with its self-ignoring
    ``.gitignore`` when missing (an existing ``.gitignore`` is left as it is). Each folder is
    checked before it is used: a link or junction raises ``OSError`` (nothing is created
    behind it). Returns ``.untitled/local``. Blocking; raises ``OSError``."""
    dirs = state_dirs(root, *sub)
    for i, folder in enumerate(dirs):
        if is_redirected(folder):
            raise OSError(f"{folder} is a link or junction: the editor does not write there")
        folder.mkdir(parents=i == 0, exist_ok=True)
    d = dirs[1]
    _ensure_gitignore(d / GITIGNORE)
    return d


def _ensure_gitignore(gi: Path) -> None:
    """Create the self-ignoring ``.gitignore`` in place (``O_CREAT | O_EXCL``, one write): no
    temp file ever exists in the folder, so a ``git add -A`` running at that moment cannot
    meet a file that vanishes. An empty file (a crash between create and write, or another
    editor's create in progress) is filled in place with the same text; any other existing
    file is left as it is, and so is a link (a repository can ship one: nothing is written
    through it). Concurrent callers write identical bytes."""
    data = GITIGNORE_TEXT.encode("utf-8")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(gi, flags, 0o666)
    except FileExistsError:
        if not platform.is_redirected(gi) and gi.stat().st_size == 0:
            gi.write_bytes(data)
        return
    with os.fdopen(fd, "wb") as f:
        f.write(data)


# --- signing ------------------------------------------------------------------------------------


def canonical(doc: dict[str, Any]) -> bytes:
    """The bytes a signature covers: ``doc`` without its signature, keys sorted, compact."""
    body = {k: v for k, v in doc.items() if k != SIGNATURE_KEY}
    text = json.dumps(body, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)
    return text.encode("utf-8", "surrogatepass")


class StateSigner:
    """HMAC-SHA256 of session documents with a random key in ``key_file`` (created on the first
    signature; ``0o600``; an existing file without a valid key is replaced atomically).
    Without a usable key nothing is signed and nothing verifies; a session that cannot be
    signed is written to the user data folder instead (``SessionStore._write_doc``), never
    unsigned into the project. Thread-safe."""

    def __init__(self, key_file: Path) -> None:
        self.key_file = key_file
        self._key: bytes | None = None
        self._lock = threading.Lock()

    def _load(self, create: bool) -> bytes | None:
        with self._lock:
            if self._key is not None:
                return self._key
            key = self._read()
            if key is None and create:
                key = self._create()
            self._key = key
            return key

    def _read(self) -> bytes | None:
        try:
            text = self.key_file.read_text(encoding="ascii").strip()
        except OSError, UnicodeDecodeError:
            return None
        return bytes.fromhex(text) if _KEY_HEX.match(text) else None

    def _create(self) -> bytes | None:
        """A new key, written exclusively: when another editor process creates one at the
        same moment, its key is used (a half-written one gives None — retried next time)."""
        key = secrets.token_bytes(32)
        try:
            self.key_file.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(self.key_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            return self._read() or self._replace_invalid()
        except OSError as e:
            log.warning(
                "cannot create %s: %s (sessions in projects stay unsigned)", self.key_file, e
            )
            return None
        try:
            with os.fdopen(fd, "w", encoding="ascii") as f:
                f.write(key.hex() + "\n")
                f.flush()
                os.fsync(f.fileno())
        except OSError as e:
            log.warning("cannot write %s: %s", self.key_file, e)
            with contextlib.suppress(OSError):
                self.key_file.unlink()
            return None
        return key

    def _replace_invalid(self) -> bytes | None:
        """The key file exists but holds no key (empty, cut short, damaged): replaced with a
        new key atomically (temp file + ``os.replace``: never seen half-written) once it is
        older than :data:`KEY_SETTLE_S` — a younger one may be another editor process's
        exclusive create in progress (None now; retried on the next signature). Returns the
        key on disk afterwards (another process's, if it replaced it at the same moment)."""
        try:
            age = time.time() - self.key_file.stat().st_mtime
        except OSError:
            return None
        if age < KEY_SETTLE_S:
            return None
        log.warning(
            "%s holds no valid key: replaced (older project sessions are foreign)", self.key_file
        )
        try:
            atomic_write_text(self.key_file, secrets.token_bytes(32).hex() + "\n")
        except OSError as e:
            log.warning(
                "cannot replace %s: %s (sessions stay in the user data folder)", self.key_file, e
            )
            return None
        return self._read()

    def sign(self, doc: dict[str, Any]) -> str | None:
        """The signature of ``doc`` as it will read back from its JSON file: signed after a
        JSON round trip, so what :meth:`verify` sees after loading is what was signed (a
        plugin's state with int keys: ``{1: …}`` reads back as ``{"1": …}``)."""
        key = self._load(create=True)
        if key is None:
            return None
        body = canonical(json.loads(json.dumps(doc, ensure_ascii=False)))
        return _SIG_PREFIX + hmac.new(key, body, hashlib.sha256).hexdigest()

    def verify(self, doc: dict[str, Any]) -> bool:
        """``doc`` carries this installation's signature of its content. Total: False for
        anything else (a non-ASCII signature, content that cannot be serialised)."""
        sig = doc.get(SIGNATURE_KEY)
        if not isinstance(sig, str) or not sig.startswith(_SIG_PREFIX):
            return False
        key = self._load(create=False)
        if key is None:
            return False
        try:
            body = canonical(doc)
        except (TypeError, ValueError, RecursionError) as e:
            log.info("session not verified: %s", e)
            return False
        want = _SIG_PREFIX + hmac.new(key, body, hashlib.sha256).hexdigest()
        # bytes: compare_digest refuses str with non-ASCII characters (TypeError)
        return hmac.compare_digest(sig.encode("utf-8", "surrogatepass"), want.encode("ascii"))


# --- where a project's state goes ---------------------------------------------------------------


class LocalState:
    """Decides where a project's session and plugin storage live (see the module docs).

    ``is_trusted(root)``: the trusted-folders check (``app.trust.is_trusted``); plugin
    storage moves into a project only when it is trusted, and a foreign session is
    sanitised only when it is not. Thread-safe. :meth:`session_file` / :meth:`storage_file`
    ``lstat`` the folders on the way (:func:`redirected_dir`: a link or junction there makes
    the project use the user data folder, for reading too) and the file; :meth:`ensure`
    creates them (blocking)."""

    def __init__(
        self,
        data_dir: Path,
        *,
        is_trusted: Callable[[Path], bool] = lambda _root: False,
        path_class: Callable[[str | os.PathLike[str]], PathClass] = classify_path,
        signer: StateSigner | None = None,
        is_redirected: Callable[[str | os.PathLike[str]], bool] = platform.is_redirected,
    ) -> None:
        self.signer = signer if signer is not None else StateSigner(data_dir / KEY_FILE)
        self._is_trusted = is_trusted
        self._path_class = path_class
        self._is_redirected = is_redirected
        self._failed: dict[str, str] = {}  # path key of a root -> why its folder failed
        self._unreadable: set[str] = set()  # roots whose folder failed to be read
        self._redirect_logged: set[str] = set()
        self._lock = threading.Lock()

    def redirected(self, root: Path, *sub: str, file: str | None = None) -> bool:
        """A folder on the way to ``root``'s state (``sub`` below ``.untitled/local``), or
        ``file`` in the last of them, is a link or junction (said once per project in the
        log). Blocking: a few ``lstat`` calls."""
        where = redirected_dir(root, *sub, is_redirected=self._is_redirected)
        if where is None and file is not None:
            f = state_dirs(root, *sub)[-1] / file
            where = f if self._is_redirected(f) else None
        if where is None:
            return False
        key = path_key(root)
        with self._lock:
            new = key not in self._redirect_logged
            self._redirect_logged.add(key)
        if new:
            log.warning(
                "%s is a link or junction: the state of %s stays in the user data folder",
                where,
                root,
            )
        return True

    def usable(self, root: Path | None) -> bool:
        """``root`` hosts its own state now (eligible, and no write into it failed)."""
        if root is None or not eligible(root, path_class=self._path_class):
            return False
        with self._lock:
            return path_key(root) not in self._failed

    def is_trusted(self, root: Path) -> bool:
        try:
            return bool(self._is_trusted(root))
        except Exception:  # a broken check must not break loading
            log.exception("trust check failed for %s", root)
            return False

    def session_file(self, root: Path | None) -> Path | None:
        """``.untitled/local/session.json`` of ``root``; None: the user data folder (also
        when a folder on the way or the file is a link / junction — a few ``lstat``)."""
        if root is None or not self.usable(root) or self.redirected(root, file=SESSION_FILE):
            return None
        return local_dir(root) / SESSION_FILE

    def storage_file(self, root: Path, plugin: str) -> Path | None:
        """``.untitled/local/plugin-storage/<plugin>.json`` of a *trusted* ``root``; None: the
        user data folder (an untrusted folder's copy may come from a stranger; a link or
        junction on the way)."""
        if not self.usable(root) or not self.is_trusted(root):
            return None
        name = f"{plugin}.json"
        if self.redirected(root, PLUGIN_STORAGE_DIR, file=name):
            return None
        return local_dir(root) / PLUGIN_STORAGE_DIR / name

    def store_dir(
        self, root: Path | None, sub: str, *, writing: bool, files: tuple[str, ...] = ()
    ) -> Path | None:
        """``.untitled/local/<sub>/`` of ``root``, the home of a store kept in the project
        (local history, the agent changes review); None: the user data folder (no project,
        not eligible, a link or junction on the way — ``.untitled``, ``local``, ``<sub>``
        or one of ``files`` in it). For ``writing`` also None once a write into the
        project failed (:meth:`failed`); reading still looks there, so what was recorded
        before the failure stays visible. A few ``lstat`` calls (blocking)."""
        if root is None:
            return None
        if writing:
            if not self.usable(root):
                return None
        elif not eligible(root, path_class=self._path_class):
            return None
        if files:
            if any(self.redirected(root, sub, file=f) for f in files):
                return None
        elif self.redirected(root, sub):
            return None
        return local_dir(root) / sub

    def unreadable(self, root: Path) -> bool:
        """Reading ``root``'s folder failed in this process (:meth:`failed` with
        ``reading=True``): it is not read again."""
        with self._lock:
            return path_key(root) in self._unreadable

    def history_dir(self, root: Path | None, *, writing: bool) -> Path | None:
        """``.untitled/local/history/`` of ``root``, the home of its local history
        (:meth:`store_dir`). None, for reading too, when ``root`` is a network path (UNC,
        WSL: SQLite cannot lock files there, every call would wait for the busy timeout;
        a file left there is never opened) or when the project's store already could not
        be read in this run (a mapped network drive or anything else the path
        does not show): its versions are in the user data folder."""
        if root is None or is_unc_path(root) or self.unreadable(root):
            return None
        # SQLite opens (and writes) the journal files next to the database too: a link
        # there would let it write outside the store
        return self.store_dir(root, HISTORY_DIR, writing=writing, files=HISTORY_DB_FILES)

    def ensure(self, root: Path, *sub: str) -> None:
        """Before a write into ``root``'s local folder (``sub``: folders below it); a link
        or junction on the way raises (blocking; ``OSError``)."""
        ensure_local_dir(root, *sub, is_redirected=self._is_redirected)

    def failed(self, root: Path, error: BaseException, *, reading: bool = False) -> None:
        """A write into ``root``'s folder failed: its state goes to the user data folder for
        the rest of this run (said once in the log, not in a dialog). ``reading``: the
        folder could not be read either (a store that is locked, e.g. on a network drive):
        :meth:`history_dir` then answers None for reading too."""
        key = path_key(root)
        with self._lock:
            if reading:
                self._unreadable.add(key)
            if key in self._failed:
                return
            self._failed[key] = str(error)
        log.warning(
            "cannot write the local state of %s (%s); using the user data folder instead",
            root,
            error,
        )


# --- choosing, moving and sanitising sessions --------------------------------------------------


#: a ``saved_at`` further than this in the future of the clock is not believed: it counts as
#: the oldest (a clock that was wrong, or a document made to win every comparison)
MAX_CLOCK_SKEW_S = 600.0


def saved_at(doc: dict[str, Any] | None, *, now: float | None = None) -> float:
    """The document's ``saved_at`` as a finite time stamp. 0.0 (the oldest) when it is
    missing, not a number, not finite, negative or more than :data:`MAX_CLOCK_SKEW_S`
    after ``now`` (default: the clock). Total: never raises (``10**400`` is no float)."""
    v = doc.get("saved_at") if isinstance(doc, dict) else None
    if not isinstance(v, int | float) or isinstance(v, bool):
        return 0.0
    try:
        t = float(v)
    except OverflowError:
        return 0.0
    if not math.isfinite(t) or t < 0:
        return 0.0
    limit = (time.time() if now is None else now) + MAX_CLOCK_SKEW_S
    return t if t <= limit else 0.0


def choose(
    project_doc: dict[str, Any] | None,
    data_doc: dict[str, Any] | None,
    *,
    own: bool,
    now: float | None = None,
) -> str | None:
    """Which copy of a session to read: ``"project"``, ``"data"`` or None (neither).

    ``own``: the project copy's signature verified (:meth:`StateSigner.verify`) — decided
    *before* anything in the document is believed. A project copy that is not the user's
    own (committed into a repository, copied from elsewhere) never beats the user's data
    copy, whatever its ``saved_at`` says and whether or not the folder is trusted. Two own
    copies: the newer one (:func:`saved_at`, a time in the future counts as the oldest)
    wins, the project's on a tie — the data copy is newer only after a fallback write (the
    project folder was read-only, the document could not be signed) or when an older editor
    saved the project meanwhile."""
    if project_doc is None:
        return "data" if data_doc is not None else None
    if data_doc is None:
        return "project"
    if not own:
        return "data"
    return "data" if saved_at(data_doc, now=now) > saved_at(project_doc, now=now) else "project"


def buffers_key(doc: dict[str, Any]) -> str | None:
    """The session key whose ``buffers/`` the document's hot-exit buffers were written to
    (validated: it names a folder under ``sessions/``, never a path)."""
    v = doc.get(BUFFERS_KEY)
    return v if isinstance(v, str) and _SESSION_KEY.match(v) else None


def _all_views(session: Session) -> tuple[list[ViewState], list[Any]]:
    from untitled3000.core import window_session

    windows = window_session.parse_windows(session.misc)
    return [*session.views(), *(v for w in windows for v in w.views())], windows


def rebase(session: Session, old_root: str | os.PathLike[str], new_root: Path) -> int:
    """The project moved (renamed, copied) from ``old_root`` to ``new_root``: tab paths below
    the old root point below the new one (main window and floating windows). Returns how
    many paths changed. Lexical, no file system access."""
    from untitled3000.core import window_session

    if path_key(old_root) == path_key(new_root):
        return 0
    windows = window_session.parse_windows(session.misc)
    n = 0
    for v in [*session.views(), *(v for w in windows for v in w.views())]:
        if v.path is None:
            continue
        # on Windows a Path spells "/" as "\": a root saved on Linux / macOS
        # ("/home/me/p") only matches with Windows rules, which accept both separators
        rel = rel_under(str(v.path), str(old_root), windows=True if IS_WINDOWS else None)
        if rel is None:
            continue
        parts = safe_parts(rel)
        if parts is None:
            continue
        v.path = new_root.joinpath(*parts)
        n += 1
    if n:
        window_session.store_windows(session, windows)
    return n


def safe_wsl_path(path: str, root: str) -> bool:
    r"""``path`` may be used for a project inside WSL (``root`` is
    ``\\wsl.localhost\<distro>\...``; Windows only): only the canonical spelling
    ``\\wsl.localhost\<distro>\...`` (what ``normalize_path`` writes) is accepted —
    ``\\wsl$\``, ``\\?\UNC\...``, ``//``, ``..`` or any other UNC / device form is refused —
    and it must be in the root's distribution, below the root's Linux path, every part a
    name Windows can open (:func:`~untitled3000.core.paths.safe_parts`). Shared by the tabs
    of a foreign session and the entries of a foreign local history."""
    if not is_wsl_path(path) or str(normalize_path(path)) != path:
        return False
    rel = rel_under(path, root)
    return rel is not None and safe_parts(rel, windows=True) is not None


def safe_tab_path(path: Path, root: Path) -> bool:
    r"""A tab path a foreign session may open: inside ``root`` (lexically), no UNC / device
    spelling (``\\server\share``, ``\\?\``, ``\\.\``: opening it would connect to a server
    with the user's credentials or talk to a device), and on Windows every part below the
    root a name Windows stores as a file (no ``CON``, ``NUL``, ``COM1``, ``a.py:stream`` …: an
    asynchronous read of a device can hang a worker)."""
    s = str(path)
    if IS_WINDOWS and is_wsl_path(root):
        return safe_wsl_path(s, str(root))
    if s.startswith(("\\\\", "//")) or not is_inside(path, root):
        return False
    rel = rel_under(s, str(root), windows=True if IS_WINDOWS else None)
    return rel is not None and safe_parts(rel) is not None


def restrict_paths(session: Session, root: Path) -> int:
    """For a session that is not the user's own, trusted folder or not: tabs whose path is
    not :func:`safe_tab_path` are dropped — one with unsaved text becomes an untitled
    ``recovered-<id>`` tab (text is never dropped). Main window and floating windows; in
    place; returns how many tabs were affected."""
    from untitled3000.core import window_session

    windows = window_session.parse_windows(session.misc)
    n = 0
    for group in [*session.groups, *(g for w in windows for g in w.groups)]:
        kept: list[ViewState] = []
        for v in group.tabs:
            if v.path is not None and not safe_tab_path(v.path, root):
                n += 1
                if v.buffer_id is None:
                    continue
                window_session._as_recovered(v)  # pyright: ignore[reportPrivateUsage]
            kept.append(v)
        group.tabs = kept
        group.active = min(group.active, max(len(kept) - 1, 0))
    window_session.store_windows(session, windows)
    return n


#: ``misc`` keys a foreign session keeps in an untrusted folder: views only
FOREIGN_MISC_KEEP = frozenset({"tab_layout", "windows", "active_window"})


def sanitize_foreign(session: Session, root: Path) -> list[str]:
    """A session that was not written by this editor installation (unsigned / not verified)
    in a folder that is not trusted: keep what only restores views, drop the rest. In place;
    returns what was dropped (for the log).

    Kept: the tabs of files inside the project and untitled tabs (their text comes only from
    the user's own hot-exit store), carets / scroll / folds / syntax, tab groups and their
    layout, floating editor windows (geometry clamped to the screens as always), the
    sidebar's visibility, width and expanded folders (relative ones only).
    Dropped: the pane layout (the user's global default is used: a shown pane can start a
    program, e.g. the terminal's ``terminal.start_on_show``), debug state (breakpoints with
    conditions, watches, the last launch configuration), plugins' web pane / tree view
    states, every tab's plugin state, preview state and preview-only provider (a file tab's
    title becomes its file name), tabs of files outside the project
    (a UNC path would connect to a server with the user's credentials; a tab with unsaved
    text becomes an untitled ``recovered-<id>`` tab instead: text is never dropped), and
    every ``misc`` key this version does not know."""
    from untitled3000.core import window_session

    dropped: list[str] = [k for k in session.misc if k not in FOREIGN_MISC_KEEP]
    for k in dropped:
        del session.misc[k]
    windows = window_session.parse_windows(session.misc)
    for group in [*session.groups, *(g for w in windows for g in w.groups)]:
        for v in group.tabs:
            v.plugin_state = {}
            v.preview = None
            # a preview-only tab opens with its provider without the file-pattern check
            # normal opening does (preview_registry.preview_only_for): opened as text
            v.preview_only = None
            if v.path is not None:  # the title shown until the tab is built: the real name
                v.display_name = v.path.name
    window_session.store_windows(session, windows)
    outside = restrict_paths(session, root)
    if outside:
        dropped.append(f"{outside} tab(s) outside the project")
    session.sidebar.expanded = [
        e for e in session.sidebar.expanded if (p := safe_parts(e)) is not None and p
    ]
    return dropped
