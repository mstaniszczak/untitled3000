"""Integration tests against the real clangd (skipped when it is not installed).

A small C++ project in a temp folder: ``src/main.cpp`` + ``src/geometry.cpp`` +
``include/geometry.h``, compiled per ``build/debug/compile_commands.json`` (a place clangd
does not search by itself: the spec's ``--compile-commands-dir`` discovery must find it).
Polish letters before the symbols check the position conversion: clangd (20 included)
answers only its own ``offsetEncoding`` extension, not LSP 3.17 ``positionEncoding``, so
it speaks UTF-16 with us and every position is converted from / to the editor's UTF-8.
One manager is shared by the module (clangd start + first parse ≈ 1-2 s).
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import pytest
from lsp_helpers import Recorder

from untitled3000.core.async_bridge import AsyncRuntime
from untitled3000.services.lsp import types as T
from untitled3000.services.lsp.events import DiagnosticsEvent, ServerStateEvent
from untitled3000.services.lsp.manager import LspManager
from untitled3000.services.lsp.servers import (
    effective_command,
    resolve_command,
    specs_from_settings,
)
from untitled3000.services.lsp.uris import path_to_uri, uri_key

pytestmark = pytest.mark.lsp_integration

TIMEOUT = 30
HEADER = """\
#pragma once

namespace geo {

struct Point {
    int x;
    int y;
};

int manhattan(const Point& a, const Point& b);

}  // namespace geo
"""
GEOMETRY = """\
#include "geometry.h"

namespace geo {

int manhattan(const Point& a, const Point& b) {
    int dx = a.x - b.x;
    int dy = a.y - b.y;
    return (dx < 0 ? -dx : dx) + (dy < 0 ? -dy : dy);
}

}  // namespace geo
"""
MAIN = """\
#include "geometry.h"

int main() {
    geo::Point żółw{1, 2};
    geo::Point b{4, 6};
    int d = geo::manhattan(żółw, b);
    return d + undefined_name;
}
"""


class Env:
    def __init__(self, m: LspManager, rec: Recorder, root: Path) -> None:
        self.m = m
        self.rec = rec
        self.root = root

    def uri(self, rel: str) -> str:
        return path_to_uri(self.root / rel)


def p(line: int, ch: int) -> T.Position:
    return {"line": line, "character": ch}


def b(s: str) -> int:
    return len(s.encode("utf-8"))


@pytest.fixture(scope="module")
def env(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Env]:
    root = tmp_path_factory.mktemp("cppproj")
    servers = {"clangd": {"command": ["clangd"], "languages": ["cpp", "c"]}}
    if resolve_command(["clangd"], root) is None:
        pytest.skip("clangd not installed")
    (root / "src").mkdir()
    (root / "include").mkdir()
    (root / "include" / "geometry.h").write_text(HEADER, encoding="utf-8")
    (root / "src" / "geometry.cpp").write_text(GEOMETRY, encoding="utf-8")
    (root / "src" / "main.cpp").write_text(MAIN, encoding="utf-8")
    db = root / "build" / "debug"
    db.mkdir(parents=True)
    entries = [
        {
            "directory": str(root),
            "file": str(root / "src" / name),
            "arguments": ["clang++", "-std=c++20", "-Iinclude", "-c", f"src/{name}"],
        }
        for name in ("main.cpp", "geometry.cpp")
    ]
    entries.append(
        {
            "directory": str(root),
            "file": str(root / "src" / "util.c"),
            "arguments": ["clang", "-std=c11", "-c", "src/util.c"],
        }
    )
    (db / "compile_commands.json").write_text(json.dumps(entries), encoding="utf-8")
    specs = specs_from_settings(servers, clangd={"background_index": True})
    assert f"--compile-commands-dir={db}" in effective_command(specs[0], root)
    rt = AsyncRuntime("clangd-real").start()
    rec = Recorder()
    m = LspManager(rt, root, specs, rec)
    for rel in ("src/main.cpp", "src/geometry.cpp", "include/geometry.h"):
        m.open(path_to_uri(root / rel), "cpp", (root / rel).read_text(encoding="utf-8"))
    yield Env(m, rec, root)
    m.stop().result(TIMEOUT)
    rt.shutdown()


def test_starts_with_the_offered_encoding_and_reports_diagnostics(env: Env) -> None:
    env.rec.wait(ServerStateEvent, lambda e: e.state == "running", TIMEOUT)
    client = env.m._servers["clangd"].client  # pyright: ignore[reportPrivateUsage]
    assert client is not None
    # what the server answered decides (LSP default: utf-16); the server's own words in the
    # message say which clangd answered what
    offered = client.capabilities.get("positionEncoding")
    expected = offered if offered in ("utf-8", "utf-32") else "utf-16"
    assert client.encoding == expected, (client.server_info, offered)
    main = env.uri("src/main.cpp")
    ev = env.rec.wait(DiagnosticsEvent, lambda e: e.uri == main and bool(e.diagnostics), TIMEOUT)
    (d,) = [x for x in ev.diagnostics if "undefined_name" in x["message"]]
    col = b("    return d + ")
    assert d["range"]["start"] == p(6, col)  # the include path came from compile_commands
    assert not [x for x in ev.diagnostics if "geometry.h" in x["message"]]


def test_hover_definition_references(env: Env) -> None:
    main = env.uri("src/main.cpp")
    col = b("    int d = geo::manhattan(żółw")  # on the argument "żółw" (UTF-8 bytes)
    h = env.m.hover(main, p(5, col - 2)).result(TIMEOUT)
    assert h is not None and "żółw" in str(h["contents"])
    start = b("    int d = geo::manhattan(")
    assert h.get("range") == {"start": p(5, start), "end": p(5, col)}
    locs = env.m.definition(main, p(5, b("    int d = geo::man"))).result(TIMEOUT)
    assert [uri_key(x["uri"]) for x in locs] == [uri_key(env.uri("src/geometry.cpp"))]
    decl = env.m.declaration(main, p(5, b("    int d = geo::man"))).result(TIMEOUT)
    assert [uri_key(x["uri"]) for x in decl] == [uri_key(env.uri("include/geometry.h"))]
    refs = env.m.references(main, p(3, b("    geo::Point żó"))).result(TIMEOUT)
    assert sorted(x["range"]["start"]["line"] for x in refs) == [3, 5]


def test_completion_and_symbols(env: Env) -> None:
    main = env.uri("src/main.cpp")
    text = MAIN.replace("    return d + undefined_name;", "    b.\n    return d;")
    env.m.resync(main, text)
    lst = env.m.completion(main, p(6, b("    b."))).result(TIMEOUT)
    assert lst is not None
    labels = {it["label"].strip() for it in lst["items"]}
    assert {"x", "y"} <= labels
    env.m.resync(main, MAIN)
    syms = env.m.document_symbols(env.uri("include/geometry.h")).result(TIMEOUT)
    names = [s["name"] for s in syms]
    assert names == ["geo"]
    children = [c["name"] for c in syms[0].get("children", [])]  # type: ignore[union-attr]
    assert "Point" in children and "manhattan" in children


def test_rename_and_formatting(env: Env) -> None:
    main = env.uri("src/main.cpp")
    pos = p(3, b("    geo::Point żó"))
    prep = env.m.prepare_rename(main, pos).result(TIMEOUT)
    assert prep is not None
    edit = env.m.rename(main, pos, "turtle").result(TIMEOUT)
    assert edit is not None
    changes = edit.get("changes") or {
        c["textDocument"]["uri"]: c["edits"]  # type: ignore[index]
        for c in edit.get("documentChanges", [])
    }
    (edits,) = changes.values()
    assert sorted(e["range"]["start"]["line"] for e in edits) == [3, 5]
    assert all(e["newText"] == "turtle" for e in edits)
    ugly = "int   twice( int v ){return v*2;}\n"
    f = env.root / "src" / "ugly.cpp"
    f.write_text(ugly, encoding="utf-8")
    uri = path_to_uri(f)
    env.m.open(uri, "cpp", ugly)
    out = env.m.formatting(uri, {"tabSize": 4, "insertSpaces": True}).result(TIMEOUT)
    assert out  # clang-format (LLVM style) rewrites the spacing
    env.m.close(uri)


def test_c_file_is_parsed_as_c(env: Env) -> None:
    f = env.root / "src" / "util.c"  # compiled with "clang" in compile_commands.json
    text = "int twice(int class) {\n    return class * 2;\n}\n"  # C, not C++
    f.write_text(text, encoding="utf-8")
    uri = path_to_uri(f)
    env.m.open(uri, "cpp", text)
    ev = env.rec.wait(DiagnosticsEvent, lambda e: e.uri == uri, TIMEOUT)
    assert ev.diagnostics == []  # "class" is a valid identifier in C
    env.m.close(uri)
