"""The board secrets of one project + target (``micropython.edit_secrets``) on top of the
editor's secret service (``services/secrets.py``): values in the OS credential store, names
from the service's index. See ``core/mpy_secrets.py`` for the naming.

**Blocking** (the OS store may show an unlock prompt): call from a worker thread. Without a
usable store :meth:`BoardSecrets.unavailable` says why and nothing is stored or read — board
secrets are never kept "in memory only". No value is ever logged or put in an error.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping

from untitled3000.core import mpy_secrets
from untitled3000.core.mpy_sync import GeneratedFile, LocalFile, SecretFile
from untitled3000.core.secrets_naming import SecretNameError
from untitled3000.platform.secrets import SecretStoreError
from untitled3000.services.secrets import SecretService

log = logging.getLogger(__name__)


class BoardSecrets:
    def __init__(
        self, service: SecretService, project_root: str | os.PathLike[str], target: str
    ) -> None:
        self.service = service
        self.scope = mpy_secrets.scope(project_root, target)

    def unavailable(self) -> str | None:
        """None when the OS store is usable, else why not."""
        return self.service.probe()

    def names(self) -> list[str]:
        """The names with a stored value (sorted)."""
        out = [mpy_secrets.name_of(self.scope, k) for k in self.service.keys(mpy_secrets.PLUGIN)]
        return sorted(n for n in out if n is not None)

    def get(self, name: str) -> str | None:
        self._check(name)
        return self.service.get(mpy_secrets.PLUGIN, mpy_secrets.key(self.scope, name))

    def values(self) -> dict[str, str]:
        """Every stored value (``{}`` without a usable store). No name in the index: the
        store is not touched at all."""
        names = self.names()
        if not names or self.unavailable() is not None:
            return {}
        out: dict[str, str] = {}
        for name in names:
            try:
                value = self.get(name)
            except SecretStoreError as e:
                log.warning("micropython secrets: %s", e)
                continue
            if value is not None:
                out[name] = value
        return out

    def set(self, name: str, value: str) -> None:
        """Store ``value``; SecretStoreError when the store is unavailable or refuses,
        SecretNameError for a value the store cannot hold."""
        self._check(name)
        reason = self.unavailable()
        if reason is not None:
            raise SecretStoreError(reason)
        self.service.set(mpy_secrets.PLUGIN, mpy_secrets.key(self.scope, name), value)

    def delete(self, name: str) -> bool:
        self._check(name)
        if self.unavailable() is not None:
            raise SecretStoreError(self.unavailable() or "the store is unavailable")
        return self.service.delete(mpy_secrets.PLUGIN, mpy_secrets.key(self.scope, name))

    def apply(self, changes: Mapping[str, str | None]) -> None:
        """Set (``str``) or delete (``None``) several names."""
        for name, value in changes.items():
            if value is None:
                self.delete(name)
            else:
                self.set(name, value)

    def generated_file(self, rel: str) -> GeneratedFile | None:
        """The file to write at ``rel`` on the board (None: no secrets defined, so nothing is
        written). Built in memory; the content is never logged."""
        values = self.values()
        if not values:
            return None
        count = len(values)
        label = f"generated, {count} value" + ("" if count == 1 else "s")
        return GeneratedFile(rel, mpy_secrets.generate(values), label)

    @staticmethod
    def _check(name: str) -> None:
        problem = mpy_secrets.check_name(name)
        if problem is not None:
            raise SecretNameError("bad_key", problem)


MAX_SCAN_BYTES = 1_000_000


def scan_files(local: Mapping[str, LocalFile]) -> tuple[SecretFile, ...]:
    """The ``.py`` files of a sync listing that look like they hold a password (blocking:
    reads the files; large or unreadable files are skipped)."""
    from untitled3000.core.mpy_secret_scan import scan_text

    out: list[SecretFile] = []
    for rel, lf in local.items():
        if not rel.endswith(".py") or lf.size > MAX_SCAN_BYTES:
            continue
        try:
            text = lf.path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        hits = scan_text(text)
        if hits:
            out.append(SecretFile(rel, lf.path, tuple(hits)))
    return tuple(out)
