#!/usr/bin/env python3
"""Comment on merged sglang and Miles PRs that today's report ties to an AMD CI break.

The Daily Cross-Workflow Summary agent ends its report with a
``suspect-prs`` block naming, per cluster, the merged PR it thinks caused
it and with what confidence. ``daily_cross_workflow_summary.py`` keeps a
validated copy as a hidden comment in the daily issue body. This script,
run once per tick by the ``finalize`` job, reads that copy and decides in
code whether each suspect is solid enough to tell the PR's author:

  - confidence is ``FACT`` or ``HIGH``
  - the cluster has at least ``MIN_FAILED_JOBS`` failed jobs of sglang's own
    workflows (a job of another repo's, such as sgl-amd-mono's, does not count);
    for a radixark/miles PR, of the Miles workflows instead: radixark/miles'
    own (``pr-test-rocm.yml``) and sglang's that test Miles images
  - the PR is merged, within ``MAX_PR_AGE_DAYS``, and the cited commit is
    the PR's (a suspect's ``repo`` says which repo the PR, its commits and its
    fix PR are in: sglang, or radixark/miles)
  - the commit lies between the last passing and the first failing commit
    the agent cited (checked with the compare API)
  - the PR has no suspect-PR comment yet, for any cluster: cluster IDs are
    reassigned from day to day, so a per-cluster check would comment on the
    same break again under its new ID

The comment ``@``-mentions the PR's author and cc's the people who worked
on the PR with them: who merged it, its co-authors and its reviewers (bots
dropped, at most ``MAX_CC``), so the break reaches someone even when the
author is away.

When the cluster has a fix PR, the comment instead asks the author to
review it, once per fix PR, even on a PR that already had a suspect
comment. That needs the fix PR to be open and by someone else; a merged
fix skips the suspect, and one closed without merging is treated as no fix.

Modes (``--mode`` / ``SUSPECT_PR_COMMENTS``):

  - ``dry-run`` (default): post nothing upstream; record what would be
    posted, and why the rest was skipped, in one comment on the daily issue
  - ``post``: also post on the PR, at most ``MAX_POSTS_PER_RUN`` per tick
  - ``off``: do nothing

radixark/miles PRs have their own switch (``--miles-mode`` /
``SUSPECT_PR_COMMENTS_MILES``, ``dry-run`` by default), so the bot's first
comments in that repo are reviewed in the log before any is posted. It only
narrows the main mode: with ``SUSPECT_PR_COMMENTS=dry-run`` nothing is posted.
"""

import argparse
import logging
import os
import re
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from itertools import zip_longest
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent))

from daily_cross_workflow_summary import (
    LEDGER_SUMMARY_MARKER,
    collect_workflow_analyses,
    extract_summary_from_body,
    parse_job_cluster_comment,
    parse_suspect_prs_comment,
)
from monitor_ci import find_daily_issue, get_issue_comments
from utils import (
    MILES_REPO,
    MILES_WORKFLOWS,
    REPO,
    get_issue,
    gh_get,
    gh_headers,
    post_comment,
    update_comment,
)

log = logging.getLogger("suspect-prs")

MODES = ("off", "dry-run", "post")
DEFAULT_MODE = "dry-run"
POSTABLE_CONFIDENCE = ("FACT", "HIGH")
MIN_FAILED_JOBS = 2
MAX_PR_AGE_DAYS = 14
MAX_POSTS_PER_RUN = 3
MAX_JOBS_LISTED = 8
# People cc'd on a suspect comment besides the author.
MAX_CC = 6
# Reviews that mean the person read the change (not PENDING or DISMISSED).
_REVIEW_STATES = ("APPROVED", "CHANGES_REQUESTED", "COMMENTED")

LOG_COMMENT_MARKER = "<!-- ci-monitor-suspect-pr-log -->"
_PR_MARKER = "<!-- amd-bot-suspect-pr:{cluster} -->"
_PR_MARKER_RE = re.compile(r"<!-- amd-bot-suspect-pr:(R\d+) -->")
# On a comment that asks the suspect PR's author to review an open fix PR.
_FIX_MARKER = "<!-- amd-bot-suspect-fix:{fix_pr} -->"
_MENTION_RE = re.compile(r"(?<![\w`])@([A-Za-z0-9][\w-]*(?:/[\w.-]+)?)")
# A co-author trailer with a GitHub noreply address, the only kind that names a login.
_COAUTHOR_RE = re.compile(
    r"^co-authored-by:[^<\n]*<(?:\d+\+)?([A-Za-z0-9][\w-]*)@users\.noreply\.github\.com>",
    re.IGNORECASE | re.MULTILINE,
)


def pr_marker(cluster: str) -> str:
    return _PR_MARKER.format(cluster=cluster)


def fix_marker(fix_pr: int) -> str:
    return _FIX_MARKER.format(fix_pr=fix_pr)


def _pr_url(pr: int, repo: str = REPO) -> str:
    return f"https://github.com/{repo}/pull/{pr}"


def _pr_ref(pr: int, repo: str = REPO) -> str:
    """``#123`` for sglang; another repo's PR is always repo-qualified."""
    return f"#{pr}" if repo == REPO else f"{repo}#{pr}"


def _commit_link(sha: str, repo: str = REPO) -> str:
    return f"[`{sha[:8]}`](https://github.com/{repo}/commit/{sha})"


def suspect_repo(suspect: dict) -> str:
    """The repo of the suspect PR (entries written before Miles have none: sglang)."""
    return suspect.get("repo") or REPO


def defang_mentions(text: str) -> str:
    """A word joiner after each ``@``, so GitHub links no one in prose or code however the text is cut
    or wrapped later; ``neutralize_mentions``' backticks come undone at a stray or cut-off backtick."""
    return str(text).replace("@", "@\u2060")


def neutralize_mentions(text: str) -> str:
    """Put ``@handle`` in code so the comment pings nobody."""
    return _MENTION_RE.sub(r"`@\1`", text)


# ---------------------------------------------------------------------------
# GitHub lookups (a class so tests can swap in a fake)
# ---------------------------------------------------------------------------

class GitHub:
    def __init__(self, token: str, repo: str = REPO):
        self.token = token
        self.repo = repo
        self._comments: dict[int, list[dict]] = {}

    def _get(self, path: str) -> dict | list | None:
        resp = gh_get(
            f"https://api.github.com/repos/{self.repo}/{path}", headers=gh_headers(self.token),
        )
        if resp.status_code in (404, 422):
            return None
        resp.raise_for_status()
        return resp.json()

    def pull(self, pr: int) -> dict | None:
        return self._get(f"pulls/{pr}")

    def full_sha(self, sha: str) -> str | None:
        commit = self._get(f"commits/{sha}")
        return commit.get("sha") if commit else None

    def commit_pulls(self, sha: str) -> list[int]:
        return [p["number"] for p in self._get(f"commits/{sha}/pulls") or []]

    def compare_status(self, base: str, head: str) -> str | None:
        result = self._get(f"compare/{base}...{head}")
        return result.get("status") if result else None

    def pr_comments(self, pr: int) -> list[dict]:
        if pr not in self._comments:
            self._comments[pr] = get_issue_comments(self.token, self.repo, pr)
        return self._comments[pr]

    def pr_commits(self, pr: int) -> list[dict]:
        return self._get(f"pulls/{pr}/commits?per_page=100") or []

    def pr_reviews(self, pr: int) -> list[dict]:
        return self._get(f"pulls/{pr}/reviews?per_page=100") or []

    def user_type(self, login: str) -> str:
        resp = gh_get(f"https://api.github.com/users/{login}", headers=gh_headers(self.token))
        if resp.status_code == 404:
            return ""
        resp.raise_for_status()
        return resp.json().get("type", "")


# ---------------------------------------------------------------------------
# Decision
# ---------------------------------------------------------------------------

@dataclass
class Decision:
    suspect: dict
    jobs: list[int]
    result: str = ""          # "post", "skip", "already", "posted", "held"
    reason: str = ""
    full_sha: str = ""
    comment_url: str = ""
    body: str = field(default="", repr=False)
    # Set when the comment asks the PR's author to review an open fix PR.
    fix: dict | None = None
    pr_author: str = ""
    # Others who worked on the PR, cc'd: [(login, ["merged", "reviewed"]), ...].
    cc: list[tuple[str, list[str]]] = field(default_factory=list)


def _person(user: dict | None) -> str:
    """The login of a person, or "" for a bot or no account."""
    user = user or {}
    login = user.get("login") or ""
    if user.get("type", "User") != "User" or login.endswith("[bot]"):
        return ""
    return login


def pr_people(pr: int, pull: dict, author: str, gh: GitHub) -> list[tuple[str, list[str]]]:
    """Who worked on the PR besides its author, with their roles: who merged
    it, then co-authors, then reviewers. Bots are dropped; at most ``MAX_CC``."""
    roles: dict[str, tuple[str, list[str]]] = {}  # lowercased login -> (login, roles)

    def add(login: str, role: str) -> None:
        if not login or login.lower() == author.lower():
            return
        _, rs = roles.setdefault(login.lower(), (login, []))
        if role not in rs:
            rs.append(role)

    add(_person(pull.get("merged_by")), "merged")
    trailers: list[str] = []
    for c in gh.pr_commits(pr):
        add(_person(c.get("author")), "co-author")
        trailers += _COAUTHOR_RE.findall((c.get("commit") or {}).get("message") or "")
    for login in dict.fromkeys(trailers):
        # A trailer carries no account type, and AI tools (Copilot, …) sign with one.
        if login.lower() in roles or gh.user_type(login) == "User":
            add(login, "co-author")
    for r in gh.pr_reviews(pr):
        if r.get("state") in _REVIEW_STATES:
            add(_person(r.get("user")), "reviewed")
    return list(roles.values())[:MAX_CC]


_AUTOFIX_DATA_RE = re.compile(r'<!-- amd-bot-autofix-data:v1 \{.*?"fix_kind":"([\w-]+)"')


def is_autofix_workaround(pull: dict) -> bool:
    """A PR from ci-autofix (``autofix.py``) that works around the failure instead of fixing its cause.
    Its hidden data block says so (``fix_kind``); edited prose or labels do not change it."""
    m = _AUTOFIX_DATA_RE.search(pull.get("body") or "")
    return bool(m) and m.group(1) == "workaround"


def check_fix(fix_pr: int, author: str, gh: GitHub) -> tuple[dict | None, str]:
    """``(fix, "")`` when the fix PR is open and worth a review request,
    ``(None, "")`` when it is gone (closed unmerged: comment as if there were
    no fix), or ``(None, reason)`` to skip the suspect."""
    pull = gh.pull(fix_pr)
    if not pull:
        return None, f"fix PR #{fix_pr} not found"
    if pull.get("merged_at"):
        return None, f"fix PR #{fix_pr} already merged"
    if pull.get("state") != "open":
        return None, ""
    if is_autofix_workaround(pull):
        # The bot's own workaround does not fix this PR's change; the author is told as if there were no fix.
        return None, ""
    fix_author = (pull.get("user") or {}).get("login", "")
    if fix_author.lower() == author.lower():
        return None, f"fix PR #{fix_pr} is by the PR's author"
    return {"number": fix_pr, "title": pull.get("title", ""), "author": fix_author}, ""


def _run_repo(run_url: str) -> str:
    """The repo of a run URL, or "" when it is not one."""
    m = re.match(r"https://github\.com/([^/]+/[^/]+)/actions/runs/", run_url or "")
    return m.group(1) if m else ""


def counts_for(repo: str, info: dict) -> bool:
    """Whether a failed job counts toward a suspect PR of *repo*.

    An sglang PR counts sglang's own jobs. A radixark/miles PR counts the
    Miles workflows: radixark/miles' own and sglang's that test Miles images
    (``workflow``, set by ``run()``). A job not in *job_info* counts as
    sglang's, as before other repos were monitored.
    """
    run_repo = _run_repo(info.get("run_url", "")) or REPO
    if repo == MILES_REPO:
        return run_repo == MILES_REPO or info.get("workflow") in MILES_WORKFLOWS
    return run_repo == repo


def main_jobs(clusters: dict[str, list[int]], job_info: dict[int, dict]) -> dict[str, list[int]]:
    """A ledger summary's clusters with only the jobs that can count: failures of main (not a PR's
    own test), that the ledger has (a job it cannot place is not counted as sglang's), once per
    run and job (another attempt of a job is not another failure)."""
    out = {}
    for cid, jobs in clusters.items():
        seen, kept = set(), []
        for j in jobs:
            info = job_info.get(j)
            if not info or info.get("pr") or (info["run_url"], info["job_name"]) in seen:
                continue
            seen.add((info["run_url"], info["job_name"]))
            kept.append(j)
        out[cid] = kept
    return out


def check_suspect(
    suspect: dict, jobs: list[int], gh: GitHub, now: datetime,
    job_info: dict[int, dict] | None = None,
) -> Decision:
    """Run every check on one suspect; the first failure is the reason.

    *gh* reads the suspect's repo. *job_info* (job ID -> analysis) tells
    which jobs ran in another repo, or in a Miles workflow.
    """
    d = Decision(suspect, jobs)

    def skip(reason: str) -> Decision:
        d.result, d.reason = "skip", reason
        return d

    s = suspect
    if s["confidence"] not in POSTABLE_CONFIDENCE:
        return skip(f"confidence {s['confidence']} (needs FACT or HIGH)")
    repo = suspect_repo(s)
    infos = [(job_info or {}).get(j, {}) for j in jobs]
    counted = sum(counts_for(repo, i) for i in infos)
    if counted < MIN_FAILED_JOBS:
        label = "Miles" if repo == MILES_REPO else "sglang"
        others = sorted({
            _run_repo(i.get("run_url", "")) or REPO for i in infos if not counts_for(repo, i)
        })
        where = f"; the others are from {', '.join(others)}" if others else ""
        return skip(
            f"{counted} failed {label} job(s) in {s['cluster']} "
            f"(needs {MIN_FAILED_JOBS}){where}"
        )
    if not s.get("last_pass_sha") or not s.get("first_fail_sha"):
        return skip("no last-passing / first-failing commit given")

    pull = gh.pull(s["pr"])
    if not pull:
        return skip("PR not found")
    if not pull.get("merged_at"):
        return skip("PR is not merged")
    merged_at = datetime.fromisoformat(pull["merged_at"].replace("Z", "+00:00"))
    age_days = (now - merged_at).days
    if age_days > MAX_PR_AGE_DAYS:
        return skip(f"merged {age_days} days ago (limit {MAX_PR_AGE_DAYS})")

    full = gh.full_sha(s["sha"])
    if not full:
        return skip(f"commit {s['sha'][:8]} not found")
    d.full_sha = full
    if pull.get("merge_commit_sha") != full and s["pr"] not in gh.commit_pulls(full):
        return skip(f"commit {full[:8]} is not from {_pr_ref(s['pr'], repo)}")

    after_pass = gh.compare_status(s["last_pass_sha"], full) == "ahead"
    before_fail = gh.compare_status(full, s["first_fail_sha"]) in ("ahead", "identical")
    if not (after_pass and before_fail):
        return skip(
            f"commit {full[:8]} is not between last passing {s['last_pass_sha'][:8]} "
            f"and first failing {s['first_fail_sha'][:8]}"
        )

    d.pr_author = _person(pull.get("user"))
    if s.get("fix_pr"):
        d.fix, reason = check_fix(s["fix_pr"], d.pr_author, gh)
        if reason:
            return skip(reason)

    if d.fix:
        # One review request per fix PR, even after an earlier suspect comment.
        marker = fix_marker(d.fix["number"])
        for c in gh.pr_comments(s["pr"]):
            if marker in (c.get("body") or ""):
                d.result, d.comment_url = "already", c.get("html_url", "")
                d.reason = f"asked to review #{d.fix['number']}"
                return d
    else:
        for c in gh.pr_comments(s["pr"]):
            m = _PR_MARKER_RE.search(c.get("body") or "")
            if m:
                d.result, d.comment_url = "already", c.get("html_url", "")
                if m.group(1) != s["cluster"]:
                    d.reason = f"commented earlier as {m.group(1)}"
                return d

    d.cc = pr_people(s["pr"], pull, d.pr_author, gh)
    d.result = "post"
    return d


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------

def render_pr_comment(d: Decision, job_info: dict[int, dict]) -> str:
    """The comment posted on the suspect PR."""
    s = d.suspect
    repo = suspect_repo(s)
    # The deliberate mentions: the author, and cc the others who worked on the PR.
    ping = f"@{d.pr_author} " if d.pr_author else ""
    if d.fix:
        lines = [
            fix_marker(d.fix["number"]),
            f"{ping}AMD CI jobs started failing after this PR was merged, and "
            f"#{d.fix['number']} proposes a fix. Could you review it?",
            "",
        ]
    else:
        lines = [
            pr_marker(s["cluster"]),
            f"{ping}AMD CI jobs started failing after this PR was merged, and the evidence "
            "points at this change.",
            "",
        ]
    if d.cc:
        lines += ["cc " + ", ".join(f"@{login} ({', '.join(roles)})" for login, roles in d.cc), ""]
    if s.get("evidence"):
        lines += [neutralize_mentions(s["evidence"]), ""]
    window = (
        f"The last passing run was on {_commit_link(s['last_pass_sha'], repo)} and the first "
        f"failing run on {_commit_link(s['first_fail_sha'], repo)}; this PR's commit "
        f"{_commit_link(d.full_sha or s['sha'], repo)} is between them."
    )
    if s.get("related_prs"):
        window += " Also involved: " + ", ".join(f"#{n}" for n in s["related_prs"]) + "."
    lines += [window, "", f"Failing jobs ({len(d.jobs)}):"]

    # Take jobs from each run in turn, so the list shows how far the break spreads.
    by_run: dict[str, list[int]] = {}
    for j in d.jobs:
        run_url = job_info.get(j, {}).get("run_url")
        if run_url:
            by_run.setdefault(run_url, []).append(j)
    listed = [j for turn in zip_longest(*by_run.values()) for j in turn if j is not None]
    listed = listed[:MAX_JOBS_LISTED]
    for j in listed:
        info = job_info[j]
        url = f"{info['run_url'].rstrip('/')}/job/{j}"
        name = (info.get("job_name") or str(j)).replace("[", "(").replace("]", ")")
        lines.append(f"- [{name}]({url})")
    if len(d.jobs) > len(listed):
        lines.append(f"- …and {len(d.jobs) - len(listed)} more")
    if d.fix:
        closing = (
            "If this PR isn't the cause, please say so here so the attribution can be corrected."
        )
    else:
        closing = (
            "If this PR is the cause, a fix or a revert would turn these jobs green again. "
            "If it isn't, please say so here so the attribution can be corrected."
        )
    lines += [
        "",
        closing,
        "",
        # Says amd-bot even while another account's token does the posting.
        f"<sub>Posted automatically by [amd-bot](https://github.com/amd-bot), the AMD CI monitor. "
        f"Confidence: {s['confidence']}.</sub>",
    ]
    return "\n".join(lines)


_RESULT_TEXT = {
    "post": "would comment",
    "posted": "commented",
    "already": "already commented",
    "held": f"held: over the limit of {MAX_POSTS_PER_RUN} comments per tick",
}


def render_log_comment(
    decisions: list[Decision], mode: str, snapshot_utc: str, miles_mode: str = DEFAULT_MODE,
) -> str:
    """The comment on the daily issue recording every decision."""
    title = "Suspect PR comments" + (" (dry run)" if mode == "dry-run" else "")
    if mode == "dry-run":
        note = (
            "Nothing is posted on sglang or Miles PRs in this mode. Set the repository variable "
            "`SUSPECT_PR_COMMENTS=post` to post."
        )
    elif miles_mode == "post":
        note = f"Comments are posted on sglang and Miles PRs, at most {MAX_POSTS_PER_RUN} per tick."
    else:
        note = (
            f"Comments are posted on sglang PRs, at most {MAX_POSTS_PER_RUN} per tick. "
            f"radixark/miles PRs are {'left out' if miles_mode == 'off' else 'in dry run'}: "
            "set the repository variable `SUSPECT_PR_COMMENTS_MILES=post` to post there too."
        )
    lines = [
        LOG_COMMENT_MARKER,
        f"## {title}",
        "",
        f"{note} Last updated {snapshot_utc}.",
        "",
    ]
    if not decisions:
        lines.append("No suspect PRs in today's summary.")
        return "\n".join(lines)

    lines += [
        "| Cluster | PR | Confidence | Failed jobs | Result |",
        "|---|---|---|---|---|",
    ]
    for d in decisions:
        s = d.suspect
        result = _RESULT_TEXT.get(d.result, f"skipped: {d.reason}")
        if d.result == "already" and d.reason:
            result += f" ({d.reason})"
        elif d.fix and d.result in ("post", "posted", "held"):
            result += f" (review request for #{d.fix['number']})"
        if d.comment_url:
            result = f"[{result}]({d.comment_url})"
        repo = suspect_repo(s)
        lines.append(
            f"| {s['cluster']} | [{_pr_ref(s['pr'], repo)}]({_pr_url(s['pr'], repo)}) "
            f"| {s['confidence']} "
            f"| {len(d.jobs)} | {result} |"
        )
    for d in decisions:
        if d.body and d.result in ("post", "held"):
            lines += [
                "",
                f"<details><summary>Comment for {_pr_ref(d.suspect['pr'], suspect_repo(d.suspect))} "
                f"({d.suspect['cluster']})</summary>",
                "",
                d.body,
                "",
                "</details>",
            ]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Main flow
# ---------------------------------------------------------------------------

def decide_all(
    suspects: list[dict],
    clusters: dict[str, list[int]],
    job_info: dict[int, dict],
    gh,
    now: datetime,
) -> list[Decision]:
    """Check every suspect, strongest first; one decision per (repo, PR, cluster).

    *gh* is one ``GitHub`` for every suspect, or a callable that returns the
    one for a repo.
    """
    gh_for = gh if callable(gh) else (lambda _repo: gh)
    seen: set[tuple[str, int, str]] = set()
    decisions: list[Decision] = []
    for s in suspects:
        key = (suspect_repo(s), s["pr"], s["cluster"])
        if key in seen:
            continue
        seen.add(key)
        jobs = sorted(clusters.get(s["cluster"]) or [])
        try:
            d = check_suspect(s, jobs, gh_for(suspect_repo(s)), now, job_info)
        except requests.RequestException as exc:
            d = Decision(s, jobs, result="skip", reason=f"GitHub API error ({exc.__class__.__name__})")
        if d.result == "post":
            d.body = render_pr_comment(d, job_info)
        decisions.append(d)
    rank = {label: i for i, label in enumerate(POSTABLE_CONFIDENCE)}
    decisions.sort(key=lambda d: (
        d.result != "post", rank.get(d.suspect["confidence"], 9), -len(d.jobs),
    ))
    # Two clusters naming the same PR in one tick: only the strongest is posted.
    posting: dict[tuple[str, int], str] = {}
    for d in decisions:
        if d.result != "post":
            continue
        key = (suspect_repo(d.suspect), d.suspect["pr"])
        if key in posting:
            d.result, d.reason, d.body = (
                "skip", f"{_pr_ref(key[1], key[0])} gets one comment, for {posting[key]}", "",
            )
        else:
            posting[key] = d.suspect["cluster"]
    return decisions


def apply_decisions(
    token: str, decisions: list[Decision], post: bool, dry_repos: frozenset[str] = frozenset(),
) -> None:
    """Post the passing decisions (``post``), or only apply the per-tick cap.

    A decision for a PR in *dry_repos* is never posted: it stays "would comment".
    """
    posted = 0
    for d in decisions:
        if d.result != "post":
            continue
        if posted >= MAX_POSTS_PER_RUN:
            d.result = "held"
            continue
        if not post or suspect_repo(d.suspect) in dry_repos:
            posted += 1
            continue
        if posted:
            time.sleep(1)  # GitHub asks for >= 1s between content writes
        ref = _pr_ref(d.suspect["pr"], suspect_repo(d.suspect))
        try:
            comment = post_comment(token, suspect_repo(d.suspect), d.suspect["pr"], d.body)
        except requests.RequestException as exc:
            d.result, d.reason = "skip", f"post failed ({exc.__class__.__name__})"
            log.warning("Comment on %s failed (%s)", ref, exc)
            continue
        d.result, d.comment_url = "posted", comment.get("html_url", "")
        posted += 1
        log.info("Commented on %s for %s: %s", ref, d.suspect["cluster"], d.comment_url)


def upsert_log_comment(token: str, bot_repo: str, issue_num: int, body: str, create: bool) -> None:
    for c in get_issue_comments(token, bot_repo, issue_num):
        if LOG_COMMENT_MARKER in (c.get("body") or ""):
            if c["body"] != body:
                update_comment(token, bot_repo, c["id"], body)
            return
    if create:
        post_comment(token, bot_repo, issue_num, body)


def run(
    token: str, bot_repo: str, mode: str, date_str: str | None = None,
    miles_mode: str = DEFAULT_MODE,
) -> int:
    if mode == "off":
        log.info("SUSPECT_PR_COMMENTS=off; nothing to do")
        return 0
    now = datetime.now(timezone.utc)
    date_str = date_str or now.strftime("%Y-%m-%d")
    issue_num = find_daily_issue(token, bot_repo, date_str)
    if not issue_num:
        log.info("No daily issue for %s", date_str)
        return 0

    summary = extract_summary_from_body(get_issue(token, bot_repo, issue_num).get("body", ""))
    suspects = parse_suspect_prs_comment(summary or "")
    if miles_mode == "off":
        suspects = [s for s in suspects if suspect_repo(s) != MILES_REPO]
    clusters = parse_job_cluster_comment(summary or "") or {}
    job_info: dict[int, dict] = {}
    if suspects and LEDGER_SUMMARY_MARKER in (summary or ""):
        # A summary rendered from the CI ledger: every job of it is in the ledger, analysed or not,
        # read as of the end of the issue's day.
        import ledger
        end = min(now, datetime.fromisoformat(f"{date_str}T23:59:59+00:00"))
        recs = ledger.load_jobs(ledger.GitHubStore(token, bot_repo), end, days=3)
        job_info = {int(r["job_id"]): {**ledger.job_info(r), "pr": r.get("pr") or 0} for r in recs}
        clusters = main_jobs(clusters, job_info)
    elif suspects:
        for wf, jas in collect_workflow_analyses(token, bot_repo, issue_num).items():
            for ja in jas:
                # The workflow tells sglang's Miles workflows from its other ones.
                job_info[ja["job_id"]] = {**ja, "workflow": wf}

    clients: dict[str, GitHub] = {}

    def gh_for(repo: str) -> GitHub:
        if repo not in clients:
            clients[repo] = GitHub(token, repo)
        return clients[repo]

    decisions = decide_all(suspects, clusters, job_info, gh_for, now)
    dry_repos = frozenset() if miles_mode == "post" else frozenset({MILES_REPO})
    apply_decisions(token, decisions, post=mode == "post", dry_repos=dry_repos)
    for d in decisions:
        log.info(
            "%s %s: %s %s", d.suspect["cluster"],
            _pr_ref(d.suspect["pr"], suspect_repo(d.suspect)), d.result, d.reason,
        )

    body = render_log_comment(decisions, mode, now.strftime("%Y-%m-%d %H:%M UTC"), miles_mode)
    upsert_log_comment(token, bot_repo, issue_num, body, create=bool(decisions))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--bot-repo", required=True, help="Bot repo, e.g. bingxche/sglang-ci-bot")
    parser.add_argument("--date", help="Daily issue date (YYYY-MM-DD UTC). Defaults to today.")
    parser.add_argument(
        "--mode", choices=MODES,
        default=(os.environ.get("SUSPECT_PR_COMMENTS") or DEFAULT_MODE).strip().lower(),
        help=f"off / dry-run / post (default: SUSPECT_PR_COMMENTS or {DEFAULT_MODE})",
    )
    parser.add_argument(
        "--miles-mode", choices=MODES,
        default=(os.environ.get("SUSPECT_PR_COMMENTS_MILES") or DEFAULT_MODE).strip().lower(),
        help=f"off / dry-run / post for radixark/miles PRs "
             f"(default: SUSPECT_PR_COMMENTS_MILES or {DEFAULT_MODE})",
    )
    parser.add_argument(
        "--github-token",
        default=os.environ.get("BOT_PAT", os.environ.get("GH_PAT", os.environ.get("GITHUB_TOKEN", ""))),
        help="GitHub token (default: BOT_PAT / GH_PAT / GITHUB_TOKEN)",
    )
    args = parser.parse_args()
    logging.basicConfig(
        format="%(asctime)s [%(levelname)s] %(message)s",
        level=logging.INFO,
        stream=sys.stdout,
    )
    if not args.github_token:
        log.error("GitHub token required. Set GH_PAT / BOT_PAT / GITHUB_TOKEN.")
        return 1
    mode = args.mode
    if mode not in MODES:
        log.warning("Unknown SUSPECT_PR_COMMENTS=%r; using %s", mode, DEFAULT_MODE)
        mode = DEFAULT_MODE
    return run(args.github_token, args.bot_repo, mode, args.date, args.miles_mode)


if __name__ == "__main__":
    sys.exit(main())
