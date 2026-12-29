"""The new spellings of Plugin API 1.11.0 that need no window: the literals written twice, the
shared lists that report a change, the re-exported backend error codes."""

from __future__ import annotations

import dataclasses
import typing

import pytest

from untitled3000 import api
from untitled3000.api import _deprecation as dep
from untitled3000.api import backend, completion, markers, trees


# == literals written twice ======================================================================
@pytest.mark.parametrize(
    ("alias", "values"),
    [
        (api.EventName, api.EVENTS),
        (completion.CompletionKind, completion.COMPLETION_KINDS),
        (markers.MarginIcon, markers.MARGIN_ICONS),
        (trees.TreeIcon, trees.TREE_ICONS),
    ],
    ids=["EventName", "CompletionKind", "MarginIcon", "TreeIcon"],
)
def test_a_literal_and_its_tuple_list_the_same_names(
    alias: typing.TypeAliasType, values: object
) -> None:
    assert typing.get_args(alias.__value__) == tuple(values)  # type: ignore[arg-type]


# == the backend error codes are in api ==========================================================
@pytest.mark.parametrize("name", backend.__all__)
def test_backend_names_are_re_exported(name: str) -> None:
    assert getattr(api, name) is getattr(backend, name)
    assert name in api.__all__


# == D1: the lists of a group and of a stop report a change =======================================
def _group(views: list[object]) -> api.TabGroup:
    return api.TabGroup(0, views, None, (0, 0, 1, 1))  # type: ignore[arg-type]


def _stop(frames: list[api.StackFrame]) -> api.StoppedEvent:
    return api.StoppedEvent("step", 1, None, frames)


def _frame() -> api.StackFrame:
    return api.StackFrame(1, "main", None, 1)


@pytest.mark.parametrize("make", ["group", "stop"])
def test_the_shared_lists_report_a_change_once_and_read_like_lists(make: str) -> None:
    hits: list[dep.Hit] = []
    dep.set_sink(hits.append)
    try:
        if make == "group":
            obj: typing.Any = _group(["a", "b"])  # type: ignore[list-item]
            items = obj.views
            row = "tab_group.views"
        else:
            obj = _stop([_frame()])
            items = obj.frames
            row = "stopped_event.frames"
        assert isinstance(items, list) and isinstance(items, dep.WarnList)
        assert len(items) >= 1 and items[0] is not None and items.count(items[0]) == 1
        assert not hits  # reads do not report
        assert not hits
        items.append(items[0])
        assert [h.dep.id for h in hits] == [row]
    finally:
        dep.set_sink(None)


def test_a_group_and_a_stop_own_a_copy_of_the_list_they_were_given() -> None:
    views: list[object] = ["a"]
    g = _group(views)
    views.append("b")
    assert list(g.views) == ["a"]
    frames = [_frame()]
    e = _stop(frames)
    frames.clear()
    assert len(e.frames) == 1
    assert e == dataclasses.replace(e, frames=list(e.frames))  # equal to a plain-list twin


# == the lists survive the dataclass helpers and copying =========================================
def _both() -> list[tuple[typing.Any, str]]:
    return [(_group(["a", "b"]), "views"), (_stop([_frame()]), "frames")]


@pytest.mark.parametrize("index", [0, 1])
def test_asdict_astuple_copy_and_replace_keep_the_items(index: int) -> None:
    import copy
    import pickle

    obj, field = _both()[index]
    items = list(getattr(obj, field))
    expected = items if field == "views" else [dataclasses.asdict(i) for i in items]
    assert dataclasses.asdict(obj)[field] == expected
    as_tuple = next(t for t in dataclasses.astuple(obj) if isinstance(t, list))
    assert len(as_tuple) == len(items)
    for twin in (copy.copy(obj), copy.deepcopy(obj), pickle.loads(pickle.dumps(obj))):
        assert len(getattr(twin, field)) == len(items)
    new = dataclasses.replace(obj, **{field: list(items)})
    assert isinstance(getattr(new, field), dep.WarnList) and new == obj
