from __future__ import annotations

import ssl

from untitled3000.services import net


def test_https_context_is_a_verifying_context() -> None:
    ctx = net.https_context()
    assert isinstance(ctx, ssl.SSLContext)
    assert ctx.verify_mode == ssl.CERT_REQUIRED
    assert ctx.check_hostname


def test_https_context_loads_a_fallback_bundle_when_the_store_is_empty(
    monkeypatch, tmp_path
) -> None:
    bundle = tmp_path / "bundle.pem"
    bundle.write_text("x", encoding="utf-8")
    loaded: list[str] = []

    class Ctx:
        def cert_store_stats(self) -> dict[str, int]:
            return {"x509_ca": 0}

        def load_verify_locations(self, cafile: str) -> None:
            loaded.append(cafile)

    monkeypatch.setattr(ssl, "create_default_context", lambda: Ctx())
    monkeypatch.setattr(net, "_CA_BUNDLES", ("/no/such/file", str(bundle)))
    assert isinstance(net.https_context(), Ctx)
    assert loaded == [str(bundle)]
