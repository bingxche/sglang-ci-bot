"""Which problems of the daily report ci-autofix tries, and when.

``build_plan()`` runs the checks (scheduled failure on main, fails for sure,
not infrastructure, a dispatch recipe, no fix PR but a stalled one) and returns what an attempt
needs; ``plan_hour()`` starts at most ``AUTOFIX_MAX_PER_HOUR`` problems per
hour and queues the rest."""

import itertools
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from autofix_ci import (
    GPU_MEMORY,
    Recipe,
    classify_infra,
    crusoe_recipe_for,
    dispatch_inputs,
    fails_for_sure,
    failure_window,
    find_outcome,
    is_perf,
    job_family,
    job_label,
    log_value,
    ran_first,
    recipe_for,
    rerun_recipe,
    run_history,
    same_file,
    same_job,
)
from autofix_config import (
    AGGREGATOR_JOBS,
    AUTOFIX_WORKFLOWS,
    BRANCH_PREFIX,
    CHEAPEST_TARGETS,
    FIX_PR_STALE_HOURS,
    HISTORY_RUNS,
    HISTORY_SCAN,
    NOT_FIXED,
    SPUR_GPU,
)
from autofix_github import GitHub, for_repo
from autofix_pr import PR_MARKER, TEST_PATH_RE, pr_data
from daily_cross_workflow_summary import (
    LEDGER_SUMMARY_MARKER,
    _cluster_ids,
    collect_workflow_analyses,
    extract_summary_from_body,
    parse_job_cluster_comment,
    parse_suspect_prs_comment,
)
from failure_tracker import deterministic_rows
from utils import REPO, get_issue, workflow_repo


def take_for_this_hour(
    eligible: list[dict], entered: list[dict], now: datetime, cap: int,
) -> tuple[list[dict], list[dict]]:
    """Split *eligible* plans into those that start now and those that wait.

    Plans are ranked by failed jobs (most first), then by how long they have
    failed (oldest first). *entered* holds ``{"id", "at"}`` for every problem
    that started; those of the last hour use up the cap.
    """
    hour_ago = now - timedelta(hours=1)
    used = sum(1 for e in entered if datetime.fromisoformat(e["at"]) > hour_ago)
    ranked = sorted(eligible, key=lambda p: (-p["failed_jobs"], p.get("failing_since") or "9999"))
    room = max(0, cap - used)
    return ranked[:room], ranked[room:]


_HEADING_ID_RE = re.compile(r"<!--\s*(R\d+(?:\s*·\s*R\d+)*)\s*-->")
# `✅ [#50036](…/sgl-project/sglang/pull/50036)`, or `✅ [sgl-project/sgl-amd-mono#223](…)` for another repo.
_FIX_LINK_RE = re.compile(r"\*\*In-flight fix\*\*:\s*✅\s*\[(?:([\w.-]+/[\w.-]+))?#(\d+)\](?:\(([^)\s]*)\))?")
# The same in the last cell of a problem's own table row ("Continuing from earlier days").
_ROW_FIX_RE = re.compile(r"\|\s*✅\s*\[(?:([\w.-]+/[\w.-]+))?#(\d+)\](?:\(([^)\s]*)\))?[^|]*\|$")


def problem_sections(summary: str) -> dict[str, dict]:
    """Per problem ID: its plain-language name and whether the report shows a fix: ``fix_ref``
    is the report's fix PR as ``(repo, number)``; ``fix_pr`` holds it when it is an sglang PR."""
    out: dict[str, dict] = {}
    current: list[str] = []
    # Hidden `<!-- R386 -->` IDs; reports before 2026-11-06 wrote them as visible text. A report
    # with hidden IDs is never read for visible ones: there `R1` can be a model name.
    hidden = _HEADING_ID_RE.search(summary) is not None
    for line in summary.splitlines():
        s = line.strip()
        if not s.startswith(("### ", "|")):
            ids = []
        elif hidden:
            m = _HEADING_ID_RE.search(s)
            ids = re.findall(r"R\d+", m.group(1)) if m else []
        else:
            ids = _cluster_ids(s)
        if s.startswith("### ") or ids:
            text = _HEADING_ID_RE.sub("", s.lstrip("#").strip()).strip()
            cells = [c.strip() for c in re.split(r" — | \| ", text.strip("| "))]
            name = next((c for c in cells if c and not re.fullmatch(r"(?:R\d+[\s·,]*)+", c)), "")
            name = re.sub(r"^(?:🆕|↩️)\s*", "", re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", name)).strip()
            fix = re.search(r"✅ fix (?:open|merged)", s) is not None
            if s.startswith("### "):
                current = ids
            # A heading naming several problems names the group; their rows name each one.
            own_name = len(ids) == 1
            for pid in ids:
                entry = out.setdefault(pid, {"name": pid, "fix": False, "fix_pr": None, "named": False, "text": []})
                if own_name and name and not entry["named"]:
                    entry.update(name=name, named=True)
                entry["fix"] = entry["fix"] or (fix and own_name)
                if own_name or not s.startswith("### "):
                    entry["text"].append(s)
            m = _ROW_FIX_RE.search(s) if own_name and s.startswith("|") else None
            if m:
                _set_fix_ref(out[ids[0]], m)
            continue
        if s.startswith("## "):
            current = []
        elif len(current) == 1:
            out[current[0]]["text"].append(s)
        m = _FIX_LINK_RE.search(s)
        if m and len(current) == 1:
            _set_fix_ref(out.setdefault(current[0], {"name": current[0], "fix": False, "fix_pr": None,
                                                     "named": False, "text": []}), m)
    return out


def _set_fix_ref(entry: dict, m: re.Match) -> None:
    # A link that is no PR's names no repo ("").
    url = re.search(r"github\.com/([\w.-]+/[\w.-]+)/pull/", m.group(3) or "")
    repo = url.group(1) if url else "" if m.group(3) else m.group(1) or REPO
    entry["fix_ref"] = (repo, int(m.group(2)))
    # A fix in another repo (AITER, Miles) is a fix, but its number is not an sglang PR.
    if repo != REPO:
        entry["elsewhere"] = True
    else:
        entry["fix_pr"] = int(m.group(2))


@dataclass
class Problem:
    id: str
    name: str
    jobs: list[dict]                 # per-job analyses, with "workflow"
    suspect: dict | None = None
    fix_pr: int | None = None        # the report's fix PR, in fix_repo
    report_fix: bool = False
    fix_elsewhere: bool = False      # the report's fix is a PR in another repo (AITER, Miles, SGLang)
    fix_repo: str | None = None      # the repo of fix_pr; build_plan() compares it with the dispatch's
    # The failing tests that are this problem's (``own_tests()``); a job's other failures are not.
    tests: list[tuple[str, str]] = field(default_factory=list)


def problem_repo(jobs: list[dict]) -> str:
    """The repo a fix goes to: that of the jobs in an autofix workflow (sgl-amd-mono's nightly), else sglang."""
    return next((workflow_repo(j["workflow"])[0] for j in jobs if j["workflow"] in AUTOFIX_WORKFLOWS), REPO)


def load_problems(token: str, bot_repo: str, issue_num: int) -> list[Problem]:
    issue = get_issue(token, bot_repo, issue_num)
    summary = extract_summary_from_body(issue.get("body", "")) or ""
    if LEDGER_SUMMARY_MARKER in summary:
        # Read from the ledger, which needs no analysis; an earlier day's report (a smoke test)
        # as of the end of its day.
        day = re.search(r"\d{4}-\d{2}-\d{2}$", issue.get("title") or "")
        end = datetime.fromisoformat(f"{day.group(0)}T23:59:59+00:00") if day else None
        now = datetime.now(timezone.utc)
        return load_ledger_problems(token, bot_repo, min(now, end) if end else None, past=bool(end) and end < now)
    job_info = {}
    for wf, jas in collect_workflow_analyses(token, bot_repo, issue_num).items():
        for ja in jas:
            job_info[ja["job_id"]] = {**ja, "workflow": wf}
    clusters = parse_job_cluster_comment(summary) or {}
    suspects = {s["cluster"]: s for s in parse_suspect_prs_comment(summary)}
    sections = problem_sections(summary)
    problems = []
    membership = Counter(j for job_ids in clusters.values() for j in job_ids)
    for pid, job_ids in clusters.items():
        jobs = [job_info[j] for j in job_ids if j in job_info]
        if not jobs:
            continue
        section = sections.get(pid, {})
        suspect = suspects.get(pid)
        repo = problem_repo(jobs)
        # The suspect block's fix PR is in the suspect PR's repo; the report's, in its link's.
        fixes = [(suspect.get("repo"), suspect["fix_pr"])] if (suspect or {}).get("fix_pr") else []
        fixes += [tuple(section["fix_ref"])] if section.get("fix_ref") else []
        problems.append(Problem(
            pid, section.get("name") or pid, jobs, suspect,
            fix_pr=next((n for r, n in fixes if r == repo), None), fix_repo=repo,
            report_fix=section.get("fix", False),
            fix_elsewhere=any(r != repo for r, _ in fixes),
            tests=own_tests(jobs, "\n".join(section.get("text") or []),
                            exclusive=all(membership[j["job_id"]] == 1 for j in jobs)),
        ))
    claim_unnamed_tests(problems, [p for p in problems if not p.tests and ".py" not in "\n".join(
        sections.get(p.id, {}).get("text") or [])])
    return problems


def load_ledger_problems(token: str, bot_repo: str, now: datetime | None = None, store=None,
                         past: bool = False) -> list[Problem]:
    """The problems of a summary rendered from the CI ledger (``ledger_render.py``), read from the
    ledger instead of the text: each display ID's ledger problems with a job in the 24 h before
    *now* (the report's day), whether or not an agent analysed it (``ledger.job_info()``
    describes the job). Each job brings the tests the ledger read
    from its own log for this problem (``ledger_tests``, by function as the analyses name them,
    which ``problem_tests()`` returns) and their errors (``ledger_errors``, which
    ``problem_errors()`` returns, for the infrastructure and performance checks). A step that ran
    other code (``context``) gives none. The fix PR is the one the summary shows (the agent's,
    else the code-found one, a closed or missing one, or one merged before a run that still
    failed, skipped); the suspect, the agent's as code checked it. A problem with no test of its
    own is left out: nothing to fix or verify. On this path ``problem_sections()``, ``own_tests()``
    and ``claim_unnamed_tests()`` play no part."""
    import ledger
    import ledger_render
    now = now or datetime.now(timezone.utc)
    state, jobs, runs, notes, _ = ledger_render.load_all(store or ledger.GitHubStore(token, bot_repo), now)
    pnotes = notes.get("problems") or {}
    pr_state = ledger_render.pr_state_reader(token)
    problems, vs = [], ledger_render.views(state, jobs, now, runs)
    where = ledger_render.job_ids(vs)
    for v in vs:
        if v["kind"] == "quiet":
            continue
        mine, tests = [], []
        for rec in v["today"]:
            facts = [f for key, f in ledger.incident_keys(rec)
                     if key in v["incident_keys"] and f["file"] and f["name"] and not f.get("context")]
            own = list(dict.fromkeys((f["file"], f["name"].split("[")[0]) for f in facts))
            errors = [{"test_file": f["file"], "test_function": f["name"].split("[")[0], "error": f["error"]} for f in facts]
            mine.append({**ledger.job_info(rec), "ledger_tests": own, "ledger_errors": errors})
            tests += own
        if not mine or not tests:
            continue
        note = pnotes.get(v["id"]) or {}
        fix, _ = ledger_render._fix(v, note, pr_state)
        problems.append(Problem(
            v["id"], note.get("title") or ledger_render._title(v, {}), mine,
            # Held back as the summary holds it back; a past day's report (a smoke test) is read
            # against today's notes, which were not written on its jobs.
            note.get("suspect") if past or ledger_render.judged(v, note, where) else None,
            # Its repo decides only once the dispatch is chosen: a problem can span sglang and mono.
            fix_pr=fix["number"] if fix else None, fix_repo=fix["repo"] if fix else None, report_fix=bool(fix),
            tests=list(dict.fromkeys(tests))))
    return problems


def claim_unnamed_tests(problems: list[Problem], bare: list[Problem]) -> None:
    """Give the failing tests no problem's text names to the problem they fit best.

    The report can put several problems in one row that names no test file, and their jobs
    overlap, so ``own_tests()`` leaves each of them without tests. Such a test goes to the one
    of *bare* (the problems whose text names no file) whose jobs are closest to the jobs it
    failed in: shared jobs over all jobs of both, at least half. A tie gives it to none. Only
    jobs autofix can re-run count.
    """
    def key(t: tuple[str, str]) -> tuple[str, str]:  # `test_x` and `TestX.test_x` are one test
        return t[0], re.split(r"\.|::", t[1])[-1]

    def fixable(p: Problem) -> list[dict]:
        return [j for j in p.jobs if j["workflow"] in AUTOFIX_WORKFLOWS
                and j["job_name"] not in AGGREGATOR_JOBS.get(j["workflow"], ())]
    claimed = {key(t) for p in problems for t in p.tests}
    failed_in: dict[tuple[str, str], set] = {}
    job_tests: dict[int, list] = {}
    for p in problems:
        for j in fixable(p):
            if j["job_id"] not in job_tests:
                job_tests[j["job_id"]] = problem_tests([j])
            for t in job_tests[j["job_id"]]:
                failed_in.setdefault(t, set()).add(j["job_id"])
    job_ids = [(p, ids) for p in bare if (ids := {j["job_id"] for j in fixable(p)})]
    for t, jobs in failed_in.items():
        if key(t) in claimed:
            continue
        fits = sorted(((len(ids & jobs) / len(ids | jobs), p) for p, ids in job_ids), key=lambda x: -x[0])
        if fits and fits[0][0] >= 0.5 and (len(fits) == 1 or fits[0][0] > fits[1][0]):
            fits[0][1].tests.append(t)
            claimed.add(key(t))


def split_functions(cell: str) -> list[str]:
    """Test function names in an analysis's Failed Tests cell, which can hold several and prose:
    ``test_a`, `test_b_many_rows[32/96/128]` (4 failed, 1 passed)`` → test_a, test_b_many_rows;
    ``all 105 cases (`test_rmsnorm[*]`, …)`` → test_rmsnorm."""
    # The table parser strips a cell's outer backticks ("a`, `b"); put them back before pairing.
    # A cell that starts with prose kept its backticks: pair them as written.
    for text in (f"`{cell.strip()}`", cell):
        names = []
        for tok in re.findall(r"`([^`]+)`", text):
            m = re.match(r"^\s*([A-Za-z_]\w*(?:(?:\.|::)[A-Za-z_]\w*)*)(\[[^\]]*\])?", tok)
            if not m:
                continue
            name, param = m.group(1), m.group(2) or ""
            last = re.split(r"\.|::", name)[-1]
            if not (last.startswith("test") or last in ("setUpClass", "setUpModule", "tearDownClass")):
                continue
            # "[32/96/128]" and "[*]" stand for several cases: match them all
            if re.search(r"[/ *…]|\.\.\.", param):
                param = ""
            names.append(name + param)
        if names:
            return names
    return []


def file_named(path: str, text: str) -> bool:
    """Whether *text* names the test file, in full or in the report's shorthand (`` `_fp8_tbo.py` ``)."""
    base = Path(path).name
    if base in text:
        return True
    return any(base.endswith(f"_{suffix}") for suffix in re.findall(r"`[_…]+([\w.]{4,}\.py)`", text))


def own_tests(jobs: list[dict], text: str, exclusive: bool) -> list[tuple[str, str]]:
    """The failing tests that are this problem's. A job can be in several problems, and its
    analysis lists all its failures, so only files the problem's own report text names count.
    Without such text, all of them count only when no other problem shares the jobs;
    ``claim_unnamed_tests()`` hands out what is left."""
    candidates = problem_tests(jobs)
    named = [t for t in candidates if file_named(t[0], text)] if text else []
    return named or (candidates if exclusive else [])


def run_id_of(run_url: str) -> int:
    return int(re.search(r"/runs/(\d+)", run_url).group(1))


def same_test(a, b) -> bool:
    """Whether two (file, function) name one test, whoever wrote them: files by path suffix
    (``sglang/x.py`` is ``python/sglang/x.py``), classes and parameters only when both name one
    (``test_y`` is ``TestX::test_y`` and ``TestX.test_y[p]``; ``test_y[a]`` is not ``test_y[b]``)."""
    if not all(isinstance(t, (list, tuple)) and len(t) >= 2 and isinstance(t[0], str) and isinstance(t[1], str) for t in (a, b)):
        return False

    def parts(fn: str) -> tuple[str, str, str]:
        head, _, param = fn.partition("[")
        names = [x for x in re.split(r"::|\.", head) if x]
        return (names[-2] if len(names) > 1 else ""), (names[-1] if names else ""), param
    (ca, fa, pa), (cb, fb, pb) = parts(a[1]), parts(b[1])
    return bool(fa) and fa == fb and (not ca or not cb or ca == cb) and (not pa or not pb or pa == pb) \
        and same_file(a[0], b[0])


def problem_errors(jobs: list[dict], files: set[str]) -> list[str]:
    """The errors of the jobs' failing tests in *files*: the ledger's, read from each job's log,
    for a problem read from the ledger; else the analyses' tables."""
    if jobs and all("ledger_errors" in j for j in jobs):
        return [e["error"] for j in jobs for e in j["ledger_errors"] if e["test_file"] in files]
    return [r["error"] for r in deterministic_rows("", jobs) if r["test_file"].strip("` ") in files]


def problem_tests(jobs: list[dict]) -> list[tuple[str, str]]:
    """Every failing (test file, function) in the jobs: the ledger's, read from each job's log,
    for a problem read from the ledger (``load_ledger_problems()``); else the analyses' tables."""
    if jobs and all("ledger_tests" in j for j in jobs):
        return list(dict.fromkeys(tuple(t) for j in jobs for t in j["ledger_tests"]))
    tests = []
    for row in deterministic_rows("", jobs):
        f = row["test_file"].strip("` ")
        if f.endswith(".py"):
            tests += [(f, fn) for fn in split_functions(row["test_function"])]
    tests = list(dict.fromkeys(tests))
    # `test_x` and `TestX.test_x` of one file are one test.
    qualified = {(f, re.split(r"\.|::", fn)[-1]) for f, fn in tests if re.search(r"\.|::", fn)}
    return [(f, fn) for f, fn in tests if re.search(r"\.|::", fn) or (f, fn) not in qualified]


def build_plan(p: Problem, gh: GitHub, workflow_yaml, now: datetime) -> tuple[dict | None, str]:
    """The fix plan for *p*, or ``(None, why it is not fixed)``. The order of the
    checks puts the cheap ones first; ``find_fix_pr()`` and the history come last."""
    jobs = []
    for ja in p.jobs:
        if ja["workflow"] not in AUTOFIX_WORKFLOWS or ja["job_name"] in AGGREGATOR_JOBS.get(ja["workflow"], ()):
            continue
        run = for_repo(gh, workflow_repo(ja["workflow"])[0]).run(run_id_of(ja["run_url"]))
        if run.get("event") == "schedule" and run.get("head_branch") == "main":
            jobs.append({**ja, "run": run})
    if not jobs:
        wf = {ja["workflow"] for ja in p.jobs}
        why = "; ".join(NOT_FIXED[w] for w in wf if w in NOT_FIXED)
        return None, "not a scheduled failure on main of an autofix workflow" + (f" ({why})" if why else "")

    own = set(p.tests)
    if not [t for t in problem_tests(jobs) if t in own]:
        return None, "no failing test function of this problem named in the analyses"
    # A perf job among others (R636's ImportError broke 120 jobs) does not make the problem a
    # performance regression: its other jobs are the ones read and re-run.
    jobs = [j for j in jobs if not is_perf([j["job_name"]], [])]
    tests = [t for t in problem_tests(jobs) if t in own]
    if not tests:
        return None, "performance regression"
    files = {f for f, _ in tests}
    errors = problem_errors(jobs, files)
    infra = classify_infra(errors)
    # A server an earlier test of the job leaked looks the same: only a job whose first test
    # file failed this way found the GPUs taken before it started.
    if infra == GPU_MEMORY and not all(
            ran_first(for_repo(gh, workflow_repo(j["workflow"])[0]).job_log(j["job_id"]), files) for j in jobs):
        infra = None
    if infra:
        return None, f"infrastructure ({infra})"
    if is_perf([], errors):
        return None, "performance regression"

    groups: dict[tuple, list[tuple[Recipe, dict]]] = {}
    reasons = []
    for j in jobs:
        recipe, why = recipe_for(j["workflow"], j["job_name"], workflow_yaml)
        if recipe:
            groups.setdefault(recipe.group, []).append((recipe, j))
        else:
            reasons.append(why)
    if not groups:
        return None, "no dispatch recipe: " + "; ".join(dict.fromkeys(reasons))
    # One dispatch per attempt, for the tests it can re-run: the group whose jobs failed the most of
    # them, then the cheapest, then the one with the most failed jobs. sgl-amd-mono's model jobs all
    # run the unit tests, each its own dispatch, and some analyses name fewer of the failures than
    # others; its `common` job runs little else (minutes, where a model's runs for hours).
    def covers(g: list) -> set:
        return {t for t in problem_tests([j for _, j in g]) if t in own}
    group = max(groups.values(), key=lambda g: (len(covers(g)), g[0][0].target in CHEAPEST_TARGETS, len(g)))
    group_jobs = [j for _, j in group]
    # Tests no job of the group failed are left out (R636: one ImportError, 120 jobs); someone's
    # fix for any of them still counts.
    all_tests, own = tests, covers(group)
    tests = [t for t in tests if t in own]
    if not tests:
        return None, "its tests failed in jobs no dispatch can re-run"
    errors = problem_errors(jobs, {f for f, _ in tests})
    # From here on, the repo of the dispatch: where the history, the fix PRs and the fix are.
    repo = workflow_repo(group_jobs[0]["workflow"])[0]
    gh = for_repo(gh, repo)

    if p.fix_elsewhere or (p.fix_pr and (p.fix_repo or repo) != repo):
        return None, "the report shows a fix in another repo"
    # A report fix PR that cannot be read is taken at the report's word.
    report_pr = gh.pull(p.fix_pr) if p.fix_pr else None
    # A merged one is judged once the history is known: merged before the newest failure, it did not fix it.
    if p.fix_pr and (report_pr is None or (blocks_now(report_pr, now) and not report_pr.get("merged_at"))):
        return None, f"the report shows a fix PR (#{p.fix_pr})"
    if p.report_fix and not p.fix_pr:
        return None, "the report shows a fix PR"

    # History: one job per family (each ROCm version) of the dispatch's workflow, the dispatch
    # group's first, newest scheduled runs first. Only jobs that failed one of the tests have a history to read.
    workflow = group_jobs[0]["workflow"]
    dispatched = {job_family(j["job_name"]) for j in group_jobs}
    newest = sorted((j for j in jobs if j["workflow"] == workflow and own & set(problem_tests([j]))),
                    key=lambda j: j["run"]["created_at"], reverse=True)
    by_family: dict[str, dict] = {}
    for j in sorted(newest, key=lambda j: job_family(j["job_name"]) not in dispatched):
        by_family.setdefault(job_family(j["job_name"]), j)
    histories: list[tuple[list, list]] = []  # (the problem's tests in the job, its statuses)
    # Each failing partition of the family's newest run is a history of its own tests: two partitions
    # failing tests A and B are two histories (each with its own window), not one of A that rejects B.
    # A test none of them failed (its partition still running) takes the newest job that did. At most
    # four families, each with all its partitions.
    readers: dict[tuple, dict] = {}
    for j in list(by_family.values())[:4]:
        fam = job_family(j["job_name"])
        mine = [x for x in newest if job_family(x["job_name"]) == fam]
        for x in [x for x in mine if x["run_url"] == j["run_url"]]:
            readers.setdefault((x["run_url"], x["job_name"]), x)
        seen = {t for x in readers.values() if job_family(x["job_name"]) == fam for t in problem_tests([x])}
        for x in mine:
            if (set(problem_tests([x])) & own) - seen:
                readers.setdefault((x["run_url"], x["job_name"]), x)
                seen |= set(problem_tests([x]))
    for j in readers.values():
        job_tests = [t for t in problem_tests([j]) if t in own]
        if job_tests:
            histories.append((job_tests, job_history(gh, workflow, j, job_tests)))
    history = run_history([statuses for _, statuses in histories])
    errors_of_problem = problem_errors(jobs, {f for f, _ in all_tests})
    first_run = broke_in_newest_run(gh, p.suspect, repo, history, histories, errors_of_problem)
    if not first_run and not fails_for_sure([s for s, _ in history]):
        seen = ", ".join(f"{s} (`{r['job']}`)" for s, r in history[:3]) or "none"
        # Named: the runs are of the workflow it would re-run, which may not be where most jobs failed (R733).
        return None, f"not failing for sure: its latest scheduled runs of {workflow}, which it would re-run, were {seen}"
    # The runs failing in a row; every test must have failed in two of them, not one each.
    failing = {r["run_id"] for _, r in itertools.takewhile(lambda x: x[0] == "failed", history)}
    for t in tests:
        runs = {r["run_id"] for job_tests, statuses in histories if t in job_tests
                for s, r in statuses if s == "failed" and r["run_id"] in failing}
        if len(runs) < (1 if first_run else 2):
            return None, f"not failing for sure: `{t[1]}` failed in {len(runs)} of its latest runs"
    # The failure window is each job's own: the earliest first failure is where it broke.
    first_fail = last_pass = None
    for _, statuses in histories:
        ff, lp, _ = failure_window(statuses)
        if ff and (first_fail is None or ff["at"] < first_fail["at"]):
            first_fail, last_pass = ff, lp
    streak = len(failing)

    # An old open report fix PR is stalled only if it was open while the test still passed.
    passed_at = (last_pass or {}).get("at")
    stalled = []
    if report_pr and report_pr.get("state") == "open":
        if not passed_at or report_pr["created_at"] >= passed_at:
            return None, (f"the report shows a fix PR (#{p.fix_pr}), "
                          + ("opened after the test last passed" if passed_at else "and no passing run is known"))
        stalled.append(p.fix_pr)
    since = (first_fail or {}).get("at") or (now - timedelta(days=14)).strftime("%Y-%m-%dT%H:%M:%SZ")
    # The newest run that failed every test: the oldest of each test's newest failure.
    last_fail = min((next(r for s, r in statuses if s == "failed" and t in job_tests)
                     for t in tests for job_tests, statuses in histories
                     if t in job_tests and any(s == "failed" for s, _ in statuses)), key=lambda r: r["at"])
    if report_pr and (report_pr.get("merged_at") or "") >= last_fail["at"]:
        return None, f"the report shows a fix PR (#{p.fix_pr})"
    fix = find_fix_pr(gh, all_tests, since, exclude=suspect_in(p.suspect, repo), failed_at=last_fail["at"])
    if fix:
        return None, f"fix PR #{fix} names the test file"

    in_group = {j["job_id"] for j in group_jobs}
    jobs_out = plan_jobs(gh, group_jobs, own)
    recipes = plan_recipes(group, workflow_yaml, tests)
    extra = {}
    if repo != REPO:
        extra = {"repo": repo, **mono_run_facts(gh, group_jobs, recipes, workflow_yaml)}
    return {
        "id": p.id,
        "name": p.name,
        "jobs": jobs_out,
        "other_jobs": [{k: ja[k] for k in ("job_id", "job_name", "run_url", "workflow")}
                       for ja in p.jobs if ja["job_id"] not in in_group],
        "tests": [list(t) for t in tests],
        "errors": list(dict.fromkeys(errors))[:10],
        **recipes,
        "first_fail": first_fail,
        "last_fail": last_fail,
        "last_pass": last_pass,
        "failing_runs": streak,
        "failing_since": (first_fail or {}).get("date"),
        "failed_jobs": len(p.jobs),
        "suspect": p.suspect,
        "stalled_fix_prs": stalled,
        **extra,
    }, ""


_DETERMINISTIC_ERROR_RE = re.compile(r"[`\s]*(?:[\w.]+\.)?(AttributeError|ImportError|ModuleNotFoundError|NameError|TypeError)\b")
# A dead server or a half-built JIT library raises these too, and a re-run may not.
_FLAKY_ERROR_RE = re.compile(r"NoneType|undefined symbol|\.so\b")


def broke_in_newest_run(gh: GitHub, suspect: dict | None, repo: str, history: list, histories: list,
                        errors: list[str]) -> bool:
    """One failure is enough when it cannot be a flake: no job failed before the newest run, the run
    before passed, every error of the problem is one a re-run gives again (R670: a test stub missing
    a new attribute), and a FACT or HIGH suspect PR landed between the two runs."""
    if len(history) < 2 or history[0][0] != "failed" or history[1][0] != "passed":
        return False
    newest = history[0][1]["run_id"]
    if any(s == "failed" and r["run_id"] != newest for _, statuses in histories for s, r in statuses):
        return False
    if not errors or not all(_DETERMINISTIC_ERROR_RE.match(e) and not _FLAKY_ERROR_RE.search(e) for e in errors):
        return False
    if (not suspect or str(suspect.get("confidence")).strip("[]` ").upper() not in ("FACT", "HIGH")
            or suspect.get("repo", REPO) != repo or not suspect.get("sha")):
        return False
    return any(c["sha"].startswith(suspect["sha"]) for c in gh.compare(history[1][1]["sha"], history[0][1]["sha"]))


def suspect_in(suspect: dict | None, repo: str) -> set:
    """The suspect PR's number, as a PR of *repo* that ``find_fix_pr()`` must not count."""
    return {suspect["pr"]} if suspect and suspect.get("repo", REPO) == repo else set()


def mono_run_facts(gh: GitHub, jobs: list[dict], recipes: dict, workflow_yaml) -> dict:
    """What an sgl-amd-mono job log says about the newest failing job, for the re-run and the agent.

    The dispatch pins that job's SGLang image (the nightly otherwise takes the newest), so the
    re-run tests the fix where it failed, and its tier where the workflow takes one (before
    sgl-amd-mono#233 a dispatched model otherwise ran every benchmark). ``sglang_ref`` is the image's SGLang commit and date: the fix agent reads SGLang
    there.
    """
    newest = max(jobs, key=lambda j: j["run"]["created_at"])
    raw = gh.job_log(newest["job_id"])
    image, tier, sglang = log_value(raw, "image"), log_value(raw, "tier"), log_value(raw, "sglang")
    text = workflow_yaml(recipes["recipe"]["workflow"]) or ""
    for name, value in (("image", image), ("tier", tier)):
        if value and re.search(rf"^\s+{name}:\s*$", text, re.M):
            recipes["recipe"]["inputs"][name] = value
    sha, _, date = sglang.partition(" ")
    return {"image": image, "sglang_ref": {"sha": sha, "date": date} if sha else None}


def plan_jobs(gh: GitHub, jobs: list[dict], own: set) -> list[dict]:
    """The failed jobs as a plan keeps them: links, runner labels, commit, and the problem's tests in each."""
    out = []
    for j in jobs:
        api_job = next((x for x in gh.jobs(run_id_of(j["run_url"])) if x["id"] == j["job_id"]), {})
        out.append({k: j[k] for k in ("job_id", "job_name", "run_url", "workflow")} | {
            # A job of an earlier attempt is not in the API's latest list: the ledger kept its labels.
            "labels": api_job.get("labels") or j.get("labels") or [], "sha": j["run"]["head_sha"],
            "tests": [list(t) for t in problem_tests([j]) if t in own],
        })
    return out


def plan_recipe(group: list[tuple[Recipe, dict]]) -> dict:
    r = group[0][0]
    return {"workflow": r.workflow, "inputs": dispatch_inputs([r for r, _ in group]),
            "families": list(dict.fromkeys(r.verify_family or job_family(j["job_name"]) for r, j in group)),
            "dispatch_ref": r.dispatch_ref, "ref_input": r.ref_input, "gpu": ""}


def plan_recipes(group: list[tuple[Recipe, dict]], workflow_yaml, tests: list | None = None) -> dict:
    """``recipe``, plus ``fallback_recipe`` when the jobs can be re-run on Crusoe or with sglang's
    rerun-test first.

    Crusoe has no queue; rerun-test runs only *tests* (minutes, where the job runs a partition for an
    hour or two). ARC (the failed job's own workflow) is the fallback when either is busy or its run
    cannot tell (the test did not run, the run was cancelled).
    """
    arc = plan_recipe(group)
    crusoe = [(crusoe_recipe_for(j["workflow"], j["job_name"], workflow_yaml), j) for _, j in group]
    if all(r for r, _ in crusoe) and len({r.group for r, _ in crusoe}) == 1:
        # Crusoe and ARC are two pools of one GPU: the check is the GPU, not the runner labels.
        return {"recipe": {**plan_recipe(crusoe), "gpu": SPUR_GPU}, "fallback_recipe": {**arc, "gpu": SPUR_GPU}}
    rerun = rerun_recipe([j for _, j in group], tests or [], workflow_yaml)
    if rerun:
        return {"recipe": rerun, "fallback_recipe": arc}
    return {"recipe": arc}


def job_history(gh: GitHub, workflow: str, j: dict, job_tests: list) -> list[tuple[str, dict]]:
    """Job *j*'s status in the latest scheduled runs of *workflow*, newest first, up to its last pass.

    ``failed`` needs every one of *job_tests* to fail in the job's log. Past ``HISTORY_RUNS``
    failures only the last pass is looked for, so a failed job counts without reading its log:
    a fix PR is stalled only if it was open while the test still passed, which needs that pass.
    """
    statuses: list[tuple[str, dict]] = []
    for run in gh.scheduled_runs(workflow, running=True)[:HISTORY_SCAN]:
        status, match = run_status(gh, gh.jobs(run["id"]), j, job_tests, read_logs=len(statuses) < HISTORY_RUNS)
        if not status:
            continue  # no job of this run ran the tests: it says nothing
        entry = {"run_id": run["id"], "run_url": run["html_url"], "sha": run["head_sha"],
                 "date": run["created_at"][:10], "at": run["created_at"], "job_url": match["html_url"],
                 "job": job_label(j["job_name"])}
        statuses.append((status, entry))
        if status != "failed":
            break
    return statuses


def run_status(gh: GitHub, run_jobs: list[dict], j: dict, job_tests: list,
               read_logs: bool = True) -> tuple[str | None, dict | None]:
    """How *job_tests* ended in one run, and the job that says so: ``failed`` (all failed),
    ``other`` (some failed, or one ran with no clear result), ``passed`` (a log shows each
    pass), or ``(None, None)`` when the run says nothing: no partition shows the tests ran.

    The tests are looked for in every finished partition and runner pool of job *j*
    (``find_outcome()``), its own and the failed ones first: suites that place tests by time
    move a file between partitions (R317's on Nov 9), and a run may list the job once per
    pool. Without *read_logs* (past ``HISTORY_RUNS``) only the job's own partition decides,
    by its conclusion.
    """
    done = [x for x in run_jobs if x.get("conclusion") not in (None, "skipped", "cancelled")]
    if not read_logs:
        own = next((x for x in done if same_job(x["name"], j["job_name"])), None)
        return ((("passed" if own["conclusion"] == "success" else "failed"), own) if own else (None, None))
    jobs = sorted((x for x in done if same_job(x["name"], j["job_name"], any_partition=True)),
                  key=lambda x: (x["conclusion"] == "success", not same_job(x["name"], j["job_name"])))
    found = [r for t in job_tests if (r := find_outcome(jobs, gh.job_log, *t, first_known=True))]
    statuses = [o.status for o, _ in found]
    if "failed" in statuses:
        status = "failed" if len(found) == len(job_tests) and set(statuses) == {"failed"} else "other"
        return status, next(x for o, x in found if o.status == "failed")
    if not found:
        return None, None
    # Every test that ran passed; one that ran with no clear result (a timeout, a log that
    # could not be read) leaves the run undecided, which stops the history.
    return ("passed" if set(statuses) == {"passed"} else "other"), found[0][1]


def blocks_now(pr: dict, now: datetime) -> bool:
    """Whether fix PR *pr* holds autofix back whatever the history says: merged, the bot's own,
    or open for less than ``FIX_PR_STALE_HOURS``. An older open one is stalled only if it was
    already open while the test still passed (``build_plan()``): the fix rides in a change made
    for something else, like #48701 for R427. A fix opened after the break waits for its review
    however long that takes (#46945 for R332)."""
    if pr.get("merged_at"):
        return True
    if pr.get("state") != "open":
        return False
    # The bot's PRs stay open until people act on them: never a reason to try again.
    if PR_MARKER.split("{")[0] in (pr.get("body") or "") \
            or ((pr.get("head") or {}).get("ref") or "").startswith(BRANCH_PREFIX):
        return True
    opened = datetime.fromisoformat(pr["created_at"].replace("Z", "+00:00"))
    return now - opened < timedelta(hours=FIX_PR_STALE_HOURS)


def newest_failure(gh: GitHub, jobs: list[dict]) -> str | None:
    """When the newest scheduled run that failed all of a plan's *jobs* started: the oldest of each
    job's newest finished run, if that run failed it, by conclusion only. ``None`` when one passed."""
    times = []
    for j in jobs:
        for run in gh.scheduled_runs(j["workflow"], running=True)[:HISTORY_SCAN]:
            own = next((x for x in gh.jobs(run["id"]) if same_job(x["name"], j["job_name"])
                        and x.get("conclusion") not in (None, "skipped", "cancelled")), None)
            if own:
                if own["conclusion"] == "success":
                    return None
                times.append(run["created_at"])
                break
    return min(times, default=None)


# A PR whose title says it fixes something: `[Fix] …`, `[Test] …`, `[CI] …`.
_FIX_TITLE_RE = re.compile(r"\[(?:bug|hot)?fix[^\]]*\]|\[(?:test|ci|revert)\]|\bfix(?:e[sd])?\b", re.I)


def _short(fn: str) -> str:
    """``TestX::test_y[p]`` → ``test_y``."""
    return re.split(r"\.|::", fn.split("[", 1)[0])[-1]


# The code a test file's tests share: a fix there can be for any of them.
_SETUP_RE = re.compile(r"^(?:[+-]|@@).*(?:setup|teardown|fixture)", re.I | re.M)


def edits_for_something_else(gh: GitHub, number: int, title: str, tests: list[tuple[str, str]]) -> bool:
    """Whether PR *number* is for something else than the failing tests.

    - One that changes their files, with no changed hunk naming a failing function: a feature's
      own test in the same file (#55146 for R563), the est_time update (#55845 for R554), a fix
      that adds its own test (#53230 for R317) or changes a helper class (#55964 for R317). A PR
      titled as a fix (`[Fix]`, `[Test]`, `[CI]`, `[Revert]`, any title with "fix" or without a
      tag) still counts when a changed line or its hunk's header is setup code (`setUpClass`, a fixture), or when it
      changes nothing but tests (#55663 for R643): the fix can be there.
    - One of the bot's own PRs made for other tests (#53923, R557's, for R563).
    - One that leaves the files alone and is not titled as a fix: it names the file in its test
      plan (#54299 for R554).

    A PR whose patch GitHub does not give, and a fix that leaves the files alone, are not."""
    fix_titled = bool(_FIX_TITLE_RE.search(title or "") or not re.match(r"\s*\[", title or ""))
    if fix_titled:
        theirs = pr_data((gh.pull(number) or {}).get("body") or "").get("tests")
        fixed = [(Path(str(t[0])).name, _short(str(t[1] or ""))) for t in (theirs if isinstance(theirs, list) else []) if isinstance(t, list) and len(t) == 2]
        if fixed:
            # A side that knows only the file (the daily report, a file-level failure) matches any of its tests.
            return not any(Path(f).name == x and (not fn or not y or _short(fn) == y)
                           for f, fn in tests for x, y in fixed)
    by_name = {Path(f.get("filename", "")).name: f for f in gh.pr_files(number)}
    if fix_titled and all(TEST_PATH_RE.search(f.get("filename", "")) for f in gh.pr_files(number)):
        return False
    changed = False
    for path, fn in tests:
        f = by_name.get(Path(path).name)
        if not f:
            continue
        name = _short(fn)
        if not f.get("patch") or not name.startswith("test") or re.search(rf"\b{re.escape(name)}\b", f["patch"]):
            return False
        if fix_titled and _SETUP_RE.search(f["patch"]):
            return False
        changed = True
    return changed or not fix_titled


def names_file(text: str, name: str) -> bool:
    """Whether *text* names test file *name* (with or without `.py`) as a whole word:
    `test_x_runs.py` does not name `test_x.py` (#54299 for R554)."""
    return re.search(rf"(?<![\w-]){re.escape(Path(name).stem)}(?![\w-])", text) is not None


_DOC_FILE_RE = re.compile(r"\.(?:md|mdx|markdown|rst|adoc|txt|ipynb)$", re.I)
_C_FILE_RE = re.compile(r"\.(?:c|cc|cpp|cu|cuh|h|hpp|hip|js|ts|go|rs)$")
# A comment: from `#` on (Python, YAML, shell); in C-like files also `//`, `/* …` and ` * …` lines.
_COMMENT_RE = re.compile(r"(?:^|\s)#.*")
_C_COMMENT_RE = re.compile(r"^\s*\*.*|(?:^|\s)(?:#|//|/\*).*")
_TRIPLE_QUOTE_RE = re.compile(r"\"\"\"|'''")
_DOCSTRING_START_RE = re.compile(r"\s*[rRuU]?(?:\"\"\"|''')")


def changes_name(f: dict, names) -> bool:
    """Whether a changed line of PR file *f* (a ``pr_files()`` entry) names one of the test files
    *names* in code or CI config (`+  - test_x.py` in ci.yml). A doc file, a comment, a docstring
    or an unchanged line only mentions it: sgl-amd-mono's modules say `# … (test/unit/test_contract.py
    pins them)`, and mono#346, #350, #351, #352 and #355 held R11124 back for two days with it."""
    path, patch = f.get("filename") or "", f.get("patch") or ""
    if _DOC_FILE_RE.search(path) or not any(n in patch for n in names):
        return False
    comment = _C_COMMENT_RE if _C_FILE_RE.search(path) else _COMMENT_RE
    named = [re.compile(rf"(?<![\w-]){re.escape(n)}(?!\w)") for n in names]
    # Each side's open triple-quoted string in a .py file: "doc" if it starts its line, else "str" (code).
    open_ = {"+": "", "-": ""}
    for line in patch.splitlines():
        sign, text = line[:1], line[1:]
        if sign == "@":
            open_ = {"+": "", "-": ""}
        if sign not in (" ", "+", "-"):
            continue
        quotes = len(_TRIPLE_QUOTE_RE.findall(text)) if path.endswith(".py") else 0
        starts_doc = quotes > 0 and _DOCSTRING_START_RE.match(text) is not None
        prose = sign == " " or open_[sign] == "doc" or (not open_[sign] and starts_doc)
        if not prose and any(p.search(comment.sub("", text)) for p in named):
            return True
        if quotes % 2:
            for side in ("+-" if sign == " " else sign):
                open_[side] = "" if open_[side] else "doc" if starts_doc else "str"
    return False


def find_fix_pr(gh: GitHub, tests: list[tuple[str, str]], since: str, exclude=frozenset(),
                failed_at: str | None = None, scan_open: bool = True) -> int | None:
    """An open or merged sglang PR since the first failure (*since*, the failing run's ISO start time)
    whose title, body or diff names a test file. PRs in *exclude* (the suspect PR) do not count, nor
    a PR merged before *failed_at* (the newest failing run's start): that run had it and still
    failed (#52944 for R604), nor one that changes the test file for something else
    (``edits_for_something_else()``), nor one whose title and body name another file that only
    starts with this one's name (``names_file()``), nor one whose diff names it only in a comment,
    a docstring, a doc file or an unchanged line (``changes_name()``).

    Cheapest first: the commits on main that touched the test file after the
    failing run started (the commit that broke it came before), then the
    search API for titles and bodies, then (with *scan_open*) the files of open PRs.
    """
    names = sorted({Path(f).name for f, _ in tests})
    day = since[:10]

    def counts(number: int, title: str) -> bool:
        return number not in exclude and not edits_for_something_else(gh, number, title, tests)
    for f, _ in tests:
        for c in gh.commits_touching(f, max(since, failed_at or since)):
            title = c["commit"]["message"].split("\n", 1)[0]
            m = re.search(r"\(#(\d+)\)\s*$", title)
            if m and counts(int(m.group(1)), title):
                return int(m.group(1))
    # Both spellings: GitHub's search does not find `test_x` inside `test_x.py` (sgl-amd-mono#287 for R632).
    for name in [n for name in names for n in (name, Path(name).stem)]:
        for item in gh.search_prs(f'"{name}" in:title,body created:>={day}'):
            pr = item.get("pull_request") or {}
            merged = pr.get("merged_at")
            live = item.get("state") == "open" or (merged and merged >= (failed_at or since))
            # The search matches word parts: only a title or body that names this very file counts.
            named = "body" not in item or names_file(f"{item.get('title')} {item['body']}", name)
            if live and named and counts(item["number"], item.get("title") or ""):
                return item["number"]
    if not scan_open:
        return None
    for pr in gh.open_prs(day):
        if pr["number"] in exclude:
            continue
        files = gh.pr_files(pr["number"])
        # A test file naming itself is for counts() to judge.
        if any(changes_name(f, [n for n in names if n != Path(f.get("filename", "")).name]) for f in files) or (
                any(Path(f.get("filename", "")).name in names for f in files)
                and counts(pr["number"], pr.get("title") or "")):
            return pr["number"]
    return None


def plan_hour(state: dict, eligible: list[dict], now: datetime, cap: int) -> tuple[list[dict], list[dict]]:
    """Start what fits in this hour, queue the rest; returns (start, waiting not yet notified)."""
    start, waiting = take_for_this_hour(eligible, state["entered"], now, cap)
    at = now.isoformat(timespec="seconds")
    state["entered"] += [{"id": p["id"], "at": at} for p in start]
    state["queue"] = [{"id": p["id"], "name": p["name"], "jobs": p["failed_jobs"],
                       "failing_since": p.get("failing_since"), "position": i} for i, p in enumerate(waiting)]
    new_waiting = [q for q in state["queue"] if q["id"] not in state["notified"]]
    if new_waiting:
        state["notified"] = (state["notified"] + [q["id"] for q in new_waiting])[-500:]
        state["notices"].append({"at": at, "ids": [q["id"] for q in new_waiting]})
    return start, new_waiting
