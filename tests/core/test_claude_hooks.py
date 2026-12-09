"""Claude Code hooks of the agent changes review, the pure part: the ``--settings`` document,
the hook payloads, the project of a hook's ``cwd`` and the launch's argv / environment."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from untitled3000.core.claude_hooks import (
    HELD,
    HOOK_TIMEOUT_S,
    HOOK_TOKEN_ENV,
    PRE_TOOL_ANSWER_CAP_S,
    PROMPT_ANSWER_CAP_S,
    TOOL_HOOK_TIMEOUT_S,
    WRITE_TOOLS,
    HookEvent,
    HookPayloadError,
    claude_argv,
    has_settings_flag,
    hook_argv,
    hook_root,
    hooks_settings,
    hooks_settings_json,
    mcp_config,
    parse_hook,
    split_hook_path,
    split_mcp_path,
    tool_file,
)
from untitled3000.core.claude_target import LOGIN_SCRIPT, BridgeEndpoint
from untitled3000.core.paths import PathMapper, wsl_path
from untitled3000.core.terminal_profiles import Profile, plan_launch
from untitled3000.platform import IS_WINDOWS

ROOT = Path(r"C:\Work\proj") if IS_WINDOWS else Path("/work/proj")


def test_settings_document_has_the_verified_shape() -> None:
    doc = hooks_settings("172.29.128.1", 4712)
    assert set(doc) == {"hooks"}
    assert set(doc["hooks"]) == {"UserPromptSubmit", "Stop", "PreToolUse", "PostToolUse"}
    prompt = doc["hooks"]["UserPromptSubmit"][0]["hooks"][0]
    assert prompt == {
        "type": "http",
        "url": "http://172.29.128.1:4712/prompt",
        "timeout": HOOK_TIMEOUT_S,
        "headers": {"Authorization": "Bearer $U3K_HOOK_TOKEN"},
        "allowedEnvVars": ["U3K_HOOK_TOKEN"],
    }
    assert doc["hooks"]["Stop"][0]["hooks"][0]["url"] == "http://172.29.128.1:4712/stop"
    assert PROMPT_ANSWER_CAP_S < HOOK_TIMEOUT_S / 2  # answered well before Claude gives up
    assert hooks_settings("::1", 5)["hooks"]["Stop"][0]["hooks"][0]["url"] == "http://[::1]:5/stop"


def test_tool_hooks_have_one_exact_matcher_per_file_writing_tool() -> None:
    doc = hooks_settings("127.0.0.1", 4712)["hooks"]
    for name, path in (("PreToolUse", "/pre-tool"), ("PostToolUse", "/post-tool")):
        groups = doc[name]
        assert [g["matcher"] for g in groups] == list(WRITE_TOOLS)
        assert all(g["matcher"].isalnum() for g in groups)  # no "|": safe on a command line
        for g in groups:
            (hook,) = g["hooks"]
            assert hook["type"] == "http" and hook["url"] == f"http://127.0.0.1:4712{path}"
            assert hook["timeout"] == TOOL_HOOK_TIMEOUT_S
            assert hook["headers"] == {"Authorization": "Bearer $U3K_HOOK_TOKEN"}
    # the listener answers a tool call well before Claude Code gives up on the hook
    assert PRE_TOOL_ANSWER_CAP_S < TOOL_HOOK_TIMEOUT_S
    assert HELD == {"prompt": PROMPT_ANSWER_CAP_S, "pre_tool": PRE_TOOL_ANSWER_CAP_S}
    assert "|" not in hooks_settings_json("127.0.0.1", 4712)


def test_settings_json_is_one_ascii_line_without_the_token() -> None:
    text = hooks_settings_json("127.0.0.1", 4712)
    assert json.loads(text) == hooks_settings("127.0.0.1", 4712)
    assert text.isascii() and "\n" not in text
    assert text.count(" ") == 2 + 2 * len(WRITE_TOOLS)  # only in "Bearer $U3K_HOOK_TOKEN"
    assert len(text) < 4000  # it travels on a command line
    assert "$U3K_HOOK_TOKEN" in text  # a reference only; Claude Code fills it in


def test_the_hook_urls_name_the_terminal() -> None:
    doc = hooks_settings("127.0.0.1", 9, "t12")["hooks"]
    urls = [h["url"] for groups in doc.values() for g in groups for h in g["hooks"]]
    assert len(urls) == 2 + 2 * len(WRITE_TOOLS)
    assert {u.rsplit("/", 1)[1] for u in urls} == {"t12"}
    assert doc["Stop"][0]["hooks"][0]["url"] == "http://127.0.0.1:9/stop/t12"
    # an id that is not plain letters and digits never reaches the command line
    for bad in ("", "t 1", "a|b", "t1&x", "x" * 65, "../t1"):
        plain = hooks_settings("127.0.0.1", 9, bad)["hooks"]
        assert plain == hooks_settings("127.0.0.1", 9)["hooks"], bad
    assert split_hook_path("/prompt/t12") == ("/prompt", "t12")
    assert split_hook_path("/pre-tool/t_1-b") == ("/pre-tool", "t_1-b")
    assert split_hook_path("/prompt") == ("/prompt", "")
    assert split_hook_path("/prompt/") == ("/prompt/", "")
    assert split_hook_path("/prompt/a/b") == ("/prompt/a/b", "")
    assert split_hook_path("/other/t1") == ("/other/t1", "")
    body = json.dumps({"hook_event_name": "Stop", "session_id": "s"}).encode()
    assert parse_hook("/stop/t12", body).terminal == "t12"
    assert parse_hook("/stop", body).terminal == ""
    with pytest.raises(HookPayloadError):
        parse_hook("/stop/t 1", body)


def test_own_settings_flag_keeps_the_arguments() -> None:
    assert has_settings_flag(["--model", "x", "--settings", "a.json"])
    assert has_settings_flag(["--settings={}"])
    assert not has_settings_flag(["--setting-sources", "user", "settings"])
    assert hook_argv(["--settings", "mine.json"], "127.0.0.1", 1) == ["--settings", "mine.json"]
    argv = hook_argv(["--resume"], "127.0.0.1", 9)
    assert argv[:2] == ["--resume", "--settings"] and len(argv) == 3
    assert json.loads(argv[2]) == hooks_settings("127.0.0.1", 9)
    # after a launcher's own arguments: the flag is Claude Code's, not the launcher's
    argv = hook_argv(["@anthropic-ai/claude-code"], "127.0.0.1", 9)
    assert argv[:2] == ["@anthropic-ai/claude-code", "--settings"]


def test_the_mcp_config_names_the_endpoint_of_the_terminal_and_never_holds_the_token() -> None:
    doc = mcp_config("172.29.128.1", 4712, "t3")
    server = doc["mcpServers"]["untitled3000"]
    assert server["type"] == "http"
    assert server["url"] == "http://172.29.128.1:4712/mcp/t3"
    assert server["headers"] == {"Authorization": "Bearer ${U3K_HOOK_TOKEN}"}
    assert mcp_config("::1", 5)["mcpServers"]["untitled3000"]["url"] == "http://[::1]:5/mcp"
    assert mcp_config("127.0.0.1", 5, "a b")["mcpServers"]["untitled3000"]["url"].endswith(":5/mcp")


def test_mcp_paths() -> None:
    assert split_mcp_path("/mcp") == (True, "")
    assert split_mcp_path("/mcp/t3") == (True, "t3")
    for bad in ("/mcp/", "/mcp/a/b", "/mcp/t 1", "/mcpx", "/prompt/t1", "/", "/mcp/t3?x"):
        assert split_mcp_path(bad) == (False, ""), bad


def test_the_guide_argv_has_the_mcp_config_and_the_permission_next_to_the_hooks() -> None:
    argv = claude_argv(["--model", "x"], "127.0.0.1", 9, "t1", guide=True)
    assert argv[:2] == ["--model", "x"]
    flags = dict(zip(argv[2::2], argv[3::2], strict=True))
    assert list(flags) == ["--settings", "--mcp-config"]
    settings = json.loads(flags["--settings"])
    assert settings["hooks"] == hooks_settings("127.0.0.1", 9, "t1")["hooks"]
    assert settings["permissions"] == {
        "allow": [
            "mcp__untitled3000__submit_review_guide",
            "mcp__untitled3000__answer_review_question",
        ]
    }
    assert json.loads(flags["--mcp-config"]) == mcp_config("127.0.0.1", 9, "t1")
    assert "--strict-mcp-config" not in argv
    assert all(a.isascii() and "\n" not in a for a in argv)


def test_the_guide_without_hooks_has_a_settings_document_with_the_permission_only() -> None:
    argv = claude_argv([], "127.0.0.1", 9, "t1", hooks=False, guide=True)
    assert json.loads(argv[1]) == {
        "permissions": {
            "allow": [
                "mcp__untitled3000__submit_review_guide",
                "mcp__untitled3000__answer_review_question",
            ]
        }
    }
    assert claude_argv(["--resume"], "127.0.0.1", 9, hooks=False, guide=False) == ["--resume"]
    assert claude_argv(["--resume"], "127.0.0.1", 9)[1] == "--settings"  # hooks as before
    assert "--mcp-config" not in claude_argv(["--resume"], "127.0.0.1", 9)


def test_a_profiles_own_flags_are_handled() -> None:
    # its own --settings stays alone; ours only adds the MCP server (the tool then asks)
    argv = claude_argv(["--settings", "mine.json"], "127.0.0.1", 9, "t1", guide=True)
    assert argv[:2] == ["--settings", "mine.json"]
    assert argv.count("--settings") == 1 and argv[2] == "--mcp-config"
    # its own --mcp-config: both are given (the flag may repeat), the profile's first
    argv = claude_argv(["--mcp-config", "mine.json"], "127.0.0.1", 9, "t1", guide=True)
    assert argv[:2] == ["--mcp-config", "mine.json"] and argv.count("--mcp-config") == 2
    # a launcher's arguments stay in front
    argv = claude_argv(["@anthropic-ai/claude-code"], "127.0.0.1", 9, "t1", guide=True)
    assert argv[0] == "@anthropic-ai/claude-code" and argv[1] == "--settings"


PROMPT_BODY = {
    "cwd": "/home/me/proj",
    "hook_event_name": "UserPromptSubmit",
    "permission_mode": "default",
    "prompt": "fix the parser",
    "prompt_id": "p1",
    "session_id": "s1",
    "transcript_path": "/home/me/.claude/projects/x.jsonl",
}
STOP_BODY = {
    "background_tasks": [],
    "cwd": "/home/me/proj",
    "effort": "high",
    "hook_event_name": "Stop",
    "last_assistant_message": "done",
    "permission_mode": "default",
    "prompt_id": "p1",
    "session_crons": [],
    "session_id": "s1",
    "stop_hook_active": False,
    "transcript_path": "/x.jsonl",
}


PRE_TOOL_BODY = {
    "cwd": "/home/me/proj",
    "hook_event_name": "PreToolUse",
    "permission_mode": "default",
    "session_id": "s1",
    "tool_input": {"file_path": "/home/me/proj/src/a.py", "old_string": "a", "new_string": "b"},
    "tool_name": "Edit",
    "tool_use_id": "toolu_01",
    "transcript_path": "/x.jsonl",
}
POST_TOOL_BODY = {
    **PRE_TOOL_BODY,
    "hook_event_name": "PostToolUse",
    "tool_response": {"filePath": "/home/me/proj/src/a.py"},
    "duration_ms": 12,
}


def _b(d: Any) -> bytes:
    return json.dumps(d).encode()


def test_parse_the_tool_payloads() -> None:
    assert parse_hook("/pre-tool", _b(PRE_TOOL_BODY)) == HookEvent(
        "pre_tool", session_id="s1", cwd="/home/me/proj", tool="Edit", path="/home/me/proj/src/a.py"
    )
    post = parse_hook("/post-tool", _b(POST_TOOL_BODY))
    assert (post.kind, post.tool, post.path) == ("post_tool", "Edit", "/home/me/proj/src/a.py")
    sub = parse_hook("/pre-tool", _b({**PRE_TOOL_BODY, "agent_id": "a1", "agent_type": "x"}))
    assert sub.agent_id == "a1"
    nb = {**PRE_TOOL_BODY, "tool_name": "NotebookEdit", "tool_input": {"notebook_path": "/n.ipynb"}}
    assert parse_hook("/pre-tool", _b(nb)).path == "/n.ipynb"
    # a call that names no file (or an input of another shape) is an event without a path
    for tool_input in ({}, {"file_path": 5}, {"file_path": ""}, None, "x"):
        ev = parse_hook("/pre-tool", _b({**PRE_TOOL_BODY, "tool_input": tool_input}))
        assert ev.path == "" and ev.tool == "Edit"
    with pytest.raises(HookPayloadError):
        parse_hook("/pre-tool", _b({k: v for k, v in PRE_TOOL_BODY.items() if k != "tool_name"}))
    with pytest.raises(HookPayloadError):
        parse_hook("/post-tool", _b(PRE_TOOL_BODY))  # the name of another event


def test_stop_counts_the_background_tasks() -> None:
    tasks = [{"id": "1", "type": "subagent"}, {"id": "2", "type": "shell"}]
    assert parse_hook("/stop", _b({**STOP_BODY, "background_tasks": tasks})).background == 2
    assert parse_hook("/stop", _b({**STOP_BODY, "background_tasks": "x"})).background == 0


def test_tool_file_of_a_host_project() -> None:
    to_host = PathMapper().to_host

    def ev(path: str, cwd: str = str(ROOT)) -> HookEvent:
        return HookEvent("pre_tool", cwd=cwd, tool="Write", path=path)

    assert tool_file(ev(str(ROOT / "src" / "a.py")), to_host, ROOT) == ROOT / "src" / "a.py"
    assert tool_file(ev("src/a.py"), to_host, ROOT) == ROOT / "src" / "a.py"  # against the cwd
    assert tool_file(ev(str(ROOT.parent / "other" / "a.py")), to_host, ROOT) is None
    assert tool_file(ev(""), to_host, ROOT) is None
    assert tool_file(ev("a.py", cwd=""), to_host, ROOT) is None  # relative, no cwd


@pytest.mark.skipif(not IS_WINDOWS, reason="WSL paths")
def test_tool_file_of_a_wsl_project_maps_the_linux_path() -> None:
    root = wsl_path("Ubuntu-22.04", "/home/me/proj")
    to_host = PathMapper("Ubuntu-22.04").to_host
    ev = HookEvent(
        "post_tool", cwd="/home/me/proj", tool="Edit", path="/home/me/proj/.planning/x.md"
    )
    assert tool_file(ev, to_host, root) == root / ".planning" / "x.md"
    assert tool_file(HookEvent("post_tool", path="/tmp/x"), to_host, root) is None


def test_parse_the_payloads_claude_code_sends() -> None:
    assert parse_hook("/prompt", _b(PROMPT_BODY)) == HookEvent(
        "prompt", session_id="s1", prompt="fix the parser", cwd="/home/me/proj"
    )
    assert parse_hook("/stop", _b(STOP_BODY)) == HookEvent(
        "stop", session_id="s1", cwd="/home/me/proj"
    )
    assert parse_hook("/stop", _b({**STOP_BODY, "stop_hook_active": True})).stop_hook_active
    assert parse_hook("/prompt", _b({**PROMPT_BODY, "new_key": 1})).prompt == "fix the parser"
    long = "ż" * 300_000  # a long prompt, not ASCII
    assert parse_hook("/prompt", _b({**PROMPT_BODY, "prompt": long})).prompt == long


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/other", _b(PROMPT_BODY)),
        ("/stop", _b(PROMPT_BODY)),  # the name of another event
        ("/prompt", b"{not json"),
        ("/prompt", b"\xff\xfe"),
        ("/prompt", b"[1, 2]"),
        ("/prompt", _b({**PROMPT_BODY, "prompt": 5})),
        ("/prompt", _b({k: v for k, v in PROMPT_BODY.items() if k != "prompt"})),
        ("/prompt", _b({**PROMPT_BODY, "cwd": ["x"]})),
    ],
)
def test_bad_payloads_are_refused(path: str, body: bytes) -> None:
    with pytest.raises(HookPayloadError):
        parse_hook(path, body)


def test_hook_root_of_a_host_project() -> None:
    to_host = PathMapper().to_host
    assert hook_root(str(ROOT), to_host, ROOT) == ROOT
    assert hook_root(str(ROOT / "sub"), to_host, ROOT) == ROOT
    assert hook_root("", to_host, ROOT) == ROOT
    assert hook_root(str(ROOT.parent / "proj2"), to_host, ROOT) is None
    assert hook_root("relative", to_host, ROOT) is None  # not mappable


@pytest.mark.skipif(not IS_WINDOWS, reason="WSL paths")
def test_hook_root_of_a_wsl_project_maps_the_linux_cwd() -> None:
    root = wsl_path("Ubuntu-22.04", "/home/me/proj")
    to_host = PathMapper("Ubuntu-22.04").to_host
    assert hook_root("/home/me/proj", to_host, root) == root
    assert hook_root("/home/me/proj/src", to_host, root) == root
    assert hook_root("/home/me/other", to_host, root) is None
    win = Path(r"C:\Work\proj")  # a Windows-drive project run inside WSL
    assert hook_root("/mnt/c/Work/proj", to_host, win) == win


# == the launch =================================================================================
WSL_ROOT = r"\\wsl.localhost\Ubuntu-22.04\home\me\proj"
HOOKED = BridgeEndpoint(
    4711, "ws-secret", "172.29.128.1", "172.29.128.1", hooks_port=4712, hooks_token="hook-secret"
)


def _plan(profile: Profile, root: str, target: Any = None, **kw: Any) -> Any:
    return plan_launch(
        profile,
        terminal_id="t1",
        project_root=Path(root),
        folder=Path(root),
        base_env={"PATH": r"C:\Windows", "WSLENV": "A/u"},
        is_windows=True,
        target=target,
        **kw,
    )


CLAUDE = Profile("claude", "Claude", "claude", ("claude",), args=("--model", "opus"))


@pytest.mark.skipif(not IS_WINDOWS, reason="Windows / WSL paths")
def test_wsl_claude_gets_the_settings_flag_and_the_token_only_in_wslenv() -> None:
    target = _plan(CLAUDE, WSL_ROOT).target.with_bridge(HOOKED, None)
    for via in ("argv", "wslenv"):
        plan = _plan(CLAUDE, WSL_ROOT, target, env_via=via)
        argv = plan.spec.argv
        i = argv.index(LOGIN_SCRIPT)
        assert argv[i + 1 :] == (
            "u3k",
            "claude",
            "--model",
            "opus",
            "--settings",
            hooks_settings_json("172.29.128.1", 4712, "t1"),
        )
        assert "hook-secret" not in " ".join(argv)  # never on a command line
        assert plan.spec.env[HOOK_TOKEN_ENV] == "hook-secret"
        assert plan.spec.env["WSLENV"].split(":")[:1] == ["A/u"]
        assert f"{HOOK_TOKEN_ENV}/u" in plan.spec.env["WSLENV"].split(":")


@pytest.mark.skipif(not IS_WINDOWS, reason="Windows paths")
def test_windows_claude_gets_the_settings_flag_and_the_token_in_its_environment() -> None:
    root = r"C:\Work\proj"
    target = _plan(CLAUDE, root).target.with_bridge(
        BridgeEndpoint(4711, "ws", hooks_port=4800, hooks_token="tok"), None
    )
    plan = _plan(CLAUDE, root, target, program=r"C:\u\claude.exe")
    assert plan.spec.argv == (
        r"C:\u\claude.exe",
        "--model",
        "opus",
        "--settings",
        hooks_settings_json("127.0.0.1", 4800, "t1"),
    )
    assert plan.spec.env[HOOK_TOKEN_ENV] == "tok"


@pytest.mark.skipif(not IS_WINDOWS, reason="Windows paths")
def test_the_guide_flags_follow_the_endpoint() -> None:
    from untitled3000.core.claude_hooks import claude_argv

    root = r"C:\Work\proj"
    exe = r"C:\u\claude.exe"
    ep = BridgeEndpoint(4711, "ws", hooks_port=4800, hooks_token="tok", guide=True)
    target = _plan(CLAUDE, root).target.with_bridge(ep, None)
    plan = _plan(CLAUDE, root, target, program=exe)
    assert plan.spec.argv == (
        exe,
        *claude_argv(("--model", "opus"), "127.0.0.1", 4800, "t1", guide=True),
    )
    assert plan.spec.env[HOOK_TOKEN_ENV] == "tok"
    assert "tok" not in " ".join(plan.spec.argv)
    # only the guide (hook events off): the permission + the MCP server, still the token
    only = BridgeEndpoint(
        4711, "ws", hooks_port=4800, hooks_token="tok", hooks_events=False, guide=True
    )
    plan = _plan(CLAUDE, root, target.with_bridge(only, None), program=exe)
    assert '"hooks"' not in " ".join(plan.spec.argv) and "--mcp-config" in plan.spec.argv
    # a profile with its own --settings: no hooks, the MCP server stays
    own = Profile("mine", "Mine", "claude", ("claude",), args=("--settings", "mine.json"))
    plan = _plan(own, root, _plan(own, root).target.with_bridge(ep, None), program=exe)
    assert plan.spec.argv.count("--settings") == 1 and "--mcp-config" in plan.spec.argv
    assert plan.spec.env[HOOK_TOKEN_ENV] == "tok"


@pytest.mark.skipif(not IS_WINDOWS, reason="Windows paths")
def test_a_profile_that_starts_claude_through_a_launcher_keeps_its_arguments_first() -> None:
    root = r"C:\Work\proj"
    npx = Profile("npx", "Claude (npx)", "claude", ("npx",), args=("@anthropic-ai/claude-code",))
    target = _plan(npx, root, program=r"C:\n\npx.cmd").target.with_bridge(
        BridgeEndpoint(4711, "ws", hooks_port=4800, hooks_token="tok"), None
    )
    plan = _plan(npx, root, target, program=r"C:\n\npx.cmd")
    assert plan.spec.argv == (
        r"C:\n\npx.cmd",
        "@anthropic-ai/claude-code",
        "--settings",
        hooks_settings_json("127.0.0.1", 4800, "t1"),
    )


@pytest.mark.skipif(not IS_WINDOWS, reason="Windows paths")
def test_no_hooks_without_a_listener_for_own_settings_or_other_profiles(
    caplog: pytest.LogCaptureFixture,
) -> None:
    root = r"C:\Work\proj"
    base = _plan(CLAUDE, root).target
    plain = _plan(CLAUDE, root, base.with_bridge(BridgeEndpoint(4711, "ws"), None), program="c")
    assert plain.spec.argv == ("c", "--model", "opus") and HOOK_TOKEN_ENV not in plain.spec.env
    own = Profile("own", "Own", "claude", ("claude",), args=("--settings", "my.json"))
    caplog.set_level("INFO")
    for _ in range(2):
        p = _plan(own, root, base.with_bridge(HOOKED, None), program="c")
        assert p.spec.argv == ("c", "--settings", "my.json") and HOOK_TOKEN_ENV not in p.spec.env
    assert sum("own --settings" in r.getMessage() for r in caplog.records) == 1  # once
    shell = Profile("sh", "Sh", "shell", ("cmd.exe",))
    s = _plan(shell, root, base.with_bridge(HOOKED, None), program="cmd.exe")
    assert s.spec.argv == ("cmd.exe",) and HOOK_TOKEN_ENV not in s.spec.env
