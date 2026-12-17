"""Hand the SimplySign one-time code to a release run (docs/dev/packaging.md → Code signing).

    uv run python tools/sign_code.py              # the newest running Release run
    uv run python tools/sign_code.py --run 123    # that run

The Windows packages of a release are signed in the job *Windows x64 (sign, zip,
installer)* of ``release.yml``, which runs in the GitHub environment ``code-signing``. This
helper, run by the maintainer on his own machine with his own ``gh`` login:

1. finds the run (waits for one to start, so it can be started right after the tag push);
2. offers to approve the run's pending ``code-signing`` deployment (or approve it on the
   run's page);
3. waits until the step *Log in to SimplySign* runs and the runner has had time to open the
   login dialog;
4. asks for the current code of the SimplySign phone app and writes it, as
   ``<run id>.<n>:<code>``, to the environment variable ``SIGN_CODE``, which the runner
   reads (``packaging/windows/simplysign.ps1``);
5. watches the step: done when it succeeds; asks for a new code when no login happened (the
   runner ignores a code older than 15 s by GitHub's clock — it may have expired — and logs
   in at most twice, so the Certum account is never locked);
6. deletes ``SIGN_CODE`` at the end, whatever happened.

A transient GitHub failure (5xx, network) is retried with a bounded backoff: a read is simply
repeated; after a failed approval the helper first looks whether it went through; a code is
re-sent only while it is young, otherwise a new one is asked for. A 4xx stops at once.

The code is valid about 30 s and only once: type it when the phone shows at least 20 s
left. Nothing else is stored; the TOTP seed never leaves the phone.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import re
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

REPOSITORY = "mstaniszczak/untitled3000"
WORKFLOW = "release.yml"
ENVIRONMENT = "code-signing"
VARIABLE = "SIGN_CODE"
JOB = "Windows x64 (sign, zip, installer)"
STEP_PREFIX = "Log in to SimplySign"
ACTIVE = frozenset({"queued", "in_progress", "waiting", "pending", "requested"})
# the runner starts SimplySign Desktop and clears its prompts before it reads the code
DIALOG_SECONDS = 35
# how long one code may take to turn into a finished step (the runner polls every 2 s,
# then waits up to 60 s for the certificate)
LOGIN_SECONDS = 75
MAX_CODES = 6


# transient failures (GitHub 5xx, network) are retried after these pauses (seconds)
BACKOFF = (2.0, 5.0, 10.0, 20.0)
# a code older than this is never sent again; ask for a new one instead. It is valid about
# 30 s and is typed with at least 20 s left, the runner needs a few seconds to use it, and a
# code that expired on the way costs one of the runner's two logins
CODE_MAX_AGE = 10.0
_TRANSIENT = re.compile(
    r"HTTP 5\d\d|bad gateway|service unavailable|gateway time-?out|timed? ?out"
    r"|connection (?:reset|refused|closed)|error connecting|no such host|dial tcp|\bEOF\b"
    r"|temporary failure|network is unreachable|TLS handshake",
    re.IGNORECASE,
)


class GhError(RuntimeError):
    """A ``gh`` command failed. ``transient``: a GitHub 5xx or a network failure (worth a
    retry); a 4xx or anything unrecognised is final."""

    def __init__(self, message: str, *, transient: bool = False) -> None:
        super().__init__(message)
        self.transient = transient


def is_transient(stderr: str) -> bool:
    """Does ``gh``'s error text look like a 5xx or a network failure (and not a 4xx)?"""
    if re.search(r"HTTP 4\d\d", stderr):
        return False
    return bool(_TRANSIENT.search(stderr))


Gh = Callable[[Sequence[str]], str]


def run_gh(args: Sequence[str]) -> str:
    """Run ``gh`` with *args*; its stdout, or :class:`GhError`."""
    done = subprocess.run(
        ["gh", *args], capture_output=True, text=True, encoding="utf-8", check=False
    )
    if done.returncode != 0:
        raise GhError(
            f"gh {' '.join(args[:3])} …: {done.stderr.strip() or done.returncode}",
            transient=is_transient(done.stderr),
        )
    return done.stdout


def api(gh: Gh, path: str, *fields: str, method: str = "GET") -> Any:
    out = gh(["api", "-X", method, path, *fields])
    return json.loads(out) if out.strip() else None


@dataclass(frozen=True)
class Step:
    status: str  # queued / in_progress / completed
    conclusion: str | None  # success / failure / skipped / cancelled / …


def valid_code(text: str) -> str | None:
    """The code typed by the user (6-8 digits, spaces allowed) or ``None``."""
    code = re.sub(r"\s+", "", text)
    return code if re.fullmatch(r"\d{6,8}", code) else None


def mailbox_value(run_id: int, sequence: int, code: str) -> str:
    """``SIGN_CODE``'s value: the runner takes only its own run and a newer sequence."""
    return f"{run_id}.{sequence}:{code}"


def pick_run(runs: Sequence[dict[str, Any]]) -> dict[str, Any] | None:
    """The newest run that has not finished (the API lists the newest first)."""
    active = [r for r in runs if r.get("status") in ACTIVE]
    return max(active, key=lambda r: r.get("created_at", ""), default=None)


def signing_step(jobs: Sequence[dict[str, Any]]) -> Step | None:
    """The state of the login step of the signing job, ``None`` while it does not exist."""
    for job in jobs:
        if job.get("name") != JOB:
            continue
        for step in job.get("steps") or []:
            if str(step.get("name", "")).startswith(STEP_PREFIX):
                return Step(str(step.get("status")), step.get("conclusion"))
        if job.get("status") == "completed":
            # the job ended before the step (a failed earlier step, or no signing at all)
            return Step("completed", job.get("conclusion") or "skipped")
    return None


def run_summary(run: dict[str, Any]) -> list[str]:
    """What identifies a run before it is approved: event, ref, commit, who started it."""
    actor = (run.get("triggering_actor") or run.get("actor") or {}).get("login", "?")
    return [
        f"Release run {run.get('id')}: {run.get('display_title', '')}",
        f"  event {run.get('event', '?')}, ref {run.get('head_branch', '?')},"
        f" commit {str(run.get('head_sha', '?'))[:12]}, started by {actor}",
        f"  {run.get('html_url', '')}",
    ]


def pending_signing(pending: Sequence[dict[str, Any]]) -> dict[str, Any] | None:
    """The pending deployment of the signing environment, if the run waits for one."""
    for item in pending:
        env = item.get("environment") or {}
        if env.get("name") == ENVIRONMENT:
            return item
    return None


class Helper:
    def __init__(
        self,
        gh: Gh,
        repo: str,
        *,
        ask: Callable[[str], str] = input,
        say: Callable[[str], None] = print,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.gh = gh
        self.repo = repo
        self.ask = ask
        self.say = say
        self.sleep = sleep
        self.clock = clock
        self.declined = False

    def call(self, args: Sequence[str]) -> str:
        """``gh`` with *args*; a transient failure is repeated after :data:`BACKOFF` pauses
        (for reads and idempotent writes only), a final one raises at once."""
        for pause in (*BACKOFF, None):
            try:
                return self.gh(args)
            except GhError as exc:
                if not exc.transient or pause is None:
                    raise
                self.say(f"GitHub hiccup ({exc}); retrying in {pause:g} s…")
                self.sleep(pause)
        raise AssertionError("unreachable")

    def find_run(self, run_id: int | None, wait_s: float) -> int:
        if run_id is not None:
            return run_id
        deadline = self.clock() + wait_s
        told = False
        while True:
            runs = api(
                self.call, f"repos/{self.repo}/actions/workflows/{WORKFLOW}/runs?per_page=10"
            )
            run = pick_run(runs.get("workflow_runs", []) if runs else [])
            if run is not None:
                self.describe(run)
                return int(run["id"])
            if self.clock() >= deadline:
                raise SystemExit("no running Release run")
            if not told:
                self.say("No running Release run yet: waiting for one (Ctrl+C to stop)…")
                told = True
            self.sleep(10)

    def describe(self, run: dict[str, Any]) -> None:
        """Show whose run this is: approve only a run you started yourself."""
        for line in run_summary(run):
            self.say(line)
        actor = (run.get("triggering_actor") or run.get("actor") or {}).get("login", "")
        me = str(api(self.call, "user").get("login", ""))
        if actor and me and actor != me:
            self.say(f"WARNING: this run was started by {actor}, not by you ({me}).")

    def step(self, run_id: int) -> Step | None:
        jobs = api(self.call, f"repos/{self.repo}/actions/runs/{run_id}/jobs?per_page=50")
        return signing_step(jobs.get("jobs", []) if jobs else [])

    def approve_if_pending(self, run_id: int) -> None:
        pending = (
            api(self.call, f"repos/{self.repo}/actions/runs/{run_id}/pending_deployments") or []
        )
        item = pending_signing(pending)
        if item is None:
            return
        if not item.get("current_user_can_approve", False):
            self.say(
                f"The run waits for an approval of '{ENVIRONMENT}' that this gh login cannot give."
            )
            return
        if self.declined:
            return
        answer = self.ask(
            f"Approve the '{ENVIRONMENT}' deployment of run {run_id} (signing starts)? [y/N] "
        )
        if answer.strip().lower() not in {"y", "yes"}:
            self.declined = True
            self.say("Not approved here: approve it on the run's page, the helper keeps waiting.")
            return
        self.approve(run_id, item)

    def approve(self, run_id: int, item: dict[str, Any]) -> None:
        """POST the approval. A write is never blindly repeated: after a transient failure
        look at the pending deployments first (a 502 may come after GitHub took it)."""
        path = f"repos/{self.repo}/actions/runs/{run_id}/pending_deployments"
        for pause in (*BACKOFF, None):
            try:
                api(
                    self.gh,
                    path,
                    "-F",
                    f"environment_ids[]={item['environment']['id']}",
                    "-f",
                    "state=approved",
                    "-f",
                    "comment=Signing approved (tools/sign_code.py)",
                    method="POST",
                )
                break
            except GhError as exc:
                if not exc.transient or pause is None:
                    raise
                self.say(f"GitHub hiccup ({exc}); checking whether the approval went through…")
                self.sleep(pause)
                if pending_signing(api(self.call, path) or []) is None:
                    break  # no longer pending: it went through
        self.say("Approved.")

    def wait_for_login_step(self, run_id: int) -> bool:
        """Wait until the login step runs; ``False`` when the job ended without it."""
        last = None
        while True:
            self.approve_if_pending(run_id)
            state = self.step(run_id)
            if state is not None and state.status == "completed":
                self.say(
                    f"The signing job ended before the login ({state.conclusion}):"
                    " see the run's page."
                )
                return False
            if state is not None and state.status == "in_progress":
                return True
            shown = state.status if state else "not started"
            if shown != last:
                self.say(f"Waiting for the step '{STEP_PREFIX}' ({shown})…")
                last = shown
            self.sleep(5)

    def send(self, run_id: int, sequence: int, code: str, typed_at: float) -> bool:
        """Write ``SIGN_CODE``, repeating it after a transient failure while the code is
        young (:data:`CODE_MAX_AGE`). ``False``: it got too old, ask for a new one."""
        for pause in (*BACKOFF, None):
            try:
                self.put(run_id, sequence, code)
                return True
            except GhError as exc:
                if not exc.transient or pause is None:
                    raise
                if self.clock() + pause - typed_at > CODE_MAX_AGE:
                    self.say(f"GitHub hiccup ({exc}); the code is too old to send now.")
                    return False
                self.say(f"GitHub hiccup ({exc}); retrying in {pause:g} s…")
                self.sleep(pause)
        return False

    def put(self, run_id: int, sequence: int, code: str) -> None:
        self.gh(
            [
                "variable",
                "set",
                VARIABLE,
                "--env",
                ENVIRONMENT,
                "--repo",
                self.repo,
                "--body",
                mailbox_value(run_id, sequence, code),
            ]
        )

    def delete(self) -> None:
        # not there is fine (never sent, or already gone)
        with contextlib.suppress(GhError):
            self.call(["variable", "delete", VARIABLE, "--env", ENVIRONMENT, "--repo", self.repo])

    def run(self, run_id: int | None, wait_s: float) -> int:
        if run_id is not None:
            self.describe(api(self.call, f"repos/{self.repo}/actions/runs/{run_id}"))
        run_id = self.find_run(run_id, wait_s)
        try:
            if not self.wait_for_login_step(run_id):
                return 1
            self.say(f"The runner is opening SimplySign Desktop ({DIALOG_SECONDS} s)…")
            self.sleep(DIALOG_SECONDS)
            for sequence in range(1, MAX_CODES + 1):
                code = None
                while code is None:
                    typed = self.ask(
                        "SimplySign code (when the phone shows at least 20 s left; empty = stop): "
                    )
                    if not typed.strip():
                        self.say(
                            "Stopped: the run fails at the login step"
                            " when no code comes (about 20 min)."
                        )
                        return 1
                    code = valid_code(typed)
                    if code is None:
                        self.say("A code is 6-8 digits.")
                if not self.send(run_id, sequence, code, self.clock()):
                    self.say("The code was not sent: send a fresh one.")
                    continue
                self.say("Code sent; waiting for the login…")
                deadline = self.clock() + LOGIN_SECONDS
                while self.clock() < deadline:
                    self.sleep(3)
                    state = self.step(run_id)
                    if state is not None and state.status == "completed":
                        if state.conclusion == "success":
                            self.say("Logged in: the runner is signing. Watch the run to the end.")
                            return 0
                        self.say(
                            f"The login step ended: {state.conclusion}."
                            " See the run's log; nothing more is sent."
                        )
                        return 1
                self.say(
                    "No session yet (the code was too old, or SimplySign refused it):"
                    " send a fresh one."
                )
            self.say("Too many codes: stopping.")
            return 1
        finally:
            self.delete()


def main(argv: list[str] | None = None, *, gh: Gh = run_gh) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    ap.add_argument(
        "--run", type=int, default=None, help="the Release run id (default: the newest running one)"
    )
    ap.add_argument("--repo", default=REPOSITORY, help=f"owner/name (default {REPOSITORY})")
    ap.add_argument(
        "--wait", type=float, default=1800, help="seconds to wait for a run to start (default 1800)"
    )
    args = ap.parse_args(argv)
    try:
        return Helper(gh, args.repo).run(args.run, args.wait)
    except GhError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\ninterrupted", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
