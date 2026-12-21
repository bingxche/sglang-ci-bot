"""The daily report's summary, rendered by code from the CI ledger (``ledger.py``) and the
summary agent's notes.

The ledger holds the facts: which tests failed in which job, run, commit and image, which
problem each failure belongs to, its display ID (``R…``) and its fix PR found by code. The
agent (``Task: Daily Summary Notes``) only adds what needs judgement, per problem: a title in
plain words, the top hypothesis with its confidence and evidence, the suspect PR, a fix PR,
and the triage; and for the day, the TL;DR bullets and the ask. Code checks every note against
the ledger (``validate_notes()``) and renders the rest (``render()``).

The summary keeps the markers the rest of the bot reads: the hidden ``<!-- R… -->`` IDs at each
problem's heading or row, the In-flight fix line, ``job-clusters`` (also read by the sglang-ci
dashboard), ``suspect-prs`` and ``next-free-id``.
"""

import json
import re
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

from autofix_ci import job_label, parse_job_name
from job_results import MONO_CHECK
from daily_cross_workflow_summary import (
    CONFIDENCE_LABELS,
    JOB_CLUSTERS_COMMENT_PREFIX,
    LEDGER_SUMMARY_MARKER,
    SUMMARY_CONTENT_MARKER,
    normalize_suspect,
    render_suspect_prs_comment,
)
from monitor_ci import MONITORED_WORKFLOWS, PER_PR_WORKFLOWS
from utils import REPO, workflow_repo

# A problem is today's when one of its jobs ended in the last WINDOW_HOURS (the daily issue's
# window); quiet when it did not but did within QUIET_DAYS; back again when the run of its first
# job in the window was created more than BACK_AFTER_HOURS after that of its last job before.
WINDOW_HOURS = 24
QUIET_DAYS = 7
BACK_AFTER_HOURS = 36
# Jobs read for the summary: far enough back to tell "back again" from "continuing".
JOBS_DAYS = 15
TREND_RUNS = 7
# GitHub keeps at most 262,144 bytes of an issue body (GITHUB_ISSUE_BODY_MAX_BYTES); the
# runner-health section shares it with the summary and its hidden blocks.
SUMMARY_MAX_BYTES = 230_000
TABLE_ROWS_MAX = 12
NOTE_TEXT_MAX = 1500
REPORTS_FILE = "reports.json"  # report_views(), for the workflow reports from the ledger
CONFIDENCE_ORDER = list(CONFIDENCE_LABELS)  # FACT … SPECULATION, strongest first


def _t(value: str | None) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")) if value else datetime.min.replace(tzinfo=timezone.utc)


def _run_at(job: dict) -> str:
    """When the code a job tested was fixed: its run's creation (older records: the job's start)."""
    return job.get("run_created_at") or job.get("started_at") or job["completed_at"]


def _rid_number(rid: str) -> int:
    return int(rid[1:]) if re.fullmatch(r"R\d+", rid or "") else -1


# ---------------------------------------------------------------------------
# Problems as the report shows them
# ---------------------------------------------------------------------------

def views(state: dict, jobs: dict, now: datetime, runs: dict | None = None) -> list[dict]:
    """The report's problems: the ledger problems that share a display ID, with today's jobs
    and the facts the summary shows. Problems with no job in QUIET_DAYS are left out. Back
    again: today's first run came more than ``BACK_AFTER_HOURS`` after the last failing one, and
    (with *runs*) a run between them ran one of today's failing jobs' suites and did not fail it
    (``_ran_between()``): a weekly workflow's failure that never passed in between continues."""
    window = now - timedelta(hours=WINDOW_HOURS)
    floor = state.get("day_floor") or {}
    groups: dict[str, list[dict]] = {}
    for p in state["problems"].values():
        if p.get("group"):
            groups.setdefault(p["group"], []).append(p)
    out = []
    for rid, members in groups.items():
        incs = [state["incidents"][k] for p in members for k in p["incidents"] if k in state["incidents"]]
        recs = [jobs[j] for j in {j for i in incs for j in i["jobs"]} if j in jobs]
        recs.sort(key=lambda r: r.get("completed_at") or "")
        if not recs or _t(recs[-1]["completed_at"]) < now - timedelta(days=QUIET_DAYS):
            continue
        today = [r for r in recs if _t(r["completed_at"]) >= window]
        before = sorted((r for r in recs if _t(r["completed_at"]) < window), key=_run_at)
        first_seen = min(p["first_seen"] for p in members)
        # An ID the daily report gave is new only when the report gave it today (at or above
        # its next free ID at the day's first tick); its earlier failures predate the ledger.
        from_report = any(p.get("group_at") == "report" for p in members)
        given_today = floor.get("day") == f"{now:%Y-%m-%d}" and _rid_number(rid) >= (floor.get("floor") or 1 << 30)
        if not today:
            kind = "quiet"
        elif _t(first_seen) >= window and (not from_report or given_today):
            kind = "new"
        elif before and _t(min(map(_run_at, today))) - _t(_run_at(before[-1])) > timedelta(hours=BACK_AFTER_HOURS) \
                and (runs is None or _ran_between(runs, today, {r["run_id"] for r in recs}, _run_at(before[-1]), min(map(_run_at, today)), jobs)):
            kind = "back"
        elif not before and _t(first_seen) < now - timedelta(days=JOBS_DAYS) \
                and (runs is None or _ran_between(runs, today, {r["run_id"] for r in recs}, "", min(map(_run_at, today)), jobs)):
            kind = "back"  # its earlier failures are older than the jobs read, and it passed since
        else:
            kind = "continuing"
        prs = sorted({p.get("pr") for p in members if (p.get("pr") or 0) > 0})
        pr_test = all((p.get("pr") or 0) != 0 for p in members)  # an unknown PR's number is negative
        out.append({
            "id": rid, "problems": sorted(p["id"] for p in members),
            "incident_keys": {k for p in members for k in p["incidents"]},
            "incidents": incs, "jobs": recs, "today": today, "kind": kind,
            "first_seen": first_seen, "last_seen": recs[-1]["completed_at"],
            "last_before": before[-1]["completed_at"] if before else None,
            "workflows": list(dict.fromkeys(r["workflow"] for r in (today or recs))),
            "files": sorted({i["file"] for i in incs if i.get("file")}),
            "fix": next((p["fix_pr"] for p in members if (p.get("fix_pr") or {}).get("source") == "code"), None),
            "leads": [p["fix_pr"] for p in members if (p.get("fix_pr") or {}).get("source") == "code"],
            # A PR test's problem names its PRs; one that also fails on main is main's.
            "pr_test": pr_test, "prs": prs if pr_test else [],
            "read": jobs,  # every job the ledger read, for whether a run passed it (_did_not_fail())
        })
    order = {"new": 0, "back": 1, "continuing": 2, "quiet": 3}
    out.sort(key=lambda v: (order[v["kind"]], -len({r["job_id"] for r in v["today"]}), v["first_seen"], v["id"]))
    return out


def _did_not_fail(r: dict, suite: str, read: dict) -> bool:
    """Whether completed run *r* ran *suite* (``runs_suite()``: any partition or runner) and did not
    fail a problem its caller knows did not fail in that run: the suite passed there, or each of
    its failed jobs failed only on tests the ledger read (*read*: the jobs it read, by ID). A
    benchmark point the run skipped, or a failed job the ledger did not read, is no such run. A
    run recorded before the ledger kept its jobs' outcomes is one when it was not cancelled."""
    from ledger import job_pr, runs_suite
    if r.get("status") != "completed":
        return False
    if "passed" not in r:
        return r.get("conclusion") not in ("cancelled", "skipped")
    failed = [jid for jid, name in (r.get("failed") or {}).items() if runs_suite(name, suite)]
    ran = bool(failed) or any(runs_suite(n, suite) for n in r["passed"])
    # An sgl-amd-mono PR test stops at its first failed check, and a check of the tested code that
    # failed naming no test (an install, a run cut short) may have kept its tests from running.
    return ran and all((rec := read.get(int(jid))) and rec.get("conclusion") == "failure" and rec.get("failures")
                       and not rec.get("missing") and not ("sgl-amd-mono" in (rec.get("workflow") or "") and job_pr(rec))
                       and not any(f["name"].startswith(MONO_CHECK) and not f.get("context") for f in rec["failures"])
                       for jid in failed)


def _ran_between(runs: dict, today: list[dict], failing: set, after: str, before: str, read: dict | None = None) -> bool:
    """Whether a run like today's failing jobs (their workflow, PR or main, ROCm version), not one
    of the *failing* runs, was created between two runs and ran one of their suites without failing
    it (``_did_not_fail()``; *read*: the jobs the ledger read, by ID): the weekly ROCm 7.2 legs of a
    daily workflow are not passed by its daily ROCm 10 runs, nor a benchmark point by a run that
    skipped it, while a test that passed in a job another test kept red was."""
    from ledger import job_base, job_pr
    like = {(r["workflow"], job_pr(r), parse_job_name(r.get("name", "")).rocm, job_base(r.get("name", ""))) for r in today}
    return any(rid not in failing and after < (r.get("created_at") or "") < before
               and any(r.get("workflow") == wf and (r.get("pr") or 0) == pr and (not rocm or not r.get("rocm") or rocm in r["rocm"])
                       and _did_not_fail(r, suite, read or {}) for wf, pr, rocm, suite in like)
               for rid, r in runs.items())


def rows(view: dict) -> list[dict]:
    """One row per (run, test file, test function, error) of today's jobs: the jobs of one run
    that fail the same way share it, and so do the parameters of one test."""
    from ledger import incident_keys
    out: dict[tuple, dict] = {}
    for r in view["today"]:
        for key, facts in incident_keys(r):
            if key not in view["incident_keys"]:
                continue
            err = facts["error"] if facts["file"] or facts["name"] else \
                " · ".join(x for x in (facts.get("job_level"), facts["error"]) if x)
            base = facts["name"].split("[")[0]
            row = out.setdefault((r["run_id"], facts["file"], base, facts.get("context", ""), err), {
                "run": r, "file": facts["file"], "name": base, "cases": set(), "error": err,
                "context": facts.get("context", ""), "jobs": [], "job_cases": {}})
            row["cases"].add(facts["name"])
            row["job_cases"].setdefault(r["job_id"], set()).add(facts["name"])
            if all(j["job_id"] != r["job_id"] for j in row["jobs"]):
                row["jobs"].append(r)
    return list(out.values())


# ---------------------------------------------------------------------------
# The agent's notes
# ---------------------------------------------------------------------------

def _text(value, limit: int = NOTE_TEXT_MAX) -> str:
    """Agent text as one line, with @-mentions neutralised and no HTML comment; cut at a word,
    never inside a link, with "…"."""
    s = " ".join(str(value or "").split())
    s = s.replace("@", "@​").replace("<!--", "&lt;!--").replace("-->", "--&gt;")
    if len(s) <= limit:
        return s
    cut = s[:limit].rsplit(" ", 1)[0]
    if cut.rfind("[") > cut.rfind(")"):  # a link was cut: end before it
        cut = cut[:cut.rfind("[")].rstrip()
    return cut + " …"


def _strings(value, limit: int, most: int) -> list[str]:
    return [_text(x, limit) for x in value if isinstance(x, str) and x.strip()][:most] if isinstance(value, list) else []


def _pr_ref(value, default_repo: str) -> dict | None:
    """``{"repo", "pr"}``, ``{"repo", "number"}`` or ``"#123"`` as ``{"repo", "number"}``."""
    if isinstance(value, dict):
        number = str(value.get("pr") or value.get("number") or "").lstrip("#")
        repo = str(value.get("repo") or default_repo)
    elif isinstance(value, (str, int)):
        number, repo = str(value).lstrip("#"), default_repo
    else:
        return None
    if not (number.isascii() and number.isdigit()) or not re.fullmatch(r"[\w.-]+/[\w.-]+", repo):
        return None
    return {"repo": repo, "number": int(number)}


# A GitHub page and nothing after it: the link text is code's, and a stray ")@x" would mention someone.
_EVIDENCE_RE = re.compile(r"https://github\.com/[\w.-]+/[\w.-]+/(?:actions/runs/\d+(?:/job/\d+)?(?:#step:\d+:\d+)?"
                          r"|pull/\d+(?:/files)?|commit/[0-9a-f]{7,40}|blob/[\w./-]+(?:#L\d+(?:-L\d+)?)?)$")


def validate_notes(raw, ids: set[str]) -> tuple[dict, list[str]]:
    """The agent's notes with every field checked: only display IDs the agent was shown, known
    confidence labels, PRs as numbers, a suspect no more certain than its hypothesis and as the
    suspect-PR comments need it. Returns (notes, what was dropped and why)."""
    dropped: list[str] = []
    empty = {"day": {}, "problems": {}, "regroup": [], "split": [], "usable": False}
    if not isinstance(raw, dict) or not (isinstance(raw.get("problems"), dict) or isinstance(raw.get("day"), dict)):
        return empty, ["the notes have neither a problems object nor a day object"]
    day = raw.get("day") if isinstance(raw.get("day"), dict) else {}
    workflows = day.get("workflows") if isinstance(day.get("workflows"), dict) else {}
    out_day = {
        "status": day.get("status") if day.get("status") in ("RED", "YELLOW", "GREEN") else "",
        "since_last": _strings(day.get("since_last"), 600, 6), "new": _text(day.get("new"), 900),
        "better": _text(day.get("better"), 600), "more": _strings(day.get("more"), 600, 3),
        "ask": _strings(day.get("ask"), 900, 10),
        "workflows": {w: _text(t, 300) for w, t in workflows.items() if w in MONITORED_WORKFLOWS and isinstance(t, str) and t},
    }
    dropped += [f"workflow note for {w}: not a monitored workflow" for w in workflows if w not in MONITORED_WORKFLOWS]
    problems = {}
    for rid, note in (raw.get("problems") or {}).items() if isinstance(raw.get("problems"), dict) else []:
        if rid not in ids or not isinstance(note, dict):
            dropped.append(f"{rid}: not a problem the agent was shown")
            continue
        n = {"title": _text(note.get("title"), 200), "status": _text(note.get("status")),
             "triage": _text(note.get("triage")), "fix_note": _text(note.get("fix_note"), 400)}
        n["evidence"] = [e for e in note.get("evidence") or [] if isinstance(e, str) and _EVIDENCE_RE.match(e)][:8] \
            if isinstance(note.get("evidence"), list) else []
        hyp = note.get("hypothesis") if isinstance(note.get("hypothesis"), dict) else {}
        if hyp.get("text"):
            conf = str(hyp.get("confidence") or "").strip("[]` ").upper()
            if conf not in CONFIDENCE_ORDER:
                dropped.append(f"{rid}: hypothesis confidence {conf!r} is SPECULATION")
                conf = "SPECULATION"
            if conf in ("FACT", "HIGH") and not n["evidence"]:
                dropped.append(f"{rid}: a {conf} hypothesis with no evidence link is MEDIUM")
                conf = "MEDIUM"
            n["hypothesis"] = {"confidence": conf, "text": _text(hyp.get("text")),
                               "disconfirming": _text(hyp.get("disconfirming"), 400) or "none found"}
        if note.get("suspect"):
            sus = normalize_suspect({**note["suspect"], "cluster": rid}) if isinstance(note["suspect"], dict) else None
            if not n.get("hypothesis"):
                dropped.append(f"{rid}: a suspect with no hypothesis")
            elif sus is None:
                repo = note["suspect"].get("repo") if isinstance(note["suspect"], dict) else None
                dropped.append(f"{rid}: suspect " + (f"in {repo}, where the bot does not comment" if repo and repo not in
                                                     (REPO, "radixark/miles") else "without a PR, commit or confidence"))
            else:
                # Never more certain than the hypothesis it comes from.
                sus["confidence"] = CONFIDENCE_ORDER[max(CONFIDENCE_ORDER.index(sus["confidence"]),
                                                         CONFIDENCE_ORDER.index(n["hypothesis"]["confidence"]))]
                n["suspect"] = sus
        if note.get("fix"):
            fix = _pr_ref(note["fix"], REPO)
            if fix:
                n["fix"] = fix
            else:
                dropped.append(f"{rid}: fix {note['fix']!r} names no PR")
        problems[rid] = {k: v for k, v in n.items() if v}
    regroup = []
    for g in raw.get("regroup") or [] if isinstance(raw.get("regroup"), list) else []:
        froms = g.get("from") if isinstance(g, dict) and isinstance(g.get("from"), list) else []
        if isinstance(g, dict) and isinstance(g.get("into"), str) and g["into"] in ids and froms \
                and all(isinstance(x, str) and x in ids for x in froms):
            regroup.append({"into": g["into"], "from": [x for x in froms if x != g["into"]], "why": _text(g.get("why"), 400)})
        else:
            dropped.append(f"regroup {str(g)[:120]}: unknown IDs")
    split = []
    for g in raw.get("split") or [] if isinstance(raw.get("split"), list) else []:
        files = [f.strip().strip("`") for f in g.get("files") or [] if isinstance(f, str) and f.strip().strip("`")] \
            if isinstance(g, dict) and isinstance(g.get("files"), list) else []
        if isinstance(g, dict) and isinstance(g.get("from"), str) and g["from"] in ids and files:
            split.append({"from": g["from"], "files": files, "why": _text(g.get("why"), 400)})
        else:
            dropped.append(f"split {str(g)[:120]}: unknown ID or no files")
    return {"day": out_day, "problems": problems, "regroup": regroup, "split": split, "usable": True}, dropped


def apply_split(state: dict, split: list[dict]) -> tuple[list[str], list[str]]:
    """Give the ledger problems of each ``from`` ID whose test files (a job-level failure's: its
    job's name) are all among ``files`` an ID of their own: the agent found them to be another
    cause than the rest. Code no longer shows them with the failures of their exception
    (``apart``). Returns (what was done, what could not be)."""
    done, skipped = [], []
    for g in split:
        members = [p for p in state["problems"].values() if p.get("group") == g["from"]]
        files, names = {Path(f).name for f in g["files"]}, set(g["files"])
        moved = [p for p in members if (incs := [i for k in p["incidents"] if (i := state["incidents"].get(k))])
                 and all(Path(i["file"]).name in files if i.get("file") else bool(_split_names(i) & names) for i in incs)]
        if not moved or len(moved) == len(members):
            skipped.append(f"split of {', '.join(g['files'])} from {g['from']}: "
                           + ("no problem of it has only those files" if not moved else "that is all of it"))
            continue
        rid = f"R{state.get('next_rid') or 0}"
        state["next_rid"] = (state.get("next_rid") or 0) + 1
        for p in moved:
            p["group"], p["group_at"], p["apart"] = rid, state.get("updated"), g["from"]
        done.append(f"{', '.join(g['files'])} of {g['from']} → {rid}" + (f" ({g['why']})" if g.get("why") else ""))
    return done, skipped


def _split_names(inc: dict) -> set[str]:
    """What a split may name a job-level failure by: its job (all of that job's) or its job and
    what failed (none for a test or a failed check)."""
    if inc.get("file") or inc.get("name"):
        return set()
    job = inc["key"].split("::")[1].removeprefix("job:")
    return {job, f"{job}: {inc.get('job_level')}"}


def apply_regroup(state: dict, regroup: list[dict]) -> tuple[list[str], list[str]]:
    """Show the problems of each ``from`` ID under its ``into`` ID: the agent found one cause.
    Chains resolve to their end (R5 into R9 and R12 into R5 put all three under R9); an ID sent
    into two IDs, or a cycle, would swap problems' IDs and is refused. Returns (what was done,
    what was refused)."""
    target, refused = {}, []
    for g in regroup:
        for x in g["from"]:
            if target.get(x, g["into"]) != g["into"]:
                refused.append(f"regroup of {x}: into both {target[x]} and {g['into']}")
            target[x] = g["into"]

    def final(rid):
        seen = [rid]
        while rid in target:
            rid = target[rid]
            if rid in seen:
                return None  # a cycle
            seen.append(rid)
        return rid
    bad = {x for x in target if final(x) is None} | {r.split(" ")[2].rstrip(":") for r in refused}
    if bad:
        refused.append(f"regroup cycle or conflict among {', '.join(sorted(bad))}: none of it applied")
        regroup = [g for g in regroup if g["into"] not in bad and not set(g["from"]) & bad]
        target = {x: g["into"] for g in regroup for x in g["from"]}
    for p in state["problems"].values():
        if p.get("group") in target:
            p["group"] = final(p["group"])
    return [f"{', '.join(g['from'])} → {final(g['into'])}" + (f" ({g['why']})" if g.get("why") else "")
            for g in regroup], refused


def parse_notes(text: str) -> dict | None:
    """The last ``json daily-notes`` block of the agent's output (a later draft replaces an
    earlier one), or None."""
    blocks = re.findall(r"```json[ \t]+daily-notes[ \t]*\n(.*?)^```", text or "", re.DOTALL | re.MULTILINE)
    if not blocks:
        return None
    try:
        obj, _ = json.JSONDecoder().raw_decode(blocks[-1].strip())
    except ValueError:
        return None
    return obj if isinstance(obj, dict) else None


def rekey(raw: dict, seen: dict, state: dict) -> tuple[dict, list[str], set[str]]:
    """The agent's notes keyed by today's display IDs: each ID the agent saw maps through the
    ledger problems it covered then (merged ones followed), in case the ledger moved since. An
    ID whose problems now sit under several IDs, or that shares its new ID with another, is
    ambiguous and its notes are dropped for the next run to redo. Returns (the notes, what was
    dropped, the IDs the notes may name)."""
    owner = {}
    for pid, p in state["problems"].items():
        for q in [pid] + list(p.get("merged_ids") or []):
            owner[q] = p.get("group")
    mapping, dropped = {}, []
    for rid, pids in seen.items():
        now_ids = {owner[q] for q in pids if owner.get(q)}
        if len(now_ids) == 1:
            mapping[rid] = now_ids.pop()
        elif now_ids:
            dropped.append(f"{rid}: its problems are now under {', '.join(sorted(now_ids))}")
    counts = Counter(mapping.values())
    for rid in [r for r, n in mapping.items() if counts[n] > 1]:
        dropped.append(f"{rid}: shares {mapping.pop(rid)} with another ID the agent saw")
    raw = dict(raw)

    def m(rid):
        return mapping.get(rid) if isinstance(rid, str) else None
    if isinstance(raw.get("problems"), dict):
        raw["problems"] = {mapping[r]: n for r, n in raw["problems"].items() if r in mapping}
    if isinstance(raw.get("regroup"), list):
        raw["regroup"] = [{**g, "into": m(g.get("into")), "from": [m(x) for x in g.get("from")]}
                          for g in raw["regroup"] if isinstance(g, dict) and isinstance(g.get("from"), list)]
    if isinstance(raw.get("split"), list):
        raw["split"] = [{**g, "from": m(g.get("from"))} for g in raw["split"] if isinstance(g, dict)]
    return raw, dropped, set(mapping.values())


def merge_notes(old: dict, new: dict, now: datetime, ids: set[str]) -> dict:
    """Notes kept across ticks: a problem the agent wrote about is replaced whole (what it left
    out it found nothing for), the others keep theirs, and an ID no longer shown loses its note.
    The day's notes are replaced when the agent wrote any."""
    at = f"{now:%Y-%m-%dT%H:%M:%SZ}"
    problems = {rid: n for rid, n in (old.get("problems") or {}).items() if rid in ids}
    for rid, n in (new.get("problems") or {}).items():
        problems[rid] = {**n, "at": at}
    fresh = any((new.get("day") or {}).values())
    return {"day": new["day"] if fresh else old.get("day") or {}, "day_at": at if fresh else old.get("day_at"),
            "problems": problems}


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------

def _cell(text: str, limit: int = 160) -> str:
    # Log text, which a PR can write: no mention, and no HTML comment that would end the markers.
    s = " ".join(str(text or "").split()).replace("|", "\\|").replace("@", "@\u200b").replace("<!--", "&lt;!--").replace("-->", "--&gt;")
    return s if len(s) <= limit else s[:limit - 1] + "…"


def _code(text: str, limit: int = 120) -> str:
    s = _cell(text, limit).replace("`", "'")
    return f"`{s}`" if s else "—"


def _when(value: str, time: bool = True) -> str:
    t = _t(value)
    return f"{t:%b} {t.day} {t:%H:%M}" if time else f"{t:%b} {t.day}"


def wf_name(workflow: str) -> str:
    repo, file = workflow_repo(workflow)
    stem = file.removesuffix(".yml")
    return stem if repo == REPO else f"{repo.split('/')[-1]} {stem}"


def _run_link(row_jobs: list[dict], runs: dict) -> str:
    """The run of a row's jobs, with its ROCm version when all of them share one."""
    job = row_jobs[0]
    run = runs.get(job["run_id"]) or {}
    repo = job["repo"]
    rocms = {parse_job_name(j.get("name", "")).rocm for j in row_jobs}
    label = ", ".join(x for x in (
        f"{repo}#{job['pr']}" if (job.get("pr") or 0) > 0 else "",
        _when(run.get("created_at") or _run_at(job)),
        rocms.pop() if len(rocms) == 1 else "") if x)
    url = run.get("url") or f"https://github.com/{repo}/actions/runs/{job['run_id']}"
    return f"{wf_name(job['workflow'])} ([{label}]({url}))"


def _job_link(job: dict) -> str:
    return f"[`{_cell(job_label(job.get('name', '')), 100).replace('`', '')}`]({job['url']})"


def _pr_link(repo: str, number: int) -> str:
    return f"[#{number}](https://github.com/{repo}/pull/{number})" if repo == REPO else \
        f"[{repo}#{number}](https://github.com/{repo}/pull/{number})"


def _merged_before_failure(view: dict, repo: str, merged_at: str) -> bool:
    """Whether a fix merged into *repo* at *merged_at* was in a run that still failed: each of the
    problem's failures on main came again in a run created after it merged, as CI autofix and
    ``ledger.find_fixes()`` judge it. Told only of code the runs check out of *repo*: not of a PR
    test (its branch can lack a fix main had first), a step that ran the code baked into the image,
    the Miles tests (the image's radixark/miles) or a fix in another repo."""
    from utils import is_miles_workflow
    incs = [i for i in view["incidents"] if not i.get("pr") and not i.get("context") and i.get("last_run_at")
            and i.get("repo") == repo and not any(is_miles_workflow(w) for w in i.get("workflows") or [])]
    return bool(incs) and merged_at < min(i["last_run_at"] for i in incs)


def _checked(view: dict, fix: dict, pr_state) -> tuple[str, str]:
    """(state, why it is no fix or "") of a fix PR: it is closed, does not exist, or was merged
    before a run that still failed (``_merged_before_failure()``). state is "open", "merged" or ""
    (unknown)."""
    repo = fix.get("repo") or REPO
    state = pr_state(repo, fix["number"]) if pr_state else ""
    if state in ("closed", "missing"):
        return state, {"closed": "is closed", "missing": "does not exist"}[state]
    pull = pr_state.pull(repo, fix["number"]) if state == "merged" and isinstance(pr_state, _PRs) else None
    if pull and _merged_before_failure(view, repo, pull.get("merged_at") or ""):
        return state, "was merged before a run that still failed"
    return state or "", ""


def _fix(view: dict, note: dict, pr_state) -> tuple[dict | None, str]:
    """(fix, state) of a problem: the PR the agent named as its fix ("by": "agent", with what ties
    it to the problem, ``link_fixes()``), else the one the ledger found by its test files
    (``ledger.find_fixes()``), a possible fix no agent named ("by": "code"); one that is no fix
    (``_checked()``), or a found one the agent's fix note names (it judged that one), is skipped,
    and the next tried. state is "open", "merged" or "" (unknown)."""
    for fix, by in ((note.get("fix"), "agent"), *((f, "code") for f in view.get("leads") or [view["fix"]])):
        if fix and not (by == "code" and re.search(rf"(?:#|/pull/){fix['number']}(?!\d)", note.get("fix_note") or "")):
            state, why = _checked(view, fix, pr_state)
            if not why:
                return {"repo": fix.get("repo") or REPO, "number": fix["number"], "by": by, "linked": fix.get("linked")}, state
    return None, ""


def _dropped(view: dict, note: dict, pr_state) -> str:
    """Why the PR the agent named as the fix is not shown (``_checked()``), or ""."""
    fix = note.get("fix")
    why = _checked(view, fix, pr_state)[1] if fix else ""
    return f"{_pr_link(fix.get('repo') or REPO, fix['number'])}, which the agent named, {why}" if why else ""


def _names(view: dict, pull: dict) -> str:
    """'names `<test file>`' when the PR's title or body names one of the problem's test files."""
    from autofix_select import names_file
    text = f"{pull.get('title') or ''}\n{pull.get('body') or ''}"
    return next((f"names `{n}`" for n in sorted({Path(f).name for f in view["files"]}) if names_file(text, n)), "")


LINK_SECS = 120  # for the fix PRs' files; a fix not reached in it is left without its tie
PR_SECS = 180  # for all the PRs a publish reads (states, merge times, files)


def link_fixes(problems: dict, written, vs: list[dict], paths: dict, prs) -> None:
    """What ties each fix the agent named in this run's notes (*written*) to its problem, kept with
    the fix as "linked": the problem's test files or the files its tracebacks go through (*paths*,
    by failure, from evidence read whole) that it changes, else the test file its title or body
    names, else "" (the agent's judgment alone), said only when a traceback was read. Left unset
    when it cannot be told: a fix in another repo than the failures', a PR not read in time."""
    import time
    if not isinstance(prs, _PRs):
        return
    by_id, deadline = {v["id"]: v for v in vs}, time.monotonic() + LINK_SECS
    for rid in written:
        if time.monotonic() > deadline:
            break
        fix, v = (problems.get(rid) or {}).get("fix"), by_id.get(rid)
        repo = (fix or {}).get("repo") or REPO
        if not fix or v is None or "linked" in fix or repo not in {i.get("repo") for i in v["incidents"]}:
            continue
        # The failures in the fix's repo only; "" only for one ledger problem, all of whose logs were read.
        traced = {f for k in v["incident_keys"] if k.startswith(f"{repo}::") for f in paths.get(k) or []}
        tests = {i["file"] for i in v["incidents"] if i.get("repo") == repo and i.get("file")}
        changed, pull = prs.files(repo, fix["number"]), prs.pull(repo, fix["number"])
        if changed is None or not pull:
            continue
        hit = [f for f in changed if f in traced or f in tests]
        tie = (f"changes `{Path(hit[0]).name}`" + (f" and {len(hit) - 1} more of its files" if len(hit) > 1 else "")
               if hit else _names(v, pull))
        if tie or (traced and len(v["problems"]) == 1):
            fix["linked"] = tie


def _fix_text(fix: dict, state: str) -> str:
    """The In-flight fix line's text: ✅ the agent's fix and what ties it to the problem; ⚠️ a
    possible one the ledger found, which no agent named (the AMD CI dashboard reads ⚠️ as a
    candidate)."""
    link = _pr_link(fix["repo"], fix["number"])
    if fix["by"] == "code":
        return f"⚠️ possible: {link} (" + "; ".join(x for x in (state, "it names or changes a failing test file; no agent named it") if x) + ")"
    how = {None: "", "": "the agent's judgment: it changes none of the files the failing tests or their traceback go through"}.get(
        fix.get("linked"), fix.get("linked"))
    return f"✅ {link}" + (" (" + "; ".join(x for x in (state, how) if x) + ")" if state or how else "")


def fix_line(view: dict, note: dict, pr_state) -> str:
    """A problem's In-flight fix line, as its section shows it, and so do the workflow reports
    rendered from the ledger (``ledger_reports.report_views()``)."""
    fix, fstate = _fix(view, note, pr_state)
    # The agent's fix note is about its fix: left out when that one is not shown, which says why.
    dropped, fix_note = _dropped(view, note, pr_state), note.get("fix_note")
    if fix:
        line = _fix_text(fix, fstate) + (f" — {fix_note}" if fix_note and not dropped else "")
    else:
        line = "❌ none found" + (f" ({fix_note})" if fix_note and not dropped else "")
    return line + (f" · {dropped}" if dropped else "")


def _title(view: dict, note: dict) -> str:
    if note.get("title"):
        return note["title"]
    names = sorted({Path(f).name for f in view["files"]})
    if names:
        return f"`{names[0]}` fails" + (f" (and {len(names) - 1} more file{'s' * (len(names) > 2)})" if len(names) > 1 else "")
    from ledger import job_base, signature
    checks: dict[str, list] = {}
    for i in view["incidents"]:
        if (i.get("name") or "").startswith(MONO_CHECK):
            c = checks.setdefault(i["name"][len(MONO_CHECK):], [False, 0])
            c[0] |= any(signature(e) for e in i.get("errors") or [])
            c[1] += len(i["jobs"])
    if checks:  # the check that says why first: one that only says the server did not start follows it
        first = min(checks, key=lambda c: (not checks[c][0], -checks[c][1], c))
        return f"`{job_base(view['jobs'][-1]['name'])}`: check `{first}` fails" + (f" (and {len(checks) - 1} more)" if len(checks) > 1 else "")
    levels = [i for i in view["incidents"] if i.get("job_level")]
    suites = {i["key"].split("::")[1] for i in levels}
    if len(suites) > 1 and len(sigs := {i.get("exception_sig") or "" for i in levels}) == 1 and (sig := sigs.pop()):
        return f"{_code(sig, 120)} in {len(suites)} suites"  # one exception across jobs
    newest = view["jobs"][-1]
    level = next((i["job_level"] for i in levels if newest["job_id"] in i["jobs"]), levels[0]["job_level"] if levels else "failed")
    return f"`{job_base(newest['name'])}`: {level}"


def _days(n: int) -> str:
    return f"{n} day{'s' * (n != 1)}"


def _status(view: dict, now: datetime) -> str:
    today = view["today"]
    jobs, runs = {r["job_id"] for r in today}, {r["run_id"] for r in today}
    wfs = {r["workflow"] for r in today}
    if view["kind"] == "new":
        s = f"first seen {_when(view['first_seen'])} UTC"
    elif view["kind"] == "back":
        s = f"back after {_days((now - _t(view['last_before'])).days)} (last seen {_when(view['last_before'])})" \
            if view["last_before"] else "back after more than two weeks"
    else:
        days = (now - _t(view["first_seen"])).days
        s = f"failing since {_when(view['first_seen'])} ({_days(days)})" if days else f"first seen {_when(view['first_seen'])} UTC"
    s += f"; today {len(jobs)} job{'s' * (len(jobs) != 1)} in {len(runs)} run{'s' * (len(runs) != 1)}"
    s += f" of {len(wfs)} workflows" if len(wfs) > 1 else ""
    if view["prs"]:
        s += " (PR tests of " + ", ".join(_pr_link(workflow_repo(view["workflows"][0])[0], n) for n in view["prs"][:6]) + ")"
    return s


def render_section(view: dict, note: dict, runs: dict, pr_state, now: datetime, rows_max: int = TABLE_ROWS_MAX) -> str:
    mark = {"new": "🆕 ", "back": "↩️ "}.get(view["kind"], "")
    fix, fstate = _fix(view, note, pr_state)
    if fix:
        head_fix = ("⚠️ possible fix" if fix["by"] == "code" else "✅ fix") + (f" {fstate}" if fstate in ("open", "merged") else "")
    elif note.get("fix_note", "").lower().startswith("not needed"):
        head_fix = "not needed"
    else:
        head_fix = "❌ no fix"
    wfs = " · ".join(wf_name(w) for w in view["workflows"])
    lines = [f"### <!-- {view['id']} --> {mark}{_title(view, note)} — {wfs} · {head_fix}"]
    lines.append(f"- **Status**: {_status(view, now)}" + (f". {note['status']}" if note.get("status") else ""))
    if hyp := note.get("hypothesis"):
        lines.append(f"- **Top hypothesis**: `[{hyp['confidence']}]` {hyp['text']} **Disconfirming**: {hyp['disconfirming']}")
    if note.get("evidence"):
        lines.append("- **Evidence**: " + " · ".join(f"[{i}]({e})" for i, e in enumerate(note["evidence"], 1)))
    lines.append(f"- **In-flight fix**: {fix_line(view, note, pr_state)}")
    if note.get("triage"):
        lines.append(f"- **Suggested triage**: {note['triage']}")
    lines += ["", "| Workflow | Job | Test File | Test Function | Error (one line) |", "|---|---|---|---|---|"]
    table = rows(view)
    for row in table[:rows_max]:
        jobs = "<br>".join(_job_link(j) for j in row["jobs"])
        file = f"`{row['file']}`" if row["file"] else "—" if row["name"].startswith(MONO_CHECK) else \
            "no log: tests unknown" if all(_no_log(j) for j in row["jobs"]) else "no test ran"
        if row["context"]:
            file += f" ({row['context']})"
        name = _code(row["name"], 100) if row["name"] else "—"
        if len(row["cases"]) > 1:
            name += f" ({len(row['cases'])} cases)"
        lines.append(f"| {_run_link(row['jobs'], runs)} | {jobs} | {file} | {name} | {_code(row['error'])} |")
    if len(table) > rows_max:
        more = table[rows_max:]
        lines.append(f"| … {len(more)} more rows | | " + "<br>".join(sorted({f"`{Path(r['file']).name}`" for r in more if r["file"]}))
                     + " | | |")
    return "\n".join(lines)


def render_compact_row(view: dict, note: dict, pr_state) -> str:
    fix, _ = _fix(view, note, pr_state)
    names = sorted({Path(f).name for f in view["files"]})
    checks = sorted({i["name"] for i in view["incidents"] if (i.get("name") or "").startswith(MONO_CHECK)})
    files = "<br>".join([f"`{n}`" for n in names] + [f"`{c}`" for c in checks]) or \
        ("no log: tests unknown" if all(_no_log(j) for j in view["today"]) else "no test ran")
    counts = Counter(r["workflow"] for r in {r["job_id"]: r for r in view["today"]}.values())
    newest = view["today"][-1]
    where = " · ".join(f"{wf_name(w)} ×{n}" for w, n in counts.items()) + f", newest [{_when(newest['completed_at'])}]({newest['url']})"
    cell = ("⚠️ " if fix["by"] == "code" else "✅ ") + _pr_link(fix["repo"], fix["number"]) if fix else "❌"
    return f"| <!-- {view['id']} --> {_cell(_title(view, note), 200)} | {files} | {where} | {cell} |"


def render_quiet_row(view: dict, note: dict, pr_state) -> str:
    fix, _ = _fix(view, note, pr_state)
    counts = Counter(r["workflow"] for r in view["jobs"])
    where = " · ".join(f"{wf_name(w)} ×{n}" for w, n in counts.items())
    cell = ("⚠️ " if fix["by"] == "code" else "✅ ") + _pr_link(fix["repo"], fix["number"]) if fix else "❌"
    return (f"| <!-- {view['id']} --> {_cell(_title(view, note), 200)} | {where} | {_when(view['first_seen'], False)} "
            f"| {_when(view['last_seen'], False)} | {cell} |")


def workflow_rows(runs: dict, now: datetime, notes_day: dict) -> list[str]:
    """One row per monitored workflow: its runs of the window (and unfinished ones), their jobs'
    outcomes, and failed jobs per completed run, oldest to newest. A per-PR workflow shows the
    PRs it ran for and its jobs' outcomes summed, with no trend: its runs test different code."""
    window = now - timedelta(hours=WINDOW_HOURS)
    out = []
    for wf in MONITORED_WORKFLOWS:
        mine = sorted((r for r in runs.values() if r["workflow"] == wf), key=lambda r: r["created_at"] or "")
        shown = [r for r in mine if r["status"] != "completed" or _t(r["updated_at"]) >= window]
        note = _cell(notes_day.get("workflows", {}).get(wf, ""), 300)
        if wf in PER_PR_WORKFLOWS:
            prs = list(dict.fromkeys(r["pr"] for r in shown if (r.get("pr") or 0) > 0))
            links = ("per PR: " + ", ".join(_pr_link(workflow_repo(wf)[0], n) for n in prs[:10])
                     + (f" and {len(prs) - 10} more" if len(prs) > 10 else "")) if prs else "no run in the last 24 h"
            passed = str(sum(r["jobs"]["passed"] for r in shown)) if shown else "—"
            failed = str(sum(r["jobs"]["failed"] for r in shown)) if shown else "—"
            out.append(f"| {wf_name(wf)} | {links}{(' — ' + note) if note else ''} | {passed} | {failed} | — | — |")
            continue
        done = [r for r in mine if r["status"] == "completed" and r["conclusion"] not in ("cancelled", "skipped")]

        def state(r):
            if r["status"] == "completed":
                return ""
            j = r["jobs"]
            return f" (still running: {j['running']} running, {j['queued']} queued)" if j["running"] or j["queued"] else " (pending)"
        links = " · ".join(f"[{_when(r['created_at'])}{', ' + r['rocm'][0] if len(r.get('rocm') or []) == 1 else ''}]({r['url']})"
                           + state(r) for r in shown[-4:]) or "no run in the last 24 h"
        passed = " · ".join(str(r["jobs"]["passed"]) for r in shown[-4:]) or "—"
        failed = " · ".join(str(r["jobs"]["failed"]) for r in shown[-4:]) or "—"
        trend = done[-TREND_RUNS:]
        trend_txt = "·".join(str(r["jobs"]["failed"]) for r in trend)
        if trend:
            first, last = _when(trend[0]["created_at"], False), _when(trend[-1]["created_at"], False)
            trend_txt += f" ({first}–{last})" if first != last else f" ({first})"
        today = [r for r in done if _t(r["created_at"]) >= window]
        yesterday = [r for r in done if window - timedelta(hours=WINDOW_HOURS) <= _t(r["created_at"]) < window]
        delta = "—"
        if today and yesterday:
            d = today[-1]["jobs"]["failed"] - yesterday[-1]["jobs"]["failed"]
            delta = f"{d:+d}" + (" (better)" if d < 0 else " (worse)" if d > 0 else "")
        out.append(f"| {wf_name(wf)} | {links}{(' — ' + note) if note else ''} | {passed} | {failed} | {trend_txt or '—'} | {delta} |")
    return out


def _drilldown(today: list[dict], pnotes: dict) -> list[str]:
    """Per workflow, each failed job once, with how many tests it failed and in which problems."""
    by_wf: dict[str, dict] = {}
    for v in today:
        for row in rows(v):
            for j in row["jobs"]:
                entry = by_wf.setdefault(j["workflow"], {}).setdefault(j["job_id"], {"job": j, "tests": set(), "problems": []})
                entry["tests"] |= {(row["file"], c) for c in row["job_cases"].get(j["job_id"], ()) if c or row["file"]}
                title = _cell(_title(v, pnotes.get(v["id"], {})), 80)
                if title not in entry["problems"]:
                    entry["problems"].append(title)
    out = ["## Workflow drill-down (per-workflow view)", ""]
    for wf in MONITORED_WORKFLOWS:
        jobs = by_wf.get(wf)
        if not jobs:
            continue
        out += [f"<details><summary><b>{wf_name(wf)}</b> · {len(jobs)} failed job{'s' * (len(jobs) != 1)}</summary>", "",
                "| Job | Failed tests | Problem |", "|---|---|---|"]
        for e in jobs.values():
            files = sorted({Path(f).name for f, _ in e["tests"] if f})
            checks = sorted({n for f, n in e["tests"] if not f and n.startswith(MONO_CHECK)})
            tests = "; ".join(x for x in ((f"{sum(1 for f, _ in e['tests'] if f)} in " + ", ".join(f"`{f}`" for f in files[:3])
                                           + ("…" if len(files) > 3 else "")) if files else "",
                                          ", ".join(f"`{c}`" for c in checks)) if x) \
                or ("no log: tests unknown" if _no_log(e["job"]) else "no test ran")
            out.append(f"| {_job_link(e['job'])} | {tests} | {'; '.join(e['problems'])} |")
        out += ["</details>", ""]
    return out if len(out) > 2 else []


def _hidden(clusters: dict, unclustered: list[int], suspects: list[dict]) -> str:
    payload = {"clusters": dict(sorted(clusters.items(), key=lambda kv: _rid_number(kv[0]))), "unclustered": unclustered}
    hidden = f"{JOB_CLUSTERS_COMMENT_PREFIX}{json.dumps(payload, separators=(',', ':'))} -->"
    return hidden + ("\n" + render_suspect_prs_comment(suspects) if suspects else "")


def render(state: dict, jobs: dict, runs: dict, notes: dict, now: datetime, day: str, pr_state=None,
           analysed: set | None = None, notice: str = "", unread: set | None = None) -> tuple[str, dict, list[dict]]:
    """The summary as ``publish_summary()`` writes it, with its hidden blocks; the job -> display ID
    map it shows (``job-clusters``); and the suspects it hands to the suspect-PR comments.

    *analysed* holds the job IDs the daily issue's per-job analyses cover: those the ledger has
    not read yet are listed, as are those of *unread* (``unread_jobs()``, with no analyses to tell),
    and the analysed jobs in no problem are ``unclustered``. Over GitHub's size limit,
    the drill-down goes first, then the quiet problems, then table rows, then whole sections
    become rows: every problem keeps its hidden ID and test files."""
    window = now - timedelta(hours=WINDOW_HOURS)
    vs = views(state, jobs, now, runs)
    pnotes = notes.get("problems") or {}
    nday = notes.get("day") or {}
    today = [v for v in vs if v["kind"] != "quiet"]
    quiet = [v for v in vs if v["kind"] == "quiet"]
    fixes = {v["id"]: _fix(v, pnotes.get(v["id"], {}), pr_state) for v in today}
    kinds = Counter(v["kind"] for v in today)
    computed = "RED" if kinds["new"] or kinds["back"] else "YELLOW" if today else "GREEN"
    # The agent's status only when its day notes are from today's window.
    status = nday.get("status") if nday.get("status") and _t(notes.get("day_at")) >= window else computed
    emoji = {"RED": "🔴", "YELLOW": "🟡", "GREEN": "🟢"}[status]
    # Every job of today's problems, analysed by an agent or not: the suspect-PR comments read a
    # job's workflow and run from the ledger when the summary is the ledger's.
    clusters = {v["id"]: sorted({r["job_id"] for r in v["today"]}) for v in today}
    analysed = set(analysed) if analysed is not None else set()
    unclustered = sorted(analysed - {j for ids in clusters.values() for j in ids})
    suspects, where = [], job_ids(vs)
    for v in today:
        note = pnotes.get(v["id"]) or {}
        if note.get("suspect") and v["id"] in clusters and judged(v, note, where):
            # Only a fix the agent judged: a PR the code found by file name is a lead, and the
            # suspect's author would be asked to review it.
            fix = note.get("fix")
            suspects.append({**note["suspect"], "fix_pr": fix["number"] if fix and fix["repo"] == note["suspect"]["repo"] else None})
    named, leads = (sum(1 for f, _ in fixes.values() if f and f["by"] == by) for by in ("agent", "code"))
    head = [f"# Daily Cross-Workflow Summary — {day}",
            f"**Snapshot**: {now:%Y-%m-%d %H:%M} UTC · Facts from the CI ledger (job logs, read by code); "
            f"titles, hypotheses and asks from the summary agent · Only completed runs counted in trends"]
    if notice:
        head += ["", notice]
    head += ["", "## TL;DR",
             f"{emoji} {status} · **{len(today)} problems** (**{kinds['new']} new today** · {kinds['back']} back again · "
             f"{kinds['continuing']} continuing) · {named} with a fix PR" + (f" · {leads} with a possible one" if leads else "")]
    if nday.get("since_last"):
        head += ["- **Since the last update**:"] + [f"  - {x}" for x in nday["since_last"]]
    if nday.get("new"):
        head.append(f"- **New**: {nday['new']}")
    if nday.get("better"):
        head.append(f"- **Better**: {nday['better']}")
    head += [f"- {x}" for x in nday.get("more") or []]
    head += ["", "👉 **Today's ask**:"]
    head += [f"{i}. {x}" for i, x in enumerate(nday.get("ask") or [], 1)] or ["1. no action from the agent's notes"]
    head += ["", "## Workflow status", "",
             "| Workflow | Runs | ✅ | ❌ | Trend, failed jobs per completed run (oldest → newest) | Δ vs yesterday |",
             "|---|---|---|---|---|---|"] + workflow_rows(runs, now, nday)
    # A full section for a new or back-again problem and one the agent wrote about today.
    full = [v for v in today if v["kind"] in ("new", "back") or _t((pnotes.get(v["id"]) or {}).get("at")) >= window]
    compact = [v for v in today if v not in full]
    missing = sorted((analysed | set(unread or ())) - set(jobs))
    note_missing = ["**⚠️ Not in the ledger yet**: these jobs failed, but the ledger has not "
                    "read their logs yet (it reads each finished job on its next tick): "
                    + ", ".join(str(j) for j in missing[:30]) + ("…" if len(missing) > 30 else ""), ""] if missing else []
    footer = ["## How this report is generated",
              "- The failures, their tests, runs, commits and images are read from each job's own log by code "
              "(the CI ledger), and so are the fix PRs that name a failing test file.",
              "- The titles, hypotheses, suspects and asks are the summary agent's, checked by code against the ledger.",
              "- Only completed runs are counted in trends; runs still running are listed but left out.",
              "- Confidence labels: `FACT` (verified) / `HIGH` (multiple evidence) / `MEDIUM` (one + timing) / "
              "`LOW` (timing only) / `SPECULATION`.",
              "- The bot does not assign priority.",
              f"<!-- next-free-id: R{state.get('next_rid') or 0} -->"]
    quiet_main = [v for v in quiet if not v["pr_test"]]
    quiet_part = []
    if quiet:
        quiet_part = ["<details><summary><b>Quiet problems (no failure in the last 24 h)</b> · click to expand</summary>", "",
                      "| Problem | Workflows × Jobs | First seen | Last seen | In-flight fix |", "|---|---|---|---|---|"]
        quiet_part += [render_quiet_row(v, pnotes.get(v["id"], {}), pr_state) for v in quiet_main]
        if len(quiet) > len(quiet_main):
            quiet_part.append(f"| and {len(quiet) - len(quiet_main)} PR tests' problems | | | | |")
        quiet_part += ["</details>", ""]
    drill = _drilldown(today, pnotes)
    hidden = _hidden(clusters, unclustered, suspects)
    snapshot = f"{now:%Y-%m-%d %H:%M} UTC"

    def assemble(rows_max, with_drill, with_quiet, sections):
        out = list(head) + ["", "## Failures by problem", ""]
        shown_full = full if sections else []
        rest = compact + [v for v in full if v not in shown_full]
        for v in shown_full:
            # A continuing problem's table is shorter: its earlier days' sections showed the rest.
            n = rows_max if v["kind"] in ("new", "back") else min(rows_max, 5)
            out += [render_section(v, pnotes.get(v["id"], {}), runs, pr_state, now, n), ""]
        if rest:
            out += ["<details><summary>Continuing from earlier days</summary>", "",
                    "| Problem | Test File | Workflows × Jobs | In-flight fix |", "|---|---|---|---|"]
            out += [render_compact_row(v, pnotes.get(v["id"], {}), pr_state) for v in rest]
            out += ["</details>", ""]
        out += note_missing + (quiet_part if with_quiet else []) + (drill if with_drill else []) + footer
        return (f"{SUMMARY_CONTENT_MARKER}\n{LEDGER_SUMMARY_MARKER}\n" + "\n".join(out).rstrip() + f"\n{hidden}\n\n---\n"
                f"*Generated by amd-bot from the CI ledger (last updated: {snapshot})*\n")
    for args in ((TABLE_ROWS_MAX, True, True, True), (TABLE_ROWS_MAX, False, True, True), (TABLE_ROWS_MAX, False, False, True),
                 (4, False, False, True), (1, False, False, True), (0, False, False, False)):
        body = assemble(*args)
        if len(body.encode()) <= SUMMARY_MAX_BYTES:
            break
    else:  # still over: the suspects' evidence is cut, then the rows of the last problems
        for s in suspects:
            s["evidence"] = s.get("evidence", "")[:100]
        hidden = _hidden(clusters, unclustered, suspects)
        compact, full = full + compact, []  # one list, new and back-again problems first
        body = assemble(0, False, False, False)
        while len(body.encode()) > SUMMARY_MAX_BYTES and compact:
            compact = compact[:-max(1, len(compact) // 10)]
            note_missing = [f"**… more problems than GitHub's size limit lets this summary show; every one is in the CI ledger.**", ""]
            body = assemble(0, False, False, False)
    return body, clusters, suspects


# ---------------------------------------------------------------------------
# Building: the notes agent (self-hosted, read only) and the publish step (code only)
# ---------------------------------------------------------------------------

SHADOW_TITLE = "[CI Ledger] Daily Report (shadow) - {date}"
SHADOW_LABEL = "ci-ledger"
NOTES_TIMEOUT_SECS = 2400  # longer than the summary agent: it reads the ledger's problems too
# The problems the agent writes notes for in one run: those changed since its last notes, new and
# back-again ones first; the rest wait for the next tick (a busy day once took it past its timeout).
NOTES_PROBLEMS_PER_RUN = 15
# Agents asked at once when more problems wait (each a batch of its own, on one runner): a busy
# day's problems all have notes within about two hours.
NOTES_PARALLEL = 3


def load_runs(store, now: datetime, days: int = 14) -> dict:
    runs = {}
    for n in range(days):
        data, _ = store.get(f"runs/{now - timedelta(days=n):%Y-%m-%d}.json")
        runs.update({int(k): v for k, v in (data or {}).items()})
    return runs


def unread_jobs(runs: dict, now: datetime) -> set[int]:
    """The failed jobs, every attempt's, of the window's runs on main (``ledger.run_summary()``), which
    the ledger's records are checked against when no per-job analysis tells which failed
    (``JOB_ANALYSES=off``): a job whose log it could not read yet is missing from them."""
    window = now - timedelta(hours=WINDOW_HOURS)
    return {int(j) for r in runs.values() if not r.get("pr") and _t(r.get("updated_at")) >= window
            for j in r.get("failed_jobs") or r.get("failed") or ()}


def load_all(store, now: datetime) -> tuple[dict, dict, dict, dict, str | None]:
    """(problems.json, jobs by ID, runs by ID, notes.json and its version) from the ledger."""
    import ledger
    state, version = store.get("problems.json")
    state = {**(state or {"incidents": {}, "problems": {}}), "_version": version}
    jobs = {int(r["job_id"]): r for r in ledger.load_jobs(store, now, days=JOBS_DAYS)}
    notes, notes_version = store.get("notes.json")
    return state, jobs, load_runs(store, now, JOBS_DAYS), notes or {}, notes_version


def problems_context(vs: list[dict], notes: dict, runs: dict, asked: set[str] | None = None) -> tuple[str, set[str]]:
    """``problems.md``: each problem of today as the agent reads it, one line per row of its
    table; a quiet problem in one line (its ID and files, for a regroup). The problems in *asked*
    (all when None) say "notes asked this run". Returns the text and the IDs it shows: the only
    ones the agent's notes may name."""
    out, quiet, shown = [], [], set()
    for v in vs:
        note = notes.get(v["id"]) or {}
        checks = sorted({i["name"][len(MONO_CHECK):] for i in v["incidents"] if (i.get("name") or "").startswith(MONO_CHECK)})
        jobs = sorted({i["key"].split("::")[1].removeprefix("job:") for i in v["incidents"] if not i.get("file") and not i.get("name")})
        files = ", ".join(sorted({Path(f).name for f in v["files"]})) or "none"
        files += f"; failed checks: {', '.join(checks)}" if checks else ""
        files += f"; job-level failures of: {', '.join(f'`{j}`' for j in jobs)}" if jobs else ""
        if v["kind"] == "quiet":
            if not v["pr_test"]:
                quiet.append(f"- {v['id']}: {note.get('title') or files}; last seen {v['last_seen'][:16]}")
                shown.add(v["id"])
            continue
        shown.add(v["id"])
        flag = "; notes asked this run" if asked is None or v["id"] in asked else ""
        out.append(f"## {v['id']} ({v['kind']}{', PR tests of ' + ', '.join(f'#{n}' for n in v['prs']) if v['prs'] else ''}{flag})")
        out.append(f"- first seen {v['first_seen']}, last seen {v['last_seen']}"
                   + (f", previously seen {v['last_before']}" if v["kind"] == "back" and v["last_before"] else ""))
        out.append(f"- workflows: {', '.join(v['workflows'])}")
        out.append(f"- test files: {files}")
        if v["fix"]:
            out.append(f"- fix PR found by code: {v['fix']['repo']}#{v['fix']['number']}")
        commits = sorted({c for i in v["incidents"] for c in i["commits"]})
        images = sorted({c for i in v["incidents"] for c in i["images"]})
        if commits:
            out.append(f"- tested commits: {', '.join(commits[-4:])}")
        if images:
            out.append(f"- images: {', '.join(images[-3:])}")
        out += ["", "| Run | Jobs | Test | Error |", "|---|---|---|---|"]
        table = rows(v)
        if len(table) > 15:  # the newest rows: a changed problem's new job is among them
            out.append(f"| … {len(table) - 15} earlier rows | | | |")
        for row in table[-15:]:
            test = f"{row['file']}::{row['name']}" if row["name"] else row["file"] or "(job-level)"
            cases = f" ({len(row['cases'])} cases)" if len(row["cases"]) > 1 else ""
            jobs = ", ".join(f"[{job_label(j['name'])}]({j['url']})" for j in row["jobs"][:3]) \
                + (f" +{len(row['jobs']) - 3}" if len(row["jobs"]) > 3 else "")
            out.append(f"| {_run_link(row['jobs'], runs)} | {jobs} | `{test}`{cases} | {_cell(row['error'], 160)} |")
        if note:
            out += ["", "Earlier notes: " + json.dumps({k: v for k, v in note.items() if k != "at"}, ensure_ascii=False)]
        out.append("")
    if quiet:
        out += ["## Quiet problems (no failure in the last 24 h)", ""] + quiet
    return "\n".join(out), shown


EVIDENCE_JOBS = 4
EVIDENCE_COMMITS = 8
EVIDENCE_HEAD = "# Evidence read by code, per problem to write a note for"
EVIDENCE_SECS = 600  # for the logs and the commits; what is left after it is marked not read
EVIDENCE_LOG_CHARS = 50_000_000  # of a longer log (Miles' run to 300 MB) its end only
_TB_FILE_RE = re.compile(r'File "([^"]+\.py)", line \d+|^(\S+\.py):\d+: ')


def _traceback_files(text: str) -> list[str]:
    """The repo files a traceback or pytest report goes through (not installed packages), the
    frame nearest the error first."""
    import posixpath
    from job_results import repo_path
    out = []
    for line in text.splitlines():
        m = _TB_FILE_RE.search(line.strip())
        f = (m.group(1) or m.group(2)) if m else ""
        if f.startswith("../"):  # pytest prints paths from the CI's working directory, /sglang-checkout/test
            f = posixpath.normpath("test/" + f)
        f = repo_path(f) if f else ""
        if f and not f.startswith("/") and ".." not in f and "site-packages" not in f and f not in out:
            out.append(f)
    return out[::-1]


def _log_part(raw: str, file: str) -> str:
    """At most ``EVIDENCE_LOG_CHARS`` of a log: all of a shorter one; of a longer one (Miles' run to
    300 MB) the run_suite attempt that last names *file*, else the end."""
    if len(raw) <= EVIDENCE_LOG_CHARS or not file:
        return raw[-EVIDENCE_LOG_CHARS:]
    name = Path(file).name
    starts = [m.start() for m in re.finditer(r"Begin \(\d+/\d+\):", raw)]
    for start, end in reversed(list(zip(starts, starts[1:] + [len(raw)]))):
        part = raw[start:end]
        head = "\n".join(part[:2000].split("\n")[:3])  # run_suite names the file right after Begin
        if "python3 " in head and name in head or re.search(rf"filename='[^']*{re.escape(name)}'", part):
            return part[-EVIDENCE_LOG_CHARS:]
    return raw[-EVIDENCE_LOG_CHARS:]


def _where(job: dict) -> str:
    from ledger import job_pr
    pr = job_pr(job)
    return wf_name(job["workflow"]) + (f" (PR test of #{pr})" if pr > 0 else " (PR test, PR not known)" if pr < 0 else " (main)")


def _no_log(job: dict) -> str:
    """Why a failed job has no log of its own to read, or "": GitHub no longer has it, its runner
    was lost, or it never got one."""
    if job.get("log") == "gone":
        return "GitHub no longer has it"
    if (job.get("error") or {}).get("kind") == "runner-lost":
        return "its runner was lost"
    return "it never got a runner" if "runner" in job and not job["runner"] else ""


def _evidence_jobs(v: dict) -> list[tuple[dict, dict]]:
    """(job, the failure of this problem it shows) to quote: the newest job of today of each
    workflow that has a log of its own (``_no_log()``; the newest without one when none has), its
    PR tests apart from main (one cause reads differently in each), then today's first when it
    failed another way; at most ``EVIDENCE_JOBS``."""
    from ledger import incident_keys
    from ledger import job_pr
    newest = {}
    for r in v["today"]:  # the newest with a log of its own, if any has one
        k = (r["workflow"], bool(job_pr(r)))
        if not _no_log(r) or k not in newest or _no_log(newest[k]):
            newest[k] = r
    picked, seen = [], set()
    for r in [*sorted(newest.values(), key=lambda r: r["completed_at"], reverse=True), v["today"][0]]:
        facts = next((f for key, f in incident_keys(r) if key in v["incident_keys"]), {})
        sig = (r["workflow"], bool(job_pr(r)), facts.get("file"), facts.get("error"))
        if len(picked) < EVIDENCE_JOBS and r["job_id"] not in {j["job_id"] for j, _ in picked} and sig not in seen:
            picked.append((r, facts))
            seen.add(sig)
    return picked


def _window(v: dict, runs: dict) -> tuple[dict | None, dict | None, str]:
    """(the first failing run on main with its job and tested commit, the last run of its workflow
    on main before it that ran one of that run's failing jobs' suites and did not fail it
    (``_did_not_fail()``), why there is no window) from the jobs and ``runs/`` the ledger keeps.
    The first failure is the earliest run created, of main only; a back-again problem's is today's."""
    from ledger import job_pr
    from utils import is_miles_workflow
    main = [r for r in (v["today"] if v["kind"] == "back" else v["jobs"]) if not job_pr(r)]
    incs = [i for i in v["incidents"] if not i.get("pr")]
    if not main:
        return None, None, "PR tests only"
    job = min(main, key=_run_at)
    if is_miles_workflow(job["workflow"]):
        return None, None, "the Miles tests run the image's radixark/miles and sglang, not this workflow's commit"
    if incs and all(i.get("context") for i in incs):
        return None, None, "the failing step ran the code baked into the image, not this commit"
    run = runs.get(job["run_id"]) or {"created_at": _run_at(job), "url": "", "head_sha": job.get("head_sha")}
    first = {**run, "commit": job.get("commit") or run.get("head_sha"), "job": job}
    since = min((i["first_run_at"] for i in incs if i.get("first_run_at")), default=_run_at(job))
    if v["kind"] != "back" and _t(since) < _t(_run_at(job)) - timedelta(hours=1):
        return first, None, f"it first failed {_when(since)}, before the runs read"
    from ledger import job_base
    rocm, failing = parse_job_name(job.get("name", "")).rocm, {r["run_id"] for r in v["jobs"]}
    suites = {job_base(r.get("name", "")) for r in main if r["run_id"] == job["run_id"]}  # all of that run's failing jobs
    before = [r for rid, r in runs.items() if r.get("workflow") == job["workflow"] and not r.get("pr")
              and (r.get("created_at") or "") < first["created_at"] and rid not in failing
              and (not rocm or not r.get("rocm") or rocm in r["rocm"])
              and any(_did_not_fail(r, s, v.get("read") or {}) for s in suites)]
    return first, max(before, key=lambda r: r["created_at"], default=None), "no earlier run of it read"


def _window_commits(token: str, repo: str, base: str, head: str, paths: list[str], left) -> tuple[list[dict], str]:
    """The commits between *base* and *head* (``git log base..head``) that touched *paths*, newest
    first, and what could not be read ("" when all of it was)."""
    import requests
    from utils import gh_headers
    if left() <= 0:
        return [], "not read: the evidence time ran out"
    try:
        resp = requests.get(f"https://api.github.com/repos/{repo}/compare/{base}...{head}", headers=gh_headers(token),
                            timeout=max(5, min(60, left())))
    except requests.RequestException as e:
        return [], f"the commits between them could not be read ({type(e).__name__})"
    if resp.status_code != 200:
        return [], f"the commits between them could not be read (HTTP {resp.status_code})"
    data = resp.json()
    window = {c["sha"]: c for c in data.get("commits") or []}
    gaps = [f"only {len(window)} of its {data['total_commits']} commits read"] if (data.get("total_commits") or 0) > len(window) else []
    found: dict[str, dict] = {}
    for path in paths[:6]:
        if left() <= 0:
            gaps.append(f"{Path(path).name} not searched: the evidence time ran out")
            continue
        try:
            r = requests.get(f"https://api.github.com/repos/{repo}/commits", headers=gh_headers(token),
                             params={"sha": head, "path": path, "per_page": 100}, timeout=max(5, min(30, left())))
            ok = r.status_code == 200
        except requests.RequestException:
            ok = False
        if not ok:
            gaps.append(f"{Path(path).name} not searched")
            continue
        for c in r.json():
            if c["sha"] in window:
                found.setdefault(c["sha"], {**window[c["sha"]], "paths": []})["paths"].append(path)
    if len(paths) > 6:
        gaps.append(f"{len(paths) - 6} more files not searched")
    commits = sorted(found.values(), key=lambda c: c["commit"]["committer"]["date"], reverse=True)
    return commits[:EVIDENCE_COMMITS], "; ".join(gaps)


def evidence_context(vs: list[dict], asked: set[str], runs: dict, token: str,
                     paths: dict | None = None, parts: dict | None = None) -> tuple[str, set[str]]:
    """``evidence.md``: what code read from the logs and the runs for each problem the agent is
    asked about, in place of an agent's analysis of every job: the lines of the newest job's log
    of each workflow that show how it failed (``failure_excerpt()``), and of today's first job
    when it failed another way; for a problem of main, its first failing run, the run of its
    workflow on main before it and the commits between the two that touched its test files or
    the files its traceback goes through. Each log is read once, the reads stop after
    ``EVIDENCE_SECS``, and what could not be read says so. Returns the text and the problems none
    of whose logs could be read (not covered unless the agent writes about them)."""
    import time
    import requests
    from job_results import _join, failure_lines
    from ledger import incident_keys
    from utils import gh_headers
    deadline = time.monotonic() + EVIDENCE_SECS

    def left():
        return deadline - time.monotonic()
    problems = [(v, _evidence_jobs(v)) for v in vs if v["id"] in asked and v["today"]]
    wanted: dict[int, list] = {}
    for _, picks in problems:
        for job, facts in picks:
            wanted.setdefault(job["job_id"], [job, set()])[1].add((facts.get("file", ""), facts.get("name", ""), facts.get("context", "")))
    excerpts: dict[tuple, tuple[str, list[str]]] = {}  # the quote, and the files its untrimmed lines go through
    for jid, (job, keys) in wanted.items():  # one download per job, its excerpts cut, the log let go
        ended = job.get("error") or {}
        if why := _no_log(job):  # no log to read: said so, not left unread
            raw = (f"[no log: {why}; it ended {ended.get('kind') or 'failed'}"
                   + (f" in `{ended['steps'][-1]}`" if ended.get("steps") else "") + "]")
        elif left() <= 0:
            raw = "[not read: the evidence time ran out]"
        else:  # no retries: a log that cannot be read now is said so, within the time left
            try:
                resp = requests.get(f"https://api.github.com/repos/{job['repo']}/actions/jobs/{jid}/logs",
                                    headers=gh_headers(token), timeout=max(5, min(120, left())))
                resp.encoding = "utf-8"
                raw = resp.text if resp.status_code == 200 else f"[Failed to fetch logs: HTTP {resp.status_code}]"
            except requests.RequestException as e:
                raw = f"[Failed to fetch logs: {type(e).__name__}]"
        for key in keys:
            if left() <= 0 and not raw.startswith(("[Failed to fetch logs", "[not read", "[no log")):
                raw = "[not read: the evidence time ran out]"
            lines = [] if raw.startswith(("[Failed to fetch logs", "[not read", "[no log")) else failure_lines(_log_part(raw, key[0]), *key)
            excerpts[(jid, *key)] = (raw if raw.startswith(("[Failed to fetch logs", "[not read", "[no log")) else _join(lines)
                                     or "[the log does not show this failure: see the job's log]",
                                     _traceback_files("\n".join(lines)))
    out, unread = [EVIDENCE_HEAD, ""], set()
    for v, picks in problems:
        start = len(out)
        # Unread: a log it has was not read (a job with none of its own is told as such).
        tried = [t for t in (excerpts[(j["job_id"], f.get("file", ""), f.get("name", ""), f.get("context", ""))][0]
                             for j, f in picks) if not t.startswith("[no log")]
        if tried and all(t.startswith(("[Failed to fetch logs", "[not read")) for t in tried):
            unread.add(v["id"])
        out.append(f"## {v['id']} ({v['kind']})")
        quotes, traced = [], []
        for job, facts in picks:
            text, frames = excerpts[(job["job_id"], facts.get("file", ""), facts.get("name", ""), facts.get("context", ""))]
            traced += [f for f in frames if f not in traced]
            test = f"{facts['file']}::{facts['name']}" if facts.get("name") else facts.get("file") or "job-level"
            step = f" · step `{facts['context']}`" if facts.get("context") else ""
            quotes += [f"### {_where(job)} · [`{_cell(job_label(job.get('name', '')), 100)}`]({job['url']}) · `{test}`{step} · "
                       f"{_when(job['completed_at'])} UTC", "```text", text.replace("```", "'''"), "```", ""]
        files = list(dict.fromkeys(traced + sorted(v["files"])))  # the frames nearest an error first
        read = {(j["job_id"], next((k for k, _ in incident_keys(j) if k in v["incident_keys"]), "")):
                excerpts[(j["job_id"], f.get("file", ""), f.get("name", ""), f.get("context", ""))] for j, f in picks}
        if paths is not None and traced and not any(t.startswith(("[Failed to fetch logs", "[not read", "[no log"))
                                                    for t, _ in read.values()):
            for (_, key), (_, frames) in read.items():  # what a fix PR is checked against (link_fixes())
                paths[key] = sorted({*paths.get(key, []), *frames})
        first, before, why = _window(v, runs)
        if first:
            out.append(f"- First failure on main: {_run_link([first['job']], runs)}, tested commit `{(first['commit'] or '')[:12]}` "
                       f"of {first['job']['repo']}")
        if first and before:
            out.append(f"- The run before it on main: [{wf_name(before['workflow'])} {_when(before['created_at'])}]"
                       f"({before.get('url') or ''}) ({before.get('conclusion') or before.get('status')}; "
                       f"{(before.get('jobs') or {}).get('passed', '?')} of {(before.get('jobs') or {}).get('total', '?')} jobs passed), "
                       f"commit `{(before.get('head_sha') or '')[:12]}`")
            if not files:
                out.append("- Commits between them: no file to look up (a job-level failure)")
            elif first.get("commit") and before.get("head_sha"):
                commits, gaps = _window_commits(token, first["job"]["repo"], before["head_sha"], first["commit"], files, left)
                out.append(f"- Commits of {first['job']['repo']} between them that touched its files:"
                           + ("" if commits else " none") + (f" ({gaps})" if gaps else ""))
                out += [f"  - [`{c['sha'][:10]}`]({c['html_url']}) {c['commit']['committer']['date'][:10]} "
                        f"{_cell((c['commit'].get('message') or '').partition(chr(10))[0] or '(no message)', 120)} "
                        f"({', '.join(Path(p).name for p in c['paths'])})" for c in commits]
        else:
            out.append(f"- No commit window: {why}")
        out += [""] + quotes
        if parts is not None:  # each problem's part, for an agent asked about some of them
            parts[v["id"]] = out[start:]
    return "\n".join(out), unread


def status_context(runs: dict, now: datetime) -> str:
    return "\n".join(["| Workflow | Runs | ✅ | ❌ | Trend | Δ |", "|---|---|---|---|---|---|"] + workflow_rows(runs, now, {}))


def run_notes_agent(context: dict[str, str], date: str, snapshot: str, issue: int,
                    work_dir: Path | None = None) -> dict | None:
    """The notes agent's raw JSON, or None when it gave no readable block."""
    import os
    from utils import claude_code_analyze, ensure_sglang_repo
    prompt = ("Task: Daily Summary Notes\n"
              f"Date: {date}\nSnapshot UTC: {snapshot}\nIssue: #{issue}\n"
              + "".join(f"Context: .ci-context/{name}\n" for name in context)
              + "Source: current directory\nGitHub API token: $GH_PAT")
    text = claude_code_analyze(prompt=prompt, work_dir=work_dir or ensure_sglang_repo(), context_files=context,
                               max_turns=int(os.environ.get("AGENT_MAX_TURNS", "200")),
                               timeout_secs=int(os.environ.get("DAILY_SUMMARY_TIMEOUT_SECS", str(NOTES_TIMEOUT_SECS))),
                               output_must_contain="```json daily-notes")
    if text and "\n*Note: agent timed out after " in text:  # a draft from before the kill, not its answer
        raise RuntimeError("the notes agent timed out")
    return parse_notes(text)


def _one_agents(regroups: list[tuple[int, dict]]) -> list[dict]:
    """The regroups whose IDs, linked through each other, are one agent's: two agents' regroups
    that meet in an ID no agent was asked about would move one agent's problem under the other's
    note."""
    parent: dict[str, str] = {}

    def find(x):
        while parent.setdefault(x, x) != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x
    for _, g in regroups:
        for i in g["from"]:
            parent[find(i)] = find(g["into"])
    agents: dict[str, set] = {}
    for k, g in regroups:
        agents.setdefault(find(g["into"]), set()).add(k)
    return [g for k, g in regroups if len(agents[find(g["into"])]) == 1]


def run_notes_batches(contexts: list[dict], date: str, snapshot: str, issue: int) -> list:
    """Each batch's raw notes (``run_notes_agent()``: a dict, None, or the exception it raised),
    the agents run at once: the first in the sglang checkout, each other one in a worktree of its
    own, since an agent's context files sit in its working directory."""
    if len(contexts) == 1:
        try:
            return [run_notes_agent(contexts[0], date, snapshot, issue)]
        except Exception as e:
            return [e]
    import logging
    import subprocess
    import time
    from concurrent.futures import ThreadPoolExecutor
    from utils import create_agent_worktree, ensure_sglang_repo, remove_agent_worktree
    repo = ensure_sglang_repo()
    # Names of this run's own, so a worktree a killed run left registered cannot stop one being
    # made; what earlier runs left (one runner runs one job at a time) is cleared first.
    try:
        from utils import AGENT_WORKSPACE
        for old in AGENT_WORKSPACE.glob(f"{repo.name}-wt-notes-*"):
            remove_agent_worktree(old, repo)
        subprocess.run(["git", "worktree", "prune"], cwd=repo, capture_output=True, timeout=60)
        branches = subprocess.run(["git", "branch", "--list", "wt-notes-*", "--format=%(refname:short)"], cwd=repo,
                                  capture_output=True, text=True, timeout=30).stdout.split()
        if branches:
            subprocess.run(["git", "branch", "-D", *branches], cwd=repo, capture_output=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as e:
        logging.getLogger("ledger-render").warning("clearing earlier notes worktrees: %s", e)
    stamp = int(time.time())

    def one(k):
        wt = None
        try:
            wt = create_agent_worktree(f"notes-{stamp}-{k}", source=repo) if k else repo
            return run_notes_agent(contexts[k], date, snapshot, issue, work_dir=wt)
        except Exception as e:
            return e
        finally:
            if k and wt:
                try:
                    remove_agent_worktree(wt, repo)
                except Exception as e:  # a worktree left behind must not lose the notes
                    logging.getLogger("ledger-render").warning("could not remove %s: %s", wt, e)
    with ThreadPoolExecutor(max_workers=len(contexts)) as pool:
        return list(pool.map(one, range(len(contexts))))


class _PRs:
    """GitHub's PRs, each read once, with one try and a short wait while the publish's ``PR_SECS``
    last (a slow GitHub leaves them unknown, it does not hold the summary). Called with (repo,
    number): "merged", "open", "closed", "missing" (no such PR) or "" (not known); ``pull()`` is the
    PR as GitHub has it ({} when there is none, None when it could not be read) and ``files()`` the
    paths it changes, a renamed file's old one too (None when they could not all be read)."""

    def __init__(self, token: str):
        import time
        self.token, self.pulls, self.changed, self.deadline = token, {}, {}, time.monotonic() + PR_SECS

    def _get(self, url: str, **params):
        import time
        import requests
        from utils import GH_TIMEOUT, gh_headers
        left = self.deadline - time.monotonic()
        if left <= 0:
            return None
        try:
            return requests.get(url, headers=gh_headers(self.token), params=params or None,
                                timeout=(GH_TIMEOUT[0], max(1.0, min(30.0, left))))
        except requests.RequestException:
            return None

    def pull(self, repo: str, number: int) -> dict | None:
        if (repo, number) not in self.pulls:
            resp = self._get(f"https://api.github.com/repos/{repo}/pulls/{number}")
            self.pulls[(repo, number)] = None if resp is None or resp.status_code not in (200, 404) else \
                resp.json() if resp.status_code == 200 else {}
        return self.pulls[(repo, number)]

    def files(self, repo: str, number: int) -> list[str] | None:
        if (repo, number) not in self.changed:
            out = None
            for page in (1, 2, 3):  # past 300 files: not all of them, so not told
                resp = self._get(f"https://api.github.com/repos/{repo}/pulls/{number}/files", per_page=100, page=page)
                if resp is None or resp.status_code != 200:
                    out = None
                    break
                got = resp.json()
                out = (out or []) + [f for x in got for f in (x.get("filename"), x.get("previous_filename")) if f]
                if len(got) < 100:
                    break
            else:
                out = None
            self.changed[(repo, number)] = out
        return self.changed[(repo, number)]

    def __call__(self, repo: str, number: int) -> str:
        pr = self.pull(repo, number)
        return "" if pr is None else "missing" if not pr else "merged" if pr.get("merged_at") else pr.get("state", "")


def pr_state_reader(token: str) -> _PRs:
    """(repo, number) -> "merged", "open", "closed", "missing" (no such PR) or "" (not known),
    with the PR and its files (``_PRs``)."""
    return _PRs(token)


def report_day(token: str, bot_repo: str, now: datetime) -> tuple[str, int | None]:
    """The daily issue a tick belongs to: today's; in the first hours of a UTC day, before the
    monitor opened it, yesterday's (the monitor run that started before midnight is still
    writing that one)."""
    from monitor_ci import find_daily_issue
    date = f"{now:%Y-%m-%d}"
    issue = find_daily_issue(token, bot_repo, date)
    if issue is None and now.hour < 2:
        date = f"{now - timedelta(days=1):%Y-%m-%d}"
        issue = find_daily_issue(token, bot_repo, date)
    return date, issue


def _shadow_issue(token: str, bot_repo: str, date: str) -> int | None:
    from utils import gh_get, gh_headers
    # By title among the newest open issues, not by label: a label that could not be set must
    # not make every tick open another issue.
    resp = gh_get(f"https://api.github.com/repos/{bot_repo}/issues", headers=gh_headers(token),
                  params={"state": "open", "sort": "created", "direction": "desc", "per_page": 100})
    resp.raise_for_status()
    title = SHADOW_TITLE.format(date=date)
    return next((i["number"] for i in resp.json() if i["title"] == title and "pull_request" not in i), None)


def coverage(state: dict, jobs: dict, record: dict, written: set[str], now: datetime,
             runs: dict | None = None) -> tuple[list[str], dict, dict]:
    """What new notes cover, as ``notes_step()`` compares it, as the ledger stood when the agent
    was asked (what came or left since is for the next run): the day and per display ID its jobs
    ("R5:123"); each of today's problems' kind, whose change (one gone from today, a new one turned
    continuing) asks for new day notes; and each one's failures (incident keys) as its notes know
    them, whose change between runs (the ledger split or merged it) asks for its note again. An ID
    the agent wrote about covers the jobs it showed the agent, under any ID (a regrouping brings
    another ID's); another ID, the jobs it was shown under it, while it holds the failures it held
    then (after a split, a regrouping or a move of the ledger it is asked again)."""
    old, shapes, at = record.get("inputs") or [], record.get("shapes") or {}, record.get("at") or f"{now:%Y-%m-%dT%H:%M:%SZ}"
    shown, saw = set(old) - {e for e in old if e.split(":")[0] in set(record.get("unread") or [])}, set(record.get("jobs") or [])
    every = views(state, {j: r for j, r in jobs.items() if (r.get("completed_at") or "") <= at}, _t(at), runs)
    then = [v for v in every if v["kind"] != "quiet"]
    held = {v["id"] for v in then if v["id"] in written or shapes.get(v["id"]) == sorted(v["incident_keys"])}
    # A job that left an ID it did not write about stays in its inputs: asked again (notes_step()).
    left = sorted(e for e in left_ids(shown, job_ids(every)) if e.split(":")[0] not in written)
    return old[:1] + [f"{v['id']}:{r['job_id']}" for v in then for r in v["today"]
                      if (v["id"] in written and r["job_id"] in saw)
                      or (v["id"] not in written and v["id"] in held and f"{v['id']}:{r['job_id']}" in shown)] + left, \
        {**{v["id"]: v["kind"] for v in then}, **{i: k for i, k in (record.get("kinds") or {}).items() if i in {v["id"] for v in then}}}, \
        {v["id"]: sorted(v["incident_keys"]) if v["id"] in held else shapes[v["id"]] for v in then if v["id"] in held or v["id"] in shapes}


def job_ids(vs: list[dict]) -> dict[int, set]:
    """Each job's display IDs in views *vs*."""
    where: dict[int, set] = {}
    for v in vs:
        for r in v["jobs"]:
            where.setdefault(r["job_id"], set()).add(v["id"])
    return where


def left_ids(inputs, where: dict[int, set]) -> set[str]:
    """The notes' *inputs* ("R5:123") whose job now sits under other display IDs only (*where*,
    ``job_ids()``): a split moved it, and the ID's note may be about it."""
    return {e for e in inputs if ":" in e and e.split(":", 1)[1].isdigit()
            and (ids := where.get(int(e.split(":", 1)[1]))) and e.split(":", 1)[0] not in ids}


def judged(v: dict, note: dict, where: dict[int, set]) -> bool:
    """Whether *note* was written on every job of today's problem *v*: its suspect stands on the
    jobs it was judged on, so one with a job the agent did not write about (waiting for its turn,
    or asked and left without a usable note), or whose log was read again since, or written on a
    job that now sits under another ID only (*where*, ``job_ids()``: a split), is held back."""
    return {r["job_id"] for r in v["today"]} <= set(note.get("jobs") or []) \
        and all((r.get("reread_at") or "") <= (note.get("at") or "") for r in v["today"]) \
        and not left_ids({f"{v['id']}:{j}" for j in note.get("jobs") or []}, where)


def notes_step(token: str, bot_repo: str, store, now: datetime, out: Path, mode: str = "shadow",
               analyses: bool = False) -> int:
    """Self-hosted, read-only: ask the notes agent about today's problems when they or their jobs
    changed since its last notes, and write its raw notes to *out* with the problems it saw under
    each display ID, for ``publish_step()`` to check. Writes nothing to GitHub. Whatever fails,
    *out* says so, so the publish step can say the agent did not work (R6). The agent gets the
    evidence code read from the logs (``evidence_context()``); the per-job agents' analyses only
    with *analyses* (a comparison run)."""
    from utils import redact_secrets
    record: dict = {"at": f"{now:%Y-%m-%dT%H:%M:%SZ}"}
    try:
        from daily_cross_workflow_summary import build_workflows_block, collect_workflow_analyses, extract_summary_from_body
        from utils import get_issue
        date, issue = report_day(token, bot_repo, now)
        record["date"] = date
        state, jobs, runs, notes, _ = load_all(store, now)
        vs = views(state, jobs, now, runs)
        today = [v for v in vs if v["kind"] != "quiet"]
        prev = set(notes.get("inputs") or [])
        covered_ids = {e.split(":")[0] for e in prev if ":" in e}
        fails = notes.get("failures") or {}

        def entries(v):
            return {f"{v['id']}:{r['job_id']}" for r in v["today"]}

        def reshaped(v):  # the ledger split or merged it since its notes (a key that only gained its file is none)
            from ledger import unplaced
            return v["id"] in shapes and sorted(map(unplaced, shapes[v["id"]])) != sorted(map(unplaced, v["incident_keys"]))

        def waiting(v):  # since its oldest job the last notes did not cover
            return min((r["completed_at"] for r in v["today"] if f"{v['id']}:{r['job_id']}" not in prev),
                       default=v["today"][0]["completed_at"])
        # Changed: a job the last notes did not cover (asked once, a problem the agent had nothing
        # to say about is not asked again), or failures they did not know.
        shapes = notes.get("shapes") or {}

        def reread(v):  # a parser fix changed what its logs say since the notes
            return any((r.get("reread_at") or "") > (notes.get("notes_at") or "") for r in v["today"])
        # (what the last notes covered, and the jobs each note was written on, which judged() holds its suspect by)
        moved = left_ids(prev | {f"{rid}:{j}" for rid, n in (notes.get("problems") or {}).items() for j in n.get("jobs") or []},
                         job_ids(vs))

        def split_off(v):  # jobs its notes covered now sit under another ID only: its note may be theirs
            return any(e.split(":", 1)[0] == v["id"] for e in moved)
        changed = [v for v in today if not entries(v) <= prev or reshaped(v) or reread(v) or split_off(v)]
        # A new or back-again problem never covered first, then the longest waiting: problems
        # that fail again every tick cannot keep one waiting. The batch of a failed run goes
        # last, so a problem the agent cannot finish does not hold up the others' notes.
        changed.sort(key=lambda v: (v["id"] in (fails.get("ids") or []),
                                    not (v["kind"] in ("new", "back") and v["id"] not in covered_ids), waiting(v)))
        # Halved for each failed run of the day: a batch the agent cannot finish is not asked whole again.
        per_run = max(1, NOTES_PROBLEMS_PER_RUN >> min(fails.get("count", 0) if fails.get("day") == date else 0, 4))
        # More waiting than one agent's share: up to NOTES_PARALLEL agents at once, a batch each.
        batches = [changed[i:i + per_run] for i in range(0, min(len(changed), per_run * NOTES_PARALLEL), per_run)] or [[]]
        asked = [v for b in batches for v in b]
        deferred = {v["id"] for v in changed[len(asked):]}
        reread_jobs = {r["job_id"] for v in today for r in v["today"] if (r.get("reread_at") or "") > (notes.get("notes_at") or "")}

        def covered(left: set) -> list[str]:
            # What the notes will cover: a problem left for the next run (or whose agent failed)
            # keeps only what they covered before, less a job read again since and with a job
            # that left it (so it stays changed until an agent writes about it).
            return [date] + sorted({e for v in today for e in entries(v)
                                    if v["id"] not in left or e in prev and int(e.split(":")[1]) not in reread_jobs}
                                   | {e for e in moved if e.split(":")[0] in left})
        inputs = covered(deferred)
        # The day's status and ask change with a problem gone from today or of another kind.
        if not changed and {v["id"]: v["kind"] for v in today} == notes.get("kinds") and date in prev:
            record["unchanged"] = True
        else:
            if mode == "shadow":  # the shadow issue's body is the summary itself
                number = _shadow_issue(token, bot_repo, date)
                previous = get_issue(token, bot_repo, number).get("body", "") if number else ""
            else:
                previous = extract_summary_from_body(get_issue(token, bot_repo, issue).get("body", "")) if issue else ""
            shared = {"workflow-status.md": status_context(runs, now)}
            if analyses:
                shared["per-workflow-analyses.md"] = build_workflows_block(
                    collect_workflow_analyses(token, bot_repo, issue) if issue else {})
            if previous:
                shared["previous-summary.md"] = previous
            paths, parts = {}, {}
            evidence, unread = evidence_context(vs, {v["id"] for v in asked}, runs, token, paths, parts)
            contexts, shown_ids = [], set()
            for b in batches:  # each agent sees every problem, and is asked about its batch's
                ids = {v["id"] for v in b}
                text, shown = problems_context(vs, notes.get("problems") or {}, runs, ids)
                mine = evidence if len(batches) == 1 else "\n".join([EVIDENCE_HEAD, ""] + [x for i, xs in parts.items() if i in ids for x in xs])
                contexts.append({"problems.md": text, "evidence.md": mine, **shared})
                shown_ids |= shown
            # The failures the notes will know: a problem left for the next run keeps what they knew.
            record.update(inputs=inputs, seen={v["id"]: v["problems"] for v in vs if v["id"] in shown_ids},
                          kinds={v["id"]: v["kind"] for v in today},
                          asked=[v["id"] for v in asked], jobs=sorted({r["job_id"] for v in today for r in v["today"]}),
                          unread=sorted(unread), paths=paths,
                          shapes={**{v["id"]: sorted(v["incident_keys"]) for v in today if v["id"] not in deferred},
                                  **{i: shapes[i] for i in deferred if i in shapes}})
            raws = run_notes_batches(contexts, date, f"{now:%Y-%m-%d %H:%M} UTC", issue or 0)
            merged, failed, errors, regroups = None, set(), [], []
            for k, (b, raw) in enumerate(zip(batches, raws)):
                ids = {v["id"] for v in b}
                # As validate_notes() has it: notes of the wrong shape are an agent failure; so are
                # notes it cannot check (one agent's must not cost the others theirs).
                why = (f"{type(raw).__name__}: {raw}" if isinstance(raw, Exception) else "the notes agent gave no daily-notes block"
                       if raw is None else "" if isinstance(raw, dict) and isinstance(raw.get("problems", {}), dict)
                       and (isinstance(raw.get("problems"), dict) or isinstance(raw.get("day"), dict))
                       else "the notes have neither a problems object nor a day object")
                if not why:
                    try:
                        validate_notes(raw, shown_ids)
                    except Exception as e:
                        why = f"the notes could not be checked: {type(e).__name__}: {e}"
                if why:
                    failed |= ids
                    errors.append((f"batch {k + 1}: " if len(batches) > 1 else "") + redact_secrets(why)[:300])
                elif len(batches) == 1:
                    merged = raw
                else:
                    # The day's notes from the first agent that wrote some; each agent's notes,
                    # regroups and splits for its own batch only (or IDs no agent was asked about):
                    # two agents never write one ID.
                    merged = merged or {"problems": {}, "regroup": [], "split": []}
                    if "day" not in merged and any(validate_notes({"day": raw.get("day")}, set())[0]["day"].values()):
                        merged["day"] = raw["day"]
                    merged["problems"].update({i: n for i, n in (raw.get("problems") or {}).items() if i in ids})
                    others = {v["id"] for v in asked} - ids
                    regroups += [(k, g) for g in raw.get("regroup") or [] if isinstance(g, dict) and isinstance(g.get("into"), str)
                                 and isinstance(g.get("from"), list) and all(isinstance(i, str) and i not in others
                                                                            for i in [g["into"], *g["from"]])]
                    merged["split"] += [g for g in raw.get("split") or [] if isinstance(g, dict)
                                        and isinstance(g.get("from"), str) and g["from"] not in others]
            if merged is not None and len(batches) > 1:
                merged["regroup"] = _one_agents(regroups)
            record["raw"] = merged
            if errors:
                record["error"] = redact_secrets((f"{len(errors)} of {len(batches)} agents failed: " if len(batches) > 1 else "")
                                                 + "; ".join(errors))[:1000]
                record["failed"] = sorted(failed)
                record["inputs"] = covered(deferred | failed)
                record["shapes"] = {**{v["id"]: sorted(v["incident_keys"]) for v in today if v["id"] not in deferred | failed},
                                    **{i: shapes[i] for i in deferred | failed if i in shapes}}
    except Exception as e:
        record["error"] = redact_secrets(f"{type(e).__name__}: {e}")[:1000]
    out.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8", errors="replace")
    return 1 if record.get("error") else 0


class _ReadOnly:
    """A store that reads through and keeps writes in memory: ``--mode print`` changes nothing."""

    def __init__(self, store):
        self.store, self.written = store, {}

    def get(self, path):
        return (self.written[path], None) if path in self.written else self.store.get(path)

    def put(self, path, data, version, message):
        self.written[path] = data
        return ""


def publish_step(token: str, bot_repo: str, store, now: datetime, notes_file: Path | None, mode: str,
                 write_token: str, analyses: bool = True) -> tuple[str, list[str], str]:
    # notes_file None: the agent was not asked (use_agent false); the notes it wrote before stand.
    """GitHub-hosted, code only: check the agent's notes, keep them and any regrouping on the
    ledger branch, render the summary and publish it (the shadow issue, or the daily issue's
    summary; ``print`` writes nothing). Returns (body, the notes dropped and why, the agent's
    error or ""). Without *analyses* (``JOB_ANALYSES=off``) the daily issue's comments are not read:
    the failed jobs the ledger has not read come from its own runs."""
    import ledger
    if mode == "print":
        store = _ReadOnly(store)
    state, jobs, runs, notes, notes_version = load_all(store, now)
    if notes_file is None:
        record = {"unchanged": True}
    elif notes_file.exists():
        record = json.loads(notes_file.read_text(encoding="utf-8"))
    else:
        record = {"error": "the notes step left no notes"}
    if record.get("at") and record["at"] <= (notes.get("notes_at") or ""):
        # A re-run of a publish whose notes are kept already, or older than those kept (whose
        # day is today's): it only publishes.
        same = record["at"] == notes["notes_at"]  # some agents failed and the others' notes were kept: still said
        record = {"unchanged": True, "at": record["at"], **({"date": record.get("date")} if same else {}),
                  **({"error": record["error"], "partial": True} if same and record.get("error") else {})}
    date, issue = report_day(token, bot_repo, now)
    # The notes are of the day the tick started in, when the publish follows them; a re-run hours
    # later publishes today's facts, into today's issue.
    if record.get("date") and record["date"] != date and now - _t(record.get("at") or f"{now:%Y-%m-%dT%H:%M:%SZ}") < timedelta(hours=2):
        from monitor_ci import find_daily_issue
        date, issue = record["date"], find_daily_issue(token, bot_repo, record["date"])
    dropped, error = [], _text(record.get("error", ""), 600)
    new, done = None, []
    if record.get("raw") is not None:
        try:  # notes that cannot be used: the facts still go out, under a notice
            raw, dropped, allowed = rekey(record["raw"], record.get("seen") or {}, state)
            new, more = validate_notes(raw, allowed)
            dropped += more
            if not new.pop("usable"):
                error, new = _text("the notes could not be used: " + "; ".join(more), 600), None
        except Exception as e:
            error, new = _text(f"the notes could not be used: {type(e).__name__}: {e}", 600), None
    fails = notes.get("failures") or {}
    if error and "asked" in record and record["at"] > (fails.get("at") or ""):
        # A run where the agent was asked and failed, counted once (a re-run of its publish, or of
        # an older one, is not another), before publishing: the day's next runs ask fewer
        # problems, and this batch last. A failed write only loses the count: the facts still go out.
        day = record.get("date") or date
        counted = {**notes, "failures": {"day": day, "count": (fails.get("count", 0) if fails.get("day") == day else 0) + 1,
                                         "at": record["at"], "ids": record.get("failed") or record["asked"]}}
        notes = counted  # also kept by the notes' own write below, when this one fails
        try:
            notes_version = store.put("notes.json", counted, notes_version, "ledger: summary notes failed") or None
        except Exception as e:
            print(f"could not keep the failed run in notes.json: {type(e).__name__}: {e}")
    if new is not None:
        # A failed write fails the job (and the next tick redoes it): never a summary with IDs
        # the ledger does not hold.
        done, skipped = apply_split(state, new["split"])
        regrouped, refused = apply_regroup(state, new["regroup"])
        done += regrouped
        dropped += skipped + refused
        if done:
            ledger._save(store, state, "ledger: regroup " + "; ".join(done)[:500])
    vs = views(state, jobs, now, runs)
    shown = {v["id"] for v in vs}
    prs = pr_state_reader(token)
    if new is not None:
        inputs, kinds, shapes = coverage(state, jobs, record, set(new["problems"]), now, runs)
        merged = merge_notes(notes, new, _t(record["at"]) if record.get("at") else now, shown)  # when the agent read
        link_fixes(merged["problems"], new["problems"], vs, record.get("paths") or {}, prs)
        for rid in new["problems"]:  # the jobs the note was written on, which its suspect stands on
            if rid in merged["problems"]:
                merged["problems"][rid]["jobs"] = [int(e.split(":")[1]) for e in inputs[1:] if e.split(":")[0] == rid]
        notes = {**merged, "inputs": inputs, "kinds": kinds, "shapes": shapes,
                 # The count just written stays; a batch whose agent failed goes last.
                 "notes_at": record.get("at"), "failures": {**(notes.get("failures") or {}), "ids": record.get("failed") or []},
                 "changes": ((notes.get("changes") or []) + [{"at": f"{now:%Y-%m-%dT%H:%M:%SZ}", "done": d} for d in done])[-200:]}
        store.put("notes.json", notes, notes_version, "ledger: summary notes")
    else:
        notes = {**notes, "problems": {rid: n for rid, n in (notes.get("problems") or {}).items() if rid in shown}}
    analysed, unread = None, None  # no daily issue: nothing to compare with
    if not analyses:
        unread = unread_jobs(runs, now)
    elif issue:
        from daily_cross_workflow_summary import collect_workflow_analyses
        analysed = {ja["job_id"] for jas in collect_workflow_analyses(token, bot_repo, issue).values() for ja in jas}
    notice = ""
    if error:
        from utils import agent_failure_notice
        notice = agent_failure_notice("the summary agent's notes", error) + (
            "\n> The problems its failed agents were asked about keep the notes of their last good run."
            if new is not None or record.get("partial") else "\n> The titles, hypotheses and asks below are from its last good run.")
    body, _, _ = render(state, jobs, runs, notes, now, date, prs, analysed, notice, unread)
    if mode == "shadow":
        publish_shadow(write_token, bot_repo, date, body)
    elif mode == "ledger":
        if not issue:
            raise RuntimeError(f"no daily issue for {date} to write the summary into")
        from daily_cross_workflow_summary import publish_summary
        publish_summary(write_token, bot_repo, issue, body, date)
        # What it showed, for the workflow reports the monitor renders from the ledger with the
        # per-job analyses off (ledger_reports.py). A failed write leaves the last run's there.
        try:
            _, version = store.get(REPORTS_FILE)
            store.put(REPORTS_FILE, report_views(vs, notes, prs, now, error), version, "ledger: workflow reports")
        except Exception as e:
            print(f"could not keep {REPORTS_FILE}: {type(e).__name__}: {e}")
    return body, dropped, error


def report_views(vs: list[dict], notes: dict, pr_state, now: datetime, error: str = "") -> dict:
    """``REPORTS_FILE``: for each of today's problems (*vs*) what the summary shows for it, from the
    same notes and PR states (a suspect only where ``judged()`` lets the summary show it), when its
    note was written, with its jobs and incident keys, which tell each failure of a job its problem
    (``ledger_reports.py``); and the notes agent's *error* when it did not work, as the summary says."""
    pnotes, where, problems = notes.get("problems") or {}, job_ids(vs), {}
    for v in vs:
        if v["kind"] == "quiet":
            continue
        note = pnotes.get(v["id"]) or {}
        hyp = note.get("hypothesis") or {}
        problems[v["id"]] = {
            "title": _title(v, note), "kind": v["kind"],
            "status": _status(v, now) + (f". {note['status']}" if note.get("status") else ""),
            "hypothesis": {k: hyp.get(k) or "" for k in ("confidence", "text", "disconfirming")} if hyp else None,
            "suspect": note["suspect"] if isinstance(note.get("suspect"), dict) and judged(v, note, where) else None,
            "fix": fix_line(v, note, pr_state),
            "triage": note.get("triage") or "", "noted_at": note.get("at") or "",
            "jobs": sorted({r["job_id"] for r in v["today"]}),
            "keys": sorted(v["incident_keys"]),
        }
    return {"version": 1, "at": f"{now:%Y-%m-%dT%H:%M:%SZ}", "problems": problems, "notice": error}


def publish_shadow(token: str, bot_repo: str, date: str, body: str) -> int:
    """Write the summary as the body of the day's shadow issue. The issue is created with a short
    body first: GitHub refuses a new issue's long body (422), but takes it in an edit."""
    from utils import create_github_issue, update_issue_body
    number = _shadow_issue(token, bot_repo, date)
    if number is None:
        number = create_github_issue(token, SHADOW_TITLE.format(date=date), "The summary from the CI ledger follows.",
                                     labels=[SHADOW_LABEL], repo=bot_repo)["number"]
    update_issue_body(token, bot_repo, number, body)
    return number


def main() -> int:
    import argparse
    import logging
    import os
    import ledger
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    log = logging.getLogger("ledger-render")
    ap = argparse.ArgumentParser(description="The daily summary from the CI ledger.")
    ap.add_argument("step", choices=("notes", "publish"),
                    help="notes: run the notes agent (self-hosted, read-only); publish: check the notes, render and write")
    ap.add_argument("--notes-file", default="ledger-notes.json", help="the notes step's output, the publish step's input")
    ap.add_argument("--mode", type=str.lower, choices=("shadow", "ledger", "print"),
                    default=(os.environ.get("DAILY_SUMMARY_SOURCE") or "shadow").lower(),
                    help="publish to the shadow issue, to the daily issue's summary, or print it")
    ap.add_argument("--local", help="keep the ledger in this directory")
    ap.add_argument("--no-notes", action="store_true", help="publish: the agent was not asked; keep its earlier notes")
    ap.add_argument("--no-analysis", action="store_true",
                    help="publish: the per-job analyses are off (JOB_ANALYSES=off): the jobs the ledger has not read "
                         "come from its own runs, not from the daily issue's analyses")
    args = ap.parse_args()
    token = os.environ["GH_PAT"]
    bot_repo = os.environ.get("BOT_REPO", "bingxche/sglang-ci-bot")
    now = datetime.now(timezone.utc)
    if args.local:
        store = ledger.LocalStore(args.local)
    elif args.step == "notes":
        store = ledger.GitHubStore(token, bot_repo)  # read only: this step never writes
    else:
        store = ledger.GitHubStore(os.environ.get("LEDGER_TOKEN") or token, bot_repo)
    if args.step == "notes":
        return notes_step(token, bot_repo, store, now, Path(args.notes_file), args.mode)
    body, dropped, error = publish_step(token, bot_repo, store, now, None if args.no_notes else Path(args.notes_file),
                                        args.mode, os.environ.get("LEDGER_TOKEN") or token, analyses=not args.no_analysis)
    for d in dropped:
        log.warning("note dropped: %s", d)
    if args.mode == "print":
        print(body)
    if error:  # published with the facts; the job still fails (R6)
        log.error("the notes agent failed: %s", error)
        return 1
    return 0


if __name__ == "__main__":
    import sys
    sys.exit(main())
