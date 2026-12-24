"""Retiring Plugin API names (API 1.11.0): the table, the reporting (once per call site, the
sinks, the error switch), the adapters of subclasses and the list that tells when it changes."""

from __future__ import annotations

import re
import threading
import warnings
from pathlib import Path
from typing import Any

import pytest

from tests.api_deprecations import PENDING, TRIGGERS, FakeContext, FakePending, FakeWindowNoThen
from untitled3000 import api
from untitled3000.api import _deprecation as dep
from untitled3000.api._deprecation import Hit, PluginApiDeprecationWarning

GUIDE = Path(__file__).resolve().parents[1] / "docs" / "dev" / "plugin-api-2.md"
ROW = dep.by_id("window.open_file.then")


def collect() -> list[Hit]:
    hits: list[Hit] = []
    dep.set_sink(hits.append)
    return hits


def use(row: dep.Deprecation = ROW) -> None:
    dep.report(row, 1)  # the line of this call is the call site


def test_version_and_export() -> None:
    assert api.VERSION == "1.11.0"
    assert issubclass(api.PluginApiDeprecationWarning, DeprecationWarning)
    assert "PluginApiDeprecationWarning" in api.__all__


# == the guard: every deprecation is complete ====================================================
def test_every_row_is_complete() -> None:
    anchors = set(re.findall(r'<a id="([^"]+)"></a>', GUIDE.read_text(encoding="utf-8")))
    ids = [d.id for d in dep.DEPRECATIONS]
    assert len(ids) == len(set(ids))
    for d in dep.DEPRECATIONS:
        assert d.replacement.strip(), d.id
        assert (d.since, d.removed_in) == ("1.11.0", "2.0.0"), d.id
        assert d.guide in anchors, f"{d.id}: no anchor {d.guide!r} in docs/dev/plugin-api-2.md"
        assert d.id in TRIGGERS or d.id in PENDING, f"{d.id}: no trigger in tests/api_deprecations"
        if d.kind == "keyword":
            assert d.keyword and d.adapter, d.id
        if d.kind == "attribute":
            assert d.name == "*" or d.name.isidentifier(), d.id


def test_triggers_and_pending_name_rows_only() -> None:
    ids = {d.id for d in dep.DEPRECATIONS}
    assert set(TRIGGERS) <= ids and set(PENDING) <= ids
    assert not set(TRIGGERS) & set(PENDING)


@pytest.mark.parametrize("row_id", sorted(TRIGGERS))
def test_each_trigger_warns_exactly_once(row_id: str) -> None:
    hits = collect()
    TRIGGERS[row_id]()
    assert [h.dep.id for h in hits] == [row_id]
    # the same line again: still one (once per call site)
    TRIGGERS[row_id]()
    assert len(hits) == 1


def test_a_keyword_row_names_a_method_of_its_owner() -> None:
    for d in dep.DEPRECATIONS:
        if d.kind == "keyword":
            assert callable(getattr(getattr(api, d.owner), d.name)), d.id


# == reporting ===================================================================================
def test_once_per_call_site() -> None:
    hits = collect()
    dep.report(ROW, 1)
    dep.report(ROW, 1)  # two different lines: two hits
    for _ in range(3):
        dep.report(ROW, 1)  # one line, three times: one hit
    assert len(hits) == 3
    assert len({h.lineno for h in hits}) == 3
    assert all(Path(h.filename).name == "test_api_deprecation.py" for h in hits)


def test_stacklevel_blames_the_caller_of_the_helper() -> None:
    hits = collect()
    use()
    use()
    assert len(hits) == 1  # both calls come from the helper's one line
    assert hits[0].lineno == use.__code__.co_firstlineno + 1


def test_other_deprecation_same_line_is_its_own_hit() -> None:
    hits = collect()
    other = dep.by_id("tab_group.views")
    for row in (ROW, other):
        use(row)
    assert [h.dep.id for h in hits] == [ROW.id, other.id]


def test_a_new_sink_starts_a_new_session() -> None:
    first = collect()
    use()
    use()
    second = collect()
    use()
    assert len(first) == 1
    assert len(second) == 1


def test_message_names_old_new_since_removal_and_place() -> None:
    hits = collect()
    use()
    msg = hits[0].message("vim/main.py:447")
    assert msg == (
        "Plugin API: Window.open_file(then=) is deprecated since 1.11.0 and goes in 2.0.0 — "
        "use the Pending it returns: window.open_file(path).then(fn) (vim/main.py:447)"
    )
    assert "\n" not in msg


def test_default_sink_is_a_warning_at_the_call_site() -> None:
    with pytest.warns(PluginApiDeprecationWarning, match=r"Window\.open_file\(then=\)") as rec:
        use()
    assert Path(rec[0].filename).name == "test_api_deprecation.py"
    assert rec[0].lineno > 0


def test_error_mode_raises_at_the_call_site(monkeypatch: pytest.MonkeyPatch) -> None:
    hits = collect()
    monkeypatch.setenv(dep.ENV_VAR, "error")
    for _ in range(2):  # not once per site: every use raises
        with pytest.raises(PluginApiDeprecationWarning, match="open_file"):
            use()
    assert hits == []
    monkeypatch.setenv(dep.ENV_VAR, "warn")
    use()
    assert len(hits) == 1


def test_error_mode_raises_from_the_adapters_too(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(dep.ENV_VAR, "error")
    with pytest.raises(PluginApiDeprecationWarning):
        FakeContext.on_will_save(None, lambda s: None, languages=["x"])  # type: ignore[arg-type]


def test_strict_for_a_plugin_file_raises_only_there() -> None:
    hits = collect()
    dep.set_sink(hits.append, strict_for=lambda f: f.endswith("test_api_deprecation.py"))
    with pytest.raises(PluginApiDeprecationWarning):
        use()
    dep.set_sink(hits.append, strict_for=lambda f: False)
    use()
    assert len(hits) == 1


def test_strict_argument_raises() -> None:
    hits = collect()
    with pytest.raises(PluginApiDeprecationWarning):
        dep.report(ROW, 1, strict=True)
    assert hits == []


def test_a_failing_sink_does_not_break_the_plugin() -> None:
    def broken(hit: Hit) -> None:
        raise RuntimeError("sink bug")

    dep.set_sink(broken)
    use()  # logged, not raised


def test_dedup_is_thread_safe_and_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    hits = collect()

    def worker() -> None:
        for _ in range(200):
            use()  # one call site, 8 threads x 200 uses

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(hits) == 1
    monkeypatch.setattr(dep, "MAX_SEEN", 4)
    for i in range(10):
        exec(compile("dep.report(row, 1)", f"<site-{i}>", "exec"), {"dep": dep, "row": ROW})
    assert len(dep._seen) <= 4


def test_attribute_hit_names_the_attribute() -> None:
    hits = collect()
    row = dep.by_id("plugin_context.internals")
    dep.report(row, 1, detail="host")
    assert hits[0].label == "PluginContext.host"
    assert "PluginContext.host is deprecated" in hits[0].message()


# == keyword adapters ============================================================================
def test_then_on_a_subclass_without_it_becomes_result_then() -> None:
    hits = collect()
    seen: list[Any] = []
    result = FakeWindowNoThen.open_file(None, "a.py", then=seen.append)  # type: ignore[arg-type,call-arg]
    assert isinstance(result, FakePending) and seen == ["view"]
    assert [h.dep.id for h in hits] == ["window.open_file.then"]


def test_then_stays_when_the_subclass_still_takes_it() -> None:
    class Old(api.Window):  # type: ignore[misc]
        def open_file(
            self, path: Any, *, line: Any = None, column: int = 0, then: Any = None
        ) -> None:  # type: ignore[override]
            got.append(then)

    got: list[Any] = []
    hits = collect()
    marker = object()
    Old.open_file(None, "a", then=marker)  # type: ignore[arg-type]
    assert got == [marker] and len(hits) == 1
    Old.open_file(None, "a")  # type: ignore[arg-type]  # no keyword: no hit, nothing wrapped away
    assert len(hits) == 1


def test_no_then_means_no_report_and_the_plain_result() -> None:
    hits = collect()
    r = FakeWindowNoThen.open_file(None, "a.py")  # type: ignore[arg-type]
    assert isinstance(r, FakePending) and hits == []


def test_languages_is_renamed_when_the_subclass_takes_syntaxes() -> None:
    got: dict[str, Any] = {}

    class New(api.PluginContext):  # type: ignore[misc]
        def on_will_save(  # pyright: ignore[reportIncompatibleMethodOverride]
            self,
            participant: Any,
            *,
            order: int = 100,
            syntaxes: Any = None,  # type: ignore[override]
            timeout: Any = None,
        ) -> Any:
            got.update(syntaxes=syntaxes)

    hits = collect()
    New.on_will_save(None, lambda s: None, languages=["python"])  # type: ignore[arg-type]
    assert got == {"syntaxes": ["python"]} and len(hits) == 1


def test_languages_passes_through_when_the_subclass_has_no_syntaxes() -> None:
    seen: dict[str, Any] = {}

    class Old(api.PluginContext):  # type: ignore[misc]
        def on_will_save(
            self,
            participant: Any,
            *,
            order: int = 100,
            languages: Any = None,  # type: ignore[override]
            timeout: Any = None,
        ) -> Any:
            seen.update(languages=languages)

    collect()
    Old.on_will_save(None, lambda s: None, languages=["python"])  # type: ignore[arg-type]
    assert seen == {"languages": ["python"]}


def test_adapted_methods_keep_their_name_and_a_sub_subclass_is_not_wrapped_twice() -> None:
    assert FakeContext.on_will_save.__name__ == "on_will_save"

    class Child(FakeContext):
        pass

    assert Child.on_will_save is FakeContext.on_will_save  # inherited, not re-wrapped


# == mutation ====================================================================================
def test_warnlist_reads_are_a_plain_list_and_every_change_reports() -> None:
    hits = collect()
    row = dep.by_id("tab_group.views")
    lst = dep.WarnList(row, [3, 1, 2])
    assert lst == [3, 1, 2] and len(lst) == 3 and lst[0] == 3 and 2 in lst
    assert sorted(lst) == [1, 2, 3] and lst + [4] == [3, 1, 2, 4]  # noqa: RUF005
    assert hits == []
    changes = [
        lambda: lst.append(4),
        lambda: lst.extend([5]),
        lambda: lst.insert(0, 0),
        lambda: lst.remove(0),
        lambda: lst.pop(),
        lambda: lst.sort(),
        lambda: lst.reverse(),
        lambda: lst.__setitem__(0, 9),
        lambda: lst.__delitem__(0),
        lambda: lst.__iadd__([7]),
        lambda: lst.__imul__(1),
        lambda: lst.clear(),
    ]
    for i, change in enumerate(changes):
        dep.reset()
        before = len(hits)
        change()
        assert len(hits) == before + 1, i
    assert lst == []


def test_warnlist_blames_the_line_that_changes_it() -> None:
    hits = collect()
    lst = dep.WarnList(dep.by_id("tab_group.views"), [])
    lst.append(1)
    assert Path(hits[0].filename).name == "test_api_deprecation.py"


def test_warnlist_copies_are_plain_lists() -> None:
    import copy
    import pickle

    lst = dep.WarnList(dep.by_id("tab_group.views"), [1, 2])
    for c in (copy.copy(lst), copy.deepcopy(lst), pickle.loads(pickle.dumps(lst)), lst.copy()):
        assert c == [1, 2] and type(c) is list


def test_no_warning_module_noise_without_a_hit() -> None:
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        dep.WarnList(dep.by_id("tab_group.views"), [1])[0]
