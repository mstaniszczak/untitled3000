"""Terminal profiles: parsing, the default profile of a project, and the launch through
``claude_target.launch_spec`` (WSL projects run inside their own distribution)."""

from __future__ import annotations

from pathlib import Path, PureWindowsPath
from typing import Any

import pytest

from untitled3000.core import jsonc
from untitled3000.core.claude_target import LOGIN_SCRIPT, BridgeEndpoint
from untitled3000.core.paths import package_data_dir
from untitled3000.core.terminal_profiles import (
    SHELL_FALLBACK,
    ComposeLaunch,
    Profile,
    available,
    claude_profile_id,
    command_profile,
    compose_command,
    compose_workdir,
    default_profile_id,
    parse_profiles,
    plan_launch,
    plan_target,
    program_candidates,
    resolve_cwd,
    terminal_env,
)
from untitled3000.platform import IS_WINDOWS

WSL_ROOT = r"\\wsl.localhost\Ubuntu-22.04\home\me\proj"
WIN_ROOT = r"D:\work\proj"


def _defaults() -> dict[str, Profile]:
    text = (package_data_dir() / "default_settings.jsonc").read_text(encoding="utf-8")
    profiles, errors = parse_profiles(jsonc.loads(text)["terminal"]["profiles"])
    assert errors == []
    return profiles


def test_default_profiles() -> None:
    p = _defaults()
    assert [x.id for x in available(p, "windows")] == ["powershell", "wsl", "claude", "compose"]
    assert [x.id for x in available(p, "linux")] == ["shell", "claude", "compose"]
    assert [x.id for x in available(p, "macos")] == ["shell", "claude", "compose"]
    assert p["powershell"].command == ("pwsh.exe", "powershell.exe")
    assert p["claude"].kind == "claude" and p["wsl"].kind == "wsl"
    assert p["compose"].kind == "compose" and p["compose"].service == ""


def test_parse_reports_and_skips_broken_entries() -> None:
    profiles, errors = parse_profiles(
        {
            "ok": {"name": "Python", "command": "python", "args": ["-q"], "env": {"A": 1}},
            "Bad-Id": {"command": ["x"]},
            "nokind": {"kind": "tmux", "command": ["x"]},
            "nocmd": {"name": "x"},
            "hidden": {"command": ["x"], "enabled": False},
            "claude2": {"kind": "claude"},  # command may be empty for claude / wsl
        }
    )
    assert set(profiles) == {"ok", "hidden", "claude2"}
    assert profiles["ok"].command == ("python",) and profiles["ok"].env == {"A": "1"}
    assert not profiles["hidden"].available_on("windows")
    assert len(errors) == 3
    assert parse_profiles([])[1]


def test_unknown_platform_names_never_make_a_profile_available_everywhere() -> None:
    profiles, errors = parse_profiles(
        {
            "typo": {"command": ["x"], "platforms": ["linx"]},
            "mixed": {"command": ["x"], "platforms": ["Linux", "macOS", "bsd"]},
            "all": {"command": ["x"], "platforms": []},
        }
    )
    assert [p for p in ("windows", "linux", "macos") if profiles["typo"].available_on(p)] == []
    assert [p for p in ("windows", "linux", "macos") if profiles["mixed"].available_on(p)] == [
        "linux",
        "macos",
    ]
    assert all(profiles["all"].available_on(p) for p in ("windows", "linux", "macos"))
    assert len(errors) == 2 and all(".platforms" in e for e in errors)
    assert "linx" in errors[0] and "bsd" in errors[1]


@pytest.mark.parametrize(
    ("root", "project", "user", "platform", "expected"),
    [
        (WIN_ROOT, None, "", "windows", "powershell"),
        (WSL_ROOT, None, "", "windows", "wsl"),  # a project inside WSL → its distro
        (WSL_ROOT, None, "powershell", "windows", "wsl"),  # the auto-default beats the user's
        (WSL_ROOT, {"terminal": {"default_profile": "powershell"}}, "", "windows", "powershell"),
        (WIN_ROOT, {"terminal.default_profile": "wsl"}, "", "windows", "wsl"),  # dotted key
        (WIN_ROOT, {"terminal": {"default_profile": "nope"}}, "wsl", "windows", "wsl"),
        (WIN_ROOT, None, "claude", "windows", "claude"),
        (None, None, "", "windows", "powershell"),
        ("/home/me/p", None, "", "linux", "shell"),
        ("/home/me/p", None, "powershell", "linux", "shell"),  # not offered on Linux
    ],
)
def test_default_profile_id(
    root: str | None, project: dict[str, Any] | None, user: str, platform: str, expected: str
) -> None:
    got = default_profile_id(
        _defaults(), project_root=root, project=project, user_default=user, platform=platform
    )
    assert got == expected


def test_claude_profile_id() -> None:
    p = {**_defaults(), "claude_win": Profile("claude_win", "Claude (Windows)", "claude")}
    assert claude_profile_id(p, platform="windows") == "claude"
    proj = {"terminal": {"claude_profile": "claude_win"}}
    assert claude_profile_id(p, project=proj, platform="windows") == "claude_win"
    assert claude_profile_id(p, user_default="claude_win", platform="windows") == "claude_win"
    only = {"x": Profile("x", "X", "claude")}
    assert claude_profile_id(only, platform="linux") == "x"
    assert claude_profile_id({}, platform="linux") is None


def test_terminal_env_drops_ide_and_editor_variables() -> None:
    env = terminal_env(
        {
            "PATH": "p",
            "U3K_HOME": "x",
            "TERM_PROGRAM": "vscode",
            "VSCODE_PID": "1",
            "CLAUDECODE": "1",
            "CLAUDE_CODE_SSE_PORT": "9",
            "HOME": "/h",
        }
    )
    assert env == {"PATH": "p", "HOME": "/h", "TERM": "xterm-256color", "COLORTERM": "truecolor"}


def test_program_candidates_expand_variables() -> None:
    shell = _defaults()["shell"]
    assert program_candidates(shell, {"SHELL": "/bin/zsh"}) == ["/bin/zsh", "/bin/bash", "/bin/sh"]
    assert program_candidates(shell, {}) == ["/bin/bash", "/bin/sh"]


def test_resolve_cwd(tmp_path: Path) -> None:
    prof = Profile("x", "X", command=("x",))
    assert resolve_cwd(prof, tmp_path / "sub", tmp_path) == tmp_path / "sub"
    rel = Profile("x", "X", command=("x",), cwd="build")
    assert resolve_cwd(rel, tmp_path / "sub", tmp_path) == tmp_path / "build"


# == launches (Windows semantics, pure) ======================================================
def _plan(pid: str, root: str, **kw: Any) -> Any:
    profiles = {**_defaults(), **kw.pop("extra", {})}
    return plan_launch(
        profiles[pid],
        terminal_id="t1",
        project_root=Path(root),
        folder=Path(root),
        base_env={"PATH": r"C:\Windows", "U3K_HOME": "x"},
        is_windows=True,
        **kw,
    )


@pytest.mark.skipif(not IS_WINDOWS, reason="Windows / WSL paths")
def test_wsl_project_shell_is_the_distros_login_shell() -> None:
    plan = _plan("wsl", WSL_ROOT)
    assert plan.target.kind == "wsl" and plan.target.distro == "Ubuntu-22.04"
    assert plan.spec.argv == ("wsl.exe", "-d", "Ubuntu-22.04", "--cd", "/home/me/proj")
    assert plan.spec.cwd is None
    assert "U3K_HOME" not in plan.spec.env and plan.spec.env["WSL_UTF8"] == "1"


@pytest.mark.skipif(not IS_WINDOWS, reason="Windows / WSL paths")
def test_command_in_a_wsl_project_runs_inside_the_distro() -> None:
    profile = command_profile(_defaults()["wsl"], ("npm", "run", "a b; c"), Path(WSL_ROOT))
    assert profile.kind == "shell" and profile.run_in == "wsl"
    plan = plan_launch(
        profile,
        terminal_id="t1",
        project_root=Path(WSL_ROOT),
        folder=Path(WSL_ROOT),
        base_env={"PATH": r"C:\Windows"},
        program="npm",
        is_windows=True,
    )
    assert plan.target.kind == "wsl" and plan.target.distro == "Ubuntu-22.04"
    head = ("wsl.exe", "-d", "Ubuntu-22.04", "--cd", "/home/me/proj", "--exec")
    assert plan.spec.argv[:6] == head
    assert plan.spec.argv[-3:] == ("npm", "run", "a b; c")  # one argument each, no shell line


def test_command_profile_runs_the_program_in_the_given_folder(tmp_path: Path) -> None:
    base = Profile("p", "P", command=("pwsh",), args=("-NoExit",), cwd="elsewhere")
    got = command_profile(base, ("composer", "run-script", "lint"), tmp_path)
    assert (got.kind, got.command, got.args) == ("shell", ("composer",), ("run-script", "lint"))
    assert resolve_cwd(got, tmp_path, tmp_path) == tmp_path
    assert command_profile(Profile("w", "W", kind="wsl"), ("npm",), tmp_path).run_in == "windows"
    with pytest.raises(ValueError):
        command_profile(base, (), tmp_path)


@pytest.mark.skipif(not IS_WINDOWS, reason="Windows / WSL paths")
def test_wsl_project_claude_runs_inside_the_distro_through_the_login_shell() -> None:
    plan = _plan("claude", WSL_ROOT)
    assert plan.is_claude and plan.target.linux_cwd == "/home/me/proj"
    head = ("wsl.exe", "-d", "Ubuntu-22.04", "--cd", "/home/me/proj", "--exec")
    assert plan.spec.argv == (*head, "sh", "-c", LOGIN_SCRIPT, "u3k", "claude")
    # with the bridge: its variables as env K=V on the command line (never the token)
    target = plan.target.with_bridge(BridgeEndpoint(4711, "secret"), None)
    plan = _plan("claude", WSL_ROOT, target=target)
    env_part = (
        "env",
        "CLAUDE_CODE_SSE_PORT=4711",
        "ENABLE_IDE_INTEGRATION=true",
        "CLAUDE_CODE_IDE_HOST_OVERRIDE=127.0.0.1",  # a WSL claude reaches the host this way
    )
    assert plan.spec.argv == (*head, *env_part, "sh", "-c", LOGIN_SCRIPT, "u3k", "claude")
    assert "secret" not in " ".join(plan.spec.argv)
    wslenv = _plan("claude", WSL_ROOT, target=target, env_via="wslenv")
    assert wslenv.spec.env["CLAUDE_CODE_SSE_PORT"] == "4711"
    assert "CLAUDE_CODE_SSE_PORT/u" in wslenv.spec.env["WSLENV"]


@pytest.mark.skipif(not IS_WINDOWS, reason="Windows / WSL paths")
def test_windows_project_profiles() -> None:
    ps = _plan("powershell", WIN_ROOT, program=r"C:\pwsh\pwsh.exe")
    assert ps.spec.argv == (r"C:\pwsh\pwsh.exe", "-NoLogo")
    assert ps.target.kind == "windows" and PureWindowsPath(ps.spec.cwd) == PureWindowsPath(WIN_ROOT)
    claude = _plan("claude", WIN_ROOT, program=r"C:\u\.local\bin\claude.exe")
    assert claude.target.kind == "windows" and claude.spec.argv == (r"C:\u\.local\bin\claude.exe",)
    target = claude.target.with_bridge(BridgeEndpoint(4711, "secret"), None)
    claude = _plan("claude", WIN_ROOT, program="claude", target=target)
    assert claude.spec.env["CLAUDE_CODE_SSE_PORT"] == "4711"
    wsl = _plan("wsl", WIN_ROOT)  # the default distribution, in the project folder
    assert wsl.target.kind == "windows" and wsl.spec.argv == ("wsl.exe",)


@pytest.mark.skipif(not IS_WINDOWS, reason="Windows / WSL paths")
def test_run_in_overrides() -> None:
    extra = {
        "claude_win": Profile("claude_win", "C", "claude", ("claude",), run_in="windows"),
        "claude_wsl": Profile("claude_wsl", "C", "claude", ("claude",), run_in="wsl", distro="Deb"),
        "deb": Profile("deb", "Debian", "wsl", ("wsl.exe",), distro="Deb"),
    }
    win = _plan("claude_win", WSL_ROOT, extra=extra, program=r"C:\c\claude.exe")
    assert win.target.kind == "windows" and win.spec.argv == (r"C:\c\claude.exe",)
    inside = _plan("claude_wsl", WIN_ROOT, extra=extra)
    assert inside.target.distro == "Deb" and inside.target.linux_cwd == "/mnt/d/work/proj"
    deb = _plan("deb", WIN_ROOT, extra=extra)
    assert deb.spec.argv == ("wsl.exe", "-d", "Deb", "--cd", "/mnt/d/work/proj")
    ps = _plan("powershell", WSL_ROOT, program="pwsh.exe")  # a shell stays on Windows
    assert ps.target.kind == "windows" and ps.spec.argv == ("pwsh.exe", "-NoLogo")
    nodistro = Profile("x", "X", "claude", ("claude",), run_in="wsl")
    with pytest.raises(ValueError):
        plan_target(nodistro, terminal_id="t", project_root=Path(WIN_ROOT), folder=Path(WIN_ROOT))


def test_posix_launch() -> None:
    plan = plan_launch(
        _defaults()["shell"],
        terminal_id="t1",
        project_root=Path("/home/me/p"),
        folder=Path("/home/me/p"),
        base_env={"SHELL": "/bin/zsh", "PATH": "/usr/bin"},
        program="/bin/zsh",
        is_windows=False,
    )
    assert plan.target.kind == "posix" and plan.spec.argv == ("/bin/zsh", "-l")
    assert plan.spec.env["TERM"] == "xterm-256color"


# == compose ================================================================================
def test_compose_command() -> None:
    head = ["compose", "-f", "compose.yaml"]
    assert compose_command(head, "web", workdir="/app/catalog") == [
        *head,
        "exec",
        "-w",
        "/app/catalog",
        "web",
        *SHELL_FALLBACK,
    ]
    assert compose_command(["compose"], "web", ["pytest", "-q"], mode="run") == [
        "compose",
        "run",
        "--rm",
        "web",
        "pytest",
        "-q",
    ]
    assert compose_command(["compose"], "web", ["env"], env={"A": "1"}) == [
        "compose",
        "exec",
        "-e",
        "A=1",
        "web",
        "env",
    ]
    with pytest.raises(ValueError):
        compose_command(["compose"], "")
    assert "exec bash" in SHELL_FALLBACK[2] and "exec sh" in SHELL_FALLBACK[2]


@pytest.mark.skipif(not IS_WINDOWS, reason="Windows / WSL paths")
def test_compose_workdir_windows_and_wsl() -> None:
    from untitled3000.core.docker import BindMount, ComposeService, ContainerMapper, docker_place

    svc = ComposeService("web", working_dir="/srv", binds=(BindMount(r"D:\work\proj", "/app"),))
    m = ContainerMapper.for_service(svc, docker_place(WIN_ROOT))
    assert compose_workdir(m, r"D:\Work\Proj\catalog", svc.working_dir) == "/app/catalog"
    assert compose_workdir(m, r"D:\elsewhere", svc.working_dir) == "/srv"
    assert compose_workdir(None, r"D:\work\proj", "") == ""
    wsl = ComposeService("web", binds=(BindMount("/home/me/proj", "/app"),))
    mw = ContainerMapper.for_service(wsl, docker_place(WSL_ROOT))
    assert compose_workdir(mw, WSL_ROOT + r"\catalog") == "/app/catalog"
    assert compose_workdir(mw, r"\\wsl$\Ubuntu-22.04\home\me\proj") == "/app"


@pytest.mark.skipif(IS_WINDOWS, reason="POSIX paths")
def test_compose_workdir_linux_and_macos() -> None:
    from untitled3000.core.docker import BindMount, ComposeService, ContainerMapper, docker_place

    for root in ("/home/me/proj", "/Users/me/proj"):
        svc = ComposeService("web", binds=(BindMount(root, "/app"),))
        m = ContainerMapper.for_service(svc, docker_place(root))
        assert compose_workdir(m, root + "/catalog") == "/app/catalog"


def _compose(**kw: Any) -> ComposeLaunch:
    args = compose_command(["compose"], "web", workdir="/app/catalog")
    return ComposeLaunch("web", tuple(args), workdir="/app/catalog", **kw)


def test_compose_profile_needs_a_resolved_launch() -> None:
    with pytest.raises(ValueError, match="Open Shell"):
        _plan("compose", WIN_ROOT)


@pytest.mark.skipif(not IS_WINDOWS, reason="Windows / WSL paths")
def test_compose_launch_windows_project_starts_in_the_project_folder() -> None:
    plan = plan_launch(
        _defaults()["compose"],
        terminal_id="t1",
        project_root=Path(WIN_ROOT),
        folder=Path(WIN_ROOT) / "catalog",
        base_env={"PATH": r"C:\Windows", "U3K_HOME": "x"},
        program=r"C:\Docker\docker.exe",
        is_windows=True,
        compose=_compose(),
    )
    assert plan.target.kind == "windows"
    assert plan.spec.cwd is not None
    assert PureWindowsPath(plan.spec.cwd) == PureWindowsPath(WIN_ROOT)  # the compose project
    assert plan.spec.argv[:3] == (r"C:\Docker\docker.exe", "compose", "exec")
    assert plan.spec.argv[3:6] == ("-w", "/app/catalog", "web")
    assert "U3K_HOME" not in plan.spec.env


@pytest.mark.skipif(not IS_WINDOWS, reason="Windows / WSL paths")
def test_compose_launch_wsl_project_runs_docker_inside_the_distro() -> None:
    plan = plan_launch(
        _defaults()["compose"],
        terminal_id="t1",
        project_root=Path(WSL_ROOT),
        folder=Path(WSL_ROOT) / "catalog",
        base_env={"PATH": r"C:\Windows"},
        program=r"C:\Docker\docker.exe",  # ignored: inside WSL it is the distribution's docker
        is_windows=True,
        compose=_compose(),
    )
    assert plan.target.kind == "wsl" and plan.target.linux_cwd == "/home/me/proj"
    head = ("wsl.exe", "-d", "Ubuntu-22.04", "--cd", "/home/me/proj", "--exec")
    assert plan.spec.argv[:10] == (*head, "sh", "-c", LOGIN_SCRIPT, "u3k")
    assert plan.spec.argv[10:13] == ("docker", "compose", "exec")


def test_compose_launch_posix() -> None:
    for root in ("/home/me/proj", "/Users/me/proj"):
        plan = plan_launch(
            _defaults()["compose"],
            terminal_id="t1",
            project_root=Path(root),
            folder=Path(root),
            base_env={"PATH": "/usr/bin"},
            program="/usr/local/bin/docker",
            is_windows=False,
            compose=_compose(),
        )
        assert plan.target.kind == "posix"
        assert plan.spec.argv[:4] == ("/usr/local/bin/docker", "compose", "exec", "-w")


def test_compose_is_never_the_automatic_default() -> None:
    only = {
        "compose": Profile("compose", "Compose", "compose"),
        "py": Profile("py", "Py", "shell", ("python",)),
    }
    assert default_profile_id(only, project_root=WIN_ROOT, platform="windows") == "py"
    proj = {"terminal": {"default_profile": "compose"}}
    got = default_profile_id(only, project_root=WIN_ROOT, project=proj, platform="windows")
    assert got == "compose"  # chosen explicitly by the project


def test_claude_config_dir_precedence() -> None:
    from untitled3000.core.terminal_profiles import claude_config_dir

    plain = Profile("claude", "Claude Code", "claude", ("claude",))
    own = Profile("cp", "Claude (cp)", "claude", ("claude",), env={"CLAUDE_CONFIG_DIR": "~/.c"})
    project = {"claude": {"config_dir": "~/.claude-cp"}}
    assert claude_config_dir(plain) == ""
    assert claude_config_dir(plain, user_setting=" ~/.u ") == "~/.u"
    assert claude_config_dir(plain, project=project, user_setting="~/.u") == "~/.claude-cp"
    assert claude_config_dir(plain, project={"claude.config_dir": "/x"}) == "/x"
    assert claude_config_dir(own, project=project, user_setting="~/.u") == "~/.c"


def test_expand_home_where_claude_runs() -> None:
    from untitled3000.core.terminal_profiles import expand_home, needs_home, with_config_dir

    assert expand_home("~/.claude-cp", "/home/me", posix=True) == "/home/me/.claude-cp"
    assert expand_home("~\\.claude-cp", "/home/me/", posix=True) == "/home/me/.claude-cp"
    assert expand_home("~", "/home/me", posix=True) == "/home/me"
    assert expand_home("/abs/x", "/home/me", posix=True) == "/abs/x"
    assert expand_home("~user/x", "/home/me", posix=True) == "~user/x"
    if IS_WINDOWS:
        win = expand_home("~/.claude-prv", r"C:\Users\me", posix=False)
        assert PureWindowsPath(win) == PureWindowsPath(r"C:\Users\me\.claude-prv")
    assert needs_home("~/x") and needs_home("~") and not needs_home("/x")
    p = Profile("claude", "Claude Code", "claude", ("claude",), env={"A": "1"})
    assert with_config_dir(p, "") is p
    assert with_config_dir(p, "/c").env == {"A": "1", "CLAUDE_CONFIG_DIR": "/c"}


def test_config_dir_reaches_a_wsl_claude_on_its_command_line() -> None:
    from untitled3000.core.terminal_profiles import with_config_dir

    claude = with_config_dir(_defaults()["claude"], "/home/me/.claude-cp")
    plan = plan_launch(
        claude,
        terminal_id="t1",
        project_root=Path(WSL_ROOT),
        folder=Path(WSL_ROOT),
        base_env={},
        is_windows=True,
    )
    assert "CLAUDE_CONFIG_DIR=/home/me/.claude-cp" in plan.spec.argv


def test_terminal_env_drops_other_ides_and_parent_claude_sessions() -> None:
    env = terminal_env(
        {
            "PATH": "/bin",
            "TERM_PROGRAM": "vscode",
            "VSCODE_IPC_HOOK_CLI": "x",
            "CURSOR_TRACE_ID": "x",
            "CLAUDECODE": "1",
            "CLAUDE_CODE_SSE_PORT": "1234",
            "CLAUDE_CODE_SESSION_ID": "x",
            "CLAUDE_CODE_CHILD_SESSION": "1",
            "CLAUDE_CODE_IDE_HOST_OVERRIDE": "1.2.3.4",
            "CLAUDE_CONFIG_DIR": "/keep",
            "CLAUDE_CODE_USE_BEDROCK": "1",
        }
    )
    assert env["PATH"] == "/bin" and env["CLAUDE_CONFIG_DIR"] == "/keep"
    assert env["CLAUDE_CODE_USE_BEDROCK"] == "1"  # the user's own Claude Code settings stay
    for gone in (
        "TERM_PROGRAM",
        "VSCODE_IPC_HOOK_CLI",
        "CURSOR_TRACE_ID",
        "CLAUDECODE",
        "CLAUDE_CODE_SSE_PORT",
        "CLAUDE_CODE_SESSION_ID",
        "CLAUDE_CODE_CHILD_SESSION",
        "CLAUDE_CODE_IDE_HOST_OVERRIDE",
    ):
        assert gone not in env
