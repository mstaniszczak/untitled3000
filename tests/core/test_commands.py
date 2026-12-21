from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

import pytest

from untitled3000.core.commands import (
    CommandArgsError,
    CommandContext,
    CommandError,
    CommandNotFound,
    CommandRegistry,
    CommandSet,
)


class FakeView:
    def __init__(self) -> None:
        self.groups: list[str] = []

    @contextmanager
    def undo_group(self) -> Iterator[None]:
        self.groups.append("begin")
        try:
            yield
        finally:
            self.groups.append("end")


def make() -> tuple[CommandRegistry, list, list]:
    calls: list = []
    errors: list = []
    reg = CommandRegistry(on_error=lambda cid, e: errors.append((cid, str(e))))
    cmds = CommandSet(owner="test")

    @cmds.command("app.hello", title="App: Hello", kind="application")
    def hello(ctx: CommandContext, name: str = "world") -> None:
        """Say hello."""
        calls.append(("hello", name))

    @cmds.command("win.thing", title="Window: Thing")
    def thing(ctx: CommandContext) -> None:
        calls.append(("thing", ctx.window))

    @cmds.command("text.insert", title="Text: Insert", kind="text")
    def insert(ctx: CommandContext, text: str) -> None:
        calls.append(("insert", text))

    @cmds.command("app.focused", kind="application", when="editor_focus")
    def focused(ctx: CommandContext) -> None:
        calls.append("focused")

    @cmds.command("app.boom", title="App: Boom", kind="application")
    def boom(ctx: CommandContext) -> None:
        raise RuntimeError("boom")

    reg.register_set(cmds)
    return reg, calls, errors


def test_execute_with_args_and_defaults() -> None:
    reg, calls, _ = make()
    assert reg.execute("app.hello") is True
    assert reg.execute("app.hello", {"name": "Marcin"}) is True
    assert calls == [("hello", "world"), ("hello", "Marcin")]


def test_unknown_command_and_bad_args_raise() -> None:
    reg, _, _ = make()
    with pytest.raises(CommandNotFound):
        reg.execute("nope")
    with pytest.raises(CommandArgsError):
        reg.execute("app.hello", {"bogus": 1})


def test_kind_requirements() -> None:
    reg, calls, _ = make()
    assert reg.execute("win.thing") is False
    assert reg.execute("win.thing", ctx=CommandContext(window="W")) is True
    assert reg.execute("text.insert", {"text": "x"}, CommandContext(window="W")) is False
    assert calls == [("thing", "W")]


def test_text_commands_run_in_undo_group() -> None:
    reg, calls, _ = make()
    view = FakeView()
    assert reg.execute("text.insert", {"text": "x"}, CommandContext(window="W", view=view))
    assert view.groups == ["begin", "end"]
    assert calls == [("insert", "x")]


def test_when_clause_gates_execution() -> None:
    reg, calls, _ = make()
    assert reg.execute("app.focused") is False
    assert reg.execute("app.focused", ctx=CommandContext(keys={"editor_focus": True})) is True
    assert calls == ["focused"]


def test_command_exceptions_are_reported_not_raised() -> None:
    reg, _, errors = make()
    assert reg.execute("app.boom") is False
    assert errors == [("app.boom", "boom")]


def test_palette_lists_titled_available_commands() -> None:
    reg, _, _ = make()
    ids = {c.id for c in reg.palette_commands(CommandContext(window="W"))}
    assert ids == {"app.hello", "win.thing", "app.boom"}
    ids = {c.id for c in reg.palette_commands(CommandContext(window="W", view=FakeView()))}
    assert "text.insert" in ids


def test_metadata() -> None:
    reg, _, _ = make()
    info = reg.get("app.hello")
    assert info is not None
    assert info.category == "App"
    assert info.short_title == "Hello"
    assert info.description == "Say hello."
    assert info.owner == "test"


def test_duplicate_and_dispose() -> None:
    reg, _, _ = make()
    cmds = CommandSet()

    @cmds.command("app.hello")
    def dup(ctx: CommandContext) -> None: ...

    with pytest.raises(CommandError):
        reg.register_set(cmds)
    other = CommandSet()

    @other.command("x.y")
    def xy(ctx: CommandContext) -> None: ...

    h = reg.register_set(other)
    assert "x.y" in reg
    h.dispose()
    assert "x.y" not in reg


def test_on_executed_listener() -> None:
    reg, _, _ = make()
    seen = []
    reg.on_executed(lambda cid, args, ctx: seen.append((cid, args)))
    reg.execute("app.hello", {"name": "a"})
    reg.execute("app.boom")
    assert seen == [("app.hello", {"name": "a"})]


def test_an_alias_runs_the_command_while_the_id_is_free() -> None:
    from untitled3000.core.commands import CommandInfo

    reg = CommandRegistry()
    ran: list[tuple[str, dict[str, object]]] = []
    reg.on_executed(lambda cid, args, ctx: ran.append((cid, args)))
    reg.register(CommandInfo("cpp.switch", lambda ctx, n=0: None, "C++: Switch", "application"))
    reg.register(CommandInfo("core.thing", lambda ctx: None, "Thing"))
    handle = reg.alias("lsp.switch_header_source", "cpp.switch")
    assert handle is not None
    assert reg.alias("core.thing", "cpp.switch") is None  # an existing command wins
    assert reg.alias("lsp.switch_header_source", "other.cmd") is None  # the first wins
    assert "lsp.switch_header_source" in reg
    info = reg.get("lsp.switch_header_source")
    assert info is not None and info.id == "cpp.switch"
    assert reg.execute("lsp.switch_header_source", {"n": 1}, CommandContext())
    assert ran == [("cpp.switch", {"n": 1})]
    assert [c.id for c in reg.palette_commands(CommandContext())].count("cpp.switch") == 1
    handle.dispose()
    assert "lsp.switch_header_source" not in reg
    with pytest.raises(CommandNotFound):
        reg.execute("lsp.switch_header_source")
