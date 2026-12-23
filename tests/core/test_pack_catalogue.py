from __future__ import annotations

import json
from pathlib import Path

from untitled3000.core.pack_catalogue import (
    MAX_CATALOGUE_BYTES,
    load_catalogue,
    parse_catalogue,
    shipped_catalogue,
)


def _pack(**kw: object) -> dict[str, object]:
    base: dict[str, object] = {
        "name": "toy",
        "display_name": "Toy",
        "description": "Toy files.",
        "url": "https://example.com/plugins#toy",
        "languages": ["toy"],
        "extensions": ["toy", "Toy.Cfg"],
        "filenames": ["Toyfile"],
        "shebangs": ["toyrun"],
    }
    base.update(kw)
    return base


def _cat(*packs: object) -> object:
    return parse_catalogue({"version": 1, "packs": list(packs)})


def test_shipped_catalogue_is_valid() -> None:
    c = shipped_catalogue()
    assert c.problems == ()
    assert c.get("cpp") is not None
    assert [p.name for p in c.match("index.php")] == ["php"]
    assert [p.name for p in c.match("base.html.twig")] == ["php"]
    assert [p.name for p in c.match(".env")] == ["php"]
    assert [p.name for p in c.match("app.scss")] == ["css"]
    assert [p.name for p in c.match("theme.less")] == ["css"]
    assert [p.name for p in c.match("server.mjs")] == ["javascript"]
    assert c.match("site.css") == []  # CSS is the editor's own language


def test_match_by_extension_filename_and_shebang() -> None:
    c = parse_catalogue({"version": 1, "packs": [_pack()]})
    assert c.problems == ()
    assert [p.name for p in c.match("a/b/x.TOY")] == ["toy"]
    assert [p.name for p in c.match("x.toy.cfg")] == ["toy"]  # longest suffix, lower-cased
    assert [p.name for p in c.match("TOYFILE")] == ["toy"]
    assert c.match("x.txt") == []
    assert [p.name for p in c.match("script", "#!/usr/bin/env toyrun")] == ["toy"]
    assert [p.name for p in c.match("script", "#!/usr/bin/toyrun3.1")] == ["toy"]
    assert c.match("script", "#!/bin/sh") == []
    assert c.match(None) == []


def test_match_kind_names_the_rule() -> None:
    p = parse_catalogue({"version": 1, "packs": [_pack()]}).packs[0]
    assert p.match_kind("x.toy") == "toy"
    assert p.match_kind("Toyfile") == "filename"
    assert p.match_kind("s", "#!toyrun") == "shebang"


def test_bad_entries_are_skipped_with_problems() -> None:
    c = parse_catalogue(
        {
            "version": 1,
            "packs": [
                _pack(),
                _pack(name="Bad Name"),
                _pack(name="http", url="http://example.com/x"),
                _pack(name="noext", extensions=[], filenames=[], shebangs=[]),
                _pack(name="dup2", extensions=["a" * 40]),
                _pack(name="toy"),
                "nope",
            ],
        }
    )
    assert [p.name for p in c.packs] == ["toy"]
    assert len(c.problems) == 6


def test_bad_top_level() -> None:
    assert parse_catalogue([]).packs == ()
    assert parse_catalogue({"version": 2, "packs": []}).problems
    assert parse_catalogue({"version": 1}).problems


def test_not_installed() -> None:
    c = parse_catalogue({"version": 1, "packs": [_pack(), _pack(name="other")]})
    assert [p.name for p in c.not_installed(["toy"])] == ["other"]


def test_load_errors(tmp_path: Path) -> None:
    assert load_catalogue(tmp_path / "missing.json").problems
    bad = tmp_path / "bad.json"
    bad.write_text("{", encoding="utf-8")
    assert load_catalogue(bad).problems
    big = tmp_path / "big.json"
    big.write_text(" " * (MAX_CATALOGUE_BYTES + 1), encoding="utf-8")
    assert load_catalogue(big).problems
    ok = tmp_path / "ok.json"
    ok.write_text(json.dumps({"version": 1, "packs": [_pack()]}), encoding="utf-8")
    assert len(load_catalogue(ok).packs) == 1
