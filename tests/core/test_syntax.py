from __future__ import annotations

from untitled3000.core.syntax import detect_syntax, get_syntax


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


def test_web_and_php_files() -> None:
    cases = {
        "src/Controller/HomeController.php": "php",
        "templates/base.html.twig": "twig",
        "templates/_form.twig": "twig",
        "assets/styles/app.scss": "scss",
        "assets/styles/theme.less": "less",
        "assets/styles/app.css": "css",
        "assets/app.js": "javascript",
        "assets/App.jsx": "javascript",
        "vite.config.mjs": "javascript",
        "assets/app.ts": "typescript",
        "assets/App.tsx": "typescript",
        "vite.config.mts": "typescript",
        "composer.lock": "json",
        "symfony.lock": "json",
        ".prettierrc": "json",
        "phpstan.neon": "yaml",
        "phpunit.xml.dist": "xml",
        "translations/messages.fr.xlf": "xml",
        ".npmrc": "ini",
    }
    for name, sid in cases.items():
        assert detect_syntax(name) == sid, name


def test_dotenv_files() -> None:
    for name in (".env", ".env.local", ".env.test", ".env.dist", ".env.prod.local", "app.env"):
        assert detect_syntax(name) == "dotenv", name
    assert get_syntax("dotenv").line_comment == "#"


def test_web_comment_tokens() -> None:
    assert get_syntax("php").line_comment == "//"
    assert get_syntax("twig").block_comment == ("{#", "#}")
    assert get_syntax("twig").line_comment is None
    assert get_syntax("scss").line_comment == "//"
    assert get_syntax("css").line_comment is None
    assert get_syntax("typescript").block_comment == ("/*", "*/")
