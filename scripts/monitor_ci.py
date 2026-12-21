#!/usr/bin/env python3
"""
amd-bot Cron CI Monitor for sglang.

Monitors specified CI workflows, fetches full logs from failed jobs,
analyzes them with Claude, and posts/updates daily summary comments
on GitHub issues.

Each workflow gets ONE comment in the daily issue, updated via PATCH as
new failures are discovered.  In-progress runs are monitored so that
already-failed jobs can be analyzed immediately, without waiting for the
entire workflow to finish.

Within a daily issue, deduplication is achieved by embedding processed job
IDs in the comment body as an HTML comment:
  <!-- processed_job_ids: 111,222,333 -->
Each cron run reads this metadata before analyzing, ensuring no job is
analyzed twice that day. Across UTC-day rollovers, retained local state is
used to reuse an earlier analysis when the current lookup returns the exact
same GitHub job ID.

Runs as a one-shot process triggered by GitHub Actions workflow_dispatch
(every hour from runner-1's entrypoint.sh dispatch loop).
"""

import argparse
import json
import logging
import os
import re
import sys
import time
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

import auto_rerun
from utils import (
    REPO,
    analyze_job_api,
    analyze_job_with_agent,
    claude_code_available,
    create_agent_worktree,
    create_anthropic_client,
    create_github_issue,
    cross_job_analysis,
    delete_comment,
    ensure_sglang_repo,
    ensure_source_repo,
    get_failed_jobs,
    get_run_jobs,
    gh_get,
    gh_headers,
    is_gate_job,
    post_comment,
    remove_agent_worktree,
    update_comment,
    workflow_repo,
)

log = logging.getLogger("ci-monitor")

# Listed in priority order, which is also the order the reports appear in the
# daily issue (see order_workflow_comments): Docker image builds, PR test,
# nightly, disagg, Nightly Benchmark, Miles, AITER Scout, then other repos'
# workflows, named ``owner/repo/<file>`` (see utils.workflow_repo).
MONITORED_WORKFLOWS = [
    "release-docker-amd-rocm10.yml",
    "release-docker-amd-rocm720-nightly.yml",
    "release-docker-amd-gfx1151-nightly.yml",
    "release-docker-amd-miles-rocm10-nightly.yml",
    "release-docker-amd-miles-rocm724-nightly.yml",
    "pr-test-amd.yml",
    "nightly-test-amd.yml",
    "nightly-amd-mi355x-disagg.yml",
    # InferenceX AgentX curves and fixed-length throughput benches on MI35x
    # perf-bench nodes: reported, not gated.
    "nightly-benchmark-amd.yml",
    # Miles: analysed against the image's radixark/miles and sglang commits
    # (utils.prepare_miles_context), not the run's.
    "nightly-test-amd-miles-rocm10.yml",
    "nightly-test-amd-miles-rocm10-mi30x.yml",
    "amd-aiter-scout.yml",
    # sgl-amd-mono's nightly: the repo at the run's commit, tested on the
    # newest SGLang ROCm image.
    "sgl-project/sgl-amd-mono/nightly-amd.yml",
    # sgl-amd-mono's PR test: one run per PR (PER_PR_WORKFLOWS).
    "sgl-project/sgl-amd-mono/pr-test-amd.yml",
    # radixark/miles' own PR test, scheduled on main: the repo at the run's
    # commit, on the Miles image the sglang Miles builds publish.
    "radixark/miles/pr-test-rocm.yml",
]

# Order of the jobs within a workflow's report: first by the ROCm version in
# the job name, then by job-name prefix. Versions and prefixes not listed come
# last; ties keep name order. pr-test-amd.yml's default ``rocm_version``
# (what PRs run) goes first, so update this when upstream changes it.
ROCM_REPORT_ORDER = {
    "pr-test-amd.yml": ["rocm10", "rocm724", "rocm720"],
}
JOB_REPORT_ORDER = {
    "pr-test-amd.yml": [
        ("stage-a-",),
        ("stage-b-",),
        ("stage-c-",),
        ("sgl-kernel-", "jit-kernel-"),
        ("multimodal-",),
    ],
}

# Most monitored workflows are analyzed only when triggered by ``schedule``
# so the daily report is not polluted by ad-hoc / debug runs. AITER Scout is
# the deliberate exception: both its scheduled and manually-dispatched runs
# are release-scout signals and belong in the CI monitor.
UNFILTERED_EVENT_WORKFLOWS = {"amd-aiter-scout.yml"}

# Workflows with no scheduled runs: each run tests one PR, started by a label
# (pull_request_target) or by hand, so every event and branch counts. Their
# runs test different code, so they get no cross-run pattern summary.
PER_PR_WORKFLOWS = {"sgl-project/sgl-amd-mono/pr-test-amd.yml"}

# Workflows that publish a cross-run pattern summary. This is independent of
# event filtering: AITER Scout includes manual runs but still needs history.
CROSS_RUN_SUMMARY_WORKFLOWS = set(MONITORED_WORKFLOWS) - PER_PR_WORKFLOWS


def workflow_event_filter(workflow_file: str) -> str | None:
    """Return the GitHub Actions event filter for a monitored workflow."""
    if workflow_file in UNFILTERED_EVENT_WORKFLOWS | PER_PR_WORKFLOWS:
        return None
    return "schedule"


def workflow_branch_filter(workflow_file: str, branch: str) -> str | None:
    """The branch a monitored workflow's runs are read from (None: any)."""
    return None if workflow_file in PER_PR_WORKFLOWS else branch


# A skipped run (a label that does not start the PR test) has no failed job.
SUCCESS_CONCLUSIONS = {"success", "skipped"}
UNFINISHED_RUN_STATUSES = ("in_progress", "queued", "waiting", "requested", "pending")
# AMD runs often last 20-40 h (MI35x jobs queue for a day; pr-test-amd 40503413710
# took 41 h), so a run stays in view while unfinished, up to this age.
MAX_RUN_AGE_HOURS = 72

STATE_FILE = Path(__file__).parent.parent / ".state" / "ci_monitor.json"
# Days of per-job analyses kept for reuse; covers MAX_RUN_AGE_HOURS, so a job
# of a long run is not analysed again on each new day.
STATE_DAYS_KEPT = 4
MAX_PARALLEL_JOBS = 3


def _agent_parallel() -> int:
    """Max parallel Claude Code agents per run. Configurable via AGENT_PARALLEL."""
    try:
        return max(1, int(os.environ.get("AGENT_PARALLEL", "3")))
    except ValueError:
        return 3

_PROCESSED_IDS_RE = re.compile(r"<!-- processed_job_ids: ([\d,]+) -->")
_PART_RE = re.compile(r"<!-- ci-monitor-part: (\d+)/(\d+) -->")

COMMENT_MAX_BYTES = 60000
# Workflows whose per-job analyses run with JOB_ANALYSES=off too. The AITER Scout's report says of
# each failure whether the Scout's newer AITER caused it (aiter-caused, pre-existing or unclear),
# which the AMD CI dashboard reads as the Scout's verdict. Telling that apart takes the agents'
# reading of commits and branches (the Scout's branch can be older than main and fail what main
# has fixed), which the ledger's code does not do. It runs once a week.
AGENT_REPORTS = {"amd-aiter-scout.yml"}
# The footer of a report rendered from the CI ledger (JOB_ANALYSES=off, ledger_reports.py).
LEDGER_METHOD = "the CI ledger and the daily summary's notes (no per-job agent)"
# Ends a job's block rendered from the CI ledger: no agent analysed that job.
LEDGER_MARKER = "<!-- ledger-report -->"
# Part 1 of a report holds its header, Summary and job table: GitHub takes 65,536 characters.
JOB_TABLE_MAX_CHARS = 20000
# What changes in a report from one run to the next when nothing else did.
_VOLATILE_LINE_RE = re.compile(
    r"^\*\*Last scanned \(UTC\)\*\*:.*$|^\*Generated by amd-bot using .*\(last updated: .*\)\*$", re.MULTILINE,
)


def _from_ledger(ja: dict) -> bool:
    """Whether a job's block was rendered from the CI ledger (``LEDGER_MARKER``): no agent analysed
    the job, so with the analyses on it is analysed, and its analysis takes the block's place."""
    return LEDGER_MARKER in (ja.get("analysis") or "")


def _same_report(parts: list[str], comments: list[dict]) -> bool:
    """Whether *comments* already hold *parts*, scan and update times aside."""
    def norm(text: str) -> str:
        return _VOLATILE_LINE_RE.sub("", text or "").strip()
    return len(parts) == len(comments) and all(norm(p) == norm(c.get("body")) for p, c in zip(parts, comments))


# ---------------------------------------------------------------------------
# State management (local cache only — GitHub comment is source of truth)
# ---------------------------------------------------------------------------

def load_state() -> dict:
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text())
    return {"daily_comments": {}}


def save_state(state: dict):
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    dc = state.get("daily_comments", {})
    if len(dc) > STATE_DAYS_KEPT:
        for d in sorted(dc.keys())[:-STATE_DAYS_KEPT]:
            del dc[d]
    STATE_FILE.write_text(json.dumps(state, indent=2))


def get_daily_state(state: dict, date_str: str) -> dict:
    dc = state.setdefault("daily_comments", {})
    if date_str not in dc:
        dc[date_str] = {"issue_number": None, "workflows": {}}
    return dc[date_str]


def get_workflow_state(daily: dict, workflow_file: str) -> dict:
    wfs = daily.setdefault("workflows", {})
    if workflow_file not in wfs:
        wfs[workflow_file] = {
            "comment_id": None,
            "overflow_ids": [],
            "cross_run_comment_id": None,
            "owned": False,
            "job_analyses": [],
            "last_pending_count": 0,
        }
    wfs[workflow_file].setdefault("overflow_ids", [])
    wfs[workflow_file].setdefault("cross_run_comment_id", None)
    return wfs[workflow_file]


def get_prior_analyses_by_job_id(
    state: dict,
    workflow_file: str,
    current_date: str,
) -> dict[int, dict]:
    """Index reusable analyses from earlier UTC-day state by exact job ID.

    The current GitHub lookup remains responsible for deciding which jobs are
    in the active lookback window. This cache only avoids asking the agent to
    analyze the same immutable GitHub job again after the daily state rolls
    over. Later saved dates win if the same job appears more than once.
    """
    reusable: dict[int, dict] = {}
    daily_comments = state.get("daily_comments", {})
    if not isinstance(daily_comments, dict):
        return reusable

    for date_str in sorted(daily_comments):
        if date_str >= current_date:
            continue
        daily = daily_comments.get(date_str)
        if not isinstance(daily, dict):
            continue
        workflow_state = daily.get("workflows", {}).get(workflow_file, {})
        if not isinstance(workflow_state, dict):
            continue
        for analysis in workflow_state.get("job_analyses", []):
            if not isinstance(analysis, dict) or not _is_usable_per_job_analysis(
                analysis.get("analysis")
            ) or _from_ledger(analysis):
                continue
            try:
                job_id = int(analysis.get("job_id", 0))
            except (TypeError, ValueError):
                continue
            if job_id > 0:
                reusable[job_id] = analysis

    return reusable


# ---------------------------------------------------------------------------
# GitHub API helpers
# ---------------------------------------------------------------------------

def get_workflow_runs(
    token: str,
    workflow_file: str,
    hours_back: int = 24,
    max_runs: int = 5,
    branch: str | None = "main",
    event: str | None = None,
) -> list[dict]:
    """The runs whose failed jobs may need analysing, unfinished runs first.

    - Every unfinished run (in progress, queued, ...) created in the last
      ``MAX_RUN_AGE_HOURS``, so a job that fails long after its run started is
      still seen. Their already-failed jobs are analysed without waiting for
      the rest of the run.
    - Completed non-success runs that finished in the last ``hours_back``
      (by ``updated_at``, not creation), newest first, at most ``max_runs``.
      The cap never drops an unfinished run.
    """
    now = datetime.now(timezone.utc)
    finished_since = now - timedelta(hours=hours_back)
    created_since = now - timedelta(hours=max(hours_back, MAX_RUN_AGE_HOURS))
    repo, file = workflow_repo(workflow_file)
    url = f"https://api.github.com/repos/{repo}/actions/workflows/{file}/runs"
    base_params = {
        "per_page": 100,
        "created": f">={created_since.strftime('%Y-%m-%dT%H:%M:%SZ')}",
    }
    if branch:
        base_params["branch"] = branch
    if event:
        base_params["event"] = event

    def fetch(status: str) -> list[dict]:
        resp = gh_get(url, headers=gh_headers(token), params={**base_params, "status": status})
        resp.raise_for_status()
        return resp.json().get("workflow_runs", [])

    unfinished: list[dict] = []
    seen_ids: set[int] = set()
    for status in UNFINISHED_RUN_STATUSES:
        for r in fetch(status):
            if r["id"] not in seen_ids and r.get("status") != "completed":
                seen_ids.add(r["id"])
                unfinished.append(r)

    finished = [
        r for r in fetch("completed")
        if r["id"] not in seen_ids
        and r.get("conclusion") not in SUCCESS_CONCLUSIONS
        and _parse_time(r.get("updated_at")) >= finished_since
    ]
    finished.sort(key=lambda r: r.get("updated_at") or "", reverse=True)
    return unfinished + finished[:max_runs]


def _parse_time(value: str | None) -> datetime:
    if not value:
        return datetime.min.replace(tzinfo=timezone.utc)
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _finished_since(job: dict, since: datetime) -> bool:
    """Whether a finished job ended at or after *since* (no end time: assume it did)."""
    return not job.get("completed_at") or _parse_time(job["completed_at"]) >= since




def get_pending_job_info(token: str, run_id: int, repo: str = REPO) -> dict:
    """Count still-running jobs in a workflow run."""
    jobs = get_run_jobs(token, run_id, repo)
    running = [j for j in jobs if j.get("status") != "completed"]
    return {"count": len(running), "run_id": run_id}


# ---------------------------------------------------------------------------
# GitHub comment dedup helpers
# ---------------------------------------------------------------------------

def get_issue_comments(token: str, bot_repo: str, issue_number: int) -> list[dict]:
    """Fetch all comments on an issue, oldest first, across every page."""
    url = f"https://api.github.com/repos/{bot_repo}/issues/{issue_number}/comments"
    comments: list[dict] = []
    page = 1
    while True:
        resp = gh_get(
            url, headers=gh_headers(token), params={"per_page": 100, "page": page},
        )
        resp.raise_for_status()
        batch = resp.json()
        comments.extend(batch)
        if len(batch) < 100:
            return comments
        page += 1


def extract_processed_ids_from_comments(
    comments: list[dict], workflow_file: str,
) -> set[int]:
    """Scan ALL comments for a workflow and return the union of processed job IDs."""
    marker = f"## `{workflow_file}`"
    all_ids: set[int] = set()
    for comment in comments:
        body = comment.get("body", "")
        if marker in body:
            match = _PROCESSED_IDS_RE.search(body)
            if match:
                all_ids.update(int(x) for x in match.group(1).split(",") if x)
    return all_ids


# Strict per-job details block — every recoverable block MUST be emitted by
# ``_render_per_job_block`` and carries the job_id / run_url / started_at as
# HTML attributes on the <details> tag. We deliberately do NOT scan loose
# markdown table rows (the previous heuristic over-matched 4-column tables
# inside agent-generated analysis text — cluster summaries, hypothesis
# tables, failed-test lists — and produced fake job entries with job_id=0
# that snowballed into 800+ comment parts; see issue 42 postmortem).
_DETAILS_BLOCK_RE = re.compile(
    r'<details\s+data-job-id="(\d+)"\s+data-run-url="([^"]*)"\s+'
    r'data-started-at="([^"]*)">\s*'
    r'<summary><b>(.+?)</b> — failed step\(s\): (.+?)</summary>'
    r'\s*\n(.*?)\n</details>',
    re.DOTALL,
)


def find_workflow_comment(
    comments: list[dict], workflow_file: str,
) -> dict | None:
    """Find the most recent main (part 1) comment for a workflow.

    Returns comment dict or None. Prefers explicit part-1 markers; falls back
    to any workflow comment (legacy single-comment format) when no part
    markers are found.
    """
    marker = f"## `{workflow_file}`"
    legacy_fallback: dict | None = None
    for comment in reversed(comments):
        body = comment.get("body", "")
        if marker not in body:
            continue
        part_m = _PART_RE.search(body)
        if part_m is None:
            if legacy_fallback is None:
                legacy_fallback = comment
            continue
        if int(part_m.group(1)) == 1:
            return comment
    return legacy_fallback


def find_workflow_comment_parts(
    comments: list[dict], workflow_file: str,
) -> tuple[dict | None, list[dict]]:
    """Return (main_comment, overflow_comments) for a workflow.

    - main_comment: part 1 (or legacy single comment with no part marker).
    - overflow_comments: parts 2..N, sorted by part index.
    """
    marker = f"## `{workflow_file}`"
    main: dict | None = None
    legacy: dict | None = None
    overflows: list[tuple[int, dict]] = []
    for comment in comments:
        body = comment.get("body", "")
        if marker not in body:
            continue
        part_m = _PART_RE.search(body)
        if part_m is None:
            if legacy is None:
                legacy = comment
            continue
        part_idx = int(part_m.group(1))
        if part_idx == 1:
            if main is None or comment["id"] < main["id"]:
                main = comment
        else:
            overflows.append((part_idx, comment))
    if main is None:
        main = legacy
    overflows.sort(key=lambda t: (t[0], t[1]["id"]))
    return main, [c for _, c in overflows]


def parse_job_analyses_from_comment(body: str) -> list[dict]:
    """Reconstruct job_analyses list from one or more concatenated comment bodies.

    Strictly iterates ``<details data-job-id="...">`` blocks emitted by
    ``_render_per_job_block``. Each block is self-contained: ``job_id``,
    ``run_url`` and ``started_at`` come from HTML attributes on the
    ``<details>`` tag itself (not from a sibling table row), and the
    ``analysis`` text is the inner content. Blocks without the
    ``data-job-id`` attribute (legacy comments emitted before the strict
    format) are intentionally ignored — they are not recoverable, but
    ``extract_processed_ids_from_comments`` continues to dedup against
    their ``processed_job_ids`` marker so no job is re-analyzed; the next
    cron run simply re-renders today's analyses in the new format.

    Callers with multi-part comments should concatenate their bodies
    before invoking this helper.
    """
    analyses: list[dict] = []
    seen_ids: set[int] = set()
    for m in _DETAILS_BLOCK_RE.finditer(body):
        job_id_str, run_url, started_at, job_name, failed_steps_str, analysis = m.groups()
        try:
            job_id = int(job_id_str)
        except ValueError:
            continue
        if job_id == 0 or job_id in seen_ids:
            continue
        seen_ids.add(job_id)
        failed_steps = (
            [s.strip() for s in failed_steps_str.split(",")]
            if failed_steps_str.strip() and failed_steps_str.strip() != "N/A"
            else []
        )
        started = started_at.strip() or None
        analyses.append({
            "run_url": run_url.strip(),
            "job_name": job_name.strip(),
            "job_id": job_id,
            "started_at": started,
            "failed_steps": failed_steps,
            "analysis": analysis.strip(),
        })

    return analyses


# ---------------------------------------------------------------------------
# Daily issue management
# ---------------------------------------------------------------------------

def find_daily_issue(token: str, bot_repo: str, date_str: str) -> int | None:
    """Find the daily CI monitoring issue if it exists. Returns issue number or None."""
    url = f"https://api.github.com/repos/{bot_repo}/issues"
    params = {"state": "open", "labels": "ci-monitor", "per_page": 50}
    resp = gh_get(url, headers=gh_headers(token), params=params)
    resp.raise_for_status()

    title = f"[CI Monitor] Daily Report - {date_str}"
    for issue in resp.json():
        if issue["title"] == title:
            return issue["number"]
    return None


DAILY_SUMMARY_PLACEHOLDER_START = "<!-- daily-cross-workflow-summary:start -->"
DAILY_SUMMARY_PLACEHOLDER_END = "<!-- daily-cross-workflow-summary:end -->"


def _initial_issue_body(date_str: str) -> str:
    """Render the initial daily-issue body, with a summary placeholder block.

    The placeholder is delimited by HTML markers so that
    ``daily_cross_workflow_summary.py`` can PATCH the rendered Daily
    Cross-Workflow Summary in place without disturbing the rest of the
    body. This is what lets the summary be pinned at the very top of the
    issue (as opposed to being posted as a comment that always lands below
    earlier per-workflow comments).
    """
    wf_list = "\n".join(f"- `{w}`" for w in MONITORED_WORKFLOWS)
    return (
        f"{DAILY_SUMMARY_PLACEHOLDER_START}\n"
        f"_The Daily Cross-Workflow Summary will appear here once the "
        f"first scan completes (typically within one hour of the first run "
        f"finishing)._\n"
        f"{DAILY_SUMMARY_PLACEHOLDER_END}\n\n"
        f"---\n\n"
        f"## CI Monitor — {date_str}\n\n"
        f"**Repo**: [{REPO}](https://github.com/{REPO})\n\n"
        f"**Monitored Workflows**:\n"
        f"{wf_list}\n\n"
        f"*Per-workflow failure reports, while the per-job analyses run, are appended as comments "
        f"below; the Daily Cross-Workflow Summary is rendered above this section.*\n"
    )


def find_or_create_daily_issue(
    token: str, bot_repo: str, date_str: str
) -> tuple[int, bool]:
    """Find or create the daily CI monitoring issue. Returns (number, created)."""
    existing = find_daily_issue(token, bot_repo, date_str)
    if existing is not None:
        return existing, False

    title = f"[CI Monitor] Daily Report - {date_str}"
    body = _initial_issue_body(date_str)
    issue = create_github_issue(
        token, title, body, labels=["ci-monitor"], repo=bot_repo
    )
    return issue["number"], True


# ---------------------------------------------------------------------------
# Comment rendering
# ---------------------------------------------------------------------------

_FIRST_HEADING_RE = re.compile(r"^#{1,6}\s", re.MULTILINE)

# Anchors that mark the START of the canonical report body for each
# generated artefact. Used by ``_extract_report`` to discard LLM
# preamble and intermediate drafts and keep only the final version,
# even when the model writes its report multiple times in the same
# turn (a real production failure mode — see issue 41 comment 4277196502
# which contained 12 copies of `**Counts**:` in one cross-summary).
_CROSS_SUMMARY_ANCHOR_RE = re.compile(r"^\*\*Counts\*\*:\s", re.MULTILINE)
_PER_JOB_ANCHOR_RE = re.compile(r"^###\s+Commit Info\b", re.MULTILINE)
_DAILY_SUMMARY_ANCHOR_RE = re.compile(r"^#\s+Daily Cross-Workflow Summary\b", re.MULTILINE)

# Marks a part-1 comment whose Summary was not refreshed because the
# cross-job agent failed; the next run retries the summary when it sees it.
CROSS_STALE_MARKER = "<!-- ci-monitor-cross-job-stale -->"
_STALE_NOTE_RE = re.compile(re.escape(CROSS_STALE_MARKER) + r"\n[^\n]*\n*")
# The Summary section of a published part-1 comment, as rendered by
# ``render_workflow_comment_parts``.
_PUBLISHED_SUMMARY_RE = re.compile(
    r"^### Summary\n\n(.*?)\n\n---\n\n\| Job \| Failed Steps \| Started \|",
    re.MULTILINE | re.DOTALL,
)


def _strip_llm_preamble(text: str) -> str:
    """Drop any LLM "thinking aloud" prose before the first markdown heading.

    Used as a *fallback* by ``_extract_report`` when no anchor is found.
    Claude Code occasionally streams reasoning text (e.g. "Now I have
    all the evidence, let me write the report.") before the actual
    report. Stripping anything before the first ``^#{1,6}\\s`` heading
    removes that noise.

    NOTE: This function does NOT recognise ``**Counts**:`` (bold marker,
    not a heading) as a valid start of report. For outputs that start
    with ``**Counts**:`` rather than a ``#`` heading, prefer
    ``_extract_report`` with ``_CROSS_SUMMARY_ANCHOR_RE`` so the
    Counts line + table aren't accidentally trimmed when a later
    ``### Cluster:`` heading is found first.

    Returns the input untouched when no heading is present so very
    short outputs are preserved.
    """
    if not text:
        return text
    body = text.lstrip()
    m = _FIRST_HEADING_RE.search(body)
    if m and m.start() > 0:
        return body[m.start():]
    return body


def _keep_last_section(text: str, anchor_re: re.Pattern) -> str:
    """Trim text to start at the LAST occurrence of ``anchor_re``.

    Discards every byte before the final anchor match — that captures
    BOTH (a) LLM "thinking aloud" preamble and (b) intermediate drafts
    that the model emitted before re-writing the report cleanly. The
    final draft is always the last one, so keeping from the last anchor
    to end-of-text yields exactly the canonical report (including
    everything that follows the anchor: tables, cluster details,
    suggested triage order, …).

    Returns text unchanged if the anchor is absent — callers should
    use ``_extract_report`` to combine this with a heading-based
    fallback for malformed outputs.
    """
    if not text:
        return text
    matches = list(anchor_re.finditer(text))
    if not matches:
        return text
    return text[matches[-1].start():]


def _extract_report(text: str, anchor_re: re.Pattern) -> str:
    """Extract the canonical report body from raw LLM output.

    The combined recipe used at every render site:

      1. If the anchor is present anywhere in *text*, trim to the LAST
         occurrence. Handles both the well-behaved single-pass case
         (anchor preceded by a small preamble) and the multi-draft
         pathological case (anchor appearing 12+ times — see
         ``_CROSS_SUMMARY_ANCHOR_RE`` docstring above).
      2. If the anchor is absent (LLM didn't follow the required
         format), fall back to ``_strip_llm_preamble`` which drops
         everything before the first ``#`` heading.

    This ordering is crucial: applying ``_strip_llm_preamble`` first
    can lose the ``**Counts**:`` line (it's not a heading) and trim
    past the first ``### Cluster:`` heading instead, dropping the
    Summary table.
    """
    if anchor_re.search(text):
        return _keep_last_section(text, anchor_re)
    return _strip_llm_preamble(text)


def _is_usable_per_job_analysis(raw_analysis: object) -> bool:
    """Match the renderer's definition of a complete per-job analysis."""
    if not isinstance(raw_analysis, str):
        return False
    analysis_text = _extract_report(raw_analysis.strip(), _PER_JOB_ANCHOR_RE)
    return bool(
        len(analysis_text) >= 200
        and not analysis_text.lower().startswith(
            (
                "stub",
                "analysis failed",
                "agent timed out",
                "**analysis did not complete.**",
            )
        )
    )


def _render_per_job_block(ja: dict) -> str:
    """Render a single <details> block for one job analysis."""
    job_id = ja.get("job_id", 0)
    run_url = ja.get("run_url", "")
    job_log_url = (
        f"{run_url.rstrip('/')}/job/{job_id}" if run_url and job_id else ""
    )

    raw_analysis = (ja.get("analysis") or "").strip()
    analysis_text = _extract_report(raw_analysis, _PER_JOB_ANCHOR_RE)
    stub_marker = not _is_usable_per_job_analysis(raw_analysis)

    if stub_marker:
        summary_suffix = " — ⚠️ analysis failed"
        started = ja.get("started_at") or "N/A"
        failed_steps_line = ", ".join(ja["failed_steps"]) or "N/A"
        details_body = (
            "**Analysis did not complete.** The per-job agent produced no "
            "usable output (likely a timeout, log download failure, or "
            "subprocess crash). Manual triage required.\n\n"
            f"- **Run**: [{run_url}]({run_url})\n"
            f"- **Job log**: [{job_log_url}]({job_log_url})\n"
            f"- **Job ID**: `{job_id}`\n"
            f"- **Failed step(s)**: {failed_steps_line}\n"
            f"- **Started (UTC)**: {started[:16].replace('T', ' ') if started != 'N/A' else 'N/A'}\n"
        )
    else:
        summary_suffix = ""
        details_body = analysis_text

    started_at = ja.get("started_at") or ""
    return (
        f"\n<a id=\"job-{job_id}\"></a>\n"
        f"<details data-job-id=\"{job_id}\" "
        f"data-run-url=\"{run_url}\" "
        f"data-started-at=\"{started_at}\">\n"
        f"<summary><b>{ja['job_name']}</b> — failed step(s): "
        f"{', '.join(ja['failed_steps']) or 'N/A'}{summary_suffix}</summary>\n\n"
        f"{details_body}\n\n"
        f"</details>\n"
    )


def _natural_key(text: str) -> list:
    """Sort key that orders "part 2" before "part 10"."""
    return [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", text)]


_ROCM_IN_JOB_NAME_RE = re.compile(r"\((rocm\d+)\b")


def sort_job_analyses(workflow_file: str, job_analyses: list[dict]) -> list[dict]:
    """Order a workflow's jobs for its report.

    Uses ``ROCM_REPORT_ORDER`` then ``JOB_REPORT_ORDER``. Workflows in
    neither keep their existing order.
    """
    rocm_order = ROCM_REPORT_ORDER.get(workflow_file, [])
    order = JOB_REPORT_ORDER.get(workflow_file, [])
    if not rocm_order and not order:
        return list(job_analyses)

    def rocm_rank(name: str) -> int:
        m = _ROCM_IN_JOB_NAME_RE.search(name)
        if m and m.group(1) in rocm_order:
            return rocm_order.index(m.group(1))
        return len(rocm_order)

    def rank(name: str) -> int:
        for i, prefixes in enumerate(order):
            if name.startswith(prefixes):
                return i
        return len(order)

    return sorted(
        job_analyses,
        key=lambda ja: (
            rocm_rank(ja["job_name"]),
            rank(ja["job_name"]),
            _natural_key(ja["job_name"]),
            ja.get("started_at") or "",
        ),
    )


def render_workflow_comment_parts(
    workflow_file: str,
    job_analyses: list[dict],
    pending_info: list[dict] | None = None,
    cross_summary: str = "",
    use_agent: bool = True,
    max_bytes: int = COMMENT_MAX_BYTES,
    cross_note: str = "",
    auto_rerun_block: str = "",
    method: str = "",
) -> list[str]:
    """Render the workflow report as a list of comment bodies.

    Produces part 1 (with header / cross summary / job table) plus zero or
    more overflow parts carrying the remaining per-job ``<details>`` blocks.
    A *cross_note* is shown above the summary, behind ``CROSS_STALE_MARKER``,
    when the summary could not be refreshed this run. An *auto_rerun_block*
    (from ``auto_rerun.render_records``) goes between the summary and the
    job table.
    Every part embeds the full ``processed_job_ids`` metadata and a
    ``ci-monitor-part: i/N`` marker so that downstream readers
    (dedup + adoption logic) can recognise and reassemble the full report.

    Each part is kept under *max_bytes* (default ~60 KB, well below
    GitHub's 65 536-char comment limit).
    """
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    job_analyses = sort_job_analyses(workflow_file, job_analyses)

    started_ats = [ja.get("started_at") for ja in job_analyses if ja.get("started_at")]
    run_started = (
        min(started_ats)[:16].replace("T", " ") + " UTC"
        if started_ats else "N/A"
    )

    # The jobs an agent analysed: one with a block from the ledger is analysed when the agents run.
    job_ids_csv = ",".join(str(ja["job_id"]) for ja in job_analyses if not _from_ledger(ja))
    metadata_ids = f"<!-- processed_job_ids: {job_ids_csv} -->"

    def _job_link(ja: dict) -> str:
        run_url = (ja.get("run_url") or "").rstrip("/")
        job_id = ja.get("job_id") or 0
        if run_url and job_id:
            return f"{run_url}/job/{job_id}"
        return run_url

    rows = [
        f"| [`{ja['job_name']}`]({_job_link(ja)}) "
        f"| {', '.join(ja['failed_steps']) or 'N/A'} "
        f"| {ja.get('started_at', 'N/A')[:16] if ja.get('started_at') else 'N/A'} |"
        for ja in job_analyses
    ]
    shown = 0
    while shown < len(rows) and sum(len(r) + 1 for r in rows[:shown + 1]) <= JOB_TABLE_MAX_CHARS:
        shown += 1
    job_table_rows = "\n".join(rows[:shown]) + (
        f"\n| … {len(rows) - shown} more jobs: each has its block below | | |" if shown < len(rows) else "")

    repo, _ = workflow_repo(workflow_file)
    unique_shas = dict.fromkeys(
        ja.get("head_sha", "") for ja in job_analyses
    )
    commit_parts = []
    for sha in unique_shas:
        if sha:
            short = sha[:7]
            commit_parts.append(
                f"[`{short}`](https://github.com/{repo}/commit/{sha})"
            )
    repo_label = "sglang" if repo == REPO else repo
    commits_line = (
        f"**Commits**: {repo_label} {', '.join(commit_parts)}\n\n"
        if commit_parts else ""
    )

    method = method or ("Claude Code CLI" if use_agent else "Claude API")
    footer = f"\n---\n*Generated by amd-bot using {method} (last updated: {now})*\n"

    total_pending = sum(p["count"] for p in pending_info) if pending_info else 0
    pending_block = ""
    if total_pending > 0:
        run_links = ", ".join(
            f"[run](https://github.com/{repo}/actions/runs/{p['run_id']})"
            for p in pending_info if p["count"] > 0
        )
        pending_block = (
            f"\n---\n"
            f"\u23f3 **{total_pending} job(s) still running** "
            f"({run_links}) — will update when complete\n"
        )

    part1_header = f"""## `{workflow_file}` — {len(job_analyses)} failure(s)

**Run started (UTC)**: {run_started}
**Last scanned (UTC)**: {now}
{commits_line}"""

    if cross_summary or cross_note:
        cleaned = ""
        if cross_summary:
            extracted = _extract_report(cross_summary, _CROSS_SUMMARY_ANCHOR_RE)
            cleaned = re.sub(
                r"^#{1,3}\s+.*(?:Summary|Overview).*$", "",
                extracted, flags=re.MULTILINE,
            ).strip()
        note = f"{CROSS_STALE_MARKER}\n{cross_note}\n\n" if cross_note else ""
        part1_header += f"### Summary\n\n{(note + cleaned).strip()}\n\n---\n\n"

    part1_header += auto_rerun_block
    part1_header += (
        f"| Job | Failed Steps | Started |\n"
        f"|-----|-------------|---------|\n"
        f"{job_table_rows}\n\n"
        f"### Per-Job Analysis\n"
    )

    detail_blocks = [_render_per_job_block(ja) for ja in job_analyses]

    def part_prefix(idx: int, total: int) -> str:
        return (
            f"{metadata_ids}\n"
            f"<!-- ci-monitor-part: {idx}/{total} -->\n"
        )

    def overflow_header(idx: int, total: int) -> str:
        return (
            f"## `{workflow_file}` — Per-Job Analysis "
            f"(continued {idx}/{total})\n\n"
        )

    slack = 400

    def _try_pack(total_parts: int) -> list[str] | None:
        bodies: list[str] = []
        remaining = list(detail_blocks)
        for idx in range(1, total_parts + 1):
            prefix = part_prefix(idx, total_parts)
            header = part1_header if idx == 1 else overflow_header(idx, total_parts)
            is_last = (idx == total_parts)
            tail = (pending_block if is_last else "") + footer
            budget = max_bytes - len(prefix) - len(header) - len(tail) - slack
            if budget <= 0:
                return None
            body_mid = ""
            while remaining:
                blk = remaining[0]
                if len(body_mid) + len(blk) > budget and body_mid:
                    break
                body_mid += blk
                remaining.pop(0)
                if not body_mid and len(blk) > budget:
                    body_mid = blk
                    break
            if idx < total_parts and not body_mid:
                return None
            bodies.append(prefix + header + body_mid + tail)
        if remaining:
            return None
        return bodies

    if not detail_blocks:
        only = (
            part_prefix(1, 1) + part1_header
            + "\n_(no per-job analyses yet)_\n"
            + pending_block + footer
        )
        return [only]

    for total in range(1, len(detail_blocks) + 2):
        packed = _try_pack(total)
        if packed is not None:
            return packed

    chunks = []
    for i, blk in enumerate(detail_blocks, start=1):
        header = part1_header if i == 1 else overflow_header(i, len(detail_blocks))
        prefix = part_prefix(i, len(detail_blocks))
        tail = (pending_block if i == len(detail_blocks) else "") + footer
        chunks.append(prefix + header + blk + tail)
    return chunks


def render_workflow_comment(
    workflow_file: str,
    job_analyses: list[dict],
    pending_info: list[dict] | None = None,
    cross_summary: str = "",
    use_agent: bool = True,
) -> str:
    """Back-compat: render all parts concatenated (used by stdout mode)."""
    parts = render_workflow_comment_parts(
        workflow_file, job_analyses,
        pending_info=pending_info,
        cross_summary=cross_summary,
        use_agent=use_agent,
    )
    return "\n\n".join(parts)


# ---------------------------------------------------------------------------
# Cross-run pattern summary (multiple scheduled runs in the lookback window)
# ---------------------------------------------------------------------------

CROSS_RUN_MARKER_TMPL = "<!-- ci-monitor-cross-run-summary: {wf} -->"


def _runs_from_analyses(job_analyses: list[dict]) -> list[dict]:
    """Group job analyses by their run_url and return per-run summaries."""
    by_run: dict[str, list[dict]] = {}
    for ja in job_analyses:
        by_run.setdefault(ja.get("run_url", ""), []).append(ja)

    runs: list[dict] = []
    for run_url, jas in by_run.items():
        if not run_url:
            continue
        run_id = run_url.rstrip("/").split("/")[-1]
        starts = [ja.get("started_at") for ja in jas if ja.get("started_at")]
        started = min(starts) if starts else ""
        sha = next((ja.get("head_sha") for ja in jas if ja.get("head_sha")), "")
        runs.append({
            "run_url": run_url,
            "run_id": run_id,
            "started_at": started,
            "head_sha": sha,
            "job_names": sorted(ja["job_name"] for ja in jas),
            "n_jobs": len(jas),
        })
    runs.sort(key=lambda r: r.get("started_at") or r.get("run_id"))
    return runs


def _compute_cross_run_patterns(runs: list[dict]) -> dict:
    """Bucket job names into persistent / regression / flaky across runs."""
    job_to_runs: dict[str, list[str]] = {}
    for run in runs:
        for jn in run["job_names"]:
            job_to_runs.setdefault(jn, []).append(run["run_id"])

    n_runs = len(runs)
    latest_id = runs[-1]["run_id"] if runs else None
    persistent: list[tuple[str, list[str]]] = []
    regression: list[tuple[str, list[str]]] = []
    flaky: list[tuple[str, list[str]]] = []

    for jn, ids in sorted(job_to_runs.items()):
        unique = sorted(set(ids))
        if n_runs > 1 and len(unique) == n_runs:
            persistent.append((jn, unique))
        elif latest_id and unique == [latest_id]:
            regression.append((jn, unique))
        else:
            flaky.append((jn, unique))

    return {
        "n_runs": n_runs,
        "persistent": persistent,
        "regression": regression,
        "flaky": flaky,
    }


def _format_pattern_table(
    workflow_file: str,
    runs: list[dict],
    patterns: dict,
) -> str:
    """Format the deterministic (no-LLM) portion of the cross-run summary."""
    run_id_to_url = {r["run_id"]: r["run_url"] for r in runs}

    runs_table_rows = "\n".join(
        f"| [`{r['run_id']}`]({r['run_url']}) "
        f"| {(r.get('started_at') or 'N/A')[:16].replace('T', ' ')} "
        f"| {r['n_jobs']} |"
        for r in runs
    )

    def _fmt_bucket(bucket: list[tuple[str, list[str]]]) -> str:
        if not bucket:
            return "_(none)_\n"
        out = ""
        for jn, ids in bucket:
            run_links = ", ".join(
                f"[`{rid[-7:]}`]({run_id_to_url.get(rid, '#')})" for rid in ids
            )
            out += f"- `{jn}` — in {len(ids)}/{patterns['n_runs']} runs ({run_links})\n"
        return out

    return (
        f"### Runs analysed\n\n"
        f"| Run | Started (UTC) | Failed jobs |\n"
        f"|-----|--------------|-------------|\n"
        f"{runs_table_rows}\n\n"
        f"### Persistent failures (in every run)\n\n"
        f"{_fmt_bucket(patterns['persistent'])}\n"
        f"### Latest-only failures (potential regressions)\n\n"
        f"{_fmt_bucket(patterns['regression'])}\n"
        f"### Flaky / intermittent failures\n\n"
        f"{_fmt_bucket(patterns['flaky'])}"
    )


def _render_cross_run_summary(
    workflow_file: str,
    runs: list[dict],
    patterns: dict,
    agent_text: str = "",
    use_agent: bool = True,
    method: str = "",
) -> str:
    """Render the full cross-run summary comment body."""
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    marker = CROSS_RUN_MARKER_TMPL.format(wf=workflow_file)
    pattern_block = _format_pattern_table(workflow_file, runs, patterns)
    method = method or ("Claude Code CLI" if use_agent else "Claude API")

    body = (
        f"{marker}\n"
        f"## `{workflow_file}` — Cross-Run Pattern Summary "
        f"({patterns['n_runs']} runs in lookback window)\n\n"
        f"**Last scanned (UTC)**: {now}\n\n"
    )
    if agent_text:
        # Cross-Run Pattern Analysis output has no fixed anchor (starts
        # with a free-form "headline sentence" per agent/tasks/cross-run-pattern-analysis.md), so use
        # _strip_llm_preamble directly. If the LLM ever drafts the report
        # multiple times here too, we'd need an anchor; for now, only the
        # plain preamble strip applies.
        stripped = _strip_llm_preamble(agent_text)
        cleaned = re.sub(
            r"^#{1,3}\s+.*(?:Summary|Overview|Cross-Run).*$", "",
            stripped, flags=re.MULTILINE,
        ).strip()
        body += f"### Agent assessment\n\n{cleaned}\n\n---\n\n"
    body += pattern_block
    body += f"\n---\n*Generated by amd-bot using {method} (last updated: {now})*\n"
    return body


def _build_cross_run_prompt(
    workflow_file: str,
    runs: list[dict],
    patterns: dict,
    job_analyses: list[dict],
) -> str:
    """Compose a data-only prompt for ``Task: Cross-Run Pattern Analysis``.

    Methodology and output format live in
    ``agent/tasks/cross-run-pattern-analysis.md``. This function only assembles the
    deterministic data the agent needs (per-run summary + pre-computed
    persistent / regression / flaky buckets) so the same instructions
    don't have to be maintained in two places.
    """
    runs_lines = []
    for r in runs:
        runs_lines.append(
            f"- run {r['run_id']} ({(r.get('started_at') or 'N/A')[:16]}): "
            f"{r['n_jobs']} failed jobs, sha {r.get('head_sha', '')[:7]}"
        )

    def _bucket_text(name: str, bucket: list[tuple[str, list[str]]]) -> str:
        if not bucket:
            return f"{name}: (none)\n"
        rows = "\n".join(
            f"  - {jn} (runs: {', '.join(ids)})" for jn, ids in bucket
        )
        return f"{name}:\n{rows}\n"

    persistent_block = _bucket_text(
        "Persistent (every completed run in window)", patterns["persistent"],
    )
    regression_block = _bucket_text(
        "Regression candidates (latest completed run only)", patterns["regression"],
    )
    flaky_block = _bucket_text(
        "Flaky / intermittent", patterns["flaky"],
    )

    repo, _ = workflow_repo(workflow_file)
    repo_line = f"Repo: {repo}\n" if repo != REPO else ""
    return (
        f"Task: Cross-Run Pattern Analysis\n"
        f"Workflow: {workflow_file}\n"
        f"{repo_line}"
        f"Runs in window: {patterns['n_runs']}\n\n"
        f"Per-run summary:\n" + "\n".join(runs_lines) + "\n\n"
        f"Failure buckets (computed):\n"
        f"{persistent_block}\n"
        f"{regression_block}\n"
        f"{flaky_block}\n"
        f"Per-job analyses are available in .ci-context/per-job-analyses.md.\n\n"
        f"Source: current directory\n"
        f"GitHub API token: $GH_PAT"
    )


def maybe_publish_cross_run_summary(
    token: str,
    bot_repo: str,
    issue_num: int,
    workflow_file: str,
    job_analyses: list[dict],
    wf_state: dict,
    gh_comments: list[dict],
    use_agent: bool = True,
    agent_repo_path: "Path | None" = None,
    method: str = "",
) -> None:
    """Post or update a cross-run pattern summary if multiple runs are present.

    Triggered for SCHEDULE_ONLY workflows (e.g. pr-test-amd.yml) where the
    24-hour lookback typically includes 2-4 scheduled runs. Skipped silently
    when only one run's worth of analyses are available.
    """
    runs = _runs_from_analyses(job_analyses)
    if len(runs) < 2:
        return

    patterns = _compute_cross_run_patterns(runs)

    agent_text = ""
    if use_agent and agent_repo_path is not None:
        try:
            from utils import claude_code_analyze
            jobs_text = _format_per_job_dump(job_analyses)
            prompt = _build_cross_run_prompt(
                workflow_file, runs, patterns, job_analyses,
            )
            agent_text = claude_code_analyze(
                prompt=prompt,
                work_dir=agent_repo_path,
                context_files={"per-job-analyses.md": jobs_text},
                max_turns=int(os.environ.get("AGENT_MAX_TURNS", "150")),
                timeout_secs=int(os.environ.get("CROSS_RUN_TIMEOUT_SECS", "1200")),
            )
        except Exception as exc:
            log.warning("  Cross-run agent analysis failed (%s)", exc)

    body = _render_cross_run_summary(
        workflow_file, runs, patterns, agent_text=agent_text, use_agent=use_agent, method=method,
    )

    # Located by marker only: order_workflow_comments moves report bodies
    # between comments, so an ID cached from an earlier run may now hold
    # another workflow's report.
    cross_marker = CROSS_RUN_MARKER_TMPL.format(wf=workflow_file)
    existing = next(
        (c for c in gh_comments if cross_marker in c.get("body", "")),
        None,
    )
    target_id = (existing or {}).get("id")

    if target_id:
        try:
            update_comment(token, bot_repo, target_id, body)
            wf_state["cross_run_comment_id"] = target_id
            log.info(
                "  Updated cross-run summary comment %d for %s (%d runs)",
                target_id, workflow_file, patterns["n_runs"],
            )
            return
        except Exception as exc:
            log.warning(
                "  Cross-run summary update for %d failed (%s); reposting",
                target_id, exc,
            )

    resp = post_comment(token, bot_repo, issue_num, body)
    wf_state["cross_run_comment_id"] = resp["id"]
    log.info(
        "  Posted cross-run summary comment %d for %s (%d runs)",
        resp["id"], workflow_file, patterns["n_runs"],
    )


def _format_per_job_dump(job_analyses: list[dict]) -> str:
    """Compact per-job dump used as context for cross-run analysis."""
    out = []
    for ja in job_analyses:
        out.append(
            f"### Run {ja.get('run_url', '?')}\n"
            f"**Job**: {ja.get('job_name', '?')} (id {ja.get('job_id', '?')})\n"
            f"**Failed steps**: {', '.join(ja.get('failed_steps', [])) or 'N/A'}\n"
            f"**Analysis**:\n{(ja.get('analysis') or '').strip()}\n"
        )
    return "\n---\n".join(out)


# ---------------------------------------------------------------------------
# Core monitoring logic
# ---------------------------------------------------------------------------

def monitor_workflow(
    token: str,
    workflow_file: str,
    hours_back: int = 24,
    processed_job_ids: set[int] | None = None,
    job_name_filter: str | None = None,
    branch: str = "main",
    use_agent: bool = True,
    agent_repo_path: Path | None = None,
    event: str | None = None,
    reusable_job_analyses: dict[int, dict] | None = None,
    auto_rerun_records: dict | None = None,
    auto_rerun_mode: str = "off",
    rerun_token: str = "",
    analyze: bool = True,
) -> tuple[list[dict], list[int], list[dict]]:
    """Monitor a single workflow.

    Returns (analyses newly added to today's report, their job IDs,
    pending_info). An analysis may be reused from earlier-day state when the
    current GitHub lookup contains the exact same job ID. When
    *auto_rerun_records* is given, each failed run is also passed to
    ``auto_rerun.consider_run``, which records its decision there. Without
    *analyze* (``JOB_ANALYSES=off``) that is all it does: nothing to report.
    """
    log.info("Monitoring: %s (branch: %s, event: %s)", workflow_file, branch, event or "all")
    repo, _ = workflow_repo(workflow_file)
    recent_since = datetime.now(timezone.utc) - timedelta(hours=hours_back)

    runs = get_workflow_runs(token, workflow_file, hours_back=hours_back, branch=branch, event=event)
    if not runs:
        log.info("  No actionable runs in the last %d hours.", hours_back)
        return [], [], []

    completed_runs = [r for r in runs if r.get("status") == "completed"]
    in_progress_runs = [r for r in runs if r.get("status") != "completed"]
    log.info(
        "  %d completed non-success + %d in-progress run(s)",
        len(completed_runs), len(in_progress_runs),
    )

    jobs_to_analyze: list[tuple[dict, str, str]] = []
    reused_job_analyses: list[dict] = []
    pending_info: list[dict] = []
    reusable_job_analyses = reusable_job_analyses or {}
    # Every failed job of each run, before the filters below, so a job whose
    # runner was lost can be shown the other jobs that lost theirs.
    run_failed_jobs: dict[str, list[dict]] = {}

    for run in runs:
        run_id = run["id"]
        run_url = run["html_url"]
        head_sha = run.get("head_sha", "")
        run_status = run.get("status", "unknown")
        run_conclusion = run.get("conclusion") or "in_progress"
        log.info("  Run %d [%s/%s]: %s", run_id, run_status, run_conclusion, run_url)

        if not analyze and (auto_rerun_records is None or repo != REPO):
            # Nothing to analyse or re-run: only the jobs still running, for the report.
            if run_status != "completed" and (pi := get_pending_job_info(token, run_id, repo))["count"] > 0:
                pending_info.append(pi)
            continue
        failed_jobs = get_failed_jobs(token, run_id, repo)
        run_failed_jobs[run_url] = failed_jobs
        # Before the filters below: the re-run decision needs every failed
        # job of the run, including ones already analysed. Re-runs go
        # through AUTO_RERUN_TOKEN, which only covers sglang's own runs.
        if auto_rerun_records is not None and repo == REPO:
            try:
                auto_rerun.consider_run(
                    token, run,
                    [j for j in failed_jobs if not is_gate_job(j)],
                    workflow_file, auto_rerun_records,
                    auto_rerun_mode, rerun_token,
                )
            except Exception as exc:
                log.warning("    Auto-rerun check failed for run %d: %s", run_id, exc)
        if not analyze:
            if run_status != "completed" and (pi := get_pending_job_info(token, run_id, repo))["count"] > 0:
                pending_info.append(pi)
            continue

        # Failures from the lookback window only. A long run's earlier failures
        # were analysed by earlier ticks, while it was unfinished and in view,
        # and would only be replayed into today's report.
        failed_jobs = [j for j in failed_jobs if _finished_since(j, recent_since)]
        if job_name_filter:
            failed_jobs = [j for j in failed_jobs if job_name_filter in j["name"]]
        if processed_job_ids:
            failed_jobs = [j for j in failed_jobs if j["id"] not in processed_job_ids]

        gate_jobs = [j for j in failed_jobs if is_gate_job(j)]
        for gj in gate_jobs:
            log.info("    Skipping gate job: %s (ID: %d)", gj["name"], gj["id"])
        failed_jobs = [j for j in failed_jobs if not is_gate_job(j)]

        reused_in_run = 0
        queued_in_run = 0
        for job in failed_jobs:
            cached = reusable_job_analyses.get(job["id"])
            if cached is None:
                jobs_to_analyze.append((job, run_url, head_sha))
                queued_in_run += 1
                continue

            failed_step_names = {
                step["name"]
                for step in job.get("steps", [])
                if step.get("conclusion") not in ("success", "skipped", None)
            }
            reused_job_analyses.append({
                **cached,
                "run_url": run_url,
                "job_name": job["name"],
                "job_id": job["id"],
                "head_sha": head_sha,
                "started_at": job.get("started_at") or cached.get("started_at"),
                "failed_steps": sorted(failed_step_names),
            })
            reused_in_run += 1
            log.info(
                "    Reusing earlier-day analysis for %s (ID: %d)",
                job["name"], job["id"],
            )

        if failed_jobs:
            log.info(
                "    %d failed job(s): %d reused, %d to analyze",
                len(failed_jobs), reused_in_run, queued_in_run,
            )

        if run_status != "completed":
            pi = get_pending_job_info(token, run_id, repo)
            if pi["count"] > 0:
                pending_info.append(pi)

    if not analyze:
        return [], [], pending_info
    new_job_analyses: list[dict] = list(reused_job_analyses)
    new_job_ids: list[int] = [ja["job_id"] for ja in reused_job_analyses]

    if jobs_to_analyze:
        max_workers = min(
            _agent_parallel() if use_agent else MAX_PARALLEL_JOBS,
            len(jobs_to_analyze),
        )
        mode = "agent" if use_agent else "API"
        log.info("  Analyzing %d job(s) (%s mode, workers: %d)...",
                 len(jobs_to_analyze), mode, max_workers)

        if use_agent and agent_repo_path:
            worktrees: dict[int, Path] = {}
            try:
                for job, _, sha in jobs_to_analyze:
                    wt = create_agent_worktree(job["id"], head_sha=sha, source=agent_repo_path)
                    worktrees[job["id"]] = wt

                with ThreadPoolExecutor(max_workers=max_workers) as executor:
                    futures = {
                        executor.submit(
                            analyze_job_with_agent, job, run_url,
                            worktrees[job["id"]], workflow_file,
                            head_sha=sha,
                            event_filter=event or "",
                            github_token=token,
                            run_jobs=run_failed_jobs.get(run_url),
                        ): job
                        for job, run_url, sha in jobs_to_analyze
                    }
                    for future in as_completed(futures):
                        job = futures[future]
                        try:
                            result = future.result()
                            new_job_analyses.append(result)
                            new_job_ids.append(result["job_id"])
                        except Exception as e:
                            log.error("  Error analyzing %s: %s", job["name"], e)
                            traceback.print_exc()
                            new_job_ids.append(job["id"])
            finally:
                for wt in worktrees.values():
                    try:
                        remove_agent_worktree(wt, agent_repo_path)
                    except Exception:
                        log.warning("Failed to clean up worktree %s", wt)
        else:
            client = create_anthropic_client()
            with ThreadPoolExecutor(max_workers=max_workers) as executor:
                futures = {
                    executor.submit(
                        analyze_job_api, client, token, job, run_url,
                        head_sha=sha, workflow_file=workflow_file,
                        run_jobs=run_failed_jobs.get(run_url),
                    ): job
                    for job, run_url, sha in jobs_to_analyze
                }
                for future in as_completed(futures):
                    job = futures[future]
                    try:
                        result = future.result()
                        new_job_analyses.append(result)
                        new_job_ids.append(result["job_id"])
                    except Exception as e:
                        log.error("  Error analyzing %s: %s", job["name"], e)
                        traceback.print_exc()
                        new_job_ids.append(job["id"])
    else:
        log.info("  No failed jobs require a fresh analysis.")

    return new_job_analyses, new_job_ids, pending_info


# ---------------------------------------------------------------------------
# Publishing (daily-issue mode)
# ---------------------------------------------------------------------------

def published_cross_summary(main_comment: dict | None) -> str:
    """The Summary section of a published part-1 comment, minus any stale note."""
    if not main_comment:
        return ""
    m = _PUBLISHED_SUMMARY_RE.search(main_comment.get("body", ""))
    return _STALE_NOTE_RE.sub("", m.group(1)).strip() if m else ""


def cross_summary_is_stale(gh_comments: list[dict] | None, workflow_file: str) -> bool:
    """True if the workflow's published Summary missed its last refresh."""
    main, _ = find_workflow_comment_parts(gh_comments or [], workflow_file)
    return main is not None and CROSS_STALE_MARKER in main.get("body", "")


def publish_workflow_report(
    token: str,
    bot_repo: str,
    workflow_file: str,
    new_analyses: list[dict],
    pending_info: list[dict],
    state: dict,
    gh_comments: list[dict] | None = None,
    use_agent: bool = True,
    agent_repo_path: "Path | None" = None,
    date_str: str | None = None,
    ledger_summary: str | None = None,
):
    """Publish or update the workflow comment(s) in the daily issue.

    Supports multi-part comments: the primary (part 1) comment carries the
    header / cross summary / job table; overflow comments (parts 2..N) carry
    the remaining per-job ``<details>`` blocks. Existing comments are
    adopted so a re-run patches in place instead of duplicating content.

    With a *ledger_summary* (``JOB_ANALYSES=off``), *new_analyses* are the
    blocks ``ledger_reports`` rendered from the CI ledger for the jobs of its
    window, and *ledger_summary* is the Summary: no agent runs. A block an
    agent wrote earlier today stays as written; one rendered from the ledger
    is rendered again; a report that would not change is not written.
    """
    date_str = date_str or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    daily = get_daily_state(state, date_str)

    if not daily.get("issue_number"):
        issue_num, created = find_or_create_daily_issue(token, bot_repo, date_str)
        daily["issue_number"] = issue_num
        log.info("%s daily issue #%d", "Created" if created else "Found", issue_num)

    issue_num = daily["issue_number"]
    wf_state = get_workflow_state(daily, workflow_file)
    wf_state.setdefault("overflow_ids", [])

    # Keep the new analyses in state before touching GitHub, so a failure
    # below leaves them to be published by the next run.
    existing = wf_state.get("job_analyses", [])
    at = {ja["job_id"]: i for i, ja in enumerate(existing)}
    for ja in new_analyses:
        if ja["job_id"] not in at:
            existing.append(ja)
        elif _from_ledger(existing[at[ja["job_id"]]]) and not _from_ledger(ja):
            existing[at[ja["job_id"]]] = ja
    wf_state["job_analyses"] = existing
    wf_state["unpublished"] = True

    # The live comments are the only source for this workflow's comment IDs:
    # order_workflow_comments moves report bodies between comments, so IDs
    # cached from an earlier run may now hold another workflow's report.
    if gh_comments is None:
        gh_comments = get_issue_comments(token, bot_repo, issue_num)

    main_comment, overflow_comments = find_workflow_comment_parts(
        gh_comments, workflow_file,
    )

    if main_comment is not None:
        if wf_state.get("comment_id") != main_comment["id"]:
            log.info(
                "  Adopting main comment %d for %s",
                main_comment["id"], workflow_file,
            )
        wf_state["comment_id"] = main_comment["id"]
        wf_state["owned"] = True
        combined_body = main_comment["body"] + "\n" + "\n".join(
            c["body"] for c in overflow_comments
        )
        recovered = parse_job_analyses_from_comment(combined_body)
        if recovered:
            cached = {ja["job_id"]: ja for ja in wf_state.get("job_analyses", [])}
            recovered = [cached[ja["job_id"]] if _from_ledger(ja) and ja["job_id"] in cached
                         and not _from_ledger(cached[ja["job_id"]]) else ja for ja in recovered]
            recovered_ids = {ja["job_id"] for ja in recovered}
            for ja in wf_state.get("job_analyses", []):
                if ja["job_id"] not in recovered_ids:
                    recovered.append(ja)
            wf_state["job_analyses"] = recovered
            log.info(
                "  Recovered %d analyses from %d comment part(s) for %s",
                len(recovered), 1 + len(overflow_comments), workflow_file,
            )
    else:
        wf_state["comment_id"] = None
        wf_state["owned"] = False
    wf_state["overflow_ids"] = [c["id"] for c in overflow_comments]

    if ledger_summary is not None:
        fresh = {ja["job_id"]: ja for ja in new_analyses}
        agent = {ja["job_id"] for ja in wf_state["job_analyses"]
                 if not _from_ledger(ja) and _is_usable_per_job_analysis(ja.get("analysis"))}
        wf_state["job_analyses"] = [
            ja for ja in wf_state["job_analyses"]
            if ja["job_id"] in agent or ja["job_id"] not in fresh
        ] + [ja for jid, ja in fresh.items() if jid not in agent]

    all_analyses = wf_state["job_analyses"]

    total_pending = sum(p["count"] for p in pending_info) if pending_info else 0
    cross = ""
    cross_note = ""
    if ledger_summary is not None:
        cross = ledger_summary
    elif len(all_analyses) > 1:
        log.info("  Cross-job analysis (%d jobs, agent=%s)...", len(all_analyses), use_agent)
        try:
            cross = cross_job_analysis(
                None, workflow_file, all_analyses,
                use_agent=use_agent, repo_path=agent_repo_path,
            )
        except Exception as exc:
            # The per-job analyses are done; publish them under the last
            # good summary rather than dropping the whole report.
            log.warning(
                "  Cross-job analysis failed for %s (%s); publishing the "
                "per-job analyses with the previous summary", workflow_file, exc,
            )
            cross = published_cross_summary(main_comment)
            cross_note = (
                f"> ⚠️ This summary was not refreshed in the last run "
                f"({datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}): "
                f"the cross-job agent failed ({' '.join(str(exc).split())[:120]}). "
                f"The per-job analyses below are current; the next run retries the summary."
            )

    auto_reruns = [
        r for r in state.get("auto_rerun", {}).values()
        if r.get("workflow") == workflow_file and r.get("at", "").startswith(date_str)
    ]
    parts = render_workflow_comment_parts(
        workflow_file, all_analyses, pending_info, cross,
        use_agent=use_agent, cross_note=cross_note,
        auto_rerun_block=auto_rerun.render_records(auto_reruns),
        method=LEDGER_METHOD if ledger_summary is not None else "",
    )
    wf_state["last_pending_count"] = total_pending
    if ledger_summary is not None and main_comment is not None \
            and _same_report(parts, [main_comment, *overflow_comments]):
        wf_state.pop("unpublished", None)
        log.info("  The report of %s from the ledger is unchanged", workflow_file)
        return

    main_id = wf_state.get("comment_id") if wf_state.get("owned") else None
    if main_id:
        try:
            update_comment(token, bot_repo, main_id, parts[0])
            log.info("  Updated main comment %d for %s (part 1/%d)",
                     main_id, workflow_file, len(parts))
        except Exception as exc:
            log.warning(
                "  Main comment %d update failed (%s); posting fresh main",
                main_id, exc,
            )
            main_id = None
    if not main_id:
        resp = post_comment(token, bot_repo, issue_num, parts[0])
        main_id = resp["id"]
        wf_state["comment_id"] = main_id
        wf_state["owned"] = True
        log.info("  Posted main comment %d for %s (part 1/%d)",
                 main_id, workflow_file, len(parts))

    old_overflow_ids = list(wf_state.get("overflow_ids") or [])
    new_overflow_ids: list[int] = []
    for i, body in enumerate(parts[1:], start=1):
        if i - 1 < len(old_overflow_ids):
            cid = old_overflow_ids[i - 1]
            try:
                update_comment(token, bot_repo, cid, body)
                new_overflow_ids.append(cid)
                log.info("  Updated overflow comment %d for %s (part %d/%d)",
                         cid, workflow_file, i + 1, len(parts))
                continue
            except Exception as exc:
                log.warning(
                    "  Overflow comment %d update failed (%s); reposting",
                    cid, exc,
                )
                try:
                    delete_comment(token, bot_repo, cid)
                except Exception:
                    pass
        resp = post_comment(token, bot_repo, issue_num, body)
        new_overflow_ids.append(resp["id"])
        log.info("  Posted overflow comment %d for %s (part %d/%d)",
                 resp["id"], workflow_file, i + 1, len(parts))

    for leftover_id in old_overflow_ids[len(parts) - 1:]:
        try:
            delete_comment(token, bot_repo, leftover_id)
            log.info("  Deleted stale overflow comment %d for %s",
                     leftover_id, workflow_file)
        except Exception as exc:
            log.warning(
                "  Failed to delete stale overflow comment %d (%s)",
                leftover_id, exc,
            )

    wf_state["overflow_ids"] = new_overflow_ids
    wf_state.pop("unpublished", None)

    if workflow_file in CROSS_RUN_SUMMARY_WORKFLOWS:
        try:
            maybe_publish_cross_run_summary(
                token, bot_repo, issue_num, workflow_file,
                wf_state["job_analyses"], wf_state, gh_comments,
                use_agent=use_agent and ledger_summary is None, agent_repo_path=agent_repo_path,
                method=LEDGER_METHOD if ledger_summary is not None else "",
            )
        except Exception as exc:
            log.warning("  Cross-run summary publish failed for %s: %s",
                        workflow_file, exc)


def workflow_report_comments(comments: list[dict], workflow_file: str) -> list[dict]:
    """A workflow's report comments in reading order.

    Part 1, the overflow parts, then the cross-run summary.
    """
    cross_marker = CROSS_RUN_MARKER_TMPL.format(wf=workflow_file)
    cross = [c for c in comments if cross_marker in c.get("body", "")]
    main, overflow = find_workflow_comment_parts(
        [c for c in comments if cross_marker not in c.get("body", "")],
        workflow_file,
    )
    return [c for c in [main, *overflow, *cross[:1]] if c is not None]


def plan_comment_order(comments: list[dict]) -> list[tuple[int, str]]:
    """Return the (comment_id, body) edits that put the reports in order.

    GitHub shows comments in creation order and cannot reorder them, and the
    matrix jobs post each workflow's first comment whenever its analysis
    finishes. So the report comments are treated as slots, oldest first, and
    the bodies are rewritten into them in ``MONITORED_WORKFLOWS`` order.
    Other comments (people's replies, stray duplicates) are left alone.
    """
    desired: list[dict] = []
    seen: set[int] = set()
    for wf in MONITORED_WORKFLOWS:
        for c in workflow_report_comments(comments, wf):
            if c["id"] not in seen:
                seen.add(c["id"])
                desired.append(c)

    by_id = {c["id"]: c for c in desired}
    slots = sorted(by_id)
    return [
        (slot, c["body"])
        for slot, c in zip(slots, desired)
        if by_id[slot]["body"] != c["body"]
    ]


def order_workflow_comments(token: str, bot_repo: str, issue_num: int) -> int:
    """Rewrite the daily issue's report comments into priority order.

    Run once per tick after every workflow has published (the ``finalize``
    job), never alongside the matrix jobs, which would race on the bodies.
    Returns the number of comments edited.
    """
    edits = plan_comment_order(get_issue_comments(token, bot_repo, issue_num))
    for i, (comment_id, body) in enumerate(edits):
        if i:
            time.sleep(1)  # GitHub asks for >= 1s between content writes
        for attempt in range(3):
            try:
                update_comment(token, bot_repo, comment_id, body)
                break
            except requests.RequestException as exc:
                if attempt == 2:
                    raise
                log.warning("Edit of comment %d failed (%s); retrying", comment_id, exc)
                time.sleep(5)
    log.info("Reordered issue #%d: %d comment(s) edited", issue_num, len(edits))
    return len(edits)


# ---------------------------------------------------------------------------
# One-shot mode (triggered by GitHub Actions cron)
# ---------------------------------------------------------------------------

def _show_reruns(workflow: str, records: list[dict], failed: list[str]) -> None:
    """With ``JOB_ANALYSES=off``: a tick's new re-run decisions on the job's summary page at once (the
    workflow's report from the ledger shows them once the ledger has read the run's failed jobs);
    a re-run GitHub refused (a token gone, say) fails the job."""
    block = auto_rerun.render_records(records)
    if block and os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
            f.write(f"## `{workflow}`\n\n{block}")
    refused = [r.get("reason") or "" for r in records if r.get("result") == "error"]
    if refused:
        log.error("Auto-rerun of %s failed: %s", workflow, "; ".join(refused))
        failed.append(workflow)


def run_oneshot(
    token: str,
    bot_repo: str | None,
    output: str,
    workflows: list[str],
    hours_back: int,
    branch: str,
    job_name_filter: str | None = None,
    use_agent: bool = True,
    analyze: bool = True,
):
    """Run the CI monitor once and exit.

    Returns the workflows (and "Daily Cross-Workflow Summary") that errored.
    Without *analyze* (``JOB_ANALYSES=off``) it re-runs transient failures
    and renders each workflow's report from the CI ledger
    (``ledger_reports``): no agent, and no summary. The workflows in
    ``AGENT_REPORTS`` keep their per-job analyses.
    """
    date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    agent_repo_path = None
    agents = analyze or any(wf in AGENT_REPORTS for wf in workflows)
    unavailable: list[str] = []
    if use_agent and agents:
        try:
            if not claude_code_available():
                raise RuntimeError("Claude Code CLI not found on the runner")
            agent_repo_path = ensure_sglang_repo()
        except Exception as exc:
            # No API fallback: leave the reports as they are and put an
            # "agent did not work" notice on the daily summary.
            log.error("Agent unavailable (%s); not falling back to the API", exc)
            if not analyze:  # only AGENT_REPORTS needed it; the summary is the ledger's
                unavailable = [wf for wf in workflows if wf in AGENT_REPORTS]
                workflows = [wf for wf in workflows if wf not in AGENT_REPORTS]
            else:
                if output == "daily-issue" and bot_repo:
                    try:
                        from daily_cross_workflow_summary import mark_summary_stale
                        issue_num = find_daily_issue(token, bot_repo, date_str)
                        if issue_num:
                            mark_summary_stale(token, bot_repo, issue_num, date_str, exc)
                    except Exception as notice_exc:
                        log.error("Could not post the agent-failure notice: %s", notice_exc)
                return list(workflows)

    state = load_state()
    daily = get_daily_state(state, date_str)
    total_reports = 0
    failed_workflows: list[str] = list(unavailable)

    # Re-runs only from the production report path, never from stdout runs.
    rerun_token = os.environ.get("AUTO_RERUN_TOKEN", "")
    rerun_mode = auto_rerun.resolve_mode(os.environ.get("AUTO_RERUN"), rerun_token)
    rerun_records: dict | None = None
    if output == "daily-issue" and rerun_mode != "off":
        rerun_records = state.setdefault("auto_rerun", {})
        auto_rerun.prune_records(rerun_records)

    if bot_repo and not daily.get("issue_number"):
        try:
            daily["issue_number"] = find_daily_issue(token, bot_repo, date_str)
        except Exception:
            pass

    reports = None
    if not analyze and output == "daily-issue" and bot_repo and any(wf not in AGENT_REPORTS for wf in workflows):
        try:
            import ledger_reports
            reports = ledger_reports.load(token, bot_repo, datetime.now(timezone.utc))
        except Exception as exc:
            log.error("Could not read the CI ledger's reports (%s); the workflow reports stay as they are", exc)
            failed_workflows.append("reports from the CI ledger")

    # None (not []) when unknown, so publish_workflow_report fetches the
    # comments itself instead of treating the issue as empty.
    gh_comments: list[dict] | None = None
    if agents and bot_repo and daily.get("issue_number"):
        try:
            gh_comments = get_issue_comments(token, bot_repo, daily["issue_number"])
        except Exception:
            log.warning("Could not fetch issue comments, using local state only")

    for wf in workflows:
        wf_analyze = analyze or wf in AGENT_REPORTS
        try:
            # The agents read the workflow's own repo: sglang's clone, or
            # another repo's (utils.workflow_repo).
            source_path = agent_repo_path
            if agent_repo_path is not None and workflow_repo(wf)[0] != REPO:
                source_path = ensure_source_repo(workflow_repo(wf)[0])
            wf_state = get_workflow_state(daily, wf)
            local_ids = {ja["job_id"] for ja in wf_state.get("job_analyses", []) if not _from_ledger(ja)}
            gh_ids = extract_processed_ids_from_comments(gh_comments, wf) if gh_comments else set()
            processed_job_ids = local_ids | gh_ids
            reusable_job_analyses = get_prior_analyses_by_job_id(
                state, wf, date_str,
            )
            known_reruns = set(rerun_records or {})

            try:
                new_analyses, new_ids, pending = monitor_workflow(
                    token, wf,
                    hours_back=hours_back,
                    processed_job_ids=processed_job_ids,
                    reusable_job_analyses=reusable_job_analyses,
                    job_name_filter=job_name_filter,
                    branch=workflow_branch_filter(wf, branch),
                    use_agent=use_agent,
                    agent_repo_path=source_path,
                    event=workflow_event_filter(wf),
                    auto_rerun_records=rerun_records,
                    auto_rerun_mode=rerun_mode,
                    rerun_token=rerun_token,
                    analyze=wf_analyze,
                )
            finally:
                if not wf_analyze:  # also when a later run could not be read: the decisions made stand
                    save_state(state)  # the re-run decisions
                    _show_reruns(wf, [r for key, r in (rerun_records or {}).items() if key not in known_reruns],
                                 failed_workflows)
            if not wf_analyze:
                analyses, summary = reports.for_workflow(wf) if reports is not None else ([], "")
                if analyses and not daily.get("issue_number"):
                    # Only into the day's issue that prepare opened: jobs that started past midnight would each open one.
                    log.warning("No daily issue for %s yet; the report of %s waits for the next run", date_str, wf)
                elif analyses:
                    total_reports += 1
                    publish_workflow_report(
                        token, bot_repo, wf, analyses, pending, state,
                        use_agent=False, date_str=date_str, ledger_summary=summary,
                    )
                    save_state(state)
                continue
            new_reruns = any(
                r.get("decision") != "skip"
                for key, r in (rerun_records or {}).items()
                if key not in known_reruns
            )

            # "unpublished": an earlier run analysed jobs but failed to post
            # them. A stale summary: an earlier run posted them but its
            # cross-job agent failed, so the summary needs another try. A new
            # auto-rerun is shown in the report even with no new failures.
            retry_publish = output == "daily-issue" and (
                wf_state.get("unpublished")
                or cross_summary_is_stale(gh_comments, wf)
                or new_reruns
            )
            if not new_analyses and not retry_publish:
                continue

            total_reports += 1

            if output == "stdout":
                cross = ""
                if len(new_analyses) > 1:
                    try:
                        cross = cross_job_analysis(
                            None, wf, new_analyses,
                            use_agent=use_agent, repo_path=source_path,
                        )
                    except Exception as exc:
                        log.warning("Cross-job analysis failed for %s: %s", wf, exc)
                body = render_workflow_comment(
                    wf, new_analyses, pending, cross,
                    use_agent=use_agent,
                )
                print(f"\n{'='*60}")
                print(body)

            elif output == "daily-issue" and bot_repo:
                publish_workflow_report(
                    token, bot_repo, wf, new_analyses, pending, state,
                    gh_comments=gh_comments,
                    use_agent=use_agent,
                    agent_repo_path=source_path,
                    date_str=date_str,
                )

            save_state(state)

        except Exception as e:
            log.error("Error monitoring %s: %s", wf, e)
            traceback.print_exc()
            if wf not in failed_workflows:
                failed_workflows.append(wf)

    save_state(state)

    if (
        analyze
        and output == "daily-issue"
        and bot_repo
        and total_reports > 0
        and os.environ.get("BUILD_DAILY_SUMMARY",
                            os.environ.get("BUILD_DAILY_BOARD", "true")).lower()
        not in ("false", "0", "no")
    ):
        try:
            from daily_cross_workflow_summary import build_and_publish_summary
            log.info(
                "Building Daily Cross-Workflow Summary (%d workflow(s) updated)",
                total_reports,
            )
            build_and_publish_summary(
                token, bot_repo, use_agent=use_agent, date_str=date_str,
            )
        except Exception as exc:
            log.error("Daily Cross-Workflow Summary build failed: %s", exc)
            traceback.print_exc()
            failed_workflows.append("Daily Cross-Workflow Summary")

    gh_out = os.environ.get("GITHUB_OUTPUT")
    if gh_out:
        with open(gh_out, "a") as f:
            f.write(f"has_failures={'true' if total_reports else 'false'}\n")
            if total_reports:
                f.write(f"failure_count={total_reports}\n")

    if analyze:
        log.info("Done. %d workflow(s) had failures.", total_reports)
    else:
        log.info("Done: failed runs passed to Auto-rerun, %d report(s) rendered from the CI ledger.", total_reports)
    if failed_workflows:
        log.error("Monitoring errored for: %s", ", ".join(failed_workflows))
    return failed_workflows


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description="Monitor sglang CI failures")
    parser.add_argument(
        "--workflows", nargs="*", default=MONITORED_WORKFLOWS,
        help="Workflow files to monitor",
    )
    parser.add_argument(
        "--hours-back", type=int, default=24,
        help="How many hours back to check (default: 24)",
    )
    parser.add_argument(
        "--output", choices=["stdout", "daily-issue"], default="stdout",
        help="Output mode (default: stdout)",
    )
    parser.add_argument(
        "--bot-repo",
        help="Bot repo for posting issues (e.g. 'user/sglang-ci-bot')",
    )
    parser.add_argument(
        "--job-name",
        help="Only analyze jobs whose name contains this string",
    )
    parser.add_argument(
        "--branch", default="main",
        help="Only analyze runs triggered on this branch (default: main)",
    )
    parser.add_argument(
        "--use-agent", action=argparse.BooleanOptionalAction,
        default=os.environ.get("USE_AGENT", "").lower() not in ("false", "0", "no"),
        help="Use Claude Code agent (default: enabled, use --no-use-agent to disable)",
    )
    parser.add_argument(
        "--github-token",
        default=os.environ.get("BOT_PAT", os.environ.get("GH_PAT", os.environ.get("GITHUB_TOKEN", ""))),
        help="GitHub token",
    )
    parser.add_argument(
        "--no-analysis", action="store_true",
        help="with --output daily-issue: re-run transient failures and render each workflow's report from "
             "the CI ledger, with no agent and no summary (JOB_ANALYSES=off, with the summary and the trackers "
             "from the CI ledger)",
    )

    args = parser.parse_args()
    if args.no_analysis and args.output != "daily-issue":
        parser.error("--no-analysis re-runs failed jobs and writes the reports, which only --output daily-issue does")

    logging.basicConfig(
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        level=logging.INFO,
        stream=sys.stdout,
    )

    if not args.github_token:
        log.error("GitHub token required. Set GH_PAT.")
        sys.exit(1)

    if not args.use_agent and not args.no_analysis:
        if not os.environ.get("LLM_GATEWAY_KEY"):
            log.error("LLM_GATEWAY_KEY env var required.")
            sys.exit(1)
        if not os.environ.get("LLM_GATEWAY_URL"):
            log.error("LLM_GATEWAY_URL env var required.")
            sys.exit(1)

    failed = run_oneshot(
        args.github_token, args.bot_repo, args.output,
        args.workflows, args.hours_back, args.branch, args.job_name,
        use_agent=args.use_agent, analyze=not args.no_analysis,
    )
    # A workflow whose report could not be published fails the job, so the
    # breakage shows in Actions instead of only in the log.
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
