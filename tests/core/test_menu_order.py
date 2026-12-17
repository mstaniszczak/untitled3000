"""Top-level menu order: Preferences second to last, Help last, whatever is added."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from untitled3000.core import jsonc
from untitled3000.core.plugin_manifest import MenuContribution, merge_menu, order_menus

DATA = Path(__file__).resolve().parents[2] / "src" / "untitled3000" / "data"


def captions(spec: list[Any]) -> list[str]:
    return [str(t["caption"]).replace("&", "") for t in spec]


def default_spec() -> list[Any]:
    return jsonc.load(DATA / "default_menu.jsonc")


def test_default_menu_ends_with_preferences_and_help() -> None:
    assert captions(order_menus(default_spec()))[-2:] == ["Preferences", "Help"]


def test_new_menus_go_before_preferences() -> None:
    spec = default_spec()
    for name in ("Terminal", "Docker", "Claude"):
        spec = merge_menu(spec, [MenuContribution(name, f"{name.lower()}.go")])
    out = captions(order_menus(spec))
    assert out[-5:] == ["Terminal", "Docker", "Claude", "Preferences", "Help"]


def test_order_menus_moves_misplaced_tail_menus() -> None:
    spec = [
        {"caption": "&Help", "children": []},
        {"caption": "&File", "children": []},
        {"caption": "&Preferences", "children": []},
        {"caption": "Debug", "children": []},
    ]
    assert captions(order_menus(spec)) == ["File", "Debug", "Preferences", "Help"]
    assert captions(spec) == ["Help", "File", "Preferences", "Debug"]  # not modified


def test_order_menus_without_tail_menus() -> None:
    spec = [{"caption": "A"}, {"caption": "B"}]
    assert captions(order_menus(spec)) == ["A", "B"]
    only_help = [{"caption": "Help"}, {"caption": "A"}]
    assert captions(order_menus(only_help)) == ["A", "Help"]
    assert captions(merge_menu(only_help, [MenuContribution("New", "x.y")])) == [
        "New",
        "Help",
        "A",
    ]  # before the first tail menu; order_menus fixes the rest


def test_contributions_to_existing_tail_menus_stay_in_place() -> None:
    spec = merge_menu(default_spec(), [MenuContribution("Preferences", "demo.prefs")])
    out = order_menus(spec)
    assert captions(out)[-2:] == ["Preferences", "Help"]
    assert out[-2]["children"][-1] == {"command": "demo.prefs"}


def _commands(children: list[Any]) -> list[str]:
    out: list[str] = []
    for c in children:
        if isinstance(c, dict):
            out += [c["command"]] if "command" in c else _commands(c.get("children", []))
        else:
            out.append(c)
    return out


def test_an_entry_goes_next_to_an_editor_entry() -> None:
    spec = default_spec()
    out = merge_menu(
        spec,
        [
            MenuContribution("Code", "cpp.switch", after="lsp.switch_header_source"),
            MenuContribution("code", "cpp.before", before="lsp.switch_header_source"),
            MenuContribution("Code", "cpp.nowhere", after="no.such_command"),
        ],
    )
    code = _commands(next(t for t in out if t["caption"] == "&Code")["children"])
    i = code.index("lsp.switch_header_source")
    assert code[i - 1 : i + 2] == ["cpp.before", "lsp.switch_header_source", "cpp.switch"]
    assert code[-2:] == ["-", "cpp.nowhere"]  # no such entry: appended as before
    assert "cpp.switch" not in _commands(next(t for t in spec if t["caption"] == "&Code")[
        "children"])  # fmt: skip


def test_an_anchor_inside_a_submenu() -> None:
    spec = [
        {"caption": "Tools", "children": [{"caption": "Sub", "children": [{"command": "a.b"}]}]}
    ]
    out = merge_menu(spec, [MenuContribution("Tools", "x.y", after="a.b")])
    assert out[0]["children"][0]["children"] == [{"command": "a.b"}, {"command": "x.y"}]
    assert spec[0]["children"][0]["children"] == [{"command": "a.b"}]  # not modified


def test_an_anchor_through_a_command_alias() -> None:
    aliases = {"lsp.switch_header_source": "cpp.switch"}
    spec: list[Any] = [{"caption": "Code", "children": [{"command": "cpp.switch"}, "-"]}]
    out = merge_menu(
        spec,
        [MenuContribution("Code", "cpp.extra", after="lsp.switch_header_source")],
        lambda cid: aliases.get(cid, cid),
    )
    assert out[0]["children"][:2] == [{"command": "cpp.switch"}, {"command": "cpp.extra"}]
