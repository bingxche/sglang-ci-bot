#!/usr/bin/env python3
"""ci-autofix: fix AMD scheduled-CI failures on sglang ``main`` (and sgl-amd-mono's
nightly) and open PRs.

The feature is these modules, switched by one repository variable,
``AUTOFIX_MODE`` (``autofix_config.mode()``): ``off`` (the default) does
nothing at all, ``live`` runs.

  autofix.py         the two jobs of a tick, the smoke test, the command line
  autofix_config.py  the switch and every limit
  autofix_select.py  which problems of the daily report to try, and when
  autofix_ci.py      sglang CI: job names, dispatch recipes, test results in logs
  autofix_agents.py  one attempt: fix agent, code checks, review agent
  autofix_pr.py      code gates on the patch, the PR's title and body
  autofix_state.py   state on the daily issue, the queue notice
  autofix_github.py  GitHub reads and the guarded writes, git

Each tick (``ci-autofix.yml``, after every CI-monitor run) is two jobs.

``fix`` (``fix_phase()``) runs the agents. Code an agent runs (a test it
wrote, under pytest) can read its parent processes' environment, so this job
holds only a read token and writes nothing to GitHub. It picks problems
(``autofix_select.build_plan()``, at most ``AUTOFIX_MAX_PER_HOUR`` starts per
hour), lets the agents fix and review them (``autofix_agents.start_attempt()``),
and hands its state and patches to the next job as an artifact.

``publish`` (``publish_phase()``) runs no agent and does every write, as the
owner of ``AUTOFIX_TOKEN``: it commits each patch, pushes
``bingxche/autofix-<id>-<slug>`` to sgl-project/sglang (sgl-amd-mono for its
nightly) and dispatches the failed job there (``push_and_dispatch()``). On
later ticks it reads the run (``autofix_ci.verify_run()``): every test of the problem must PASS, without a
retry, on the same workflow, job, ROCm version and runner. Then it opens a
PR, ready for review; a failed run gives the agent a second attempt, and after
``MAX_ATTEMPTS`` the branch is deleted. It also writes the daily issue.

``--smoke-*`` runs the chain for one past problem without opening a PR or
writing the daily issue.
"""

import argparse
import concurrent.futures
import json
import logging
import os
import re
import shutil
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent))

from autofix_agents import AttemptResult, deepen_clone, previous_attempt_text, start_attempt  # noqa: E402
from autofix_ci import (  # noqa: E402
    Recipe,
    recipe_for,
    verify_run,
    workflow_yaml_at,
)
from autofix_config import (  # noqa: E402
    AUTOFIX_WORKFLOWS,
    DISPATCH_TIMEOUT_HOURS,
    DISPUTE_TRIES,
    FIX_REPOS,
    MAX_ATTEMPTS,
    MAX_STATE_DIFF,
    MAX_UNAVAILABLE,
    MODES,
    RERUN_SKIPS,
    RERUN_WORKFLOW,
    SPUR_TIMEOUT_HOURS,
    max_per_hour_from_env,
    mode_from_env,
)
from autofix_github import (  # noqa: E402
    GitHub,
    check_branch,
    clean_checkout,
    clean_git_env,
    find_dispatched_run,
    for_repo,
    git,
    push_branch,
)
from autofix_pr import diff_files, open_pr, pr_template, render_pr_body, workaround_signals  # noqa: E402
from autofix_select import (  # noqa: E402
    build_plan,
    find_fix_pr,
    load_problems,
    newest_failure,
    mono_run_facts,
    plan_hour,
    plan_jobs,
    plan_recipes,
    problem_errors,
    problem_repo,
    problem_tests,
    run_id_of,
    same_test,
    suspect_in,
)
from autofix_shadow import summary as shadow_summary  # noqa: E402
from autofix_shepherd import table_comment, update_open_prs  # noqa: E402
from autofix_state import (  # noqa: E402
    DISPUTE_MARKER,
    add_event,
    find_issue,
    find_log_comment,
    new_day_state,
    read_state,
    render_dispute_notice,
    render_log_comment,
    render_queue_notice,
)
from monitor_ci import get_issue_comments  # noqa: E402
from utils import (  # noqa: E402
    GH_RETRY_DELAYS,
    GH_RETRY_ERRORS,
    GH_RETRY_STATUSES,
    REPO,
    ensure_sglang_repo,
    ensure_source_repo,
    post_comment,
    source_repo_path,
    update_comment,
    workflow_repo,
)

log = logging.getLogger("autofix")


STATE_FILE = "state.json"
SMOKE_FILE = "smoke.json"


def save_handoff(handoff: Path, issue_num: int, state: dict) -> None:
    handoff.mkdir(parents=True, exist_ok=True)
    (handoff / STATE_FILE).write_text(json.dumps({"issue": issue_num, "state": state}))


def patch_path(handoff: Path, pid: str) -> Path:
    return handoff / "patches" / f"{pid}.patch"


def repo_of(entry: dict) -> str:
    """The repo a problem's branches and PR are in (kept on the entry: a finished one has no plan)."""
    return entry.get("repo") or (entry.get("plan") or {}).get("repo") or REPO


def poll_dispatched(pid: str, entry: dict, gh: GitHub, now: datetime) -> tuple[str, dict | None]:
    """``("waiting" | "verified" | "failed", verification)`` for a dispatched attempt."""
    rec, plan = entry["attempt"], entry["plan"]
    gh = for_repo(gh, repo_of(entry))
    started = rec.get("dispatch_started")
    if not entry.get("run_id"):
        run = find_dispatched_run(gh, plan["recipe"], rec["branch"], rec["head_sha"],
                                  datetime.fromisoformat(rec["dispatched_at"]),
                                  datetime.fromisoformat(started) if started else None)
        if not run:
            if now - datetime.fromisoformat(rec["dispatched_at"]) > timedelta(hours=1):
                return "failed", {"reasons": ["the dispatched run never appeared"], "results": [], "inconclusive": True}
            return "waiting", None
        entry["run_id"], entry["run_url"] = run["id"], run["html_url"]
    run = gh.run(entry["run_id"], fresh=True)
    v = verify_run(plan, rec, run, gh.jobs(entry["run_id"], fresh=True), gh.job_log)
    if not v["done"]:
        hours = SPUR_TIMEOUT_HOURS if plan["recipe"].get("dispatch_ref") else DISPATCH_TIMEOUT_HOURS
        if now - datetime.fromisoformat(rec["dispatched_at"]) > timedelta(hours=hours):
            return "failed", {**v, "reasons": [f"the run did not finish in {hours} h"], "inconclusive": True}
        return "waiting", None
    return ("verified" if v["ok"] else "failed"), v


def push_and_dispatch(plan: dict, rec: dict, patch: bytes, gh: GitHub) -> None:
    """Commit the fix job's *patch* on its base as the token's owner, push the branch, dispatch the job.

    Sets ``rec["head_sha"]`` as soon as the branch is pushed (so a failed
    dispatch still leaves a record of the branch to delete) and
    ``rec["dispatched_at"]`` after the dispatch. The commit is made in a
    fresh clone with no hooks and no user or system git config: the shared
    clone and the home directory are writable by code the fix job's agent ran.
    """
    check_branch(rec["branch"])
    source = plan.get("repo") or REPO
    gh = for_repo(gh, source)
    with tempfile.TemporaryDirectory() as tmp:
        env = clean_git_env(Path(tmp))
        repo = Path(tmp) / "checkout"
        clean_checkout(repo, rec["base_sha"], env, source)
        git(repo, "-c", "core.hooksPath=/dev/null", "apply", "--binary", "--index", "-", input=patch,
            timeout=120, env=env)
        rec["head_sha"] = push_branch(repo, rec["branch"], rec["message"], gh, env=env)
    if plan["recipe"]["workflow"] == RERUN_WORKFLOW and any(
            f.startswith(RERUN_SKIPS) for f in diff_files(patch.decode(errors="replace"))):
        # rerun-test runs the test file alone, with its own workflow and CI scripts from main.
        plan["recipe"] = plan.pop("fallback_recipe")
        plan["arc_because"] = "the fix changes CI files rerun-test does not run"
    if plan.get("fallback_recipe"):
        first = plan["recipe"]["workflow"]
        try:
            # A run in Crusoe's dispatch group (someone's, or ours from this tick) would be cancelled by
            # ours; rerun-test's runs share no group.
            if first == RERUN_WORKFLOW or not gh.dispatch_busy(first):
                dispatch(plan["recipe"], rec, gh)
                return
            why = "Crusoe is busy"
        except Exception as exc:  # e.g. the workflow's inputs changed on main: ARC can still run it
            why = f"the {first} dispatch failed ({exc})"[:200]
        log.info("%s: %s; dispatching on ARC", rec["branch"], why)
        plan["recipe"] = plan.pop("fallback_recipe")
        plan["arc_because"] = why
    dispatch(plan["recipe"], rec, gh)


def dispatch(recipe: dict, rec: dict, gh: GitHub) -> None:
    """Dispatch *recipe* on the attempt's commit; the times bracket the run ``find_dispatched_run()`` looks for."""
    started = datetime.now(timezone.utc).isoformat()
    gh.dispatch(rec["branch"], rec["head_sha"], recipe)
    rec.update(dispatch_started=started, dispatched_at=datetime.now(timezone.utc).isoformat())


def try_fallback(plan: dict, rec: dict, entry: dict, v: dict, gh: GitHub) -> bool:
    """When Crusoe could not judge the fix, re-run it on ARC (same branch, same attempt).
    The plan changes only once the ARC dispatch went through."""
    if not (v.get("inconclusive") and plan.get("fallback_recipe")):
        return False
    dispatch(plan["fallback_recipe"], rec, gh)
    plan["recipe"] = plan.pop("fallback_recipe")
    entry.update(run_id=None, run_url="")
    return True


def try_rerun(plan: dict, rec: dict, entry: dict, v: dict, gh: GitHub) -> bool:
    """When a job crashed, timed out or was cancelled before the tests ran, run the same commit again,
    once per attempt: no agent runs and no attempt is used."""
    if not v.get("cut_short") or rec.get("reran"):
        return False
    dispatch(plan["recipe"], rec, gh)
    rec["reran"] = True
    entry.update(run_id=None, run_url="")
    return True


def delete_pushed(entry: dict, gh: GitHub) -> None:
    """Delete every branch this problem pushed (the publish job holds the token for it)."""
    gh = for_repo(gh, repo_of(entry))
    for branch in entry.get("pushed") or []:
        gh.delete_branch(branch)
    entry.pop("pushed", None)


def give_up(state: dict, pid: str, entry: dict, now: datetime, event: str, reason: str) -> None:
    """The one way a problem ends without a fix. The branches it lists in `pushed` are deleted by the next
    publish job; a branch a PR used is not listed, so people can reopen that PR."""
    entry.update(status="gave-up", reason=reason, updated=now.isoformat(timespec="seconds"))
    add_event(state, now, pid, event, reason)
    _slim(entry)


def end_attempt(state: dict, pid: str, entry: dict, now: datetime, what: str, reason: str,
                gh: GitHub, previous: str = "") -> None:
    """An attempt failed: try again, or after ``MAX_ATTEMPTS`` give up and delete the branch."""
    entry["updated"] = now.isoformat(timespec="seconds")
    if entry["attempts"] >= MAX_ATTEMPTS:
        give_up(state, pid, entry, now, f"{what} on attempt {entry['attempts']}; gave up", f"{what}: {reason}")
        delete_pushed(entry, gh)
    else:
        entry.update(status="retry", reason=f"{what}: {reason}",
                     previous=previous or f"# Previous attempt: {what}\n\n{reason}\n")
        add_event(state, now, pid, f"{what} on attempt {entry['attempts']}; trying again", reason)


def check_opened(pid: str, entry: dict, gh: GitHub, state: dict, now: datetime) -> None:
    """An opened fix whose PR people closed without merging gives the problem up: people decide whether
    it is tried again (repo owner's decision, 2026-12-18), and its branch stays, so they can reopen the
    PR. A merged one is not read again; one that cannot be read now is read next tick."""
    m = re.fullmatch(r"https://github\.com/([\w.-]+/[\w.-]+)/pull/(\d+)", entry.get("pr") or "")
    if not m or entry.get("merged_at"):
        return
    try:
        pr = for_repo(gh, m.group(1)).pull(int(m.group(2)))  # the PR's own repo, as the URL names it
    except requests.RequestException as exc:
        log.warning("%s: its PR cannot be read now (%s)", pid, exc.__class__.__name__)
        return
    if pr and pr.get("merged_at"):
        entry["merged_at"] = pr["merged_at"]
    elif pr and pr.get("state") == "closed":
        # Named with its repo: a bare #N on the daily issue links to this repo's own #N.
        quiet = m.group(0).replace("//github.com", "//redirect.github.com", 1)  # no "mentioned this" on the PR
        link = f"[{m.group(1).split('/')[-1]}#{m.group(2)}]({quiet})"
        give_up(state, pid, entry, now, f"PR {link} closed unmerged; gave up", f"PR {link} closed unmerged")


def check_dispatched(pid: str, entry: dict, gh: GitHub, state: dict, now: datetime, template: str) -> None:
    """Read a dispatched attempt's run; open the PR, retry, or give up."""
    rec = entry["attempt"]
    gpt = (rec.get("checks") or {}).get("gpt_review") or \
        ((entry.get("shadow") or {}).get(str(entry.get("attempts"))) or {}).get("verdict")
    if (rec.get("fix") or {}).get("fix_kind") == "workaround" or workaround_signals(rec.get("diff") or ""):
        event, why = "a workaround, which the bot no longer opens; gave up", "a workaround (dispatched before 2026-12-16)"
    elif gpt != "PASS":
        event, why = ("the GPT review did not pass it, which it now must; gave up",
                      f"no GPT review PASS ({gpt or 'none'}; dispatched before 2026-12-18)")
    else:
        event = why = ""
    if why:
        # Dispatched before the bot stopped opening workarounds (2026-12-16), or before the GPT review bound
        # (2026-12-18) without its PASS: never opened from here. A PR already opened from its branch, at any
        # head, keeps it; the shepherd's table says what it needs.
        prs = for_repo(gh, repo_of(entry)).prs_for_branch(rec["branch"])
        if any(p.get("state") == "open" for p in prs):
            pr = next(p for p in prs if p.get("state") == "open")
            entry.pop("pushed", None)
            entry.update(status="opened", pr=pr["html_url"], updated=now.isoformat(timespec="seconds"))
            _slim(entry)
            return
        give_up(state, pid, entry, now, event, why)
        if prs:  # a PR used the branch: it stays, so people can reopen that PR
            entry.pop("pushed", None)
        else:
            delete_pushed(entry, gh)
        return
    result, v = poll_dispatched(pid, entry, gh, now)
    if result == "waiting":
        return
    entry["updated"] = now.isoformat(timespec="seconds")
    plan, rec = entry["plan"], entry["attempt"]
    repo = repo_of(entry)
    rgh = for_repo(gh, repo)
    if result == "verified":
        if not rgh.pr_for_branch(rec["branch"], rec["head_sha"]):
            since = (plan.get("first_fail") or {}).get("at") or rec["dispatched_at"]
            other = find_fix_pr(rgh, [tuple(t) for t in plan["tests"]], since,
                                exclude=suspect_in(plan.get("suspect"), repo),
                                failed_at=max(filter(None, [(plan.get("last_fail") or {}).get("at"),
                                                            newest_failure(rgh, plan.get("jobs") or [])]), default=None))
            # The stalled PRs autofix went ahead of: one may have merged since, or closed.
            current = {n: rgh.pull(n) for n in plan.get("stalled_fix_prs") or []}
            if any(pr is None for pr in current.values()):
                return  # whether it merged cannot be read now: ask again next tick
            other = other or next((n for n, pr in current.items() if pr.get("merged_at")), None)
            if other is not None:
                give_up(state, pid, entry, now, "fix passed, but another fix PR came first", f"#{other} came first")
                delete_pushed(entry, gh)
                return
            plan["stalled_fix_prs"] = [n for n, pr in current.items() if pr.get("state") == "open"]
        pr = open_pr(plan, rec, v, rgh, template if repo == REPO else pr_template(repo))
        entry.pop("pushed", None)  # the PR's branch stays
        entry.update(status="opened", pr=pr["html_url"])
        add_event(state, now, pid, "fix passed on AMD GPUs; PR opened", pr["html_url"])
        _slim(entry)
        return
    if try_fallback(plan, rec, entry, v, rgh):
        what = "rerun-test" if plan["recipe"]["workflow"] == RERUN_WORKFLOW else "Crusoe"
        add_event(state, now, pid, f"the {what} run could not tell; re-running the job on ARC",
                  "; ".join(v.get("reasons") or [])[:300])
        return
    why = "; ".join([*(v.get("cut_short") or []), *dict.fromkeys(v.get("reasons") or [])])
    try:
        if try_rerun(plan, rec, entry, v, rgh):
            add_event(state, now, pid, "the GPU run stopped before the tests ran; running the same fix again",
                      f"{v.get('run_url')}: {why}")
            return
    except requests.HTTPError as exc:  # GitHub refused it (e.g. the branch is gone): asking every tick would never end
        if not 400 <= getattr(exc.response, "status_code", 0) < 500 or _refusal_wait(exc.response) is not None:
            raise  # a 5xx or a rate limit: the next tick asks again
        why += f"; GitHub refused to run it again ({exc.response.status_code})"
    end_attempt(state, pid, entry, now, "GPU run did not reach the tests" if v.get("not_run") else "GPU check failed",
                why[:400], gh, previous=previous_attempt_text(rec, v, gh, plan))


def mark_running(state: dict, plan: dict, n: int, now: datetime) -> None:
    """Count attempt *n* before it runs: a fix job that is killed mid-attempt has still used it."""
    entry = state["problems"].setdefault(plan["id"], {"attempts": 0})
    entry.update(status="running", attempts=n, name=plan["name"], plan=plan, updated=now.isoformat(timespec="seconds"))
    if plan.get("repo"):
        entry["repo"] = plan["repo"]
    entry.pop("skip", None)


def finish_interrupted(state: dict, now: datetime) -> None:
    """Attempts a killed fix job left `running` count as failed: try again, or give up."""
    for pid, entry in state["problems"].items():
        if entry.get("status") != "running":
            continue
        reason = "the fix job stopped before the attempt finished"
        if entry["attempts"] >= MAX_ATTEMPTS:
            give_up(state, pid, entry, now, f"attempt {entry['attempts']} did not finish; gave up", reason)
        else:
            entry.update(status="retry", reason=reason, updated=now.isoformat(timespec="seconds"),
                         previous=f"# Previous attempt: did not finish\n\n{reason}\n")
            add_event(state, now, pid, f"attempt {entry['attempts']} did not finish; trying again", reason)


def record_attempt(state: dict, pid: str, plan: dict, n: int, result: AttemptResult, now: datetime) -> None:
    entry = state["problems"].setdefault(pid, {"attempts": n})
    entry.update(name=plan["name"], plan=plan, attempts=n, updated=now.isoformat(timespec="seconds"))
    if plan.get("repo"):
        entry["repo"] = plan["repo"]
    entry.pop("skip", None)
    if result.status == "model-unavailable":
        # Not an attempt: the agent never ran. Back to where the problem was.
        entry["attempts"] = n - 1
        entry["unavailable"] = entry.get("unavailable", 0) + 1
        if entry["unavailable"] >= MAX_UNAVAILABLE:
            give_up(state, pid, entry, now, "model unavailable again; gave up",
                    f"model unavailable {entry['unavailable']} times: {result.reason}")
        elif n > 1:
            entry["status"] = "retry"
            add_event(state, now, pid, "model unavailable; not fixed this hour", result.reason)
        else:
            entry.pop("status", None)
            add_event(state, now, pid, "model unavailable; not fixed this hour", result.reason)
        return
    entry.pop("previous", None)
    if result.status == "ready":
        entry.update(status="ready", attempt={k: v for k, v in result.record.items() if k != "patch"}, reason="")
        add_event(state, now, pid, f"attempt {n}: the fix passed the checks and the review")
    elif result.status == "disputed":  # the publish job hands both arguments to the user
        state.setdefault("pending_disputes", []).append({"id": pid, "name": plan["name"], "attempt": n, **result.record})
        give_up(state, pid, entry, now, f"attempt {n}: the reviewers disagree; not published, for the user to decide",
                result.reason)
    elif n >= MAX_ATTEMPTS or result.status == "no-fix":
        give_up(state, pid, entry, now, f"attempt {n}: gave up", result.reason)
    else:
        entry.update(status="retry", reason=result.reason, previous=result.record.get("previous")
                     or f"# Previous attempt: rejected before the GPU re-run\n\n{result.reason}\n")
        add_event(state, now, pid, f"attempt {n}: rejected before the GPU run", result.reason)
    if result.shadow:  # the GPT review's last verdict (it acted already, in start_attempt())
        entry.setdefault("shadow", {})[str(n)] = result.shadow
        event, detail = shadow_summary(result.shadow)
        add_event(state, now, pid, f"attempt {n}: {event}", detail)


def write_log(token: str, bot_repo: str, issue_num: int, comment: dict | None, state: dict,
              mode: str, cap: int, now: datetime) -> dict:
    """The log comment with the state, retried on 5xx, rate limits and connection errors: the publish job
    writes it after it has pushed, dispatched and opened PRs, and a lost write loses the tick's state."""
    body = render_log_comment(state, mode, cap, now)
    unsure = False  # a post failed, and may have landed: look before posting again
    for delay in (*GH_RETRY_DELAYS, None):
        try:
            if unsure and not comment:
                comment = find_log_comment(token, bot_repo, issue_num)
                unsure = False
            if comment:
                return update_comment(token, bot_repo, comment["id"], body)
            unsure = True
            return post_comment(token, bot_repo, issue_num, body)
        except (requests.HTTPError, *GH_RETRY_ERRORS) as exc:
            wait = 0
            if isinstance(exc, requests.HTTPError):
                wait = _refusal_wait(exc.response) if exc.response is not None else None
            if delay is None or wait is None:
                raise
            delay = max(delay, wait)
            log.warning("Writing the autofix log failed (%s); retrying in %d s", exc, delay)
        time.sleep(delay)
    raise AssertionError("unreachable")


def _refusal_wait(resp: requests.Response) -> float | None:
    """Seconds to wait before writing again after *resp*, or None when waiting will not help: a 5xx
    (0: the usual delays), or a rate limit, waited out as GitHub asks: its Retry-After, a spent primary
    limit until it resets, else a minute (at most an hour)."""
    if resp.status_code in GH_RETRY_STATUSES:
        return 0
    headers = resp.headers
    if not (resp.status_code == 429 or resp.status_code == 403 and (
            "rate limit" in resp.text.lower() or "Retry-After" in headers or headers.get("x-ratelimit-remaining") == "0")):
        return None
    if headers.get("Retry-After", "").isdigit():
        return min(int(headers["Retry-After"]), 3600)
    if headers.get("x-ratelimit-remaining") == "0" and headers.get("x-ratelimit-reset", "").isdigit():
        return min(max(0.0, int(headers["x-ratelimit-reset"]) - time.time()) + 1, 3600)
    return 60


def drop_same_tests(state: dict, eligible: list[dict], now: datetime) -> list[dict]:
    """*eligible* without the plans whose tests another problem already has: one failure can
    carry several problem IDs (R620, R621 and R622 on Dec 4 were one, fixed three times). The
    other problem is one the state holds an attempt of, whatever came of it, or a plan of this
    hour with more failed jobs."""
    # A test is the same test whatever form names it: ``python/sglang/x.py`` or ``sglang/x.py``,
    # ``TestX::test_y`` or ``TestX.test_y[p]`` (the analyses' tables and the ledger name them
    # differently, and the state keeps the tests of earlier attempts as they were named then).
    # Tests of one repo only: sgl-amd-mono's `test/unit/test_contract.py` is not sglang's.
    taken = [(t, pid, entry.get("name") or pid, repo_of(entry)) for pid, entry in state["problems"].items()
             if entry.get("status") for t in entry.get("tests") or (entry.get("plan") or {}).get("tests") or []]
    kept = []
    for plan in sorted(eligible, key=lambda p: -p["failed_jobs"]):
        repo = plan.get("repo") or REPO
        other = next((name for t in plan["tests"] for u, pid, name, r in taken
                      if pid != plan["id"] and r == repo and same_test(t, u)), None)
        if other is None:
            kept.append(plan)
            taken += [(t, plan["id"], plan["name"], repo) for t in plan["tests"]]
            continue
        why = f"its tests are those of another problem ({other})"
        entry = state["problems"].setdefault(plan["id"], {"attempts": 0})
        if entry.get("skip") != why:
            add_event(state, now, plan["id"], "not fixed", why)
        entry.update(skip=why, name=plan["name"], updated=now.isoformat(timespec="seconds"))
    return kept


def fix_phase(token: str, bot_repo: str, mode: str, cap: int, gh: GitHub, handoff: Path,
              now: datetime | None = None) -> int:
    """The fix job: pick problems, run the agents, gate the patches. Writes only *handoff*."""
    if mode != "live":
        log.info("AUTOFIX_MODE=%s; nothing to do", mode)
        return 0
    now = now or datetime.now(timezone.utc)
    issue_num = find_issue(token, bot_repo, now.strftime("%Y-%m-%d"))
    if not issue_num:
        log.info("No daily issue for %s", now.strftime("%Y-%m-%d"))
        return 0
    old, _ = read_state(token, bot_repo, issue_num, now)
    state = new_day_state(old, now.strftime("%Y-%m-%d"), now)
    finish_interrupted(state, now)
    ensure_sglang_repo()
    for repo in FIX_REPOS:
        if repo != REPO:
            ensure_source_repo(repo)
    yaml = workflow_yaml_at("origin/main")

    eligible, retries = [], []
    for p in load_problems(token, bot_repo, issue_num):
        entry = state["problems"].get(p.id, {})
        # A fix dropped for another fix PR was not the bot's failure: when that PR did not merge,
        # no longer counts (closed, or made for something else) and the test still fails, it is
        # tried again.
        other = re.fullmatch(r"#(\d+) came first", entry.get("reason") or "")
        waited = (entry.get("status") == "gave-up" and other and entry.get("attempts", 0) < MAX_ATTEMPTS
                  and not (for_repo(gh, repo_of(entry)).pull(int(other.group(1))) or {}).get("merged_at"))
        if entry.get("status") in ("ready", "dispatched", "opened", "gave-up") and not waited:
            continue
        try:
            plan, why = build_plan(p, gh, yaml, now)
        except requests.RequestException as exc:
            plan, why = None, f"GitHub API error ({exc.__class__.__name__})"
        except Exception as exc:  # one malformed problem must not stop the others
            log.exception("%s: planning failed", p.id)
            plan, why = None, f"could not plan it ({exc.__class__.__name__}: {exc})"[:300]
        if plan:
            (retries if entry.get("status") == "retry" else eligible).append(plan)
            continue
        entry = state["problems"].setdefault(p.id, {"attempts": 0})
        if entry.get("skip") != why:
            add_event(state, now, p.id, "not fixed", why)
        entry.update(skip=why, name=p.name)
        if not entry.get("status"):  # a waiting retry keeps its time, so a stale one ends after 3 days
            entry["updated"] = now.isoformat(timespec="seconds")
    eligible = drop_same_tests(state, eligible, now)
    start, new_waiting = plan_hour(state, eligible, now, cap)
    state["pending_notices"] = new_waiting
    # Saved before the long attempts, so a crash cannot forget who started this hour.
    save_handoff(handoff, issue_num, state)

    # Second attempts (outside the cap) and this hour's new problems, in parallel.
    work = [(plan, state["problems"][plan["id"]]["attempts"] + 1, state["problems"][plan["id"]].get("previous", ""))
            for plan in retries]
    work += [(plan, state["problems"].get(plan["id"], {}).get("attempts", 0) + 1, "") for plan in start]
    if not work:
        return 0
    for plan, n, _ in work:
        mark_running(state, plan, n, now)
    save_handoff(handoff, issue_num, state)
    deepen_clone([plan for plan, _, _ in work])
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(work)) as pool:
        futures = {pool.submit(start_attempt, plan, n, gh, "origin/main", prev): (plan, n)
                   for plan, n, prev in work}
        for fut in concurrent.futures.as_completed(futures):
            plan, n = futures[fut]
            try:
                result = fut.result()
            except Exception as exc:  # one problem's crash must not lose the others
                log.exception("%s: attempt %d crashed", plan["id"], n)
                result = AttemptResult("failed", f"attempt crashed: {exc}"[:300])
            if result.status == "ready":
                path = patch_path(handoff, plan["id"])
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(result.record["patch"])
            record_attempt(state, plan["id"], plan, n, result, now)
            save_handoff(handoff, issue_num, state)
    return 0


def publish_phase(token: str, bot_repo: str, mode: str, cap: int, gh: GitHub, handoff: Path,
                  now: datetime | None = None) -> int:
    """The publish job: push and dispatch ready fixes, check dispatched runs, open PRs, write the daily issue."""
    if mode != "live":
        log.info("AUTOFIX_MODE=%s; nothing to do", mode)
        return 0
    now = now or datetime.now(timezone.utc)
    if (handoff / STATE_FILE).exists():
        data = json.loads((handoff / STATE_FILE).read_text())
        issue_num, state = data["issue"], data["state"]
        comment = find_log_comment(token, bot_repo, issue_num)
    else:  # the fix job found no issue, or did not get far
        issue_num = find_issue(token, bot_repo, now.strftime("%Y-%m-%d"))
        if not issue_num:
            return 0
        old, comment = read_state(token, bot_repo, issue_num, now)
        state = new_day_state(old, now.strftime("%Y-%m-%d"), now)
    issue_url = f"https://github.com/{bot_repo}/issues/{issue_num}"
    ensure_sglang_repo()
    template = pr_template()

    waiting = state.pop("pending_notices", [])
    if waiting:
        try:  # a notice: its failure must not keep the state from being written; the next tick sends it
            post_comment(token, bot_repo, issue_num, render_queue_notice(waiting, cap, now, issue_url))
        except requests.RequestException:
            log.exception("Posting the queue notice failed")
            ids = {q["id"] for q in waiting}
            state["notified"] = [i for i in state["notified"] if i not in ids]
            state["notices"] = [n for n in state["notices"] if not ids & set(n["ids"])]
    for dispute in [d for d in state.pop("pending_disputes", None) or [] if isinstance(d, dict) and d.get("id")]:
        try:
            # A post that failed may have landed: look on its issue before posting again.
            if dispute.get("tries") and any(
                    DISPUTE_MARKER in (c.get("body") or "") and f"<!-- {dispute['id']} -->" in (c.get("body") or "")
                    for c in get_issue_comments(token, bot_repo, dispute["issue"])):
                continue
            post_comment(token, bot_repo, issue_num, render_dispute_notice(dispute, issue_url))
        except Exception as exc:  # the state is written either way; the next tick tries again
            log.exception("Posting the dispute notice of %s failed", dispute["id"])
            # Where a timed-out post may be; the state keeps only the patch's head (the notice says so).
            dispute.update(tries=dispute.get("tries", 0) + 1, issue=issue_num,
                           diff=str(dispute.get("diff") or "")[:MAX_STATE_DIFF])
            if dispute["tries"] < DISPUTE_TRIES:
                state.setdefault("pending_disputes", []).append(dispute)
            else:
                add_event(state, now, dispute["id"], f"the dispute notice was not posted after {DISPUTE_TRIES} tries",
                          f"{exc.__class__.__name__}: {exc}"[:300])

    for pid, entry in state["problems"].items():
        try:
            status = entry.get("status")
            if status == "ready":
                path = patch_path(handoff, pid)
                if not path.exists():
                    end_attempt(state, pid, entry, now, "lost the patch", "the fix job's artifact has no patch", gh)
                    continue
                rec = entry["attempt"]
                try:
                    push_and_dispatch(entry["plan"], rec, path.read_bytes(), gh)
                except Exception as exc:  # git timeouts too: the entry must not stay `ready`
                    if rec.get("head_sha"):
                        entry["pushed"] = sorted({*entry.get("pushed", []), rec["branch"]})
                    end_attempt(state, pid, entry, now, "push or dispatch failed", str(exc)[:300], gh)
                    continue
                entry["pushed"] = sorted({*entry.get("pushed", []), rec["branch"]})
                entry.update(status="dispatched", run_id=None, run_url="", updated=now.isoformat(timespec="seconds"))
                add_event(state, now, pid, f"attempt {entry['attempts']}: fix pushed, job dispatched",
                          rec["branch"] + (f" (on ARC: {entry['plan']['arc_because']})"
                                           if entry["plan"].get("arc_because") else ""))
            elif status == "dispatched":
                check_dispatched(pid, entry, gh, state, now, template)
            elif status == "opened":
                check_opened(pid, entry, gh, state, now)
            elif status == "retry" and now - datetime.fromisoformat(entry["updated"]) > timedelta(days=3):
                give_up(state, pid, entry, now, "waited 3 days for another attempt; gave up",
                        entry.get("skip") or "no second attempt started")
            if entry.get("status") == "gave-up" and entry.get("pushed"):
                delete_pushed(entry, gh)
        except Exception as exc:  # one problem's error must not lose the others' state
            log.exception("%s: publishing failed", pid)
            add_event(state, now, pid, "publishing failed", str(exc))
    written = write_log(token, bot_repo, issue_num, comment, state, mode, cap, now)
    try:  # advice only, after the state is safe
        mine, made_at = table_comment(get_issue_comments(token, bot_repo, issue_num),
                                      ((written or {}).get("user") or {}).get("login", ""))
        body = update_open_prs(gh, state, made_at, now)
        if body:
            if mine:
                update_comment(token, bot_repo, mine["id"], body)
            else:
                post_comment(token, bot_repo, issue_num, body)
    except Exception:
        log.exception("listing the bot's open PRs failed")
    return 0


def _slim(entry: dict) -> None:
    """A finished problem keeps only what the log and the audit read (and `pushed`, for clean-up),
    and its tests, which no other problem is then tried for (``drop_same_tests()``)."""
    if (entry.get("plan") or {}).get("tests"):
        entry["tests"] = entry["plan"]["tests"]
    for key in ("plan", "attempt", "previous"):
        entry.pop(key, None)


def smoke_plan(token: str, bot_repo: str, gh: GitHub, date_str: str, pid: str, base_sha: str,
               job_filter: str = "", problem=None) -> dict | None:
    """The plan for problem *pid* of *date_str*'s report, without the selection checks
    (the problem has long been fixed)."""
    if problem is None:
        problem = smoke_problem(token, bot_repo, date_str, pid)
    if not problem:
        log.error("No problem %s in the %s report", pid, date_str)
        return None
    yaml = workflow_yaml_at(base_sha)
    jobs = [{**ja, "run": for_repo(gh, workflow_repo(ja["workflow"])[0]).run(run_id_of(ja["run_url"]))}
            for ja in problem.jobs if ja["workflow"] in AUTOFIX_WORKFLOWS and job_filter in ja["job_name"]]
    groups: dict[tuple, list[tuple[Recipe, dict]]] = {}
    for j in jobs:
        recipe, _ = recipe_for(j["workflow"], j["job_name"], yaml)
        if recipe:
            groups.setdefault(recipe.group, []).append((recipe, j))
    if not groups:
        log.error("%s has no dispatch recipe", pid)
        return None
    own = set(problem.tests)
    # Only a dispatch that re-runs one of the problem's tests can show the fix works, in the repo the
    # smoke test cloned at its base.
    groups = {k: g for k, g in groups.items() if own & set(problem_tests([j for _, j in g]))
              and workflow_repo(g[0][1]["workflow"])[0] == problem_repo(jobs)}
    if not groups:
        log.error("%s: no dispatch re-runs any of its tests", pid)
        return None
    group = max(groups.values(), key=len)
    group_jobs = [j for _, j in group]
    repo = workflow_repo(group_jobs[0]["workflow"])[0]
    gh = for_repo(gh, repo)
    recipes = plan_recipes(group, yaml, [t for t in problem_tests(group_jobs) if t in own])
    extra = {"repo": repo, **mono_run_facts(gh, group_jobs, recipes, yaml)} if repo != REPO else {}
    return {
        "id": pid, "name": problem.name, "tests": [list(t) for t in problem_tests(group_jobs) if t in own],
        "jobs": plan_jobs(gh, group_jobs, own), "other_jobs": [],
        "errors": problem_errors(group_jobs, {f for f, _ in problem_tests(group_jobs)})[:10],
        **recipes,
        "first_fail": {"date": min(j["run"]["created_at"][:10] for j in group_jobs),
                       "run_url": group_jobs[0]["run_url"], "sha": group_jobs[0]["run"]["head_sha"]},
        "last_pass": None, "failing_runs": len({j["run_url"] for j in group_jobs}),
        "failed_jobs": len(problem.jobs), "suspect": problem.suspect, **extra,
    }


def smoke_problem(token: str, bot_repo: str, date_str: str, pid: str):
    issue_num = find_issue(token, bot_repo, date_str)
    return next((p for p in load_problems(token, bot_repo, issue_num) if p.id == pid), None) if issue_num else None


def clone_up_to(base_sha: str, repo: str = REPO) -> None:
    """Make the agents' clone of *repo* hold history only up to *base_sha*.

    The smoke test fixes a problem that people have since fixed; a clone of
    today's main would show the agents that fix (``git log origin/main``).
    For another repo's problem, sglang's clone stays as it is (the agent reads
    SGLang at the failing image's commit).
    """
    path = source_repo_path(repo)
    if path.exists():
        shutil.rmtree(path)
    path.mkdir(parents=True)
    git(path, "init", "-q")
    git(path, "remote", "add", "origin", f"https://github.com/{repo}.git")
    git(path, "fetch", "-q", "--depth", "500", "origin", base_sha, timeout=1800)
    git(path, "update-ref", "refs/remotes/origin/main", base_sha)
    git(path, "checkout", "-q", "--detach", base_sha)


def smoke_fix(token: str, bot_repo: str, gh: GitHub, date_str: str, pid: str, base_sha: str,
              handoff: Path, job_filter: str = "", live: bool = False) -> int:
    """Smoke test, fix job: the agents' first attempt on *base_sha*, handed to the publish job.

    *live*: a problem of the current report, planned exactly as the hourly job
    plans it (``build_plan()``, with the failure's history and fix-PR checks)
    instead of ``smoke_plan()``, which skips those for problems already fixed.
    """
    problem = smoke_problem(token, bot_repo, date_str, pid)
    repo = problem_repo([j for j in problem.jobs if job_filter in j["job_name"]] or problem.jobs) if problem else REPO
    if repo != REPO:
        ensure_sglang_repo()
    clone_up_to(base_sha, repo)
    if live:
        plan, why = build_plan(problem, gh, workflow_yaml_at(base_sha), datetime.now(timezone.utc)) \
            if problem else (None, f"no problem {pid} in the {date_str} report")
        if not plan:
            handoff.mkdir(parents=True, exist_ok=True)
            (handoff / SMOKE_FILE).write_text(json.dumps({"plan": {"id": pid}, "status": "not-planned",
                                                          "reason": why, "agent_secs": 0, "record": {}}))
            log.info("Smoke test of %s: not planned: %s", pid, why)
            return 0
        # The base is today's main, so main's history hides no later fix: deepen as the hourly job does.
        deepen_clone([plan])
    else:
        plan = smoke_plan(token, bot_repo, gh, date_str, pid, base_sha, job_filter, problem)
        if plan and repo != REPO:
            deepen_clone([plan])  # back to the failing image's SGLang commit
    if not plan:
        return 1
    t0 = time.time()
    result = start_attempt(plan, 1, gh, base_sha, branch_tag="smoke-")
    handoff.mkdir(parents=True, exist_ok=True)
    if result.status == "ready":
        patch_path(handoff, pid).parent.mkdir(parents=True, exist_ok=True)
        patch_path(handoff, pid).write_bytes(result.record["patch"])
    (handoff / SMOKE_FILE).write_text(json.dumps({
        "plan": plan, "status": result.status, "reason": result.reason, "agent_secs": round(time.time() - t0),
        "record": {k: v for k, v in result.record.items() if k != "patch"}, "shadow": result.shadow,
    }))
    log.info("Smoke test of %s, fix job: %s %s", pid, result.status, result.reason)
    return 0


def smoke_publish(gh: GitHub, handoff: Path, out_dir: Path) -> int:
    """Smoke test, publish job: push, dispatch, wait for the GPU run, verify, write the PR it
    would open to *out_dir*, delete the branch. Opens no PR, writes no daily issue."""
    out_dir.mkdir(parents=True, exist_ok=True)
    if not (handoff / SMOKE_FILE).exists():
        (out_dir / "summary.json").write_text(json.dumps({"status": "the fix job ended before an attempt"}))
        log.error("No %s from the fix job; see its log", SMOKE_FILE)
        return 1
    data = json.loads((handoff / SMOKE_FILE).read_text())
    plan, rec = data["plan"], data["record"]
    summary = {"problem": plan["id"], "status": data["status"], "reason": data["reason"],
               "agent_secs": data["agent_secs"], "shadow": data.get("shadow")}
    (out_dir / "plan.json").write_text(json.dumps(plan, indent=2))
    if data["status"] == "ready":
        ensure_sglang_repo()
        (out_dir / "attempt-1.diff").write_text(rec["diff"])
        t0 = time.time()
        entry = {"plan": plan, "attempt": rec, "run_id": None}
        rgh = for_repo(gh, plan.get("repo") or REPO)
        try:
            push_and_dispatch(plan, rec, patch_path(handoff, plan["id"]).read_bytes(), gh)
            while True:
                status, v = poll_dispatched(plan["id"], entry, gh, datetime.now(timezone.utc))
                if status == "failed" and try_fallback(plan, rec, entry, v, rgh):
                    summary.setdefault("fell_back", []).append(v.get("reasons"))
                    continue
                if status == "failed" and try_rerun(plan, rec, entry, v, rgh):
                    summary["reran"] = v["cut_short"]
                    continue
                if status != "waiting":
                    break
                time.sleep(300)
        finally:
            for_repo(gh, plan.get("repo") or REPO).delete_branch(rec["branch"])
        summary.update(run_url=entry.get("run_url"), verified=status == "verified",
                       reasons=(v or {}).get("reasons"), results=(v or {}).get("results"),
                       gpu_secs=round(time.time() - t0))
        if status == "verified":
            (out_dir / "pr.md").write_text(f"# {rec['title']}\n\n"
                                           + render_pr_body(pr_template(plan.get("repo") or REPO), plan, rec["fix"], v,
                                                            rec["checks"], rec["head_sha"]))
    (out_dir / "summary.json").write_text(json.dumps(summary, indent=2))
    log.info("Smoke test of %s: %s", plan["id"], json.dumps(summary))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("phase", choices=("fix", "publish"),
                        help="fix: run the agents (read-only token); publish: every write (no agents)")
    parser.add_argument("--bot-repo", required=True, help="Bot repo, e.g. bingxche/sglang-ci-bot")
    parser.add_argument("--handoff", default="autofix-handoff", help="State and patches from fix to publish")
    parser.add_argument("--mode", choices=MODES, default=mode_from_env(),
                        help="off / live (default: the AUTOFIX_MODE switch, off when unset)")
    parser.add_argument("--max-per-hour", type=int, default=max_per_hour_from_env())
    parser.add_argument("--smoke-problem", help="smoke test: problem ID (R…) to fix end to end without opening a PR")
    parser.add_argument("--smoke-date", help="smoke test: date (YYYY-MM-DD) of the daily report holding the problem")
    parser.add_argument("--smoke-base", help="smoke test: commit of the problem's repo (sglang or sgl-amd-mono) "
                                             "to build the fix on, before the human fix")
    parser.add_argument("--smoke-job", default="",
                        help="smoke test: only the problem's jobs whose name contains this (e.g. a 1-GPU job of a problem "
                             "that also failed on 8 GPUs)")
    parser.add_argument("--smoke-live", action="store_true",
                        help="smoke test: the problem is in the current report; plan it as the hourly job does")
    parser.add_argument("--smoke-out", default="autofix-smoke", help="smoke test: output directory")
    args = parser.parse_args()
    logging.basicConfig(format="%(asctime)s [%(levelname)s] %(message)s", level=logging.INFO, stream=sys.stdout)
    handoff = Path(args.handoff)
    write_token = os.environ.get("AUTOFIX_TOKEN") or ""
    if args.phase == "fix":
        if write_token:
            log.error("The fix job runs agents and must not hold AUTOFIX_TOKEN")
            return 1
        token = os.environ.get("AGENT_GH_TOKEN") or os.environ.get("GH_PAT") or os.environ.get("GITHUB_TOKEN") or ""
    else:
        token = os.environ.get("GH_PAT") or os.environ.get("GITHUB_TOKEN") or ""
    if not token:
        log.error("GitHub token required. Set GH_PAT.")
        return 1
    gh = GitHub(token, write_token)
    if args.smoke_problem:
        if args.phase == "fix":
            if not (args.smoke_date and args.smoke_base):
                log.error("--smoke-problem needs --smoke-date and --smoke-base")
                return 1
            return smoke_fix(token, args.bot_repo, gh, args.smoke_date, args.smoke_problem, args.smoke_base,
                             handoff, args.smoke_job, args.smoke_live)
        if not write_token:
            log.error("The smoke test's publish job needs AUTOFIX_TOKEN")
            return 1
        return smoke_publish(gh, handoff, Path(args.smoke_out))
    if args.phase == "fix":
        return fix_phase(token, args.bot_repo, args.mode, args.max_per_hour, gh, handoff)
    if args.mode == "live" and not write_token:
        log.error("AUTOFIX_MODE=live needs AUTOFIX_TOKEN in the publish job")
        return 1
    return publish_phase(token, args.bot_repo, args.mode, args.max_per_hour, gh, handoff)


if __name__ == "__main__":
    sys.exit(main())
