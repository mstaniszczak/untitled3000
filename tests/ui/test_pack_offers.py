"""The pack offer flow of ``ui/plugins/pack_offers.py`` with fake collaborators (no windows):
what is shown for which file, what each button does, "Never" and its reset."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from untitled3000.core.pack_catalogue import parse_catalogue
from untitled3000.core.session import GlobalState
from untitled3000.ui import dialogs
from untitled3000.ui.plugins.pack_offers import PackOffers

CAT = parse_catalogue(
    {
        "version": 1,
        "packs": [
            {
                "name": "toy",
                "display_name": "Toy",
                "description": "Toy files.",
                "url": "https://example.com/plugins#toy",
                "extensions": ["toy"],
            }
        ],
    }
)


class Page:
    def __init__(self, visible: bool = True) -> None:
        self.frame = SimpleNamespace(
            messages=[], set_status_message=lambda m: self.frame.messages.append(m)
        )
        self.visible = visible
        self.shown: tuple[str, list[str]] | None = None
        self.actions: dict[str, Any] = {}

    def show_pack_offer(self, message: str, actions: list[tuple[str, Any]]) -> None:
        self.shown = (message, [a for a, _ in actions])
        self.actions = dict(actions)

    def IsShown(self) -> bool:
        return self.visible

    def hide_pack_offer(self) -> None:
        self.shown = None

    def press(self, label: str) -> None:
        self.actions[label]()


class Fx:
    def __init__(self, tmp_path: Path, setting: bool = True) -> None:
        self.state = GlobalState()
        self.installs: list[dict[str, Any]] = []
        self.logs: list[str] = []
        manager = SimpleNamespace(install=self._install)
        app = SimpleNamespace(
            state=self.state,
            settings=SimpleNamespace(
                get=lambda k, d=None: setting if k == "plugins.offer_packs" else d
            ),
            paths=SimpleNamespace(state_file=tmp_path / "state.json"),
            separate_instance=False,
        )
        self.host = SimpleNamespace(
            app=app,
            records={},
            store=[],
            manager=manager,
            log=SimpleNamespace(write=lambda n, lvl, m: self.logs.append(f"{n}: {m}")),
        )
        self.fail = False
        self.offers = PackOffers(self.host, CAT)  # type: ignore[arg-type]

    def _install(self, url: str, **kw: Any) -> bool:
        self.installs.append({"url": url, **kw})
        if self.fail:
            if kw.get("on_fail") is not None:
                kw["on_fail"]()
            return True
        if kw.get("then") is not None:
            kw["then"](None)
        return True

    def view(self, name: str, syntax: str = "plain", visible: bool = True) -> tuple[Any, Page]:
        page = Page(visible)
        buf = SimpleNamespace(path=Path(name), syntax=syntax)
        return SimpleNamespace(buffer=buf, page=page, GetLine=lambda n: ""), page


@pytest.fixture
def fx(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Fx:
    monkeypatch.setattr(dialogs, "confirm", lambda *a, **k: True)
    return Fx(tmp_path)


def test_a_plain_file_gets_the_bar_once_per_extension(fx: Fx) -> None:
    v, page = fx.view("a/x.toy")
    fx.offers.consider(v)
    assert page.shown is not None
    msg, buttons = page.shown
    assert "Toy support is available as a plugin" in msg
    assert buttons == ["Install", "Not now", "Never for .toy"]
    v2, page2 = fx.view("b/y.toy")
    fx.offers.consider(v2)
    assert page2.shown is None  # once per extension and session


@pytest.mark.parametrize("name, syntax", [("x.txt", "plain"), ("x.toy", "python")])
def test_no_bar_for_other_files(fx: Fx, name: str, syntax: str) -> None:
    v, page = fx.view(name, syntax)
    fx.offers.consider(v)
    assert page.shown is None


def test_setting_off_means_no_bar(tmp_path: Path) -> None:
    f = Fx(tmp_path, setting=False)
    v, page = f.view("x.toy")
    f.offers.consider(v)
    assert page.shown is None


def test_not_now_hides_and_installs_nothing(fx: Fx) -> None:
    v, page = fx.view("x.toy")
    fx.offers.consider(v)
    page.actions["Not now"]()
    assert fx.installs == [] and fx.state.misc == {}


def test_install_uses_the_install_from_url_path(fx: Fx) -> None:
    v, page = fx.view("x.toy")
    fx.offers.consider(v)
    page.actions["Install"]()
    (call,) = fx.installs
    assert call["url"] == "https://example.com/plugins"
    assert call["subdir"] == "toy"


def test_install_refused_in_the_confirmation(fx: Fx, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dialogs, "confirm", lambda *a, **k: False)
    v, page = fx.view("x.toy")
    fx.offers.consider(v)
    page.actions["Install"]()
    assert fx.installs == []


def test_never_is_remembered_without_saving_then_reset(fx: Fx, tmp_path: Path) -> None:
    v, page = fx.view("x.toy")
    fx.offers.consider(v)
    page.actions["Never for .toy"]()
    assert fx.offers.ignored() == ["ext:toy"]
    assert not (tmp_path / "state.json").exists()  # written when a window closes
    assert page.frame.messages == []
    fx.offers.offered.clear()  # a new session
    v2, page2 = fx.view("z.toy")
    fx.offers.consider(v2)
    assert page2.shown is None
    assert fx.offers.reset() == 1
    fx.offers.consider(v2)
    assert page2.shown is not None


def test_never_of_a_second_instance_says_it_is_for_this_session(fx: Fx) -> None:
    fx.host.app.separate_instance = True
    v, page = fx.view("x.toy")
    fx.offers.consider(v)
    page.actions["Never for .toy"]()
    assert "this session only" in page.frame.messages[0]


def test_a_background_tab_does_not_use_up_the_offer(fx: Fx) -> None:
    bg, bg_page = fx.view("a.toy", visible=False)
    fx.offers.consider(bg)
    assert bg_page.shown is not None and fx.offers.offered == set()
    v, page = fx.view("b.toy")
    fx.offers.consider(v)
    assert page.shown is not None and fx.offers.offered == {"ext:toy"}


def test_install_checks_again_that_the_pack_is_not_there(fx: Fx) -> None:
    v, page = fx.view("x.toy")
    fx.offers.consider(v)
    fx.host.records["toy"] = object()  # installed while the bar was up
    page.actions["Install"]()
    assert fx.installs == [] and "already installed" in page.frame.messages[0]


def test_a_failed_chain_names_the_packs_not_installed(fx: Fx) -> None:
    fx.fail = True
    frame = SimpleNamespace(messages=[], set_status_message=lambda m: frame.messages.append(m))
    fx.offers._install_chain(frame, list(CAT.packs))  # type: ignore[arg-type]
    assert "not installed: toy" in frame.messages[0]
    assert any("toy: language pack was not installed" in m for m in fx.logs)


def test_a_pack_matched_by_shebang_only() -> None:
    cat = parse_catalogue(
        {
            "version": 1,
            "packs": [
                {
                    "name": "toy",
                    "display_name": "Toy",
                    "description": "Toy scripts.",
                    "url": "https://example.com/p#toy",
                    "shebangs": ["toyrun"],
                }
            ],
        }
    )
    assert cat.uses_shebangs and not CAT.uses_shebangs
    offers = PackOffers(
        SimpleNamespace(
            app=SimpleNamespace(
                state=GlobalState(), settings=SimpleNamespace(get=lambda k, d=None: True)
            ),
            records={},
            store=[],
        ),  # type: ignore[arg-type]
        cat,
    )
    page = Page()
    buf = SimpleNamespace(path=Path("script"), syntax="plain")
    view = SimpleNamespace(buffer=buf, page=page)
    offers.consider(view, "#!/usr/bin/env toyrun")  # type: ignore[arg-type]
    assert page.shown is not None and page.shown[1][-1] == "Never for these scripts"
    other = Page()
    offers.consider(SimpleNamespace(buffer=buf, page=other), "#!/bin/sh")  # type: ignore[arg-type]
    assert other.shown is None


def test_dependencies_without_a_window_are_logged(fx: Fx) -> None:
    fx.host.app.active_window = lambda: None
    rec = SimpleNamespace(
        name="app_plugin",
        title="App",
        manifest=SimpleNamespace(requires_packs=("toy",), recommends_packs=("nowhere",)),
    )
    fx.offers.after_install(rec)  # type: ignore[arg-type]
    assert any("requires the language pack 'toy'" in m for m in fx.logs)
    assert any("'nowhere'" in m for m in fx.logs)


def test_find_for_offers_even_with_a_syntax_and_after_never(fx: Fx) -> None:
    v, page = fx.view("x.toy", "python")
    fx.offers.offered.add("ext:toy")
    fx.state.misc["pack_offer_ignored"] = ["ext:toy"]
    v.GetLineEndPosition = lambda n: 0
    v.GetTextRangeRaw = lambda a, b: b""
    frame = SimpleNamespace(active_view=lambda: v, set_status_message=lambda m: None)
    fx.offers.find_for(frame)  # type: ignore[arg-type]
    assert page.shown is not None and page.shown[1] == ["Install", "Not now"]  # no Never


def test_find_for_says_when_nothing_is_known(fx: Fx) -> None:
    v, page = fx.view("x.txt")
    msgs: list[str] = []
    v.GetLineEndPosition = lambda n: 0
    v.GetTextRangeRaw = lambda a, b: b""
    frame = SimpleNamespace(active_view=lambda: v, set_status_message=msgs.append)
    fx.offers.find_for(frame)  # type: ignore[arg-type]
    assert page.shown is None and "No language pack" in msgs[0]


def test_offer_named_for_an_upgrade_path(fx: Fx) -> None:
    v, page = fx.view("x.cpp", "cpp")
    frame = SimpleNamespace(active_view=lambda: v)
    assert fx.offers.offer_named(frame, "toy", "Toy support is a pack now")  # type: ignore[arg-type]
    assert page.shown is not None and page.shown[0] == "Toy support is a pack now"
    assert not fx.offers.offer_named(frame, "unknown")  # type: ignore[arg-type]


def test_retry_blocked_reloads_only_records_waiting_for_a_pack() -> None:
    from untitled3000.ui.plugins.host import PluginHost

    def rec(name: str, waits: bool) -> Any:
        m = SimpleNamespace(requires_packs=("toy",))
        return SimpleNamespace(name=name, state="invalid", waits_for_packs=waits, manifest=m)

    reloaded: list[str] = []
    host = SimpleNamespace(
        records={"a": rec("a", True), "b": rec("b", False)},
        missing_packs=lambda names: [],
        store=SimpleNamespace(is_enabled=lambda n: True),
        _unload=lambda r: None,
        _load=lambda r: reloaded.append(r.name),
    )
    PluginHost.retry_blocked(host)  # type: ignore[arg-type]
    assert reloaded == ["a"]


def test_available_lists_only_not_installed(fx: Fx) -> None:
    assert [p.name for p in fx.offers.available()] == ["toy"]
    fx.host.records["toy"] = object()
    assert fx.offers.available() == []


# -- the C / C++ upgrade path (core/cpp_upgrade.py) ------------------------------------------
CPP_CAT = parse_catalogue(
    {
        "version": 1,
        "packs": [
            {
                "name": "cpp",
                "display_name": "C / C++",
                "description": "C and C++.",
                "url": "https://example.com/plugins#cpp",
                "extensions": ["c", "cpp", "h"],
            }
        ],
    }
)


class CppFx(Fx):
    def __init__(self, tmp_path: Path, layers: dict[str, Any] | None = None) -> None:
        super().__init__(tmp_path)
        from untitled3000.core.settings import LayerData

        given = layers or {}
        self.host.app.settings.layer = lambda n: given.get(n, LayerData())
        self.offers = PackOffers(self.host, CPP_CAT)  # type: ignore[arg-type]
        self.later: list[Any] = []  # background looks at launch.json, run by the test
        self.offers._in_background = lambda fn, done: self.later.append((fn, done))  # type: ignore[method-assign]

    def cpp_view(
        self, name: str, root: Path | None, project: dict[str, Any] | None = None
    ) -> tuple[Any, Page]:
        """A tab of a window whose own project (``root``) has ``project`` as project.json."""
        from untitled3000.core.settings import LayerData, ProjectLayer

        v, page = self.view(name)
        page.frame.project_root = root  # type: ignore[attr-defined]
        own = ProjectLayer(Path("project.json"), LayerData(project or {}), [])
        page.frame.opener = SimpleNamespace(layer_of=lambda r: own if r == root else None)  # type: ignore[attr-defined]
        return v, page

    def run_later(self) -> None:
        for fn, done in self.later:
            done(fn())
        self.later.clear()


@pytest.fixture
def no_confirm(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dialogs, "confirm", lambda *a, **k: True)


def test_cpp_offer_says_it_is_a_plugin_now_after_old_settings(
    tmp_path: Path, no_confirm: None
) -> None:
    from untitled3000.core.settings import LayerData

    fx = CppFx(tmp_path, {"user": LayerData({"lsp": {"clangd": {"path": "/x/clangd"}}})})
    v, page = fx.cpp_view("a.cpp", None)
    fx.offers.consider(v)
    assert page.shown is not None
    assert page.shown[0] == "C / C++ support is a plugin now"
    assert page.shown[1] == ["Install", "Not now", "Never for .cpp"]
    page.press("Install")
    assert (fx.installs[0]["url"], fx.installs[0]["subdir"]) == (
        "https://example.com/plugins",
        "cpp",
    )


def test_cpp_offer_after_a_native_launch_json(tmp_path: Path, no_confirm: None) -> None:
    root = tmp_path / "proj"
    (root / ".untitled").mkdir(parents=True)
    (root / ".untitled" / "launch.json").write_text(
        '{"configurations": [{"name": "a", "type": "lldb-dap"}]}', encoding="utf-8"
    )
    fx = CppFx(tmp_path)
    v, page = fx.cpp_view("a.cpp", root)
    fx.offers.consider(v)
    assert page.shown is None and len(fx.later) == 1  # launch.json is read in a worker
    v2, page2 = fx.cpp_view("b.cpp", root)
    fx.offers.consider(v2)
    assert len(fx.later) == 1  # one look per extension while it is pending
    fx.run_later()
    assert page.shown is not None and page.shown[0] == "C / C++ support is a plugin now"
    assert "ext:cpp" in fx.offers.offered
    fx.offers.consider(v2)
    assert page2.shown is None  # once per extension and session, as any offer


def test_cpp_offer_without_anything_configured_is_the_usual_one(
    tmp_path: Path, no_confirm: None
) -> None:
    root = tmp_path / "proj"
    root.mkdir()
    fx = CppFx(tmp_path)
    v, page = fx.cpp_view("a.cpp", root)
    fx.offers.consider(v)
    fx.run_later()
    assert page.shown is not None
    assert page.shown[0].startswith("C / C++ support is available as a plugin")
    v2, page2 = fx.cpp_view("b.h", None)  # no project: no look at launch.json
    fx.offers.consider(v2)
    assert fx.later == [] and page2.shown is not None


def test_cpp_offer_dropped_when_the_tab_changed_meanwhile(tmp_path: Path, no_confirm: None) -> None:
    root = tmp_path / "proj"
    root.mkdir()
    fx = CppFx(tmp_path)
    v, page = fx.cpp_view("a.cpp", root)
    fx.offers.consider(v)
    v.buffer.syntax = "cpp"  # the pack arrived before the look finished
    fx.run_later()
    assert page.shown is None and "ext:cpp" not in fx.offers.offered


def test_cpp_offer_reads_the_windows_own_project(tmp_path: Path, no_confirm: None) -> None:
    from untitled3000.core.settings import LayerData

    root = tmp_path / "proj"
    root.mkdir()
    # the app-wide project layer belongs to another window's project: not this one's
    other = LayerData({"lsp": {"clangd": {"path": "/x/clangd"}}})
    fx = CppFx(tmp_path, {"project": other})
    v, page = fx.cpp_view("a.cpp", root)
    fx.offers.consider(v)
    fx.run_later()
    assert page.shown is not None and page.shown[0].startswith("C / C++ support is available")
    fx2 = CppFx(tmp_path)
    v2, page2 = fx2.cpp_view("a.cpp", root, {"debug": {"gdb_path": "gdb-14"}})
    fx2.offers.consider(v2)
    assert fx2.later == []  # known from the settings: no look at launch.json
    assert page2.shown is not None and page2.shown[0] == "C / C++ support is a plugin now"
