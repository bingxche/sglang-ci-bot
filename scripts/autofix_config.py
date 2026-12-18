"""ci-autofix's switch and limits, in one place.

The switch is the repository variable ``AUTOFIX_MODE``, read by
``mode_from_env()``: ``off`` (the default) does nothing at all, ``live`` runs.
Nothing else needs setting; ``AUTOFIX_MAX_PER_HOUR`` is optional (default 3).
The rest are constants: whose name autofix writes under, which workflows it
fixes, attempts, agent budgets, and size limits.
"""

import os

from utils import MONO_NIGHTLY_WORKFLOW, MONO_PR_TEST_WORKFLOW, REPO, workflow_repo

MODES = ("off", "live")
DEFAULT_MODE = "off"
DEFAULT_MAX_PER_HOUR = 3
MAX_ATTEMPTS = 2

# The account whose token pushes, dispatches and opens the PRs. It is the
# only person the queue notice @-mentions, as the owner of the switch (R2), and
# every branch the bot pushes, dispatches on or deletes starts with its name.
AUTOFIX_LOGIN = "bingxche"
NOTIFY_USER = AUTOFIX_LOGIN
BRANCH_PREFIX = f"{AUTOFIX_LOGIN}/autofix-"

# Agent budgets: effort max is slow, so these are generous (R9).
AGENT_TIMEOUT_SECS = int(os.environ.get("AUTOFIX_AGENT_TIMEOUT_SECS", "7200"))
AGENT_MAX_TURNS = int(os.environ.get("AUTOFIX_AGENT_MAX_TURNS", "400"))
REVIEW_TIMEOUT_SECS = int(os.environ.get("AUTOFIX_REVIEW_TIMEOUT_SECS", "3600"))
REVIEW_MAX_TURNS = int(os.environ.get("AUTOFIX_REVIEW_MAX_TURNS", "150"))
# A follow-up in an agent's own session that only asks for its block again: the fix agent's report
# (with this timeout), and a GPT shadow review stage (its turns only, within SHADOW_TIMEOUT_SECS).
FOLLOW_UP_TIMEOUT_SECS = 1800
FOLLOW_UP_MAX_TURNS = 10
# The GPT shadow review agent's three stages together (``autofix_shadow.py``); 103–211 s on four replayed attempts.
SHADOW_TIMEOUT_SECS = int(os.environ.get("AUTOFIX_SHADOW_TIMEOUT_SECS", "1200"))
# A dispatched run that has not finished its jobs by then is given up.
DISPATCH_TIMEOUT_HOURS = 24
# Crusoe has no queue to wait in: a run not done by then goes to the ARC fallback.
SPUR_TIMEOUT_HOURS = 6
# Scheduled runs read back per job when checking that a failure is not flaky, and how
# many of the workflow's latest scheduled runs are looked through to find them: PR Test runs
# 2–3 times a day and its rocm720 and rocm724 legs once a week, so 30 reach the week before.
HISTORY_RUNS = 6
HISTORY_SCAN = 30
# Open PRs whose files are scanned for the test file, newest first.
MAX_OPEN_PRS_SCANNED = 300
# A fix PR that was already open while the test still passed, and has stayed open this long,
# no longer holds autofix back: the fix rides in a change made for something else, as in #48701
# for R427 on Nov 11. Autofix tries anyway and links it. A PR opened after the break always
# holds autofix back (``blocks_now()``, ``build_plan()``).
FIX_PR_STALE_HOURS = 24
# Words the PR's prose may have (links and code blocks not counted): the spec's
# "about 250", with 10% slack so a precise, hedged text is not rejected at 262.
MAX_BODY_WORDS = 275
# GitHub rejects comments over 65,536 characters; the log comment carries the state.
MAX_COMMENT_CHARS = 60_000
MAX_STATE_DIFF = 6_000
MAX_PREVIOUS = 12_000
# A disputed fix's patch in the notice that hands it to NOTIFY_USER, so it can be read and applied
# (cut beyond, and the cut said), and how many ticks try to post that notice before giving up.
MAX_DISPUTE_DIFF = 30_000
DISPUTE_TRIES = 3
# Failing jobs' log artifacts handed to the fix agent: an artifact name must look like logs
# (sgl-amd-mono's are `mono-ci-<model>`: result.json and each step's log), and these caps keep
# `.ci-context/artifacts/` small.
ARTIFACT_NAME_RE = r"fail|log|error|crash|debug|dump|^mono-ci-"
MAX_ARTIFACT_BYTES = 50_000_000   # an artifact zip larger than this is not downloaded
MAX_ARTIFACT_FILE_CHARS = 200_000  # each text file: its last this many characters
MAX_ARTIFACT_TOTAL_CHARS = 1_000_000
MAX_ARTIFACT_FILES = 200        # files kept in all (each is a context file)
# A model-unavailable problem gives up after this many hours, so it stops taking a slot.
MAX_UNAVAILABLE = 3

PR_TEST_WORKFLOW = "pr-test-amd.yml"
PR_TEST_EXTRA_WORKFLOW = "pr-test-amd-extra.yml"
NIGHTLY_WORKFLOW = "nightly-test-amd.yml"
DISAGG_WORKFLOW = "nightly-amd-mi355x-disagg.yml"
# Crusoe's Spur workflow: re-runs a suite on Crusoe's MI355X nodes, from `main` with a `ref`
# input, without the ARC queue. Only MI35x failures use it, for the suites it offers.
SPUR_WORKFLOW = "test-amd-mi35x-spur.yml"
# sglang's rerun-test.yml: runs only the named test files and selectors of a registered AMD suite, in that
# suite's container, on main with the autofix commit in `pr_head_sha` (no Docker Hub secret then). A
# 2026-12-16 trial: R671's test went red on its base and green on the fix, 3 minutes each, on an MI300.
RERUN_WORKFLOW = "rerun-test.yml"
# A fix touching these is re-run as the whole job: rerun-test runs the test file alone, with its own
# workflow and CI scripts taken from main.
RERUN_SKIPS = (".github/", "scripts/ci/", "test/run_suite.py", "python/sglang/test/ci/")
SPUR_GPU = "mi35x"
# Workflows whose scheduled failures the bot fixes. sgl-amd-mono's nightly tests mono `main`
# on the newest SGLang image; its fixes are branches and PRs on sgl-amd-mono.
AUTOFIX_WORKFLOWS = (PR_TEST_WORKFLOW, NIGHTLY_WORKFLOW, DISAGG_WORKFLOW, MONO_NIGHTLY_WORKFLOW)
# ROCm versions whose failures the bot fixes. rocm720/rocm724 legs run weekly and their PRs sat
# unreviewed: of the bot's sglang PRs up to Dec 16, 5 for rocm10 merged, 0 of 8 for rocm720/724 did.
# Their failures still count in a problem's history; only the re-run (and so the fix) is rocm10's.
FIX_ROCM = ("rocm10",)
# The bot opens no workaround PRs from then on (repo owner, 2026-12-16); the audit judges older ones by
# the rules they were opened under (a ### Workaround section and label; a skip passed verification).
NO_WORKAROUND_SINCE = "2026-12-17T00:00:00Z"
# Jobs that only list again what the workflow's other jobs failed: sgl-amd-mono's `report`
# fails with every model job, and its analysis names their tests.
AGGREGATOR_JOBS = {MONO_NIGHTLY_WORKFLOW: ("report",)}
# Dispatch targets preferred when several cover a problem's tests: sgl-amd-mono's `common` runs only
# the unit and common kernel tests.
CHEAPEST_TARGETS = ("common",)
# The repos autofix pushes to and opens PRs on.
FIX_REPOS = tuple(dict.fromkeys(workflow_repo(w)[0] for w in AUTOFIX_WORKFLOWS))
# Per repo: the package its own imports start with, and the directory that holds it in a
# checkout (``pytest --collect-only`` runs with it on PYTHONPATH). Another package missing on
# the bot's runner (torch, or SGLang for sgl-amd-mono) only needs the file to compile.
PACKAGES = {REPO: ("sglang", "python"), workflow_repo(MONO_NIGHTLY_WORKFLOW)[0]: ("sgl_amd_mono", "")}
# Monitored workflows the bot leaves alone, and why.
NOT_FIXED = {
    "nightly-test-amd-miles-rocm10.yml": "tests the sglang inside the Miles image, not a branch",
    "nightly-test-amd-miles-rocm10-mi30x.yml": "tests the sglang inside the Miles image, not a branch",
    "amd-aiter-scout.yml": "tests AITER main; not a scheduled failure of sglang main",
    MONO_PR_TEST_WORKFLOW: "tests each PR's own change, not main",
}


def mode_from_env() -> str:
    """The switch: ``AUTOFIX_MODE``, ``off`` unless it says ``live``."""
    mode = (os.environ.get("AUTOFIX_MODE") or DEFAULT_MODE).strip().lower()
    return mode if mode in MODES else DEFAULT_MODE


def rerun_test_from_env() -> bool:
    """``AUTOFIX_RERUN_TEST``: ``off`` re-runs whole jobs again instead of sglang's rerun-test.yml."""
    return (os.environ.get("AUTOFIX_RERUN_TEST") or "on").strip().lower() != "off"


def max_per_hour_from_env() -> int:
    return int(os.environ.get("AUTOFIX_MAX_PER_HOUR") or DEFAULT_MAX_PER_HOUR)
