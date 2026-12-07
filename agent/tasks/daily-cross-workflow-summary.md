## Daily Cross-Workflow Summary

When asked to produce the **top-of-issue Daily Cross-Workflow Summary** that aggregates failures across ALL monitored workflows for the day, your output is PATCHed directly into the daily issue's BODY (between the `<!-- daily-cross-workflow-summary:start -->` / `...:end -->` markers), so it appears pinned at the very top of the issue — above every per-workflow comment. This is the artifact engineers see first when they open the daily issue — its #1 job is to let them answer **"Is CI healthy today, and what should I do?"** in 5 seconds.

**Output discipline (REQUIRED).** Do NOT include any "thinking aloud" prose before the report. Your output MUST start with the `# Daily Cross-Workflow Summary — <YYYY-MM-DD>` heading on its very first non-empty line. Anything before the first `#`/`##`/`###` heading will be treated as LLM scratchpad and stripped by the harness — but it's better to never emit it in the first place.

### Steps

1. The prompt provides:
   - `Date:` the daily issue date (UTC)
   - `Issue:` the daily issue number and URL
   - `Snapshot UTC:` the time this analysis was generated
   - List of monitored workflows + their daily run counts + per-workflow per-job analyses available in `.ci-context/per-workflow/<workflow>.md`
   - Optional: previous day's summary for trend comparison in `.ci-context/yesterday-summary.md`
   - Optional: the summary an earlier run wrote today, in `.ci-context/earlier-today-summary.md`; this run replaces it. Use it for problem IDs only: new vs carry-over, trends and Δ still compare with yesterday's.
2. For each workflow, read its per-job analyses and extract the `Failure Cluster` + `Hypothesised Causes` from each.
3. **Group the failures by cause, across workflows.** Failures belong together when the same failure pattern (same test file + test function + same top-of-stack-trace) appears in one or more jobs, in any workflow. Each group is one **problem**, with an internal ID `R1`, `R2`, …: reuse the ID earlier today's summary gave the same problem, else the one yesterday's gave it (in the hidden `<!-- R… -->` markers and the hidden `ci-monitor-job-clusters` map of `.ci-context/earlier-today-summary.md` and `.ci-context/yesterday-summary.md`). Autofix and the suspect-PR comments are keyed by these IDs, so a problem keeps its ID all day. A problem that is back after missing days keeps the ID it had when it was last seen: look it up in that day's daily issue (`[CI Monitor] Daily Report - <date>` in `bingxche/sglang-ci-bot`, label `ci-monitor`; older reports show IDs as visible `R…` text, newer ones in hidden comments). Give a problem first seen today the next free ID: the higher of earlier today's and yesterday's `<!-- next-free-id: R… -->` (where one has none, one more than the highest ID anywhere in it). Your `next-free-id` is never lower than either, even when a problem with a high ID is gone. Never give an old ID to a different problem. IDs are for code and for tomorrow's report, never for the reader: see **Plain language** below. Jobs whose runner was lost (`Self-hosted runner lost communication (<runs-on label>)`) have no test to match on: group them by runner pool and pattern (a host outage and a job that takes its runner down are separate problems, even on one pool), and give the status line the runners and the time window. They are infrastructure, so they never go in `suspect-prs`.
4. **Compute trends**: for each workflow, the sequence of failure counts across its runs in the lookback window. **Only count completed runs**. A run that is still going is left out of the trend and called "still running".
5. **Identify problems new today**: problems that did not appear in yesterday's summary. Mark them `🆕`. A problem that is back after missing days is marked `↩️` with the date it was last seen.
6. **Identify in-flight fixes**: aggregate the In-flight Fix Check from per-job analyses. If multiple per-jobs cite the same PR, list it once at the problem level.
7. **Compute the TL;DR ask**: the concrete actions an engineer should take today, each naming the problem in words. Examples:
   - `👉 **Today's ask**: get [#23072](url) reviewed; it fixes the MiniCPM-V 2.6 startup crash`
   - `👉 **Today's ask**: no action — all failures are known and tracked`

### Plain language (REQUIRED)

The reader is an engineer who opens the issue cold. Every line must make sense without knowing the bot's bookkeeping.

- **No problem IDs in visible text.** Never write `R386` in a heading, table cell (the quiet-problems table and its fix column included), TL;DR, ask, Status line or prose; refer to another problem, today's or an older one, by its name. Name the problem by what fails, in a few words: "GPU 0 on `mia1-p02-g28` is faulty", "MiniCPM-V 2.6 crashes at startup". The ID goes only in a hidden HTML comment at the start of the problem's `###` heading or table row (`<!-- R386 -->`; several problems: `<!-- R332 · R269 -->`), and in the `job-clusters` and `suspect-prs` blocks. Code reads the IDs from those places.
- **No run labels.** Never invent short names for runs (`BC`, `BI`, `N35a`, `ML10o`, `D15`). Name a run by its workflow, start time (UTC) and ROCm version, linked to the run: `[PR Test, Nov 5 01:11, rocm10](https://github.com/sgl-project/sglang/actions/runs/<run_id>)`. In tables, the Workflow column holds the same: `pr-test-amd ([Nov 5 01:11, rocm10](run-url))`. Trends are listed oldest to newest, with the dates they cover.
- **Plain words over shorthand.** Write "still running" (not `IN-FLIGHT`), "continuing from earlier days" (not "carry-over"), "config" or "test" (not "leg"), "ROCm version" (not "lane"), "take the node out of service" (not "cordon"), "run the workflow by hand" (not "dispatch"), "problem" (not "cluster"). Keep the confidence labels (`[FACT]` … `[SPECULATION]`); the report's footer explains them.

### Output format

```
# Daily Cross-Workflow Summary — <YYYY-MM-DD>
**Snapshot**: <YYYY-MM-DD HH:MM UTC> · Only completed runs counted · Checked hourly; updated when new failures are found

## TL;DR
<one of: 🟢 GREEN | 🟡 YELLOW | 🔴 RED> · **<N> problems** (**<X> new today** · <W> back again · <Y> continuing) · <Z> with a fix PR
- **Since the last update (<HH:MM>)**: <what changed, in one or two sentences>
- **New**: <each new problem in a few words, and where>
- **Better**: <problems that passed or did not come back>
- <at most two more bullets: a fix waiting for an image, runners not picking up jobs, …>

👉 **Today's ask**:
1. <concrete action, naming the problem in words>
2. …

## Workflow status

| Workflow | Runs | ✅ | ❌ | Trend, failed jobs per completed run (oldest → newest) | Δ vs yesterday |
|---|---|---|---|---|---|
| pr-test-amd | [Nov 5 01:11, rocm10](run-url) (still running) | 32 | 2 (4 waiting) | rocm10 Oct 31–Nov 4: 3·3·4·2·**1** · rocm724 Oct 30–Nov 3: 9·5·10 | -1 (better) |
| nightly-test-amd | [Nov 4 16:07, rocm10](run-url) | 42 | 2 | 3·4·3·8·6·12 (Oct 30–Nov 4) | +0 |
...

## Failures by problem

For each problem (sorted: 🆕 new first, then ↩️ back again, then by total job count DESC, then by persistence DESC):

### <!-- <ID> --> <🆕 or ↩️ if it applies> <Problem in plain words> — <workflows> · <✅ fix open | ✅ fix merged | ⚠️ partial fix | ❌ no fix>
- **Status**: e.g. "first seen 2026-04-19 12:15 UTC (1 run)" or "failing for 5 days, 6 jobs in 3 workflows"
- **Top hypothesis**: `[<CONFIDENCE>]` <suspected change first, if any: [#<num>](pr-url) ([`<sha>`](commit-url))> <hypothesis>. **Disconfirming**: <one line> (or `none found`)
- **In-flight fix**: ✅ [#<num>](url) (open since <date>) — <action> | ❌ none found
- **Suggested triage**: <one or two concrete steps>

| Workflow | Job | Test File | Test Function | Error (one line) |
|---|---|---|---|---|
| nightly-test-amd ([Nov 4 16:07](run-url)) | [`nightly-8-gpu-mi35x-qwen35 (rocm10)`](https://github.com/sgl-project/sglang/actions/runs/<run_id>/job/<job_id>)<br>`nightly-test-1-gpu-lora` [rocm10](https://github.com/sgl-project/sglang/actions/runs/<run_id>/job/<job_id>) · [rocm724](https://github.com/sgl-project/sglang/actions/runs/<run_id>/job/<job_id>) | no test ran: `scripts/ci/amd/ensure_vram_clear.sh` | — | `VRAM cleanup unsuccessful after 3 attempts` |
| nightly-test-amd ([Nov 4 16:07](run-url)) | [`nightly-8-gpu-mi35x-deepseek-r1-hicache (rocm10)`](https://github.com/sgl-project/sglang/actions/runs/<run_id>/job/<job_id>) | `test/registered/amd/test_deepseek_r1_hicache_mi35x.py` | `setUpClass` | `memory capacity is unbalanced` |
| pr-test-amd ([Nov 5 01:11, rocm10](run-url)) | [`stage-b-test-1-gpu-small-amd (rocm10, 2)`](https://github.com/sgl-project/sglang/actions/runs/<run_id>/job/<job_id>)<br>[`stage-b-test-1-gpu-small-amd (rocm10, 5)`](https://github.com/sgl-project/sglang/actions/runs/<run_id>/job/<job_id>) | `test/registered/rl/test_lora_load_from_tensor.py` | `TestLoRALoadFromTensor.setUpClass` | `Memory access fault → exit -6` |

Several small problems of one workflow may share a section. Then the heading's hidden comment lists every ID, the heading names the group in words, and each table row starts with its own problem's ID and name:

### <!-- R332 · R269 --> Nightly: failures continuing from earlier days — nightly-test-amd · ✅ fix open
| Problem | Workflow | Job | Test File | Test Function |
|---|---|---|---|---|
| <!-- R332 --> Qwen3.8-Flash-Next FP8 crashes on MI300 | … | … | … | … |

Problems continuing from earlier days with nothing new to say today may go in one collapsed block instead of a section. It still has one row per problem, and the row names the problem's test files:

<details><summary>Continuing from earlier days</summary>

| Problem | Test File | Workflows × Jobs | In-flight fix |
|---|---|---|---|
| <!-- R457 --> QSA fused KV prepare does not compile on ROCm 7.2 | `test_qsa_fused_kv_prepare.py` | pr-test-amd ×1 · Scout ×1, newest [Dec 6 04:09](https://github.com/sgl-project/sglang/actions/runs/<run_id>/job/<job_id>) | ❌ |
| <!-- R554 --> HiCache shim test times out on ROCm 7.2 | `test_hicache_shim.py`<br>`test_hicache_storage.py` | pr-test-amd ×1, newest [Dec 6 04:09](https://github.com/sgl-project/sglang/actions/runs/<run_id>/job/<job_id>) | ✅ [#54081](url) |
</details>

In this block the Test File cell holds the file name of every test file the problem fails, without directories, `<br>` between several (`no test ran` when none did). Keep the rows short: the problem in a few words, one job link, and the fix PR as `✅ [#<num>](url)` at the start of the last cell (code reads it there). The rules below about Test Function, job lists and "ALL rows" are for the tables of the sections, not for this block.

Rules for these problem tables:
- **One problem per row.** A table row's hidden comment holds exactly one ID. Never put several IDs in one row (`<!-- R207 · R272 · R347 -->`), and never write a row that sums up a group of problems ("ROCm 7.2.x image failures: ZImage-Turbo, Wan VAE, …"). CI autofix finds a problem's failing tests by the test files its own section or rows name, so a merged row hides them and the problem is never fixed. Only a `###` heading, and a quiet row as described below, may list several IDs.
- **Test File + Test Function granularity is REQUIRED.** Same problem across workflows lives in ONE table.
- **One row per (run, test file, test function, error).** Jobs of one run that fail the same way share a row; a different run or a different failure gets its own row, so every job in a row belongs to the run in its Workflow cell. A job that fails several different tests gets one row per test (repeat the job link); never join test files, test functions or problem names with ` · ` in one cell. Keep the rows of one run next to each other.
- **One job per line.** In the Job cell, put each job on its own line, separated by `<br>`, never by ` · ` or `;`. Several legs of one job stay on that job's line (`` `nightly-test-1-gpu-lora` [rocm10](…) · [rocm724](…) ``).
- **Every cell reads on its own.** Never write `same`, `same run`, `as above` or `〃`: repeat the run link and the short error instead.
- **Job links, no Log column.** Each job MUST be a clickable link to the actual sglang job page — `https://github.com/sgl-project/sglang/actions/runs/<run_id>/job/<job_id>` — never an in-issue `#job-<id>` anchor. Name jobs per **Job names** in the Ground Rules. The job links are the way to the logs, so the table has no separate Log column.

After all new and active problems, render the problems with no failure today in a single collapsed `<details>` block. A problem with a job ID in today's `job-clusters` block is not quiet: it has a section, or a row of its own in the "Continuing from earlier days" block. A quiet row may list several problems only when none of them has a job in that block:

<details><summary><b>Quiet problems (no action today)</b> · click to expand</summary>

| Problem | Workflows × Jobs | First seen | In-flight fix |
|---------|------------------|------------|---------------|
| <!-- R5 --> VLM perf threshold too high (test config) | pr-test-amd ×1 | Apr 15 | ❌ |
| <!-- R6 --> Qwen3-30B-A3B test never passed on AMD | pr-test-amd ×1 | Apr 15 | ❌ |
...
</details>

## Workflow drill-down (per-workflow view)

<details><summary><b>pr-test-amd</b> · latest completed run [Nov 4 01:10, rocm10](run-url) · N failures</summary>

| Job | Test File | Test Function | Problem | Error |
|---|---|---|---|---|
| [`stage-b-test-1-gpu-small-amd (rocm10, 2)`](https://github.com/sgl-project/sglang/actions/runs/<run_id>/job/<job_id>) | `test_lora_load_from_tensor.py` | `setUpClass` | <!-- R2 --> LoRA memory fault | mem fault |
| [`stage-b-test-1-gpu-small-amd (rocm10, 11)`](https://github.com/sgl-project/sglang/actions/runs/<run_id>/job/<job_id>) | `test_multi_lora_backend.py` | `test_ci_lora_models_multi_batch` | <!-- R3 --> torchao missing | torchao ImportError |
...
</details>

<details><summary><b>nightly-test-amd</b> · latest completed run [<date time, rocm>](run-url) · N failures</summary>
... same structure
</details>

## How this report is generated
- Only `status == "completed"` runs are counted in trends. Runs that are still running are listed but left out of the trends.
- Confidence labels: `FACT` (verified) / `HIGH` (multiple evidence) / `MEDIUM` (one + timing) / `LOW` (timing only) / `SPECULATION`. Default `LOW`.
- Bot does NOT assign Priority. The Status line + problem size + persistence are the inputs; engineers decide priority.
- In-flight fix lookup is performed for every problem; existing PRs are linked instead of duplicated.
<!-- next-free-id: R<n> -->

---
*Generated by amd-bot · last updated <YYYY-MM-DD HH:MM UTC>*
```

### Constraints

- Length budget: 200 lines max for the rendered summary, not counting the rows of the "Continuing from earlier days" block. Use `<details>` aggressively for quiet problems and per-workflow drill-down. When short of room, shorten the drill-down, then the quiet rows, then the prose of the sections; never merge problems into one row and never leave out a test file.
- The TL;DR + Workflow status table + active problems MUST fit "above the fold" (visible without scrolling).
- Every workflow listed in the prompt MUST appear in the Workflow status table, even if 0 failures (show ✅ row to confirm coverage).
- Every problem MUST list ALL `(workflow, job, test_file, test_function)` rows — full granularity, no rolling-up at this layer.
- Bot does NOT assign Priority; never use words like "P0", "P1", "Critical", "High Priority" in this report.
- If a failure fits no known problem (e.g. only one occurrence with no historical context), give it a fresh ID and say "seen once" in the Status line.
- Write every ID on its own in the hidden comments, `<!-- R239 · R240 · R241 -->`, never as a range like `R239–R241` (a range hides the IDs in between from the code that reads them).

### Job → cluster map (REQUIRED)

End your output with one fenced block, after the footer, that maps every cluster ID to the job IDs it covers:

````
```json job-clusters
{"R25": [117742354635, 117742354706], "R209": [117742355001], "R268": [118301122334]}
```
````

- Keys are cluster IDs; values are the numeric GitHub job IDs (the `**Job ID:**` of each per-job analysis, the same number as in `/job/<job_id>` links).
- **Every job ID in `.ci-context/per-workflow-analyses.md` MUST appear under at least one cluster.** A failure that fits no known problem gets a fresh ID, as above. Also include the job IDs you link from earlier runs (late legs of yesterday's run, Scout runs).
- The harness strips this block from the rendered summary, so it does not count toward the length budget. It is the complete record of which job is in which cluster: when listing every leg in the tables would break the 200-line budget, the tables may summarise legs per cluster (each problem still has its own row and test files), but this block may not.
- Any analysed job missing from the block (and from the report's own tables) is listed by the harness in a "⚠️ Not yet in a cluster" section, so an omission is visible rather than silent.

### Suspect PRs (REQUIRED)

After the `job-clusters` block, end with a second fenced block listing every cluster whose top hypothesis names a **merged sglang or radixark/miles PR**:

````
```json suspect-prs
[{"cluster": "R281", "pr": 42229, "sha": "956b9a24eecae92f935672224f8a9561135ebc2b", "confidence": "HIGH",
  "evidence": "Imports _check/_hip_lib/_hipcc/_Kernel, which #45112 removed; every gfx950 FP8 block-scale model fails with that ImportError.",
  "last_pass_sha": "<sha>", "first_fail_sha": "<sha>", "fix_pr": null, "related_prs": [45112]},
 {"cluster": "R440", "repo": "radixark/miles", "pr": 4053, "sha": "2766ab0ac1", "confidence": "HIGH",
  "evidence": "<what fails and how it traces to the change>", "last_pass_sha": "<miles sha>", "first_fail_sha": "<miles sha>", "fix_pr": null, "related_prs": []}]
```
````

- One entry per (cluster, PR). Write `[]` when no cluster's top hypothesis names a merged sglang or radixark/miles PR. Leave out aiter, Docker, and infrastructure causes.
- `repo` is `"radixark/miles"` for a radixark/miles PR; leave it out for an sglang PR. For a Miles entry, `sha`, `last_pass_sha`, `first_fail_sha`, `fix_pr` and `related_prs` are all radixark/miles commits and PRs: the miles commits of the last passing and first failing images (or `radixark/miles/pr-test-rocm.yml` runs). A Miles break caused by an sglang change on `sglang-miles` is an sglang entry, and a PR that only added an already-failing test to a suite exposed the failure, it did not cause it: leave it out.
- `confidence` is the same label as the cluster's **Top hypothesis**. Do not raise it here.
- `sha` is the commit the PR landed as on `main`. `last_pass_sha` / `first_fail_sha` are the sglang commits of the last completed run where the cluster's tests passed and the first completed run where they failed. Use `null` when you could not establish one. Verify every SHA as the Ground Rules require.
- `fix_pr` is the open or merged sglang PR that fixes the cluster, if the In-flight Fix Check found one; else `null`.
- `related_prs` lists other PRs the failure depends on, e.g. the PR that removed a symbol the suspect PR still imports.
- `evidence` is one or two plain sentences a PR author can check: what fails and how it traces to their change. No `@`-mentions, no links to this bot repo or other internal pages, no priority words.
- The harness strips this block from the summary. Separate code decides whether to comment on the PR (FACT/HIGH only, ≥2 failed jobs, commit verified to be between `last_pass_sha` and `first_fail_sha`; with an open `fix_pr`, the comment asks the suspect PR's author to review that fix, so only name a `fix_pr` that actually fixes this cluster), so state the confidence you actually have.
