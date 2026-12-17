#!/usr/bin/env python3
"""Run one bot use case on a runner without writing anything to GitHub.

Every non-GET request through ``requests`` is refused, so reports are printed
instead of posted. Used to validate a branch on a runner container:

    python scripts/validate_live.py monitor|crossrun|daily|ledgersummary|tracker|cistatus|review
"""

import logging
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

import requests

_request = requests.Session.request


def _read_only(self, method, url, *args, **kwargs):
    if method.upper() not in ("GET", "HEAD"):
        raise RuntimeError(f"validate_live: blocked {method} {url}")
    return _request(self, method, url, *args, **kwargs)


requests.Session.request = _read_only

sys.path.insert(0, str(Path(__file__).resolve().parent))

BOT_REPO = "bingxche/sglang-ci-bot"
TOKEN = os.environ.get("GH_PAT") or os.environ.get("BOT_PAT") or ""
DATE = os.environ.get("VALIDATE_DATE") or datetime.now(timezone.utc).strftime("%Y-%m-%d")


def monitor():
    import monitor_ci
    wf = os.environ.get("VALIDATE_WORKFLOW", "nightly-amd-mi355x-disagg.yml")
    hours = int(os.environ.get("VALIDATE_HOURS", "24"))
    failed = monitor_ci.run_oneshot(TOKEN, None, "stdout", [wf], hours, "main", use_agent=True,
                                    job_name_filter=os.environ.get("VALIDATE_JOB_FILTER") or None)
    print("FAILED WORKFLOWS:", failed)


def crossrun():
    """Cross-Run Pattern Analysis on today's analyses (it only runs in the publishing path)."""
    import daily_cross_workflow_summary as s
    import monitor_ci as m
    from utils import claude_code_analyze, ensure_sglang_repo
    wf = os.environ.get("VALIDATE_WORKFLOW", "pr-test-amd.yml")
    issue = s.find_daily_issue(TOKEN, BOT_REPO, DATE)
    analyses = s.collect_workflow_analyses(TOKEN, BOT_REPO, issue).get(wf, [])
    runs = m._runs_from_analyses(analyses)
    print(f"{wf}: {len(analyses)} analyses in {len(runs)} runs")
    if len(runs) < 2:
        return
    patterns = m._compute_cross_run_patterns(runs)
    text = claude_code_analyze(
        prompt=m._build_cross_run_prompt(wf, runs, patterns, analyses),
        work_dir=ensure_sglang_repo(),
        context_files={"per-job-analyses.md": m._format_per_job_dump(analyses)},
        max_turns=150, timeout_secs=int(os.environ.get("CROSS_RUN_TIMEOUT_SECS", "1200")),
    )
    print(m._render_cross_run_summary(wf, runs, patterns, agent_text=text, use_agent=True))


def daily():
    import daily_cross_workflow_summary as s
    issue = s.find_daily_issue(TOKEN, BOT_REPO, DATE)
    analyses = s.collect_workflow_analyses(TOKEN, BOT_REPO, issue)
    print(f"issue #{issue}: {sum(len(v) for v in analyses.values())} analyses")
    snapshot = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    text = s.run_agent(
        s.build_workflows_block(analyses), s.fetch_yesterday_summary(TOKEN, BOT_REPO, DATE),
        DATE, snapshot, issue, s.MONITORED_WORKFLOWS,
        earlier_block=s.fetch_earlier_summary(TOKEN, BOT_REPO, issue),
    )
    print(s.render_summary_body(snapshot, text, True, analyses))
    print("SUSPECTS:", s.parse_suspect_prs_comment(s.render_summary_body(snapshot, text, True, analyses)))


def ledgersummary():
    """The summary from the ledger: a copy of the ledger branch updated in a local directory
    (VALIDATE_LEDGER_DIR), the notes agent on it, and the summary printed, not published. With
    VALIDATE_NOW (an ISO time, UTC unless it says) a replay as of then on the directory kept from
    that time, which is neither refreshed nor ticked (the daily issue it reads, for the summary
    it replaces and the analyses, is as it is now); with VALIDATE_LEDGER_ANALYSES=1 the agent also
    gets the per-job analyses, for a comparison."""
    import tempfile
    from datetime import timedelta
    import ledger
    import ledger_render as lr
    from monitor_ci import MONITORED_WORKFLOWS
    replay = os.environ.get("VALIDATE_NOW")
    now = datetime.fromisoformat(replay.replace("Z", "+00:00")) if replay else datetime.now(timezone.utc)
    now = now.replace(tzinfo=timezone.utc) if now.tzinfo is None else now.astimezone(timezone.utc)
    d = Path(os.environ.get("VALIDATE_LEDGER_DIR") or tempfile.mkdtemp(prefix="ledger-"))
    if replay and not (d / "problems.json").exists():
        raise SystemExit(f"VALIDATE_NOW needs VALIDATE_LEDGER_DIR kept from that time; {d} has no problems.json")
    src, local = ledger.GitHubStore(TOKEN, BOT_REPO), ledger.LocalStore(d)
    if not replay:
        # The days the live run reads: its tick rebuilds problems from KEEP_DAYS of jobs, the
        # summary reads JOBS_DAYS of jobs and runs.
        days = {"jobs": max(ledger.KEEP_DAYS, lr.JOBS_DAYS), "runs": lr.JOBS_DAYS}
        for path in ["problems.json", "notes.json"] + [f"{kind}/{now - timedelta(days=n):%Y-%m-%d}.json"
                                                       for kind, count in days.items() for n in range(count)]:
            if (d / path).exists():
                continue
            data, _ = src.get(path)
            if data is not None:
                local.put(path, data, None, "")
        ledger.tick(TOKEN, local, now - timedelta(hours=26), now, MONITORED_WORKFLOWS, BOT_REPO)
    out = d / "ledger-notes.json"
    print("NOTES STEP:", lr.notes_step(TOKEN, BOT_REPO, local, now, out,
                                       analyses=os.environ.get("VALIDATE_LEDGER_ANALYSES") == "1"))
    body, dropped, error = lr.publish_step(TOKEN, BOT_REPO, local, now, out, "print", "")
    (d / "summary.md").write_text(body, encoding="utf-8")
    print(body)
    print("DROPPED:", dropped)
    print("AGENT ERROR:", error or "none")
    print("LEDGER DIR:", d)


def tracker():
    import failure_tracker as t
    from monitor_ci import find_daily_issue
    issue = find_daily_issue(TOKEN, BOT_REPO, DATE)
    analyses = t.collect_tracked_analyses(TOKEN, BOT_REPO, issue)
    print(f"issue #{issue}: {sum(len(v) for v in analyses.values())} tracked analyses")
    rows = t.run_agent_extraction(analyses)
    print("AGENT ROWS:", None if rows is None else len(rows))
    for r in rows or []:
        print(" ", r)


def cistatus():
    import check_ci_for_pr
    check_ci_for_pr.check_ci_for_pr(TOKEN, int(os.environ.get("VALIDATE_PR", "47179")), post_comment_flag=False)



def review():
    import review_pr
    review_pr.review_pr(TOKEN, int(os.environ.get("VALIDATE_PR", "47179")), post_comment_flag=False)


CASES = {f.__name__: f for f in (monitor, crossrun, daily, ledgersummary, tracker, cistatus, review)}

if __name__ == "__main__":
    logging.basicConfig(format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
                        level=logging.INFO, stream=sys.stdout)
    CASES[sys.argv[1]]()
