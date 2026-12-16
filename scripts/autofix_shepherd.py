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

from autofix_ci import _ROCM_RE, find_outcome, job_family, shown_passed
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
MAX_LOGS = 40
MAX_SECS = 900
# A PR with no review this long is waiting on a person, not on CI.
NO_REVIEW_DAYS = 2
# sglang's PR tests end in this check run; sgl-amd-mono's report a commit status.
CI_CHECK = {REPO: "pr-test-finish"}
CI_STATUS = "AMD PR test"


class Budget:
    """The logs one remake may read and the time it may take."""

    class Spent(Exception):
        pass

    def __init__(self):
        self.logs, self.until = 0, time.monotonic() + MAX_SECS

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


def lane_status(gh: GitHub, job_log, workflow: str, lane: str, tests: list[tuple]) -> tuple[str, dict]:
    """How *tests* ended in the newest scheduled run of *workflow* whose *lane* jobs ran one of them:
    ``failed`` (one failed), ``passed`` (a line shows each pass, every case of it passing, no retry),
    else ``unknown``. Older runs are read only while no newer one ran the tests."""
    for run in gh.scheduled_runs(workflow, running=True)[:HISTORY_SCAN]:
        mine = [x for x in gh.jobs(run["id"])
                if lane_of(x["name"]) == lane and x.get("conclusion") not in (None, "skipped", "cancelled")]
        found = [r for t in tests if mine and (r := find_outcome(mine, job_log, *t, first_known=True))]
        if not found:
            continue
        outcomes = [o for o, _ in found]
        if any(o.status == "failed" for o in outcomes):
            return "failed", run
        if len(found) == len(tests) and all(
                shown_passed(o, []).status == "passed" and not o.retried for o in outcomes):
            return "passed", run
        return "unknown", run
    return "unknown", {}


def main_status(gh: GitHub, job_log, data: dict) -> tuple[str, dict]:
    """How the PR's target tests end now in each lane that failed (the bot's marker: ``failed``,
    else its top level): ``failed`` if any lane fails, ``passed`` only if every lane shows them pass."""
    failed = data.get("failed") or data
    lanes = list(dict.fromkeys(failed.get("families") or []))
    tests = [(t[0], t[1]) for t in data.get("tests") or [] if len(t) >= 2]
    if not (failed.get("workflow") and lanes and tests):
        return "unknown", {}
    results = []
    for lane in lanes:
        try:
            results.append(lane_status(gh, job_log, failed["workflow"], lane, tests))
        except Budget.Spent:
            results.append(("unknown", {}))
    for want in ("failed", "unknown"):
        hit = next((r for r in results if r[0] == want), None)
        if hit:
            return hit
    return "passed", max((r for _, r in results), key=lambda r: r.get("created_at", ""))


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
    if row["draft"]:
        steps.append("still a draft: mark it ready, or no CI runs")
    elif row["repo"] == REPO and not row["run_ci"]:
        steps.append("no `run-ci` yet: comment `/tag-and-rerun-ci`")
    if row["conflicts"]:
        steps.append("it conflicts with main: rebase it")
    # Without `run-ci`, sglang's pr-test-finish fails only because no test ran.
    if row["ci"] == "failure" and (row["repo"] != REPO or row["run_ci"]):
        steps.append("its CI failed: check whether the failure is its own")
    if row["review"] == "CHANGES_REQUESTED":
        steps.append("a reviewer asked for changes")
    elif row["review"] == "APPROVED":
        steps.append("approved: waiting to merge")
    elif now - _time(row["opened"]) > timedelta(days=NO_REVIEW_DAYS):
        steps.append(f"no review in {NO_REVIEW_DAYS}+ days: ask the suspect PR's author or a CODEOWNER")
    return "; ".join(steps) or "waiting for its CI"


def review_state(reviews: list[dict]) -> str:
    """Each reviewer's last say; one asking for changes outweighs another's approval."""
    last = {}
    for r in reviews:
        if r.get("state") in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
            last[(r.get("user") or {}).get("login")] = r["state"]
    return next((s for s in ("CHANGES_REQUESTED", "APPROVED") if s in last.values()), "")


def pr_row(gh: GitHub, job_log, pr: dict, now: datetime) -> dict:
    """One open bot PR (*pr* as ``GET pulls/N`` returns it). A part that cannot be read says so;
    the row is kept."""
    data = pr_data(pr.get("body") or "")
    row = {
        "repo": gh.repo, "number": pr["number"], "url": pr["html_url"], "title": pr["title"],
        "opened": pr["created_at"], "draft": bool(pr.get("draft")), "fix_kind": data.get("fix_kind", ""),
        "conflicts": pr.get("mergeable_state") == "dirty",
        "lanes": list((data.get("failed") or data).get("families") or []),
        "run_ci": any(lbl["name"] == "run-ci" for lbl in pr.get("labels") or []),
        "ci": "", "review": "", "main": "unknown", "main_at": "", "main_url": "",
    }
    try:
        status, run = main_status(gh, job_log, data)
        row.update(main=status, main_at=run.get("created_at", ""), main_url=run.get("html_url", ""))
    except Exception:
        log.exception("%s#%s: tests on main unreadable", gh.repo, pr["number"])
    try:
        if gh.repo in CI_CHECK:
            ci = gh.check_run(pr["head"]["sha"], CI_CHECK[gh.repo])
            row["ci"] = ci.get("conclusion") or ci.get("status") or ""
        else:
            row["ci"] = gh.commit_status(pr["head"]["sha"], CI_STATUS)
        row["review"] = review_state(gh.reviews(pr["number"]))
    except Exception:
        log.exception("%s#%s: CI or reviews unreadable", gh.repo, pr["number"])
        row["ci"] = row["ci"] or "unreadable"
    row["next"] = next_step(row, now)
    return row


def bot_prs(gh: GitHub, state: dict) -> dict[tuple[str, int], str]:
    """``{(repo, number): problem id}`` of the bot's PRs: those the state names, and those a search
    finds. Each misses some: a problem tried again drops its old PR's link (R347's #50404), and
    search lags by days (#58122 two days after it opened)."""
    prs: dict[tuple[str, int], str] = {}
    for pid, entry in state["problems"].items():
        m = _PR_URL_RE.match(entry.get("pr") or "")
        if m:
            prs[(m.group(1), int(m.group(2)))] = pid
    for repo in FIX_REPOS:
        for hit in for_repo(gh, repo).search_prs(f"is:open author:{AUTOFIX_LOGIN} head:{BRANCH_PREFIX}"):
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
            pr = rgh.pull(number)
        except Exception:
            log.exception("%s#%s: unreadable", repo, number)
            unread.append(f"{repo.split('/')[-1]}#{number}")
            continue
        if pr and pr.get("state") == "open" and pr["head"]["ref"].startswith(BRANCH_PREFIX):
            rows.append(pr_row(rgh, budget.reader(rgh), pr, now))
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
        return "\n".join(head + ["None open."])
    lines = ["| PR | Open | Lane | Tests on main | CI / review | Next step |", "|---|---|---|---|---|---|"]
    for i, r in enumerate(rows):
        main = f"[{r['main']}]({r['main_url']})" if r["main_url"] else r["main"]
        review = r["review"].lower().replace("_", " ") or "no review"
        row = (f"| [{r['repo'].split('/')[-1]}#{r['number']}]({r['url']}) {_cell(r['title'][:80])} "
               f"| {(now - _time(r['opened'])).days} d | {_cell(', '.join(r['lanes']))} | {main} "
               f"| {r['ci'] or 'no CI'} / {review} | {_cell(r['next'])} |")
        if len("\n".join(head + lines)) + len(row) + 200 > MAX_COMMENT_CHARS:
            lines += ["", f"{len(rows) - i} more not shown (GitHub's size limit)."]
            break
        lines.append(row)
    return "\n".join(head + lines)


def _time(text: str) -> datetime:
    t = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if t.tzinfo is None:
        raise ValueError(f"{text} has no time zone")
    return t


def _cell(text: str) -> str:
    return neutralize_mentions(str(text).replace("|", "\\|").replace("\n", " ").strip())
