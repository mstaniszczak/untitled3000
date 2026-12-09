"""PHP outline without a language server (core/php_outline.py)."""

from __future__ import annotations

import time

from untitled3000.core.php_outline import php_outline
from untitled3000.core.symbols import Symbol, outline_label
from untitled3000.core.textpos import Pos

CONTROLLER = """<?php

namespace App\\Controller;

use Symfony\\Component\\HttpFoundation\\{Request, Response};

#[Route(path: '/admin/module/goals')]
final class BossController extends AbstractController implements \\Countable
{
    use SomeTrait, Other { foo as bar; }
    private const CSRF = 'goals_hr_exceptions_very_long_token_value';
    public const string TYPED = "x{$a["}"]}y";
    protected ?Foo $foo = null, $bar;
    var $old;
    public static int $count = 0;

    public function __construct(private readonly Service $svc, protected int $n = 3, $plain = []) {}

    #[Route(path: '/team/{_locale}', methods: ['GET'], options: ['expose' => true])]
    public function teamAction(Request $request, string $_locale): Response
    {
        $f = function () { return '}'; };
        $c = new class { public function inner() {} };
        // } a comment brace
        /* { another */
        return $this->render('x.html.twig');
    }

    public function editAction(
        Request $request,
        #[Autowire(service: 'module.goals.service.provider')]
        ?ModuleService $audit = null
    ): Response {
        $x = <<<EOT
        } { "
        EOT;
        return $x;
    }

    private function cycleId(mixed $value): int|null { return null; }
    abstract protected function &refs(array &$a, string ...$rest): static;
    function noVisibility() {}
}
"""


def names(symbols: tuple[Symbol, ...] | list[Symbol]) -> list[str]:
    return [s.name for s in symbols]


def test_class_members_with_visibility_and_signatures() -> None:
    (cls,) = php_outline(CONTROLLER)
    assert (cls.name, cls.kind_label, cls.visibility) == ("BossController", "class", "")
    rows = [(s.kind_label, s.visibility, outline_label(s)) for s in cls.children]
    assert rows == [
        ("constant", "private", "CSRF = 'goals_hr_exceptions_very_lon…"),
        ("constant", "public", 'TYPED: string = "x{$a["}"]}y"'),
        ("property", "protected", "foo: ?Foo"),
        ("property", "protected", "bar: ?Foo"),
        ("property", "public", "old"),
        ("property", "public", "count: int"),
        ("constructor", "public", "__construct(svc: Service, n: int, plain)"),
        ("property", "private", "svc: Service"),  # promoted
        ("property", "protected", "n: int"),
        ("method", "public", "teamAction(request: Request, _locale: string): Response"),
        ("method", "public", "editAction(request: Request, audit: ?ModuleService): Response"),
        ("method", "private", "cycleId(value: mixed): int|null"),
        ("method", "protected", "refs(a: array, ...rest: string): static"),
        ("method", "public", "noVisibility()"),
    ]
    assert cls.qualified == "BossController"
    assert cls.children[9].qualified == "BossController.teamAction"


def test_positions_select_the_name_and_cover_the_body() -> None:
    (cls,) = php_outline(CONTROLLER)
    team = next(s for s in cls.children if s.name == "teamAction")
    line = CONTROLLER.splitlines()[team.selection_range.start.line]
    assert line.strip().startswith("public function teamAction(")
    assert team.range.start.line == team.selection_range.start.line - 1  # the attribute
    closing = CONTROLLER.splitlines()[team.range.end.line]
    assert closing == "    }"
    assert cls.range.end == Pos(len(CONTROLLER.splitlines()) - 1, 1)


def test_utf8_columns() -> None:
    (cls,) = php_outline("<?php class Zażółć { public function gęś(): void {} }")
    assert cls.selection_range == type(cls.selection_range)(
        Pos(0, len(b"<?php class ")), Pos(0, len("<?php class Zażółć".encode()))
    )
    assert names(cls.children) == ["gęś"]


def test_interfaces_enums_traits_and_top_level() -> None:
    src = """<?php
interface Foo { const A = 1; public function bar(): void; }
enum Suit: string implements HasLabel {
    case Hearts = 'H';
    case Spades = 'S';
    const Wild = self::Spades;
    public function label(): string { return match($this) { default => '' }; }
}
trait T { public $x; }
function helper($a, &$b): void {}
const TOP = 1;
$x = Foo::class; $y = enum(1); $z = $obj->function;
?>
<div class="x"><?= $x ?> function notPhp() {}</div>
<?php function after() {}
"""
    syms = php_outline(src)
    assert [(s.kind_label, outline_label(s)) for s in syms] == [
        ("interface", "Foo"),
        ("enum", "Suit"),
        ("class", "T"),
        ("function", "helper(a, b): void"),
        ("constant", "TOP = 1"),
        ("function", "after()"),
    ]
    assert [outline_label(s) for s in syms[1].children] == [
        "Hearts = 'H'",
        "Spades = 'S'",
        "Wild = self::Spades",
        "label(): string",
    ]
    assert [s.kind_label for s in syms[1].children][:2] == ["enum_member", "enum_member"]
    assert syms[0].children[1].visibility == "public"  # interface members: public


def test_namespace_blocks_and_conditional_functions() -> None:
    src = """<?php
namespace A { class One {} }
namespace B {
    if (!function_exists('b')) { function b() {} }
    class Two { public function m() {} }
}
"""
    assert names(php_outline(src)) == ["One", "b", "Two"]


def test_property_hooks_and_typed_constants() -> None:
    src = """<?php class P {
    public string $full { get => $this->a . $this->b; }
    final public const int MAX = 10;
    public function after() {}
}"""
    (cls,) = php_outline(src)
    assert [outline_label(s) for s in cls.children] == ["full: string", "MAX: int = 10", "after()"]


def test_unfinished_code_still_gives_an_outline() -> None:
    src = "<?php\nclass A {\n    public function done() {}\n    public function typing(\n"
    (cls,) = php_outline(src)
    assert names(cls.children) == ["done", "typing"]
    assert php_outline("") == []
    assert php_outline("<html>no php</html>") == []
    assert names(php_outline("<?php class")) == []
    assert names(php_outline("<?php class B { public function x() { if (1) { ")) == ["B"]


def test_speed_5000_lines() -> None:
    method = (
        "    #[Route('/x/{{id}}', name: 'x', methods: ['GET'])]\n"
        "    public function action{n}(Request $request, int $id): Response\n"
        "    {{\n"
        "        $data = ['a' => 1, 'b' => \"x {{$id}}\"];\n"
        "        return $this->render('x.html.twig', $data);\n"
        "    }}\n\n"
    )
    text = "<?php\nclass Big {\n" + "".join(method.format(n=i) for i in range(720)) + "}\n"
    assert text.count("\n") > 5000
    t0 = time.perf_counter()
    (cls,) = php_outline(text)
    elapsed = time.perf_counter() - t0
    assert len(cls.children) == 720
    assert elapsed < 0.5, elapsed


def test_function_without_a_name_yet_does_not_break_the_outline() -> None:
    """Typing ``public function`` (nothing after it yet) used to raise: the pane went empty."""
    text = "<?php\nclass A {\n    public function ok(): void {}\n    public function"
    for tail in ("", " ", " (", " {", " &", " (int $x) {}\n}\n"):
        (cls,) = php_outline(text + tail)
        assert [c.name for c in cls.children] == ["ok"], tail
    assert php_outline("<?php\nfunction") == []
