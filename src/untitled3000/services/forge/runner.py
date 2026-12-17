"""The one place that starts ``gh`` / ``glab`` processes (see ``docs/dev/forge.md``).

* The executable is the ``forge.gh_path`` / ``forge.glab_path`` setting (empty = PATH), or
  an explicit ``argv`` prefix (tests: ``[sys.executable, fake.py, state.json]``).
* Processes come from :mod:`untitled3000.services.process`: no console window
  (``CREATE_NO_WINDOW``), job object, whole tree killed on timeout / cancellation.
* Never interactive: ``GH_PROMPT_DISABLED=1`` / ``NO_PROMPT=1`` (+ ``GLAB_NO_PROMPT``),
  pagers off, no colours, no update notifiers, ``GH_REPO`` / ``GITLAB_REPO`` removed (we
  always name the repository / host explicitly).
* Request bodies (REST JSON, GraphQL query + variables) go through **stdin**
  (``api … --input -``): no quoting problems on Windows, no command line length limit.
* Authentication is the CLI's own (keyring / config file); we never read, store or print
  a token.
* Every call is recorded in a :class:`~untitled3000.services.git.commandlog.CommandLog`
  (pass the git runner's ``log`` to get one combined "Show Git Commands" list); records
  carry ``display = ("gh", "api", …)``.
* Failures become typed errors (:func:`~untitled3000.services.forge.errors.map_error`).
* Repositories inside WSL may use the distribution's own CLI (``forge.<tool>_wsl_mode``,
  :meth:`ForgeCli.at`), started like the git runner starts git there.

Runs on the AsyncRuntime loop (any asyncio loop that supports subprocesses).
"""

from __future__ import annotations

import copy
import json
import logging
import os
import re
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, cast

from untitled3000.core import programs
from untitled3000.core.git_safety import (
    ConfigEntry,
    config_env,
    untrusted_env,
    untrusted_overrides,
)
from untitled3000.core.paths import wsl_parts
from untitled3000.core.wsl import (
    WSL_EXE_ENV,
    WslMode,
    wsl_command,
)
from untitled3000.services import wsl as wsl_service
from untitled3000.services.cli import (
    CliNotFound,
    CliRunner,
    CliStartError,
    CliTimeout,
    Launch,
    wsl_failure,
)
from untitled3000.services.forge.errors import (
    ForgeError,
    ForgeTimeout,
    ForgeToolNotFound,
    map_error,
    parse_json_values,
)
from untitled3000.services.forge.models import AuthStatus
from untitled3000.services.git.commandlog import CommandLog
from untitled3000.services.wsl import WslPrograms

log = logging.getLogger(__name__)

type Tool = Literal["gh", "glab"]

API_TIMEOUT = 60.0  # s, one API call
NETWORK_TIMEOUT = 600.0  # s, checkout (fetch) and other long operations

_COMMON_ENV = {
    "PAGER": "cat",
    "NO_COLOR": "1",
    "CLICOLOR": "0",
    "TERM": "dumb",
}
_TOOL_ENV: dict[str, dict[str, str]] = {
    "gh": {
        "GH_PROMPT_DISABLED": "1",
        "GH_NO_UPDATE_NOTIFIER": "1",
        "GH_NO_EXTENSION_UPDATE_NOTIFIER": "1",
        "GH_SPINNER_DISABLED": "1",
        "GH_PAGER": "cat",
    },
    "glab": {
        "NO_PROMPT": "1",
        "GLAB_NO_PROMPT": "1",
        "GLAB_CHECK_UPDATE": "false",
        "GLAB_SEND_TELEMETRY": "false",
        "GLAB_PAGER": "cat",
    },
}
_DROP_ENV = ("GH_REPO", "GITLAB_REPO", "GH_FORCE_TTY", "FORCE_HYPERLINKS")


@dataclass(frozen=True, slots=True)
class CliOutput:
    argv: tuple[str, ...]
    returncode: int
    stdout: bytes
    stderr: bytes
    duration: float

    @property
    def text(self) -> str:
        return self.stdout.decode("utf-8", "replace")

    def json(self) -> Any:
        """stdout as JSON (None when empty); several values (pages) → a list of them."""
        values = parse_json_values(self.text)
        if not values:
            return None
        return values[0] if len(values) == 1 else values


@dataclass(frozen=True, slots=True)
class ApiResponse:
    """The answer of :meth:`ForgeCli.api_conditional`."""

    status: int  # 200 …, 304 = not modified (``data`` is None then)
    headers: Mapping[str, str]  # lower-case names
    data: Any

    @property
    def not_modified(self) -> bool:
        return self.status == 304

    @property
    def etag(self) -> str | None:
        return self.headers.get("etag") or None


_STATUS_LINE_RE = re.compile(r"^HTTP/\S+\s+(\d{3})\b")


def parse_include(text: str) -> tuple[int | None, dict[str, str], str]:
    """``<tool> api --include`` output → (HTTP status, headers with lower-case names, body).
    Without a status line (an error before any response) → ``(None, {}, text)``."""
    m = _STATUS_LINE_RE.match(text)
    if m is None:
        return None, {}, text
    norm = text.replace("\r\n", "\n")
    head, sep, body = norm.partition("\n\n")
    if not sep:
        head, body = norm, ""
    headers: dict[str, str] = {}
    for line in head.split("\n")[1:]:
        name, colon, value = line.partition(":")
        if colon and name.strip():
            headers[name.strip().lower()] = value.strip()
    return int(m.group(1)), headers, body


def retry_after(headers: Mapping[str, str], now: float) -> float | None:
    """Seconds to wait from ``Retry-After`` (seconds) or an exhausted rate limit
    (``X-RateLimit-Remaining: 0`` / GitLab ``RateLimit-Remaining`` + the reset epoch)."""
    ra = headers.get("retry-after", "").strip()
    if ra.isdigit():
        return float(ra)
    for prefix in ("x-ratelimit-", "ratelimit-"):
        remaining = headers.get(prefix + "remaining", "").strip()
        reset = headers.get(prefix + "reset", "").strip()
        if remaining == "0" and reset.isdigit():
            return max(0.0, float(reset) - now)
    return None


def _merge_pages(values: list[Any]) -> Any:
    """``--paginate`` output: one JSON array per page → one list."""
    if len(values) == 1:
        return values[0]
    if all(isinstance(v, list) for v in values):
        return [x for v in values for x in v]
    return values


def build_env(tool: str, extra: Mapping[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ)
    for k in _DROP_ENV:
        env.pop(k, None)
    env.update(_COMMON_ENV)
    env.update(_TOOL_ENV.get(tool, {}))
    env.update(extra or {})
    return env


def _with_wsl_trust(env: dict[str, str], cwd: str, root: str | None) -> dict[str, str]:
    """gh / glab start git themselves (e.g. ``gh pr checkout``): trust a WSL repo of the
    trusted folder ``root`` for them (None: not trusted, git's ownership check stays)."""
    from untitled3000.core.wsl import git_trust_env

    env.update(git_trust_env(cwd, env, root=root))
    return env


#: ``trust(path)`` -> the trusted folder containing it, None = not trusted.
type TrustCallback = Callable[[str], str | None]
#: The repository configuration seen in a folder (``GitRunner.config_of``).
type ConfigLister = Callable[[str], Awaitable[list[ConfigEntry] | None]]


@dataclass(slots=True)
class _CliState:
    """What every bound copy of one :class:`ForgeCli` shares (settings, caches)."""

    setting: str
    argv: list[str] | None
    extra_env: dict[str, str]
    wsl_mode: WslMode
    wsl_env: dict[str, str]
    on_notice: Callable[[str], None] | None
    exe: str | None = None
    fallback: dict[str, str] = field(default_factory=dict[str, str])  # distro → reason
    trust: TrustCallback | None = None  # None: every folder is trusted
    config_of: ConfigLister | None = None


class ForgeCli:
    r"""Runs one CLI (``gh`` or ``glab``) for every repository of the app.

    WSL: :meth:`at` gives a copy bound to a repository. For a repository under
    ``\\wsl.localhost\<distro>\`` with ``wsl_mode="inside"`` (settings
    ``forge.gh_wsl_mode`` / ``forge.glab_wsl_mode``) that copy runs the distribution's own
    CLI through ``wsl.exe`` (its login and config live there), like the git runner does;
    ``wsl_env`` holds the extra variables passed to it (``env`` has Windows values and is
    not passed). The CLI missing inside the distribution, or ``wsl.exe`` failing → the
    Windows CLI, announced once through ``on_notice`` (called on the loop thread). An
    explicit ``argv`` (tests: the fake CLI) always runs on Windows.

    Trust (:meth:`set_trust`): in a folder that is not trusted the git that gh / glab start
    gets the overrides of :mod:`untitled3000.core.git_safety` through ``GIT_CONFIG_COUNT``
    (the repository's configuration listed by ``config_of``; without it only the fixed
    ones), and Git for Windows is not told to trust a WSL repository there.
    """

    def __init__(
        self,
        tool: Tool,
        path: str | None = None,
        *,
        argv: Sequence[str] | None = None,
        log: CommandLog | None = None,
        env: Mapping[str, str] | None = None,
        wsl_mode: WslMode = "windows",
        wsl_env: Mapping[str, str] | None = None,
        wsl: WslPrograms | None = None,
        on_notice: Callable[[str], None] | None = None,
    ) -> None:
        self.tool: Tool = tool
        self._s = _CliState(
            setting=(path or "").strip(),
            argv=list(argv) if argv else None,
            extra_env=dict(env or {}),
            wsl_mode=wsl_mode,
            wsl_env=dict(wsl_env or {}),
            on_notice=on_notice,
        )
        self.log = log if log is not None else CommandLog(200)
        self._cli = CliRunner(self.log)
        self.wsl = wsl if wsl is not None else wsl_service.PROGRAMS
        self.root: str | None = None  # the repository this copy is bound to (at())

    def at(self, root: str | os.PathLike[str] | None) -> ForgeCli:
        """A copy for the repository at ``root`` (shares settings, caches and the log)."""
        bound = copy.copy(self)
        bound.root = os.fspath(root) if root is not None else None
        return bound

    def set_trust(self, trust: TrustCallback | None, config_of: ConfigLister | None) -> None:
        """Which folders are trusted, and how to list a repository's configuration
        (applies to every bound copy)."""
        self._s.trust = trust
        self._s.config_of = config_of

    def trusted_root(self, cwd: str) -> str | None:
        """The trusted folder containing ``cwd`` (no ``trust``: ``cwd`` itself)."""
        return cwd if self._s.trust is None else self._s.trust(cwd)

    async def _safety_env(self, cwd: str, base: Mapping[str, str]) -> dict[str, str]:
        """Variables for an untrusted ``cwd`` (empty when it is trusted)."""
        if self.trusted_root(cwd) is not None:
            return {}
        entries: list[ConfigEntry] | None = None
        if self._s.config_of is not None:
            try:
                entries = await self._s.config_of(cwd)
            except Exception:
                log.warning("listing the git configuration in %s failed", cwd, exc_info=True)
        out = config_env(untrusted_overrides(entries), base)
        out.update(untrusted_env(entries, base))
        return out

    @property
    def wsl_mode(self) -> WslMode:
        return self._s.wsl_mode

    @property
    def on_notice(self) -> Callable[[str], None] | None:
        return self._s.on_notice

    @on_notice.setter
    def on_notice(self, fn: Callable[[str], None] | None) -> None:
        self._s.on_notice = fn

    def set_path(self, path: str | None) -> None:
        """The ``forge.gh_path`` / ``forge.glab_path`` setting changed."""
        self._s.setting = (path or "").strip()
        self._s.exe = None

    def set_wsl_mode(self, mode: WslMode) -> None:
        """The ``forge.<tool>_wsl_mode`` setting changed (applies to every bound copy)."""
        if mode != self._s.wsl_mode:
            self._s.wsl_mode = mode
            self._s.fallback.clear()
            self.wsl.forget()

    def executable_argv(self) -> list[str]:
        """The argv prefix that starts the Windows CLI. Raises :class:`ForgeToolNotFound`."""
        s = self._s
        if s.argv is not None:
            return list(s.argv)
        if s.exe is None:
            if s.setting:
                cand = os.path.expandvars(os.path.expanduser(s.setting))
                found = programs.which(cand)  # never the current folder
                searched = f"forge.{self.tool}_path = {s.setting!r}"
            else:
                found = programs.which(self.tool)
                searched = "PATH"
            if not found:
                raise ForgeToolNotFound(self.tool, searched)
            s.exe = found
        return [s.exe]

    def available(self) -> bool:
        """The Windows CLI exists (see :meth:`check_available` for bound copies)."""
        try:
            self.executable_argv()
        except ForgeToolNotFound:
            return False
        return True

    async def check_available(self) -> None:
        """Raises :class:`ForgeToolNotFound` unless the CLI this copy uses exists (inside
        WSL: probed once per distribution)."""
        if await self.wsl_target(self.root) is not None:
            return
        self.executable_argv()

    # ------------------------------------------------------------------ WSL

    async def wsl_target(self, path: str | os.PathLike[str] | None) -> tuple[str, str] | None:
        """``(distro, linux_cwd)`` when a call for ``path`` runs inside WSL, else None."""
        s = self._s
        if path is None or s.argv is not None or s.wsl_mode != "inside":
            return None
        parts = wsl_parts(os.fspath(path))
        if parts is None:
            return None
        distro, linux_cwd = parts
        if distro.casefold() in s.fallback:
            return None
        if self.wsl.exe() is None:
            self._fall_back(distro, "wsl.exe not found")
            return None
        res = await self.wsl.probe(distro, self.tool, env=s.wsl_env)
        if not res.ok:
            self._fall_back(distro, res.detail)
            return None
        return distro, linux_cwd

    def _fall_back(self, distro: str, reason: str) -> None:
        s = self._s
        if distro.casefold() in s.fallback:
            return
        s.fallback[distro.casefold()] = reason
        msg = (
            f"{self.tool} inside WSL ({distro}) is not usable: {reason} — using the Windows "
            f"{self.tool} instead (setting forge.{self.tool}_wsl_mode)"
        )
        log.warning("%s", msg)
        if s.on_notice is not None:
            try:
                s.on_notice(msg)
            except Exception:
                log.exception("forge notice callback failed")

    # ------------------------------------------------------------------ running

    async def run(
        self,
        args: Sequence[str],
        *,
        cwd: str | os.PathLike[str] | None = None,
        input: bytes | None = None,
        write: bool = False,
        timeout: float | None = API_TIMEOUT,
        ok: Iterable[int] = (0,),
    ) -> CliOutput:
        """Run ``<tool> <args>``; raises a :class:`ForgeError` subclass when the exit code is
        not in ``ok``, :class:`ForgeTimeout`, :class:`ForgeToolNotFound`. Cancelling the
        awaiting task kills the process tree. A copy bound to a WSL repository (:meth:`at`)
        may run the distribution's CLI (in ``cwd`` or the repository root)."""
        display = (self.tool, *args)
        target = await self.wsl_target(cwd if cwd is not None else self.root)
        wsl_exe = self.wsl.exe() if target is not None else None
        distro: str | None = None
        argv: Sequence[str]
        if target is not None and wsl_exe is not None:
            distro, linux_cwd = target
            inner = {**_COMMON_ENV, **_TOOL_ENV.get(self.tool, {}), **self._s.wsl_env}
            cwd_s = os.fspath(cwd) if cwd is not None else (self.root or os.getcwd())
            inner.update(await self._safety_env(cwd_s, inner))
            argv = wsl_command(wsl_exe, distro, linux_cwd, display, env=inner, unset=_DROP_ENV)
            launch = Launch(
                argv,
                None,  # the Windows cwd does not matter (--cd /)
                {**os.environ, **WSL_EXE_ENV},
                cwd_s,
                display=display,
                wsl=(distro, linux_cwd),
            )
        else:
            argv = (*self.executable_argv(), *args)
            cwd_s = os.fspath(cwd) if cwd is not None else os.getcwd()
            env = _with_wsl_trust(
                build_env(self.tool, self._s.extra_env), cwd_s, self.trusted_root(cwd_s)
            )
            env.update(await self._safety_env(cwd_s, env))
            launch = Launch(argv, cwd_s, env, cwd_s, display=display)
        try:
            res = await self._cli.run(launch, input=input, write=write, timeout=timeout)
        except CliTimeout:
            raise ForgeTimeout(display, timeout or 0.0, tool=self.tool) from None
        except CliNotFound as e:
            if distro is not None:  # wsl.exe vanished: nothing ran
                self._fall_back(distro, f"wsl.exe failed: {e.cause}")
                return await self.run(
                    args, cwd=cwd, input=input, write=write, timeout=timeout, ok=ok
                )
            self._s.exe = None
            raise ForgeToolNotFound(self.tool, argv[0]) from e.cause
        except CliStartError as e:
            raise ForgeError(display, -1, b"", str(e.cause), tool=self.tool) from e.cause
        if distro is not None and (reason := wsl_failure(res)) is not None:
            # WSL itself failed: the CLI never started, the Windows one may take over
            self._fall_back(distro, reason)
            return await self.run(args, cwd=cwd, input=input, write=write, timeout=timeout, ok=ok)
        if res.returncode not in frozenset(ok):
            raise map_error(self.tool, display, res.returncode, res.stdout, res.stderr)
        return CliOutput(tuple(argv), res.returncode, res.stdout, res.stderr, res.duration)

    async def api(
        self,
        endpoint: str,
        *,
        method: str = "GET",
        body: Any = None,
        host: str | None = None,
        paginate: bool = False,
        cwd: str | os.PathLike[str] | None = None,
        timeout: float | None = API_TIMEOUT,
    ) -> Any:
        """``<tool> api [--method M] [--hostname H] [--paginate] <endpoint> [--input -]``
        → the parsed JSON (pages of ``paginate`` merged into one list)."""
        args = ["api"]
        if method != "GET":
            args += ["--method", method]
        if host:
            args += ["--hostname", host]
        if paginate:
            args.append("--paginate")
        args.append(endpoint)
        data: bytes | None = None
        if body is not None:
            # glab sends --input as is: without the header GitLab (Rails) ignores the body
            args += ["--header", "Content-Type: application/json", "--input", "-"]
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        out = await self.run(args, input=data, write=method != "GET", cwd=cwd, timeout=timeout)
        try:
            values = parse_json_values(out.text)
        except ValueError as e:
            raise ForgeError(
                (self.tool, *args),
                out.returncode,
                out.stdout,
                out.stderr,
                tool=self.tool,
                message=f"{self.tool} api {endpoint}: unexpected output ({e})",
            ) from e
        if not values:
            return None
        return _merge_pages(values)

    async def api_conditional(
        self,
        endpoint: str,
        *,
        host: str | None = None,
        etag: str | None = None,
        cwd: str | os.PathLike[str] | None = None,
        timeout: float | None = API_TIMEOUT,
    ) -> ApiResponse:
        """A conditional GET: ``<tool> api --include [--hostname H] [--header "If-None-Match:
        <etag>"] <endpoint>``. ``304 Not Modified`` (both CLIs exit with 1 and print
        ``<tool>: HTTP 304``) → ``ApiResponse(304, headers, None)``; 2xx → the parsed JSON
        and the new ``ETag``; anything else raises like :meth:`api` (with ``retry_after``
        from ``Retry-After`` / ``X-RateLimit-Reset`` on 403 / 429)."""
        args = ["api", "--include"]
        if host:
            args += ["--hostname", host]
        if etag:
            args += ["--header", f"If-None-Match: {etag}"]
        args.append(endpoint)
        display = (self.tool, *args)
        out = await self.run(args, cwd=cwd, timeout=timeout, ok=(0, 1))
        status, headers, body = parse_include(out.text)
        if status == 304:
            return ApiResponse(304, headers, None)
        if out.returncode != 0 or (status is not None and status >= 400):
            err = map_error(self.tool, display, out.returncode, body.encode("utf-8"), out.stderr)
            if err.status is None and status is not None:
                err.status = status
            err.retry_after = retry_after(headers, time.time())
            raise err
        try:
            values = parse_json_values(body)
        except ValueError as e:
            raise ForgeError(
                display,
                out.returncode,
                out.stdout,
                out.stderr,
                tool=self.tool,
                message=f"{self.tool} api {endpoint}: unexpected output ({e})",
            ) from e
        data = None if not values else values[0] if len(values) == 1 else values
        return ApiResponse(status or 200, headers, data)

    async def graphql(
        self,
        query: str,
        variables: Mapping[str, Any] | None = None,
        *,
        host: str | None = None,
        write: bool = False,
        timeout: float | None = API_TIMEOUT,
    ) -> dict[str, Any]:
        """A GraphQL request (``api graphql --input -``) → its ``data``. Errors in the
        response raise (even when the CLI exited with 0)."""
        args = ["api"]
        if host:
            args += ["--hostname", host]
        args += ["graphql", "--input", "-"]
        payload = json.dumps(
            {"query": query, "variables": dict(variables or {})}, ensure_ascii=False
        ).encode("utf-8")
        out = await self.run(args, input=payload, write=write, timeout=timeout)
        try:
            body = out.json()
        except ValueError as e:
            raise ForgeError(
                (self.tool, *args),
                out.returncode,
                out.stdout,
                out.stderr,
                tool=self.tool,
                message=f"{self.tool} api graphql: unexpected output ({e})",
            ) from e
        if not isinstance(body, dict):
            raise ForgeError(
                (self.tool, *args),
                out.returncode,
                out.stdout,
                out.stderr,
                tool=self.tool,
                message=f"{self.tool} api graphql: unexpected output",
            )
        if body.get("errors"):
            raise map_error(self.tool, (self.tool, *args), out.returncode, out.stdout, b"")
        data = body.get("data")
        return data if isinstance(data, dict) else {}

    # ------------------------------------------------------------------ auth

    async def auth_status(self, host: str) -> AuthStatus:
        """Whether the CLI is logged in to ``host`` (never raises for "not logged in"; raises
        :class:`ForgeToolNotFound` / timeouts)."""
        if self.tool == "gh":
            return await self._gh_auth_status(host)
        return await self._glab_auth_status(host)

    async def _gh_auth_status(self, host: str) -> AuthStatus:
        try:
            out = await self.run(
                ["auth", "status", "--hostname", host, "--json", "hosts"], ok=(0, 1)
            )
            data = out.json()
        except ForgeError, ValueError:
            data = None
        if isinstance(data, dict) and isinstance(data.get("hosts"), dict):
            return parse_gh_auth_json(data, host)
        # older gh without --json: text output (stderr / stdout)
        out = await self.run(["auth", "status", "--hostname", host], ok=range(256))
        text = (out.stdout + out.stderr).decode("utf-8", "replace")
        return parse_auth_text("gh", host, out.returncode, text)

    async def _glab_auth_status(self, host: str) -> AuthStatus:
        out = await self.run(["auth", "status", "--hostname", host], ok=range(256))
        text = (out.stdout + out.stderr).decode("utf-8", "replace")
        return parse_auth_text("glab", host, out.returncode, text)

    async def logged_in_hosts(self) -> list[AuthStatus]:
        """Every host the CLI knows (its own config: ``gh auth status --json hosts``, the
        text of ``glab auth status``) with its login state. Raises
        :class:`ForgeToolNotFound` / timeouts, never for "not logged in"."""
        if self.tool == "gh":
            try:
                out = await self.run(["auth", "status", "--json", "hosts"], ok=(0, 1))
                data = out.json()
            except ForgeError, ValueError:
                data = None
            if isinstance(data, dict) and isinstance(data.get("hosts"), dict):
                hosts = cast(dict[str, Any], data["hosts"])
                return [parse_gh_auth_json(data, h) for h in hosts]
        out = await self.run(["auth", "status"], ok=range(256))
        text = (out.stdout + out.stderr).decode("utf-8", "replace")
        return parse_auth_hosts_text(self.tool, text)


def parse_gh_auth_json(data: Mapping[str, Any], host: str) -> AuthStatus:
    """``gh auth status --json hosts`` → the active account on ``host``."""
    hosts = data.get("hosts")
    accounts = hosts.get(host) if isinstance(hosts, dict) else None
    if not isinstance(accounts, list) or not accounts:
        return AuthStatus("gh", host, False, detail=f"not logged in to {host}")
    acc = next(
        (a for a in accounts if isinstance(a, dict) and a.get("active")),
        accounts[0] if isinstance(accounts[0], dict) else {},
    )
    ok = acc.get("state") == "success"
    scopes_raw = acc.get("scopes")
    scopes = (
        tuple(s.strip() for s in scopes_raw.split(",") if s.strip())
        if isinstance(scopes_raw, str)
        else ()
    )
    login = acc.get("login") if isinstance(acc.get("login"), str) else None
    detail = "" if ok else str(acc.get("error") or acc.get("state") or "authentication failed")
    return AuthStatus("gh", host, ok, login, scopes, detail)


_LOGGED_RE = re.compile(
    r"Logged in to (?P<host>\S+?) (?:account|as) (?P<user>[^\s(]+)", re.IGNORECASE
)
_SCOPES_RE = re.compile(r"Token scopes:\s*(?P<scopes>.+)", re.IGNORECASE)


def parse_auth_text(tool: str, host: str, returncode: int, text: str) -> AuthStatus:
    """The text of ``gh auth status`` (old versions) / ``glab auth status``."""
    user: str | None = None
    for m in _LOGGED_RE.finditer(text):
        if m.group("host").lower().rstrip(":") == host.lower():
            user = m.group("user")
            break
    scopes: tuple[str, ...] = ()
    sm = _SCOPES_RE.search(text)
    if sm:
        scopes = tuple(s.strip(" '\"") for s in sm.group("scopes").split(",") if s.strip(" '\""))
    ok = user is not None and returncode == 0
    detail = "" if ok else _first_problem(text)
    return AuthStatus(tool, host, ok, user, scopes, detail)


def parse_auth_hosts_text(tool: str, text: str) -> list[AuthStatus]:
    """The text of ``glab auth status`` / old ``gh auth status`` without ``--hostname``:
    every host block (a line without indentation names the host) → its login state."""
    out: list[AuthStatus] = []
    blocks: list[tuple[str, list[str]]] = []
    for line in text.splitlines():
        if line.strip() and not line[0].isspace():
            name = line.strip().rstrip(":")
            if " " not in name and "." in name:
                blocks.append((name, []))
                continue
        if blocks:
            blocks[-1][1].append(line)
    for host, lines in blocks:
        out.append(parse_auth_text(tool, host, 0, "\n".join(lines)))
    return out


# status marks in front of auth status lines: "X", ballot x, multiplication sign, "!"
_MARK_RE = re.compile("^(?:[xX!-]|\N{BALLOT X}|\N{MULTIPLICATION SIGN})\\s+")


def _first_problem(text: str) -> str:
    for line in text.splitlines():
        s = _MARK_RE.sub("", line.strip())
        if s and ("not" in s.lower() or "fail" in s.lower() or "invalid" in s.lower()):
            return s
    return text.strip().splitlines()[0].strip() if text.strip() else "not logged in"
