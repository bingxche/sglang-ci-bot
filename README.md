# sglang-ci-bot

The AMD CI bot for [sglang](https://github.com/sgl-project/sglang). It watches AMD CI, explains failures, names the PRs that broke it, and reviews PRs on request. It posts as **[amd-bot](https://github.com/amd-bot)**. The analysis is done by Claude Code agents running on self-hosted runners that reach Claude through the AMD LLM Gateway.

This README is the map of the repo: what each part does and why. Implementation details live in the code it links to. If you read only two sections, read [The big picture](#1-the-big-picture) and [Design rules](#3-design-rules). **Changing the repo, by hand or with an AI tool?** Read [Changing this repo](#changing-this-repo) first.

**Contents**

1. [The big picture](#1-the-big-picture)
2. [Feature map](#2-feature-map)
3. [Design rules](#3-design-rules) · [Hidden markers](#hidden-markers-where-the-state-lives) · [Changing this repo](#changing-this-repo)
4. [How an agent runs](#4-how-an-agent-runs)
5. [Features](#5-features): [CI monitor and daily report](#51-ci-monitor-and-the-daily-report) · [Suspect PR comments](#52-suspect-pr-comments) · [Failure Trackers](#53-failure-trackers) · [PR commands](#54-pr-commands-the-comment-watcher) · [PR review](#55-pr-review) · [PR CI status](#56-pr-ci-status-check) · [On-demand analysis](#57-on-demand-analysis) · [Coverage audit](#58-coverage-exclusion-audit) · [CI autofix](#59-ci-autofix) · [CI ledger](#510-ci-ledger-shadow)
6. [Operations](#6-operations)
7. [Reference](#7-reference)

---

## 1. The big picture

Each feature is one lane. The bold box on the left says what it is for; the rest reads left to right: what starts it, which workflow runs, where the LLM is used, what code checks it, and where the result goes.

![The bot's features as lanes: trigger → workflow → LLM agents → code gate → output](docs/architecture.png)

<sub>Source: [`docs/architecture.mmd`](docs/architecture.mmd) (Mermaid). After editing it, re-render the image with [`docs/render-diagram.sh`](docs/render-diagram.sh); `tests/test_readme.py` fails if the image is older than its source.</sub>

**Colors.** 🔵 trigger · ⬜ GitHub Actions workflow · 🟧 LLM agents · 🟩 deterministic code · 🟪 where results go.

**The one pattern to notice.** Wherever a result leaves this repo, a green box stands between the orange LLM and the purple output: the LLM proposes, and code decides what gets out. That is design rules [R2](#r2) and [R4](#r4) in picture form. Lane ⑥ has two: code picks what the agents work on, and code checks the patch and the GPU re-run before anything is published. Lanes ① and ④ write straight from an agent, but only into this repo's own issues. **Lane ② is the known exception:** the PR review posts the agent's text without a code gate (see R2).

Three more things the picture does not show:

- **Everything runs on the self-hosted runner containers** (`runner/`), because only they can reach the LLM gateway. The work runs as GitHub Actions jobs of this repo, plus two loops on runner-1: the hourly CI-monitor timer, and the comment watcher behind lanes ② and ③.
- **Every agent goes through one function**, [`claude_code_analyze()`](scripts/utils.py). Agents get their instructions from files under [`agent/`](agent/), never from strings in Python ([§4](#4-how-an-agent-runs)).
- **The CI ledger is not drawn yet.** After each CI-monitor run it records by code every failed job and the tests it failed, and, when `DAILY_SUMMARY_SOURCE` asks for it, renders the daily summary from those facts and a notes agent's structured interpretation; by default that summary goes to a separate shadow issue and the daily issue keeps the agent-written one. It gets its lane when the daily issue switches to it ([§5.10](#510-ci-ledger-shadow)).
- **The daily issue is also state.** The summary and the `finalize` steps of lane ①, and lane ⑥, read the analyses back from it; lane ⑥ also keeps its own state there. Runners keep nothing that matters.

---

## 2. Feature map

| Feature | Trigger | Workflow → script | Agent tasks | Writes to |
|---|---|---|---|---|
| [CI monitor and daily report](#51-ci-monitor-and-the-daily-report) | runner-1, hourly | [`ci-monitor.yml`](.github/workflows/ci-monitor.yml) → [`monitor_ci.py`](scripts/monitor_ci.py), [`daily_cross_workflow_summary.py`](scripts/daily_cross_workflow_summary.py), [`order_daily_comments.py`](scripts/order_daily_comments.py), [`runner_health.py`](scripts/runner_health.py), [`auto_rerun.py`](scripts/auto_rerun.py) | Job Failure Analysis, Cross-Job Summary, Cross-Run Pattern Analysis, Daily Cross-Workflow Summary | Daily issue in this repo |
| [Suspect PR comments](#52-suspect-pr-comments) | `finalize` job of the CI monitor | [`suspect_pr_comments.py`](scripts/suspect_pr_comments.py) | — | Comments on merged sglang and radixark/miles PRs; a log comment on the daily issue |
| [Failure Trackers](#53-failure-trackers) | `finalize` job of the CI monitor | [`failure_tracker.py`](scripts/failure_tracker.py) | Failure Tracker Data | One issue per tracked workflow on sgl-project/sglang |
| [PR commands](#54-pr-commands-the-comment-watcher) | `@amd-bot …` on a sglang PR | runner-1 daemon + [`comment-watcher.yml`](.github/workflows/comment-watcher.yml) → [`watch_comments.py`](scripts/watch_comments.py) | — | Dispatches the two workflows below; help replies |
| [PR review](#55-pr-review) | `@amd-bot review` | [`pr-review.yml`](.github/workflows/pr-review.yml) → [`review_pr.py`](scripts/review_pr.py) | PR Code Review | One comment on the sglang PR |
| [PR CI status](#56-pr-ci-status-check) | `@amd-bot ci-status` | [`ci-status-check.yml`](.github/workflows/ci-status-check.yml) → [`check_ci_for_pr.py`](scripts/check_ci_for_pr.py), [`ci_evidence.py`](scripts/ci_evidence.py), [`ci_verdicts.py`](scripts/ci_verdicts.py), [`suggested_tests.py`](scripts/suggested_tests.py) | PR CI Status Check | One comment on the sglang PR |
| [On-demand analysis](#57-on-demand-analysis) | Actions tab, paste a run/job URL | [`analyze-ci.yml`](.github/workflows/analyze-ci.yml) → [`analyze_url.py`](scripts/analyze_url.py) | Job Failure Analysis, Cross-Job Summary | An `[Analyze]` issue in this repo |
| [Coverage audit](#58-coverage-exclusion-audit) | Mondays 16:07 UTC | [`coverage-audit.yml`](.github/workflows/coverage-audit.yml) (code lives in ROCm/sglang-ci) | its own prompt, in ROCm/sglang-ci | A PR merged into ROCm/sglang-ci |
| [CI ledger (shadow)](#510-ci-ledger-shadow) | after each CI-monitor run; with `DAILY_SUMMARY_SOURCE=ledger`, inside it before finalize | [`ci-ledger.yml`](.github/workflows/ci-ledger.yml) (or the `ledger` and `summary` jobs of [`ci-monitor.yml`](.github/workflows/ci-monitor.yml)), [`ledger-summary.yml`](.github/workflows/ledger-summary.yml) → [`ledger.py`](scripts/ledger.py), [`job_results.py`](scripts/job_results.py), [`ledger_render.py`](scripts/ledger_render.py); [`ledger_compare.py`](scripts/ledger_compare.py) by hand | Daily Summary Notes (with `DAILY_SUMMARY_SOURCE` `shadow` or `ledger`) | The `ledger` branch of this repo; the summary in a `[CI Ledger]` shadow issue, or in the daily issue |
| [CI autofix](#59-ci-autofix) | after each CI-monitor tick | [`ci-autofix.yml`](.github/workflows/ci-autofix.yml) → [`autofix.py`](scripts/autofix.py) and its `autofix_*.py` modules | CI Autofix, CI Autofix Review, CI Autofix Shadow Review (GPT, records only) | `bingxche/autofix-*` branches and PRs on sgl-project/sglang, as bingxche; a log comment and a comment on the bot's open PRs on the daily issue |

Supporting code:
- [`utils.py`](scripts/utils.py): GitHub helpers, the agent harness, worktrees, log parsing.
- [`ensure_daily_issue.py`](scripts/ensure_daily_issue.py): creates the daily issue.
- [`eval_ci_status.py`](scripts/eval_ci_status.py): scores CI-status replays.
- [`validate_live.py`](scripts/validate_live.py): runs any use case on a runner without writing to GitHub.
- [`check_pr_rules.py`](scripts/check_pr_rules.py) with [`pr-checks.yml`](.github/workflows/pr-checks.yml): enforce the [rules for changes](#changing-this-repo) on every PR.
- [`autofix_audit.py`](scripts/autofix_audit.py): checks CI autofix against its done criteria: dispatch-recipe coverage, every bot PR, and every hour of autofix state.

---

## 3. Design rules

The decisions everything else follows, grouped by what they protect. Each has a stable ID, so a PR can say which rules it touches. Each also says **why** it exists and **what keeps it true**; rules kept only by review are marked *review only*.

### Safety: what the bot can touch

<a id="r1"></a>**R1. Agents read; code writes.**
- Every agent works in its own git worktree, at the exact commit under study, and loads no settings from that checkout (`--setting-sources user`). Developer skills are disabled.
- Its environment carries no posting token, and only a read-only one when `AGENT_GH_TOKEN` is set. The CI autofix agents get no GitHub token at all.
- Only Python code writes to GitHub.
- One agent starts GPU jobs: the CI Autofix agent's `gpu-probe` runs a script it wrote on one Crusoe MI355X (repo owner's decision, 2026-12-07). The key can run nothing but [`gate.sh`](runner/crusoe-probe/gate.sh), from the runner host only, and the gate, not the agent, decides whether a probe may start ([GPU probes](#gpu-probes)).
- One agent edits files: the CI Autofix agent changes its own worktree, with an allowlist of tools (read, edit, `pytest`, `pre-commit`, read-only git, `gpu-probe`) and every other tool call denied. Code commits that change, pushes the branch, re-runs the job and opens the PR, in a separate job that runs no agent and is the only one holding `AUTOFIX_TOKEN`: code an agent runs (a test it wrote) can read its parent processes' environment, so stripping a token from the agent's own environment is not enough.

*Why:* agents read text anyone can write (PR diffs, logs, a PR's own `.claude/settings.json`, whose hooks once could run on our runners). *Kept by:* [`tests/test_agent_tasks.py`](tests/test_agent_tasks.py) (CLI flags), [`tests/test_ci_verdicts.py`](tests/test_ci_verdicts.py) (agent environment), [`tests/test_autofix.py`](tests/test_autofix.py) (autofix tools and environment).

<a id="r2"></a>**R2. Every write outside this repo passes a code gate.**
- New writers start in dry-run behind a repository variable. **CI autofix is the exception**: the repo owner chose to run it live from the start (2026-11-09). In its place: `AUTOFIX_MODE=off` stops it at once; at most `AUTOFIX_MAX_PER_HOUR` problems start per hour; it opens a PR (and asks for that PR's sglang CI) only after the failing tests passed on AMD GPUs; hidden markers keep it from repeating itself; `AUTOFIX_RERUN_TEST=off` makes it re-run whole jobs again instead of sglang's rerun-test.
- Posts are capped per tick and made at most once per PR (hidden markers).
- The bot @-mentions only the person who ran a command, and on a suspect PR comment the people who made that PR: its author, plus a cc to whoever merged it, its co-authors and its reviewers (bots dropped, at most [`MAX_CC`](scripts/suspect_pr_comments.py)), so a break reaches someone even when the author is away. One more: CI autofix's queue notice on the daily issue mentions the owner of its switch ([`NOTIFY_USER`](scripts/autofix_config.py)).

*Why:* a wrong comment on someone else's PR costs trust that is hard to win back. *Kept by:* [`tests/test_suspect_pr_comments.py`](tests/test_suspect_pr_comments.py), [`tests/test_autofix.py`](tests/test_autofix.py).

**Known gap:** `@amd-bot review` posts the review agent's text as it is, with no code check in between. Closing it (code checks plus verifier agents on every finding) is an open proposal.

<a id="r3"></a>**R3. People decide.** The bot reports, attributes and suggests triage steps. It never approves, merges, prioritizes or reruns sglang work. Four automated writes go further:
- the coverage audit merges, into ROCm/sglang-ci, exclusion entries that code validated and tested;
- CI autofix opens PRs on sglang, and on sgl-amd-mono for its nightly, ready for review, since each fix already passed the failing tests on AMD GPUs (repo owner's decision, 2026-12-06). It never merges them or requests reviewers itself; GitHub requests the CODEOWNERS of the changed files, as for any ready PR. The jobs it re-runs are on its own branches, or its own commit in the `pr_head_sha` of sglang's rerun-test.yml, which runs only the failing tests (repo owner's decision, 2026-12-17).
- CI autofix comments `/tag-and-rerun-ci` on the sglang PRs it opened, which adds `run-ci` and approves their head commit for PR tests (repo owner's decision, 2026-12-09): sglang runs no PR tests without both, and #55822 and #56200 sat for days with only a red `pr-test-finish`. Only on its own PRs, as their author, and only until the PR has `run-ci`.
- [auto-rerun](#auto-rerun) re-runs the failed jobs of a scheduled sglang run once, and only when code (log patterns, no agent) finds a transient network or infrastructure error. A run with any real failure among several transient ones is left alone.

*Why:* priority and merging need context the bot does not have. *Kept by:* review only.

### Truthfulness: what the bot says

<a id="r4"></a>**R4. The LLM judges; code decides and keeps state.** An agent finds and explains. Plain Python decides what is published and keeps every piece of state. For example:
- an agent names a suspect PR, and [`check_suspect()`](scripts/suspect_pr_comments.py) decides whether to comment;
- an agent extracts tracker rows, and [`merge_state()`](scripts/failure_tracker.py) owns `first_seen`;
- an agent gives CI-status verdicts, and [`ci_verdicts.validate()`](scripts/ci_verdicts.py) checks them against the evidence;

*Why:* models are good at reading logs and code, and unreliable at counting, remembering dates and following thresholds. *Kept by:* the tests of each of those functions.

<a id="r5"></a>**R5. Claims carry evidence.** The Ground Rules in [`agent/ground-rules.md`](agent/ground-rules.md) bind every task:
- analysis is at the test-file and test-function level;
- every commit SHA is verified, and every SHA, PR and job is a link;
- every causal claim has a confidence label (`FACT` … `SPECULATION`) and lists its disconfirming evidence;
- an in-flight fix PR is looked up before a fix is suggested;
- only completed runs count in trends. CI autofix's "fails for sure" ([§5.9](#59-ci-autofix)) also reads runs still running, but only their finished jobs.

*Why:* an unsupported claim sends engineers chasing the wrong cause. *Kept by:* the verification steps of R4 where output is published; review only elsewhere.

<a id="r6"></a>**R6. Fail closed.** Agent mode never falls back to a single-shot API call. When an agent fails, the bot publishes an "agent did not work" notice ([`agent_failure_notice()`](scripts/utils.py)) where the output would have gone, and the job fails. A verification step that cannot finish blocks posting.

*Why:* a confident shallow answer is worse than an honest "not available". *Kept by:* [`tests/test_agent_failures.py`](tests/test_agent_failures.py).

### Sustainability: how the repo stays understandable

<a id="r7"></a>**R7. Instructions live only in [`agent/`](agent/).** Python prompts are data: a `Task:` line plus metadata. Methodology and output format live in `agent/tasks/<task>.md`, and rules for every task in `agent/ground-rules.md`. [`AGENT_TASKS`](scripts/utils.py) maps each task to its file and model.

*Why:* behavior can then be reviewed as prose, in one place. *Kept by:* [`tests/test_agent_tasks.py`](tests/test_agent_tasks.py).

<a id="r8"></a>**R8. State lives on GitHub; runners are disposable; writes are idempotent.** Comments and issues carry [hidden markers](#hidden-markers-where-the-state-lives), so any tick can be re-run, any runner can take any job, and a host can be rebuilt from scratch.

*Why:* the runners are containers on one machine that gets rebuilt. *Kept by:* each feature's tests (re-runs, dedup).

<a id="r9"></a>**R9. Cost is bounded.**
- Every agent run has a turn limit and a timeout.
- Every fan-out has a cap: agents per matrix job, reviewers, findings verified, suspects verified per tick, autofix problems started per hour (each at most two attempts and two GPU runs).
- Every task's model is chosen for its stakes (most use the default model; `AGENT_TASKS` can give one a cheaper model), and every task runs at effort `xhigh`. The CI autofix tasks are pinned at effort max, the fix and review agents to Opus 5.5 1M and the shadow review to `gpt-6.3-astra`: `AGENT_MODEL_<TASK>` cannot change them, and they never fall back to another model ([R6](#r6)). The shadow review adds a GPT agent's three stages per attempt, each with a turn limit and at most one follow-up for its block, all within one timeout, and only when a patch reached the Claude reviewer.

*Why:* one loop without a bound spends the team's gateway quota. *Kept by:* review only. The limits are in the [environment variables](#environment-variables) table.

<a id="r10"></a>**R10. Agent changes are measured on real data.** A change to an agent's instructions or model is run on real inputs before merge, with [`validate_live.py`](scripts/validate_live.py), a CI-status replay, or a linked run, and the PR says how.

*Why:* a prompt has no compiler; its only test is its output. *Kept by:* the `Validated:` line that [`check_pr_rules.py`](scripts/check_pr_rules.py) requires.

<a id="r11"></a>**R11. This README is the map.** A change in behavior updates the matching section in the same PR. *Kept by:*
- [`tests/test_readme.py`](tests/test_readme.py): links, function names and lists match the code, and every script, workflow, agent task and environment variable is mentioned;
- [`check_pr_rules.py`](scripts/check_pr_rules.py): a behavior change without a README change fails.

### Hidden markers (where the state lives)

| Marker | Where | Meaning |
|---|---|---|
| `<!-- processed_job_ids: … -->` | each workflow's comment on the daily issue | jobs already analysed today; not analysed again |
| `<!-- ci-monitor-part: i/n -->` | workflow comments | a report split over several comments (60 KB limit) |
| `<details data-job-id data-run-url data-started-at>` | inside workflow comments | one per-job analysis; the only thing [`parse_job_analyses_from_comment()`](scripts/monitor_ci.py) reads back |
| `<!-- daily-cross-workflow-summary:start/end -->` | daily issue body | the summary, pinned above all comments |
| `<!-- ci-monitor-runner-health:start/end -->` | daily issue body, above the summary | the Runner health section, rewritten every tick |
| `<!-- ci-monitor-job-clusters:v1 … -->`, `<!-- ci-monitor-suspect-prs:v1 … -->` | inside the summary | job → cluster map and suspect PRs, for the finalize steps |
| `<!-- R386 -->`, `<!-- next-free-id: R387 -->` | inside the summary, at each problem's heading or row, and in its footer | the problem (cluster) IDs, which the summary keeps out of its visible text; the day's later summaries and tomorrow's reuse them |
| `<!-- ci-monitor-cross-run-summary: <wf> -->` | daily issue | a workflow's cross-run comment |
| `<!-- ci-monitor-suspect-pr-log -->` | daily issue | every suspect decision this tick, and why |
| `<!-- amd-bot-suspect-pr:<cluster> -->`, `<!-- amd-bot-suspect-fix:<pr> -->` | sglang PRs | a suspect comment / a fix-review request was posted |
| `<!-- ci-failure-tracker-state: … -->` | Failure Tracker issue body | version-3 state: `first_seen`, `last_seen` and failing scheduled runs of each failure seen in the last 30 days, a one-line archive of older ones, and each recent run's ROCm image; stored as zlib + base64 after `z:` ([`STATE_ZLIB`](scripts/failure_tracker.py)), plain JSON in older bodies |
| 🚀 reaction by amd-bot | the `@amd-bot` comment | the command was claimed; no other watcher dispatches it |
| `<!-- ci-autofix-log -->` with `<!-- ci-autofix-state:v1 … -->` (JSON, or packed after `z:` when it would not fit) | daily issue | CI autofix's log and state: per problem its attempts, branch, dispatched run and PR, and each attempt's GPT shadow verdict; the problems started each hour; who was notified. Carried over from the latest earlier day |
| `<!-- ci-autofix-queue-notice -->` | daily issue | a notice that @-mentions the owner when problems first wait for their hour |
| `<!-- ci-autofix-open-prs: <time> -->` | daily issue | the bot's open PRs and the next step for each, and when that table was made; remade after `REFRESH_HOURS` ([`autofix_shepherd.py`](scripts/autofix_shepherd.py)) |
| `jobs/<date>.json`, `runs/<date>.json`, `problems.json` | the `ledger` branch of this repo | the [CI ledger](#510-ci-ledger-shadow): failed jobs with the tests their logs name (and the parser version that read them); each run's state, jobs' outcomes and the jobs that passed and failed; incidents grouped into problems with their display ID (`R…`) and fix PR; written by code only |
| `notes.json` | the `ledger` branch of this repo | the summary agent's notes per display ID (title, hypothesis, suspect, fix with what ties it to the problem as `linked`, triage, evidence) and for the day, as code checked them; what they cover (`inputs`: the jobs per display ID; `kinds`: each of today's problems' kind; `shapes`: each one's failures as its notes know them; per note, the jobs it was written on) and when they were written (`notes_at`); the day's failed notes runs (`failures`); written by code only |
| `<!-- amd-bot-autofix: R386 -->`, `<!-- amd-bot-autofix-data:v1 … -->` | the bot's PRs on sglang and sgl-amd-mono | the problem the PR fixes; the workflow, jobs, tests and GPU run that [`autofix_audit.py`](scripts/autofix_audit.py) re-checks |

### Changing this repo

These rules apply to every change, whether typed by hand or written by an AI tool. [`AGENTS.md`](AGENTS.md) is the only file that holds them, for every tool. Codex, Cursor, Copilot and most others read it natively; Claude Code reads it through [`CLAUDE.md`](CLAUDE.md), which is the single line `@AGENTS.md`. Any tool-specific rules file may only point to `AGENTS.md` ([`tests/test_agent_rules.py`](tests/test_agent_rules.py) enforces this), so there is never a second copy to keep in sync. And whichever tool wrote a change, [`pr-checks.yml`](.github/workflows/pr-checks.yml) checks the result.

1. **Read §1–§3 first.** Extend the existing patterns (the agent harness, hidden markers, code gates, dry-run variables) rather than inventing parallel ones.
2. **Stay on direction.** Do not break a design rule silently. A change that bends one names it in the PR, says why, and updates the rule here, which needs the repo owner's approval.
3. **One concern per PR.** No drive-by refactors, renames or reformatting, so every diff is reviewable.
4. **Update this README in the same PR**, following the section map in `AGENTS.md`.
5. **Test script changes in the same PR.** A change to `scripts/*.py` adds or updates a test in `tests/`, or the PR says why none fits.
6. **Fill in the four lines of the [PR template](.github/pull_request_template.md):**
   - `README:` the sections updated, or `not needed — <reason>`;
   - `Tests:` the tests added or changed, or `not needed — <reason>`;
   - `Design rules:` `none`, or the rule IDs touched;
   - `Validated:` how an agent change ran on real data (R10).

[`pr-checks.yml`](.github/workflows/pr-checks.yml) runs the unit tests and [`check_pr_rules.py`](scripts/check_pr_rules.py) on every pull request. It fails a PR that misses any of the above. Making it a required status check for `main` in branch protection is what makes the rules binding.

---

## 4. How an agent runs

Every agent run goes through [`claude_code_analyze()`](scripts/utils.py):

1. The prompt's first line names the task (`Task: Job Failure Analysis`). [`AGENT_TASKS`](scripts/utils.py) maps the task to its instructions file and model; an unknown task fails before anything starts.
2. The instructions, [`agent/ground-rules.md`](agent/ground-rules.md) followed by `agent/tasks/<task>.md` ([`agent_instructions()`](scripts/utils.py)), are passed with `--append-system-prompt`. Nothing is read from the checkout's own `CLAUDE.md` or `.claude/`.
3. Context files the script prepared (logs, evidence packs, other agents' output) are written to `.ci-context/` in the working directory and removed afterwards.
4. It runs `claude -p` in the worktree:
   - flags: `--setting-sources user --disable-slash-commands --dangerously-skip-permissions`, with a turn limit and a timeout. A task with a tool allowlist (`tools` in its `AgentTask`) runs with `--restricted --permission-mode dontAsk --allowedTools …` instead, so any other tool call is denied and file tools stay in the working directory, and with `--disallowedTools` for the git options that would write a file or read one outside it ([`DENIED_TOOLS`](scripts/utils.py)); every task adds `--effort` (see Models below);
   - environment: no `BOT_PAT`, `AUTOFIX_TOKEN` or `LLM_GATEWAY_KEY`, and `AGENT_GH_TOKEN` in place of `GH_PAT` when set. A task with `github_token=False` gets no GitHub token at all. A task with a `gateway_path` (the shadow review's `/Unified`, where the gateway serves GPT models) calls that path on `ANTHROPIC_BASE_URL`'s host, with every model the session can call (`ANTHROPIC_MODEL`, `ANTHROPIC_DEFAULT_*_MODEL`) set to the task's.
   - session: a caller can name the session (`--session-id`) and later continue it with a follow-up prompt (`--resume`), which reaches the agent with everything it read and did; only its stdout counts, since the session log holds the earlier answers, and it can narrow the tools (`tools`). The CI Autofix agent's report follow-up does ([`run_fix_agent()`](scripts/autofix_agents.py)), and the shadow review's agent for its stages and their block follow-ups ([`ShadowReview`](scripts/autofix_shadow.py)). For a named session the model check, the report recovery below and the archive read that session alone, and the first two only its messages from this run ([`_session_turns()`](scripts/utils.py)): another agent in the same worktree can finish seconds before, and a resumed session's log holds the earlier runs too.
5. The text output is returned. When the final message misses the expected report (empty, or overwritten by a follow-up), the report is recovered from the session log. When `AGENT_ARCHIVE_DIR` is set, the prompt and session (with its subagent logs and the large tool outputs it keeps in separate files) are archived with secrets redacted.

Each agent works in an isolated worktree of a shared sglang clone ([`ensure_sglang_repo()`](scripts/utils.py), [`create_agent_worktree()`](scripts/utils.py)), checked out at the exact commit the CI run or PR used. The clone is re-made if it is broken (an interrupted clone once left runner-7 with no `HEAD`).

| `Task:` | Instructions | Model, effort | Called from |
|---|---|---|---|
| Job Failure Analysis | [`job-failure-analysis.md`](agent/tasks/job-failure-analysis.md) | default, xhigh | [`analyze_job_with_agent()`](scripts/utils.py) |
| Cross-Job Summary | [`cross-job-summary.md`](agent/tasks/cross-job-summary.md) | default, xhigh | [`cross_job_analysis()`](scripts/utils.py) |
| Cross-Run Pattern Analysis | [`cross-run-pattern-analysis.md`](agent/tasks/cross-run-pattern-analysis.md) | default, xhigh | [`maybe_publish_cross_run_summary()`](scripts/monitor_ci.py) |
| Daily Cross-Workflow Summary | [`daily-cross-workflow-summary.md`](agent/tasks/daily-cross-workflow-summary.md) | default, xhigh | [`build_and_publish_summary()`](scripts/daily_cross_workflow_summary.py) |
| Daily Summary Notes | [`daily-summary-notes.md`](agent/tasks/daily-summary-notes.md) | default, xhigh | [`run_notes_agent()`](scripts/ledger_render.py) |
| Failure Tracker Data | [`failure-tracker-data.md`](agent/tasks/failure-tracker-data.md) | default, xhigh | [`run_agent_extraction()`](scripts/failure_tracker.py) |
| PR CI Status Check | [`pr-ci-status-check.md`](agent/tasks/pr-ci-status-check.md) | default, xhigh | [`check_ci_for_pr()`](scripts/check_ci_for_pr.py) |
| PR Code Review | [`pr-code-review.md`](agent/tasks/pr-code-review.md) | default, xhigh | [`review_pr_with_agent()`](scripts/review_pr.py) |
| CI Autofix | [`ci-autofix.md`](agent/tasks/ci-autofix.md) | `Claude-Opus-5.5[1m]`, effort max, pinned | [`run_fix_agent()`](scripts/autofix_agents.py) |
| CI Autofix Review | [`ci-autofix-review.md`](agent/tasks/ci-autofix-review.md) | `Claude-Opus-5.5[1m]`, effort max, pinned | [`run_review_agent()`](scripts/autofix_agents.py) |
| CI Autofix Shadow Review | [`ci-autofix-shadow-review.md`](agent/tasks/ci-autofix-shadow-review.md) | `gpt-6.3-astra`, effort max, pinned; an agent with the review tools through the gateway's `/Unified` | [`ShadowReview`](scripts/autofix_shadow.py) |

**Models.** Every task uses the runner's `ANTHROPIC_MODEL` (`opus[1m]`) unless `AGENT_TASKS` gives it its own.
- `AGENT_MODEL_<TASK>` overrides the model for one task, e.g. `AGENT_MODEL_FAILURE_TRACKER_DATA=sonnet`.
- An alias such as `sonnet` is used only when `claude.env` maps it (`ANTHROPIC_DEFAULT_SONNET_MODEL`); otherwise the task keeps the default model.
- If the gateway has no deployment of the requested model, the task is retried once with the default ([`task_model()`](scripts/utils.py)).
- Every task runs at effort `xhigh` (the `effort` default in `AgentTask`, always passed as `--effort`; without it the CLI uses `high`), except the CI autofix tasks at `max`. xhigh runs slower (one CI-monitor pass took 1035 s instead of 586 s), so the agent timeouts were raised with it: per-job analysis 2400 s, Cross-Job Summary and daily summary 1800 s, Cross-Run Pattern Analysis and PR review 1200 s, Failure Tracker 1800 s (see [Environment variables](#environment-variables)). An `AgentTask` can also set `pinned`. A pinned task (the three CI autofix tasks) ignores `AGENT_MODEL_<TASK>`, is never retried with the default model, and is checked after the run: if the gateway does not serve its model, or the session log shows any other model, it fails with `ModelUnavailable` ([`claude_code_analyze()`](scripts/utils.py)). A pinned task that times out returns nothing.

**GPT in the same harness.** The CI Autofix Shadow Review runs `claude -p` on a GPT model: its `gateway_path` points Claude Code at the gateway's Anthropic-compatible endpoint for GPT models, so it gets the same tools, restrictions and model check as the Claude agents. GPT is only ever an agent here, never a one-shot call without tools (repo owner's decision, 2026-12-17). A second model family is the point: it is there to catch what the two Claude agents share.

**Output contracts.** Reports start with a fixed first line (`### Commit Info`, `**Counts**:`, `# Daily Cross-Workflow Summary`), and the harness strips anything before it. Machine-readable results come in hidden or fenced blocks that code parses and validates: `ci-status-verdicts`, `job-clusters`, `suspect-prs`, `daily-notes`, and tracker data.

---

## 5. Features

### 5.1 CI monitor and the daily report

**Purpose.** One GitHub issue per UTC day in this repo, `[CI Monitor] Daily Report - <date>`. It holds a per-workflow failure report for every monitored AMD workflow, plus a cross-workflow summary pinned at the top of the issue body, under a Runner health line that flags workflows whose jobs are not getting runners.

**Flow** ([`ci-monitor.yml`](.github/workflows/ci-monitor.yml), dispatched hourly by runner-1's [`entrypoint.sh`](runner/entrypoint.sh)):

1. **prepare**: [`ensure_daily_issue.py`](scripts/ensure_daily_issue.py) creates today's issue, with the summary placeholder, once, before the matrix starts, so parallel jobs cannot create duplicates.
2. **monitor** (a matrix of one job per workflow, up to 8 at a time), running [`run_oneshot()`](scripts/monitor_ci.py) → [`monitor_workflow()`](scripts/monitor_ci.py):
   1. **Find the failed jobs** ([`get_workflow_runs()`](scripts/monitor_ci.py)). A job is analysed as soon as it fails, without waiting for the rest of its run.
      - **Which runs are looked at.** Every unfinished run (in progress, queued, waiting, pending) up to 72 h old (`MAX_RUN_AGE_HOURS`), because AMD runs often last 20–40 h while MI35x jobs queue for a day. Also the failed runs that *finished* in the last 24 h, at most 5; this cap never drops an unfinished run.
      - **Which failed jobs count.** Only those that ended in the last 24 h. A long run's earlier failures were analysed by earlier ticks, while the run was still in view.
      - **Event filter.** Most workflows count scheduled runs only; AMD AITER Scout also counts manual runs ([`workflow_event_filter()`](scripts/monitor_ci.py)). A per-PR workflow (`PER_PR_WORKFLOWS`, sgl-amd-mono's PR test) has no scheduled runs, so it counts every event and branch ([`workflow_branch_filter()`](scripts/monitor_ci.py)) and gets no Cross-Run Pattern Analysis.
      - **Skipped.** Gate and finish jobs ([`is_gate_job()`](scripts/utils.py)), and jobs already in `processed_job_ids`.
      - **Transient failures are re-run.** Before those filters, an sglang run's failed jobs go to [`consider_run()`](scripts/auto_rerun.py), which re-runs them once when their logs end in a network or infrastructure error. See [Auto-rerun](#auto-rerun).
   2. **Analyse each new failed job.** Each gets a Job Failure Analysis agent at the run's commit, 3 in parallel. Some workflows get extra context:
      - `nightly-amd-mi355x-disagg.yml` and sgl-amd-mono's nightly and PR test: the run's evidence artifacts are downloaded (`RUN_ARTIFACT_PREFIXES`, [`prepare_run_artifact_context()`](scripts/utils.py)).
      - Miles workflows: the worktree is moved to the image's sglang commit, radixark/miles is added, and dashboard evidence is written ([`prepare_miles_context()`](scripts/utils.py)).
      - Jobs whose runner was lost: the facts are passed instead of a missing log ([`is_runner_lost()`](scripts/utils.py)).
      - A job already analysed on an earlier day is copied over, not analysed again.
      - **The job's own log, and a check against it.** The agent gets the job's log as `.ci-context/job.log`, and every agent gets its own `TMPDIR` ([`claude_code_analyze()`](scripts/utils.py)). On Dec 6 two analyses ran at once and one described the other job's log, which hid a failing test from the report and from autofix. Afterwards code compares the Failed Tests table with the log ([`failed_tests_in_log()`](scripts/utils.py)): a table naming a test file the log never mentions (run_suite's list of the partition's files aside) is analysed once more, then rows for such files are dropped, and a row is added, up to `MAX_ADDED_ROWS`, for each failed test of a file in the run's checkout that the table leaves out ([`reconcile_failed_tests()`](scripts/utils.py)). A test counts by its last result, so a pass on retry clears it. Workflows whose tests are named in artifacts (`RUN_ARTIFACT_PREFIXES`) and Miles workflows are not checked: their job logs do not name them.
   3. **Summarise the workflow.** A Cross-Job Summary groups the jobs into symptom clusters. A Cross-Run Pattern Analysis runs when the window holds two or more runs.
   4. **Publish.** It renders and edits the workflow's comment(s) on the daily issue ([`publish_workflow_report()`](scripts/monitor_ci.py)).
   5. **Refresh the summary.** If anything was new, it rebuilds the Daily Cross-Workflow Summary in the issue body ([`build_and_publish_summary()`](scripts/daily_cross_workflow_summary.py)). This step reads every workflow's comments back, adds yesterday's summary for trends and the summary it replaces for problem IDs (a problem keeps its ID all day: autofix and the suspect-PR comments are keyed by it), and keeps the summary's `job-clusters` and `suspect-prs` blocks as hidden comments. Then code adds the fix PRs the agent missed ([`add_test_file_fix_prs()`](scripts/daily_cross_workflow_summary.py)): for a problem its In-flight fix line shows ❌ for, and whose suspect entry names no fix, a PR that names one of its test files and was not in its newest failing run ([`find_fix_pr()`](scripts/autofix_select.py), without scanning open PRs' diffs) is appended to that line. The suspect entries stay as the agent wrote them: the suspect-PR comments act on them, and a PR that only names the file is a lead, not a checked fix. Why: a per-job analysis can leave out one of two tests that failed in the same job, and then the agent never searches for the other one's fix (#55520 for the sparse-MLA LSE test on Dec 7). With the repository variable `DAILY_SUMMARY_SOURCE` set to `ledger`, this step is skipped and the summary is rendered from the CI ledger after the matrix instead ([§5.10](#510-ci-ledger-shadow)).
3. **finalize** (once, after the matrix):
   1. [`order_daily_comments.py`](scripts/order_daily_comments.py) puts the reports in priority order.
   2. **Runner health** ([`runner_health.py`](scripts/runner_health.py), code only). A workflow whose runners are offline has no failed jobs, so the reports above never mention it: its jobs sit queued, and each newer scheduled run is cancelled before it starts (`nightly-amd-mi355x-disagg.yml` went four days like that). For every monitored workflow this lists, at the top of the issue body:
      - jobs waiting for a runner for 24 h (`QUEUE_STALL_HOURS`), for 30 min (`OFFLINE_GRACE_MINUTES`) while every runner with their labels is offline, or for 2 h (`NO_PICKUP_HOURS`) while no job on their labels is running or was picked up after they queued ([`check_workflow()`](scripts/runner_health.py)); unfinished runs up to 14 days old are checked, past the reports' 72 h window;
      - runs cancelled in the last 24 h before any self-hosted job got a runner ([`never_started()`](scripts/runner_health.py));
      - each label set's runners: online, busy, and the offline ones by name ([`runner_status()`](scripts/runner_health.py)). This needs a token that can list the workflow repo's runners (`RUNNER_STATUS_TOKEN`); amd-bot's cannot. Without it, whether a label is picking up jobs at all is read from the jobs ([`label_activity()`](scripts/runner_health.py)): jobs running on it in any in-progress run of a monitored workflow, whatever its event, and its latest pickup, per repo (the same labels in two repos are two pools). This is the same reading as the dashboard's Runner Health page, which calls a pool offline when it has queued jobs and nothing running. A job of an unmonitored workflow on the same labels is not seen, hence the 2 h wait.

      With nothing to report, the section is one ✅ line.
   3. [Suspect PR comments](#52-suspect-pr-comments).
   4. [Failure Trackers](#53-failure-trackers).

**Things to know**
- **Report order** follows [`MONITORED_WORKFLOWS`](scripts/monitor_ci.py): Docker builds, PR test, nightly, disagg, Nightly Benchmark, Miles, AITER Scout, then other repos' workflows. Inside `pr-test-amd.yml`, jobs are grouped by ROCm version (`ROCM_REPORT_ORDER`), PRs' default first, then by stage (`JOB_REPORT_ORDER`).
- **The summary is written in plain language.** It names each problem in words and each run by workflow, start time and ROCm version. The problem IDs (`R386`) that tie a problem to its jobs, to suspect PRs and to tomorrow's report sit only in hidden comments ([`job_clusters_from_markdown()`](scripts/daily_cross_workflow_summary.py) reads them there), and runs get no short labels. The rules are under **Plain language** in [`daily-cross-workflow-summary.md`](agent/tasks/daily-cross-workflow-summary.md); the run-name rule is in the Ground Rules.
- **Every problem has a row of its own.** A table row holds one problem ID and names the problem's test files, also in the collapsed "Continuing from earlier days" block; only quiet problems with no job today may share a row. With this agent-written summary, CI autofix finds a problem's failing tests by the files its own rows name ([`own_tests()`](scripts/autofix_select.py)), so a row that sums up several problems hides them from it (a summary rendered from the ledger is read from the ledger instead). It reads the report's fix PR from the section's **In-flight fix** line or from the last cell of the problem's own row ([`problem_sections()`](scripts/autofix_select.py)).
- **Problem tables list one job per line.** A row covers one run and one test file, test function and error, so every job in it belongs to that run; its Job cell puts each job on its own line, and no cell says `same` or `same run`. There is no Log column: each job link opens that job's log. The harness's "Not yet in a cluster" table ([`render_unclustered_section()`](scripts/daily_cross_workflow_summary.py)) lists its jobs one per line too. The rules are under the problem tables in [`daily-cross-workflow-summary.md`](agent/tasks/daily-cross-workflow-summary.md).
- **Every summary layer can fail independently.** If the summary agent fails, the last good summary stays up under a "not refreshed" note and the next tick retries it.
- **The report date is pinned when a run starts**, so an agent that runs past midnight cannot write into the next day's issue.
- **Analyses are kept for 4 days** (`STATE_DAYS_KEPT`), longer than the oldest run in view. A job of a long run that appears in a new day's report is therefore copied from the cache, not analysed again.
- **GitHub reads are retried.** A 5xx, a connection error or a response body cut off mid-transfer from the GitHub API is retried 3 times, after 5, 15 and 45 s ([`gh_get()`](scripts/utils.py)), so a transient 502 no longer fails a whole monitor job. Every read through `gh_get()` has a timeout (`GH_TIMEOUT`: 10 s to connect, 120 s between chunks, so a large job log still downloads) unless the caller sets its own; without one, a stalled connection hung a CI-status check for 2.5 hours on 2026-11-12. Any other `requests` call in `scripts/`, a write included, must pass its own `timeout` (writes use `GH_TIMEOUT`); a unit test checks. Writes are not retried: a write that seemed to fail may have succeeded, and a retry would post a duplicate. CI autofix's state comment is retried all the same, since a lost one loses a tick's state, and looks for a post that landed before it posts again ([`write_log()`](scripts/autofix.py)); so is a write of the CI ledger's files, which checks whether the file already holds what it sent ([`GitHubStore.put()`](scripts/ledger.py)).
- **Miles workflows** test radixark/miles images. They appear in the report and summary, but not in the Failure Trackers; their failures are radixark/miles' to triage, and a merged radixark/miles PR the summary blames gets a Suspect PR comment (5.2). radixark/miles' own scheduled PR test, `radixark/miles/pr-test-rocm.yml`, is another repo's workflow (next point): its agents work in the radixark/miles clone the Miles workflows use, at the run's commit.
- **Other repos' workflows** are named `owner/repo/<file>`, e.g. `sgl-project/sgl-amd-mono/nightly-amd.yml` or `radixark/miles/pr-test-rocm.yml` ([`workflow_repo()`](scripts/utils.py)); sglang's go by their file name alone. Their runs, jobs and logs are read from that repo, and their agents work in a full clone of it at the run's commit ([`ensure_source_repo()`](scripts/utils.py)), with a `Repo:` line in the prompt that the Ground Rules turn into that repo's links. Like Miles, they appear in the report, the summary and Runner health, but not in the Failure Trackers. Only radixark/miles PRs, of these repos, get Suspect PR comments.

#### Auto-rerun

Some failures are just the network: a Go module download cut off by `proxy.golang.org`, a git clone reset, a 503 from a mirror. For these `monitor_ci.py` re-runs the failed jobs instead of waiting for someone to press the button. It runs inside each `monitor` matrix job, for every failed run of an sglang workflow, before the window and dedup filters, and only with `--output daily-issue`. Other repos' workflows are not re-run: `AUTO_RERUN_TOKEN` only covers sglang.

A run is looked at only if it is a `schedule` run, finished as `failure`, is on its first attempt (so it is re-run at most once), and finished less than 6 hours ago. For each failed non-gate job with conclusion `failure`, [`auto_rerun.py`](scripts/auto_rerun.py) reads the 400 log lines before the last `##[error]` line and calls the job transient when they match one of `TRANSIENT_PATTERNS` (HTTP/2 stream reset, connection reset, DNS failure, network timeout, git transfer error, 502/503/504, a download cut off with `unexpected EOF`) and contain no `AssertionError` or `FAILED (failures=`. Then:

| Failed jobs | Action |
|---|---|
| All transient | `POST /actions/runs/{id}/rerun-failed-jobs` (the failed jobs and their dependents only) |
| Exactly one transient, others not | `POST /actions/jobs/{id}/rerun` for that job |
| None, or several transient mixed with real failures | Nothing |

Each decision is kept in the monitor state under `auto_rerun`, keyed `<run_id>:<attempt>`, for 3 days, so a run's logs are read once. Re-runs (and dry-run or failed re-runs) appear in an **Auto-rerun** table at the top of the workflow's report in the daily issue, with the matching log line. The original failed job is still analysed as usual; its re-run is a new job that the next tick picks up if it fails again.

| `AUTO_RERUN` | Behavior |
|---|---|
| `on` (default) | Re-runs with `AUTO_RERUN_TOKEN`. Acts as `dry-run` when the secret is not set |
| `dry-run` | Nothing is re-run; the report shows what would be |
| `off` | No checks |

`AUTO_RERUN_TOKEN` needs Actions write access on `sgl-project/sglang` (amd-bot only has read access there). It is used for the re-run calls only; everything else keeps using `GH_PAT`.

### 5.2 Suspect PR comments

**Purpose.** When the daily summary attributes a failure cluster to a merged sglang or radixark/miles PR, tell that PR's author on the PR. The agent's `suspect-prs` entry names the repo (`"repo": "radixark/miles"`; sglang when left out), and every lookup, link and comment below is in that repo.

**Flow** ([`suspect_pr_comments.py`](scripts/suspect_pr_comments.py), every tick, in `finalize`):

1. **Code checks** ([`check_suspect()`](scripts/suspect_pr_comments.py)), in order. A suspect is dropped at the first check it fails:
   - confidence is `FACT` or `HIGH`;
   - the cluster has at least 2 failed jobs of sglang's own workflows (another repo's jobs, such as sgl-amd-mono's, do not count); for a radixark/miles PR, of the Miles workflows: `radixark/miles/pr-test-rocm.yml` and sglang's `nightly-test-amd-miles-*` / `release-docker-amd-miles-*` ([`counts_for()`](scripts/suspect_pr_comments.py));
   - the last-passing and first-failing commits are given;
   - the PR was merged within 14 days, and the cited commit is the PR's;
   - the compare API puts the commit inside the window;
   - an open fix PR, if one is linked, is by someone else (a merged fix skips the suspect);
   - the PR has no earlier suspect comment, for any cluster ID, since cluster IDs change daily.
2. **Post**: at most 3 comments per tick, strongest first. A comment states what fails, the commit window, and up to 8 job links, and asks the author to say so if their PR is not the cause. With an open fix PR, the comment instead asks the author to review the fix, once per fix PR.
   - **Who is mentioned** ([`pr_people()`](scripts/suspect_pr_comments.py)): the PR's author, then a `cc` line naming, with their role, whoever merged the PR, the authors of its commits and of `Co-authored-by` trailers with a GitHub noreply address, and everyone who submitted a review. Bots (account type `Bot`, `[bot]` logins, AI-tool trailers) are dropped, and the cc stops at 6 people. Mentions inside the agent's evidence stay neutralized.
3. **Log**: one comment on the daily issue records every decision and why.

Each job of a suspect's problem is counted by its repo and workflow: from its per-job analysis, or with a summary rendered from the [CI ledger](#510-ci-ledger-shadow) from the ledger, which has every failed job whether or not an agent analysed it ([`job_info()`](scripts/ledger.py)), read as of the end of the issue's day; there only failures of main count, once per run and job, and a job the ledger does not have is not counted ([`main_jobs()`](scripts/suspect_pr_comments.py)).

**Modes**, set by the repository variable `SUSPECT_PR_COMMENTS`: `dry-run` (the default: nothing is posted upstream, only the log), `post`, or `off`. radixark/miles PRs also need `SUSPECT_PR_COMMENTS_MILES` (same values, `dry-run` by default, R2): until it is `post`, their comments only appear in the log, as "would comment".

### 5.3 Failure Trackers

**Purpose.** One long-lived issue on sgl-project/sglang per tracked workflow, `[Failure Tracker] <name>`. It lists the test failures that workflow has shown recently and how long each has been red, beyond the daily report's 24 h window and GitHub's log retention. Like the daily report, it covers only the scheduled runs on `main`, so it answers "was this already red on main?". sglang contributors link it in their PRs for that.

**Flow** ([`update_trackers()`](scripts/failure_tracker.py), once per tick in `finalize`):
1. **Find the issue** ([`find_tracker_issue()`](scripts/failure_tracker.py)). It lists the open issues labelled `ci-failure-tracker` and falls back to search only when none matches. Search alone once missed the existing tracker on two ticks in a row (2026-10-22) and created two duplicates. If several open issues match, the oldest one is used and a warning names the others.
2. **Content.** A small, JSON-only agent task (Failure Tracker Data) reads the same per-job analyses as the daily report. If the agent fails, [`deterministic_rows()`](scripts/failure_tracker.py) parses each analysis's `Failed Tests` table instead. Code then adds, from that job's analysis, the fix PR (the `In-flight fix: ✅` link, [`fix_prs_by_job()`](scripts/failure_tracker.py)) and the job name.
3. **State.** [`merge_state()`](scripts/failure_tracker.py) keeps each failure in a hidden, compressed JSON blob in the issue body:
   - **Key.** The key is test file plus function, normalized by [`canonical_test()`](scripts/failure_tracker.py) and [`split_tests()`](scripts/failure_tracker.py). The agent names one test in several ways (`Class::fn` or `Class.fn`, stray backticks, notes such as `(most likely …)`, `N/A (…)`), names a failed step in several ways (`step timeout: X`, `step 'X' timeout`, `step: X (<job>)`, …), and sometimes puts several tests in one cell (`test_a, test_b[x / y]`). Each variant used to start a new row with a new "Broken since". The code turns every step into `step: X` and splits a cell into one row per test; on sgl-project/sglang#45847 on 2026-11-13 this merged 188 rows into 165. The task file also asks the agent for one form: `Class.method` with any parametrize suffix kept, no notes, an empty function when the analysis names none, and `step: <step name>` for a failure outside a test.
   - **Runs.** Each failure keeps the scheduled runs it failed in (`fail_runs`): the run of the agent's row, plus every run whose analysis lists the test in its `Failed Tests` table ([`record_table_runs()`](scripts/failure_tracker.py)), because the agent reports a test only once, from its latest run. Each tick, [`scheduled_runs()`](scripts/failure_tracker.py) lists the completed scheduled runs on `main` of the last [`RUN_WINDOW_DAYS`](scripts/failure_tracker.py) (45); [`collect_runs()`](scripts/failure_tracker.py) adds the failing runs that list misses (still running or cancelled) and reads each run's ROCm image from its job names, caching finished runs in the state; and [`apply_run_stats()`](scripts/failure_tracker.py) counts, for each failure, its failing runs in that window (`failed`), the runs of the images it failed on since its first failing run (`observed`), and how many of the newest ones failed in a row (`streak`). Each scheduled run tests one image (on 2026-11-12: `rocm10` at 01:10 and 13:10 UTC, `rocm724` at 19:00), so a rocm724-only failure is counted against rocm724 runs only. A test also moves between jobs as suites are re-partitioned, so runs, not jobs, are counted. Runs newer than the newest analysed failure are left out until their analyses arrive.
   - **States.** [`classify()`](scripts/failure_tracker.py): *broken* = the 2 or more newest runs failed in a row; *flaky* = failed again, but not in every run; *new* = failed in one run so far; otherwise it is under "No longer failing". The words and the "failed X of Y runs" count follow sgl-project/sglang#17050.
   - **Dates.** A failure keeps its `first_seen` while it keeps failing; it moves back to the date of its first failing run once that run is known.
   - **Archive.** [`archive_quiet()`](scripts/failure_tracker.py) moves a failure not seen for [`RETENTION_DAYS`](scripts/failure_tracker.py) (30) to a one-line archive, and drops archived ones after [`ARCHIVE_KEEP_DAYS`](scripts/failure_tracker.py) (180). An archived failure that fails again comes back dated today, with its run history started again, and marked as back.
   - **Migration.** [`upgrade_state()`](scripts/failure_tracker.py) converts older layouts on load (version 2 counted days and gave rows IDs; both are dropped). Their failures have no run history yet, so on the first tick [`backfill_runs()`](scripts/failure_tracker.py) rebuilds it once from the `Failed Tests` tables of every daily issue since the oldest one's `first_seen`.

   The LLM is never asked to remember dates or count runs.
4. **Render.** The layout follows sgl-project/sglang#17050: a "Last auto-update" line with the broken, flaky, new and no-longer-failing counts; Quick Links to the daily report, sglang's CI Failure Monitor and the AMD Nightly CI dashboard ([`NIGHTLY_DASHBOARD_URL`](scripts/failure_tracker.py)); the **Currently failing** table, newest first, one row per test file ([`_render_file_row()`](scripts/failure_tracker.py): one cause often fails every test of a file, so a file with several failures shows its worst one's row, the oldest date, how many failures are in each state and every fix PR; the daily report has the others), with Broken since, Test (file name, and the function when it is the only one), Latest failing job (linked to its log), Error, Notes (state and "failed X of Y runs on <image>"), Fix PR (marked as coming from AI analysis, which may be wrong) and Detail (the analysis in that day's daily issue); then a collapsed **No longer failing** list, one line per file, for quiet and archived ones alike. The hidden state still keeps every test. [`render_bounded_body()`](scripts/failure_tracker.py) keeps the body within [`MAX_BODY_BYTES`](scripts/failure_tracker.py): over budget it drops the oldest archived failures first, then archives the oldest quiet ones.
5. **Write and check.** After the PATCH, the body is read back (once more after a few seconds if it differs). If it is still not what was sent, the step fails.

**Why the size bound and the read-back.** GitHub saves at most 262,144 UTF-8 bytes of issue body ([`GITHUB_ISSUE_BODY_MAX_BYTES`](scripts/utils.py)). A larger PATCH still gets `200 OK` with the new body echoed back, but the old body stays. The tracker used to grow without bound, so it froze without any error: sgl-project/sglang#37451 from 2026-09-03 and sgl-project/sglang#45847 from 2026-10-25 until 2026-11-12. [`update_issue_body()`](scripts/utils.py) now refuses an oversized body for every caller, and the tracker step exits non-zero whenever a tracker could not be updated. The hidden state is stored compressed, about a sixth of its JSON: as plain JSON it took three quarters of the body, and on 2026-12-06 the roughly 220 failures of one day no longer fit (293,415 bytes), so every update of sgl-project/sglang#45847 failed.

Tracked workflows are configured in [`TRACKED_WORKFLOWS`](scripts/failure_tracker.py), currently `pr-test-amd.yml`. Adding an entry is all it takes to get a new tracker.

### 5.4 PR commands: the comment watcher

[`watch_comments.py`](scripts/watch_comments.py) polls sglang PR comments for commands that start a line with `@amd-bot`:

| Command | Does |
|---|---|
| `@amd-bot review` | [PR review](#55-pr-review) |
| `@amd-bot review-focus <areas>` | the same, with the areas passed to the reviewer |
| `@amd-bot ci-status` | [PR CI status check](#56-pr-ci-status-check) |
| `@amd-bot help` | posts the command list |

- **Who can run them.** Only users in [`AUTHORIZED_USERS`](scripts/watch_comments.py). A mention inside a sentence or a quote-reply runs nothing. An unknown command gets the help reply. Hyphenated commands also work with a space.
- **Two watchers.** A daemon on runner-1 polls every 15 s (fast path), and [`comment-watcher.yml`](.github/workflows/comment-watcher.yml) polls every 5 min (safety net while runner-1 restarts).
- **Claiming.** Both watchers claim a comment with a 🚀 reaction before dispatching, so a command runs once ([`has_bot_claimed()`](scripts/watch_comments.py)).
- **Dispatch.** A claimed command becomes a `repository_dispatch` of `pr-review.yml` or `ci-status-check.yml`. Both workflows use a per-comment concurrency group, so a duplicate dispatch is cancelled.

### 5.5 PR review

**Purpose.** A review of a sglang PR on request.

**Flow** ([`review_pr()`](scripts/review_pr.py)):
1. A worktree is checked out at the PR's head ([`agent_worktree()`](scripts/utils.py)).
2. One agent (`PR Code Review`, [`review_pr_with_agent()`](scripts/review_pr.py)) reads the diff and the full source files, finds callers of changed functions, and checks AMD/ROCm parity and test coverage.
3. Its text is posted as one comment with Summary, Code Quality, Suggestions, Testing and Overall sections.

It does not meet design rule R2 yet: nothing checks the agent's findings before they are posted (the known gap in R2). If the agent fails, the PR gets the "agent did not work" notice. API mode (`USE_AGENT=false`) sends the diff to Claude in a single call ([`review_pr_with_claude()`](scripts/review_pr.py)).

### 5.6 PR CI status check

**Purpose.** For each CI job that ran and failed on the PR's head, decide whether **this PR** caused it. Also flag when PR CI is incomplete (fast-fail cascades, gates), or when the AMD test that covers the change never ran. And say whether the PR should also run extra CI, on NVIDIA and on AMD.

**Flow** ([`check_ci_for_pr()`](scripts/check_ci_for_pr.py)):
1. **Evidence pack.** [`build_evidence_pack()`](scripts/ci_evidence.py) collects, for every failed job:
   - the failing tests, a log excerpt and the raw metrics of each attempt;
   - the commit CI actually tested, which is usually a merge commit;
   - the CI image and its real `ENV`, the GPU, launch configs, backend lines and the aiter modules loaded;
   - the same test in recent comparable `main` runs.

   Every fact gets an ID. The worktree is checked out at the commit CI tested. A `main` job log that cannot be downloaded, after `gh_get()`'s retries or because GitHub refuses it (an expired log), is recorded as a gap, not an error ([`_baseline_log()`](scripts/ci_evidence.py)): that run's test result comes from the job's conclusion alone (a failed job reads "unknown (log unavailable)"), and the check goes on. A failed PR job's log is still required: if it cannot be downloaded, the check fails.
2. **Agent.** The agent attributes each failure (🔴 related / 🟡 possibly / 🟢 unrelated / ⚪ unknown) and ends with a hidden verdict block citing evidence IDs.
3. **Check.** [`validate()`](scripts/ci_verdicts.py) checks every verdict against the pack. For example, `related` needs the full chain: diff → the changed path ran → the failure. A row that fails the check is shown as ⚪ unverified, with a warning.
4. **Coverage banner.** [`detect_untested_amd_changes()`](scripts/check_ci_for_pr.py) computes, in code, a banner shown when AMD CI did not run, or when the suite covering a changed test file did not run.
5. **Suggested extra CI.** Base CI does not run the extra tier, so a green PR can still skip the tests of a feature it changes. The same agent says, per platform, whether the PR should run extra CI, with sglang's own rules, not ones of ours:
   - [`main_context()`](scripts/suggested_tests.py) copies the `write-sglang-test` ("Choosing a Tier") and `rerun-test` skills (`.agents/skills/…/SKILL.md`) from sglang **`main`** into `.ci-context/sglang-skills/` (for a replay, `main` as of its `As of:` time, since a later skill could encode the answer). Never from the PR's checkout: a PR can rewrite its own skill files;
   - the task gives the agent the goal (what is left for the author to do about extra CI) and two questions, not a checklist: does the change need extra-tier coverage, and has that coverage already happened (a `run-ci-*-extra` label, a `/run-extra-ci` comment, extra runs on this or an earlier head)? Without the second question the bot told sgl-project/sglang#47867 to run extra CI that had already passed;
   - the agent writes, in a hidden `test-selection` block, `extra_needed` (the first question alone, from the code), a one-sentence reason that names the changed paths, and `next`, the one action left. It lists no test files (the repo owner's choice, 2026-11-12), at most the one or two that matter;
   - [`check()`](scripts/suggested_tests.py) keeps the yes/no answer, the reason and `next`, and [`render()`](scripts/suggested_tests.py) writes the section between two "🤖 AI-generated suggestion — use it with your own judgement." lines, with `next`, or, when the agent gave none, the comment that runs the extra tier (`/run-extra-ci nv|amd`, [`PLATFORMS`](scripts/suggested_tests.py)) when it is needed. The bot only suggests; it runs nothing ([R3](#r3)). The whole report then goes through `neutralize_mentions()` (outside code blocks, inline code and URLs, where GitHub pings nobody anyway) and, last, `redact_secrets()`.

These checks exist because of sgl-project/sglang#40771. There the bot read the PR head instead of the commit CI tested, judged a feature off from its code default while the image turned it on, and called a PR-caused accuracy drop unrelated. Replays with `--head-sha` / `--as-of` and the hand-labelled cases in [`evals/ci_status/cases/`](evals/ci_status/cases/) are scored by [`eval_ci_status.py`](scripts/eval_ci_status.py). With `--selection` it scores the Suggested extra CI against [`evals/test_selection/cases/`](evals/test_selection/cases/) instead: per case and platform, whether the PR needs the extra tier. A replay's prompt carries its `As of:` time, and the agent is told not to read anything newer; [`leaks()`](scripts/eval_ci_status.py) still scans the archived session, with its subagent logs and tool-result files, for later dates (a later `/run-extra-ci` comment or fix PR gives the answer away) and leaves such a case unscored, as it does a run with no session log to check. `--run-missing` writes each case's output to `<runs>/<case>.log` and stops a case, agent included, after `EVAL_CASE_TIMEOUT_SECS`.

### 5.7 On-demand analysis

Paste a run or job URL into **Actions → Analyze CI**. [`run_analysis()`](scripts/analyze_url.py) analyses every failed job of the run (or the one job), adds a Cross-Job Summary when there are several, and writes it all into an `[Analyze] <workflow> run #<id>` issue in this repo. Use it for manual or PR runs, which the daily monitor ignores.

### 5.8 Coverage exclusion audit

**Purpose.** Keep the AMD test-coverage number honest.
- ROCm/sglang-ci's `/coverage` page lists the sglang tests that run on NVIDIA CI but not on AMD CI, and computes AMD coverage from that list.
- Some of those tests can never run on AMD (CUDA-only kernels, NVIDIA-only features). They are not real gaps, and counting them understates coverage and sends people after tests that should not be ported.

**Flow** ([`coverage-audit.yml`](.github/workflows/coverage-audit.yml), every Monday):
1. Find the tests that newly appeared in the gap list.
2. Agents read each test file and decide whether it can ever run on ROCm, and why.
3. Code validates the answers and adds the never-on-ROCm tests to `AMD_EXCLUSION_REASONS`.
4. It runs ROCm/sglang-ci's tests, and checks that the gap list shrank by exactly those files.
5. It opens a PR in ROCm/sglang-ci and merges it (`--admin`).

It runs in this repo only because these runners can reach the LLM gateway. Its code and prompt live in ROCm/sglang-ci (`upstream_ci/coverage_audit/`). Its ledger, `reviewed.json`, is at the same path on that repo's `coverage-ledger` branch.

It is the most isolated job in this repo:
- it works in `$RUNNER_TEMP`;
- its agent runs under `env -i` with only `Read,Grep,Glob` (`--restricted`), no token and no settings;
- every answer is validated before any write.

It acts as the owner of `SGLANG_CI_TOKEN` (or `GH_PAT`), who must be an admin on ROCm/sglang-ci with ROCm SSO authorized. For a manual dry run, use Actions → Coverage Exclusion Audit → `dry_run`.

### 5.9 CI autofix

**Purpose.** When a scheduled AMD run on sglang `main` fails for sure and nobody has a fix, write the fix, prove on AMD GPUs that it works, and open a PR, ready for review. The fix is the smallest change that fixes the root cause. The bot opens no workaround PRs (repo owner's decision, 2026-12-16): a wrong test is fixed so it keeps what it covers on every platform, and a cause outside sglang (AITER, the image, the driver, an upstream model) is reported as not fixed, naming its owner, rather than skipped. A skip or a looser check hides the failure from the people who must fix it; R708's skip (#58122) dropped a subtest's coverage on every non-CUDA platform. It replaces what was done by hand: an agent fixes it, the failing job is re-run on a branch, and a PR is opened with the run linked. sgl-amd-mono's nightly (mono `main` on the newest SGLang image) is fixed the same way, with its branches, re-runs and PRs on sgl-amd-mono ([below](#autofix-sgl-amd-mono)).

**One module, one switch.** The feature is self-contained: [`autofix.py`](scripts/autofix.py) runs it, and each `autofix_*.py` module holds one part:

| Module | Holds |
|---|---|
| [`autofix_config.py`](scripts/autofix_config.py) | the switch ([`mode_from_env()`](scripts/autofix_config.py)) and every limit |
| [`autofix_select.py`](scripts/autofix_select.py) | which problems of the daily report to try, and when |
| [`autofix_ci.py`](scripts/autofix_ci.py) | sglang CI and sgl-amd-mono's nightly: job names, dispatch recipes, test results in job logs |
| [`autofix_agents.py`](scripts/autofix_agents.py) | one attempt: fix agent, code checks, review agent |
| [`autofix_shadow.py`](scripts/autofix_shadow.py) | the GPT shadow review of each attempt (records only) |
| [`autofix_pr.py`](scripts/autofix_pr.py) | code gates on the patch; the PR's title and body |
| [`autofix_state.py`](scripts/autofix_state.py) | state on the daily issue; the queue notice |
| [`autofix_shepherd.py`](scripts/autofix_shepherd.py) | the bot's open PRs and the next step for each (advice only) |
| [`autofix_github.py`](scripts/autofix_github.py) | GitHub reads and the guarded writes; git |

The switch is the repository variable `AUTOFIX_MODE`: unset or `off`, both jobs are skipped and the script does nothing; `live` turns it on. Nothing else needs setting. The rest of the bot knows autofix only through the PR marker that [`is_autofix_workaround()`](scripts/suspect_pr_comments.py) reads.

**Flow** ([`ci-autofix.yml`](.github/workflows/ci-autofix.yml), after every CI-monitor run). Each run is two jobs. **fix** ([`fix_phase()`](scripts/autofix.py), steps 1–4) runs the agents with a read-only token (`AGENT_GH_TOKEN`, else `GH_PAT`) and writes nothing to GitHub; it hands its state and patches to **publish** ([`publish_phase()`](scripts/autofix.py), steps 5–7) as an artifact. Publish runs no agent and does every write: on sglang (sgl-amd-mono for its problems) with bingxche's PAT (the one the runner containers already carry, unless the `AUTOFIX_TOKEN` secret is set; [`push_branch()`](scripts/autofix_github.py) refuses any other account), and on the daily issue with the `GH_PAT` secret (bingxche's PAT today, so the log and the open-PR table post as bingxche).

1. **Pick** (code, [`build_plan()`](scripts/autofix_select.py)). A problem of today's daily report is tried only if:
   - it failed in a scheduled run on `main` of one of [`AUTOFIX_WORKFLOWS`](scripts/autofix_config.py); [`NOT_FIXED`](scripts/autofix_config.py) says why the other monitored workflows are left out, and jobs that only list the others' failures again ([`AGGREGATOR_JOBS`](scripts/autofix_config.py), sgl-amd-mono's `report`) are not counted;
   - the analyses name its failing test functions, and it fails for sure ([`job_history()`](scripts/autofix_select.py), [`run_history()`](scripts/autofix_ci.py), [`fails_for_sure()`](scripts/autofix_ci.py)):
     - **which tests are the problem's**: with a summary rendered from the [CI ledger](#510-ci-ledger-shadow) (it carries the marker `LEDGER_SUMMARY_MARKER`), they are read from the ledger ([`load_ledger_problems()`](scripts/autofix_select.py)): a problem is a display ID's ledger problems with a job in the last 24 h, analysed by an agent or not (the ledger describes a job no agent analysed yet, [`job_info()`](scripts/ledger.py), so autofix does not wait for the per-job agents), and each of those jobs brings the tests the ledger read from its own log for that problem, by function as the analyses name them, which [`problem_tests()`](scripts/autofix_select.py) returns wherever the plan reads a job's tests, and their errors, which [`problem_errors()`](scripts/autofix_select.py) returns to the infrastructure and performance checks below; a step that ran other code (the mono release baked into the image) gives none, and a problem with no test left is not listed. The fix PR is the one the summary shows (the agent's, else the one code found, a closed or missing PR, or one merged before a run that still failed, skipped); the suspect, the agent's as code checked it, held back as the summary holds it back while its note was not written on every job of the problem ([`judged()`](scripts/ledger_render.py)); a past day's report (a smoke test) keeps it, since today's notes were not written on its jobs. A test the analyses left out still counts (R706), and two problems that fail different tests of one file each get their own. A report of an earlier day (a smoke test) is read as of the end of that day. With the agent-written summary, they are read from its text: a job can be in several problems, so a problem's tests are the files its own report text names; a test no problem's text names (the report can put several problems in one row) goes to the problem whose text names no file and whose jobs are closest to the jobs it failed in (at least half shared), or to none on a tie ([`own_tests()`](scripts/autofix_select.py), [`claim_unnamed_tests()`](scripts/autofix_select.py));
     - its jobs in the dispatch's workflow that failed one of the tests, one per family (each ROCm version), the dispatch's own first, and each failing partition of that family in that run a history of its own tests (two partitions failing tests A and B are two histories, each with its own failure window), are read back in the scheduled runs where they finished, among the workflow's latest `HISTORY_SCAN` (30): PR Test's rocm720 and rocm724 legs run once a week, so that reaches the week before. A run still running counts for its finished jobs: PR Test (AMD) runs wait in the queue for hours after the job that matters ended;
     - merged by run, the latest two runs failed, retries included, and every test failed in both. A test with a failed subtest (pytest's `SUBFAILED`) failed, whatever its own line says ([`test_outcome()`](scripts/autofix_ci.py)). The two may be of different ROCm versions: PR Test runs rocm720 only once a day, so a failure in both is sure once each has failed, not after rocm720 fails twice. A later run of any of its jobs that did not fail, or two failing jobs of one run, is not enough. One failed run is enough when it cannot be a flake ([`broke_in_newest_run()`](scripts/autofix_select.py)): no job of the problem failed before that run, the run before passed, every error of the problem is of a kind a re-run gives again ([`_DETERMINISTIC_ERROR_RE`](scripts/autofix_select.py), minus the dead-server and half-built-library forms of [`_FLAKY_ERROR_RE`](scripts/autofix_select.py)), and the report's FACT or HIGH suspect PR landed between the two runs (on sglang, so not for sgl-amd-mono's nightly). R670's stub missing a new attribute (Dec 9) otherwise waited a day for the next PR Test;
     - in each run the tests are looked for in every partition and runner pool of the job (same GPU and GPU count, [`same_job()`](scripts/autofix_ci.py)), its own first ([`run_status()`](scripts/autofix_select.py)): suites that place tests by time move a file between partitions (R317's `test_nomas.py` on Nov 9). A run counts as passed only where a log shows the test pass; one where the test ran with no clear result (a timeout, a log that could not be read) stops the history; one where the logs show no partition ran it (or the one that would has not finished) says nothing and is skipped. Past `HISTORY_RUNS` only the job's own partition decides, by its conclusion;
     - the failure window (last pass, first failure) is each job's own, the earliest first failure winning. Past `HISTORY_RUNS` failures the history only looks for the last pass, without reading logs, since the stalled-PR rule below needs it;
   - no error matches an infrastructure pattern ([`INFRA_PATTERNS`](scripts/autofix_ci.py)) and it is not a performance regression: an error that reads like one, or a failure in perf jobs only (a problem's perf jobs are left out of the re-run). "GPU memory taken before the job" counts only when the failing file was the first the job ran ([`ran_first()`](scripts/autofix_ci.py)): after an earlier test, it can be a server that test leaked, which is a bug to fix;
   - a dispatch can re-run it ([`recipe_for()`](scripts/autofix_ci.py) maps a job to its workflow and inputs: `target_stage`, `job_filter` or `configs`, with the same ROCm version and runner pool; sgl-amd-mono's `models`). Only jobs on a ROCm version in [`FIX_ROCM`](scripts/autofix_config.py) (rocm10) get one: up to Dec 16, 5 of the bot's sglang PRs for rocm10 merged and none of the 8 for the weekly rocm720/rocm724 legs did. Those legs' failures still count in the history below. Of several, the one whose jobs failed the most of its tests, then the cheapest ([`CHEAPEST_TARGETS`](scripts/autofix_config.py)), then the one with the most failed jobs. Tests that failed only in other jobs are left out of the attempt;
   - nobody has a fix: no open or merged PR of the dispatch's repo since the first failing run names the test file (with or without `.py`) in its title, body or diff (the suspect PR aside, [`find_fix_pr()`](scripts/autofix_select.py)), and the report shows no fix. A PR merged before the newest run that failed every test does not count: that run had it. Nor does a PR made for something else ([`edits_for_something_else()`](scripts/autofix_select.py)): one that changes the test file while no changed hunk names a failing function (a PR titled as a fix, `[Fix]`, `[Test]`, `[CI]`, `[Revert]`, any title with "fix" or without a tag, still counts when it changes the file's setup code or nothing but tests); one of the bot's own PRs whose data marker lists other tests ([`pr_data()`](scripts/autofix_pr.py)); or one that leaves the file alone and is not titled as a fix: it names the file in its test plan. A search hit's title or body must name the file as a whole word ([`names_file()`](scripts/autofix_select.py)). The report's fix PR holds autofix back when it is merged (after that run), the bot's own, open less than [`FIX_PR_STALE_HOURS`](scripts/autofix_config.py) (24) ([`blocks_now()`](scripts/autofix_select.py)), or opened after the test last passed, however long its review takes. The one exception is a stalled PR: one already open while the test still passed, like a one-line fix inside a larger PR that waits on something else. Autofix tries anyway, and its PR says the report lists it. A report fix PR that cannot be read, any open one when no passing run is known, and a fix in another repo (AITER, Miles; SGLang for an sgl-amd-mono problem) also hold it back; when the ledger names the fix PR's repo, that repo is compared with the dispatch's, so a problem spanning sglang and sgl-amd-mono never reads one repo's PR number in the other;
   - the bot has tried it fewer than 2 times.
2. **Rate limit.** At most `AUTOFIX_MAX_PER_HOUR` (3) problems start in any hour, most failed jobs first, then the longest failing ([`take_for_this_hour()`](scripts/autofix_select.py)). The rest wait for a later hour. The first time a problem waits, amd-bot posts a notice on the daily issue that @-mentions bingxche, which GitHub emails; a problem that gets a fix PR meanwhile drops out of the queue.
3. **Fix** ([`start_attempt()`](scripts/autofix_agents.py), the started problems in parallel). The CI Autofix agent works in a worktree of `main` with the job logs, the failing run's log artifacts ([`GitHub.log_artifacts()`](scripts/autofix_github.py): server and worker logs that tests often keep only there, log tarballs inside them included; the failed job's own artifacts first, each file cut to its tail, the count and size capped in [`autofix_config.py`](scripts/autofix_config.py)), the suspect PR's diff and the commits of the failure window in `.ci-context/`. It must name the root cause first, then pick the change ([`ci-autofix.md`](agent/tasks/ci-autofix.md)). It has no token and only an allowlist of tools. When reading code cannot settle the cause or show that a fix works, it runs experiments on a GPU ([GPU probes](#gpu-probes)); before Dec 7 it had none, and gave up R606 (a Triton 3.9 miscompile only a GPU run could show) with a list of experiments for someone else to run.
4. **Gate** (code, then a reviewer). [`gate_patch()`](scripts/autofix_pr.py) rejects the paths in [`FORBIDDEN_PATHS`](scripts/autofix_pr.py), and any workaround ([`workaround_signals()`](scripts/autofix_pr.py)): a report labelled one, or a patch whose new lines skip or xfail a test, branch a test on the platform (an `is_hip` or `is_cuda…` check, `current_platform.is_…`; a mock of that check is fine), change the number in an assertion, tolerance or threshold, or move a test out of its suite. On the bot's 13 earlier root-cause PRs none of these fire; on its 6 workaround PRs, all do. The agent is told why once; a second workaround, labelled or not, ends the attempt as not fixed, with its reason on the daily issue ([`start_attempt()`](scripts/autofix_agents.py)). A workaround dispatched before the rule (2026-12-16) is not opened ([`check_dispatched()`](scripts/autofix.py)), and [`autofix_audit.py`](scripts/autofix_audit.py) judges older workaround PRs by the rules they were opened under (`NO_WORKAROUND_SINCE`). The agent's report block is read as the first JSON value after its opening fence; stray closing brackets after it are ignored, a second value is not ([`last_block()`](scripts/autofix_pr.py)): three of R678's four reports on Dec 10 closed with one brace too many, and two attempts were lost to it. [`check_pr_text()`](scripts/autofix_pr.py) checks the PR text. A report that cannot be read (bad JSON, a missing field) or whose PR text fails that check (R678 on Dec 10 and R701 on Dec 13 gave up on the word count after their fix had passed the gate) is asked for once more in the agent's own session, `Follow-up: report`, which only rewrites the block, with no tool but Read ([`run_fix_agent()`](scripts/autofix_agents.py), `FOLLOW_UP_*` in [`autofix_config.py`](scripts/autofix_config.py)). A report that was readable keeps its findings and takes only the new PR text, and only if the new block is of the same `fix_kind`; a patch the gate rejects anyway gets no follow-up; a follow-up that changed a file ends the attempt; when the follow-up fails, the turn is rejected as before. A block must close on its own line right after its JSON value, and only the last block counts, so a cut-off or broken last reply is no report (a review fails closed); `pre-commit` and `pytest --collect-only` run on the changed files. Then the read-only CI Autofix Review agent checks root cause, minimality, unrelated changes, other platforms and the PR text ([`ci-autofix-review.md`](agent/tasks/ci-autofix-review.md)). A rejection goes back to the fix agent once.
   - **GPT shadow review** ([`ShadowReview`](scripts/autofix_shadow.py), [`ci-autofix-shadow-review.md`](agent/tasks/ci-autofix-shadow-review.md)). A second model family reviews the attempt's last reviewed patch in three stages of one agent session, so its view of the failure is its own before it sees the fix: (1) the evidence alone (the context files in [`EVIDENCE_FILES`](scripts/autofix_shadow.py) and the job logs; not `previous-attempt.md`, which carries the last fixer's story); (2) the patch; (3) the fixer's report, the PR draft and the Claude reviewer's verdict. It answers PASS/FAIL with objections and their evidence, and whether it agrees with the Claude reviewer. The session is one GPT agent in the attempt's worktree with the Claude reviewer's read-only tools, after the attempt's last review. For stage 1 the worktree is reset to the base commit (the fix agent's edits and files gone, an attached SGLang checkout reset to its commit), so it reads the code as it failed, with the run's server logs too; stage 2 applies and stages the patch. It reads any file, the history and the callers it needs. A stage whose run ended with an empty reply ([`NoReply`](scripts/utils.py)), or whose reply has no valid block, is asked for its block once more in the same session (`Follow-up: block`: its files again, only Read, `FOLLOW_UP_MAX_TURNS`) while a minute of the shared timeout is left; a timeout or a failed run ends the review as before. The record lists the stages asked again (`follow_ups`), and a follow-up that fails too records both errors (a model that is not served, its own). A replay of R641 on Dec 17 had lost its verdict to an empty stage-3 reply.

     **Shadow mode:** the verdict goes into the state (`shadow`, per attempt) and the day's decisions on the daily issue, never into the PR, and never changes whether a PR opens; a timeout or error is recorded the same way. It runs before the attempt hands its patch over, so it delays the GPU re-run by its time: on four past attempts replayed on a runner (R641, R670, R671, R708) it took 103–211 s and 48–93 tool calls. When the log comment grows too long, the shadow details (the reasons, the defect) go first, before the day's events. The three stages together have `AUTOFIX_SHADOW_TIMEOUT_SECS` (1200), each with `AUTOFIX_REVIEW_MAX_TURNS`. The session is archived with the agent sessions. Started 2026-12-14 as a one-shot review without tools, an agent alone since 2026-12-17, so that, after about two weeks of verdicts next to GPU results and human fixes, the repo owner can decide whether it should block high-risk fixes.
5. **Re-run on GPUs** ([`push_and_dispatch()`](scripts/autofix.py)). In a fresh clone with no git hooks and no user config (code the agent ran may have changed those on the runner), code commits the patch as bingxche on the commit the agent worked on (message: the PR title and the first sentence of its motivation, with no AI co-author trailer, [`start_attempt()`](scripts/autofix_agents.py)), pushes `bingxche/autofix-<id>-<slug>` to sgl-project/sglang (or sgl-project/sgl-amd-mono), and dispatches the failed job on that branch, so workflow changes are tested too. Pushing a non-`main` branch starts no other workflow.
   - **Crusoe first, for MI35x failures** ([`crusoe_recipe_for()`](scripts/autofix_ci.py)): an MI35x job whose suite [`SPUR_WORKFLOW`](scripts/autofix_config.py) offers is re-run on Crusoe's MI355X nodes, without ARC's queue (hours for `linux-mi35x-gpu-1`). That workflow is dispatched on `main` with the autofix branch's commit in its `ref` input, because its runners only accept runs from `main`; [`GitHub.dispatch()`](scripts/autofix_github.py) runs nothing but an autofix commit that way. A commit, not the branch name, so the checkout logs which commit it tested. The dispatch returns no run id, so [`find_dispatched_run()`](scripts/autofix_github.py) takes bingxche's run created while the dispatch was made (bingxche also dispatches it by hand). Its manual runs share one concurrency group that cancels the older run, so autofix dispatches there only when no hand-dispatched run is queued or running and it has not dispatched one this tick ([`GitHub.dispatch_busy()`](scripts/autofix_github.py)); otherwise, or when the Crusoe dispatch fails, it uses ARC and says why in the daily log. Keying that group on the `ref` input upstream would remove the busy check.
   - **Otherwise, only the failing tests** ([`rerun_recipe()`](scripts/autofix_ci.py)): when the failed jobs are of one registered AMD suite of PR Test (a job that runs `run_suite.py --hw amd --suite <job>`) on one runner, rocm10, and every test is a file under `test/`, sglang's [`RERUN_WORKFLOW`](scripts/autofix_config.py) (`rerun-test.yml`, `mode=amd`) runs just those files and their unittest selectors in that suite's container, dispatched on `main` with the autofix commit in `pr_head_sha`. That path withholds the Docker Hub secret, checks the commit out first and its own CI files from `main` after it (the commit is read from the first checkout), and names the run after the commit, which is how the run is found among others' runs of the workflow. A trial on 2026-12-16 re-ran R671's test on its base (red, its own HF 404, 3 minutes) and on the bot's fix (green, 2.5 minutes), where a job re-run takes a partition for an hour or more. The multimodal-gen jobs run their own runner (`sglang/multimodal_gen/test/run_suite.py`), which rerun-test does not offer on AMD: they keep the job re-run.
   - **ARC is the fallback**: when the Crusoe or rerun-test run cannot tell (the test did not run because the suite stopped at an earlier failure, the run was cancelled, never appeared, did not finish in `SPUR_TIMEOUT_HOURS`, or tested another commit), the same branch is dispatched on the failed job's own workflow ([`try_fallback()`](scripts/autofix.py)), within the same attempt.
6. **Verify** (a later tick, [`verify_run()`](scripts/autofix_ci.py), from the job logs, not an agent): same suite, ROCm version and GPU as the failure (on ARC alone also the same workflow and a runner of the failed job's GPU, with the GPU count checked only when both labels name one, as in [`same_job()`](scripts/autofix_ci.py): a scheduled job that failed on Crusoe re-runs on ARC when dispatched on a branch, R551 on Nov 28; on Crusoe and its ARC fallback a runner of the same GPU, and on Crusoe the commit is read from the job log's actions/checkout line, which must name the pushed commit in full: a reused workspace logs the last job's commit before it, and the install script checks out aiter and mori after it), and every test of the problem PASSED with no retry. A skip is never a pass. A failure gives the agent a second attempt with the run's log; after the second, the branch is deleted. A pass needs a record of that test: a line naming it, or, in a file that passed every test (nothing skipped, no expected failure), sglang's `[CI Test Method]` marker showing it started ([`test_outcome()`](scripts/autofix_ci.py)); for a `setUpClass`, a marker of a test of its class. A file that passes with no such record leaves the test unknown, which is not a pass: as many tests skipped as in the failing run is no proof, since the test may have gone FAILED to SKIPPED while another went SKIPPED to PASSED, and a clean file may no longer hold the test. For a parametrized test, each case that failed in any failing job must be named now and pass ([`shown_passed()`](scripts/autofix_ci.py)); with no failed case known, every case named now must pass, and with the failing log expired a parametrized result cannot tell. A retry is any second attempt: run_suite's, or sglang's in-process re-run of the test method (`retry() failed once` after a traceback through `_callTestMethod`; the same message from a server launch's Hub lookup retried no test). A job of the run that failed the test, or passed or skipped it only on a retry, outweighs another job's pass; a job that ran the file under run_suite outweighs one whose log is read whole.
7. **Open the PR**, ready for review ([`render_pr_body()`](scripts/autofix_pr.py)), unless a fix PR came first ([`find_fix_pr()`](scripts/autofix_select.py) again, whatever the PR's age) or the stalled one from step 1 merged; one closed meanwhile is no longer named, and one that cannot be read is asked again next tick. A fix dropped for another fix PR is tried again, within the 2 attempts, when the test still fails and that PR did not merge and no longer counts ([`fix_phase()`](scripts/autofix.py)): R563's fix passed on GPUs on Dec 7 and was dropped for #53923, the bot's PR for another test of the file. Title: `[Fix|Test|CI] [AMD] <scope>: <title>`, checked against sglang's `pr-title.yml` regex ([`TITLE_RE`](scripts/autofix_pr.py)). The body is sglang's PR template with every section kept, plus `## Test plan` with the GPU run and each test's result. Dates, counts and job links are written by code. On sglang, while the PR lacks `run-ci`, it then comments `/tag-and-rerun-ci` ([`open_pr()`](scripts/autofix_pr.py), [R3](#r3)); a failed comment fails the tick, so the next one finds the PR without the label and asks again.

**Things to know**
- **Switch:** the repository variable `AUTOFIX_MODE`, `off` (default: no reads, no writes) or `live`. There is no dry-run (R2).
- **Fix-review requests:** once the bot's PR is open, the report's In-flight Fix Check finds it. The suspect-PR comment asks the suspect PR's author to review it only when it fixes the root cause ([`is_autofix_workaround()`](scripts/suspect_pr_comments.py)).
- **Open PRs** ([`update_open_prs()`](scripts/autofix_shepherd.py), at the end of the publish job, at most every `REFRESH_HOURS` (6)). A PR the bot opened is worth something only once it merges, and up to Dec 16, 10 of its 17 sglang PRs were still open, 2 to 32 days old. A comment of its own on the daily issue (the log comment is close to GitHub's size limit) lists every open bot PR: those the state names and those a search finds, since each misses some ([`bot_prs()`](scripts/autofix_shepherd.py)). For each it shows:
  - how its target tests ended in the newest scheduled run in which every job of a lane that failed has finished (the marker's `failed` lanes, not the Crusoe re-run's) ([`main_status()`](scripts/autofix_shepherd.py)), every partition read, each test judged in the lanes that run it: `failed` if one failed anywhere, `passed` only where a line shows each test pass wherever it ran (no retry, and each case that failed before, read from the jobs in the marker's `failed_in`, passing: [`shown_passed()`](scripts/autofix_ci.py)), else `unknown`, also when no lane runs a test any more. One remake reads at most `MAX_LOGS` (60) job logs and stops reading GitHub after `MAX_SECS` (900); what it could not read is `unknown`, or named as unread;
  - its CI (`pr-test-finish` on sglang, `skipped` when its gate says no test ran on the head commit; the `AMD PR test` status on sgl-amd-mono) and reviews (a reviewer asking for changes outweighs another's approval);
  - the next step for a person ([`next_step()`](scripts/autofix_shepherd.py)): close it when its tests pass on main or its ROCm lane is no longer fixed, decide on a workaround, mark a draft ready, rebase a conflict, ask for CI (`/tag-and-rerun-ci` when no test ran on the head commit), look at a red CI, find a reviewer.

  It is advice only: nothing is written upstream, and its links go through `redirect.github.com`, so the daily table adds no "mentioned this" entry to the PRs. It runs after the state is written, so its failure loses nothing. Only a table posted by the account that writes the log comment is updated ([`table_comment()`](scripts/autofix_shepherd.py)); a copy anyone else posts is left alone. Its first run (Dec 16) found 7 of the 9 open PRs' tests still failing on their rocm720/rocm724 lane, which a look at rocm10 had missed.
- **Not done:** acting on that advice (closing, asking for review, rebasing), merging, following up on review comments.
- **Why these thresholds** (2026-11-12): in its first three days live, autofix opened no PR. It worked on 6 problems that were infrastructure or had no clear cause, and gave all of them up. R427, a one-line test fix, was skipped: the report counted #48701 (open 6 days, blocked on AITER) as its fix, and each ROCm version had failed only once. A person opened the fix first. The stalled-PR rule, the merged history, the runs still running, the runner-pool match and the two infrastructure patterns come from that. A fix made for the failure still holds autofix back, so the bot does not duplicate one waiting for review (R332's #46945).
- **Smoke test**: Actions → CI Autofix with `smoke_problem`, `smoke_date` and `smoke_base` runs the chain for a past problem on a commit before its human fix (with a dispatch that re-runs one of its tests; a plan with no test is none, and `verify_run()` never passes one), in a clone that ends at that commit so the agents cannot see the fix: the first attempt, the GPU run (the publish job waits for it), the check, and the PR it would open, written to the `autofix-smoke-<run>` artifact. Then it deletes the branch. It opens no PR and does not touch the daily issue, whatever `AUTOFIX_MODE` is.
- **One failure is tried once.** A failure can carry several problem IDs, on one day or from one day to the next. A problem whose tests another problem already has an attempt of, or shares with a plan of this hour that failed more jobs, is not started ([`drop_same_tests()`](scripts/autofix.py)). Tests are compared whatever form names them ([`same_test()`](scripts/autofix_select.py): files by path suffix, classes and parameters only when both name one), within one repo, since the analyses, the ledger and the state of earlier attempts name them differently.
- **Attempts are counted when they start**, so a fix job that is killed mid-attempt has still used one ([`finish_interrupted()`](scripts/autofix.py)). If it dies before handing over its state at all, the hour's starts are lost with it and the next tick may start more than the cap allows; the publish job still checks the runs already dispatched.
- **Branches are cleaned up**: every branch a problem pushed is deleted when the problem is given up, whichever job gives up ([`delete_pushed()`](scripts/autofix.py)).
- **A tick's state is not lost at the write.** The log comment holds the state, and GitHub refuses a body over 65,536 characters. The publish job writes it after it has pushed, dispatched and opened PRs, so a lost write would lose the tick's state, and the next tick would run those attempts again. Past [`MAX_COMMENT_CHARS`](scripts/autofix_config.py) (60,000), [`render_log_comment()`](scripts/autofix_state.py) packs the state (zlib, then base64, about 2/5 of its JSON), which loses nothing, and the table shows the first 300 characters of a reason. Only past that does it drop the shadow details, the oldest events, the retry notes and diffs of problems that are not dispatched, and the other failed jobs in plans (their fix agent's context); no problem's entry is dropped. The write is retried on 5xx, rate limits (waited out as GitHub asks) and connection errors, and a day's first post that failed is looked for before it is sent again ([`write_log()`](scripts/autofix.py)). A queue notice that cannot be posted does not stop the write; the next tick sends it. On Dec 16 the comment reached 59.5k, 53k of it state: 21 given-up problems' reasons (17.4k) and 62 skipped problems (17.5k). Packed, that state is 20.1k. Code from before packing reads a packed state as empty and starts over, so a revert must keep the reader in [`load_state()`](scripts/autofix_state.py), and an autofix run from before it must not be re-run.
- **The agents' sandbox is partial.** They have no token in their environment, `--restricted` file tools and a Bash allowlist, and `pytest`/`pre-commit` run without tokens. But a test the agent writes is arbitrary code, and the runner containers carry bingxche's PAT in the runner process's environment (`runner/setup.sh --pat`), so this code could reach it. Only runner containers without that PAT close this.
- <a id="autofix-sgl-amd-mono"></a>**sgl-amd-mono.** Its nightly breaks mostly when a new SGLang image moves what the plugin reads; the fix is a plugin change on mono `main`. Code reads from the failing job's log ([`mono_run_facts()`](scripts/autofix_select.py)) the image, its SGLang commit and, before sgl-amd-mono#233, the tier: the re-run dispatches `nightly-amd.yml` with that one model in `models`, that image and that tier where the workflow takes one (`common`, minutes, is preferred when it covers the tests). [`mono_recipe()`](scripts/autofix_ci.py) needs the workflow's `tier` input, or, where the workflow has none (since [sgl-project/sgl-amd-mono#233](https://github.com/sgl-project/sgl-amd-mono/pull/233)), its `speed` switch, which a dispatch leaves off so it runs the tests and GSM8K, as the nightly does: the sgl-amd-mono change that added `tier` ([sgl-project/sgl-amd-mono#232](https://github.com/sgl-project/sgl-amd-mono/pull/232)) gave a run from a branch its own concurrency group, so the re-run waits for the two runners without cancelling a scheduled nightly waiting to start (a group keeps one pending run). The agent's worktree is mono `main`, with SGLang checked out at the image's commit in `.ci-context/sglang/` ([`attach_sglang()`](scripts/autofix_agents.py)). A mono job log runs some steps on the mono release pinned in the image (`pinned-contract`), which fail whatever `main` does; test results are read only from the steps that ran the tested commit ([`tested_lines()`](scripts/autofix_ci.py)). Saturday's `weekly (<model>)` job is the nightly one with more checks: it counts in the history ([`same_job()`](scripts/autofix_ci.py)), though only a `nightly (<model>)` job is re-run. A wildcard in a test's parameters (`test_rmsnorm[*]`) stands for all its cases ([`split_functions()`](scripts/autofix_select.py)). Not covered yet: a wildcard in the name itself (`test_c_*`) matches no log line, so such a problem is never sure.
- <a id="gpu-probes"></a>**GPU probes.** `gpu-probe probe.py [--with-changes] [--rocm …] [--image …]` ([`autofix_probe.py`](scripts/autofix_probe.py)) sends the script, the worktree's commit and, with `--with-changes`, its uncommitted diff to [`gate.sh`](runner/crusoe-probe/gate.sh) on `crs-m2m-cpu-spur-arc-016` (as `z1_sglangci`), which runs [`job.sh`](runner/crusoe-probe/job.sh) as a Spur job on one GPU of `crsuse2-m2m-v3-022` (sglang's CI node), and prints the output.
  - *Not in anyone's way:* the gate refuses (the client asks again for up to 30 minutes) while another probe runs, a job waits in the sglang CI partition, v3-022 has no free GPU, or PR Test (AMD) is about to start (01:00/13:00 UTC, weekend legs 04:00); at most 40 probes a day, 30 minutes each.
  - *Contained:* the container is the node's own `rocm/sgl-dev` image (never pulled), with only its GPU, no network and no credentials. It is removed when the job ends, with its node directory; the probe's files on `/home` go when the client fetches the output, and any left after a day at the next submit. Each call is logged in `~/autofix-probe/access.log`.
  - *Setup:* the repo secret `CRUSOE_PROBE_KEY` (an ed25519 private key); its public key in `z1_sglangci`'s `authorized_keys` as `command="/home/z1_sglangci/autofix-probe/gate.sh",from="<runner host>",restrict`; `gate.sh`, `job.sh` and `env` (the sglang runner's `SLURM_*`/`SPUR_*` lines) in `~/autofix-probe/`. Without the secret, `gpu-probe` only answers that it has no GPU access, and the agent goes on from the code (before Dec 8 the command was missing, and R646's agent gave up on "command not found").
- **Audit:** [`autofix_audit.py`](scripts/autofix_audit.py) `recipes` reports how many failed scheduled jobs of the last 14 days have a dispatch recipe; `prs` checks every bot PR and every hour of state against the done criteria (cap, GPU proof, root cause named, format, forbidden paths, still green after merge).

### 5.10 CI ledger (shadow)

**Purpose.** Know which tests failed, in which run, on which commit and image, from the job logs themselves, and group them into problems with their fix PR, so that nothing downstream has to read those facts back out of an agent's prose. Today CI autofix finds a problem's tests by matching file names in the daily summary's text ([`own_tests()`](scripts/autofix_select.py)); a problem whose text names no file has no tests for it (30 of about 229 problems from Nov 9 to Dec 15, R706 among them). The ledger is the first step of the redesign in sglang-ci notes 36 §18. It runs **in shadow** next to the CI monitor: by default nothing but [`ledger_compare.py`](scripts/ledger_compare.py) and the shadow summary below read it, and the daily issue moves onto it when the repository variable `DAILY_SUMMARY_SOURCE` is set to `ledger`.

**Flow** ([`ledger.py`](scripts/ledger.py) [`tick()`](scripts/ledger.py)). [`ci-ledger.yml`](.github/workflows/ci-ledger.yml) runs it after each CI-monitor run, off the monitor's path, so it never delays the monitor, its finalize steps or autofix (GitHub ran 1 of 23 hourly schedules on its first day, hence the trigger on the monitor), and every 3 hours in case the monitor stops (a tick looks back 26 hours). With `DAILY_SUMMARY_SOURCE` set to `ledger`, the `ledger` job of [`ci-monitor.yml`](.github/workflows/ci-monitor.yml) runs it instead, after the matrix and before the summary, and `ci-ledger.yml` only backfills. It runs no agent and no code from the monitored repos, so it runs on a GitHub-hosted runner, with the job's own token for the writes:
1. **Collect** ([`collect()`](scripts/ledger.py)). For every monitored workflow, with the monitor's event and branch filters, it lists the runs created in the last 26 hours plus [`LOOKBACK_HOURS`](scripts/ledger.py) (14 days: a job can end a day after its run starts, and a failed job can be re-run days later), and reads the jobs of those updated since the window opened. A window holding more runs than the API returns for one query ([`RUNS_API_CAP`](scripts/ledger.py), 1,000) is read in halves ([`list_runs()`](scripts/ledger.py)). It reads every job of every attempt ([`run_jobs()`](scripts/ledger.py): a job that failed and passed on a re-run still failed once). Each run read is kept in `runs/<date>.json` (its state, its jobs' outcomes on their latest attempt and the names of the jobs that passed and the IDs and names of those that failed (a name that two jobs share passed only when both did), gate jobs left out, [`run_summary()`](scripts/ledger.py)), for the summary's workflow table and for telling a failure back again from one that continues. Each failed, timed-out or cancelled job that ended in the last 26 hours and is not recorded yet is read once ([`record_job()`](scripts/ledger.py)); gate jobs are skipped as in the monitor. A job whose log cannot be read yet is left unrecorded and read again next tick, unless GitHub still answers 404 or 410 [`LOG_GONE_HOURS`](scripts/ledger.py) (6 hours) after the job ended: that log is gone (a runner that died before it uploaded it), and the job is recorded as its steps say it ended; the evidence says such a job, and one that got no runner, has no log, rather than leave its problem unread; a run or job that cannot be read is skipped without losing the rest, and each workflow's jobs are written as soon as it is read.
2. **Read the log** ([`parse_job_log()`](scripts/job_results.py)). Code, not an agent, reads the failed tests: run_suite's per-file segments and verdicts, pytest's result lines and short summary, unittest's `FAIL:` lines, Miles' `FAILED: <file>` verdicts, and each `[mono-ci]` step of an sgl-amd-mono log on its own (failures in a step that ran the mono release baked into the image carry that step's name as `context`, since they fail whatever the tested commit does), and a failed check of its harness whose own step names no failed test (`check server-startup: fail: …`: the server did not start, an accuracy run) as a failure of its own, `check <name>`, that job's. A test counts by its last attempt in the job; one that passed on a retry is listed apart. run_suite's own verdict per file (`{"file": …, "passed": …}` in its TIMINGS block) decides over what the segments suggest. When a step or job is killed (a timeout, a cancel, a signal: exit codes 129–192, not 255), the test that was running is blamed, or its file when the log never names it. Each reading says how complete it is: `complete`, `partial` (the harness's own counts, such as `Test Summary: 47/50 passed` or pytest's `4 failed`, name more failures than the lines do) or `none`. Test paths are made the repo's ([`repo_path()`](scripts/job_results.py): pytest's `sglang/…` from sglang's `python/`, Miles' `/root/miles/…`), so the fix PR lookup finds the commits that touched them. The tested commit and image are read from the log too: actions/checkout's commit, or for sgl-amd-mono the `CI_PR_SHA` its harness tests (its checkout is main's harness), with the PR a PR test ran for (`CI_PR`). A test's error is pytest's short-summary message, else the last `E` line of its failure report, else its class's failed setup. A file that failed with no test named gets one from a crash's stack (the test function faulthandler shows after `Fatal Python error`); a file that hung or was killed stays file-level, and the last test the log shows starting in it (`[CI Test Method]`, or pytest's) is kept as `running_when_killed`, a lead and not a claim, since the hang can come after it. A job whose log names no test (a lost runner, a cancelled run, a build, a failed setup step) is recorded with what went wrong: its kind, failed steps, last `##[error]` line, and [`classify_infra()`](scripts/autofix_ci.py)'s verdict.
3. **Incidents and problems** ([`update_problems()`](scripts/ledger.py)). An incident is one failing test (repo, file, test name), or one job-level failure (the job without partition or runner, what went wrong, and the signature of the job's last exception before the failed step ended, when it says something, without the GPU, rank or temporary file it names ([`job_exception()`](scripts/job_results.py), [`job_signature()`](scripts/ledger.py)): the `register_kernel` import crash of Dec 16 is not the same step's failure of Dec 3; when records read before the ledger kept the exception are read again, the old problem stays with its oldest part, and a cause split off gets an ID of its own, which it never takes back from the report). A job that only lists other jobs' failures again (sgl-amd-mono's `report`, which fails whenever another job of its run did, [`AGGREGATOR_JOBS`](scripts/ledger.py)) has no incident of its own, unless it is the only failed job of its run (the PR test's CODEOWNERS rule); one that only checks that a PR may run (its PR test's `gate`, which fails by design without `run-ci`, [`NOT_FAILURES`](scripts/ledger.py)) never has one. A PR test that a newer push to its PR, or the PR's close, cancelled has only the failures it had before (not the test the cancel cut short): its log cannot tell such a cancel from a time-out, so the annotations of its run's jobs say so ([`superseded()`](scripts/ledger.py), read once a run when its jobs are recorded; a job that waited on other jobs has none and goes with its attempt of the run; annotations not read yet leave the job for the next tick, as a log does, until [`LOG_GONE_HOURS`](scripts/ledger.py) after it ended). A PR test's failures are that PR's incidents, keyed with its number, and never join main's ([`run_pr()`](scripts/ledger.py): sgl-amd-mono's PR test, started by a label or by hand, names its PR at the end of the run's name and in its log; another workflow tests a PR only in a `pull_request` or `pull_request_target` run, since GitHub lists PRs on scheduled runs of `main` too). A PR whose number cannot be read is scoped by its run. Incidents are grouped into problems ([`group_problems()`](scripts/ledger.py)): the tests of one file that fail with one specific error are one problem (a parametrized contract test that fails for several plugin files is several), those whose error says nothing join the file's one specific error when they failed only in jobs that failed with it too (else they are a problem of their own: a bit-exact mismatch on every ROCm is not the FP8 error of one), and tests that fail with one specific error (addresses, long numbers and absolute paths taken out, quoted names and relative paths kept, [`signature()`](scripts/ledger.py)) are one problem across files; a bare `AssertionError`, an exit code, a wrapped `CalledProcessError`, an abort or a server that did not come up or exited, whatever its exit code (`retry() exceed maximum number of retries`, `Server process exited with code 1`, `Scheduler worker exited`), joins nothing: the Wan2.2-Animate server killed on Dec 16 is not the Wan2.1 one of Dec 5. A job-level failure whose exception stops telling causes apart that way keeps its problem, and causes that can no longer be told apart merge with their links; a failure of the same step with no exception never takes the problem of a cause that still fails. A problem keeps its ID from tick to tick: when it splits, the part with most of its incidents keeps it (of a problem of tests, the part still failing on its newest failure's day first: its note and fix are about what still fails); when two merge, the older ID stays and keeps both IDs' links.
4. **Fix PRs** ([`find_fixes()`](scripts/ledger.py)). Each problem of main that failed in the last [`FIX_CHECK_DAYS`](scripts/ledger.py) (3) gets its fix PR looked up the way CI autofix does ([`find_fix_pr()`](scripts/autofix_select.py), without scanning open PRs' diffs): in its repo (radixark/miles for the Miles workflows), a PR since its first failure that names one of its test files and was not in its newest failing run. A problem known only by its files (a hang, a crash with no test named) takes only a PR whose title says it fixes something (`[Fix]`, `[Test]`, `[CI]`, `[Revert]`, "fix"): any PR that touched the file, a refactor say, would match it otherwise. Times are the runs' creation, not the jobs' start: a run tests the commit it was created on, and an MI35x job can start a day later. It is recorded with `"source": "code"` and looked up again every [`FIX_CHECK_HOURS`](scripts/ledger.py) (6), and after the problem splits; at most [`FIX_CHECKS_PER_TICK`](scripts/ledger.py) (8) problems a tick, least recently checked first, and none after the search API's rate limit (30 a minute, shared with CI autofix on the same tick). A code-found fix that no longer counts is cleared. A backfill (`--until`) looks up none.
5. **Link to the daily report** ([`link_report()`](scripts/ledger.py)), while its summary is the agent's (a summary rendered from the ledger teaches it nothing, and its links would undo a split). Each ledger problem records the daily report's problems that share a job and name one of its files (for a job-level problem, that name no test either), most shared jobs first, with their suspect and fix PR, marked `"source": "report"`.
6. **Display IDs** ([`assign_groups()`](scripts/ledger.py)). Every problem gets the ID the summary shows (`group`, `R…`). It keeps the one it had: the display ID goes with the problem ID, so after a split the part that keeps the old problem's ID keeps its display ID and the other part gets a new one (a file whose tests now fail with two errors is two causes), and after a merge the oldest problem's wins. A problem without one takes the daily report's problem it is linked to that day (not one its incidents had before it split off), so the report's IDs, which autofix and the suspect-PR comments are keyed by, carry over, and several files the report put under one cause stay one problem; but not an ID another problem holds that the report does not link to it, since while the report still numbers problems it can give a number the ledger already gave to something else. Else it gets the next free one, above every ID in use and never below the report's `next-free-id`; while the agent-written report still numbers problems, the ledger's own start at [`SHADOW_ID_BASE`](scripts/ledger.py) (10000), so a number the report gives later never means another problem in the ledger (IDs are hidden from readers). Yesterday's report's last next free ID is kept (`day_floor`): an ID taken from today's report at or above it was given today. Problems that share an ID are shown as one.

**The summary from the ledger** ([`ledger_render.py`](scripts/ledger_render.py), with `DAILY_SUMMARY_SOURCE` `shadow` or `ledger`; the two jobs of [`ledger-summary.yml`](.github/workflows/ledger-summary.yml), called after a tick: from `ci-ledger.yml` for `shadow`, from `ci-monitor.yml` before its finalize job for `ledger`):
1. **Notes** (`notes`, a self-hosted runner, [`notes_step()`](scripts/ledger_render.py)). When the day changed, a problem of today has a job the last notes did not cover or failures they did not know (the ledger split or merged it since), or a problem left today or changed its kind (a new one turns continuing a day after its first failure; the day's status and ask change), the Daily Summary Notes agent ([`daily-summary-notes.md`](agent/tasks/daily-summary-notes.md)) reads the problems as the ledger has them (`problems.md`, with each one's earlier notes), the evidence code read for the problems it is asked about (`evidence.md`, [`evidence_context()`](scripts/ledger_render.py)): the lines of the newest job's log of each workflow (of the newest job that has one; a PR test's apart from main's) that show how it failed, and of today's first job when that one failed another way, at most [`EVIDENCE_JOBS`](scripts/ledger_render.py) (4), cut by [`failure_excerpt()`](scripts/job_results.py) to the test's own report, output or traceback in the step and file attempt that ran it, never another test's lines (pytest-xdist's interleaved output gives only the result line); and for a problem of main (not a Miles nightly or a step that ran the code baked into the image, which test the image's code), its first failing run (the earliest created), the last run of its workflow on main before it that ran one of that run's failing jobs' suites and did not fail it (as for back again below: not a benchmark run that skipped the point), and the commits between the two commits (`git log before..first`, from the compare API) that touched the test files or the files the traceback goes through. Each log is read once (of a log longer than 50 MB, the attempt of the file it quotes), without retries, the reads stop after [`EVIDENCE_SECS`](scripts/ledger_render.py) (10 minutes), and what could not be read says so; the repo of each commit is named. A problem none of whose logs could be read is not counted as covered unless the agent writes about it, so the next run asks again. It gets no per-job analyses: it establishes the causes from the evidence, the logs and the code, once per problem instead of once per job. It is asked to write notes only for the changed problems (`problems.md` says "notes asked this run" at their heading), at most [`NOTES_PROBLEMS_PER_RUN`](scripts/ledger_render.py) (15) a run, halved for each failed run of the day: first the new and back-again ones the last notes did not cover, then the one waiting longest (since its oldest job the notes did not cover), so problems that fail again every tick cannot keep one waiting, and the problems of a failed run last, so one the agent cannot finish does not hold up the others; the rest wait for the next tick and keep what the notes covered, and the others keep their notes (on its first busy day live, rewriting all of them took it past its 40-minute timeout; 15 took it 21 minutes that day). When more wait than that, up to [`NOTES_PARALLEL`](scripts/ledger_render.py) (3) agents run at once on the runner, each on a batch of its own, the first in the sglang checkout and each other one in a worktree of it named for the run ([`run_notes_batches()`](scripts/ledger_render.py)); the evidence is read once for all of them and each gets its own problems' part, so a busy day's new problems all have notes within about two hours (a cold start's 85–102 problems: about 6 hours one agent a tick, 2 with three): each sees every problem and writes notes, regroups and splits for its batch only, the first that wrote the day's notes gives them, an agent whose notes have the wrong shape failed, and a batch whose agent failed is asked again, last, while the others' notes are kept. A draft saved from an agent that timed out is a failure, not its answer. A run where the agent was asked and failed is counted once (a re-run of its publish job, or of an older one, is not another), before anything is published; a count that cannot be written does not stop the facts going out. `problems.md` shows each problem's newest 15 rows, so a changed problem's new job is among them. The block holds: per display ID a title in plain words, the top hypothesis with its confidence, disconfirming evidence and evidence links, a suspect PR, a fix PR, the triage; for the day the TL;DR bullets, the ask and a note per workflow; `regroup`, display IDs it found to be one cause, and `split`, test files of a display ID it found to have another cause. The job has no write token (`AGENT_GH_TOKEN` when set, else the bot's `GH_PAT`, as the monitor's agents have) and writes nothing but an artifact (one name per run, so a re-run of the publish job alone finds it): the notes, which ledger problems each display ID covered (only the IDs `problems.md` showed it, the only ones its notes may name), and any error. It fails when the agent did, so "Re-run failed jobs" asks it again.
2. **Publish** (`publish`, GitHub-hosted, code only, [`publish_step()`](scripts/ledger_render.py)). The notes are mapped to today's display IDs through the ledger problems they covered, merged ones followed ([`rekey()`](scripts/ledger_render.py)): an ID whose problems now sit under several IDs, or that would share one with another, is dropped for the next run to redo. They are checked ([`validate_notes()`](scripts/ledger_render.py)): only IDs the agent was shown (as mapped); notes of the wrong shape are an agent failure; an unknown confidence becomes `SPECULATION`; an evidence link must be a GitHub run, job, PR, commit or file page and nothing after it; a `FACT` or `HIGH` hypothesis with no evidence link becomes `MEDIUM`; a suspect needs a hypothesis, is never more certain than it, and must pass the same checks as the summary agent's `suspect-prs` entries; lists must be lists; `@` is neutralised and long text cut at a word. A split (those files' problems get a new ID) and a regrouping (chains resolve to their end; an ID sent into two IDs, or a cycle, would swap problems and is refused) are applied to the ledger, and a failed write fails the job rather than publish IDs the ledger does not hold; and the notes are kept in `notes.json`: a note the agent wrote replaces the earlier one whole, an ID no longer shown loses its note, and what was regrouped and why is logged there. With them goes what they cover, as the ledger stood when the agent was asked, which the next notes step compares ([`coverage()`](scripts/ledger_render.py)): each of today's problems' kind and failures (incident keys), and its jobs: of an ID the agent wrote about, the jobs it was shown (under any ID, so a regrouping brings the other ID's), which its note also keeps; of another, the jobs it was shown under that ID, while the ID still holds the failures it held then, so after a split, a regrouping or a merge by the ledger it is asked again. A re-run of a publish job whose notes are kept already, or older than those kept, only publishes; one that runs more than two hours after its notes step publishes into today's issue. Then [`render()`](scripts/ledger_render.py) writes the summary in the layout of [§5.1](#51-ci-monitor-and-the-daily-report): the TL;DR counts (problems with a job in the last 24 h: new, back again when the run of its first job today came more than 36 h after the last one before and a completed run like today's failing ones (the same workflow, ROCm version, and main or the same PR) between them ran one of today's failing jobs' suites (in any partition or on any runner; sgl-amd-mono's Saturday `weekly` job runs its `nightly` one's checks, not the other way round) and did not fail it: the suite passed there, or each of its failed jobs failed only on tests the ledger read, none of them this problem's (a weekly workflow's or a weekly ROCm leg's failure that never passed in between continues, and so does a benchmark point the runs in between skipped, while a test that passed in a job another test kept red is back; a run recorded before the ledger kept its jobs' outcomes counts when it completed and was not cancelled; one whose earlier failures are older than the jobs read is back only when such a run came since), continuing) and the agent's bullets, ask and status (the status only when the day's notes are from the last 24 h); the workflow table from `runs/` (runs of the last 24 h and unfinished ones, passed and failed jobs, failed jobs per completed run over the last 7, the change from yesterday's last run; for sgl-amd-mono's PR test the PRs and summed outcomes, no trend); a section per new or back-again problem and per problem the agent wrote about in the last 24 h, with its status, hypothesis, evidence links, fix and a table of its jobs (one row per run, test file, test function and error; the parameters of one test share a row); one row per other problem in "Continuing from earlier days"; the quiet problems of main of the last 7 days (the PR tests' only counted); a per-workflow drill-down, one line per failed job; and the jobs the issue's analyses cover that the ledger has not read yet. The fix shown is the PR the agent named, checked by code ([`_checked()`](scripts/ledger_render.py)): one that is closed, does not exist, or was merged before a run that still failed (each of the problem's failures on main came again after it merged, as CI autofix judges it; not judged for PR tests, a step that ran the image's code, the Miles tests or a fix in another repo) is not shown, and the fix line says why. The line says what ties the fix to the problem, worked out when its note is written, within [`LINK_SECS`](scripts/ledger_render.py) ([`link_fixes()`](scripts/ledger_render.py)): the failing test files, or the files their tracebacks go through, that it changes (from logs read whole), else a failing test file its title or body names, else the agent's judgment alone (said only of one ledger problem whose logs were all read); the PRs are read with one try and a short wait, within [`PR_SECS`](scripts/ledger_render.py) a publish. Without one, the ledger's code-found PR that passes the same checks is shown as a possible fix (⚠️) and counted apart in the TL;DR, unless the agent's fix note names it: then the agent judged it no fix. The hidden markers are the ones the rest of the bot reads: `<!-- R… -->` at each heading and row, the In-flight fix line and fix cell (the sglang-ci dashboard reads ✅ as a fix and ⚠️ as a candidate; CI autofix reads the ledger instead, [`load_ledger_problems()`](scripts/autofix_select.py)), `job-clusters` (every job of today's problems, analysed by an agent or not: the suspect-PR comments take a job's workflow and run from the ledger; the analysed jobs in no problem as `unclustered`), `suspect-prs` from the checked notes with the agent's fix as `fix_pr`, so the suspect's author is asked to review it rather than told their PR broke CI (a fix PR the code found by file name is shown but is only a lead there; a suspect is held back while its problem has a job its note was not written on, one waiting for its turn or asked and left without a usable note ([`judged()`](scripts/ledger_render.py))), and `next-free-id`. Over GitHub's size limit the drill-down goes first, then the quiet problems, then table rows, then sections become rows; a cut table still names the cut rows' files, so every problem keeps its hidden ID and test files. Past that (about 900 problems in a day) the suspects' evidence is cut and the last rows are left out, continuing problems before new and back-again ones, with a note. It goes to the day's `[CI Ledger] Daily Report (shadow)` issue (found by title, label `ci-ledger`; created with a short body and then edited, since GitHub refuses a new issue's long body) with `shadow`, or into the daily issue's summary with `ledger`; the day is the one the notes were written for, and in the first two hours of a UTC day before the monitor opened the new issue, yesterday's. When the agent or the notes step failed, or its notes could not be used, the facts are still published, under an "agent did not work" notice with its last good notes, and the job fails (R6). `--mode print` writes nothing.

**Comparing with the daily issue.** `python scripts/ledger_compare.py --date YYYY-MM-DD` ([`compare()`](scripts/ledger_compare.py)) reads that day's issue the way CI autofix does ([`load_problems()`](scripts/autofix_select.py)) and lists the failed jobs only one side has, the jobs whose failed tests differ, the commits and image tags the analyses do not state, and, for every problem autofix saw without tests, the tests or job-level failure the ledger has for its jobs.

**Things to know**
- **Reads and writes** of the `ledger` branch use the job's own `GITHUB_TOKEN` (`contents: write`), through the contents API; the monitored repos are read with `GH_PAT`. A read takes a file's content and version from one commit, and a write names that version, so two writers cannot lose an update: the losing write fails. `ci-ledger.yml` runs one at a time (concurrency group `ci-ledger`); a backfill dispatched while a monitor run ticks the ledger may fail that way. The branch is created on first use, as a root commit with no code.
- **A recorded job is final**, until the parser that read it changes: a re-run of the tick reads nothing twice, but each record keeps the [`PARSER_VERSION`](scripts/job_results.py) that read it and how the job ended (its kind of failure and failed steps), and every live tick (not a backfill) reads the logs of the last 15 days' records of an older parser again, newest day first, within about [`REREAD_SECS`](scripts/ledger.py) (2 minutes; each download is bounded by what is left, without retries) ([`reread()`](scripts/ledger.py)): a parser fix reaches the failures it would have read otherwise. A record is read on a copy and replaced only when all of it worked; a job that never had a log of its own (no runner, or it lost it), whose log is gone, or that could not be read (or its job not fetched) 3 times for this parser keeps what it had; a rate limit (429, or 403 with no requests left) stops it until the next tick, while another 403 is that job's failure; a commit, image or PR the log does not state stays. A job whose failures change is marked (`reread_at`): its problem's notes are asked again (a problem left for a later run keeps that job uncovered), and its suspect is held back until then; a note is dated when the agent read the evidence, not when it was published. Not covered: a re-read that moves a job to another problem, or finds an earlier failure, leaves the remaining problem's suspect as it was; and two ticks at once (the workflows keep them apart) can leave problems a tick behind the jobs. Jobs stay in `jobs/<date>.json`; incidents and problems cover the last [`KEEP_DAYS`](scripts/ledger.py) (45). A write the contents API refuses as a conflict (another file's commit moved the branch meanwhile), answers with a server error or not at all may have been made all the same: it is sent again, after [`GH_RETRY_DELAYS`](scripts/utils.py) and for at most [`PUT_SECS`](scripts/ledger.py), until the file holds what was sent, and fails as a conflict when the file holds another writer's ([`GitHubStore.put()`](scripts/ledger.py)); a day's jobs file another writer changed meanwhile is then read again and this tick's new jobs added to it.
- **Backfill and local runs**: `--local <dir>` keeps the ledger in a directory, `--since`/`--until` pick the window, `--no-fix-lookup` skips the fix PRs, and `LEDGER_LOG_CACHE` keeps the downloaded logs (a PR Test job log is often 20 MB).
- **Known gaps**: a file that hangs in a test class's setup, or a runner that prints file verdicts only (Miles), has no test function in its log, so the ledger knows only the file. A run re-run more than 14 days after it was created is not read.

---

## 6. Operations

### Accounts and tokens

| Account | Role |
|---|---|
| **bingxche** | Owns this repo; registers the self-hosted runners (needs admin) |
| **amd-bot** | Posts every public comment, review and reaction on sglang |
| **bingxche** | Also authors CI autofix's branches, GPU re-runs and PRs on sglang and sgl-amd-mono, and the `/tag-and-rerun-ci` comment that starts an sglang PR's CI (bingxche has write access to sglang) |

| Token | Used for |
|---|---|
| `secrets.GH_PAT` (amd-bot's PAT, `repo` scope) | Workflows: reading GitHub, posting as amd-bot |
| `GH_PAT` given to `setup.sh` (bingxche's PAT: `repo`, `workflow`, `admin:repo_hook`) | Registering the runners; runner-1's hourly `ci-monitor.yml` dispatch |
| `BOT_PAT` given to `setup.sh` (`--bot-pat`, optional) | runner-1's comment watcher. Without it the watcher uses the `--pat` token, so its 🚀 claims come from that account (the current deployment) |
| `secrets.AGENT_GH_TOKEN` (optional, read-only) | Handed to agents in place of `GH_PAT` |
| `secrets.SGLANG_CI_TOKEN` (optional) | Coverage audit, in place of `GH_PAT` |
| `secrets.AUTO_RERUN_TOKEN` (optional) | [Auto-rerun](#auto-rerun)'s re-run calls only; needs Actions write on sgl-project/sglang |
| `secrets.RUNNER_STATUS_TOKEN` (optional) | Runner health: listing the monitored repos' runners, which amd-bot's read access cannot |
| `github.token` of the GitHub-hosted ledger jobs ([`ci-ledger.yml`](.github/workflows/ci-ledger.yml), the `ledger` job of [`ci-monitor.yml`](.github/workflows/ci-monitor.yml), the `publish` job of [`ledger-summary.yml`](.github/workflows/ledger-summary.yml)) | The [CI ledger](#510-ci-ledger-shadow)'s reads and writes of this repo's `ledger` branch (`contents: write`); the `publish` job also writes the summary (`issues: write`): the shadow issue, or with `DAILY_SUMMARY_SOURCE=ledger` the daily issue's body, as github-actions[bot]. None of these jobs runs an agent. The monitored repos are read with `GH_PAT` |
| `GH_PAT` in the runner containers (bingxche's, from `setup.sh --pat`), or `secrets.AUTOFIX_TOKEN` if set | CI autofix's publish job: pushing `bingxche/autofix-*`, dispatching on it, opening PRs, on sglang and sgl-amd-mono (bingxche has write on both). Code refuses any other branch or account. Pushing a change under `.github/workflows/` needs the `workflow` scope |

### Repository secrets and variables

Settings → Secrets and variables → Actions.

| Secret | Value |
|---|---|
| `GH_PAT` | amd-bot's GitHub PAT |
| `LLM_GATEWAY_KEY` / `LLM_GATEWAY_URL` | AMD LLM Gateway key and endpoint (e.g. `https://llm-api.amd.com/Anthropic`) |
| `AGENT_GH_TOKEN` | Recommended: a read-only token for the CI-status agents, which read content anyone can write |
| `SGLANG_CI_TOKEN` | Optional: another ROCm/sglang-ci admin's PAT for the coverage audit |
| `RUNNER_STATUS_TOKEN` | Optional: a token that can list the monitored repos' self-hosted runners (e.g. `GET /repos/sgl-project/sglang/actions/runners`), for the runner health check. Read only; never given to an agent |
| `AUTOFIX_TOKEN` | Optional: a token for CI autofix's writes in place of the runners' `GH_PAT` (see above) |
| `CRUSOE_PROBE_KEY` | Optional: the private key CI autofix's [GPU probes](#gpu-probes) log in to Crusoe with |
| `AUTO_RERUN_TOKEN` | Optional: a token with Actions write access on `sgl-project/sglang`, used only to re-run failed jobs. Without it, auto-rerun is a dry run. See [Auto-rerun](#auto-rerun) |

| Variable | Value |
|---|---|
| `USE_AGENT` | `true`: agent mode for review and CI status (API mode otherwise) |
| `SUSPECT_PR_COMMENTS` | `dry-run` (default), `post`, `off` |
| `SUSPECT_PR_COMMENTS_MILES` | The same for radixark/miles PRs: `dry-run` (default), `post`, `off` |
| `AUTO_RERUN` | `on` (default when unset), `dry-run`, `off`. See [Auto-rerun](#auto-rerun) |
| `AUTOFIX_MODE` | CI autofix's switch: `off` (default, also when unset), `live` |
| `DAILY_SUMMARY_SOURCE` | The daily summary: `agent` (default when unset: the Daily Cross-Workflow Summary agent writes it), `shadow` (that, plus the ledger's in a `[CI Ledger]` shadow issue), `ledger` (rendered from the [CI ledger](#510-ci-ledger-shadow)) |
| `AUTOFIX_MAX_PER_HOUR` | Optional: problems CI autofix may start per hour (default 3) |
| `AUTOFIX_RERUN_TEST` | Optional: `off` makes CI autofix re-run whole jobs instead of sglang's rerun-test.yml (default on) |
| `COVERAGE_AUDIT_MODEL` | Optional `--model` for the coverage audit (default `opus`) |

### Runners

[`runner/setup.sh`](runner/setup.sh) builds the runner image ([`runner/Dockerfile`](runner/Dockerfile): Python 3.12, Node 22, the pinned Claude Code CLI) and starts 10 containers. Runners 2–10 only run jobs. Runner-1 also runs the comment watcher daemon and the hourly `ci-monitor.yml` dispatch ([`runner/entrypoint.sh`](runner/entrypoint.sh)).

```bash
bash runner/setup.sh --pat <bingxche PAT> --claude-env .secrets/claude.env --use-agent
```

Options: `--bot-pat`, `--llm-gateway-key` / `--llm-gateway-url`, `--image <registry image>` (pull instead of build), `--build`, `--count`, `--name`, `--repo`. Re-running `setup.sh` replaces the containers. GitHub can show the runners offline for a few minutes afterwards ("A session for this runner already exists"), until the old sessions expire.

`.secrets/claude.env` (gitignored) configures Claude Code in every container:

```
ANTHROPIC_API_KEY=dummy
ANTHROPIC_BASE_URL=https://llm-api.amd.com/Anthropic
ANTHROPIC_CUSTOM_HEADERS=Ocp-Apim-Subscription-Key: <your-key>
ANTHROPIC_MODEL=opus[1m]
ANTHROPIC_DEFAULT_OPUS_MODEL=Claude-Opus-5.5
ANTHROPIC_DEFAULT_SONNET_MODEL=Claude-Sonnet-5.5
ANTHROPIC_DEFAULT_HAIKU_MODEL=Claude-Haiku-5.5
CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1
```

Each alias must name a model the gateway serves. A stale one (once `Claude-Sonnet-4.7`) makes those tasks fall back to the default model. A new model can need a newer CLI: bump the version pinned in `runner/Dockerfile` and rebuild.

Containers share nothing with the host except the read-only `entrypoint.sh` and a tool-cache volume. The bot code is cloned to `/tmp/bot`; sglang is cloned on demand to `/workspace/sglang`.

### Applying changes

| What changed | Workflows | runner-1 daemons |
|---|---|---|
| `scripts/`, `agent/` | next run picks it up after `git push` | `docker restart amd-ci-bot-runner-1` |
| `.github/workflows/` | immediately | — |
| `runner/entrypoint.sh` | — | `git pull` on the host + restart runner-1 |
| `runner/Dockerfile`, `.secrets/claude.env` | — | re-run `setup.sh` |
| Secrets / variables | immediately | — |

Logs: `docker logs -f amd-ci-bot-runner-1`. Restart all: `for i in $(seq 1 10); do docker restart amd-ci-bot-runner-$i; done`.

### Testing and validating a change

```bash
# Unit tests (standard library unittest)
PYTHONPATH=scripts python3 -m unittest discover -s tests -p 'test_*.py'

# Any use case on a runner, with every GitHub write blocked (run inside a runner container)
python3 scripts/validate_live.py monitor|crossrun|daily|ledgersummary|tracker|cistatus|review

# CI-status replay and scoring against hand-labelled cases
python scripts/check_ci_for_pr.py 40771 --no-post --head-sha <sha> --as-of <time> --out-dir runs/40771
python scripts/eval_ci_status.py --runs runs

# Suggested extra CI: replay every case (3 at a time, no posting), then score
python scripts/eval_ci_status.py --selection --runs runs-sel --run-missing --parallel 3
```

`validate_live.py` reads `VALIDATE_WORKFLOW`, `VALIDATE_HOURS`, `VALIDATE_JOB_FILTER`, `VALIDATE_PR`, `VALIDATE_DATE`, `VALIDATE_LOOKBACK`, `VALIDATE_LEDGER_DIR` (`ledgersummary`: where its copy of the ledger is kept, the days of jobs and runs the live run reads, so a second run reuses it), `VALIDATE_NOW` (`ledgersummary`: run as of that ISO time, UTC unless it says, on a directory kept from then, which is neither refreshed nor ticked; the daily issue it reads is as it is now) and `VALIDATE_LEDGER_ANALYSES` (`ledgersummary`: `1` also gives the notes agent the per-job analyses, to compare its notes with and without them). Give each case its own `AGENT_WORKSPACE`, so it does not touch the runner's `/workspace`.

### Disaster recovery

The bot is stateless: all state is on GitHub. To move it to a new host, install Docker, clone this repo, copy `.secrets/claude.env`, and run `setup.sh` with the PATs. Check `docker ps` (10 containers), the runners page (online), and `docker logs amd-ci-bot-runner-1` (watcher and monitor loop started).

---

## 7. Reference

### Monitored workflows

[`MONITORED_WORKFLOWS`](scripts/monitor_ci.py), in report order:

```
release-docker-amd-rocm10.yml
release-docker-amd-rocm720-nightly.yml
release-docker-amd-gfx1151-nightly.yml
release-docker-amd-miles-rocm10-nightly.yml
release-docker-amd-miles-rocm724-nightly.yml
pr-test-amd.yml
nightly-test-amd.yml
nightly-amd-mi355x-disagg.yml
nightly-benchmark-amd.yml
nightly-test-amd-miles-rocm10.yml
nightly-test-amd-miles-rocm10-mi30x.yml
amd-aiter-scout.yml
sgl-project/sgl-amd-mono/nightly-amd.yml
sgl-project/sgl-amd-mono/pr-test-amd.yml
radixark/miles/pr-test-rocm.yml
```

The same list is `DEFAULT_WORKFLOWS` in [`ci-monitor.yml`](.github/workflows/ci-monitor.yml). Upstream runs ROCm 10, 7.2.4 and 7.2 as matrix legs inside `pr-test-amd.yml` and `nightly-test-amd.yml`. `amd-ci-job-monitor.yml` (housekeeping) and the tag-only `release-docker-amd.yml` are not monitored. sgl-amd-mono's `pr-test-amd.yml` has no scheduled runs: it runs once per PR, on a label or by hand, so all its runs count (`PER_PR_WORKFLOWS`). Of radixark/miles' `pr-test-rocm.yml`, only the scheduled runs on `main` count, like every workflow but AITER Scout; its PR runs are each PR's own.

### Command lines

Every script prints its options with `--help`. The common ones:

```bash
python scripts/monitor_ci.py --output stdout --hours-back 24 --workflows pr-test-amd.yml
python scripts/daily_cross_workflow_summary.py --bot-repo bingxche/sglang-ci-bot [--date YYYY-MM-DD]
python scripts/runner_health.py --output stdout [--workflows nightly-amd-mi355x-disagg.yml]
python scripts/suspect_pr_comments.py --bot-repo bingxche/sglang-ci-bot --mode dry-run
python scripts/failure_tracker.py --bot-repo bingxche/sglang-ci-bot [--no-use-agent]
python scripts/review_pr.py 1234 --no-post [--focus "..."]
python scripts/check_ci_for_pr.py 1234 --no-post
python scripts/analyze_url.py --url <run or job URL> [--bot-repo bingxche/sglang-ci-bot]
python scripts/autofix.py fix|publish --bot-repo bingxche/sglang-ci-bot [--handoff dir] [--mode live] [--smoke-problem R386 --smoke-date 2026-11-08 --smoke-base <sha> [--smoke-job <name part>]]
python scripts/autofix_audit.py --bot-repo bingxche/sglang-ci-bot [--days 14] recipes|prs
python scripts/ledger.py [--local dir] [--since 2026-12-14 --until 2026-12-14T23:59:59] [--report-issue N] [--no-fix-lookup]
python scripts/ledger_compare.py --date 2026-12-14 [--local dir] [--json out.json]
python scripts/ledger_render.py notes|publish [--notes-file ledger-notes.json] [--mode shadow|ledger|print] [--local dir] [--no-notes]
```

Agent mode is the default everywhere; `--no-use-agent` (or `USE_AGENT=false`) selects API mode.

### Environment variables

| Variable | Used by | Description |
|---|---|---|
| `GH_PAT` / `BOT_PAT` / `GITHUB_TOKEN` | all scripts | GitHub token, in that order of preference by most scripts |
| `BOT_REPO` | `ensure_daily_issue.py`, `order_daily_comments.py`, `runner_health.py` | The bot repo hosting the daily issue |
| `RUNNER_STATUS_TOKEN` | `runner_health.py` | Token for listing the monitored repos' runners (default: the GitHub token; without access, pickups are read from the jobs) |
| `LLM_GATEWAY_KEY` / `LLM_GATEWAY_URL` | API mode | AMD LLM Gateway key and endpoint |
| `USE_AGENT` | all scripts | `false` / `0` / `no` selects API mode (default: agent mode) |
| `ANTHROPIC_API_KEY` / `ANTHROPIC_BASE_URL` / `ANTHROPIC_CUSTOM_HEADERS` / `ANTHROPIC_MODEL` | Claude Code | Gateway access and default model, from `claude.env`; the shadow review's agent calls `ANTHROPIC_BASE_URL`'s host at `/Unified` |
| `AGENT_MODEL_<TASK>` | agent mode | Model for one task (e.g. `AGENT_MODEL_FAILURE_TRACKER_DATA`), overriding `AGENT_TASKS` |
| `AGENT_WORKSPACE` | agent mode | Base directory for the sglang clone and worktrees (default `/workspace`) |
| `AGENT_GH_TOKEN` | agent mode | Read-only token given to agents in place of `GH_PAT` / `GH_TOKEN` |
| `AGENT_ARCHIVE_DIR` | agent mode | Copy each agent's prompt and session log (secrets redacted) here; the CI-status workflow uploads it |
| `AGENT_PARALLEL` | `monitor_ci.py` | Agents per matrix job (default 3) |
| `AGENT_TIMEOUT_SECS` / `AGENT_MAX_TURNS` | per-job analysis, daily summary | Per-job timeout (2400 in the workflow and in code) and turns (150 in the workflow; 1000 per job, 200 for the summary in code) |
| `CROSS_JOB_TIMEOUT_SECS` / `CROSS_JOB_MAX_TURNS` | `utils.cross_job_analysis` | Cross-Job Summary budget (1800 s, 100 turns) |
| `CROSS_RUN_TIMEOUT_SECS` | `monitor_ci.py` | Cross-Run Pattern Analysis timeout (1200 s) |
| `DAILY_SUMMARY_TIMEOUT_SECS` | `daily_cross_workflow_summary.py` | Summary agent timeout (1800 s) |
| `AUTO_RERUN` / `AUTO_RERUN_TOKEN` | `monitor_ci.py` → `auto_rerun.py` | Mode (`on`, `dry-run`, `off`) and the token for the re-run calls |
| `BUILD_DAILY_SUMMARY` | `monitor_ci.py` | `false` skips the summary refresh (legacy alias `BUILD_DAILY_BOARD`); the workflow sets it when `DAILY_SUMMARY_SOURCE` is `ledger` |
| `DAILY_SUMMARY_SOURCE` | `ledger_render.py` | Where `publish` writes the summary: `shadow` (default) or `ledger` (the repository variable of the same name) |
| `AGENT_MAX_TURNS` / `DAILY_SUMMARY_TIMEOUT_SECS` | `ledger_render.py` (the notes agent) | Its turn limit (200) and timeout (2400 s: it reads the ledger's problems and the evidence cut from the logs, and works out the causes itself) |
| `MILES_CAUSE_FIX_URL` | Miles analyses | The sglang-ci dashboard's Miles cause/fix payload (default `https://rocm.github.io/sglang-ci/api/miles/cause-fix.json`) |
| `TRACKER_AGENT_TIMEOUT_SECS` / `TRACKER_AGENT_MAX_TURNS` | `failure_tracker.py` | Tracker extraction budget (1800 s, 80 turns) |
| `SUSPECT_PR_COMMENTS` / `SUSPECT_PR_COMMENTS_MILES` | `suspect_pr_comments.py` | Mode: `dry-run`, `post` or `off`; the second for radixark/miles PRs |
| `AUTOFIX_MODE` / `AUTOFIX_MAX_PER_HOUR` / `AUTOFIX_RERUN_TEST` | `autofix_config.py` | The switch, `off` (default) or `live`; problems started per hour (3); `off` to re-run whole jobs instead of rerun-test (on) |
| `AUTOFIX_PROBE_KEY_FILE` | `autofix_probe.py` | The Crusoe probe key's file; set by `ci-autofix.yml` from `CRUSOE_PROBE_KEY`. Unset, `gpu-probe` runs nothing |
| `AUTOFIX_TOKEN` | `autofix.py` (publish job) | bingxche's PAT for branches, dispatches and PRs on sglang and sgl-amd-mono; the workflow passes the runners' `GH_PAT` |
| `AUTOFIX_AGENT_TIMEOUT_SECS` / `AUTOFIX_AGENT_MAX_TURNS` | `autofix_config.py` | Fix agent budget (7200 s, 400 turns; effort max is slow) |
| `AUTOFIX_REVIEW_TIMEOUT_SECS` / `AUTOFIX_REVIEW_MAX_TURNS` | `autofix_config.py` | Review agent budget (3600 s, 150 turns); the turns also bound each stage of the GPT shadow review's agent |
| `AUTOFIX_SHADOW_TIMEOUT_SECS` | `autofix_config.py` | The GPT shadow review agent's three stages together (1200 s) |
| `CI_STATUS_AGENT_TIMEOUT` / `CI_STATUS_OUT_DIR` | `check_ci_for_pr.py` | Agent timeout (2400 s); where to save the evidence pack and verdicts |
| `SGLANG_CI_TOKEN` | `coverage-audit.yml` | ROCm/sglang-ci token, in place of `GH_PAT` |
| `COMMENT_AUTHOR` | review, CI status | Set by the watcher; shown as "requested by" |
| `PR_BODY` | `check_pr_rules.py` | The PR description, passed by `pr-checks.yml` (or `--body-file`) |
| `EVAL_CASE_TIMEOUT_SECS` | `eval_ci_status.py --run-missing` | Time limit for one replayed case (4200 s); a case over it is left unscored |
| `LEDGER_TOKEN` | `ledger.py`, `ledger_render.py` | Token for the `ledger` branch writes and the summary (the GitHub-hosted jobs pass their own `GITHUB_TOKEN`; default `GH_PAT`); never in a job that runs an agent |
| `LEDGER_LOG_CACHE` | `ledger.py` | Directory to keep downloaded job logs in, for backfills |
| `VALIDATE_*` | `validate_live.py` | See [Testing and validating a change](#testing-and-validating-a-change) |

### Repository layout

```
agent/            AI behavior, and nothing else
  ground-rules.md   Ground Rules for every task
  tasks/            one methodology + output format per Task: line
  api-prompts.md    API-mode prompt templates
scripts/          everything that runs (see the feature map)
tests/            unittest suites, one per script area; test_readme.py checks this README
evals/            hand-labelled CI-status cases
runner/           Dockerfile, setup.sh, entrypoint.sh for the self-hosted runners
docs/             architecture.mmd (diagram source), architecture.png (rendered), render-diagram.sh
.github/
  workflows/        one workflow per feature, plus pr-checks.yml
  pull_request_template.md   the README / Tests / Design rules / Validated lines
AGENTS.md         the only rules for changing this repo, read by every AI tool
CLAUDE.md         the one line @AGENTS.md, for Claude Code (the bot's own agents never load it)
```
