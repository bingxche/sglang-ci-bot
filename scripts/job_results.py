"""What a CI job log says, read by code: which tests failed, on which commit and image, and
whether the reading is complete. The ledger (``ledger.py``) is built from these records, so a
failing test is known from its log and never from an agent's prose.

The log formats are the ones ``autofix_ci`` already reads: run_suite's per-file segments
(``Begin (i/n):`` … ``✗ FAILED: <file>``, ``Test Summary: P/T passed``), pytest (verbose lines,
the short summary, the final counts line), unittest (``FAIL: test_x (mod.TestX.test_x)``,
``FAILED (failures=2)``), and sgl-amd-mono's ``[mono-ci]`` steps, each read on its own.
"""

import re
from dataclasses import asdict, dataclass, field
from pathlib import Path

from autofix_ci import _MONO_STEP_RE, MONO_TESTED_CWD, clean_log, file_segments, same_file

_STATUS = r"(PASSED|FAILED|ERROR|SKIPPED|XFAIL|XPASS)"
# pytest -v: "path::test STATUS [ 12%]". The status counts only at the end of its line: a test's
# own output can follow its id on the same line (``…::test[True] ERROR:sglang.scheduler:…`` is a
# log line); with output in between, the status comes alone on a later line.
_PY_VERBOSE_RE = re.compile(rf"^(\S+\.py)::(\S+) {_STATUS}(?:\s+\[\s*\d+%\])?$")
_PY_STARTED_RE = re.compile(r"^(\S+\.py)::(\S+)")
_PY_LATE_STATUS_RE = re.compile(rf"^{_STATUS}(?:\s+\[\s*\d+%\])?$")
_PY_XDIST_RE = re.compile(r"^\[gw\d+\] (?:\[\s*\d+%\] )?(PASSED|FAILED|ERROR|SKIPPED) (\S+\.py)::(\S+)")
_PY_SUMMARY_RE = re.compile(r"^(FAILED|ERROR) (\S+\.py)::(\S+?(?:\[[^\]]*\])?)(?: - (.*))?$")
# A subtest's parameters can hold spaces: "SUBFAILED(config='X', model_path='y/z') path::test".
_PY_SUBFAILED_RE = re.compile(r"(\S+\.py)::(\S+?) SUBFAILED\b|^SUBFAILED(?:\(.*\))?\S* (\S+\.py)::(\S+)")
# pytest's last line: "==== 4 failed, 89 passed, 104 skipped, 2 errors in 12.86s ===="
_PY_COUNTS_RE = re.compile(r"^=+ (.*\b(?:passed|failed|error|errors|skipped|deselected)\b.*) in [\d.]+s\b.*=+$")
_UT_FAIL_RE = re.compile(r"^(FAIL|ERROR): (\w+) \(([\w.]+)\)")
_UT_COUNTS_RE = re.compile(r"^FAILED \((.*)\)$")
# A file verdict: run_suite's "✗ FAILED: <file> returned exit code 1"; Miles' runner prints it
# without the mark.
_FILE_VERDICT_RE = re.compile(r"^(?:✗ )?(FAILED|TIMEOUT): (\S+\.py)\b")
_SUITE_SUMMARY_RE = re.compile(r"^Test Summary: (\d+)/(\d+) passed")
# run_suite's own verdict per file, in its TIMINGS block: {"file": "/…/test_x.py", "passed": true, "elapsed": 36}
_SUITE_VERDICT_RE = re.compile(r'^\{"file": "([^"]+\.py)", "passed": (true|false)\b')
# How a step or job ends when it is killed: a step timeout, the job's timeout, a cancel, or a
# process killed by a signal (exit code 128 + signal: 134 abort, 137 kill, 139 segfault).
_END_RE = re.compile(r"^##\[error\](?:The action '(?P<step>.+)' has timed out after (?P<min>\d+) minutes"
                     r"|The job running on runner .* has exceeded the maximum execution time of (?P<jmin>\d+) minutes"
                     r"|(?P<cancel>The operation was canceled)"
                     r"|Process completed with exit code (?P<code>\d+))\.?$")
_EXC_RE = re.compile(r"^(?:E\s+)?((?:[\w]+\.)*\w*(?:Error|Exception|Exit|Interrupt|Failure|Timeout)\b:?.*)$")
# A process that died without a Python exception: faulthandler's header, or a C assert.
_CRASH_RE = re.compile(r"^(Fatal Python error: .*|.*Assertion `.*' failed\.?)$")
# A frame of faulthandler's dump (``File "x.py", line 3 in f``) or of a traceback (``…, line 3, in f``).
_FRAME_RE = re.compile(r'^File "([^"]+\.py)", line \d+,? in (\w+)$')
# pytest's header of one failure's report: "____ TestX.test_y[p] ____", "____ ERROR at setup of TestX.test_y ____".
# pytest centres the header in 80 columns, so a long name has one underscore on each side; a
# parameter id can hold spaces. "_ _ _ _" separates chained exceptions inside one report.
_PY_BLOCK_RE = re.compile(r"^_+ (?:ERROR at (setup|teardown|collection) of )?(?![_ ]+$)(.+?) _+$")
_CI_METHOD_RE = re.compile(r"^\[CI Test Method\] (\w+\.\w+)")
_COMMIT_AFTER = "git log -1 --format=%H"
_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
# sgl-amd-mono's harness tests CI_PR_SHA (a PR's head, or main for the nightly) while actions/checkout
# checks out main's harness; a PR test also names its PR.
_MONO_SHA_RE = re.compile(r"^\s*CI_PR_SHA: ([0-9a-f]{40})\s*$")
_MONO_PR_RE = re.compile(r"^\s*CI_PR: (\d+)\s*$")
_IMAGE_RE = re.compile(r"(?:Found available image:?|Downloaded newer image for|Image is up to date for|CI_IMAGE:)\s*(\S+)")


@dataclass
class TestFailure:
    file: str          # repo path: test/registered/x/test_y.py ("" when unittest names no file)
    name: str          # "TestX.test_y[p]", "test_y[p]", or "" when only the file is known
    error: str = ""    # the error line the log gives it
    retried: bool = False  # it ran more than once in this job and failed the last time
    # "" for the code under test; else the sgl-amd-mono step that ran other code, e.g.
    # "image-baked-mono-unit-tests" (the mono release in the image, not the tested commit)
    context: str = ""
    # For a file with no test named: the last test the log shows starting in it, which a hang or a
    # kill may have hit or may have finished before. A lead, not the failing test.
    last_started: str = ""


@dataclass
class JobResult:
    failures: list[TestFailure] = field(default_factory=list)
    # Files that failed and then passed on a retry in this job: a flake signal, not a failure.
    passed_on_retry: list[str] = field(default_factory=list)
    # complete: every failure the harness counted is named; partial: the counts say more failed
    # than were named; none: the log names no test result at all (a job-level failure, or a
    # harness this parser does not know).
    extraction: str = "none"
    missing: int = 0   # failures the harness counted that no line names
    commit: str = ""   # the tested commit: sgl-amd-mono's CI_PR_SHA, else what actions/checkout checked out first
    image: str = ""
    pr: int = 0        # the PR a PR test ran for (sgl-amd-mono's CI_PR); 0 for main

    def to_dict(self) -> dict:
        return asdict(self)


def repo_path(path: str) -> str:
    """A test path as the repo has it: CI runs from /sglang-checkout/test, so pytest prints
    ``registered/x.py`` or ``/sglang-checkout/test/registered/x.py``; the multimodal tests run from
    sglang's ``python/`` and print ``sglang/multimodal_gen/…``; Miles prints ``/root/miles/tests/…``."""
    p = path.strip().removeprefix("/sglang-checkout/").removeprefix("/ci/pr/").removeprefix("/root/miles/")
    p = re.sub(r"^sglang/", "python/sglang/", p)
    return re.sub(r"^registered/", "test/registered/", p)


def test_name(node: str) -> str:
    """pytest's ``TestX::test_y[p]`` and unittest's ``TestX.test_y`` as one form: ``TestX.test_y[p]``."""
    m = re.match(r"^(.*?)(\[.*\])?$", node.strip())
    return m.group(1).replace("::", ".") + (m.group(2) or "")


def _unittest_name(func: str, inner: str) -> str:
    comps = inner.split(".")
    cls = comps[-2] if comps[-1] == func and len(comps) > 1 else comps[-1]
    return f"{cls}.{func}" if cls and cls != func else func


def _count(text: str, words: tuple[str, ...]) -> int:
    return sum(int(n) for n, w in re.findall(r"(\d+) (\w+)", text) if w in words)


def _first_error(lines: list[str]) -> str:
    """The error a failed segment ends on: its last exception line, else its verdict."""
    exc = [m.group(1) for line in lines if (m := _EXC_RE.match(line.strip()))
           and not line.strip().startswith(("Traceback", "During handling"))]
    if exc:
        return exc[-1]
    crash = [m.group(1) for line in lines if (m := _CRASH_RE.match(line.strip()))]
    if crash:
        return crash[0]
    verdict = [line.strip() for line in lines if _FILE_VERDICT_RE.match(line.strip())]
    return verdict[-1] if verdict else ""


@dataclass
class _Pytest:
    status: dict = field(default_factory=dict)   # (file, name) -> last status
    errors: dict = field(default_factory=dict)   # (file, name) -> short-summary message
    block_errors: dict = field(default_factory=dict)  # name as its report header gives it -> last error line
    setup_errors: dict = field(default_factory=dict)  # class -> the error its setup failed with
    missing: int = 0                             # failures counted but not named
    last_started: tuple | None = None            # the last test id pytest printed
    open: bool = False                           # that test's session never printed its counts line


def _pytest_results(lines: list[str]) -> _Pytest:
    """Every test result pytest printed in *lines*.

    Each pytest session ends on its counts line; a session's failures are checked against its
    own count, so a suite that runs several times (multimodal's retries) is not counted several
    times. A subtest failure sticks: the test's own line can still say PASSED after it.
    """
    out = _Pytest()
    subfailed: set[tuple[str, str]] = set()
    session: set[tuple[str, str]] = set()
    pending = None
    block = None

    def record(key, word):
        out.status[key] = word
        if word in ("FAILED", "ERROR"):
            session.add(key)

    for raw in lines:
        line = raw.strip()
        if line.startswith("====") and line.endswith("===="):
            pending = None  # a section (warnings summary, short test summary) names tests it did not start
        if m := _PY_BLOCK_RE.match(line):
            block, setup = test_name(m.group(2)), m.group(1) == "setup"
        elif line.startswith("___") and not line.strip("_"):
            block = None
        elif block and line.startswith("E ") and (m := _EXC_RE.match(line)):
            out.block_errors[block] = m.group(1)
            if setup and "." in block:
                out.setup_errors[block.split("[")[0].rsplit(".", 1)[0]] = m.group(1)
        if m := _PY_XDIST_RE.match(line):
            record((repo_path(m.group(2)), test_name(m.group(3))), m.group(1))
            pending = None
        elif m := _PY_SUMMARY_RE.match(line):
            key = (repo_path(m.group(2)), test_name(m.group(3)))
            record(key, m.group(1))
            if m.group(4):
                out.errors[key] = m.group(4)
            pending = None
        elif m := _PY_VERBOSE_RE.match(line):
            out.last_started = key = (repo_path(m.group(1)), test_name(m.group(2)))
            out.open = True
            record(key, m.group(3))
            pending = None
        elif m := _PY_STARTED_RE.match(line):
            out.last_started = pending = (repo_path(m.group(1)), test_name(m.group(2)))
            out.open = True
        elif pending and (m := _PY_LATE_STATUS_RE.match(line)):
            record(pending, m.group(1))
            pending = None
        if "SUBFAILED" in line:
            m = _PY_SUBFAILED_RE.search(line)
            # A summary line names its test; only a status line after a started test can mean it.
            key = (repo_path(m.group(1) or m.group(3)), test_name(m.group(2) or m.group(4))) if m \
                else None if line.startswith("SUBFAILED") else pending
            if key:
                subfailed.add(key)
                session.add(key)
        if m := _PY_COUNTS_RE.match(line):
            block = None
            out.missing += max(0, _count(m.group(1), ("failed", "error", "errors")) - len(session))
            for key in subfailed:  # within its session: a later session's pass can clear it
                out.status[key] = "FAILED"
            session, subfailed, out.open = set(), set(), False
    for key in subfailed:
        out.status[key] = "FAILED"
    return out


def _unittest_failures(lines: list[str]) -> tuple[list[str], int, dict[str, str]]:
    """(failed test names, failures unittest counted, the error of each) in *lines*. A failure's
    error is the last exception line of its own block, which runs to the next separator."""
    names, counted, errors = [], 0, {}
    current = None
    for raw in lines:
        line = raw.strip()
        if m := _UT_FAIL_RE.match(line):
            current = _unittest_name(m.group(2), m.group(3))
            names.append(current)
        elif m := _UT_COUNTS_RE.match(line):
            counted += sum(int(n) for n in re.findall(r"(?:failures|errors|unexpected successes)=(\d+)", m.group(1)))
            current = None
        elif current and line.startswith(("=" * 20, "-" * 20)) and errors.get(current):
            current = None
        elif current and (m := _EXC_RE.match(line)) and not line.startswith(("Traceback", "During handling")):
            errors[current] = m.group(1)
    return list(dict.fromkeys(names)), counted, errors


def _killed(lines: list[str]) -> str:
    """How the step or job was killed, from its last end line, or "" when it was not."""
    for line in reversed(lines):
        m = _END_RE.match(line.strip())
        if not m:
            continue
        if m.group("step"):
            return f"step '{m.group('step')}' timed out after {m.group('min')} minutes"
        if m.group("jmin"):
            return f"the job timed out after {m.group('jmin')} minutes"
        if m.group("cancel"):
            return "the job was cancelled"
        if 128 < int(m.group("code")) <= 192:  # 128 + a signal; 255 is a plain exit(-1)
            return f"the process was killed (exit code {m.group('code')})"
        return ""
    return ""


def parse_job_log(raw_log: str) -> JobResult:
    """Read a job log into a ``JobResult``. A test counts by its last attempt in the job."""
    all_lines = clean_log(raw_log)
    result = JobResult(commit=_commit(all_lines), image=_image(all_lines), pr=_mono_pr(all_lines))
    if not _read_mono(all_lines, result):
        segments = [s for s in file_segments(all_lines) if s.file]
        if segments:
            _read_suite(all_lines, segments, result)
        else:
            _read_plain(all_lines, result)
    # A file-level entry says only "this file failed": drop it when a test of the file is named.
    named = {(t.file, t.context) for t in result.failures if t.name}
    seen = set()
    result.failures = [t for t in result.failures if (t.name or (t.file, t.context) not in named)
                       and not ((k := (t.file, t.name, t.context)) in seen or seen.add(k))]
    if result.failures or result.missing:
        result.extraction = "partial" if result.missing else "complete"
    return result


def _read_suite(lines: list[str], segments, result: JobResult) -> None:
    by_file: dict[str, list] = {}
    for seg in segments:
        by_file.setdefault(repo_path(seg.file), []).append(seg)
    summary = next((m for line in lines if (m := _SUITE_SUMMARY_RE.match(line.strip()))), None)
    # run_suite's own verdicts, once it finished: they decide over what the segments suggest, but
    # only a verdict printed after a file's last segment (a suite run again can fail it later).
    verdicts, started = {}, {}
    for i, line in enumerate(lines):
        if m := _SUITE_VERDICT_RE.match(line.strip()):
            verdicts[repo_path(m.group(1))] = (i, m.group(2) == "true")
        elif m := re.match(r"^python3 (\S+\.py)\b", line.strip()):
            started[repo_path(m.group(1))] = i  # where run_suite last started the file
    killed = _killed(lines)
    failed_files = 0
    for f, segs in by_file.items():
        last = segs[-1]
        # The last attempt decides; its verdict line falls inside its segment (after "End").
        failed = _segment_failed(last.lines)
        py = _pytest_results(last.lines)
        if f in verdicts and verdicts[f][0] > started.get(f, -1):
            failed = not verdicts[f][1]
        elif failed is None and (killed and last is segments[-1]
                                 or any(st in ("FAILED", "ERROR") for st in py.status.values())):
            failed = True  # killed while this file ran, or cut off after naming failures
        if not failed:
            if len(segs) > 1 and any(_segment_failed(s.lines) for s in segs[:-1]):
                result.passed_on_retry.append(f)
            continue
        failed_files += 1
        names = [n for (pf, n), st in py.status.items() if st in ("FAILED", "ERROR") and same_file(pf, f)]
        ut_names, ut_counted, ut_errors = _unittest_failures(last.lines)
        names = list(dict.fromkeys(names + ut_names))
        if failed is True and not _segment_failed(last.lines) and py.last_started and same_file(py.last_started[0], f) \
                and py.last_started not in py.status:
            names.append(py.last_started[1])  # the test that was running when it was killed
        file_error = _first_error(last.lines) or killed
        for n in names:
            err = next((e for (pf, pn), e in py.errors.items() if pn == n and same_file(pf, f)),
                       None) or _py_error(py, f, n) or ut_errors.get(n, file_error)
            result.failures.append(TestFailure(f, n, err, retried=len(segs) > 1))
        if not names and (crashed := _crashed_in(last.lines, f)):
            names = [crashed]  # the stack of a crash names the test it hit
            result.failures.append(TestFailure(f, crashed, file_error, retried=len(segs) > 1))
        if not names:
            # A file that failed with no test named (a timeout, a crash, an import error at
            # collection): the file is the failing test.
            result.failures.append(TestFailure(f, "", file_error, retried=len(segs) > 1,
                                               last_started=_last_started(last.lines, py, f)))
        result.missing += py.missing + max(0, ut_counted - len(ut_names))
    # A verdict for a file whose segments name no file (a runner that prints it differently).
    for line in lines:
        m = _FILE_VERDICT_RE.match(line.strip())
        if m and repo_path(m.group(2)) not in by_file and not any(t.file == repo_path(m.group(2)) for t in result.failures):
            failed_files += 1
            result.failures.append(TestFailure(repo_path(m.group(2)), "", line.strip()))
    if summary:
        result.missing += max(0, int(summary.group(2)) - int(summary.group(1)) - failed_files)


def _segment_failed(seg_lines: list[str]) -> bool | None:
    for line in reversed(seg_lines):
        s = line.strip()
        if s == "OK" or s.startswith("OK ("):
            return False
        if s.startswith(("FAILED (", "✗ FAILED:", "✗ TIMEOUT:", "FAILED:", "TIMEOUT:")):
            return True
        if m := _PY_COUNTS_RE.match(s):
            return bool(_count(m.group(1), ("failed", "error", "errors")))
    return None


def _read_plain(lines: list[str], result: JobResult, context: str = "") -> None:
    """A log with no run_suite segments: pytest run directly (sgl-amd-mono, Miles), unittest, or a
    runner that prints only file verdicts (Miles' ``FAILED: tests/e2e/x.py returned exit code 1``)."""
    py = _pytest_results(lines)
    # A test file with no directory is one a test wrote and ran itself (pytester), not the repo's.
    failed = [(f, n) for (f, n), st in py.status.items() if st in ("FAILED", "ERROR") and "/" in f and "pytest-of-" not in f]
    found = [TestFailure(f, n, _py_error(py, f, n), context=context) for f, n in failed]
    ut_names, ut_counted, ut_errors = _unittest_failures(lines)
    # unittest gives no file; the test is only known by its class and name.
    found += [TestFailure("", n, ut_errors.get(n, ""), context=context) for n in ut_names
              if not any(t.name == n or t.name.endswith("." + n.split(".")[-1]) for t in found)]
    for line in lines:
        m = _FILE_VERDICT_RE.match(line.strip())
        if m and not any(same_file(t.file, m.group(2)) for t in found if t.file):
            found.append(TestFailure(repo_path(m.group(2)), "", line.strip(), context=context))
    killed = _killed(lines)
    last = py.last_started
    if killed and last and "/" in last[0] and last not in py.status \
            and not any(same_file(t.file, last[0]) and t.name in ("", last[1]) for t in found):
        found.append(TestFailure(last[0], last[1], f"{killed} while this test ran", context=context))
    elif killed and killed.startswith("step") and py.open and last and "/" in last[0] \
            and not any(same_file(t.file, last[0]) for t in found):
        # The step was killed after its last printed test finished: the next test, which the
        # log never names, hung; its file is all the log can blame.
        found.append(TestFailure(last[0], "", killed, context=context))
    result.failures += found
    result.missing += py.missing + max(0, ut_counted - len(ut_names))
    # A runner's file summary (Miles prints run_suite's) counts failed files.
    summary = next((m for line in lines if (m := _SUITE_SUMMARY_RE.match(line.strip()))), None)
    if summary:
        files = {t.file for t in found if t.file}
        result.missing += max(0, int(summary.group(2)) - int(summary.group(1)) - len(files))


# sgl-amd-mono's harness says how each check ended, after the steps it ran for it: "check <name>:
# fail: <why>" (before sgl-amd-mono#233, "stage <name>: …").
_MONO_CHECK_RE = re.compile(r"^\[mono-ci [\d:]+\] (?:check|stage) ([\w.-]+): (\w+)(?:: (?:fail: )?(.*))?$")
MONO_CHECK = "check "  # the name of a failed check's failure: "check server-startup"
# A check whose run was cut (its pytest timed out, hung, was killed, or exited before every test
# ran): a failure of its own, whatever tests its steps named before that.
_MONO_CUT_RE = re.compile(r"\btimed out\b|\bno results\b|\bkilled\b|\bnot every test ran\b"
                          r"|\bexit(?:ed)? (?:code )?(?:-9|137|124)\b", re.I)
# The job ended mid-check (slurm_launch.sh: the CI node's job died; the report: its time limit or the
# cluster): that check never says how it ended.
_MONO_ENDED_RE = re.compile(r"\b(?:started but ended|the job ended before its checks finished) \(([^)]*)\)")
_MONO_JOB_RE = re.compile(r"^\[mono-ci-job\] start on .*?(?:\bchecks=([\w.,-]+)|$)")  # with the checks it runs, in order


def _read_mono(all_lines: list[str], result: JobResult) -> bool:
    """An sgl-amd-mono log: each ``[mono-ci]`` step read on its own. Steps that ran the tested
    commit (cwd ``/ci/pr``) give its failures; the others (the mono release baked into the image,
    ``image-baked-*``; the PR's base branch) fail whatever the tested commit does, so their
    failures carry the step's log name as ``context``. A failed check whose steps (those the log
    shows between the check before it and its own line) named no failed test (the server did not
    start, an accuracy run) is a failure of its own, named ``check <name>``. False for any other log."""
    steps: list[tuple[str, list[str], int, str]] = []  # (context, lines, the check it ran for, log name)
    checks: list[tuple[str, str, str]] = []  # (name, state, why)
    current, job = None, None  # a check's line ends its steps: a cancel after it cut no test of them
    for line in all_lines:
        m = _MONO_STEP_RE.match(line.strip())
        if job is None and (j := _MONO_JOB_RE.match(line.strip())):
            job = j
        if m:
            name = m.group(2).removesuffix(".log")
            steps.append(("" if m.group(1) == MONO_TESTED_CWD else name, [], len(checks), name))
            current = steps[-1][1]
        elif c := _MONO_CHECK_RE.match(line.strip()):
            checks.append((c.group(1), c.group(2), c.group(3) or ""))
            current = None
        elif current is not None:
            current.append(line)
    if not steps and not (checks and job):  # a check line a test printed makes no mono log
        return False
    named = set()
    for ctx, lines, check, _ in steps:
        before = len(result.failures)
        _read_plain(lines, result, ctx)
        # Named by its own code's steps: not by the base branch's a PR test runs first.
        own = checks[check][0] if check < len(checks) and checks[check][0].startswith("image-baked") else ""
        if len(result.failures) > before and ctx == own:
            named.add(check)
    for i, (name, state, why) in enumerate(checks):
        if why.startswith("Image "):  # the image and its mono release first, then why
            why = why.split("<br><br>", 1)[-1]
        cut = _MONO_CUT_RE.search(why.split("<br>")[0])
        if state == "fail" and (i not in named or cut):
            # Its steps named no failed test, or its run was cut (then that is its error): a failure.
            if "First error msg:<br>" in why and not cut:  # a pytest check's counts, files, then its first error
                why = why.split("First error msg:<br>", 1)[1]
            # The report's markdown off (bold, code), not the error's own "**"; a long error's end
            # is its most telling part (the harness keeps a server error's last 300 characters).
            why = re.sub(r"\*\*(.+?)\*\*|`([^`]*)`", lambda m: m.group(1) or m.group(2) or "",
                         why.split("<br>")[0].replace("&nbsp;", " ")).strip()
            why = why if len(why) <= 300 else why[:40] + "…" + why[-259:]
            # The image's mono release (image-baked-*) runs other code than the tested commit.
            result.failures.append(TestFailure("", MONO_CHECK + name, why, context=name if name.startswith("image-baked") else ""))
    if ended := next((m.group(1) for line in all_lines if (m := _MONO_ENDED_RE.search(line))), ""):
        # The check it was in (the first one planned that never said how it ended; without a plan, its
        # last step's) failed, and the checks after it never ran.
        plan = job.group(1).split(",") if job and job.group(1) else []
        after = [s[3] for s in steps if s[2] == len(checks)]
        name = next((c for c in plan if c not in {n for n, _, _ in checks}), "") if plan else (after or [""])[-1]
        if name:
            result.missing += 1
            result.failures.append(TestFailure("", MONO_CHECK + name, f"the job ended before the check did ({ended.strip()})",
                                               context=name if name.startswith("image-baked") else ""))
    return True


# Raised whenever parse_job_log() reads a log differently: the ledger reads its records of older
# parsers again (ledger.reread()), so a parser fix reaches the failures it would have read otherwise.
PARSER_VERSION = 5  # 2: a job-level failure's last exception (job_exception()); 3: sgl-amd-mono's failed checks; 4: where it was raised; 5: a SyntaxError's own file, none for code with no file
EXCERPT_LINES = 50
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_PY_SECTION_RE = re.compile(r"^(?:-+ Captured .* -+|=+ .* =+)$")
# Miles' runner names a segment's file only in its end line: "filename='/root/miles/tests/x.py', elapsed=…".
_SEGMENT_FILE_RE = re.compile(r"filename='([^']+\.py)'")
_FAILED_WORD_RE = re.compile(r"\b(?:SUB)?(?:FAILED|ERROR)\b")


def failure_excerpt(raw_log: str, file: str = "", name: str = "", context: str = "",
                    max_lines: int = EXCERPT_LINES) -> str:
    """``failure_lines()`` cut to at most *max_lines*: the start, to just past the first error
    line, and the end."""
    return _join(failure_lines(raw_log, file, name, context), max_lines)


def failure_lines(raw_log: str, file: str = "", name: str = "", context: str = "") -> list[str]:
    """The lines of a job log that show how a test failed, for a reader who does not read the
    whole log; "" when the log does not show it (another test's lines are never given instead).
    Looked for in the steps that ran it (sgl-amd-mono: the tested commit's, or the step *context*
    names) and in the file's last run_suite attempt: the test's pytest report or unittest failure
    block, else its own output up to its failed result, else (no test named, or within the file's
    own attempt) the last traceback or crash. For a job-level failure (no file or test), the last
    traceback or crash before the job's first error, else the lines before that error."""
    lines = [_ANSI_RE.sub("", line) for line in clean_log(raw_log)]
    if name.startswith(MONO_CHECK) and not file:  # a failed sgl-amd-mono check: what it ran
        return _check_lines(lines, name[len(MONO_CHECK):])
    steps = _mono_step_lines(lines, context)
    scope = lines if steps is None else steps
    if not (file or name):  # how the job ended: its steps, sgl-amd-mono's included
        scope = lines
        first = next((i for i, line in enumerate(scope) if line.strip().startswith("##[error]")), len(scope) - 1)
        near = scope[max(0, first - 300):first + 1]  # an earlier, handled traceback is not how the job ended
        return _error_block(near) or scope[max(0, first - 40):first + 1]
    own = False
    if file:
        segs = file_segments(scope)
        if any(_segment_file(s) for s in segs):
            mine = [s for s in segs if _segment_file(s) and same_file(repo_path(_segment_file(s)), file)]
            if not mine:
                return []  # the file's attempt is not in this log, or not in the part read
            scope, own = mine[-1].lines, True
    if name:  # its own lines, or its short-summary line; another test's traceback never stands in
        block = _report_block(scope, name, "" if own else file) or _before_result(scope, name) \
            or [line for line in scope if (m := _PY_SUMMARY_RE.match(line.strip())) and _same_test(test_name(m.group(3)), name) >= 2][-1:]
        if block or not own:
            return block
    if own:  # within the file's own attempt, the test named by nothing else: how the attempt ended
        return _error_block(scope) or scope[-EXCERPT_LINES:]  # killed: how its attempt ended
    # No attempt of its own: up to the last line that names the file, from the previous file's verdict.
    last = max((i for i, line in enumerate(scope) if Path(file).name in line), default=None)
    if last is None:
        return []
    first = max((i for i in range(max(0, last - 40), last) if _FILE_VERDICT_RE.match(scope[i].strip())), default=max(0, last - 41))
    return scope[first + 1:last + 1]


_RAISED_RE = re.compile(r"^(?:E\s+)?((?:\w+\.)*\w*(?:Error|Exception|Exit|Interrupt|Failure|Timeout)(?::\s.*)?)$")


def _last_exception(raw_log: str) -> tuple[list[str], int, str]:
    """(the log's lines, the line index, the text) of ``job_exception()``'s line; (lines, -1, "")."""
    lines = [_ANSI_RE.sub("", line) for line in clean_log(raw_log)]
    ends = [i for i, line in enumerate(lines) if line.strip().startswith("##[error]Process completed with exit code")]
    end = ends[-1] if ends else max((i for i, line in enumerate(lines) if line.strip().startswith("##[error]")), default=len(lines) - 1)
    for i in range(end, max(0, end - 100) - 1, -1):  # how it ended, not a retry long before
        s = lines[i].strip()
        if m := _RAISED_RE.match(s) or _CRASH_RE.match(s):  # "NameError: …", not a sentence that starts with "Exit code 1 …"
            return lines, i, m.group(1)[:300]
    return lines, -1, ""


def job_exception(raw_log: str) -> str:
    """The last exception or crash line before the end of the step that failed the job (its last
    ``Process completed with exit code`` error; an earlier step's error, one let to fail, is not
    how it ended), "" when there is none: what tells one job-level failure's cause from another's."""
    return _last_exception(raw_log)[2]


# A traceback's frame: Python's `File "<path>", line N, in f`, pytest's `<path>:N: in f`.
_TB_FRAME_RE = re.compile(r'^\s*File "([^"]+\.py)", line \d+|^(\S+\.py):\d+: in ')


def job_exception_at(raw_log: str) -> str:
    """Where ``job_exception()``'s exception was raised: the file of the traceback's last frame
    right above it, as its last two path parts (``layernorm/__init__.py`` whether a checkout, an
    install or pytest's relative path printed it); "" without a traceback, or for a file made at
    run time (a temporary one, compiled code in a cache). One message raised in two places is two
    causes (Dec 17's ``register_kernel`` import break was not Dec 16's)."""
    lines, i, exc = _last_exception(raw_log)
    if i < 0:
        return ""

    def place(path: str) -> str:
        parts = [c for c in re.split(r"[/\\]", path) if c not in ("", ".", "..")]
        if any(re.match(r"tmp|_temp$|\.cache|torchinductor|__pycache__|pytest-\d", c, re.I) for c in parts[:-1]) or len(parts) < 2:
            return ""  # made at run time, or a file pytest names without its folder
        return "/".join(parts[-2:])
    # A SyntaxError names its own file in pytest's E lines; pytest's frames end in the compiler (ast.py).
    if re.match(r"(?:\w+\.)*(?:SyntaxError|IndentationError|TabError)\b", exc):
        for line in reversed(lines[max(0, i - 40):i]):
            if m := re.match(r'^E\s+File "([^"]+)", line \d+', line):
                return place(m.group(1)) if m.group(1).endswith(".py") else ""
            if not line.startswith("E "):
                break
    # pytest's long report names the place below its E lines: `path:N: <the exception's type>`.
    if lines[i].startswith("E "):
        kind = exc.split(":", 1)[0].rsplit(".", 1)[-1]
        for line in lines[i + 1:i + 6]:
            if (m := re.match(r"^(\S+\.py):\d+: (\w+)$", line)) and m.group(2) == kind:
                return place(m.group(1))
    for line in reversed(lines[max(0, i - 40):i]):
        if m := _TB_FRAME_RE.match(line):
            return place(m.group(1) or m.group(2))
        if re.match(r'^\s*File "<[^"]*>", line \d+|^<[^>]+>:\d+: ', line):
            return ""  # raised in code with no file of its own (`<string>`, frozen importlib)
        if line.strip() and not line[:1].isspace() and not line.startswith("E "):
            return ""  # not the traceback of that exception
    return ""


def _join(block: list[str], max_lines: int = EXCERPT_LINES) -> str:
    return "\n".join(_trim([line[:300] for line in block], max_lines)).strip("\n")


def _check_lines(lines: list[str], check: str) -> list[str]:
    """A failed sgl-amd-mono check's lines: the last traceback or crash of what its own code ran
    (the steps from the check before it: not the base branch's a PR test runs first), and its own
    line, or the line that says the job ended before it did."""
    ends = [i for i, line in enumerate(lines) if _MONO_CHECK_RE.match(line.strip())]
    end = next((i for i in ends if (m := _MONO_CHECK_RE.match(lines[i].strip())) and m.group(1) == check and m.group(2) == "fail"), None)
    if end is None:  # it never said how it ended
        end = next((i for i, line in enumerate(lines) if _MONO_ENDED_RE.search(line) and all(e < i for e in ends)), None)
        if end is None:
            return []
    ran = lines[max((i for i in ends if i < end), default=-1) + 1:end]
    own, keep, mine = check if check.startswith("image-baked") else "", True, []
    for line in ran:
        if m := _MONO_STEP_RE.match(line.strip()):
            keep = ("" if m.group(1) == MONO_TESTED_CWD else m.group(2).removesuffix(".log")) in (own, check)
        if keep:
            mine.append(line)
    ran = mine or ran
    return (_error_block(ran) or ran[-40:]) + [lines[end]]


def _mono_step_lines(lines: list[str], context: str) -> list[str] | None:
    """An sgl-amd-mono log's lines of the steps a failure came from: the tested commit's (no
    *context*) or the step *context* names; None for any other log."""
    out, keep, mono = [], False, False
    for line in lines:
        if m := _MONO_STEP_RE.match(line.strip()):
            mono = True
            keep = ("" if m.group(1) == MONO_TESTED_CWD else m.group(2).removesuffix(".log")) == context
        if keep:
            out.append(line)
    return out if mono else None


def _segment_file(seg) -> str | None:
    return seg.file or next((m.group(1) for line in seg.lines if (m := _SEGMENT_FILE_RE.search(line))), None)


def _base(name: str) -> tuple[str, bool]:
    """A test name without its parameters (``[p]``, a subtest's ``(config='a')``), and whether it had any."""
    base = re.split(r"[\[ (]", name.strip(), maxsplit=1)[0]
    return base, base != name.strip()


def _same_test(have: str, want: str) -> int:
    """How surely *have* names the test *want*: 3 the same, 2 the same test with parameters on
    one side only, 1 the same function where one side names no class, 0 another test."""
    if have == want:
        return 3
    (hb, hp), (wb, wp) = _base(have), _base(want)
    if hb == wb:
        return 0 if hp and wp else 2  # another case of the test is another failure
    (hc, _, hf), (wc, _, wf) = hb.rpartition("."), wb.rpartition(".")
    return 1 if hf == wf and not (hc and wc) else 0


def _report_block(lines: list[str], name: str, file: str = "") -> list[str] | None:
    """The last pytest report block (to its captured output) or unittest failure block of *name*:
    one that names it, else the same test with parameters on one side only, else the same
    function when only one test of that function has a block here. With *file* (a log of several
    files), only a block whose lines name the file."""
    found: dict[int, list[str]] = {}
    funcs: set[str] = set()
    for i, raw in enumerate(lines):
        line = raw.strip()
        if m := _PY_BLOCK_RE.match(line):
            have = test_name(m.group(2))
            end = next((j for j in range(i + 1, len(lines)) if (_PY_BLOCK_RE.match(lines[j].strip())
                        and not lines[j].strip().startswith("_ _")) or _PY_SECTION_RE.match(lines[j].strip())), len(lines))
        elif m := _UT_FAIL_RE.match(line):
            have = _unittest_name(m.group(2), m.group(3))
            end = next((j for j in range(i + 2, len(lines)) if lines[j].strip().startswith(("=" * 20, "-" * 20))), len(lines))
        else:
            continue
        level = _same_test(have, name)
        if level and file and not any(Path(file).name in line for line in lines[i:end]):
            continue  # a test of the same name in another file
        if level:
            found[level] = lines[i:end]
            if level == 1:
                funcs.add(_base(have)[0])
    if 1 in found and len(funcs) > 1:
        del found[1]  # tests of several classes share the function's name: which one is unknown
    return found[max(found)] if found else None


def _before_result(lines: list[str], name: str) -> list[str] | None:
    """The test's own output, from its start line, up to its last failed result (on its own
    line, after it, or as pytest-xdist prints it), at most 40 lines, never past another test's
    start; or, when it was the last test to start and has no result (the run was killed while it
    ran), its output to the step's first error."""
    start, last, latest = None, None, None
    for i, raw in enumerate(lines):
        line = raw.strip()
        if m := _PY_XDIST_RE.match(line):
            if m.group(1) in ("FAILED", "ERROR") and _same_test(test_name(m.group(3)), name) >= 2:
                last = (i, i)  # pytest-xdist interleaves the workers' output: the result line only
            continue
        if m := _PY_STARTED_RE.match(line):
            ours = _same_test(test_name(m.group(2)), name) >= 2
            if ours and (start is None or lines[start].strip().split(" ")[0] != line.split(" ")[0]):
                start = i
            elif not ours:
                start = None
            latest = start
            if ours and _FAILED_WORD_RE.search(line[len(m.group(0)):]):
                last, latest = (max(start, i - 40), i), None
        elif start is not None and _PY_LATE_STATUS_RE.match(line):
            if _FAILED_WORD_RE.match(line):
                last = (max(start, i - 40), i)
            latest = None
    if last:
        return lines[last[0]:last[1] + 1]
    if latest is not None:
        end = next((j for j in range(latest, len(lines)) if lines[j].strip().startswith("##[error]")), len(lines) - 1)
        return lines[latest:end + 1]
    return None


def _error_block(lines: list[str]) -> list[str] | None:
    """The last traceback, to its exception line, or the last crash, whichever came later, with
    what led to it."""
    tb = max((i for i, line in enumerate(lines) if line.strip().startswith("Traceback (most recent call last)")), default=-1)
    crash = max((i for i, line in enumerate(lines) if _CRASH_RE.match(line.strip())), default=-1)
    if crash > tb:
        return lines[max(0, crash - 5):crash + 40]
    if tb < 0:
        return None
    end = next((j for j in range(tb + 1, len(lines)) if _EXC_RE.match(lines[j].strip())), len(lines) - 1)
    return lines[max(0, tb - 5):end + 3]


def _trim(block: list[str], max_lines: int) -> list[str]:
    if len(block) <= max_lines:
        return block
    first = next((i for i, line in enumerate(block) if _EXC_RE.match(line.strip()) or _CRASH_RE.match(line.strip())), None)
    head = min(first + 6 if first is not None else max_lines // 5, max_lines * 3 // 5)
    tail = max_lines - head - 1
    return block[:head] + [f"… {len(block) - head - tail} lines …"] + block[-tail:]


def _commit(lines: list[str]) -> str:
    if sha := next((m.group(1) for line in lines if (m := _MONO_SHA_RE.match(line))), ""):
        return sha
    for i, line in enumerate(lines):
        if line.strip().endswith(_COMMIT_AFTER):
            for nxt in lines[i + 1:i + 3]:
                if _SHA_RE.match(nxt.strip()):
                    return nxt.strip()
    return ""


def _mono_pr(lines: list[str]) -> int:
    return next((int(m.group(1)) for line in lines if (m := _MONO_PR_RE.match(line))), 0)


def _image(lines: list[str]) -> str:
    for line in lines:
        if m := _IMAGE_RE.search(line):
            return m.group(1).removeprefix("docker.io/")
    return ""


def _py_error(py: _Pytest, file: str, name: str) -> str:
    """A pytest failure's error: its short-summary message, else the last ``E`` line of its report
    (whose header names it without its file), else its class's failed setup."""
    if err := py.errors.get((file, name)):
        return err
    # A report's header names no file: use it only when no failed test of another file has the name.
    failed = [(f, n) for (f, n), st in py.status.items() if st in ("FAILED", "ERROR")]
    if sum(1 for _, n in failed if n == name) > 1:
        return ""
    if err := py.block_errors.get(name):
        return err
    # pytest reports a class's failed setup once; its other tests error with it.
    cls = name.split("[")[0].rsplit(".", 1)[0]
    if py.status.get((file, name)) != "ERROR" or len({f for f, n in failed if n.startswith(cls + ".")}) > 1:
        return ""
    return py.setup_errors.get(cls, "")


def _crashed_in(lines: list[str], file: str) -> str:
    """The test a crash stopped in: the one test function of *file* on the crashing thread's
    stack, which faulthandler dumps after ``Fatal Python error`` as ``Current thread …`` (other
    threads' stacks, which may hold other tests, come as ``Thread …``). Named ``Class.test`` when a
    ``[CI Test Method]`` marker gives its class; "" unless exactly one test function is there."""
    start = max((i for i, line in enumerate(lines) if line.strip().startswith("Fatal Python error")), default=None)
    if start is None:
        return ""
    head = next((i for i in range(start, len(lines)) if lines[i].strip().startswith("Current thread")), None)
    if head is None:
        return ""
    funcs = set()
    for line in lines[head + 1:]:
        m = _FRAME_RE.match(line.strip())
        if not m:
            break
        if same_file(repo_path(m.group(1)), file) and m.group(2).startswith("test"):
            funcs.add(m.group(2))
    if len(funcs) != 1:
        return ""
    func = funcs.pop()
    marks = [m.group(1) for line in lines[:start] if (m := _CI_METHOD_RE.match(line.strip()))]
    return next((mk for mk in reversed(marks) if mk.endswith("." + func)), func)


def _last_started(lines: list[str], py: _Pytest, file: str) -> str:
    marks = [m.group(1) for line in lines if (m := _CI_METHOD_RE.match(line.strip()))]
    if marks:
        return marks[-1]
    return py.last_started[1] if py.last_started and same_file(py.last_started[0], file) else ""
