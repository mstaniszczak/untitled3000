"""Board secrets: names, store keys, masking, the generated file and the password scan."""

from __future__ import annotations

import ast

import pytest

from untitled3000.core import mpy_secrets
from untitled3000.core.mpy_secret_scan import scan_text
from untitled3000.core.secrets_naming import check_key


def test_names() -> None:
    for ok in ("WIFI_PASSWORD", "_x", "a1", "pw"):
        assert mpy_secrets.check_name(ok) is None
    for bad in ("", "1abc", "a-b", "a b", "class", "ünï", "x" * 101, None, 5):
        assert mpy_secrets.check_name(bad) is not None


def test_scope_and_keys() -> None:
    a = mpy_secrets.scope("/work/demo", "default")
    assert len(a) == 12 and a == mpy_secrets.scope("/work/demo", "default")
    assert a != mpy_secrets.scope("/work/demo", "board2")
    assert a != mpy_secrets.scope("/work/other", "default")
    k = mpy_secrets.key(a, "WIFI_PASSWORD")
    assert check_key(k) is None  # a key the plugin secret store accepts
    assert "demo" not in k  # no path in the store
    assert mpy_secrets.name_of(a, k) == "WIFI_PASSWORD"
    assert mpy_secrets.name_of(a, mpy_secrets.key("0" * 12, "X")) is None
    assert mpy_secrets.name_of(a, a + ":not valid") is None


def test_mask_shows_at_most_two_characters() -> None:
    assert mpy_secrets.mask("hunter2") == mpy_secrets.MASK
    assert mpy_secrets.mask("") == mpy_secrets.MASK
    long = mpy_secrets.mask("correct horse battery")
    assert long == mpy_secrets.MASK + "ry" and "correct" not in long


def test_generate_escapes_and_roundtrips() -> None:
    values = {
        "B_QUOTES": 'it\'s "quoted" \\ back',
        "A_NEWLINE": "line1\nline2\r\n\ttab",
        "C_UNICODE": "zażółć \u2603 \U0001f600",
        "D_EMPTY": "",
    }
    data = mpy_secrets.generate(values)
    assert b"\r" not in data and data.endswith(b"\n")
    text = data.decode("utf-8")
    tree = ast.parse(text)
    got = {
        t.targets[0].id: ast.literal_eval(t.value)  # type: ignore[attr-defined]
        for t in tree.body
        if isinstance(t, ast.Assign)
    }
    assert got == values
    assert [line.split(" = ")[0] for line in text.splitlines() if " = " in line] == sorted(values)


def test_generate_rejects_a_bad_name() -> None:
    with pytest.raises(ValueError):
        mpy_secrets.generate({"bad name": "x"})


def test_valid_device_file() -> None:
    assert mpy_secrets.valid_device_file("secrets.py")
    assert mpy_secrets.valid_device_file("lib/secrets.py")
    for bad in ("", " ", "/secrets.py", "../x.py", "a//b.py", "a/./b.py"):
        assert not mpy_secrets.valid_device_file(bad)


# -- the scan ----------------------------------------------------------------------------------
def names(text: str) -> list[tuple[int, str]]:
    return [(h.line, h.name) for h in scan_text(text)]


def test_scan_flags_literal_assignments_and_keywords() -> None:
    text = (
        "WIFI_PASSWORD = 'hunter2'\n"
        'api_key: str = "abc"\n'
        "cfg.Secret = 'x'\n"
        "sta.connect('home', password='pw1')\n"
        "d['token'] = 'abc'\n"
        "Passwd = u'q'\n"
        "my_psk = 'zzz'\n"
    )
    assert names(text) == [
        (1, "WIFI_PASSWORD"),
        (2, "api_key"),
        (3, "Secret"),
        (4, "password"),
        (5, "token"),
        (6, "Passwd"),
        (7, "my_psk"),
    ]
    first = scan_text(text)[0]
    assert (first.col, first.end_col) == (16, 25)


def test_scan_ignores_non_literals_and_other_names() -> None:
    text = (
        "ssid = 'home'\n"
        "password = ''\n"
        "password = None\n"
        "password = input()\n"
        "password = f'{x}'\n"
        "password = 'a' + 'b'\n"
        "password = os.getenv('PW')\n"
        "password = secrets.WIFI_PASSWORD\n"
        "token_count = 3\n"
        "a, password = 1, 'x'\n"
        "print('password')\n"
        "name = 'password'\n"
        "connect(password=pw)\n"
        "password = b'bytes'\n"
    )
    assert names(text) == []


def test_scan_ignore_comment_and_multiline() -> None:
    text = (
        "password = 'x'  # mpy: allow-secret\n"
        "password = 'y'  #mpy:allow-secret\n"
        "connect(\n"
        "    'home',\n"
        "    password='z',  # mpy: allow-secret\n"
        ")\n"
        "token = 'real'\n"
        "# password = 'in a comment'\n"
        's = """\npassword = \'in a string\'\n"""\n'
    )
    assert names(text) == [(7, "token")]


def test_scan_columns_are_characters_and_syntax_errors_give_nothing() -> None:
    (hit,) = scan_text("é = 'ż'; password = 'ą'\n")
    assert (hit.col, hit.end_col) == (20, 23)
    assert scan_text("def (:\n") == []
    assert scan_text("") == []
