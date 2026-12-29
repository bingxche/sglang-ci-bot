"""What ci-autofix publishes, and the code checks on it: the patch
(``gate_patch()``), the agents' reports, and the PR's title and body,
in sglang's PR template (``render_pr_body()``)."""

import json
import logging
import os
import re
from collections import Counter


import requests

from autofix_ci import job_label
from autofix_ci import job_family
from autofix_config import FIX_PR_STALE_HOURS, MAX_BODY_WORDS, RERUN_WORKFLOW
from autofix_github import GitHub
from autofix_state import hidden_json
from utils import REPO, SGLANG_REPO_PATH, ensure_source_repo

log = logging.getLogger("autofix")


PR_MARKER = "<!-- amd-bot-autofix: {problem} -->"
PR_DATA_PREFIX = "<!-- amd-bot-autofix-data:v1 "
PR_MARKER_RE = re.compile(r"<!-- amd-bot-autofix: (R\d+) -->")


def pr_data(body: str) -> dict:
    """What a bot PR's hidden data marker says it fixes (workflow, jobs, tests, GPU run), or {}."""
    start = (body or "").rfind(PR_DATA_PREFIX)
    if start < 0:
        return {}
    end = body.find(" -->", start)
    try:
        data = json.loads(body[start + len(PR_DATA_PREFIX):end])
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}

# sglang's version pins are in python/pyproject*.toml, sgl-amd-mono's SGLang pin in pyproject.toml.
FORBIDDEN_PATHS = (re.compile(r"^docker/"), re.compile(r"^(?:python/)?pyproject[^/]*\.toml$"),
                   re.compile(r"(^|/)CODEOWNERS$"))
TEST_PATH_RE = re.compile(r"(^|/)tests?/|(^|/)test_[^/]*\.py$")
_SKIP_RE = re.compile(
    r"\bunittest\.skip|\bskipIf\b|\bskipUnless\b|\bpytest\.mark\.skip|\bpytest\.skip\(|\bxfail\b"
    r"|\bskip_tests\b|\bSkipTest\b|\bself\.skipTest\(|@skip\b"
)
# A test that branches on the platform runs less of itself somewhere (R708's CUDA-only guard). Read in
# code only: a mock that names the check in a string (`patch("pkg._is_hip", False)`) is not a branch.
_PLATFORM_RE = re.compile(r"\b_?is_(?:hip|cuda|rocm|npu|xpu)\w*\b|torch\.version\.(?:hip|cuda)|current_platform\.is_\w+")
_STRING_RE = re.compile(r"\"(?:[^\"\\]|\\.)*\"|'(?:[^'\\]|\\.)*'")
# A number that judges a result: in an assertion, a tolerance or threshold (`ACC_THRESHOLD` too, not a
# shift `<<`), or alone on its line as an argument of a call split over lines.
_THRESHOLD_RE = re.compile(r"\bassert|(?<![a-z])(?:atol|rtol|tol|tolerance|threshold|thresh|places|delta|margin)(?![a-z])"
                           r"|(?<![<>])[<>]=?(?![<>])|^\s*[-+]?[\d.]+(?:e[-+]?\d+)?\s*[,)]*\s*$", re.IGNORECASE)


def _code(line: str) -> str:
    """*line* without its string literals and comment."""
    return _STRING_RE.sub('""', line).split("#", 1)[0]
_SUITE_RE = re.compile(r"register_\w*_ci\(|\bsuite\s*=")


def diff_files(diff: str) -> dict[str, dict[str, list[str]]]:
    """``{path: {"added": [...], "removed": [...]}}`` of a unified diff."""
    files: dict[str, dict[str, list[str]]] = {}
    current = None
    for line in diff.splitlines():
        if line.startswith("diff --git "):
            m = re.match(r"^diff --git a/(\S+) b/(\S+)", line)
            current = files.setdefault(m.group(2) if m else line, {"added": [], "removed": []})
        elif current is None or line.startswith(("+++", "---")):
            continue
        elif line.startswith("+"):
            current["added"].append(line[1:])
        elif line.startswith("-"):
            current["removed"].append(line[1:])
    return files


def workaround_signals(diff: str) -> list[str]:
    """Why the patch looks like a workaround (skip, xfail, a looser threshold, a moved test)."""
    signals = []
    for path, change in diff_files(diff).items():
        is_test = bool(TEST_PATH_RE.search(path))
        # A line the patch only moved (re-indented under a `with patch(...)`, say) is not new: as many
        # added copies of a line as removed ones.
        moved = Counter(r.strip() for r in change["removed"])
        new = []
        for a in change["added"]:
            if moved[a.strip()]:
                moved[a.strip()] -= 1
            else:
                new.append(a)
        for line in new:
            if _SKIP_RE.search(line):
                signals.append(f"{path}: adds a skip/xfail")
                break
        if is_test and any(_PLATFORM_RE.search(_code(line)) for line in new):
            signals.append(f"{path}: adds a platform check to a test")
        if is_test:
            shape = lambda s: re.sub(r"\d+(?:\.\d+)?(?:e-?\d+)?", "N", s.strip())  # noqa: E731
            removed = {shape(r) for r in change["removed"] if re.search(r"\d", r)}
            if any(shape(a) in removed for a in new if re.search(r"\d", a) and _THRESHOLD_RE.search(_code(a))):
                signals.append(f"{path}: changes a threshold or expected number in a test")
            if any(_SUITE_RE.search(r) for r in change["removed"]):
                signals.append(f"{path}: changes which CI suite runs a test")
    return list(dict.fromkeys(signals))


def gate_patch(diff: str, fix: dict) -> list[str]:
    """Code checks on the patch before it goes anywhere; [] when it passes."""
    problems = []
    files = list(diff_files(diff))
    if not files:
        return ["the agent changed nothing"]
    forbidden = [f for f in files if any(p.search(f) for p in FORBIDDEN_PATHS)]
    if forbidden:
        problems.append(f"touches paths autofix may not change: {', '.join(forbidden)}")
    if any(f.startswith(".ci-context/") for f in files):
        problems.append("includes .ci-context files")
    junk = [f for f in files if re.search(r"(^|/)(__pycache__|\.pytest_cache)/|\.pyc$", f)]
    if junk:
        problems.append(f"includes build or cache files: {', '.join(junk[:5])}")
    # The bot opens no workaround PRs (repo owner, 2026-12-16): a skip or a looser check hides the
    # failure from the people who must fix it, and R708's skip dropped coverage on every non-CUDA platform.
    signals = workaround_signals(diff)
    if fix.get("fix_kind") == "workaround" or signals:
        problems.append("a workaround" + (" (" + "; ".join(signals) + ")" if signals else "")
                        + ", which the bot does not open: if only the test is wrong, fix it so it keeps what it"
                        " covers on every platform; if the cause is outside sglang, report no-fix naming its owner")
    return problems


PR_TYPES = ("Feat", "Fix", "Refactor", "Perf", "Doc", "Test", "CI", "Chore")
# sgl-project/sglang .github/workflows/pr-title.yml; the hardware tag is always AMD here.
TITLE_RE = re.compile(
    r"^\[(" + "|".join(PR_TYPES) + r")\] (?:\[([A-Za-z0-9][A-Za-z0-9._+-]*)\] )?"
    r"[A-Za-z0-9]+(?:[._/-][A-Za-z0-9]+)*: \S(?:[^\r\n]*\S)?$"
)
CONFIDENCE_LABELS = ("FACT", "HIGH", "MEDIUM", "LOW", "SPECULATION")
_FIX_BLOCK_RE = re.compile(r"^```json[ \t]+autofix[ \t]*\n", re.MULTILINE)
_REVIEW_BLOCK_RE = re.compile(r"^```json[ \t]+autofix-review[ \t]*\n", re.MULTILINE)


def last_block(text: str, opening: re.Pattern, what: str):
    """The JSON value of the last block *opening* starts, stray closing brackets after it ignored:
    three of R678's four fix reports (Dec 10) closed their object with one brace too many. The
    block must then close on its own line; no earlier block stands in for a broken last one."""
    starts = [m.end() for m in opening.finditer(text or "")]
    if not starts:
        raise ValueError(f"no ```{what}``` block in the agent's report")
    body = text[starts[-1]:].lstrip()
    value, end = json.JSONDecoder().raw_decode(body)
    rest, fence, after = body[end:].partition("```")
    if not (fence and re.fullmatch(r"[\s}\]]*", rest) and re.match(r"[ \t]*(?:\n|$)", after)):
        raise ValueError(f"the ```{what}``` block does not close right after its JSON value")
    return value


def parse_fix_report(text: str) -> dict:
    """The agent's ``autofix`` block, checked; raises ValueError naming what is wrong."""
    fix = last_block(text, _FIX_BLOCK_RE, "json autofix")
    if not isinstance(fix, dict):
        raise ValueError("the autofix block is not a JSON object")
    if fix.get("status") == "no-fix":
        return fix
    missing = [k for k in ("root_cause", "confidence", "fix_kind", "why_minimal", "tests",
                           "cuda_impact", "pr") if not fix.get(k)]
    if missing:
        raise ValueError(f"autofix block lacks {', '.join(missing)}")
    if fix["fix_kind"] not in ("root-cause", "workaround"):
        raise ValueError(f"fix_kind {fix['fix_kind']!r} is not root-cause or workaround")
    if str(fix["confidence"]).strip("[]`").upper() not in CONFIDENCE_LABELS:
        raise ValueError(f"confidence {fix['confidence']!r} is not a confidence label")
    pr = fix["pr"]
    need = ["scope", "title", "motivation", "modifications", "accuracy", "speed"]
    missing = [k for k in need if not str(pr.get(k) or "").strip()]
    if missing:
        raise ValueError(f"autofix block's pr lacks {', '.join(missing)}")
    return fix


def parse_review(text: str) -> dict:
    review = last_block(text, _REVIEW_BLOCK_RE, "json autofix-review")
    if not isinstance(review, dict) or review.get("verdict") not in ("PASS", "FAIL"):
        raise ValueError("the review block has no PASS/FAIL verdict")
    return review


def pr_type(files: list[str]) -> str:
    """``Fix`` for product code, ``Test`` for tests only, ``CI`` for workflows and CI scripts only."""
    if all(f.startswith((".github/", "scripts/ci/")) for f in files):
        return "CI"
    if all(TEST_PATH_RE.search(f) or f.startswith((".github/", "scripts/ci/")) for f in files):
        return "Test"
    return "Fix"


def build_title(fix: dict, files: list[str]) -> str:
    pr = fix["pr"]
    scope = re.sub(r"[^A-Za-z0-9._/-]+", "-", str(pr["scope"]).strip()).strip("-._/")
    text = " ".join(str(pr["title"]).split())
    return f"[{pr_type(files)}] [AMD] {scope}: {text}"


def check_title(title: str, fix_kind: str) -> list[str]:
    problems = []
    m = TITLE_RE.match(title)
    if not m or title != title.strip() or m.group(2) != "AMD":
        problems.append(f"title {title!r} fails the sglang PR title check")
    text = title.split(": ", 1)[-1]
    return problems


def count_words(markdown: str) -> int:
    """Words of prose: code blocks, URLs and HTML comments are not counted."""
    text = re.sub(r"```.*?```", " ", markdown, flags=re.DOTALL)
    text = re.sub(r"<!--.*?-->", " ", text, flags=re.DOTALL)
    text = re.sub(r"\]\([^)]*\)", "]", text)
    text = re.sub(r"https?://\S+", " ", text)
    return len(re.findall(r"[A-Za-z0-9][\w'.-]*", text))


def check_pr_text(fix: dict) -> list[str]:
    """Checks on the agent's PR prose (R4: code checks what it can count)."""
    pr = fix["pr"]
    problems = []
    motivation = str(pr["motivation"])
    if not re.search(r"\[(?:" + "|".join(CONFIDENCE_LABELS) + r")\]", motivation):
        problems.append("Motivation names no confidence label for the root cause")
    if not re.search(r"would be wrong if", motivation, re.IGNORECASE):
        problems.append("Motivation does not end with 'This would be wrong if …'")
    prose = "\n".join(str(pr.get(k) or "") for k in
                      ("motivation", "modifications", "accuracy", "speed"))
    words = count_words(prose)
    if words > MAX_BODY_WORDS:
        problems.append(f"the PR text has {words} words (aim for about 250; at most {MAX_BODY_WORDS})")
    if re.search(r"(?<![\w-])R\d+(?![\w-])|\bcluster\b|\blane\b|\bleg\b", prose):
        problems.append("the PR text uses the bot's internal words (R123, cluster, leg, lane)")
    if re.search(r"(?<![\w`])@[A-Za-z0-9]", prose):
        problems.append("the PR text @-mentions someone")
    return problems


def template_sections(template: str) -> list[str]:
    return re.findall(r"^## (.+?)\s*$", template, re.MULTILINE)


def render_pr_body(template: str, plan: dict, fix: dict, verification: dict, checks: dict,
                   head_sha: str = "") -> str:
    """The sglang PR template with every section kept and filled in; ``## Test plan`` added."""
    pr = fix["pr"]
    ff = plan.get("first_fail") or {}
    jobs = plan["jobs"]
    job_links = ", ".join(f"[`{job_label(j['job_name'])}`]({j['run_url']}/job/{j['job_id']})"
                          for j in jobs[:6])
    if len(jobs) > 6:
        job_links += f" and {len(jobs) - 6} more"
    runs = plan.get("failing_runs") or 1
    since = (f"since [{ff['date']}]({ff['run_url']}), {runs} scheduled run{'s' if runs != 1 else ''} in a row"
             if ff.get("date") else "in the latest scheduled runs")
    motivation = f"{pr['motivation'].strip()}\n\nFailing on `main` {since}: {job_links}."
    stalled = plan.get("stalled_fix_prs") or []
    if stalled:
        links = ", ".join(f"#{n}" for n in stalled)
        many = len(stalled) > 1
        motivation += (f"\n\nThe CI report lists {links} as a fix for this failure, but {'they were' if many else 'it was'} "
                       f"opened before the test broke and {'have' if many else 'has'} not merged in over "
                       f"{FIX_PR_STALE_HOURS} hours.")
    modifications = pr["modifications"].strip()
    accuracy = pr["accuracy"].strip()
    if verification.get("accuracy_lines"):
        accuracy += "\n\n```\n" + "\n".join(verification["accuracy_lines"]) + "\n```"
    speed = pr["speed"].strip()
    if verification.get("speed_lines"):
        speed += "\n\n```\n" + "\n".join(verification["speed_lines"]) + "\n```"
    test_plan = render_test_plan(plan, verification)
    filled = {"Motivation": motivation, "Modifications": modifications,
              "Accuracy Tests": accuracy, "Speed Tests and Profiling": speed}

    out: list[str] = []
    section = ""
    checklist_item = 0
    for line in template.splitlines():
        heading = re.match(r"^## (.+?)\s*$", line)
        if heading:
            if section in filled:
                out += ["", filled[section], ""]
            if heading.group(1) == "Accuracy Tests":
                out += ["## Test plan", "", test_plan, ""]
            section = heading.group(1)
            out.append(line)
            continue
        if section == "Checklist" and line.startswith("- [ ] "):
            ticked = (checklist_item == 0 and checks.get("pre_commit")) or \
                     (checklist_item == 1 and checks.get("tests_changed"))
            if ticked:
                line = "- [x] " + line[len("- [ ] "):]
            checklist_item += 1
        out.append(line)
    if section in filled:
        out += ["", filled[section]]
    recipe = plan["recipe"]
    data = {"problem": plan["id"], "repo": plan.get("repo") or REPO, "fix_kind": fix["fix_kind"],
            "workflow": recipe["workflow"],
            "families": recipe["families"], "ref_input": recipe.get("ref_input", ""),
            "gpu": recipe.get("gpu", ""), "tests": plan["tests"], "run_id": verification.get("run_id"),
            "head_sha": head_sha, "review": checks.get("review", ""),
            # A job each test failed in: the check compares its log with the re-run's (`verify_run()`).
            "failed_in": [[*t, j["job_id"]] for j in plan.get("jobs") or [] for t in j.get("tests") or []],
            # Where the failure was: the post-merge check reads that workflow's scheduled runs.
            "failed": {"workflow": next((j["workflow"] for j in plan.get("jobs") or [] if j.get("workflow")),
                                        recipe["workflow"]),
                       "families": sorted({job_family(j["job_name"]) for j in plan.get("jobs") or []})
                       or recipe["families"]}}
    out += [
        "",
        "---",
        "Opened by the AMD CI bot after the scheduled AMD CI job above failed on `main`; "
        "the fix was re-run on AMD GPUs before this PR was opened.",
        "",
        "🤖 Generated with [Claude Code](https://claude.com/claude-code)",
        "",
        PR_MARKER.format(problem=plan["id"]),
        f"{PR_DATA_PREFIX}{hidden_json(data)} -->",
    ]
    return "\n".join(out).strip() + "\n"


def render_test_plan(plan: dict, verification: dict) -> str:
    run_url = verification.get("run_url", "")
    lines = [(f"Re-ran the failing tests alone on this commit on AMD GPUs, with sglang's rerun-test: [run]({run_url})."
              if plan["recipe"]["workflow"] == RERUN_WORKFLOW else
              f"Re-ran the failing job on this branch on AMD GPUs: [{plan['recipe']['workflow']} run]({run_url}).")
             if run_url else "Not re-run yet.", ""]
    if verification.get("results"):
        lines += ["| Test | `main` | This PR |", "|---|---|---|"]
        for r in verification["results"]:
            before = f"[failed]({r['before_url']})" if r.get("before_url") else "failed"
            lines.append(f"| `{r['file']}::{r['func']}` | {before} | [{r['status']}]({r['job_url']}) |")
    if verification.get("unrelated"):
        lines += ["", "Also failed in the same job(s), unrelated to this change: "
                  + ", ".join(f"`{f}`" for f in verification["unrelated"]) + "."]
    return "\n".join(lines)


def notify_slack(repo: str, number: int, title: str) -> None:
    """One best-effort post per new PR. Never log webhook URLs or request exceptions."""
    url = f"https://github.com/{repo}/pull/{number}"
    if os.getenv("AUTOFIX_SLACK_MODE") != "live":
        log.info("Slack dry run: CI autofix ready for review %s", url)
        return
    webhook = os.getenv("AUTOFIX_SLACK_WEBHOOK_URL")
    if not webhook:
        log.warning("Slack alert skipped: missing webhook for %s", url)
        return

    # Only code supplies Slack markup. Keep the generated title in a plain text block.
    link = f"CI autofix ready for review: <{url}|{repo}#{number}>"
    payload = {
        "text": link,
        "blocks": [
            {"type": "section", "text": {"type": "mrkdwn", "text": link}},
            {"type": "section", "text": {"type": "plain_text", "text": title[:3000]}},
        ],
        "unfurl_links": False,
        "unfurl_media": False,
    }
    try:
        response = requests.post(webhook, json=payload, timeout=5, allow_redirects=False)
    except requests.RequestException:
        log.warning("Slack request failed for %s", url)
        return
    if response.status_code != 200 or response.text.strip() != "ok":
        log.warning("Slack alert rejected for %s (HTTP %s)", url, response.status_code)


def open_pr(plan: dict, rec: dict, verification: dict, gh: GitHub, template: str) -> dict:
    """Open the PR, ready for review since the fix passed on AMD GPUs, unless an earlier tick already did (R8)."""
    pr = gh.pr_for_branch(rec["branch"], rec["head_sha"])
    if not pr:
        body = render_pr_body(template, plan, rec["fix"], verification, rec["checks"], rec["head_sha"])
        pr = gh.create_pr(rec["title"], body, rec["branch"])
        notify_slack(gh.repo, pr["number"], rec["title"])
    # sglang runs no PR tests without run-ci and an approval of the head commit; the PR's author
    # (bingxche, with write access) gives both with this command. A failure raises, so the next
    # tick finds the PR without run-ci and asks again.
    labels = {label["name"] for label in pr.get("labels") or []}
    if gh.repo == REPO and pr.get("state", "open") == "open" and "run-ci" not in labels:
        gh.comment(pr["number"], "/tag-and-rerun-ci")
    return pr


def pr_template(repo: str = REPO) -> str:
    """*repo*'s PR template, from its clone (sglang's is made by ``ensure_sglang_repo()``)."""
    root = SGLANG_REPO_PATH if repo == REPO else ensure_source_repo(repo)
    return (root / ".github" / "pull_request_template.md").read_text(encoding="utf-8")
