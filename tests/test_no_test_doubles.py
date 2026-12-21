"""Guard: test doubles live under tests/, not in the shipped package (review item J-5)."""

from __future__ import annotations

from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src" / "untitled3000"

# No exceptions: test doubles live in tests/ (the fake gh / glab CLI of the forge service
# is tests/fake_forge.py). Do not add to this set; put new test doubles in tests/ instead.
ALLOWED: set[str] = set()

PREFIXES = ("fake", "mock", "dummy")


def test_no_test_double_modules_in_the_package() -> None:
    found = {
        p.relative_to(SRC).as_posix()
        for p in SRC.rglob("*.py")
        if p.stem.lower().startswith(PREFIXES)
    }
    assert found == ALLOWED, (
        f"test doubles belong in tests/, not in src/untitled3000: {sorted(found - ALLOWED)}; "
        f"allow-listed but gone (remove from ALLOWED): {sorted(ALLOWED - found)}"
    )


def test_micropython_fake_is_a_test_helper() -> None:
    assert not (SRC / "services" / "micropython" / "fake.py").exists()
    assert (SRC.parents[1] / "tests" / "fake_micropython.py").is_file()
    assert (SRC.parents[1] / "tools" / "fake_mpy_board.py").is_file()


def test_forge_fake_is_a_test_helper() -> None:
    assert not (SRC / "services" / "forge" / "fake.py").exists()
    assert (SRC.parents[1] / "tests" / "fake_forge.py").is_file()
