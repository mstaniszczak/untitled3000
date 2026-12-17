from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from untitled3000.core import jsonstore
from untitled3000.core.session import (
    SCRATCH_KEY,
    GlobalState,
    GroupState,
    LayoutState,
    Session,
    SessionStore,
    SidebarState,
    ViewState,
    WindowGeometry,
    _legacy_session_key,  # pyright: ignore[reportPrivateUsage]
    is_valid_buffer_id,
    session_key,
)
from untitled3000.core.textfile import TextFormat
from untitled3000.core.undo_journal import JournalSnapshot
from untitled3000.platform import IS_WINDOWS


def sample_session(root: Path) -> Session:
    v1 = ViewState(
        path=root / "src" / "main.py",
        display_name="main.py",
        syntax="python",
        selections=[(10, 12), (40, 40)],
        first_visible_line=3,
        folded_lines=[5, 20],
    )
    v2 = ViewState(
        path=root / "notes ąę.md",
        display_name="notes ąę.md",
        syntax="markdown",
        encoding="cp1250",
        eol="\r\n",
        dirty=True,
        buffer_id="b2",
        disk_mtime_ns=1_700_000_000_123_456_789,
        disk_size=42,
    )
    v3 = ViewState(
        untitled_id="u1", display_name="untitled-1", dirty=True, buffer_id="u1", bom=True
    )
    return Session(
        project_root=root,
        groups=[GroupState([v1, v2], active=1), GroupState([v3])],
        active_group=1,
        layout=LayoutState("vertical", [0.6, 0.4]),
        sidebar=SidebarState(visible=False, width=300, expanded=["src", "src/pkg"]),
        misc={"active_panel": "find_results"},
    )


def test_roundtrip_with_dirty_buffers(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions")
    root = tmp_path / "proj"
    s = sample_session(root)
    buffers = {
        "b2": ("zażółć gęślą jaźń 😀\r\nline 2\r\n", TextFormat("cp1250", False, "\r\n")),
        "u1": ("scratch \x00 text\n\u2028end", TextFormat("utf-8", True, "\n")),
    }
    store.save(s, buffers)
    loaded, got = store.load(root)
    assert loaded == s
    assert got == buffers
    assert loaded.views()[1].fmt == TextFormat("cp1250", False, "\r\n")


def test_layout_on_disk(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions")
    root = tmp_path / "proj"
    store.save(sample_session(root), {"b2": ("x", TextFormat()), "u1": ("y", TextFormat())})
    d = store.dir_for(root)
    assert d.parent == tmp_path / "sessions"
    names = sorted(p.name for p in d.rglob("*") if p.is_file())
    assert names == ["b2.json", "b2.txt", "session.json", "u1.json", "u1.txt"]
    doc = json.loads((d / "session.json").read_text(encoding="utf-8"))
    assert doc["version"] == 1
    assert doc["groups"][0]["tabs"][1]["eol"] == "crlf"
    assert (d / "buffers" / "b2.txt").read_bytes() == b"x"


def test_load_missing_session_is_empty(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions")
    s, buffers = store.load(tmp_path / "nowhere")
    assert s.project_root == tmp_path / "nowhere"
    assert len(s.groups) == 1 and s.groups[0].tabs == []
    assert buffers == {}


def test_scratch_session(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions")
    s = Session(groups=[GroupState([ViewState(untitled_id="u7", dirty=True, buffer_id="u7")])])
    store.save(s, {"u7": ("hello", TextFormat())})
    assert (tmp_path / "sessions" / SCRATCH_KEY / "session.json").exists()
    loaded, buffers = store.load(None)
    assert loaded.project_root is None
    assert buffers["u7"][0] == "hello"


def test_garbage_collects_orphan_buffers(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions")
    root = tmp_path / "proj"
    s = sample_session(root)
    store.save(s, {"b2": ("a", TextFormat()), "u1": ("b", TextFormat())})
    s.groups[1].tabs.clear()  # the untitled buffer was closed
    store.save(s, {"b2": ("a2", TextFormat())})
    bdir = store.dir_for(root) / "buffers"
    assert sorted(p.name for p in bdir.iterdir()) == ["b2.json", "b2.txt"]
    assert store.load(root)[1] == {"b2": ("a2", TextFormat())}


def test_unchanged_buffer_is_not_rewritten(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions")
    root = tmp_path / "proj"
    s = sample_session(root)
    bufs = {"b2": ("same", TextFormat()), "u1": ("u", TextFormat())}
    store.save(s, bufs)
    txt = store.dir_for(root) / "buffers" / "b2.txt"
    before = txt.stat().st_mtime_ns
    txt.write_bytes(b"same")  # marker: rewritten content would bump mtime again
    marker = txt.stat().st_mtime_ns
    store.save(s, bufs)
    assert txt.stat().st_mtime_ns == marker
    assert marker >= before


def test_format_change_of_unchanged_text_is_saved(tmp_path: Path) -> None:
    # D-32: only a text change rewrote the buffer; a new encoding / BOM / EOL was lost
    store = SessionStore(tmp_path / "sessions")
    root = tmp_path / "proj"
    s = sample_session(root)
    store.save(s, {"b2": ("same", TextFormat()), "u1": ("u", TextFormat())})
    crlf = TextFormat("cp1250", True, "\r\n")
    store.save(s, {"b2": ("same", crlf), "u1": ("u", TextFormat())})
    assert SessionStore(tmp_path / "sessions").load(root)[1]["b2"] == ("same", crlf)


def test_missing_buffer_file_degrades_to_clean_view(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions")
    root = tmp_path / "proj"
    store.save(sample_session(root), {"b2": ("a", TextFormat()), "u1": ("b", TextFormat())})
    (store.dir_for(root) / "buffers" / "b2.txt").unlink()
    s, buffers = store.load(root)
    v2 = s.views()[1]
    assert (v2.dirty, v2.buffer_id) == (False, None)
    assert set(buffers) == {"u1"}


def test_corrupt_session_is_backed_up_and_buffers_recovered(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions")
    root = tmp_path / "proj"
    store.save(
        sample_session(root), {"b2": ("keep me", TextFormat()), "u1": ("me too", TextFormat())}
    )
    sfile = store.dir_for(root) / "session.json"
    sfile.write_text('{"version": 1, "groups": [', encoding="utf-8")
    s, buffers = store.load(root)
    assert (store.dir_for(root) / "session.json.bak").exists()
    assert not sfile.exists()
    # never lose unsaved text: unreferenced buffers come back as untitled tabs
    assert {b: t for b, (t, _f) in buffers.items()} == {"b2": "keep me", "u1": "me too"}
    recovered = s.views()
    assert [v.buffer_id for v in recovered] == ["b2", "u1"]
    assert all(v.dirty and v.path is None for v in recovered)


def test_buffer_that_is_not_utf8_is_restored_and_backed_up(tmp_path: Path) -> None:
    # D-30: a byte that UTF-8 cannot decode made load() raise and the project never opened
    store = SessionStore(tmp_path / "sessions")
    root = tmp_path / "proj"
    store.save(sample_session(root), {"b2": ("a", TextFormat()), "u1": ("b", TextFormat())})
    (store.dir_for(root) / "buffers" / "b2.txt").write_bytes(b"caf\xe9 \xff ok")
    s, buffers = SessionStore(tmp_path / "sessions").load(root)
    assert buffers["b2"][0] == "caf� � ok"
    assert s.views()[1].dirty and buffers["u1"][0] == "b"
    assert (store.dir_for(root) / "b2.txt.bak").read_bytes() == b"caf\xe9 \xff ok"


@pytest.mark.parametrize(
    "content", ['"just a string"', '{"version": 99, "groups": []}', "[]", "\xff\xfe"]
)
def test_unusable_session_files(tmp_path: Path, content: str) -> None:
    store = SessionStore(tmp_path / "sessions")
    root = tmp_path / "proj"
    d = store.dir_for(root)
    d.mkdir(parents=True)
    (d / "session.json").write_text(content, encoding="latin-1")
    s, buffers = store.load(root)
    assert s.groups[0].tabs == [] and buffers == {}
    assert (d / "session.json.bak").exists()


def test_tolerant_field_parsing(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions")
    root = tmp_path / "proj"
    d = store.dir_for(root)
    d.mkdir(parents=True)
    doc = {
        "version": 1,
        "groups": [
            {
                "tabs": [
                    {
                        "path": "C:/x.py",
                        "selections": [[1, 2], [3], "bad", [-1, 2], [True, 1]],
                        "first_visible_line": "7",
                        "folded_lines": [3, -1, "x", 3],
                        "eol": "weird",
                        "buffer_id": "../../evil",
                        "dirty": True,
                    },
                    "not a tab",
                ],
                "active": 99,
            },
            5,
        ],
        "active_group": -3,
        "layout": {"orientation": "diagonal", "ratios": [1, "a", -2, 0.5]},
        "sidebar": "nope",
    }
    (d / "session.json").write_text(json.dumps(doc), encoding="utf-8")
    s, _ = store.load(root)
    (v,) = s.views()
    assert v.selections == [(1, 2)]
    assert v.first_visible_line == 0
    assert v.folded_lines == [3]
    assert v.eol == "\n"
    assert v.buffer_id is None and v.dirty is False  # path traversal id rejected
    assert s.groups[0].active == 0
    assert s.active_group == 0
    assert s.layout == LayoutState("horizontal", [1.0, 0.5])
    assert s.sidebar == SidebarState()


def test_invalid_buffer_id_rejected_on_save(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions")
    with pytest.raises(ValueError):
        store.save(Session(), {"../x": ("t", TextFormat())})


def test_save_is_atomic(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = SessionStore(tmp_path / "sessions")
    root = tmp_path / "proj"
    s = sample_session(root)
    store.save(s, {"b2": ("v1", TextFormat()), "u1": ("u", TextFormat())})
    d = store.dir_for(root)
    real_replace = jsonstore.os.replace

    def fail_on_session(src: str, dst: str) -> None:
        if str(dst).endswith("session.json"):
            raise OSError("power cut")
        real_replace(src, dst)

    monkeypatch.setattr(jsonstore.os, "replace", fail_on_session)
    s2 = sample_session(root)
    s2.groups[0].active = 0
    with pytest.raises(OSError):
        store.save(s2, {"b2": ("v2", TextFormat()), "u1": ("u", TextFormat())})
    monkeypatch.undo()
    leftovers = [p.name for p in d.rglob("*") if p.name.endswith(".u3k-tmp")]
    assert leftovers == []
    loaded, buffers = store.load(root)
    assert loaded.groups[0].active == 1  # old session.json intact
    assert buffers["b2"][0] == "v2"  # buffers are written first (newer text is fine)


def test_delete_session(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions")
    root = tmp_path / "proj"
    store.save(sample_session(root), {"b2": ("x", TextFormat()), "u1": ("y", TextFormat())})
    store.delete(root)
    assert not store.dir_for(root).exists()
    assert store.load(root)[1] == {}


# --- keys -------------------------------------------------------------------------------------


def test_session_key_readable_and_stable(tmp_path: Path) -> None:
    root = tmp_path / "Mój Projekt!"
    key = session_key(root)
    assert key.startswith("moj-projekt-")
    assert len(key.rsplit("-", 1)[1]) == 10
    assert session_key(str(root) + "/") == key
    assert session_key(root / "sub" / "..") == key
    assert session_key(tmp_path / "other") != key
    assert session_key(None) == SCRATCH_KEY


@pytest.mark.skipif(not IS_WINDOWS, reason="case-insensitive paths")
def test_session_key_case_insensitive_on_windows() -> None:
    assert session_key("C:\\Work\\Proj") == session_key("c:/work/PROJ/")
    assert session_key("C:\\Work\\Proj").startswith("proj-")


def test_session_key_for_drive_root() -> None:
    key = session_key(Path("/").resolve())
    assert key.startswith("project-")


@pytest.mark.skipif(not IS_WINDOWS, reason="WSL paths are Windows UNC paths")
def test_session_key_same_for_wsl_spellings() -> None:
    key = session_key(r"\\wsl.localhost\Ubuntu-22.04\home\me\proj")
    assert key.startswith("proj-")
    for other in (
        r"\\wsl$\Ubuntu-22.04\home\me\proj",
        "//wsl.localhost/ubuntu-22.04/home/me/proj/",
        r"\\?\UNC\wsl$\UBUNTU-22.04\home\me\proj",
    ):
        assert session_key(other) == key
    # ...and unchanged for the canonical spelling (no migration needed for it)
    assert session_key(r"\\wsl.localhost\Ubuntu-22.04\home\me\proj") == _legacy_session_key(
        r"\\wsl.localhost\Ubuntu-22.04\home\me\proj"
    )


@pytest.mark.skipif(not IS_WINDOWS, reason="WSL paths are Windows UNC paths")
def test_adopt_legacy_wsl_session(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions")
    legacy = r"\\wsl$\Ubuntu\home\me\proj"
    old_dir = store.sessions_dir / _legacy_session_key(legacy)
    (old_dir / "buffers").mkdir(parents=True)
    (old_dir / "buffers" / "b1.txt").write_text("unsaved", encoding="utf-8")
    local = tmp_path / "local"  # not an alias: nothing to do
    assert store.adopt_legacy_keys([legacy, local]) == [session_key(legacy)]
    assert not old_dir.exists()
    new_dir = store.dir_for(r"\\wsl.localhost\Ubuntu\home\me\proj")
    assert (new_dir / "buffers" / "b1.txt").read_text(encoding="utf-8") == "unsaved"
    # an existing new-style session is never overwritten
    old_dir.mkdir()
    assert store.adopt_legacy_keys([legacy]) == []
    assert old_dir.exists()


# --- global state -----------------------------------------------------------------------------


def test_global_state_roundtrip(tmp_path: Path) -> None:
    f = tmp_path / "data" / "state.json"
    g = GlobalState(
        open_projects=[tmp_path / "a", tmp_path / "b"],
        last_active_project=tmp_path / "b",
        window=WindowGeometry(10, -5, 1600, 900, maximized=True),
        palette_mru={"commands": ["file.save", "view.toggle_sidebar"]},
        misc={"theme_hint": "dark"},
    )
    g.note_closed(tmp_path / "x.py")
    g.note_closed(tmp_path / "y.py")
    g.note_closed(tmp_path / "x.py")
    g.note_palette_use("commands", "view.toggle_sidebar")
    g.save(f)
    loaded = GlobalState.load(f)
    assert loaded == g
    assert loaded.recently_closed == [tmp_path / "x.py", tmp_path / "y.py"]
    assert loaded.palette_mru["commands"][0] == "view.toggle_sidebar"
    assert loaded.pop_closed() == tmp_path / "x.py"
    assert [p.name for p in f.parent.iterdir()] == ["state.json"]


def test_global_state_tolerant_load(tmp_path: Path) -> None:
    f = tmp_path / "state.json"
    assert GlobalState.load(f) == GlobalState()
    f.write_text("{broken", encoding="utf-8")
    assert GlobalState.load(f) == GlobalState()
    assert (tmp_path / "state.json.bak").exists()
    f.write_text(
        json.dumps(
            {
                "version": 1,
                "open_projects": ["C:/a", "c:/A" if IS_WINDOWS else "C:/a", 3, ""],
                "window": {"x": 1, "y": 2, "width": 0, "height": 10},
                "palette_mru": {"commands": ["a", 1], "empty": []},
                "recently_closed": "nope",
            }
        ),
        encoding="utf-8",
    )
    g = GlobalState.load(f)
    assert g.open_projects == [Path("C:/a")]
    assert g.window is None
    assert g.palette_mru == {"commands": ["a"]}
    assert g.recently_closed == []


def test_global_state_limits(tmp_path: Path) -> None:
    g = GlobalState()
    for i in range(80):
        g.note_closed(tmp_path / f"f{i}")
        g.note_palette_use("goto", f"item{i % 150}")
    assert len(g.recently_closed) == GlobalState.MAX_RECENTLY_CLOSED
    assert g.recently_closed[0].name == "f79"


# -- undo histories (hot exit) -----------------------------------------------------------------


def _history(text: str) -> tuple[str, JournalSnapshot]:
    from untitled3000.core.undo_journal import Op, UndoJournal

    j = UndoJournal()
    j.record(Op.insert(len(text.encode()), " more"), start=True)
    return text + " more", j.snapshot()


def test_history_roundtrip_and_text_guard(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions")
    root = tmp_path / "proj"
    text, snap = _history("zażółć")
    s = sample_session(root)
    store.save(s, {"b2": (text, TextFormat()), "u1": ("y", TextFormat())}, {"b2": snap})
    bdir = store.dir_for(root) / "buffers"
    assert (bdir / "b2.undo").is_file() and not (bdir / "u1.undo").exists()
    back = store.load_history(root, "b2", text)
    assert back is not None and back.steps == snap.steps and back.cur == 1
    assert store.load_history(root, "b2", "edited elsewhere") is None  # torn pair → ignored
    assert store.load_history(root, "u1", "y") is None
    assert store.load_history(root, "../evil", "y") is None


def test_history_removed_when_buffer_saved_or_history_gone(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions")
    root = tmp_path / "proj"
    text, snap = _history("a")
    s = sample_session(root)
    bdir = store.dir_for(root) / "buffers"
    store.save(s, {"b2": (text, TextFormat())}, {"b2": snap})
    store.save(s, {"b2": (text, TextFormat())})  # still dirty, history no longer kept
    assert not (bdir / "b2.undo").exists()
    store.save(s, {"b2": (text, TextFormat())}, {"b2": snap})
    store.save(s, {})  # buffer saved/closed → all its files go
    assert sorted(p.name for p in bdir.iterdir()) == []


def test_unchanged_history_is_not_rewritten(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions")
    root = tmp_path / "proj"
    text, snap = _history("a")
    s = sample_session(root)
    store.save(s, {"b2": (text, TextFormat())}, {"b2": snap})
    undo = store.dir_for(root) / "buffers" / "b2.undo"
    undo.write_bytes(b"marker")
    store.save(s, {"b2": (text, TextFormat())}, {"b2": snap})
    assert undo.read_bytes() == b"marker"


def test_view_state_preview_only_round_trips_and_is_optional() -> None:
    state = ViewState(path=Path("/w/dump.vcd"), preview_only="vcdview.wave")
    raw = state.to_json()
    assert raw["preview_only"] == "vcdview.wave"
    assert ViewState.from_json(raw).preview_only == "vcdview.wave"
    plain = ViewState(path=Path("/w/a.py")).to_json()
    assert "preview_only" not in plain  # older files stay as they were
    assert ViewState.from_json(plain).preview_only is None
    for bad in (3, "", "Bad Key", "x" * 300):
        assert ViewState.from_json({**raw, "preview_only": bad}).preview_only is None


def test_two_processes_never_delete_each_others_buffers(tmp_path: Path) -> None:
    # D-1: a second editor on the same session deleted every buffer file it did not know
    root = tmp_path / "proj"
    a, b = SessionStore(tmp_path / "sessions"), SessionStore(tmp_path / "sessions")
    va = ViewState(untitled_id="1", dirty=True, buffer_id="ba")
    vb = ViewState(untitled_id="1", dirty=True, buffer_id="bb")
    a.save(Session(root, [GroupState([va])]), {"ba": ("text of A", TextFormat())})
    b.save(Session(root, [GroupState([vb])]), {"bb": ("text of B", TextFormat())})
    a.save(Session(root, [GroupState([va])]), {"ba": ("text of A, later", TextFormat())})
    bdir = a.dir_for(root) / "buffers"
    assert sorted(p.name for p in bdir.glob("*.txt")) == ["ba.txt", "bb.txt"]
    # the last session written (A's) does not name B's buffer: it comes back as a tab
    _s, buffers = SessionStore(tmp_path / "sessions").load(root)
    assert {k: t for k, (t, _f) in buffers.items()} == {
        "ba": "text of A, later",
        "bb": "text of B",
    }


def test_loaded_buffers_are_collected_once_saved_or_closed(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions")
    root = tmp_path / "proj"
    store.save(sample_session(root), {"b2": ("a", TextFormat()), "u1": ("b", TextFormat())})
    later = SessionStore(tmp_path / "sessions")  # the next start
    s, _buffers = later.load(root)
    s.groups[1].tabs.clear()
    later.save(s, {"b2": ("a", TextFormat())})  # u1 was closed: it was loaded, so it goes
    bdir = later.dir_for(root) / "buffers"
    assert sorted(p.name for p in bdir.iterdir()) == ["b2.json", "b2.txt"]


def test_young_temp_files_of_another_writer_are_kept(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions")
    root = tmp_path / "proj"
    bdir = store.dir_for(root) / "buffers"
    bdir.mkdir(parents=True)
    young, old = bdir / ".x.txt.1.u3k-tmp", bdir / ".x.txt.2.u3k-tmp"
    young.write_bytes(b"writing")
    old.write_bytes(b"crashed")
    os.utime(old, (time.time() - 3600, time.time() - 3600))
    store.save(sample_session(root), {"b2": ("a", TextFormat()), "u1": ("b", TextFormat())})
    assert young.exists() and not old.exists()


def test_buffer_session_ids_are_unique_and_valid() -> None:
    from untitled3000.core.buffer import Buffer

    ids = {Buffer().session_id for _ in range(1000)}
    assert len(ids) == 1000
    assert all(is_valid_buffer_id(i) for i in ids)


def test_forget_buffers_drops_only_the_discarded_text(tmp_path: Path) -> None:
    # D-20: "Don't Save" for a parked project's tabs must not bring them back on restart
    store = SessionStore(tmp_path / "sessions")
    root = tmp_path / "proj"
    s = sample_session(root)
    s.groups[1].tabs.append(ViewState(untitled_id="2", dirty=True, buffer_id="keep"))
    store.save(
        s,
        {"b2": ("a", TextFormat()), "u1": ("b", TextFormat()), "keep": ("c", TextFormat())},
    )
    store.forget_buffers(root, ["b2", "u1", "../evil"])
    loaded, buffers = SessionStore(tmp_path / "sessions").load(root)
    assert set(buffers) == {"keep"}
    file_tab = loaded.groups[0].tabs[1]
    assert file_tab.path == root / "notes ąę.md" and (file_tab.dirty, file_tab.buffer_id) == (
        False,
        None,
    )
    assert [t.buffer_id for t in loaded.groups[1].tabs] == ["keep"]  # untitled u1 is gone
    names = sorted(p.name for p in (store.dir_for(root) / "buffers").iterdir())
    assert names == ["keep.json", "keep.txt"]


def test_separate_editor_never_touches_the_sessions(tmp_path: Path) -> None:
    from untitled3000.core.session import NullSessionStore

    real = SessionStore(tmp_path / "sessions")
    root = tmp_path / "proj"
    real.save(sample_session(root), {"b2": ("a", TextFormat()), "u1": ("b", TextFormat())})
    before = {p: p.read_bytes() for p in (tmp_path / "sessions").rglob("*") if p.is_file()}
    null = NullSessionStore(tmp_path / "sessions")
    s, buffers = null.load(root)
    assert s.views() == [] and buffers == {}
    null.save(Session(root), {"x": ("y", TextFormat())})
    null.forget_buffers(root, ["b2"])
    null.delete(root)
    assert null.load_history(root, "b2", "a") is None
    assert null.adopt_legacy_keys([root]) == []
    after = {p: p.read_bytes() for p in (tmp_path / "sessions").rglob("*") if p.is_file()}
    assert after == before


def test_the_same_text_object_is_not_encoded_or_hashed_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # W-6: the editor hands the same str for a tab not edited since the last autosave
    from untitled3000.core import session as session_mod

    store = SessionStore(tmp_path / "sessions")
    root = tmp_path / "proj"
    s = sample_session(root)
    text = "x" * 1000 + "ż"
    store.save(s, {"b2": (text, TextFormat()), "u1": ("u", TextFormat())})
    real = session_mod.hashlib.blake2b
    calls: list[int] = []

    def counting(data: bytes = b"", **kw: object) -> object:
        calls.append(len(data))
        return real(data, **kw)  # pyright: ignore[reportArgumentType]

    monkeypatch.setattr(session_mod.hashlib, "blake2b", counting)
    u = "u"
    store.save(s, {"b2": (text, TextFormat()), "u1": (u, TextFormat())})
    assert len(text.encode()) not in calls  # b2 reused; "u" is an interned constant too
    equal_copy = text[:500] + text[500:]
    store.save(s, {"b2": (equal_copy, TextFormat()), "u1": (u, TextFormat())})
    assert len(text.encode()) in calls  # a new object (equal or not) is hashed
    assert SessionStore(tmp_path / "sessions").load(root)[1]["b2"][0] == text
    # a deleted buffer file is written again even for the same object
    (store.dir_for(root) / "buffers" / "b2.txt").unlink()
    store.save(s, {"b2": (equal_copy, TextFormat()), "u1": (u, TextFormat())})
    assert SessionStore(tmp_path / "sessions").load(root)[1]["b2"][0] == text


def test_a_picked_syntax_is_remembered_and_older_files_stay_as_they_were() -> None:
    from untitled3000.core.session import ViewState

    plain = ViewState(path=Path("a.txt"), syntax="python")
    assert "syntax_chosen" not in plain.to_json()
    assert ViewState.from_json(plain.to_json()).syntax_chosen is False
    picked = ViewState(path=Path("a.txt"), syntax="python", syntax_chosen=True)
    assert picked.to_json()["syntax_chosen"] is True
    assert ViewState.from_json(picked.to_json()).syntax_chosen is True
    assert ViewState.from_json({"syntax": "python", "syntax_chosen": "yes"}).syntax_chosen is False
