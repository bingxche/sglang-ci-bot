"""The CI ledger: every failed job of the monitored workflows, the tests each one failed (read
from its log by ``job_results.py``, never from an agent's text), and those tests grouped into
problems with their fix PR. It runs in shadow next to the CI monitor; nothing reads it yet
except ``ledger_compare.py``, which checks it against the daily issue.

State lives on the ``ledger`` branch of the bot repo (design rule R8), as JSON:

- ``jobs/<YYYY-MM-DD>.json``: the failed jobs that finished that UTC day, keyed by job id;
- ``problems.json``: incidents (one per failing test, or per job-level failure) and problems
  (groups of incidents with one cause), with their fix PR.

Each tick reads the runs of the last ``LOOKBACK_HOURS`` and adds the failed jobs it has not
recorded; a job is final once recorded, so a re-run of the tick changes nothing.
"""

import argparse
import base64
import hashlib
import json
import logging
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

from autofix_ci import classify_infra, parse_job_name
from autofix_ci import same_file
from job_results import MONO_CHECK, PARSER_VERSION, job_exception, job_exception_at, parse_job_log, repo_path
from monitor_ci import MONITORED_WORKFLOWS, PER_PR_WORKFLOWS, workflow_branch_filter, workflow_event_filter
from utils import (
    GH_RETRY_DELAYS,
    GH_RETRY_STATUSES,
    GH_TIMEOUT,
    download_job_logs,
    gh_get,
    gh_headers,
    is_gate_job,
    is_runner_lost,
    workflow_repo,
)

log = logging.getLogger("ledger")

LEDGER_BRANCH = "ledger"
# Runs created this long ago can still have jobs finishing now: MI35x jobs queue for a day, and
# a failed job can be re-run for days after its run (its new attempt then fails again). Listing
# runs is cheap; only those updated since the window opened have their jobs read.
LOOKBACK_HOURS = 14 * 24
# How long a write that GitHub keeps refusing with a conflict or a server error is tried for.
PUT_SECS = 300
# The runs API returns at most 1,000 runs for a filtered query; a window that reaches it is split.
RUNS_API_CAP = 1000
FAILED = ("failure", "timed_out", "cancelled")
# Incidents not seen for this long leave problems.json (their jobs stay in jobs/).
KEEP_DAYS = 45
# An error that says nothing about the cause does not join two tests into one problem.
_GENERIC_ERROR_RE = re.compile(
    r"^(?:AssertionError(?::\s*(?:assert (?:False|True|0|1)|None|))?|✗ .*|FAILED: .*|.*returned exit code \d+"
    r"|(?:\w+\.)*(?:KeyboardInterrupt|SystemExit|TimeoutError|CancelledError)(?::.*)?"
    r"|step '.*' timed out.*|the job (?:timed out|was cancelled).*|the process was killed.*"
    r"|(?:subprocess\.)?CalledProcessError: Command .*|Fatal Python error: .*"
    # A server that did not come up or exited, or one of its processes that died, whatever its
    # exit code (1 is any exception at start): the cause is in its log, not in this line.
    r"|Exception: retry\(\) exceed maximum number of retries\.?|(?:\w+\.)*\w*(?:Error|Exception): Server\b.*\bexited\b.*"
    r"|(?:\w+\.)*\w*(?:Error|Exception): (?:Scheduler worker|Disaggregation router|Offline request broker) exited\b.*"
    # An sgl-amd-mono check that needed the model's server, which did not start: the cause is the
    # check that started it.
    r"|(?:[\w.-]+(?: [\w.-]+)*: )*(?:the )?server did not start\.?(?: · .*)?|)$")
# A job-level failure's exception that says what happened, not why (an OOM, a time-out, a lost
# connection, a HIP, CUDA or RCCL runtime error, a crash or signal, a full disk, a server that did
# not start): many causes end that way, so it joins no other job's failure.
# Matched outside quoted names (a module, an attribute: the cause, whatever it says). An exception
# with no message says nothing either.
_JOB_APART_RE = re.compile(r"out of memory|\bOOM|OutOfMemory|MemoryError|allocat|memory capacity|\btimed?[ -]?out\b"
                           r"|deadline exceeded|connect|\bnetwork|unreachable|BrokenPipe|Max retries"
                           r"|HTTPError|(?-i:\bHIP\b)|\bhip\w+|HSA_STATUS|\bCUDA\b|memory access|[NR]CCL|Segmentation fault"
                           r"|core dump|(?-i:\bSIG[A-Z]+\b)|\bAborted\b|\bKilled\b|unexpectedly|\bdead\b|\bterminated|EOFError"
                           r"|Initialization failed|messages above|No space left|quota|did not start|start(?:up)? failed"
                           r"|failed to start|AssertionError|^[\w.]+:?\s*$", re.I)
# Jobs that list other jobs' failures again (sgl-amd-mono's `report`, which fails whenever another
# job of its run did): no failure of their own then. One that is the only failed job of its run
# failed for itself (the PR test's CODEOWNERS rule) and is an incident.
AGGREGATOR_JOBS = {"sgl-project/sgl-amd-mono/nightly-amd.yml": ("report",),
                   "sgl-project/sgl-amd-mono/pr-test-amd.yml": ("report",)}
# Jobs that only check that a run may go on (sgl-amd-mono's PR-test `gate`, which fails by design
# on a PR without `run-ci`): recorded, but never a failure.
NOT_FAILURES = {"sgl-project/sgl-amd-mono/pr-test-amd.yml": ("gate",)}
# Values that change from run to run; quoted names (a module, an attribute) are the cause and stay.
# A path is volatile only when absolute (``/opt/venv/…/``); a relative one (a plugin file) names the cause.
_VOLATILE_RE = re.compile(r"0x[0-9a-fA-F]+|\b\d+\.\d+\b|\b\d{3,}\b|(?<![\w.-])(?:/[\w.-]+)+/|\bline \d+")


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------

class LocalStore:
    """The ledger in a directory, for backfills and tests."""

    def __init__(self, root: str | Path):
        self.root = Path(root)

    def get(self, path: str) -> tuple[dict | None, str | None]:
        f = self.root / path
        return (json.loads(f.read_text(encoding="utf-8")), None) if f.exists() else (None, None)

    def put(self, path: str, data: dict, version: str | None, message: str) -> str:
        f = self.root / path
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps(data, indent=1, sort_keys=True), encoding="utf-8")
        return ""


class GitHubStore:
    """The ledger on a branch of the bot repo, through the contents API. A read takes the file's
    content and blob sha from one commit of the branch; a write names that blob, so a concurrent
    writer makes it fail instead of losing an update."""

    def __init__(self, token: str, repo: str, branch: str = LEDGER_BRANCH):
        self.token, self.repo, self.branch = token, repo, branch
        self.base = f"https://api.github.com/repos/{repo}"

    def _head(self) -> str:
        resp = gh_get(f"{self.base}/git/ref/heads/{self.branch}", headers=gh_headers(self.token))
        resp.raise_for_status()
        return resp.json()["object"]["sha"]

    def get(self, path: str) -> tuple[dict | None, str | None]:
        head = self._head()
        # The object media type gives the blob sha for files up to 100 MB (content left out over
        # 1 MB); the raw one gives the content. Both at the same commit, so they match.
        meta = gh_get(f"{self.base}/contents/{path}", params={"ref": head},
                      headers={**gh_headers(self.token), "Accept": "application/vnd.github.object+json"})
        if meta.status_code == 404:
            return None, None
        meta.raise_for_status()
        raw = gh_get(f"{self.base}/contents/{path}", params={"ref": head},
                     headers={**gh_headers(self.token), "Accept": "application/vnd.github.raw+json"})
        raw.raise_for_status()
        return json.loads(raw.text), meta.json()["sha"]

    def _blob(self, path: str, read_secs: float = GH_TIMEOUT[1]) -> str | None:
        """The file's blob sha on the branch now (None when there is no such file). One request:
        ``put()``, which asks, retries."""
        meta = requests.get(f"{self.base}/contents/{path}", params={"ref": self.branch}, timeout=(GH_TIMEOUT[0], read_secs),
                            headers={**gh_headers(self.token), "Accept": "application/vnd.github.object+json"})
        if meta.status_code == 404:
            return None
        meta.raise_for_status()
        return meta.json()["sha"]

    def put(self, path: str, data: dict, version: str | None, message: str) -> str:
        """Write *data*, replacing blob *version* (None: the file must not exist yet). Returns
        the new blob's sha, for the next write. A write refused as a conflict (another file's commit
        moved the branch meanwhile; 422 for a new file), answered with a server error or not at all
        may have been made all the same, or go through when sent again: it is sent again, after
        ``GH_RETRY_DELAYS`` and within ``PUT_SECS``, until the file is seen to hold this content.
        Once it is seen to hold another writer's, the write fails as a conflict (409), which the
        callers that merge read again."""
        raw = json.dumps(data, indent=1, sort_keys=True).encode()
        body = {"message": message, "branch": self.branch, "content": base64.b64encode(raw).decode()}
        if version:
            body["sha"] = version
        mine = hashlib.sha1(b"blob %d\0" % len(raw) + raw).hexdigest()  # the sha git gives this content
        again = {409, *GH_RETRY_STATUSES} | ({422} if version is None else set())
        deadline, unknown = time.monotonic() + PUT_SECS, object()

        def left() -> float:  # each request waits at most what is left of PUT_SECS
            return max(5.0, min(GH_TIMEOUT[1], deadline - time.monotonic()))
        for delay in (*GH_RETRY_DELAYS, None):
            try:
                resp, failed = requests.put(f"{self.base}/contents/{path}", headers=gh_headers(self.token),
                                            json=body, timeout=(GH_TIMEOUT[0], left())), None
            except requests.RequestException as e:
                resp, failed = None, e
            if resp is not None and resp.status_code not in again:
                break
            try:
                current = self._blob(path, left())
            except requests.RequestException:
                current = unknown  # neither the write done nor another writer's
            if current == mine:
                return mine
            if current is not unknown and current != version:
                resp = requests.Response()
                resp.status_code, resp.reason, resp.url = 409, "Conflict", f"{self.base}/contents/{path}"
                raise requests.HTTPError(f"409 Conflict: another writer changed {path}", response=resp)
            if delay is None or time.monotonic() + delay > deadline:
                break  # a GitHub that keeps failing fails the tick within PUT_SECS
            log.warning("writing %s: %s, and the file does not hold it; again in %d s", path,
                        resp.status_code if resp is not None else type(failed).__name__, delay)
            time.sleep(delay)
        if resp is None:
            raise failed
        resp.raise_for_status()
        return resp.json()["content"]["sha"]

    def ensure_branch(self, readme: str = "State of `scripts/ledger.py`. Written by code only.\n") -> None:
        """Create the branch the first time: one commit with *readme* as its README, on no parent,
        so the branch carries no code or workflows."""
        resp = gh_get(f"{self.base}/git/ref/heads/{self.branch}", headers=gh_headers(self.token))
        if resp.status_code == 200:
            return
        if resp.status_code != 404:
            resp.raise_for_status()
        h = gh_headers(self.token)
        tree = requests.post(f"{self.base}/git/trees", headers=h, timeout=GH_TIMEOUT,
                             json={"tree": [{"path": "README.md", "mode": "100644", "type": "blob",
                                             "content": readme}]})
        tree.raise_for_status()
        commit = requests.post(f"{self.base}/git/commits", headers=h, timeout=GH_TIMEOUT,
                               json={"message": f"{self.branch}: start", "tree": tree.json()["sha"], "parents": []})
        commit.raise_for_status()
        requests.post(f"{self.base}/git/refs", headers=h, timeout=GH_TIMEOUT,
                      json={"ref": f"refs/heads/{self.branch}", "sha": commit.json()["sha"]}).raise_for_status()


# ---------------------------------------------------------------------------
# Collecting failed jobs
# ---------------------------------------------------------------------------

def list_runs(token: str, workflow: str, since: datetime, until: datetime) -> list[dict]:
    """The monitored runs of *workflow* created in [since, until], with the monitor's event and
    branch filters. A window holding more runs than the API returns is read in halves."""
    runs = _list_runs(token, workflow, since, until)
    if len(runs) < RUNS_API_CAP:
        return runs
    if until - since < timedelta(minutes=10):
        log.warning("%s: %d runs created in %s..%s, the API's limit; some are not read", workflow, len(runs), since, until)
        return runs
    mid = since + (until - since) / 2
    # The halves meet at *mid*, which both include; a run created then is read twice.
    both = list_runs(token, workflow, since, mid) + list_runs(token, workflow, mid, until)
    return list({r["id"]: r for r in both}.values())


def _list_runs(token: str, workflow: str, since: datetime, until: datetime) -> list[dict]:
    repo, file = workflow_repo(workflow)
    params = {"per_page": 100, "created": f"{since:%Y-%m-%dT%H:%M:%SZ}..{until:%Y-%m-%dT%H:%M:%SZ}"}
    if event := workflow_event_filter(workflow):
        params["event"] = event
    if branch := workflow_branch_filter(workflow, "main"):
        params["branch"] = branch
    runs, page = [], 1
    while True:
        resp = gh_get(f"https://api.github.com/repos/{repo}/actions/workflows/{file}/runs",
                      headers=gh_headers(token), params={**params, "page": page})
        resp.raise_for_status()
        batch = resp.json().get("workflow_runs", [])
        runs += batch
        if len(batch) < 100 or len(runs) >= RUNS_API_CAP:
            return runs
        page += 1


def run_jobs(token: str, repo: str, run_id: int) -> list[dict]:
    """Every job of every attempt of a run: a job that failed and passed on a re-run attempt
    still failed once."""
    jobs, page = [], 1
    while True:
        resp = gh_get(f"https://api.github.com/repos/{repo}/actions/runs/{run_id}/jobs",
                      headers=gh_headers(token), params={"filter": "all", "per_page": 100, "page": page})
        resp.raise_for_status()
        batch = resp.json().get("jobs", [])
        jobs += batch
        if len(batch) < 100:
            return jobs
        page += 1


def run_job(token: str, repo: str, job_id: int) -> dict:
    resp = gh_get(f"https://api.github.com/repos/{repo}/actions/jobs/{job_id}", headers=gh_headers(token))
    resp.raise_for_status()
    return resp.json()


def run_pr(run: dict, workflow: str) -> int:
    """The PR a run tests: 0 for main; minus the run's id for a PR whose number the run does not
    give, so two such PRs never share a scope. A per-PR workflow (sgl-amd-mono's PR test, started
    by a label or by hand) names its PR at the end of the run's name (``PR Test (AMD) #266``);
    its log names it too (``CI_PR``), which ``record_job()`` prefers. Another workflow tests a PR
    only in a pull_request(_target) run, whose ``pull_requests`` holds it: GitHub also lists PRs
    on scheduled runs of main, and a PR's title can name other PRs."""
    if workflow in PER_PR_WORKFLOWS:
        m = re.search(r"#(\d+)\s*$", run.get("display_title") or "")
        return int(m.group(1)) if m else -run["id"]
    if not (run.get("event") or "").startswith("pull_request"):
        return 0
    prs = run.get("pull_requests") or []
    return prs[0]["number"] if prs else -run["id"]


def job_error(job: dict, result: dict | None) -> dict:
    """Why a job failed when its log names no failed test."""
    failed_steps = [s["name"] for s in job.get("steps") or [] if s.get("conclusion") in FAILED]
    if job.get("conclusion") == "cancelled":
        kind = "cancelled"
    elif is_runner_lost(job):
        kind = "runner-lost"
    elif job.get("conclusion") == "timed_out":
        kind = "timed-out"
    else:
        kind = "step-failed"
    return {"kind": kind, "steps": failed_steps}


LOG_UNAVAILABLE = "[Failed to fetch logs"  # what utils.download_job_logs returns on an HTTP error
# A log GitHub still answers with 404 or 410 this long after its job ended is gone, not late.
LOG_GONE_HOURS = 6
UNREAD = object()  # a run's cancels not read yet (superseded())
# The annotations on a PR test's job when a newer push to the PR cancelled its run (GitHub, for a
# newer run of its concurrency group) or the PR's close did (sgl-amd-mono's
# cancel-pr-runs-on-close.yml). Its log cannot tell either from a time-out.
SUPERSEDED = ("Canceling since a higher priority waiting request for", "The run was canceled by @github-actions[bot]")


# job_results' error for the test a cancel cut short: not a failure of that test.
CANCEL_CUT = "the job was cancelled"
ANNOTATION_SECS = 120  # a tick's share for reading cancelled PR tests' annotations; the rest wait


def cancelled_pr_test(rec: dict) -> bool:
    """A cancelled PR test: its run's annotations say whether a newer push or the PR's close
    cancelled it (``superseded()``)."""
    return rec.get("conclusion") == "cancelled" and bool(job_pr(rec))


def _annotations(token: str, repo: str, job_id: int, deadline: float) -> list[dict] | None:
    """A job's check-run annotations, with one try and a short wait while *deadline* lasts; None
    when they could not be read."""
    left = deadline - time.monotonic()
    if left <= 0:
        return None
    try:
        resp = requests.get(f"https://api.github.com/repos/{repo}/check-runs/{job_id}/annotations", headers=gh_headers(token),
                            params={"per_page": 100}, timeout=(GH_TIMEOUT[0], max(1.0, min(30.0, left))))
        notes = resp.json() if resp.status_code == 200 else None
    except (requests.RequestException, ValueError):
        return None
    return notes if isinstance(notes, list) else None


def superseded(token: str, repo: str, jobs: list[dict], deadline: float) -> dict[int, bool | None]:
    """For each cancelled job of a PR run, whether a newer push to the PR or its close cancelled
    it (``SUPERSEDED``): then only the tests it failed before count. A job that was queued or
    started says so in its own annotations (None when they could not be read, or say nothing); one
    that waited on other jobs (no runner name at all) has none and goes with its attempt of the
    run, once that attempt's jobs have all ended and were read (None till then)."""
    said = {j["id"]: _annotations(token, repo, j["id"], deadline) for j in jobs
            if j.get("conclusion") == "cancelled" and j.get("runner_name") is not None}
    said = {i: None if ns is None else [a.get("message") or "" for a in ns if a.get("annotation_level") == "failure"]
            for i, ns in said.items()}
    out, attempts = {}, {}
    for job in jobs:
        attempts.setdefault(job.get("run_attempt", 1), []).append(job)
    for same in attempts.values():
        pushed = any(m.startswith(SUPERSEDED) for j in same for m in said.get(j["id"]) or [])
        known = all(j.get("status") == "completed" for j in same) and all(said.get(j["id"]) for j in same if j["id"] in said)
        for j in (j for j in same if j.get("conclusion") == "cancelled"):
            if j["id"] in said:  # its own reason, or not known
                out[j["id"]] = any(m.startswith(SUPERSEDED) for m in said[j["id"]]) if said[j["id"]] else None
            else:
                out[j["id"]] = pushed if pushed or known else None
    return out


def record_job(token: str, workflow: str, run: dict, job: dict, others_failed: bool = True,
               pushed: bool | None = False) -> dict | None:
    """A failed job as the ledger keeps it, or None when its log could not be read now: the job
    is left unrecorded, so a later tick reads it again. *pushed*: whether a newer push to its PR
    or its close cancelled it (``superseded()``; None when that could not be read)."""
    repo = workflow_repo(workflow)[0]
    rec = {
        "job_id": job["id"], "run_id": run["id"], "attempt": job.get("run_attempt", 1),
        "workflow": workflow, "repo": repo, "name": job.get("name", ""),
        "conclusion": job.get("conclusion"), "started_at": job.get("started_at"),
        "completed_at": job.get("completed_at"), "url": job.get("html_url"),
        "head_sha": run.get("head_sha"), "event": run.get("event"),
        "runner": job.get("runner_name"), "labels": job.get("labels") or [],
        "failures": [], "passed_on_retry": [], "extraction": "none", "missing": 0,
        "commit": "", "image": "", "error": None,
        "pr": run_pr(run, workflow),
        # The code a run tests is fixed when it is created; its jobs can start a day later.
        "run_created_at": run.get("created_at"),
        "aggregator": job.get("name") in AGGREGATOR_JOBS.get(workflow, ()) and others_failed,
    }
    raw = ""
    if job.get("runner_name") and not is_runner_lost(job):
        # A cancelled job that got a runner may have run tests (and failed some) before the cancel.
        raw = job_log(token, job["id"], repo)
        if raw.startswith(LOG_UNAVAILABLE):
            gone = "HTTP 404" in raw or "HTTP 410" in raw
            if not gone or datetime.now(timezone.utc) - _time(job.get("completed_at")) < timedelta(hours=LOG_GONE_HOURS):
                log.warning("no log for job %s yet: %s", job["id"], raw[:200])
                return None
            # Gone (a runner that died before it uploaded the log): the job's steps say how it ended.
            log.warning("no log for job %s %d h after it ended: recorded without it", job["id"], LOG_GONE_HOURS)
            raw, rec["log"] = "", "gone"
    rec["ended"] = job_error(job, None)  # how the job ended, which a re-read of its log cannot tell
    read_log(rec, raw)
    if cancelled_pr_test(rec):
        # A step that failed before the cancel is a failure, whatever cancelled the job.
        if any(s.get("conclusion") in ("failure", "timed_out") for s in job.get("steps") or []):
            rec["superseded"] = False
        elif pushed is not None:
            rec["superseded"] = pushed
        # Its annotations unread are like its log unread: a later tick asks again, unless it has
        # failures of its own to record now, or it ended LOG_GONE_HOURS ago.
        elif not [f for f in rec["failures"] if not (f.get("error") or "").startswith(CANCEL_CUT)] and \
                datetime.now(timezone.utc) - _time(job.get("completed_at")) < timedelta(hours=LOG_GONE_HOURS):
            log.warning("no annotations for cancelled job %s yet", job["id"])
            return None
    return rec


def job_log(token: str, job_id: int, repo: str) -> str:
    """A job's log, from ``LEDGER_LOG_CACHE`` when it has it (a replay), else downloaded (and kept
    there); ``LOG_UNAVAILABLE…`` when it cannot be read now."""
    cache = Path(os.environ["LEDGER_LOG_CACHE"]) / f"{job_id}.log" if os.environ.get("LEDGER_LOG_CACHE") else None
    if cache and cache.exists():
        return cache.read_text(encoding="utf-8")
    try:
        raw = download_job_logs(token, job_id, repo)
    except requests.RequestException as e:
        return f"{LOG_UNAVAILABLE}: {e}]"
    if cache and raw and not raw.startswith(LOG_UNAVAILABLE):
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(raw, encoding="utf-8")
    return raw


def read_log(rec: dict, raw: str) -> None:
    """What the record says the log says, with today's parser: its failures, or (none named) why
    the job failed: how it ended (``rec["ended"]``, its kind of failure and failed steps). A commit,
    image or PR the log does not state keeps what the record had."""
    rec.update({"failures": [], "passed_on_retry": [], "extraction": "none", "missing": 0, "error": None,
                "parser": PARSER_VERSION})
    if not raw:
        rec["error"] = {**rec["ended"], "excerpt": "", "infra": None}
        return
    res = parse_job_log(raw).to_dict()
    rec.update({k: res[k] for k in ("failures", "passed_on_retry", "extraction", "missing")})
    rec.update({k: res[k] for k in ("commit", "image", "pr") if res[k]})
    if not [f for f in res["failures"] if not f["name"].startswith(MONO_CHECK)]:  # how it ended, its checks aside
        errors = [line.split("##[error]", 1)[1].strip() for line in raw.splitlines() if "##[error]" in line]
        rec["error"] = {**rec["ended"], "excerpt": errors[-1][:300] if errors else "", "infra": classify_infra(errors[-5:]),
                        **({"exception": e, "exception_at": job_exception_at(raw)} if (e := job_exception(raw)) else {})}


REREAD_DAYS = 15  # the days the summary shows
REREAD_SECS = 120  # a tick's share (in `ledger` mode the monitor waits for it): a backlog takes a few ticks


REREAD_TRIES = 3


def reread(token: str, store, until: datetime, budget: float = REREAD_SECS) -> int:
    """Read again, with today's parser, the logs of the jobs of the last ``REREAD_DAYS`` an older
    parser read (``PARSER_VERSION``), newest day first, within about *budget* seconds (each
    download is bounded by what is left, without retries): a parser fix reaches the failures it
    would have read otherwise. A job that never had a log of its own (no runner, or it lost it),
    whose log is gone, or that could not be read ``REREAD_TRIES`` times keeps what it had; one
    whose failures change is marked (``reread_at``) so its problem's notes are asked again. A
    rate limit stops it until the next tick. Returns how many were read again."""
    stop, done = time.monotonic() + budget, 0
    for n in range(REREAD_DAYS):
        if time.monotonic() > stop:
            break
        path = f"jobs/{until - timedelta(days=n):%Y-%m-%d}.json"
        data, version = store.get(path)
        stale = sorted((r for r in (data or {}).values() if r.get("parser", 0) < PARSER_VERSION),
                       key=lambda r: _tries(r))  # one that keeps failing goes last
        changed, limited = 0, False
        for rec in stale:
            left = stop - time.monotonic()
            if left <= 0:
                break
            if not rec.get("runner") or (rec.get("error") or {}).get("kind") == "runner-lost":
                _done(rec)  # it never had a log of its own
                changed += 1
                continue
            try:
                resp = requests.get(f"https://api.github.com/repos/{rec['repo']}/actions/jobs/{rec['job_id']}/logs",
                                    headers=gh_headers(token), timeout=max(5, min(120, left)))
                resp.encoding = "utf-8"
                if _rate_limited(resp):
                    limited = True
                    break
                if resp.status_code in (404, 410):
                    _done(rec)  # gone: what the record has stays
                elif resp.status_code != 200 or not resp.text.strip():
                    raise RuntimeError(f"HTTP {resp.status_code}" + (" (empty)" if resp.status_code == 200 else ""))
                else:
                    new = {**rec, "ended": rec["ended"] if "ended" in rec else ended(rec, token, max(5, min(30, left)))}
                    read_log(new, resp.text)  # on a copy: a parse that fails keeps the record whole
                    new.pop("log", None)  # read: not gone
                    if [unplaced(k) for k, _ in incident_keys(new)] != [unplaced(k) for k, _ in incident_keys(rec)] \
                            or new["failures"] != rec.get("failures"):
                        new["reread_at"] = f"{datetime.now(timezone.utc):%Y-%m-%dT%H:%M:%SZ}"
                    rec.clear()
                    rec.update(new)
                    _done(rec)
            except RateLimited:
                limited = True
                break
            except Exception as e:  # one record must not stop the others; it goes last next time
                log.warning("cannot read job %s again: %s", rec.get("job_id"), e)
                rec["reread_tries"] = {"parser": PARSER_VERSION, "n": _tries(rec) + 1}
                if _tries(rec) >= REREAD_TRIES:
                    _done(rec)  # what it had stays
            changed += 1
        if changed:
            try:
                store.put(path, data, version, f"ledger: {changed} jobs read again with parser {PARSER_VERSION}")
                done += changed
            except Exception as e:  # another writer moved the file: the next tick reads them again
                log.warning("could not keep the jobs read again in %s: %s", path, e)
        if limited:
            break
    return done


class RateLimited(Exception):
    pass


def _rate_limited(resp) -> bool:
    """A rate limit (429, or 403 with no requests left), not a 403 for want of access to one job."""
    return resp.status_code == 429 or resp.status_code == 403 and resp.headers.get("X-RateLimit-Remaining") == "0"


def _tries(rec: dict) -> int:
    t = rec.get("reread_tries")
    return t["n"] if isinstance(t, dict) and t.get("parser") == PARSER_VERSION else 0


def _done(rec: dict) -> None:
    rec["parser"] = PARSER_VERSION
    rec.pop("reread_tries", None)


def ended(rec: dict, token: str, timeout: float = 30) -> dict:
    """How a job recorded before the ledger kept it ended: from its record's job-level error, else
    from the API (its failed steps; a job the API no longer has, from its conclusion). A failed or
    rate-limited request raises, so the job is read again later rather than kept with a guess."""
    if rec.get("error") and rec["error"].get("kind"):
        return {"kind": rec["error"]["kind"], "steps": rec["error"].get("steps") or []}
    resp = requests.get(f"https://api.github.com/repos/{rec['repo']}/actions/jobs/{rec['job_id']}",
                        headers=gh_headers(token), timeout=timeout)
    if _rate_limited(resp):
        raise RateLimited()
    if resp.status_code in (404, 410):
        return {"kind": {"cancelled": "cancelled", "timed_out": "timed-out"}.get(rec.get("conclusion"), "step-failed"), "steps": []}
    resp.raise_for_status()
    return job_error(resp.json(), None)


def _put_merged(store, path: str, held: list, message: str) -> list:
    """Write *held* ([data, version]); when another writer moved the file meanwhile (a re-read, a
    backfill), read it again, keep its records and add this tick's new ones, and write once more.
    Returns the [data, version] written."""
    data, version = held
    try:
        return [data, store.put(path, data, version, message) or None]
    except requests.HTTPError as e:
        if e.response is None or e.response.status_code != 409:
            raise
    theirs, version = store.get(path)
    merged = {**data, **(theirs or {})}  # theirs win: a record re-read meanwhile is newer than this tick's copy
    return [merged, store.put(path, merged, version, message) or None]


def collect(token: str, store, since: datetime, until: datetime, workflows=MONITORED_WORKFLOWS) -> int:
    """Record every failed job of *workflows* that finished in [since, until]. Returns how many
    jobs were added. Each workflow's jobs are written as soon as it is read, and a run or job
    that cannot be read is skipped (and read again next tick), so one error loses nothing else."""
    days: dict[str, list] = {}  # day -> [jobs, version]
    run_days: dict[str, list] = {}  # day the run was created -> [runs, version]
    added, annotations_until = 0, time.monotonic() + ANNOTATION_SECS
    for workflow in workflows:
        repo = workflow_repo(workflow)[0]
        try:
            runs = list_runs(token, workflow, since - timedelta(hours=LOOKBACK_HOURS), until)
        except requests.RequestException as e:
            log.error("cannot list runs of %s: %s", workflow, e)
            continue
        touched, runs_touched = set(), set()
        for run in runs:
            if _time(run.get("updated_at")) < since:
                continue  # nothing in it changed since the window opened
            try:
                jobs = run_jobs(token, repo, run["id"])
            except requests.RequestException as e:
                log.error("cannot list the jobs of run %s: %s", run["id"], e)
                continue
            rday = f"{_time(run.get('created_at')):%Y-%m-%d}"
            if rday not in run_days:
                data, version = store.get(f"runs/{rday}.json")
                run_days[rday] = [data or {}, version]
            summary, pushed = run_summary(workflow, run, jobs), UNREAD
            if run_days[rday][0].get(str(run["id"])) != summary:
                run_days[rday][0][str(run["id"])] = summary
                runs_touched.add(rday)
            for job in jobs:
                if job.get("status") != "completed" or job.get("conclusion") not in FAILED or is_gate_job(job):
                    continue
                done = _time(job.get("completed_at"))
                if not since <= done <= until:
                    continue
                day = f"{done:%Y-%m-%d}"
                if day not in days:
                    data, version = store.get(f"jobs/{day}.json")
                    days[day] = [data or {}, version]
                if str(job["id"]) in days[day][0]:
                    continue
                others = any(o is not job and o.get("conclusion") in FAILED and not is_gate_job(o)
                             and o.get("name") not in NOT_FAILURES.get(workflow, ()) for o in jobs)
                try:
                    if job.get("conclusion") == "cancelled" and pushed is UNREAD:  # read once a run
                        pushed = superseded(token, repo, jobs, annotations_until) if run_pr(run, workflow) else {}
                    verdict = False if pushed is UNREAD else pushed.get(job["id"], False)
                    rec = record_job(token, workflow, run, job, others, verdict)
                except Exception as e:  # one unreadable job must not lose the others
                    log.exception("cannot record job %s: %s", job["id"], e)
                    continue
                if rec:
                    days[day][0][str(job["id"])] = rec
                    touched.add(day)
                    added += 1
        for day in sorted(touched):
            days[day] = _put_merged(store, f"jobs/{day}.json", days[day], f"ledger: {workflow} jobs of {day}")
        for day in sorted(runs_touched):
            run_days[day][1] = store.put(f"runs/{day}.json", run_days[day][0], run_days[day][1],
                                         f"ledger: {workflow} runs of {day}") or None
    return added


def run_summary(workflow: str, run: dict, jobs: list[dict]) -> dict:
    """A run as the daily report's workflow table shows it: its state, and its jobs' outcomes on
    their latest attempt (gate jobs and ``NOT_FAILURES`` left out), with the ROCm versions its job
    names give, the names of the jobs that passed and the IDs and names of those that failed (what
    a failure "passed in between" is read from): a name passed when all its jobs of its latest
    attempt did (a matrix can give two jobs one name)."""
    latest: dict[str, dict] = {}
    for j in jobs:
        if is_gate_job(j) or j.get("name") in NOT_FAILURES.get(workflow, ()):
            continue
        if j.get("run_attempt", 1) >= latest.get(j.get("name", ""), {}).get("run_attempt", 1):
            latest[j.get("name", "")] = j
    named: dict[str, list[dict]] = {}
    for j in jobs:
        if is_gate_job(j) or j.get("name") in NOT_FAILURES.get(workflow, ()):
            continue
        top = named.get(j.get("name", ""))
        if top is None or j.get("run_attempt", 1) > top[0].get("run_attempt", 1):
            named[j.get("name", "")] = [j]
        elif j.get("run_attempt", 1) == top[0].get("run_attempt", 1):
            top.append(j)
    counts = {"total": len(latest), "passed": 0, "failed": 0, "cancelled": 0, "skipped": 0, "running": 0, "queued": 0}
    for j in latest.values():
        if j.get("status") == "in_progress":
            counts["running"] += 1
        elif j.get("status") != "completed":
            counts["queued"] += 1
        else:
            counts[{"success": "passed", "failure": "failed", "timed_out": "failed", "cancelled": "cancelled"}
                   .get(j.get("conclusion"), "skipped")] += 1
    return {
        "id": run["id"], "workflow": workflow, "created_at": run.get("created_at"), "updated_at": run.get("updated_at"),
        "status": run.get("status"), "conclusion": run.get("conclusion"), "event": run.get("event"),
        "title": run.get("display_title", ""), "attempt": run.get("run_attempt", 1), "url": run.get("html_url"),
        "head_sha": run.get("head_sha"), "pr": run_pr(run, workflow), "jobs": counts,
        "rocm": sorted({r for j in latest.values() if (r := parse_job_name(j.get("name", "")).rocm)}),
        "passed": sorted(n for n, js in named.items() if all(j.get("status") == "completed" and j.get("conclusion") == "success" for j in js)),
        "failed": {str(j.get("id")): n for n, js in named.items() for j in js
                   if j.get("status") == "completed" and j.get("conclusion") in FAILED},
        # Every attempt's, as collect() records them: a re-run that passed leaves its first attempt's
        # failure to be read (the summary checks its records against these with no analyses).
        "failed_jobs": sorted(j["id"] for j in jobs if j.get("id") and j.get("status") == "completed"
                              and j.get("conclusion") in FAILED and not is_gate_job(j)),
    }


def _time(value: str | None) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")) if value else datetime.min.replace(tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# Incidents and problems
# ---------------------------------------------------------------------------

def job_pr(job: dict) -> int:
    """The PR a job tested: 0 for main, a negative number for an unknown PR (its run's ID). A job
    recorded before the ledger kept the PR counts as one of an unknown PR when its run was a PR's."""
    if "pr" in job:
        return job["pr"]
    return -job["run_id"] if job["workflow"] in PER_PR_WORKFLOWS or (job.get("event") or "").startswith("pull_request") else 0


def incident_keys(job: dict) -> list[tuple[str, dict]]:
    """(key, facts) for each incident a failed job shows: one per failed test, or one for the
    job itself when its log names no test (keyed by the job's name without its partition and
    by what went wrong)."""
    out = []
    if job.get("name") in NOT_FAILURES.get(job.get("workflow"), ()):
        return out
    if job.get("aggregator"):
        return out
    failures = job["failures"]
    if job.get("superseded"):  # only what it failed before the push or the close cancelled it
        failures = [f for f in failures if not (f.get("error") or "").startswith(CANCEL_CUT)]
        if not failures and not job.get("missing") and not job_signature((job.get("error") or {}).get("exception") or ""):
            return out
    # A PR test's failures are that PR's: they never join main's incidents.
    pr = job_pr(job)
    scope = f" #pr{pr}" if pr else ""
    for f in failures:
        f = {**f, "file": repo_path(f["file"]) if f["file"] else ""}  # records read before the path was made the repo's
        # A failed sgl-amd-mono check names no file: it is that job's (that model's) check, and,
        # like a failed step, its error's signature tells its causes apart.
        # A Saturday weekly runs the nightly's checks; a check's text carries counts, scores and dates.
        check = not f["file"] and f["name"].startswith(MONO_CHECK)
        where = f["file"] or (f"job:{re.sub(r'^weekly (?=[(])', 'nightly ', job_base(job['name']))}" if check else "")
        sig = job_signature(re.sub(r"\b\d+(?:[.:/-]\d+)*\b", "_", f.get("error", ""))) if check else ""
        key = "::".join(x for x in (job["repo"], where, f["name"], sig) if x)
        if f.get("context"):
            key += f" @{f['context']}"
        out.append((key + scope, {"file": f["file"], "name": f["name"], "context": f.get("context", ""),
                                  "pr": pr, "error": f.get("error", ""),
                                  "last_started": f.get("last_started", "")}))
    # A job with no failed test is a job-level failure, unless its failed checks say why (or it
    # ended for its infrastructure too).
    if not [f for f in failures if not f["name"].startswith(MONO_CHECK)] and (not failures or (job.get("error") or {}).get("infra")):
        err = job.get("error") or {}
        what = err.get("infra") or err.get("kind") or "failed"
        if err.get("kind") == "step-failed" and err.get("steps"):
            what = f"step {err['steps'][-1]}"
        # The job's last exception, when it says something, tells two causes of one failed step apart
        # (an import crash is not the runner lost the week before).
        # (and where it was raised: one message raised in two places is two causes).
        # An import, attribute or call error is raised where the caller is, which differs from job to
        # job (its message names the cause), and one that says what happened, not why (an OOM, a HIP
        # fault found at the next sync), where it happened to surface.
        sig = msg = job_signature(err.get("exception") or "")
        hung = re.search(r"\btimed out\b", err.get("excerpt") or "")
        if sig and err.get("exception_at") and not hung and not re.match(r"(?:\w+\.)*(?:ImportError|ModuleNotFoundError|AttributeError|TypeError)\b", sig) \
                and not _JOB_APART_RE.search(re.sub(r"'[^'\s]*'|\"[^\"\s]*\"", "''", sig)):
            sig += f" @ {err['exception_at']}"
        key = f"{job['repo']}::job:{job_base(job['name'])}::{what}" + (f"::{sig}" if sig else "") + scope
        # A step that hit its own time limit ended for that, whatever exception its log showed last.
        own = "" if hung else sig
        out.append((key, {"file": "", "name": "", "context": "", "pr": pr,
                          "error": err.get("exception") or err.get("excerpt", ""), "job_level": what, "exception_sig": own,
                          "exception_msg": "" if hung else msg}))
    return out


def job_base(name: str) -> str:
    """A job's name without its partition and runner: jobs of one suite are one place a test runs."""
    j = parse_job_name(name)
    keep = [p for p in j.params if not p.startswith("linux-") and not p.isdigit()]
    return f"{j.base} ({', '.join(keep)})" if keep else j.base


def runs_suite(name: str, suite: str) -> bool:
    """Whether job *name* runs *suite* (a failed job's ``job_base()``), whatever its partition or
    runner. sgl-amd-mono's Saturday ``weekly (<model>)`` runs its ``nightly (<model>)`` checks and
    more, so it runs the nightly suite; a nightly job does not run the weekly one."""
    return suite in (job_base(name), job_base(re.sub(r"^weekly \((?=[\w.-]+\)$)", "nightly (", name or "")))


def signature(error: str) -> str:
    """An error with its numbers, addresses and quoted values taken out, or "" when it says
    nothing about the cause."""
    e = (error or "").strip()
    if _GENERIC_ERROR_RE.match(e):
        return ""
    return _VOLATILE_RE.sub("_", e)[:200]


def _run_at(job: dict) -> str:
    """When the code a job tested was fixed: its run's creation (older records: the job's start)."""
    return job.get("run_created_at") or job.get("started_at") or job["completed_at"]


def build_incidents(jobs: list[dict]) -> dict[str, dict]:
    incidents: dict[str, dict] = {}
    for job in sorted(jobs, key=lambda j: j.get("completed_at") or ""):
        for key, facts in incident_keys(job):
            inc = incidents.setdefault(key, {
                "key": key, "repo": job["repo"],
                **{k: v for k, v in facts.items() if k not in ("error", "last_started")},
                "first_seen": job["completed_at"], "first_run_at": _run_at(job),
                "jobs": [], "runs": [], "workflows": [], "errors": [], "commits": [], "images": [],
            })
            inc["last_seen"] = job["completed_at"]
            inc["first_run_at"] = min(inc["first_run_at"], _run_at(job))
            inc["last_run_at"] = max(inc.get("last_run_at") or "", _run_at(job))
            if facts.get("last_started"):
                inc["running_when_killed"] = facts["last_started"]
            if signature(facts["error"]) and job["job_id"] not in inc.setdefault("specific_jobs", []):
                inc["specific_jobs"].append(job["job_id"])  # where it failed with an error that says something
            for field, value in (("jobs", job["job_id"]), ("runs", job["run_id"]), ("workflows", job["workflow"]),
                                 ("errors", facts["error"][:300]), ("commits", job.get("commit") or job.get("head_sha")),
                                 ("images", job.get("image"))):
                if value and value not in inc[field]:
                    inc[field].append(value)
            inc["errors"] = inc["errors"][-3:]
    return incidents


def group_problems(incidents: dict[str, dict], previous: dict[str, dict] | None = None) -> dict[str, dict]:
    """Group incidents into problems: tests of one file that fail with one error (or none that
    says anything, in jobs that error failed in) are one problem, and so are tests that fail with the same specific error (a
    missing attribute, a bad import) anywhere. Job-level incidents group by what went wrong and
    where. A problem keeps the ID it had before (the oldest one when two merge), so its ID holds
    from tick to tick, and the display ID (``group``) of the old problems most of its incidents
    were in."""
    parent = {k: k for k in incidents}

    def find(k):
        while parent[k] != k:
            parent[k] = parent[parent[k]]
            k = parent[k]
        return k

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[max(ra, rb)] = min(ra, rb)

    sigs = {k: next((s for e in inc["errors"] if (s := signature(e))), "") for k, inc in incidents.items()}
    # Tests of one file that fail with different specific errors are different problems (one
    # parametrized contract test per plugin file). Those whose error says nothing join the
    # file's specific error that failed in every job they failed in, when one alone did; else they
    # are one problem of their own (a bit-exact mismatch on every ROCm beside an FP8 error on one).
    # An sgl-amd-mono check names no file: the checks of one job (one model) are its file's tests.
    unit = {k: inc.get("file") or (inc["key"].split("::")[1] if (inc.get("name") or "").startswith(MONO_CHECK) else "")
            for k, inc in incidents.items()}
    file_sigs: dict[tuple, dict] = {}
    for k, inc in incidents.items():
        if unit[k] and sigs[k]:
            file_sigs.setdefault((inc["repo"], unit[k], inc.get("context", ""), inc.get("pr") or 0), {}) \
                .setdefault(sigs[k], set()).update(inc.get("specific_jobs", inc["jobs"]))
    by: dict[tuple, str] = {}
    for key, inc in incidents.items():
        anchors = []
        scope = (inc.get("context", ""), inc.get("pr") or 0)
        sig = sigs[key]
        if unit[key]:
            own = file_sigs.get((inc["repo"], unit[key], *scope), {})
            one = cands[0] if len(cands := [s for s, js in own.items() if set(inc["jobs"]) <= js]) == 1 else ""
            anchors.append(("file", inc["repo"], unit[key], sig or one, *scope))
        if sig and inc.get("file"):
            anchors.append(("error", inc["repo"], sig, *scope))
        for a in anchors:
            if a in by:
                union(key, by[a])
            else:
                by[a] = key
    # Keys as they are made now: a key from before a test path was made the repo's still finds its
    # problem (the oldest one, when the old and the new form were both in use).
    # A job-level key whose exception no longer tells causes apart (``signature()`` learned that it
    # says nothing) finds the problems of the keys it had: those keys are gone, and it holds their jobs.
    old, old_group, lost, gone, by_unplaced = {}, {}, {}, set(), {}
    placed_now: dict[str, set] = {}  # a key whose file was found, changed or lost is not gone: in the same jobs
    for k, i in incidents.items():
        placed_now.setdefault(unplaced(k), set()).update(i["jobs"])
    for pid, p in sorted((previous or {}).items(), key=lambda kv: (kv[1]["first_seen"], kv[0]), reverse=True):
        for k in p["incidents"]:
            ck = canonical_key(k)
            old[ck] = pid
            by_unplaced.setdefault(unplaced(ck), set()).add(pid)
            if p.get("group"):
                old_group[ck] = p["group"]
            if unsigned(ck) != ck and ck not in incidents:
                lost.setdefault(unsigned(ck), set()).add(pid)
            if ck not in incidents and not set(p["jobs"]) & placed_now.get(unplaced(ck), set()) and "::job:" in ck and "::" + MONO_CHECK not in ck:
                gone.add(pid)  # a job-level failure no longer read as one
    groups: dict[str, list[str]] = {}
    for key in incidents:
        groups.setdefault(find(key), []).append(key)
    previous = previous or {}
    # An old ID goes to the group that holds most of its incidents (the oldest ID when a group
    # holds several); a group left without one gets a new ID. So a split keeps every incident,
    # and a merge keeps the oldest ID and every old ID's links.
    # A job-level problem whose logs, read again, name failed sgl-amd-mono checks goes to the check
    # of its newest job (of several, the one that failed least in other jobs: what ended that job).
    heir: dict[str, set] = {}
    for pid in sorted(gone):
        js = set(previous[pid]["jobs"])
        cands = [k for k, inc in incidents.items() if inc["name"].startswith(MONO_CHECK) and not inc["file"] and js & set(inc["jobs"])]
        if cands:
            heir.setdefault(min(cands, key=lambda k: (-max(js & set(incidents[k]["jobs"])), len(set(incidents[k]["jobs"]) - js), k)), set()).add(pid)

    def was(k) -> set:  # its old problems: by its key, or (a job-level failure split by its exception) its unsigned key
        # The same jobs read again by a newer parser: its key with another file or none (PARSER_VERSION 4,
        # 5) or without the exception (2); not a new failure with a file or an exception the old one lacked.
        # A key that has its own old problem also takes one none of whose keys is left (a re-read over ticks).
        again = {pid for pid in by_unplaced.get(unplaced(k), set()) | ({old[unsigned(k)]} if unsigned(k) in old else set())
                 if set(previous[pid]["jobs"]) & set(incidents[k]["jobs"])}
        found = {old[k]} | {pid for pid in again if not {canonical_key(x) for x in previous[pid]["incidents"]} & set(incidents)} \
            if k in old else again
        found |= heir.get(k, set())
        return found | {pid for pid in lost.get(k, ()) if set(previous[pid]["jobs"]) & set(incidents[k]["jobs"])}
    wases = {k: was(k) for k in incidents}
    split = {unsigned(k) for k in incidents if unsigned(k) != k}  # job-level failures told apart by their exception
    claims: dict[str, list] = {}
    for gi, keys in enumerate(groups.values()):  # in the order their jobs failed: the oldest part first
        for pid in set().union(*(wases[k] for k in keys)):
            # Of tests, the part still failing on its newest failure's day (its note and fix are
            # about what still fails); then most of its incidents, then of its jobs (a job-level
            # failure split by its exception: the cause the ID was given for), then the oldest part.
            mine = [k for k in keys if pid in wases[k]]
            jobs = sum(len(incidents[k]["jobs"]) for k in mine) if all(unsigned(k) in split for k in mine) else 0
            last = "" if jobs else max(incidents[k]["last_seen"] for k in mine)
            claims.setdefault(pid, []).append((len(mine), jobs, last, -gi, gi))
    newest = {pid: max(x[2] for x in c)[:10] for pid, c in claims.items()}
    owner = {pid: max(c, key=lambda x: (bool(newest[pid]) and x[2][:10] == newest[pid], x[0], x[1], x[3]))[-1]
             for pid, c in claims.items()}
    old_group_at = {}
    for p in previous.values():
        if p.get("group") and p.get("group_at"):
            # "report" (an ID the daily report gave) wins over a time: the ID is older than the ledger.
            if old_group_at.get(p["group"]) != "report":
                old_group_at[p["group"]] = p["group_at"] if p["group_at"] == "report" else \
                    min(old_group_at.get(p["group"]) or p["group_at"], p["group_at"])
    problems = {}
    taken = set(owner) | set(previous)
    for gi, keys in enumerate(groups.values()):
        keys.sort()
        mine = sorted((pid for pid, g in owner.items() if g == gi), key=lambda pid: (previous[pid]["first_seen"], pid))
        pid = mine[0] if mine else _new_pid(keys, taken)
        olds = [previous[p] for p in mine]
        incs = [incidents[k] for k in keys]
        fixes = [p["fix_pr"] for p in olds if p.get("fix_pr")]
        # A check holds only for a group that kept all of each old problem's incidents still seen:
        # after a split, both parts are looked up again.
        whole = all({canonical_key(k) for k in p["incidents"]} & set(incidents) <= set(keys) for p in olds)
        checked = [p["fix_checked"] for p in olds if p.get("fix_checked")] if whole else []
        problems[pid] = {
            "id": pid, "incidents": keys, "merged_ids": mine[1:], "pr": incs[0].get("pr") or 0,
            "first_seen": min(i["first_seen"] for i in incs), "last_seen": max(i["last_seen"] for i in incs),
            "jobs": sorted({j for i in incs for j in i["jobs"]}),
            "fix_pr": next((f for f in fixes if f.get("source") == "code"), fixes[0] if fixes else None),
            # When two merge, the one checked longer ago decides when the merged one is checked.
            "fix_checked": min(checked) if checked and len(checked) == len(olds) else None,
            "fix_tried": max((p["fix_tried"] for p in olds if p.get("fix_tried")), default=None),
            "suspect": next((p["suspect"] for p in olds if p.get("suspect")), None),
            # Today's links only (link_report() sets them each tick): they matter only to a
            # problem that has no display ID yet.
            "report_ids": [],
            # The display ID goes with the problem ID: after a split, the part that keeps the old
            # problem's ID keeps its display ID and the other part gets a new one (a split by
            # error is a different cause); after a merge, the oldest problem's.
            "group": (group := next((previous[q]["group"] for q in mine if previous[q].get("group")), None)),
            "group_at": old_group_at.get(group) if group else None,
            # The display IDs its incidents had: a part split off one never takes it back from
            # the report, which still names the file under that ID.
            "was_in": sorted(({old_group.get(k) or old_group.get(unsigned(k)) for k in keys}
                              | {previous[q].get("group") for k in keys for q in wases[k]}) - {None, group}),
            # Split off by the agent: code no longer shows it with the failures of its exception.
            "apart": next((previous[q]["apart"] for q in mine if previous[q].get("apart")), None),
        }
    return problems


def unplaced(key: str) -> str:
    """A job-level failure's key without the file its exception was raised in: its key before the
    ledger kept that file (``PARSER_VERSION`` 4), which its old problem is found by."""
    if "::job:" not in key or "::" + MONO_CHECK in key:
        return key
    return re.sub(r" @ \S+\.py(?=(?: #pr-?\d+)?$)", "", key)


def job_exception_of(state: dict, p: dict) -> tuple | None:
    """(repo, exception signature, PR) of a problem made only of job-level failures with one
    specific exception (not one ``_JOB_APART_RE`` names), or None: the problems of other jobs it is
    one problem with, as tests with one specific error are across files."""
    incs = [state["incidents"][k] for k in p["incidents"] if k in state["incidents"]]
    # Only a step that ended on its exception: a job that timed out, was cancelled or lost its
    # runner ended for that, whatever exception its log showed last.
    if not incs or any(i.get("file") or i.get("name") or not (i.get("job_level") or "").startswith("step ") for i in incs):
        return None
    sigs = {i.get("exception_sig") or "" for i in incs}
    if len(sigs) != 1 or not (sig := sigs.pop()):
        return None
    msg = incs[0].get("exception_msg", re.sub(r" @ \S+\.py$", "", sig))  # the message, not the file that raised it
    if _JOB_APART_RE.search(re.sub(r"'[^'\s]*'|\"[^\"\s]*\"", "''", msg)) or classify_infra([msg]):
        return None  # (a download or another infrastructure failure: many causes end that way)
    return incs[0]["repo"], sig, incs[0].get("pr") or 0


def job_signature(error: str) -> str:
    """``signature()`` of a job's last exception without what changes from run to run: the GPU or
    rank it ran on, a temporary file's name."""
    e = re.sub(r"\b(GPU|rank|device|cuda|hip)\s*:?\s*\d+", r"\1 _", error or "", flags=re.I)
    return signature(re.sub(r"/tmp/\S+", "/tmp/_", e))


def unsigned(key: str) -> str:
    """A job-level incident key without its exception's signature: the key it had before the
    ledger kept the exception (``PARSER_VERSION`` 2), which its old problem is found by."""
    head, sep, rest = key.partition("::job:")
    if not sep:
        return key
    parts = rest.split("::")
    if len(parts) > 1 and parts[1].startswith(MONO_CHECK):  # a failed check: keyed by its signature from the first
        return key
    scope = ""
    if parts and " #pr" in parts[-1]:
        parts[-1], scope = parts[-1].split(" #pr", 1)[0], " #pr" + parts[-1].split(" #pr", 1)[1]
    return f"{head}::job:{'::'.join(parts[:2])}{scope}"


def canonical_key(key: str) -> str:
    """An incident key with its test path made the repo's (``repo_path()``), as ``incident_keys()``
    makes it now: ``repo::sglang/x.py::t`` is ``repo::python/sglang/x.py::t``, and a file-level
    ``repo::sglang/x.py #pr15`` is ``repo::python/sglang/x.py #pr15``."""
    repo, _, rest = key.partition("::")
    m = re.match(r"^(\S+\.py)(.*)$", rest, re.S)
    return f"{repo}::{repo_path(m.group(1))}{m.group(2)}" if m else key


def _new_pid(keys: list[str], taken: set) -> str:
    """An ID for a problem that inherits none: from all its incidents, and never one in use (a
    part of a split can have the same first incident the old problem's ID was made from)."""
    digest = hashlib.sha1("\n".join(keys).encode()).hexdigest()
    pid = next(f"P{digest[i:i + 6]}" for i in range(0, 35) if f"P{digest[i:i + 6]}" not in taken)
    taken.add(pid)
    return pid


def _rid(group: str) -> int:
    return int(group[1:]) if re.fullmatch(r"R\d+", group or "") else 1 << 30


# While the agent-written report numbers the problems, the ledger numbers its own from here up, so
# that a number the report gives later never means another problem in the ledger. IDs are hidden
# from readers; only code keys on them.
SHADOW_ID_BASE = 10_000


def assign_groups(state: dict, floor: int = 0, report_numbers: bool = False) -> None:
    """Give each problem without a display ID one: the daily report's problem it is linked to
    (``report_ids``, most shared jobs first), else the next free ``R…`` (never below *floor*, the
    report's own next free ID). Problems that share a display ID show as one problem: the
    report's grouping of several files under one cause is kept. An ID another problem holds
    that the report does not link to this one's is not taken: while the report still numbers
    problems (shadow), it can give a number the ledger already gave to something else. With
    *report_numbers* (the report still numbers problems), the ledger's own start at
    ``SHADOW_ID_BASE``. A part split off a problem does not take that problem's ID back."""
    problems = state["problems"]
    held: dict[str, set] = {}
    for p in problems.values():
        if p.get("group"):
            held.setdefault(p["group"], set()).add(p["id"])
    nxt = max(state.get("next_rid") or 0, floor, SHADOW_ID_BASE if report_numbers else 0,
              1 + max((_rid(g) for g in held if _rid(g) < 1 << 30), default=0))
    order = sorted(problems.values(), key=lambda p: (p["first_seen"], p["id"]))
    key_of = {p["id"]: k for p in order if (k := job_exception_of(state, p))}
    # First every problem without one takes the daily report's ID it is linked to; one of a job-level
    # exception (below) waits for the others of it; the rest get the next free one.
    for p in order:
        if p.get("group"):
            continue
        rid = next((r for r in p.get("report_ids") or [] if r not in (p.get("was_in") or [])
                    and all(r in (problems[q].get("report_ids") or []) for q in held.get(r, ()))), None)
        if rid:
            p["group"], p["group_at"] = rid, "report"
            nxt = max(nxt, _rid(rid) + 1 if _rid(rid) < 1 << 30 else nxt)
        elif p["id"] in key_of and not p.get("apart"):
            continue
        else:
            p["group"], p["group_at"], nxt = f"R{nxt}", state.get("updated"), nxt + 1
        held.setdefault(p["group"], set()).add(p["id"])
    # Then job-level failures of different jobs with one specific exception show under one display
    # ID: of the IDs that hold only them and none the agent split off, the one most of them hold,
    # then the oldest's (a job read late moves none); the first of a new one gets the next free ID.
    # One that shares its ID with other problems (the agent's or the report's grouping, or one the
    # agent split off) stays where it is.
    def pure(g, k):
        return all(key_of.get(q) == k and not problems[q].get("apart") for q in held.get(g, ()))
    target: dict[tuple, str] = {}
    for k in set(key_of.values()):
        ps = [p for p in order if key_of.get(p["id"]) == k and p.get("group") and pure(p["group"], k)]
        if ps:
            target[k] = max({p["group"] for p in ps}, key=lambda g: (sum(p["group"] == g for p in ps),
                                                                     -next(i for i, p in enumerate(ps) if p["group"] == g)))
    for p in order:
        k = key_of.get(p["id"])
        if not k or p.get("apart") or (p.get("group") and not pure(p["group"], k)):
            continue
        if (t := target.get(k)) is None:
            p["group"], p["group_at"], nxt = f"R{nxt}", state.get("updated"), nxt + 1
            target[k] = p["group"]
        elif p.get("group") != t:
            held.get(p.get("group"), set()).discard(p["id"])
            p["group"] = t
            p["group_at"] = next((q.get("group_at") for q in order if q.get("group") == t and q is not p), None) or state.get("updated")
        held.setdefault(p["group"], set()).add(p["id"])
    state["next_rid"] = nxt


def job_info(rec: dict) -> dict:
    """A recorded job as the daily issue's per-job analyses describe it (job ID, name, run link,
    workflow), for code that used to take those from an analysis (CI autofix, the suspect-PR
    comments): the ledger has every failed job, analysed by an agent or not."""
    return {"job_id": rec["job_id"], "job_name": rec.get("name", ""), "workflow": rec["workflow"],
            "run_url": f"https://github.com/{rec['repo']}/actions/runs/{rec['run_id']}",
            "started_at": rec.get("started_at"), "labels": rec.get("labels") or [], "analysis": ""}


def load_jobs(store, until: datetime, days: int = KEEP_DAYS) -> list[dict]:
    jobs = []
    for n in range(days):
        data, _ = store.get(f"jobs/{until - timedelta(days=n):%Y-%m-%d}.json")
        jobs += list((data or {}).values())
    return jobs


def update_problems(store, now: datetime) -> dict:
    """Rebuild problems.json from the jobs of the last ``KEEP_DAYS`` days."""
    state, version = store.get("problems.json")
    if state and state.get("updated", "") > f"{now:%Y-%m-%dT%H:%M:%SZ}":
        log.info("problems.json is newer than %s (a backfill): left as it is", now)
        return {**state, "_version": version}
    previous = (state or {}).get("problems", {})
    incidents = build_incidents(load_jobs(store, now))
    state = {"updated": f"{now:%Y-%m-%dT%H:%M:%SZ}", "incidents": incidents,
             "problems": group_problems(incidents, previous), "next_rid": (state or {}).get("next_rid") or 0,
             "day_floor": (state or {}).get("day_floor"), "report_numbers": (state or {}).get("report_numbers", True)}
    state["_version"] = store.put("problems.json", state, version, "ledger: problems") or None
    return state


# ---------------------------------------------------------------------------
# Fix PRs, found by code
# ---------------------------------------------------------------------------

# A problem's fix PR is looked up again this often while it failed in the last FIX_CHECK_DAYS;
# at most FIX_CHECKS_PER_TICK lookups a tick. Each makes two searches per test file, and the
# search API allows 30 a minute (shared with CI autofix, which runs on the same tick).
FIX_CHECK_HOURS = 6
FIX_CHECK_DAYS = 3
FIX_CHECKS_PER_TICK = 8


def fix_repo(incidents: list[dict]) -> str:
    """Where a problem's fix would land: radixark/miles for the Miles workflows' tests, else the
    repo whose workflow failed."""
    if any("miles" in w for i in incidents for w in i["workflows"]):
        return "radixark/miles"
    return incidents[0]["repo"]


def find_fixes(token: str, state: dict, now: datetime) -> int:
    """Look up each recent problem's fix PR the way CI autofix does (``find_fix_pr()``: a PR since
    the first failure that names one of its test files and was not in its newest failing run),
    and record it as ``{"repo", "number", "source": "code"}``. A code-found fix that no longer
    counts is cleared. PR tests and steps that ran other code (``context``) are left out. A rate
    limit ends the tick's lookups; a failed lookup is tried again after an hour. Returns how
    many problems were looked up or tried."""
    from autofix_github import GitHub
    from autofix_select import _FIX_TITLE_RE, find_fix_pr
    inc = state["incidents"]
    due = []
    for p in state["problems"].values():
        incs = [inc[k] for k in p["incidents"]]
        tests = sorted({(i["file"], i["name"]) for i in incs if i.get("file") and not i.get("pr") and not i.get("context")})
        if not tests or _time(p["last_seen"]) < now - timedelta(days=FIX_CHECK_DAYS):
            continue
        if p.get("fix_checked") and _time(p["fix_checked"]) > now - timedelta(hours=FIX_CHECK_HOURS):
            continue
        # A lookup that failed waits an hour, so it cannot hold the others back.
        if p.get("fix_tried") and _time(p["fix_tried"]) > now - timedelta(hours=1):
            continue
        due.append((max(p.get("fix_checked") or "", p.get("fix_tried") or ""), p["id"], tests, incs))
    done = 0
    for _, pid, tests, incs in sorted(due)[:FIX_CHECKS_PER_TICK]:
        p, repo = state["problems"][pid], fix_repo(incs)
        try:
            # As CI autofix: a fix merged after the oldest of each test's newest failing run counts.
            gh = GitHub(token, repo=repo)
            number = find_fix_pr(gh, tests, min(i["first_run_at"] for i in incs),
                                 failed_at=min(i["last_run_at"] for i in incs), scan_open=False)
            # A problem known only by its files (a hang, a crash) is fixed by a PR that says it
            # fixes something; any other PR that touched the file (a refactor) is only a lead.
            if number and not any(n for _, n in tests) and not _FIX_TITLE_RE.search((gh.pull(number) or {}).get("title") or ""):
                number = None
        except requests.RequestException as e:
            log.warning("fix PR lookup for %s failed: %s", pid, e)
            p["fix_tried"] = f"{now:%Y-%m-%dT%H:%M:%SZ}"
            done += 1  # to be written
            if getattr(e.response, "status_code", None) in (403, 429):
                break
            continue
        done += 1
        p["fix_checked"] = f"{now:%Y-%m-%dT%H:%M:%SZ}"
        if number:
            p["fix_pr"] = {"repo": repo, "number": number, "source": "code"}
        elif (p.get("fix_pr") or {}).get("source") == "code":
            p["fix_pr"] = None
    return done


# ---------------------------------------------------------------------------
# Links to the daily report (imported, shadow phase only)
# ---------------------------------------------------------------------------

def link_report(state: dict, report_problems) -> None:
    """Record, for each ledger problem, the daily report's problems that share a job and name
    one of its test files (or, for a job-level problem, name none either), with their suspect
    and fix PR, marked as coming from the report."""
    inc = state["incidents"]
    failed: dict[int, int] = {}  # how many failures each job has
    for i in inc.values():
        for j in i["jobs"]:
            failed[j] = failed.get(j, 0) + 1
    found = []
    for p in state["problems"].values():
        files = {inc[k]["file"] for k in p["incidents"] if inc[k].get("file")}
        jobs = set(p["jobs"])
        # A job whose step ended on an exception failed for that alone: the report problem it put
        # the job under is its, whatever tests that problem names in other jobs.
        crash = not files and all(inc[k].get("exception_sig") and (inc[k].get("job_level") or "").startswith("step ")
                                  for k in p["incidents"] if k in inc)
        hits = []
        for rp in report_problems:
            shared = len(jobs & {j["job_id"] for j in rp.jobs})
            if not shared:
                continue
            named = {f for f, _ in rp.tests}
            # A job-level problem matches only a report problem that names no test either (a lost
            # runner is no test's failure); a problem with tests only one that names one of its
            # files. A report problem that names none shares jobs with every failure in them:
            # which is its own is not known.
            alone = len({j for j in jobs & {j["job_id"] for j in rp.jobs} if failed.get(j) == 1})  # its jobs that failed that way only
            if (not files and not named) or any(same_file(a, b) for a in files for b in named):
                hits.append((shared, rp))
            elif not files and crash and alone:
                hits.append((alone, rp))
        if crash and any(not rp.tests for _, rp in hits):  # the report's own problem of no test first
            hits = [(n, rp) for n, rp in hits if not rp.tests]
        found.append((p, not files, hits))
    # A report problem that names no test, met by two problems that name none and share a job (two
    # failed sgl-amd-mono checks of one job), is neither's for sure.
    bare: dict[str, list[set]] = {}
    for p, none, hits in found:
        for _, rp in hits if none else []:
            bare.setdefault(rp.id, []).append(set(p["jobs"]) & {j["job_id"] for j in rp.jobs})
    for p, none, hits in found:
        hits = [(n, rp) for n, rp in hits if not none or sum(1 for js in bare[rp.id] if js & set(p["jobs"])) < 2]
        if not hits:
            continue
        # Most shared jobs first, the newest ID on a tie: assign_groups() takes the first.
        hits = [rp for _, rp in sorted(hits, key=lambda h: (-h[0], -_rid(h[1].id)))]
        p["report_ids"] = list(dict.fromkeys([rp.id for rp in hits] + list(p.get("report_ids") or [])))
        sus = [rp.suspect for rp in hits if rp.suspect]
        if sus:
            p["suspect"] = {**sus[0], "source": "report"}
        fixes = [rp.fix_pr for rp in hits if rp.fix_pr]
        if fixes and not (p.get("fix_pr") or {}).get("source") == "code":
            p["fix_pr"] = {"number": fixes[0], "source": "report"}


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--local", help="keep the ledger in this directory instead of the bot repo's ledger branch")
    ap.add_argument("--since", help="UTC date or time to collect from (default: 26 hours ago)")
    ap.add_argument("--until", help="UTC date or time to collect to (default: now)")
    ap.add_argument("--workflows", default="", help="comma-separated workflows (default: the monitored ones)")
    ap.add_argument("--report-issue", type=int, help="daily issue whose problems to link (default: today's)")
    ap.add_argument("--no-fix-lookup", action="store_true", help="do not look up fix PRs (a backfill of past days)")
    args = ap.parse_args()
    token = os.environ["GH_PAT"]
    bot_repo = os.environ.get("BOT_REPO", "bingxche/sglang-ci-bot")
    now = datetime.now(timezone.utc)
    until = _parse_when(args.until, now) if args.until else now
    since = _parse_when(args.since, now) if args.since else until - timedelta(hours=26)
    if args.local:
        store = LocalStore(args.local)
    else:
        store = GitHubStore(os.environ.get("LEDGER_TOKEN") or token, bot_repo)
        store.ensure_branch()
    workflows = [w for w in args.workflows.split(",") if w] or MONITORED_WORKFLOWS
    # A backfill (--until) looks up no fix PRs: they are today's, not the window's.
    tick(token, store, since, until, workflows, bot_repo, args.report_issue,
         fix_lookup=not args.no_fix_lookup and not args.until, reread_logs=not args.until)
    return 0


def tick(token: str, store, since: datetime, until: datetime, workflows, bot_repo: str,
         report_issue: int | None = None, fix_lookup: bool = True, reread_logs: bool = True) -> dict:
    """One update of the ledger: collect the failed jobs of [since, until], rebuild the problems,
    look up fix PRs, link the daily report's problems and give every problem its display ID.
    Returns problems.json as written."""
    added = collect(token, store, since, until, workflows)
    try:  # a parser fix reaches the records an older parser read; it must not stop the ledger
        if reread_logs:  # not in a backfill: problems.json is rebuilt only by a live tick
            log.info("read %d jobs again with parser %d", reread(token, store, until), PARSER_VERSION)
    except Exception as e:
        log.warning("reading jobs again failed: %s", e)
    state = update_problems(store, until)
    if fix_lookup:
        try:
            find_fixes(token, state, until)
        except Exception as e:  # the lookup must not stop the ledger
            log.warning("fix PR lookup failed: %s", e)
    # Whether the agent-written report still numbers problems: as last seen when it cannot be read.
    floor, report_numbers = 0, state.get("report_numbers", True)
    try:  # the link must not stop the ledger
        issue = report_issue or _daily_issue(token, bot_repo, until)
        if issue:
            floor, rendered = report_next_free(token, bot_repo, issue)
            report_numbers = state["report_numbers"] = not rendered
            if not rendered:  # a summary rendered from the ledger has nothing to teach it
                from autofix_select import load_problems
                link_report(state, load_problems(token, bot_repo, issue))
        # The report's next free ID at the end of yesterday: an ID of today's report at or above
        # it was given today (a new problem).
        day = f"{until:%Y-%m-%d}"
        if (state.get("day_floor") or {}).get("day") != day:
            yesterday = _daily_issue(token, bot_repo, until - timedelta(days=1))
            state["day_floor"] = {"day": day, "floor": (report_next_free(token, bot_repo, yesterday)[0] if yesterday else 0) or floor}
    except Exception as e:
        log.warning("could not link the daily issue: %s", e)
    assign_groups(state, floor, report_numbers)
    _save(store, state, "ledger: fix PRs, report links and display IDs")
    log.info("added %d jobs; %d incidents, %d problems", added, len(state["incidents"]), len(state["problems"]))
    return state


def report_next_free(token: str, bot_repo: str, issue: int) -> tuple[int, bool]:
    """The daily report's next free problem ID (``<!-- next-free-id: R728 -->``, 0 when it has
    none), and whether the summary was rendered from the ledger (which then numbers problems)."""
    from daily_cross_workflow_summary import LEDGER_SUMMARY_MARKER, extract_summary_from_body
    from utils import get_issue
    summary = extract_summary_from_body(get_issue(token, bot_repo, issue).get("body", "")) or ""
    m = re.search(r"<!--\s*next-free-id:\s*R(\d+)\s*-->", summary)
    return (int(m.group(1)) if m else 0), LEDGER_SUMMARY_MARKER in summary


def _save(store, state: dict, message: str) -> None:
    """Write problems.json over the version *state* was read at; on success *state* holds the new one."""
    data = {k: v for k, v in state.items() if k != "_version"}
    state["_version"] = store.put("problems.json", data, state.get("_version"), message) or None


def _parse_when(value: str, now: datetime) -> datetime:
    t = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def _daily_issue(token: str, bot_repo: str, when: datetime) -> int | None:
    from monitor_ci import find_daily_issue
    return find_daily_issue(token, bot_repo, f"{when:%Y-%m-%d}")


if __name__ == "__main__":
    sys.exit(main())
