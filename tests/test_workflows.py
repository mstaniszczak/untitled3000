"""The GitHub workflows: the house rules, and facts kept in several places that must agree.

Read as text (no YAML parser in the environment): the workflows are written by hand in one
style, which these checks rely on. See docs/dev/testing.md (CI) and docs/dev/packaging.md
(Releases).
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
TESTS = WORKFLOWS / "tests.yml"
RELEASE = WORKFLOWS / "release.yml"


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _env(path: Path, name: str) -> str:
    m = re.search(rf'^\s+{name}: "([^"]+)"', _text(path), re.MULTILINE)
    assert m is not None, f"{path.name}: no {name}"
    return m.group(1)


def _apt_packages(path: Path) -> set[str]:
    m = re.search(r"apt-get install -y ((?:[^\n]*\\\n)*[^\n]*)", _text(path))
    assert m is not None, f"{path.name}: no apt-get install"
    return set(m.group(1).replace("\\\n", " ").split())


def test_only_the_three_allowed_workflows() -> None:
    # the project's rule for the public repository: release, history guard, tests
    names = {p.name for p in WORKFLOWS.iterdir()}
    assert names == {"history-guard.yml", "release.yml", "tests.yml"}


_KEY_VALUE = re.compile(r"^(\s*(?:- )?)[A-Za-z_][\w-]*: (.*)$")


def _plain_values_with_a_colon(text: str) -> list[int]:
    """Line numbers of plain (unquoted) values holding ": " outside block scalars."""
    bad: list[int] = []
    block_indent: int | None = None
    for number, line in enumerate(text.splitlines(), 1):
        if block_indent is not None:
            if not line.strip() or len(line) - len(line.lstrip()) > block_indent:
                continue
            block_indent = None
        m = _KEY_VALUE.match(line)
        if m is None:
            continue
        value = m.group(2).strip()
        if value.startswith(("|", ">")):
            block_indent = len(m.group(1))
        elif value and value[0] not in "'\"[{&*!#" and ": " in value.split(" #")[0]:
            bad.append(number)
    return bad


def test_no_plain_value_holds_a_colon_and_a_space() -> None:
    # A plain YAML value with ": " inside is a syntax error: GitHub rejects the whole file
    # and runs nothing, so a broken release.yml shows only on the next tag. Quote such a
    # value or write it as a block scalar (run: |).
    for wf in WORKFLOWS.glob("*.yml"):
        assert _plain_values_with_a_colon(_text(wf)) == [], wf.name


def test_the_plain_value_check_finds_the_mistake() -> None:
    text = (
        "steps:\n"
        "  - name: ok\n"
        '    run: "throw refused: start it on the ref"\n'
        "  - run: throw refused: start it on the ref\n"
        "  - run: |\n"
        "      echo key: value: inside a block is fine\n"
        "    env:\n"
        "      A: b: c\n"
    )
    assert _plain_values_with_a_colon(text) == [4, 8]


def test_least_privilege_and_no_pull_request_target() -> None:
    for wf in WORKFLOWS.glob("*.yml"):
        text = _text(wf)
        assert "pull_request_target" not in text, wf.name
        assert re.search(r"^permissions:\n  contents: read\n", text, re.MULTILINE), wf.name
        if wf != RELEASE:
            assert "secrets." not in text, f"{wf.name}: no secrets on the public repository"


def _job(text: str, name: str) -> str:
    start = text.index(f"\n  {name}:\n")
    nxt = re.search(r"^  [a-z][a-z0-9-]*:$", text[start + 2 :], re.MULTILINE)
    return text[start : start + 2 + nxt.start()] if nxt else text[start:]


WINDOWS_SECRETS = {"CERTUM_USERNAME", "SIGN_MAILBOX_TOKEN"}
MACOS_SECRETS = {
    "MACOS_CERT_P12",
    "MACOS_CERT_PASSWORD",
    "APPLE_API_KEY_P8",
    "APPLE_API_KEY_ID",
    "APPLE_API_ISSUER_ID",
}


def _steps(job: str) -> list[str]:
    return job.split("\n      - ")


def test_signing_secrets_only_in_the_signing_job() -> None:
    # The only secrets: the code-signing ones (docs/dev/packaging.md, "Code signing"), read
    # only by the jobs that run in the protected environment "code-signing" and run none of
    # the build's dependencies (Windows) / only the signing steps (macOS); every step that
    # sees them runs only when signing.
    text = _text(RELEASE)
    windows = _job(text, "package-windows")
    macos = _job(text, "build-macos")
    homebrew = _job(text, "homebrew")
    assert set(re.findall(r"secrets\.(\w+)", text)) == (
        WINDOWS_SECRETS | MACOS_SECRETS | {"HOMEBREW_TAP_TOKEN"}
    )
    assert set(re.findall(r"secrets\.(\w+)", windows)) == WINDOWS_SECRETS
    assert set(re.findall(r"secrets\.(\w+)", macos)) == MACOS_SECRETS
    assert set(re.findall(r"secrets\.(\w+)", homebrew)) == {"HOMEBREW_TAP_TOKEN"}
    assert text.count("secrets.") == (
        windows.count("secrets.") + macos.count("secrets.") + homebrew.count("secrets.")
    )
    for job in (windows, macos):
        env = re.search(r"^    environment: (.*)$", job, re.MULTILINE)
        assert env is not None
        assert "'code-signing'" in env.group(1)
    for step in _steps(windows):
        if "secrets." in step:
            assert "if: env.SIGN == '1'" in step, step
    for step in _steps(macos):
        if "secrets." in step:
            assert "if: env.SIGN_MACOS == '1'" in step, step
            assert "run: bash packaging/build_macos.sh" not in step
    # the build job (pip packages, PyInstaller hooks, downloads) never sees a signing session
    assert "simplysign" not in _job(text, "build-windows").lower()
    assert "SIGN_MACOS" not in windows and "sign_macos" not in windows
    assert "inputs.sign " not in macos and "env.SIGN ==" not in macos  # independent switches


def test_the_macos_job_signs_a_tag_build_and_an_opted_in_dry_run() -> None:
    text = _text(RELEASE)
    job = _job(text, "build-macos")
    when = "(github.event_name == 'push' || (inputs.sign_macos && inputs.ref == ''))"
    assert f"environment: ${{{{ {when} && 'code-signing' || '' }}}}" in job
    assert f"SIGN_MACOS: ${{{{ {when} && '1' || '' }}}}" in job
    # the new input: a boolean, off by default, and refused together with `ref`
    inputs = text[text.index("  workflow_dispatch:") : text.index("\npermissions:")]
    m = re.search(r"      sign_macos:\n((?:        .*\n)+)", inputs)
    assert m is not None and "default: false" in m.group(1) and "type: boolean" in m.group(1)
    assert "if: inputs.sign_macos && inputs.ref != ''" in job
    assert "sign_macos=true with ref=" in job


def test_the_macos_secrets_are_checked_before_the_build_and_cleaned_up_always() -> None:
    job = _job(_text(RELEASE), "build-macos")
    steps = _steps(job)
    names = [s.split("\n", 1)[0] for s in steps]
    check = next(i for i, n in enumerate(names) if "Check the macOS signing secrets" in n)
    imp = next(i for i, n in enumerate(names) if "Import the Developer ID certificate" in n)
    build = next(i for i, n in enumerate(names) if n.startswith("name: Build"))
    clean = next(i for i, n in enumerate(names) if "Remove the temporary keychain" in n)
    assert check < imp < build < clean
    for name in (*MACOS_SECRETS, "APPLE_TEAM_ID"):  # a missing one is named in the failure
        assert name in steps[check]
    assert "if: always() && env.SIGN_MACOS == '1'" in steps[clean]
    assert "security delete-keychain" in steps[clean]
    assert "u3k-cert.p12" in steps[clean] and "u3k-AuthKey.p8" in steps[clean]
    # a temporary keychain, a random password, files readable by the runner only
    imp_step = steps[imp]
    assert "umask 077" in imp_step and "openssl rand" in imp_step
    assert "security create-keychain" in imp_step and "set-key-partition-list" in imp_step
    assert (
        "-T /usr/bin/codesign" in imp_step
        and "security find-identity -v -p codesigning" in imp_step
    )
    for var in ("U3K_SIGN_IDENTITY", "U3K_NOTARY_KEY", "U3K_NOTARY_KEY_ID", "U3K_NOTARY_ISSUER"):
        assert var in imp_step
    assert "vars.APPLE_TEAM_ID" in imp_step
    assert "::add-mask::" in imp_step
    assert 'echo "$MACOS_CERT' not in job and 'echo "$APPLE_API' not in job  # never printed


def test_every_action_is_pinned_to_one_commit() -> None:
    pins: dict[str, set[str]] = {}
    for wf in WORKFLOWS.glob("*.yml"):
        for line in _text(wf).splitlines():
            m = re.match(r"\s*(?:- )?uses: (\S+)", line)
            if m is None:
                continue
            action, _, ref = m.group(1).partition("@")
            assert re.fullmatch(r"[0-9a-f]{40}", ref), f"{wf.name}: {line.strip()}"
            assert re.search(r" # v\d", line), f"{wf.name}: no version comment: {line.strip()}"
            pins.setdefault(action, set()).add(ref)
    assert pins
    assert {a: refs for a, refs in pins.items() if len(refs) > 1} == {}


def test_uv_and_python_versions_agree() -> None:
    assert _env(TESTS, "UV_VERSION") == _env(RELEASE, "UV_VERSION")
    python = (ROOT / ".python-version").read_text(encoding="utf-8").strip()
    assert _env(TESTS, "UV_PYTHON") == _env(RELEASE, "UV_PYTHON") == python


def test_linux_build_packages_agree() -> None:
    # tests.yml adds ripgrep (Find in Files tests) and the Secret Service (the libsecret
    # tests), release.yml libfuse2 (appimagetool)
    extra = {"ripgrep", "gnome-keyring", "libsecret-1-0"}
    assert _apt_packages(TESTS) - extra == _apt_packages(RELEASE) - {"libfuse2"}


def test_the_wxpython_cache_key_is_the_same() -> None:
    # release.yml restores what the Linux tests job saved on main: one key in both
    def keys(path: Path) -> set[str]:
        return set(re.findall(r"key: (wxpython-\S+)", _text(path)))

    assert len(keys(TESTS)) == 1
    assert keys(TESTS) == keys(RELEASE)


def test_release_keeps_the_same_webview2_check_as_the_script() -> None:
    # release.yml keeps it inline (dry runs of old refs have no script): the same lines
    script = _text(ROOT / ".github" / "scripts" / "ensure-webview2.ps1")
    body = script[script.index("$client = ") :].split("\n")
    release = _text(RELEASE)

    def norm(lines: list[str]) -> list[str]:
        return [ln.strip() for ln in lines if ln.strip()]

    starts = [m.start() for m in re.finditer(re.escape("$client = "), release)]
    assert len(starts) == 2  # build-windows (self-test of the app), package-windows (packages)
    for start in starts:
        end = release.index('Write-Host "Edge WebView2 runtime $pv"', start)
        inline = [*release[start:end].split("\n"), 'Write-Host "Edge WebView2 runtime $pv"']
        assert norm(inline) == norm(body)


def test_the_notarisation_key_ids_are_checked_for_their_format() -> None:
    steps = _steps(_job(_text(RELEASE), "build-macos"))
    check = next(s for s in steps if "Check the macOS signing secrets" in s.split("\n", 1)[0])
    assert "APPLE_API_ISSUER_ID is not a UUID" in check
    assert "APPLE_API_KEY_ID is not a 10-character key id" in check


def _run_body(step: str) -> str:
    m = re.search(r"^        run: \|\n((?:          .*\n?|\n)+)", step + "\n", re.MULTILINE)
    return m.group(1) if m else ""


def test_the_homebrew_job_runs_for_a_published_final_release_only() -> None:
    text = _text(RELEASE)
    job = _job(text, "homebrew")
    assert "needs: [check, release]" in job  # after the GitHub Release is published
    cond = re.search(r"^    if: (.*)$", job, re.MULTILINE)
    assert cond is not None
    assert "github.event_name == 'push'" in cond.group(1)  # never a dry run or a pull request
    assert "refs/tags/v" in cond.group(1)
    # no pre-release and no build metadata: the renderer accepts X.Y.Z only
    assert "!contains(needs.check.outputs.version, '-')" in cond.group(1)
    assert "!contains(needs.check.outputs.version, '+')" in cond.group(1)
    # off until the maintainer has set up the tap (a release before that stays green)
    assert "vars.HOMEBREW_TAP_ENABLED == 'true'" in cond.group(1)
    # its own environment, not the signing one, and no signing secret in it
    assert re.search(r"^    environment: homebrew-tap$", job, re.MULTILINE)
    assert "code-signing" not in job
    # the commit is Marcin's, with no trailer; a repeat for the same version commits nothing
    assert "2741347+mstaniszczak@users.noreply.github.com" in job
    assert "Co-Authored-By" not in job and "Claude" not in job
    assert 'commit -m "untitled3000 $VERSION"' in job
    assert "git diff --cached --quiet" in job
    # a new workflow file is not allowed: the job lives here
    assert "homebrew" not in {p.stem for p in WORKFLOWS.iterdir()}


def test_the_homebrew_token_is_read_in_two_places_and_never_in_a_script() -> None:
    job = _job(_text(RELEASE), "homebrew")
    steps = _steps(job)
    names = [s.split("\n", 1)[0] for s in steps]

    def index(part: str) -> int:
        return next(i for i, n in enumerate(names) if part in n)

    check, verify = index("Check the tap token"), index("The published dmg")
    audit, render = index("Style and audit"), index("Render the cask")
    commit = index("Commit and push")
    # the token: the check step's env and the tap checkout's `token:` only
    holders = [i for i, s in enumerate(steps) if "secrets.HOMEBREW_TAP_TOKEN" in s]
    checkout = [i for i in holders if i != check]
    assert check in holders and len(checkout) == 1
    assert "repository: ${{ env.TAP_REPOSITORY }}" in steps[checkout[0]]
    assert re.search(
        r"^          token: \$\{\{ secrets\.HOMEBREW_TAP_TOKEN \}\}$", steps[checkout[0]], re.M
    )
    assert re.search(
        r"^        env:\n          HOMEBREW_TAP_TOKEN: \$\{\{ secrets\.HOMEBREW_TAP_TOKEN \}\}$",
        steps[check],
        re.M,
    )
    # no expression inside any script: the values reach it as environment variables
    for step in steps:
        assert "${{" not in _run_body(step), step.split("\n", 1)[0]
    # order: the missing token is named first; verify, render, audit, then the tap, then the push
    assert check == 1 and "::error::" in steps[check]
    assert "HOMEBREW_TAP_TOKEN" in steps[check] and "homebrew-tap" in steps[check]
    assert check < verify < render < audit < checkout[0] < commit
    # the tap checkout is followed by the commit step and nothing else
    assert checkout[0] + 1 == commit and commit == len(steps) - 1
    # style and audit run on the file that is pushed
    assert "brew style" in steps[audit] and "brew audit --cask --strict" in steps[audit]
    # the checksum is compared with the release's list and the file is verified (provenance)
    assert "SHA256SUMS.txt" in steps[verify] and "shasum -a 256" in steps[verify]
    assert "gh attestation verify" in steps[verify] and '--repo "$GH_REPO"' in steps[verify]
    # an older run re-run later does not take the tap back
    assert "not going back" in steps[commit] and "::notice::" in steps[commit]


def test_the_opt_in_cask_check_is_a_dry_run_without_secrets() -> None:
    text = _text(RELEASE)
    inputs = text[text.index("  workflow_dispatch:") : text.index("\npermissions:")]
    m = re.search(r"      homebrew_check:\n((?:        .*\n)+)", inputs)
    assert m is not None and "default: false" in m.group(1) and "type: boolean" in m.group(1)
    job = _job(text, "homebrew-check")
    assert "if: github.event_name == 'workflow_dispatch' && inputs.homebrew_check" in job
    assert "secrets." not in job and "environment:" not in job and "needs:" not in job
    assert (
        "brew style" in job
        and "brew audit --cask --strict" in job
        and "--online" not in job.replace("no --online", "")
    )
    assert "repository:" not in job  # no tap checkout
