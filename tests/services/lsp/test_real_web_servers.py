"""Integration tests against the real PHP / Twig / TypeScript / CSS / HTML / JSON servers,
started with the editor's *default* ``lsp.servers`` entries (each skipped when its program is
not installed: ``npm install -g intelephense twiggy-language-server typescript
vscode-langservers-extracted``).

They check that the shipped command lines, language ids and settings are what each server
needs: it starts, and answers one or two requests on a small file of its language.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from lsp_helpers import Recorder

from untitled3000.core import jsonc
from untitled3000.core.async_bridge import AsyncRuntime
from untitled3000.core.paths import package_data_dir
from untitled3000.core.settings import Settings, parse_settings_object
from untitled3000.services.lsp import types as T
from untitled3000.services.lsp.events import DiagnosticsEvent, ServerStateEvent
from untitled3000.services.lsp.manager import LspManager
from untitled3000.services.lsp.servers import ServerSpec, resolve_command, specs_from_settings
from untitled3000.services.lsp.uris import path_to_uri, uri_key

pytestmark = pytest.mark.lsp_integration

TIMEOUT = 60


def p(line: int, ch: int) -> T.Position:
    return {"line": line, "character": ch}


def default_spec(name: str, **changes: Any) -> ServerSpec:
    text = (package_data_dir() / "default_settings.jsonc").read_text(encoding="utf-8")
    settings = Settings()
    settings.set_layer("default", parse_settings_object(jsonc.loads(text)))
    servers = dict(settings.get("lsp.servers"))
    servers[name] = {**servers[name], "enabled": True, **changes}
    (spec,) = [s for s in specs_from_settings(servers) if s.name == name]
    return spec


class Env:
    def __init__(self, root: Path, spec: ServerSpec, *, trusted: bool = True) -> None:
        self.root = root
        self.rec = Recorder()
        self.rt = AsyncRuntime(f"{spec.name}-real").start()
        self.m = LspManager(self.rt, root, [spec], self.rec, trusted=trusted)
        self.name = spec.name

    def open(self, rel: str, language: str) -> str:
        uri = path_to_uri(self.root / rel)
        self.m.open(uri, language, (self.root / rel).read_text(encoding="utf-8"))
        return uri

    def running(self) -> None:
        self.rec.wait(ServerStateEvent, lambda e: e.state == "running", TIMEOUT)

    def close(self) -> None:
        self.m.stop().result(TIMEOUT)
        self.rt.shutdown()


def write(root: Path, rel: str, text: str) -> None:
    f = root / rel
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(text, encoding="utf-8")


def needs(spec: ServerSpec, root: Path) -> None:
    if resolve_command(spec.command, root, trusted=True) is None:
        pytest.skip(f"{spec.command[0]} not installed")


@pytest.fixture
def make_env(tmp_path: Path) -> Iterator[Any]:
    envs: list[Env] = []

    def make(name: str, **kw: Any) -> Env:
        spec = default_spec(name)
        needs(spec, tmp_path)
        env = Env(tmp_path, spec, **kw)
        envs.append(env)
        return env

    yield make
    for env in envs:
        env.close()


PHP = """\
<?php

namespace App\\Service;

final class Greeter
{
    public function greet(string $name): string
    {
        return 'Hello ' . $name;
    }
}

function use_it(): string
{
    $g = new Greeter();
    return $g->greet('Ala');
}
"""


def test_intelephense_php(make_env: Any, tmp_path: Path) -> None:
    write(tmp_path, "src/Service/Greeter.php", PHP)
    write(tmp_path, "composer.json", '{"autoload": {"psr-4": {"App\\\\": "src/"}}}')
    env = make_env("intelephense")
    uri = env.open("src/Service/Greeter.php", "php")
    env.running()
    line = PHP.splitlines().index("    return $g->greet('Ala');")
    locs = env.m.definition(uri, p(line, len("    return $g->gr"))).result(TIMEOUT)
    assert [(uri_key(x["uri"]), x["range"]["start"]["line"]) for x in locs] == [
        (uri_key(uri), PHP.splitlines().index("    public function greet(string $name): string"))
    ]
    syms = env.m.document_symbols(uri).result(TIMEOUT)
    assert "App\\Service\\Greeter" in str(syms) or "Greeter" in str(syms)


TWIG_BASE = """\
<!DOCTYPE html>
<html>
<body>{% block body %}{% endblock %}</body>
</html>
"""
TWIG_PAGE = """\
{% extends 'base.html.twig' %}

{% block body %}
  {% set greeting = 'Hello' %}
  <h1>{{ greeting|upper }}</h1>
{% endblock %}
"""


@pytest.mark.parametrize("trusted", [True, False])
def test_twiggy_twig(make_env: Any, tmp_path: Path, trusted: bool) -> None:
    write(tmp_path, "templates/base.html.twig", TWIG_BASE)
    write(tmp_path, "templates/page.html.twig", TWIG_PAGE)
    env = make_env("twiggy", trusted=trusted)
    uri = env.open("templates/page.html.twig", "twig")
    env.running()
    # the template name in {% extends %} leads to the template
    locs = env.m.definition(uri, p(0, len("{% extends 'ba"))).result(TIMEOUT)
    assert [uri_key(x["uri"]) for x in locs] == [
        uri_key(path_to_uri(tmp_path / "templates" / "base.html.twig"))
    ]


TS = """\
interface Point {
    x: number;
    y: number;
}

export function manhattan(a: Point, b: Point): number {
    return Math.abs(a.x - b.x) + Math.abs(a.y - b.y);
}

const n: string = manhattan({ x: 1, y: 2 }, { x: 3, y: 4 });
"""


def test_typescript_7_ts_and_tsx(make_env: Any, tmp_path: Path) -> None:
    write(tmp_path, "tsconfig.json", '{"compilerOptions": {"strict": true, "jsx": "preserve"}}')
    write(tmp_path, "src/geo.ts", TS)
    write(tmp_path, "src/App.tsx", "export const App = () => <div>{1 + 1}</div>;\n")
    env = make_env("typescript")
    uri = env.open("src/geo.ts", "typescript")
    env.running()
    ev = env.rec.wait(DiagnosticsEvent, lambda e: e.uri == uri and bool(e.diagnostics), TIMEOUT)
    assert any("not assignable" in d["message"] for d in ev.diagnostics)
    line = TS.splitlines().index("export function manhattan(a: Point, b: Point): number {")
    h = env.m.hover(uri, p(line, len("export function manh"))).result(TIMEOUT)
    assert h is not None and "manhattan" in str(h["contents"])
    tsx = env.open("src/App.tsx", "typescript")  # announced as typescriptreact
    h = env.m.hover(tsx, p(0, len("export const Ap"))).result(TIMEOUT)
    assert h is not None and "App" in str(h["contents"])


SCSS = """\
$brand: #336699;

@mixin rounded($r) {
  border-radius: $r;
}

.button {
  color: $brand;
  @include rounded(4px);
  &:hover { colr: red; }
}
"""


def test_css_server_scss(make_env: Any, tmp_path: Path) -> None:
    write(tmp_path, "assets/app.scss", SCSS)
    env = make_env("css")
    uri = env.open("assets/app.scss", "scss")
    env.running()
    ev = env.rec.wait(DiagnosticsEvent, lambda e: e.uri == uri and bool(e.diagnostics), TIMEOUT)
    assert any("colr" in d["message"] for d in ev.diagnostics)
    line = SCSS.splitlines().index("  color: $brand;")
    locs = env.m.definition(uri, p(line, len("  color: $br"))).result(TIMEOUT)
    assert [x["range"]["start"]["line"] for x in locs] == [0]


def test_html_server_formats(make_env: Any, tmp_path: Path) -> None:
    write(tmp_path, "index.html", "<ul><li>a</li><li>b</li></ul>\n")
    env = make_env("html")
    uri = env.open("index.html", "html")
    env.running()
    edits = env.m.formatting(uri, {"tabSize": 2, "insertSpaces": True}).result(TIMEOUT)
    assert edits and "\n  <li>a</li>" in edits[0]["newText"]


def test_json_server_jsonc_allows_comments(make_env: Any, tmp_path: Path) -> None:
    write(tmp_path, "conf.jsonc", '// a comment\n{"a": 1}\n')
    write(tmp_path, "data.json", '// a comment\n{"a": 1}\n')
    env = make_env("json")
    jsonc_uri = env.open("conf.jsonc", "json")  # announced as jsonc
    json_uri = env.open("data.json", "json")
    env.running()
    ev = env.rec.wait(DiagnosticsEvent, lambda e: e.uri == json_uri and bool(e.diagnostics))
    assert any("omment" in d["message"] for d in ev.diagnostics)
    plain = [e for e in env.rec.of(DiagnosticsEvent) if e.uri == jsonc_uri and e.diagnostics]
    assert plain == []
