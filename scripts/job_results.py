"""What a CI job log says, read by code: which tests failed, on which commit and image, and
whether the reading is complete. The ledger (``ledger.py``) is built from these records, so a
failing test is known from its log and never from an agent's prose.

The log formats are the ones ``autofix_ci`` already reads: run_suite's per-file segments
(``Begin (i/n):`` … ``✗ FAILED: <file>``, ``Test Summary: P/T passed``), pytest (verbose lines,
the short summary, the final counts line), unittest (``FAIL: test_x (mod.TestX.test_x)``,
``FAILED (failures=2)``), and sgl-amd-mono's ``[mono-ci]`` steps, of which only the steps that
ran the tested commit count (``tested_lines()``).
"""

import re
from dataclasses import asdict, dataclass, field
from pathlib import Path

from autofix_ci import _MONO_STEP_RE, MONO_TESTED_CWD, clean_log, file_segments, same_file

# pytest: a verbose line (status last, or first under xdist), or a short-summary line.
# A verbose status counts only at the end of its line: a test's own output can follow its id
# on the same line (``…::test[True] ERROR:sglang.scheduler:…`` is a log line, not a result).
_PY_VERBOSE_RE = re.compile(r"^(\S+\.py)::(\S+) (PASSED|FAILED|ERROR|SKIPPED|XFAIL|XPASS)(?:\s+\[\s*\d+%\])?$")
_PY_STARTED_RE = re.compile(r"^(\S+\.py)::(\S+)")
_STEP_END_RE = re.compile(r"^##\[error\](?:The action '(.+)' has timed out after (\d+) minutes"
                          r"|Process completed with exit code (1[2-9]\d|[2-9]\d\d))")
_PY_XDIST_RE = re.compile(r"^\[gw\d+\] (?:\[\s*\d+%\] )?(PASSED|FAILED|ERROR|SKIPPED) (\S+\.py)::(\S+)")
_PY_SUMMARY_RE = re.compile(r"^(FAILED|ERROR) (\S+\.py)::(\S+?)(?: - (.*))?$")
_PY_SUBFAILED_RE = re.compile(r"(\S+\.py)::(\S+?) SUBFAILED\b|^SUBFAILED\S* (\S+\.py)::(\S+)")
# pytest's last line: "==== 4 failed, 89 passed, 104 skipped, 2 errors in 12.86s ===="
_PY_COUNTS_RE = re.compile(r"^=+ (.*\b(?:passed|failed|error|errors|skipped|deselected)\b.*) in [\d.]+s\b.*=+$")
# unittest
_UT_FAIL_RE = re.compile(r"^(FAIL|ERROR): (\w+) \(([\w.]+)\)")
_UT_COUNTS_RE = re.compile(r"^FAILED \((.*)\)$")
# run_suite
_SUITE_VERDICT_RE = re.compile(r"^✗ (FAILED|TIMEOUT): (\S+\.py)\b")
# A file verdict outside run_suite's segments: Miles' runner prints it without the mark.
_FILE_VERDICT_RE = re.compile(r"^(?:✗ )?(FAILED|TIMEOUT): (\S+\.py)\b")
_SUITE_SUMMARY_RE = re.compile(r"^Test Summary: (\d+)/(\d+) passed")
_EXC_RE = re.compile(r"^(?:E\s+)?((?:[\w]+\.)*\w*(?:Error|Exception|Exit|Interrupt|Failure|Timeout)\b:?.*)$")
_COMMIT_AFTER = "git log -1 --format=%H"
_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_IMAGE_RE = re.compile(r"(?:Found available image:?|Downloaded newer image for|Image is up to date for|CI_IMAGE:)\s*(\S+)")


@dataclass
class TestFailure:
    file: str          # repo path: test/registered/x/test_y.py
    name: str          # "TestX.test_y[p]", "test_y[p]", or "" when only the file is known
    error: str = ""    # the error line the log gives it
    retried: bool = False  # it ran more than once in this job and failed the last time
    # "" for the code under test; else where else it failed, e.g. sgl-amd-mono's
    # "image-baked-mono-unit-tests" (the mono release in the image, not the tested commit)
    context: str = ""


@dataclass
class JobResult:
    failures: list[TestFailure] = field(default_factory=list)
    # Tests that failed and then passed on a retry in this job: a flake signal, not a failure.
    passed_on_retry: list[str] = field(default_factory=list)
    # complete: every failure the harness counted is named; partial: the counts say more failed
    # than were named; none: the log names no test result at all (a job-level failure, or a
    # harness this parser does not know).
    extraction: str = "none"
    missing: int = 0   # failures the harness counted that no line names
    commit: str = ""   # the commit actions/checkout checked out
    image: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


def repo_path(path: str) -> str:
    """A test path as the repo has it: CI runs from /sglang-checkout/test, so pytest prints
    ``registered/x.py`` or ``/sglang-checkout/test/registered/x.py``."""
    p = path.strip().removeprefix("/sglang-checkout/").removeprefix("/ci/pr/")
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
    """The error a failed segment ends on: its last exception line, else its run_suite verdict."""
    exc = [m.group(1) for line in lines if (m := _EXC_RE.match(line.strip()))
           and not line.strip().startswith(("Traceback", "During handling"))]
    if exc:
        return exc[-1]
    verdict = [line.strip() for line in lines if _SUITE_VERDICT_RE.match(line.strip())]
    return verdict[-1] if verdict else ""


def _pytest_results(lines: list[str]) -> tuple[dict[tuple[str, str], str], dict[tuple[str, str], str], int]:
    """(last status per test, error per failed test, failures pytest counted but no line names).

    Each pytest session ends on its counts line; a session's failures are checked against its
    own count, so a suite that pytest runs several times (multimodal's retries) is not counted
    several times. A subtest failure sticks: the test's own line can still say PASSED after it.
    """
    status: dict[tuple[str, str], str] = {}
    errors: dict[tuple[str, str], str] = {}
    subfailed: set[tuple[str, str]] = set()
    session: set[tuple[str, str]] = set()
    missing = 0
    for raw in lines:
        line = raw.strip()
        key = word = None
        if m := _PY_XDIST_RE.match(line):
            key, word = (repo_path(m.group(2)), test_name(m.group(3))), m.group(1)
        elif m := _PY_SUMMARY_RE.match(line):
            key, word = (repo_path(m.group(2)), test_name(m.group(3))), m.group(1)
            if m.group(4):
                errors[key] = m.group(4)
        elif m := _PY_VERBOSE_RE.match(line):
            key, word = (repo_path(m.group(1)), test_name(m.group(2))), m.group(3)
        if key:
            status[key] = word
            if word in ("FAILED", "ERROR"):
                session.add(key)
        if "SUBFAILED" in line and (m := _PY_SUBFAILED_RE.search(line)):
            f, n = (m.group(1), m.group(2)) if m.group(1) else (m.group(3), m.group(4))
            subfailed.add((repo_path(f), test_name(n)))
            session.add((repo_path(f), test_name(n)))
        if m := _PY_COUNTS_RE.match(line):
            missing += max(0, _count(m.group(1), ("failed", "error", "errors")) - len(session))
            session = set()
    for key in subfailed:
        status[key] = "FAILED"
    return status, errors, missing


def _unittest_failures(lines: list[str]) -> tuple[list[str], int]:
    """(failed test names, failures unittest counted) in one file's segment."""
    names, counted = [], 0
    for raw in lines:
        line = raw.strip()
        if m := _UT_FAIL_RE.match(line):
            names.append(_unittest_name(m.group(2), m.group(3)))
        elif m := _UT_COUNTS_RE.match(line):
            counted += sum(int(n) for n in re.findall(r"(?:failures|errors|unexpected successes)=(\d+)", m.group(1)))
    return list(dict.fromkeys(names)), counted


def parse_job_log(raw_log: str) -> JobResult:
    """Read a job log into a ``JobResult``. A test counts by its last attempt in the job."""
    all_lines = clean_log(raw_log)
    result = JobResult(commit=_commit(all_lines), image=_image(all_lines))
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
    return result


def _read_suite(lines: list[str], segments, result: JobResult) -> None:
    by_file: dict[str, list] = {}
    for seg in segments:
        by_file.setdefault(repo_path(seg.file), []).append(seg)
    verdicts = {repo_path(m.group(2)) for line in lines if (m := _FILE_VERDICT_RE.match(line.strip()))}
    summary = next((m for line in lines if (m := _SUITE_SUMMARY_RE.match(line.strip()))), None)
    failed_files = 0
    named_any = False
    for f, segs in by_file.items():
        last = segs[-1]
        failed = _segment_failed(last.lines) if f not in verdicts else True
        if f in verdicts and len(segs) > 1 and _segment_failed(last.lines) is False:
            failed = True  # the verdict line outweighs a segment we cannot read
        if not failed:
            if len(segs) > 1 and any(_segment_failed(s.lines) for s in segs[:-1]):
                result.passed_on_retry.append(f)
            continue
        failed_files += 1
        status, errors, py_missing = _pytest_results(last.lines)
        names = [n for (pf, n), st in status.items() if st in ("FAILED", "ERROR") and same_file(pf, f)]
        ut_names, ut_counted = _unittest_failures(last.lines)
        names = list(dict.fromkeys(names + ut_names))
        file_error = _first_error(last.lines)
        if names:
            named_any = True
            for n in names:
                err = next((e for (pf, pn), e in errors.items() if pn == n and same_file(pf, f)), file_error)
                result.failures.append(TestFailure(f, n, err, retried=len(segs) > 1))
            result.missing += max(py_missing, max(0, ut_counted - len(ut_names)))
        else:
            # A file that failed with no test named (a timeout, a crash, an import error at
            # collection): the file is the failing test.
            result.failures.append(TestFailure(f, "", file_error, retried=len(segs) > 1))
    for f in verdicts - set(by_file):
        # A verdict for a file whose segment names no file (the runner printed it differently).
        failed_files += 1
        result.failures.append(TestFailure(f, "", next(
            line.strip() for line in lines if (m := _FILE_VERDICT_RE.match(line.strip())) and repo_path(m.group(2)) == f)))
    if summary:
        expected = int(summary.group(2)) - int(summary.group(1))
        result.missing += max(0, expected - failed_files)
    if failed_files or named_any:
        result.extraction = "partial" if result.missing else "complete"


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
    status, errors, py_missing = _pytest_results(lines)
    # A test file with no directory is one a test wrote and ran itself (pytester), not the repo's.
    failed = [(f, n) for (f, n), st in status.items() if st in ("FAILED", "ERROR") and "/" in f and "pytest-of-" not in f]
    found = [TestFailure(f, n, errors.get((f, n), ""), context=context) for f, n in failed]
    ut_names, ut_counted = _unittest_failures(lines)
    if ut_names and not failed:
        # unittest gives no file; the test is only known by its class and name.
        found += [TestFailure("", n, "", context=context) for n in ut_names]
    missing = py_missing + max(0, ut_counted - len(ut_names))
    for line in lines:
        m = _FILE_VERDICT_RE.match(line.strip())
        if m and not any(same_file(t.file, m.group(2)) for t in found if t.file):
            found.append(TestFailure(repo_path(m.group(2)), "", line.strip(), context=context))
    died = _died_in(lines)
    if died and not any(same_file(t.file, died.file) and (not t.name or t.name == died.name) for t in found):
        found.append(TestFailure(died.file, died.name, died.error, context=context))
    result.failures += found
    result.missing += missing
    if found or missing:
        result.extraction = "partial" if result.missing else "complete"


def _died_in(lines: list[str]) -> "TestFailure | None":
    """The test a step was running when it was killed (a step timeout) or the process died (a
    non-zero exit with no result for the last test pytest started): pytest printed the test's
    id and never its result. After a timeout whose last started test did finish, the file is
    all the log can blame."""
    end = next((m for line in reversed(lines) if (m := _STEP_END_RE.match(line.strip()))), None)
    if not end:
        return None
    last = None
    for line in lines:
        s = line.strip()
        if m := _PY_STARTED_RE.match(s):
            last = (repo_path(m.group(1)), test_name(m.group(2)), bool(_PY_VERBOSE_RE.match(s)))
    if not last or "/" not in last[0]:
        return None
    file, name, finished = last
    if end.group(1):
        why = f"step '{end.group(1)}' timed out after {end.group(2)} minutes"
        return TestFailure(file, "" if finished else name, why)
    if finished:
        return None
    return TestFailure(file, name, f"the process exited with code {end.group(3)} while this test ran")


def _read_mono(all_lines: list[str], result: JobResult) -> bool:
    """An sgl-amd-mono log: each ``[mono-ci]`` step read on its own. Steps that ran the tested
    commit (cwd ``/ci/pr``) give its failures; the others (the mono release baked into the image,
    ``image-baked-*``) fail whatever the tested commit does, so their failures carry the step's
    log name as ``context``. False for any other log."""
    steps: list[tuple[str, list[str]]] = []
    for line in all_lines:
        m = _MONO_STEP_RE.match(line.strip())
        if m:
            ctx = "" if m.group(1) == MONO_TESTED_CWD else m.group(2).removesuffix(".log")
            steps.append((ctx, []))
        elif steps:
            steps[-1][1].append(line)
    if not steps:
        return False
    for ctx, lines in steps:
        _read_plain(lines, result, ctx)
    return True


def _commit(lines: list[str]) -> str:
    for i, line in enumerate(lines):
        if line.strip().endswith(_COMMIT_AFTER):
            for nxt in lines[i + 1:i + 3]:
                if _SHA_RE.match(nxt.strip()):
                    return nxt.strip()
    return ""


def _image(lines: list[str]) -> str:
    for line in lines:
        if m := _IMAGE_RE.search(line):
            return m.group(1).removeprefix("docker.io/")
    return ""


def failure_key(repo: str, f: TestFailure) -> str:
    """The ledger's incident key for a failed test: repo, test file and test name."""
    return f"{repo}::{f.file}::{f.name}" if f.name else f"{repo}::{f.file}"


def file_of(path: str) -> str:
    return Path(path).name
