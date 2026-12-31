"""The board secrets of one project + target (``micropython.edit_secrets``) on top of the
editor's secret service machinery (``services/secrets.py``): values in the OS credential
store, names from the service's index. The board secrets are **not plugin secrets**: their
own store namespace (``core/mpy_secrets.py``: :class:`BoardSecretName`) and their own index
file (:data:`BOARD_INDEX_FILE`), no plugin-style "kept in memory" fallback and no entry in the
plugins' *Forget Saved Secrets* list.

**Blocking** (the OS store may show an unlock prompt): call from a worker thread. Without a
usable store :meth:`BoardSecrets.unavailable` says why and nothing is stored or read — board
secrets are never kept "in memory only". No value is ever logged or put in an error.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from untitled3000.core import mpy_secrets
from untitled3000.core.mpy_secret_scan import scan_checked
from untitled3000.core.mpy_sync import GeneratedFile, LocalFile, SecretFile
from untitled3000.core.secrets_naming import SecretNameError, value_bytes
from untitled3000.platform.secrets import SecretStore, SecretStoreError
from untitled3000.services.secrets import SecretService

log = logging.getLogger(__name__)

BOARD_INDEX_FILE = "board-secrets.json"  # names only, in the user data folder


def make_board_service(store: SecretStore, index_path: Path) -> SecretService:
    """The service that keeps board secrets: its own names and index, never plugin-style
    warnings or memory fallbacks."""
    return SecretService(
        store,
        index_path,
        name_factory=mpy_secrets.board_secret_name,
        memory_fallback=False,
        strict_index=True,
    )


@dataclass(frozen=True, slots=True)
class SecretRead:
    """What :meth:`BoardSecrets.read` found: ``values`` (never shown by repr), the names
    of the index whose value could not be read, and why the store is unusable (if so)."""

    values: dict[str, str] = field(default_factory=dict, repr=False)
    unreadable: tuple[str, ...] = ()
    unavailable: str | None = None
    index_error: str | None = None

    @property
    def total(self) -> int:
        return len(self.values) + len(self.unreadable)

    @property
    def complete(self) -> bool:
        return not self.unreadable and self.unavailable is None and self.index_error is None


@dataclass(frozen=True, slots=True)
class Generated:
    """The secrets file for a sync: ``file`` (None = nothing to write) and ``note`` (why the
    file is not written although secrets exist; shown in the plan)."""

    file: GeneratedFile | None = None
    note: str | None = None
    withhold: bool = False  # also do not upload a local file of that name (the note stays true)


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
        """The names the index lists (sorted); no store access."""
        out = [mpy_secrets.name_of(self.scope, k) for k in self.service.keys(mpy_secrets.PLUGIN)]
        return sorted(n for n in out if n is not None)

    def get(self, name: str) -> str | None:
        self._check(name)
        return self.service.get(mpy_secrets.PLUGIN, mpy_secrets.key(self.scope, name))

    def read(self) -> SecretRead:
        """Every value. No name in the index: the store is not touched. A name whose value
        cannot be read (store error, cancelled unlock, missing entry) is reported in
        ``unreadable``; an unusable store with names reports ``unavailable``."""
        broken = self.service.index_error()
        if broken is not None:
            return SecretRead(index_error=broken)
        names = self.names()
        if not names:
            return SecretRead()
        reason = self.unavailable()
        if reason is not None:
            return SecretRead(unreadable=tuple(names), unavailable=reason)
        values: dict[str, str] = {}
        bad: list[str] = []
        for name in names:
            try:
                value = self.get(name)
            except SecretStoreError as e:
                log.warning("micropython secrets: %s", e)
                value = None
            if value is None:
                bad.append(name)
            else:
                values[name] = value
        return SecretRead(values, tuple(bad))

    def set(self, name: str, value: str) -> None:
        """Store ``value``; SecretStoreError when the store is unavailable or refuses,
        SecretNameError for a value the store cannot hold."""
        self._check(name)
        value_bytes(value)
        reason = self.unavailable()
        if reason is not None:
            raise SecretStoreError(reason)
        self.service.set(mpy_secrets.PLUGIN, mpy_secrets.key(self.scope, name), value)

    def delete(self, name: str) -> bool:
        self._check(name)
        reason = self.unavailable()
        if reason is not None:
            raise SecretStoreError(reason)
        return self.service.delete(mpy_secrets.PLUGIN, mpy_secrets.key(self.scope, name))

    def apply(self, changes: Mapping[str, str | None]) -> dict[str, str]:
        """Set (``str``) or delete (``None``) several names; every change is tried, the
        result maps each name that failed to the reason (no value in it)."""
        failed: dict[str, str] = {}
        for name, value in changes.items():
            try:
                if value is None:
                    self.delete(name)
                else:
                    self.set(name, value)
            except (SecretStoreError, ValueError) as e:  # SecretNameError is a ValueError
                failed[name] = str(e)
        return failed

    def forget_all(self) -> dict[str, str]:
        """Delete every secret of this project + target (failures as in :meth:`apply`)."""
        return self.apply(dict.fromkeys(self.names()))

    def generated_file(self, rel: str) -> Generated:
        """The file to write at ``rel`` on the board. Nothing is written (``file`` None)
        when no secrets are defined, or — with a ``note`` — when any value cannot be read:
        a partial secrets file would break the board's program."""
        found = self.read()
        if found.index_error is not None:
            return Generated(note=f"{found.index_error}; {rel} was not updated", withhold=True)
        if found.total == 0:
            return Generated()
        if not found.complete:
            why = f" ({found.unavailable})" if found.unavailable else ""
            return Generated(
                note=(
                    f"{len(found.unreadable)} of {found.total} secrets could not be read{why}; "
                    f"{rel} was not updated"
                ),
                withhold=True,
            )
        count = len(found.values)
        label = f"generated, {count} value" + ("" if count == 1 else "s")
        return Generated(GeneratedFile(rel, mpy_secrets.generate(found.values), label))

    @staticmethod
    def _check(name: str) -> None:
        problem = mpy_secrets.check_name(name)
        if problem is not None:
            raise SecretNameError("bad_key", problem)


MAX_SCAN_BYTES = 1_000_000


@dataclass(frozen=True, slots=True)
class ScanReport:
    files: tuple[SecretFile, ...] = ()
    unchecked: tuple[tuple[str, str], ...] = ()  # (rel, why) for .py files not scanned


def scan_files(local: Mapping[str, LocalFile]) -> ScanReport:
    """The ``.py`` files of a sync listing that look like they hold a password (blocking:
    reads the files). A file that is too large, unreadable or does not parse is listed in
    ``unchecked`` so the plan can say it was not checked."""
    out: list[SecretFile] = []
    unchecked: list[tuple[str, str]] = []
    for rel, lf in local.items():
        if not rel.endswith(".py"):
            continue
        if lf.size > MAX_SCAN_BYTES:
            unchecked.append((rel, "too large"))
            continue
        try:
            text = lf.path.read_text(encoding="utf-8-sig", errors="replace")
        except OSError:
            unchecked.append((rel, "cannot be read"))
            continue
        hits, parsed = scan_checked(text)
        if not parsed:
            unchecked.append((rel, "does not parse"))
        elif hits:
            out.append(SecretFile(rel, lf.path, tuple(hits)))
    return ScanReport(tuple(out), tuple(unchecked))
