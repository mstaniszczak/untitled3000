"""Pure parsers for git's machine-readable output (no I/O; tested with synthetic data)."""

from __future__ import annotations

import itertools
import re
from collections.abc import Sequence
from dataclasses import dataclass, field

from untitled3000.core.gitdiff import decode_path, unquote_c
from untitled3000.services.git.models import (
    BlameCommit,
    BlameLine,
    Branch,
    BranchStatus,
    Commit,
    ConflictKind,
    PushRef,
    PushResult,
    Remote,
    Status,
    StatusEntry,
    SubmoduleState,
)

_CONFLICTS: dict[str, ConflictKind] = {
    "DD": "both_deleted",
    "AU": "added_by_us",
    "UD": "deleted_by_them",
    "UA": "added_by_them",
    "DU": "deleted_by_us",
    "AA": "both_added",
    "UU": "both_modified",
}


def _s(b: bytes) -> str:
    return b.decode("utf-8", "replace")


def _submodule(field_: bytes) -> SubmoduleState | None:
    if not field_.startswith(b"S") or len(field_) < 4:
        return None
    return SubmoduleState(field_[1:2] == b"C", field_[2:3] == b"M", field_[3:4] == b"U")


def _int(b: bytes | str) -> int | None:
    try:
        return int(b)
    except ValueError:
        return None


# ---------------------------------------------------------------------------- status


def parse_status_v2(data: bytes) -> Status:
    """``git status --porcelain=v2 -z --branch [--show-stash]`` → :class:`Status`."""
    oid: str | None = None
    head: str | None = None
    upstream: str | None = None
    ahead: int | None = None
    behind: int | None = None
    stash = 0
    entries: list[StatusEntry] = []
    fields = data.split(b"\0")
    i, n = 0, len(fields)
    while i < n:
        rec = fields[i]
        i += 1
        if not rec:
            continue
        tag = rec[:1]
        if tag == b"#":
            key, _, value = rec[2:].partition(b" ")
            if key == b"branch.oid":
                oid = None if value == b"(initial)" else _s(value)
            elif key == b"branch.head":
                head = None if value == b"(detached)" else decode_path(value)
            elif key == b"branch.upstream":
                upstream = decode_path(value)
            elif key == b"branch.ab":
                a, _, b = value.partition(b" ")
                ahead = _int(a.lstrip(b"+"))
                behind = _int(b.lstrip(b"-"))
            elif key == b"stash":
                stash = _int(value) or 0
            continue
        if tag == b"1":
            parts = rec.split(b" ", 8)
            if len(parts) < 9:
                continue
            xy = _s(parts[1])
            entries.append(
                StatusEntry(
                    path=decode_path(parts[8]),
                    kind="ordinary",
                    index=xy[0],
                    worktree=xy[1],
                    submodule=_submodule(parts[2]),
                    mode_head=_s(parts[3]),
                    mode_index=_s(parts[4]),
                    mode_worktree=_s(parts[5]),
                    oid_head=_s(parts[6]),
                    oid_index=_s(parts[7]),
                )
            )
        elif tag == b"2":
            parts = rec.split(b" ", 9)
            orig = fields[i] if i < n else b""
            i += 1
            if len(parts) < 10:
                continue
            xy = _s(parts[1])
            score_field = _s(parts[8])
            entries.append(
                StatusEntry(
                    path=decode_path(parts[9]),
                    kind="copied" if score_field.startswith("C") else "renamed",
                    index=xy[0],
                    worktree=xy[1],
                    orig_path=decode_path(orig),
                    score=_int(score_field[1:]),
                    submodule=_submodule(parts[2]),
                    mode_head=_s(parts[3]),
                    mode_index=_s(parts[4]),
                    mode_worktree=_s(parts[5]),
                    oid_head=_s(parts[6]),
                    oid_index=_s(parts[7]),
                )
            )
        elif tag == b"u":
            parts = rec.split(b" ", 10)
            if len(parts) < 11:
                continue
            xy = _s(parts[1])
            entries.append(
                StatusEntry(
                    path=decode_path(parts[10]),
                    kind="unmerged",
                    index=xy[0],
                    worktree=xy[1],
                    conflict=_CONFLICTS.get(xy),
                    submodule=_submodule(parts[2]),
                    mode_worktree=_s(parts[6]),
                )
            )
        elif tag == b"?":
            entries.append(StatusEntry(decode_path(rec[2:]), "untracked", "?", "?"))
        elif tag == b"!":
            entries.append(StatusEntry(decode_path(rec[2:]), "ignored", "!", "!"))
    return Status(BranchStatus(oid, head, upstream, ahead, behind), tuple(entries), stash)


# ---------------------------------------------------------------------------- branches

BRANCH_FIELDS = (
    "%(refname)",
    "%(objectname)",
    "%(HEAD)",
    "%(upstream)",
    "%(upstream:short)",
    "%(upstream:track,nobracket)",
    "%(committerdate:unix)",
    "%(authorname)",
    "%(worktreepath)",
    "%(symref)",
    "%(contents:subject)",
)
BRANCH_FORMAT = "%00".join(BRANCH_FIELDS) + "%00"


def _short_ref(ref: str) -> tuple[str, str | None]:
    if ref.startswith("refs/heads/"):
        return ref[11:], None
    if ref.startswith("refs/remotes/"):
        rest = ref[13:]
        return rest, rest.split("/", 1)[0]
    return ref, None


def parse_branches(data: bytes) -> list[Branch]:
    """``git for-each-ref --format=BRANCH_FORMAT refs/heads refs/remotes``."""
    out: list[Branch] = []
    for rec in data.split(b"\0\n"):
        if not rec.strip(b"\n"):
            continue
        parts = rec.lstrip(b"\n").split(b"\0")
        if len(parts) < len(BRANCH_FIELDS):
            continue
        ref, oid, head, up_ref, up_short, track, date, author, wt, symref, subject = (
            decode_path(p) for p in parts[: len(BRANCH_FIELDS)]
        )
        name, remote = _short_ref(ref)
        ahead = behind = None
        gone = False
        if track == "gone":
            gone = True
        elif up_ref:
            ahead, behind = 0, 0
            for piece in track.split(","):
                word, _, num = piece.strip().partition(" ")
                if word == "ahead":
                    ahead = _int(num)
                elif word == "behind":
                    behind = _int(num)
        out.append(
            Branch(
                name=name,
                ref=ref,
                oid=oid,
                remote=remote,
                current=head == "*",
                upstream=up_short or None,
                upstream_ref=up_ref or None,
                ahead=ahead,
                behind=behind,
                upstream_gone=gone,
                subject=subject,
                author=author,
                date=_int(date) or 0,
                worktree=wt or None,
                symref=symref or None,
            )
        )
    return out


_REMOTE_LINE = re.compile(r"^(.*) \((fetch|push)\)(?: \[[^\]]*\])?$")


def parse_remotes(text: str) -> list[Remote]:
    """``git remote -v``: ``name<TAB>url (fetch|push)`` lines; a partial clone adds its
    filter after the kind (``url (fetch) [blob:none]``)."""
    found: dict[str, dict[str, str]] = {}
    for line in text.splitlines():
        name, _, rest = line.partition("\t")
        if not name:
            continue
        d = found.setdefault(name, {})
        m = _REMOTE_LINE.match(rest)
        if m is None:
            d.setdefault("fetch", rest)
        else:
            d[m.group(2)] = m.group(1)
    return [
        Remote(n, d.get("fetch", ""), d.get("push", d.get("fetch", ""))) for n, d in found.items()
    ]


# ---------------------------------------------------------------------------- log

LOG_FIELDS = ("%H", "%P", "%an", "%ae", "%at", "%cn", "%ce", "%ct", "%s")
LOG_FORMAT = "%x00".join(LOG_FIELDS)


def parse_log(data: bytes) -> list[Commit]:
    """``git log -z --format=LOG_FORMAT``: fields and commits are NUL-separated."""
    parts = data.split(b"\0")
    if parts and parts[-1] in (b"", b"\n"):
        parts.pop()
    k = len(LOG_FIELDS)
    out: list[Commit] = []
    for j in range(0, len(parts) - k + 1, k):
        oid, parents, an, ae, at, cn, ce, ct, subject = (_s(p) for p in parts[j : j + k])
        out.append(
            Commit(
                oid=oid.strip(),
                parents=tuple(parents.split()),
                author_name=an,
                author_email=ae,
                author_time=_int(at) or 0,
                committer_name=cn,
                committer_email=ce,
                committer_time=_int(ct) or 0,
                subject=subject,
            )
        )
    return out


# ---------------------------------------------------------------------------- blobs


def blob_batch_input(blobs: Sequence[tuple[str, str]], nonce: str) -> bytes:
    """The input of ``cat-file --batch`` for ``blobs`` (``(oid, path)``): a line each, then
    ``nonce`` as the name of an object that does not exist — its answer marks the end."""
    lines = [f"{oid} {path}" for oid, path in blobs]
    return "".join(f"{line}\n" for line in (*lines, nonce)).encode("utf-8", "surrogateescape")


def parse_blob_batch(data: bytes, blobs: Sequence[tuple[str, str]], nonce: str) -> dict[int, bytes]:
    """What ``cat-file --filters --batch=<nonce> %(objectname) %(rest)`` answered to
    :func:`blob_batch_input`: index in ``blobs`` → content; not there = not answered.

    The size git can print is the one *before* the conversions, so it cannot tell where a
    content ends; ``nonce`` (random, made after the contents were) does: it starts every
    record. A content counts only when the record right after it is the one asked for next:
    git says "missing" without a record, and dies in the middle of one (a filter that
    fails), both of which would leave something else at the end of the content."""
    asked = {f"{o} {p}".encode("utf-8", "surrogateescape"): i for i, (o, p) in enumerate(blobs)}
    records: list[tuple[int, bytes]] = []  # index (-1: none of ours), content + LF
    for record in data.split(nonce.encode("ascii"))[1:]:
        head, lf, content = record.partition(b"\n")
        end = head == b" missing" and lf
        records.append((len(blobs) if end else asked.get(head[1:], -1), content))
    out: dict[int, bytes] = {}
    for (i, content), (following, _) in itertools.pairwise(records):
        if 0 <= i < len(blobs) and following == i + 1 and content.endswith(b"\n"):
            out[i] = content[:-1]
    return out


# ---------------------------------------------------------------------------- blame


@dataclass
class _CommitInfo:
    oid: str
    values: dict[str, str] = field(default_factory=dict)
    boundary: bool = False
    filename: str = ""


def _blame_commit(info: _CommitInfo) -> BlameCommit:
    v = info.values
    prev = v.get("previous")
    prev_oid = prev_path = None
    if prev:
        prev_oid, _, raw_path = prev.partition(" ")
        prev_path = decode_path(unquote_c(raw_path.encode("utf-8", "surrogateescape")))
    return BlameCommit(
        oid=info.oid,
        author=v.get("author", ""),
        author_mail=v.get("author-mail", ""),
        author_time=_int(v.get("author-time", "0")) or 0,
        author_tz=v.get("author-tz", ""),
        committer=v.get("committer", ""),
        committer_mail=v.get("committer-mail", ""),
        committer_time=_int(v.get("committer-time", "0")) or 0,
        committer_tz=v.get("committer-tz", ""),
        summary=v.get("summary", ""),
        previous_oid=prev_oid,
        previous_path=prev_path,
        boundary=info.boundary,
    )


def parse_blame_porcelain(data: bytes) -> list[BlameLine]:
    """``git blame --porcelain`` → one :class:`BlameLine` per line, ordered by line.

    Commit details are printed only the first time a commit appears; ``filename`` only with
    them (or when a commit touches several paths), so both are carried per commit.
    """
    infos: dict[str, _CommitInfo] = {}
    rows: list[tuple[int, int, str, str]] = []  # final line, orig line, oid, filename
    cur: _CommitInfo | None = None
    cur_orig = cur_final = 0
    cur_file = ""
    expect_header = True
    for raw in data.split(b"\n"):
        if raw.startswith(b"\t"):
            if cur is not None:
                rows.append((cur_final - 1, cur_orig - 1, cur.oid, cur_file or cur.filename))
            expect_header = True
            continue
        if not raw:
            continue
        if expect_header:
            parts = raw.split(b" ")
            if len(parts) >= 3:
                oid = _s(parts[0])
                cur = infos.get(oid)
                if cur is None:
                    cur = infos[oid] = _CommitInfo(oid)
                cur_orig = _int(parts[1]) or 0
                cur_final = _int(parts[2]) or 0
                cur_file = ""
                expect_header = False
            continue
        if cur is None:
            continue
        key, _, value = raw.partition(b" ")
        k = _s(key)
        if k == "filename":
            cur.filename = cur_file = decode_path(unquote_c(value))
        elif k == "boundary":
            cur.boundary = True
        elif k == "previous":
            cur.values[k] = value.decode("utf-8", "surrogateescape")
        else:
            cur.values[k] = _s(value)
    commits = {oid: _blame_commit(info) for oid, info in infos.items()}
    lines = [BlameLine(final, orig, commits[oid], fname) for final, orig, oid, fname in rows]
    lines.sort(key=lambda b: b.line)
    return lines


# ---------------------------------------------------------------------------- push


def parse_push_porcelain(stdout: bytes, messages: str = "") -> PushResult:
    """``git push --porcelain`` stdout: ``To <url>``, ``<flag>\\t<from>:<to>\\t<summary>``."""
    url = ""
    refs: list[PushRef] = []
    for line in _s(stdout).splitlines():
        if line.startswith("To "):
            url = line[3:].strip()
            continue
        if line == "Done" or "\t" not in line:
            continue
        flag, _, rest = line.partition("\t")
        spec, _, summary = rest.partition("\t")
        local, _, remote = spec.partition(":")
        refs.append(PushRef(flag[:1] or " ", local, remote, summary))
    return PushResult(url, tuple(refs), messages)
