from __future__ import annotations

import os
import re
import sys
import time
from pathlib import Path

import pytest

from untitled3000.core.markdown import (
    CSS_VARS,
    LinkTarget,
    RenderOptions,
    classify_link,
    filter_raw_html,
    is_network_path,
    is_shell_url,
    network_prompt,
    preview_dir,
    render,
    script_call,
    settle_directory,
    shell_path,
    shell_url,
    slugify,
    theme_vars,
    toggle_task,
)
from untitled3000.core.markdown.highlight import fence_language, pygments_css
from untitled3000.core.paths import package_data_dir
from untitled3000.core.theme import load_theme

REPO = Path(__file__).resolve().parents[2]


def lines_of(html: str) -> list[tuple[str, int, int]]:
    return [
        (m.group(1), int(m.group(2)), int(m.group(3)))
        for m in re.finditer(r'<(\w+)[^>]*? data-line="(\d+)" data-line-end="(\d+)"', html)
    ]


# --------------------------------------------------------------------------- GFM features


def test_gfm_table_strikethrough_autolink() -> None:
    r = render("| a | b |\n|---|:-:|\n| 1 | ~~x~~ |\n\nsee www.example.com and https://x.org\n")
    assert "<table" in r.html and "<th>a</th>" in r.html
    assert 'style="text-align:center"' in r.html
    assert "<s>x</s>" in r.html
    assert '<a href="http://www.example.com">www.example.com</a>' in r.html
    assert '<a href="https://x.org">https://x.org</a>' in r.html


def test_linkify_can_be_disabled() -> None:
    r = render("see https://x.org\n", options=RenderOptions(linkify=False))
    assert "<a " not in r.html


def test_task_list_read_only_by_default() -> None:
    r = render("- [ ] todo\n- [x] done\n")
    assert 'class="contains-task-list"' in r.html
    assert r.html.count('class="task-list-item-checkbox" disabled=""') == 2
    assert 'checked=""' in r.html
    editable = render("- [ ] todo\n", options=RenderOptions(task_toggle=True))
    assert "disabled" not in editable.html


def test_toggle_task_line() -> None:
    assert toggle_task("- [ ] todo") == (3, "x")
    assert toggle_task("  * [x] done") == (5, " ")
    assert toggle_task("> 1. [X] quoted") == (6, " ")
    assert toggle_task("- [ ]") == (3, "x")
    assert toggle_task("- plain item") is None
    assert toggle_task("[ ] not a list") is None
    assert toggle_task("- [ ]x") is None


def test_footnotes_and_alerts() -> None:
    r = render("Text[^1]\n\n[^1]: The note.\n\n> [!WARNING]\n> Careful\n")
    assert 'class="footnote-ref"' in r.html and 'id="fn1"' in r.html
    assert "markdown-alert-warning" in r.html
    # Footnote bodies move to the end of the document: they carry no source lines so the
    # line map stays monotonic for scroll sync.
    tail = r.html[r.html.index('<section class="footnotes"') :]
    assert "data-line" not in tail


def test_front_matter_table_and_title() -> None:
    r = render('---\ntitle: "My Page"\ntags: a, b\n---\n# Heading\n')
    assert r.title == "My Page"
    assert r.front_matter == {"title": "My Page", "tags": "a, b"}
    assert '<table class="front-matter" data-line="0" data-line-end="4">' in r.html
    assert "<th>tags</th><td>a, b</td>" in r.html
    hidden = render("---\ntitle: X\n---\ntext\n", options=RenderOptions(front_matter="hide"))
    assert "front-matter" not in hidden.html and hidden.title == "X"


def test_front_matter_complex_shown_raw() -> None:
    r = render("---\nauthors:\n  - a\n  - b\n---\n# T\n")
    assert '<pre class="front-matter"' in r.html
    assert r.front_matter == {}
    assert r.title == "T"


def test_title_from_first_h1() -> None:
    assert render("## sub\n\n# Main *title*\n\n# Second\n").title == "Main title"
    assert render("just text\n").title == ""


# --------------------------------------------------------------------------- line map


def test_every_block_carries_source_lines() -> None:
    src = (
        "# H\n"  # 0
        "\n"
        "para\n"  # 2
        "more\n"
        "\n"
        "- a\n"  # 5
        "- b\n"
        "\n"
        "> quote\n"  # 8
        "\n"
        "```py\n"  # 10
        "x = 1\n"
        "```\n"
        "\n"
        "---\n"  # 14
        "\n"
        "| a |\n"  # 16
        "|---|\n"
        "| 1 |\n"
    )
    found = lines_of(render(src).html)
    assert ("h1", 0, 1) in found
    assert ("p", 2, 4) in found
    # markdown-it counts the blank line after a list into the list (end is exclusive)
    assert ("ul", 5, 8) in found and ("li", 5, 6) in found and ("li", 6, 8) in found
    assert ("blockquote", 8, 9) in found
    assert ("pre", 10, 13) in found
    assert ("hr", 14, 15) in found
    assert ("table", 16, 19) in found and ("tr", 16, 17) in found and ("tr", 18, 19) in found
    starts = [line for _, line, _ in found]
    assert starts == sorted(starts)


def test_line_count_matches_editor_lines() -> None:
    assert render("").line_count == 1
    assert render("a\nb").line_count == 2
    assert render("a\r\nb\r\n").line_count == 3


def test_crlf_line_map() -> None:
    found = lines_of(render("# A\r\n\r\ntext\r\n").html)
    assert ("h1", 0, 1) in found and ("p", 2, 3) in found


# --------------------------------------------------------------------------- headings


def test_slugify_github_style() -> None:
    assert slugify("Hello World") == "hello-world"
    assert slugify("Zażółć gęślą jaźń") == "zażółć-gęślą-jaźń"
    assert slugify("ŁÓDŹ, Kraków!") == "łódź-kraków"
    assert slugify("A & B") == "a--b"
    assert slugify("C++ / C#") == "c--c"
    assert slugify("snake_case and-dash") == "snake_case-and-dash"
    assert slugify("Version 2.0 (beta)") == "version-20-beta"


def test_heading_ids_unique_and_collected() -> None:
    r = render("# Intro\n\n## Setup\n\n## Setup\n\n### Setup\n\n## `code` in *title*\n")
    assert [(h.level, h.slug, h.line) for h in r.headings] == [
        (1, "intro", 0),
        (2, "setup", 2),
        (2, "setup-1", 4),
        (3, "setup-2", 6),
        (2, "code-in-title", 8),
    ]
    assert r.headings[4].text == "code in title"
    assert 'id="setup-1"' in r.html
    assert '<a class="header-anchor" href="#setup-1" aria-hidden="true" tabindex="-1"></a>' in (
        r.html
    )


def test_polish_heading_anchor_matches_docs_links() -> None:
    r = render("## Kodowanie i końce linii\n\n[go](#kodowanie-i-końce-linii)\n")
    assert r.headings[0].slug == "kodowanie-i-końce-linii"
    assert 'id="kodowanie-i-końce-linii"' in r.html


def test_docs_anchor_links_resolve_to_headings() -> None:
    """Every ``file.md#anchor`` link inside docs/ points at a heading slug we generate."""
    docs = REPO / "docs"
    slugs = {
        p.resolve(): {h.slug for h in render(p.read_text(encoding="utf-8")).headings}
        for p in docs.rglob("*.md")
    }
    checked = 0
    for page in docs.rglob("*.md"):
        for href in re.findall(r"\]\(([^)\s]+)\)", page.read_text(encoding="utf-8")):
            target = classify_link(href, page)
            if target.kind != "markdown" or not target.fragment or target.path is None:
                continue
            resolved = target.path.resolve()
            if resolved in slugs:
                assert target.fragment in slugs[resolved], (page, href)
                checked += 1
    assert checked > 0


# --------------------------------------------------------------------------- code


def test_pygments_highlight_classes() -> None:
    r = render("```python\ndef f():\n    return 1\n```\n")
    assert '<pre class="highlight" data-line="0" data-line-end="4" data-lang="python">' in r.html
    assert '<code class="language-python"><span class="k">def</span>' in r.html
    assert "style=" not in r.html


def test_unknown_language_and_indented_code_are_plain() -> None:
    r = render("```nosuchlang\n<b>x</b>\n```\n\n    indented <i>\n")
    assert '<code class="language-nosuchlang">&lt;b&gt;x&lt;/b&gt;\n</code>' in r.html
    assert "<code>indented &lt;i&gt;\n</code>" in r.html
    assert "<span" not in r.html


def test_highlight_limits_and_options() -> None:
    code = "```python\n" + "x = 1\n" * 50 + "```\n"
    assert "<span" in render(code).html
    assert "<span" not in render(code, options=RenderOptions(highlight_max_chars=10)).html
    assert "<span" not in render(code, options=RenderOptions(highlight=False)).html


def test_fence_language_parsing() -> None:
    assert fence_language("python") == "python"
    assert fence_language('python title="x.py"') == "python"
    assert fence_language("{.Rust}") == "rust"
    assert fence_language("") == ""
    assert "<span" in render('```jsonc\n{"a": 1} // c\n```\n').html


def test_pygments_css_is_current_and_scoped() -> None:
    css_file = preview_dir() / "pygments.css"
    assert css_file.read_text(encoding="utf-8") == pygments_css(), (
        "run: uv run python tools/gen_preview_css.py"
    )
    css = pygments_css()
    assert ':root[data-theme="dark"] .highlight .k {' in css
    assert ':root[data-theme="light"] .highlight .k {' in css
    assert "background" not in "\n".join(
        line for line in css.splitlines() if re.match(r"^\S+ \.highlight \{", line)
    )


# --------------------------------------------------------------------------- mermaid


def test_mermaid_fence_detected_and_escaped() -> None:
    r = render("text\n\n```mermaid\ngraph TD; A-->B; B--><b>C</b>\n```\n")
    assert r.has_mermaid
    assert (
        '<pre class="mermaid" data-line="2" data-line-end="5">'
        "graph TD; A--&gt;B; B--&gt;&lt;b&gt;C&lt;/b&gt;\n</pre>"
    ) in r.html
    assert not render("```python\nmermaid\n```\n").has_mermaid


# --------------------------------------------------------------------------- safety


REMOTE_LOAD = re.compile(
    r"<(?:img|script|iframe|link|video|audio|source|object|embed|image)\b[^>]*?"
    r"""\s(?:src|srcset|href|poster|data)\s*=\s*["']?\s*(?:https?:)?//""",
    re.IGNORECASE,
)


def test_remote_images_become_placeholders() -> None:
    r = render(
        '![logo](https://example.com/logo.png "Logo") ![x](//cdn.example.com/x.gif)\n\n'
        '<img src="https://example.com/raw.png" alt="raw"> <img srcset="http://e.com/a.png 2x">\n'
        '<video poster="https://e.com/p.jpg"></video> <svg><image href="https://e.com/i"/></svg>\n'
    )
    assert REMOTE_LOAD.search(r.html) is None, r.html
    assert '<span class="u3k-remote-image-alt">logo</span>' in r.html
    assert '<a href="https://example.com/logo.png">https://example.com/logo.png</a>' in r.html
    assert 'data-u3k-blocked-src="https://example.com/raw.png"' in r.html


def test_local_images_kept_relative_and_drive_paths_become_file_urls() -> None:
    r = render("![a](img/pic%201.png) ![b](C:\\pics\\b.png) ![c](data:image/png;base64,AAAA)\n")
    assert '<img src="img/pic%201.png" alt="a" loading="lazy" />' in r.html
    assert 'src="file:///C:/pics/b.png"' in r.html
    assert 'src="data:image/png;base64,AAAA"' in r.html


def test_raw_html_filtered() -> None:
    r = render(
        "<script>alert(1)</script>\n\n"
        '<div onclick="steal()" class="x"><kbd>Ctrl</kbd></div>\n\n'
        "<style>body{display:none}</style>\n\n"
        '<iframe src="x.html"></iframe>\n\n'
        "inline <b onmouseover=x>bold</b> <base href='http://evil/'>\n\n"
        "<details><summary>More</summary>\n\nhidden *md*\n\n</details>\n"
    )
    assert "<script" not in r.html.lower() and "&lt;script>" in r.html
    assert "<style" not in r.html and "<iframe" not in r.html and "<base" not in r.html
    assert " onclick=" not in r.html and "data-u3k-blocked-onclick=" in r.html
    assert " onmouseover=" not in r.html
    assert "<kbd>Ctrl</kbd>" in r.html
    assert "<details><summary>More</summary>" in r.html and "<em>md</em>" in r.html


@pytest.mark.parametrize(
    "raw",
    [
        '<img/src="//host/x.png">',
        '<img src="&#47;/host/x.png">',
        '<img src="&#x2F;&#x2F;host/x.png">',
        '<img src="\\\\host\\share\\x.png">',
        '<img src="/\\host/x.png">',
        '<img src="%5C%5Chost%5Cx.png">',
        '<img src="file://host/share/x.png">',
        '<img src="FILE://host/share/x.png">',
        '<img src="file:\\\\host\\share\\x.png">',
        '<img src = "https://e.com/x.png">',
        "<img src=//host/x.png>",
        '<img title=">" src="//host/x.png">',
        '<img srcset="a.png 1x, //host/b.png 2x">',
        '<picture><source srcset="https://e.com/a.webp"></picture>',
        '<div style="background:url(//host/x.png)">x</div>',
        "<div style=\"background-image: URL('file://host/s/x.png')\">x</div>",
        '<div style="background:u\\72l(//host/x)">x</div>',
        '<svg><image href="//host/i.png"/></svg>',
        '<svg><image xlink:href="file://host/s/i.png"/></svg>',
        '<svg><use href="//host/s.svg#a"/></svg>',
        '<svg><rect fill="url(//host/p.svg#g)"/></svg>',
        '<video poster="\\\\host\\p.jpg"></video>',
        '<table background="//host/t.png"><tr><td>x</td></tr></table>',
        '<input type="image" src="//host/i.png">',
        '<img src="x.png" onerror="alert(1)">',
        '<img title=">" onerror="alert(1)" src="x.png">',
    ],
)
def test_filter_blocks_every_remote_load(raw: str) -> None:
    out = filter_raw_html(raw)
    assert REMOTE_LOAD.search(out) is None, out
    assert re.search(r"[\s/]on[a-z]+\s*=", out) is None, out
    assert re.search(r"""\sstyle\s*=\s*["'][^"']*url""", out, re.IGNORECASE) is None, out
    assert (
        re.search(
            r"""\s(?:src|href|xlink:href|poster|background|srcset)\s*=\s*["']?[^"'\s>]*host""", out
        )
        is None
    ), out


def test_filter_keeps_local_and_in_page_resources() -> None:
    keep = (
        '<img src="img/a.png">',
        '<img src="file:///C:/pics/a.png">',
        '<img src="data:image/png;base64,AAAA">',
        '<img srcset="a.png 1x, b.png 2x">',
        '<svg><rect fill="url(#grad)"/></svg>',
        '<div style="color: red">x</div>',
        '<a href="//host/share/x">link</a>',  # a link loads nothing; a click asks the host
    )
    for raw in keep:
        assert filter_raw_html(raw) == raw, raw


def test_network_images_are_placeholders() -> None:
    for src in ("file://host/share/p.png", "//host/p.png", "FILE://HOST/s/p.png"):
        html = render(f"![x]({src})\n").html
        assert "<img" not in html and "u3k-remote-image" in html, src


def test_filter_keeps_web_links_and_plain_text() -> None:
    assert filter_raw_html('<a href="https://e.com">e</a>') == '<a href="https://e.com">e</a>'
    assert filter_raw_html("go on=1") == "go on=1"
    assert filter_raw_html("<scripts>") == "<scripts>"


def test_raw_html_disabled_escapes() -> None:
    r = render("<b>x</b>\n", options=RenderOptions(html=False))
    assert "&lt;b&gt;x&lt;/b&gt;" in r.html


def test_javascript_links_dropped_file_links_kept() -> None:
    r = render("[a](javascript:alert(1)) [b](file:///C:/docs/x.md) [c](C:\\docs\\y.md)\n")
    assert "javascript:" not in r.html.replace("[a](javascript:alert(1))", "")
    assert '<a href="file:///C:/docs/x.md">b</a>' in r.html
    assert '<a href="file:///C:/docs/y.md">c</a>' in r.html


UNTRUSTED = RenderOptions(untrusted=True)


@pytest.mark.parametrize(
    "src",
    [
        "[CI](u3k:thread:0:resolve)",
        "[x](u3k:abc:comment:0:delete)",
        "<u3k:general>",
        "[logs](tools/setup.bat)",
        "[x](file://host/share/payload.exe)",
        "[x](file:///C:/Windows/System32/calc.exe)",
        "[x](C:\\Windows\\notepad.exe)",
        "[y](ms-msdt:/id)",
        "[y](search-ms:query=x)",
        "[x](//evil/share/run.bat)",
        "[x](\\\\evil\\share\\run.bat)",
        "[x](javascript:alert(1))",
        "[x](data:text/html,hi)",
    ],
)
def test_untrusted_text_has_no_non_web_links(src: str) -> None:
    html = render(src + "\n", options=UNTRUSTED).html
    assert "<a " not in html, html


def test_untrusted_text_has_no_raw_html_and_loads_no_images() -> None:
    src = (
        '<img src="//host/x.png"> <a href="u3k:general">g</a> <b>bold</b>\n\n'
        "![p](https://evil.example/p.png) ![f](file://host/share/p.png) "
        "![d](data:image/png;base64,AAAA) ![l](img/local.png)\n"
    )
    for opts in (UNTRUSTED, RenderOptions(untrusted=True, html=True)):  # html can't undo it
        html = render(src, options=opts).html
        assert "<img" not in html and "<b>" not in html and 'href="u3k' not in html
        assert "&lt;img" in html
        assert '<a href="https://evil.example/p.png">' in html  # shown as a link, not loaded


def test_untrusted_text_keeps_web_and_mail_links() -> None:
    html = render(
        "[ok](https://x.org/a) <https://y.org> www.z.org a@b.co [m](mailto:a@b.c)\n",
        options=UNTRUSTED,
    ).html
    for href in ("https://x.org/a", "https://y.org", "http://www.z.org", "mailto:a@b.co"):
        assert f'<a href="{href}">' in html, href
    assert '<a href="mailto:a@b.c">m</a>' in html


# --------------------------------------------------------------------------- shell / assets


def test_is_shell_url_is_exactly_our_shell(tmp_path: Path) -> None:
    url = shell_url()
    assert is_shell_url(url) and is_shell_url(url + "#top") and is_shell_url(url + "?x=1")
    assert is_shell_url(url.replace("file:///", "file://localhost/", 1))
    other = (tmp_path / "repo" / "shell.html").as_uri()
    assert not is_shell_url(other)
    assert not is_shell_url(url.replace("shell.html", "x/shell.html"))
    assert not is_shell_url("https://evil.example/shell.html")
    assert not is_shell_url("file://evil/share/shell.html")
    assert not is_shell_url("")
    if sys.platform == "win32":
        assert is_shell_url(url.upper().replace("FILE:", "file:"))


def test_shell_has_strict_csp_and_no_remote_urls() -> None:
    html = shell_path().read_text(encoding="utf-8")
    m = re.search(r'http-equiv="Content-Security-Policy" content="([^"]+)"', html)
    assert m is not None
    directives = dict(
        (part.split()[0], part.split()[1:]) for part in m.group(1).split(";") if part.strip()
    )
    assert directives["default-src"] == ["'none'"]
    assert "connect-src" not in directives  # falls back to 'none'
    assert directives["script-src"] == ["'self'"]
    assert "'unsafe-eval'" not in m.group(1) and "unsafe-inline" not in str(
        directives["script-src"]
    )
    assert set(directives["img-src"]) == {"'self'", "file:", "data:"}
    assert not any("http" in v for vals in directives.values() for v in vals)
    for asset in ("preview.css", "pygments.css", "preview.js"):
        assert (preview_dir() / asset).is_file()
        assert asset in html
        text = (preview_dir() / asset).read_text(encoding="utf-8")
        assert re.search(r"(?:src|href|url)\s*[=(]\s*[\"']?https?://", text) is None, asset
    assert (preview_dir() / "vendor" / "mermaid" / "mermaid.min.js").is_file()


def test_shell_url_is_file_url() -> None:
    url = shell_url()
    assert url.startswith("file:///") and url.endswith("/data/preview/shell.html")
    assert preview_dir() == package_data_dir() / "preview"


def test_base_url_and_payload(tmp_path: Path) -> None:
    folder = tmp_path / "zażółć dir"
    folder.mkdir()
    r = render("# T\n", base_dir=folder)
    assert r.base_url.startswith("file:///") and r.base_url.endswith("/")
    assert "%20" in r.base_url and " " not in r.base_url
    p = r.payload(key="k1")
    assert p == {
        "html": r.html,
        "baseUrl": r.base_url,
        "lineCount": 2,
        "hasMermaid": False,
        "title": "T",
        "key": "k1",
    }
    assert render("x").payload()["key"] == ""


def test_script_call_json() -> None:
    assert script_call("U3K.scrollToLine", 3.5) == "U3K.scrollToLine(3.5)"
    s = script_call("U3K.setDocument", {"html": '</script>"ż'})
    assert s == 'U3K.setDocument({"html": "</script>\\"ż"})'


def test_theme_vars_from_default_theme() -> None:
    theme = load_theme(package_data_dir() / "themes" / "untitled-dark.jsonc")
    v = theme_vars(theme, font_family="Segoe UI", font_size=11, mono_family="Consolas")
    assert v["dark"] is True
    assert v["--u3k-bg"] == theme.color("background")
    assert v["--u3k-fg"] == theme.color("foreground")
    assert v["--u3k-link"] == "#4fa6ff"
    assert v["--u3k-font-size"] == "11pt"
    assert v["--u3k-font-family"].startswith('"Segoe UI", ')
    assert v["--u3k-mono-family"].startswith('"Consolas", ')
    assert set(k for k in v if k.startswith("--")) <= set(CSS_VARS)
    css = (preview_dir() / "preview.css").read_text(encoding="utf-8")
    for name in CSS_VARS:
        assert f"var({name}" in css, name
    bare = theme_vars(None, font_size="15px")
    assert bare["dark"] is True and bare["--u3k-font-size"] == "15px"
    assert "--u3k-bg" not in bare


# --------------------------------------------------------------------------- links


def test_classify_anchor_and_external() -> None:
    assert classify_link("#intro") == LinkTarget("anchor", fragment="intro")
    assert classify_link("#ko%C5%84ce") == LinkTarget("anchor", fragment="końce")
    assert classify_link("") == LinkTarget("anchor")
    assert classify_link("https://x.org/a?b#c") == LinkTarget("external", url="https://x.org/a?b#c")
    assert classify_link("HTTP://X.ORG").kind == "external"
    assert classify_link("mailto:a@b.c") == LinkTarget("mailto", url="mailto:a@b.c")
    assert classify_link("ftp://x/y").kind == "unsupported"
    assert classify_link("javascript:alert(1)").kind == "unsupported"


def test_classify_relative(tmp_path: Path) -> None:
    current = tmp_path / "docs" / "user" / "README.md"
    t = classify_link("../dev/lsp.md#positions", current)
    assert t.kind == "markdown"
    assert t.path == tmp_path / "docs" / "dev" / "lsp.md"
    assert t.fragment == "positions"
    t = classify_link("my%20notes.markdown?plain=1", current)
    assert (t.kind, t.path, t.query) == (
        "markdown",
        current.parent / "my notes.markdown",
        "plain=1",
    )
    t = classify_link("img/logo.png", current)
    assert (t.kind, t.path) == ("file", current.parent / "img" / "logo.png")
    t = classify_link("../", current)
    assert (t.kind, t.path) == ("directory", tmp_path / "docs")
    t = classify_link("ko%C5%84ce.md", current)
    assert t.path == current.parent / "końce.md"
    assert classify_link("?x=1#y", current) == LinkTarget("anchor", fragment="y", query="x=1")


def test_classify_relative_without_current_file() -> None:
    assert classify_link("other.md").kind == "unsupported"


def test_classify_file_urls() -> None:
    t = classify_link("file:///D:/My%20Docs/a.md#sec")
    assert t.kind == "markdown" and t.fragment == "sec"
    assert t.path == Path("D:/My Docs/a.md")
    t = classify_link("file:///D:/proj/src/../README.MD")
    assert t.path == Path("D:/proj/README.MD") and t.kind == "markdown"
    t = classify_link("file://localhost/C:/x/y.txt?q=1")
    assert (t.kind, t.path, t.query) == ("file", Path("C:/x/y.txt"), "q=1")
    t = classify_link("file:///D:/proj/")
    assert t.kind == "directory"


@pytest.mark.skipif(not Path("C:/").anchor.startswith("C:"), reason="Windows paths")
def test_classify_windows_paths(tmp_path: Path) -> None:
    for href in ("C:\\docs\\a.md", "C:/docs/a.md", "c:%5Cdocs%5Ca.md", "/C:/docs/a.md"):
        t = classify_link(href, tmp_path / "x.md")
        assert t.kind == "markdown", href
        assert str(t.path).lower() == "c:\\docs\\a.md", href
    t = classify_link("file://server/share/dir/a.md")
    assert str(t.path) == "\\\\server\\share\\dir\\a.md"
    t = classify_link("\\\\server\\share\\b.txt")
    assert (t.kind, str(t.path)) == ("file", "\\\\server\\share\\b.txt")
    t = classify_link("/root.md", Path("D:/proj/docs/x.md"))
    assert t.path == Path("D:/root.md")


def test_classify_dot_segments_are_directories(tmp_path: Path) -> None:
    current = tmp_path / "docs" / "README.md"
    for href, want in (
        ("..", tmp_path),
        (".", tmp_path / "docs"),
        ("sub/..", tmp_path / "docs"),
        ("sub/.", tmp_path / "docs" / "sub"),
    ):
        t = classify_link(href, current)
        assert (t.kind, t.path) == ("directory", want), href
    assert classify_link("file:///D:/proj/..").kind == "directory"
    assert classify_link("..md", current).kind == "file"  # a name, not a segment


def test_is_network_path() -> None:
    assert is_network_path(Path("//server/share/x"))
    assert is_network_path(classify_link("file://evil/share/x.hta/").path or Path())
    assert not is_network_path(Path("/usr/share"))
    assert not is_network_path(Path("C:/repo/docs"))


def test_network_prompt_for_every_local_kind_on_another_computer(tmp_path: Path) -> None:
    readme = tmp_path / "README.md"
    for href, want in (
        ("//evil/share/x.txt", "file"),
        ("\\\\evil\\share\\x.txt", "file"),
        ("file://evil/share/x.txt", "file"),
        ("file://evil/share/guide.md#top", "file"),  # markdown: still a file to read
        ("//evil/share/run.bat/", "folder"),
        ("file://evil/share/x.hta/", "folder"),
    ):
        t = classify_link(href, readme)
        assert network_prompt(t, readme) == want, href
        assert network_prompt(t, None) == want, href


def test_network_prompt_not_for_local_or_web_links(tmp_path: Path) -> None:
    readme = tmp_path / "README.md"
    for href in ("notes.txt", "sub/", "..", "#top", "https://x.org/a", "mailto:a@b.c"):
        assert network_prompt(classify_link(href, readme), readme) is None, href
    assert network_prompt(classify_link("file://localhost/C:/x/y.txt"), readme) is None


def test_network_prompt_same_server_as_the_document_does_not_ask() -> None:
    # a README opened from \\nas\docs: its relative links stay on the server it came from
    current = Path("//nas/docs/README.md")
    t = classify_link("//NAS/docs/other.txt", current)
    assert network_prompt(t, current) is None
    t = classify_link("file://evil/share/x.txt", current)
    assert network_prompt(t, current) == "file"


def _launched(target: LinkTarget, is_dir) -> bool:
    """Would the preview hand ``target`` to the system (file manager / ShellExecute)?"""
    return settle_directory(target, is_dir).kind == "directory"


def test_settle_directory_never_launches_a_file(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "docs").mkdir(parents=True)
    (repo / "docs" / "setup.exe").write_bytes(b"MZ")
    readme = repo / "README.md"
    # each one claims "directory" by its trailing slash; none of them is one
    hrefs = ("docs/setup.exe/", "//evil/share/run.bat/", "file://evil/share/x.hta/")
    for href in hrefs:
        t = classify_link(href, readme)
        assert t.kind == "directory", href  # only the claim
        assert not _launched(t, lambda _p: False), href  # no stat: "evil" is not contacted
        settled = settle_directory(t, lambda _p: False)
        assert (settled.kind, settled.path) == ("file", t.path), href  # → the editor
    t = settle_directory(classify_link("docs/setup.exe/", readme), Path.is_dir)
    assert (t.kind, t.path) == ("file", repo / "docs" / "setup.exe")


def test_settle_directory_keeps_real_folders(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "docs" / "sub").mkdir(parents=True)
    readme = repo / "docs" / "README.md"
    for href, want in (
        ("..", repo),
        (".", repo / "docs"),
        ("sub/", repo / "docs" / "sub"),
        ("../docs/sub/", repo / "docs" / "sub"),
    ):
        t = settle_directory(classify_link(href, readme), Path.is_dir)
        assert (t.kind, t.path) == ("directory", want), href


def test_settle_directory_trailing_slash_file_opens_in_editor(tmp_path: Path) -> None:
    (tmp_path / "notes.txt").write_text("x", encoding="utf-8")
    (tmp_path / "guide.md").write_text("# g", encoding="utf-8")
    current = tmp_path / "README.md"
    t = settle_directory(classify_link("notes.txt/", current), Path.is_dir)
    assert (t.kind, t.path) == ("file", tmp_path / "notes.txt")
    t = settle_directory(classify_link("guide.md/#intro", current), Path.is_dir)
    assert (t.kind, t.path, t.fragment) == ("markdown", tmp_path / "guide.md", "intro")
    t = settle_directory(classify_link("missing/", current), Path.is_dir)
    assert t.kind == "file"  # a missing target: the editor reports it


def test_settle_directory_stat_error_is_not_a_folder() -> None:
    def boom(_p: Path) -> bool:
        raise PermissionError("denied")

    t = settle_directory(LinkTarget("directory", Path("x")), boom)
    assert t.kind == "file"
    other = LinkTarget("external", url="https://x.org")
    assert settle_directory(other, boom) is other  # only directories are checked


# --------------------------------------------------------------------------- speed


def _readme_like(size: int) -> str:
    unit = (
        "## Section\n\nSome *text* with `code`, a [link](other.md) and **bold** words. "
        * 3
        + "\n\n- item one\n- item two with https://example.com\n- [ ] task\n\n"
        "| a | b |\n|---|---|\n| 1 | 2 |\n\n"
        "```python\ndef f(x):\n    return x * 2  # comment\n```\n\n> quote\n\n"
    )
    return (unit * (size // len(unit) + 1))[:size]


def test_speed_typical_readme() -> None:
    text = _readme_like(50 * 1024)
    render(text)  # warm-up (lexer imports)
    best = min(_timed(text) for _ in range(3))
    assert best < 0.3, f"50 KB render took {best * 1000:.0f} ms (budget ~100 ms)"


# the macOS CI runners are about half as fast for this (5.3-5.5 s seen there)
_SLOW_RUNNER = sys.platform == "darwin" and bool(os.environ.get("GITHUB_ACTIONS"))
_MB_BUDGET = 10.0 if _SLOW_RUNNER else 5.0
# the docs folder grows every release, so its budget is per megabyte of Markdown: ~0.6-0.9 s/MB
# on a developer machine, 1.1 s/MB seen on a windows-latest runner (2.02 s for 1.8 MB, once)
_DOCS_S_PER_MB = 4.0 if _SLOW_RUNNER else 2.0


def test_speed_one_megabyte_and_docs_folder() -> None:
    took = _timed(_readme_like(1024 * 1024))
    assert took < _MB_BUDGET, f"1 MB render took {took:.2f} s (budget {_MB_BUDGET} s)"
    docs = sorted((REPO / "docs").rglob("*.md"))
    texts = [(p, p.read_text(encoding="utf-8")) for p in docs]  # reading is not rendering
    megabytes = sum(len(t.encode("utf-8")) for _p, t in texts) / (1024 * 1024)
    # warm-up outside the timed loop: tables, and the lexer of every fence language the docs
    # use (loading a lexer is a one-time cost that has nothing to do with rendering speed)
    langs = sorted({m for _p, t in texts for m in re.findall(r"^```([\w+-]+)", t, re.M)})
    render("| a |\n|---|\n| b |\n" + "".join(f"\n```{lang}\nx\n```\n" for lang in langs))
    t0 = time.perf_counter()
    for p, text in texts:
        render(text, base_dir=p.parent)
    took = time.perf_counter() - t0
    budget = _DOCS_S_PER_MB * megabytes
    assert took < budget, (
        f"the docs ({megabytes:.2f} MB) took {took:.2f} s (budget {budget:.2f} s = "
        f"{_DOCS_S_PER_MB} s/MB)"
    )


def _timed(text: str) -> float:
    t0 = time.perf_counter()
    render(text)
    return time.perf_counter() - t0


def test_unique_slug_counters_match_plain_scheme() -> None:
    from untitled3000.core.markdown.render import unique_slug

    used: set[str] = {"a-1"}
    counters: dict[str, int] = {}
    assert [unique_slug("a", used, counters) for _ in range(3)] == ["a", "a-2", "a-3"]
    plain: set[str] = {"a-1"}
    assert [unique_slug("a", plain) for _ in range(3)] == ["a", "a-2", "a-3"]


def test_repeated_headings_render_fast_and_unique() -> None:
    start = time.perf_counter()
    html = render("# Same\n\n" * 3000).html
    assert time.perf_counter() - start < 20.0
    assert 'id="same-2999"' in html


def test_front_matter_pairs_and_hostile_line() -> None:
    from untitled3000.core.markdown.render import parse_front_matter

    assert parse_front_matter("title : 'Hi there' \nkey two: x  y \n# c\n") == {
        "title": "Hi there",
        "key two": "x  y",
    }
    assert parse_front_matter("a: |") is None
    assert parse_front_matter("nokey") is None
    start = time.perf_counter()
    assert parse_front_matter("a" + " " * 100_000 + "x") is None
    assert parse_front_matter("a:" + " x" * 50_000 + " " * 50_000 + "y") is not None
    assert time.perf_counter() - start < 2.0
