from __future__ import annotations

from pathlib import Path

import pytest

from untitled3000.core.paths import (
    PathMapper,
    PathNotMappable,
    cache_dir,
    classify_path,
    display_name,
    is_unc_path,
    is_wsl_path,
    normalize_path,
    path_key,
    shell_command_dir,
    wsl_parts,
    wsl_path,
)
from untitled3000.platform import IS_WINDOWS, DriveType, drive_type


def fake_drives(remote: str = "", removable: str = ""):
    calls: list[str] = []

    def dt(root: str) -> DriveType:
        calls.append(root)
        letter = root[:1].upper()
        if letter and letter in remote:
            return "remote"
        if letter and letter in removable:
            return "removable"
        return "local"

    return dt, calls


@pytest.mark.parametrize(
    "path",
    [
        r"\\server\share\dir\file.txt",
        r"\\server\share",
        "//server/share/file.txt",
        r"\\wsl.localhost\Ubuntu\home\me\x.py",
        r"\\wsl$\Ubuntu\home\me\x.py",
        r"\\?\UNC\server\share\file.txt",
        r"\\?\unc\server\share\file.txt",
    ],
)
def test_unc_paths_are_remote(path: str) -> None:
    dt, calls = fake_drives()
    assert classify_path(path, drive_type=dt) == "remote"
    assert calls == []  # pure string decision


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        (r"Z:\proj\a.py", "remote"),
        (r"z:\proj\a.py", "remote"),
        ("Z:/proj/a.py", "remote"),
        (r"C:\proj\a.py", "local"),
        (r"E:\usb\a.py", "local"),  # removable counts as local (native events work)
        (r"\\?\Z:\proj\a.py", "remote"),
        (r"\\?\C:\proj\a.py", "local"),
        (r"\\.\pipe\something", "local"),
        (r"\\?\Volume{0000-1111}\x", "local"),
    ],
)
def test_drive_letters(path: str, expected: str) -> None:
    dt, _ = fake_drives(remote="Z", removable="E")
    assert classify_path(path, drive_type=dt) == expected


def test_drive_type_called_with_root() -> None:
    dt, calls = fake_drives(remote="Z")
    classify_path(r"z:\deep\path\file", drive_type=dt)
    assert calls == ["Z:\\"]


def test_posix_paths_use_drive_type_hook() -> None:
    if IS_WINDOWS:
        pytest.skip("posix semantics")
    assert classify_path("/mnt/nfs/x", drive_type=lambda _p: "remote") == "remote"
    assert classify_path("/home/me/x", drive_type=lambda _p: "unknown") == "local"


def test_real_drive_type_of_tmp_is_local(tmp_path) -> None:
    assert classify_path(tmp_path) == "local"
    if IS_WINDOWS:
        assert drive_type(str(tmp_path.anchor)) == "local"
    else:  # the mount table: /tmp is a local disk or tmpfs
        assert drive_type(str(tmp_path)) == "local"


def test_path_key_case_and_trailing_slash() -> None:
    if IS_WINDOWS:
        a = path_key("C:\\Work\\Proj\\")
        b = path_key("c:/work/proj")
        assert a == b
    else:
        assert path_key("/a/b/") == path_key("/a/b")
        assert path_key("/a/B") != path_key("/a/b")
        assert path_key("/a/B", case_insensitive=True) == path_key("/a/b", case_insensitive=True)


# --- WSL paths -------------------------------------------------------------------------------

windows_only = pytest.mark.skipif(not IS_WINDOWS, reason="WSL paths are Windows UNC paths")


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        (r"\\wsl.localhost\Ubuntu\home\me", ("Ubuntu", "/home/me")),
        ("\\\\wsl$\\Ubuntu\\home\\me\\", ("Ubuntu", "/home/me")),
        ("//wsl.localhost/Ubuntu-22.04/home/me/", ("Ubuntu-22.04", "/home/me")),
        (r"\\WSL.LOCALHOST\ubuntu", ("ubuntu", "/")),
        ("\\\\wsl$\\Ubuntu\\", ("Ubuntu", "/")),
        (r"\\?\UNC\wsl$\Ubuntu\srv\x", ("Ubuntu", "/srv/x")),
        (r"\\?\unc\wsl.localhost\Ubuntu", ("Ubuntu", "/")),
        (r"\\wsl.localhost\Ubuntu\a\..\..\..\b\.", ("Ubuntu", "/b")),
        (r"\\wsl.localhost", None),
        ("\\\\wsl.localhost\\", None),
        (r"\\server\share\x", None),
        (r"\\?\C:\x", None),
        (r"C:\wsl.localhost\Ubuntu", None),
        ("/home/me", None),
    ],
)
def test_wsl_parts(path: str, expected: tuple[str, str] | None) -> None:
    assert wsl_parts(path) == expected


@windows_only
@pytest.mark.parametrize(
    "path",
    [
        r"\\wsl.localhost\Ubuntu-22.04\home\me",
        r"\\wsl$\Ubuntu-22.04\home\me",
        "\\\\wsl$\\Ubuntu-22.04\\home\\me\\",
        "//wsl.localhost/Ubuntu-22.04/home/me/",
        r"\\?\UNC\wsl$\Ubuntu-22.04\home\me",
        r"\\Wsl$\Ubuntu-22.04\home\x\..\me",
    ],
)
def test_normalize_wsl_spellings_to_one_canonical_path(path: str) -> None:
    assert str(normalize_path(path)) == r"\\wsl.localhost\Ubuntu-22.04\home\me"


@windows_only
def test_normalize_wsl_root_keeps_trailing_backslash() -> None:
    root = "\\\\wsl.localhost\\Ubuntu\\"
    for s in (r"\\wsl$\Ubuntu", root, "//wsl.localhost/Ubuntu"):
        p = normalize_path(s)
        assert str(p) == root
        assert p.is_absolute()
    assert normalize_path(r"\\wsl$\Ubuntu\home").parent == normalize_path(r"\\wsl$\Ubuntu")


@windows_only
def test_path_key_unifies_wsl_alias_and_distro_case() -> None:
    a = path_key("\\\\wsl$\\ubuntu-22.04\\home\\me\\")
    b = path_key(r"\\wsl.localhost\Ubuntu-22.04\home\me")
    assert a == b
    assert path_key(r"\\wsl.localhost\Ubuntu\a") != path_key(r"\\wsl.localhost\Debian\a")


def test_wsl_path_builds_canonical_paths() -> None:
    assert str(wsl_path("Ubuntu")) == "\\\\wsl.localhost\\Ubuntu\\"
    assert str(wsl_path("Ubuntu", "/home/me/")) == r"\\wsl.localhost\Ubuntu\home\me"
    assert is_wsl_path(wsl_path("Ubuntu", "/srv"))
    assert not is_wsl_path(r"C:\srv")


def test_display_name() -> None:
    if not IS_WINDOWS:  # a WSL path is a UNC path only for Windows' path rules
        assert display_name("/home/me") == "me"
        assert display_name("/") == "/"
        return
    assert display_name(wsl_path("Ubuntu-22.04")) == "Ubuntu-22.04"
    assert display_name(wsl_path("Ubuntu-22.04", "/home/me")) == "me"
    assert display_name("C:\\") == "C:\\"
    assert display_name(r"\\server\share") == "\\\\server\\share\\"


def test_cache_dir_follows_u3k_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("U3K_HOME", str(tmp_path))
    assert cache_dir() == tmp_path / "cache"
    monkeypatch.delenv("U3K_HOME")
    assert cache_dir().name.lower() in ("cache", "untitled3000")


def test_shell_command_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Where the in-app 'u3k' command writes its launcher (never the real one in tests)."""
    monkeypatch.setenv("U3K_HOME", str(tmp_path))
    assert shell_command_dir() == tmp_path / "bin"
    monkeypatch.delenv("U3K_HOME")
    d = shell_command_dir()
    if IS_WINDOWS:
        assert d.parts[-2:] == ("Untitled3000", "bin") and "Roaming" not in d.parts
    else:
        assert d == Path.home() / ".local" / "bin"


def test_broad_folders_are_home_its_parents_and_roots(tmp_path: Path) -> None:
    """W-20: a loose file there gets language servers without a workspace."""
    from untitled3000.core.paths import is_broad_folder

    home = tmp_path / "users" / "me"
    (home / "code" / "proj").mkdir(parents=True)
    assert is_broad_folder(home, home=home)
    assert is_broad_folder(tmp_path / "users", home=home)
    assert is_broad_folder(tmp_path, home=home)
    assert is_broad_folder(Path(tmp_path.anchor), home=home)
    assert not is_broad_folder(home / "code", home=home)
    assert not is_broad_folder(home / "code" / "proj", home=home)
    assert not is_broad_folder(tmp_path / "other", home=home)
    if IS_WINDOWS:
        assert is_broad_folder(str(home).upper(), home=home)  # case-insensitive
    assert is_broad_folder(Path.home())


@windows_only
def test_broad_folders_in_wsl() -> None:
    from untitled3000.core.paths import is_broad_folder

    for p in ("/", "/home", "/home/me", "/root"):
        assert is_broad_folder(wsl_path("Ubuntu", p)), p
    for p in ("/home/me/proj", "/srv", "/tmp/x"):
        assert not is_broad_folder(wsl_path("Ubuntu", p)), p


def test_find_project_folder_walks_up_to_the_nearest_marker(tmp_path: Path) -> None:
    """An outside file below its own project gets that project's servers."""
    from untitled3000.core.paths import find_project_folder

    home = tmp_path / "users" / "me"
    other = home / "code" / "other"
    deep = other / "src" / "pkg"
    deep.mkdir(parents=True)
    (other / ".venv").mkdir()
    assert find_project_folder(deep, home=home) == normalize_path(other)
    assert find_project_folder(other, home=home) == normalize_path(other)
    (other / "src" / "pyproject.toml").write_text("")  # the nearest one wins
    assert find_project_folder(deep, home=home) == normalize_path(other / "src")
    (other / "src" / ".untitled").mkdir()
    (other / "src" / ".untitled" / "project.json").write_text("{}")
    assert find_project_folder(other / "src", home=home) == normalize_path(other / "src")


def test_find_project_folder_stops_before_broad_folders(tmp_path: Path) -> None:
    from untitled3000.core.paths import find_project_folder

    home = tmp_path / "users" / "me"
    loose = home / "notes" / "2026"
    loose.mkdir(parents=True)
    (home / ".git").mkdir()  # a dotfiles repository in the home folder: not a project here
    assert find_project_folder(loose, home=home) is None
    assert find_project_folder(home, home=home) is None
    (home / "notes" / "package.json").write_text("{}")
    assert find_project_folder(loose, home=home) == normalize_path(home / "notes")


def test_find_project_folder_asks_each_marker_once_per_folder(tmp_path: Path) -> None:
    from untitled3000.core.paths import PROJECT_MARKERS, find_project_folder

    home = tmp_path / "home"
    asked: list[str] = []
    found = find_project_folder(
        home / "a" / "b", home=home, exists=lambda p: asked.append(p) or False
    )
    assert found is None
    assert len(asked) == 2 * len(PROJECT_MARKERS)  # a/b and a; home is broad: not asked


@pytest.mark.parametrize(
    "rel",
    [
        "proj/.venv/Lib/site-packages/requests",
        "proj/node_modules/basedpyright/dist",
        ".rustup/toolchains/stable/lib/rustlib/src/rust/library/core/src",
        "app/basedpyright/dist/typeshed-fallback/stdlib",
    ],
)
def test_find_project_folder_never_inside_libraries(tmp_path: Path, rel: str) -> None:
    """A definition opened in a library stays with the window's project's servers."""
    from untitled3000.core.paths import find_project_folder

    home = tmp_path / "home"
    folder = home / rel
    folder.mkdir(parents=True)
    (folder / "package.json").write_text("{}")
    (folder / "Cargo.toml").write_text("")
    assert find_project_folder(folder, home=home) is None


def test_rel_under_posix_windows_and_wsl() -> None:
    from untitled3000.core.paths import is_windows_path, rel_under

    assert rel_under("/a/b/c", "/a") == "b/c"
    assert rel_under("/a", "/a/") == ""
    assert rel_under("/ab", "/a") is None  # a name prefix is not a folder
    assert rel_under("/a/../b", "/a") is None
    assert rel_under("/x/y", "/") == "x/y" and rel_under("/", "/") == ""
    assert rel_under("/A/b", "/a") is None  # POSIX: case-sensitive
    assert rel_under("/A/b", "/a", case_sensitive=False) == "b"
    assert rel_under(r"C:\Work\p\x.py", "c:/work/P") == "x.py"
    assert rel_under(r"C:\Workshop", r"C:\Work") is None
    assert rel_under(r"C:\x", "C:\\") == "x"
    assert rel_under(r"\\host\s\a", r"\\host\s") == "a"
    assert rel_under(r"\\wsl$\Ubuntu\home\me\f", "//wsl.localhost/ubuntu/home") == "me/f"
    assert rel_under(r"\\wsl$\Debian\home", r"\\wsl$\Ubuntu\home") is None
    assert rel_under(r"C:\x", "/x") is None
    assert is_windows_path(r"C:\x") and is_windows_path("//h/s") and is_windows_path(r"\\h\s")
    assert not is_windows_path("/x") and not is_windows_path("x")


def test_rel_under_folds_case_name_by_name() -> None:
    from untitled3000.core.paths import rel_under

    # casefold() changes the length of "Straße"; the remainder must still be cut right
    assert rel_under("/p/Straße/sub/f", "/p/STRASSE", case_sensitive=False) == "sub/f"


def test_human_size_decimal_and_binary() -> None:
    from untitled3000.core.paths import human_size

    assert human_size(1500) == "2 kB" and human_size(53_500_000) == "53.5 MB"
    assert human_size(2_500_000_000) == "2.50 GB"
    assert human_size(5, binary=True) == "5 B" and human_size(2048, binary=True) == "2.0 KB"


def test_providers_relative_with_expanding_casefold() -> None:
    from untitled3000.core.providers import Selector, selector_matches

    sel = Selector(None, ("src/*.py",))
    assert selector_matches(
        sel, syntax="python", path="/p/Straße/src/a.py", root="/p/STRASSE", case_sensitive=False
    )


@pytest.mark.parametrize(
    "path",
    [
        r"\\server\share\p",
        r"\\server\share",
        r"\\wsl.localhost\Ubuntu-22.04\home\me\p",
        r"\\wsl$\Ubuntu\home",
        "//wsl.localhost/Ubuntu/home",
        "//server/share/p",
        r"\\?\UNC\server\share\p",
        r"\\?\unc\wsl$\Ubuntu\x",
    ],
)
def test_is_unc_path_true(path: str) -> None:
    assert is_unc_path(path)


@pytest.mark.parametrize(
    "path",
    [
        "",
        r"C:\proj",
        "Z:/proj",
        r"\\?\C:\proj",
        r"\\.\pipe\x",
        "/home/me/p",
        "/",
        "proj/sub",
        r"rel\path",
        r"\single",
    ],
)
def test_is_unc_path_false(path: str) -> None:
    assert not is_unc_path(path)


windows_only = pytest.mark.skipif(not IS_WINDOWS, reason="Windows drive paths")
UBU = PathMapper("Ubuntu-22.04")


# == PathMapper ================================================================================
@pytest.mark.parametrize(
    "host",
    [
        r"\\wsl.localhost\Ubuntu-22.04\home\marcin\p\a.py",
        r"\\wsl$\Ubuntu-22.04\home\marcin\p\a.py",
        "//wsl.localhost/Ubuntu-22.04/home/marcin/p/a.py",
        r"\\WSL.LOCALHOST\ubuntu-22.04\home\marcin\p\a.py",
        r"\\?\UNC\wsl$\Ubuntu-22.04\home\marcin\p\a.py",
        r"\\wsl.localhost\Ubuntu-22.04\home\marcin\p\sub\..\a.py",
    ],
)
def test_wsl_to_target_both_unc_spellings(host: str) -> None:
    assert UBU.to_target(host) == "/home/marcin/p/a.py"


def test_wsl_round_trip_spaces_and_polish_letters() -> None:
    linux = "/home/marcin/zażółć gęślą/jaźń.txt"
    host = UBU.to_host(linux)
    assert str(host) == r"\\wsl.localhost\Ubuntu-22.04\home\marcin\zażółć gęślą\jaźń.txt"
    assert UBU.to_target(host) == linux
    assert UBU.to_target(r"\\wsl$\Ubuntu-22.04\home\marcin\zażółć gęślą\jaźń.txt") == linux


def test_wsl_dotdot_never_climbs_above_root() -> None:
    assert UBU.to_target(r"\\wsl.localhost\Ubuntu-22.04\..\..\etc\hosts") == "/etc/hosts"
    assert str(UBU.to_host("/../../etc/hosts")) == r"\\wsl.localhost\Ubuntu-22.04\etc\hosts"
    assert str(UBU.to_host("/home/me/a/../b")) == r"\\wsl.localhost\Ubuntu-22.04\home\me\b"


def test_wsl_distro_root() -> None:
    assert UBU.to_target("\\\\wsl.localhost\\Ubuntu-22.04\\") == "/"
    assert str(UBU.to_host("/")) == "\\\\wsl.localhost\\Ubuntu-22.04\\"


def test_wsl_drive_paths_go_through_the_automount() -> None:
    assert UBU.to_target(r"C:\Users\Marcin\Ćwiczenia\x.py") == "/mnt/c/Users/Marcin/Ćwiczenia/x.py"
    assert UBU.to_target("d:/work/a b") == "/mnt/d/work/a b"
    assert UBU.to_target("\\\\?\\E:\\x") == "/mnt/e/x"
    assert UBU.to_target("C:\\") == "/mnt/c"
    assert UBU.to_target(r"C:\Work\..\x.py") == "/mnt/c/x.py"
    assert UBU.to_target(r"C:\Work\.\a\..\..") == "/mnt/c"
    assert str(UBU.to_host("/mnt/c/Users/Marcin/x.py")) == r"C:\Users\Marcin\x.py"
    assert str(UBU.to_host("/mnt/d")) == "D:\\"
    # /mnt/wsl, /mnt/wslg … are Linux folders, not drives
    assert str(UBU.to_host("/mnt/wslg/x")) == r"\\wsl.localhost\Ubuntu-22.04\mnt\wslg\x"


@pytest.mark.parametrize(
    "path", [r"C:\..\..\etc\passwd", "C:/../etc", r"C:\Work\..\..\etc", r"\\?\C:\..\x", "C:.."]
)
def test_wsl_drive_paths_never_climb_above_the_drive(path: str) -> None:
    with pytest.raises(PathNotMappable):
        UBU.to_target(path)
    with pytest.raises(PathNotMappable):
        PathMapper("Debian", mount_root="/").to_target(path)


def test_wsl_custom_mount_root() -> None:
    m = PathMapper("Debian", mount_root="/")
    assert m.to_target(r"C:\x") == "/c/x"
    assert str(m.to_host("/c/x")) == r"C:\x"
    assert str(m.to_host("/home/x")) == r"\\wsl.localhost\Debian\home\x"


def test_wsl_relative_paths_need_a_cwd() -> None:
    assert str(UBU.to_host("src/a.py", cwd="/home/me/p")) == (
        r"\\wsl.localhost\Ubuntu-22.04\home\me\p\src\a.py"
    )
    assert str(UBU.to_host("../b", cwd="/home/me/p")) == r"\\wsl.localhost\Ubuntu-22.04\home\me\b"
    with pytest.raises(PathNotMappable):
        UBU.to_host("src/a.py")


@pytest.mark.parametrize(
    ("sent", "host"),
    [
        # claude in WSL sends openDiff paths through `wslpath -w` for a runningInWindows lock
        (
            r"\\wsl.localhost\Ubuntu-22.04\home\me\a.py",
            r"\\wsl.localhost\Ubuntu-22.04\home\me\a.py",
        ),
        (r"\\wsl$\ubuntu-22.04\home\me\x\..\a.py", r"\\wsl.localhost\Ubuntu-22.04\home\me\a.py"),
        ("//wsl.localhost/Ubuntu-22.04/home/me/a.py", r"\\wsl.localhost\Ubuntu-22.04\home\me\a.py"),
        (r"C:\Work\x\..\a.py", r"C:\Work\a.py"),
        ("c:/Work/a.py", r"C:\Work\a.py"),
    ],
)
def test_wsl_to_host_accepts_host_paths(sent: str, host: str) -> None:
    assert str(UBU.to_host(sent)) == host


def test_wsl_to_host_refuses_another_distribution() -> None:
    with pytest.raises(PathNotMappable):
        UBU.to_host(r"\\wsl.localhost\Debian\home\me\a.py")


@pytest.mark.parametrize(
    "host",
    [
        r"\\wsl.localhost\Debian\home\x",  # another distribution
        r"\\server\share\x",  # a network share
        "relative\\x",
    ],
)
def test_wsl_unmappable_paths(host: str) -> None:
    with pytest.raises(PathNotMappable):
        UBU.to_target(host)


def test_distro_names_with_dots_and_spaces() -> None:
    m = PathMapper("Ubuntu 24.04 LTS")
    host = r"\\wsl$\Ubuntu 24.04 LTS\srv\a"
    assert m.to_target(host) == "/srv/a"
    assert str(m.to_host("/srv/a")) == r"\\wsl.localhost\Ubuntu 24.04 LTS\srv\a"
    assert m.to_target(r"\\wsl.localhost\ubuntu 24.04 lts\srv\a") == "/srv/a"  # case-insensitive


def test_identity_mapper(tmp_path: Path) -> None:
    m = PathMapper()
    assert m.identity
    p = tmp_path / "zażółć dir" / "a.py"
    assert m.to_target(p) == str(p)
    assert m.to_host(str(p)) == p
    assert m.to_host("a.py", cwd=str(tmp_path)) == tmp_path / "a.py"
    assert m.to_host(str(tmp_path / "x" / ".." / "a.py")) == tmp_path / "a.py"
    with pytest.raises(PathNotMappable):
        m.to_host("a.py")


@windows_only
def test_identity_mapper_canonicalises_wsl_spelling() -> None:
    # a Windows claude on a WSL project sees the canonical UNC path
    assert PathMapper().to_target(r"\\wsl$\Ubuntu\home\x") == r"\\wsl.localhost\Ubuntu\home\x"
