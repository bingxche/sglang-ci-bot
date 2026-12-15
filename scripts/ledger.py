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
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

from autofix_ci import classify_infra, parse_job_name
from autofix_ci import same_file
from job_results import parse_job_log
from monitor_ci import MONITORED_WORKFLOWS, workflow_branch_filter, workflow_event_filter
from utils import (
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
# Runs created this long ago can still have jobs finishing now (MI35x jobs queue for a day).
LOOKBACK_HOURS = 96
FAILED = ("failure", "timed_out", "cancelled")
# Incidents not seen for this long leave problems.json (their jobs stay in jobs/).
KEEP_DAYS = 45
# An error that says nothing about the cause does not join two tests into one problem.
_GENERIC_ERROR_RE = re.compile(
    r"^(?:AssertionError(?::\s*(?:assert (?:False|True|0|1)|None|))?|✗ .*|FAILED: .*|.*returned exit code \d+"
    r"|step '.*' timed out.*|the job (?:timed out|was cancelled).*|the process was killed.*|)$")
# Jobs that only list other jobs' failures again (sgl-amd-mono's `report`): recorded, but their
# failures are the source jobs' incidents, not their own.
AGGREGATOR_JOBS = {"sgl-project/sgl-amd-mono/nightly-amd.yml": ("report",),
                   "sgl-project/sgl-amd-mono/pr-test-amd.yml": ("report",)}
# Values that change from run to run; quoted names (a module, an attribute) are the cause and stay.
_VOLATILE_RE = re.compile(r"0x[0-9a-fA-F]+|\b\d+\.\d+\b|\b\d{3,}\b|(?:/[\w.-]+)+/|\bline \d+")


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

    def put(self, path: str, data: dict, version: str | None, message: str) -> str:
        """Write *data*, replacing blob *version* (None: the file must not exist yet). Returns
        the new blob's sha, for the next write."""
        body = {"message": message, "branch": self.branch,
                "content": base64.b64encode(json.dumps(data, indent=1, sort_keys=True).encode()).decode()}
        if version:
            body["sha"] = version
        resp = requests.put(f"{self.base}/contents/{path}", headers=gh_headers(self.token), json=body, timeout=GH_TIMEOUT)
        resp.raise_for_status()
        return resp.json()["content"]["sha"]

    def ensure_branch(self) -> None:
        """Create the ledger branch the first time: one commit with a README, on no parent, so
        the branch carries no code or workflows."""
        resp = gh_get(f"{self.base}/git/ref/heads/{self.branch}", headers=gh_headers(self.token))
        if resp.status_code == 200:
            return
        if resp.status_code != 404:
            resp.raise_for_status()
        h = gh_headers(self.token)
        tree = requests.post(f"{self.base}/git/trees", headers=h, timeout=GH_TIMEOUT,
                             json={"tree": [{"path": "README.md", "mode": "100644", "type": "blob",
                                             "content": "State of `scripts/ledger.py`. Written by code only.\n"}]})
        tree.raise_for_status()
        commit = requests.post(f"{self.base}/git/commits", headers=h, timeout=GH_TIMEOUT,
                               json={"message": "ledger: start", "tree": tree.json()["sha"], "parents": []})
        commit.raise_for_status()
        requests.post(f"{self.base}/git/refs", headers=h, timeout=GH_TIMEOUT,
                      json={"ref": f"refs/heads/{self.branch}", "sha": commit.json()["sha"]}).raise_for_status()


# ---------------------------------------------------------------------------
# Collecting failed jobs
# ---------------------------------------------------------------------------

def list_runs(token: str, workflow: str, since: datetime, until: datetime) -> list[dict]:
    """The monitored runs of *workflow* created in [since, until], with the monitor's event and
    branch filters."""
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
        if len(batch) < 100:
            return runs
        if len(runs) >= 1000:
            # The API returns at most 1,000 runs for a filtered query; the oldest are cut.
            log.warning("%s: 1,000 runs since %s, the API's limit; older runs are not read", workflow, since)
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


def record_job(token: str, workflow: str, run: dict, job: dict) -> dict | None:
    """A failed job as the ledger keeps it, or None when its log could not be read now: the job
    is left unrecorded, so a later tick reads it again."""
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
        "aggregator": job.get("name") in AGGREGATOR_JOBS.get(workflow, ()),
    }
    raw = ""
    cache = Path(os.environ["LEDGER_LOG_CACHE"]) / f"{job['id']}.log" if os.environ.get("LEDGER_LOG_CACHE") else None
    if cache and cache.exists():
        raw = cache.read_text(encoding="utf-8")
    elif job.get("runner_name") and not is_runner_lost(job):
        # A cancelled job that got a runner may have run tests (and failed some) before the cancel.
        try:
            raw = download_job_logs(token, job["id"], repo)
        except requests.RequestException as e:
            raw = f"{LOG_UNAVAILABLE}: {e}]"
        if raw.startswith(LOG_UNAVAILABLE):
            log.warning("no log for job %s yet: %s", job["id"], raw[:200])
            return None
        if cache:
            cache.parent.mkdir(parents=True, exist_ok=True)
            cache.write_text(raw, encoding="utf-8")
    if raw:
        res = parse_job_log(raw).to_dict()
        rec.update({k: res[k] for k in ("failures", "passed_on_retry", "extraction", "missing", "commit", "image")})
        if not res["failures"]:
            errors = [line.split("##[error]", 1)[1].strip() for line in raw.splitlines() if "##[error]" in line]
            rec["error"] = {**job_error(job, res), "excerpt": errors[-1][:300] if errors else "",
                            "infra": classify_infra(errors[-5:])}
    else:
        rec["error"] = {**job_error(job, None), "excerpt": "", "infra": None}
    return rec


def collect(token: str, store, since: datetime, until: datetime, workflows=MONITORED_WORKFLOWS) -> int:
    """Record every failed job of *workflows* that finished in [since, until]. Returns how many
    jobs were added. Each workflow's jobs are written as soon as it is read, and a run or job
    that cannot be read is skipped (and read again next tick), so one error loses nothing else."""
    days: dict[str, list] = {}  # day -> [jobs, version]
    added = 0
    for workflow in workflows:
        repo = workflow_repo(workflow)[0]
        try:
            runs = list_runs(token, workflow, since - timedelta(hours=LOOKBACK_HOURS), until)
        except requests.RequestException as e:
            log.error("cannot list runs of %s: %s", workflow, e)
            continue
        touched = set()
        for run in runs:
            if _time(run.get("updated_at")) < since:
                continue  # nothing in it changed since the window opened
            try:
                jobs = run_jobs(token, repo, run["id"])
            except requests.RequestException as e:
                log.error("cannot list the jobs of run %s: %s", run["id"], e)
                continue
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
                try:
                    rec = record_job(token, workflow, run, job)
                except Exception as e:  # one unreadable job must not lose the others
                    log.exception("cannot record job %s: %s", job["id"], e)
                    continue
                if rec:
                    days[day][0][str(job["id"])] = rec
                    touched.add(day)
                    added += 1
        for day in sorted(touched):
            days[day][1] = store.put(f"jobs/{day}.json", days[day][0], days[day][1],
                                     f"ledger: {workflow} jobs of {day}") or None
    return added


def _time(value: str | None) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")) if value else datetime.min.replace(tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# Incidents and problems
# ---------------------------------------------------------------------------

def incident_keys(job: dict) -> list[tuple[str, dict]]:
    """(key, facts) for each incident a failed job shows: one per failed test, or one for the
    job itself when its log names no test (keyed by the job's name without its partition and
    by what went wrong)."""
    out = []
    if job.get("aggregator"):
        return out
    for f in job["failures"]:
        key = "::".join(x for x in (job["repo"], f["file"], f["name"]) if x)
        if f.get("context"):
            key += f" @{f['context']}"
        out.append((key, {"file": f["file"], "name": f["name"], "context": f.get("context", ""),
                          "error": f.get("error", "")}))
    if not job["failures"]:
        err = job.get("error") or {}
        what = err.get("infra") or err.get("kind") or "failed"
        if err.get("kind") == "step-failed" and err.get("steps"):
            what = f"step {err['steps'][-1]}"
        key = f"{job['repo']}::job:{job_base(job['name'])}::{what}"
        out.append((key, {"file": "", "name": "", "context": "", "error": err.get("excerpt", ""), "job_level": what}))
    return out


def job_base(name: str) -> str:
    """A job's name without its partition and runner: jobs of one suite are one place a test runs."""
    j = parse_job_name(name)
    keep = [p for p in j.params if not p.startswith("linux-") and not p.isdigit()]
    return f"{j.base} ({', '.join(keep)})" if keep else j.base


def signature(error: str) -> str:
    """An error with its numbers, addresses and quoted values taken out, or "" when it says
    nothing about the cause."""
    e = (error or "").strip()
    if _GENERIC_ERROR_RE.match(e):
        return ""
    return _VOLATILE_RE.sub("_", e)[:200]


def build_incidents(jobs: list[dict]) -> dict[str, dict]:
    incidents: dict[str, dict] = {}
    for job in sorted(jobs, key=lambda j: j.get("completed_at") or ""):
        for key, facts in incident_keys(job):
            inc = incidents.setdefault(key, {
                "key": key, "repo": job["repo"], **{k: v for k, v in facts.items() if k != "error"},
                "first_seen": job["completed_at"], "jobs": [], "runs": [], "workflows": [], "errors": [],
                "commits": [], "images": [],
            })
            inc["last_seen"] = job["completed_at"]
            for field, value in (("jobs", job["job_id"]), ("runs", job["run_id"]), ("workflows", job["workflow"]),
                                 ("errors", facts["error"][:300]), ("commits", job.get("commit") or job.get("head_sha")),
                                 ("images", job.get("image"))):
                if value and value not in inc[field]:
                    inc[field].append(value)
            inc["errors"] = inc["errors"][-3:]
    return incidents


def group_problems(incidents: dict[str, dict], previous: dict[str, dict] | None = None) -> dict[str, dict]:
    """Group incidents into problems: tests of one file are one problem, and so are tests that
    fail with the same specific error (a missing attribute, a bad import) anywhere. Job-level
    incidents group by what went wrong and where. A problem keeps the ID it had before (the
    oldest one when two merge), so its ID holds from tick to tick."""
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

    by: dict[tuple, str] = {}
    for key, inc in incidents.items():
        anchors = []
        if inc.get("file"):
            anchors.append(("file", inc["repo"], inc["file"], inc.get("context", "")))
        sig = next((s for e in inc["errors"] if (s := signature(e))), "")
        if sig and inc.get("file"):
            anchors.append(("error", inc["repo"], sig, inc.get("context", "")))
        for a in anchors:
            if a in by:
                union(key, by[a])
            else:
                by[a] = key
    old = {k: pid for pid, p in (previous or {}).items() for k in p["incidents"]}
    groups: dict[str, list[str]] = {}
    for key in incidents:
        groups.setdefault(find(key), []).append(key)
    previous = previous or {}
    # An old ID goes to the group that holds most of its incidents (the oldest ID when a group
    # holds several); a group left without one gets a new ID. So a split keeps every incident,
    # and a merge keeps the oldest ID and every old ID's links.
    claims: dict[str, list] = {}
    for gi, keys in enumerate(groups.values()):
        for pid in {old[k] for k in keys if k in old}:
            claims.setdefault(pid, []).append((sum(1 for k in keys if old.get(k) == pid), -gi, gi))
    owner = {pid: max(c)[2] for pid, c in claims.items()}
    problems = {}
    for gi, keys in enumerate(groups.values()):
        keys.sort()
        mine = sorted((pid for pid, g in owner.items() if g == gi), key=lambda pid: (previous[pid]["first_seen"], pid))
        pid = mine[0] if mine else "P" + hashlib.sha1(keys[0].encode()).hexdigest()[:6]
        olds = [previous[p] for p in mine]
        incs = [incidents[k] for k in keys]
        fixes = [p["fix_pr"] for p in olds if p.get("fix_pr")]
        problems[pid] = {
            "id": pid, "incidents": keys, "merged_ids": mine[1:],
            "first_seen": min(i["first_seen"] for i in incs), "last_seen": max(i["last_seen"] for i in incs),
            "jobs": sorted({j for i in incs for j in i["jobs"]}),
            "fix_pr": next((f for f in fixes if f.get("source") == "code"), fixes[0] if fixes else None),
            "suspect": next((p["suspect"] for p in olds if p.get("suspect")), None),
            "report_ids": sorted({r for p in olds for r in p.get("report_ids") or []}),
        }
    return problems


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
             "problems": group_problems(incidents, previous)}
    state["_version"] = store.put("problems.json", state, version, "ledger: problems") or None
    return state


# ---------------------------------------------------------------------------
# Links to the daily report (imported, shadow phase only)
# ---------------------------------------------------------------------------

def link_report(state: dict, report_problems) -> None:
    """Record, for each ledger problem, the daily report's problems that share a job and name
    one of its test files (or name none), with their suspect and fix PR, marked as coming
    from the report: the agents' interpretation is not the ledger's own yet."""
    inc = state["incidents"]
    for p in state["problems"].values():
        files = {inc[k]["file"] for k in p["incidents"] if inc[k].get("file")}
        jobs = set(p["jobs"])
        hits = []
        for rp in report_problems:
            if not jobs & {j["job_id"] for j in rp.jobs}:
                continue
            named = {f for f, _ in rp.tests}
            # A job-level problem matches only a report problem that names no test either.
            if (not files and not named) or (files and not named) or any(
                    same_file(a, b) for a in files for b in named):
                hits.append(rp)
        if not hits:
            continue
        p["report_ids"] = sorted({rp.id for rp in hits} | set(p.get("report_ids") or []))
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
    added = collect(token, store, since, until, workflows)
    state = update_problems(store, until)
    try:  # the link is for comparison only; it must not stop the ledger
        issue = args.report_issue or _daily_issue(token, bot_repo, until)
        if issue:
            from autofix_select import load_problems
            link_report(state, load_problems(token, bot_repo, issue))
            version = state.pop("_version", None)
            store.put("problems.json", state, version, f"ledger: link daily issue #{issue}")
    except Exception as e:
        log.warning("could not link the daily issue: %s", e)
    log.info("added %d jobs; %d incidents, %d problems", added, len(state["incidents"]), len(state["problems"]))
    return 0


def _parse_when(value: str, now: datetime) -> datetime:
    t = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def _daily_issue(token: str, bot_repo: str, when: datetime) -> int | None:
    from monitor_ci import find_daily_issue
    return find_daily_issue(token, bot_repo, f"{when:%Y-%m-%d}")


if __name__ == "__main__":
    sys.exit(main())
