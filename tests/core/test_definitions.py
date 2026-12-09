"""Built-in go to definition (core/definitions): a small PHP / web project on disk."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from untitled3000.core.definitions import Request, find_definitions, forget

FILES: dict[str, str] = {
    "composer.json": """{
    "autoload": {"psr-4": {"App\\\\": "src/"}},
    "autoload-dev": {"psr-4": {"App\\\\Tests\\\\": "tests/"}}
}""",
    "vendor/composer/autoload_psr4.php": """<?php
$vendorDir = dirname(__DIR__);
$baseDir = dirname($vendorDir);
return array(
    'Symfony\\\\Bundle\\\\FrameworkBundle\\\\' => array($vendorDir . '/symfony/framework-bundle'),
    'Symfony\\\\Bridge\\\\Twig\\\\' => array($vendorDir . '/symfony/twig-bridge'),
    'App\\\\' => array($baseDir . '/src'),
);
""",
    "vendor/symfony/framework-bundle/Controller/AbstractController.php": """<?php
namespace Symfony\\Bundle\\FrameworkBundle\\Controller;

abstract class AbstractController
{
    protected function redirectToRoute(string $route, array $parameters = []): RedirectResponse
    {
    }

    protected function render(string $view, array $parameters = []): Response
    {
    }
}
""",
    "vendor/symfony/twig-bridge/Extension/RoutingExtension.php": """<?php
namespace Symfony\\Bridge\\Twig\\Extension;

use Twig\\Extension\\AbstractExtension;
use Twig\\TwigFunction;

final class RoutingExtension extends AbstractExtension
{
    public function getFunctions(): array
    {
        return [
            new TwigFunction('url', $this->getUrl(...)),
            new TwigFunction('path', $this->getPath(...)),
        ];
    }

    public function getPath(string $name): string
    {
    }

    public function getUrl(string $name): string
    {
    }
}
""",
    "src/Controller/BlogController.php": """<?php
namespace App\\Controller;

use App\\Repository\\PostRepository;
use App\\Entity\\Post as Article;
use Symfony\\Bundle\\FrameworkBundle\\Controller\\AbstractController;
use Symfony\\Component\\Routing\\Attribute\\Route;

#[Route('/blog', name: 'blog_')]
class BlogController extends AbstractController
{
    public const PER_PAGE = 10;

    public function __construct(private PostRepository $posts)
    {
    }

    #[Route('/', name: 'index')]
    public function index(): Response
    {
        $list = $this->posts->findLatest(self::PER_PAGE);
        return $this->render('blog/index.html.twig', ['posts' => $list]);
    }

    #[Route('/{id}', name: 'show', methods: ['GET'])]
    public function show(int $id, Article $article): Response
    {
        $title = $article->getTitle();
        $other = new Article();
        $other->setTitle($title);
        return $this->redirectToRoute('blog_index');
    }
}
""",
    "src/Repository/PostRepository.php": """<?php
namespace App\\Repository;

use App\\Entity\\Post;

class PostRepository
{
    /** @return Post[] */
    public function findLatest(int $n): array
    {
        return [];
    }

    public function first(): Post
    {
    }
}
""",
    "src/Entity/Post.php": """<?php
namespace App\\Entity;

class Post
{
    use TimestampTrait;

    private ?string $title = null;

    public function getTitle(): ?string
    {
        return $this->title;
    }

    public function setTitle(string $title): static
    {
        $this->title = $title;
        return $this;
    }
}
""",
    "src/Entity/TimestampTrait.php": """<?php
namespace App\\Entity;

trait TimestampTrait
{
    public function touch(): void
    {
    }
}
""",
    "src/Twig/AppExtension.php": """<?php
namespace App\\Twig;

use Twig\\Extension\\AbstractExtension;
use Twig\\TwigFilter;
use Twig\\TwigFunction;
use Twig\\Attribute\\AsTwigFunction;

class AppExtension extends AbstractExtension
{
    public function getFilters(): array
    {
        return [
            new TwigFilter('price', [$this, 'formatPrice']),
            new TwigFilter('slug', [SlugRuntime::class, 'slugify']),
        ];
    }

    public function getFunctions(): array
    {
        return [new TwigFunction('area', [$this, 'calculateArea'])];
    }

    public function formatPrice(float $n): string
    {
    }

    public function calculateArea(int $w, int $h): int
    {
    }

    #[AsTwigFunction('greeting')]
    public function greet(string $name): string
    {
    }
}
""",
    "src/Twig/SlugRuntime.php": """<?php
namespace App\\Twig;

class SlugRuntime
{
    public function slugify(string $s): string
    {
    }
}
""",
    "config/routes.yaml": """controllers:
    resource:
        path: ../src/Controller/
        namespace: App\\Controller
    type: attribute

home:
    path: /
    controller: App\\Controller\\HomeController::index

when@dev:
    _errors:
        resource: '@FrameworkBundle/Resources/config/routing/errors.xml'
""",
    "templates/base.html.twig": """<!DOCTYPE html>
<html>
<body>
{% block body %}{% endblock %}
</body>
</html>
""",
    "templates/macros.html.twig": (
        '{% macro badge(text) %}<span class="badge">{{ text }}</span>{% endmacro %}\n'
    ),
    "templates/blog/index.html.twig": """{% extends 'base.html.twig' %}
{% import 'macros.html.twig' as ui %}
{% block body %}
<a href="{{ path('blog_show', {id: 1}) }}" class="btn btn-primary card__title">x</a>
<div id="main" data-controller="hello" data-action="click->hello#greet">
  {{ post.price|price }} {{ area(2, 3) }} {{ greeting('x') }} {{ 'A B'|slug }}
  {{ ui.badge('new') }} <button onclick="toggleMenu()">m</button>
  <span data-hello-target="output"></span>
</div>
{% include 'blog/_card.html.twig' %}
{{ url('home') }}
{% endblock %}
""",
    "templates/blog/_card.html.twig": "<div class='card'></div>\n",
    "assets/styles/_variables.scss": """$primary: #336699;
$gap-size: 4px;
@mixin button-base($c) {
  color: $c;
}
@function double($x) { @return $x * 2; }
%clearfix { clear: both; }
""",
    "assets/styles/app.scss": """@use 'variables' as vars;
@import 'variables';

.btn {
  @include button-base(vars.$primary);
  margin: double($gap_size);
  @extend %clearfix;
  &-primary { color: $primary; }
}

.card {
  &__title { font-weight: bold; }
}

#main { padding: var(--space); }
:root { --space: 8px; }
""",
    "assets/app.js": """import './styles/app.scss';
import { helper } from './lib/helper';

function toggleMenu() {
  helper();
}
""",
    "assets/lib/helper.js": "export function helper() {}\n",
    "assets/controllers/hello_controller.js": """import { Controller } from '@hotwired/stimulus';

export default class extends Controller {
    static targets = ['output'];

    greet() {
        this.outputTarget.textContent = 'Hi';
    }
}
""",
}


@pytest.fixture
def project(tmp_path: Path) -> Path:
    for rel, text in FILES.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    forget()
    return tmp_path


def defs(project: Path, rel: str, needle: str, *, at: int = 0, syntax: str | None = None):
    """Definitions for the caret on ``needle`` (``at`` characters into it) in ``rel``."""
    path = project / rel
    text = path.read_text(encoding="utf-8")
    i = text.index(needle) + at
    if syntax is None:
        ext = path.suffix.lstrip(".")
        syntax = {"js": "javascript", "ts": "typescript"}.get(ext, ext)
    req = Request(syntax, text, i, str(path), str(project))
    return find_definitions(req)


def where(project: Path, locs) -> list[tuple[str, str]]:
    """``(relative path, text of the found line, stripped)``."""
    out = []
    for loc in locs:
        p = Path(loc.path)
        line = p.read_text(encoding="utf-8").split("\n")[loc.line].strip()
        out.append((p.relative_to(project).as_posix(), line))
    return out


def first(project: Path, locs) -> tuple[str, str]:
    assert locs, "nothing found"
    return where(project, locs)[0]


# -- PHP -----------------------------------------------------------------------------------------
def test_php_class_from_use_line_and_type_hint(project: Path) -> None:
    rel = "src/Controller/BlogController.php"
    assert first(project, defs(project, rel, "PostRepository;", at=2)) == (
        "src/Repository/PostRepository.php",
        "class PostRepository",
    )
    # an alias (use … as Article) in a parameter type
    assert first(project, defs(project, rel, "Article $article", at=1))[0] == "src/Entity/Post.php"
    # vendor class through autoload_psr4.php
    assert first(project, defs(project, rel, "extends AbstractController", at=10)) == (
        "vendor/symfony/framework-bundle/Controller/AbstractController.php",
        "abstract class AbstractController",
    )


def test_php_members(project: Path) -> None:
    rel = "src/Controller/BlogController.php"
    # promoted constructor property, then a method of its type
    assert first(project, defs(project, rel, "posts->findLatest", at=1))[1].startswith(
        "public function __construct(private PostRepository $posts)"
    )
    assert first(project, defs(project, rel, "findLatest(self", at=2)) == (
        "src/Repository/PostRepository.php",
        "public function findLatest(int $n): array",
    )
    assert first(project, defs(project, rel, "PER_PAGE)", at=1))[1] == "public const PER_PAGE = 10;"
    # inherited method (vendor parent class)
    assert first(project, defs(project, rel, "redirectToRoute(", at=3))[1].startswith(
        "protected function redirectToRoute("
    )
    # parameter type → method; `new` → method; method returning static → chained
    assert first(project, defs(project, rel, "getTitle()", at=2))[1] == (
        "public function getTitle(): ?string"
    )
    assert first(project, defs(project, rel, "setTitle($title)", at=2))[0] == "src/Entity/Post.php"


def test_php_trait_member_and_property(project: Path) -> None:
    path = project / "src/Entity/Post.php"
    text = path.read_text(encoding="utf-8") + "\nfunction t(Post $p) { $p->touch(); $p->title; }\n"
    path.write_text(text, encoding="utf-8")
    assert first(project, defs(project, "src/Entity/Post.php", "touch();", at=1)) == (
        "src/Entity/TimestampTrait.php",
        "public function touch(): void",
    )
    assert first(project, defs(project, "src/Entity/Post.php", "$this->title;", at=8))[1] == (
        "private ?string $title = null;"
    )


def test_php_variable_goes_to_first_appearance(project: Path) -> None:
    rel = "src/Controller/BlogController.php"
    assert first(project, defs(project, rel, "$title);", at=2))[1] == (
        "$title = $article->getTitle();"
    )
    assert first(project, defs(project, rel, "$article->getTitle", at=3))[1].startswith(
        "public function show(int $id, Article $article)"
    )


def test_php_strings_class_names_only(project: Path) -> None:
    """A class name in a string is resolved; route names, templates and message keys are a
    framework plugin's (Symfony Map's definition provider is asked first)."""
    rel = "src/Controller/BlogController.php"
    assert defs(project, rel, "'blog_index'", at=3) == []
    assert defs(project, rel, "blog/index.html.twig", at=3) == []
    path = project / "src/z.php"
    path.write_text("<?php\n$class = 'App\\\\Entity\\\\Post';\n", encoding="utf-8")
    assert first(project, defs(project, "src/z.php", "Entity", at=1)) == (
        "src/Entity/Post.php",
        "class Post",
    )


def test_php_unknown_receiver_lists_methods_of_that_name(project: Path) -> None:
    path = project / "src/x.php"
    path.write_text("<?php\n$thing->findLatest(1);\n", encoding="utf-8")
    assert where(project, defs(project, "src/x.php", "findLatest", at=1)) == [
        ("src/Repository/PostRepository.php", "public function findLatest(int $n): array")
    ]


# -- Twig ----------------------------------------------------------------------------------------
TPL = "templates/blog/index.html.twig"


def test_twig_markup_css_and_js(project: Path) -> None:
    assert first(project, defs(project, TPL, "btn-primary", at=5)) == (
        "assets/styles/app.scss",
        "&-primary { color: $primary; }",
    )
    assert first(project, defs(project, TPL, "card__title", at=6)) == (
        "assets/styles/app.scss",
        "&__title { font-weight: bold; }",
    )
    assert first(project, defs(project, TPL, 'id="main"', at=5)) == (
        "assets/styles/app.scss",
        "#main { padding: var(--space); }",
    )
    assert first(project, defs(project, TPL, "toggleMenu()", at=2)) == (
        "assets/app.js",
        "function toggleMenu() {",
    )
    # Twig's and Symfony's own names are a plugin's: nothing from the built-in lookup
    for needle in ("blog_show", "|price", "area(2", "base.html.twig", "badge('new')", '"hello"'):
        assert defs(project, TPL, needle, at=2) == []


# -- SCSS / JS -----------------------------------------------------------------------------------
def test_scss_variables_mixins_functions(project: Path) -> None:
    rel = "assets/styles/app.scss"
    assert first(project, defs(project, rel, "$primary; }", at=2)) == (
        "assets/styles/_variables.scss",
        "$primary: #336699;",
    )
    assert first(project, defs(project, rel, "vars.$primary", at=7))[1] == "$primary: #336699;"
    # - and _ are the same in Sass names
    assert first(project, defs(project, rel, "$gap_size", at=2))[1] == "$gap-size: 4px;"
    assert first(project, defs(project, rel, "button-base(", at=2))[1] == (
        "@mixin button-base($c) {"
    )
    assert first(project, defs(project, rel, "double(", at=2))[1].startswith("@function double")
    assert first(project, defs(project, rel, "%clearfix", at=2))[1] == "%clearfix { clear: both; }"
    assert first(project, defs(project, rel, "var(--space)", at=6)) == (
        "assets/styles/app.scss",
        ":root { --space: 8px; }",
    )
    assert first(project, defs(project, rel, "'variables'", at=2))[0] == (
        "assets/styles/_variables.scss"
    )


def test_js_imports_and_functions(project: Path) -> None:
    assert first(project, defs(project, "assets/app.js", "./lib/helper", at=3))[0] == (
        "assets/lib/helper.js"
    )
    assert first(project, defs(project, "assets/app.js", "helper();", at=1)) == (
        "assets/lib/helper.js",
        "export function helper() {}",
    )


def test_nothing_outside_code(project: Path) -> None:
    assert defs(project, "templates/base.html.twig", "DOCTYPE", at=1) == []


def test_php_chain_through_return_types(project: Path) -> None:
    path = project / "src/Controller/BlogController.php"
    text = path.read_text(encoding="utf-8").replace(
        "$list = $this->posts", "$this->posts->first()->getTitle();\n        $list = $this->posts"
    )
    path.write_text(text, encoding="utf-8")
    assert first(
        project, defs(project, "src/Controller/BlogController.php", "getTitle();", at=2)
    ) == (
        "src/Entity/Post.php",
        "public function getTitle(): ?string",
    )


def test_crlf_text_and_markup_in_php(project: Path) -> None:
    path = project / "templates/page.php"
    path.write_text('<?php $a = 1; ?>\r\n<div class="btn">\r\n', encoding="utf-8", newline="")
    text = path.read_bytes().decode()
    i = text.index("btn") + 1
    locs = find_definitions(Request("php", text, i, str(path), str(project)))
    assert where(project, locs)[0] == ("assets/styles/app.scss", ".btn {")


def test_class_name_inside_a_twig_string_in_an_attribute(project: Path) -> None:
    path = project / "templates/t.html.twig"
    path.write_text("<a class=\"x {{ on ? 'btn' : '' }}\">\n", encoding="utf-8")
    assert first(project, defs(project, "templates/t.html.twig", "'btn'", at=2)) == (
        "assets/styles/app.scss",
        ".btn {",
    )


# -- review: edge cases --------------------------------------------------------------------------
def test_php_imports_group_alias_and_declarations(project: Path) -> None:
    path = project / "src/y.php"
    path.write_text(
        "<?php\nnamespace App;\n\nuse App\\Entity\\{Post, TimestampTrait};\n"
        "use App\\Repository\\PostRepository as Repo;\n\n"
        "function make(Repo $r) { return $r; }\n",
        encoding="utf-8",
    )
    assert first(project, defs(project, "src/y.php", "Post,", at=1))[0] == "src/Entity/Post.php"
    assert first(project, defs(project, "src/y.php", "Repo;", at=1))[0] == (
        "src/Repository/PostRepository.php"
    )
    assert first(project, defs(project, "src/y.php", "Repo $r", at=1))[0] == (
        "src/Repository/PostRepository.php"
    )
    # the name being declared is not looked up anywhere
    assert defs(project, "src/y.php", "make(", at=1) == []


def test_css_url_with_slashes_is_not_a_comment(project: Path) -> None:
    (project / "public").mkdir()
    (project / "public/site.css").write_text(
        ".hero { background: url(//cdn.example/x.png) } .after-url { color: red }\n"
        '/* .ghost { } */ .real[data-x="}"] { }\n',
        encoding="utf-8",
    )
    tpl = project / "templates/c.html.twig"
    tpl.write_text('<p class="after-url real ghost"></p>\n', encoding="utf-8")
    assert first(project, defs(project, "templates/c.html.twig", "after-url", at=2))[0] == (
        "public/site.css"
    )
    assert (
        first(project, defs(project, "templates/c.html.twig", "real", at=2))[0] == "public/site.css"
    )
    assert defs(project, "templates/c.html.twig", "ghost", at=2) == []


def test_js_imported_name_wins_over_a_namesake_elsewhere(project: Path) -> None:
    (project / "assets/aaa.js").write_text("function helper() { /* another one */ }\n", "utf-8")
    assert where(project, defs(project, "assets/app.js", "helper();", at=1)) == [
        ("assets/lib/helper.js", "export function helper() {}")
    ]


def test_unsaved_text_belongs_to_the_request(project: Path) -> None:
    from untitled3000.core.definitions.common import index_for

    a = index_for(str(project), {str(project / "x.scss"): "$a: 1;"})
    b = index_for(str(project))
    assert a.read(str(project / "x.scss")) == "$a: 1;"
    assert b.read(str(project / "x.scss")) is None  # same store, no shared overrides


def test_text_cache_is_bounded(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from untitled3000.core.definitions import common

    monkeypatch.setattr(common, "MAX_CACHED_CHARS", 200)
    idx = common.index_for(str(project))
    for f in idx.files((".php", ".twig", ".scss", ".js")):
        idx.read(f)
    assert idx._store.text_chars <= max(200, max(len(t) for _, t in idx._store.texts.values()))
    assert len(idx._store.texts) < len(idx.files((".php", ".twig", ".scss", ".js")))


def test_every_position_of_every_file_is_safe(project: Path) -> None:
    """No lookup raises, wherever the caret is (the public entry point would hide it)."""
    from untitled3000.core.definitions import markup, php, scripts, styles
    from untitled3000.core.definitions.common import index_for

    index = index_for(str(project))
    for rel, text in FILES.items():
        path = str(project / rel)
        ext = rel.rsplit(".", 1)[-1]
        for offset in range(len(text) + 1):
            if ext == "php":
                php.definitions(index, path, text, offset)
            elif ext == "twig":
                markup.definitions(index, path, text, offset, "twig")
            elif ext == "scss":
                styles.definitions(index, path, text, offset, "scss")
            elif ext == "js":
                scripts.definitions(index, path, text, offset, "javascript")


# -- hardening -----------------------------------------------------------------------------------
def test_composer_paths_outside_the_project_are_not_read(tmp_path: Path) -> None:
    """``composer.json`` and the autoload files belong to the project: an absolute folder
    or ``..`` in them must not make a click read files elsewhere."""
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "Secret.php").write_text("<?php\nnamespace Out;\nclass Secret {}\n", "utf-8")
    root = tmp_path / "proj"
    (root / "src").mkdir(parents=True)
    (root / "vendor/composer").mkdir(parents=True)
    (root / "composer.json").write_text(
        json.dumps({"autoload": {"psr-4": {"Out\\": "../outside/", "Abs\\": str(outside)}}}),
        "utf-8",
    )
    (root / "vendor/composer/autoload_psr4.php").write_text(
        "<?php\n$vendorDir = dirname(__DIR__);\n$baseDir = dirname($vendorDir);\n"
        "return array(\n    'Up\\\\' => array($baseDir . '/../outside'),\n);\n",
        "utf-8",
    )
    (root / "vendor/composer/autoload_classmap.php").write_text(
        "<?php\n$vendorDir = dirname(__DIR__);\n$baseDir = dirname($vendorDir);\n"
        "return array(\n    'Map\\\\Secret' => $baseDir . '/../outside/Secret.php',\n);\n",
        "utf-8",
    )
    forget()
    from untitled3000.core.definitions import php
    from untitled3000.core.definitions.common import index_for

    index = index_for(str(root))
    for name in ("Out\\Secret", "Abs\\Secret", "Up\\Secret", "Map\\Secret"):
        assert php.class_file(index, name) is None, name


def test_var_docblock_type_and_a_long_run_of_blanks(project: Path) -> None:
    import time

    path = project / "src/v.php"
    path.write_text(
        "<?php\nnamespace App;\n\nuse App\\Entity\\Post;\n\nclass V\n{\n"
        "    /**\n     * @var Post\n     */\n    private $post;\n\n"
        "    /** @var " + " \t" * 200_000 + "x */\n"
        "    public function run()\n    {\n        $this->post->getTitle();\n    }\n}\n",
        encoding="utf-8",
    )
    started = time.monotonic()
    found = first(project, defs(project, "src/v.php", "getTitle", at=2))
    assert found == ("src/Entity/Post.php", "public function getTitle(): ?string")
    assert time.monotonic() - started < 5.0
