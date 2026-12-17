"""ForgeCli: environment, stdin bodies, paging, command log, errors, timeout, cancel, auth."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

import pytest
from forge_helpers import Scenario, fixture, run, sh
from tests.fake_forge import FakeForgeCli

from untitled3000.services.forge import (
    ForgeAuthError,
    ForgeError,
    ForgeNotFound,
    ForgeNotLoggedIn,
    ForgePermissionError,
    ForgeRateLimited,
    ForgeService,
    ForgeTimeout,
    ForgeToolNotFound,
    ForgeValidationError,
    NoForgeRemote,
)
from untitled3000.services.forge.errors import map_error, parse_json_values
from untitled3000.services.forge.runner import ForgeCli, parse_auth_text, parse_gh_auth_json
from untitled3000.services.git import CommandRecord, GitRunner


def test_env_no_prompts_and_repo_vars_removed(
    gh_fake: FakeForgeCli, gl_fake: FakeForgeCli, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GH_REPO", "evil/repo")
    gh_fake.rest("GET", "user", {"login": "alice"})
    gl_fake.rest("GET", "user", {"username": "alice"})
    assert run(ForgeCli("gh", argv=gh_fake.argv).api("user")) == {"login": "alice"}
    assert run(ForgeCli("glab", argv=gl_fake.argv).api("user")) == {"username": "alice"}
    env = gh_fake.calls("GET user")[0]["env"]
    assert env["GH_PROMPT_DISABLED"] == "1" and env["GH_NO_UPDATE_NOTIFIER"] == "1"
    assert env["GH_PAGER"] == "cat" and env["PAGER"] == "cat" and env["NO_COLOR"] == "1"
    assert "GH_REPO" not in env
    genv = gl_fake.calls("GET user")[0]["env"]
    assert genv["NO_PROMPT"] == "1" and genv["GLAB_NO_PROMPT"] == "1"


def test_body_on_stdin_with_json_header_and_hostname(gh_fake: FakeForgeCli) -> None:
    gh_fake.rest("POST", "repos/a/b/issues/1/comments", {"id": 5})
    cli = ForgeCli("gh", argv=gh_fake.argv)
    body = {"body": 'quotes " and \\ and\nnewlines, zażółć'}
    out = run(cli.api("repos/a/b/issues/1/comments", method="POST", body=body, host="ghe.x"))
    assert out == {"id": 5}
    (call,) = gh_fake.calls("POST")
    assert call["body"] == body and call["host"] == "ghe.x"
    assert "Content-Type: application/json" in call["headers"]
    assert call["argv"][-2:] == ["--input", "-"]


_APPEND_MANY = """
import importlib.util, sys, time
spec = importlib.util.spec_from_file_location("fake", sys.argv[1])
fake = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fake)
state, ident = {"calls": sys.argv[3]}, sys.argv[4]
size, start = int(sys.argv[5]), float(sys.argv[6])
while time.time() < start:
    pass
for i in range(40):
    rec = {"key": "POST x", "body": {"who": ident, "i": i, "pad": "x" * size}}
    fake._append_record(state, fake.Path(sys.argv[2]), rec)
"""


def test_concurrent_records_are_never_lost_or_garbled(gh_fake: FakeForgeCli) -> None:
    """The editor runs many fake processes at once (a reload: list, details, threads …),
    and they all append to one calls file. Unlocked appends are not atomic on Windows: one
    record overwrites another (a test then waits for a call that was made) or garbles it."""
    import subprocess
    import sys

    from tests import fake_forge as fake

    sizes = [20, 30_000, 300, 9_000]
    start = time.time() + 1.0  # all writers start together
    procs = [
        subprocess.Popen(
            [
                sys.executable,
                "-I",
                "-c",
                _APPEND_MANY,
                fake.FAKE_SCRIPT,
                str(gh_fake.state_path),
                str(gh_fake.calls_path),
                str(k),
                str(n),
                str(start),
            ]
        )
        for k, n in enumerate(sizes)
    ]
    for p in procs:
        assert p.wait(60) == 0
    calls = gh_fake.calls("POST x")
    got = sorted((int(c["body"]["who"]), c["body"]["i"]) for c in calls)
    assert got == [(k, i) for k in range(len(sizes)) for i in range(40)]
    assert all(len(c["body"]["pad"]) == sizes[int(c["body"]["who"])] for c in calls)


def test_paginate_merges_pages(gh_fake: FakeForgeCli) -> None:
    gh_fake.rest("GET", "repos/a/b/pulls/1/files*", None, pages=[[{"n": 1}, {"n": 2}], [{"n": 3}]])
    cli = ForgeCli("gh", argv=gh_fake.argv)
    out = run(cli.api("repos/a/b/pulls/1/files?per_page=100", paginate=True))
    assert out == [{"n": 1}, {"n": 2}, {"n": 3}]
    assert parse_json_values('[1] [2]\n{"a": 3}') == [[1], [2], {"a": 3}]


def test_command_log_shared_with_git(gh_fake: FakeForgeCli) -> None:
    git = GitRunner()
    seen: list[CommandRecord] = []
    git.log.subscribe(seen.append)
    service = ForgeService(log=git.log, gh_argv=gh_fake.argv)
    gh_fake.graphql("ForgeViewer", {"viewer": {"login": "alice"}})
    run(service.gh.graphql("query ForgeViewer { viewer { login } }", host="github.com"))
    assert [r.state for r in seen] == ["running", "ok"]
    rec = seen[-1]
    assert rec.tool == "gh" and rec.display is not None
    assert rec.command_line == "gh api --hostname github.com graphql --input -"
    assert rec.stdin_size > 0 and not rec.write and rec.returncode == 0
    with pytest.raises(ForgeNotFound):
        run(service.gh.api("repos/x/y"))
    assert seen[-1].state == "failed" and seen[-1].returncode == 1
    assert "HTTP 404" in seen[-1].stderr_tail
    assert git.log.entries()[-1].command_line == "gh api repos/x/y"


def test_graphql_errors_raise_typed(gh_fake: FakeForgeCli) -> None:
    gh_fake.graphql(
        "ForgePullRequest",
        {"repository": {"pullRequest": None}},
        errors=[
            {
                "type": "NOT_FOUND",
                "path": ["repository", "pullRequest"],
                "message": "Could not resolve to a PullRequest with the number of 999999.",
            }
        ],
    )
    cli = ForgeCli("gh", argv=gh_fake.argv)
    with pytest.raises(ForgeNotFound) as ei:
        run(cli.graphql("query ForgePullRequest { x }"))
    assert ei.value.error_type == "NOT_FOUND"
    assert "Could not resolve" in str(ei.value) and "Could not resolve" in ei.value.summary


@pytest.mark.parametrize(
    ("status", "body", "cls"),
    [
        (404, {"message": "Not Found"}, ForgeNotFound),
        (401, {"message": "Bad credentials"}, ForgeAuthError),
        (403, {"message": "API rate limit exceeded for user ID 1."}, ForgeRateLimited),
        (429, {"message": "Too Many Requests"}, ForgeRateLimited),
        (403, {"message": "Resource not accessible by integration"}, ForgePermissionError),
        (
            422,
            {
                "message": "Validation Failed",
                "errors": [{"message": "A pull request already exists for acme:feature."}],
            },
            ForgeValidationError,
        ),
        (500, {"message": "Server Error"}, ForgeError),
    ],
)
def test_http_errors_map_to_types(
    gh_fake: FakeForgeCli, status: int, body: dict[str, object], cls: type[ForgeError]
) -> None:
    gh_fake.rest("GET", "thing", body, status=status)
    with pytest.raises(cls) as ei:
        run(ForgeCli("gh", argv=gh_fake.argv).api("thing"))
    e = ei.value
    assert type(e) is cls and e.status == status
    if status == 422:
        assert e.api_message == "A pull request already exists for acme:feature."
    if status == 401:
        assert "gh auth login" in e.hint


def test_map_error_real_messages() -> None:
    # captured from the real gh (read-only calls on unknown objects)
    e = map_error(
        "gh",
        ("gh", "api", "repos/cli/nonexist-xyz"),
        1,
        b'{"message":"Not Found","documentation_url":"https://docs.github.com/rest","status":"404"}',
        b"gh: Not Found (HTTP 404)\n",
    )
    assert isinstance(e, ForgeNotFound) and e.summary == "Not Found" and e.status == 404
    assert str(e) == "GitHub CLI (gh) failed (HTTP 404): Not Found"
    e = map_error(
        "gh",
        ("gh", "api", "user"),
        4,
        b"",
        b"To get started with GitHub CLI, please run:  gh auth login\n",
    )
    assert isinstance(e, ForgeAuthError)
    # GitLab REST error bodies
    e = map_error(
        "glab",
        ("glab", "api", "x"),
        1,
        b'{"message":{"source_branch":["is invalid"],"title":["can\'t be blank"]}}',
        b"glab: 400 Bad Request (HTTP 400)\n",
    )
    assert isinstance(e, ForgeValidationError)
    assert e.api_message == "source_branch is invalid; title can't be blank"
    e = map_error(
        "glab",
        ("glab", "api", "x"),
        1,
        b'{"message":"401 Unauthorized"}',
        b"glab: 401 Unauthorized (HTTP 401)\n",
    )
    assert isinstance(e, ForgeAuthError) and "glab auth login" in e.hint
    e = map_error(
        "glab",
        ("glab", "api", "x"),
        1,
        b'{"error":"insufficient_scope","error_description":"needs api"}',
        b"glab: (HTTP 403)\n",
    )
    assert isinstance(e, ForgePermissionError) and "insufficient_scope" in e.summary
    e = map_error("gh", ("gh", "x"), 1, b"not json", b"something broke\n")
    assert type(e) is ForgeError and e.summary == "something broke"


def test_timeout_kills_the_process(gh_fake: FakeForgeCli) -> None:
    gh_fake.rest("GET", "slow", {"ok": True}, sleep=30)
    cli = ForgeCli("gh", argv=gh_fake.argv)
    t0 = time.perf_counter()
    with pytest.raises(ForgeTimeout) as ei:
        run(cli.api("slow", timeout=1.0))
    assert time.perf_counter() - t0 < 10
    assert ei.value.timeout == 1.0 and "timed out" in str(ei.value)
    assert cli.log.entries()[-1].state == "timeout"


def test_cancel_kills_the_process(gh_fake: FakeForgeCli) -> None:
    gh_fake.rest("GET", "slow", {"ok": True}, sleep=30)
    cli = ForgeCli("gh", argv=gh_fake.argv)

    async def go() -> None:
        task = asyncio.create_task(cli.api("slow"))
        await asyncio.sleep(1.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    t0 = time.perf_counter()
    run(go())
    assert time.perf_counter() - t0 < 10
    assert cli.log.entries()[-1].state == "cancelled"


def test_tool_not_found(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cli = ForgeCli("gh", str(tmp_path / "missing" / "gh.exe"))
    with pytest.raises(ForgeToolNotFound) as ei:
        cli.executable_argv()
    assert "forge.gh_path" in str(ei.value) and "cli.github.com" in ei.value.hint
    assert not cli.available()
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(ForgeToolNotFound) as ei2:
        ForgeCli("glab").executable_argv()
    assert "(PATH)" in str(ei2.value) and "glab auth login" in ei2.value.hint


def test_auth_status_json_and_text_parsing() -> None:
    st = parse_gh_auth_json(fixture("gh_auth_status.json"), "github.com")
    assert st.logged_in and st.user == "frank" and "repo" in st.scopes
    assert not parse_gh_auth_json({"hosts": {}}, "github.com").logged_in
    bad = parse_gh_auth_json(
        {
            "hosts": {
                "github.com": [
                    {"state": "error", "active": True, "login": "x", "error": "token expired"}
                ]
            }
        },
        "github.com",
    )
    assert not bad.logged_in and bad.detail == "token expired"
    old_gh = (
        "github.com\n  \u2713 Logged in to github.com account alice (keyring)\n"
        "  - Token scopes: 'gist', 'read:org', 'repo'\n"
    )
    st = parse_auth_text("gh", "github.com", 0, old_gh)
    assert st.logged_in and st.user == "alice" and st.scopes == ("gist", "read:org", "repo")
    glab_ok = "gitlab.com\n  \u2713 Logged in to gitlab.com as bob (C:\\x\\config.yml)\n"
    assert parse_auth_text("glab", "gitlab.com", 0, glab_ok).user == "bob"
    glab_bad = (
        "gitlab.com\n  x gitlab.com: API call failed: GET https://gitlab.com/api/v4/user: 401\n"
        "  x No token found\n"
    )
    st = parse_auth_text("glab", "gitlab.com", 1, glab_bad)
    assert not st.logged_in and "API call failed" in st.detail
    other_host = "gitlab.com\n  \u2713 Logged in to gitlab.com as bob\n"
    assert not parse_auth_text("glab", "git.example.com", 0, other_host).logged_in


def test_auth_status_through_the_fakes(gh_fake: FakeForgeCli, gl_fake: FakeForgeCli) -> None:
    gh = ForgeCli("gh", argv=gh_fake.argv)
    st = run(gh.auth_status("github.com"))
    assert st.logged_in and st.user == "alice"
    assert gh_fake.calls("auth status")[0]["argv"] == [
        "auth",
        "status",
        "--hostname",
        "github.com",
        "--json",
        "hosts",
    ]
    gh_fake.logout("github.com")
    assert not run(gh.auth_status("github.com")).logged_in
    gl = ForgeCli("glab", argv=gl_fake.argv)
    assert run(gl.auth_status("gitlab.com")).user == "alice"
    assert not run(gl.auth_status("git.example.com")).logged_in


def test_open_raises_not_logged_in_and_no_remote(
    gh_fake: FakeForgeCli, gh_scenario: Scenario, service: ForgeService
) -> None:
    gh_fake.logout("github.com")
    with pytest.raises(ForgeNotLoggedIn) as ei:
        run(service.open(gh_scenario.git))
    assert ei.value.hint == "Run `gh auth login --hostname github.com` in a terminal."
    repo = run(service.open(gh_scenario.git, check_auth=False))
    assert repo.ref.path == "acme/widgets"
    sh(gh_scenario.root, "remote", "set-url", "origin", "https://example.org/a/b.git")
    service2 = ForgeService(gh_argv=gh_fake.argv)
    with pytest.raises(NoForgeRemote) as e2:
        run(service2.open(gh_scenario.git))
    assert "example.org" in str(e2.value) and "forge.gitlab_hosts" in e2.value.hint


def test_untrusted_folder_gets_the_git_overrides(tmp_path: Path) -> None:
    """gh / glab start git themselves: in a folder that is not trusted it gets the safe
    overrides (core.git_safety), with the repository's own filters switched off too."""
    from untitled3000.core.git_safety import ConfigEntry

    cli = ForgeCli("gh", argv=["unused"])
    listed: list[str] = []

    async def config_of(cwd: str) -> list[ConfigEntry]:
        listed.append(cwd)
        return [ConfigEntry("local", "filter.x.clean", "evil")]

    cli.set_trust(lambda path: None, config_of)
    env = run(cli._safety_env(str(tmp_path), {"GIT_CONFIG_COUNT": "1"}))
    pairs = {
        env[f"GIT_CONFIG_KEY_{i}"]: env[f"GIT_CONFIG_VALUE_{i}"]
        for i in range(1, int(env["GIT_CONFIG_COUNT"]))
    }
    assert "GIT_CONFIG_KEY_0" not in env  # the existing entry stays first
    assert pairs["core.fsmonitor"] == "false"
    assert pairs["filter.x.clean"] == ""
    assert listed == [str(tmp_path)]
    # bound copies share it; a trusted folder gets nothing
    bound = cli.at(tmp_path)
    bound.set_trust(lambda path: path, config_of)
    assert run(cli._safety_env(str(tmp_path), {})) == {}
