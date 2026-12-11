from __future__ import annotations

import pytest

from untitled3000.core.gitdiff import (
    FileDiff,
    build_patch,
    hunk_patch,
    lines_patch,
    parse_diff,
    quote_c,
    unquote_c,
)

MODIFY = (
    b"diff --git a/my file.txt b/my file.txt\n"
    b"index 1111111..2222222 100644\n"
    b"--- a/my file.txt\t\n"
    b"+++ b/my file.txt\t\n"
    b"@@ -1,4 +1,4 @@ def section():\n"
    b" one\r\n"
    b"--- not a header\n"
    b"+++ not a header either\n"
    b" three\n"
    b"\n"
    b"@@ -10 +10,2 @@\n"
    b"-last\n"
    b"\\ No newline at end of file\n"
    b"+last\n"
    b"+added\n"
    b"\\ No newline at end of file\n"
)


def test_parse_modification() -> None:
    (fd,) = parse_diff(MODIFY)
    assert (fd.old_path, fd.new_path, fd.status) == ("my file.txt", "my file.txt", "modified")
    assert fd.old_mode == fd.new_mode == "100644" and not fd.mode_changed and not fd.binary
    h1, h2 = fd.hunks
    assert (h1.old_start, h1.old_count, h1.new_start, h1.new_count) == (1, 4, 1, 4)
    assert h1.section == "def section():"
    assert h1.header == "@@ -1,4 +1,4 @@ def section():"
    assert [(ln.kind, ln.content) for ln in h1.lines] == [
        (" ", b"one\r"),
        ("-", b"-- not a header"),
        ("+", b"++ not a header either"),
        (" ", b"three"),
        (" ", b""),  # diff.suppressBlankEmpty: an empty line is blank context
    ]
    assert [(ln.old_lineno, ln.new_lineno) for ln in h1.lines] == [
        (1, 1),
        (2, None),
        (None, 2),
        (3, 3),
        (4, 4),
    ]
    assert h1.lines[0].text == "one"
    assert (h2.old_start, h2.old_count, h2.new_start, h2.new_count) == (10, 1, 10, 2)
    assert [(ln.kind, ln.no_newline) for ln in h2.lines] == [
        ("-", True),
        ("+", False),
        ("+", True),
    ]
    assert h1.change_indices() == [1, 2]
    assert fd.header.startswith(b"diff --git")


def test_parse_new_deleted_binary_mode_rename() -> None:
    data = (
        b"diff --git a/new.txt b/new.txt\n"
        b"new file mode 100755\n"
        b"index 0000000..1111111\n"
        b"--- /dev/null\n"
        b"+++ b/new.txt\n"
        b"@@ -0,0 +1 @@\n"
        b"+x\n"
        b"diff --git a/old.txt b/old.txt\n"
        b"deleted file mode 100644\n"
        b"index 1111111..0000000\n"
        b"--- a/old.txt\n"
        b"+++ /dev/null\n"
        b"@@ -1 +0,0 @@\n"
        b"-y\n"
        b"diff --git a/img.png b/img.png\n"
        b"index 1111111..2222222 100644\n"
        b"Binary files a/img.png and b/img.png differ\n"
        b"diff --git a/run.sh b/run.sh\n"
        b"old mode 100644\n"
        b"new mode 100755\n"
        b'diff --git "a/\\303\\263ld name" "b/n\\303\\251w\\tname"\n'
        b"similarity index 90%\n"
        b'rename from "\\303\\263ld name"\n'
        b'rename to "n\\303\\251w\\tname"\n'
        b"index 1111111..2222222 100644\n"
        b'--- "a/\\303\\263ld name"\n'
        b'+++ "b/n\\303\\251w\\tname"\n'
        b"@@ -1 +1 @@\n"
        b"-a\n"
        b"+b\n"
        b"diff --git a/same name.txt b/same name.txt\n"
        b"old mode 100644\n"
        b"new mode 100755\n"
    )
    new, old, img, sh, ren, spaced = parse_diff(data)
    assert new.status == "added" and new.old_path is None and new.new_path == "new.txt"
    assert new.new_mode == "100755" and new.path == "new.txt"
    assert old.status == "deleted" and old.new_path is None and old.path == "old.txt"
    assert old.old_mode == "100644"
    assert img.binary and img.hunks == () and img.path == "img.png"
    assert sh.mode_changed and sh.path == "run.sh" and sh.hunks == ()
    assert ren.status == "renamed" and ren.old_path == "óld name" and ren.new_path == "néw\tname"
    assert ren.similarity == 90
    assert spaced.path == "same name.txt" and spaced.mode_changed


def test_quoting_round_trip() -> None:
    for raw in (
        b"plain.txt",
        b"with space",
        b'q"uote',
        b"back\\slash",
        b"tab\there",
        "żółw".encode(),
    ):
        assert unquote_c(quote_c(raw)) == raw
    assert quote_c(b"plain/path.txt") == b"plain/path.txt"
    assert quote_c(b"a b") == b'"a b"'
    assert unquote_c(b'"\\303\\274"') == "ü".encode()


def test_parse_garbage_and_empty() -> None:
    assert parse_diff(b"") == []
    (fd,) = parse_diff(b"warning: something\n" + MODIFY)
    assert fd.path == "my file.txt"


def test_combined_diff_sections_are_skipped() -> None:
    # "git diff" of an unmerged path prints a combined diff; it used to be glued onto the
    # previous file as header lines
    cc = (
        b"diff --cc conflicted.txt\n"
        b"index 1111111,2222222..0000000\n"
        b"--- a/conflicted.txt\n"
        b"+++ b/conflicted.txt\n"
        b"@@@ -1,1 -1,1 +1,5 @@@\n"
        b"++<<<<<<< HEAD\n"
        b" +ours\n"
        b"++=======\n"
        b"+ theirs\n"
        b"++>>>>>>> other\n"
    )
    only = parse_diff(MODIFY)
    files = parse_diff(MODIFY + cc)
    assert files == only
    files = parse_diff(cc + MODIFY)
    assert files == only


# ------------------------------------------------------------------ patch building


def apply(old: bytes, patch: bytes) -> bytes:
    """Minimal forward patch application (enough to check the patches' semantics)."""
    (fd,) = parse_diff(patch)
    src = old.split(b"\n")
    has_final = old.endswith(b"\n")
    if has_final:
        src.pop()
    lines = [(s, True) for s in src]
    if lines and not has_final:
        lines[-1] = (lines[-1][0], False)
    out: list[tuple[bytes, bool]] = []
    pos = 0
    for h in fd.hunks:
        start = h.old_start - 1 if h.old_count else h.old_start
        out += lines[pos:start]
        pos = start
        for ln in h.lines:
            if ln.kind == " ":
                assert lines[pos][0] == ln.content, (lines[pos], ln)
                out.append((ln.content, not ln.no_newline))
                pos += 1
            elif ln.kind == "-":
                assert lines[pos][0] == ln.content, (lines[pos], ln)
                pos += 1
            else:
                out.append((ln.content, not ln.no_newline))
    out += lines[pos:]
    return b"".join(c + (b"\n" if eol else b"") for c, eol in out)


def diff_of(old: bytes, new: bytes, path: str = "f.txt") -> FileDiff:
    """Build a FileDiff with difflib (a stand-in for git in pure tests)."""
    import difflib

    a, b = old.splitlines(), new.splitlines()
    out = [f"diff --git a/{path} b/{path}".encode(), f"--- a/{path}".encode()]
    out.append(f"+++ b/{path}".encode())
    for group in difflib.SequenceMatcher(None, a, b).get_grouped_opcodes(1):
        i1, i2, j1, j2 = group[0][1], group[-1][2], group[0][3], group[-1][4]
        o_start = i1 + 1 if i2 > i1 else i1
        n_start = j1 + 1 if j2 > j1 else j1
        out.append(f"@@ -{o_start},{i2 - i1} +{n_start},{j2 - j1} @@".encode())
        for tag, x1, x2, y1, y2 in group:
            if tag == "equal":
                out += [b" " + ln for ln in a[x1:x2]]
                continue
            out += [b"-" + ln for ln in a[x1:x2]]
            out += [b"+" + ln for ln in b[y1:y2]]
    return parse_diff(b"\n".join(out) + b"\n")[0]


OLD = b"".join(b"line %d\n" % i for i in range(1, 21))


def test_hunk_patch_forward_and_reverse() -> None:
    new = OLD.replace(b"line 3\n", b"three\n").replace(b"line 15\n", b"fifteen\nextra\n")
    fd = diff_of(OLD, new)
    assert len(fd.hunks) == 2
    p1 = hunk_patch(fd, 1)
    assert p1 is not None
    assert apply(OLD, p1) == OLD.replace(b"line 15\n", b"fifteen\nextra\n")
    # reverse: applied to the new text, undoes only that hunk
    r0 = hunk_patch(fd, 0, reverse=True)
    assert r0 is not None
    assert apply(new, r0) == new.replace(b"three\n", b"line 3\n")
    # both hunks with the first one partial: the second hunk's new_start is shifted
    p = build_patch(fd, {0: None, 1: None})
    assert p is not None and apply(OLD, p) == new
    assert build_patch(fd) == p
    with pytest.raises(ValueError):
        hunk_patch(fd, 5)


def test_lines_patch_rules() -> None:
    new = OLD.replace(b"line 3\nline 4\n", b"THREE\nFOUR\nNEW\n")
    fd = diff_of(OLD, new)
    (h,) = fd.hunks
    idx = {ln.content: i for i, ln in enumerate(h.lines)}
    # stage only the removal of "line 3" and the addition of "NEW"
    p = lines_patch(fd, 0, [idx[b"line 3"], idx[b"NEW"]])
    assert p is not None
    assert apply(OLD, p) == OLD.replace(b"line 3\nline 4\n", b"line 4\nNEW\n")
    # selection of context lines only → nothing to do
    ctx = [i for i, ln in enumerate(h.lines) if ln.kind == " "]
    assert lines_patch(fd, 0, ctx) is None
    assert lines_patch(fd, 0, []) is None
    # reverse (unstage / discard): undo only the "+FOUR" line on the new text
    r = lines_patch(fd, 0, [idx[b"FOUR"]], reverse=True)
    assert r is not None
    assert apply(new, r) == new.replace(b"FOUR\n", b"")
    # reverse of a "-" line: put "line 4" back (restored lines go before the kept "+" lines:
    # inverted, they are the "+" lines at the start of the change block)
    r = lines_patch(fd, 0, [idx[b"line 4"]], reverse=True)
    assert r is not None
    assert apply(new, r) == new.replace(b"THREE\n", b"line 4\nTHREE\n")


def test_multi_hunk_partial_offsets() -> None:
    new = OLD.replace(b"line 2\n", b"line 2\nA\nB\n").replace(b"line 18\n", b"X\n")
    fd = diff_of(OLD, new)
    assert len(fd.hunks) == 2
    a_idx = [i for i, ln in enumerate(fd.hunks[0].lines) if ln.content == b"A"]
    p = build_patch(fd, {0: a_idx, 1: None})
    assert p is not None
    (pfd,) = parse_diff(p)
    assert pfd.hunks[1].new_start == pfd.hunks[1].old_start + 1  # one line added before
    assert apply(OLD, p) == OLD.replace(b"line 2\n", b"line 2\nA\n").replace(b"line 18\n", b"X\n")


def test_no_newline_fixups() -> None:
    # old ends without newline; new adds a line after it
    old = b"a\nlast"
    new = b"a\nlast\nmore"
    patch_text = (
        b"diff --git a/f b/f\n--- a/f\n+++ b/f\n@@ -1,2 +1,3 @@\n a\n-last\n"
        b"\\ No newline at end of file\n+last\n+more\n\\ No newline at end of file\n"
    )
    (fd,) = parse_diff(patch_text)
    h = fd.hunks[0]
    assert [ln.no_newline for ln in h.lines] == [False, True, False, True]
    full = hunk_patch(fd, 0)
    assert full is not None and apply(old, full) == new
    # only "+more": "-last" stays as context, which must get its line break back
    p = lines_patch(fd, 0, [3])
    assert p is not None
    assert apply(old, p) == b"a\nlast\nmore"
    # only "-last" + "+last": adds the newline, drops "more"
    p = lines_patch(fd, 0, [1, 2])
    assert p is not None
    assert apply(old, p) == b"a\nlast\n"
    # reverse on the new text: undo only "+more" → "last" ends the file without newline?
    r = lines_patch(fd, 0, [3], reverse=True)
    assert r is not None
    assert apply(new, r) == b"a\nlast\n"
    # reverse of "-last"/"+last" only: "last" loses its newline but "more" follows → kept
    r = lines_patch(fd, 0, [1, 2], reverse=True)
    assert r is not None
    assert apply(new, r) == b"a\nlast\nmore"


def test_headers_for_new_and_deleted_files() -> None:
    (added,) = parse_diff(
        b"diff --git a/n.txt b/n.txt\nnew file mode 100755\n--- /dev/null\n+++ b/n.txt\n"
        b"@@ -0,0 +1,2 @@\n+x\n+y\n"
    )
    p = lines_patch(added, 0, [1])
    assert p is not None
    assert b"new file mode 100755\n--- /dev/null\n+++ b/n.txt\n@@ -0,0 +1,1 @@\n+y\n" in p
    # unstage all lines of an added file → deletion
    r = hunk_patch(added, 0, reverse=True)
    assert r is not None and b"deleted file mode 100755" in r and b"+++ /dev/null" in r
    # unstage one line → modification
    r = lines_patch(added, 0, [0], reverse=True)
    assert r is not None and b"deleted file" not in r and b"--- a/n.txt\n+++ b/n.txt" in r
    (deleted,) = parse_diff(
        b"diff --git a/d.txt b/d.txt\ndeleted file mode 100644\n--- a/d.txt\n+++ /dev/null\n"
        b"@@ -1,2 +0,0 @@\n-x\n-y\n"
    )
    p = hunk_patch(deleted, 0)
    assert p is not None and b"deleted file mode 100644" in p
    p = lines_patch(deleted, 0, [0])
    assert p is not None and b"deleted file" not in p and b"+++ b/d.txt" in p
    assert apply(b"x\ny\n", p) == b"y\n"
    # reverse of a staged deletion, partially → the file is created with that line
    r = lines_patch(deleted, 0, [1], reverse=True)
    assert r is not None and b"new file mode 100644\n--- /dev/null\n+++ b/d.txt" in r
    assert b"@@ -0,0 +1,1 @@\n+y\n" in r


def test_quoted_paths_in_patches() -> None:
    (fd,) = parse_diff(
        "diff --git a/zażółć gęślą.txt b/zażółć gęślą.txt\n--- a/zażółć gęślą.txt\t\n"
        "+++ b/zażółć gęślą.txt\t\n@@ -1 +1 @@\n-a\n+b\n".encode()
    )
    assert fd.path == "zażółć gęślą.txt"
    p = hunk_patch(fd, 0)
    assert p is not None
    assert p.startswith('diff --git "a/zażółć gęślą.txt" "b/zażółć gęślą.txt"\n'.encode())
    (again,) = parse_diff(p)
    assert again.path == "zażółć gęślą.txt"


def test_binary_has_no_patch() -> None:
    (fd,) = parse_diff(b"diff --git a/b b/b\nBinary files a/b and b/b differ\n")
    with pytest.raises(ValueError):
        build_patch(fd)


def test_change_groups() -> None:
    (fd,) = parse_diff(
        b"diff --git a/f b/f\n--- a/f\n+++ b/f\n@@ -1,5 +1,5 @@\n-a\n+A\n b\n c\n-d\n+D\n"
    )
    assert fd.hunks[0].change_groups() == [[0, 1], [4, 5]]


def test_first_change_line_is_where_an_editor_shows_the_hunk() -> None:
    patch = (
        b"diff --git a/f b/f\n--- a/f\n+++ b/f\n"
        b"@@ -1,5 +1,5 @@\n a\n b\n-c\n+C\n d\n e\n"  # change at line 3
        b"@@ -10,5 +10,4 @@\n j\n k\n-l\n m\n n\n"  # removal: the line after it (12)
        b"@@ -20,3 +19,0 @@\n-t\n-u\n-v\n"  # pure deletion, no context: line 20
        b"@@ -30,0 +30,2 @@\n+x\n+y\n"  # pure addition
    )
    hunks = parse_diff(patch)[0].hunks
    assert [h.first_change_line() for h in hunks] == [3, 12, 20, 30]
