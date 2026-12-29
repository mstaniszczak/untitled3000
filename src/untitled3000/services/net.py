"""Shared network helpers (wx-free)."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import ssl

_CA_BUNDLES = (
    "/etc/ssl/certs/ca-certificates.crt",  # Debian, Ubuntu, Arch
    "/etc/pki/tls/certs/ca-bundle.crt",  # Fedora, RHEL
    "/etc/ssl/ca-bundle.pem",  # openSUSE
    "/etc/ssl/cert.pem",  # macOS, Alpine
)


def https_context() -> ssl.SSLContext:
    """The default TLS context; when it holds no CA certificates (a frozen build whose
    OpenSSL looks in the build machine's folders), the usual system bundles are tried."""
    import ssl  # lazy: keeps ``ssl`` out of the cold start

    ctx = ssl.create_default_context()
    try:
        if ctx.cert_store_stats().get("x509_ca", 0):
            return ctx
    except Exception:
        return ctx
    for bundle in _CA_BUNDLES:
        if Path(bundle).is_file():
            try:
                ctx.load_verify_locations(cafile=bundle)
                break
            except OSError, ssl.SSLError:
                continue
    return ctx
