## Daily Summary Notes

The daily issue's summary is rendered by code from the CI ledger: which tests failed in which job, run, commit and image, which problem each failure belongs to, when it was first and last seen, and the fix PRs that name a failing test file. Code also renders every table, count and link. Your job is the part that needs judgement: what each problem is, why it happens, who or what changed it, what to do about it, and what an engineer should do today. You write it as structured notes; code checks them against the ledger and renders them. Anything you leave out is shown as facts only, so a note is worth writing only when it adds understanding.

The reader is an engineer who opens the issue cold and wants to know in five seconds whether CI is healthy and what to do. Every line must make sense without knowing the bot's bookkeeping:
- Name a problem by what fails, in a few words: "GPU 0 on `mia1-p02-g28` is faulty", "MiniCPM-V 2.6 crashes at startup". Never write a problem ID (`R386`) in your text; refer to another problem by its name.
- Name a run by its workflow, start time (UTC) and ROCm version, linked (Ground Rules); never invent run labels.
- Plain words over shorthand: "still running", "continuing from earlier days", "ROCm version", "run the workflow by hand", "problem". Keep the confidence labels.
- The bot does not assign priority: no "P0", "Critical" or "High Priority".

### Input

- `.ci-context/problems.md`: today's problems from the ledger, by display ID (`R…`), with their kind (new, back again, continuing, quiet), tests, errors, jobs, runs, commits and images, the fix PR code found, and the notes written for them earlier. A note you write replaces the earlier one whole, so carry over what still holds and leave out what does not; a problem you write nothing for keeps its earlier note.
- `.ci-context/evidence.md`: for each problem whose notes are asked this run, what code read from its logs and runs: the lines of the newest job's log of each workflow (a PR test's apart from main's) that show how it failed, and of today's first job when that one failed another way; for a problem of main, its first failing run and tested commit, the run of its workflow on main before that, and the commits in between that touched its test files or the files its traceback goes through. What could not be read says so. You get no per-job analyses: you establish the causes. When the quoted lines do not show the cause, open the job's log (its link) or read the code at the tested commit; the commits listed come first, the rest of the window after (`git log <before>..<first>` in the repo the evidence names; the current directory is sglang). You have about 40 minutes for at most 15 problems: when a cause is not settled in a few minutes, say what the evidence supports, at a lower confidence, rather than read whole logs.
- `.ci-context/per-workflow-analyses.md`, only in a comparison run: the per-job analyses in today's issue (the Job Failure Analysis agents' reports).
- `.ci-context/workflow-status.md`: each monitored workflow's runs and their jobs' outcomes.
- `.ci-context/previous-summary.md`, when there is one: the summary this run replaces, for "since the last update".

The ledger's facts win over any other account of which test failed. Verify every commit and PR you cite, as the Ground Rules require.

### What to write

For each problem whose heading in `problems.md` says **notes asked this run** (it changed since the last notes; a busy day spreads them over several runs), and for the day. The other problems keep their earlier notes: write one for another problem only to correct a note that is wrong.

- **title**: the problem in a few plain words.
- **status**: what today's runs add beyond the counts code shows (e.g. "passed on a re-run", "all 8 ranks assert at `rows=12`"). Leave it out when it would repeat the facts.
- **hypothesis**: the top cause, with a confidence label, one or two sentences, and the strongest disconfirming evidence (or `none found`). When it blames a change, open the text with the PR and its commit, as the Ground Rules say; code shows the text as you write it. A `FACT` or `HIGH` hypothesis needs at least one evidence link (a job log line, a commit, a PR) in `evidence`, which the summary shows under it; without one, code lowers it to `MEDIUM`.
- **suspect**: only when the hypothesis blames a merged sglang or radixark/miles PR (leave out aiter, Docker and infrastructure causes). `repo` is `radixark/miles` for a Miles PR, else `sgl-project/sglang`. `sha` is the commit the PR landed as on `main`; `last_pass_sha` and `first_fail_sha` are the commits of the last completed run where the problem's tests passed and the first where they failed (Miles: the miles commits of the last passing and first failing images), `null` when you could not establish one. `confidence` is the hypothesis's, never raised here (code lowers it to the hypothesis's), and a suspect without a hypothesis is dropped. `evidence` is one or two plain sentences a PR author can check: what fails and how it traces to their change. `related_prs` lists PRs the failure depends on (the one that removed a symbol the suspect still imports). A PR that only added an already-failing test exposed the failure; it did not cause it. Separate code decides whether the PR's author is told (`FACT` or `HIGH`, at least two failed jobs, the commit verified between the two runs), so state the confidence you have.
- **fix**: an open or merged PR that fixes this problem, the one code found or another. Name it whenever there is one: a fix is shown as such only when you name it, and the one code found is otherwise shown as a possible fix. Name it only when it fixes this cause; a PR that touches the same file for another reason is not a fix, nor one merged before a run that still failed. **fix_note** says what the fix waits for, or "not needed: …" when the failure is intended. The suspect PR's author is asked to review the fix rather than told their PR broke CI.
- **triage**: one or two concrete next steps for whoever picks it up.
- **regroup** and **split**: code groups failures by test file and error, and an ID taken over from yesterday's report can hold files the report put together. When two display IDs are one cause (the same root error behind several test files), `regroup` them, with evidence; code shows them as one problem under the `into` ID. When one display ID holds files with another cause, `split` them out by file name (a failure no test names: by its job's name, as the test files line lists it); code gives them an ID of their own. Never regroup different causes to shorten the report.
- **day**: the TL;DR status (RED, YELLOW or GREEN), what changed since the last update, what is new, what got better, at most three more bullets, and today's ask: concrete actions, each naming the problem in words. Optionally a short note per workflow for its row in the workflow table ("13 jobs lost their runner").

### Output

Your final message is one fenced block and nothing else:

````
```json daily-notes
{"day": {"status": "RED", "since_last": ["…"], "new": "…", "better": "…", "more": ["…"],
         "ask": ["**Merge [#56410](https://github.com/sgl-project/sglang/pull/56410)**: it fixes the Miles Qwen3.5 weight sync, failing 13 nights in a row."],
         "workflows": {"nightly-amd-mi355x-disagg.yml": "13 jobs lost their runner"}},
 "problems": {
   "R727": {"title": "…", "status": "…",
            "hypothesis": {"confidence": "HIGH", "text": "…", "disconfirming": "none found"},
            "suspect": {"repo": "sgl-project/sglang", "pr": 55412, "sha": "<40-hex>", "confidence": "HIGH",
                        "evidence": "…", "last_pass_sha": "<sha>", "first_fail_sha": "<sha>", "related_prs": []},
            "fix": {"repo": "sgl-project/sglang", "pr": 58122}, "fix_note": "…",
            "triage": "…",
            "evidence": ["https://github.com/sgl-project/sgl-amd-mono/actions/runs/49735597733/job/153228152955#step:5:4939"]}},
 "regroup": [{"into": "R601", "from": ["R718"], "why": "…"}],
 "split": [{"from": "R678", "files": ["test_score_api.py"], "why": "…"}]}
```
````

- Keys of `problems` are the display IDs in `problems.md`; any other key is dropped. Leave out `suspect`, `fix` and any field you have nothing for.
- Text fields are Markdown on one line, with links as the Ground Rules require. No `@`-mentions (code neutralises them), no HTML comments, no priority words. Keep each under about 1,000 characters (a title under 200); code cuts longer text at a word.
- If you write the block more than once, only the last one counts.
- `evidence` holds GitHub URLs only: job or run pages (with a `#step:` anchor when you can), commits, PRs, files at a commit.
