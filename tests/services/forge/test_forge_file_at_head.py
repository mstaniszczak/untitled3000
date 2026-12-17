"""``ForgeRepo.file_at_head``: the file at a change request's head commit from the host
(GitHub contents API, GitLab files API) through the fake CLI — content, not found, too
large, not a file."""

from __future__ import annotations

import pytest
from forge_helpers import run
from tests.fake_forge import FakeForgeCli, gl_file, rest_contents

from untitled3000.services.forge import ChangeRequest, ForgeException, ForgeRepo
from untitled3000.services.forge.provider import decode_file_payload


def test_github_file_at_head_uses_the_contents_api(
    gh_fake: FakeForgeCli, gh_repo: ForgeRepo
) -> None:
    cr = ChangeRequest("github", 1, "t", "open", "", head_sha="a" * 40, base_sha="b" * 40)
    ep = f"repos/acme/widgets/contents/src/a%20b.py?ref={cr.head_sha}"
    gh_fake.rest("GET", ep, rest_contents("src/a b.py", "x = 1\nä\n"))
    assert run(gh_repo.file_at_head(cr, "src/a b.py")) == "x = 1\nä\n".encode()
    gh_fake.rest("GET", f"repos/acme/widgets/contents/gone.py?ref={cr.head_sha}", None, status=404)
    with pytest.raises(ForgeException, match="was not found at the head commit"):
        run(gh_repo.file_at_head(cr, "gone.py"))
    big = rest_contents("big.py", "x")
    big.update(size=5 * 1024 * 1024, encoding="none", content="")
    gh_fake.rest("GET", f"repos/acme/widgets/contents/big.py?ref={cr.head_sha}", big)
    with pytest.raises(ForgeException, match="too large"):
        run(gh_repo.file_at_head(cr, "big.py"))
    gh_fake.rest("GET", f"repos/acme/widgets/contents/d?ref={cr.head_sha}", [{"type": "file"}])
    with pytest.raises(ForgeException, match="not a regular file"):
        run(gh_repo.file_at_head(cr, "d"))


def test_gitlab_file_at_head_uses_the_files_api(gl_fake: FakeForgeCli, gl_repo: ForgeRepo) -> None:
    cr = ChangeRequest("gitlab", 1, "t", "open", "", head_sha="a" * 40, base_sha="b" * 40)
    ep = "projects/acme%2Ftools%2Fwidgets/repository/files/src%2Fapp.py?ref=" + cr.head_sha
    gl_fake.rest("GET", ep, gl_file("src/app.py", b"a\nb\n"))
    assert run(gl_repo.file_at_head(cr, "src/app.py")) == b"a\nb\n"
    gl_fake.rest("GET", ep.replace("app.py", "no.py"), None, status=404)
    with pytest.raises(ForgeException, match="was not found at the head commit"):
        run(gl_repo.file_at_head(cr, "src/no.py"))


def test_payload_length_is_checked_before_decoding(monkeypatch: pytest.MonkeyPatch) -> None:
    import base64

    def boom(*_a: object, **_k: object) -> bytes:
        raise AssertionError("decoded an oversized payload")

    monkeypatch.setattr(base64, "b64decode", boom)
    huge = {"type": "file", "encoding": "base64", "content": "A" * 4000}
    with pytest.raises(ForgeException, match="too large"):
        decode_file_payload(huge, "x", max_bytes=1000)
