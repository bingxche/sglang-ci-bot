"""The bot's open PRs and what each needs next (advice only; it writes nothing upstream).

A PR the bot opened is worth something only once it merges, and most of its PRs
waited: up to Dec 16, 10 of 17 sglang PRs were open, 2 to 32 days old. Each
open PR gets a row: how its target tests end in the newest scheduled run of the
lane that failed, its CI and review state, and the next step for a person. The
table is a comment of its own on the daily issue, remade every
``REFRESH_HOURS``: the log comment is close to GitHub's size limit.
"""

import logging
import re
import time
from datetime import datetime, timedelta

from autofix_ci import _ROCM_RE, clean_log, func_results, job_family, shown_passed, test_outcome, tested_lines
from autofix_config import AUTOFIX_LOGIN, BRANCH_PREFIX, FIX_REPOS, FIX_ROCM, HISTORY_SCAN, MAX_COMMENT_CHARS
from autofix_github import GitHub, for_repo
from autofix_pr import pr_data
from suspect_pr_comments import neutralize_mentions
from utils import REPO

log = logging.getLogger("autofix")
MARKER = "<!-- ci-autofix-open-prs: "  # + when the table was made (ISO 8601) + " -->", on the first line
_PR_URL_RE = re.compile(r"^https://github\.com/([\w.-]+/[\w.-]+)/pull/(\d+)$")

# The table is remade at most this often: it reads job logs of the newest scheduled runs.
REFRESH_HOURS = 6
# One remake reads at most this many job logs (a PR Test log is up to 20 MB) and takes at most
# this long; a lane it cannot read then says "unknown".
MAX_LOGS = 60
MAX_SECS = 900
# A PR with no review this long is waiting on a person, not on CI.
NO_REVIEW_DAYS = 2
# sglang's PR tests end in this check run; sgl-amd-mono's report a commit status.
CI_CHECK = {REPO: "pr-test-finish"}
CI_STATUS = "AMD PR test"
SKIPPED_NOTE = "Tests were skipped"


class Budget:
    """The logs one remake may read and the time it may take."""

    class Spent(Exception):
        pass

    def __init__(self):
        self.logs, self.until = 0, time.monotonic() + MAX_SECS

    def check(self) -> None:
        """Raises ``Spent`` once the time is up (before any further GitHub read)."""
        if time.monotonic() > self.until:
            raise Budget.Spent()

    def reader(self, gh: GitHub):
        """*gh*'s ``job_log``, counting each log not read yet; raises ``Spent`` past the budget."""
        def job_log(job_id: int) -> str:
            if job_id not in getattr(gh, "_logs", {}):
                if self.logs >= MAX_LOGS or time.monotonic() > self.until:
                    raise Budget.Spent()
                self.logs += 1
            return gh.job_log(job_id)
        return job_log


def lane_of(name: str) -> str:
    """A job's lane: its family, sgl-amd-mono's Saturday ``weekly (<model>)`` being its nightly one."""
    return job_family(re.sub(r"^weekly \((?=[\w.-]+\)$)", "nightly (", name or ""))


def test_status(jobs: list[dict], job_log, test: tuple, known: list[str]) -> str:
    """How *test* ended in the lane's *jobs* of one run, every job read: ``failed`` if any failed,
    ``unknown`` if any retried it or none shows it pass (with each case of *known*, the cases that
    failed before), ``passed`` otherwise; ``not-run`` when no job ran it."""
    outcomes = [o for j in jobs if (o := test_outcome(job_log(j["id"]), *test)).status != "not-run"]
    if not outcomes:
        return "not-run"
    if any(o.status == "failed" for o in outcomes):
        return "failed"
    if any(o.retried for o in outcomes):
        return "unknown"
    return "passed" if any(shown_passed(o, known).status == "passed" for o in outcomes) else "unknown"


def lane_status(gh: GitHub, job_log, budget: "Budget", workflow: str, lane: str, tests: list[tuple],
                known: dict[tuple, list[str]]) -> tuple[dict[tuple, str], dict]:
    """``{test: status}`` (``test_status()``) in the newest scheduled run of *workflow* whose *lane* jobs
    have all finished, and that run; a test past the budget is ``unknown``. Older runs are read only
    past runs without the lane."""
    for run in gh.scheduled_runs(workflow, running=True)[:HISTORY_SCAN]:
        budget.check()
        lane_jobs = [x for x in gh.jobs(run["id"]) if lane_of(x["name"]) == lane]
        if not lane_jobs or any(x.get("conclusion") is None for x in lane_jobs):
            continue
        done = [x for x in lane_jobs if x.get("conclusion") not in ("skipped", "cancelled")]
        statuses = {}
        for t in tests:
            try:
                statuses[t] = test_status(done, job_log, t, known.get(t, []))
            except Budget.Spent:
                statuses[t] = "unknown"
            if statuses[t] == "failed":
                break
        return statuses, run
    return {}, {}


def failed_cases(gh: GitHub, job_log, data: dict, tests: list[tuple]) -> dict[tuple, list[str]]:
    """The parametrized cases of each test that failed in the jobs the marker names (``failed_in``)."""
    known: dict[tuple, list[str]] = {}
    for entry in data.get("failed_in") or []:
        if not (isinstance(entry, list) and len(entry) >= 3 and tuple(entry[:2]) in tests):
            continue
        try:
            lines = tested_lines(clean_log(job_log(int(entry[2]))))
        except (Budget.Spent, ValueError, TypeError):
            continue
        f, fn = entry[0], entry[1]
        known.setdefault((f, fn), []).extend(p for p, st in func_results(lines, fn, f) if st == "failed")
    return known


def main_status(gh: GitHub, job_log, data: dict, budget: "Budget | None" = None) -> tuple[str, dict]:
    """How the PR's target tests end now in the lanes that failed (the bot's marker: ``failed``, else
    its top level), each test in the lanes that run it: ``failed`` if one fails in any lane, ``passed``
    only if each test runs somewhere and shows a pass wherever it runs, else ``unknown``."""
    budget = budget or Budget()
    failed = data.get("failed") if isinstance(data.get("failed"), dict) else data
    lanes = [x for x in dict.fromkeys(failed.get("families") or []) if isinstance(x, str)]
    tests = [(t[0], t[1]) for t in data.get("tests") or [] if isinstance(t, list) and len(t) >= 2]
    if not (isinstance(failed.get("workflow"), str) and lanes and tests):
        return "unknown", {}
    known = failed_cases(gh, job_log, data, tests)
    seen: dict[tuple, list[str]] = {t: [] for t in tests}
    runs, unread = [], False
    for lane in lanes:
        try:
            statuses, run = lane_status(gh, job_log, budget, failed["workflow"], lane, tests, known)
        except Exception as exc:  # out of time, or a read failed: this lane says nothing
            log.warning("%s: lane %s unreadable (%s)", gh.repo, lane, exc.__class__.__name__)
            unread = True
            continue
        if "failed" in statuses.values():
            return "failed", run
        if run:
            runs.append(run)
        for t, st in statuses.items():
            if st != "not-run":
                seen[t].append(st)
    newest = max(runs, key=lambda r: r.get("created_at", ""), default={})
    if unread or not all(seen[t] and set(seen[t]) == {"passed"} for t in tests):
        return "unknown", newest
    return "passed", newest


def next_step(row: dict, now: datetime) -> str:
    """What a person should do about the PR, most decisive first."""
    steps = []
    if row["main"] == "passed":
        steps.append(f"its tests pass on main ({row['main_at'][:10]}): close it unless the fix is still wanted")
    rocms = [lane.split("|")[-1] for lane in row["lanes"] if _ROCM_RE.match(lane.split("|")[-1])]
    if rocms and not any(r in FIX_ROCM for r in rocms):
        steps.append("its lane is no longer fixed (only " + ", ".join(FIX_ROCM) + "): close or keep by hand")
    if row["fix_kind"] == "workaround":
        steps.append("a workaround: keep only if the external fix is far off")
    tests_ran = not row["draft"] and (row["repo"] != REPO or row["run_ci"]) and row["ci"] != "skipped"
    if row["draft"]:
        steps.append("still a draft: mark it ready, or no CI runs")
    elif not tests_ran:
        steps.append("no test ran on its head commit: comment `/tag-and-rerun-ci`")
    if row["conflicts"]:
        steps.append("it conflicts with main: rebase it")
    # Without `run-ci` (or as a draft), sglang's pr-test-finish fails only because no test ran.
    if row["ci"] == "failure" and tests_ran:
        steps.append("its CI failed: check whether the failure is its own")
    if row["review"] == "CHANGES_REQUESTED":
        steps.append("a reviewer asked for changes")
    elif row["review"] == "APPROVED":
        steps.append("approved: waiting to merge")
    elif row["review"] == "unreadable":
        steps.append("its reviews could not be read")
    elif now - _time(row["opened"]) > timedelta(days=NO_REVIEW_DAYS):
        steps.append(f"no review in {NO_REVIEW_DAYS}+ days: ask the suspect PR's author or a CODEOWNER")
    elif tests_ran and row["ci"] in ("", "queued", "in_progress", "pending"):
        steps.append("waiting for its CI")
    return "; ".join(steps) or "waiting for a review"


def review_state(reviews: list[dict]) -> str:
    """Each reviewer's last say; one asking for changes outweighs another's approval."""
    last = {}
    for r in reviews:
        if r.get("state") in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
            last[(r.get("user") or {}).get("login")] = r["state"]
    return next((s for s in ("CHANGES_REQUESTED", "APPROVED") if s in last.values()), "")


def pr_row(gh: GitHub, job_log, pr: dict, now: datetime, budget: "Budget | None" = None) -> dict:
    """One open bot PR (*pr* as ``GET pulls/N`` returns it). A part that cannot be read says so;
    the row is kept."""
    data = pr_data(pr.get("body") or "")
    row = {
        "repo": gh.repo, "number": pr["number"], "url": pr["html_url"], "title": pr["title"],
        "opened": pr["created_at"], "draft": bool(pr.get("draft")), "fix_kind": data.get("fix_kind", ""),
        "conflicts": pr.get("mergeable_state") == "dirty",
        "lanes": [x for x in ((data.get("failed") if isinstance(data.get("failed"), dict) else data)
                              .get("families") or []) if isinstance(x, str)],
        "run_ci": any(lbl["name"] == "run-ci" for lbl in pr.get("labels") or []),
        "ci": "", "review": "", "main": "unknown", "main_at": "", "main_url": "",
    }
    try:
        status, run = main_status(gh, job_log, data, budget)
        row.update(main=status, main_at=run.get("created_at", ""), main_url=run.get("html_url", ""))
    except Exception:
        log.exception("%s#%s: tests on main unreadable", gh.repo, pr["number"])
    try:
        if gh.repo in CI_CHECK:
            ci = gh.check_run(pr["head"]["sha"], CI_CHECK[gh.repo])
            row["ci"] = ci.get("conclusion") or ci.get("status") or ""
            # sglang's gate fails the check when no test ran (a draft, no `run-ci`, an unapproved head).
            if row["ci"] == "failure" and any(a.get("message", "").startswith(SKIPPED_NOTE)
                                              for a in gh.annotations(ci["id"])):
                row["ci"] = "skipped"
        else:
            row["ci"] = gh.commit_status(pr["head"]["sha"], CI_STATUS)
    except Exception:
        log.exception("%s#%s: CI unreadable", gh.repo, pr["number"])
        row["ci"] = "unreadable"
    try:
        row["review"] = review_state(gh.reviews(pr["number"]))
    except Exception:
        log.exception("%s#%s: reviews unreadable", gh.repo, pr["number"])
        row["review"] = "unreadable"
    row["next"] = next_step(row, now)
    return row


def bot_prs(gh: GitHub, state: dict) -> dict[tuple[str, int], str]:
    """``{(repo, number): problem id}`` of the bot's PRs: those the state names, and those a search
    finds. Each misses some: a problem tried again drops its old PR's link (R347's #50404), and
    search lags by days (#58122 two days after it opened)."""
    prs: dict[tuple[str, int], str] = {}
    for pid, entry in state["problems"].items():
        m = _PR_URL_RE.match(entry.get("pr") or "")
        if m and not entry.get("merged_at"):  # a merged PR has no row
            prs[(m.group(1), int(m.group(2)))] = pid
    for repo in FIX_REPOS:
        try:
            hits = for_repo(gh, repo).search_prs(f"is:open author:{AUTOFIX_LOGIN} head:{BRANCH_PREFIX}")
        except Exception:  # the state's PRs still get their rows
            log.exception("%s: searching the bot's PRs failed", repo)
            continue
        for hit in hits:
            prs.setdefault((repo, hit["number"]), "")
    return prs


def table_comment(comments: list[dict], author: str) -> tuple[dict | None, datetime | None]:
    """The open-PR comment *author* posted among *comments*, and when its table was made (None if
    its marker cannot be read)."""
    for c in comments:
        body = c.get("body") or ""
        if body.startswith(MARKER) and (c.get("user") or {}).get("login") == author:
            try:
                return c, _time(body[len(MARKER):].split(" -->", 1)[0])
            except ValueError:
                return c, None
    return None, None


def update_open_prs(gh: GitHub, state: dict, made_at: datetime | None, now: datetime) -> str | None:
    """The open-PR comment's new body, or None while the table (made at *made_at*) is younger than
    ``REFRESH_HOURS``. A PR that cannot be read is named as such; the others still get their rows."""
    if made_at and now - made_at < timedelta(hours=REFRESH_HOURS):
        return None
    budget, rows, unread = Budget(), [], []
    for (repo, number), _ in sorted(bot_prs(gh, state).items()):
        rgh = for_repo(gh, repo)
        try:
            budget.check()
            pr = rgh.pull(number)
            if pr is None:
                raise LookupError("not found")
            if pr.get("state") == "open" and pr["head"]["ref"].startswith(BRANCH_PREFIX):
                rows.append(pr_row(rgh, budget.reader(rgh), pr, now, budget))
        except Exception as exc:  # out of time, or this PR unreadable: the others still get rows
            log.warning("%s#%s: no row (%s)", repo, number, exc.__class__.__name__)
            unread.append(f"{repo.split('/')[-1]}#{number}")
    return render(sorted(rows, key=lambda r: r["opened"]), unread, now)


def render(rows: list[dict], unread: list[str], now: datetime) -> str:
    """The comment: one row per open bot PR, oldest first, cut to fit GitHub's limit."""
    head = [f"{MARKER}{now.isoformat(timespec='seconds')} -->",
            f"## The bot's open PRs ({len(rows)})", "",
            f"Advice only: nothing here is done automatically. Updated {now.strftime('%Y-%m-%d %H:%M UTC')}. "
            "\"Tests on main\": the newest scheduled run of each lane the PR fixes; `passed` only where a "
            "line shows each test pass.", ""]
    if unread:
        head += [f"Could not read: {', '.join(unread)}.", ""]
    if not rows:
        return "\n".join(head + ([] if unread else ["None open."]))
    lines = ["| PR | Open | Lane | Tests on main | CI / review | Next step |", "|---|---|---|---|---|---|"]
    for i, r in enumerate(rows):
        main = f"[{r['main']}]({_quiet(r['main_url'])})" if r["main_url"] else r["main"]
        review = r["review"].lower().replace("_", " ") or "no review"
        row = (f"| [{r['repo'].split('/')[-1]}#{r['number']}]({_quiet(r['url'])}) {_cell(r['title'][:80])} "
               f"| {(now - _time(r['opened'])).days} d | {_cell(', '.join(r['lanes']))} | {main} "
               f"| {r['ci'] or 'no CI'} / {review} | {_cell(r['next'])} |")
        if len("\n".join(head + lines)) + len(row) + 200 > MAX_COMMENT_CHARS:
            lines += ["", f"{len(rows) - i} more not shown (GitHub's size limit)."]
            break
        lines.append(row)
    return "\n".join(head + lines)


def _quiet(url: str) -> str:
    """A GitHub link that adds no "mentioned this" entry to the linked PR's timeline every day."""
    return url.replace("https://github.com/", "https://redirect.github.com/", 1)


def _time(text: str) -> datetime:
    t = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if t.tzinfo is None:
        raise ValueError(f"{text} has no time zone")
    return t


def _cell(text: str) -> str:
    return neutralize_mentions(str(text).replace("|", "\\|").replace("\n", " ").strip())
