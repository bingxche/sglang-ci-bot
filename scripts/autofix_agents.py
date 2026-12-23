"""One ci-autofix attempt in the fix job: the CI Autofix agent, the code
checks, and the CI Autofix Review agent (``start_attempt()``). It ends with a
patch for the publish job; nothing here writes to GitHub."""

import hashlib
import json
import logging
import os
import re
import stat
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from autofix_ci import clean_log, job_label, parse_job_name, segment_text
from autofix_config import (
    AGENT_MAX_TURNS,
    AGENT_TIMEOUT_SECS,
    BRANCH_PREFIX,
    FOLLOW_UP_MAX_TURNS,
    FOLLOW_UP_TIMEOUT_SECS,
    MAX_ATTEMPTS,
    MAX_DISPUTE_DIFF,
    MAX_PREVIOUS,
    MAX_STATE_DIFF,
    PACKAGES,
    REVIEW_MAX_TURNS,
    REVIEW_TIMEOUT_SECS,
)
from autofix_github import REPO_LOCK, GitHub, for_repo, git, staged_diff, staged_patch
from autofix_pr import (
    TEST_PATH_RE,
    build_title,
    check_pr_text,
    check_title,
    diff_files,
    gate_patch,
    parse_fix_report,
    parse_review,
    workaround_signals,
)
from autofix_probe import PROBES_DIR, applied_part, closed_windows, probe_models, utc, worktree_patch
from autofix_select import run_id_of
from autofix_shadow import SHADOW_TASK, ShadowReview
from suspect_pr_comments import defang_mentions, neutralize_mentions
from utils import (
    AGENT_TASKS,
    REPO,
    SGLANG_REPO_PATH,
    AgentTimeout,
    ModelUnavailable,
    claude_code_analyze,
    collect_ci_runtime_env,
    create_agent_worktree,
    env_without_tokens,
    gateway_serves,
    redact_secrets,
    remove_agent_worktree,
    source_repo_path,
)

# Where a fix for another repo's problem finds SGLang's source, at the commit the failing image
# has (``attach_sglang()``). Inside `.ci-context/`, so it is never part of the patch.
SGLANG_REF_DIR = ".ci-context/sglang"

log = logging.getLogger("autofix")


def render_problem_context(plan: dict, sglang_dir: str = "") -> str:
    """``.ci-context/problem.md``: the facts code collected about the problem."""
    lines = [f"# Problem: {plan['name']}", ""]
    repo = plan.get("repo") or REPO
    if repo != REPO:
        ref = plan.get("sglang_ref") or {}
        lines += [f"- Repository: {repo} (the working directory is its `main`)",
                  f"- SGLang image of the failing run: `{plan.get('image') or 'unknown'}`, SGLang "
                  + (f"`{ref['sha']}` of {ref['date']}" if ref else "commit unknown"),
                  f"- SGLang's source at that commit: `{sglang_dir}/` (read only)" if sglang_dir
                  else "- SGLang's source is not available here", ""]
    lines += ["## Failing tests", ""]
    lines += [f"- `{f}` :: `{fn}`" for f, fn in plan["tests"]]
    lines += ["", "## Failed jobs (scheduled runs on main)", ""]
    for j in plan["jobs"]:
        lines.append(f"- `{job_label(j['job_name'])}` ({j['workflow']}): {j['run_url']}/job/{j['job_id']} "
                     f"at commit {j['sha']}")
    for j in plan.get("other_jobs") or []:
        lines.append(f"- also: `{job_label(j['job_name'])}` ({j['workflow']}): {j['run_url']}/job/{j['job_id']}")
    ff, lp = plan.get("first_fail") or {}, plan.get("last_pass") or {}
    lines += ["", "## When it started", ""]
    lines.append(f"- First failing scheduled run: {ff.get('run_url', 'unknown')} on {ff.get('date', '?')} "
                 f"at commit {ff.get('sha', '?')} ({plan.get('failing_runs', 0)} failing run(s) in a row)")
    lines.append(f"- Last passing scheduled run: {lp.get('run_url')} on {lp.get('date')} at commit {lp.get('sha')}"
                 if lp else "- Last passing scheduled run: not found in the runs still listed")
    lines += ["", "## Error lines from the daily report", ""] + [f"- {e}" for e in plan.get("errors") or []]
    if plan.get("suspect"):
        s = plan["suspect"]
        lines += ["", "## Suspect PR named by the daily report", "",
                  f"- #{s['pr']} (commit {s['sha']}), confidence {s['confidence']}: {s.get('evidence', '')}",
                  "- Its diff: `.ci-context/suspect-pr.diff`."]
    lines += ["", "## GPU re-run", "",
              f"- Workflow: `{plan['recipe']['workflow']}`",
              f"- Inputs: `{json.dumps(plan['recipe']['inputs'])}`"]
    return "\n".join(lines) + "\n"


def context_list(files: dict[str, str]) -> str:
    """The prompt's list of context files; the artifacts (up to ``MAX_ARTIFACT_FILES``) as one folder."""
    names = sorted(n for n in files if not n.startswith("artifacts/"))
    arts = sum(n.startswith("artifacts/") for n in files)
    return ", ".join([f".ci-context/{n}" for n in names] +
                     ([f".ci-context/artifacts/ ({arts} files)"] if arts else []))


def run_fix_agent(wt: Path, plan: dict, attempt: int, base_sha: str, context: dict[str, str],
                  feedback: str = "") -> dict:
    files = dict(context)
    if feedback:
        files["feedback.md"] = feedback
    deadline = int(time.time()) + AGENT_TIMEOUT_SECS  # gpu-probe gets it too, to stop waiting in time
    lines = [
        "Task: CI Autofix",
        f"Problem: {plan['name']}",
        f"Attempt: {attempt} of {MAX_ATTEMPTS}",
        f"Base: main at {base_sha}",
        f"Deadline: {utc(deadline)}, {AGENT_TIMEOUT_SECS // 60} minutes after this prompt",
    ]
    env = {"AUTOFIX_DEADLINE": str(deadline)}
    if (plan.get("repo") or REPO) == REPO:  # only sglang worktrees can be probed
        closed = closed_windows(time.time(), deadline)
        lines.append("GPU probes closed: " + (", ".join(f"{utc(a)[:5]}-{utc(b)}" for a, b in closed) or "none"))
        models = probe_models(log for name, log in context.items() if name.startswith("logs/"))
        if models:  # gpu-probe has the gate download them for every probe
            lines.append("GPU probe models: " + ", ".join(models))
            env["AUTOFIX_PROBE_MODELS"] = " ".join(models)
    prompt = "\n".join([*lines, "Context: " + context_list(files)])
    session = str(uuid.uuid4())
    text = claude_code_analyze(prompt, work_dir=wt, context_files=files, max_turns=AGENT_MAX_TURNS,
                               timeout_secs=AGENT_TIMEOUT_SECS, output_must_contain="```json autofix",
                               session_id=session, extra_env=env)
    try:
        fix = parse_fix_report(text)
        # PR text is worth a follow-up only for a patch the gate would take.
        problems = [] if fix.get("status") == "no-fix" or gate_patch(staged_diff(wt), fix) else check_pr_text(fix)
    except ValueError as exc:
        fix, problems = None, [str(exc)]
    if not problems:
        return fix
    # Only the report is wrong, not the fix: R678 lost an attempt to one extra brace (Dec 10), and
    # R678 and R701 to a PR text over the word limit (Dec 10, 13). The same session is asked once
    # for the block again, with nothing but Read, without redoing the work.
    log.info("%s attempt %d: report rejected (%s); asking for it again", plan["id"], attempt, problems)
    before = staged_diff(wt)
    text, again = "", None
    try:
        text = claude_code_analyze("\n".join([
            "Task: CI Autofix", f"Problem: {plan['name']}", "Follow-up: report", "Error: " + "; ".join(problems)]),
            work_dir=wt, max_turns=FOLLOW_UP_MAX_TURNS, timeout_secs=FOLLOW_UP_TIMEOUT_SECS,
            output_must_contain="```json autofix", session_id=session, resume=True, tools=("Read",))
    except ModelUnavailable:
        raise
    except RuntimeError as exc:
        again = exc
    if staged_diff(wt) != before:  # it has only Read; fail closed rather than go on from a worktree it changed
        raise RuntimeError("the report follow-up changed files")
    try:
        if again:
            raise ValueError(f"asked again: {again}")
        new = parse_fix_report(text)
    except ValueError as exc:
        if fix:  # the gate rejects its text as before
            return fix
        raise ValueError(f"{problems[0]} ({exc})"[:400]) from None
    if fix:  # a readable report keeps its findings; only its PR text is rewritten, checked for its kind
        return {**fix, "pr": new["pr"]} if new.get("fix_kind") == fix["fix_kind"] else fix
    return new


def run_review_agent(wt: Path, plan: dict, fix: dict, diff: str, title: str, context: dict[str, str],
                     previous_review: dict | None = None) -> dict:
    files = {
        "problem.md": context["problem.md"],
        "fix.json": json.dumps(fix, indent=2),
        "patch.diff": diff,
        "pr-draft.md": f"# {title}\n\n" + "\n\n".join(f"## {k}\n\n{v}" for k, v in fix["pr"].items()),
    }
    if previous_review:  # the fixer revised after this verdict
        files["previous-review.json"] = json.dumps(previous_review, indent=2)
    prompt = "\n".join([
        "Task: CI Autofix Review",
        f"Problem: {plan['name']}",
        "Context: " + ", ".join(f".ci-context/{n}" for n in sorted(files)),
    ])
    text = claude_code_analyze(prompt, work_dir=wt, context_files=files, max_turns=REVIEW_MAX_TURNS,
                               timeout_secs=REVIEW_TIMEOUT_SECS, output_must_contain="```json autofix-review")
    return parse_review(text)


def run_checks(wt: Path, files: list[str], repo: str = REPO) -> tuple[list[str], dict]:
    """pre-commit on the changed files (run twice: formatters may fix the first), and
    ``pytest --collect-only`` on changed test files; a test that needs a package other
    than the repo's own (``PACKAGES``: a GPU-only one, or SGLang for sgl-amd-mono) falls
    back to compiling it."""
    package, package_dir = PACKAGES.get(repo, PACKAGES[REPO])
    problems, checks = [], {"pre_commit": False, "tests_changed": False}
    # These run code the agent wrote (its tests, its hook config): no token may be in reach.
    env = env_without_tokens()
    existing = [f for f in files if (wt / f).exists()]
    if existing:
        out = ""
        for _ in range(2):
            # As a module: pip --user puts the `pre-commit` script in ~/.local/bin, often not on PATH.
            pc = subprocess.run([sys.executable, "-m", "pre_commit", "run", "--files", *existing], cwd=wt,
                                capture_output=True, text=True, timeout=1800, env=env)
            out = pc.stdout + pc.stderr
            if pc.returncode == 0:
                checks["pre_commit"] = True
                break
        if not checks["pre_commit"]:
            problems.append("pre-commit fails: " + " ".join(out.split())[-400:])
    tests = [f for f in existing if f.endswith(".py") and TEST_PATH_RE.search(f)]
    checks["tests_changed"] = bool(tests)
    for f in tests:
        r = subprocess.run([sys.executable, "-m", "pytest", "--collect-only", "-q", f], cwd=wt,
                           capture_output=True, text=True, timeout=600,
                           env={**env, "PYTHONPATH": str(wt / package_dir)})
        out = r.stdout + r.stderr
        if r.returncode == 0:
            continue
        missing = re.search(r"No module named '([\w.]+)'", out)
        if missing and not missing.group(1).startswith(package):
            c = subprocess.run([sys.executable, "-m", "py_compile", f], cwd=wt, capture_output=True, text=True,
                               env=env)
            if c.returncode == 0:
                continue
        problems.append(f"{f} does not collect: " + " ".join(out.split())[-300:])
    return problems, checks


@dataclass
class AttemptResult:
    status: str                  # ready / failed / model-unavailable / no-fix / disputed
    reason: str = ""
    record: dict = field(default_factory=dict)
    shadow: dict = field(default_factory=dict)  # the GPT review's last verdict (autofix_shadow.py)


def _is_utf8(data: bytes) -> bool:
    try:
        data.decode()
    except UnicodeDecodeError:
        return False
    return True


def deepen_clone(plans: list[dict]) -> None:
    """Fetch sglang's main back to the oldest failure window of *plans*, once, before the attempts
    start; for another repo's plan (a full clone already), back to the commit its image has.

    ``--shallow-since`` can also make history shorter, so it must not run while
    an agent reads the clone's history.
    """
    dates = [d for p in plans for d in [(p.get("last_pass") or p.get("first_fail") or {}).get("date")
                                        if (p.get("repo") or REPO) == REPO
                                        else (p.get("sglang_ref") or {}).get("date")] if d]
    if dates:
        git(SGLANG_REPO_PATH, "fetch", "-q", "origin", "main", f"--shallow-since={min(dates)}",
            timeout=900, check=False)


def start_attempt(plan: dict, attempt: int, gh: GitHub, base_ref: str = "origin/main",
                  previous: str = "", branch_tag: str = "") -> AttemptResult:
    """Run the fix and review agents and gate the result; ``ready`` carries the patch.

    Runs in the ``fix`` job, which holds no token that can write anywhere; the
    ``publish`` job pushes the patch (``push_and_dispatch()``). The caller has
    run ``ensure_sglang_repo()`` and ``deepen_clone()``; attempts run in
    parallel threads.
    """
    repo = plan.get("repo") or REPO
    source = source_repo_path(repo)
    gh = for_repo(gh, repo)
    sglang_dir = ""
    last_gpt: dict | None = None  # the GPT review's last verdict, recorded with the result

    def done(result: AttemptResult) -> AttemptResult:
        if last_gpt:
            result.shadow = last_gpt
        return result

    # The GPT review comes after the fix agent and the Claude reviewer: an unserved model would lose their work.
    if not gateway_serves(SHADOW_TASK):
        return AttemptResult("model-unavailable", f"the GPT review's model {AGENT_TASKS[SHADOW_TASK].model} is not served")
    with REPO_LOCK:  # `git worktree add` on the shared clone is not safe to run concurrently
        base_sha = git(source, "rev-parse", base_ref).strip()
        wt = create_agent_worktree(f"autofix-{plan['id']}-{attempt}{branch_tag}", base_sha, source=source)
        if repo != REPO and attach_sglang(wt, plan.get("sglang_ref")):
            sglang_dir = SGLANG_REF_DIR
    try:
        if git(wt, "rev-parse", "HEAD").strip() != base_sha:
            raise RuntimeError(f"could not check out {base_sha}")
        context = {"problem.md": render_problem_context(plan, sglang_dir)}
        if repo == REPO:  # the env sglang's AMD CI sets; sgl-amd-mono's runs come with the image
            context["ci-runtime-env.md"] = collect_ci_runtime_env(wt)
        for j in plan["jobs"][:3]:
            # Each file once, and only the segments found: two empty ones joined are "\n\n", which
            # hid the log's tail from R641's agent (Dec 6).
            raw = gh.job_log(j["job_id"])
            text = "\n\n".join(filter(None, (segment_text(raw, f) for f in dict.fromkeys(f for f, _ in plan["tests"])))) \
                or "\n".join(clean_log(raw)[-400:])
            context[f"logs/{j['job_id']}.txt"] = text[-60_000:]
        for j in plan["jobs"][:3]:  # server-side logs that only the run's artifacts hold
            name = parse_job_name(j["job_name"])
            try:
                run_id = run_id_of(j["run_url"])
                # sgl-amd-mono's are per model (`mono-ci-<model>`), its jobs `nightly (<model>)`.
                prefer = name.base if name.rocm or not name.params else name.params[0]
                arts = gh.log_artifacts(run_id, name.rocm, prefer=prefer)
            except Exception as exc:  # the job logs are still there; say what is missing
                log.warning("%s: artifacts of %s unreadable (%s)", plan["id"], j["run_url"], exc)
                continue
            for path, text in arts.items():
                context.setdefault(f"artifacts/{run_id}/{path}", text)
        if plan.get("suspect"):  # often an SGLang PR for an sgl-amd-mono problem
            suspect = plan["suspect"]
            context["suspect-pr.diff"] = for_repo(gh, suspect.get("repo") or REPO).pr_diff(suspect["pr"])[:200_000]
        lp, ff = plan.get("last_pass") or {}, plan.get("first_fail") or {}
        if lp.get("sha") and ff.get("sha"):
            commits = gh.compare(lp["sha"], ff["sha"])
            context["window-commits.md"] = "\n".join(
                f"- {c['sha'][:10]} {c['commit']['message'].splitlines()[0]}" for c in commits[-250:]) or "(none)"
        if previous:
            context["previous-attempt.md"] = previous
        gpt = ShadowReview(plan, wt, base_sha, context)

        feedback = ""
        rejected: list[str] = []  # every rejection of this attempt: a later turn must not undo an earlier fix
        last_review: dict | None = None
        was_workaround = False
        # One revision for what code and the Claude reviewer reject, one for what the GPT review does.
        revised: set[str] = set()
        for turn in (1, 2, 3):
            fix, review, checks, diff, title = None, {}, {}, "", ""
            by = "checks"
            try:
                fix = run_fix_agent(wt, plan, attempt, base_sha, context, feedback)
            except ValueError as exc:  # no report block, bad JSON, missing fields
                problems = [f"report: {exc}"]
            except AgentTimeout as exc:  # R10164 (Dec 19) lost a GPU-checked fix to the timeout
                try:
                    previous = timed_out_text(wt, rejected)
                except Exception as err:  # what it left cannot be read: the timeout stays the reason
                    log.warning("%s attempt %d: what the timed-out agent left is unreadable: %s",
                                plan["id"], attempt, err)
                    previous = ""
                return done(AttemptResult("failed", f"agent or git failed: {exc}"[:300], record={"previous": previous}))
            else:
                if fix.get("status") == "no-fix":  # the reason goes to the daily issue: it may name an owner
                    return done(AttemptResult("no-fix", neutralize_mentions(
                        str(fix.get("reason") or "the agent found no fix it could verify"))[:500]))
                diff = staged_diff(wt)
                files = list(diff_files(diff))
                title = build_title(fix, files) if files else ""
                problems = gate_patch(diff, fix)
                workaround = fix.get("fix_kind") == "workaround" or bool(workaround_signals(diff))
                if workaround and was_workaround:
                    # Told once to fix the cause instead: it is outside sglang, or out of the agent's reach.
                    return done(AttemptResult("no-fix", neutralize_mentions(
                        "a workaround again, which the bot does not open: "
                        + str(fix["pr"].get("workaround") or fix["root_cause"]))[:500]))
                was_workaround = was_workaround or workaround
                if not problems:
                    problems = check_title(title, fix["fix_kind"]) + check_pr_text(fix)
                if not problems:
                    problems, checks = run_checks(wt, files, repo)
                    patch = staged_patch(wt)  # pre-commit may have reformatted
                    diff = patch.decode(errors="replace")
                if not problems:
                    try:
                        review = run_review_agent(wt, plan, fix, diff, title, context, last_review)
                        last_review = review
                    except ValueError as exc:
                        review = {"verdict": "FAIL", "reasons": [f"the review agent's report: {exc}"]}
                    if review["verdict"] != "PASS":
                        problems = [f"review: {r}" for r in review.get("reasons") or ["FAIL"]]
                    else:  # binding: only a fix both reviewers pass is published
                        last_gpt, objections = gpt.review(patch, fix, title, review)
                        last_gpt["turn"] = turn
                        if last_gpt.get("error"):
                            return done(AttemptResult("failed", defang_mentions(
                                "the GPT review did not finish, so the patch the Claude reviewer passed was not "
                                f"judged: {last_gpt['error']}")[:500]))
                        if last_gpt["verdict"] != "PASS":
                            problems, by = [f"GPT review: {o}" for o in objections], "gpt"
            if not problems:
                break
            log.info("%s attempt %d, turn %d rejected: %s", plan["id"], attempt, turn, problems)
            if by in revised and by == "gpt":
                # The Claude reviewer passes what the GPT review still fails after its revision: a person decides.
                checks_given = review.get("checks")
                return done(AttemptResult("disputed", defang_mentions("; ".join(problems))[:500], record={
                    "repo": repo, "base_sha": base_sha, "title": title,
                    "diff": diff[:MAX_DISPUTE_DIFF], "diff_chars": len(diff), "lossy": not _is_utf8(patch),
                    "claude": {"verdict": review.get("verdict", ""),
                               "checks": checks_given if isinstance(checks_given, dict) else {}},
                    "gpt": objections}))
            if by in revised:
                return done(AttemptResult("failed", defang_mentions("; ".join(problems))[:500]))
            revised.add(by)
            rejected += [f"turn {turn}, {p}" for p in problems]
            feedback = "# Rejected\n\n" + "\n".join(f"- {p}" for p in rejected) + "\n"

        final = patch.decode(errors="replace")  # the bytes both reviewers passed, gated once more
        late = gate_patch(final, fix)
        if late:
            return done(AttemptResult("failed", "; ".join(late)[:500]))
        message = f"{title}\n\n{_first_sentence(fix['pr']['motivation'])}\n"
        return done(AttemptResult("ready", record={
            "branch": f"{BRANCH_PREFIX}{branch_tag}{plan['id'].lower()}-{_slug(plan['name'])}",
            "base_sha": base_sha, "fix": fix, "title": title, "message": message,
            "patch": patch, "diff": final[-MAX_STATE_DIFF:],
            "checks": {**checks, "review": review.get("verdict", ""), "gpt_review": last_gpt.get("verdict", "")},
        }))
    except ModelUnavailable as exc:
        return done(AttemptResult("model-unavailable", str(exc)[:300]))
    except RuntimeError as exc:  # the agent failed or timed out, or git did
        return done(AttemptResult("failed", f"agent or git failed: {exc}"[:300]))
    finally:
        with REPO_LOCK:
            if sglang_dir:
                git(SGLANG_REPO_PATH, "worktree", "remove", "--force", str(wt / SGLANG_REF_DIR), check=False)
            remove_agent_worktree(wt, source)


def timed_out_text(wt: Path, rejected: list[str]) -> str:
    """``.ci-context/previous-attempt.md`` after the fix agent ran out of time: the change it had and
    its GPU probes' outputs (``autofix_probe.py`` saves them), each its head and tail, the newest kept
    first, all within ``MAX_PREVIOUS``, which the state keeps."""
    # Everything below is redacted before it is cut, so no cut can split a secret from its marker.
    try:  # as gpu-probe sends it, in an index of its own, without tokens
        patch, unread = worktree_patch(wt, env_without_tokens()), ""
    except Exception as exc:
        patch, unread = b"", f" (unreadable: {exc})"[:200]
    diff = redact_secrets(patch.decode(errors="replace"))
    final = hashlib.sha256(applied_part(patch)[0]).hexdigest()[:12]  # as gpu-probe hashes what the gate applies
    cut = f" (its first {MAX_STATE_DIFF} of {len(diff)} characters)" if len(diff) > MAX_STATE_DIFF else unread
    head = ["# Previous attempt: the fix agent ran out of time before it reported", ""]
    if rejected:  # the latest, which a revision answered
        shown = f" (the last 6 of {len(rejected)})" if len(rejected) > 6 else ""
        head += [f"## Rejected earlier in that attempt{shown}", "",
                 *(f"- {redact_secrets(r)[:300]}" for r in rejected[-6:]), ""]
    head += [f"## Its change when it was stopped, not checked or reviewed{cut}", "",
             "```diff", diff[:MAX_STATE_DIFF] or "(none)", "```", "", "## Its GPU probes, oldest first", ""]
    left = MAX_PREVIOUS - len("\n".join(head)) - 100
    outs = []
    probes_dir = wt / PROBES_DIR
    for f in [] if probes_dir.parent.is_symlink() or probes_dir.is_symlink() else probes_dir.glob("*.out"):
        try:
            st = f.lstat()
        except OSError:
            continue
        if stat.S_ISREG(st.st_mode) and st.st_nlink == 1:  # gpu-probe's own: never a link to another file
            outs.append((st.st_mtime, f))
    probes = []
    for _, out in sorted(outs, reverse=True):
        room = min(3_000, left - 320)
        if room < 500:
            break
        try:  # code the agent ran may still be changing the folder
            with os.fdopen(os.open(out, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)), "rb") as f:
                data = f.read(300_000) if os.fstat(f.fileno()).st_nlink == 1 else b""  # the gate sends ~220 KB
        except OSError:
            continue
        command, _, output = redact_secrets(data.decode(errors="replace").replace("\r\n", "\n")).partition("\n")
        # From the script's own output on: job.sh's lines before it (the node, its models) would fill the
        # head, and the command line names the image.
        output = re.split(r"(?m)^PROBE: ---- output ----$", output, maxsplit=1)[-1].strip()
        if len(output) > room:  # where a probe prints its findings, and how it ended
            output = f"{output[:room // 2]}\n…\n{output[-(room // 2):]}"
        ran = re.search(r"\(patch (\w+)\)", command)  # gpu-probe's hash of the change it sent
        earlier = " (an earlier version of the change)" if ran and ran.group(1) != final else ""
        probes.insert(0, f"`{command[:300]}`{earlier}\n```\n{output}\n```\n")
        left -= len(probes[0]) + 1
    if len(outs) > len(probes):
        probes.insert(0, f"({len(outs) - len(probes)} older probe outputs left out)\n")
    return "\n".join(head + (probes or ["(none)"])) + "\n"


def attach_sglang(wt: Path, ref: dict | None) -> bool:
    """Check SGLang out at ``ref["sha"]`` (the failing image's commit, often abbreviated) into the
    worktree's ``SGLANG_REF_DIR``: an sgl-amd-mono plugin breaks when SGLang moves what it reads,
    and the fix is written against SGLang's new code. False when the commit is not in the clone
    (``deepen_clone()`` fetched back to its date)."""
    if not (ref and ref.get("sha")):
        return False
    full = git(SGLANG_REPO_PATH, "rev-parse", "--verify", "--quiet", f"{ref['sha']}^{{commit}}", check=False).strip()
    if not full:
        log.warning("SGLang %s is not in the clone; the agent works without SGLang's source", ref["sha"])
        return False
    git(SGLANG_REPO_PATH, "worktree", "add", "--detach", str(wt / SGLANG_REF_DIR), full, timeout=600)
    return True


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:40].strip("-") or "fix"


def _first_sentence(text: str) -> str:
    return re.split(r"(?<=[.!?])\s", " ".join(text.split()), maxsplit=1)[0]


def previous_attempt_text(rec: dict, verification: dict, gh: GitHub, plan: dict) -> str:
    """``.ci-context/previous-attempt.md`` for a second attempt after the GPU run failed."""
    gh = for_repo(gh, plan.get("repo") or REPO)
    what = "did not reach the tests" if verification.get("not_run") else "failed"
    lines = [f"# Previous attempt: the GPU re-run {what}", "",
             f"Run: {verification.get('run_url')}", "", "## Failed checks", ""]
    lines += [f"- {r}" for r in [*(verification.get("reasons") or []), *(verification.get("cut_short") or [])]]
    lines += ["", "## The previous change", "", "```diff", rec.get("diff", "")[-15_000:], "```", ""]
    lines += ["## The previous root cause", "", str(rec.get("fix", {}).get("root_cause", "")), ""]
    for r in verification.get("results") or []:
        if not r["status"].startswith("passed"):
            job_id = int(r["job_url"].rstrip("/").rsplit("/", 1)[-1])
            lines += [f"## Log of `{r['file']}` in the run", "", "```",
                      segment_text(gh.job_log(job_id), r["file"])[-30_000:], "```", ""]
    return "\n".join(lines)
