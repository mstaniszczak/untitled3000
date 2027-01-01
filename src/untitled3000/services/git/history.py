"""History of a repository: the log stream's parser, filters → ``git log`` arguments, refs and
changed files of a commit. Pure functions and small classes, no I/O (``GitRepo.log_stream`` /
``refs`` / ``commit_files`` run git and call these); see ``docs/dev/git.md`` ("History").
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass

from untitled3000.core.gitdiff import decode_path
from untitled3000.services.git.models import (
    ChangedFile,
    LogRow,
    RefInfo,
    RefLabel,
    RefNode,
)

# ---------------------------------------------------------------------------- log rows

#: ``%D`` goes with ``--decorate=full`` so a local ``feature/x`` and a remote ``origin/x`` are
#: told apart by their full names (``refs/heads/…`` / ``refs/remotes/…``)
LOG_STREAM_FIELDS = ("%H", "%P", "%an", "%ae", "%at", "%cn", "%ce", "%ct", "%D", "%s")
LOG_STREAM_FORMAT = "%x00".join(LOG_STREAM_FIELDS)

PORTION = 2000  # rows per list handed out by ``GitRepo.log_stream`` (proposed default)
_STRING_POOL_MAX = 200_000  # shared names / e-mails kept while a stream is parsed

_HEADS, _REMOTES, _TAGS = "refs/heads/", "refs/remotes/", "refs/tags/"
_NO_REFS: tuple[RefLabel, ...] = ()


def parse_decorations(text: str) -> tuple[RefLabel, ...]:
    """``%D`` with ``--decorate=full``: ``HEAD -> refs/heads/main, tag: refs/tags/v1,
    refs/remotes/origin/main`` → typed labels (``HEAD -> …`` first, as git prints)."""
    if not text:
        return _NO_REFS
    out: list[RefLabel] = []
    for item in text.split(", "):
        if item == "HEAD":
            out.append(RefLabel("head", "HEAD", True))
        elif item.startswith("HEAD -> "):
            out.append(_label(item[8:], current=True))
        elif item.startswith("tag: "):
            full = item[5:]
            out.append(RefLabel("tag", full.removeprefix(_TAGS)))
        elif item.startswith("refs/"):
            out.append(_label(item))
        # "grafted" and other words are not refs
    return tuple(out)


def _label(full: str, *, current: bool = False) -> RefLabel:
    if full.startswith(_HEADS):
        return RefLabel("branch", full[len(_HEADS) :], current)
    if full.startswith(_REMOTES):
        return RefLabel("remote", full[len(_REMOTES) :], current)
    if full.startswith(_TAGS):
        return RefLabel("tag", full[len(_TAGS) :], current)
    return RefLabel("other", full, current)


class LogParser:
    """Incremental parser of ``git log -z --format=LOG_STREAM_FORMAT``: :meth:`feed` takes
    chunks of any size and returns the rows completed so far; :meth:`finish` the last one.

    Memory per row is kept small: ``oid`` / parent strings are the same object (a parent
    seen first as a parent is reused as the ``oid`` of its own row), names and e-mails are
    shared through a pool.
    """

    def __init__(self) -> None:
        self._tail = b""  # the unfinished last field
        self._fields: list[bytes] = []  # complete fields of an unfinished record
        self._pending: dict[str, str] = {}  # parent oids not seen as a commit yet
        self._strings: dict[str, str] = {}

    def _share(self, s: str) -> str:
        pool = self._strings
        hit = pool.get(s)
        if hit is not None:
            return hit
        if len(pool) >= _STRING_POOL_MAX:
            pool.clear()
        pool[s] = s
        return s

    def feed(self, data: bytes) -> list[LogRow]:
        parts = (self._tail + data).split(b"\0")
        self._tail = parts.pop()
        fields = self._fields + parts if self._fields else parts
        k = len(LOG_STREAM_FIELDS)
        usable = len(fields) // k * k
        self._fields = fields[usable:]
        return self._rows(fields, usable)

    def finish(self) -> list[LogRow]:
        """The end of the output: a last record without its closing NUL is accepted."""
        fields = [*self._fields, self._tail]
        self._fields, self._tail = [], b""
        k = len(LOG_STREAM_FIELDS)
        if len(fields) != k or not fields[0].strip(b"\n"):
            return []
        return self._rows(fields, k)

    def _rows(self, fields: list[bytes], count: int) -> list[LogRow]:
        out: list[LogRow] = []
        pending, share = self._pending, self._share
        for j in range(0, count, len(LOG_STREAM_FIELDS)):
            oid_b, par_b, an, ae, at, cn, ce, ct, dec, subject = fields[
                j : j + len(LOG_STREAM_FIELDS)
            ]
            oid = oid_b.strip().decode("ascii", "replace")
            oid = pending.pop(oid, oid)
            author_time = _int(at)
            parents = tuple(
                pending.setdefault(p, p) for p in par_b.decode("ascii", "replace").split()
            )
            out.append(
                LogRow(
                    oid,
                    parents,
                    share(an.decode("utf-8", "replace")),
                    share(ae.decode("utf-8", "replace")),
                    author_time,
                    share(cn.decode("utf-8", "replace")),
                    share(ce.decode("utf-8", "replace")),
                    author_time if ct == at else _int(ct),
                    subject.decode("utf-8", "replace"),
                    parse_decorations(dec.decode("utf-8", "replace")) if dec else _NO_REFS,
                )
            )
        return out


def _int(b: bytes) -> int:
    try:
        return int(b)
    except ValueError:
        return 0


# ---------------------------------------------------------------------------- filters

_HEX_RE = re.compile(r"[0-9a-fA-F]{4,40}")


_UNITS = r"(?:seconds?|minutes?|hours?|days?|weeks?|months?|years?)"
_DATE_RES = tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        r"\d{4}-\d{1,2}-\d{1,2}(?:[T ]\d{1,2}:\d{2}(?::\d{2})?(?: ?(?:Z|[+-]\d{2}:?\d{2}))?)?",
        r"\d{1,2}/\d{1,2}/\d{4}",
        r"@?\d{9,}",  # a unix time
        rf"(?:\d+[ .]+{_UNITS}[ .]+)+ago",
        r"(?:now|today|yesterday|midnight|noon|tomorrow)",
        rf"last[ .]+(?:{_UNITS}|monday|tuesday|wednesday|thursday|friday|saturday|sunday)",
    )
)


def check_date(text: str) -> None:
    """Raise ``ValueError`` unless ``text`` is a date we know git reads as meant: ``2026-01-31``
    (optionally with a time), ``31/01/2026``, a unix time, ``2 weeks ago``, ``yesterday`` and the
    like. git itself guesses at anything else (``--since=banana`` silently means "now" and the
    list would be empty), so such text is refused before git runs."""
    t = text.strip().lower()
    if t and not any(r.fullmatch(t) for r in _DATE_RES):
        raise ValueError(
            f"Cannot read the date {text!r}: use 2026-01-31, '2 weeks ago' or 'yesterday'"
        )


@dataclass(frozen=True, slots=True)
class LogFilters:
    """What the history list is narrowed to (the Git Log filter row and ref selection)."""

    text: str = ""  # a message search; a 4-40 hex text also offers a hash jump
    regex: bool = False  # ``text`` and ``author`` are extended regular expressions
    match_case: bool = False
    author: str = ""  # matches the author's name or e-mail
    since: str = ""  # anything git's ``--since`` reads: "2026-01-01", "2 weeks ago"
    until: str = ""
    refs: tuple[str, ...] = ()  # full or short names of the selected refs; none = ``--all``
    paths: tuple[str, ...] = ()  # pathspecs, repository-relative
    follow: bool = False  # a single file: follow it across renames

    def __post_init__(self) -> None:
        check_date(self.since)  # ValueError: the UI shows it next to the field
        check_date(self.until)


@dataclass(frozen=True, slots=True)
class LogQuery:
    """``args`` go after ``git log -z --format=… --topo-order``."""

    args: tuple[str, ...]
    hash_hint: str | None  # the text when it could be a commit id: try ``resolve_commit``


def log_args(filters: LogFilters) -> LogQuery:
    """Filters → ``git log`` arguments (pure).

    No user text is ever read as an option: values are written ``--opt=value``, revisions come
    after ``--end-of-options`` and paths after ``--``. ``--all`` when no ref is given. With
    paths, ``--parents`` makes git rewrite the parents so the graph joins the simplified
    history; ``--follow`` only with exactly one path.
    """
    f = filters
    args: list[str] = []
    text = f.text.strip()
    if text:
        args.append(f"--grep={text}")
    author = f.author.strip()
    if author:
        args.append(f"--author={author}")
    if text or author:
        if not f.match_case:
            args.append("--regexp-ignore-case")
        args.append("--extended-regexp" if f.regex else "--fixed-strings")
    if f.since.strip():
        args.append(f"--since={f.since.strip()}")
    if f.until.strip():
        args.append(f"--until={f.until.strip()}")
    if f.paths:
        args.append("--parents")
        if f.follow and len(f.paths) == 1:
            args.append("--follow")
    if f.refs:
        args += ["--end-of-options", *f.refs]
    else:
        args.append("--all")
    if f.paths:
        args += ["--", *f.paths]
    hint = text.lower() if _HEX_RE.fullmatch(text) else None
    return LogQuery(tuple(args), hint)


# ---------------------------------------------------------------------------- refs

#: ``for-each-ref`` format of :meth:`GitRepo.refs`; fields and records end with NUL
REF_FIELDS = (
    "%(refname)",
    "%(objectname)",
    "%(*objectname)",
    "%(upstream:short)",
    "%(HEAD)",
    "%(symref:short)",
)
REF_FORMAT = "%00".join(REF_FIELDS) + "%00"


def parse_refs(data: bytes) -> list[RefInfo]:
    """``git for-each-ref --format=REF_FORMAT refs/heads refs/remotes refs/tags``."""
    out: list[RefInfo] = []
    for rec in data.split(b"\0\n"):
        if not rec.strip(b"\n"):
            continue
        parts = rec.lstrip(b"\n").split(b"\0")
        if len(parts) < len(REF_FIELDS):
            continue
        full, oid, peeled, upstream, head, symref = (decode_path(p) for p in parts[:6])
        if full.startswith(_HEADS):
            kind, name = "branch", full[len(_HEADS) :]
        elif full.startswith(_REMOTES):
            kind, name = "remote", full[len(_REMOTES) :]
        elif full.startswith(_TAGS):
            kind, name = "tag", full[len(_TAGS) :]
        else:
            continue
        out.append(
            RefInfo(
                full,
                name,
                kind,
                peeled or oid,
                upstream,
                head.strip() == "*",
                symref,
                bool(peeled),
            )
        )
    return out


def _sorted(nodes: list[RefNode]) -> None:
    nodes.sort(key=lambda n: (n.ref is not None, n.name.casefold(), n.name))
    for n in nodes:
        if n.children:
            _sorted(n.children)


def _insert(root: RefNode, parts: Sequence[str], ref: RefInfo) -> None:
    node = root
    for part in parts[:-1]:
        path = f"{node.path}/{part}"
        nxt = next((c for c in node.children if c.ref is None and c.name == part), None)
        if nxt is None:
            nxt = RefNode(part, path)
            node.children.append(nxt)
        node = nxt
    node.children.append(RefNode(parts[-1], f"{node.path}/{parts[-1]}", ref))


def group_refs(refs: Sequence[RefInfo]) -> list[RefNode]:
    """The ref tree: ``Local`` (branches), ``Remote`` (one folder per remote), ``Tags``, each
    grouped by ``/`` prefixes (``feature/x`` under ``feature``). Empty sections are left
    out; folders come before leaves, both sorted without regard to case. A remote's
    ``HEAD`` alias (``origin/HEAD``) is not a branch and is left out."""
    local = RefNode("Local", "local")
    remote = RefNode("Remote", "remote")
    tags = RefNode("Tags", "tags")
    for r in refs:
        if r.kind == "branch":
            _insert(local, r.name.split("/"), r)
        elif r.kind == "remote":
            if r.symref:
                continue
            name, _, rest = r.name.partition("/")
            if not rest:
                continue
            _insert(remote, [name, *rest.split("/")], r)
        elif r.kind == "tag":
            _insert(tags, r.name.split("/"), r)
    out = [n for n in (local, remote, tags) if n.children]
    _sorted(out)
    return out


def filter_refs(nodes: Sequence[RefNode], query: str) -> list[RefNode]:
    """The ref tree narrowed to the refs whose name contains ``query`` (case-insensitive
    substring; blank = everything). A match keeps the folders above it; a folder is kept only
    for what matches below it. New nodes are returned (the input is not changed); ``path`` keys
    stay, so a tree showing the result can be brought up to date in place."""
    q = query.strip().casefold()
    if not q:
        return list(nodes)
    out: list[RefNode] = []
    for n in nodes:
        kids = filter_refs(n.children, q) if n.children else []
        own = n.ref is not None and q in n.ref.name.casefold()
        if own or kids:
            out.append(RefNode(n.name, n.path, n.ref, kids))
    return out


def count_leaves(nodes: Sequence[RefNode]) -> int:
    """How many refs (leaves with a ``ref``) the nodes hold."""
    total = 0
    stack = list(nodes)
    while stack:
        n = stack.pop()
        if n.ref is not None:
            total += 1
        stack.extend(n.children)
    return total


def cap_refs(nodes: Sequence[RefNode], limit: int) -> tuple[list[RefNode], int]:
    """The first ``limit`` refs of the tree (in tree order; folders left empty are dropped) and
    how many refs were left out. New nodes; the input is not changed."""
    left = limit

    def take(group: Sequence[RefNode]) -> list[RefNode]:
        nonlocal left
        out: list[RefNode] = []
        for n in group:
            if left <= 0:
                break
            if n.ref is not None:
                left -= 1
            kids = take(n.children) if n.children else []
            if n.ref is not None or kids:
                out.append(RefNode(n.name, n.path, n.ref, kids))
        return out

    capped = take(nodes)
    return capped, count_leaves(nodes) - count_leaves(capped)


FAVORITES_PATH = "favorites"


def favorites_node(refs: Sequence[RefInfo], favorites: Sequence[str]) -> RefNode | None:
    """The "Favourites" group: the refs of ``favorites`` (full names, in that order) that still
    exist, as leaves; None when there are none. Every leaf's ``path`` starts with
    :data:`FAVORITES_PATH`, so it never collides with the same ref in its own section."""
    by_full = {r.full: r for r in refs}
    kids = [
        RefNode(by_full[f].name, f"{FAVORITES_PATH}/{f}", by_full[f])
        for f in favorites
        if f in by_full
    ]
    return RefNode("Favourites", FAVORITES_PATH, None, kids) if kids else None


# ---------------------------------------------------------------------------- changed files


def parse_name_status(data: bytes) -> list[ChangedFile]:
    """``git show --name-status -z -M --format=``: ``M\\0path\\0`` and ``R100\\0old\\0new\\0``."""
    parts = data.split(b"\0")
    if parts and not parts[-1]:
        parts.pop()  # after the last NUL
    out: list[ChangedFile] = []
    i = 0
    while i < len(parts):
        status = parts[i].strip().decode("ascii", "replace")
        i += 1
        if not status:
            continue
        letter = status[0]
        if letter in "RC":
            if i + 1 >= len(parts):
                break
            old, new = decode_path(parts[i]), decode_path(parts[i + 1])
            i += 2
            score = int(status[1:]) if status[1:].isdigit() else None
            out.append(ChangedFile(letter, new, old, score))
        else:
            if i >= len(parts):
                break
            out.append(ChangedFile(letter, decode_path(parts[i])))
            i += 1
    return out
