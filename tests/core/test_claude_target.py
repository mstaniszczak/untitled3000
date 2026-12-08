r"""The terminal ↔ bridge seam (``core/claude_target.py``): targets, path mapping, env and
command lines, lock files, transport, prompt sink."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from untitled3000.core.claude_target import (
    AUTH_HEADER,
    ENV_ENABLE,
    ENV_HOST_OVERRIDE,
    ENV_PORT,
    LOCK_RUNNING_IN_WINDOWS,
    LOGIN_SCRIPT,
    LOOPBACK,
    WS_SUBPROTOCOL,
    BridgeEndpoint,
    ClaudeTarget,
    RefusingPromptSink,
    TargetRegistry,
    bridge_env,
    choose_transport,
    launch_spec,
    lock_dir,
    lock_file_content,
    lock_file_path,
    lock_file_text,
    make_target,
    wslenv,
)
from untitled3000.core.paths import PathMapper, PathNotMappable
from untitled3000.platform import IS_WINDOWS

windows_only = pytest.mark.skipif(not IS_WINDOWS, reason="Windows drive paths")
posix_only = pytest.mark.skipif(IS_WINDOWS, reason="native Linux / macOS paths")

ROOT = r"\\wsl.localhost\Ubuntu-22.04\home\marcin\my proj"


def wsl_target(cwd: str | None = None, **kw: object) -> ClaudeTarget:
    return make_target(ROOT, "t1", cwd=cwd, is_windows=True, **kw)  # type: ignore[arg-type]


# == targets ===================================================================================
def test_wsl_project_gives_a_wsl_target_in_its_own_distro() -> None:
    t = wsl_target()
    assert t.kind == "wsl"
    assert t.distro == "Ubuntu-22.04"
    assert t.linux_cwd == "/home/marcin/my proj"
    assert t.target_cwd == "/home/marcin/my proj"
    assert t.mapper == PathMapper("Ubuntu-22.04")
    assert t.workspace_folders == ["/home/marcin/my proj"]
    assert t.pid is None and t.bridge is None and t.lock_file is None


def test_wsl_target_from_the_alias_spelling_and_a_subfolder() -> None:
    t = make_target(
        r"\\wsl$\Ubuntu-22.04\home\marcin\my proj",
        "t2",
        cwd=r"\\wsl$\Ubuntu-22.04\home\marcin\my proj\src",
        is_windows=True,
    )
    assert str(t.project_root) == ROOT
    assert t.linux_cwd == "/home/marcin/my proj/src"
    assert t.workspace_folders == ["/home/marcin/my proj"]


def test_windows_override_on_a_wsl_project() -> None:
    t = wsl_target(kind="windows")
    assert t.kind == "windows" and t.distro is None and t.mapper.identity
    assert t.target_cwd == ROOT


@windows_only
def test_windows_drive_project(tmp_path: Path) -> None:
    t = make_target(tmp_path, "t3")
    assert t.kind == "windows" and t.mapper.identity and t.cwd == tmp_path
    assert t.workspace_folders == [str(tmp_path)]


@windows_only
def test_drive_project_forced_into_a_distro() -> None:
    t = make_target(r"C:\Work\proj", "t4", kind="wsl", distro="Ubuntu")
    assert t.linux_cwd == "/mnt/c/Work/proj"
    assert t.workspace_folders == ["/mnt/c/Work/proj"]
    with pytest.raises(ValueError):
        make_target(r"C:\Work\proj", "t5", kind="wsl")  # which distribution?


@posix_only
def test_posix_project(tmp_path: Path) -> None:
    t = make_target(tmp_path, "t6")
    assert t.kind == "posix" and t.mapper.identity


def test_inconsistent_targets_are_rejected() -> None:
    with pytest.raises(ValueError):
        wsl_target(distro="Debian")  # the path is in Ubuntu
    with pytest.raises(ValueError):
        make_target(ROOT, "x", kind="posix", is_windows=True)
    with pytest.raises(ValueError):
        make_target("/home/me", "x", kind="wsl", distro="Ubuntu", is_windows=False)
    with pytest.raises(ValueError):
        ClaudeTarget(Path(ROOT), "x", "wsl", Path(ROOT), PathMapper())  # no distro / mapper
    with pytest.raises(ValueError):
        ClaudeTarget(Path("/p"), "x", "posix", Path("/p"), PathMapper("Ubuntu"))


def test_with_pid_and_bridge_return_copies() -> None:
    t = wsl_target()
    ep = BridgeEndpoint(41234, "f" * 32)
    t2 = t.with_pid(4711).with_bridge(ep, Path("x.lock"))
    assert t.pid is None and t.bridge is None
    assert (t2.pid, t2.bridge, t2.lock_file) == (4711, ep, Path("x.lock"))
    assert "f" * 32 not in repr(t2)  # the token never shows up in logs


def test_registry() -> None:
    reg = TargetRegistry()
    seen: list[tuple[object, object]] = []
    sub = reg.on_change(lambda old, new: seen.append((old, new)))
    t = wsl_target()
    reg.add(t)
    with pytest.raises(ValueError):
        reg.add(t)
    t2 = t.with_pid(42)
    reg.update(t2)
    assert reg.get("t1") is t2
    assert reg.for_project(r"\\wsl$\Ubuntu-22.04\home\marcin\my proj") == [t2]
    assert reg.for_project(r"\\wsl$\Ubuntu-22.04\home\marcin") == []
    assert reg.for_project(None) == []
    assert reg.remove("t1") is t2
    assert reg.remove("t1") is None
    with pytest.raises(KeyError):
        reg.update(t2)
    assert seen == [(None, t), (t, t2), (t2, None)]
    sub.dispose()
    reg.add(t)
    assert len(seen) == 3
    assert reg.all() == [t]


# == environment / command lines ===============================================================
def test_bridge_env() -> None:
    t = wsl_target()
    assert bridge_env(t) == {}
    t = t.with_bridge(BridgeEndpoint(41234, "secret-token", "172.29.128.1", "172.29.128.1"), None)
    env = bridge_env(t)
    # a WSL target is told the host: claude's own guess may be the LAN router (mirrored)
    assert env == {ENV_PORT: "41234", ENV_ENABLE: "true", ENV_HOST_OVERRIDE: "172.29.128.1"}
    assert "secret-token" not in json.dumps(env)


def test_bridge_env_native_has_no_host_override(tmp_path: Path) -> None:
    t = make_target(tmp_path, "n1").with_bridge(BridgeEndpoint(5, "tok"), None)
    assert bridge_env(t) == {ENV_PORT: "5", ENV_ENABLE: "true"}


def test_wsl_launch_env_on_the_command_line() -> None:
    t = wsl_target().with_bridge(BridgeEndpoint(41234, "tok"), None)
    spec = launch_spec(
        t, ["claude", "--continue"], base_env={"PATH": "C:\\x"}, env={"FOO": "a b"}, wsl_exe="W"
    )
    assert spec.argv == (
        "W",
        "-d",
        "Ubuntu-22.04",
        "--cd",
        "/home/marcin/my proj",
        "--exec",
        "env",
        "FOO=a b",
        f"{ENV_PORT}=41234",
        f"{ENV_ENABLE}=true",
        f"{ENV_HOST_OVERRIDE}=127.0.0.1",
        "sh",
        "-c",
        LOGIN_SCRIPT,
        "u3k",
        "claude",
        "--continue",
    )
    assert spec.cwd is None
    assert spec.env == {"PATH": "C:\\x", "WSL_UTF8": "1"}  # nothing leaks into WSLENV
    assert spec.display == "wsl.exe -d Ubuntu-22.04 --cd '/home/marcin/my proj' claude --continue"


def test_wsl_launch_via_wslenv_and_without_login_shell() -> None:
    t = wsl_target().with_bridge(BridgeEndpoint(5000, "tok"), None)
    spec = launch_spec(
        t,
        ["claude"],
        base_env={"WSLENV": "USERPROFILE/p:CLAUDE_CODE_SSE_PORT/u"},
        env_via="wslenv",
        login=False,
    )
    assert spec.argv[-3:] == ("/home/marcin/my proj", "--exec", "claude")
    assert spec.env[ENV_PORT] == "5000" and spec.env[ENV_ENABLE] == "true"
    assert spec.env["WSLENV"] == (
        "USERPROFILE/p:CLAUDE_CODE_SSE_PORT/u:ENABLE_IDE_INTEGRATION/u"
        ":CLAUDE_CODE_IDE_HOST_OVERRIDE/u"
    )


def test_wsl_shell_profile_is_the_login_shell() -> None:
    t = wsl_target().with_bridge(BridgeEndpoint(5000, "tok"), None)
    spec = launch_spec(t, None, base_env={})
    assert spec.argv == ("wsl.exe", "-d", "Ubuntu-22.04", "--cd", "/home/marcin/my proj")
    assert spec.env["WSLENV"] == f"{ENV_PORT}/u:{ENV_ENABLE}/u:{ENV_HOST_OVERRIDE}/u"
    # no bridge, no extra variables: WSLENV is left alone
    assert "WSLENV" not in launch_spec(wsl_target(), None, base_env={}).env


def test_native_launch_puts_the_env_into_the_block(tmp_path: Path) -> None:
    t = make_target(tmp_path, "n1")
    t = t.with_bridge(BridgeEndpoint(6000, "tok"), None)
    spec = launch_spec(t, ["claude"], base_env={"PATH": "p", ENV_PORT: "1"}, env={"X": "1"})
    assert spec.argv == ("claude",)
    assert spec.env == {"PATH": "p", ENV_PORT: "6000", ENV_ENABLE: "true", "X": "1"}
    assert spec.cwd == tmp_path
    with pytest.raises(ValueError):
        launch_spec(t, None, base_env={})


def test_login_script_hands_arguments_through() -> None:
    # sh -c LOGIN_SCRIPT u3k claude a → $SHELL -l -i -c 'exec "$0" "$@"' claude a
    assert LOGIN_SCRIPT.startswith('exec "${SHELL:-/bin/sh}" -l -i -c ')
    assert LOGIN_SCRIPT.endswith('"$@"')


def test_wslenv_merges_without_duplicates() -> None:
    assert wslenv(["A", "B"]) == "A/u:B/u"
    assert wslenv(["A", "B"], "A/p::C") == "A/p:C:B/u"
    assert wslenv([], "") == ""


# == lock files ================================================================================
def test_lock_dir_windows(tmp_path: Path) -> None:
    t = ClaudeTarget(tmp_path, "w", "windows", tmp_path, PathMapper())
    assert lock_dir(t, home=tmp_path) == tmp_path / ".claude" / "ide"
    assert lock_file_path(t, 41234, home=tmp_path) == tmp_path / ".claude" / "ide" / "41234.lock"
    assert lock_dir(t).parent.parent == Path.home()
    assert lock_dir(t, config_dir=str(tmp_path / "cfg")) == tmp_path / "cfg" / "ide"


def test_lock_dir_posix(tmp_path: Path) -> None:
    t = ClaudeTarget(tmp_path, "p", "posix", tmp_path, PathMapper())
    assert lock_file_path(t, 7, home=tmp_path) == tmp_path / ".claude" / "ide" / "7.lock"


@windows_only  # a WSL distribution's lock folder is a Windows UNC path
def test_lock_dir_wsl_is_inside_the_distro() -> None:
    t = wsl_target()
    assert str(lock_file_path(t, 41234, linux_home="/home/marcin")) == (
        r"\\wsl.localhost\Ubuntu-22.04\home\marcin\.claude\ide\41234.lock"
    )
    assert str(lock_dir(t, linux_home="/root")) == r"\\wsl.localhost\Ubuntu-22.04\root\.claude\ide"
    assert str(lock_dir(t, config_dir="/opt/claude cfg")) == (
        r"\\wsl.localhost\Ubuntu-22.04\opt\claude cfg\ide"
    )
    with pytest.raises(ValueError):
        lock_dir(t)  # $HOME of the distribution unknown
    with pytest.raises(ValueError):
        lock_dir(t, linux_home="home/marcin")


def test_lock_file_content_uses_target_paths() -> None:
    t = wsl_target().with_bridge(BridgeEndpoint(41234, "ab" * 16), None)
    data = lock_file_content(t, editor_pid=999)
    assert data == {
        "pid": 999,
        "workspaceFolders": ["/home/marcin/my proj"],
        "ideName": "Untitled 3000",
        "transport": "ws",
        "authToken": "ab" * 16,
        LOCK_RUNNING_IN_WINDOWS: True,  # WSL claude: keep the lock despite the Windows pid
    }
    assert json.loads(lock_file_text(t, editor_pid=999)) == data
    off = lock_file_content(t, editor_pid=999, running_in_windows=False)
    assert LOCK_RUNNING_IN_WINDOWS not in off
    with pytest.raises(ValueError):
        lock_file_content(wsl_target(), editor_pid=1)  # no bridge yet
    assert AUTH_HEADER == "x-claude-code-ide-authorization"
    assert WS_SUBPROTOCOL == "mcp"


def test_lock_file_content_native_has_no_windows_flag(tmp_path: Path) -> None:
    t = make_target(tmp_path, "n1").with_bridge(BridgeEndpoint(5, "tok"), None)
    data = lock_file_content(t, editor_pid=1)
    assert LOCK_RUNNING_IN_WINDOWS not in data
    assert lock_file_content(t, editor_pid=1, running_in_windows=True)[LOCK_RUNNING_IN_WINDOWS]


# == transport =================================================================================
@pytest.mark.parametrize(
    ("kind", "mode", "ip", "bind"),
    [
        ("windows", None, None, LOOPBACK),
        ("posix", None, None, LOOPBACK),
        ("windows", "nat", "172.20.0.1", LOOPBACK),  # the mode only matters for WSL
        ("wsl", "mirrored", None, LOOPBACK),
        ("wsl", "Mirrored", "172.20.0.1", LOOPBACK),
        ("wsl", "nat", "172.20.0.1", "172.20.0.1"),
        ("wsl", None, "172.20.0.1", "172.20.0.1"),  # unknown mode: the host address
        ("wsl", "virtioproxy", "10.0.0.1", "10.0.0.1"),
        ("wsl", "nat", " fd00::1 ", "fd00::1"),
        ("wsl", "nat", None, None),
        ("wsl", "nat", "", None),
        ("wsl", "nat", "0.0.0.0", None),  # never all interfaces
        ("wsl", "nat", "::", None),
        ("wsl", "nat", "127.0.0.1", None),  # not reachable from a NAT VM
        ("wsl", "nat", "255.255.255.255", None),
        ("wsl", "nat", "224.0.0.1", None),
        ("wsl", "nat", "gateway", None),
        ("wsl", "none", "172.20.0.1", None),
    ],
)
def test_transport_decision_table(kind: str, mode: str | None, ip: str | None, bind: str | None):
    t = choose_transport(kind, networking_mode=mode, host_ip=ip)  # type: ignore[arg-type]
    assert t.bind_host == bind
    assert t.connect_host == bind
    assert t.ok is (bind is not None)
    assert t.reason


# == prompt sink ===============================================================================
def test_refusing_prompt_sink() -> None:
    sink = RefusingPromptSink()
    res = sink.send_when_idle(wsl_target(), "Explain this function")
    assert res.status == "refused" and res.reason
    assert sink.calls == [("t1", "Explain this function")]


def test_mention_ref_like_claude_codes_own_at_mention() -> None:
    from untitled3000.core.claude_target import mention_ref

    t = wsl_target()
    assert mention_ref(t, ROOT + r"\src\a.py", 63, 81) == "@src/a.py#L64-82"
    assert mention_ref(t, ROOT + r"\src\a.py", 4, 4) == "@src/a.py#L5"
    assert mention_ref(t, ROOT + r"\src\a.py") == "@src/a.py"
    outside = r"\\wsl.localhost\Ubuntu-22.04\etc\hosts"
    assert mention_ref(t, outside, 0, 1) == "@/etc/hosts#L1-2"
    assert mention_ref(t, ROOT + r"\my file.py", 0) == '@"my file.py"#L1'
    with pytest.raises(PathNotMappable):
        mention_ref(t, r"\\wsl.localhost\Other\x.py", 0)


@windows_only
def test_mention_ref_windows_paths() -> None:
    from untitled3000.core.claude_target import mention_ref

    t = make_target(r"D:\work\proj", "t1")
    assert mention_ref(t, r"D:\work\proj\notifications\rendering.py", 63, 81) == (
        "@notifications/rendering.py#L64-82"
    )
    assert mention_ref(t, r"C:\other\x.py", 0) == "@C:/other/x.py#L1"


def test_registry_active_target() -> None:
    reg = TargetRegistry()
    root = Path.cwd()
    changes: list[Path] = []
    reg.on_active_change(changes.append)
    assert reg.active_for(root) is None and reg.chosen_for(root) is None
    a, b = make_target(root, "a"), make_target(root, "b")
    reg.add(a)
    reg.add(b)
    assert reg.active_for(root) is b  # the newest until one is chosen
    assert reg.chosen_for(root) is None
    assert reg.set_active("a") and not reg.set_active("a") and not reg.set_active("nope")
    assert reg.active_for(root) is a and reg.chosen_for(root) is a
    assert len(changes) == 1
    reg.remove("a")  # the active one ended: back to the newest, listeners told
    assert reg.active_for(root) is b and reg.chosen_for(root) is None
    assert len(changes) == 2
    reg.remove("b")
    assert reg.active_for(root) is None


def test_config_dir_label() -> None:
    from dataclasses import replace

    from untitled3000.core.claude_target import config_dir_label, make_target

    t = make_target(Path.home(), "t1")
    assert config_dir_label(t) == "config: default (~/.claude)"
    t = replace(t, config_dir="~/.claude-cp")
    assert config_dir_label(t) == "config: ~/.claude-cp"
    assert config_dir_label(t.with_pid(7)) == "config: ~/.claude-cp"  # kept by the copies
    assert config_dir_label(replace(t, config_inherited=True)) == "config: ~/.claude-cp (inherited)"
