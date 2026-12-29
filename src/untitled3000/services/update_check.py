"""Update check: is a newer Untitled 3000 published as a GitHub Release? (wx-free)

One anonymous request, nothing is downloaded or installed:

* ``GET https://api.github.com/repos/<owner>/<repo>/releases/latest`` — GitHub's newest
  release that is neither a draft nor a pre-release; with pre-releases opted in
  ``/releases?per_page=10`` and the highest :mod:`semver <untitled3000.core.semver>` tag
  among the non-drafts (:func:`select_release`).
* No token, a generic ``User-Agent: Untitled3000/<version>`` (nothing about the user),
  ``Accept: application/vnd.github+json``, a short timeout. The last response's ``ETag``
  goes back as ``If-None-Match``: ``304 Not Modified`` costs nothing against the
  60-requests-per-hour anonymous limit, and the release cached in the state is reused.
* ``404`` (repository missing or private) is "no release information" — not an error.
  Network failures, timeouts, rate limits and malformed answers are an ``error`` result;
  the UI logs them and stays quiet (the next interval tries again).

State (:class:`UpdateState`, kept by the UI in the global state file): the last check
time, the ETag (and the URL it belongs to), the release it described, the last version
announced in the status bar (:func:`should_notify` — once per version) and the last
version that ran (for "What's new" after an update). :func:`is_due` enforces the interval
(never below :data:`MIN_INTERVAL_HOURS`).
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from typing import Any, Literal

from untitled3000.core import semver
from untitled3000.core.semver import Version

log = logging.getLogger(__name__)

DEFAULT_REPOSITORY = "mstaniszczak/untitled3000"
API_BASE = "https://api.github.com"
TIMEOUT_S = 10.0
MIN_INTERVAL_HOURS = 6.0
DEFAULT_INTERVAL_HOURS = 24.0
LIST_PER_PAGE = 10
MAX_BODY_BYTES = 2 * 1024 * 1024  # a release list is a few kB; never read more than this

_REPO = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")

type Status = Literal["update", "current", "no_release", "error"]


class UpdateCheckError(Exception):
    """The check could not get an answer (network, HTTP error, malformed JSON)."""


# -- releases -------------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class Asset:
    name: str
    url: str  # browser_download_url
    size: int = 0


@dataclass(frozen=True, slots=True)
class Release:
    tag: str
    version: Version
    name: str
    body: str  # the release notes (Markdown)
    html_url: str  # the release page
    prerelease: bool = False
    published_at: str = ""
    assets: tuple[Asset, ...] = ()

    @property
    def title(self) -> str:
        return self.name or self.tag

    def to_json(self) -> dict[str, Any]:
        return {
            "tag_name": self.tag,
            "name": self.name,
            "body": self.body,
            "html_url": self.html_url,
            "prerelease": self.prerelease,
            "published_at": self.published_at,
            "assets": [
                {"name": a.name, "browser_download_url": a.url, "size": a.size} for a in self.assets
            ],
        }


def parse_release(d: Any) -> Release | None:
    """A release object of the GitHub API → :class:`Release`; ``None`` for drafts, tags
    that are not semantic versions and anything that is not a release object."""
    if not isinstance(d, Mapping) or d.get("draft"):
        return None
    tag = d.get("tag_name")
    if not isinstance(tag, str):
        return None
    version = semver.parse_tag(tag)
    if version is None:
        return None
    assets: list[Asset] = []
    raw_assets = d.get("assets")
    for a in raw_assets if isinstance(raw_assets, list) else []:
        if isinstance(a, Mapping):
            name, url = a.get("name"), a.get("browser_download_url")
            if isinstance(name, str) and isinstance(url, str):
                size = a.get("size")
                assets.append(Asset(name, url, size if isinstance(size, int) else 0))
    return Release(
        tag=tag,
        version=version,
        name=_str(d.get("name")),
        body=_str(d.get("body")),
        html_url=_str(d.get("html_url")),
        prerelease=bool(d.get("prerelease")),
        published_at=_str(d.get("published_at")),
        assets=tuple(assets),
    )


def _str(v: Any) -> str:
    return v if isinstance(v, str) else ""


def select_release(payload: Any, *, include_prereleases: bool) -> Release | None:
    """The newest release in an API answer: one release object (``/releases/latest``) or a
    list (``/releases``). Drafts are skipped; pre-releases only with
    ``include_prereleases``; the highest version wins (not the newest date)."""
    items: Iterable[Any] = payload if isinstance(payload, list) else [payload]
    best: Release | None = None
    for item in items:
        rel = parse_release(item)
        if rel is None:
            continue
        if (rel.prerelease or rel.version.is_prerelease) and not include_prereleases:
            continue
        if best is None or rel.version > best.version:
            best = rel
    return best


def pick_asset(assets: Iterable[Asset], system: str, machine: str = "") -> Asset | None:
    """The installer for this OS among a release's assets: the ``…-setup.exe`` on Windows
    (``system`` = ``sys.platform``), the ``.AppImage`` on Linux, the ``.dmg`` on macOS;
    one naming this CPU (``x64`` / ``x86_64`` / ``arm64``) is preferred. ``None``: no
    match (the UI offers the release page instead)."""
    if system.startswith("win"):
        ok: Callable[[str], bool] = lambda n: n.endswith(".exe") and "setup" in n  # noqa: E731
    elif system.startswith("linux"):
        ok = lambda n: n.endswith(".appimage")  # noqa: E731
    elif system == "darwin":
        ok = lambda n: n.endswith(".dmg")  # noqa: E731
    else:
        return None
    m = machine.lower()
    arch = {
        "amd64": ("x64", "x86_64", "amd64"),
        "x86_64": ("x86_64", "x64", "amd64"),
        "arm64": ("arm64", "aarch64"),
        "aarch64": ("aarch64", "arm64"),
    }.get(m, (m,) if m else ())
    candidates = [a for a in assets if ok(a.name.lower())]
    for a in candidates:
        if any(tok in a.name.lower() for tok in arch):
            return a
    return candidates[0] if candidates else None


# -- state ----------------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class UpdateState:
    last_check: float | None = None  # epoch seconds of the last attempt (even a failed one)
    etag: str | None = None
    etag_url: str | None = None  # the request the ETag (and ``release``) belong to
    release: dict[str, Any] | None = None  # the release the last 200 answer described
    last_notified: str | None = None  # version announced in the status bar (once each)
    last_seen: str | None = None  # the version of the editor that ran last ("What's new")

    def to_json(self) -> dict[str, Any]:
        return {
            "last_check": self.last_check,
            "etag": self.etag,
            "etag_url": self.etag_url,
            "release": self.release,
            "last_notified": self.last_notified,
            "last_seen": self.last_seen,
        }

    @classmethod
    def from_json(cls, d: Any) -> UpdateState:
        if not isinstance(d, Mapping):
            return cls()
        last = d.get("last_check")
        rel = d.get("release")

        def s(key: str) -> str | None:
            v = d.get(key)
            return v if isinstance(v, str) and v else None

        return cls(
            last_check=float(last) if isinstance(last, int | float) else None,
            etag=s("etag"),
            etag_url=s("etag_url"),
            release=dict(rel) if isinstance(rel, Mapping) else None,
            last_notified=s("last_notified"),
            last_seen=s("last_seen"),
        )


def clamp_interval(hours: Any) -> float:
    """``updates.check_interval_hours`` as a number, never below the minimum."""
    try:
        h = float(hours)
    except TypeError, ValueError:
        h = DEFAULT_INTERVAL_HOURS
    if h != h:  # NaN
        h = DEFAULT_INTERVAL_HOURS
    return max(MIN_INTERVAL_HOURS, h)


def is_due(state: UpdateState, now: float, interval_hours: Any) -> bool:
    """A background check may run: never checked, the interval has passed, or the stored
    time lies in the future (the clock was changed)."""
    last = state.last_check
    if last is None or last > now:
        return True
    return now - last >= clamp_interval(interval_hours) * 3600.0


def should_notify(state: UpdateState, release: Release | None, current: str) -> bool:
    """Announce ``release`` in the status bar: it is newer than the running version and
    was not announced before (each version once)."""
    if release is None or not semver.is_newer(release.tag, current):
        return False
    noted = semver.parse_tag(state.last_notified) if state.last_notified else None
    return noted is None or noted != release.version


def is_valid_repository(slug: str) -> bool:
    return bool(_REPO.match(slug)) and ".." not in slug


def release_url(repository: str, *, include_prereleases: bool, api_base: str = API_BASE) -> str:
    base = f"{api_base.rstrip('/')}/repos/{repository}/releases"
    return f"{base}?per_page={LIST_PER_PAGE}" if include_prereleases else f"{base}/latest"


# -- HTTP -----------------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class HttpAnswer:
    status: int  # 200, 304, 404
    etag: str | None = None
    payload: Any = None  # parsed JSON of a 200


def _ssl_context() -> Any:
    """The default TLS context; when it holds no CA certificates (a frozen build whose
    OpenSSL looks in the build machine's folders), the usual system bundles are tried."""
    import ssl

    ctx = ssl.create_default_context()
    try:
        if ctx.cert_store_stats().get("x509_ca", 0):
            return ctx
    except Exception:
        return ctx
    from pathlib import Path

    for bundle in (
        "/etc/ssl/certs/ca-certificates.crt",  # Debian, Ubuntu, Arch
        "/etc/pki/tls/certs/ca-bundle.crt",  # Fedora, RHEL
        "/etc/ssl/ca-bundle.pem",  # openSUSE
        "/etc/ssl/cert.pem",  # macOS, Alpine
    ):
        if Path(bundle).is_file():
            try:
                ctx.load_verify_locations(cafile=bundle)
                break
            except OSError, ssl.SSLError:
                continue
    return ctx


def http_get(url: str, *, etag: str | None, user_agent: str, timeout: float) -> HttpAnswer:
    """Blocking GET of a GitHub API URL (run it in an executor). 200 / 304 / 404 are
    answers; anything else raises :class:`UpdateCheckError`."""
    import urllib.error
    import urllib.request

    headers = {
        "User-Agent": user_agent,
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if etag:
        headers["If-None-Match"] = etag
    req = urllib.request.Request(url, headers=headers, method="GET")
    context = _ssl_context() if url.startswith("https:") else None
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=context) as resp:
            raw = resp.read(MAX_BODY_BYTES + 1)
            new_etag = resp.headers.get("ETag")
            status = int(resp.status)
    except urllib.error.HTTPError as e:
        e.close()  # its response body: Python 3.15 warns when it is left to the collector
        if e.code == 304:
            return HttpAnswer(304, e.headers.get("ETag") or etag)
        if e.code == 404:
            return HttpAnswer(404)
        if e.code in (403, 429) and e.headers.get("X-RateLimit-Remaining") == "0":
            raise UpdateCheckError("GitHub's rate limit for anonymous requests is used up") from e
        raise UpdateCheckError(f"HTTP {e.code} {e.reason}") from e
    except urllib.error.URLError as e:
        raise UpdateCheckError(str(e.reason)) from e
    except TimeoutError as e:
        raise UpdateCheckError("timed out") from e
    except OSError as e:
        raise UpdateCheckError(str(e) or type(e).__name__) from e
    if status == 304:
        return HttpAnswer(304, new_etag or etag)
    if status != 200:
        raise UpdateCheckError(f"unexpected HTTP {status}")
    if len(raw) > MAX_BODY_BYTES:
        raise UpdateCheckError("the answer is too large")
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError) as e:
        raise UpdateCheckError(f"malformed answer from GitHub: {e}") from e
    return HttpAnswer(200, new_etag, payload)


# -- the check --------------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class CheckResult:
    status: Status
    current: str  # the running version
    release: Release | None = None  # the newest release found (also for "current")
    error: str = ""
    cached: bool = False  # 304: the release came from the state

    @property
    def update_available(self) -> bool:
        return self.status == "update"


@dataclass(slots=True)
class UpdateChecker:
    """Asks GitHub for the newest release. ``fetch`` is the blocking HTTP function (tests
    use a fake server through the real one, or replace it)."""

    current: str  # __version__
    repository: str = DEFAULT_REPOSITORY
    include_prereleases: bool = False
    api_base: str = API_BASE
    timeout: float = TIMEOUT_S
    fetch: Callable[..., HttpAnswer] = field(default=http_get)

    @property
    def url(self) -> str:
        return release_url(
            self.repository, include_prereleases=self.include_prereleases, api_base=self.api_base
        )

    @property
    def user_agent(self) -> str:
        return f"Untitled3000/{self.current}"

    def check_blocking(
        self, state: UpdateState, *, now: float | None = None
    ) -> tuple[CheckResult, UpdateState]:
        """One request; the result and the new state (``last_check`` always moves on)."""
        stamp = time.time() if now is None else now
        state = replace(state, last_check=stamp)
        if not is_valid_repository(self.repository):
            err = f"not a GitHub repository (owner/name): {self.repository!r}"
            return CheckResult("error", self.current, error=err), state
        url = self.url
        cached = state.release if state.etag_url == url else None
        etag = state.etag if cached is not None else None
        try:
            answer = self.fetch(url, etag=etag, user_agent=self.user_agent, timeout=self.timeout)
        except UpdateCheckError as e:
            return CheckResult("error", self.current, error=str(e)), state
        if answer.status == 404:
            state = replace(state, etag=None, etag_url=None, release=None)
            return CheckResult("no_release", self.current), state
        if answer.status == 304 and cached is not None:
            release = parse_release(cached)
            state = replace(state, etag=answer.etag or etag)
            return self._result(release, cached=True), state
        if answer.status == 304:  # nothing cached to reuse: should not happen, ask again
            return CheckResult("error", self.current, error="304 without a cached release"), state
        payload = answer.payload
        if not isinstance(payload, list | dict):
            return CheckResult("error", self.current, error="malformed answer from GitHub"), state
        release = select_release(payload, include_prereleases=self.include_prereleases)
        state = replace(
            state,
            etag=answer.etag,
            etag_url=url if answer.etag else None,
            release=release.to_json() if release is not None else None,
        )
        return self._result(release), state

    async def check(
        self, state: UpdateState, *, now: float | None = None
    ) -> tuple[CheckResult, UpdateState]:
        """:meth:`check_blocking` in the loop's executor (the AsyncRuntime stays free)."""
        return await asyncio.to_thread(self.check_blocking, state, now=now)

    def _result(self, release: Release | None, *, cached: bool = False) -> CheckResult:
        if release is None:
            return CheckResult("no_release", self.current, cached=cached)
        status: Status = "update" if semver.is_newer(release.tag, self.current) else "current"
        return CheckResult(status, self.current, release, cached=cached)
