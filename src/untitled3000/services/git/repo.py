"""``GitRepo``: one repository (worktree) and the async operations the UI needs.

All methods are coroutines for the AsyncRuntime loop (the UI calls them with
``run_async``). Write operations of one repository are serialised (an asyncio lock), reads
run concurrently and never take git's optional locks. Paths may be given absolute (inside
the worktree) or repository-relative; results use repository-relative ``/`` paths.

Repositories inside WSL may run the distribution's git (``GitRunner``, ``git.wsl_mode``):
every path *argument* here is repository-relative (``relpath`` / ``:(literal)`` pathspecs),
which means the same on both sides; the few outputs that hold absolute paths are translated
explicitly: ``rev-parse --show-toplevel --git-dir --git-common-dir`` (:func:`discover`) and
``%(worktreepath)`` (:meth:`GitRepo.branches`).
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import os
import secrets
from collections.abc import AsyncGenerator, Collection, Iterable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Literal, NamedTuple

from untitled3000.core.git_safety import config_env
from untitled3000.core.gitdiff import FileDiff, apply_to_bytes, build_patch, parse_diff
from untitled3000.core.jsonstore import atomic_write_bytes
from untitled3000.core.wsl import host_path
from untitled3000.services.git.errors import GitError, NotARepository
from untitled3000.services.git.history import (
    LOG_STREAM_FORMAT,
    PORTION,
    REF_FORMAT,
    LogFilters,
    LogParser,
    log_args,
    parse_name_status,
    parse_refs,
)
from untitled3000.services.git.models import (
    BlameLine,
    Branch,
    ChangedFile,
    Commit,
    LogRow,
    MergeState,
    OperationKind,
    PickResult,
    PushResult,
    RefSnapshot,
    Remote,
    RepoWatch,
    Status,
)
from untitled3000.services.git.parsers import (
    BRANCH_FORMAT,
    LOG_FORMAT,
    blob_batch_input,
    parse_blame_porcelain,
    parse_blob_batch,
    parse_branches,
    parse_log,
    parse_push_porcelain,
    parse_remotes,
    parse_status_v2,
)
from untitled3000.services.git.runner import (
    DEFAULT_TIMEOUT,
    NETWORK_TIMEOUT,
    GitOutput,
    GitRunner,
    ProgressCallback,
)

type PathArg = str | os.PathLike[str]
type Paths = PathArg | Sequence[PathArg] | None

#: placed before revision / branch / remote values: a value starting with ``-`` (from a
#: remote's branch name, a forge, a typed name) is then never read as an option (git 2.24+)
EOO = "--end-of-options"

MAX_REF_DIRS = (
    256  # ref folders ``fingerprint`` looks at (a repository with more: the rest is polled)
)


class RepoLocation(NamedTuple):
    root: Path  # top of the worktree
    git_dir: Path  # .git of this worktree (.git/worktrees/<name> for a linked worktree)
    common_dir: Path  # the shared .git (objects, refs, config)


async def discover(path: PathArg, runner: GitRunner) -> RepoLocation | None:
    """Where the repository containing ``path`` (a file or directory, need not exist) lives;
    None outside a repository or in a bare one / inside ``.git``."""
    p = await asyncio.to_thread(_existing_dir, path)  # a dead share must not block the loop
    if p is None:
        return None
    try:
        out = await runner.run(
            [
                "rev-parse",
                "--path-format=absolute",
                "--show-toplevel",
                "--git-dir",
                "--git-common-dir",
            ],
            cwd=p,
        )
    except GitError:
        return None
    lines = out.stdout.decode("utf-8", "surrogateescape").splitlines()
    if len(lines) < 3 or not lines[0]:
        return None
    root, git_dir, common = (_output_path(out, line) for line in lines[:3])
    return RepoLocation(root, git_dir, common)


def _existing_dir(path: PathArg) -> Path | None:
    """``path`` or its nearest existing parent folder (blocking)."""
    p = Path(os.path.abspath(os.fspath(path)))
    while not p.is_dir():
        if p.parent == p:
            return None
        p = p.parent
    return p


def _output_path(out: GitOutput, path: str) -> Path:
    r"""An absolute path printed by git, as a Windows path: git inside WSL prints Linux
    paths (``/home/me/p``) → ``\\wsl.localhost\<distro>\home\me\p``."""
    if out.wsl_distro is not None:
        return Path(host_path(out.wsl_distro, path))
    return Path(path)


class GitRepo:
    """One worktree of a repository. Construct with :meth:`open` (or the paths directly)."""

    def __init__(self, runner: GitRunner, root: Path, git_dir: Path, common_dir: Path) -> None:
        self.runner = runner
        self.root = root
        self.git_dir = git_dir
        self.common_dir = common_dir
        self._write_lock: asyncio.Lock | None = None

    @classmethod
    async def open(cls, path: PathArg, runner: GitRunner) -> GitRepo:
        """The repository containing ``path``. Raises :class:`NotARepository`."""
        found = await discover(path, runner)
        if found is None:
            raise NotARepository(os.fspath(path))
        return cls(runner, *found)

    def __repr__(self) -> str:
        return f"GitRepo({str(self.root)!r})"

    # ------------------------------------------------------------------ paths / watching

    def relpath(self, path: PathArg) -> str:
        """Repository-relative ``/`` path. Raises ValueError for paths outside the worktree."""
        s = os.fspath(path)
        if not os.path.isabs(s):
            rel = s.replace(os.sep, "/") if os.sep != "/" else s
            return rel.removeprefix("./") or "."
        ap = os.path.normpath(s)
        root = os.path.normpath(str(self.root))
        rel = _relative_to(ap, root)
        if rel is None:
            rel = _relative_to(os.path.realpath(ap), os.path.realpath(root))
        if rel is None:
            raise ValueError(f"{path} is outside the repository {self.root}")
        return rel.replace(os.sep, "/") if rel else "."

    def abspath(self, rel: str) -> Path:
        return self.root.joinpath(*rel.split("/"))

    def watch(self) -> RepoWatch:
        """Files / directories whose changes mean "refresh status / branches"."""
        g, c = self.git_dir, self.common_dir
        files = [
            g / "index",
            g / "HEAD",
            g / "ORIG_HEAD",
            g / "FETCH_HEAD",
            g / "MERGE_HEAD",
            g / "CHERRY_PICK_HEAD",
            g / "REVERT_HEAD",
            c / "packed-refs",
            c / "config",
        ]
        dirs = [c / "refs", g / "rebase-merge", g / "rebase-apply", g / "sequencer"]
        return RepoWatch(tuple(files), tuple(dirs))

    def fingerprint(self) -> tuple[tuple[int, int] | None, ...]:
        """``(mtime_ns, size)`` of every :meth:`watch` path and ``refs/heads`` (None: missing).
        Equal fingerprints: no git command changed the index, HEAD, the refs or a running
        merge / rebase meanwhile — a status poll can be skipped when the work tree's own
        changes arrive as tree events (``ui/git/hub.py``). Blocking: one ``stat`` per path."""
        w = self.watch()
        out: list[tuple[int, int] | None] = []
        reftable = self.common_dir / "reftable"  # the reftable ref backend (git 2.45+)
        for p in (*w.files, *w.dirs, *self._ref_dirs(), reftable, reftable / "tables.list"):
            try:
                st = os.stat(p)
            except OSError:
                out.append(None)
            else:
                out.append((st.st_mtime_ns, st.st_size))
        return tuple(out)

    def _ref_dirs(self) -> list[Path]:
        """``refs/heads``, ``refs/remotes``, ``refs/tags`` and the folders below them (a
        branch ``feature/x`` or a remote's ``origin/main`` is a file in a subfolder, whose
        modification time changes when git replaces the file). At most
        :data:`MAX_REF_DIRS` folders."""
        base = self.common_dir / "refs"
        found: list[Path] = []
        todo = [base / "heads", base / "remotes", base / "tags"]
        while todo and len(found) < MAX_REF_DIRS:
            d = todo.pop()
            found.append(d)
            try:
                with os.scandir(d) as it:
                    todo += [Path(e.path) for e in it if e.is_dir(follow_symlinks=False)]
            except OSError:
                pass
        return found

    def _specs(self, paths: Paths) -> list[str]:
        if paths is None:
            return []
        items: Iterable[PathArg] = [paths] if isinstance(paths, (str, os.PathLike)) else paths
        return [":(literal)" + self.relpath(p) for p in items]

    # ------------------------------------------------------------------ running

    async def git(
        self,
        *args: str,
        input: bytes | None = None,
        write: bool = False,
        timeout: float | None = DEFAULT_TIMEOUT,
        ok: Iterable[int] = (0,),
        progress: ProgressCallback | None = None,
    ) -> GitOutput:
        """Run any git command in the worktree root (logged like the others). Writes are
        serialised with the repository's other writes."""
        if not write:
            return await self.runner.run(
                args, cwd=self.root, input=input, timeout=timeout, ok=ok, progress=progress
            )
        if self._write_lock is None:
            self._write_lock = asyncio.Lock()
        async with self._write_lock:
            return await self.runner.run(
                args,
                cwd=self.root,
                input=input,
                write=True,
                timeout=timeout,
                ok=ok,
                progress=progress,
            )

    async def _unborn(self) -> bool:
        out = await self.git("rev-parse", "--verify", "--quiet", "HEAD", ok=(0, 1))
        return out.returncode != 0

    # ------------------------------------------------------------------ status / content

    async def status(
        self, paths: Paths = None, *, ignored: bool = False, untracked: bool = True
    ) -> Status:
        """Branch info + changed / untracked (+ ignored) entries (``--porcelain=v2 -z``)."""
        args = [
            "status",
            "--porcelain=v2",
            "-z",
            "--branch",
            "--show-stash",
            "--untracked-files=all" if untracked else "--untracked-files=no",
        ]
        if ignored:
            args.append("--ignored=matching")
        specs = self._specs(paths)
        if specs:
            args += ["--", *specs]
        out = await self.git(*args)
        return parse_status_v2(out.stdout)

    async def show(
        self,
        rev: str,
        path: PathArg,
        *,
        filters: bool = False,
        config: Mapping[str, str] | None = None,
    ) -> bytes | None:
        """Content of ``path`` at ``rev`` (``"HEAD"``, an oid …; ``""`` = the index, ``":2"`` /
        ``":3"`` = ours / theirs of a conflict, ``":1"`` = base). None if it does not exist
        there. ``filters=True`` applies the checkout conversions (``core.autocrlf``, eol /
        smudge attributes) so the bytes look like the worktree file. ``config``: settings
        for this one command (command scope, like ``git -c``: over every config file)."""
        spec = f"{rev}:{self.relpath(path)}" if rev else f":{self.relpath(path)}"
        args = ["cat-file", "--filters"] if filters else ["cat-file", "blob"]
        args += [EOO, spec]
        if config:
            out = await self.runner.run(
                args,
                cwd=self.root,
                ok=(0, 128),
                env=config_env(sorted(config.items()), os.environ),
            )
        else:
            out = await self.git(*args, ok=(0, 128))
        if out.returncode != 0:
            return None
        return out.stdout

    async def read_blobs(
        self,
        blobs: Sequence[tuple[str, str]],
        *,
        config: Mapping[str, str] | None = None,
        max_output: int | None = None,
        timeout: float | None = DEFAULT_TIMEOUT,
    ) -> dict[int, bytes]:
        """The contents of many files with one git process, with the checkout conversions
        (as :meth:`show` with ``filters=True``): index in ``blobs`` — ``(oid, path)``, the
        blob's full id and the repository-relative path the conversions go by — → content.

        What is not in the answer was not answered, for whatever reason (an object git does
        not have, a required filter that fails ends the whole process, more than
        ``max_output`` bytes): read it with :meth:`show`. Only for ordinary files (the
        target of a symbolic link would be converted like a text) whose path has no line
        break and no blank in front; each pair once. Raises :class:`GitException`."""
        nonce = f"u3k{secrets.token_hex(16)}"
        out = await self.runner.run(
            ["cat-file", "--filters", f"--batch={nonce} %(objectname) %(rest)"],
            cwd=self.root,
            input=blob_batch_input(blobs, nonce),
            ok=(0, 128),
            timeout=timeout,
            env=config_env(sorted(config.items()), os.environ) if config else None,
            max_output=max_output,
        )
        return parse_blob_batch(out.stdout, blobs, nonce)

    async def diff(
        self,
        paths: Paths = None,
        *,
        staged: bool = False,
        context: int = 3,
        renames: bool = False,
        rev: str | None = None,
    ) -> list[FileDiff]:
        """Parsed unified diff: worktree vs index (default), index vs HEAD (``staged``) or
        vs ``rev``. Renames are off by default (``--no-renames``): every path is diffed on
        its own, which is what hunk staging needs. Works before the first commit."""
        args = [
            "diff",
            "--no-color",
            "--no-ext-diff",
            "--no-textconv",
            "--no-relative",
            "--src-prefix=a/",
            "--dst-prefix=b/",
            f"-U{max(0, context)}",
            "--find-renames" if renames else "--no-renames",
        ]
        if staged:
            args.append("--cached")
        if rev:
            args += [EOO, rev]
        specs = self._specs(paths)
        args += ["--", *specs]
        out = await self.git(*args)
        return parse_diff(out.stdout)

    async def current_selection[S](
        self, fd: FileDiff, selection: Mapping[int, S], *, staged: bool = False
    ) -> tuple[FileDiff, dict[int, S]] | None:
        """``selection`` (hunk index → lines) of ``fd``, a diff of one file shown earlier,
        moved onto what :meth:`diff` gives for that file now: every selected hunk must
        still be there unchanged (other hunks may have changed — a hunk staged meanwhile).
        None when one is not: the file changed since it was shown."""
        now = await self.diff(fd.path, staged=staged)
        if not now:
            return None
        current = now[0]
        out: dict[int, S] = {}
        for i, lines in selection.items():
            if not 0 <= i < len(fd.hunks):
                return None
            try:
                out[current.hunks.index(fd.hunks[i])] = lines
            except ValueError:
                return None
        return current, out

    async def diff_is_current(self, fd: FileDiff, *, staged: bool = False) -> bool:
        """``fd`` (a diff of one file shown earlier) is still exactly what :meth:`diff`
        gives for that file."""
        now = await self.diff(fd.path, staged=staged)
        return bool(now) and now[0].hunks == fd.hunks

    # ------------------------------------------------------------------ staging

    async def stage(self, paths: Paths = None) -> None:
        """``git add -A`` (new, modified and deleted files; marks conflicts resolved)."""
        tail, stdin = _pathspec_args(self._specs(paths) or [":/"])
        await self.git("add", "-A", *tail, input=stdin, write=True)

    async def unstage(self, paths: Paths = None) -> None:
        """Back to the HEAD version in the index (``restore --staged``; before the first
        commit: removed from the index). The worktree is not touched."""
        tail, stdin = _pathspec_args(self._specs(paths) or [":/"])
        if await self._unborn():
            await self.git("reset", "-q", *tail, input=stdin, write=True)
        else:
            await self.git("restore", "--staged", *tail, input=stdin, write=True)

    async def discard(self, paths: Paths = None, *, untracked: bool = False) -> None:
        """Throw away worktree changes (``restore --worktree``: back to the index version).

        Untracked files are deleted only with ``untracked=True``; otherwise passing one
        raises ValueError (the UI must confirm). ``paths=None`` = everything.
        """
        specs = self._specs(paths)
        if not specs:
            await self.git("restore", "--worktree", "--", ":/", write=True)
            if untracked:
                await self.git("clean", "-f", "-d", "-q", "--", ":/", write=True)
            return
        tracked: set[str] = set()
        for chunk in _chunks(specs):  # ls-files has no --pathspec-from-file
            out = await self.git("ls-files", "-z", "--", *chunk)
            tracked.update(out.stdout.decode("utf-8", "surrogateescape").split("\0"))
        tracked.discard("")
        rels = [s.removeprefix(":(literal)") for s in specs]
        loose = [r for r in rels if r not in tracked and not _has_tracked_below(r, tracked)]
        if loose and not untracked:
            raise ValueError("untracked files would be deleted: " + ", ".join(loose))
        gone = set(loose)
        keep = [":(literal)" + r for r in rels if r not in gone]
        if keep:
            tail, stdin = _pathspec_args(keep)
            await self.git("restore", "--worktree", *tail, input=stdin, write=True)
        for chunk in _chunks([":(literal)" + r for r in loose]):  # nor has clean
            await self.git("clean", "-f", "-d", "-q", "--", *chunk, write=True)

    async def apply(
        self, patch: bytes, *, cached: bool = False, reverse: bool = False, check: bool = False
    ) -> None:
        """``git apply`` a patch to the index (``cached``) or the worktree.

        Patches from :mod:`untitled3000.core.gitdiff` are built for ``reverse=False``.
        ``check=True`` only verifies that it applies.
        """
        if not (cached or reverse or check) and await self._apply_worktree_bytes(patch):
            return
        args = ["apply", "--whitespace=nowarn"]
        if cached:
            args.append("--cached")
        if reverse:
            args.append("-R")
        if check:
            args.append("--check")
        args.append("-")
        await self.git(*args, input=patch, write=not check)

    async def _apply_worktree_bytes(self, patch: bytes) -> bool:
        """Apply a one-file hunk patch to a worktree file that is CRLF while the index is LF
        (``core.autocrlf=input`` / ``true``, ``eol=crlf``) on the file's bytes: ``git apply``
        would first convert the whole file to the index form and write it back as LF. False:
        not such a case (nothing was done; use ``git apply``). A patch that no longer fits
        raises ValueError and leaves the file alone."""
        fds = parse_diff(patch)
        if len(fds) != 1 or fds[0].old_path is None or fds[0].new_path is None:
            return False
        fd = fds[0]
        if fd.binary or not fd.hunks or fd.old_path != fd.new_path:
            return False
        out = await self.git("ls-files", "--eol", "--", ":(literal)" + fd.path)
        fields = out.text.split(None, 2)
        if len(fields) < 2 or fields[0] not in ("i/lf", "i/none"):
            return False
        if fields[1] not in ("w/crlf", "w/mixed"):
            return False
        path = self.abspath(fd.path)
        data = await asyncio.to_thread(path.read_bytes)
        new = apply_to_bytes(data, fd)
        if new != data:
            await asyncio.to_thread(atomic_write_bytes, path, new, user_file=True)
        return True

    async def _apply_selection(
        self,
        fd: FileDiff,
        hunk: int,
        lines: Collection[int] | None,
        *,
        reverse: bool,
        cached: bool,
    ) -> bool:
        patch = build_patch(fd, {hunk: lines}, reverse=reverse)
        if patch is None:
            return False
        await self.apply(patch, cached=cached)
        return True

    async def stage_hunk(self, fd: FileDiff, hunk: int) -> bool:
        """Stage hunk ``hunk`` of an unstaged diff (``diff()``). False if it was empty."""
        return await self._apply_selection(fd, hunk, None, reverse=False, cached=True)

    async def stage_lines(self, fd: FileDiff, hunk: int, lines: Collection[int]) -> bool:
        """Stage the selected ``+``/``-`` lines (indices into ``fd.hunks[hunk].lines``)."""
        return await self._apply_selection(fd, hunk, frozenset(lines), reverse=False, cached=True)

    async def unstage_hunk(self, fd: FileDiff, hunk: int) -> bool:
        """Unstage a hunk of a staged diff (``diff(staged=True)``)."""
        return await self._apply_selection(fd, hunk, None, reverse=True, cached=True)

    async def unstage_lines(self, fd: FileDiff, hunk: int, lines: Collection[int]) -> bool:
        return await self._apply_selection(fd, hunk, frozenset(lines), reverse=True, cached=True)

    async def discard_hunk(self, fd: FileDiff, hunk: int) -> bool:
        """Revert a hunk of an unstaged diff in the worktree file."""
        return await self._apply_selection(fd, hunk, None, reverse=True, cached=False)

    async def discard_lines(self, fd: FileDiff, hunk: int, lines: Collection[int]) -> bool:
        return await self._apply_selection(fd, hunk, frozenset(lines), reverse=True, cached=False)

    # ------------------------------------------------------------------ commits

    async def commit(
        self,
        message: str | None,
        *,
        amend: bool = False,
        allow_empty: bool = False,
        signoff: bool = False,
    ) -> str:
        """Commit the index; returns the new commit's oid.

        The message goes through stdin (``-F -``; git's ``commit.cleanup`` applies).
        ``message=None`` is only valid with ``amend`` (keeps the message). Hooks run; their
        output is in the :class:`GitError` when they reject the commit.
        """
        args = ["commit"]
        stdin: bytes | None = None
        if message is None:
            if not amend:
                raise ValueError("a commit message is required")
            args.append("--no-edit")
        else:
            args += ["-F", "-"]
            stdin = message.encode("utf-8")
        if amend:
            args.append("--amend")
        if allow_empty:
            args.append("--allow-empty")
        if signoff:
            args.append("--signoff")
        await self.git(*args, input=stdin, write=True, timeout=NETWORK_TIMEOUT)
        out = await self.git("rev-parse", "HEAD")
        return out.text.strip()

    async def head_message(self) -> str | None:
        """Full message of HEAD (for amend), None before the first commit."""
        if await self._unborn():
            return None
        out = await self.git("log", "-1", "--format=%B", "HEAD")
        return out.text.rstrip("\n")

    async def blame(
        self,
        path: PathArg,
        *,
        contents: bytes | None = None,
        rev: str | None = None,
        lines: tuple[int, int] | None = None,
    ) -> list[BlameLine]:
        """Line-by-line blame. ``contents`` = the unsaved buffer (``--contents -``): lines
        that differ from ``rev`` / HEAD get the all-zero oid (``uncommitted``). Returns []
        when the file is not in ``rev`` / HEAD (new or untracked file). ``lines``: only
        these lines (0-based, first and last included; ``-L``) — much cheaper in long files.
        """
        args = ["blame", "--porcelain"]
        if contents is not None:
            args += ["--contents", "-"]
        if lines is not None:
            first, last = lines
            if first < 0 or last < first:
                raise ValueError(f"bad blame line range {lines}")
            args.append(f"-L{first + 1},{last + 1}")
        if rev:
            # blame reads everything after --end-of-options as revisions, the path too
            if rev.startswith("-"):
                raise GitError(["git", "blame", rev], 128, b"", b"invalid revision")
            args.append(rev)
        args += ["--", self.relpath(path)]
        try:
            out = await self.git(*args, input=contents)
        except GitError as e:
            if any(s in e.stderr for s in ("no such path", "no such ref", "does not have any")):
                return []
            raise
        return parse_blame_porcelain(out.stdout)

    async def log(
        self,
        path: PathArg | None = None,
        rev: str = "HEAD",
        limit: int = 100,
        skip: int = 0,
        *,
        follow: bool = False,
    ) -> list[Commit]:
        """Commits reachable from ``rev`` (newest first), optionally touching ``path``."""
        args = ["log", "-z", f"--format={LOG_FORMAT}", f"--max-count={limit}", f"--skip={skip}"]
        if follow and path is not None:
            args.append("--follow")
        args += [EOO, rev]
        if path is not None:
            args += ["--", self.relpath(path)]
        try:
            out = await self.git(*args)
        except GitError as e:
            if "does not have any commits" in e.stderr or "unknown revision" in e.stderr:
                return []
            raise
        return parse_log(out.stdout)

    async def log_stream(
        self,
        refs: Sequence[str] = (),
        filters: LogFilters | None = None,
        order: Literal["topo", "date"] = "topo",
        limit: int | None = None,
        *,
        portion: int = PORTION,
        skip: int = 0,
    ) -> AsyncGenerator[list[LogRow]]:
        """The history as portions of up to ``portion`` rows (newest first, every commit before
        its parents), read from **one** ``git log`` process while it runs. ``refs`` (or
        ``filters.refs``) are the starting points, none = ``--all``; ``filters`` narrow the
        list (:func:`~untitled3000.services.git.history.log_args`); ``order`` is
        ``--topo-order`` or ``--date-order``; ``limit`` stops after that many commits; ``skip``
        leaves out the first commits (continuing a list cut at ``limit``: the order is the same
        while no ref moved).

        Closing the iterator (``contextlib.aclosing``) or cancelling the consumer kills git.
        Errors raise :class:`GitError` (portions already yielded stay valid); an unborn
        branch gives no rows. Paths of ``filters`` may be absolute or repository-relative."""
        f = filters or LogFilters()
        if refs:
            f = dataclasses.replace(f, refs=tuple(refs))
        if f.paths:
            f = dataclasses.replace(f, paths=tuple(self._specs(f.paths)))
        query = log_args(f)
        args = ["log", "-z", f"--format={LOG_STREAM_FORMAT}", "--decorate=full"]
        args.append("--date-order" if order == "date" else "--topo-order")
        if skip > 0:
            args.append(f"--skip={skip}")
        if limit is not None:
            args.append(f"--max-count={limit}")
        args += query.args
        parser = LogParser()
        pending: list[LogRow] = []
        size = max(1, portion)
        try:
            async with contextlib.aclosing(self.runner.stream(args, cwd=self.root)) as chunks:
                async for chunk in chunks:
                    pending += parser.feed(chunk)
                    while len(pending) >= size:
                        yield pending[:size]
                        del pending[:size]
        except GitError as e:
            if "does not have any commits" in e.stderr or "ambiguous argument 'HEAD'" in e.stderr:
                return  # an unborn branch
            raise
        pending += parser.finish()
        while pending:
            yield pending[:size]
            del pending[:size]

    async def resolve_commit(self, text: str) -> str | None:
        """The full id of the commit ``text`` (a full or abbreviated hash, any revision)
        names; None when there is none or it is ambiguous."""
        text = text.strip()
        if not text:
            return None
        out = await self.git(
            "rev-parse", "--verify", "--quiet", EOO, f"{text}^{{commit}}", ok=(0, 1, 128)
        )
        if out.returncode != 0:
            return None
        oid = out.text.strip()
        return oid or None

    async def commit_message(self, oid: str) -> str:
        """The full message of a commit (subject and body, trailing newlines removed)."""
        out = await self.git("log", "-1", "--format=%B", EOO, oid)
        return out.text.rstrip("\n")

    async def refs(self) -> RefSnapshot:
        """Local branches, remote-tracking branches and tags with the commit they point at,
        plus where HEAD is."""
        listing, head, sym = await asyncio.gather(
            self.git(
                "for-each-ref", f"--format={REF_FORMAT}", "refs/heads", "refs/remotes", "refs/tags"
            ),
            self.git("rev-parse", "--verify", "--quiet", "HEAD", ok=(0, 1)),
            self.git("symbolic-ref", "--quiet", "HEAD", ok=(0, 1)),
        )
        head_oid = head.text.strip() or None if head.returncode == 0 else None
        branch: str | None = None
        if sym.returncode == 0:
            branch = sym.text.strip().removeprefix("refs/heads/") or None
        return RefSnapshot(
            tuple(parse_refs(listing.stdout)),
            head_oid,
            branch,
            detached=sym.returncode != 0 and head_oid is not None,
        )

    async def commit_files(self, oid: str) -> list[ChangedFile]:
        """Files a commit changed (``git show --name-status -z -M``): for a merge against its
        first parent, for a root commit everything is added. Renames carry the old path."""
        out = await self.git(
            "show",
            "--name-status",
            "-z",
            "-M",
            "--format=",
            "-m",
            "--first-parent",
            EOO,
            oid,
        )
        return parse_name_status(out.stdout)

    # ------------------------------------------------------------------ branches

    async def branches(self, *, remotes: bool = True) -> list[Branch]:
        """Local (then remote-tracking) branches with upstream / ahead-behind / last commit."""
        refs = ["refs/heads", "refs/remotes"] if remotes else ["refs/heads"]
        out = await self.git("for-each-ref", f"--format={BRANCH_FORMAT}", *refs)
        branches = parse_branches(out.stdout)
        if out.wsl_distro is None:
            return branches
        d = out.wsl_distro  # %(worktreepath) is a Linux path
        return [
            dataclasses.replace(b, worktree=host_path(d, b.worktree)) if b.worktree else b
            for b in branches
        ]

    async def checkout(self, name: str, *, detach: bool = False, track: bool = False) -> None:
        """Switch to a branch (``git switch``). ``track=True`` with a remote-tracking branch
        (``origin/feature``) creates the local branch following it; ``detach=True`` checks
        out a commit / tag."""
        args = ["switch"]
        if detach:
            args.append("--detach")
        elif track:
            args.append("--track")
        args += [EOO, name]
        await self.git(*args, write=True)

    async def create_branch(
        self, name: str, start: str | None = None, *, checkout: bool = True
    ) -> None:
        # ``-c`` takes the next word as its value; ``--end-of-options`` keeps a start point
        # (or a branch name) that begins with ``-`` from being read as an option
        args = ["switch", "-c", name, EOO] if checkout else ["branch", EOO, name]
        if start:
            args.append(start)
        await self.git(*args, write=True)

    async def delete_branch(self, name: str, *, force: bool = False) -> None:
        await self.git("branch", "-D" if force else "-d", EOO, name, write=True)

    # ------------------------------------------------------------------ commit actions

    async def checkout_commit(self, oid: str) -> None:
        """Check a commit out with a detached HEAD (``switch --detach``). A dirty tree that
        the switch would overwrite makes git refuse: :class:`GitError` with its message."""
        await self.checkout(oid, detach=True)

    async def create_tag(self, name: str, oid: str, message: str | None = None) -> None:
        """A tag ``name`` at commit ``oid``: light, or annotated with ``message``. The name is
        checked with ``git check-ref-format`` first (:class:`GitError` saying so)."""
        name = name.strip()
        argv = ["git", "check-ref-format", f"refs/tags/{name}"]
        if not name or name.startswith("-"):
            raise GitError(argv, 1, b"", f"'{name}' is not a valid tag name".encode())
        check = await self.git("check-ref-format", f"refs/tags/{name}", ok=(0, 1))
        if check.returncode != 0:
            raise GitError(argv, 1, b"", f"'{name}' is not a valid tag name".encode())
        if message is None or not message.strip():
            await self.git("tag", EOO, name, oid, write=True)
        else:
            await self.git(
                "tag", "-a", "-F", "-", EOO, name, oid, input=message.encode("utf-8"), write=True
            )

    async def is_merge_commit(self, oid: str) -> bool:
        out = await self.git("rev-list", "--parents", "-n", "1", EOO, oid)
        return len(out.text.split()) > 2

    async def cherry_pick(self, oid: str) -> PickResult:
        """Apply the change of commit ``oid`` on HEAD as a new commit (a merge commit: against
        its first parent, ``-m 1``). Conflicts are a result (``state == "conflict"``, the
        operation stays in progress for the conflict UI: continue / abort), not an error;
        a dirty tree git refuses, or an unknown commit, raises :class:`GitError`."""
        return await self._pick("cherry_pick", "cherry-pick", oid)

    async def revert(self, oid: str) -> PickResult:
        """A new commit that undoes commit ``oid`` (a merge: relative to its first parent,
        ``-m 1``). Conflicts and errors as :meth:`cherry_pick`."""
        return await self._pick("revert", "revert", oid)

    async def _pick(
        self, operation: Literal["cherry_pick", "revert"], verb: str, oid: str
    ) -> PickResult:
        merge = await self.is_merge_commit(oid)
        args = [verb, "--no-edit"]
        if merge:
            args += ["-m", "1"]
        args += [EOO, oid]
        out = await self.git(*args, write=True, ok=(0, 1))
        return await self._pick_result(operation, out, merge)

    async def _pick_result(
        self, operation: Literal["cherry_pick", "revert"], out: GitOutput, merge: bool
    ) -> PickResult:
        text = (out.stdout + out.stderr).decode("utf-8", "replace").strip()
        if out.returncode == 0:
            head = (await self.git("rev-parse", "HEAD")).text.strip()
            return PickResult(operation, "done", (), head, merge, text)
        state = await self.merge_state()
        if state.operation != operation:  # git stopped without starting the operation
            raise GitError(out.argv, out.returncode, out.stdout, out.stderr)
        return PickResult(operation, "conflict", state.conflicted, None, merge, text)

    async def continue_operation(self, operation: Literal["cherry_pick", "revert"]) -> PickResult:
        """``--continue`` of a cherry-pick / revert that stopped (after the conflicts were
        resolved and staged). Another conflict (a range) comes back as a conflict result."""
        verb = operation.replace("_", "-")
        out = await self.git(verb, "--continue", write=True, ok=(0, 1))
        return await self._pick_result(operation, out, False)

    async def abort_operation(self, operation: Literal["cherry_pick", "revert"]) -> None:
        """``--abort``: back to the state before the cherry-pick / revert began."""
        await self.git(operation.replace("_", "-"), "--abort", write=True)

    async def reset(self, oid: str, mode: Literal["soft", "mixed", "hard"]) -> None:
        """Move the current branch (or a detached HEAD) to ``oid``: ``soft`` keeps the index
        and the files, ``mixed`` resets the index, ``hard`` also the files (changes of tracked
        files are lost: the caller keeps a copy)."""
        if mode not in ("soft", "mixed", "hard"):
            raise ValueError(f"unknown reset mode {mode!r}")
        await self.git("reset", f"--{mode}", "-q", EOO, oid, write=True)

    async def untracked_in_the_way(self, oid: str) -> list[str]:
        """Untracked **and ignored** files of the working tree that a ``reset --hard`` /
        checkout of ``oid`` would overwrite: paths of ``oid``'s tree that are not in the index
        but exist on disk. Repository-relative, sorted."""
        tree, index = await asyncio.gather(
            self.git("ls-tree", "-r", "--name-only", "-z", EOO, oid),
            self.git("ls-files", "-z"),
        )
        split = lambda b: set(b.decode("utf-8", "surrogateescape").split("\0")) - {""}  # noqa: E731
        candidates = sorted(split(tree.stdout) - split(index.stdout))
        if not candidates:
            return []

        def exists() -> list[str]:
            return [p for p in candidates if os.path.lexists(self.abspath(p))]

        return await asyncio.to_thread(exists)

    async def files_changed_since(self, oid: str) -> list[ChangedFile]:
        """Files that differ between commit ``oid`` and the working tree (tracked files, the
        index's and the work tree's changes together; renames detected). ``A`` = in the tree
        but not in the commit, ``D`` = gone from the tree, ``R`` = ``old_path`` is the
        commit's."""
        out = await self.git("diff", "--name-status", "-z", "-M", "--no-ext-diff", EOO, oid)
        return parse_name_status(out.stdout)

    # ------------------------------------------------------------------ remotes

    async def remotes(self) -> list[Remote]:
        out = await self.git("remote", "-v")
        return parse_remotes(out.text)

    async def _default_remote(self, branch: str | None) -> str:
        if branch:
            out = await self.git("config", "--get", f"branch.{branch}.remote", ok=(0, 1))
            if out.text.strip():
                return out.text.strip()
        names = [r.name for r in await self.remotes()]
        if "origin" in names or not names:
            return "origin"
        return names[0]

    async def fetch(
        self,
        remote: str | None = None,
        *,
        prune: bool = True,
        all_remotes: bool = False,
        progress: ProgressCallback | None = None,
        timeout: float | None = NETWORK_TIMEOUT,
    ) -> str:
        """``git fetch`` (the default remote, ``remote`` or ``--all``); returns git's
        messages (non-progress stderr)."""
        args = ["fetch", "--progress"]
        if prune:
            args.append("--prune")
        if all_remotes:
            args.append("--all")
        elif remote:
            args += [EOO, remote]
        out = await self.git(*args, write=True, timeout=timeout, progress=progress or _ignore)
        return out.stderr.decode("utf-8", "replace")

    async def pull(
        self,
        *,
        rebase: bool | None = None,
        ff_only: bool = False,
        progress: ProgressCallback | None = None,
        timeout: float | None = NETWORK_TIMEOUT,
    ) -> str:
        """``git pull`` of the current branch's upstream. ``rebase=None`` follows git's config
        (``pull.rebase``); a merge commit keeps git's default message (no editor)."""
        args = ["pull", "--progress", "--no-edit"]
        if rebase is True:
            args.append("--rebase")
        elif rebase is False:
            args.append("--no-rebase")
        if ff_only:
            args.append("--ff-only")
        out = await self.git(*args, write=True, timeout=timeout, progress=progress or _ignore)
        return (out.stdout + out.stderr).decode("utf-8", "replace")

    async def push(
        self,
        remote: str | None = None,
        branch: str | None = None,
        *,
        set_upstream: bool = False,
        force_with_lease: bool = False,
        progress: ProgressCallback | None = None,
        timeout: float | None = NETWORK_TIMEOUT,
    ) -> PushResult:
        """``git push --porcelain``. Without ``remote``/``branch`` git's defaults apply
        (``push.default``); with ``branch`` only, the remote is the branch's configured
        remote, else ``origin`` (else the first remote). A rejected ref raises GitError."""
        args = ["push", "--progress", "--porcelain"]
        if set_upstream:
            args.append("--set-upstream")
        if force_with_lease:
            args.append("--force-with-lease")
        if branch and not remote:
            remote = await self._default_remote(branch)
        if remote:
            args += [EOO, remote]
            if branch:
                args.append(branch)
        out = await self.git(*args, write=True, timeout=timeout, progress=progress or _ignore)
        return parse_push_porcelain(out.stdout, out.stderr.decode("utf-8", "replace"))

    # ------------------------------------------------------------------ operations

    async def merge_state(self) -> MergeState:
        """Operation in progress (merge / rebase / am / cherry-pick / revert / bisect) and the
        conflicted paths (also after a conflicting ``stash pop``)."""
        state = await asyncio.to_thread(_read_operation, self.git_dir)
        out = await self.git("ls-files", "-u", "-z")
        conflicted: dict[str, None] = {}
        for rec in out.stdout.split(b"\0"):
            if b"\t" in rec:
                conflicted[rec.split(b"\t", 1)[1].decode("utf-8", "surrogateescape")] = None
        op, head_name, onto, step, total = state
        return MergeState(op, tuple(conflicted), head_name, onto, step, total)


def _ignore(_p: object) -> None:
    return None


#: pathspecs on one command line, in characters: Windows limits the whole command line to
#: 32 767, and staging a whole section of thousands of files exceeded it (nothing happened)
ARGV_BUDGET = 8000


def _pathspec_args(specs: Sequence[str]) -> tuple[list[str], bytes | None]:
    """``["--", *specs]``, or past :data:`ARGV_BUDGET` the arguments that make git read
    them NUL-separated from stdin (``--pathspec-from-file``, git 2.25+) and that stdin."""
    if sum(len(s) + 3 for s in specs) <= ARGV_BUDGET:
        return ["--", *specs], None
    data = b"\0".join(s.encode("utf-8", "surrogateescape") for s in specs)
    return ["--pathspec-from-file=-", "--pathspec-file-nul"], data


def _chunks(specs: Sequence[str]) -> Iterator[list[str]]:
    """``specs`` in batches that fit :data:`ARGV_BUDGET` (for commands that cannot read
    pathspecs from stdin)."""
    chunk: list[str] = []
    size = 0
    for s in specs:
        if chunk and size + len(s) + 3 > ARGV_BUDGET:
            yield chunk
            chunk, size = [], 0
        chunk.append(s)
        size += len(s) + 3
    if chunk:
        yield chunk


def _relative_to(path: str, base: str) -> str | None:
    """``path`` relative to ``base`` (case-insensitive on Windows); "" if equal; else None."""
    p, b = os.path.normcase(path), os.path.normcase(base).rstrip("\\/")
    if p == b:
        return ""
    prefix = b + os.sep
    if p.startswith(prefix):
        return path[len(prefix) :]
    return None


def _has_tracked_below(rel: str, tracked: set[str]) -> bool:
    prefix = rel.rstrip("/") + "/"
    return any(t.startswith(prefix) for t in tracked)


def _read_text(p: Path) -> str | None:
    try:
        return p.read_text("utf-8", "replace").strip()
    except OSError:
        return None


def _read_int(p: Path) -> int | None:
    t = _read_text(p)
    return int(t) if t and t.isdigit() else None


def _read_operation(
    git_dir: Path,
) -> tuple[OperationKind | None, str | None, str | None, int | None, int | None]:
    rm, ra = git_dir / "rebase-merge", git_dir / "rebase-apply"
    if rm.is_dir():
        return (
            "rebase",
            _read_text(rm / "head-name"),
            _read_text(rm / "onto"),
            _read_int(rm / "msgnum"),
            _read_int(rm / "end"),
        )
    if ra.is_dir():
        op: OperationKind = "am" if (ra / "applying").exists() else "rebase"
        return (
            op,
            _read_text(ra / "head-name"),
            _read_text(ra / "onto"),
            _read_int(ra / "next"),
            _read_int(ra / "last"),
        )
    if (git_dir / "MERGE_HEAD").exists():
        return "merge", None, None, None, None
    if (git_dir / "CHERRY_PICK_HEAD").exists():
        return "cherry_pick", None, None, None, None
    if (git_dir / "REVERT_HEAD").exists():
        return "revert", None, None, None, None
    if (git_dir / "BISECT_LOG").exists():
        return "bisect", None, None, None, None
    return None, None, None, None, None
