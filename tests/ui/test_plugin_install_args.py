"""*Plugins: Install from URL…*: the typed spec and the command arguments reach the plugin
manager as url / ref / kind / folder / tag prefix (no windows: a fake context)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from untitled3000.ui import dialogs
from untitled3000.ui.commands import plugin_cmds


class FakeManager:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def install(self, url: str, **kw: Any) -> bool:
        self.calls.append({"url": url, **kw})
        return True


class FakeWindow:
    def __init__(self) -> None:
        self.errors: list[str] = []

    def show_error(self, text: str) -> None:
        self.errors.append(text)


def make_ctx() -> Any:
    mgr = FakeManager()
    ctx = SimpleNamespace(
        app=SimpleNamespace(plugins=SimpleNamespace(manager=mgr)), window=FakeWindow()
    )
    return ctx


REPO = "https://github.com/mstaniszczak/untitled3000-plugins"


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        (
            {"url": "https://x/plugin"},
            {"url": "https://x/plugin", "ref": None, "kind": None, "subdir": "", "tag_prefix": ""},
        ),
        (
            {"url": "https://x/plugin", "ref": "v1.0.0"},
            {"url": "https://x/plugin", "ref": "v1.0.0", "kind": "tag", "subdir": ""},
        ),
        (
            {"url": "https://x/plugin", "branch": "dev"},
            {"url": "https://x/plugin", "ref": "dev", "kind": "branch"},
        ),
        (
            {"url": f"{REPO}#vim"},
            {"url": REPO, "ref": None, "subdir": "vim", "tag_prefix": "vim/"},
        ),
        (
            {"url": REPO, "path": "vim", "ref": "v0.1.0"},
            {
                "url": REPO,
                "ref": "vim/v0.1.0",
                "kind": "tag",
                "subdir": "vim",
                "tag_prefix": "vim/",
            },
        ),
        (
            {"url": f"{REPO}#black_format", "prefix": "black-format/", "ref": "v0.2.0"},
            {"ref": "black-format/v0.2.0", "subdir": "black_format", "tag_prefix": "black-format/"},
        ),
        (
            {"url": f"{REPO} path:isort_format tag:v0.1.0"},
            {"url": REPO, "ref": "isort_format/v0.1.0", "kind": "tag", "subdir": "isort_format"},
        ),
    ],
)
def test_arguments(args: dict[str, Any], expected: dict[str, Any]) -> None:
    ctx = make_ctx()
    plugin_cmds.install_from_url(ctx, **args)
    (call,) = ctx.app.plugins.manager.calls
    assert {k: call[k] for k in expected} == expected


def test_typed_spec(monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = make_ctx()
    seen: list[str] = []

    def ask(parent: Any, prompt: str, value: str, check: Any) -> str:
        seen.append(check(""))
        seen.append(check(f"{REPO} path:../x"))
        seen.append(check(f"{REPO}#vim tag:v0.1.0"))
        return f"{REPO}#vim tag:v0.1.0"

    monkeypatch.setattr(dialogs, "ask_name", ask)
    plugin_cmds.install_from_url(ctx)
    assert seen[0].startswith("Type the URL") and seen[1].startswith("The plugin's folder")
    assert seen[2] == ""
    (call,) = ctx.app.plugins.manager.calls
    assert (call["url"], call["ref"], call["subdir"]) == (REPO, "vim/v0.1.0", "vim")


def test_bad_spec_argument_is_an_error() -> None:
    ctx = make_ctx()
    plugin_cmds.install_from_url(ctx, url=f"{REPO}#vim", path="../up")
    assert ctx.app.plugins.manager.calls == []
    assert ctx.window.errors and "relative path" in ctx.window.errors[0]
