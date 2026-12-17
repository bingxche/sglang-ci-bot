"""Check the ledger (``ledger.py``) against a daily issue: which failed jobs, failed tests,
commits, images, problems and fix PRs each one has that the other lacks. Prints a Markdown
report; ``--json`` also writes the counts and every mismatch.

The daily issue is read the way CI autofix reads it (``load_problems()``), so the problems
column is what autofix saw: a problem whose text names no test file has no tests there.
"""

import argparse
import json
import os
import re
import sys
from pathlib import Path

from autofix_select import load_problems, problem_tests
from daily_cross_workflow_summary import collect_workflow_analyses
from job_results import MONO_CHECK, test_name
from ledger import GitHubStore, LocalStore, load_jobs, _parse_when
from monitor_ci import find_daily_issue


def tests_of(rec: dict) -> list[dict]:
    """A record's failed tests: not its failed sgl-amd-mono checks, which the report names as no test."""
    return [f for f in rec["failures"] if not f["name"].startswith(MONO_CHECK)]


def norm(file: str, name: str) -> tuple[str, str]:
    """A test as both sides can name it: file name, and the function without class or parameters."""
    fn = re.split(r"\.|::", test_name(name).split("[")[0])[-1] if name else ""
    return Path(file).name, fn


def covers(tests: set, t: tuple[str, str]) -> bool:
    """Whether *tests* names *t*, or names its file without a function (all the file knows)."""
    return t in tests or (t[0], "") in tests or (not t[1] and any(f == t[0] for f, _ in tests))


def compare(analyses: dict[int, dict], problems, ledger_jobs: dict[int, dict], day: str) -> dict:
    out = {"jobs_report_only": [], "jobs_ledger_only": [], "tests": [], "commit": [], "image": [],
           "problems": [], "incomplete": [], "counts": {}}
    day_jobs = {j for j, rec in ledger_jobs.items() if (rec.get("completed_at") or "").startswith(day)}
    for jid, ja in analyses.items():
        if jid not in ledger_jobs:
            out["jobs_report_only"].append({"job": jid, "workflow": ja["workflow"], "name": ja["job_name"]})
    for jid in sorted(day_jobs - set(analyses)):
        rec = ledger_jobs[jid]
        out["jobs_ledger_only"].append({"job": jid, "workflow": rec["workflow"], "name": rec["name"],
                                        "conclusion": rec["conclusion"]})
    for jid, ja in analyses.items():
        rec = ledger_jobs.get(jid)
        if not rec or rec.get("aggregator"):
            continue  # an aggregator's failures are its source jobs', compared there
        if rec["extraction"] == "partial" or any(not f["name"] for f in rec["failures"]):
            # A ledger that knows only the file, or fewer failures than the harness counted,
            # can agree with the report by file alone; list it whatever the sets say.
            out["incomplete"].append({"job": jid, "workflow": ja["workflow"], "name": ja["job_name"],
                                      "extraction": rec["extraction"], "missing": rec["missing"],
                                      "file_only": sorted({Path(f["file"]).name for f in rec["failures"] if not f["name"]})})
        rep = {norm(f, n) for f, n in problem_tests([ja])}
        led = {norm(f["file"], f["name"]) for f in tests_of(rec) if not f.get("context")}
        led_ctx = {norm(f["file"], f["name"]) for f in tests_of(rec) if f.get("context")}
        rep_only = sorted(t for t in rep if not covers(led, t) and not covers(led_ctx, t))
        ctx_only = sorted(t for t in rep if not covers(led, t) and covers(led_ctx, t))
        led_only = sorted(t for t in led if not covers(rep, t))
        if rep_only or led_only or ctx_only:
            out["tests"].append({"job": jid, "workflow": ja["workflow"], "name": ja["job_name"],
                                 "extraction": rec["extraction"], "report_only": rep_only,
                                 "ledger_only": led_only, "report_has_image_baked": ctx_only})
        text = ja.get("analysis", "")
        commit = rec.get("commit") or rec.get("head_sha") or ""
        if commit and commit[:7] not in text:
            out["commit"].append({"job": jid, "ledger": commit[:10]})
        tag = (rec.get("image") or "").split(":")[-1]
        if tag and tag not in text:
            out["image"].append({"job": jid, "ledger": rec["image"]})
    for p in problems:
        jobs = [ledger_jobs[j["job_id"]] for j in p.jobs
                if j["job_id"] in ledger_jobs and not ledger_jobs[j["job_id"]].get("aggregator")]
        led = sorted({norm(f["file"], f["name"]) for r in jobs for f in tests_of(r)})
        prose = sorted({norm(f, n) for f, n in p.tests})
        job_level = sorted({(r.get("error") or {}).get("infra") or (r.get("error") or {}).get("kind") or ""
                            for r in jobs if not r["failures"]}
                           | {f["name"] for r in jobs for f in r["failures"] if f["name"].startswith(MONO_CHECK)} - {""})
        out["problems"].append({
            "id": p.id, "name": p.name, "jobs": len(p.jobs), "jobs_in_ledger": len(jobs),
            "prose_tests": prose, "ledger_tests_in_its_jobs": led, "ledger_job_level": job_level,
            "report_fix": p.fix_pr, "invisible_to_autofix": not p.tests,
        })
    out["counts"] = {
        "report_jobs": len(analyses), "ledger_jobs_that_day": len(day_jobs),
        "jobs_report_only": len(out["jobs_report_only"]), "jobs_ledger_only": len(out["jobs_ledger_only"]),
        "jobs_with_test_mismatch": len(out["tests"]),
        "jobs_read_incompletely": len(out["incomplete"]),
        "problems": len(problems), "problems_without_prose_tests": sum(1 for p in problems if not p.tests),
        "of_which_ledger_has_tests": sum(1 for x in out["problems"] if x["invisible_to_autofix"] and x["ledger_tests_in_its_jobs"]),
        "of_which_ledger_job_level": sum(1 for x in out["problems"] if x["invisible_to_autofix"]
                                         and not x["ledger_tests_in_its_jobs"] and x["ledger_job_level"]),
    }
    return out


def render(res: dict, issue: int, day: str) -> str:
    c = res["counts"]
    lines = [f"# Ledger vs daily issue #{issue} ({day})", "", "| | count |", "|---|---|"]
    lines += [f"| {k} | {v} |" for k, v in c.items()]
    lines += ["", "## Failed jobs only in the report", ""]
    lines += [f"- {j['job']} `{j['workflow']}` {j['name']}" for j in res["jobs_report_only"]] or ["none"]
    lines += ["", "## Failed jobs only in the ledger", ""]
    lines += [f"- {j['job']} `{j['workflow']}` {j['name']} ({j['conclusion']})" for j in res["jobs_ledger_only"]] or ["none"]
    lines += ["", "## Jobs whose failed tests differ", ""]
    for t in res["tests"]:
        lines.append(f"- {t['job']} `{t['workflow']}` {t['name']} (ledger: {t['extraction']})")
        for k in ("report_only", "ledger_only", "report_has_image_baked"):
            if t[k]:
                lines.append(f"  - {k}: " + ", ".join(f"`{f}::{n}`" if n else f"`{f}`" for f, n in t[k]))
    lines += ["", "## Jobs the ledger read only by file, or partly", ""]
    lines += [f"- {t['job']} `{t['workflow']}` {t['name']} ({t['extraction']}, {t['missing']} unnamed)"
              + (f"; file only: {', '.join(t['file_only'])}" if t["file_only"] else "") for t in res["incomplete"]] or ["none"]
    lines += ["", "## Problems autofix saw without tests", ""]
    for p in res["problems"]:
        if p["invisible_to_autofix"]:
            led = ", ".join(f"`{f}::{n}`" if n else f"`{f}`" for f, n in p["ledger_tests_in_its_jobs"][:6]) or "none"
            lines.append(f"- {p['id']} {p['name'][:80]} — ledger tests: {led}; job-level: {', '.join(p['ledger_job_level']) or 'none'}")
    lines += ["", f"Commit not in the analysis: {len(res['commit'])} jobs; image tag not in the analysis: {len(res['image'])} jobs."]
    return "\n".join(lines) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--date", required=True, help="the daily issue's UTC date, YYYY-MM-DD")
    ap.add_argument("--local", help="the ledger directory (default: the bot repo's ledger branch)")
    ap.add_argument("--json", help="also write the full result here")
    args = ap.parse_args()
    token = os.environ["GH_PAT"]
    bot_repo = os.environ.get("BOT_REPO", "bingxche/sglang-ci-bot")
    issue = find_daily_issue(token, bot_repo, args.date)
    if not issue:
        print(f"no daily issue for {args.date}", file=sys.stderr)
        return 1
    store = LocalStore(args.local) if args.local else GitHubStore(token, bot_repo)
    jobs = {int(r["job_id"]): r for r in load_jobs(store, _parse_when(args.date + "T23:59:59", None), days=7)}
    analyses = {ja["job_id"]: {**ja, "workflow": wf}
                for wf, jas in collect_workflow_analyses(token, bot_repo, issue).items() for ja in jas}
    res = compare(analyses, load_problems(token, bot_repo, issue), jobs, args.date)
    print(render(res, issue, args.date))
    if args.json:
        Path(args.json).write_text(json.dumps(res, indent=1, default=list), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
