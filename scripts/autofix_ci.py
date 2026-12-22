"""What ci-autofix reads from sglang CI and sgl-amd-mono's nightly: job names and
their dispatch recipes (``recipe_for()``), the errors it leaves to people
(``classify_infra()``), and test results in job logs (``test_outcome()``,
``verify_run()``)."""

import re
import subprocess
from dataclasses import dataclass, field, replace

from autofix_config import (
    AUTOFIX_WORKFLOWS,
    DISAGG_WORKFLOW,
    FIX_ROCM,
    NIGHTLY_WORKFLOW,
    NOT_FIXED,
    PR_TEST_EXTRA_WORKFLOW,
    PR_TEST_WORKFLOW,
    RERUN_WORKFLOW,
    SPUR_GPU,
    SPUR_WORKFLOW,
    rerun_test_from_env,
)
from utils import (
    MONO_NIGHTLY_WORKFLOW,
    REPO,
    SGLANG_REPO_PATH,
    ensure_source_repo,
    is_runner_lost,
    source_repo_path,
    workflow_repo,
)


# The pr-test-amd.yml job that calls pr-test-amd-extra.yml on schedules.
_EXTRA_CALLER = "call-pr-test-amd-extra"
_ROCM_RE = re.compile(r"^rocm\d+$")
_ARCH_RE = re.compile(r"^linux-(mi300|mi325)-")


@dataclass(frozen=True)
class JobName:
    caller: str   # reusable-workflow caller, e.g. "call-pr-test-amd-extra"
    base: str     # job id, e.g. "stage-b-test-1-gpu-small-amd"
    rocm: str
    runner: str   # runner label in the name, e.g. "linux-mi300-1gpu-sglang"
    params: tuple[str, ...]


def parse_job_name(name: str) -> JobName:
    """``call-x (rocm10) / stage-b (rocm10, linux-mi300-1gpu-sglang, 3)`` → its parts."""
    parts = [p.strip() for p in (name or "").split(" / ")]
    last = parts[-1]
    m = re.match(r"^([\w.-]+)(?: \((.*?)\)?)?(?: part \d+)?$", last)
    base = m.group(1) if m else last
    params = tuple(p.strip() for p in (m.group(2) or "").split(",") if p.strip()) if m else ()
    caller = parts[0].split(" (")[0] if len(parts) > 1 else ""
    rocm = next((p for p in params if _ROCM_RE.match(p)), "")
    runner = next((p for p in params if p.startswith("linux-")), "")
    return JobName(caller, base, rocm, runner, params)


def job_family(name: str) -> str:
    """The job without its partition or runner: two runs of it are comparable.
    Where it ran is checked separately (``verify_run()``), so a job that moved
    to another pool of the same GPU still matches."""
    j = parse_job_name(name)
    # disagg: the config is the job; sgl-amd-mono's nightly (no ROCm version): the model, not a runner.
    if j.base.startswith("nightly-mi355x-") or (not j.rocm and j.params and not j.runner):
        return f"{j.base}|{j.params[0] if j.params else ''}"
    return f"{j.base}|{j.rocm}"


_RUNNER_LABEL_RE = re.compile(r"linux-[\w.-]+")


def _runner_gpu(label: str) -> tuple[str, str | None]:
    """``linux-mi35x-gpu-1`` → (``mi35x``, ``1``); a label naming no GPU count gives None for it."""
    arch = re.search(r"mi\d+x?", label)
    count = re.search(r"(\d+)-?gpu|gpu-(\d+)", label)
    return (arch.group() if arch else label), (next(g for g in count.groups() if g) if count else None)


def _same_gpu(x: str, y: str) -> bool:
    (gx, cx), (gy, cy) = _runner_gpu(x), _runner_gpu(y)
    return gx == gy and not (cx and cy and cx != cy)


def same_job(a: str, b: str, any_partition: bool = False) -> bool:
    """Two names of one job that may have run on different pools of one GPU: ``x (rocm10, linux-mi35x-gpu-1)``
    is ``x (rocm10, linux-sglang-mi35x-spur)``. GPUs, GPU counts (when both labels name one) and
    ROCm versions still differ; partitions (``…, 3)``) and parts (``part 2``) too, unless *any_partition*:
    suites that place tests by time move a file from one partition to another between runs.
    sgl-amd-mono's Saturday ``weekly (<model>)`` is its ``nightly (<model>)`` with more checks: one job
    in the history, though only the nightly one is re-run (``mono_recipe()``)."""
    a, b = (re.sub(r"^weekly \((?=[\w.-]+\)$)", "nightly (", n or "") for n in (a, b))
    if any_partition:
        def rest(name: str) -> tuple:
            # The caller as written (with its own parameters), and the job's last parameter
            # when it is a partition number.
            j = parse_job_name(name)
            params = [p for p in j.params if p != j.runner]
            if params and params[-1].isdigit():
                params.pop()
            return (name or "").split(" / ")[0] if " / " in (name or "") else "", j.base, tuple(params), j.runner
        ra, rb = rest(a), rest(b)
        return ra[:3] == rb[:3] and bool(ra[3]) == bool(rb[3]) and _same_gpu(ra[3], rb[3])
    ra, rb = _RUNNER_LABEL_RE.findall(a or ""), _RUNNER_LABEL_RE.findall(b or "")
    if _RUNNER_LABEL_RE.sub("", a or "") != _RUNNER_LABEL_RE.sub("", b or "") or len(ra) != len(rb):
        return False
    return all(_same_gpu(x, y) for x, y in zip(ra, rb))


@dataclass(frozen=True)
class Recipe:
    workflow: str        # workflow file to dispatch
    group: tuple         # recipes with equal groups share one dispatch
    target: str          # job id or config the dispatch selects ("" = all)
    select_input: str    # input that takes the comma-joined targets
    inputs: tuple        # other inputs, as (name, value) pairs
    dispatch_ref: str = ""   # ref to dispatch on; "" = the autofix branch itself
    ref_input: str = ""      # input that names the autofix branch, when dispatch_ref is main
    verify_family: str = ""  # family of the dispatched job, when its name is not the failed job's


def recipe_for(workflow: str, job_name: str, workflow_yaml) -> tuple[Recipe | None, str]:
    """How to re-run *job_name* of *workflow* on a branch, or ``(None, why not)``.

    *workflow_yaml* maps a workflow file to its text on the branch's base; a
    target counts only if that workflow selects jobs by it.
    """
    if workflow in NOT_FIXED:
        return None, NOT_FIXED[workflow]
    if workflow not in AUTOFIX_WORKFLOWS:
        return None, f"{workflow} is not an autofix workflow"
    j = parse_job_name(job_name)
    if workflow in (PR_TEST_WORKFLOW, NIGHTLY_WORKFLOW) and not j.rocm:
        return None, f"no ROCm version in {job_name!r}"
    if j.rocm and j.rocm not in FIX_ROCM:
        return None, f"{j.rocm} is not fixed (only {', '.join(FIX_ROCM)})"
    if workflow == MONO_NIGHTLY_WORKFLOW:
        return mono_recipe(j, workflow_yaml(workflow) or "")
    arch_m = _ARCH_RE.match(j.runner)
    arch = (("runner_arch", arch_m.group(1)),) if arch_m else ()

    if workflow == PR_TEST_WORKFLOW and j.caller == _EXTRA_CALLER:
        text = workflow_yaml(PR_TEST_EXTRA_WORKFLOW) or ""
        if "workflow_dispatch:" not in text or not re.search(rf"^  {re.escape(j.base)}:\s*$", text, re.M):
            return None, f"{PR_TEST_EXTRA_WORKFLOW} cannot run {j.base} by hand"
        inputs = (("rocm_version", j.rocm), *arch, ("continue_on_error", "true"))
        return Recipe(PR_TEST_EXTRA_WORKFLOW, (PR_TEST_EXTRA_WORKFLOW, inputs), "", "", inputs), ""

    text = workflow_yaml(workflow) or ""
    if workflow == DISAGG_WORKFLOW:
        if not j.params or "configs:" not in text:
            return None, f"no config in {job_name!r}"
        return Recipe(DISAGG_WORKFLOW, (DISAGG_WORKFLOW,), j.params[0], "configs", ()), ""
    if not j.rocm:
        return None, f"no ROCm version in {job_name!r}"
    # Both workflows gate each job on `contains(format(',{0},', <input>), ',<job>,')`.
    if f",{j.base}," not in text:
        return None, f"{workflow} cannot select {j.base} by hand"
    if workflow == PR_TEST_WORKFLOW:
        inputs = (("rocm_version", j.rocm), *arch, ("continue_on_error", "true"))
        return Recipe(workflow, (workflow, inputs), j.base, "target_stage", inputs), ""
    inputs = (("rocm_version", j.rocm), ("continue_on_error", "true"))
    return Recipe(workflow, (workflow, inputs), j.base, "job_filter", inputs), ""


def mono_recipe(j: JobName, text: str) -> tuple[Recipe | None, str]:
    """sgl-amd-mono's nightly: ``nightly (<model>)`` is re-run by dispatching the workflow on the
    branch with that one model in ``models``, at the job's own ``tier`` where the workflow still takes one (``mono_run_facts()``).
    Each model is its own dispatch: two models would hold both CI nodes. The Saturday
    ``weekly (<model>)`` job runs every benchmark (up to a day) and is left to people.

    The workflow must take ``tier``, or, since sgl-amd-mono#233, the ``speed`` switch a dispatch
    leaves off (it then runs the tests and GSM8K, as the nightly does): the change that added ``tier``
    (sgl-amd-mono#232) also gave a run from a branch its own concurrency group. Before it, a
    dispatch shared the nightly's group, whose one pending slot a newer run takes: it would cancel a scheduled nightly waiting there,
    or be cancelled."""
    if j.base != "nightly" or len(j.params) != 1:
        return None, f"`{j.base}` is not a nightly model job"
    if "workflow_dispatch:" not in text or not re.search(r"^\s+models:\s*$", text, re.M):
        return None, "the mono nightly cannot run one model by hand"
    # Without `tier`, the speed test must be an input a dispatch leaves off (`speed`).
    if not any(re.search(rf"^\s+{name}:\s*$", text, re.M) for name in ("tier", "speed")):
        return None, "the mono nightly takes no `tier` input (a dispatch would run every benchmark)"
    return Recipe(MONO_NIGHTLY_WORKFLOW, (MONO_NIGHTLY_WORKFLOW, j.params[0]), j.params[0], "models", ()), ""


def crusoe_recipe_for(workflow: str, job_name: str, workflow_yaml) -> Recipe | None:
    """The same suite on Crusoe (``SPUR_WORKFLOW``), when that runs it on the failed job's GPU:
    an MI35x job whose suite the Spur workflow offers (its ``suite`` options).

    The Spur workflow is dispatched on main and checks out the branch named in
    its ``ref`` input (its runners' job-start hook only accepts runs from main).
    """
    j = parse_job_name(job_name)
    if workflow != PR_TEST_WORKFLOW or j.caller or not j.rocm or SPUR_GPU not in f"{j.base} {j.runner}":
        return None
    text = workflow_yaml(SPUR_WORKFLOW) or ""
    options = re.search(r"^\s+suite:.*?^\s+options:\s*\[([^\]]*)\]", text, re.M | re.S)
    if ("workflow_dispatch:" not in text or not re.search(r"^\s+ref:\s*$", text, re.M) or not options
            or j.base not in [o.strip() for o in options.group(1).split(",")]):
        return None
    inputs = (("suite", j.base), ("rocm_version", j.rocm))
    if re.search(r"^\s+continue_on_error:\s*$", text, re.M):
        inputs += (("continue_on_error", "true"),)
    return Recipe(SPUR_WORKFLOW, (SPUR_WORKFLOW, inputs), "", "", inputs, dispatch_ref="main", ref_input="ref",
                  # The Spur job is named after its id (`…-spur`), with no ROCm version in it;
                  # the version is the dispatch's own input.
                  verify_family=job_family(f"{j.base}-spur"))


_JOB_KEY_RE = re.compile(r"^  ([\w.-]+):\s*$", re.M)
# The runners rerun-test's AMD job starts a GPU container on: not Crusoe's Spur submitters.
_RERUN_RUNNER_RE = re.compile(r"^linux-mi\d+x?-(?:\d+gpu-sglang|gpu-\d+)$")
# GitHub cuts a run name at 512 characters; rerun-test's ends with the commit, which finds the run.
MAX_RERUN_COMMAND = 400


def amd_suite_runnable(text: str, suite: str) -> bool:
    """Whether a job of workflow *text* runs *suite* as sglang's ``amd_suites.py`` reads one: it sets up
    with ``setup-amd-ci`` and runs ``amd_ci_exec.sh … run_suite.py --hw amd --suite <suite>`` (a
    command may continue over lines)."""
    keys = list(_JOB_KEY_RE.finditer(text))
    for i, m in enumerate(keys):
        block = text[m.end():keys[i + 1].start() if i + 1 < len(keys) else len(text)]
        if "setup-amd-ci" not in block:
            continue
        for cmd in re.finditer(r"amd_ci_exec\.sh.*?\bpython3 run_suite\.py\b([^\n]*)", re.sub(r"\\\s*\n\s*", " ", block)):
            if re.search(r"--hw\s+amd\b", cmd.group(1)) and re.search(rf"--suite\s+{re.escape(suite)}(?:\s|$)", cmd.group(1)):
                return True
    return False


def rerun_selector(fn: str) -> str:
    """The unittest selector that runs test *fn*: its class for a class fixture, nothing (the whole
    file) for a module fixture, a bare or a parametrized function."""
    cls, name, param = _split_func(fn)
    if name in ("setUpModule", "tearDownModule") or param or not cls:
        return ""
    return cls if name in ("setUpClass", "tearDownClass") else f"{cls}.{name}"


def rerun_recipe(jobs: list[dict], tests: list, workflow_yaml) -> dict | None:
    """sglang's rerun-test.yml for *tests*, when it can run them where *jobs* failed: PR Test jobs of
    one registered AMD suite (``amd_suite_runnable()``, what rerun-test's ``amd_suites.py`` reads), on
    one ARC runner of a fixed ROCm version, whatever their partitions, with every test a file under
    ``test/``. The multimodal-gen jobs run their own runner and are not such a suite. Each line of
    ``test_command`` is a file and its tests' selectors (``rerun_selector()``)."""
    names = {(n.caller, n.base, n.rocm, n.runner) for n in (parse_job_name(j["job_name"]) for j in jobs)}
    if not rerun_test_from_env() or len(names) != 1 or any(j["workflow"] != PR_TEST_WORKFLOW for j in jobs) or not tests:
        return None
    _, base, rocm, runner = next(iter(names))
    suites = (workflow_yaml(PR_TEST_WORKFLOW) or "") + "\n" + (workflow_yaml(PR_TEST_EXTRA_WORKFLOW) or "")
    rerun = workflow_yaml(RERUN_WORKFLOW) or ""
    # rerun-test runs a suite as a pull_request run does, which is rocm10 (amd_suites.py).
    if (rocm != "rocm10" or rocm not in FIX_ROCM or not _RERUN_RUNNER_RE.match(runner) or not amd_suite_runnable(suites, base)
            or not all(re.search(rf"^\s+{name}:\s*$", rerun, re.M) for name in ("pr_head_sha", "suite", "runs_on"))
            or not re.search(r"^\s+- amd\s*$", rerun, re.M) or not all(f.startswith("test/") for f, _ in tests)):
        return None
    lines: dict[str, list[str]] = {}
    for f, fn in tests:
        lines.setdefault(f.removeprefix("test/"), []).append(rerun_selector(fn))
    command = "\n".join(f if "" in sel else " ".join([f, *dict.fromkeys(sel)]) for f, sel in lines.items())
    if len(command) > MAX_RERUN_COMMAND:  # whole files then; still too long, the job re-run
        command = "\n".join(lines)
        if len(command) > MAX_RERUN_COMMAND:
            return None
    return {"workflow": RERUN_WORKFLOW, "inputs": {"mode": "amd", "suite": base, "runs_on": runner,
                                                   "test_command": command},
            "families": ["rerun-test-amd"], "dispatch_ref": "main", "ref_input": "pr_head_sha",
            "gpu": _runner_gpu(runner)[0]}


def dispatch_inputs(recipes: list[Recipe]) -> dict:
    """The inputs of one dispatch covering *recipes* (all of one group)."""
    inputs = dict(recipes[0].inputs)
    if recipes[0].select_input:
        inputs[recipes[0].select_input] = ",".join(dict.fromkeys(r.target for r in recipes))
    return inputs


GPU_MEMORY = "GPU memory taken before the job"
# (kind, pattern): errors that are infrastructure, for people to handle.
INFRA_PATTERNS = (
    ("runner lost", r"lost communication with the server|runner has received a shutdown signal"),
    ("disk full", r"No space left on device|\bENOSPC\b|disk quota exceeded"),
    ("GPU unavailable or broken",
     r"hipErrorNoDevice|no ROCm-capable device|amdgpu: GPU (?:reset|hang)|GPU \d+ .*is faulty"),
    ("Hugging Face download",
     r"401 Client Error|Unauthorized for url: https://huggingface|GatedRepoError|RepositoryNotFoundError"
     r"|LocalEntryNotFoundError|couldn't connect to 'https://huggingface\.co'|HfHubHTTPError"),
    # Only failures reaching outside hosts: a test's own server that crashed also shows
    # "Connection refused" or a ReadTimeout, and that is a bug to fix.
    ("network",
     r"Temporary failure in name resolution|Could not resolve host|TLS handshake timeout"
     r"|(?:Read|Connect)Timeout.*(?:huggingface\.co|github\.com|pypi\.org|docker\.io)"),
    ("image pull or build",
     r"failed to (?:pull|resolve) image|manifest unknown|toomanyrequests|pull access denied"
     r"|Error response from daemon|ERROR: failed to solve"),
    # sglang's startup check: other processes already hold most of a GPU's memory (R422, R425).
    # A server an earlier test of the job leaked trips it too: build_plan() counts it only
    # when the failing file was the job's first (``ran_first()``).
    (GPU_MEMORY, r"memory capacity is unbalanced"),
    # A system binary loads a library the image shadows, e.g. ffmpeg picking up torch's
    # libtinfo (R207); the fix is in docker/, which autofix may not change. The analyses
    # retype quotes, so the GLIBC one allows any.
    ("image library conflict",
     r"undefined symbol: _nc_\w+|version\W{1,3}GLIBC(?:XX)?_[\d.]+\W{1,3}not found"),
)
_INFRA_RES = tuple((kind, re.compile(p, re.IGNORECASE)) for kind, p in INFRA_PATTERNS)
PERF_RE = re.compile(
    r"\b(?:throughput|latency|tok(?:ens)?/s|ttft|tpot|itl|speedup|perf(?:ormance)? regression)\b",
    re.IGNORECASE,
)


def classify_infra(texts: list[str]) -> str | None:
    """The infrastructure kind the error lines match, or None."""
    for text in texts:
        for kind, pattern in _INFRA_RES:
            if pattern.search(text or ""):
                return kind
    return None


def is_perf(job_names: list[str], errors: list[str]) -> bool:
    if any(re.search(r"\bperf\b|-perf-", n or "") for n in job_names):
        return True
    return any(PERF_RE.search(e or "") for e in errors)


_TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T[\d:.]+Z ?")
# run_suite logs `Begin (8/90):` with the file on a later line; sglang's rerun-test.yml logs
# `Begin (1/1): python3 <file> [selector]` on one line.
_BEGIN_RE = re.compile(r"^Begin \(\d+/\d+\):\s*(?:python3 (\S+\.py)\b.*)?$")
_FILE_LINE_RE = re.compile(r"^python3 (\S+\.py)\b")
_SUMMARY_RE = re.compile(r"^Test Summary: ")
_RETRY_RE = re.compile(r"^\[CI Retry\] Attempt \d+/\d+ for (\S+)|^✓ PASSED on retry \(attempt \d+\): (\S+)")
# amd_ci_exec.sh runs a command a second time, offline, when the first ended on a crash rather than a test
# failure; rerun-test.yml runs each test that way, inside one `Begin` segment.
_EXEC_RETRY_RE = re.compile(r"^Retrying with HF_HUB_OFFLINE=1\b")
# unittest: "FAIL: test_x (__main__.TestX.test_x)", optionally a subtest suffix.
_UNIT_FAIL_RE = re.compile(r"^(FAIL|ERROR): (\w+) \(([\w.]+)\)")
# unittest -v: "test_x (__main__.TestX.test_x) ... ok", the status maybe on a later line.
_UNIT_VERBOSE_RE = re.compile(r"^(\w+) \(([\w.]+)\)(?: \(.*?\))? \.\.\. ?(.*)$")
_UNIT_STATUS = {"ok": "passed", "FAIL": "failed", "ERROR": "failed", "skipped": "skipped",
                "expected failure": "skipped", "unexpected success": "failed"}
# pytest -v: "path.py::Cls::test[p] PASSED", or the status on a later line.
_PYTEST_RE = re.compile(r"^(?:(PASSED|FAILED|ERROR|SKIPPED) )?(\S+\.py)::(\S+?)(?: (PASSED|FAILED|ERROR|SKIPPED|XFAIL|XPASS))?(?: |$)")
_PYTEST_STATUS = {"PASSED": "passed", "FAILED": "failed", "ERROR": "failed", "SKIPPED": "skipped",
                  "XFAIL": "skipped", "XPASS": "failed"}
# pytest's subtests: "path.py::Cls::test SUBFAILED(dtype=torch.float32)", "SUBFAILED[msg] path.py::Cls::test - …",
# or the word on a line of its own; the test's own line can still say PASSED.
_SUBFAILED_ID_RE = re.compile(r"(\S+\.py)::(\S+)")
_STANDALONE_STATUS_RE = re.compile(r"^(ok|FAIL|ERROR|skipped\b.*|PASSED|FAILED|SKIPPED)\s*$")
# sglang's CustomTestCase re-runs a failed test method in-process (``retry()``), marking each method it starts.
_IN_PROCESS_RETRY_RE = re.compile(r"retry\(\) failed once")
_CASE_MARKER_RE = re.compile(r"\[CI Test Method\] (\w+)\.(\w+)")
# A file result that is not a clean pass of every test: a skip, an expected failure, a deselected test.
_NOT_CLEAN_RE = re.compile(r"^(?:OK|FAILED) \(.*\b(?:skipped|expected failures|unexpected successes)="
                           r"|^=+ .*\b[1-9]\d* (?:skipped|xfailed|xpassed|deselected)\b.*=+$")
# How GitHub ends a job that did not end on its own: a step or job timeout, a cancel, a lost runner, or a
# step killed by a signal (exit code 128 + SIGILL, SIGABRT, SIGBUS, SIGKILL, SIGSEGV or SIGTERM, or 256 - it
# when a Python runner exits with its child's return code: the multimodal runner's 245 for a segfault).
_STOPPED_RE = re.compile(
    r"##\[error\](The action '.+' has timed out after \d+ minutes|The job running on runner .* has exceeded the"
    r" maximum execution time of \d+ minutes|The operation was canceled|The runner has received a shutdown signal"
    r"|.*lost communication with the server|Process completed with exit code (?:13[24579]|143|24[1579]|25[02]))\b")
# A process that crashed: faulthandler's header, the shell's report of a fatal signal, a GPU memory fault.
_CRASH_RE = re.compile(r"Fatal Python error: \S|(?:.*\bline \d+: +\d+ +)?(?:Segmentation fault|Bus error|Illegal instruction"
                       r"|Aborted +\(core dumped\))|Memory access fault by GPU\b")
# A suite or pytest run that reached its end: a crash before it did not stop it.
_SUITE_END_RE = re.compile(r"Test Summary: |=+ .*\bin [\d.]+s\b.*=+$")


def clean_log(raw: str) -> list[str]:
    return [_TS_RE.sub("", line.rstrip("\r")) for line in (raw or "").splitlines()]


# sgl-amd-mono's CI runs each step as `[mono-ci 05:49:30] $ <command>  (cwd=/ci/pr, log=unit.log)`.
_MONO_STEP_RE = re.compile(r"^\[mono-ci [\d:]+\] \$ .*\(cwd=(\S+), log=([^)]+)\)\s*$")
# The steps that run the tested commit; the others run the mono release pinned in the image
# (`image-baked-mono-*`, before sgl-amd-mono#233 `pinned-contract`, from /sgl-workspace) or, in
# a PR test, the base branch.
MONO_TESTED_CWD = "/ci/pr"


def mono_steps(lines: list[str]) -> list[list[str]]:
    """An sgl-amd-mono log's steps that ran the tested commit, each from its step line; [] for
    any other log. A pinned-contract step fails on the image's old mono release whatever the
    tested commit does."""
    steps: list[list[str]] = []
    keep = False
    for line in lines:
        m = _MONO_STEP_RE.match(line.strip())
        if m:
            keep = m.group(1) == MONO_TESTED_CWD
            if keep:
                steps.append([])
        if keep and steps:
            steps[-1].append(line)
    return steps


def tested_lines(lines: list[str]) -> list[str]:
    """The lines a test result is read from: in an sgl-amd-mono log, its tested steps only."""
    if not any(_MONO_STEP_RE.match(line.strip()) for line in lines):
        return lines
    return [line for step in mono_steps(lines) for line in step]


def log_value(raw_log: str, what: str) -> str:
    """A value an sgl-amd-mono job log states, or "": ``image`` (``CI_IMAGE``), ``tier`` (the
    launcher's second argument), ``sglang`` (the image's SGLang commit and date, from the report
    line ``SGLang `332d662a9a 2026-11-29 …```, or the job's ``SGLang: 332d662a9a 2026-11-29 …``)."""
    patterns = {"image": r"^\s*CI_IMAGE: (\S+)", "tier": r'slurm_launch\.sh "[^"]+" "([^"]+)"',
                "sglang": r"SGLang(?: `|: )([0-9a-f]{7,40} \d{4}-\d{2}-\d{2})"}
    for line in clean_log(raw_log):
        m = re.search(patterns[what], line)
        if m:
            return m.group(1)
    return ""


@dataclass
class Segment:
    file: str | None
    lines: list[str] = field(default_factory=list)


def file_segments(lines: list[str]) -> list[Segment]:
    """Split a run_suite log into one segment per file attempt (``Begin (i/n):``)."""
    segments: list[Segment] = []
    current: Segment | None = None
    for i, line in enumerate(lines):
        if begin := _BEGIN_RE.match(line.strip()):
            path = begin.group(1) or next((m.group(1) for m in (_FILE_LINE_RE.match(n.strip())
                                                                  for n in lines[i + 1:i + 3]) if m), None)
            current = Segment(path)
            segments.append(current)
            continue
        if _SUMMARY_RE.match(line.strip()):
            current = None
        if current is not None:
            current.lines.append(line)
    return segments


def same_file(a: str, b: str) -> bool:
    """``/sglang-checkout/test/registered/x/test_y.py`` is ``test/registered/x/test_y.py``."""
    pa = [p for p in (a or "").replace("\\", "/").split("/") if p]
    pb = [p for p in (b or "").replace("\\", "/").split("/") if p]
    if not pa or not pb:
        return False
    n = min(len(pa), len(pb))
    return pa[-n:] == pb[-n:]


def _split_func(want: str) -> tuple[str, str, str]:
    """``TestX.test_y[p]`` → (``TestX``, ``test_y``, ``[p]``)."""
    m = re.match(r"^(.*?)(\[.*\])?$", (want or "").strip().strip("`"))
    head, param = m.group(1), m.group(2) or ""
    parts = [p for p in re.split(r"::|\.", head) if p]
    name = parts[-1] if parts else ""
    cls = parts[-2] if len(parts) > 1 else ""
    return cls, name, param


def _func_matches(want: str, cls: str, name: str, param: str = "") -> bool:
    wcls, wname, wparam = _split_func(want)
    return bool(wname) and name == wname and (not wcls or cls == wcls) and (not wparam or param == wparam)


def _unittest_ids(inner: str, name: str) -> str:
    """The class of ``(__main__.TestX.test_y)`` or ``(__main__.TestX)``."""
    comps = inner.split(".")
    if comps[-1] == name and len(comps) > 1:
        return comps[-2]
    return comps[-1]


def func_status(lines: list[str], want: str, test_file: str = "") -> str | None:
    """``passed`` / ``failed`` / ``skipped`` for test function *want*, or None when the lines never name it.
    With *test_file*, a pytest line of another file does not count (a log read whole, not per file)."""
    statuses = [status for _, status in func_results(lines, want, test_file)]
    if not statuses:
        return None
    if "failed" in statuses:
        return "failed"
    return "skipped" if all(s == "skipped" for s in statuses) else "passed"


def func_results(lines: list[str], want: str, test_file: str = "") -> list[tuple[str, str]]:
    """Every ``(param, status)`` the lines give test function *want*, in order (param ``[p]`` or "")."""
    statuses: list[tuple[str, str]] = []
    pending: tuple[str, str, str] | None = None
    for raw in lines:
        line = raw.strip()
        m = _UNIT_FAIL_RE.match(line)
        if m:
            if _func_matches(want, _unittest_ids(m.group(3), m.group(2)), m.group(2)):
                statuses.append(("", "failed"))
            continue
        if "SUBFAILED" in line:
            m = _SUBFAILED_ID_RE.search(line)
            if m and not (test_file and not same_file(m.group(1), test_file)):
                cls_name = m.group(2).split("::")
                pm = re.match(r"^(.*?)(\[.*\])?$", cls_name[-1])
                if _func_matches(want, cls_name[-2] if len(cls_name) > 1 else "", pm.group(1), pm.group(2) or ""):
                    statuses.append((pm.group(2) or "", "failed"))
            elif not m and pending and line.startswith("SUBFAILED") and _func_matches(want, *pending):
                statuses.append((pending[2], "failed"))
            continue
        m = _UNIT_VERBOSE_RE.match(line)
        if m:
            cls = _unittest_ids(m.group(2), m.group(1))
            status = m.group(3).strip()
            key = next((k for k in _UNIT_STATUS if status.startswith(k)), None) if status else None
            if key:
                if _func_matches(want, cls, m.group(1)):
                    statuses.append(("", _UNIT_STATUS[key]))
                pending = None
            else:
                pending = (cls, m.group(1), "")
            continue
        m = _PYTEST_RE.match(line)
        if m and test_file and not same_file(m.group(2), test_file):
            pending = None
            continue
        if m:
            cls_name = m.group(3).split("::")
            cls = cls_name[-2] if len(cls_name) > 1 else ""
            pm = re.match(r"^(.*?)(\[.*\])?$", cls_name[-1])
            status = m.group(1) or m.group(4)
            if status:
                if _func_matches(want, cls, pm.group(1), pm.group(2) or ""):
                    statuses.append((pm.group(2) or "", _PYTEST_STATUS[status]))
                pending = None
            else:
                pending = (cls, pm.group(1), pm.group(2) or "")
            continue
        m = _STANDALONE_STATUS_RE.match(line)
        if m and pending:
            word = m.group(1).split()[0]
            status = _UNIT_STATUS.get(word) or _PYTEST_STATUS.get(word)
            if status and _func_matches(want, *pending):
                statuses.append((pending[2], status))
            pending = None
    return statuses


def _segment_passed(seg: Segment) -> bool | None:
    """Whether the file attempt ended in ``OK`` (True), ``FAILED (`` (False), or neither (None)."""
    for line in reversed(seg.lines):
        s = line.strip()
        if s == "OK" or s.startswith("OK ("):
            return True
        if s.startswith("FAILED (") or s.startswith("✗ FAILED:") or s.startswith("✗ TIMEOUT:"):
            return False
        if re.match(r"^=+ .*\b\d+ (?:passed|failed)\b.* =+$", s):
            return " failed" not in s and " error" not in s
    return None


@dataclass
class Outcome:
    status: str           # passed / failed / skipped / not-run / unknown
    retried: bool = False
    note: str = ""
    ran_file: bool = True  # False: the log has no run_suite segment for the file (read as a whole)
    named: bool = True     # False: "passed" says only that the file passed, no line names the test
    cases: dict[str, str] = field(default_factory=dict)  # param ("[p]" or "") -> status, from lines naming it


def test_outcome(raw_log: str, test_file: str, test_func: str) -> Outcome:
    """How *test_func* of *test_file* ended in one job log.

    The last attempt of the file decides; more than one attempt (a run_suite
    retry, or the workflow running the suite twice, or an in-process ``retry()``
    of the test) sets ``retried``. A file that passed with no line naming the
    function counts as passed only when nothing in it was skipped, and is
    ``named`` (a pass ``verify_run()`` accepts) only when sglang's
    ``[CI Test Method]`` marker shows the test started.
    """
    lines = tested_lines(clean_log(raw_log))
    segments = file_segments(lines)
    mine = [s for s in segments if s.file and same_file(s.file, test_file)]
    if segments and not mine:
        return Outcome("not-run", note=f"{test_file} did not run in this job")
    whole_log = not segments
    if whole_log:
        # A pytest log lists every file it ran: one listing others but not this one did not run it.
        files = {m.group(2) for m in (_PYTEST_RE.match(line.strip()) for line in lines) if m}
        if files and not any(same_file(f, test_file) for f in files):
            return Outcome("not-run", note=f"{test_file} did not run in this job")
        mine = [Segment(None, lines)]
    retried = len(mine) > 1 or any(
        (m := _RETRY_RE.match(line.strip())) and same_file(m.group(1) or m.group(2), test_file)
        for line in lines
    )
    last = mine[-1]
    retried = retried or _retried_in(last.lines, test_func, test_file) or (
        not whole_log and any(_EXEC_RETRY_RE.match(line.strip()) for line in last.lines))
    ran = not whole_log
    status = func_status(last.lines, test_func, test_file)
    cases: dict[str, str] = {}
    for param, st in func_results(last.lines, test_func, test_file):
        # A unittest subtest's skip shares the test's key: the test's own line decides over it.
        cases[param] = min(cases.get(param, st), st, key=("failed", "passed", "skipped").index)
    if status:
        return Outcome(status, retried, ran_file=ran, cases=cases)
    wcls, name, _ = _split_func(test_func)
    passed = _segment_passed(last)
    fixture = name in ("setUpClass", "setUpModule")
    if passed and (fixture or not any("skipped=" in line for line in last.lines)):
        # sglang's CustomTestCase marks each test it starts (in setUp, after setUpClass): one started in
        # a run_suite file that passed every test passed; one of the class started, its setUpClass passed.
        clean = not any(_NOT_CLEAN_RE.search(line.strip()) for line in last.lines)
        named = ran and any((m := _CASE_MARKER_RE.search(line)) and (
            (not wcls or m.group(1) == wcls) if fixture else clean and _func_matches(test_func, m.group(1), m.group(2)))
            for line in last.lines)
        return Outcome("passed", retried, note="" if named else "file passed; the function is not named in the log",
                       ran_file=ran, named=named)
    if passed:
        return Outcome("unknown", retried, note="file passed with skipped tests; this one may be among them",
                       ran_file=ran)
    return Outcome("unknown", retried, note=f"no result for {test_func} in the log", ran_file=ran)


def _retried_in(lines: list[str], want: str, test_file: str = "") -> bool:
    """Whether a ``retry() failed once`` in *lines* (one file attempt) may belong to test *want* of
    *test_file*: it re-runs a test method (its traceback passes through ``_callTestMethod``) and follows
    a line starting *want*, before a line ends it. ``retry()``'s other use, a server launch's Hub lookup,
    retried no test."""
    current, ended, in_test = None, False, False
    for raw in lines:
        line = raw.strip()
        if "Traceback (most recent call last)" in line:
            in_test = False
        elif "in _callTestMethod" in line:
            in_test = True
        if m := _PYTEST_RE.match(line):
            cls_name = m.group(3).split("::")
            pm = re.match(r"^(.*?)(\[.*\])?$", cls_name[-1])
            current = ((cls_name[-2] if len(cls_name) > 1 else "", pm.group(1), pm.group(2) or "")
                       if not test_file or same_file(m.group(2), test_file) else ("", "", ""))
            ended = bool(m.group(1) or m.group(4))
        elif m := _UNIT_VERBOSE_RE.match(line):
            current = (_unittest_ids(m.group(2), m.group(1)), m.group(1), "")
            ended = any(m.group(3).strip().startswith(k) for k in _UNIT_STATUS) if m.group(3).strip() else False
        elif (m := _CASE_MARKER_RE.search(line)) and (not current or current[:2] != (m.group(1), m.group(2))):
            current, ended = (m.group(1), m.group(2), ""), False
        elif _STANDALONE_STATUS_RE.match(line):
            ended = True
        if _IN_PROCESS_RETRY_RE.search(line) and in_test and current and _func_matches(want, *current):
            return True
        if ended:
            current, ended = None, False
    return False


def find_outcome(jobs: list[dict], job_log, test_file: str, test_func: str,
                 first_known: bool = False) -> tuple[Outcome, dict] | None:
    """The job of *jobs* that ran *test_file* and says how *test_func* ended, with that outcome;
    None when none ran it. A known result beats ``unknown``, and a run_suite file beats a log
    read whole. With *first_known* the first passed or failed result is taken, reading no
    more logs (they are downloaded one by one)."""
    best = None
    for j in jobs:
        o = test_outcome(job_log(j["id"]), test_file, test_func)
        if o.status == "not-run":
            continue
        if first_known and o.status in ("passed", "failed"):
            return o, j
        if best is None or (o.status == "unknown", not o.ran_file) < (best[0].status == "unknown", not best[0].ran_file):
            best = (o, j)
    return best


def shown_passed(now: Outcome, known: list[str]) -> Outcome:
    """*now*, a pass or a skip, kept only when lines name the test and, for a parametrized test, each
    case in *known* (those that failed in the failing run) is named now: a missing one makes it
    ``unknown``; a pass with one skipped, ``skipped``. With no failed case known, every case named
    now must pass, or it is ``unknown``."""
    if now.status == "passed" and not now.named:
        return replace(now, status="unknown", note="the file passed, but no line names this test")
    failed = [p for p in known if p] or list(now.cases)
    missing = [p for p in failed if p and p not in now.cases]
    if missing:
        return replace(now, status="unknown", note=f"{', '.join(missing)} failed before and is not named now")
    skipped = [p or "the test" for p in failed if now.cases.get(p) == "skipped"]
    if now.status == "passed" and skipped:
        return replace(now, status="skipped" if any(known) else "unknown", note=f"{', '.join(skipped)} skipped")
    return now


def ran_first(raw_log: str, files) -> bool:
    """Whether the job's first test file is one of *files*, so no earlier test of the job could have
    left a server holding the GPUs. A log with no run_suite files (one test, or none read) counts."""
    segments = [s for s in file_segments(clean_log(raw_log)) if s.file]
    return not segments or any(same_file(segments[0].file, f) for f in files)


def unrelated_failures(raw_log: str, tests: list[tuple[str, str]]) -> list[str]:
    """Files that failed in the job other than the problem's own."""
    failed = []
    for line in clean_log(raw_log):
        m = re.match(r"^✗ (?:FAILED|TIMEOUT): (\S+\.py)", line.strip())
        if m and not any(same_file(m.group(1), f) for f, _ in tests):
            failed.append(m.group(1).split("/sglang-checkout/")[-1])
    return list(dict.fromkeys(failed))


def segment_text(raw_log: str, test_file: str, max_lines: int = 300) -> str:
    """The tail of the last attempt of *test_file* in the log (for the agent and the PR); in an
    sgl-amd-mono log, the tail of the last tested step that names the file."""
    lines = clean_log(raw_log)
    mine = [s.lines for s in file_segments(lines) if s.file and same_file(s.file, test_file)]
    mine = mine or [st for st in mono_steps(lines) if any(test_file in line for line in st)]
    if not mine:
        return ""
    return "\n".join(mine[-1][-max_lines:])


def cut_short(job: dict, raw_log: str) -> str:
    """How *job* stopped before its tests ended (it timed out, was cancelled, lost its runner, or a
    process it ran crashed and its suite never reached its end), or "" for a job that ended on its own."""
    if job.get("conclusion") == "success":
        return ""
    crash = ""
    for line in clean_log(raw_log):
        s = line.strip()
        if m := _STOPPED_RE.match(s):
            return crash or m.group(1)[:200]
        if _CRASH_RE.match(s):
            crash = crash or s[:200]
        elif _SUITE_END_RE.match(s):
            crash = ""
    if crash:
        return crash
    if is_runner_lost(job):
        return "the runner was lost"
    return {"cancelled": "the job was cancelled", "timed_out": "the job timed out"}.get(job.get("conclusion") or "", "")


def ran_no_test(raw_log: str) -> bool:
    """Whether the log shows no test run at all: no run_suite file, no pytest or unittest line."""
    lines = [line.strip() for line in tested_lines(clean_log(raw_log))]
    return not file_segments(lines) and not any(
        _PYTEST_RE.match(s) or _UNIT_VERBOSE_RE.match(s) or _CASE_MARKER_RE.search(s) or re.match(r"Ran \d+ tests? in ", s)
        for s in lines)


def no_log_kept(job: dict) -> bool:
    """A job GitHub keeps no log of: its runner was lost, or it was cancelled before it got one."""
    return is_runner_lost(job) or (job.get("conclusion") == "cancelled" and not job.get("runner_name"))


def fails_for_sure(history: list[str]) -> bool:
    """*history*: the test's status in the latest completed scheduled runs, newest first."""
    return len(history) >= 2 and history[0] == "failed" and history[1] == "failed"


def run_history(histories: list[list[tuple[str, dict]]]) -> list[tuple[str, dict]]:
    """One history out of several jobs' (one per family, e.g. rocm10 and rocm720), newest run first.

    Each family runs only in some scheduled runs (PR Test runs rocm720 once a day), so two
    failed runs of any of the problem's jobs make it sure, as long as no later run of another
    passed. A run where its jobs disagree counts as the least decided of their statuses, whatever
    their order: ``other`` (a result that cannot tell), then ``passed``, then ``failed``.
    """
    rank = {"other": 0, "passed": 1, "failed": 2}
    runs: dict = {}
    for history in histories:
        for status, run in history:
            prev = runs.get(run["run_id"])
            if prev is None or rank.get(status, 0) < rank.get(prev[0], 0):
                runs[run["run_id"]] = (status, run)
    return sorted(runs.values(), key=lambda x: x[1]["at"], reverse=True)


def failure_window(history: list[tuple[str, dict]]) -> tuple[dict | None, dict | None, int]:
    """(first failing run, last passing run, failing runs in a row) from *history*, newest first."""
    first_fail, last_pass, streak = None, None, 0
    for status, run in history:
        if status == "failed":
            first_fail, streak = run, streak + 1
            continue
        if status == "passed":
            last_pass = run
        break
    return first_fail, last_pass, streak


def job_label(name: str) -> str:
    """The job's name without the runner label or a caller prefix (Ground Rules: Job names)."""
    last = name.split(" / ")[-1]
    return re.sub(r",? ?linux-[\w.-]+", "", last).replace("(, ", "(").replace(" ()", "")


def verified_numbers(segment: str) -> tuple[list[str], list[str]]:
    """Accuracy and speed lines of a passing test's log, for the PR (code copies them, R4)."""
    acc, speed = [], []
    for line in segment.splitlines():
        s = line.strip()
        if not re.search(r"\d", s) or len(s) > 200:
            continue
        if re.search(r"\b(?:accuracy|score|gsm8k|mmlu|mmmu)\b", s, re.IGNORECASE):
            acc.append(s)
        elif PERF_RE.search(s):
            speed.append(s)
    return acc[-5:], speed[-5:]


def workflow_yaml_at(ref: str):
    """``workflow -> text`` read at *ref* from the clone of the workflow's repo (sglang's, or
    ``ensure_source_repo()``'s for another). A clone there is read as it is: the smoke test
    keeps one that ends at an old commit."""
    clones = {REPO: SGLANG_REPO_PATH}

    def read(workflow: str) -> str | None:
        repo, file = workflow_repo(workflow)
        if repo not in clones:
            path = source_repo_path(repo)
            clones[repo] = path if (path / ".git").exists() else ensure_source_repo(repo)
        result = subprocess.run(["git", "show", f"{ref}:.github/workflows/{file}"], cwd=clones[repo],
                                capture_output=True, text=True, timeout=60)
        return result.stdout if result.returncode == 0 else None
    return read


def verify_run(plan: dict, rec: dict, run: dict, jobs: list[dict], job_log, allow_skip: bool = False) -> dict:
    """Did the dispatched run show the fix works? Returns ``{"done", "ok", "reasons", ...}``.

    ``done`` is False while a job the check needs is still running.
    """
    out = {"done": False, "ok": False, "reasons": [], "results": [], "unrelated": [], "inconclusive": False,
           "not_run": False, "cut_short": [], "run_id": run.get("id"), "run_url": run.get("html_url", "")}
    if not plan.get("tests"):  # nothing to show passing: a run with no test results proves nothing
        out.update(done=True, inconclusive=True, reasons=["the plan names no test"])
        return out
    recipe = plan["recipe"]
    if not run.get("path", "").endswith("/" + workflow_repo(recipe["workflow"])[1]):
        out.update(done=True, inconclusive=True, reasons=[f"the run is {run.get('path')}, not {recipe['workflow']}"])
        return out
    # A run dispatched on main tests the branch in its `ref` input; its job log shows which commit.
    if not recipe.get("ref_input") and run.get("head_sha") != rec["head_sha"]:
        out.update(done=True, inconclusive=True, reasons=["the run did not test the pushed commit"])
        return out
    families = set(recipe["families"])
    # rerun-test.yml's jobs are `rerun-test-amd (partition N)`: one family, however the tests were split.
    family = (lambda name: name.split(" (")[0]) if recipe["workflow"] == RERUN_WORKFLOW else job_family
    # A refused rerun-test run (prepare-partitions failed) lists its matrix job once, skipped, with no log.
    mine = [j for j in jobs if family(j["name"]) in families
            and not (recipe["workflow"] == RERUN_WORKFLOW and j.get("conclusion") == "skipped")]
    # A family with no job yet may be a later stage still waiting on `needs`: only a finished run says it is absent.
    all_listed = families <= {family(j["name"]) for j in mine}
    if any(j.get("status") != "completed" for j in mine) or (not all_listed and run.get("status") != "completed"):
        return out
    before: dict[tuple, str] = {}
    failed_in: dict[tuple, list[int]] = {}
    for j in plan["jobs"]:
        for t in j.get("tests") or []:
            before.setdefault(tuple(t), f"{j['run_url']}/job/{j['job_id']}")
            failed_in.setdefault(tuple(t), []).append(j["job_id"])
    for f, fn, job_id in plan.get("failed_in") or []:  # the audit's plan has no jobs
        failed_in.setdefault((f, fn), []).append(job_id)
    # A log GitHub could not serve yet (it often 404s just after a job ends): ask again next tick.
    if any(job_log(j["id"]).startswith("[Failed to fetch logs") and not no_log_kept(j) for j in mine):
        return out
    out["done"] = True
    # Reasons that say the fix failed; the rest only say this run cannot tell.
    definite: list[str] = []
    if recipe.get("ref_input"):
        # actions/checkout's checkout is the pushed commit: an earlier line resets a reused workspace to
        # the last job's commit, later ones check out dependencies (aiter, mori) the install script pins.
        # rerun-test.yml checks the commit out first, then its own CI files from main.
        def checkout(log: str) -> str:
            parts = log.split("Checking out the ref")
            return parts[1] if recipe["workflow"] == RERUN_WORKFLOW and len(parts) > 1 else parts[-1]
        heads = [re.search(r"^HEAD is now at (\S+)", checkout("\n".join(clean_log(job_log(j["id"])))), re.M)
                 for j in mine]
        if not mine or any(not h or len(h.group(1)) < 7 or not rec["head_sha"].startswith(h.group(1)) for h in heads):
            out.update(inconclusive=True, reasons=["the run did not test the pushed commit"])
            return out
    # Where it ran: the failed job's GPU (a scheduled job on Crusoe re-runs on ARC when dispatched
    # on a branch), or (Crusoe and its ARC fallback) the recipe's GPU.
    gpu = recipe.get("gpu") or ""
    want_labels = {job_family(j["job_name"]): sorted(j.get("labels") or []) for j in plan["jobs"]}

    def same_runner(got: list, want: list) -> bool:
        return (len(got) == len(want) and all(any(_same_gpu(x, y) for y in want) for x in got)
                and all(any(_same_gpu(x, y) for x in got) for y in want))

    for fam in families:
        got = [j for j in mine if family(j["name"]) == fam]
        if not got:
            out["reasons"].append(f"the run has no `{fam.split('|')[0]}` job")
        elif gpu:
            if any(not any(gpu in label for label in j.get("labels") or []) for j in got):
                out["reasons"].append(f"`{fam.split('|')[0]}` ran on {got[0].get('labels')}, not a {gpu} runner")
        elif want_labels.get(fam) and any(not same_runner(j.get("labels") or [], want_labels[fam]) for j in got):
            out["reasons"].append(f"`{fam.split('|')[0]}` ran on {got[0].get('labels')}, not {want_labels[fam]}")
    accuracy, speed, missing = [], [], 0
    # A job cut short before it ran any test (in its setup, or with no log) ran none of them.
    idle = {j["id"] for j in mine if ran_no_test(job_log(j["id"])) and cut_short(j, job_log(j["id"]))}
    for f, fn in plan["tests"]:
        # The job that ran the file and says how the test ended; a job that died before running
        # any file, or does not name the test, says nothing.
        # Every attempt of every failing job: a case that failed only in the first attempt failed too.
        logs = [job_log(i) for i in dict.fromkeys(failed_in.get((f, fn), []))]
        known = list(dict.fromkeys(p for text in logs for p, st in func_results(tested_lines(clean_log(text)), fn, f)
                                   if st == "failed"))
        # Without a failing log (expired), the cases that failed are not known: a parametrized pass cannot tell.
        lost = any(text.startswith("[Failed to fetch logs") for text in logs)
        raw = [(o, k) for k in mine if (o := test_outcome(job_log(k["id"]), f, fn)).status != "not-run"
               and not (k["id"] in idle and o.status == "unknown")]
        # Any skip of the test, or of a case of it that failed before, in any job that ran it (read before a
        # missing case turns the job's result into "unknown"). A case that never failed may skip.
        skips = [(o, k) for o, k in raw if o.status == "skipped" or any(o.cases.get(p) == "skipped" for p in known if p)]
        found = [(o if o.status not in ("passed", "skipped") else
                  replace(o, status="unknown", note="the failing run's log is unavailable; its cases are not known")
                  if lost and any(o.cases) else shown_passed(o, known), k)
                 for o, k in raw]
        if not found:
            out["reasons"].append(f"`{f}` did not run")
            missing += 1
            continue
        # A log read whole (no run_suite files) may name another file's test: a job that ran the file decides.
        found = [x for x in found if x[0].ran_file] or found
        # A job of the run that failed the test, or passed it only on a retry, outweighs another's pass;
        # then a shown pass beats a skip, and any known result one that cannot tell.
        rank = {"failed": 0, "passed": 1, "skipped": 2}
        o, j = min(found, key=lambda x: (not (x[0].status == "failed" or x[0].retried), rank.get(x[0].status, 3),
                                         not x[0].ran_file))
        # A skip anywhere is not a pass: the test did not run there (one job's pass hides no other's skip),
        # and it is the result the next attempt reads. Only the audit of a workaround opened before
        # NO_WORKAROUND_SINCE accepts one (*allow_skip*).
        if skips and not allow_skip and o.status != "failed":
            o, j = replace(skips[0][0], status="skipped"), skips[0][1]
        ok = (o.status == "passed" or (allow_skip and o.status == "skipped")) and not o.retried
        out["results"].append({"file": f, "func": fn, "status": o.status + (" after a retry" if o.retried else ""),
                               "job_url": j["html_url"], "before_url": before.get((f, fn))})
        if not ok:
            reason = f"`{f}::{fn}` {o.status}{' after a retry' if o.retried else ''}" + (f" ({o.note})" if o.note else "")
            out["reasons"].append(reason)
            if o.status != "unknown":
                definite.append(reason)
        a, s = verified_numbers(segment_text(job_log(j["id"]), f, max_lines=2000))
        accuracy += a
        speed += s
    for j in mine:
        out["unrelated"] += unrelated_failures(job_log(j["id"]), [tuple(t) for t in plan["tests"]])
    out["unrelated"] = list(dict.fromkeys(out["unrelated"]))
    fix = rec["fix"]
    out["accuracy_lines"] = accuracy[:5] if fix.get("affects_accuracy") else []
    out["speed_lines"] = speed[:5] if fix.get("affects_speed") else []
    if recipe["workflow"] == RERUN_WORKFLOW and not out["reasons"] and any(j.get("conclusion") != "success" for j in mine):
        # run_rerun_tests.sh fails the job when a command does: a log that shows `OK` proves nothing then.
        out["reasons"].append(f"the rerun-test job ended {', '.join(sorted({str(j.get('conclusion')) for j in mine}))}")
    if out["reasons"] and len(out["reasons"]) == missing:
        # Only tests that did not run: nothing says the fix failed. In a run cut short, the same run again may reach them.
        out["not_run"] = True
        out["cut_short"] = [f"`{j['name']}`: {how}" for j in mine if (how := cut_short(j, job_log(j["id"])))]
    out["ok"] = not out["reasons"]
    out["inconclusive"] = bool(out["reasons"]) and not definite
    return out
