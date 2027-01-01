"""Where a diff tab's two texts come from (``docs/dev/diffview.md``, "Host").

A *source* knows one file of one comparison and loads, off the GUI thread (coroutines for
the ``AsyncRuntime``), everything the tab shows: :meth:`DiffSource.load` →
:class:`Loaded` (old / new text, git's :class:`~untitled3000.core.gitdiff.FileDiff`, the
file facts, the page's ``caps``). Git sources:

* :class:`WorkingChanges` — index ↔ working tree; stage / discard (hunks, lines, file);
* :class:`StagedChanges` — HEAD ↔ index; unstage;
* :class:`Untracked` — empty ↔ the file; stage / delete the whole file (once it is
  tracked it shows its working changes, i.e. usually "No changes");
* :class:`CommitFile` — ``sha^`` ↔ ``sha`` (a root commit: empty old side); read-only;
* :class:`Compare` — ``merge-base(base, head)`` ↔ ``head`` (three dots); read-only;
* :class:`CommitVsWorking` — a commit's version of a file ↔ the file in the working tree
  (the Git Log's *Compare with Local*); read-only.

A change request's file (W4) is one more class with the same members. Texts are decoded
like the editor reads files (``core.textfile``: BOM → UTF-8 → the fallback encoding), or
with the encoding of the file's open tab; both sides with the same encoding, which the tab
passes on to ``diffdoc.from_hunks``. Nothing here imports wx.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from untitled3000.core.diffview import mode_label, range_label, short_oid, stageable
from untitled3000.core.gitdiff import FileDiff, build_patch, parse_diff
from untitled3000.core.review.annotations import FileTexts
from untitled3000.core.textfile import decode_bytes, looks_binary

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Collection, Sequence

    from untitled3000.core.diffdoc import DiffDocument
    from untitled3000.services.git import GitRepo

#: ``git diff`` options of every source (like ``GitRepo.diff``: parseable, no renames).
DIFF_ARGS = (
    "--no-color",
    "--no-ext-diff",
    "--no-textconv",
    "--no-relative",
    "--src-prefix=a/",
    "--dst-prefix=b/",
    "-U3",
    "--no-renames",
)
CAP_NAMES = (
    "stage",
    "unstage",
    "discard",
    "lines",
    "comment",
    "commentOutsideHunks",
    "rangeAcrossHunks",
    "suggest",
    "review",
    "resolve",
    "viewed",
    "applySuggestion",
    "openInEditor",
    "restore",
    "keep",  # agent review: accept rows (state only)
    "undo",  # agent review: revert rows to the checkpoint (buffer)
)


def caps(**on: bool) -> dict[str, bool]:
    """The page's ``caps`` object: every name, False unless given."""
    unknown = set(on) - set(CAP_NAMES)
    if unknown:
        raise ValueError(f"unknown caps: {sorted(unknown)}")
    return {name: bool(on.get(name, False)) for name in CAP_NAMES}


@dataclass(slots=True)
class Loaded:
    """What a source loaded: the texts (None = that side does not exist / is unknown), git's
    diff of the file (None: no changes, or none from git — the document is computed from the
    texts), the encoding both texts were decoded with, the page's ``file`` facts (without
    ``tabSize`` / ``language``, which the tab adds) and ``caps``."""

    old_text: str | None
    new_text: str | None
    fd: FileDiff | None
    encoding: str = "utf-8"
    file: dict[str, Any] = field(default_factory=dict)
    caps: dict[str, bool] = field(default_factory=caps)
    computed: bool = False  # no git hunks: build the document with from_texts
    detail: str = ""  # replaces the source's detail line (e.g. the commit subject)
    #: the source's own state of this load, shown with its document (W4: ``ReviewData``)
    extra: Any = None
    #: only the host's hunks are known (the commits are not local): the document's gaps can
    #: be expanded with lines of ``new_text`` (the file at the head, once fetched)
    patch_only: bool = False
    #: gap key → (lines loaded from the hunk above, from the hunk below); see ``diffdoc``
    expand: dict[int, tuple[int, int]] = field(default_factory=dict)
    #: other files of the same change with both sides, for the review assist's providers
    #: (``DiffFacts.others``: code moved across files); empty: none / unknown
    others: tuple[FileTexts, ...] = ()
    #: the same, when reading them takes time: awaited off the GUI thread by the annotation
    #: channel after the diff is shown (used when ``others`` is empty)
    others_later: Callable[[], Awaitable[tuple[FileTexts, ...]]] | None = None


class DiffSource(Protocol):
    """One file of one comparison (see the module docstring)."""

    kind: str  # "working" | "staged" | "untracked" | "commit" | "compare" | "local" | …
    path: str  # repository-relative path (``/``), the new side's
    live: bool  # follows the repository state and saves of the file (refresh)

    @property
    def key(self) -> tuple[str, ...]:
        """One tab per key."""
        ...

    def suffix(self) -> str:
        """The tab title's suffix (``staged``, ``abc1234``, ``main…feature``; "" = none)."""
        ...

    def label(self) -> str:
        """What is compared, for the page and the tab's tooltip."""
        ...

    def worktree_path(self) -> Path | None:
        """The file in the working tree (*Open in Editor*, saves); None: none."""
        ...

    async def load(self, *, encoding: str | None, fallback: str) -> Loaded: ...

    async def patch_text(self) -> str:
        """The diff as unified text (*Diff as Text*, the fallback without a web view)."""
        ...

    async def apply(
        self, op: str, selection: dict[int, Collection[int] | None] | None, fd: FileDiff | None
    ) -> str:
        """Stage / unstage / discard ``selection`` of ``fd`` (None: the whole file);
        returns the status message. Raises ``ValueError`` for what the source cannot do."""
        ...


@dataclass(frozen=True, slots=True)
class BufferEdit:
    """A change a source wants made to a file's *editor buffer* (not to the disk): the
    whole new ``text``. ``base`` is the text of the buffer (or file) the edit was computed
    from — the host refuses it when the buffer has changed since (None: no check).
    ``message`` is what the status bar says after it was applied."""

    path: Path
    #: the whole new text; None: a *state-only* result — the source changed its own state
    #: (accept an agent's change: nothing to put in the buffer) and the host neither opens
    #: the file nor checks ``base``, it only syncs the source and reloads the diff
    text: str | None
    base: str | None
    message: str


class RowSource(DiffSource, Protocol):
    """A :class:`DiffSource` whose hunks / rows can be taken over into the file's buffer
    (``caps["restore"]``): local history restores, the agent review accepts / reverts
    (``docs/dev/diffview.md``, "Row operations"). The controller hands it the document the
    page shows and its load; it answers with a :class:`BufferEdit` and the host applies that
    on the GUI thread, as one undo step. The controller finds the methods by name (a source
    that has ``apply_rows`` and ``caps["restore"]`` takes part), this class documents them."""

    async def apply_rows(
        self, op: str, doc: DiffDocument, loaded: Loaded, rows: Sequence[int]
    ) -> BufferEdit:
        """``op`` (a key of ``core.diffview.ROW_OPS``) on the document rows ``rows`` (ascending;
        a hunk is its whole row range, context rows included — only ``+`` / ``-`` rows
        matter). Raises ``ValueError`` (a readable message) for what it cannot do."""
        ...

    def sync_buffer(self) -> None:
        """Take the buffer's current text for the next load (GUI thread). The controller
        calls it before it reloads after an edit (and after a refused one)."""
        ...


# -- helpers -------------------------------------------------------------------------------------
def decode_pair(
    old: bytes | None, new: bytes | None, encoding: str | None, fallback: str
) -> tuple[str | None, str | None, str]:
    """Both sides decoded with one encoding: ``encoding`` (the open tab's) or the one the
    editor would detect for the new side (the old one when there is no new side). A BOM
    stays in the text (U+FEFF) — git's hunk lines carry it too."""
    enc = encoding
    if not enc:
        probe = new if new is not None else old
        enc = decode_bytes(probe, fallback)[1] if probe else "utf-8"

    def dec(data: bytes | None) -> str | None:
        if data is None:
            return None
        try:
            return data.decode(enc, "replace")
        except LookupError:
            return data.decode("utf-8", "replace")

    return dec(old), dec(new), enc


def file_facts(fd: FileDiff | None, path: str, *, status: str | None = None) -> dict[str, Any]:
    """The page's ``file`` object (path, oldPath, status, binary, mode, similarity)."""
    out: dict[str, Any] = {"path": path, "oldPath": None, "status": status, "binary": False}
    if fd is not None:
        out["path"] = fd.new_path or fd.path
        out["oldPath"] = fd.old_path if fd.old_path != fd.new_path else None
        out["status"] = status or fd.status
        out["binary"] = fd.binary
        mode = mode_label(fd)
        if mode:
            out["mode"] = mode
        if fd.similarity is not None:
            out["similarity"] = fd.similarity
    return out


def _first(fds: list[FileDiff]) -> FileDiff | None:
    return fds[0] if fds else None


async def _read(path: Path) -> bytes | None:
    def read() -> bytes | None:
        try:
            return path.read_bytes()
        except FileNotFoundError, NotADirectoryError, IsADirectoryError, PermissionError:
            return None

    return await asyncio.to_thread(read)


def _sizes(out: dict[str, Any], old: bytes | None, new: bytes | None) -> None:
    if old is not None:
        out["oldSize"] = len(old)
    if new is not None:
        out["newSize"] = len(new)


# -- git sources ---------------------------------------------------------------------------------
class GitSource:
    """Common part of the git sources (``repo`` + repository-relative ``path``)."""

    kind = "git"
    live = True

    def __init__(self, repo: GitRepo, path: str) -> None:
        self.repo = repo
        self.path = path
        #: awaited before a discard throws the working file's content away (the diff tab
        #: sets it: local history keeps a ``revert`` version); must never raise
        self.before_discard: Callable[[Path], Awaitable[None]] | None = None

    async def _keep_before_discard(self) -> None:
        if self.before_discard is not None:
            await self.before_discard(self.repo.abspath(self.path))

    @property
    def key(self) -> tuple[str, ...]:
        return (self.kind, str(self.repo.root), self.path)

    def suffix(self) -> str:
        return ""

    def label(self) -> str:
        return ""

    def worktree_path(self) -> Path | None:
        return self.repo.abspath(self.path)

    def _spec(self) -> str:
        return ":(literal)" + self.path

    async def _diff(self, *args: str) -> FileDiff | None:
        out = await self.repo.git("diff", *DIFF_ARGS, *args, "--", self._spec())
        return _first(parse_diff(out.stdout))

    async def patch_text(self) -> str:
        out = await self.repo.git("diff", *DIFF_ARGS, *self._text_args(), "--", self._spec())
        return out.text

    def _text_args(self) -> tuple[str, ...]:
        return ()

    async def apply(
        self, op: str, selection: dict[int, Collection[int] | None] | None, fd: FileDiff | None
    ) -> str:
        raise ValueError(f"{self.label() or 'This diff'} is read-only")

    async def _apply_patch(
        self, op: str, selection: dict[int, Collection[int] | None], fd: FileDiff | None
    ) -> str:
        if fd is None or not stageable(fd):
            raise ValueError("Only the whole file can be staged here")
        patch = build_patch(fd, selection, reverse=op != "stage")
        if patch is None:
            return "Nothing to do"
        await self.repo.apply(patch, cached=op != "discard")
        what = "lines" if any(v is not None for v in selection.values()) else "hunk"
        past = {"stage": "Staged", "unstage": "Unstaged", "discard": "Discarded"}[op]
        return f"{past} {what} in {self.path.rsplit('/', 1)[-1]}"


class WorkingChanges(GitSource):
    """Index ↔ working tree (the unstaged changes)."""

    kind = "working"

    def label(self) -> str:
        return "Changes (index → working tree)"

    async def load(self, *, encoding: str | None, fallback: str) -> Loaded:
        fd = await self._diff()
        old = await self.repo.show("", self.path)
        new = await _read(self.repo.abspath(self.path))
        old_text, new_text, enc = decode_pair(old, new, encoding, fallback)
        facts = file_facts(fd, self.path)
        if fd is not None and fd.binary:
            _sizes(facts, old, new)
        whole = fd is not None
        return Loaded(
            old_text,
            new_text,
            fd,
            enc,
            facts,
            caps(
                stage=whole,
                discard=whole,
                lines=stageable(fd),
                openInEditor=new is not None,
            ),
        )

    async def apply(
        self, op: str, selection: dict[int, Collection[int] | None] | None, fd: FileDiff | None
    ) -> str:
        name = self.path.rsplit("/", 1)[-1]
        if op not in ("stage", "discard"):
            raise ValueError("These changes are not staged")
        if selection is None:
            if op == "stage":
                await self.repo.stage(self.path)
                return f"Staged {name}"
            await self._keep_before_discard()
            await self.repo.discard(self.path)
            return f"Discarded the changes in {name}"
        if op == "discard":
            await self._keep_before_discard()
        return await self._apply_patch(op, selection, fd)


class StagedChanges(GitSource):
    """HEAD ↔ index (the staged changes)."""

    kind = "staged"

    def suffix(self) -> str:
        return "staged"

    def label(self) -> str:
        return "Staged changes (HEAD → index)"

    def _text_args(self) -> tuple[str, ...]:
        return ("--cached",)

    async def load(self, *, encoding: str | None, fallback: str) -> Loaded:
        fd = await self._diff("--cached")
        old = await self.repo.show("HEAD", self.path)
        new = await self.repo.show("", self.path)
        if encoding is None and new is None and old is None:
            encoding = "utf-8"
        old_text, new_text, enc = decode_pair(old, new, encoding, fallback)
        facts = file_facts(fd, self.path)
        if fd is not None and fd.binary:
            _sizes(facts, old, new)
        return Loaded(
            old_text,
            new_text,
            fd,
            enc,
            facts,
            caps(
                unstage=fd is not None,
                lines=stageable(fd),
                openInEditor=self.repo.abspath(self.path).exists(),
            ),
        )

    async def apply(
        self, op: str, selection: dict[int, Collection[int] | None] | None, fd: FileDiff | None
    ) -> str:
        if op != "unstage":
            raise ValueError("These changes are already staged")
        if selection is None:
            await self.repo.unstage(self.path)
            return f"Unstaged {self.path.rsplit('/', 1)[-1]}"
        return await self._apply_patch(op, selection, fd)


class Untracked(GitSource):
    """A new file git does not track yet: empty ↔ the file (stage / delete it whole)."""

    kind = "untracked"

    def __init__(self, repo: GitRepo, path: str) -> None:
        super().__init__(repo, path)
        self._tracked = False

    def label(self) -> str:
        return "Untracked file" if not self._tracked else "Changes (index → working tree)"

    async def patch_text(self) -> str:
        if self._tracked:
            return await WorkingChanges(self.repo, self.path).patch_text()
        out = await self.repo.git(
            "diff", *DIFF_ARGS, "--no-index", "--", "/dev/null", self.path, ok=(0, 1)
        )
        return out.text

    async def _is_tracked(self) -> bool:
        out = await self.repo.git("ls-files", "-z", "--", self._spec())
        return bool(out.stdout.strip(b"\0"))

    async def load(self, *, encoding: str | None, fallback: str) -> Loaded:
        self._tracked = await self._is_tracked()
        if self._tracked:  # staged since: what is left are its working changes
            return await WorkingChanges(self.repo, self.path).load(
                encoding=encoding, fallback=fallback
            )
        data = await _read(self.repo.abspath(self.path))
        facts: dict[str, Any] = {"path": self.path, "oldPath": None, "status": "?"}
        exists = data is not None
        if data is not None and looks_binary(data):
            facts["binary"] = True
            facts["newSize"] = len(data)
            return Loaded(
                None, None, None, "utf-8", facts, caps(stage=True, discard=True), computed=True
            )
        facts["binary"] = False
        _old, new_text, enc = decode_pair(None, data, encoding, fallback)
        return Loaded(
            "" if exists else None,
            new_text,
            None,
            enc,
            facts,
            caps(stage=exists, discard=exists, openInEditor=exists),
            computed=exists,
        )

    async def apply(
        self, op: str, selection: dict[int, Collection[int] | None] | None, fd: FileDiff | None
    ) -> str:
        # the state of the last load decided what was shown (and asked: "DELETE …"); git
        # may have changed it since — never delete a file that is tracked by now
        if await self._is_tracked() != self._tracked:
            name = self.path.rsplit("/", 1)[-1]
            state = "untracked" if self._tracked else "tracked"
            raise ValueError(f"{name} is {state} now — nothing done, try again")
        if self._tracked:
            return await WorkingChanges(self.repo, self.path).apply(op, selection, fd)
        if selection is not None:
            raise ValueError("An untracked file is staged as a whole")
        name = self.path.rsplit("/", 1)[-1]
        if op == "stage":
            await self.repo.stage(self.path)
            return f"Staged {name}"
        if op == "discard":
            await self._keep_before_discard()
            await self.repo.discard(self.path, untracked=True)
            return f"Deleted {name}"
        raise ValueError("An untracked file has nothing staged")


class CommitFile(GitSource):
    """The file's change in one commit: first parent ↔ the commit (root commit: empty old
    side). Read-only."""

    kind = "commit"

    def __init__(self, repo: GitRepo, oid: str, path: str) -> None:
        super().__init__(repo, path)
        self.oid = oid
        self.parent: str | None = None
        self.subject = ""

    @property
    def key(self) -> tuple[str, ...]:
        return (self.kind, str(self.repo.root), self.path, self.oid)

    def suffix(self) -> str:
        return short_oid(self.oid)

    def label(self) -> str:
        return f"Commit {short_oid(self.oid)}" + (f": {self.subject}" if self.subject else "")

    async def _parent(self) -> str | None:
        out = await self.repo.git("rev-list", "--parents", "-n", "1", self.oid)
        parts = out.text.split()
        if parts:
            self.oid = parts[0]  # the full id
        return parts[1] if len(parts) > 1 else None

    async def _commit_diff(self) -> bytes:
        if self.parent is not None:
            out = await self.repo.git("diff", *DIFF_ARGS, self.parent, self.oid, "--", self._spec())
        else:
            out = await self.repo.git(
                "diff-tree", "-p", "-r", "--root", "--no-commit-id", *DIFF_ARGS, self.oid,
                "--", self._spec(),
            )  # fmt: skip
        return out.stdout

    async def patch_text(self) -> str:
        self.parent = await self._parent()
        return (await self._commit_diff()).decode("utf-8", "replace")

    async def load(self, *, encoding: str | None, fallback: str) -> Loaded:
        self.parent = await self._parent()
        out = await self.repo.git("log", "-1", "--format=%s", self.oid)
        self.subject = out.text.strip()
        fd = _first(parse_diff(await self._commit_diff()))
        old = await self.repo.show(self.parent, self.path) if self.parent else None
        new = await self.repo.show(self.oid, self.path)
        old_text, new_text, enc = decode_pair(old, new, encoding, fallback)
        facts = file_facts(fd, self.path)
        if fd is not None and fd.binary:
            _sizes(facts, old, new)
        here = self.repo.abspath(self.path).exists()
        return Loaded(
            old_text, new_text, fd, enc, facts, caps(openInEditor=here), detail=self.label()
        )


class CommitVsWorking(GitSource):
    """A commit's version of a file ↔ the working tree's (what the tree changed since that
    commit, the index's and the files' changes together). ``old_path``: where the commit had
    the file when it was renamed since. Read-only."""

    kind = "local"

    def __init__(self, repo: GitRepo, oid: str, path: str, old_path: str | None = None) -> None:
        super().__init__(repo, path)
        self.oid = oid
        self.old_path = old_path

    @property
    def key(self) -> tuple[str, ...]:
        return (self.kind, str(self.repo.root), self.path, self.oid)

    def suffix(self) -> str:
        return f"{short_oid(self.oid)}\u2026local"

    def label(self) -> str:
        return f"Commit {short_oid(self.oid)} \u2194 working tree"

    def _text_args(self) -> tuple[str, ...]:
        return (self.oid,)

    async def patch_text(self) -> str:
        if self.old_path:
            out = await self.repo.git(
                "diff", *DIFF_ARGS, "--find-renames", self.oid, "--", self._spec(),
                ":(literal)" + self.old_path,
            )  # fmt: skip
            return out.text
        return await super().patch_text()

    async def load(self, *, encoding: str | None, fallback: str) -> Loaded:
        old = await self.repo.show(self.oid, self.old_path or self.path)
        new = await _read(self.repo.abspath(self.path))
        old_text, new_text, enc = decode_pair(old, new, encoding, fallback)
        fd = None if self.old_path else await self._diff(self.oid)
        facts = file_facts(fd, self.path)
        if fd is not None and fd.binary:
            _sizes(facts, old, new)
        return Loaded(
            old_text,
            new_text,
            fd,
            enc,
            facts,
            caps(openInEditor=new is not None),
            computed=fd is None,
            detail=self.label(),
        )


class Compare(GitSource):
    """``merge-base(base, head)`` ↔ ``head`` — what ``head`` changed since it left ``base``
    (GitHub's three dots). Read-only. ``head_label`` names ``head`` in the title (the
    branch name when ``head`` is ``HEAD``)."""

    kind = "compare"

    def __init__(
        self, repo: GitRepo, base: str, head: str, path: str, head_label: str = ""
    ) -> None:
        super().__init__(repo, path)
        self.base = base
        self.head = head
        self.head_label = head_label or head
        self.merge_base: str | None = None

    @property
    def key(self) -> tuple[str, ...]:
        return (self.kind, str(self.repo.root), self.path, self.base, self.head)

    def suffix(self) -> str:
        return range_label(self.base, self.head_label)

    def label(self) -> str:
        return f"Compare {range_label(self.base, self.head_label)}"

    async def _merge_base(self) -> str:
        out = await self.repo.git("merge-base", self.base, self.head, ok=(0, 1))
        mb = out.text.strip()
        self.merge_base = mb or None
        return mb or self.base  # unrelated histories: the base itself

    async def patch_text(self) -> str:
        mb = await self._merge_base()
        out = await self.repo.git("diff", *DIFF_ARGS, mb, self.head, "--", self._spec())
        return out.text

    async def load(self, *, encoding: str | None, fallback: str) -> Loaded:
        mb = await self._merge_base()
        out = await self.repo.git("diff", *DIFF_ARGS, mb, self.head, "--", self._spec())
        fd = _first(parse_diff(out.stdout))
        old = await self.repo.show(mb, self.path)
        new = await self.repo.show(self.head, self.path)
        old_text, new_text, enc = decode_pair(old, new, encoding, fallback)
        facts = file_facts(fd, self.path)
        if fd is not None and fd.binary:
            _sizes(facts, old, new)
        here = self.repo.abspath(self.path).exists()
        detail = self.label()
        if self.merge_base:
            detail += f" (merge base {short_oid(self.merge_base)})"
        return Loaded(old_text, new_text, fd, enc, facts, caps(openInEditor=here), detail=detail)
