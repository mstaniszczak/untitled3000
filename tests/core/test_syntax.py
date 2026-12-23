from __future__ import annotations

import pytest

from untitled3000.core.syntax import (
    REGISTRY,
    SyntaxDef,
    all_syntaxes,
    detect_syntax,
    get_syntax,
    is_known,
)


def test_detect_by_extension_and_name() -> None:
    assert detect_syntax("a/b/main.py") == "python"
    assert detect_syntax("C:\\x\\README.MD") == "markdown"
    assert detect_syntax("settings.jsonc") == "json"
    assert detect_syntax("Makefile") == "makefile"
    assert detect_syntax(".gitignore") == "gitignore"
    assert detect_syntax("noext") == "plain"
    assert detect_syntax(None) == "plain"
    assert detect_syntax("x.unknownext") == "plain"


def test_dockerfile_names() -> None:
    for name in (
        "Dockerfile",
        "dockerfile",
        "Containerfile",
        "Dockerfile.dev",
        "Dockerfile.prod",
        "dockerfile.Debug",
        "api.dockerfile",
        "build/web.Dockerfile",
    ):
        assert detect_syntax(name) == "dockerfile", name
    # a known extension wins over the Dockerfile.* pattern
    assert detect_syntax("Dockerfile.md") == "markdown"
    assert detect_syntax("Dockerfile.txt") == "plain"
    assert detect_syntax(".dockerignore") == "gitignore"
    assert detect_syntax("compose.yaml") == "yaml"
    assert get_syntax("dockerfile").line_comment == "#"


def test_associations_override() -> None:
    assert detect_syntax("boot.mpy.txt", {"*.mpy.txt": "python"}) == "python"
    assert detect_syntax("x.py", {"*.py": "nonexistent"}) == "python"


def test_comment_tokens() -> None:
    assert get_syntax("python").line_comment == "#"
    assert get_syntax("json").block_comment == ("/*", "*/")
    assert get_syntax("bogus").id == "plain"


def test_more_config_file_names() -> None:
    cases = {
        ".babelrc": "json",
        ".eslintrc": "json",
        ".prettierrc": "json",
        ".stylelintrc": "json",
        "app/.eslintrc": "json",
        "composer.lock": "json",
        "symfony.lock": "json",
        "tsconfig.json5": "json",
        "demo.code-workspace": "json",
        "phpstan.neon": "yaml",
        "phpstan.neon.dist": "plain",  # only the names the editor knows
        "phpunit.xml.dist": "xml",
        "PHPUnit.XML.dist": "xml",
        "config/phpcs.xml.dist": "xml",
        "translations/messages.fr.xlf": "xml",
        "messages.xliff": "xml",
        "schema.xsd": "xml",
        "style.xsl": "xml",
        "logo.svg": "xml",
        "app.csproj": "xml",
        ".npmrc": "ini",
    }
    for name, sid in cases.items():
        assert detect_syntax(name) == sid, name
    # names a language pack owns stay free of the editor's definitions
    for name in ("index.php", "base.html.twig", ".env", ".env.local", "app.env"):
        assert detect_syntax(name) == "plain", name


def test_typescript_module_files_are_javascript_with_the_typescript_id() -> None:
    js = get_syntax("javascript")
    for name, lid in (("a.mts", "typescript"), ("a.cts", "typescript"), ("a.ts", "typescript")):
        assert detect_syntax(name) == "javascript", name
        assert js.lsp_id(name) == lid, name


def test_json_with_comments_is_jsonc_for_servers() -> None:
    js = get_syntax("json")
    for name in (".babelrc", ".eslintrc", "x.jsonc", "x.json5", "demo.code-workspace"):
        assert js.lsp_id(name) == "jsonc", name
    for name in ("package.json", "composer.lock", ".prettierrc", None):
        assert js.lsp_id(name) == "json", name


# -- language packs (API 1.8.0): the registry --------------------------------------------------


@pytest.fixture
def registered():
    """Register definitions for a test; everything is removed again afterwards."""
    handles = []

    def add(defn: SyntaxDef, owner: str = "pack_a"):
        handles.append(REGISTRY.register(defn, owner))
        return handles[-1]

    yield add
    for h in reversed(handles):
        h.dispose()


def test_a_pack_language_is_detected_and_removed_again(registered) -> None:
    gen = REGISTRY.generation
    h = registered(SyntaxDef("toy", "Toy", ("toy",), line_comment="#"))
    assert REGISTRY.generation > gen
    assert detect_syntax("a.TOY") == "toy"
    assert get_syntax("toy").line_comment == "#"
    assert is_known("toy") and any(s.id == "toy" for s in all_syntaxes())
    assert REGISTRY.owner("toy") == "pack_a"
    h.dispose()
    assert detect_syntax("a.toy") == "plain"
    assert not is_known("toy")
    assert get_syntax("toy").id == "plain"


def test_a_pack_replaces_the_editors_language_of_the_same_id(registered) -> None:
    h = registered(SyntaxDef("css", "CSS (pack)", ("css",), line_comment="//"))
    assert get_syntax("css").name == "CSS (pack)"
    assert detect_syntax("a.scss") == "plain"  # the pack's definition lists only .css
    assert [s.id for s in all_syntaxes()].count("css") == 1
    h.dispose()
    assert get_syntax("css").name == "CSS"
    assert detect_syntax("a.scss") == "css"


def test_plain_and_python_are_reserved() -> None:
    for sid in ("plain", "python"):
        with pytest.raises(ValueError, match="reserved"):
            REGISTRY.register(SyntaxDef(sid, "X", ("x",)), "pack_a")


def test_two_packs_with_one_id_the_first_by_name_wins(registered) -> None:
    registered(SyntaxDef("toy", "Toy B", ("tb",)), owner="pack_b")
    registered(SyntaxDef("toy", "Toy A", ("ta",)), owner="pack_a")
    assert get_syntax("toy").name == "Toy A"
    assert detect_syntax("x.tb") == "plain"
    conflicts = REGISTRY.conflicts()
    assert [(c.kind, c.key, c.winner, c.loser) for c in conflicts] == [
        ("language", "toy", "pack_a", "pack_b")
    ]


def test_packs_win_over_the_editor_at_each_step_and_extension_conflicts(registered) -> None:
    registered(SyntaxDef("nginx", "Nginx", ("conf",)), owner="pack_b")
    registered(SyntaxDef("apache", "Apache", ("conf",), ("httpd.conf",)), owner="pack_c")
    assert detect_syntax("site.conf") == "nginx"  # pack before the editor's ini; b before c
    assert detect_syntax("httpd.conf") == "apache"  # a file name beats an extension
    assert detect_syntax(".editorconfig") == "ini"  # the editor's file name beats packs' ext
    assert detect_syntax("x.cfg", {"*.cfg": "nginx"}) == "nginx"  # associations win
    assert ("extension", "conf", "pack_b", "pack_c") in [
        (c.kind, c.key, c.winner, c.loser) for c in REGISTRY.conflicts()
    ]


def test_longest_suffix_shebangs_and_prefixes(registered) -> None:
    registered(SyntaxDef("php", "PHP", ("php",), shebangs=("php",), first_line_prefixes=("<?php",)))
    registered(SyntaxDef("blade", "Blade", ("blade.php",)))
    assert detect_syntax("v.blade.php") == "blade"
    assert detect_syntax("v.php") == "php"
    assert detect_syntax("script", first_line="<?php echo 1;") == "php"
    assert detect_syntax("script", first_line="#!/usr/bin/php") == "php"
    assert detect_syntax("script", first_line="#!/usr/bin/env php8.3 -n") == "php"
    assert detect_syntax("script", first_line="#!/usr/bin/env -S php -d x=1") == "php"
    assert detect_syntax("script", first_line="#!/usr/bin/env phpx") == "plain"
    assert detect_syntax("script.txt", first_line="<?php") == "plain"  # a name rule matched
    assert detect_syntax("script") == "plain"  # no text known


def test_shebang_program() -> None:
    from untitled3000.core.syntax import shebang_program

    assert shebang_program("#!/bin/sh") == "sh"
    assert shebang_program("#! /usr/bin/env  FOO=1 node --x") == "node"
    assert shebang_program("#!/usr/bin/env -S") is None
    assert shebang_program("<?php") is None


def test_family_and_lsp_ids(registered) -> None:
    registered(
        SyntaxDef(
            "typescript",
            "TypeScript",
            ("ts",),
            extends="javascript",
            lsp_ids=(("tsx", "typescriptreact"),),
        )
    )
    assert REGISTRY.family("typescript") == ("typescript", "javascript")
    assert REGISTRY.family("css") == ("css",)
    assert get_syntax("typescript").lsp_id("a.tsx") == "typescriptreact"
    assert get_syntax("typescript").lsp_id("a.ts") == "typescript"
    # typescript is a syntax now: no longer announced by javascript's table
    assert "typescript" not in REGISTRY.wire_syntax()
    assert REGISTRY.wire_syntax()["typescriptreact"] == "typescript"  # packs win


def test_the_editors_lsp_ids() -> None:
    js = get_syntax("javascript")
    assert [js.lsp_id(f"a.{e}") for e in ("ts", "mts", "tsx", "jsx", "js", "mjs")] == [
        "typescript", "typescript", "typescriptreact", "javascriptreact", "javascript",
        "javascript",
    ]  # fmt: skip
    assert not REGISTRY.known("cpp")  # C / C++ is the cpp pack's (0.10.0)
    assert REGISTRY.wire_syntax() == {
        "typescript": "javascript",
        "typescriptreact": "javascript",
        "javascriptreact": "javascript",
        "jsonc": "json",  # JSON with comments
    }


def test_associations_to_an_unregistered_id_are_ignored() -> None:
    assert detect_syntax("a.toy", {"*.toy": "toy"}) == "plain"


def test_a_language_that_extends_reads_its_parents_settings_below_its_own() -> None:
    from untitled3000.core.semantic_diff.registry import analyzer_for
    from untitled3000.core.settings import LayerData, Settings

    d = REGISTRY.register(
        SyntaxDef(id="typescript", name="TypeScript", extensions=("ts",), extends="javascript"),
        "ts_pack",
    )
    try:
        s = Settings()
        s.set_layer(
            "user",
            LayerData(
                general={"editor": {"tab_size": 8}},
                syntax={
                    "javascript": {"editor": {"tab_size": 2, "rulers": [100]}},
                    "typescript": {"editor": {"rulers": [120]}},
                },
            ),
        )
        assert s.get("editor.tab_size", syntax="typescript") == 2  # the parent's
        assert s.get("editor.rulers", syntax="typescript") == [120]  # its own wins
        assert s.get("editor.tab_size", syntax="css") == 8
        assert analyzer_for("typescript") is analyzer_for("javascript")  # INDENT_FREE
    finally:
        d.dispose()
    assert analyzer_for("typescript") is not analyzer_for("javascript")
