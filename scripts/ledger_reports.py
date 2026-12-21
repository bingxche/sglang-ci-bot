"""Each workflow's report in the daily issue, rendered by code from the CI ledger when the per-job
analyses are off (``JOB_ANALYSES=off``): no agent runs for it.

The summary's publish step keeps in ``REPORTS_FILE``, on the ledger branch, what the summary showed
for each of today's problems (``ledger_render.report_views()``): its title, status, top hypothesis,
suspect, In-flight fix and triage, its jobs and incident keys. The CI monitor's job for each
workflow (``monitor_ci.run_oneshot()``; not those in ``monitor_ci.AGENT_REPORTS``) renders from it
and the ledger's job records a block per failed job, in the layout the per-job agent wrote
(``Reports.analysis()``), and the workflow's summary table (``Reports.summary()``). What reads those
reports reads them as before: the Failure Trackers' Detail links (``#job-<id>``), the bot's own
readers, and the AMD CI dashboard's per-job causes, fixes and failed tests. The monitor job runs
before its run's ledger tick, so it shows the ledger as of the run before.
"""

from datetime import datetime, timedelta

import ledger_render as lr
from monitor_ci import LEDGER_MARKER

TESTS_MAX = 40
SUMMARY_MAX_CHARS = 16000  # part 1 of a report also holds its header and job table: GitHub takes 65,536
_KINDS = {"new": 0, "back": 1, "continuing": 2}  # as the summary orders its problems


def _kind(problem: dict) -> str:
    return {"new": "New today", "back": "Back again", "continuing": "Continuing"}.get(problem.get("kind"), "Failing")


def _log(text: str, limit: int) -> str:
    """Text a log wrote, as inline code: no tag that a reader scanning the raw comment would take
    for one of its own (``<details data-job-id=…>``)."""
    return lr._code(str(text or "").replace("<", "‹"), limit)


def _short(text: str, limit: int) -> str:
    """Agent or summary text for a table cell: cut at a word and never inside a link."""
    return lr._text(text, limit).replace("|", "\\|")


def _suspect(rid: str, problem: dict, many: bool) -> str:
    """The suspect as the dashboard reads a cause: its own confidence first, then a PR link paired
    with its commit."""
    s = problem.get("suspect") or {}
    repo, pr, sha = s.get("repo") or lr.REPO, s.get("pr") or s.get("number"), s.get("sha") or ""
    if not pr:
        return ""
    commit = f" / [`{sha[:10]}`](https://github.com/{repo}/commit/{sha})" if sha else ""
    return (f"- `[{s.get('confidence') or 'SPECULATION'}]` Suspected cause{f' of {rid}' if many else ''}: "
            f"[#{pr}](https://github.com/{repo}/pull/{pr}){commit}.")


def _hypothesis(rid: str, problem: dict, many: bool) -> str:
    hyp = problem.get("hypothesis") or {}
    if not hyp:
        return f"- {rid + ': ' if many else ''}None yet: the summary's notes have not covered this problem."
    line = f"- `[{hyp.get('confidence') or 'SPECULATION'}]` {rid + ': ' if many else ''}{(hyp.get('text') or '').rstrip()}"
    return line + (f" **Disconfirming**: {hyp['disconfirming']}" if hyp.get("disconfirming") else "")


class Reports:
    """``REPORTS_FILE`` and the ledger's job records, as each workflow's monitor job reads them."""

    def __init__(self, data: dict, jobs: dict[int, dict], now: datetime):
        self.problems = data.get("problems") or {}
        self.notice = data.get("notice") or ""  # the summary's notes agent did not work in its last run
        self.jobs, self.now = jobs, now
        # A job can fail tests of several problems: each failure goes by its incident key.
        self.by_key = {k: rid for rid, p in self.problems.items() for k in p.get("keys") or []}

    def records(self, workflow: str) -> list[dict]:
        """The workflow's failed jobs the ledger read that ended in the summary's window, but a job
        that fails by design (``ledger.NOT_FAILURES``: sgl-amd-mono's PR test ``gate`` without
        ``run-ci``), which the ledger does not count as a failure."""
        from ledger import NOT_FAILURES
        since = self.now - timedelta(hours=lr.WINDOW_HOURS)
        return sorted((r for r in self.jobs.values() if r.get("workflow") == workflow
                       and r.get("name") not in NOT_FAILURES.get(workflow, ())
                       and r.get("completed_at") and lr._t(r["completed_at"]) >= since),
                      key=lambda r: (r["completed_at"], r["job_id"]))

    def _order(self, rid: str) -> tuple:
        return _KINDS.get((self.problems.get(rid) or {}).get("kind"), 3), lr._rid_number(rid) if rid else 0

    def tests(self, rec: dict) -> list[dict]:
        """A job's failures as the ledger keys them, a test's parameters together, each with the
        problem its incident keys belong to ("" when the summary has not placed it)."""
        from ledger import incident_keys
        rows: dict[tuple, dict] = {}
        for key, f in incident_keys(rec):
            level = not (f["file"] or f["name"])
            err = " · ".join(x for x in (f.get("job_level"), f["error"]) if x) if level else f["error"]
            name = f["name"].split("[")[0]
            row = rows.setdefault((f["file"], name, err), {"file": f["file"], "name": name, "error": err, "cases": 0, "rids": set()})
            row["cases"] += 1
            if self.by_key.get(key):
                row["rids"].add(self.by_key[key])
        for row in rows.values():
            row["rid"] = min(row.pop("rids"), key=self._order, default="")
        return sorted(rows.values(), key=lambda t: (t["rid"] == "", self._order(t["rid"]), t["file"], t["name"]))

    def analysis(self, rec: dict) -> dict:
        """The job's block, as ``monitor_ci._render_per_job_block()`` renders a per-job analysis: a
        section of each kind for each problem its failures belong to, the most urgent first."""
        from utils import is_miles_workflow
        repo = rec.get("repo") or lr.REPO
        commit = rec.get("commit") or rec.get("head_sha") or ""
        # A Miles workflow of sglang tests the image's code: its checkout is the workflow's own.
        label = "workflow checkout (the tested code is the image's)" if repo == lr.REPO and is_miles_workflow(
            rec.get("workflow") or "") else "sglang" if repo == lr.REPO else repo
        lines = ["### Commit Info",
                 f"- **{label}**: " + (f"[`{commit[:10]}`](https://github.com/{repo}/commit/{commit})" if commit
                                       else "not in the log") + (f" · image `{rec['image']}`" if rec.get("image") else ""),
                 "", "### Failed Tests", "| Test File | Test Function | Error | Log |", "|---|---|---|---|"]
        tests = self.tests(rec)
        for t in tests[:TESTS_MAX]:
            name = _log(t["name"], 100) + (f" ({t['cases']} cases)" if t["cases"] > 1 else "") if t["name"] else "—"
            lines.append(f"| {_log(t['file'], 120) if t['file'] else '—'} | {name} "
                         f"| {_log(t['error'], 200) if t['error'] else '—'} | [Log]({rec['url']}) |")
        why = ("it only lists other jobs' failures" if rec.get("aggregator") else
               "a newer push to its PR, or the PR's close, cancelled it before it failed anything"
               if rec.get("superseded") else "the ledger keeps no failure of it")
        if not tests:
            lines.append(f"| — | — | {why} | [Log]({rec['url']}) |")
        if len(tests) > TESTS_MAX:
            lines += ["", f"*… and {len(tests) - TESTS_MAX} more failing tests: the job's log has them.*"]
        rids = list(dict.fromkeys(t["rid"] for t in tests if t["rid"]))
        many = len(rids) > 1
        lines += ["", "### Failure Cluster"]
        lines += [f"{rid} — {self.problems[rid].get('title') or ''}" for rid in rids] or [
            "Not in a problem of the daily summary: " + (
                f"{why}." if not tests else "the ledger read it after the summary's last run; the next run places it.")]
        if rids:
            lines += ["", "### Regression Status"]
            lines += [f"**{_kind(self.problems[rid])}**{f' ({rid})' if many else ''}: {self.problems[rid].get('status') or ''}"
                      for rid in rids]
            lines += ["", "### Hypothesised Causes (with confidence, with disconfirming evidence)"]
            lines += [x for rid in rids if (x := _suspect(rid, self.problems[rid], many))]
            lines += [_hypothesis(rid, self.problems[rid], many) for rid in rids]
            lines += ["", "### In-flight Fix Check"]
            lines += [f"- In-flight fix: {self.problems[rid].get('fix') or '❌ none found'}{f' — {rid}' if many else ''}"
                      for rid in rids]
            triage = [(rid, self.problems[rid]["triage"]) for rid in rids if self.problems[rid].get("triage")]
            if triage:
                lines += ["", "### Suggested Triage Steps"] + [f"{rid + ': ' if many else ''}{t}" for rid, t in triage]
        if rids and self.notice:
            lines += ["", f"> ⚠️ The daily summary's notes agent did not work in its last run ({self.notice}): "
                          "the notes above are from its last good run."]
        noted = [f"{rid} (written {lr._when(self.problems[rid]['noted_at'])})" if self.problems[rid].get("noted_at") else rid
                 for rid in rids]
        lines += ["", f"*From the CI ledger (the job's log, read by code) and the daily summary's notes"
                      f"{' for ' + ', '.join(noted) if noted else ''}: no per-job agent ran.*", LEDGER_MARKER]
        return {
            "job_id": int(rec["job_id"]), "job_name": rec.get("name") or "",
            "run_url": f"https://github.com/{repo}/actions/runs/{rec['run_id']}",
            "failed_steps": list((rec.get("ended") or {}).get("steps") or []),
            "started_at": rec.get("started_at") or None, "head_sha": rec.get("head_sha") or commit,
            "analysis": "\n".join(lines),
        }

    def summary(self, recs: list[dict]) -> str:
        """The workflow's Summary: its counts, and a table of its failures by problem, test and error,
        with the jobs that failed that way, within ``SUMMARY_MAX_CHARS``."""
        rows: dict[tuple, dict] = {}
        failures, idle = 0, [r for r in recs if not self.tests(r)]
        for r in recs:
            for t in self.tests(r):
                failures += 1
                row = rows.setdefault((t["rid"], t["file"], t["name"], t["error"]), {"rid": t["rid"], "test": t, "jobs": []})
                row["jobs"].append(r)
        ids = {row["rid"] for row in rows.values() if row["rid"]}
        new = sum(1 for rid in ids if self.problems[rid].get("kind") == "new")
        jobs = len(recs) - len(idle)
        lines = [f"**Counts**: in the last {lr.WINDOW_HOURS} hours, {failures} failure{'s' * (failures != 1)} "
                 f"({jobs} failed job{'s' * (jobs != 1)}) · {len(ids)} problem{'s' * (len(ids) != 1)} · {new} new today",
                 "", "| # | Cluster | Job | ROCm | Test File | Test Function | Status | Hypothesis (confidence) |",
                 "|---|---|---|---|---|---|---|---|"]
        ordered = sorted(rows.values(), key=lambda x: (x["rid"] == "", self._order(x["rid"]), x["test"]["file"], x["test"]["name"]))
        size, shown = sum(len(x) + 1 for x in lines), 0
        for n, row in enumerate(ordered, 1):
            p, t = self.problems.get(row["rid"]) or {}, row["test"]
            hyp = p.get("hypothesis") or {}
            jobs = "<br>".join(f"[`{lr._cell(lr.job_label(j.get('name', '')), 80).replace('`', '')}`]({j['url']})"
                               for j in row["jobs"][:3]) + (f" (+{len(row['jobs']) - 3})" if len(row["jobs"]) > 3 else "")
            rocm = ", ".join(sorted({x for j in row["jobs"] if (x := lr.parse_job_name(j.get("name", "")).rocm)})) or "—"
            cells = [str(n), f"{row['rid']} — {_short(p.get('title') or '', 80)}" if row["rid"] else "not in a problem yet",
                     jobs, rocm, _log(t["file"], 80) if t["file"] else "—", _log(t["name"], 80) if t["name"] else "—",
                     _short(f"{_kind(p)}: {p.get('status') or ''}", 120) if row["rid"] else "—",
                     (f"`[{hyp.get('confidence') or 'SPECULATION'}]` " + _short(hyp.get("text") or "", 200)) if hyp else "—"]
            line = "| " + " | ".join(cells) + " |"
            if size + len(line) + 1 > SUMMARY_MAX_CHARS:
                break
            lines.append(line)
            size, shown = size + len(line) + 1, n
        if shown < len(ordered):
            lines.append(f"\n… {len(ordered) - shown} more rows: every job's block below has its failures.")
        if idle:
            lines.append(f"\n{len(idle)} more failed job{'s' * (len(idle) != 1)} with no failure of {'their' if len(idle) != 1 else 'its'} "
                         "own (one that lists other jobs' failures, or one a newer push to its PR cancelled): "
                         "the blocks below say which.")
        return "\n".join(lines)

    def for_workflow(self, workflow: str) -> tuple[list[dict], str]:
        """(a block per failed job of the window, the Summary), or ([], "") with none."""
        recs = self.records(workflow)
        return ([self.analysis(r) for r in recs], self.summary(recs)) if recs else ([], "")


def load(token: str, bot_repo: str, now: datetime) -> Reports:
    """``REPORTS_FILE`` and the job records of the summary's window, from the ledger branch."""
    import ledger
    store = ledger.GitHubStore(token, bot_repo)
    data, _ = store.get(lr.REPORTS_FILE)
    recs = ledger.load_jobs(store, now, days=2)
    return Reports(data or {}, {int(r["job_id"]): r for r in recs}, now)
