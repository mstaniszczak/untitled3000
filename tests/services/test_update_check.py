"""Update check against a local fake GitHub API (http.server on 127.0.0.1; never the real
GitHub)."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Iterator
from typing import Any

import pytest
from tests.fake_github import LATEST, LIST, REPO, FakeGitHub, Route, serve
from tests.fake_github import api_release as release

from untitled3000.services import update_check as uc
from untitled3000.services.update_check import (
    Asset,
    UpdateChecker,
    UpdateState,
    is_due,
    pick_asset,
    select_release,
    should_notify,
)


@pytest.fixture
def github() -> Iterator[FakeGitHub]:
    with serve() as fake:
        yield fake


def checker(github: FakeGitHub, current: str = "0.1.0", **kw: Any) -> UpdateChecker:
    kw.setdefault("repository", REPO)
    return UpdateChecker(current=current, api_base=github.base, **kw)


# -- requests against the fake server -------------------------------------------------------
def test_newer_release_found_with_generic_headers(github: FakeGitHub) -> None:
    github.routes[LATEST] = Route(body=release("v0.2.0"), etag='"abc"')
    result, state = checker(github).check_blocking(UpdateState(), now=1000.0)
    assert result.status == "update" and result.update_available
    assert result.release is not None and result.release.tag == "v0.2.0"
    assert result.release.body == "Notes of v0.2.0"
    assert state.last_check == 1000.0 and state.etag == '"abc"'
    assert state.etag_url == github.base + LATEST
    assert state.release is not None and state.release["tag_name"] == "v0.2.0"
    req = github.requests[-1]
    assert req["User-Agent"] == "Untitled3000/0.1.0"
    assert req["Accept"] == "application/vnd.github+json"
    assert "Authorization" not in req and "If-None-Match" not in req


def test_etag_304_reuses_the_cached_release(github: FakeGitHub) -> None:
    github.routes[LATEST] = Route(body=release("v0.2.0"), etag='"abc"')
    c = checker(github)
    _, state = c.check_blocking(UpdateState(), now=1.0)
    github.routes[LATEST].body = {"broken": True}  # never sent again: 304
    result, state2 = c.check_blocking(state, now=2.0)
    assert github.requests[-1]["If-None-Match"] == '"abc"'
    assert result.status == "update" and result.cached
    assert result.release is not None and result.release.tag == "v0.2.0"
    assert state2.last_check == 2.0 and state2.etag == '"abc"'


def test_etag_of_another_url_is_not_sent(github: FakeGitHub) -> None:
    github.routes[LATEST] = Route(body=release("v0.2.0"), etag='"abc"')
    github.routes[LIST] = Route(body=[release("v0.3.0-rc.1", pre=True)], etag='"list"')
    _, state = checker(github).check_blocking(UpdateState())
    result, _ = checker(github, include_prereleases=True).check_blocking(state)
    assert "If-None-Match" not in github.requests[-1]
    assert github.requests[-1]["path"] == LIST
    assert result.release is not None and result.release.tag == "v0.3.0-rc.1"


def test_current_version_is_latest(github: FakeGitHub) -> None:
    github.routes[LATEST] = Route(body=release("v0.1.0"))
    result, state = checker(github).check_blocking(UpdateState())
    assert result.status == "current" and result.release is not None
    assert state.etag is None and state.etag_url is None  # no ETag sent: nothing to reuse


def test_missing_or_private_repository_is_no_release(github: FakeGitHub) -> None:
    old = UpdateState(etag='"x"', etag_url=github.base + LATEST, release=release("v0.0.9"))
    result, state = checker(github).check_blocking(old, now=5.0)
    assert result.status == "no_release" and result.error == ""
    assert state.last_check == 5.0 and state.etag is None and state.release is None


def test_server_error_and_malformed_json_are_errors(github: FakeGitHub) -> None:
    github.routes[LATEST] = Route(status=500, body={"message": "boom"})
    result, state = checker(github).check_blocking(UpdateState(), now=7.0)
    assert result.status == "error" and "500" in result.error
    assert state.last_check == 7.0  # retried at the next interval, not at every start
    github.routes[LATEST] = Route(raw=b"{not json")
    result, _ = checker(github).check_blocking(UpdateState())
    assert result.status == "error" and "malformed" in result.error
    github.routes[LATEST] = Route(body="just a string")
    result, _ = checker(github).check_blocking(UpdateState())
    assert result.status == "error" and "malformed" in result.error


def test_rate_limit_is_an_error(github: FakeGitHub) -> None:
    github.routes[LATEST] = Route(status=403, body={"message": "rate limit"})
    result, _ = checker(github).check_blocking(UpdateState())
    assert result.status == "error" and "403" in result.error


def test_slow_answer_times_out(github: FakeGitHub) -> None:
    github.routes[LATEST] = Route(body=release("v0.2.0"), delay=1.5)
    t0 = time.monotonic()
    result, _ = checker(github, timeout=0.3).check_blocking(UpdateState())
    assert result.status == "error" and "timed out" in result.error
    assert time.monotonic() - t0 < 1.4


def test_unreachable_server_is_an_error() -> None:
    c = UpdateChecker(current="0.1.0", repository=REPO, api_base="http://127.0.0.1:9", timeout=0.5)
    result, _ = c.check_blocking(UpdateState())
    assert result.status == "error" and result.error


def test_invalid_repository_makes_no_request(github: FakeGitHub) -> None:
    result, _ = checker(github, repository="../etc").check_blocking(UpdateState())
    assert result.status == "error" and github.requests == []
    result, _ = UpdateChecker(current="0.1.0", repository="no-slash").check_blocking(UpdateState())
    assert result.status == "error"


def test_async_check_runs_in_a_thread(github: FakeGitHub) -> None:
    github.routes[LATEST] = Route(body=release("v1.0.0"))
    result, _ = asyncio.run(checker(github).check(UpdateState()))
    assert result.status == "update"


def test_list_endpoint_with_prereleases(github: FakeGitHub) -> None:
    github.routes[LIST] = Route(
        body=[
            release("v0.4.0", draft=True),
            release("v0.3.0-rc.2", pre=True),
            release("v0.3.0-rc.10", pre=True),
            release("v0.2.0"),
            release("nightly"),
        ]
    )
    result, _ = checker(github, include_prereleases=True).check_blocking(UpdateState())
    assert result.release is not None and result.release.tag == "v0.3.0-rc.10"
    assert github.requests[-1]["path"] == LIST


# -- pure parts -------------------------------------------------------------------------------
def test_select_release_semver_and_opt_in() -> None:
    items = [
        release("v0.2.0"),
        release("v0.10.0"),  # by version, not by text or order
        release("v1.0.0", draft=True),
        release("v0.11.0-beta.1", pre=True),
        release("v0.12.0-rc.1"),  # a pre-release by its version even if not flagged
        {"no": "tag"},
        "garbage",
    ]
    stable = select_release(items, include_prereleases=False)
    assert stable is not None and stable.tag == "v0.10.0"
    pre = select_release(items, include_prereleases=True)
    assert pre is not None and pre.tag == "v0.12.0-rc.1"
    assert select_release(release("v1.0.0", draft=True), include_prereleases=False) is None
    assert select_release([], include_prereleases=True) is None
    one = select_release(release("v2.0.0"), include_prereleases=False)
    assert one is not None and one.version.major == 2


def test_release_round_trip_through_state() -> None:
    asset = {"name": "x-setup.exe", "browser_download_url": "https://dl/x", "size": 5}
    rel = uc.parse_release(release("v0.2.0", assets=[asset, {"bad": 1}]))
    assert rel is not None and rel.assets == (Asset("x-setup.exe", "https://dl/x", 5),)
    again = uc.parse_release(rel.to_json())
    assert again == rel
    state = UpdateState(1.0, '"e"', "u", rel.to_json(), "0.2.0", "0.1.0")
    assert UpdateState.from_json(json.loads(json.dumps(state.to_json()))) == state
    assert UpdateState.from_json("nonsense") == UpdateState()
    assert UpdateState.from_json({"last_check": "x", "etag": 3}) == UpdateState()


def test_interval_is_enforced_with_a_minimum() -> None:
    h = 3600.0
    assert is_due(UpdateState(), 100.0, 24)  # never checked
    s = UpdateState(last_check=1000.0)
    assert not is_due(s, 1000.0 + 23 * h, 24)
    assert is_due(s, 1000.0 + 24 * h, 24)
    assert not is_due(s, 1000.0 + 5 * h, 1)  # minimum 6 hours
    assert is_due(s, 1000.0 + 6 * h, 1)
    assert not is_due(s, 1000.0 + 23 * h, "garbage")  # default 24
    assert is_due(s, 500.0, 24)  # stored time in the future: the clock was changed
    assert uc.clamp_interval(0) == 6 and uc.clamp_interval(48) == 48
    assert uc.clamp_interval(float("nan")) == 24


def test_notify_once_per_version() -> None:
    rel = uc.parse_release(release("v0.2.0"))
    newer = uc.parse_release(release("v0.3.0"))
    assert rel is not None and newer is not None
    assert should_notify(UpdateState(), rel, "0.1.0")
    assert not should_notify(UpdateState(last_notified="0.2.0"), rel, "0.1.0")
    assert should_notify(UpdateState(last_notified="0.2.0"), newer, "0.1.0")
    assert not should_notify(UpdateState(), rel, "0.2.0")  # not newer
    assert not should_notify(UpdateState(), rel, "0.3.0-rc.1")
    assert should_notify(UpdateState(), rel, "0.2.0-rc.1")  # the release after its rc
    assert not should_notify(UpdateState(), None, "0.1.0")


def test_pick_asset_per_os() -> None:
    assets = [
        Asset("untitled3000-0.2.0-win-x64-setup.exe", "w"),
        Asset("untitled3000-0.2.0-linux-x86_64.AppImage", "l"),
        Asset("untitled3000-0.2.0-linux-x86_64.AppImage.zsync", "z"),
        Asset("untitled3000-0.2.0-macos-x86_64.dmg", "mi"),
        Asset("untitled3000-0.2.0-macos-arm64.dmg", "ma"),
        Asset("SHA256SUMS", "s"),
    ]
    assert (a := pick_asset(assets, "win32", "AMD64")) is not None and a.url == "w"
    assert (a := pick_asset(assets, "linux", "x86_64")) is not None and a.url == "l"
    assert (a := pick_asset(assets, "darwin", "arm64")) is not None and a.url == "ma"
    assert (a := pick_asset(assets, "darwin", "x86_64")) is not None and a.url == "mi"
    assert (a := pick_asset(assets, "darwin", "")) is not None and a.url == "mi"
    assert pick_asset(assets, "freebsd14", "amd64") is None
    assert pick_asset([Asset("SHA256SUMS", "s")], "win32", "AMD64") is None


def test_release_url() -> None:
    assert uc.release_url("o/r", include_prereleases=False) == (
        "https://api.github.com/repos/o/r/releases/latest"
    )
    assert uc.release_url("o/r", include_prereleases=True, api_base="http://h/").endswith(
        "/repos/o/r/releases?per_page=10"
    )


def test_huge_integer_answer_is_an_error_not_a_crash(github: FakeGitHub) -> None:
    github.routes[LATEST] = Route(raw=b"9" * 5000)
    result, _ = checker(github).check_blocking(UpdateState())
    assert result.status == "error" and "malformed" in result.error
