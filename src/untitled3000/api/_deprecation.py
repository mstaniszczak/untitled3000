"""How the Plugin API retires names before a new major version (API 1.11.0, standard library only).

One table, :data:`DEPRECATIONS`, is the single source of truth: every old spelling that works
today but goes in 2.0.0 is a row with the text that tells an author what to use instead.
Three detectors read it:

* **keyword** rows (``open_file(then=)``, ``on_will_save(languages=)``): the api ABCs
  :class:`~untitled3000.api.View`, :class:`~untitled3000.api.Window` and
  :class:`~untitled3000.api.PluginContext` call :func:`adapt_subclass` from
  ``__init_subclass__``, which wraps each listed method a subclass defines (the editor's
  implementation and a test fake alike);
* **attribute** rows: the editor's facade objects call :func:`report` when a plugin reaches a
  name that is not part of the API;
* **mutation** rows: :class:`WarnList` is a ``list`` that reports when it is changed.

:func:`report` says it once per call site (deprecation, file, line) to the **sink** the editor
installed (:func:`set_sink`): the Plugins log, the API warnings store. Without a sink (a
plugin's own unit tests, scripts) it is a :class:`PluginApiDeprecationWarning` from
:mod:`warnings`, attributed to the plugin's line. ``U3K_PLUGIN_API_DEPRECATIONS=error`` (or a
plugin declaring ``"api": 2`` in ``plugin.json``) turns every hit into that exception, raised
at the call site. Nothing here is for plugins to call.
"""

from __future__ import annotations

import functools
import inspect
import logging
import os
import sys
import threading
import warnings
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any, Literal, SupportsIndex, overload

__all__ = [
    "DEPRECATIONS",
    "ENV_VAR",
    "OLDEST_API_MAJOR",
    "STRICT_API_MAJOR",
    "TRANSPARENT_MODULES",
    "Deprecation",
    "Hit",
    "PluginApiDeprecationWarning",
    "WarnList",
    "adapt_subclass",
    "by_id",
    "clear_sink",
    "format_message",
    "report",
    "reset",
    "set_sink",
    "strict_mode",
]

ENV_VAR = "U3K_PLUGIN_API_DEPRECATIONS"
"""``warn`` (the default) or ``error``: every deprecated use raises."""

OLDEST_API_MAJOR = 1
"""The oldest Plugin API major this editor still runs (manifest ``"api"``: missing = 1)."""

STRICT_API_MAJOR = 2
"""A plugin declaring this major in ``plugin.json`` (``"api": 2``) is migrated: its deprecated
uses are errors, and it is the newest major a manifest may name."""

TRANSPARENT_MODULES: set[str] = set()
"""Modules whose frames never are the call site (the editor's facades, which forward a plugin's
call to the implementation): :func:`report` blames the first frame outside them."""

MAX_SEEN = 4096  # call sites remembered for "once"; past it the oldest are forgotten

log = logging.getLogger("untitled3000.api.deprecation")


class PluginApiDeprecationWarning(DeprecationWarning):
    """A plugin used a Plugin API name that goes in the next major version. A warning in the
    Plugins log; an exception (raised at the call site) in strict mode."""


@dataclass(frozen=True, slots=True)
class Deprecation:
    """One retired spelling."""

    id: str  # "window.open_file.then"
    kind: Literal["keyword", "attribute", "mutation"]
    owner: str  # the api type: "Window"
    name: str  # "open_file"; for an attribute row "*" = any name that is not in the API
    replacement: str  # what to write instead
    keyword: str = ""  # keyword rows: "then"
    new_keyword: str = ""  # keyword rows renamed in the new API: "syntaxes"
    adapter: Literal["", "rename", "result_then"] = ""  # how an old subclass is adapted
    since: str = "1.11.0"
    removed_in: str = "2.0.0"
    guide: str = ""  # an anchor in docs/dev/plugin-api-2.md

    @property
    def label(self) -> str:
        """The old spelling as an author reads it: ``Window.open_file(then=)``."""
        if self.kind == "keyword":
            return f"{self.owner}.{self.name}({self.keyword}=)"
        if self.kind == "mutation":
            return f"changing {self.owner}.{self.name}"
        return f"{self.owner}.{self.name}" if self.name != "*" else f"{self.owner} internals"


_INTERNALS = (
    "the names of untitled3000.api only: {owner} has no other public names in 2.0.0 "
    "(the editor's own objects are not API)"
)


def _attr(owner: str, slug: str, name: str = "*", replacement: str = "") -> Deprecation:
    return Deprecation(
        id=f"{slug}.{'internals' if name == '*' else name}",
        kind="attribute",
        owner=owner,
        name=name,
        replacement=replacement or _INTERNALS.format(owner=owner),
        guide="f2-view-window" if slug in ("view", "window") else "f1-f3-internals",
    )


DEPRECATIONS: tuple[Deprecation, ...] = (
    # P1: open_file reports its result as a Pending
    Deprecation(
        "window.open_file.then",
        "keyword",
        "Window",
        "open_file",
        "the Pending it returns: window.open_file(path).then(fn)",
        keyword="then",
        adapter="result_then",
        guide="p1-open-file",
    ),
    # N1: one name for a selector of syntaxes
    Deprecation(
        "plugin_context.on_will_save.languages",
        "keyword",
        "PluginContext",
        "on_will_save",
        "syntaxes=: ctx.on_will_save(fn, syntaxes=[...])",
        keyword="languages",
        new_keyword="syntaxes",
        adapter="rename",
        guide="n1-syntaxes",
    ),
    # D1: lists shared between plugins become tuples
    Deprecation(
        "tab_group.views",
        "mutation",
        "TabGroup",
        "views",
        "a new list: views = [*group.views, view]; the tuple of 2.0.0 cannot be changed",
        guide="d1-shared-lists",
    ),
    Deprecation(
        "stopped_event.frames",
        "mutation",
        "StoppedEvent",
        "frames",
        "a new list: frames = [*event.frames, frame]; the tuple of 2.0.0 cannot be changed",
        guide="d1-shared-lists",
    ),
    # F1: the plugin context is a facade
    _attr("PluginContext", "plugin_context"),
    # F2: the widget and the frame behind a view / a window
    _attr("View", "view", "editor", "nothing: a plugin has no access to the editor's widget"),
    _attr("Window", "window", "frame", "nothing: a plugin has no access to the editor's window"),
    # F3: every other object the API hands out
    _attr("DebugSession", "debug_session"),
    _attr("Debug", "debug"),
    _attr("DiagnosticCollection", "diagnostic_collection"),
    _attr("Pending", "pending"),
    _attr("TreeView", "tree_view"),
    _attr("TabToolbar", "tab_toolbar"),
    _attr("WebSurface", "web_surface"),
    _attr("Task", "task"),
    _attr("StatusField", "status_field"),
    _attr("PreviewProvider", "preview_provider"),
)

_BY_ID = {d.id: d for d in DEPRECATIONS}


def by_id(dep_id: str) -> Deprecation:
    return _BY_ID[dep_id]


# == reporting ===================================================================================
@dataclass(frozen=True, slots=True)
class Hit:
    """One deprecated use, at the call site that is blamed for it."""

    dep: Deprecation
    filename: str
    lineno: int
    detail: str = ""  # an attribute row: the name that was used ("host")

    @property
    def label(self) -> str:
        if self.dep.kind == "attribute" and self.detail:
            return f"{self.dep.owner}.{self.detail}"
        return self.dep.label

    def message(self, where: str = "") -> str:
        return format_message(
            self.dep, where or f"{os.path.basename(self.filename)}:{self.lineno}", self.label
        )


def format_message(dep: Deprecation, where: str, label: str = "") -> str:
    """The one-line text: what is old, since when, what to use, where."""
    return (
        f"Plugin API: {label or dep.label} is deprecated since {dep.since} and goes in "
        f"{dep.removed_in} — use {dep.replacement} ({where})"
    )


type Sink = Callable[[Hit], None]
type StrictFor = Callable[[str], bool]

_lock = threading.Lock()
_seen: dict[tuple[str, str, int], None] = {}  # insertion order = age
_sink: Sink | None = None
_strict_for: StrictFor | None = None


def set_sink(sink: Sink | None, *, strict_for: StrictFor | None = None) -> None:
    """Install the editor's sink (None: the default, a :mod:`warnings` warning). Starts a new
    session: what was reported before is reported again. ``strict_for(filename)`` says
    whether the plugin that owns the file declared ``"api": 2`` (its hits raise)."""
    global _sink, _strict_for
    with _lock:
        _sink, _strict_for = sink, strict_for
        _seen.clear()


def clear_sink(sink: Sink) -> None:
    """Remove ``sink`` if it is still the installed one (a host shutting down)."""
    global _sink, _strict_for
    with _lock:
        if _sink is sink:
            _sink, _strict_for = None, None


def reset() -> None:
    """Forget the call sites seen (tests; a new session)."""
    with _lock:
        _seen.clear()


@functools.lru_cache(maxsize=4096)
def normalize_path(filename: str) -> str:
    """A file name as comparable text (absolute, case folded on Windows); cached per file."""
    return os.path.normcase(os.path.abspath(filename))


def forget(path_prefix: str) -> None:
    """Forget the call sites under a folder (a plugin was reloaded, stopped or removed), so a
    use that was fixed is not remembered and one that was not is reported again."""
    root = normalize_path(path_prefix) + os.sep
    with _lock:
        for key in [k for k in _seen if normalize_path(k[1]).startswith(root)]:
            del _seen[key]


def strict_mode() -> bool:
    return os.environ.get(ENV_VAR, "").strip().lower() == "error"


def report(
    dep: Deprecation, stacklevel: int = 1, *, detail: str = "", strict: bool = False
) -> None:
    """A plugin used ``dep``. ``stacklevel`` counts like :func:`warnings.warn`: 1 = the
    function that calls this one is the plugin's call site, 2 = its caller. ``strict`` (a
    facade that knows its plugin declared ``"api": 2``) or the env switch raise
    :class:`PluginApiDeprecationWarning` instead of reporting. Safe from any thread."""
    try:
        frame = sys._getframe(stacklevel)
    except ValueError:  # fewer frames than asked for: blame the outermost one
        frame = sys._getframe(1)
    while frame.f_globals.get("__name__") in TRANSPARENT_MODULES and frame.f_back is not None:
        frame = frame.f_back  # a facade only forwards the call: the plugin's line is outside it
    filename, lineno = frame.f_code.co_filename, frame.f_lineno
    del frame
    hit = Hit(dep, filename, lineno, detail)
    strict_for = _strict_for
    if strict or strict_mode() or (strict_for is not None and strict_for(filename)):
        raise PluginApiDeprecationWarning(hit.message())
    key = (dep.id, filename, lineno)
    with _lock:
        if key in _seen:
            return
        while len(_seen) >= MAX_SEEN:
            del _seen[next(iter(_seen))]  # the oldest call site is reported again if it recurs
        _seen[key] = None
        sink = _sink
    if sink is None:
        warnings.warn_explicit(
            PluginApiDeprecationWarning(hit.message()),
            PluginApiDeprecationWarning,
            filename,
            lineno,
        )
        return
    try:
        sink(hit)
    except PluginApiDeprecationWarning:
        raise
    except Exception:
        log.exception("the deprecation sink failed")


# == mutation: a list that tells when it is changed ==============================================
_WARN_LISTS: dict[str, type[WarnList[Any]]] = {}


class WarnList[T](list[T]):
    """A ``list`` that reports (:func:`report`) when a plugin changes it, then changes it.
    Reads are the ordinary C-speed list. In 2.0.0 the same field is a tuple."""

    __slots__ = ()
    _dep: Deprecation  # set on the per-row subclass :meth:`of` makes

    @classmethod
    def of(cls, dep: Deprecation) -> type[WarnList[Any]]:
        """The list class of one table row. The row is a class attribute, so the class can be
        rebuilt from an iterable alone (``dataclasses.asdict`` / ``astuple`` do that)."""
        sub = _WARN_LISTS.get(dep.id)
        if sub is None:
            sub = _WARN_LISTS[dep.id] = type(
                f"WarnList[{dep.id}]", (WarnList,), {"_dep": dep, "__slots__": ()}
            )
        return sub

    def _warn(self) -> None:
        report(self._dep, 3)

    def append(self, item: T, /) -> None:
        self._warn()
        super().append(item)

    def extend(self, items: Iterable[T], /) -> None:
        self._warn()
        super().extend(items)

    def insert(self, index: SupportsIndex, item: T, /) -> None:
        self._warn()
        super().insert(index, item)

    def remove(self, item: T, /) -> None:
        self._warn()
        super().remove(item)

    def pop(self, index: SupportsIndex = -1, /) -> T:
        self._warn()
        return super().pop(index)

    def clear(self) -> None:
        self._warn()
        super().clear()

    def sort(self, *args: Any, **kwargs: Any) -> None:
        self._warn()
        super().sort(*args, **kwargs)  # type: ignore[arg-type]

    def reverse(self) -> None:
        self._warn()
        super().reverse()

    @overload
    def __setitem__(self, index: SupportsIndex, value: T, /) -> None: ...
    @overload
    def __setitem__(self, index: slice, value: Iterable[T], /) -> None: ...
    def __setitem__(self, index: Any, value: Any, /) -> None:
        self._warn()
        super().__setitem__(index, value)

    def __delitem__(self, index: SupportsIndex | slice, /) -> None:
        self._warn()
        super().__delitem__(index)

    def __iadd__(self, items: Iterable[T], /) -> WarnList[T]:  # type: ignore[override,misc]
        self._warn()
        super().extend(items)
        return self

    def __imul__(self, n: SupportsIndex, /) -> WarnList[T]:  # type: ignore[override,misc]
        self._warn()
        return super().__imul__(n)  # type: ignore[return-value]

    def __add__(self, other: Any, /) -> list[T]:  # type: ignore[override]
        self._warn()  # a tuple + list is a TypeError in 2.0.0
        return list(self).__add__(other)

    def __radd__(self, other: list[T], /) -> list[T]:
        self._warn()
        return other + list(self)

    def __reduce__(self) -> tuple[Any, ...]:  # a copy / pickle is the plain list it holds
        return (list, (list(self),))


# == keyword: adapters for the methods subclasses define =========================================
def _params(fn: Callable[..., Any]) -> tuple[set[str], bool]:
    """``(names of the keyword-capable parameters, has **kwargs)`` of ``fn``."""
    try:
        params = inspect.signature(fn).parameters.values()
    except TypeError, ValueError:
        return set(), True
    named = {
        p.name
        for p in params
        if p.kind in (inspect.Parameter.KEYWORD_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    }
    return named, any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params)


class _Reporting(threading.local):
    active: set[str]

    def __init__(self) -> None:
        self.active = set()


_reporting = _Reporting()


def _once_per_call(dep: Deprecation, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Call ``fn``; report ``dep`` unless a wrapper of the same row is already running on this
    thread (a ``super().method(...)`` chain, a facade forwarding to its implementation: one
    plugin call is one report)."""
    nested = dep.id in _reporting.active
    if not nested:
        report(dep, 3)
        _reporting.active.add(dep.id)
    try:
        return fn(*args, **kwargs)
    finally:
        if not nested:
            _reporting.active.discard(dep.id)


def _rename(dep: Deprecation, fn: Callable[..., Any]) -> Callable[..., Any]:
    """Rename the old keyword only where the subclass names the new one (and not the old)
    explicitly. ``**kwargs`` alone, or both names, or neither: the call goes through unchanged
    (a fake that reads ``kwargs.get("languages")`` keeps its value)."""
    old, new = dep.keyword, dep.new_keyword
    named, _ = _params(fn)
    renames = new in named and old not in named

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        if old not in kwargs:
            return fn(*args, **kwargs)
        if renames and new not in kwargs:
            kwargs[new] = kwargs.pop(old)
        return _once_per_call(dep, fn, *args, **kwargs)

    return wrapper


def _result_then(dep: Deprecation, fn: Callable[..., Any]) -> Callable[..., Any]:
    """``then=`` becomes ``result.then(fn)`` only for a subclass that has neither a ``then``
    parameter nor ``**kwargs``; every other shape still gets the argument (today's timing)."""
    old = dep.keyword
    named, var_kw = _params(fn)
    converts = old not in named and not var_kw

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        if old not in kwargs:
            return fn(*args, **kwargs)
        if not converts:
            return _once_per_call(dep, fn, *args, **kwargs)
        callback = kwargs.pop(old)
        result = _once_per_call(dep, fn, *args, **kwargs)
        if callback is not None and result is not None:
            result.then(callback)  # a failure goes to the Plugins log, as for any Pending
        return result

    return wrapper


_ADAPTERS = {"rename": _rename, "result_then": _result_then}


def adapt_subclass(cls: type, owner: str) -> None:
    """``__init_subclass__`` of an api ABC: wrap the methods of ``cls`` that a keyword row of
    ``owner`` lists, so an old call reports (and an old fake keeps working)."""
    for dep in DEPRECATIONS:
        if dep.kind != "keyword" or dep.owner != owner or dep.name not in cls.__dict__:
            continue
        fn = cls.__dict__[dep.name]
        if not callable(fn) or getattr(fn, "__u3k_deprecation__", None) == dep.id:
            continue
        wrapped = _ADAPTERS[dep.adapter](dep, fn)
        wrapped.__u3k_deprecation__ = dep.id  # type: ignore[attr-defined]
        setattr(cls, dep.name, wrapped)
