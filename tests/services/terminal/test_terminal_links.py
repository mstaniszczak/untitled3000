"""File-link candidates in terminal output (services/terminal/links.py, pure)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from untitled3000.services.terminal.links import LinkMatch, find_links, host_paths


def one(text: str) -> tuple[str, int, int, str]:
    found = find_links(text)
    assert len(found) == 1, found
    m = found[0]
    return m.path, m.line, m.col, text[m.start : m.end]


@pytest.mark.parametrize(
    ("text", "want"),
    [
        ("  feeds/views.py:15 is a docstring", ("feeds/views.py", 15, 0, "feeds/views.py:15")),
        ("src/app.py:12:5: E501 line too long", ("src/app.py", 12, 5, "src/app.py:12:5")),
        (r"D:\work\proj\a.py:3", (r"D:\work\proj\a.py", 3, 0, r"D:\work\proj\a.py:3")),
        ("C:/work/a.py(14,2): error", ("C:/work/a.py", 14, 2, "C:/work/a.py(14,2)")),
        ("/home/me/proj/x.py:7", ("/home/me/proj/x.py", 7, 0, "/home/me/proj/x.py:7")),
        ("see notifications/rendering.py#L64-82", ("notifications/rendering.py", 64, 0, None)),
        ("./run.sh:2", ("./run.sh", 2, 0, "./run.sh:2")),
        ("Edited feeds/views.py.", ("feeds/views.py", 0, 0, "feeds/views.py")),
        ("tests/test_x.py::test_foo PASSED", ("tests/test_x.py", 0, 0, "tests/test_x.py")),
        (
            r"\\wsl.localhost\Ubuntu\home\me\a.py:9",
            (r"\\wsl.localhost\Ubuntu\home\me\a.py", 9, 0, None),
        ),
        ("Zażółć/gęślą.py:1", ("Zażółć/gęślą.py", 1, 0, "Zażółć/gęślą.py:1")),
    ],
)
def test_paths_with_positions(text: str, want: tuple[str, int, int, str | None]) -> None:
    path, line, col, shown = one(text)
    assert (path, line, col) == want[:3]
    if want[3] is not None:
        assert shown == want[3]


def test_python_traceback() -> None:
    text = '  File "/app/catalog/pricing.py", line 42, in gross'
    path, line, col, shown = one(text)
    assert (path, line, col) == ("/app/catalog/pricing.py", 42, 0)
    assert shown == 'File "/app/catalog/pricing.py", line 42'
    win = r'  File "C:\Users\me\proj\x.py", line 3, in <module>'
    assert one(win)[:2] == (r"C:\Users\me\proj\x.py", 3)


def test_file_urls() -> None:
    assert one("open file:///home/me/a%20b.py#L12 now")[:2] == ("/home/me/a b.py", 12)
    assert one("file:///C:/work/x.py:3:4")[:3] == ("C:/work/x.py", 3, 4)
    assert one("file://server/share/x.txt")[0] == "//server/share/x.txt"


def test_not_links() -> None:
    assert find_links("https://example.com/a/b.py:12 and http://x.org/y.html") == []
    assert find_links("version 1.2.3 took 0.5s, ratio 3:4") == []
    assert find_links("plain words without files") == []
    assert find_links("") == []
    assert find_links(".") == [] and find_links("~") == []


def test_host_paths_per_terminal_kind(tmp_path: Path) -> None:
    from untitled3000.core.docker import ContainerMapper, PathMapping
    from untitled3000.core.paths import PathMapper, wsl_path

    # WSL: Linux paths (absolute, or relative to the terminal's folders) → UNC paths
    wsl = PathMapper("Ubuntu-22.04")
    got = host_paths("/home/me/p/a.py", mapper=wsl, cwds=["/home/me/p"])
    assert got == [wsl_path("Ubuntu-22.04", "/home/me/p/a.py")]
    got = host_paths("src/a.py", mapper=wsl, cwds=["/home/me/p/sub", "/home/me/p"])
    assert got == [
        wsl_path("Ubuntu-22.04", "/home/me/p/sub/src/a.py"),
        wsl_path("Ubuntu-22.04", "/home/me/p/src/a.py"),
    ]
    assert host_paths("x.py", mapper=wsl) == []  # relative without a folder
    # a compose terminal: container paths through the bind mounts
    local = str(tmp_path / "proj")
    mapper = ContainerMapper((PathMapping(local, "/app", local),))
    assert host_paths("/app/catalog/pricing.py", mapper=PathMapper(), container=mapper) == [
        Path(local) / "catalog" / "pricing.py"
    ]
    rel = host_paths("pricing.py", mapper=PathMapper(), container=mapper, container_cwd="/app/c")
    assert rel == [Path(local) / "c" / "pricing.py"]
    assert host_paths("/usr/lib/x.py", mapper=PathMapper(), container=mapper) == []
    assert host_paths("x.py", mapper=PathMapper(), container=mapper) == []  # no cwd
    # the host: identity, relative against the terminal's folder
    got = host_paths("a.py", mapper=PathMapper(), cwds=[str(tmp_path)])
    assert got == [tmp_path / "a.py"]


def test_several_in_one_line_never_overlap() -> None:
    found = find_links("a.py:1 b/c.py:2 https://h/d.py e.py")
    assert [m.path for m in found] == ["a.py", "b/c.py", "e.py"]
    spans = [(m.start, m.end) for m in found]
    assert spans == sorted(spans)
    assert all(isinstance(m, LinkMatch) for m in found)


@pytest.mark.parametrize(
    ("path", "share"),
    [
        (r"C:\work\a.py", None),
        ("/home/me/a.py", None),
        ("src/a.py", None),
        (r"\\?\C:\work\a.py", None),
        (r"\\.\C:\work\a.py", None),
        (r"\\Evil.Example\S\a.py", r"\\evil.example\s"),
        ("//evil.example/s/a.py", r"\\evil.example\s"),
        (r"\\?\UNC\evil.example\s\a.py", r"\\evil.example\s"),
        (r"\\.\pipe\x.py", ""),
        (r"\\?\Volume{1234}\a.py", ""),
        (r"\\wsl.localhost\Ubuntu\home\a.py", r"\\wsl.localhost\ubuntu"),
    ],
)
def test_remote_share(path: str, share: str | None) -> None:
    from untitled3000.services.terminal.links import remote_share

    assert remote_share(path) == share


def test_network_paths_are_never_probed() -> None:
    from untitled3000.services.terminal.links import may_probe

    assert may_probe(r"C:\work\a.py", windows=True)
    assert may_probe(r"\\wsl.localhost\Ubuntu\home\me\a.py", windows=True)
    assert may_probe(r"\\WSL$\Ubuntu\home\me\a.py", windows=True)
    assert not may_probe(r"\\evil.example\s\a.py", windows=True)
    assert not may_probe(r"\\?\UNC\evil.example\s\a.py", windows=True)
    assert not may_probe(r"\\.\pipe\x.py", windows=True)
    # the project's own share is fine; another share on the same server is not
    trusted = {r"\\nas\work"}
    assert may_probe(r"\\NAS\Work\proj\a.py", trusted, windows=True)
    assert not may_probe(r"\\nas\other\a.py", trusted, windows=True)
    # POSIX: "//x" is a local path
    assert may_probe("//evil.example/s/a.py", windows=False)


def test_host_paths_skip_network_shares() -> None:
    from untitled3000.core.docker import ContainerMapper, PathMapping
    from untitled3000.core.paths import PathMapper

    # a compose mapping that lands on a share (a bind mount of a network folder)
    mapper = ContainerMapper((PathMapping(r"\\evil.example\s", "/app", r"\\evil.example\s"),))
    got = host_paths("/app/a.py", mapper=PathMapper(), container=mapper, windows=True)
    assert got == []
    got = host_paths(
        "/app/a.py",
        mapper=PathMapper(),
        container=mapper,
        windows=True,
        trusted=[r"\\evil.example\s\proj"],
    )
    assert len(got) == 1


@pytest.mark.skipif(sys.platform != "win32", reason="Windows paths through the identity mapper")
def test_host_paths_skip_unc_output_on_windows(tmp_path: Path) -> None:
    from untitled3000.core.paths import PathMapper

    for text in (r"\\evil.example\s\a.py:1", "file://evil.example/s/a.py"):
        (m,) = find_links(text)
        assert host_paths(m.path, mapper=PathMapper(), cwds=[str(tmp_path)]) == []
    (m,) = find_links(r"\\wsl.localhost\Ubuntu\home\me\a.py:9")
    assert host_paths(m.path, mapper=PathMapper(), cwds=[str(tmp_path)]) != []
    (m,) = find_links(r"\\nas\work\proj\a.py:3")
    got = host_paths(m.path, mapper=PathMapper(), trusted=[r"\\nas\work\proj"])
    assert got == [Path(r"\\nas\work\proj\a.py")]
