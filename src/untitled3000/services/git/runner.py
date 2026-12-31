r"""The one place that starts git processes (see ``docs/dev/git.md``).

Every command goes through :meth:`GitRunner.run`:

* argv = ``git --no-pager -c core.quotepath=false -c color.ui=false
  -c i18n.logOutputEncoding=UTF-8 <args>`` — raw UTF-8 paths, no colours, UTF-8 log output;
* environment: the editor's, minus variables that would redirect git to another repository
  (``GIT_DIR``, ``GIT_WORK_TREE``, ``GIT_INDEX_FILE`` …), plus ``GIT_TERMINAL_PROMPT=0`` (a
  credential prompt fails instead of hanging; Git Credential Manager's own windows still
  work), ``LC_ALL=C`` / ``LANGUAGE=C`` (messages we can recognise), ``GIT_EDITOR=:`` (git
  never waits for an editor: merge commits from ``pull`` keep their default message),
  ``GIT_PAGER=cat``; read-only commands also get ``GIT_OPTIONAL_LOCKS=0`` so ``status`` /
  ``diff`` never take ``index.lock`` while the user runs git in a terminal;
* processes come from :mod:`untitled3000.services.process` (no console window, job object,
  whole tree killed on timeout / cancellation);
* write commands that fail because another git holds a lock (``index.lock``,
  ``HEAD.lock`` …) are retried a few times;
* everything is recorded in the :class:`~untitled3000.services.git.commandlog.CommandLog`;
* repositories inside WSL (``\\wsl.localhost\<distro>\…``) use the distribution's own git
  through ``wsl.exe`` (setting ``git.wsl_mode``; see :class:`GitRunner`);
* in a folder that is not trusted (``trust``, :mod:`untitled3000.core.trust`) every command
  runs with the overrides of :mod:`untitled3000.core.git_safety`: the repository's own
  configuration and hooks never start a program.

Runs on the AsyncRuntime loop (any asyncio loop that supports subprocesses).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import time
from collections.abc import AsyncGenerator, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass

from untitled3000.core import bundled, programs
from untitled3000.core.git_safety import (
    LIST_ARGS,
    LIST_LOCAL_ARGS,
    ConfigEntry,
    config_env,
    parse_config_list,
    untrusted_args,
    untrusted_env,
    untrusted_overrides,
)
from untitled3000.core.paths import wsl_parts
from untitled3000.core.wsl import (
    WSL_EXE_ENV,
    WslMode,
    git_share_env,
    git_trust_env,
    wsl_command,
)
from untitled3000.services import process
from untitled3000.services import wsl as wsl_service
from untitled3000.services.cli import (
    CliExit,
    CliNotFound,
    CliResult,
    CliRunner,
    CliStartError,
    CliTimeout,
    Communicate,
    Launch,
    feed,
    wsl_failure,
)
from untitled3000.services.git.commandlog import BASE_ARGS, CommandLog
from untitled3000.services.git.errors import GitError, GitNotFound, GitTimeout

log = logging.getLogger(__name__)

DEFAULT_TIMEOUT = 120.0  # s, local commands (status on a huge repo can be slow when cold)
NETWORK_TIMEOUT = 900.0  # s, fetch / pull / push / commit (hooks, signing prompts)
LOCK_RETRIES = (0.1, 0.25, 0.5)  # s between attempts when another git holds a lock
CONFIG_TTL = 2.0  # s an untrusted repository's configuration listing is reused
FALLBACK_RETRY_S = 60.0  # s before git inside WSL is tried again after WSL itself failed

# Variables that point git at a different repository / index: a hook or a terminal could
# have left them in our environment.
_REPO_ENV = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_PREFIX",
    "GIT_NAMESPACE",
    "GIT_CEILING_DIRECTORIES",
    "GIT_DISCOVERY_ACROSS_FILESYSTEM",
)
_LOCK_RE = re.compile(r"Unable to create '[^']*\.lock': File exists")


@dataclass(frozen=True, slots=True)
class GitOutput:
    argv: tuple[str, ...]
    returncode: int
    stdout: bytes
    stderr: bytes
    duration: float  # seconds
    # ran inside this WSL distribution: absolute paths in the output are Linux paths
    # (translate them with core.wsl.host_path)
    wsl_distro: str | None = None
    # more than ``max_output`` bytes came: ``stdout`` holds the first ones and git was
    # stopped (``returncode`` 0 says nothing then)
    cut: bool = False

    @property
    def text(self) -> str:
        """stdout decoded as UTF-8 (invalid bytes replaced)."""
        return self.stdout.decode("utf-8", "replace")


@dataclass(frozen=True, slots=True)
class Progress:
    """One progress update of fetch / pull / push (parsed from git's stderr)."""

    phase: str  # "Receiving objects", "Resolving deltas", "Counting objects" …
    percent: int | None  # None for phases that only count ("Enumerating objects: 12")
    current: int | None
    total: int | None
    remote: bool  # reported by the server ("remote: …")
    done: bool  # the phase finished (", done.")
    line: str


type ProgressCallback = Callable[[Progress], None]

_PROGRESS_RE = re.compile(
    r"^(?P<remote>remote: )?(?P<phase>[A-Z][A-Za-z ]*?):\s+"
    r"(?:(?P<pct>\d{1,3})% \((?P<cur>\d+)/(?P<tot>\d+)\)|(?P<count>\d+)(?=,|\s*$))"
)


def parse_progress(line: str) -> Progress | None:
    """``"Receiving objects:  45% (450/1000), 1.2 MiB | 2 MiB/s"`` → :class:`Progress`."""
    m = _PROGRESS_RE.match(line.strip())
    if m is None:
        return None
    done = line.rstrip().endswith("done.")
    if m.group("pct") is not None:
        return Progress(
            m.group("phase"),
            int(m.group("pct")),
            int(m.group("cur")),
            int(m.group("tot")),
            m.group("remote") is not None,
            done,
            line.strip(),
        )
    return Progress(
        m.group("phase"),
        None,
        int(m.group("count")),
        None,
        m.group("remote") is not None,
        done,
        line.strip(),
    )


_GIT_ENV = {
    "GIT_TERMINAL_PROMPT": "0",
    "LC_ALL": "C",
    "LANGUAGE": "C",
    "GIT_PAGER": "cat",
    "PAGER": "cat",
    "GIT_EDITOR": ":",
    "GIT_MERGE_AUTOEDIT": "no",
}


def _base_env(write: bool, extra: Mapping[str, str]) -> dict[str, str]:
    env = dict(os.environ)
    for k in _REPO_ENV:
        env.pop(k, None)
    env.update(_GIT_ENV)
    if write:
        env.pop("GIT_OPTIONAL_LOCKS", None)
    else:
        env["GIT_OPTIONAL_LOCKS"] = "0"
    env.update(extra)
    return env


def wsl_git_env(write: bool, extra: Mapping[str, str]) -> tuple[dict[str, str], list[str]]:
    """``(variables, names to unset)`` for git inside WSL: the same as :func:`_base_env`
    minus the Windows environment (it does not cross into Linux anyway). ``LC_ALL`` is
    ``C.UTF-8`` there: English messages like ``C``, but hooks and tools see UTF-8."""
    env = {**_GIT_ENV, "LC_ALL": "C.UTF-8"}
    unset: list[str] = list(_REPO_ENV)
    if write:
        unset.append("GIT_OPTIONAL_LOCKS")
    else:
        env["GIT_OPTIONAL_LOCKS"] = "0"
    env.update(extra)
    return env, unset


type NoticeCallback = Callable[[str], None]
#: ``trust(cwd)`` -> the trusted folder that contains ``cwd``, None = not trusted.
type TrustCallback = Callable[[str], str | None]
type Safety = tuple[list[tuple[str, str]], dict[str, str]]


@dataclass(slots=True, eq=False)
class _Listing:
    """A configuration listing under way and how many callers wait for it."""

    task: asyncio.Task[list[ConfigEntry] | None]
    waiting: int = 0
    forgotten: bool = False  # the trust changed meanwhile: its answer is not kept


class GitRunner:
    r"""Runs git commands for every repository of the app (one instance is enough).

    ``git`` is the ``git.path`` setting (empty / None = look it up on PATH, then use the
    MinGit bundled with an installed Windows build — :mod:`untitled3000.core.bundled`;
    a configured ``git.path`` that does not exist is an error, never a fallback). ``env`` adds
    variables to every command (tests isolate the user's global config with it).

    WSL (``docs/dev/git.md``, "WSL transport"): with ``wsl_mode="inside"`` (setting
    ``git.wsl_mode``) a command whose cwd is under ``\\wsl.localhost\<distro>\`` runs the
    distribution's own git through ``wsl.exe`` (:func:`~untitled3000.core.wsl.wsl_command`);
    ``wsl_env`` holds the variables passed to it (``env`` has Windows values and is not
    passed). When git is missing in the distribution or ``wsl.exe`` fails, that distribution
    falls back to Git for Windows over the file share, announced once through
    ``on_notice`` (called on the loop thread) and the log. A fallback caused by a failure
    of WSL itself while a command ran (the service did not answer, e.g. after the computer
    slept) is tried again after :data:`FALLBACK_RETRY_S` seconds; a distribution without
    a usable git stays on Git for Windows. ``wsl`` replaces the shared probe cache (tests).

    Trust (``trust``, called on the loop thread with a command's cwd): a command in a folder
    that is not trusted lists the repository's configuration first (``git config --list
    --show-scope``, reused for :data:`CONFIG_TTL` seconds) and runs with the overrides and
    flags of :mod:`untitled3000.core.git_safety`. ``trust`` None = every folder is trusted.
    The trusted folder is also what Git for Windows is told to trust on a WSL path
    (``safe.directory``, :func:`~untitled3000.core.wsl.git_trust_env`).
    """

    def __init__(
        self,
        git: str | None = None,
        *,
        log_size: int = 200,
        env: Mapping[str, str] | None = None,
        wsl_mode: WslMode = "inside",
        wsl_env: Mapping[str, str] | None = None,
        wsl: wsl_service.WslPrograms | None = None,
        on_notice: NoticeCallback | None = None,
        trust: TrustCallback | None = None,
    ) -> None:
        self._setting = (git or "").strip()
        self._exe: str | None = None
        self._extra_env = dict(env or {})
        self.log = CommandLog(log_size)
        self._cli = CliRunner(self.log)
        self._version: tuple[int, ...] | None = None
        self.wsl_mode: WslMode = wsl_mode
        self._wsl_env = dict(wsl_env or {})
        self.wsl = wsl if wsl is not None else wsl_service.PROGRAMS
        self._fallback: dict[str, str] = {}  # distro (casefolded) → why Windows git is used
        self._retry_at: dict[str, float] = {}  # distro → time.monotonic() of the next try
        self._noticed: set[str] = set()  # distros whose fallback was announced
        self.on_notice = on_notice
        self.trust = trust
        # cwd key -> (time.monotonic(), entries or None) of an untrusted repository
        self._configs: dict[str, tuple[float, list[ConfigEntry] | None]] = {}
        self._listings: dict[str, _Listing] = {}  # cwd key -> the one under way

    def forget_trust(self) -> None:
        """A folder was trusted or no longer is: list configurations again."""
        self._configs.clear()
        for listing in self._listings.values():
            listing.forgotten = True
        self._listings.clear()  # one under way is not for the callers that come now

    def trusted_root(self, cwd: str | os.PathLike[str] | None) -> str | None:
        """The trusted folder of a command in ``cwd`` (no ``trust``: ``cwd`` itself);
        None = not trusted."""
        if cwd is None:
            return None
        if self.trust is None:
            return os.fspath(cwd)
        return self.trust(os.fspath(cwd))

    def set_git_path(self, git: str | None) -> None:
        """Change the executable (``git.path`` setting changed)."""
        self._setting = (git or "").strip()
        self._exe = None
        self._version = None

    def set_wsl_mode(self, mode: WslMode) -> None:
        """``git.wsl_mode`` changed: distributions are probed again on their next command."""
        if mode != self.wsl_mode:
            self.wsl_mode = mode
            self._fallback.clear()
            self._retry_at.clear()
            self._noticed.clear()
            self.wsl.forget()

    # ------------------------------------------------------------------ WSL

    async def wsl_target(self, cwd: str | os.PathLike[str] | None) -> tuple[str, str] | None:
        """``(distro, linux_cwd)`` when a command in ``cwd`` runs inside WSL, else None (not
        a WSL path, ``wsl_mode="windows"``, or the distribution fell back to Git for
        Windows). The first call per distribution probes ``git --version`` there (cached)."""
        if cwd is None or self.wsl_mode != "inside":
            return None
        parts = wsl_parts(os.fspath(cwd))
        if parts is None:
            return None
        distro, linux_cwd = parts
        key = distro.casefold()
        if key in self._fallback:
            retry_at = self._retry_at.get(key)
            if retry_at is None or time.monotonic() < retry_at:
                return None
            del self._fallback[key], self._retry_at[key]  # WSL may be back: try it again
        res = await self.wsl.probe(distro, "git", env=self._wsl_env)
        if not res.ok:
            self._fall_back(distro, res.detail)
            return None
        return distro, linux_cwd

    def fallback_reason(self, distro: str) -> str | None:
        """Why ``distro`` uses Git for Windows (None: it does not, or was not tried yet)."""
        return self._fallback.get(distro.casefold())

    def _fall_back(self, distro: str, reason: str, *, retry: bool = False) -> None:
        """``retry``: the failure may pass (WSL itself failed) — the distribution's git is
        tried again after :data:`FALLBACK_RETRY_S` seconds."""
        key = distro.casefold()
        if key in self._fallback:
            return
        self._fallback[key] = reason
        if retry:
            self._retry_at[key] = time.monotonic() + FALLBACK_RETRY_S
        if key in self._noticed:  # announced before: a WSL that stays down is not news
            log.debug("git inside WSL (%s) is still not usable: %s", distro, reason)
            return
        self._noticed.add(key)
        msg = (
            f"git inside WSL ({distro}) is not usable: {reason} — using Git for Windows "
            "over \\\\wsl.localhost instead (slower; setting git.wsl_mode)"
        )
        log.warning("%s", msg)
        if self.on_notice is not None:
            try:
                self.on_notice(msg)
            except Exception:
                log.exception("git notice callback failed")

    def executable(self) -> str:
        """Absolute path of the git executable. Raises :class:`GitNotFound`."""
        if self._exe is not None:
            return self._exe
        found: str | None
        if self._setting:
            candidate = os.path.expandvars(os.path.expanduser(self._setting))
            found = programs.which(candidate)  # never the current folder
            searched = f"git.path = {self._setting!r}"
        else:
            found = programs.which("git")
            searched = "PATH"
            if not found:  # an installed Windows build ships MinGit (core.bundled)
                shipped = bundled.program("git")
                if shipped is not None:
                    found = shipped[0]
                    log.info("git: using the bundled %s", found)
        if not found:
            raise GitNotFound(searched)
        self._exe = found
        return found

    async def version(self) -> tuple[int, ...]:
        """``(2, 55, 0)`` of Git for Windows — cached."""
        if self._version is None:
            out = await self.run(["version"], cwd=None)
            m = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", out.text)
            self._version = tuple(int(g) for g in m.groups() if g is not None) if m else (0,)
        return self._version

    async def run(
        self,
        args: Sequence[str],
        *,
        cwd: str | os.PathLike[str] | None,
        input: bytes | None = None,
        write: bool = False,
        timeout: float | None = DEFAULT_TIMEOUT,
        ok: Iterable[int] = (0,),
        env: Mapping[str, str] | None = None,
        progress: ProgressCallback | None = None,
        own: bool = False,
        max_output: int | None = None,
    ) -> GitOutput:
        """Run ``git <args>`` in ``cwd`` and return its output.

        ``own``: ``cwd`` is a folder of the editor's own (its plugins folder, where it
        clones plugins itself) — trusted whatever the list of trusted folders says.

        Raises :class:`GitError` when the exit code is not in ``ok``, :class:`GitTimeout`
        after ``timeout`` seconds (None = no limit), :class:`GitNotFound`. Cancelling the
        awaiting task kills the process tree. With ``progress``, git's ``--progress`` output
        on stderr is parsed and reported (the caller adds ``--progress`` to ``args``);
        the returned / raised stderr then holds the non-progress lines only.

        ``max_output`` (not with ``progress``): once more than that many bytes of stdout
        came, git is stopped and the first ones are returned (``GitOutput.cut``).

        ``env`` reaches git inside WSL too. Path arguments should be repository-relative
        (they mean the same on both sides); ``GitOutput.wsl_distro`` tells the caller that
        absolute paths in the output are Linux paths
        (:func:`~untitled3000.core.wsl.host_path`).
        """
        ok_codes = frozenset(ok)
        delays = list(LOCK_RETRIES) if write else []
        safety: Safety | None = None
        if (
            not own
            and cwd is not None
            and self.trust is not None
            and self.trusted_root(cwd) is None
        ):
            entries = await self.config_of(cwd)
            safety = (untrusted_overrides(entries), untrusted_env(entries, os.environ))
            args = untrusted_args(args)
        while True:
            out = await self._run_once(
                args, cwd, input, write, timeout, env, progress, safety, max_output
            )
            if out.cut or out.returncode in ok_codes:
                return out
            if delays and _LOCK_RE.search(out.stderr.decode("utf-8", "replace")):
                await asyncio.sleep(delays.pop(0))
                continue
            raise GitError(out.argv, out.returncode, out.stdout, out.stderr)

    async def stream(
        self,
        args: Sequence[str],
        *,
        cwd: str | os.PathLike[str] | None,
        env: Mapping[str, str] | None = None,
    ) -> AsyncGenerator[bytes]:
        """Run the read-only ``git <args>`` and yield its stdout in chunks while it runs
        (``git log`` of a long history). The same argv, environment, WSL transport, trust
        rules and command-log entry as :meth:`run`. A non-zero exit at the end raises
        :class:`GitError` (what was yielded before stays valid). Closing the iterator
        (use ``contextlib.aclosing``) or cancelling the consumer kills git and its children.
        No timeout: the consumer sets the pace."""
        safety: Safety | None = None
        if cwd is not None and self.trust is not None and self.trusted_root(cwd) is None:
            entries = await self.config_of(cwd)
            safety = (untrusted_overrides(entries), untrusted_env(entries, os.environ))
            args = untrusted_args(args)
        while True:
            launch, shown, distro = await self._prepare(args, cwd, False, env, safety)
            yielded = False
            try:
                async with contextlib.aclosing(self._cli.stream(launch)) as chunks:
                    async for chunk in chunks:
                        yielded = True
                        yield chunk
            except CliNotFound as e:
                if distro is not None:  # wsl.exe vanished: nothing ran
                    self._fall_back(distro, f"wsl.exe failed: {e.cause}")
                    continue
                if not os.path.isfile(launch.argv[0]):
                    self._exe = None
                    raise GitNotFound(launch.argv[0]) from e.cause
                raise GitError(shown, -1, b"", str(e.cause).encode()) from e.cause
            except CliStartError as e:
                raise GitError(shown, -1, b"", str(e.cause).encode()) from e.cause
            except CliExit as e:
                if distro is not None and not yielded:
                    res = CliResult(e.returncode, b"", e.stderr, 0.0)
                    if (reason := wsl_failure(res)) is not None:
                        self._fall_back(distro, reason, retry=True)
                        continue  # git never started inside WSL: Git for Windows instead
                raise GitError(shown, e.returncode, b"", e.stderr) from None
            return

    async def config_of(self, cwd: str | os.PathLike[str]) -> list[ConfigEntry] | None:
        """The configuration entries seen in ``cwd`` (an untrusted folder), listed with the
        fixed overrides in force; None = could not be listed. Reused for a moment; callers
        that ask while it is being listed share that listing (it is stopped when the last
        of them is cancelled)."""
        key = os.path.normcase(os.fspath(cwd))
        hit = self._configs.get(key)
        if hit is not None and time.monotonic() - hit[0] < CONFIG_TTL:
            return hit[1]
        loop = asyncio.get_running_loop()
        cur = self._listings.get(key)
        if cur is None or cur.task.done() or cur.task.get_loop() is not loop:
            cur = _Listing(loop.create_task(self._list_config(cwd)))
            self._listings[key] = cur
        cur.waiting += 1
        try:
            entries = await asyncio.shield(cur.task)
        finally:
            cur.waiting -= 1
            if cur.waiting == 0:
                if self._listings.get(key) is cur:
                    del self._listings[key]
                if not cur.task.done():  # this caller, the last one, is being cancelled
                    cur.task.cancel()
                    await asyncio.wait([cur.task])  # its git is gone when this returns
        if not cur.forgotten:
            self._configs[key] = (time.monotonic(), entries)
        return entries

    async def _list_config(self, cwd: str | os.PathLike[str]) -> list[ConfigEntry] | None:
        safety: Safety = (untrusted_overrides(None), untrusted_env(None, os.environ))
        entries: list[ConfigEntry] | None = None
        try:
            out = await self._run_once(
                LIST_ARGS, cwd, None, False, DEFAULT_TIMEOUT, None, None, safety
            )
            if out.returncode == 0:
                entries = parse_config_list(out.stdout)
            elif out.returncode == 129:  # git < 2.26: no --show-scope
                out = await self._run_once(
                    LIST_LOCAL_ARGS, cwd, None, False, DEFAULT_TIMEOUT, None, None, safety
                )
                if out.returncode in (0, 1):  # 1: no entries
                    entries = parse_config_list(out.stdout, scope="local")
        except GitError, GitTimeout:
            log.warning("git: listing the configuration in %s failed", cwd, exc_info=True)
        return entries

    async def _prepare(
        self,
        args: Sequence[str],
        cwd: str | os.PathLike[str] | None,
        write: bool,
        env: Mapping[str, str] | None,
        safety: Safety | None,
    ) -> tuple[Launch, tuple[str, ...], str | None]:
        """``(launch, argv as shown in errors, WSL distribution or None)`` of one command."""
        cwd_s = os.fspath(cwd) if cwd is not None else os.getcwd()
        target = await self.wsl_target(cwd)
        wsl_exe = self.wsl.exe() if target is not None else None
        if target is not None and wsl_exe is not None:
            distro, linux_cwd = target
            shown: tuple[str, ...] = ("git", *BASE_ARGS, *args)
            inner, unset = wsl_git_env(write, {**self._wsl_env, **(env or {})})
            if safety is not None:
                inner.update(config_env(safety[0], inner))
                inner.update(safety[1])
            argv = wsl_command(wsl_exe, distro, linux_cwd, shown, env=inner, unset=unset)
            launch = Launch(
                argv,
                None,  # the Windows cwd does not matter (--cd /)
                {**os.environ, **WSL_EXE_ENV},
                cwd_s,
                display=("git", *args),
                wsl=(distro, linux_cwd),
            )
            return launch, shown, distro
        argv = (self.executable(), *BASE_ARGS, *args)
        full_env = _base_env(write, {**self._extra_env, **(env or {})})
        # WSL repos: "dubious ownership" - Git for Windows trusts the trusted folder
        full_env.update(git_trust_env(cwd_s, full_env, root=self.trusted_root(cwd)))
        full_env.update(git_share_env(cwd_s, full_env))  # no mode changes over the share
        if safety is not None:
            full_env.update(config_env(safety[0], full_env))
            full_env.update(safety[1])
        return Launch(argv, cwd_s, full_env, cwd_s), tuple(argv), None

    async def _run_once(
        self,
        args: Sequence[str],
        cwd: str | os.PathLike[str] | None,
        input: bytes | None,
        write: bool,
        timeout: float | None,
        env: Mapping[str, str] | None,
        progress: ProgressCallback | None,
        safety: Safety | None = None,
        max_output: int | None = None,
    ) -> GitOutput:
        launch, shown, distro = await self._prepare(args, cwd, write, env, safety)
        communicate = _progress_communicate(progress) if progress is not None else None

        try:
            res = await self._cli.run(
                launch,
                input=input,
                write=write,
                timeout=timeout,
                max_output=None if progress is not None else max_output,
                communicate=communicate,
            )
        except CliTimeout:
            raise GitTimeout(shown, timeout or 0.0) from None
        except CliNotFound as e:
            if distro is not None:  # wsl.exe vanished: nothing ran
                self._fall_back(distro, f"wsl.exe failed: {e.cause}")
                return await self._run_once(
                    args, cwd, input, write, timeout, env, progress, safety, max_output
                )
            if not os.path.isfile(launch.argv[0]):
                self._exe = None
                raise GitNotFound(launch.argv[0]) from e.cause
            raise GitError(shown, -1, b"", str(e.cause).encode()) from e.cause
        except CliStartError as e:
            raise GitError(shown, -1, b"", str(e.cause).encode()) from e.cause
        if distro is not None and (reason := wsl_failure(res)) is not None:
            # WSL itself failed (distribution unregistered, service broken …): git never
            # started, so running the command with Git for Windows instead is safe.
            self._fall_back(distro, reason, retry=True)
            return await self._run_once(
                args, cwd, input, write, timeout, env, progress, safety, max_output
            )
        return GitOutput(
            shown, res.returncode, res.stdout, res.stderr, res.duration, distro, res.cut
        )


def _progress_communicate(progress: ProgressCallback) -> Communicate:
    async def communicate(proc: process.Process, data: bytes | None) -> tuple[bytes, bytes, bool]:
        out, err = await _communicate_progress(proc, data, progress)
        return out, err, False

    return communicate


async def _communicate_progress(
    proc: process.Process, input: bytes | None, progress: ProgressCallback
) -> tuple[bytes, bytes]:
    """Like ``communicate`` but parses stderr incrementally (``\\r`` / ``\\n`` separated)."""
    assert proc.stdout is not None and proc.stderr is not None
    stdout, stderr = proc.stdout, proc.stderr

    async def read_err() -> bytes:
        messages: list[str] = []
        pending = b""
        while True:
            chunk = await stderr.read(4096)
            if not chunk:
                break
            pending += chunk
            parts = re.split(rb"\r\n|\r|\n", pending)
            pending = parts.pop()
            for raw in parts:
                _handle_err_line(raw, messages, progress)
        if pending:
            _handle_err_line(pending, messages, progress)
        return "".join(f"{m}\n" for m in messages).encode()

    _, out, err = await asyncio.gather(feed(proc, input), stdout.read(), read_err())
    await proc.wait()
    return out, err


def _handle_err_line(raw: bytes, messages: list[str], progress: ProgressCallback) -> None:
    line = raw.decode("utf-8", "replace")
    if not line.strip():
        return
    p = parse_progress(line)
    if p is None:
        messages.append(line.rstrip())
        return
    try:
        progress(p)
    except Exception:  # a broken UI callback must not break the fetch
        log.exception("git progress callback failed")
