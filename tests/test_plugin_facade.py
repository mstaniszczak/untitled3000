"""Facades of the editor's objects (Plugin API 1.11.0, F1-F3; ``ui/plugins/facade.py``), on
minimal fake implementations: what a facade has, what it reports, identity and equality.
``tests/ui/test_plugin_facade_ui.py`` repeats the checks with the editor's real classes."""

from __future__ import annotations

import asyncio
import concurrent.futures
import time
from typing import Any

import pytest

from tests.api_deprecations import fake_impl
from untitled3000 import api
from untitled3000.api import _deprecation as dep
from untitled3000.api._deprecation import Hit, PluginApiDeprecationWarning
from untitled3000.ui.plugins import facade
from untitled3000.ui.plugins.facade import FACADED, expose, facade_class, public_names
from untitled3000.ui.plugins.wx_window import WxWindow

ABCS = [a for a, _row in FACADED]


def collect() -> list[Hit]:
    hits: list[Hit] = []
    dep.set_sink(hits.append)
    return hits


def public(cls: type) -> set[str]:
    return {n for n in dir(cls) if not n.startswith("_")}


@pytest.mark.parametrize("abc_cls", ABCS, ids=lambda a: a.__name__)
def test_a_facade_class_has_exactly_the_names_of_its_abc(abc_cls: type) -> None:
    assert public(facade_class(abc_cls)) == public_names(abc_cls)
    assert public(facade_class(abc_cls)) >= public(abc_cls)


@pytest.mark.parametrize("abc_cls", ABCS, ids=lambda a: a.__name__)
def test_isinstance_of_the_abc_still_holds(abc_cls: type) -> None:
    f = expose(fake_impl(abc_cls))
    assert isinstance(f, abc_cls)
    assert facade.is_facade(f) and not facade.is_facade(f._impl)


def test_a_dialog_is_a_web_dialog_and_a_web_surface() -> None:
    f = expose(fake_impl(api.WebDialog))
    assert isinstance(f, api.WebDialog) and isinstance(f, api.WebSurface)
    s = expose(fake_impl(api.WebSurface))
    assert not isinstance(s, api.WebDialog)


def test_a_provider_handle_stays_a_disposable() -> None:
    f = expose(fake_impl(api.PreviewProvider))
    assert isinstance(f, api.Disposable)
    subs = api.Subscriptions()
    assert subs.add(f) is f  # not wrapped in a Disposable of its own


@pytest.mark.parametrize("abc_cls", ABCS, ids=lambda a: a.__name__)
def test_every_name_outside_the_api_warns_and_returns_the_real_attribute(abc_cls: type) -> None:
    hits = collect()
    impl = fake_impl(abc_cls)
    f = expose(impl)
    assert f.leak is impl.leak  # the real attribute
    assert [h.dep.id for h in hits] == [dict(FACADED)[abc_cls]]
    assert hits[0].detail == "leak"
    assert hits[0].label.endswith(".leak")
    assert hits[0].filename == __file__


def test_unknown_names_are_an_attribute_error_without_a_report() -> None:
    hits = collect()
    f = expose(fake_impl(api.PluginContext))
    with pytest.raises(AttributeError):
        f.nothing_like_this  # noqa: B018
    assert getattr(f, "nothing_like_this", None) is None
    assert not hasattr(f, "nothing_like_this")
    assert hits == []


def test_a_probe_for_an_api_name_does_not_report() -> None:
    hits = collect()
    f = expose(fake_impl(api.PluginContext))
    assert getattr(f, "is_trusted", None) is not None
    assert hasattr(f, "on_will_save") and hasattr(f, "subscriptions") is False  # not set on fake
    assert hits == []


def test_underscore_names_of_the_implementation_are_forwarded_and_reported() -> None:
    hits = collect()
    impl = fake_impl(api.Task)
    impl._private = 1
    f = expose(impl)
    assert f._impl is impl  # the facade's own slot: no report
    assert hits == []
    assert f._private == 1  # 1.11.0: forwarded and reported; 2.0.0 raises
    assert [h.detail for h in hits] == ["_private"]
    hits.clear()
    with pytest.raises(AttributeError):
        f._nothing  # noqa: B018
    with pytest.raises(AttributeError):
        f.__nothing__  # noqa: B018  # dunders are never forwarded
    assert hits == []


def test_once_per_call_site() -> None:
    hits = collect()
    f = expose(fake_impl(api.Task))
    for _ in range(3):
        f.leak  # noqa: B018
    f.leak  # noqa: B018  # a second line: a second hit
    assert len(hits) == 2


def test_error_mode_raises_at_the_access(monkeypatch: pytest.MonkeyPatch) -> None:
    f = expose(fake_impl(api.Task))
    monkeypatch.setenv(dep.ENV_VAR, "error")
    with pytest.raises(PluginApiDeprecationWarning, match=r"Task\.leak"):
        f.leak  # noqa: B018
    # a probe with a default does not hide it: only AttributeError is swallowed
    with pytest.raises(PluginApiDeprecationWarning):
        getattr(f, "leak", None)
    assert getattr(f, "nothing", None) is None


def test_the_default_sink_is_a_warning_at_the_plugins_line() -> None:
    f = expose(fake_impl(api.Task))
    with pytest.warns(PluginApiDeprecationWarning, match="internals|Task.leak") as rec:
        f.leak  # noqa: B018
    assert rec[0].filename == __file__


# == identity and equality =======================================================================
def test_one_object_one_facade() -> None:
    impl = fake_impl(api.DebugSession)
    a, b = expose(impl), expose(impl)
    assert a is b
    assert expose(a) is a  # exposing a facade changes nothing
    assert a == b and hash(a) == hash(b)
    assert a != expose(fake_impl(api.DebugSession))
    assert a in {b} and facade.unwrap(a) is impl and facade.unwrap(impl) is impl


def test_a_facade_is_equal_to_its_own_implementation_object() -> None:
    impl = fake_impl(api.Task)
    assert expose(impl) == impl


def test_repr_is_the_implementations() -> None:
    impl = fake_impl(api.Task)
    assert repr(expose(impl)) == repr(impl)


def test_a_window_is_equal_when_it_shows_the_same_frame() -> None:
    frame, other = object(), object()
    a, b, c = WxWindow(frame, None), WxWindow(frame, None), WxWindow(other, None)  # type: ignore[arg-type]
    assert a == b and hash(a) == hash(b) and a != c
    assert {a: 1}[b] == 1
    assert a != frame


# == forwarding ==================================================================================
class Counter(api.Task):
    def __init__(self) -> None:
        self.cancelled_with = 0
        self.child: Counter | None = None
        self.items: list[Any] = []

    def cancel(self) -> None:
        self.cancelled_with += 1
        self.child = Counter()

    @property
    def done(self) -> bool:
        return self.cancelled_with > 0


def test_methods_and_properties_forward_and_results_are_exposed() -> None:
    impl = Counter()
    f = expose(impl)
    assert f.done is False
    f.cancel()
    assert f.done is True and impl.cancelled_with == 1


def test_a_property_setter_forwards() -> None:
    class Tree(fake_impl(api.TreeView).__class__):  # type: ignore[misc]
        title_value = "a"

        @property
        def title(self) -> str:  # type: ignore[override]
            return self.title_value

        @title.setter
        def title(self, value: str) -> None:
            self.title_value = value

    impl = Tree()
    f = expose(impl)
    f.title = "b"
    assert impl.title_value == "b" and f.title == "b"


def test_a_list_of_objects_is_exposed_and_a_plain_list_is_left_alone() -> None:
    a, b = fake_impl(api.Task), fake_impl(api.Task)
    out = expose([a, b])
    assert [facade.is_facade(x) for x in out] == [True, True]
    plain = [1, 2]
    assert expose(plain) is plain
    assert expose("x") == "x" and expose(None) is None


def test_a_pending_can_be_awaited_through_its_facade() -> None:
    fut: concurrent.futures.Future[int] = concurrent.futures.Future()

    class P(api.Pending[int]):
        @property
        def done(self) -> bool:
            return fut.done()

        def result(self) -> int:
            return fut.result()

        def then(self, fn: Any, on_error: Any = None) -> None: ...

        def future(self) -> concurrent.futures.Future[int]:
            return fut

    async def main() -> int:
        f = expose(P())
        fut.set_result(7)
        return await f

    assert asyncio.run(main()) == 7


def test_annotated_attributes_forward_and_can_be_set() -> None:
    impl = fake_impl(api.PluginContext)
    impl.subscriptions = api.Subscriptions()
    f = expose(impl)
    assert f.subscriptions is impl.subscriptions
    other = api.Subscriptions()
    f.subscriptions = other
    assert impl.subscriptions is other


def test_a_signature_is_the_apis() -> None:
    import inspect

    sig = inspect.signature(facade_class(api.PluginContext).on_will_save)
    assert "participant" in sig.parameters
    assert facade_class(api.Pending).__doc__ == api.Pending.__doc__


def test_a_facade_costs_little() -> None:
    """An upper bound, not a timing assertion of the editor: reading an API name through a
    facade stays in the microseconds."""
    impl = Counter()
    f = expose(impl)
    start = time.perf_counter()
    for _ in range(20_000):
        f.done  # noqa: B018
    per_call = (time.perf_counter() - start) / 20_000
    assert per_call < 50e-6


def test_a_keyword_deprecation_through_a_facade_blames_the_plugins_line() -> None:
    hits = collect()
    base = type(fake_impl(api.PluginContext))

    class Ctx(base):  # type: ignore[valid-type,misc]
        def on_will_save(
            self,
            participant: Any,
            *,
            order: int = 100,
            languages: Any = None,
            timeout: Any = None,
        ) -> Any:
            return None

    f = expose(Ctx())
    f.on_will_save(lambda s: None, languages=["python"])
    assert [h.dep.id for h in hits] == ["plugin_context.on_will_save.languages"]
    assert hits[0].filename == __file__


# == it still behaves like the object it stood for ===============================================
def test_a_facade_is_not_callable_unless_the_abc_is() -> None:
    for abc_cls in ABCS:
        assert not callable(expose(fake_impl(abc_cls))), abc_cls


def test_only_dunders_an_abc_defines_are_forwarded() -> None:
    assert "__call__" not in vars(facade_class(api.Task))
    assert "__await__" in vars(facade_class(api.Pending))
    assert "__await__" in vars(facade_class(api.WebDialog))


def test_weak_references_work() -> None:
    import gc
    import weakref

    impl = fake_impl(api.PluginContext)
    f = expose(impl)
    ref = weakref.ref(f)
    assert ref() is f
    cache: weakref.WeakKeyDictionary[Any, int] = weakref.WeakKeyDictionary()
    cache[f] = 1
    assert cache[expose(impl)] == 1
    del f
    gc.collect()
    assert ref() is not None  # the implementation keeps its facade
    del impl


def test_attributes_can_be_set_and_read_back() -> None:
    hits = collect()
    impl = fake_impl(api.PluginContext)
    f = expose(impl)
    f.mine = 1  # a plugin's own note on its ctx: stored on the object, reported (1.11.0)
    assert impl.mine == 1 and [h.detail for h in hits] == ["mine"]
    hits.clear()
    assert f.mine == 1 and [h.detail for h in hits] == ["mine"]
    hits.clear()
    impl.subscriptions = api.Subscriptions()
    f.subscriptions = api.Subscriptions()  # an API name: silent
    del f.mine
    assert not hasattr(impl, "mine") and [h.detail for h in hits] == ["mine"]


def test_vars_dir_copy_and_pickle() -> None:
    import copy
    import pickle

    impl = fake_impl(api.Task)
    f = expose(impl)
    assert vars(f) is vars(impl) and "leak" in vars(f)
    assert "leak" not in dir(f) and "cancel" in dir(f) and "done" in dir(f)
    g = copy.copy(f)  # a copy of the facade: another facade over the same object
    assert g._impl is impl and g == f
    assert copy.deepcopy(f)._impl is not None
    with pytest.raises((TypeError, AttributeError, pickle.PicklingError)):
        pickle.dumps(f)  # the local fake class cannot be pickled, as before


def test_one_class_is_built_once_from_many_threads() -> None:
    import threading

    classes: list[type] = []
    facade._classes.pop(api.StatusField, None)

    def build() -> None:
        classes.append(facade_class(api.StatusField))

    threads = [threading.Thread(target=build) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len({id(c) for c in classes}) == 1


# == a method binds when it is read (like a plain bound method) ===================================
def _status_field() -> tuple[Any, Any, list[str]]:
    calls: list[str] = []

    class Impl(api.StatusField):
        name = "n"  # type: ignore[assignment]
        text = ""  # type: ignore[assignment]

        def set(self, text: str, *, window: Any = None) -> None:
            calls.append(text)

        def dispose(self) -> None:
            calls.append("dispose")

    impl = Impl()
    return impl, expose(impl), calls


def test_wrapping_a_facade_method_does_not_recurse() -> None:
    _impl, field, calls = _status_field()
    seen: list[str] = []
    real = field.set
    field.set = lambda text, **kw: (seen.append(text), real(text, **kw))[1]
    field.set("x")
    assert seen == ["x"]  # the wrapper saw the call
    assert calls == ["x"]  # the original ran once


def test_two_reads_of_a_facade_method_are_equal() -> None:
    impl, field, _calls = _status_field()
    assert field.set == field.set
    assert hash(field.set) == hash(field.set)
    assert field.set == expose(impl).set
    assert field.set != field.dispose
    other = _status_field()[1]
    assert field.set != other.set


def test_a_callback_registered_with_a_facade_method_is_removed_by_equality() -> None:
    _impl, field, _calls = _status_field()
    registered = [field.set]
    assert field.set in registered
    registered.remove(field.set)
    assert registered == []


def test_a_facade_method_keeps_the_apis_signature_and_doc() -> None:
    import inspect

    _impl, field, _calls = _status_field()
    assert callable(field.set)
    assert field.set.__name__ == "set"
    assert field.set.__doc__ == api.StatusField.set.__doc__
    assert list(inspect.signature(field.set).parameters) == ["text", "window"]
    cls_sig = inspect.signature(facade_class(api.StatusField).set)
    assert list(cls_sig.parameters) == ["self", "text", "window"]


def test_chained_wrappers_each_call_the_one_before() -> None:
    _impl, field, calls = _status_field()
    order: list[str] = []
    first = field.set
    field.set = lambda text, **kw: (order.append("a"), first(text, **kw))[1]
    second = field.set
    field.set = lambda text, **kw: (order.append("b"), second(text, **kw))[1]
    field.set("x")
    assert order == ["b", "a"]
    assert calls == ["x"]


def test_restoring_the_original_method_does_not_nest() -> None:
    impl, field, calls = _status_field()
    real = field.set
    field.set = lambda text, **kw: calls.append("wrapper")
    assert field.set != real  # equality against an impl method replaced by a wrapper
    field.set = real
    assert field.set == real
    assert impl.__dict__["set"]._target == real._target  # stored once, not wrapped again
    field.set("x")
    assert calls == ["x"]


def test_a_forwarded_method_read_from_the_class_is_the_template_function() -> None:
    import inspect

    fn = facade_class(api.StatusField).set
    assert inspect.isfunction(fn)
    assert fn.__name__ == "set"


def test_dunders_go_through_the_descriptor() -> None:
    class Impl:
        def __call__(self, x: int) -> int:
            return x + 1

        def __enter__(self) -> str:
            return "in"

        def __exit__(self, *exc: object) -> None:
            self.left = True

        def __iter__(self):
            return iter([1, 2])

    class Abc:
        def __call__(self, x: int) -> int: ...
        def __enter__(self) -> Any: ...
        def __exit__(self, *exc: object) -> Any: ...
        def __iter__(self) -> Any: ...

    ns = {
        n: facade._forward_method(n, getattr(Abc, n))
        for n in ("__call__", "__enter__", "__exit__", "__iter__")
    }
    fc: Any = type("F", (facade._FacadeBase,), {"__slots__": ("_impl",), **ns})()
    object.__setattr__(fc, "_impl", impl := Impl())
    assert fc(1) == 2
    with fc as v:
        assert v == "in"
    assert impl.left
    assert list(fc) == [1, 2]


def test_a_staticmethod_signature_keeps_its_first_parameter() -> None:
    import inspect

    class Abc:
        @staticmethod
        def make(a: int, b: int) -> int: ...

    m = facade._forward_method("make", inspect.getattr_static(Abc, "make"))
    holder: Any = type(
        "H", (), {"make": m, "_impl": type("I", (), {"make": staticmethod(lambda a, b: a + b)})()}
    )()
    assert list(inspect.signature(holder.make).parameters) == ["a", "b"]
    assert holder.make(1, 2) == 3
