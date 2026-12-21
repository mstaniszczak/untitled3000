"""Sessions and hot exit (ARCHITECTURE §7).

Layout under ``sessions_dir`` (``AppPaths.sessions_dir``)::

    <key>/session.json        layout, tabs, carets, folds, sidebar ...  ("version": 1) — of
                              the no-project window, and of projects that cannot hold
                              their own (see below)
    <key>/buffers/<id>.txt    text of an unsaved (dirty) buffer, always UTF-8
    <key>/buffers/<id>.json   its TextFormat (encoding / BOM / EOL to use when saving)
    <key>/buffers/<id>.undo   optional undo/redo history of that buffer (``JournalSnapshot``,
                              JSON; carries a hash of the .txt it belongs to)

``<key>`` is ``<slug>-<hash>`` of the project root (readable folder name + short hash of the
normalised, on Windows case-folded path) or ``__scratch__`` for the no-project window.

**A project's session.json in the project** (a store with a
:class:`~untitled3000.core.project_state.LocalState`): written to
``<project>/.untitled/local/session.json`` when the folder can hold it (local, writable —
``core/project_state.py``), signed, with ``"buffers_key"`` naming the ``<key>`` its buffers
were written under; the hot-exit buffers always stay in ``<key>/buffers/`` here. A
successful write there removes ``<key>/session.json`` (the move from older versions); a
failed one writes ``<key>/session.json`` instead. Reading verifies the project copy first: a
foreign one (not signed by this installation) never beats the data copy, which is then kept;
of two own copies the newer one wins (the project's on a tie, a time stamp from the future
counts as the oldest — ``project_state.choose``); a project copy written for another path
(the folder was moved or copied) gets its tab paths rebased and finds its buffers under
the old ``buffers_key``; a foreign copy in an untrusted folder is restored as views only
(``project_state.sanitize_foreign``). The full table: docs/dev/sessions.md.

Guarantees
----------
* Every file is written atomically (temp file + ``os.replace``): a crash leaves the previous or
  the new version, never a torn file. Buffers are written *before* ``session.json`` and
  orphans are removed only *after* it, so the session on disk always finds its buffers.
* A store deletes only buffer files it wrote or loaded itself, never another process's (a
  second editor that saved the same session meanwhile): buffer ids are random
  (``Buffer.session_id``), and files nobody references come back as recovered tabs.
* Loading never raises, whatever a file holds: a corrupt/unknown ``session.json`` (also one
  larger than :data:`MAX_SESSION_BYTES` or nested deeper than :data:`MAX_SESSION_DEPTH`) is
  moved to ``session.json.bak`` and an empty session is returned — except a project's copy,
  which is left in place (it may be tracked by git) and ignored, its bytes copied to
  ``<key>/project-session.json.bak``. Hot-exit buffers are never silently dropped: buffers that no
  view references (crash between writes, corrupt session) come back as extra untitled tabs.

Threads: :class:`SessionStore` methods are blocking file I/O — call them from the executor
(collect the state and the dirty texts on the GUI thread first). A store serialises its own
calls with a lock.
"""

from __future__ import annotations

import contextlib
import hashlib
import logging
import math
import os
import re
import shutil
import threading
import time
import unicodedata
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from untitled3000.core import project_state
from untitled3000.core.jsonstore import (
    atomic_write_bytes,
    atomic_write_json,
    load_json,
    quarantine,
    remove_stale_temp_files,
)
from untitled3000.core.paths import normalize_path, path_key
from untitled3000.core.textfile import TextFormat
from untitled3000.core.undo_journal import JournalSnapshot
from untitled3000.core.view_state import parse_states
from untitled3000.platform import IS_WINDOWS

log = logging.getLogger(__name__)

SCHEMA_VERSION = 1
SCRATCH_KEY = "__scratch__"
SESSION_FILE = "session.json"
BUFFERS_DIR = "buffers"
#: temp files of an interrupted write are removed once this old (younger: another process
#: may be writing them right now)
STALE_TEMP_S = 600.0
#: a session.json larger than this is not read (treated as corrupt): a file someone else wrote
#: (a repository's) is parsed on the GUI thread; the editor's own are a few KB to a few MB
MAX_SESSION_BYTES = 16 * 1024 * 1024
#: nesting deeper than this counts as corrupt (the editor's own documents nest ~15 levels
#: plus what plugins keep per tab)
MAX_SESSION_DEPTH = 512
#: the copy of a bad project session.json kept in ``<key>/`` (the file itself is left alone)
PROJECT_BAK = "project-session.json.bak"

_EOL_TO_NAME = {"\n": "lf", "\r\n": "crlf", "\r": "cr"}
_NAME_TO_EOL = {v: k for k, v in _EOL_TO_NAME.items()}
_BUFFER_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

type Orientation = Literal["horizontal", "vertical"]
type DirtyBuffers = Mapping[str, tuple[str, TextFormat]]
type Histories = Mapping[str, JournalSnapshot]
type Bad = Callable[[Path, str], object]  # what happens to a bad session file


# --- tolerant field readers -------------------------------------------------------------------


def _int(v: Any, default: int = 0) -> int:
    return v if isinstance(v, int) and not isinstance(v, bool) else default


def _opt_int(v: Any) -> int | None:
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def _str(v: Any, default: str = "") -> str:
    return v if isinstance(v, str) else default


def _opt_str(v: Any) -> str | None:
    return v if isinstance(v, str) and v else None


def _bool(v: Any, default: bool = False) -> bool:
    return v if isinstance(v, bool) else default


def _obj(v: Any) -> dict[str, Any]:
    return v if isinstance(v, dict) else {}


def _list(v: Any) -> list[Any]:
    return v if isinstance(v, list) else []


def _opt_path(v: Any) -> Path | None:
    # NUL: no file system has such a name, and os.path.abspath raises for it
    return Path(v) if isinstance(v, str) and v and "\0" not in v else None


def _preview(v: Any) -> dict[str, Any] | None:
    """A tab's preview state, validated and normalised (``core/previews.py``)."""
    from untitled3000.core.previews import parse_state, state_to_json

    state = parse_state(v)
    return state_to_json(state) if state is not None else None


def _preview_only(v: Any) -> str | None:
    """A preview-only tab's provider key (``core/previews.py``), or None."""
    from untitled3000.core.previews import valid_provider_key

    return v if valid_provider_key(v) else None


def is_valid_buffer_id(buffer_id: str) -> bool:
    return bool(_BUFFER_ID.match(buffer_id))


# --- model ------------------------------------------------------------------------------------


@dataclass(slots=True)
class ViewState:
    """One tab. ``path`` for files, ``untitled_id`` for never-saved buffers.

    ``selections`` are ``(anchor, caret)`` UTF-8 byte positions (Scintilla), main selection
    first. ``disk_mtime_ns``/``disk_size`` describe the file when the buffer became dirty — on
    restore, a different disk state means the file changed meanwhile (→ conflict, not reload).
    """

    path: Path | None = None
    untitled_id: str | None = None
    display_name: str = ""
    syntax: str = "plain"
    # the user picked ``syntax`` (View: Set Syntax): restored as it is; otherwise a restored
    # tab is detected again (a language pack installed or removed meanwhile), API 1.8.0
    syntax_chosen: bool = False
    encoding: str = "utf-8"
    eol: str = "\n"
    bom: bool = False
    selections: list[tuple[int, int]] = field(default_factory=list)
    first_visible_line: int = 0
    folded_lines: list[int] = field(default_factory=list)
    dirty: bool = False
    buffer_id: str | None = None
    disk_mtime_ns: int | None = None
    disk_size: int | None = None
    # the tab's preview (core/previews.py: provider, layout, shown, sash, collapsed, state);
    # None: nothing to remember
    preview: dict[str, Any] | None = None
    # a preview-only tab (Plugin API 1.3.0): the key of the provider that shows the file;
    # its text is never read (None: an ordinary tab)
    preview_only: str | None = None
    # plugin name -> its JSON object for this tab (Plugin API 1.2.0, core/view_state.py)
    plugin_state: dict[str, dict[str, Any]] = field(default_factory=dict)

    @property
    def fmt(self) -> TextFormat:
        return TextFormat(self.encoding, self.bom, self.eol)

    def to_json(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "path": str(self.path) if self.path is not None else None,
            "untitled_id": self.untitled_id,
            "display_name": self.display_name,
            "syntax": self.syntax,
            "encoding": self.encoding,
            "eol": _EOL_TO_NAME.get(self.eol, "lf"),
            "bom": self.bom,
            "selections": [[a, c] for a, c in self.selections],
            "first_visible_line": self.first_visible_line,
            "folded_lines": list(self.folded_lines),
            "dirty": self.dirty,
            "buffer_id": self.buffer_id,
            "disk_mtime_ns": self.disk_mtime_ns,
            "disk_size": self.disk_size,
        }
        if self.syntax_chosen:  # only then: older files stay as they were
            d["syntax_chosen"] = True
        if self.preview is not None:
            d["preview"] = self.preview
        if self.preview_only is not None:  # only then: older files stay as they were
            d["preview_only"] = self.preview_only
        if self.plugin_state:  # only when a plugin keeps something: older files stay as they were
            d["plugin_state"] = self.plugin_state
        return d

    @classmethod
    def from_json(cls, d: dict[str, Any]) -> ViewState:
        sels: list[tuple[int, int]] = []
        for s in _list(d.get("selections")):
            if (
                isinstance(s, list)
                and len(s) == 2
                and all(isinstance(x, int) and not isinstance(x, bool) and x >= 0 for x in s)
            ):
                sels.append((s[0], s[1]))
        buffer_id = _opt_str(d.get("buffer_id"))
        if buffer_id is not None and not is_valid_buffer_id(buffer_id):
            buffer_id = None
        return cls(
            path=_opt_path(d.get("path")),
            untitled_id=_opt_str(d.get("untitled_id")),
            display_name=_str(d.get("display_name")),
            syntax=_str(d.get("syntax"), "plain") or "plain",
            syntax_chosen=d.get("syntax_chosen") is True,
            encoding=_str(d.get("encoding"), "utf-8") or "utf-8",
            eol=_NAME_TO_EOL.get(_str(d.get("eol")), "\n"),
            bom=_bool(d.get("bom")),
            selections=sels,
            first_visible_line=max(0, _int(d.get("first_visible_line"))),
            folded_lines=sorted({x for x in _list(d.get("folded_lines")) if _int(x, -1) >= 0}),
            dirty=_bool(d.get("dirty")),
            buffer_id=buffer_id,
            disk_mtime_ns=_opt_int(d.get("disk_mtime_ns")),
            disk_size=_opt_int(d.get("disk_size")),
            preview=_preview(d.get("preview")),
            preview_only=_preview_only(d.get("preview_only")),
            plugin_state=parse_states(d.get("plugin_state")),
        )


@dataclass(slots=True)
class GroupState:
    """One editor group (pane) of a split layout."""

    tabs: list[ViewState] = field(default_factory=list)
    active: int = 0

    def to_json(self) -> dict[str, Any]:
        return {"tabs": [t.to_json() for t in self.tabs], "active": self.active}

    @classmethod
    def from_json(cls, d: dict[str, Any]) -> GroupState:
        tabs = [ViewState.from_json(t) for t in _list(d.get("tabs")) if isinstance(t, dict)]
        active = _int(d.get("active"))
        return cls(tabs, min(max(active, 0), max(len(tabs) - 1, 0)))


@dataclass(slots=True)
class LayoutState:
    """How groups are arranged: side by side (``horizontal``) or stacked (``vertical``).

    ``ratios`` are the relative sizes of the groups (empty = equal). Grids can be added later
    as a new orientation without breaking version 1 files.
    """

    orientation: Orientation = "horizontal"
    ratios: list[float] = field(default_factory=list)

    def to_json(self) -> dict[str, Any]:
        return {"orientation": self.orientation, "ratios": list(self.ratios)}

    @classmethod
    def from_json(cls, d: dict[str, Any]) -> LayoutState:
        o = d.get("orientation")
        ratios = [r for r in map(_ratio, _list(d.get("ratios"))) if r is not None]
        return cls("vertical" if o == "vertical" else "horizontal", ratios)


def _ratio(v: Any) -> float | None:
    """A positive finite number as a float (``10**400`` is none: no float holds it)."""
    if not isinstance(v, int | float) or isinstance(v, bool):
        return None
    try:
        r = float(v)
    except OverflowError:
        return None
    return r if r > 0 and math.isfinite(r) else None


@dataclass(slots=True)
class SidebarState:
    visible: bool = True
    width: int = 260
    expanded: list[str] = field(default_factory=list)  # POSIX paths relative to the root

    def to_json(self) -> dict[str, Any]:
        return {"visible": self.visible, "width": self.width, "expanded": list(self.expanded)}

    @classmethod
    def from_json(cls, d: dict[str, Any]) -> SidebarState:
        return cls(
            visible=_bool(d.get("visible"), True),
            width=max(0, _int(d.get("width"), 260)),
            expanded=[e for e in _list(d.get("expanded")) if isinstance(e, str)],
        )


@dataclass(slots=True)
class Session:
    project_root: Path | None = None  # None = scratch window
    groups: list[GroupState] = field(default_factory=lambda: [GroupState()])
    active_group: int = 0
    layout: LayoutState = field(default_factory=LayoutState)
    sidebar: SidebarState = field(default_factory=SidebarState)
    misc: dict[str, Any] = field(default_factory=dict)  # free-form, for later features

    def views(self) -> list[ViewState]:
        return [v for g in self.groups for v in g.tabs]

    def to_json(self) -> dict[str, Any]:
        return {
            "version": SCHEMA_VERSION,
            "project_root": str(self.project_root) if self.project_root is not None else None,
            "groups": [g.to_json() for g in self.groups],
            "active_group": self.active_group,
            "layout": self.layout.to_json(),
            "sidebar": self.sidebar.to_json(),
            "misc": self.misc,
        }

    @classmethod
    def from_json(cls, d: dict[str, Any], project_root: Path | None) -> Session:
        groups = [GroupState.from_json(g) for g in _list(d.get("groups")) if isinstance(g, dict)]
        if not groups:
            groups = [GroupState()]
        active = min(max(_int(d.get("active_group")), 0), len(groups) - 1)
        return cls(
            project_root=project_root,
            groups=groups,
            active_group=active,
            layout=LayoutState.from_json(_obj(d.get("layout"))),
            sidebar=SidebarState.from_json(_obj(d.get("sidebar"))),
            misc=_obj(d.get("misc")),
        )


# --- keys -------------------------------------------------------------------------------------


def _slug(name: str) -> str:
    ascii_name = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_name.lower()).strip("-")
    return slug[:32].rstrip("-") or "project"


def session_key(project_root: str | os.PathLike[str] | None) -> str:
    """Directory name for a project's session: readable slug + short hash of the path key.

    Stable across spellings of the same folder (case and trailing separators on Windows).
    """
    if project_root is None:
        return SCRATCH_KEY
    root = normalize_path(project_root)
    digest = hashlib.blake2s(path_key(root).encode("utf-8"), digest_size=5).hexdigest()
    return f"{_slug(root.name)}-{digest}"


def _legacy_session_key(project_root: str | os.PathLike[str]) -> str:
    """:func:`session_key` as computed before WSL paths were canonicalised (plain
    ``normpath(abspath())``, case-folded on Windows), for
    :meth:`SessionStore.adopt_legacy_keys`."""
    s = os.path.normpath(os.path.abspath(os.fspath(project_root)))
    key = s.casefold() if IS_WINDOWS else s
    digest = hashlib.blake2s(key.encode("utf-8"), digest_size=5).hexdigest()
    return f"{_slug(Path(s).name)}-{digest}"


# --- store ------------------------------------------------------------------------------------


class SessionStore:
    def __init__(
        self, sessions_dir: Path, *, local: project_state.LocalState | None = None
    ) -> None:
        self.sessions_dir = sessions_dir
        # where projects keep their own session.json (None: everything in sessions_dir)
        self.local = local
        self._lock = threading.Lock()
        # (key, buffer id) -> the buffers/ folder of another key a buffer was loaded from
        # (a moved project: its session names the key it was saved under)
        self._alt_buffers: dict[tuple[str, str], Path] = {}
        # (key, buffer id) -> (content hash, format, text, encoded size) already on disk:
        # skip rewriting unchanged buffers (the format alone can change: encoding, BOM, line
        # endings); the same text object again (the editor reuses it while the tab is
        # unchanged) is not even encoded and hashed again
        self._written: dict[tuple[str, str], tuple[bytes, TextFormat, str, int]] = {}
        # (key, buffer id) -> (text hash, journal revision) of the .undo file on disk
        self._written_undo: dict[tuple[str, str], tuple[bytes, tuple[int, int]]] = {}
        # key -> buffer ids this store wrote or loaded: the only files it may delete
        self._known: dict[str, set[str]] = {}
        # keys whose data-folder session.json was read in place of a foreign project copy:
        # writing the project does not delete it (a later load that finds the project copy
        # verified as the user's own allows that again)
        self._keep_data: set[str] = set()
        self._unsigned_logged: set[str] = set()  # keys whose "cannot be signed" was logged

    def dir_for(self, project_root: str | os.PathLike[str] | None) -> Path:
        """The folder in the user data folder with the hot-exit buffers (and the session
        file of projects that do not hold their own)."""
        return self.sessions_dir / session_key(project_root)

    def project_file(self, project_root: str | os.PathLike[str] | None) -> Path | None:
        """``<project>/.untitled/local/session.json`` when the project holds its own session
        now, else None (no file system access)."""
        if self.local is None or project_root is None:
            return None
        return self.local.session_file(normalize_path(project_root))

    def session_file(self, project_root: str | os.PathLike[str] | None) -> Path:
        """Where the next save writes the session document."""
        return self.project_file(project_root) or self.dir_for(project_root) / SESSION_FILE

    def _write_doc(self, root: Path | None, d: Path, doc: dict[str, Any]) -> None:
        """Lock held: write a session document — into the project when it holds its own
        (then the user data copy goes: moved), else (or when that fails, or the document
        cannot be signed: no usable key) into ``d``."""
        target = self.project_file(root)
        local = self.local
        sig: str | None = None
        signed = {**doc, project_state.BUFFERS_KEY: d.name}
        if target is not None and local is not None and root is not None:
            sig = local.signer.sign(signed)
            if sig is None and d.name not in self._unsigned_logged:
                self._unsigned_logged.add(d.name)
                log.warning("session of %s cannot be signed: kept in the user data folder", root)
        if target is not None and local is not None and root is not None and sig is not None:
            signed[project_state.SIGNATURE_KEY] = sig
            try:
                local.ensure(root)
                atomic_write_json(target, signed)
            except OSError as e:
                local.failed(root, e)
            else:
                remove_stale_temp_files(target.parent, min_age_s=STALE_TEMP_S)
                if d.name in self._keep_data:
                    return  # read instead of a foreign project copy: never deleted for it
                try:
                    (d / SESSION_FILE).unlink(missing_ok=True)
                except OSError as e:  # harmless: the newer project copy wins when read
                    log.info("old session copy %s not removed: %s", d / SESSION_FILE, e)
                return
        atomic_write_json(d / SESSION_FILE, doc)

    def save(
        self,
        session: Session,
        dirty_buffers: DirtyBuffers | None = None,
        histories: Histories | None = None,
    ) -> None:
        """Persist ``session`` and the texts of its dirty buffers (``{buffer_id: (text, fmt)}``).

        ``histories`` (``{buffer_id: JournalSnapshot}``) are the undo histories of those
        buffers; a buffer without one (or with an empty one) loses its stored history.
        Buffer files not in ``dirty_buffers`` that this store wrote or loaded are deleted
        afterwards (they were saved or closed); other files are left alone.
        Raises ``OSError`` if the session could not be written (the old one stays intact).
        """
        histories = histories or {}
        buffers = dict(dirty_buffers or {})
        for bid in buffers:
            if not is_valid_buffer_id(bid):
                raise ValueError(f"invalid buffer id {bid!r} (use [A-Za-z0-9_-], ≤ 64 chars)")
        key = session_key(session.project_root)
        d = self.sessions_dir / key
        bdir = d / BUFFERS_DIR
        with self._lock:
            if buffers:
                bdir.mkdir(parents=True, exist_ok=True)
            for bid, (text, fmt) in buffers.items():
                txt = bdir / f"{bid}.txt"
                written = self._written.get((key, bid))
                if written is not None and written[2] is text:
                    digest, size = written[0], written[3]
                    new_text = not txt.exists()
                    data = text.encode("utf-8", errors="surrogatepass") if new_text else b""
                else:
                    data = text.encode("utf-8", errors="surrogatepass")
                    digest, size = hashlib.blake2b(data, digest_size=16).digest(), len(data)
                    new_text = written is None or written[0] != digest or not txt.exists()
                if new_text:
                    atomic_write_bytes(txt, data)
                if new_text or written is None or written[1] != fmt:
                    atomic_write_json(
                        bdir / f"{bid}.json",
                        {
                            "encoding": fmt.encoding,
                            "bom": fmt.bom,
                            "eol": _EOL_TO_NAME.get(fmt.eol, "lf"),
                            "saved_at": time.time(),
                        },
                    )
                self._written[(key, bid)] = (digest, fmt, text, size)
                self._known.setdefault(key, set()).add(bid)
                self._save_history(key, bdir, bid, digest, size, histories.get(bid))
            doc = session.to_json()
            doc["saved_at"] = time.time()
            pr = session.project_root
            self._write_doc(normalize_path(pr) if pr is not None else None, d, doc)
            self._collect_garbage(key, bdir, set(buffers))

    def _save_history(
        self,
        key: str,
        bdir: Path,
        bid: str,
        digest: bytes,
        text_bytes: int,
        snap: JournalSnapshot | None,
    ) -> None:
        """Written after the .txt; its text hash makes a torn pair (crash in between)
        harmless — the history is then ignored on load. Only as much history as can be
        restored quickly is kept (``JournalSnapshot.limited``)."""
        path = bdir / f"{bid}.undo"
        if snap is not None:
            snap = snap.limited(text_bytes)
        if snap is None or not snap.steps:
            if self._written_undo.pop((key, bid), None) is not None or path.exists():
                with contextlib.suppress(OSError):
                    path.unlink()
            return
        token = (digest, snap.revision)
        unchanged = snap.revision != (0, 0) and self._written_undo.get((key, bid)) == token
        if unchanged and path.exists():
            return
        atomic_write_bytes(path, snap.dumps(digest.hex()))
        self._written_undo[(key, bid)] = token

    def _collect_garbage(self, key: str, bdir: Path, keep: set[str]) -> None:
        """Delete the buffer files of this store (written or loaded) no longer in ``keep``.
        Files of other processes stay; temp files only once they are old (a crash)."""
        if not bdir.is_dir():
            return
        remove_stale_temp_files(bdir, min_age_s=STALE_TEMP_S)
        remove_stale_temp_files(bdir.parent, min_age_s=STALE_TEMP_S)
        known = self._known.setdefault(key, set())
        gone = known - keep
        for p in bdir.iterdir():
            if p.suffix in (".txt", ".json", ".undo") and p.stem in gone:
                with contextlib.suppress(OSError):
                    p.unlink()
        for bid in gone:
            self._written.pop((key, bid), None)
            self._written_undo.pop((key, bid), None)
        known -= gone

    def load(
        self, project_root: str | os.PathLike[str] | None
    ) -> tuple[Session, dict[str, tuple[str, TextFormat]]]:
        """``(session, {buffer_id: (text, fmt)})``. Never raises (see module docstring).

        Views whose hot-exit buffer is missing come back with ``dirty=False`` and no
        ``buffer_id`` (the file will simply be loaded from disk). The tabs of floating
        windows (``misc["windows"]``, ``core/window_session``) are loaded too, so their
        buffers are not taken for orphans; each buffer and file is kept once across the
        windows (``window_session.dedupe``).
        """
        from untitled3000.core import window_session  # here: it imports this module

        root = normalize_path(project_root) if project_root is not None else None
        d = self.sessions_dir / session_key(root)
        with self._lock:
            try:
                session, alt = self._read_session(root, d)
            except Exception:  # the load boundary (GUI thread, project open): never raises
                log.exception("cannot read the session of %s", root or "the no-project window")
                session, alt = Session(project_root=root), None
            windows = window_session.parse_windows(session.misc)
            buffers: dict[str, tuple[str, TextFormat]] = {}
            bdir = d / BUFFERS_DIR
            for view in [*session.views(), *(v for w in windows for v in w.views())]:
                if view.buffer_id is None:
                    view.dirty = False
                    continue
                loaded = self._read_buffer(bdir, view.buffer_id)
                if loaded is None and alt is not None:  # a moved project's buffers
                    loaded = self._read_buffer(alt, view.buffer_id)
                    if loaded is not None:
                        self._alt_buffers[(d.name, view.buffer_id)] = alt
                if loaded is None:
                    log.warning("hot-exit buffer %s missing for %s", view.buffer_id, view.path)
                    view.buffer_id, view.dirty = None, False
                else:
                    buffers[view.buffer_id] = loaded
            self._recover_orphans(session, bdir, buffers)
            window_session.dedupe(session, windows)
            window_session.store_windows(session, windows)
            self._known.setdefault(d.name, set()).update(buffers)
        return session, buffers

    def load_history(
        self, project_root: str | os.PathLike[str] | None, buffer_id: str, text: str
    ) -> JournalSnapshot | None:
        """The stored undo history of a hot-exit buffer whose current text is ``text``;
        ``None`` if there is none or it doesn't belong to that text. Never raises."""
        if not is_valid_buffer_id(buffer_id):
            return None
        root = normalize_path(project_root) if project_root is not None else None
        key = session_key(root)
        bdir = self._alt_buffers.get((key, buffer_id), self.sessions_dir / key / BUFFERS_DIR)
        path = bdir / f"{buffer_id}.undo"
        try:
            data = path.read_bytes()
        except OSError:
            return None
        raw = text.encode("utf-8", errors="surrogatepass")  # once: it can be tens of MB
        digest = hashlib.blake2b(raw, digest_size=16).digest()
        snap = JournalSnapshot.loads(data, digest.hex())
        if snap is None:
            log.warning("ignoring undo history %s (corrupt or for another text)", path.name)
            return None
        return snap.limited(len(raw))

    def adopt_legacy_keys(self, roots: Iterable[str | os.PathLike[str]]) -> list[str]:
        r"""Rename session folders saved under a project spelling that :func:`session_key`
        no longer produces — so far only WSL aliases (``\\wsl$\X\p`` is now keyed as
        ``\\wsl.localhost\X\p``). ``roots`` are project paths as stored (recent list, global
        state). Never overwrites an existing session; returns the new keys adopted. Call at
        startup, before any session is loaded."""
        adopted: list[str] = []
        with self._lock:
            for root in roots:
                old, new = _legacy_session_key(root), session_key(root)
                src, dst = self.sessions_dir / old, self.sessions_dir / new
                if old == new or not src.is_dir() or dst.exists():
                    continue
                try:
                    src.rename(dst)
                except OSError as e:
                    log.warning("cannot adopt session %s as %s: %s", old, new, e)
                    continue
                log.info("session %s adopted as %s", old, new)
                adopted.append(new)
        return adopted

    def forget_buffers(
        self, project_root: str | os.PathLike[str] | None, buffer_ids: Iterable[str]
    ) -> None:
        """Drop the unsaved text of ``buffer_ids`` from a saved session (the user chose not
        to save them): their file tabs stay as clean tabs, their untitled tabs go, the
        buffer files are deleted. Other tabs and buffers are kept. Raises ``OSError``."""
        ids = {b for b in buffer_ids if is_valid_buffer_id(b)}
        if not ids:
            return
        root = normalize_path(project_root) if project_root is not None else None
        d = self.sessions_dir / session_key(root)
        with self._lock:
            project_file = self.project_file(root)
            if (d / SESSION_FILE).exists() or (project_file is not None and project_file.exists()):
                from untitled3000.core import window_session  # here: it imports this module

                session, _alt = self._read_session(root, d)
                windows = window_session.parse_windows(session.misc)
                for g in [*session.groups, *(g for w in windows for g in w.groups)]:
                    g.tabs = [t for t in g.tabs if not (t.buffer_id in ids and t.path is None)]
                    g.active = min(g.active, max(len(g.tabs) - 1, 0))
                    for t in g.tabs:
                        if t.buffer_id in ids:
                            t.buffer_id, t.dirty = None, False
                window_session.store_windows(session, windows)
                doc = session.to_json()
                doc["saved_at"] = time.time()
                self._write_doc(root, d, doc)
            bdir = d / BUFFERS_DIR
            for bid in ids:
                for suffix in (".txt", ".json", ".undo"):
                    with contextlib.suppress(OSError):
                        (bdir / f"{bid}{suffix}").unlink()
                self._written.pop((d.name, bid), None)
                self._written_undo.pop((d.name, bid), None)
            self._known.get(d.name, set()).difference_update(ids)

    def delete(self, project_root: str | os.PathLike[str] | None) -> None:
        """Forget a project's session and hot-exit buffers (the copy in the project too)."""
        d = self.dir_for(project_root)
        with self._lock:
            key = d.name
            self._written = {k: v for k, v in self._written.items() if k[0] != key}
            self._written_undo = {k: v for k, v in self._written_undo.items() if k[0] != key}
            self._known.pop(key, None)
            shutil.rmtree(d, ignore_errors=True)
            if project_root is not None and self.local is not None:
                root = normalize_path(project_root)
                # never through a link / junction: that would delete another folder's file
                if not self.local.redirected(root, file=SESSION_FILE):
                    with contextlib.suppress(OSError):
                        (project_state.local_dir(root) / SESSION_FILE).unlink(missing_ok=True)

    def _read_session(self, root: Path | None, d: Path) -> tuple[Session, Path | None]:
        """Lock held: the session to restore (see the module docs: which copy, rebased,
        sanitised) and the ``buffers/`` folder of another key its buffers may be in."""
        project_file = self.project_file(root)
        local = self.local

        def set_aside(path: Path, reason: str) -> None:
            self._set_aside(path, reason, d)

        data_doc = self._load_doc(d / SESSION_FILE)
        project_doc = self._load_doc(project_file, set_aside) if project_file is not None else None
        # verified first: nothing in a document that is not the user's own is believed,
        # its saved_at included (project_state.choose)
        own = project_doc is not None and local is not None and local.signer.verify(project_doc)
        which = project_state.choose(project_doc, data_doc, own=own)
        if own:
            self._keep_data.discard(d.name)
        elif project_doc is not None and which == "data":
            # the user's data copy stays until a project copy of their own replaces it
            self._keep_data.add(d.name)
            log.warning(
                "session %s was not written by this editor: the user's own copy in %s is "
                "used and kept",
                project_file,
                d / SESSION_FILE,
            )
        if which is None:
            return Session(project_root=root), None
        if which == "data" or project_doc is None or local is None or root is None:
            assert data_doc is not None
            return self._from_doc(data_doc, d / SESSION_FILE, root), None
        assert project_file is not None
        session = self._from_doc(project_doc, project_file, root, set_aside)
        trusted = own or local.is_trusted(root)
        saved_root = project_doc.get("project_root")
        if isinstance(saved_root, str) and saved_root:
            moved = project_state.rebase(session, saved_root, root)
            if moved:
                log.info(
                    "session of %s was saved at %s: %d tab paths moved", root, saved_root, moved
                )
        if not trusted:
            dropped = project_state.sanitize_foreign(session, root)
            log.warning(
                "session %s was not written by this editor and the folder is not trusted: "
                "restored as views only (dropped: %s)",
                project_file,
                ", ".join(dropped) or "nothing",
            )
            return session, None
        if not own:
            # a trusted folder restores a foreign session's layout, debug and plugin state,
            # but never its paths outside the project (UNC / device paths) nor another
            # project's hot-exit buffers (buffers_key)
            outside = project_state.restrict_paths(session, root)
            log.warning(
                "session %s was not written by this editor; the folder is trusted: restored "
                "without other projects' buffers%s",
                project_file,
                f" and {outside} tab(s) outside the project" if outside else "",
            )
            return session, None
        bkey = project_state.buffers_key(project_doc)
        alt = self.sessions_dir / bkey / BUFFERS_DIR if bkey and bkey != d.name else None
        return session, alt

    def _load_doc(self, path: Path, bad: Bad = quarantine) -> dict[str, Any] | None:
        """A session document of a supported version, or None. Never raises, whatever the
        file holds: a bad file (corrupt, too large or too deep, not an object, an unknown
        version) goes to ``bad`` (default: quarantined as ``.bak``)."""
        try:
            data = load_json(
                path, max_bytes=MAX_SESSION_BYTES, max_depth=MAX_SESSION_DEPTH, on_bad=bad
            )
            if data is None:
                return None
            if not isinstance(data, dict):
                bad(path, "session is not a JSON object")
                return None
            version = data.get("version")  # pyright: ignore[reportUnknownMemberType]
            if version != SCHEMA_VERSION:
                bad(path, f"unsupported session version {str(version)[:40]!r}")
                return None
            return data  # pyright: ignore[reportUnknownVariableType]
        except Exception:  # the load boundary: a session never keeps a project from opening
            log.exception("cannot read session %s", path)
            bad(path, "unreadable session")
            return None

    def _from_doc(
        self, data: dict[str, Any], path: Path, root: Path | None, bad: Bad = quarantine
    ) -> Session:
        try:
            return Session.from_json(data, root)
        except Exception:  # defensive: a bug in from_json must not block startup
            log.exception("cannot read session %s", path)
            bad(path, "unreadable session")
            return Session(project_root=root)

    @staticmethod
    def _set_aside(path: Path, reason: str, d: Path) -> None:
        """A bad session.json in a project: left where it is — renaming a file in a
        repository's working tree would show in git (it may be tracked; a folder without the
        editor's own ``.gitignore`` would show the ``.bak``) — and ignored; the next save
        replaces it. A copy of its bytes goes to ``<key>/project-session.json.bak`` in the
        user data folder (the evidence of a damaged file of the user's own). Never raises."""
        bak = d / PROJECT_BAK
        try:
            with path.open("rb") as f:
                data = f.read(MAX_SESSION_BYTES + 1)
            if len(data) <= MAX_SESSION_BYTES:
                atomic_write_bytes(bak, data, fsync=False)
            else:
                bak = None
        except OSError as e:
            log.error("%s: %s; ignored (no copy kept: %s)", path, reason, e)
            return
        log.warning("%s: %s; ignored%s", path, reason, f" (copy in {bak})" if bak else "")

    def _load_session(self, path: Path, root: Path | None) -> Session:
        data = self._load_doc(path)
        return Session(project_root=root) if data is None else self._from_doc(data, path, root)

    def _read_buffer(self, bdir: Path, bid: str) -> tuple[str, TextFormat] | None:
        try:
            data = (bdir / f"{bid}.txt").read_bytes()
        except OSError:
            return None
        try:
            text = data.decode("utf-8", errors="surrogatepass")
        except UnicodeDecodeError as e:
            # not what we wrote (a disk error, another program): keep the exact bytes in a
            # backup outside buffers/ (never collected) and restore what can be decoded —
            # one bad file must not keep the project from opening
            text = data.decode("utf-8", errors="replace")
            bak = bdir.parent / f"{bid}.txt.bak"
            try:
                atomic_write_bytes(bak, data)
            except OSError as err:
                log.error("hot-exit buffer %s is not UTF-8 (%s); no backup: %s", bid, e, err)
            else:
                log.warning(
                    "hot-exit buffer %s is not UTF-8 (%s); original kept in %s", bid, e, bak
                )
        meta = load_json(bdir / f"{bid}.json")
        m = _obj(meta)
        fmt = TextFormat(
            _str(m.get("encoding"), "utf-8") or "utf-8",
            _bool(m.get("bom")),
            _NAME_TO_EOL.get(_str(m.get("eol")), "\n"),
        )
        return text, fmt

    def _recover_orphans(
        self, session: Session, bdir: Path, buffers: dict[str, tuple[str, TextFormat]]
    ) -> None:
        if not bdir.is_dir():
            return
        orphans = sorted(
            p.stem
            for p in bdir.glob("*.txt")
            if p.stem not in buffers and is_valid_buffer_id(p.stem)
        )
        for bid in orphans:
            loaded = self._read_buffer(bdir, bid)
            if loaded is None:
                continue
            log.warning("recovering unreferenced hot-exit buffer %s", bid)
            buffers[bid] = loaded
            fmt = loaded[1]
            session.groups[-1].tabs.append(
                ViewState(
                    untitled_id=bid,
                    display_name=f"recovered-{bid}",
                    encoding=fmt.encoding,
                    eol=fmt.eol,
                    bom=fmt.bom,
                    dirty=True,
                    buffer_id=bid,
                )
            )


class NullSessionStore(SessionStore):
    """The store of a *separate* editor (``--new-instance``, or the running editor did not
    answer): it never reads, writes or deletes anything in the sessions folder — that
    belongs to the editor owning the instance (``services/single_instance.py``)."""

    def save(
        self,
        session: Session,
        dirty_buffers: DirtyBuffers | None = None,
        histories: Histories | None = None,
    ) -> None:
        return None

    def load(
        self, project_root: str | os.PathLike[str] | None
    ) -> tuple[Session, dict[str, tuple[str, TextFormat]]]:
        root = normalize_path(project_root) if project_root is not None else None
        return Session(project_root=root), {}

    def load_history(
        self, project_root: str | os.PathLike[str] | None, buffer_id: str, text: str
    ) -> JournalSnapshot | None:
        return None

    def adopt_legacy_keys(self, roots: Iterable[str | os.PathLike[str]]) -> list[str]:
        return []

    def forget_buffers(
        self, project_root: str | os.PathLike[str] | None, buffer_ids: Iterable[str]
    ) -> None:
        return None

    def delete(self, project_root: str | os.PathLike[str] | None) -> None:
        return None


# --- global state -----------------------------------------------------------------------------


@dataclass(slots=True)
class WindowGeometry:
    x: int
    y: int
    width: int
    height: int
    maximized: bool = False

    def to_json(self) -> dict[str, Any]:
        return {
            "x": self.x,
            "y": self.y,
            "width": self.width,
            "height": self.height,
            "maximized": self.maximized,
        }

    @classmethod
    def from_json(cls, d: Any) -> WindowGeometry | None:
        if not isinstance(d, dict):
            return None
        w, h = _int(d.get("width")), _int(d.get("height"))
        if w <= 0 or h <= 0:
            return None
        return cls(_int(d.get("x")), _int(d.get("y")), w, h, _bool(d.get("maximized")))


def _paths(v: Any) -> list[Path]:
    out: list[Path] = []
    seen: set[str] = set()
    for s in _list(v):
        if isinstance(s, str) and s:
            k = path_key(s)
            if k not in seen:
                seen.add(k)
                out.append(Path(s))
    return out


@dataclass(slots=True)
class GlobalState:
    """App-wide state (``AppPaths.state_file``): what to reopen and window placement."""

    open_projects: list[Path] = field(default_factory=list)  # in window/tab order
    last_active_project: Path | None = None
    window: WindowGeometry | None = None
    palette_mru: dict[str, list[str]] = field(default_factory=dict)  # palette kind -> items
    recently_closed: list[Path] = field(default_factory=list)  # newest first
    misc: dict[str, Any] = field(default_factory=dict)

    MAX_RECENTLY_CLOSED = 50
    MAX_PALETTE_MRU = 100

    def note_closed(self, path: str | os.PathLike[str]) -> None:
        p = normalize_path(path)
        k = path_key(p)
        self.recently_closed = [p, *(q for q in self.recently_closed if path_key(q) != k)]
        del self.recently_closed[self.MAX_RECENTLY_CLOSED :]

    def pop_closed(self) -> Path | None:
        """For "Reopen Closed File": the most recently closed path (removed from the list)."""
        return self.recently_closed.pop(0) if self.recently_closed else None

    def note_palette_use(self, kind: str, item: str) -> None:
        items = [item, *(i for i in self.palette_mru.get(kind, []) if i != item)]
        self.palette_mru[kind] = items[: self.MAX_PALETTE_MRU]

    def to_json(self) -> dict[str, Any]:
        last = self.last_active_project
        return {
            "version": SCHEMA_VERSION,
            "open_projects": [str(p) for p in self.open_projects],
            "last_active_project": str(last) if last is not None else None,
            "window": self.window.to_json() if self.window is not None else None,
            "palette_mru": {k: list(v) for k, v in self.palette_mru.items()},
            "recently_closed": [str(p) for p in self.recently_closed],
            "misc": self.misc,
        }

    @classmethod
    def from_json(cls, d: dict[str, Any]) -> GlobalState:
        mru: dict[str, list[str]] = {}
        for k, v in _obj(d.get("palette_mru")).items():
            items = [i for i in _list(v) if isinstance(i, str)]
            if items:
                mru[k] = items[: cls.MAX_PALETTE_MRU]
        return cls(
            open_projects=_paths(d.get("open_projects")),
            last_active_project=_opt_path(d.get("last_active_project")),
            window=WindowGeometry.from_json(d.get("window")),
            palette_mru=mru,
            recently_closed=_paths(d.get("recently_closed"))[: cls.MAX_RECENTLY_CLOSED],
            misc=_obj(d.get("misc")),
        )

    @classmethod
    def load(cls, path: Path) -> GlobalState:
        """Never raises; corrupt or unknown-version files are moved to ``.bak``."""
        data = load_json(path)
        if data is None:
            return cls()
        if not isinstance(data, dict) or data.get("version") != SCHEMA_VERSION:
            quarantine(path, "unsupported global state")
            return cls()
        try:
            return cls.from_json(data)
        except Exception:
            log.exception("cannot read global state %s", path)
            quarantine(path, "unreadable global state")
            return cls()

    def save(self, path: Path) -> None:
        atomic_write_json(path, self.to_json())
