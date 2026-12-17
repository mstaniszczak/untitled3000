"""``host.formatters`` without a window (API 1.8.0): which formatters a language gets, the
on-save ones as save participants in order, trusted_only, a missing program told once."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from untitled3000.core.language_packs import (
    FormatterContribution,
    ToolCommand,
    ToolPaths,
)
from untitled3000.core.pack_tools import PACK_FORMATTERS, PackFormatter
from untitled3000.core.settings import LayerData, Settings
from untitled3000.core.syntax import REGISTRY, SyntaxDef
from untitled3000.services.formatting import FormatFailed, FormatterMissing
from untitled3000.ui.plugins.formatters import PluginFormatters

UPPER = "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read().decode().upper().encode())"


def _hub(formatters: dict[str, Any], *, trusted: bool = True, **general: Any) -> Any:
    s = Settings()
    s.set_layer("user", LayerData(general={"format": {"formatters": formatters, **general}}))
    app = SimpleNamespace(settings=s, trust=SimpleNamespace(is_trusted=lambda p: trusted))
    return PluginFormatters(SimpleNamespace(app=app))  # type: ignore[arg-type]


def _will_save(path: Path, text: str) -> Any:
    return SimpleNamespace(path=path, text=text, project_root=path.parent, syntax="toy")


@pytest.fixture
def toy() -> Any:
    d = REGISTRY.register(SyntaxDef(id="toy", name="Toy", extensions=("toy",)), "toy_pack")
    sub = REGISTRY.register(
        SyntaxDef(id="toyx", name="Toy X", extensions=("toyx",), extends="toy"), "toy_pack"
    )
    yield
    sub.dispose()
    d.dispose()


def test_formatters_for_a_language_and_on_save_order(toy: Any) -> None:
    hub = _hub(
        {
            "b": {"command": ["b"], "languages": ["toy"], "on_save": True, "order": 20},
            "a": {"command": ["a"], "languages": ["toy"], "on_save": True, "order": 10},
            "off": {"command": ["c"], "languages": ["toy"], "enabled": False},
            "manual": {"command": ["d"], "languages": ["toy"]},
            "css": {"command": ["e"], "languages": ["css"], "on_save": True},
        }
    )
    assert [f.name for f in hub.for_syntax("toy")] == ["b", "a", "manual"]
    assert [f.name for f in hub.for_syntax("toyx")] == ["b", "a", "manual"]  # extends toy
    from untitled3000.core.save_participants import run_order

    entries = run_order(hub.save_entries("toy"), lambda e: e.spec, "toy")
    assert [e.plugin for e in entries] == ["a", "b"]
    assert all(e.alive for e in entries)


def test_format_on_save_off_per_syntax(toy: Any) -> None:
    hub = _hub({"a": {"command": ["a"], "languages": ["toy"], "on_save": True}})
    hub.host.app.settings.set_layer(
        "project", LayerData(syntax={"toy": {"format": {"on_save": False}}})
    )
    assert hub.save_entries("toy") == []
    assert hub.for_syntax("toy")  # Format: Format File still offers it


def test_a_pack_formatter_runs_only_in_a_trusted_folder(tmp_path: Path, toy: Any) -> None:
    spec = FormatterContribution(
        name="toyfmt",
        languages=("toy",),
        command=ToolCommand({"default": (sys.executable, "-c", UPPER)}),
        on_save=True,
    )
    d = PACK_FORMATTERS.register(
        "toyfmt",
        PackFormatter("toy_pack", ToolPaths("node", sys.executable, str(tmp_path)), spec),
        "toy_pack",
    )
    try:
        cmd = [sys.executable, "-c", UPPER]
        settings = {"toyfmt": {"command": cmd, "languages": ["toy"], "on_save": True}}
        hub = _hub(settings, trusted=False)
        (entry,) = hub.save_entries("toy")
        assert entry.plugin == "toy_pack"  # the pack stands for the plugin (save_order)
        with pytest.raises(FormatFailed, match="trusted folder"):
            asyncio.run(entry.fn(_will_save(tmp_path / "a.toy", "let")))
        hub = _hub(settings, trusted=True)
        (entry,) = hub.save_entries("toy")
        assert asyncio.run(entry.fn(_will_save(tmp_path / "a.toy", "let"))) == "LET"
        assert not hub.running  # the run is over
    finally:
        d.dispose()


def test_a_missing_program_is_told_once_per_session(tmp_path: Path, toy: Any) -> None:
    hub = _hub({"gone": {"command": ["no-such-fmt-xyz"], "languages": ["toy"], "on_save": True}})
    (entry,) = hub.save_entries("toy")
    with pytest.raises(FormatterMissing):
        asyncio.run(entry.fn(_will_save(tmp_path / "a.toy", "x")))
    assert asyncio.run(entry.fn(_will_save(tmp_path / "a.toy", "x"))) is None


def test_a_users_formatter_is_trusted_only_unless_the_user_says_otherwise(
    tmp_path: Path, toy: Any
) -> None:
    cmd = [sys.executable, "-c", UPPER]
    hub = _hub({"up": {"command": cmd, "languages": ["toy"], "on_save": True}}, trusted=False)
    (entry,) = hub.save_entries("toy")
    with pytest.raises(FormatFailed, match="trusted folder"):
        asyncio.run(entry.fn(_will_save(tmp_path / "a.toy", "let")))
    mine = {"up": {"command": cmd, "languages": ["toy"], "on_save": True, "trusted_only": False}}
    hub = _hub(mine, trusted=False)
    (entry,) = hub.save_entries("toy")
    assert asyncio.run(entry.fn(_will_save(tmp_path / "a.toy", "let"))) == "LET"


def test_an_untrusted_project_cannot_switch_a_formatter_on_or_retarget_it() -> None:
    from untitled3000.core.settings_scope import is_machine_key

    for field in ("command", "env", "trusted_only", "enabled", "on_save", "languages", "mode",
                  "cwd"):  # fmt: skip
        assert is_machine_key(f"format.formatters.toyfmt.{field}"), field
    for field in ("title", "order", "timeout_ms", "exit_codes"):
        assert not is_machine_key(f"format.formatters.toyfmt.{field}"), field
    assert not is_machine_key("format.on_save")


def test_cancel_stops_a_running_formatter(tmp_path: Path, toy: Any) -> None:
    """A pack being removed cancels its formatter runs (their process trees are killed)."""
    import concurrent.futures
    import time

    from untitled3000.core.async_bridge import AsyncRuntime

    slow = [sys.executable, "-c", "import time; time.sleep(60)"]
    hub = _hub({"slow": {"command": slow, "languages": ["toy"], "timeout_ms": 60000}})
    rt = AsyncRuntime("fmt-cancel").start()
    hub.host.app.runtime = rt
    try:
        (fmt,) = hub.for_syntax("toy")
        fut = rt.submit(hub.run(fmt, "x", tmp_path / "a.toy", tmp_path))
        deadline = time.monotonic() + 10
        while not hub.running and time.monotonic() < deadline:
            time.sleep(0.01)
        assert hub.running == {"slow": 1}
        t0 = time.monotonic()
        hub.cancel("slow")
        with pytest.raises(concurrent.futures.CancelledError):
            fut.result(10)
        assert time.monotonic() - t0 < 5
        assert not hub.running
    finally:
        rt.shutdown()
