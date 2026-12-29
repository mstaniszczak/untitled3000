"""Facades: what a plugin holds instead of the editor's own objects (Plugin API 1.11.0, F1-F3).

The editor's implementation of an API type (``PluginRuntime``, ``PluginTreeView``,
``PendingResult``, ...) has public names that are not part of ``untitled3000.api``: ``host``,
``rt``, ``record``, ``set_result()`` ... A plugin that uses them depends on the editor's
internals. In 2.0.0 the plugin gets a facade that has the API's names only; in 1.11.0 the
facade *still returns the real attribute* for any other public name of the implementation, and
reports it (:func:`untitled3000.api._deprecation.report`) once per call site.

One facade class is built per API type (:data:`FACADED`, most specific first), lazily, from the
ABC itself: every public name of the ABC (methods, properties with their setters, annotated
attributes, the dunders ``__await__`` ...) forwards to the implementation. Nothing is listed by
hand, so a name added to the ABC is forwarded without an edit here. The class is *registered*
as a virtual subclass of the ABC (``isinstance(x, api.TreeView)`` stays true), has a single
slot (``_impl``), and is cached per implementation object (``is`` / ``==`` / ``hash`` hold).

A result a facade method returns is exposed in turn (``ctx.debug`` is a facade, so is every
session it lists). The implementation hands its objects out through :func:`expose` where a
plugin gets one without calling a facade (a callback, a result of a view or window method).
Views and windows are **not** wrapped (hot path of every key); they only lose ``editor`` /
``frame``, which warn (``wx_view.widget_of`` / ``wx_window.frame_of`` are the editor's own way in).

Names with a leading underscore are not API either: in 1.11.0 a read, write or delete of one
the implementation has is forwarded and reported like any other (2.0.0 refuses it); dunders are
never forwarded. ``facade._impl`` is the facade's own slot. A facade can be weakly referenced,
has the implementation's ``vars()``, and a copy of it is a facade over the same object.
"""

from __future__ import annotations

import contextlib
import inspect
import threading
from collections.abc import Callable
from typing import Any

from untitled3000 import api
from untitled3000.api import _deprecation
from untitled3000.core.disposable import Disposable

__all__ = ["FACADED", "expose", "facade_class", "is_facade", "unwrap"]

# (ABC, deprecation row id). A subclass of one ABC is exposed as the first match, so the more
# specific type comes first (a dialog is a WebDialog before it is a WebSurface).
FACADED: tuple[tuple[type, str], ...] = (
    (api.PluginContext, "plugin_context.internals"),
    (api.DebugSession, "debug_session.internals"),
    (api.Debug, "debug.internals"),
    (api.DiagnosticCollection, "diagnostic_collection.internals"),
    (api.WebDialog, "web_surface.internals"),
    (api.WebSurface, "web_surface.internals"),
    (api.PreviewProvider, "preview_provider.internals"),
    (api.Pending, "pending.internals"),
    (api.TreeView, "tree_view.internals"),
    (api.TabToolbar, "tab_toolbar.internals"),
    (api.Task, "task.internals"),
    (api.StatusField, "status_field.internals"),
)

# dunders of an ABC that a facade forwards (``__eq__`` / ``__hash__`` / ``__repr__`` always)
_FORWARDED_DUNDERS = (
    "__await__",
    "__call__",
    "__contains__",
    "__enter__",
    "__exit__",
    "__getitem__",
    "__iter__",
    "__len__",
)
_FACADE_ATTR = "_u3k_facade"  # where an implementation remembers its facade

_deprecation.TRANSPARENT_MODULES.add(__name__)  # the plugin's line is the call site, not ours


class _FacadeBase:
    """The behaviour every facade shares (no slots of its own: a facade class adds ``_impl``)."""

    __slots__ = ()
    _impl: Any
    _dep: _deprecation.Deprecation
    _names: frozenset[str]

    def __getattr__(self, name: str) -> Any:
        # Called only for names the facade does not have: the API's names are found normally.
        # In 1.11.0 any other name the implementation has (also an underscore one) is reported
        # and returned; 2.0.0 raises AttributeError. Dunders are never forwarded (copy, pickle
        # and friends probe them), and a name the implementation lacks is not reported.
        if not (name.startswith("__") and name.endswith("__")):
            try:
                value = getattr(object.__getattribute__(self, "_impl"), name)
            except AttributeError:
                pass
            else:
                _deprecation.report(self._dep, 2, detail=name)
                return value
        raise AttributeError(f"{type(self).__name__!r} object has no attribute {name!r}")

    def __setattr__(self, name: str, value: Any) -> None:
        # Everything is set on the implementation (``ctx.mine = 1`` as before). An API name
        # silently; any other is reported (1.11.0; 2.0.0 refuses it) and found again by a read.
        if name == "_impl":
            object.__setattr__(self, name, value)
            return
        if name not in type(self)._names:
            _deprecation.report(self._dep, 2, detail=name)
        setattr(self._impl, name, value)

    def __delattr__(self, name: str) -> None:
        if name not in type(self)._names:
            _deprecation.report(self._dep, 2, detail=name)
        delattr(self._impl, name)

    @property
    def __dict__(self) -> dict[str, Any]:  # type: ignore[override]
        """``vars(facade)`` is the implementation's ``vars``: what a plugin stored is there."""
        return vars(self._impl)

    def __dir__(self) -> list[str]:
        return dir(type(self))  # the API's names, not the implementation's __dict__

    def __eq__(self, other: object) -> bool:
        if isinstance(other, _FacadeBase):
            other = other._impl
        return bool(self._impl == other)

    def __hash__(self) -> int:
        return hash(self._impl)

    def __repr__(self) -> str:
        return repr(self._impl)


def _is_data(raw: object) -> bool:
    return not (
        inspect.isfunction(raw)
        or isinstance(raw, staticmethod | classmethod)
        or inspect.ismethoddescriptor(raw)
    )


class _BoundForward:
    # A facade method read from a facade: the implementation's method, captured at that moment.
    #
    # A plain bound method binds when it is read, so ``real = obj.m; obj.m = wrapper`` keeps
    # ``real`` calling the original. A facade method that looked the name up at call time would
    # find the wrapper and recurse forever. Equality and hash follow the captured method (a bound
    # method compares by ``__self__`` + ``__func__``), so a callback registered with a facade
    # method is found again by equality. The metadata is served from the class attribute that
    # made this object (computed once there), so a read costs one small object.

    __slots__ = ("_info", "_target")

    def __init__(self, target: Callable[..., Any], info: _ForwardedMethod) -> None:
        # ``fc.m = real`` puts a _BoundForward on the implementation: do not nest it
        while isinstance(target, _BoundForward):
            target = target._target
        self._target = target
        self._info = info

    @property
    def __doc__(self) -> str | None:  # type: ignore[override]
        return self._info._template.__doc__

    def __getattr__(self, name: str) -> Any:
        # the metadata of a function (a class cannot have ``__name__`` as a property)
        if name in ("__name__", "__qualname__"):
            return getattr(self._info._template, name)
        if name in ("__signature__", "__wrapped__"):
            info = self._info
            sig = info.signature
            if sig is not None:  # no signature to show: do not point at a ``self`` one
                return sig if name == "__signature__" else info._template.__wrapped__  # type: ignore[attr-defined]
        raise AttributeError(name)

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        return expose(self._target(*args, **kwargs))

    def __eq__(self, other: object) -> bool:
        if isinstance(other, _BoundForward):
            return bool(self._target == other._target)
        return NotImplemented

    def __hash__(self) -> int:
        return hash(self._target)

    def __repr__(self) -> str:
        return f"<facade method {self._target!r}>"


class _ForwardedMethod:
    """Class attribute of a facade class: reading it from an instance captures the method."""

    __slots__ = ("_bound", "_name", "_sig", "_template")

    def __init__(self, name: str, template: Callable[..., Any], bound: bool = True) -> None:
        self._name = name
        self._template = template
        self._bound = bound  # False: a staticmethod (no ``self`` to hide)
        self._sig: inspect.Signature | bool | None = False  # False: not computed yet

    @property
    def signature(self) -> inspect.Signature | None:
        """The API's signature without ``self`` / ``cls`` (None: it cannot be told)."""
        if self._sig is False:
            sig = None
            wrapped = getattr(self._template, "__wrapped__", None)
            if wrapped is not None:
                with contextlib.suppress(TypeError, ValueError):
                    sig = inspect.signature(wrapped)
                    params = list(sig.parameters.values())
                    if self._bound and params and params[0].name in ("self", "cls"):
                        sig = sig.replace(parameters=params[1:])
            self._sig = sig
        return self._sig  # type: ignore[return-value]

    def __get__(self, obj: Any, owner: type | None = None) -> Any:
        if obj is None:
            return self._template  # ``FacadeClass.method``: the function with the API's signature
        return _BoundForward(getattr(obj._impl, self._name), self)


def _forward_method(name: str, raw: Any) -> _ForwardedMethod:
    def method(self: Any, *args: Any, **kwargs: Any) -> Any:
        return expose(getattr(self._impl, name)(*args, **kwargs))

    method.__name__ = name
    method.__qualname__ = name
    method.__doc__ = getattr(raw, "__doc__", None)
    wrapped = getattr(raw, "__func__", raw)
    if callable(wrapped):
        method.__wrapped__ = wrapped  # type: ignore[attr-defined]  # inspect.signature shows the API's
    return _ForwardedMethod(name, method, bound=not isinstance(raw, staticmethod))


def _forward_property(name: str, raw: Any) -> property:
    def get(self: Any) -> Any:
        return expose(getattr(self._impl, name))

    setter = None
    if not isinstance(raw, property) or raw.fset is not None:

        def set_(self: Any, value: Any) -> None:
            setattr(self._impl, name, value)

        setter = set_
    return property(get, setter, doc=getattr(raw, "__doc__", None))


def _annotated(cls: type) -> set[str]:
    """Public attributes the ABC only annotates (``ctx.subscriptions``)."""
    names: set[str] = set()
    for klass in cls.__mro__:
        if klass is object:
            continue
        names.update(n for n in inspect.get_annotations(klass) if not n.startswith("_"))
    return names


def public_names(cls: type) -> set[str]:
    """The public names of an API type: what a facade of it forwards (and has, nothing more)."""
    return {n for n in dir(cls) if not n.startswith("_")} | _annotated(cls)


_classes: dict[type, type] = {}
_build_lock = threading.RLock()  # facade classes are built once, also from worker threads


def facade_class(abc_cls: type) -> type:
    """The facade class of an API type (built once)."""
    cls = _classes.get(abc_cls)
    if cls is not None:
        return cls
    with _build_lock:
        return _build(abc_cls)


def _build(abc_cls: type) -> type:
    cls = _classes.get(abc_cls)
    if cls is not None:  # another thread built it while we waited
        return cls
    dep = _deprecation.by_id(dict(FACADED)[abc_cls])
    names = public_names(abc_cls)
    ns: dict[str, Any] = {
        "__slots__": ("_impl", "__weakref__"),  # weak references to a ctx / session work
        "_dep": dep,
        "_names": frozenset(names),
        "__doc__": abc_cls.__doc__,
    }
    for name in names:
        raw = inspect.getattr_static(abc_cls, name, None)
        if raw is None or isinstance(raw, property) or _is_data(raw):
            ns[name] = _forward_property(name, raw)
        else:
            ns[name] = _forward_method(name, raw)
    for name in _FORWARDED_DUNDERS:
        # only a dunder some ABC of the type defines itself (``hasattr`` also finds type.__call__)
        if any(name in vars(k) for k in abc_cls.__mro__ if k is not object):
            ns[name] = _forward_method(name, inspect.getattr_static(abc_cls, name))
    bases: tuple[type, ...] = (_FacadeBase,)
    if issubclass(abc_cls, Disposable):  # Subscriptions.add() tests isinstance(x, Disposable)
        bases += (Disposable,)
    cls = type(f"{abc_cls.__name__}Facade", bases, ns)
    cls.__module__ = __name__
    abc_cls.register(cls)  # type: ignore[attr-defined]  # isinstance(x, api.TreeView) holds
    _classes[abc_cls] = cls
    return cls


# == exposing ====================================================================================
_for_type: dict[type, type | None] = {}  # implementation class -> its ABC (None: not facaded)


def _abc_of(t: type) -> type | None:
    if issubclass(t, _FacadeBase):
        return None
    for abc_cls, _row in FACADED:
        if issubclass(t, abc_cls):
            return abc_cls
    return None


def is_facade(obj: object) -> bool:
    return isinstance(obj, _FacadeBase)


def unwrap[T](obj: T) -> T:
    """The implementation behind a facade (anything else unchanged)."""
    return obj._impl if isinstance(obj, _FacadeBase) else obj  # type: ignore[return-value]


def expose[T](obj: T) -> T:
    """What a plugin gets for ``obj``: its facade when ``obj`` is an object of a facaded API
    type, ``obj`` itself otherwise (a list or tuple is looked into one level)."""
    t = type(obj)
    try:
        abc_cls = _for_type[t]
    except KeyError:
        abc_cls = _for_type[t] = _abc_of(t)
    if abc_cls is None:
        if t is list or t is tuple:
            items = [expose(x) for x in obj]  # type: ignore[attr-defined]
            if any(a is not b for a, b in zip(items, obj, strict=True)):  # type: ignore[arg-type]
                return items if t is list else tuple(items)  # type: ignore[return-value]
        return obj
    return _facade_of(obj, abc_cls)  # type: ignore[return-value]


def _facade_of(obj: Any, abc_cls: type) -> Any:
    cached = getattr(obj, "__dict__", {}).get(_FACADE_ATTR)
    if cached is not None:
        return cached
    cls = facade_class(abc_cls)
    facade = object.__new__(cls)
    object.__setattr__(facade, "_impl", obj)
    d = getattr(obj, "__dict__", None)
    if d is None:
        # an implementation without __dict__ (slots) cannot remember its facade: a new one per
        # call, equal to the others (``==`` / ``hash`` go through ``_impl``; ``is`` does not hold)
        return facade
    return d.setdefault(_FACADE_ATTR, facade)  # two threads racing: one facade wins
