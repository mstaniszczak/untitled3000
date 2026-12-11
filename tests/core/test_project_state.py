"""Per-project local state (``core/project_state.py``): where it lives, the self-ignoring
folder, signed sessions, choosing between two copies, moved projects and foreign sessions."""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from untitled3000.core import project_state as ps
from untitled3000.core.paths import normalize_path
from untitled3000.core.session import GroupState, Session, SidebarState, ViewState, WindowGeometry
from untitled3000.core.window_session import FloatingWindowState, floating_windows, set_windows
from untitled3000.platform import IS_WINDOWS


def local(_p: Any) -> ps.PathClass:
    return "local"


def remote(_p: Any) -> ps.PathClass:
    return "remote"


# --- locations ----------------------------------------------------------------------------------


def test_local_dir_and_membership(tmp_path: Path) -> None:
    root = normalize_path(tmp_path / "proj")
    assert ps.local_dir(root) == root / ".untitled" / "local"
    assert ps.is_local_state_path(root / ".untitled" / "local", root)
    assert ps.is_local_state_path(root / ".untitled" / "local" / "session.json", root)
    assert not ps.is_local_state_path(root / ".untitled" / "project.json", root)
    assert not ps.is_local_state_path(root / ".untitled" / "localx", root)
    assert ps.is_local_state_rel(".untitled/local")
    assert ps.is_local_state_rel(".untitled/local/plugin-storage/x.json")
    assert not ps.is_local_state_rel(".untitled/launch.json")
    assert not ps.is_local_state_rel("src/.untitled/localx")


def test_eligible_only_for_local_folders_that_are_not_broad(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    assert ps.eligible(proj, path_class=local)
    assert not ps.eligible(None, path_class=local)
    assert not ps.eligible(proj, path_class=remote)  # share, mapped network drive
    home = tmp_path / "home"
    assert not ps.eligible(home, path_class=local, home=home)  # the home folder
    assert not ps.eligible(tmp_path, path_class=local, home=home)  # above it
    assert not ps.eligible(Path(Path.cwd().anchor), path_class=local)  # a drive / fs root
    assert ps.eligible(home / "code" / "p", path_class=local, home=home)


@pytest.mark.skipif(not IS_WINDOWS, reason="Windows path classes")
def test_eligible_classifies_real_windows_paths() -> None:
    assert not ps.eligible(r"\\server\share\p")


@pytest.mark.skipif(not IS_WINDOWS, reason="WSL paths are Windows paths")
def test_a_wsl_project_holds_its_state_but_not_a_broad_wsl_folder() -> None:
    # WSL is "remote" for change notifications, yet it is this machine's disk
    assert ps.eligible(r"\\wsl.localhost\Ubuntu\home\me\p", path_class=remote)
    assert ps.eligible(r"\\wsl$\Ubuntu\home\me\p", path_class=remote)
    assert ps.eligible("//wsl.localhost/Ubuntu/srv/app", path_class=remote)
    for broad in ("", "home", r"home\me", "root"):
        assert not ps.eligible("\\\\wsl.localhost\\Ubuntu\\" + broad, path_class=remote)
    assert not ps.eligible(r"\\server\share\p", path_class=remote)


def test_ensure_local_dir_writes_a_self_ignoring_gitignore(tmp_path: Path) -> None:
    root = tmp_path / "proj"
    root.mkdir()
    d = ps.ensure_local_dir(root)
    assert d == normalize_path(root) / ".untitled" / "local"
    text = (d / ".gitignore").read_text(encoding="utf-8")
    assert "*" in text.splitlines()
    (d / ".gitignore").write_text("# mine\n*\n!keep\n", encoding="utf-8")
    ps.ensure_local_dir(root)  # an existing .gitignore is left alone
    assert (d / ".gitignore").read_text(encoding="utf-8") == "# mine\n*\n!keep\n"
    assert not (root / ".gitignore").exists()  # the project's own is never touched


def test_gitignore_is_created_in_place_without_a_temp_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "proj"
    root.mkdir()
    opened: list[str] = []
    real_open = os.open

    def spy(path: Any, flags: int, *a: Any, **kw: Any) -> int:
        if Path(path).parent.name == "local":
            opened.append(Path(path).name)
            assert flags & os.O_EXCL
        return real_open(path, flags, *a, **kw)

    monkeypatch.setattr(os, "open", spy)
    d = ps.ensure_local_dir(root)
    assert opened == [".gitignore"]  # the only file ever created there, never a temp file
    assert sorted(p.name for p in d.iterdir()) == [".gitignore"]
    assert (d / ".gitignore").read_text(encoding="utf-8") == ps.GITIGNORE_TEXT


def test_an_empty_gitignore_left_by_a_crash_is_repaired(tmp_path: Path) -> None:
    root = tmp_path / "proj"
    root.mkdir()
    d = ps.ensure_local_dir(root)
    (d / ".gitignore").write_bytes(b"")
    ps.ensure_local_dir(root)
    assert (d / ".gitignore").read_text(encoding="utf-8") == ps.GITIGNORE_TEXT


def test_a_linked_gitignore_is_never_written_through(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "proj"
    d = ps.local_dir(root)
    d.mkdir(parents=True)
    (d / ".gitignore").write_bytes(b"")
    # stands in for a link to an empty file elsewhere (making one needs a privilege on Windows)
    monkeypatch.setattr(ps.platform, "is_redirected", lambda p: Path(p).name == ".gitignore")
    ps.ensure_local_dir(root)
    assert (d / ".gitignore").read_bytes() == b""


def test_concurrent_callers_leave_one_complete_gitignore(tmp_path: Path) -> None:
    from concurrent.futures import ThreadPoolExecutor

    root = tmp_path / "proj"
    root.mkdir()
    with ThreadPoolExecutor(8) as pool:
        for f in [pool.submit(ps.ensure_local_dir, root) for _ in range(16)]:
            f.result()
    d = ps.local_dir(root)
    assert sorted(p.name for p in d.iterdir()) == [".gitignore"]
    assert (d / ".gitignore").read_text(encoding="utf-8") == ps.GITIGNORE_TEXT


def test_a_redirected_local_folder_still_refuses_the_gitignore(tmp_path: Path) -> None:
    root = tmp_path / "proj"
    root.mkdir()
    local_d = normalize_path(root) / ".untitled" / "local"
    with pytest.raises(OSError, match="link or junction"):
        ps.ensure_local_dir(root, is_redirected=lambda p: Path(p) == local_d)
    assert not (local_d / ".gitignore").exists()


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_git_never_sees_the_local_folder(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    env = {
        **os.environ,
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
    }

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=root, env=env, capture_output=True, text=True, check=True
        ).stdout

    git("init", "-q")
    (root / ".untitled").mkdir()
    (root / ".untitled" / "project.json").write_text("{}\n", encoding="utf-8")
    d = ps.ensure_local_dir(root)
    (d / "session.json").write_text("{}\n", encoding="utf-8")
    (d / "plugin-storage").mkdir()
    (d / "plugin-storage" / "x.json").write_text("{}\n", encoding="utf-8")
    status = git("status", "--porcelain", "--untracked-files=all")
    assert status.splitlines() == ["?? .untitled/project.json"]  # committable, local/ not
    git("add", "-A")
    staged = git("diff", "--cached", "--name-only").split()
    assert staged == [".untitled/project.json"]


# --- signing ------------------------------------------------------------------------------------


def test_signed_documents_verify_and_tampering_is_seen(tmp_path: Path) -> None:
    signer = ps.StateSigner(tmp_path / "data" / ps.KEY_FILE)
    doc: dict[str, Any] = {"version": 1, "groups": [], "misc": {"x": [1, 2.5, "ą"]}}
    sig = signer.sign(doc)
    assert sig is not None and sig.startswith("hmac-sha256:")
    signed = {**doc, ps.SIGNATURE_KEY: sig}
    assert signer.verify(signed)
    assert ps.StateSigner(tmp_path / "data" / ps.KEY_FILE).verify(signed)  # key persisted
    assert not signer.verify(doc)  # unsigned
    assert not signer.verify({**signed, "misc": {"x": [1, 2.5, "a"]}})
    assert not signer.verify({**signed, ps.SIGNATURE_KEY: "hmac-sha256:00"})
    assert not signer.verify({**signed, ps.SIGNATURE_KEY: 5})
    assert not signer.verify({**signed, ps.SIGNATURE_KEY: "hmac-sha256:ą\ud800"})  # total
    other = ps.StateSigner(tmp_path / "other" / ps.KEY_FILE)  # another installation
    assert not other.verify(signed)
    assert not (tmp_path / "other" / ps.KEY_FILE).exists()  # verifying never makes a key


def test_signature_survives_a_json_round_trip(tmp_path: Path) -> None:
    import json

    signer = ps.StateSigner(tmp_path / ps.KEY_FILE)
    doc: dict[str, Any] = {"saved_at": 1764720000.123456, "ratios": [0.1, 1 / 3], "n": None}
    doc[ps.SIGNATURE_KEY] = signer.sign(doc)
    again = json.loads(json.dumps(doc, indent=2, ensure_ascii=False))
    assert signer.verify(again)


def test_non_string_keys_verify_after_the_round_trip(tmp_path: Path) -> None:
    import json

    signer = ps.StateSigner(tmp_path / ps.KEY_FILE)
    # plugin-supplied state (web panes, tree views) may use int keys, mixed with str ones
    doc: dict[str, Any] = {"misc": {"web_panes": {1: "x", "a": {2: [3], "b": (4, 5)}}}}
    doc[ps.SIGNATURE_KEY] = signer.sign(doc)
    assert signer.verify(json.loads(json.dumps(doc, indent=2, ensure_ascii=False)))


def test_an_existing_key_is_used_and_a_broken_one_signs_nothing(tmp_path: Path) -> None:
    key = tmp_path / ps.KEY_FILE
    key.write_text("ab" * 32 + "\n", encoding="ascii")
    a, b = ps.StateSigner(key), ps.StateSigner(key)
    doc = {"v": 1}
    assert b.verify({**doc, ps.SIGNATURE_KEY: a.sign(doc)})
    assert key.read_text(encoding="ascii").strip() == "ab" * 32  # not replaced
    bad = tmp_path / "bad.key"
    bad.write_text("not a key", encoding="ascii")
    # young: maybe another process's create in progress — nothing signed, file left alone
    assert ps.StateSigner(bad).sign(doc) is None
    assert bad.read_text(encoding="ascii") == "not a key"
    blocked = tmp_path / "file"
    blocked.write_text("x", encoding="ascii")
    assert ps.StateSigner(blocked / ps.KEY_FILE).sign(doc) is None  # cannot create: unsigned


@pytest.mark.parametrize("content", ["", "ab" * 10, "not a key at all"])
def test_an_invalid_old_key_file_heals_atomically(tmp_path: Path, content: str) -> None:
    key = tmp_path / ps.KEY_FILE
    key.write_text(content, encoding="ascii")  # e.g. a crash between create and write
    os.utime(key, (1, 1))
    signer = ps.StateSigner(key)
    doc = {"v": 1}
    sig = signer.sign(doc)
    assert sig is not None and sig.startswith("hmac-sha256:")
    assert len(key.read_text(encoding="ascii").strip()) == 64
    assert ps.StateSigner(key).verify({**doc, ps.SIGNATURE_KEY: sig})  # the key on disk
    assert [p.name for p in tmp_path.iterdir()] == [ps.KEY_FILE]  # no temp file left


# --- LocalState ---------------------------------------------------------------------------------


def test_local_state_locations_trust_and_sticky_fallback(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    trusted: set[Path] = set()
    st = ps.LocalState(tmp_path / "data", is_trusted=lambda r: r in trusted, path_class=local)
    root = normalize_path(tmp_path / "proj")
    assert st.session_file(None) is None
    assert st.session_file(root) == root / ".untitled" / "local" / "session.json"
    assert st.storage_file(root, "demo") is None  # not trusted: the data folder
    trusted.add(root)
    assert st.storage_file(root, "demo") == root / ".untitled/local/plugin-storage/demo.json"
    with caplog.at_level(logging.WARNING, logger="untitled3000.core.project_state"):
        st.failed(root, PermissionError("read-only"))
        st.failed(root, PermissionError("read-only"))
    assert len([r for r in caplog.records if "user data folder" in r.getMessage()]) == 1
    assert st.session_file(root) is None and st.storage_file(root, "demo") is None
    remote_state = ps.LocalState(tmp_path / "data", is_trusted=lambda r: True, path_class=remote)
    assert remote_state.session_file(root) is None
    assert remote_state.storage_file(root, "demo") is None


def test_a_failing_trust_check_counts_as_untrusted(tmp_path: Path) -> None:
    def boom(_r: Path) -> bool:
        raise RuntimeError("broken")

    st = ps.LocalState(tmp_path, is_trusted=boom, path_class=local)
    assert not st.is_trusted(tmp_path / "p")


# --- choosing a copy ----------------------------------------------------------------------------


def test_choose_the_newer_copy_the_projects_on_a_tie() -> None:
    p, d = {"saved_at": 10.0}, {"saved_at": 5}
    assert ps.choose(None, None, own=True) is None
    assert ps.choose(p, None, own=True) == "project"
    assert ps.choose(None, d, own=True) == "data"
    assert ps.choose(p, d, own=True) == "project"
    assert ps.choose({"saved_at": 1}, d, own=True) == "data"  # a fallback write / older editor
    assert ps.choose({"saved_at": 5}, d, own=True) == "project"
    assert ps.choose({}, {}, own=True) == "project"
    assert ps.choose({"saved_at": "x"}, {"saved_at": True}, own=True) == "project"


def test_a_foreign_project_copy_never_beats_the_data_copy() -> None:
    d = {"saved_at": 5}
    for p in ({"saved_at": 9e15}, {"saved_at": 10.0}, {}):
        assert ps.choose(p, d, own=False) == "data"
    assert ps.choose({"saved_at": 9e15}, None, own=False) == "project"  # nothing else


def test_saved_at_is_total_and_never_in_the_future() -> None:
    now = 1_800_000_000.0
    assert ps.saved_at({"saved_at": now - 5}, now=now) == now - 5
    assert ps.saved_at({"saved_at": now + 60}, now=now) == now + 60  # a small skew is fine
    for bad in (9e15, 10**400, float("inf"), float("nan"), -1, True, "1", None, [1]):
        assert ps.saved_at({"saved_at": bad}, now=now) == 0.0
    assert ps.saved_at(None) == 0.0
    # an own copy with a time stamp from the future counts as the oldest
    assert ps.choose({"saved_at": 9e15}, {"saved_at": 5}, own=True) == "data"


def test_buffers_key_is_a_folder_name_never_a_path() -> None:
    assert ps.buffers_key({"buffers_key": "proj-0123456789"}) == "proj-0123456789"
    assert ps.buffers_key({"buffers_key": "__scratch__"}) == "__scratch__"
    for bad in ("../x-0123456789", "a/b-0123456789", "C:-0123456789", "", 5, None, "X-01234"):
        assert ps.buffers_key({"buffers_key": bad}) is None


# --- moved projects -----------------------------------------------------------------------------


def _session(root: Path, tabs: list[ViewState], **kw: Any) -> Session:
    return Session(project_root=root, groups=[GroupState(tabs)], **kw)


def test_rebase_moves_tab_paths_below_the_old_root(tmp_path: Path) -> None:
    old, new = normalize_path(tmp_path / "old"), normalize_path(tmp_path / "new")
    elsewhere = normalize_path(tmp_path / "lib" / "x.py")
    s = _session(
        new,
        [
            ViewState(path=old / "src" / "a.py"),
            ViewState(path=elsewhere),
            ViewState(untitled_id="1", buffer_id="b1"),
        ],
    )
    set_windows(s, [_window(ViewState(path=old / "b.py"))])
    assert ps.rebase(s, str(old), new) == 2
    assert [v.path for v in s.groups[0].tabs] == [new / "src" / "a.py", elsewhere, None]
    [w] = floating_windows(s)
    assert [v.path for v in w.views()] == [new / "b.py"]
    assert ps.rebase(s, str(new), new) == 0


def test_rebase_a_session_saved_on_another_system(tmp_path: Path) -> None:
    # saved on Linux / macOS, opened here (on Windows Path("/x/a.py") is "\x\a.py")
    new = normalize_path(tmp_path / "new")
    s = _session(new, [ViewState(path=Path("/somewhere/else/src/a.py"))])
    assert ps.rebase(s, "/somewhere/else", new) == 1
    assert s.groups[0].tabs[0].path == new / "src" / "a.py"
    w = _session(new, [ViewState(path=Path("C:\\old\\proj\\b.py"))])  # saved on Windows
    assert ps.rebase(w, "C:\\old\\proj", new) == 1
    assert w.groups[0].tabs[0].path == new / "b.py"


def _window(*tabs: ViewState) -> FloatingWindowState:
    return FloatingWindowState(WindowGeometry(0, 0, 400, 300), [GroupState(list(tabs))], 0)


# --- foreign sessions ---------------------------------------------------------------------------


def test_sanitize_foreign_keeps_views_only(tmp_path: Path) -> None:
    root = normalize_path(tmp_path / "repo")
    inside = ViewState(
        path=root / "a.py",
        selections=[(3, 3)],
        folded_lines=[2],
        plugin_state={"sql": {"connection": "prod"}},
        preview={"provider": "markdown", "layout": "split"},
    )
    outside_clean = ViewState(path=normalize_path(tmp_path / "secret.txt"))
    outside_dirty = ViewState(path=Path(r"\\evil\share\x.py"), buffer_id="b9", dirty=True)
    traversal = ViewState(path=root / ".." / "other" / "y.py")
    untitled = ViewState(untitled_id="2", buffer_id="b2", dirty=True)
    s = _session(
        root,
        [inside, outside_clean, outside_dirty, traversal, untitled],
        sidebar=SidebarState(expanded=["src", "../up", "", "C:/x", "a/b"]),
        misc={
            "pane_layout": "layout2|name=terminal;state=1|",
            "tab_layout": {"split": "x"},
            "debug": {"last_config": "run"},
            "web_panes": {"p.x": {}},
            "tree_views": {"p.t": {}},
            "future_feature": 1,
        },
    )
    set_windows(s, [_window(ViewState(path=normalize_path(tmp_path / "w.py")))])
    dropped = ps.sanitize_foreign(s, root)
    assert set(s.misc) <= ps.FOREIGN_MISC_KEEP
    assert "tab_layout" in s.misc and "windows" not in s.misc  # the window had nothing left
    assert {"pane_layout", "debug", "web_panes", "tree_views", "future_feature"} <= set(dropped)
    tabs = s.groups[0].tabs
    assert [t.path for t in tabs] == [root / "a.py", None, None]
    assert tabs[0].selections == [(3, 3)] and tabs[0].folded_lines == [2]
    assert tabs[0].plugin_state == {} and tabs[0].preview is None
    assert tabs[1].display_name == "recovered-b9" and tabs[1].buffer_id == "b9"  # text kept
    assert tabs[2].buffer_id == "b2"
    expected = ["src", "a/b"] if IS_WINDOWS else ["src", "C:/x", "a/b"]
    assert s.sidebar.expanded == expected


def test_sanitize_foreign_drops_preview_only_and_fake_titles(tmp_path: Path) -> None:
    root = normalize_path(tmp_path / "repo")
    tab = ViewState(path=root / "secret.py", display_name="readme.md", preview_only="p.sqlite")
    s = _session(root, [tab])
    set_windows(s, [_window(ViewState(path=root / "f.db", preview_only="p.sqlite"))])
    ps.sanitize_foreign(s, root)
    [v] = s.groups[0].tabs
    assert v.preview_only is None and v.display_name == "secret.py"
    [w] = floating_windows(s)
    assert [x.preview_only for x in w.views()] == [None]


def test_sanitize_foreign_keeps_floating_windows_inside_the_project(tmp_path: Path) -> None:
    root = normalize_path(tmp_path / "repo")
    s = _session(root, [ViewState(path=root / "m.py")])
    set_windows(s, [_window(ViewState(path=root / "f.py", plugin_state={"p": {"a": 1}}))])
    ps.sanitize_foreign(s, root)
    [w] = floating_windows(s)
    [v] = w.views()
    assert v.path == root / "f.py" and v.plugin_state == {}


def test_history_dir_follows_the_session_rules(tmp_path: Path) -> None:
    root = normalize_path(tmp_path / "proj")
    st = ps.LocalState(tmp_path / "data", path_class=local)
    want = root / ".untitled" / "local" / "history"
    assert st.history_dir(None, writing=True) is None
    assert st.history_dir(root, writing=True) == want
    assert st.history_dir(root, writing=False) == want
    st.failed(root, PermissionError("read-only"))
    assert st.history_dir(root, writing=True) is None  # no more writes ...
    assert st.history_dir(root, writing=False) == want  # ... reading still looks there
    remote_state = ps.LocalState(tmp_path / "data", path_class=remote)
    assert remote_state.history_dir(root, writing=False) is None
    linked = ps.LocalState(tmp_path / "data", path_class=local, is_redirected=lambda p: True)
    assert linked.history_dir(root, writing=False) is None


def test_store_dir_checks_its_folder_and_files_for_links(tmp_path: Path) -> None:
    root = normalize_path(tmp_path / "proj")
    local_root = root / ".untitled" / "local"
    want = local_root / "store"
    st = ps.LocalState(tmp_path / "data", path_class=local)
    assert st.store_dir(root, "store", writing=True) == want
    assert st.store_dir(None, "store", writing=False) is None

    def linked_at(target: Path) -> ps.LocalState:
        return ps.LocalState(
            tmp_path / "data", path_class=local, is_redirected=lambda p: Path(p) == target
        )

    assert linked_at(want).store_dir(root, "store", writing=False) is None
    assert linked_at(local_root).store_dir(root, "store", writing=True) is None
    assert linked_at(want / "x.db").store_dir(root, "store", writing=True) == want
    assert linked_at(want / "x.db").store_dir(root, "store", writing=True, files=("x.db",)) is None
    st.failed(root, PermissionError("read-only"))
    assert st.store_dir(root, "store", writing=True) is None
    assert st.store_dir(root, "store", writing=False) == want


def _w(s: str) -> str:
    """A Windows spelling written with "/" (avoids a wall of backslashes)."""
    return s.replace("/", chr(92))


_WSL_ROOT = _w("//wsl.localhost/Ubuntu/home/me/p")
_OK = _WSL_ROOT + _w("/ok.py")


@pytest.mark.skipif(not IS_WINDOWS, reason="WSL paths are Windows paths")
def test_a_wsl_projects_session_keeps_its_tabs_through_sanitize_foreign() -> None:
    root = normalize_path(_WSL_ROOT)
    names = [_WSL_ROOT + _w("/a.py"), _WSL_ROOT + _w("/src/b.py")]
    s = _session(root, [ViewState(path=Path(n)) for n in names])
    set_windows(s, [_window(ViewState(path=Path(_OK)))])
    ps.sanitize_foreign(s, root)
    assert [str(v.path) for v in s.groups[0].tabs] == names
    [w] = floating_windows(s)
    assert [str(v.path) for v in w.views()] == [_OK]


@pytest.mark.skipif(not IS_WINDOWS, reason="WSL paths are Windows paths")
@pytest.mark.parametrize(
    "path",
    [
        _w("//wsl$/Ubuntu/home/me/p/a.py"),
        _w("//?/UNC/wsl.localhost/Ubuntu/home/me/p/a.py"),
        _w("//?/UNC/wsl$/Ubuntu/home/me/p/a.py"),
        _w("//wsl.localhost/Ubuntu/home/me/p/../q/a.py"),
        _w("//wsl.localhost/Ubuntu/home/me/p/../../../etc/passwd"),
        _w("//wsl.localhost/Debian/home/me/p/a.py"),
        _w("//wsl.localhost/Ubuntu/home/me/q/a.py"),
        _w("//wsl.localhost/Ubuntu/home/me/pp/a.py"),
        _w("//wsl.localhost/Ubuntu/etc/passwd"),
        _w("//wsl.localhost/Ubuntu/home/me/p/CON"),
        _w("//wsl.localhost/Ubuntu/home/me/p/NUL.txt"),
        _w("//wsl.localhost/Ubuntu/home/me/p/a.py:stream"),
        _w("//server/share/a.py"),
        _w("//./COM1"),
        _w("//?/C:/a.py"),
        _w("C:/a.py"),
    ],
)
def test_a_wsl_projects_session_drops_hostile_tab_spellings(path: str) -> None:
    root = normalize_path(_WSL_ROOT)
    s = _session(root, [ViewState(path=Path(_OK)), ViewState(path=Path(path))])
    ps.sanitize_foreign(s, root)
    assert [str(v.path) for v in s.groups[0].tabs] == [_OK]


@pytest.mark.skipif(not IS_WINDOWS, reason="UNC paths are Windows paths")
def test_a_non_wsl_projects_session_still_refuses_every_wsl_and_unc_tab(tmp_path: Path) -> None:
    root = normalize_path(tmp_path / "repo")
    bad = [_OK, _w("//server/share/a.py"), _w("//?/C:/a.py")]
    s = _session(root, [ViewState(path=root / "ok.py"), *(ViewState(path=Path(b)) for b in bad)])
    ps.sanitize_foreign(s, root)
    assert [v.path for v in s.groups[0].tabs] == [root / "ok.py"]
