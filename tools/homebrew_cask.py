"""Render the Homebrew cask of a release (docs/dev/packaging.md, "Homebrew tap").

    python tools/homebrew_cask.py render --version 0.11.1 --sha256 <64 hex> [--output FILE]

Fills ``packaging/homebrew/untitled3000.rb.in`` and prints the cask (or writes it to FILE,
always with LF line endings). Only a release version ``X.Y.Z`` and a SHA-256 of 64 hex
characters are accepted: the release workflow bumps the tap for final releases only, and
refuses anything else instead of publishing a broken cask. Standard library only.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = ROOT / "packaging" / "homebrew" / "untitled3000.rb.in"

_VERSION = re.compile(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")
_SHA256 = re.compile(r"[0-9a-f]{64}")


def render(version: str, sha256: str, template: str | None = None) -> str:
    """The cask text for ``version`` (``X.Y.Z``) and the dmg's ``sha256`` (64 lowercase hex).

    Raises ``ValueError`` for anything else (a pre-release, a build suffix, an upper-case or
    short checksum)."""
    if not _VERSION.fullmatch(version):
        raise ValueError(f"not a release version X.Y.Z: {version!r}")
    if not _SHA256.fullmatch(sha256):
        raise ValueError("the sha256 must be 64 lowercase hexadecimal characters")
    if template is None:
        template = TEMPLATE.read_text(encoding="utf-8")
    return template.replace("@VERSION@", version).replace("@SHA256@", sha256)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    sub = ap.add_subparsers(dest="command", required=True)
    r = sub.add_parser("render", help="print or write the cask for a version and checksum")
    r.add_argument("--version", required=True, help="the release version, X.Y.Z")
    r.add_argument("--sha256", required=True, help="the dmg's SHA-256 (64 hex characters)")
    r.add_argument("--output", type=Path, help="write the cask here instead of printing it")
    args = ap.parse_args(argv)
    try:
        text = render(args.version, args.sha256.strip().lower())
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if args.output is None:
        sys.stdout.write(text)
    else:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        with args.output.open("w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
