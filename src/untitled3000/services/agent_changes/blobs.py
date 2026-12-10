"""What the agent changes store remembers of git between two listings (no I/O; loop thread).

Starting git is what costs (inside WSL about 1.5 s per process), so nothing that cannot
change is asked twice:

* :class:`ByteCache`: pre-image bytes by their SHA-256. Content-addressed, so an entry is
  never stale. It only saves reading again: a pre-image kept *nowhere else* lives in the
  store's own memory, which this cache's eviction never touches.
* :class:`TreeCache`: what is in a commit, by repository and commit (a commit never
  changes): whole trees (:class:`CommitTree`, a few) and single entries found (many, also
  of repositories too big to list).
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import NamedTuple

#: bytes of pre-images kept for showing them again
CACHE_BYTES = 64 * 1024 * 1024
#: what an entry costs beyond its bytes (so many tiny files are bounded too)
_OVERHEAD = 256
#: commits whose whole tree is kept, and the size of their listings together
TREES_KEPT = 8
TREES_BYTES = 16 * 1024 * 1024
#: single entries kept
ENTRIES_KEPT = 4096

#: the modes of an ordinary file: the only ones the checkout conversions apply to
FILE_MODES = frozenset({"100644", "100755"})


class ByteCache:
    """Bytes by SHA-256, least recently used first out, at most ``budget`` bytes."""

    def __init__(self, budget: int = CACHE_BYTES) -> None:
        self.budget = budget
        self._data: OrderedDict[str, bytes] = OrderedDict()
        self._used = 0

    @staticmethod
    def cost(size: int) -> int:
        """What an entry of ``size`` bytes takes of the budget."""
        return size + _OVERHEAD

    def __contains__(self, digest: object) -> bool:
        return digest in self._data

    def __len__(self) -> int:
        return len(self._data)

    def get(self, digest: str) -> bytes | None:
        data = self._data.get(digest)
        if data is not None:
            self._data.move_to_end(digest)
        return data

    def put(self, digest: str, data: bytes) -> None:
        """Keep ``data``, whose SHA-256 is ``digest`` (the caller computed it from them)."""
        cost = self.cost(len(data))
        if cost > self.budget:
            return
        if digest in self._data:
            self._data.move_to_end(digest)
            return
        self._data[digest] = data
        self._used += cost
        while self._used > self.budget:
            _, old = self._data.popitem(last=False)
            self._used -= self.cost(len(old))

    def clear(self) -> None:
        self._data.clear()
        self._used = 0


class TreeEntry(NamedTuple):
    """One entry of a commit."""

    type: str  # "blob", "tree", "commit" (a submodule's gitlink)
    size: int | None  # blobs: the stored size (None: git could not tell)
    mode: str = ""
    oid: str = ""

    @property
    def is_file(self) -> bool:
        """An ordinary file (no symbolic link, folder or submodule)."""
        return self.type == "blob" and self.mode in FILE_MODES


def parse_entry(meta: bytes) -> TreeEntry | None:
    """The ``<mode> <type> <oid> <size>`` part of an ``ls-tree -l`` record."""
    fields = meta.split()
    if len(fields) != 4:
        return None
    mode, kind, oid, size = (f.decode("ascii", "replace") for f in fields)
    return TreeEntry(kind, int(size) if size.isdigit() else None, mode, oid)


def _records(data: bytes) -> Iterable[tuple[str, bytes]]:
    for rec in data.split(b"\0"):
        meta, tab, raw = rec.partition(b"\t")
        if tab:
            yield raw.decode("utf-8", "surrogateescape"), meta


def find_entry(data: bytes, rel: str) -> TreeEntry | None:
    """The entry named exactly ``rel`` in ``ls-tree -z -l`` output."""
    for name, meta in _records(data):
        if name == rel:
            return parse_entry(meta)
    return None


def find_variant(names: Iterable[str], parent: str, rel: str) -> str | None:
    """The first of ``names`` that lies directly in folder ``parent`` (spelled so; ``""`` =
    the top) and differs from ``rel`` at most in case."""
    want = rel.casefold()
    for name in names:
        if name.casefold() == want and name.rpartition("/")[0] == parent:
            return name
    return None


class CommitTree:
    """Everything in one commit (``ls-tree -r -t -z -l``): files, folders, gitlinks."""

    def __init__(self, data: bytes) -> None:
        self.size = len(data)
        self._meta = dict(_records(data))
        self._folded: dict[str, list[str]] | None = None

    def __len__(self) -> int:
        return len(self._meta)

    def entry(self, rel: str) -> TreeEntry | None:
        """The entry named exactly ``rel``, None: the commit holds no such entry."""
        meta = self._meta.get(rel)
        return parse_entry(meta) if meta is not None else None

    def variant(self, parent: str, rel: str) -> tuple[str, TreeEntry] | None:
        """:func:`find_variant` among the commit's entries."""
        if self._folded is None:
            self._folded = {}
            for name in self._meta:
                self._folded.setdefault(name.casefold(), []).append(name)
        name = find_variant(self._folded.get(rel.casefold(), ()), parent, rel)
        entry = self.entry(name) if name is not None else None
        return (name, entry) if name is not None and entry is not None else None


#: (key of the repository, commit)
type CommitKey = tuple[str, str]


class TreeCache:
    """Commits already listed (see the module docs), least recently used first out."""

    def __init__(
        self,
        *,
        kept: int = TREES_KEPT,
        max_bytes: int = TREES_BYTES,
        entries: int = ENTRIES_KEPT,
    ) -> None:
        self._kept, self._max_bytes, self._max_entries = kept, max_bytes, entries
        self._trees: OrderedDict[CommitKey, CommitTree] = OrderedDict()
        self._bytes = 0
        self._entries: OrderedDict[tuple[CommitKey, str], TreeEntry] = OrderedDict()

    def tree(self, key: CommitKey) -> CommitTree | None:
        tree = self._trees.get(key)
        if tree is not None:
            self._trees.move_to_end(key)
        return tree

    def add_tree(self, key: CommitKey, tree: CommitTree) -> None:
        old = self._trees.pop(key, None)
        self._bytes += tree.size - (old.size if old is not None else 0)
        self._trees[key] = tree
        while len(self._trees) > 1 and (
            len(self._trees) > self._kept or self._bytes > self._max_bytes
        ):
            _, gone = self._trees.popitem(last=False)
            self._bytes -= gone.size

    def entry(self, key: CommitKey, rel: str) -> TreeEntry | None:
        """An entry found before (None says nothing)."""
        entry = self._entries.get((key, rel))
        if entry is not None:
            self._entries.move_to_end((key, rel))
        return entry

    def add_entry(self, key: CommitKey, rel: str, entry: TreeEntry) -> None:
        self._entries[(key, rel)] = entry
        self._entries.move_to_end((key, rel))
        while len(self._entries) > self._max_entries:
            self._entries.popitem(last=False)


@dataclass(frozen=True, slots=True)
class BlobRef:
    """A file of a repository: its blob and the path the checkout conversions go by."""

    oid: str
    path: str
    size: int  # stored


def batch_ref(entry: TreeEntry, path: str, max_bytes: int) -> BlobRef | None:
    """``entry`` (named ``path``) when it may be read together with others
    (``GitRepo.read_blobs``): an ordinary file — a batch would convert a link's target like
    a file's text — that is not big, with a path a line of input can hold (git skips blanks
    before it and a CR at its end)."""
    if (
        not entry.is_file
        or not entry.oid
        or entry.size is None
        or entry.size > max_bytes
        or path[:1] in ("", " ", "\t")
        or any(c in path for c in "\n\r\0")
    ):
        return None
    return BlobRef(entry.oid, path, entry.size)


def chunks(refs: Sequence[BlobRef], max_bytes: int, max_count: int) -> list[list[BlobRef]]:
    """``refs`` in groups of at most ``max_bytes`` (stored; one ref may exceed it alone) and
    ``max_count``, in order."""
    out: list[list[BlobRef]] = []
    room = 0
    for r in refs:
        if not out or r.size > room or len(out[-1]) >= max_count:
            out.append([])
            room = max_bytes
        out[-1].append(r)
        room -= r.size
    return out
