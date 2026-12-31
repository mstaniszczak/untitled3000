"""Plugin secrets for the editor (Plugin API 1.2.0 ``ctx.secrets``): the OS store
(``platform/secrets.py``), a memory for the session, and the index of saved key names.

* **Blocking and thread-safe**: every method may call the OS store (and wait for its unlock
  prompt) — call them from a worker thread, never the GUI thread. One lock serialises the
  store calls, so two prompts never race and the index is written by one thread at a time.
* **The store is checked once** (:meth:`SecretService.probe`, on the first use). Without a
  usable store values are kept in memory for the session and ``on_unavailable(plugin,
  reason)`` is called **once per session** (the host shows the warning).
* **Memory first**: a value the user entered without *Remember* (``remember=False``) is
  kept in memory and wins over a stored one until the editor quits.
* **Index**: the names (never values) of keys written to the store are listed in
  ``plugin-secrets.json`` (``core/secrets_naming.py``) — what *forget* uses, since the
  stores cannot be enumerated reliably.
* **No leaks**: nothing here logs or repr-s a value; an unexpected exception of the store
  is replaced by a :class:`SecretStoreError` naming only its type (``from None``: no
  chained traceback that could show a value).
"""

from __future__ import annotations

import contextlib
import logging
import threading
from collections.abc import Callable
from pathlib import Path

from untitled3000.core import jsonstore
from untitled3000.core.secrets_naming import (
    INDEX_VERSION,
    Index,
    SecretName,
    dump_index,
    index_add,
    index_drop_plugin,
    index_remove,
    parse_index,
    secret_name,
    value_bytes,
)
from untitled3000.platform.secrets import SecretStore, SecretStoreError

log = logging.getLogger(__name__)

INDEX_FILE = "plugin-secrets.json"
_UNKNOWN = object()


class SecretService:
    def __init__(
        self,
        store: SecretStore,
        index_path: Path,
        *,
        on_unavailable: Callable[[str, str], None] | None = None,
        name_factory: Callable[[str, str], SecretName] = secret_name,
        memory_fallback: bool = True,
        strict_index: bool = False,
    ) -> None:
        """``name_factory``: how ``(plugin, key)`` maps to the store's names (the board
        secrets use their own namespace, ``core/mpy_secrets.py``). ``memory_fallback``
        False: a value the store refused is not kept in memory either, and
        ``remember=False`` is an error. ``strict_index``: a failed index write raises
        :class:`SecretStoreError`, and an index file that exists but cannot be read is
        reported by :meth:`index_error` (it is left alone, never replaced)."""
        self._strict_index = strict_index
        self._index_error: str | None = None
        self._name = name_factory
        self._memory_fallback = memory_fallback
        self.store = store
        self.index_path = index_path
        self.on_unavailable = on_unavailable
        self._lock = threading.RLock()
        self._status: object = _UNKNOWN  # None: usable, str: why not
        self._warned = False
        self._memory: dict[SecretName, str] = {}
        self._index: Index | None = None

    def __repr__(self) -> str:  # never the memory's content
        return f"<SecretService {self.store!r} {len(self._memory)} in memory>"

    @property
    def display_name(self) -> str:
        return self.store.display_name

    # -- the store's state ---------------------------------------------------------------
    def probe(self) -> str | None:
        """None when the OS store is usable, else why not (checked once)."""
        with self._lock:
            if self._status is _UNKNOWN:
                try:
                    self._status = self.store.probe()
                except Exception as e:  # a broken library: unavailable, not a crash
                    self._status = f"{self.store.display_name} failed ({type(e).__name__})"
                if self._status is not None:
                    log.info("secrets: no OS store (%s); values stay in memory", self._status)
            status = self._status
            return status if isinstance(status, str) else None

    @property
    def checked(self) -> bool:
        return self._status is not _UNKNOWN

    @property
    def available(self) -> bool:
        """The store is usable: the checked answer, or True before the check."""
        return self._status is None or self._status is _UNKNOWN

    def _usable(self, plugin: str) -> bool:
        reason = self.probe()
        if reason is None:
            return True
        if not self._warned:
            self._warned = True
            if self.on_unavailable is not None:
                try:
                    self.on_unavailable(plugin, reason)
                except Exception:
                    log.exception("secrets: the unavailable warning failed")
        return False

    # -- one plugin's keys -------------------------------------------------------------
    def get(self, plugin: str, key: str) -> str | None:
        name = self._name(plugin, key)
        with self._lock:
            if name in self._memory:
                return self._memory[name]
            if not self._usable(plugin):
                return None
            return self._call("read", name, lambda: self.store.get(name))

    def set(self, plugin: str, key: str, value: str, *, remember: bool = True) -> bool:
        """Keep ``value``: in the OS store (``remember`` and a usable store: returns True)
        or in memory for the session (False; a stored value is then deleted)."""
        name = self._name(plugin, key)
        value_bytes(value)  # ValueError before anything changes
        if not remember and not self._memory_fallback:
            raise ValueError("this service never keeps a value in memory only")
        with self._lock:
            if self._strict_index and self.index_error() is not None:
                raise SecretStoreError(self._index_error or "the names list is unusable")
            usable = self._usable(plugin)
            if not usable and not self._memory_fallback:
                raise SecretStoreError(self.probe() or "the credential store is unavailable")
            if remember and usable:
                try:
                    self._call("save", name, lambda: self.store.set(name, value))
                except SecretStoreError:
                    if self._memory_fallback:
                        self._memory[name] = value  # still usable this session
                    raise
                self._memory.pop(name, None)
                try:
                    self._update_index(index_add, name)
                except SecretStoreError:
                    if self._strict_index:  # a value nobody lists could never be forgotten
                        with contextlib.suppress(Exception):
                            self.store.delete(name)
                    raise
                return True
            self._memory[name] = value
            if usable:  # "don't remember": an older stored value must not come back
                try:
                    self._call("delete", name, lambda: self.store.delete(name))
                except SecretStoreError as e:
                    log.warning("secrets: %s", e)
                else:
                    self._update_index(index_remove, name)
            return False

    def delete(self, plugin: str, key: str) -> bool:
        name = self._name(plugin, key)
        with self._lock:
            had = self._memory.pop(name, None) is not None
            if not self._usable(plugin):
                return had
            removed = bool(self._call("delete", name, lambda: self.store.delete(name)))
            self._update_index(index_remove, name)
            return removed or had

    # -- the index (forget) --------------------------------------------------------------
    def saved(self) -> Index:
        """Every plugin's keys saved in the store (from the index), plugins sorted."""
        with self._lock:
            return {p: list(k) for p, k in self._load_index().items()}

    def keys(self, plugin: str) -> list[str]:
        with self._lock:
            return list(self._load_index().get(plugin, ()))

    def forget_plugin(self, plugin: str) -> tuple[int, list[str]]:
        """Delete every saved key of ``plugin`` (and its session values): ``(deleted,
        errors)``; keys whose deletion failed stay in the index."""
        with self._lock:
            for name in [n for n in self._memory if n.plugin == plugin]:
                del self._memory[name]
            keys = self._load_index().get(plugin, [])
            if not keys:
                return 0, []
            if not self._usable(plugin):
                return 0, [self.probe() or "the store is unavailable"]
            deleted, errors = 0, []
            index = self._load_index()
            for key in keys:
                name = self._name(plugin, key)
                try:
                    self._call("delete", name, lambda name=name: self.store.delete(name))
                except SecretStoreError as e:
                    errors.append(str(e))
                    continue
                deleted += 1
                index = index_remove(index, name)
            if not errors:
                index = index_drop_plugin(index, plugin)
            self._save_index(index)
            return deleted, errors

    # -- internals -------------------------------------------------------------------------
    def _call[T](self, what: str, name: SecretName, fn: Callable[[], T]) -> T:
        try:
            return fn()
        except SecretStoreError:
            raise
        except Exception as e:
            raise SecretStoreError(
                f"{self.store.display_name} could not {what} {name.account!r} ({type(e).__name__})"
            ) from None

    def index_error(self) -> str | None:
        """Strict index only: why the names list cannot be used (the file exists but does not
        parse), else None."""
        with self._lock:
            self._load_index()
            return self._index_error

    def _load_index(self) -> Index:
        if self._index is None:
            if self._strict_index:
                bad: list[str] = []
                data = jsonstore.load_json(self.index_path, on_bad=lambda _p, why: bad.append(why))
                shape_ok = isinstance(data, dict) and data.get("version") == INDEX_VERSION
                if bad or (not shape_ok and self.index_path.exists()):
                    self._index_error = "the list of secret names could not be read"
            else:
                data = jsonstore.load_json(self.index_path)
            self._index = parse_index(data)
        return self._index

    def _update_index(self, op: Callable[[Index, SecretName], Index], name: SecretName) -> None:
        before = self._load_index()
        after = op(before, name)
        if after != before:
            self._save_index(after)

    def _save_index(self, index: Index) -> None:
        if self._index_error is not None:  # strict: never overwrite a list we could not read
            raise SecretStoreError(self._index_error)
        self._index = index
        try:
            jsonstore.atomic_write_json(self.index_path, dump_index(index))
        except OSError as e:
            log.warning("secrets: cannot write %s: %s", self.index_path, e)
            if self._strict_index:
                raise SecretStoreError(
                    f"the list of secret names could not be saved ({type(e).__name__})"
                ) from None
