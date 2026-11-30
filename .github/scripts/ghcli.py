"""Runs `gh` for the workflow scripts: retries transient GitHub failures and decides how a step ends after one.

Transient: GitHub's own momentary trouble, i.e. HTTP 5xx, 429, a rate limit, a failed connection or a
timeout. Every other failure (a 404, a 422, a refused permission, a bug) is permanent and keeps
failing the step. A transient failure is retried with RETRY_DELAYS; a call that is not idempotent
(an issue, a comment) passes `done`, a check whether the failed attempt took effect after all, and
is repeated only when it did not. After one call gave up, later calls try once only, so an outage
costs at most one round of waits.

A step whose only failures were transient give-ups ends green with a `::warning` annotation titled
GIVE_UP_TITLE, but only in a scheduled run and only while the two previous completed scheduled runs
of the same workflow on main were not both bad (failed, or green with such an annotation); the third
bad run in a row fails red, so a long outage still notifies the maintainers. Any other run (an issue
event, a manual run) keeps failing red. Needs actions: read and checks: read to look at earlier runs.
"""

import json
import os
import re
import subprocess
import sys
import time

RETRY_DELAYS = (2, 5, 10)
# A hung `gh` must not run into the job timeout.
TIMEOUT = 300
GIVE_UP_TITLE = "transient-giveup"
_TRANSIENT = re.compile(
    r"HTTP 5\d\d|HTTP 429|rate limit|submitted too quickly|"
    r"error connecting to|dial tcp|i/o timeout|connection reset|connection refused|broken pipe|"
    r"TLS handshake timeout|no such host|unexpected EOF|Client\.Timeout|timeout awaiting|"
    r"context deadline exceeded|server misbehaving|temporary failure in name resolution|"
    r"Something went wrong while executing your query",
    re.IGNORECASE,
)


class Transient(subprocess.CalledProcessError):
    """A `gh` call that still failed transiently after its retries."""


class _State:
    def __init__(self):
        self.gave_up = False
        # One entry per failure the script counted: (transient, cause).
        self.failures = []


_state = _State()


def reset():
    global _state
    _state = _State()


def is_transient(stderr):
    return bool(_TRANSIENT.search(stderr or ""))


def _report(args, result):
    sys.stderr.write("gh %s failed (exit %s): %s\n" % (" ".join(args[1:3]), result.returncode, (result.stderr or "").strip()[-2000:]))


def _once(args):
    try:
        return subprocess.run(args, capture_output=True, text=True, timeout=TIMEOUT)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(args, 124, "", "gh timed out: i/o timeout after %ds" % TIMEOUT)


def run(args, check=True, done=None):
    """subprocess.run(args) for a `gh` command, retried while it fails transiently.

    done: for a call that is not idempotent, done() says whether a failed attempt took effect anyway;
    it is asked before every repetition, which happens only when it answers False (an error there
    stops the retries). With check, a failure raises Transient or CalledProcessError.
    """
    delays = () if _state.gave_up else RETRY_DELAYS
    for delay in (*delays, None):
        result = _once(args)
        if result.returncode == 0:
            return result
        _report(args, result)
        if not is_transient(result.stderr) or delay is None:
            break
        time.sleep(delay)
        if done is not None:
            try:
                finished = done()
            except Exception as e:
                sys.stderr.write("could not check whether the call went through, not repeating it: %s\n" % e)
                break
            if finished:
                return subprocess.CompletedProcess(args, 0, "", "")
    transient = is_transient(result.stderr)
    if transient:
        _state.gave_up = True
    if check:
        raise (Transient if transient else subprocess.CalledProcessError)(result.returncode, args, result.stdout, result.stderr)
    return result


def error(result, message):
    """The exception for a failed check=False call: Transient when its cause was, else RuntimeError(message)."""
    if is_transient(result.stderr):
        return Transient(result.returncode, result.args, result.stdout, result.stderr)
    return RuntimeError(message)


def note(e):
    """Counts a failure of the script; it is transient only when it came from a `gh` call that gave up."""
    _state.failures.append((isinstance(e, Transient), str(e) if not isinstance(e, Transient) else (e.stderr or "").strip()[-500:] or str(e)))


def _escape(text):
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def _workflow_file():
    ref = os.environ.get("GITHUB_WORKFLOW_REF", "")
    match = re.search(r"/\.github/workflows/([^/@]+)@", ref)
    return match.group(1) if match else "scan.yml"


def _api_lines(path, jq):
    out = run(["gh", "api", "--paginate", path, "--jq", jq]).stdout
    return [line for line in out.splitlines() if line.strip()]


def gave_up_in(repo, run_id):
    """Whether a run carries the GIVE_UP_TITLE annotation (a green run that hid a transient give-up)."""
    for check_run in _api_lines("repos/%s/actions/runs/%s/jobs?per_page=100" % (repo, run_id), ".jobs[].check_run_url | split(\"/\") | last"):
        if GIVE_UP_TITLE in _api_lines("repos/%s/check-runs/%s/annotations?per_page=100" % (repo, check_run), ".[].title"):
            return True
    return False


def previous_runs(repo):
    """The two latest completed scheduled runs of this workflow on main before this one, newest first.

    Cancelled and skipped runs did not get to scan, so they are left out.
    """
    runs = json.loads(run(["gh", "run", "list", "--repo", repo, "--workflow", _workflow_file(), "--branch", "main", "--event", "schedule", "--limit", "20", "--json", "databaseId,status,conclusion"]).stdout)
    current = os.environ.get("GITHUB_RUN_ID", "")
    return [r for r in runs if str(r.get("databaseId")) != current and r.get("status") == "completed" and r.get("conclusion") not in ("cancelled", "skipped")][:2]


def outage_continues(repo):
    """True when the two previous scheduled runs were both bad: this give-up is the third in a row."""
    previous = previous_runs(repo)
    if len(previous) < 2:
        return False
    return all(r.get("conclusion") != "success" or gave_up_in(repo, r["databaseId"]) for r in previous)


def transient_exit():
    """Exit code of a step whose only failures were transient give-ups (see the module docstring)."""
    cause = "; ".join(c for _, c in _state.failures)[:1500]
    if os.environ.get("GITHUB_EVENT_NAME") != "schedule":
        print("::error::GitHub failed transiently: " + _escape(cause))
        return 1
    try:
        repeated = outage_continues(os.environ["GITHUB_REPOSITORY"])
    except Exception as e:
        print("::error::GitHub failed transiently and the earlier runs could not be checked (%s): %s" % (_escape(str(e)), _escape(cause)))
        return 1
    if repeated:
        print("::error::GitHub failed transiently for the third scheduled run in a row: " + _escape(cause))
        return 1
    print("::warning title=%s::GitHub failed transiently, the next run retries: %s" % (GIVE_UP_TITLE, _escape(cause)))
    return 0


def exit_code(failed=0):
    """0 without failures, 1 with a permanent one (or failures the script did not note), else transient_exit()."""
    failures = _state.failures
    if not failed and not failures:
        return 0
    if not failures or not all(transient for transient, _ in failures):
        return 1
    return transient_exit()
