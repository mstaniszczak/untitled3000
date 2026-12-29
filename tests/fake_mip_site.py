"""A fake micropython-lib site for the mip tests: no network, nothing real is fetched."""

from __future__ import annotations

import hashlib
import json
import threading
from typing import Any

from untitled3000.core import mpy_packages as mp
from untitled3000.core.mpy_packages import PackageNotFound
from untitled3000.services.micropython.mip import MipError

IDX = mp.DEFAULT_INDEX


class FakeSite:
    """url → bytes (or an exception to raise); records every request."""

    def __init__(self) -> None:
        self.docs: dict[str, bytes | Exception] = {}
        self.requests: list[str] = []
        self.lock = threading.Lock()

    def put(self, url: str, body: bytes | Exception) -> None:
        self.docs[url] = body

    def put_json(self, url: str, doc: Any) -> None:
        self.docs[url] = json.dumps(doc).encode()

    def add_package(
        self,
        name: str,
        files: dict[str, bytes],
        *,
        deps: tuple[tuple[str, str], ...] = (),
        flavour: str = "6",
        version: str = "1.0.0",
        index: str = IDX,
    ) -> None:
        """A package of the index with content-addressed files (sha256 prefix, 8 digits)."""
        hashes = []
        for path, data in files.items():
            h = hashlib.sha256(data).hexdigest()[:8]
            self.docs[mp.index_file_url(index, h)] = data
            hashes.append([path, h])
        doc = {"v": 1, "version": version, "hashes": hashes, "deps": [list(d) for d in deps]}
        for v in ("latest", version):
            self.put_json(f"{index}/package/{flavour}/{name}/{v}.json", doc)

    def add_index(self, names: list[str]) -> None:
        self.put_json(
            f"{IDX}/index.json",
            {
                "v": 2,
                "updated": 1,
                "packages": [
                    {
                        "name": n,
                        "version": "1.0.0",
                        "description": f"the {n} package",
                        "author": "",
                        "license": "MIT",
                        "path": f"x/{n}",
                        "versions": {"6": ["1.0.0"], "py": ["1.0.0"]},
                    }
                    for n in names
                ],
            },
        )

    def get(self, url: str, *, max_bytes: int, cancel: threading.Event) -> bytes:
        with self.lock:
            self.requests.append(url)
        if not url.startswith("https://"):
            raise MipError(f"{url}: only https is allowed")
        body = self.docs.get(url)
        if body is None:
            raise PackageNotFound(f"not found: {url}")
        if isinstance(body, Exception):
            raise body
        if len(body) > max_bytes:
            raise MipError(f"{url}: larger than {max_bytes} bytes")
        return body
