"""Shared pieces of the built-in go-to-definition (``core/definitions``).

* :class:`Location` — a found definition: path, 0-based line, UTF-8 byte column (what
  Scintilla and the LSP models use) and a title for the list shown when there are several.
* :class:`ProjectIndex` — the project's files by extension (one walk, kept a few seconds),
  file texts (kept while their mtime and size hold; an open tab's unsaved text wins) and
  the PHP / Twig files of ``vendor/`` that are worth reading (kept until ``composer.lock``
  changes).
* small text helpers: :func:`location`, :func:`token_at`, :func:`args_end`,
  :func:`same_path`.

Everything here is pure Python on plain strings and paths: no wx, safe in a worker thread.
"""

from __future__ import annotations

import contextlib
import os
import re
import stat
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field

from untitled3000.core.paths import path_key

#: folders never walked for project files (``vendor`` has its own, narrower scan)
PRUNE_DIRS = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        ".idea",
        ".vscode",
        ".cache",
        ".venv",
        "venv",
        "__pycache__",
        "node_modules",
        "vendor",
        "var",
    }
)
#: generated output, relative to the project root (compiled CSS / JS, installed assets)
PRUNE_REL = frozenset({"public/build", "public/bundles", "public/assets"})
MAX_FILES = 60_000  # a walk stops here (a huge tree must not hang the click)
LISTING_TTL_S = 5.0
MAX_FILE_BYTES = 3_000_000  # larger files (bundles, dumps) are not read
MAX_CACHED_CHARS = 48_000_000  # file texts kept per project; the least recently read go first
MAX_MEMO = 20_000  # parsed files kept per project
MAX_ROOTS = 8  # projects whose files are kept
#: folders of ``vendor/`` packages that never hold code worth reading
VENDOR_PRUNE = frozenset(
    {".git", "node_modules", "tests", "Tests", "test", "docs", "doc", "translations", "public"}
)


@dataclass(frozen=True, slots=True)
class Location:
    """A definition: ``line`` 0-based, ``col`` / ``end_col`` UTF-8 byte columns on that
    line (``end_col`` None: a caret, not a selection)."""

    path: str
    line: int
    col: int = 0
    end_col: int | None = None
    title: str = ""


def location(path: str, text: str, start: int, end: int | None = None, title: str = "") -> Location:
    """The :class:`Location` of character offsets ``start`` (… ``end``, same line) in
    ``text``."""
    start = max(0, min(start, len(text)))
    line = text.count("\n", 0, start)
    bol = text.rfind("\n", 0, start) + 1
    col = len(text[bol:start].encode("utf-8", "surrogatepass"))
    end_col = None
    if end is not None and end > start and "\n" not in text[start:end]:
        end_col = col + len(text[start:end].encode("utf-8", "surrogatepass"))
    return Location(path, line, col, end_col, title)


def token_at(text: str, offset: int, chars: str = r"\w") -> tuple[int, int] | None:
    """The run of ``chars`` (a regex character-class body) around ``offset``: the caret
    may sit right after it. None when there is none."""
    one = re.compile(f"[{chars}]")

    def ok(i: int) -> bool:
        return 0 <= i < len(text) and one.match(text, i) is not None

    if not ok(offset):
        if ok(offset - 1):
            offset -= 1
        else:
            return None
    a = offset
    while ok(a - 1):
        a -= 1
    b = offset
    while ok(b):
        b += 1
    return a, b


def blank(m: re.Match[str]) -> str:
    """The match with every character but line breaks turned into a space (keeps offsets
    and line numbers)."""
    return re.sub(r"[^\n]", " ", m.group(0))


def args_end(text: str, i: int) -> int:
    """The offset of the bracket closing the call / list whose opening bracket is just
    before ``i`` (strings skipped); ``len(text)`` when it is never closed."""
    depth = 1
    quote = ""
    n = len(text)
    while i < n:
        ch = text[i]
        if quote:
            if ch == "\\":
                i += 1
            elif ch == quote:
                quote = ""
        elif ch in "'\"":
            quote = ch
        elif ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return n


def same_path(a: str, b: str) -> bool:
    """The same file? (Windows: whatever the case and the separators)"""
    if not a or not b:
        return False
    return a == b or path_key(a) == path_key(b)


def name_pattern(name: str, *, sass: bool = False) -> str:
    """A regex for an identifier; Sass treats ``-`` and ``_`` in names as the same."""
    if not sass:
        return re.escape(name)
    return "".join("[-_]" if ch in "-_" else re.escape(ch) for ch in name)


# -- the project's files ------------------------------------------------------------------------
@dataclass
class _Store:
    """What is kept of one project root between lookups (shared by every request; guarded
    by ``lock``)."""

    files: list[str] = field(default_factory=list)
    listed_at: float = -1.0
    texts: OrderedDict[str, tuple[tuple[int, int], str]] = field(default_factory=OrderedDict)
    text_chars: int = 0
    vendor: dict[str, tuple[float, list[str]]] = field(default_factory=dict)
    memo: dict[tuple[str, str], tuple[tuple[int, int], object]] = field(default_factory=dict)
    lock: threading.RLock = field(default_factory=threading.RLock)


class ProjectIndex:
    """Files of one project root (``None``: no project, only the open file is searched).

    One per lookup: ``overrides`` (path → unsaved text of an open tab) belong to the
    request, the listing and the file texts to the root's shared store."""

    def __init__(
        self,
        root: str | None,
        overrides: dict[str, str] | None = None,
        store: _Store | None = None,
    ) -> None:
        self.root = os.path.normpath(root) if root is not None else None
        self._overrides = {path_key(p): t for p, t in (overrides or {}).items()}
        self._store = store if store is not None else _Store()

    def is_override(self, path: str) -> bool:
        return path_key(path) in self._overrides

    # -- listing ----------------------------------------------------------------------------
    def files(self, exts: Iterable[str]) -> list[str]:
        """The project's files ending in one of ``exts`` (``".scss"``; case-insensitive),
        outside :data:`PRUNE_DIRS` / :data:`PRUNE_REL`; sorted, so results are stable."""
        if self.root is None:
            return []
        wanted = tuple(e.lower() for e in exts)
        st = self._store
        with st.lock:
            fresh = st.listed_at >= 0 and time.monotonic() - st.listed_at <= LISTING_TTL_S
            files = st.files if fresh else None
        if files is None:
            files = _walk(self.root)  # outside the lock: slow on a big tree
            with st.lock:
                st.files, st.listed_at = files, time.monotonic()
        return [f for f in files if f.lower().endswith(wanted)]

    def vendor_files(self, key: str, keep: Callable[[str], bool]) -> list[str]:
        """Files below ``vendor/`` for which ``keep(path with / separators)`` holds; kept
        until ``composer.lock`` (or ``vendor/composer/installed.json``) changes."""
        if self.root is None:
            return []
        vendor = os.path.join(self.root, "vendor")
        stamp = 0.0
        for marker in (
            os.path.join(self.root, "composer.lock"),
            os.path.join(vendor, "composer", "installed.json"),
        ):
            with contextlib.suppress(OSError):
                stamp = max(stamp, os.stat(marker).st_mtime)
        st = self._store
        with st.lock:
            hit = st.vendor.get(key)
            if hit is not None and hit[0] == stamp:
                return hit[1]
        found: list[str] = []
        if os.path.isdir(vendor):
            for dirpath, dirnames, filenames in os.walk(vendor):
                dirnames[:] = [d for d in dirnames if d not in VENDOR_PRUNE]
                for name in filenames:
                    p = os.path.join(dirpath, name)
                    if keep(p.replace("\\", "/")):
                        found.append(p)
                if len(found) >= MAX_FILES:
                    break
        found.sort()
        with st.lock:
            st.vendor[key] = (stamp, found)
        return found

    # -- reading ----------------------------------------------------------------------------
    def read(self, path: str | os.PathLike[str]) -> str | None:
        """A file's text (an open tab's unsaved text first); None when unreadable."""
        p = os.fspath(path)
        override = self._overrides.get(path_key(p))
        if override is not None:
            return override
        try:
            fst = os.stat(p)
        except OSError:
            return None
        if fst.st_size > MAX_FILE_BYTES or not stat.S_ISREG(fst.st_mode):
            return None
        stamp = (fst.st_mtime_ns, fst.st_size)
        st = self._store
        with st.lock:
            hit = st.texts.get(p)
            if hit is not None and hit[0] == stamp:
                st.texts.move_to_end(p)
                return hit[1]
        try:
            with open(p, "rb") as f:
                data = f.read(MAX_FILE_BYTES + 1)
        except OSError:
            return None
        text = data.decode("utf-8", "replace").replace("\r\n", "\n")
        with st.lock:
            old = st.texts.pop(p, None)
            if old is not None:
                st.text_chars -= len(old[1])
            st.texts[p] = (stamp, text)
            st.text_chars += len(text)
            while st.text_chars > MAX_CACHED_CHARS and len(st.texts) > 1:
                _, (_, dropped) = st.texts.popitem(last=False)
                st.text_chars -= len(dropped)
        return text

    def memo[T](self, kind: str, path: str, build: Callable[[str], T]) -> T | None:
        """``build(text)`` of a file, kept while the file is unchanged (parsed routes,
        selectors …); an unsaved tab's text is built each time."""
        text = self.read(path)
        if text is None:
            return None
        if self.is_override(path):
            return build(text)
        try:
            fst = os.stat(path)
            stamp = (fst.st_mtime_ns, fst.st_size)
        except OSError:
            return build(text)
        key = (kind, path)
        st = self._store
        with st.lock:
            hit = st.memo.get(key)
            if hit is not None and hit[0] == stamp:
                return hit[1]  # type: ignore[return-value]
        value = build(text)
        with st.lock:
            if len(st.memo) >= MAX_MEMO:
                st.memo.clear()
            st.memo[key] = (stamp, value)
        return value


def _walk(root: str) -> list[str]:
    out: list[str] = []
    root_n = os.path.normpath(root)
    for dirpath, dirnames, filenames in os.walk(root_n):
        rel = os.path.relpath(dirpath, root_n).replace("\\", "/")
        rel = "" if rel == "." else rel + "/"
        dirnames[:] = sorted(
            d
            for d in dirnames
            if d not in PRUNE_DIRS and not d.startswith(".") and f"{rel}{d}" not in PRUNE_REL
        )
        for name in filenames:
            out.append(os.path.join(dirpath, name))
            if len(out) >= MAX_FILES:
                return sorted(out)
    return sorted(out)


_stores: dict[str, _Store] = {}
_stores_lock = threading.Lock()


def index_for(root: str | None, overrides: dict[str, str] | None = None) -> ProjectIndex:
    """A :class:`ProjectIndex` of ``root`` with this request's unsaved texts, on the
    root's shared store."""
    if root is None:
        return ProjectIndex(None, overrides)
    key = path_key(root)
    with _stores_lock:
        store = _stores.get(key)
        if store is None:
            if len(_stores) >= MAX_ROOTS:
                _stores.clear()
            store = _stores[key] = _Store()
    return ProjectIndex(root, overrides, store)


def forget(root: str | None = None) -> None:
    """Drop what is kept of ``root`` (of every root: None)."""
    with _stores_lock:
        if root is None:
            _stores.clear()
        else:
            _stores.pop(path_key(root), None)
