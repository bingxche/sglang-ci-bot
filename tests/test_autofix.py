"""ci-autofix: what it picks, how it re-runs and checks a fix, and what it writes."""

import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tarfile
import tempfile
import unittest
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import autofix  # noqa: E402
import autofix_agents as af_agents  # noqa: E402
import autofix_config as af_config  # noqa: E402
import autofix_github as af_github  # noqa: E402
import autofix_ci as af_ci  # noqa: E402
import autofix_select as af_select  # noqa: E402
import autofix_pr as af_pr  # noqa: E402
import autofix_shepherd as af_shepherd  # noqa: E402
import autofix_state as af_state  # noqa: E402
import utils  # noqa: E402

NOW = datetime(2026, 11, 9, 14, 30, tzinfo=timezone.utc)

PR_TEST_YAML = """
on:
  workflow_dispatch:
    inputs:
      target_stage:
jobs:
  stage-b-test-1-gpu-small-amd:
    if: contains(format(',{0},', inputs.target_stage || inputs.target_stage_select), ',stage-b-test-1-gpu-small-amd,')
  stage-c-test-large-8-gpu-amd-mi35x:
    if: contains(format(',{0},', inputs.target_stage), ',stage-c-test-large-8-gpu-amd-mi35x,')
"""
EXTRA_YAML = """
on:
  workflow_dispatch:
jobs:
  extra-a-test-1-gpu-large-amd:
    runs-on: x
"""
NIGHTLY_YAML = """
jobs:
  nightly-accuracy-2-gpu-vlm:
    if: contains(format(',{0},', inputs.job_filter || inputs.job_select), ',nightly-accuracy-2-gpu-vlm,')
"""
DISAGG_YAML = "on:\n  workflow_dispatch:\n    inputs:\n      configs:\n"
YAMLS = {"pr-test-amd.yml": PR_TEST_YAML, "pr-test-amd-extra.yml": EXTRA_YAML,
         "nightly-test-amd.yml": NIGHTLY_YAML, "nightly-amd-mi355x-disagg.yml": DISAGG_YAML}

# sgl-project/sglang .github/pull_request_template.md, comments shortened.
TEMPLATE = """<!-- Thank you for your contribution! -->

<!-- PR title: [Type] scope: title -->

## Motivation

<!-- Describe the purpose and goals of this pull request. -->

## Modifications

<!-- Detail the changes made in this pull request. -->

## Accuracy Tests

<!-- If this pull request affects model outputs, provide accuracy test results. -->

## Speed Tests and Profiling

<!-- If this pull request impacts inference speed, provide benchmarking and profiling results. -->

## Checklist

- [ ] Format your code according to the [Format code with pre-commit](https://docs.sglang.io/x).
- [ ] Add unit tests according to the [Run and add unit tests](https://docs.sglang.io/y).
- [ ] Update documentation according to [Write documentations](https://docs.sglang.io/z).

## Review and Merge Process

1. Ping Merge Oncalls to start the process.
2. Get approvals from CODEOWNERS and other reviewers.
"""

SMALL = "stage-b-test-1-gpu-small-amd (rocm10, linux-mi300-1gpu-sglang, 3)"
TEST_FILE = "test/registered/amd/test_minimax_hd128_asm_prefill.py"
TEST_FUNC = "TestMiniMaxHD128AsmPrefill.test_first_chunk_reads_fp8_pool"


def ci_log(file_result: str, func_line: str, retried: bool = False) -> str:
    """A run_suite job log, shaped like the real ones (timestamps, Begin/End, summary)."""
    seg = [
        ".", ".", "Begin (8/90):", f"python3 /sglang-checkout/{TEST_FILE}", ".", ".",
        func_line, "", "-" * 70, "Ran 1 test in 5.469s", "", file_result, ".", ".",
        "End (8/90):", f"filename='/sglang-checkout/{TEST_FILE}', elapsed=8", ".", ".",
    ]
    lines = ["Begin (0/90):", "python3 /sglang-checkout/test/registered/a/test_other.py",
             "Ran 3 tests in 1s", "", "OK"]
    lines += seg
    if retried:
        lines += [f"[CI Retry] Attempt 2/2 for /sglang-checkout/{TEST_FILE}"] + seg
    lines += ["Test Summary: 1/2 passed", "✓ PASSED:", "  test/registered/a/test_other.py"]
    return "\n".join(f"2026-11-07T01:33:53.4850848Z {line}" for line in lines)


FAILED_LOG = ci_log("FAILED (errors=1)",
                    "ERROR: test_first_chunk_reads_fp8_pool (__main__.TestMiniMaxHD128AsmPrefill.test_first_chunk_reads_fp8_pool)")
PASSED_LINE = "test_first_chunk_reads_fp8_pool (__main__.TestMiniMaxHD128AsmPrefill.test_first_chunk_reads_fp8_pool) ... ok"
PASSED_LOG = ci_log("OK", PASSED_LINE)


SHA = "abcdef1234567890abcdef1234567890abcdef12"

class JobNameAndRecipeTest(unittest.TestCase):
    yaml = staticmethod(YAMLS.get)

    def test_job_names(self):
        j = af_ci.parse_job_name("call-pr-test-amd-extra (rocm720) / extra-a-test-1-gpu-large-amd "
                                   "(rocm720, linux-mi300-1gpu-sglang, 0)")
        self.assertEqual((j.caller, j.base, j.rocm, j.runner),
                         ("call-pr-test-amd-extra", "extra-a-test-1-gpu-large-amd", "rocm720", "linux-mi300-1gpu-sglang"))
        j = af_ci.parse_job_name("nightly-test-1-gpu-unit (rocm720, linux-mi300-1gpu-sglang) part 1")
        self.assertEqual((j.base, j.rocm), ("nightly-test-1-gpu-unit", "rocm720"))
        # Partitions are one family; ROCm versions are not.
        self.assertEqual(af_ci.job_family(SMALL), af_ci.job_family(SMALL.replace(", 3)", ", 5)")))
        self.assertNotEqual(af_ci.job_family(SMALL), af_ci.job_family(SMALL.replace("rocm10", "rocm720")))

    def test_partitions_of_one_job(self):
        mm = "multimodal-gen-test-1-gpu-amd (rocm720, linux-mi300-1gpu-sglang, 1)"
        self.assertTrue(af_ci.same_job(mm, mm.replace(", 1)", ", 3)"), any_partition=True))
        part1 = "nightly-test-1-gpu-unit (rocm720, linux-mi300-1gpu-sglang) part 1"
        self.assertTrue(af_ci.same_job(part1, part1.replace("part 1", "part 2"), any_partition=True))
        # Still not another ROCm version, GPU or job.
        self.assertFalse(af_ci.same_job(mm, mm.replace("rocm720", "rocm10"), any_partition=True))
        self.assertFalse(af_ci.same_job(mm, mm.replace("mi300", "mi325"), any_partition=True))
        self.assertFalse(af_ci.same_job(mm, mm.replace("multimodal-gen", "unit"), any_partition=True))
        # A runner label on one side only, or none on either.
        self.assertFalse(af_ci.same_job(mm, "multimodal-gen-test-1-gpu-amd (rocm720, 3)", any_partition=True))
        self.assertTrue(af_ci.same_job("x (rocm720, 1)", "x (rocm720, 3)", any_partition=True))
        # Only the last number is a partition; the caller keeps its own parameters.
        self.assertFalse(af_ci.same_job("x (rocm720, 8, 1)", "x (rocm720, 4, 1)", any_partition=True))
        self.assertFalse(af_ci.same_job("call-a (rocm10) / x (rocm10, 1)", "call-a (rocm720) / x (rocm10, 1)",
                                        any_partition=True))

    def test_one_job_on_two_runner_pools(self):
        gpu1 = "stage-b-test-1-gpu-small-amd-mi35x (rocm10, linux-mi35x-gpu-1)"
        self.assertTrue(af_ci.same_job(gpu1, gpu1.replace("linux-mi35x-gpu-1", "linux-sglang-mi35x-spur")))
        self.assertFalse(af_ci.same_job(gpu1, gpu1.replace("rocm10", "rocm720")))
        self.assertFalse(af_ci.same_job(SMALL, SMALL.replace(", 3)", ", 5)")))
        # Another GPU, or another part of a split nightly job, is another job.
        self.assertFalse(af_ci.same_job(SMALL, SMALL.replace("linux-mi300-", "linux-mi325-")))
        part1 = "nightly-test-1-gpu-unit (rocm720, linux-mi300-1gpu-sglang) part 1"
        self.assertFalse(af_ci.same_job(part1, part1.replace("part 1", "part 2")))
        # Another GPU count, when both labels name one; a label with no GPU in it must match exactly.
        self.assertFalse(af_ci.same_job(gpu1, gpu1.replace("gpu-1", "gpu-8")))
        self.assertTrue(af_ci.same_job(gpu1, gpu1.replace("linux-mi35x-gpu-1", "linux-sglang-mi35x-di")))
        self.assertFalse(af_ci.same_job("x (rocm10, linux-cpu-a)", "x (rocm10, linux-cpu-b)"))

    def test_pr_test_stage(self):
        r, _ = autofix.recipe_for("pr-test-amd.yml", SMALL, self.yaml)
        self.assertEqual(af_ci.dispatch_inputs([r]), {
            "rocm_version": "rocm10", "runner_arch": "mi300", "continue_on_error": "true",
            "target_stage": "stage-b-test-1-gpu-small-amd"})

    def test_stages_of_one_rocm_share_one_dispatch(self):
        a, _ = autofix.recipe_for("pr-test-amd.yml", SMALL, self.yaml)
        b, _ = autofix.recipe_for("pr-test-amd.yml", "stage-c-test-large-8-gpu-amd-mi35x (rocm10, linux-mi35x-gpu-8, 1)", self.yaml)
        # mi35x runners take no runner_arch, so it is a separate dispatch from the mi300 one.
        self.assertNotEqual(a.group, b.group)
        self.assertEqual(af_ci.dispatch_inputs([a, a])["target_stage"], "stage-b-test-1-gpu-small-amd")

    def test_extra_suite_goes_to_its_own_workflow(self):
        r, _ = autofix.recipe_for("pr-test-amd.yml", "call-pr-test-amd-extra (rocm10) / extra-a-test-1-gpu-large-amd "
                                  "(rocm10, linux-mi300-1gpu-sglang, 0)", self.yaml)
        self.assertEqual(r.workflow, "pr-test-amd-extra.yml")
        self.assertEqual(af_ci.dispatch_inputs([r])["rocm_version"], "rocm10")

    def test_nightly_and_disagg(self):
        r, _ = autofix.recipe_for("nightly-test-amd.yml", "nightly-accuracy-2-gpu-vlm (rocm10, linux-mi300-2gpu-sglang)",
                                  self.yaml)
        self.assertEqual(af_ci.dispatch_inputs([r]), {"rocm_version": "rocm10", "continue_on_error": "true",
                                                         "job_filter": "nightly-accuracy-2-gpu-vlm"})
        r, why = autofix.recipe_for("nightly-test-amd.yml", "nightly-accuracy-2-gpu-vlm (rocm724, linux-mi300-2gpu-sglang)",
                                    self.yaml)
        self.assertIsNone(r)
        self.assertEqual(why, "rocm724 is not fixed (only rocm10)")
        # The version only on the caller says nothing about the job: not re-run.
        r, why = autofix.recipe_for("pr-test-amd.yml", "call-pr-test-amd-extra (rocm720) / extra-a-test-1-gpu-large-amd "
                                    "(linux-mi300-1gpu-sglang, 1)", self.yaml)
        self.assertIsNone(r)
        self.assertIn("no ROCm version", why)
        r, _ = autofix.recipe_for("nightly-amd-mi355x-disagg.yml",
                                  "nightly-mi355x-2n (glm52-fp4-1k1k-1p1d, glm52-fp4-mi355x-sglang, amd/GLM)", self.yaml)
        self.assertEqual(af_ci.dispatch_inputs([r]), {"configs": "glm52-fp4-1k1k-1p1d"})

    def test_no_recipe(self):
        for wf, name in (("nightly-test-amd-miles-rocm10.yml", "test-miles-mi35x (x)"),
                         ("release-docker-amd-rocm10.yml", "publish-gfx1250-rocm101"),
                         ("pr-test-amd.yml", "stage-z-gone (rocm10, linux-mi300-1gpu-sglang)"),
                         ("nightly-test-amd.yml", "nightly-8-gpu-grok2 (rocm10, linux-mi300-8gpu-sglang)")):
            r, why = autofix.recipe_for(wf, name, self.yaml)
            self.assertIsNone(r, name)
            self.assertTrue(why, name)


class InfraTest(unittest.TestCase):
    def test_infrastructure_errors(self):
        for err, kind in (
            ("The self-hosted runner lost communication with the server", "runner lost"),
            ("OSError: [Errno 28] No space left on device", "disk full"),
            ("RuntimeError: hipErrorNoDevice", "GPU unavailable or broken"),
            ("401 Client Error: Unauthorized for url: https://huggingface.co/api/models/x", "Hugging Face download"),
            ("requests.exceptions.ReadTimeout: HTTPSConnectionPool(host='huggingface.co', port=443)", "network"),
            ("docker: Error response from daemon: manifest unknown", "image pull or build"),
            # R422 and R425 (Nov 10): the analysis's error cell, as written.
            ("`Exception: Server process exited with code -9`. The server-side cause was `RuntimeError: The memory "
             "capacity is unbalanced. Some GPUs may be occupied by other processes. pre_model_load_memory=5.27`",
             "GPU memory taken before the job"),
            # R207 (Nov 10): ffprobe in the rocm724 image loads torch's libtinfo.
            ("ffprobe: symbol lookup error: /lib/x86_64-linux-gnu/libncursesw.so.6: undefined symbol: _nc_safe_fopen",
             "image library conflict"),
            ("ImportError: /lib/x86_64-linux-gnu/libstdc++.so.6: version `GLIBCXX_3.4.32' not found",
             "image library conflict"),
            # The same as an analysis retypes it.
            ("ImportError: libstdc++.so.6: version 'GLIBCXX_3.4.32' not found", "image library conflict"),
        ):
            self.assertEqual(af_ci.classify_infra([err]), kind, err)

    def test_code_errors_are_not_infrastructure(self):
        for err in ("AttributeError: 'types.SimpleNamespace' object has no attribute 'layer_router'",
                    "Memory access fault by GPU node-2 on address 0x7f",
                    "AssertionError: 0.61 not greater than 0.65",
                    # The test's own server died: a bug, not the network.
                    "requests.exceptions.ConnectionError: [Errno 111] Connection refused",
                    "requests.exceptions.ReadTimeout: HTTPConnectionPool(host='127.0.0.1', port=30000)",
                    # sglang's own symbols missing from a kernel build is code, not the image.
                    "ImportError: sgl_kernel/common_ops.so: undefined symbol: _ZN3c104cuda9SetDeviceEi",
                    "torch.OutOfMemoryError: HIP out of memory. Tried to allocate 2.00 GiB"):
            self.assertIsNone(af_ci.classify_infra([err]), err)

    def test_performance(self):
        self.assertTrue(af_ci.is_perf(["nightly-perf-2-gpu-text (rocm10)"], []))
        self.assertTrue(af_ci.is_perf(["x"], ["AssertionError: output throughput 812 tok/s < 900"]))
        self.assertFalse(af_ci.is_perf([SMALL], ["AttributeError: x"]))
        self.assertFalse(af_ci.is_perf(["jit-kernel-benchmark-test-amd (rocm10)"], ["ImportError: x"]))


class LogParsingTest(unittest.TestCase):
    def test_failed_function(self):
        o = af_ci.test_outcome(FAILED_LOG, TEST_FILE, TEST_FUNC)
        self.assertEqual((o.status, o.retried), ("failed", False))

    def test_a_failed_subtest_fails_the_test(self):
        # R646 (Dec 6, job 145947139819): pytest prints each failed subtest, then PASSED for the test.
        t = "sglang/multimodal_gen/test/unit/test_host_sync.py::TestHeliosHostSync::test_unipc_never_reads"
        log = f"{t} SUBFAILED(dtype=torch.float32)\n{t} SUBFAILED(dtype=torch.bfloat16)\n{t} PASSED\n"
        o = af_ci.test_outcome(log, "python/sglang/multimodal_gen/test/unit/test_host_sync.py",
                               "TestHeliosHostSync.test_unipc_never_reads")
        self.assertEqual(o.status, "failed")
        summary = f"SUBFAILED(dtype=torch.float32) {t} - AssertionError\n"
        self.assertEqual(af_ci.test_outcome(summary, "test_host_sync.py", "test_unipc_never_reads").status, "failed")
        for lines in (f"{t} SUBFAILED(size=(70, 90))\n{t} PASSED", f"{t} SUBFAILED[single_blocks.0 x]\n{t} PASSED",
                      f"SUBFAILED[my msg] (a=1) {t} - AssertionError",
                      f"{t} WARNING something logged\nSUBFAILED(a=1)\n{t} PASSED"):
            self.assertEqual(af_ci.test_outcome(lines, "test_host_sync.py", "test_unipc_never_reads").status, "failed", lines)
        self.assertEqual(af_ci.test_outcome(f"{t} SUBFAILED(a=1)\n{t} PASSED", "test_host_sync.py", "test_other").status,
                         "unknown")
        passed = f"{t} SUBPASSED(dtype=torch.float32)\n{t} PASSED\n"
        self.assertEqual(af_ci.test_outcome(passed, "test_host_sync.py", "test_unipc_never_reads").status, "passed")

    def test_passed_file_with_no_named_function(self):
        o = af_ci.test_outcome(PASSED_LOG, TEST_FILE, TEST_FUNC)
        self.assertEqual((o.status, o.retried), ("passed", False))

    def test_retry_is_seen(self):
        log = ci_log("OK", "", retried=True)
        o = af_ci.test_outcome(log, TEST_FILE, TEST_FUNC)
        self.assertEqual((o.status, o.retried), ("passed", True))

    def test_skips_make_a_silent_pass_unknown(self):
        o = af_ci.test_outcome(ci_log("OK (skipped=1)", ""), TEST_FILE, TEST_FUNC)
        self.assertEqual(o.status, "unknown")

    def test_verbose_unittest_and_skips(self):
        line = "test_first_chunk_reads_fp8_pool (__main__.TestMiniMaxHD128AsmPrefill.test_first_chunk_reads_fp8_pool) ... skipped 'no kernel'"
        self.assertEqual(af_ci.test_outcome(ci_log("OK (skipped=1)", line), TEST_FILE, TEST_FUNC).status, "skipped")
        line = "test_first_chunk_reads_fp8_pool (__main__.TestMiniMaxHD128AsmPrefill.test_first_chunk_reads_fp8_pool) ... ok"
        self.assertEqual(af_ci.test_outcome(ci_log("OK", line), TEST_FILE, TEST_FUNC).status, "passed")

    def test_set_up_class(self):
        log = ci_log("FAILED (errors=1)", "ERROR: setUpClass (__main__.TestTorchCompile)")
        self.assertEqual(af_ci.test_outcome(log, TEST_FILE, "TestTorchCompile.setUpClass").status, "failed")
        self.assertEqual(af_ci.test_outcome(PASSED_LOG, TEST_FILE, "setUpClass").status, "passed")

    def test_a_pytest_line_of_another_file_does_not_count(self):
        # Read whole (no run_suite markers): only the line of the file asked for counts.
        log = "\n".join(["sglang/multimodal_gen/test/unit/test_other.py::test_x FAILED",
                         "sglang/multimodal_gen/test/unit/test_nomas.py::test_x PASSED"])
        f = "python/sglang/multimodal_gen/test/unit/test_nomas.py"
        self.assertEqual(af_ci.test_outcome(log, f, "test_x").status, "passed")
        # A pytest log that lists other files but not this one did not run it.
        self.assertEqual(af_ci.test_outcome(log, "python/sglang/x/test_absent.py", "test_x").status, "not-run")

    def test_pytest_status_on_a_later_line(self):
        log = "\n".join([
            "sglang/multimodal_gen/test/server/test_server_2_gpu.py::TestDiffusionServerTwoGpu::test_diffusion_generation[wan2_1_lora] ",
            "[server-test] FAILED during server startup: wan2_1_lora",
            "FAILED",
            "sglang/multimodal_gen/test/server/test_server_2_gpu.py::TestDiffusionServerTwoGpu::test_diffusion_generation[qwen] ",
            "PASSED",
        ])
        f = "python/sglang/multimodal_gen/test/server/test_server_2_gpu.py"
        self.assertEqual(af_ci.test_outcome(log, f, "test_diffusion_generation[wan2_1_lora]").status, "failed")
        self.assertEqual(af_ci.test_outcome(log, f, "TestDiffusionServerTwoGpu::test_diffusion_generation[qwen]").status,
                         "passed")

    def test_file_that_did_not_run(self):
        self.assertEqual(af_ci.test_outcome(FAILED_LOG, "test/registered/x/test_absent.py", "test_a").status, "not-run")

    def test_unrelated_failures(self):
        log = FAILED_LOG + "\n2026-11-07T01:00:00Z ✗ FAILED: /sglang-checkout/test/registered/b/test_b.py returned exit code 1"
        self.assertEqual(af_ci.unrelated_failures(log, [(TEST_FILE, TEST_FUNC)]), ["test/registered/b/test_b.py"])


class HistoryTest(unittest.TestCase):
    def test_fails_for_sure_needs_two_failed_runs_in_a_row(self):
        self.assertTrue(af_ci.fails_for_sure(["failed", "failed", "passed"]))
        self.assertFalse(af_ci.fails_for_sure(["failed", "passed", "failed"]))
        self.assertFalse(af_ci.fails_for_sure(["failed"]))
        self.assertFalse(af_ci.fails_for_sure(["passed", "failed", "failed"]))

    def test_run_history_merges_jobs_by_run(self):
        def run(i, hour):
            return {"run_id": i, "at": f"2026-11-11T{hour:02d}:00:00Z"}
        rocm10 = [("failed", run(2, 13)), ("passed", run(1, 1))]
        rocm720 = [("failed", run(3, 19)), ("failed", run(2, 13))]
        self.assertEqual([(s, r["run_id"]) for s, r in af_ci.run_history([rocm10, rocm720])],
                         [("failed", 3), ("failed", 2), ("passed", 1)])
        # Run 2's jobs disagree: it is not a failure.
        mixed = [("passed", run(2, 13))]
        self.assertEqual([s for s, _ in af_ci.run_history([rocm720, mixed])], ["failed", "passed"])

    def test_failure_window(self):
        runs = [("failed", {"date": "11-09"}), ("failed", {"date": "11-08"}), ("passed", {"date": "11-07"})]
        ff, lp, n = af_ci.failure_window(runs)
        self.assertEqual((ff["date"], lp["date"], n), ("11-08", "11-07", 2))


def plan(pid: str, jobs: int, since: str) -> dict:
    return {"id": pid, "name": f"problem {pid}", "failed_jobs": jobs, "failing_since": since}


class HourlyCapTest(unittest.TestCase):
    def state(self):
        return autofix.new_day_state({}, "2026-11-09", NOW)

    def test_one_failure_under_several_ids_is_tried_once(self):
        # Dec 4: R620, R621 and R622 were one failure; each got an attempt and a GPU run.
        def plan(pid, jobs, tests):
            return {"id": pid, "name": f"name of {pid}", "failed_jobs": jobs, "tests": tests}
        t1, t2 = ["test/a.py", "test_x"], ["test/b.py", "test_y"]
        state = autofix.new_day_state({}, "2026-12-07", NOW)
        state["problems"]["R621"] = {"status": "opened", "name": "stub lacks boundary_red", "attempts": 1,
                                     "plan": plan("R621", 5, [t1])}
        autofix._slim(state["problems"]["R621"])  # as a finished problem is kept
        self.assertNotIn("plan", state["problems"]["R621"])
        state["problems"]["R9"] = {"skip": "not failing for sure", "plan": plan("R9", 1, [t2])}
        kept = autofix.drop_same_tests(state, [plan("R620", 3, [t1]), plan("R1", 1, [t2]), plan("R2", 4, [t2, t1[:1] + ["z"]])],
                                       NOW)
        # R620 has R621's test; R1 has the test of R2, which failed more jobs; a skipped problem holds nothing.
        self.assertEqual([p["id"] for p in kept], ["R2"])
        self.assertIn("stub lacks boundary_red", state["problems"]["R620"]["skip"])
        self.assertIn("name of R2", state["problems"]["R1"]["skip"])
        # A problem's own earlier attempt does not hold its tests against it.
        self.assertEqual(len(autofix.drop_same_tests(state, [plan("R621", 5, [t1])], NOW)), 1)

    def test_five_problems_cap_three(self):
        state = self.state()
        eligible = [plan("R1", 1, "2026-11-01"), plan("R2", 5, "2026-11-05"), plan("R3", 3, "2026-11-02"),
                    plan("R4", 3, "2026-11-01"), plan("R5", 2, "2026-11-03")]
        start, waiting = autofix.plan_hour(state, eligible, NOW, 3)
        # Most failed jobs first; on a tie, the one failing longest.
        self.assertEqual([p["id"] for p in start], ["R2", "R4", "R3"])
        self.assertEqual([q["id"] for q in waiting], ["R5", "R1"])
        self.assertEqual([q["id"] for q in state["queue"]], ["R5", "R1"])

        # Next tick, 20 minutes later: the hour is used up; nobody is notified twice.
        later = NOW + timedelta(minutes=20)
        start, waiting = autofix.plan_hour(state, [plan("R5", 2, "2026-11-03"), plan("R1", 1, "2026-11-01")], later, 3)
        self.assertEqual((start, waiting), ([], []))
        self.assertEqual(len(state["notices"]), 1)

        # An hour on, R1 has a fix PR (so it is no longer eligible): it leaves the queue.
        hour_on = NOW + timedelta(minutes=65)
        start, waiting = autofix.plan_hour(state, [plan("R5", 2, "2026-11-03")], hour_on, 3)
        self.assertEqual([p["id"] for p in start], ["R5"])
        self.assertEqual(state["queue"], [])

    def test_notice_mentions_only_the_owner(self):
        state = self.state()
        _, waiting = autofix.plan_hour(state, [plan(f"R{i}", 1, "2026-11-01") for i in range(4)], NOW, 3)
        body = autofix.render_queue_notice(waiting, 3, NOW, "https://github.com/o/r/issues/1")
        self.assertIn("@bingxche ", body)
        self.assertEqual(body.count("@"), 1)
        self.assertIn("AUTOFIX_MAX_PER_HOUR", body)

    def test_state_round_trips_through_the_comment(self):
        state = self.state()
        autofix.plan_hour(state, [plan("R1", 2, "2026-11-01")], NOW, 3)
        state["problems"]["R1"] = {"name": "a --> b <!-- c", "status": "dispatched", "attempts": 1,
                                   "updated": NOW.isoformat()}
        body = autofix.render_log_comment(state, "live", 3, NOW)
        self.assertEqual(af_state.load_state(body), state)

    def test_the_state_write_is_retried_on_transient_errors(self):
        state = self.state()

        def http(code: int, text: str = "", **headers) -> requests.HTTPError:
            resp = requests.Response()
            resp.status_code, resp._content, resp.headers = code, text.encode(), requests.structures.CaseInsensitiveDict(headers)
            return requests.HTTPError(response=resp)

        # A 502; rate limits waited out as GitHub asks: a secondary one a minute, Retry-After, a spent
        # primary one until it resets.
        refusals = [http(502), http(403, "You have exceeded a secondary rate limit"), http(429, **{"Retry-After": "600"})]
        with mock.patch.object(autofix, "update_comment", side_effect=[*refusals, {"id": 1}]) as update, \
                mock.patch.object(autofix.time, "sleep") as sleep:
            self.assertEqual(autofix.write_log("t", "o/r", 1, {"id": 1}, state, "live", 3, NOW), {"id": 1})
        self.assertEqual(update.call_count, 4)
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [5, 60, 600])
        spent = http(403, "API rate limit exceeded", **{"x-ratelimit-remaining": "0", "x-ratelimit-reset": "2000"})
        with mock.patch.object(autofix, "update_comment", side_effect=[spent, {"id": 1}]), \
                mock.patch.object(autofix.time, "time", return_value=1000), \
                mock.patch.object(autofix.time, "sleep") as sleep:
            autofix.write_log("t", "o/r", 1, {"id": 1}, state, "live", 3, NOW)
        self.assertEqual(sleep.call_args.args[0], 1001)
        # A body GitHub refuses (422), or a token without access (403), is not sent again.
        for refusal in (http(422), http(403, "Resource not accessible by personal access token")):
            with mock.patch.object(autofix, "update_comment", side_effect=refusal) as update, \
                    mock.patch.object(autofix.time, "sleep"), self.assertRaises(requests.HTTPError):
                autofix.write_log("t", "o/r", 1, {"id": 1}, state, "live", 3, NOW)
            self.assertEqual(update.call_count, 1)
        # The day's first post timed out but landed: it is looked for until found, and updated, not
        # posted twice, even when the first look fails.
        with mock.patch.object(autofix, "post_comment", side_effect=requests.Timeout("read")) as post, \
                mock.patch.object(autofix, "find_log_comment", side_effect=[requests.ConnectionError("x"), {"id": 7}]), \
                mock.patch.object(autofix, "update_comment", return_value={"id": 7}) as update, \
                mock.patch.object(autofix.time, "sleep"):
            autofix.write_log("t", "o/r", 1, None, state, "live", 3, NOW)
        self.assertEqual((post.call_count, update.call_args.args[2]), (1, 7))

    def test_the_table_lists_only_problems_autofix_worked_on(self):
        state = self.state()
        state["problems"]["R1"] = {"name": "skipped one", "attempts": 0, "skip": "flaky", "updated": NOW.isoformat()}
        state["problems"]["R2"] = {"name": "tried one", "attempts": 1, "status": "gave-up", "reason": "no fix",
                                   "updated": NOW.isoformat()}
        table = autofix.render_log_comment(state, "live", 3, NOW).split("<!-- ci-autofix-state")[0]
        self.assertIn("tried one", table)
        self.assertNotIn("skipped one", table)

    def test_comment_stays_under_githubs_limit(self):
        state = self.state()
        for i in range(8):
            state["problems"][f"R{i}"] = {"name": "x", "status": "retry", "attempts": 1, "updated": NOW.isoformat(),
                                          "previous": "log line\n" * 20_000,
                                          "attempt": {"diff": "+x\n" * 20_000}}
        for _ in range(150):
            autofix.add_event(state, NOW, "R1", "not fixed", "y" * 300)
        body = autofix.render_log_comment(state, "live", 3, NOW)
        self.assertLess(len(body), 65_536)
        self.assertEqual(set(af_state.load_state(body)["problems"]), {f"R{i}" for i in range(8)})

    def test_a_long_state_is_packed_not_cut(self):
        """Over the limit the state is packed first, which loses nothing: no problem, reason or event goes."""
        state = self.state()
        state["problems"] = {f"G{i}": {"name": f"problem {i}", "status": "gave-up", "attempts": 2,
                                       "updated": (NOW - timedelta(days=1 + i % 20)).isoformat(),
                                       "reason": f"#{i} came first; " + "why " * 250}
                             for i in range(60)}
        state["problems"]["G0"]["updated"] = NOW.isoformat()  # given up today: a row of the table
        state["problems"]["R1"] = {"name": "in work", "status": "dispatched", "attempts": 1, "updated": NOW.isoformat(),
                                   "attempt": {"branch": "b", "diff": "+x\n" * 500}}
        for i in range(40):
            autofix.add_event(state, NOW, "R1", f"event {i}", "detail " * 20)
        whole = json.loads(json.dumps(state))
        body = autofix.render_log_comment(state, "live", 3, NOW)
        self.assertGreater(len(json.dumps(whole)), af_state.MAX_COMMENT_CHARS)
        self.assertLessEqual(len(body), af_state.MAX_COMMENT_CHARS)
        self.assertIn(af_state.STATE_PREFIX + af_state.PACKED, body)
        self.assertEqual(af_state.load_state(body), whole)
        log_part = body.split(af_state.STATE_PREFIX)[0]
        self.assertIn("event 39", log_part)  # the log is kept too, its table cells short
        self.assertIn("#0 came first; why", log_part)
        self.assertLess(max(len(row) for row in log_part.splitlines() if row.startswith("| <!--")), 500)
        # A state that fits stays readable JSON; a broken packed one is not trusted.
        self.assertNotIn(af_state.PACKED, autofix.render_log_comment(self.state(), "live", 3, NOW))
        self.assertEqual(af_state.load_state(f"{af_state.STATE_PREFIX}{af_state.PACKED}AAAA -->"), {})

    def test_a_packed_state_stays_packed_while_the_log_shrinks(self):
        state = self.state()
        state["problems"] = {f"G{i}": {"name": f"problem {i}", "status": "gave-up", "attempts": 2,
                                       "updated": (NOW - timedelta(days=1)).isoformat(), "reason": f"#{i} " + "why " * 250}
                             for i in range(60)}
        state["problems"]["R1"] = {"name": "in work", "status": "dispatched", "attempts": 1, "updated": NOW.isoformat(),
                                   "plan": {"tests": [["test/a.py", "t"]], "other_jobs": [{"job_id": i} for i in range(300)]}}
        for i in range(150):
            autofix.add_event(state, NOW, "R1", f"event {i}", f"{i} " * 100)
        packed = len(af_state._render_log_comment(json.loads(json.dumps(state)), "live", 3, NOW, packed=True))
        with mock.patch.object(af_state, "MAX_COMMENT_CHARS", packed - 5_000):
            body = autofix.render_log_comment(state, "live", 3, NOW)
        self.assertLessEqual(len(body), packed - 5_000)
        self.assertIn(af_state.STATE_PREFIX + af_state.PACKED, body)
        self.assertTrue(af_state.load_state(body)["events"])
        # Far over: the in-work plan loses only its other jobs, the fix agent's context of the attempt.
        with mock.patch.object(af_state, "MAX_COMMENT_CHARS", 2_500):
            kept = af_state.load_state(autofix.render_log_comment(state, "live", 3, NOW))["problems"]["R1"]
        self.assertEqual(kept["plan"], {"tests": [["test/a.py", "t"]]})

    def test_a_dispatched_fix_keeps_its_diff(self):
        """Its PR is checked against the diff: only the notes and diffs of other problems shrink."""
        state = self.state()
        state["problems"] = {pid: {"name": pid, "status": status, "attempts": 1, "updated": NOW.isoformat(),
                                   "previous": "notes", "attempt": {"diff": "".join(f"+{i} {status}\n" for i in range(800))}}
                             for pid, status in (("R1", "dispatched"), ("R2", "retry"))}
        whole = json.loads(json.dumps(state))
        with mock.patch.object(af_state, "MAX_COMMENT_CHARS", 3_000):
            kept = af_state.load_state(autofix.render_log_comment(state, "live", 3, NOW))["problems"]
        self.assertEqual(kept["R1"]["attempt"]["diff"], whole["problems"]["R1"]["attempt"]["diff"][-af_state.MAX_STATE_DIFF:])
        self.assertEqual(len(kept["R2"]["attempt"]["diff"]), 1_000)
        self.assertNotIn("previous", kept["R2"])

    def test_a_failed_queue_notice_still_writes_the_state(self):
        posted = []

        def post(token, repo, num, body):
            if af_state.QUEUE_NOTICE_MARKER in body:
                raise requests.ConnectionError("reset")
            posted.append(body)
            return {"id": 1}

        state = self.state()
        _, state["pending_notices"] = autofix.plan_hour(state, [plan(f"R{i}", 1, "2026-11-01") for i in range(4)], NOW, 3)
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.multiple(autofix, find_log_comment=mock.Mock(return_value=None), ensure_sglang_repo=mock.Mock(),
                                    pr_template=mock.Mock(return_value=TEMPLATE), post_comment=post,
                                    get_issue_comments=mock.Mock(return_value=[]),
                                    update_open_prs=mock.Mock(return_value=None)):
            autofix.save_handoff(Path(tmp), 5, state)
            autofix.publish_phase("t", "o/r", "live", 3, mock.Mock(), Path(tmp), NOW)
        self.assertEqual(len(posted), 1)
        self.assertIn(af_state.LOG_MARKER, posted[0])
        # Not recorded as sent: the next tick sends it.
        written = af_state.load_state(posted[0])
        self.assertEqual((written["notified"], written["notices"]), ([], []))

    def test_skipped_problems_are_forgotten_after_two_days(self):
        old = {"problems": {"R1": {"name": "a", "attempts": 0, "skip": "flaky",
                                   "updated": (NOW - timedelta(days=3)).isoformat()},
                            "R2": {"name": "b", "attempts": 1, "status": "gave-up",
                                   "updated": (NOW - timedelta(days=3)).isoformat()}}}
        self.assertEqual(set(autofix.new_day_state(old, "2026-11-09", NOW)["problems"]), {"R2"})

    def test_model_unavailable_gives_up_after_three_hours(self):
        state = self.state()
        p = {"id": "R1", "name": "x"}
        for _ in range(3):
            autofix.record_attempt(state, "R1", p, 1, autofix.AttemptResult("model-unavailable", "404"), NOW)
        self.assertEqual(state["problems"]["R1"]["status"], "gave-up")
        self.assertEqual(state["problems"]["R1"]["attempts"], 0)

    def test_the_audit_counts_the_ledgers_failed_scheduled_jobs(self):
        import autofix_audit
        mono = "sgl-project/sgl-amd-mono/pr-test-amd.yml"
        day = {"1": {"workflow": "pr-test-amd.yml", "name": "stage-a (0)", "event": "schedule", "pr": 0},
               "2": {"workflow": "pr-test-amd.yml", "name": "stage-b (1)", "event": "schedule", "pr": 5},
               "3": {"workflow": "other.yml", "name": "x", "event": "schedule"},
               "4": {"workflow": "pr-test-amd.yml", "name": "stage-c (0)", "event": "workflow_dispatch"},
               "5": {"workflow": mono, "name": "m", "event": "pull_request_target", "pr": 9},  # a per-PR workflow's
               "6": {"workflow": "amd-aiter-scout.yml", "name": "s", "event": "workflow_dispatch", "pr": 0}}  # any event
        store = mock.Mock()
        store.get.side_effect = lambda path: (day, "v") if path == f"jobs/{NOW:%Y-%m-%d}.json" else (None, None)
        self.assertEqual(autofix_audit.recipe_jobs("t", "b/r", 2, NOW, store),
                         [("pr-test-amd.yml", "stage-a (0)"), (mono, "m"), ("amd-aiter-scout.yml", "s")])
        self.assertEqual([c.args[0] for c in store.get.call_args_list],
                         [f"jobs/{NOW - timedelta(days=d):%Y-%m-%d}.json" for d in range(2)])

    def test_audit_finds_an_hour_over_the_cap(self):
        import autofix_audit
        entered = [{"id": f"R{i}", "at": (NOW + timedelta(minutes=10 * i)).isoformat()} for i in range(4)]
        self.assertTrue(autofix_audit.hourly_violations(entered, 3))
        self.assertFalse(autofix_audit.hourly_violations(entered[:3], 3))


class PatchGateTest(unittest.TestCase):
    ROOT_CAUSE = {"fix_kind": "root-cause"}

    def diff(self, path: str, removed: list[str], added: list[str]) -> str:
        return "\n".join([f"diff --git a/{path} b/{path}", f"--- a/{path}", f"+++ b/{path}", "@@ -1 +1 @@"]
                         + [f"-{r}" for r in removed] + [f"+{a}" for a in added]) + "\n"

    def test_root_cause_fix_passes(self):
        d = self.diff("sgl-kernel/csrc/topk.cuh", ["  mask = 0xffffffff;"], ["  mask = warp::kFullMask;"])
        self.assertEqual(af_pr.gate_patch(d, self.ROOT_CAUSE), [])
        self.assertEqual(af_pr.workaround_signals(d), [])

    def test_workarounds_are_recognized(self):
        cases = [
            self.diff("test/registered/a/test_x.py", [], ["@unittest.skipIf(not has_kernel(), 'AITER lacks it')"]),
            self.diff("test/registered/a/test_x.py", [], ["    if is_hip():", "        return"]),
            self.diff("test/registered/a/test_x.py", ["        self.assertGreater(acc, 0.65)"],
                      ["        self.assertGreater(acc, 0.60)"]),
            self.diff("test/registered/a/test_x.py", ['register_amd_ci(est_time=60, suite="stage-b-test-1-gpu-small-amd")'],
                      ['register_amd_ci(est_time=60, suite="nightly-amd")']),
            self.diff("python/sglang/test/x.py", [], ["pytest.mark.xfail(reason='x')"]),
        ]
        # The bot opens no workaround PRs (repo owner, 2026-12-16): labelled or not, each is rejected.
        for d in cases:
            self.assertTrue(af_pr.workaround_signals(d), d)
            self.assertTrue(af_pr.gate_patch(d, self.ROOT_CAUSE), d)
            self.assertIn("does not open", af_pr.gate_patch(d, {"fix_kind": "workaround"})[0], d)
        fine = self.diff("sgl-kernel/csrc/topk.cuh", ["  mask = 0xffffffff;"], ["  mask = warp::kFullMask;"])
        self.assertTrue(af_pr.gate_patch(fine, {"fix_kind": "workaround"}))

    def test_r708s_cuda_only_case_and_what_is_not_a_workaround(self):
        # #58122 kept a subtest only where `current_platform.is_cuda_static()`, labelled root-cause.
        r708 = self.diff("python/sglang/multimodal_gen/test/unit/test_server_args.py",
                         ["            (VDNH3PipelineConfig(), {}, None),"],
                         ["        if current_platform.is_cuda_static():",
                          "            cases.append((VDNH3PipelineConfig(), {}, None))"])
        self.assertTrue(af_pr.gate_patch(r708, self.ROOT_CAUSE))
        # Not workarounds: mocking the platform lookup, lines only re-indented under a mock, a number that
        # is not a threshold (a fixture's head count, a module path).
        for d in (self.diff("test/registered/a/test_x.py", [], ['    with patch("pkg._is_hip", False):']),
                  self.diff("test/registered/a/test_x.py", ["    @unittest.skipIf(no_gpu, 'cpu')"],
                            ["        @unittest.skipIf(no_gpu, 'cpu')"]),
                  self.diff("test/registered/a/test_x.py", ["    cfg = Cfg(num_attention_heads=32)"],
                            ["    cfg = Cfg(num_attention_heads=64)"]),
                  self.diff("test/registered/a/test_x.py", ["from pkg.v1 import Config"], ["from pkg.v2 import Config"])):
            self.assertEqual(af_pr.workaround_signals(d), [], d)
        for d in (self.diff("test/registered/a/test_x.py", ["        self.assertLess(err, 0.05)"],
                            ["        self.assertLess(err, 0.10)"]),
                  self.diff("test/registered/a/test_x.py", ["ACC_THRESHOLD = 0.90"], ["ACC_THRESHOLD = 0.70"]),
                  self.diff("test/registered/a/test_x.py", ["            0.90,"], ["            0.70,"]),
                  self.diff("test/registered/a/test_x.py", ["    @unittest.skipIf(no_gpu, 'cpu')"],
                            ["    @unittest.skipIf(no_gpu, 'cpu')", "    @unittest.skipIf(no_gpu, 'cpu')"]),
                  self.diff("test/registered/a/test_x.py", [], ["    if _is_cuda:"]),
                  self.diff("test/registered/a/test_x.py", [], ["    if is_hip():  # a mock would not work here"])):
            self.assertTrue(af_pr.workaround_signals(d), d)
        for d in (self.diff("test/registered/a/test_x.py", ["    n = 1 << 4"], ["    n = 1 << 5"]),
                  self.diff("test/registered/a/test_x.py", [], ["    with patch(", '        "pkg._is_hip", False']),
                  self.diff("test/registered/a/test_x.py", ["    assert shape[0] == 32", "    assert shape[1] == 64"],
                            ["        assert shape[0] == 32", "        assert shape[1] == 64"])):
            self.assertEqual(af_pr.workaround_signals(d), [], d)

    def test_forbidden_paths(self):
        for path in ("docker/rocm.Dockerfile", "python/pyproject_rocm.toml", "pyproject.toml", ".github/CODEOWNERS"):
            d = self.diff(path, ["a"], ["b"])
            self.assertTrue(any("may not change" in p for p in af_pr.gate_patch(d, self.ROOT_CAUSE)), path)

    def test_cache_files_are_rejected(self):
        d = self.diff("test/registered/a/__pycache__/test_x.cpython-312.pyc", [], ["x"])
        self.assertTrue(any("cache" in p for p in af_pr.gate_patch(d, self.ROOT_CAUSE)))

    def test_removed_comment_mentioning_nightly_is_not_a_moved_test(self):
        d = self.diff("test/registered/a/test_x.py", ["# flaky on nightly too"], ["# fails on nightly too"])
        self.assertEqual(af_pr.workaround_signals(d), [])

    def test_empty_patch(self):
        self.assertEqual(af_pr.gate_patch("", self.ROOT_CAUSE), ["the agent changed nothing"])


def fix_report(kind: str = "root-cause", **pr) -> dict:
    base = {
        "scope": "attention", "title": "Use the platform warp mask in topk",
        "motivation": "Top-k returns garbage on AMD because a 32-bit mask was hard-coded. "
                      "`[HIGH]` [#48700](https://github.com/sgl-project/sglang/pull/48700) added it. "
                      "This would be wrong if the test also fails with the mask restored.",
        "modifications": "Use `warp::kFullMask`, which is 64 bits on AMD.",
        "workaround": "", "accuracy": "Not affected: no kernel output changes on CUDA.",
        "speed": "Not affected: same instructions.",
    }
    base.update(pr)
    return {"root_cause": "#48700 hard-coded a 32-bit mask", "confidence": "HIGH", "fix_kind": kind,
            "why_minimal": "2 lines at the cause", "tests": [f"{TEST_FILE}::{TEST_FUNC}"],
            "cuda_impact": "none: kFullMask is 0xffffffff on CUDA", "pr": base}


class PrTextTest(unittest.TestCase):
    def test_titles_pass_the_sglang_title_check(self):
        fix = fix_report()
        self.assertEqual(af_pr.build_title(fix, ["sgl-kernel/csrc/topk.cuh"]),
                         "[Fix] [AMD] attention: Use the platform warp mask in topk")
        self.assertEqual(af_pr.build_title(fix, ["test/registered/a/test_x.py"])[:13], "[Test] [AMD] ")
        self.assertEqual(af_pr.build_title(fix, [".github/workflows/pr-test-amd.yml"])[:11], "[CI] [AMD] ")
        for title in ("[Fix] [AMD] attention: Use the platform warp mask in topk",
                      "[Test] [AMD] multimodal-gen: Isolate the backend lookup in the sizer test",
                      "[CI] [AMD] pr-test-amd: Use the MI35x runner label"):
            self.assertEqual(af_pr.check_title(title, "root-cause"), [], title)

    def test_bad_titles(self):
        self.assertTrue(af_pr.check_title("[Fix] [AMD] [Workaround] attention: x", "root-cause"))
        self.assertTrue(af_pr.check_title("[Fix] [amd] attention: x", "root-cause"))
        self.assertTrue(af_pr.check_title("Fix attention", "root-cause"))

    def test_report_parsing(self):
        text = "Found it.\n\n```json autofix\n" + json.dumps(fix_report()) + "\n```\n"
        self.assertEqual(af_pr.parse_fix_report(text)["fix_kind"], "root-cause")
        # A workaround still parses, so the attempt can tell the agent why it is not opened.
        self.assertEqual(af_pr.parse_fix_report("```json autofix\n" + json.dumps(fix_report("workaround"))
                                                + "\n```\n")["fix_kind"], "workaround")
        with self.assertRaises(ValueError):
            af_pr.parse_fix_report("```json autofix\n" + json.dumps(fix_report("skip")) + "\n```\n")
        self.assertEqual(af_pr.parse_fix_report('```json autofix\n{"status": "no-fix", "reason": "x"}\n```\n')["status"],
                         "no-fix")

    def test_report_with_text_after_its_json(self):
        # R678 (Dec 10): three of four reports ended `…"}}}` for `…"}}`, and json.loads gave up.
        body = json.dumps(fix_report())
        for text in (f"```json autofix\n{body}}}\n```\n", f"```json autofix\n{body}```\n\nDone.",
                     f"Draft:\n```json autofix\n{{\n```\nFinal:\n```json autofix\n  {body}\n```\n"):
            self.assertEqual(af_pr.parse_fix_report(text)["pr"]["scope"], "attention", text[-40:])
        # Fail closed: a cut-off block, one closed by another block's opening, or a broken last
        # verdict after an earlier PASS is no verdict.
        for bad in ('```json autofix-review\n{"verdict": "PASS", "reasons": []}',
                    '```json autofix-review\n{"verdict": "PASS", "reasons": []}\n```python\nx()\n```',
                    '```json autofix-review\n{"verdict": "PASS", "reasons": []}\n```\n'
                    '```json autofix-review\n{"verdict": "FAIL", "reasons": [],}\n```'):
            with self.assertRaises(ValueError, msg=bad):
                af_pr.parse_review(bad)
        review = '```json autofix-review\n{"verdict": "PASS", "reasons": []}}\n```'
        self.assertEqual(af_pr.parse_review(review)["verdict"], "PASS")
        for bad in ("```json autofix\n{\"root_cause\": \n```", "no block", "```json autofix-review\n{}\n```",
                    f"```json autofix\n{body}\n{body}\n```"):
            with self.assertRaises(ValueError):
                af_pr.parse_fix_report(bad)

    def test_pr_text_checks(self):
        self.assertEqual(af_pr.check_pr_text(fix_report()), [])
        self.assertTrue(af_pr.check_pr_text(fix_report(motivation="It broke. [HIGH] #1 did it.")))
        self.assertTrue(af_pr.check_pr_text(fix_report(modifications="word " * 300)))
        self.assertTrue(af_pr.check_pr_text(fix_report(modifications="Fixes R386, cc @someone.")))

    def body(self, kind: str = "root-cause", **plan_extra) -> str:
        fix = fix_report(kind, title="Skip the fp8 prefill test when AITER lacks the kernel",
                         workaround="AITER #900 adds the kernel; remove after the image has it.") \
            if kind == "workaround" else fix_report()
        p = {"id": "R386", "name": "x", "tests": [[TEST_FILE, TEST_FUNC]], "failing_runs": 3,
             "first_fail": {"date": "2026-11-06", "run_url": "https://github.com/sgl-project/sglang/actions/runs/1"},
             "jobs": [{"job_id": 7, "job_name": SMALL, "run_url": "https://github.com/sgl-project/sglang/actions/runs/1",
                       "tests": [[TEST_FILE, TEST_FUNC]]}],
             "recipe": {"workflow": "pr-test-amd.yml", "families": [af_ci.job_family(SMALL)]}, **plan_extra}
        v = {"run_id": 9, "run_url": "https://github.com/sgl-project/sglang/actions/runs/9",
             "results": [{"file": TEST_FILE, "func": TEST_FUNC, "status": "passed",
                          "job_url": "https://github.com/sgl-project/sglang/actions/runs/9/job/10",
                          "before_url": "https://github.com/sgl-project/sglang/actions/runs/1/job/7"}]}
        return autofix.render_pr_body(TEMPLATE, p, fix, v, {"pre_commit": True, "tests_changed": False,
                                                             "review": "PASS"})

    def test_body_keeps_every_template_section_in_order(self):
        body = self.body()
        sections = af_pr.template_sections(body)
        self.assertEqual([s for s in sections if s != "Test plan"], af_pr.template_sections(TEMPLATE))
        self.assertEqual(sections.index("Test plan"), sections.index("Accuracy Tests") - 1)
        self.assertIn("- [x] Format your code", body)
        self.assertIn("- [ ] Add unit tests", body)
        self.assertIn("1. Ping Merge Oncalls", body)
        self.assertIn("<!-- amd-bot-autofix: R386 -->", body)
        self.assertIn("🤖 Generated with [Claude Code](https://claude.com/claude-code)", body)
        self.assertIn("Failing on `main` since [2026-11-06]", body)
        self.assertIn("`stage-b-test-1-gpu-small-amd (rocm10, 3)`", body)
        self.assertNotIn("R386", body.split("<!-- amd-bot-autofix")[0])

    def test_body_links_a_stalled_fix_pr(self):
        motivation = self.body(stalled_fix_prs=[48701]).split("## Modifications")[0]
        self.assertIn("The CI report lists #48701 as a fix for this failure, but it was opened before the test "
                      "broke and has not merged in over 24 hours.", motivation)
        self.assertNotIn("has not merged", self.body())



class FakeGitHub:
    """The parts of autofix.GitHub that build_plan and verify_run read."""

    def __init__(self, history: list[str], fix_prs=(), pulls=None, fix_pr_age=timedelta(hours=2)):
        self.history = history  # newest first: "failed" / "passed"
        self.fix_prs = list(fix_prs)  # open PRs the search finds, opened *fix_pr_age* before NOW
        self.fix_pr_age = fix_pr_age
        self.pulls = pulls or {}
        self.runs_by_id = {}

    def run(self, run_id, fresh=False):
        return {"id": run_id, "event": "schedule", "head_branch": "main", "head_sha": f"sha{run_id}",
                "created_at": "2026-11-09T01:00:00Z", "html_url": f"https://github.com/x/runs/{run_id}"}

    def scheduled_runs(self, workflow, running=False):
        return [{"id": 100 + i, "html_url": f"https://github.com/x/runs/{100 + i}", "head_sha": f"s{i}",
                 "created_at": f"2026-11-{9 - i:02d}T01:00:00Z"} for i in range(len(self.history))]

    def jobs(self, run_id, fresh=False):
        i = run_id - 100
        if 0 <= i < len(self.history):
            ok = self.history[i] == "passed"
            return [{"id": 1000 + i, "name": SMALL, "conclusion": "success" if ok else "failure",
                     "html_url": f"https://github.com/x/job/{1000 + i}", "labels": ["linux-mi300-1gpu-sglang"]}]
        return [{"id": 7, "name": SMALL, "labels": ["linux-mi300-1gpu-sglang"]}]

    def job_log(self, job_id):
        i = job_id - 1000
        return PASSED_LOG if 0 <= i < len(self.history) and self.history[i] == "passed" else FAILED_LOG

    def search_prs(self, query):
        opened = (NOW - self.fix_pr_age).strftime("%Y-%m-%dT%H:%M:%SZ")
        day = re.search(r"created:>=(\S+)", query).group(1)
        return [{"number": n, "state": "open", "created_at": opened, "pull_request": {}, "body": query.split('"')[1]}
                for n in self.fix_prs if opened[:10] >= day]

    def pull(self, number):
        return self.pulls.get(number)

    def open_prs(self, since):
        return []

    def pr_files(self, number):
        return []

    def commits_touching(self, path, since):
        return []

    def compare(self, base, head):
        return [{"sha": sha} for sha in getattr(self, "landed", {}).get((base, head), [])]


def open_pr(number: int, opened: datetime) -> dict:
    return {"number": number, "state": "open", "merged_at": None, "created_at": opened.strftime("%Y-%m-%dT%H:%M:%SZ")}


class TimelineGitHub(FakeGitHub):
    """Scheduled runs that each ran some jobs, newest first: ``[(created_at, {job name: passed})]``,
    or ``(created_at, jobs, "running")`` for a run not finished yet (a job that has not ended: ``None``)."""

    def __init__(self, runs, **kw):
        super().__init__([], **kw)
        self.timeline = runs

    def scheduled_runs(self, workflow, running=False):
        return [{"id": 200 + i, "html_url": f"https://github.com/x/runs/{200 + i}", "head_sha": f"s{i}",
                 "created_at": r[0]} for i, r in enumerate(self.timeline) if running or len(r) < 3]

    def jobs(self, run_id, fresh=False):
        i = run_id - 200
        if not 0 <= i < len(self.timeline):
            return super().jobs(run_id)
        return [{"id": 2000 + 10 * i + k, "name": name,
                 "conclusion": None if ok is None else "success" if ok else "failure",
                 "html_url": f"https://github.com/x/job/{2000 + 10 * i + k}", "labels": []}
                for k, (name, ok) in enumerate(self.timeline[i][1].items())]

    def job_log(self, job_id):
        i, k = divmod(job_id - 2000, 10)
        if 0 <= i < len(self.timeline) and k < len(self.timeline[i][1]):
            return PASSED_LOG if list(self.timeline[i][1].values())[k] else FAILED_LOG
        return FAILED_LOG


def two_rocm_problem() -> af_select.Problem:
    """One failing test in a rocm10 job and a rocm720 job of different scheduled runs."""
    p = problem()
    rocm720 = {**p.jobs[0], "job_id": 8, "job_name": SMALL.replace("rocm10", "rocm720"),
               "run_url": "https://github.com/sgl-project/sglang/actions/runs/43"}
    return af_select.Problem(p.id, p.name, [p.jobs[0], rocm720], tests=p.tests)


def problem(**kw) -> af_select.Problem:
    analysis = ("### Failed Tests\n| Test File | Test Function | Error |\n|---|---|---|\n"
                f"| `{TEST_FILE}` | `{TEST_FUNC}` | AttributeError: no attribute 'layer_router' |\n")
    job = {"job_id": 7, "job_name": SMALL, "run_url": "https://github.com/sgl-project/sglang/actions/runs/42",
           "workflow": "pr-test-amd.yml", "analysis": analysis}
    job.update(kw.pop("job", {}))
    kw.setdefault("tests", af_select.own_tests([job], "", exclusive=True))
    return af_select.Problem("R386", "MiniMax fp8 prefill test crashes", [job], **kw)


class SelectionTest(unittest.TestCase):
    def build(self, p, gh):
        return autofix.build_plan(p, gh, YAMLS.get, NOW)

    def test_a_real_unfixed_failure_is_planned(self):
        plan, why = self.build(problem(), FakeGitHub(["failed", "failed", "passed"]))
        self.assertEqual(why, "")
        self.assertEqual(plan["tests"], [[TEST_FILE, TEST_FUNC]])
        self.assertEqual(plan["recipe"]["inputs"]["target_stage"], "stage-b-test-1-gpu-small-amd")
        self.assertEqual((plan["first_fail"]["date"], plan["last_pass"]["date"], plan["failing_runs"]),
                         ("2026-11-08", "2026-11-07", 2))

    def test_a_deterministic_break_is_planned_after_one_run(self):
        # R670: a stub missing a new attribute failed once, right after a HIGH suspect PR landed.
        # The report may give a short sha; the compare API gives full ones.
        suspect = {"repo": "sgl-project/sglang", "pr": 54346, "sha": "abc1234", "confidence": "HIGH"}
        gh = FakeGitHub(["failed", "passed"])
        gh.landed = {("s1", "s0"): ["x", "abc1234ff"]}
        plan, why = self.build(problem(suspect=suspect), gh)
        self.assertEqual(why, "")
        self.assertEqual(plan["failing_runs"], 1)
        self.assertEqual(self.build(problem(suspect={**suspect, "confidence": "FACT"}), gh)[1], "")
        # Not without a FACT/HIGH suspect that landed between the two runs, nor for an error a re-run
        # may not give, nor when the test failed before the run that passed.
        analysis = problem().jobs[0]["analysis"]
        runtime = analysis.replace("AttributeError", "RuntimeError")
        none = analysis.replace("no attribute 'layer_router'", "'NoneType' object has no attribute 'json'")
        for p, history, landed in (
                (problem(suspect={**suspect, "confidence": "MEDIUM"}), ["failed", "passed"], ["abc1234ff"]),
                (problem(suspect=suspect), ["failed", "passed"], ["x"]),
                (problem(), ["failed", "passed"], ["abc1234ff"]),
                (problem(suspect=suspect, job={"analysis": runtime}), ["failed", "passed"], ["abc1234ff"]),
                (problem(suspect=suspect, job={"analysis": none}), ["failed", "passed"], ["abc1234ff"])):
            gh = FakeGitHub(history)
            gh.landed = {("s1", "s0"): landed}
            self.assertIn("not failing for sure", self.build(p, gh)[1])
        # rocm10 broke in the newest run, but rocm720 failed already in the run before.
        r10, r720 = SMALL, SMALL.replace("rocm10", "rocm720")
        gh = TimelineGitHub([("2026-11-11T13:10:00Z", {r10: False}), ("2026-11-11T01:10:00Z", {r10: True, r720: False}),
                             ("2026-11-10T19:05:00Z", {r720: True})])
        gh.landed = {("s1", "s0"): ["abc1234ff"]}
        p = two_rocm_problem()
        p.suspect = suspect
        self.assertIn("not failing for sure", self.build(p, gh)[1])

    def test_flaky_is_skipped(self):
        plan, why = self.build(problem(), FakeGitHub(["failed", "passed", "failed"]))
        self.assertIsNone(plan)
        self.assertIn("not failing for sure", why)

    def test_fix_pr_in_the_report_or_upstream(self):
        fresh = {48978: open_pr(48978, NOW - timedelta(hours=3))}
        self.assertIn("fix PR (#48978)", self.build(problem(fix_pr=48978), FakeGitHub(["failed", "failed"], pulls=fresh))[1])
        merged = {48978: {**open_pr(48978, NOW - timedelta(days=9)), "state": "closed", "merged_at": "2026-11-09T01:00:00Z"}}
        self.assertIn("fix PR (#48978)", self.build(problem(fix_pr=48978), FakeGitHub(["failed", "failed"], pulls=merged))[1])
        # Merged before the newest failing run (Nov 9 01:00): that run had it and still failed.
        before = {48978: {**merged[48978], "merged_at": "2026-11-08T12:00:00Z"}}
        self.assertIsNotNone(self.build(problem(fix_pr=48978), FakeGitHub(["failed", "failed"], pulls=before))[0])
        self.assertIn("fix PR #48999", self.build(problem(), FakeGitHub(["failed", "failed"], fix_prs=[48999]))[1])

    def test_the_fix_pr_is_judged_in_its_own_repo(self):
        # The ledger names the fix with its repo: sgl-amd-mono#48978 is no fix of an sglang dispatch,
        # whatever sglang#48978 is.
        fresh = {48978: open_pr(48978, NOW - timedelta(hours=3))}
        p = problem(fix_pr=48978)
        p.fix_repo = "sgl-project/sgl-amd-mono"
        self.assertEqual(self.build(p, FakeGitHub(["failed", "failed"], pulls=fresh))[1],
                         "the report shows a fix in another repo")
        p.fix_repo = "sgl-project/sglang"
        self.assertIn("fix PR (#48978)", self.build(p, FakeGitHub(["failed", "failed"], pulls=fresh))[1])

    def test_a_run_its_histories_disagree_on_is_their_least_decided_status(self):
        r1, r0 = {"run_id": 1, "at": "2026-11-11T01:10:00Z"}, {"run_id": 0, "at": "2026-11-10T01:10:00Z"}
        a, b = [("failed", r1), ("passed", r0)], [("failed", r1), ("other", r0)]
        for histories in ([a, b], [b, a]):  # whatever their order
            self.assertEqual([s for s, _ in af_ci.run_history(histories)], ["failed", "other"])

    def test_two_partitions_failing_two_tests_are_one_history(self):
        # One suite's partitions 2 and 3 fail test A and test B; the history must hold both.
        part2 = SMALL.replace(", 3)", ", 2)")
        other_file, other_func = "test/registered/amd/test_other.py", "TestOther.test_b"
        other_log = ci_log("FAILED (errors=1)",
                           "ERROR: test_b (__main__.TestOther.test_b)").replace(TEST_FILE, other_file)

        other_pass = ci_log("OK", "test_b (__main__.TestOther.test_b) ... ok").replace(TEST_FILE, other_file)

        class TwoPartitions(TimelineGitHub):
            def job_log(self, job_id):
                i, k = divmod(job_id - 2000, 10)
                if 0 <= i < len(self.timeline) and k == 1:
                    return other_pass if list(self.timeline[i][1].values())[k] else other_log
                return super().job_log(job_id)

        p = problem()
        analysis = ("### Failed Tests\n| Test File | Test Function | Error |\n|---|---|---|\n"
                    f"| `{other_file}` | `{other_func}` | AttributeError: no attribute 'x' |\n")
        p.jobs.append({**p.jobs[0], "job_id": 9, "job_name": part2, "analysis": analysis})
        p.tests = [(TEST_FILE, TEST_FUNC), (other_file, other_func)]
        gh = TwoPartitions([(f"2026-11-1{d}T01:10:00Z", {SMALL: False, part2: False}) for d in (1, 0)]
                           + [("2026-11-09T01:10:00Z", {SMALL: True, part2: True})])
        plan, why = self.build(p, gh)
        self.assertEqual(why, "")
        self.assertEqual(sorted(map(tuple, plan["tests"])), sorted(p.tests))
        self.assertEqual(plan["last_pass"]["at"], "2026-11-09T01:10:00Z")
        # Partition 3's test A broke a run earlier than B: the window is A's, the earliest.
        gh = TwoPartitions([(f"2026-11-1{d}T01:10:00Z", {SMALL: False, part2: False}) for d in (2, 1)]
                           + [("2026-11-10T01:10:00Z", {SMALL: False, part2: True}),
                              ("2026-11-09T01:10:00Z", {SMALL: True, part2: True})])
        plan, why = self.build(p, gh)
        self.assertEqual((why, plan["first_fail"]["at"], plan["last_pass"]["at"]),
                         ("", "2026-11-10T01:10:00Z", "2026-11-09T01:10:00Z"))

    def test_a_stalled_fix_pr_does_not_hold_autofix_back(self):
        # R427 (Nov 11): the report's fix was a line inside #48701, open since Nov 5 and waiting on AITER.
        stale = {48701: open_pr(48701, NOW - timedelta(days=6))}
        plan, why = self.build(problem(fix_pr=48701), FakeGitHub(["failed", "failed", "passed"], pulls=stale))
        self.assertEqual(why, "")
        self.assertEqual(plan["stalled_fix_prs"], [48701])
        # A closed, unmerged one is neither a fix nor worth a link.
        closed = {48978: {**open_pr(48978, NOW - timedelta(hours=1)), "state": "closed"}}
        plan, why = self.build(problem(fix_pr=48978), FakeGitHub(["failed", "failed"], pulls=closed))
        self.assertEqual((why, plan["stalled_fix_prs"]), ("", []))
        # A PR the search finds was opened since the first failure: made for it, so it holds back however old.
        why = self.build(problem(), FakeGitHub(["failed", "failed", "passed"], fix_prs=[48999],
                                               fix_pr_age=timedelta(days=1, hours=1)))[1]
        self.assertEqual(why, "fix PR #48999 names the test file")

    def test_a_fix_made_for_the_failure_waits_for_its_review(self):
        # R332: #46945 was opened for the failure (after the last pass) and has waited for review for weeks.
        dedicated = {46945: open_pr(46945, NOW - timedelta(days=1, hours=12))}  # the last pass was 2 days ago
        why = self.build(problem(fix_pr=46945), FakeGitHub(["failed", "failed", "passed"], pulls=dedicated))[1]
        self.assertEqual(why, "the report shows a fix PR (#46945), opened after the test last passed")
        # With no passing run in sight, when it broke is unknown: any open fix PR waits.
        old = {48701: open_pr(48701, NOW - timedelta(days=6))}
        why = self.build(problem(fix_pr=48701), FakeGitHub(["failed", "failed"], pulls=old))[1]
        self.assertEqual(why, "the report shows a fix PR (#48701), and no passing run is known")

    def test_the_bots_own_open_pr_is_never_stalled(self):
        # Opened before the last pass, so only being the bot's own keeps it a fix.
        mine = {49001: {**open_pr(49001, NOW - timedelta(days=6)), "head": {"ref": "bingxche/autofix-r386-x"}}}
        self.assertIn("fix PR (#49001)",
                      self.build(problem(fix_pr=49001), FakeGitHub(["failed", "failed", "passed"], pulls=mine))[1])
        marked = {49001: {**open_pr(49001, NOW - timedelta(days=6)), "body": "x\n<!-- amd-bot-autofix: R386 -->"}}
        self.assertIn("fix PR (#49001)",
                      self.build(problem(fix_pr=49001), FakeGitHub(["failed", "failed", "passed"], pulls=marked))[1])

    def test_a_report_fix_pr_that_cannot_be_read_holds_back(self):
        self.assertIn("fix PR (#48978)", self.build(problem(fix_pr=48978), FakeGitHub(["failed", "failed"]))[1])

    def test_a_fix_in_another_repo_is_a_fix_but_not_an_sglang_number(self):
        summary = "\n".join([
            "### <!-- R1 --> AITER kernel missing — pr-test-amd · ❌ no fix",
            "- **In-flight fix**: ✅ [#2071](https://github.com/ROCm/aiter/pull/2071) (open since Nov 8)",
            "### <!-- R2 --> Test drift — pr-test-amd · ❌ no fix",
            "- **In-flight fix**: ✅ [#50036](https://github.com/sgl-project/sglang/pull/50036) (draft)",
        ])
        sections = af_select.problem_sections(summary)
        self.assertEqual((sections["R1"].get("elsewhere"), sections["R1"]["fix_pr"]), (True, None))
        self.assertEqual((sections["R2"].get("elsewhere"), sections["R2"]["fix_pr"]), (None, 50036))
        # Even when the suspect block names an sglang PR, the report's fix in AITER holds autofix back.
        p = problem(fix_pr=48701, fix_elsewhere=True)
        stale = {48701: open_pr(48701, NOW - timedelta(days=6))}
        self.assertEqual(self.build(p, FakeGitHub(["failed", "failed", "passed"], pulls=stale))[1],
                         "the report shows a fix in another repo")

    def test_the_window_starts_at_the_first_failure_of_any_job(self):
        # rocm10 broke at 13:10 the day before, a run where rocm720 still passed.
        r10, r720 = SMALL, SMALL.replace("rocm10", "rocm720")
        gh = TimelineGitHub([("2026-11-11T19:05:00Z", {r10: False, r720: False}), ("2026-11-11T13:10:00Z", {r10: False}),
                             ("2026-11-10T19:05:00Z", {r10: False, r720: True}), ("2026-11-10T13:10:00Z", {r10: True})])
        plan, why = self.build(two_rocm_problem(), gh)
        self.assertEqual(why, "")
        # Two runs failed in a row; the 11-10 19:05 run, where rocm720 passed, is not one of them.
        self.assertEqual((plan["first_fail"]["at"], plan["last_pass"]["at"], plan["failing_runs"]),
                         ("2026-11-10T19:05:00Z", "2026-11-10T13:10:00Z", 2))

    def test_one_failure_in_each_rocm_version_is_sure(self):
        # R427: rocm10 failed at 13:10 (on another runner pool than before), rocm720 at 19:05; each ran once since.
        r10, r720 = SMALL, SMALL.replace("rocm10", "rocm720")
        r10_other_pool = r10.replace("linux-mi300-1gpu-sglang", "linux-mi300-1gpu-other")
        gh = TimelineGitHub([("2026-11-11T19:05:00Z", {r720: False}), ("2026-11-11T13:10:00Z", {r10_other_pool: False}),
                             ("2026-11-11T01:10:00Z", {r10: True}), ("2026-11-10T19:05:00Z", {r720: True})])
        plan, why = self.build(two_rocm_problem(), gh)
        self.assertEqual(why, "")
        self.assertEqual((plan["first_fail"]["at"], plan["last_pass"]["at"], plan["failing_runs"]),
                         ("2026-11-11T13:10:00Z", "2026-11-11T01:10:00Z", 2))

    def test_a_rocm720_only_failure_is_not_fixed(self):
        # Only rocm10 is fixed (FIX_ROCM): the bot's rocm720/rocm724 PRs went unreviewed.
        r720 = SMALL.replace("rocm10", "rocm720")
        p = problem()
        p.jobs[0]["job_name"] = r720
        rocm10 = [((datetime(2026, 12, 6, 1, 10) - timedelta(hours=12 * i)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                   {SMALL: True}) for i in range(14)]
        gh = TimelineGitHub([("2026-12-06T04:09:00Z", {r720: False}), *rocm10, ("2026-11-29T04:09:00Z", {r720: False})])
        plan, why = self.build(p, gh)
        self.assertIsNone(plan)
        self.assertEqual(why, "no dispatch recipe: rocm720 is not fixed (only rocm10)")

    def test_a_later_pass_in_the_other_rocm_version_is_not_sure(self):
        r10, r720 = SMALL, SMALL.replace("rocm10", "rocm720")
        gh = TimelineGitHub([("2026-11-12T01:10:00Z", {r10: True}), ("2026-11-11T19:05:00Z", {r720: False}),
                             ("2026-11-11T13:10:00Z", {r10: False}), ("2026-11-10T19:05:00Z", {r720: False})])
        plan, why = self.build(two_rocm_problem(), gh)
        self.assertIsNone(plan)
        # It names the workflow whose runs it read, which may not be where most of the problem failed (R733).
        self.assertIn("not failing for sure: its latest scheduled runs of pr-test-amd.yml, which it would re-run, "
                      "were passed", why)

    def test_tests_of_another_dispatch_are_left_out(self):
        # R636: one problem's tests failed in jobs of several dispatches; the attempt takes one dispatch's.
        p = two_rocm_problem()
        p.jobs[1]["analysis"] = p.jobs[1]["analysis"].replace(TEST_FUNC, "test_other")
        p.tests = p.tests + [(TEST_FILE, "test_other")]
        r10, r720 = SMALL, SMALL.replace("rocm10", "rocm720")
        gh = TimelineGitHub([("2026-11-11T19:05:00Z", {r10: False, r720: False}), ("2026-11-11T13:10:00Z", {r10: False}),
                             ("2026-11-11T01:10:00Z", {r10: True, r720: True})])
        plan, why = self.build(p, gh)
        self.assertEqual(why, "")
        self.assertEqual(plan["tests"], [[TEST_FILE, TEST_FUNC]])
        self.assertEqual([j["job_name"] for j in plan["other_jobs"]], [r720])

    def test_the_history_is_read_from_a_job_that_failed_the_test(self):
        # R636: the newest job of the family failed only a test left out of the attempt.
        p = problem()
        other = {**p.jobs[0], "job_id": 8, "analysis": p.jobs[0]["analysis"].replace(TEST_FUNC, "test_other")}
        p = af_select.Problem(p.id, p.name, [other, p.jobs[0]], tests=p.tests)
        plan, why = self.build(p, FakeGitHub(["failed", "failed", "passed"]))
        self.assertEqual(why, "")

    def test_runs_still_running_count_for_their_finished_jobs(self):
        # R427's 19:05 run was still queued at 08:00 the next day; its job had failed at 19:57.
        gh = af_github.GitHub("t")
        with mock.patch.object(gh, "_get", return_value={"workflow_runs": []}) as get:
            gh.scheduled_runs("pr-test-amd.yml", running=True)
            gh.scheduled_runs("pr-test-amd.yml")
        self.assertNotIn("status", get.call_args_list[0].kwargs)
        self.assertEqual(get.call_args_list[1].kwargs["status"], "completed")
        r10, r720 = SMALL, SMALL.replace("rocm10", "rocm720")
        # The newest run is still going: its rocm720 job failed, its rocm10 job has not ended.
        gh = TimelineGitHub([("2026-11-11T19:05:00Z", {r720: False, r10: None}, "running"),
                             ("2026-11-11T13:10:00Z", {r10: False}), ("2026-11-11T01:10:00Z", {r10: True, r720: True})])
        self.assertEqual(self.build(two_rocm_problem(), gh)[1], "")

    def test_each_test_must_fail_twice(self):
        # Two stages of one dispatch: stage-b failed only test_a, stage-c only test_b, in different runs.
        b = "stage-b-test-1-gpu-small-amd-mi35x (rocm10, linux-mi35x-gpu-1)"
        c = "stage-c-test-large-8-gpu-amd-mi35x (rocm10, linux-mi35x-gpu-8, 1)"
        rows = "| Test File | Test Function | Error |\n|---|---|---|\n"
        p = af_select.Problem("R1", "x", [
            {"job_id": 7, "job_name": b, "run_url": "https://github.com/sgl-project/sglang/actions/runs/42",
             "workflow": "pr-test-amd.yml", "analysis": f"### Failed Tests\n{rows}| `{TEST_FILE}` | `test_a` | E |\n"},
            {"job_id": 8, "job_name": c, "run_url": "https://github.com/sgl-project/sglang/actions/runs/43",
             "workflow": "pr-test-amd.yml", "analysis": f"### Failed Tests\n{rows}| `{TEST_FILE}` | `test_b` | E |\n"},
        ], tests=[(TEST_FILE, "test_a"), (TEST_FILE, "test_b")])

        class TwoTests(TimelineGitHub):
            def job_log(self, job_id):
                if super().job_log(job_id) is PASSED_LOG:
                    return PASSED_LOG
                return "\n".join(["Begin (0/1):", f"python3 /sglang-checkout/{TEST_FILE}",
                                  "FAIL: test_a (__main__.T.test_a)", "FAIL: test_b (__main__.T.test_b)",
                                  "FAILED (failures=2)"])
        gh = TwoTests([("2026-11-11T19:05:00Z", {c: False}), ("2026-11-11T13:10:00Z", {b: False}),
                       ("2026-11-11T01:10:00Z", {b: True, c: True})])
        why = autofix.build_plan(p, gh, CrusoeTest.yaml, NOW)[1]
        self.assertEqual(why, "not failing for sure: `test_a` failed in 1 of its latest runs")
        # Once each has failed twice, it is sure.
        gh.timeline.insert(0, ("2026-11-12T01:10:00Z", {b: False, c: False}))
        self.assertEqual(autofix.build_plan(p, gh, CrusoeTest.yaml, NOW)[1], "")

    def test_a_test_that_moved_partition_is_followed(self):
        # R317 (Nov 7-11): the file moved between partitions, and on Nov 9 the problem's own partition did
        # not run it, so that run was read as "other" and two failures never made it sure. Here the file
        # runs in partition 3 on Nov 11, in no partition on Nov 9, and in partition 1 on Nov 7.
        p1, p3 = SMALL.replace(", 3)", ", 1)"), SMALL
        fail = ci_log("FAILED (errors=1)", "ERROR: test_first_chunk_reads_fp8_pool "
                      "(__main__.TestMiniMaxHD128AsmPrefill.test_first_chunk_reads_fp8_pool)")
        other_only = "\n".join(["Begin (0/1):", "python3 /sglang-checkout/test/registered/a/test_other.py",
                                "FAILED (errors=1)"])

        class Moving(TimelineGitHub):
            logs = {}

            def job_log(self, job_id):
                return self.logs.get(job_id) or super().job_log(job_id)
        gh = Moving([("2026-11-11T19:05:00Z", {p3: False, p1: True}),
                     ("2026-11-09T19:05:00Z", {p3: False, p1: False}),
                     ("2026-11-07T19:05:00Z", {p3: True, p1: False}),
                     ("2026-11-05T19:05:00Z", {p3: True, p1: True})])
        # Nov 9: neither partition ran the file. Nov 7: it ran in partition 1 and failed.
        gh.logs = {2010: other_only, 2011: other_only, 2021: fail}
        plan, why = self.build(problem(), gh)
        self.assertEqual(why, "")
        self.assertEqual((plan["first_fail"]["at"], plan["last_pass"]["at"], plan["failing_runs"]),
                         ("2026-11-07T19:05:00Z", "2026-11-05T19:05:00Z", 2))
        self.assertEqual(plan["first_fail"]["job_url"], "https://github.com/x/job/2021")
        # Nov 9 again, now with partition 1 green: its log shows the test passed, which ends the streak.
        gh.logs = {2010: other_only, 2011: other_only, 2020: other_only, 2021: other_only}
        gh.timeline[1] = ("2026-11-09T19:05:00Z", {p3: False, p1: True})
        why = self.build(problem(), gh)[1]
        self.assertIn("its latest scheduled runs of pr-test-amd.yml, which it would re-run, were failed", why)
        self.assertIn("passed", why)

    def test_what_one_run_says(self):
        p1, p3 = SMALL.replace(", 3)", ", 1)"), SMALL
        j = {"job_name": p3}
        tests = [(TEST_FILE, TEST_FUNC)]
        other_only = "\n".join(["Begin (0/1):", "python3 /sglang-checkout/test/registered/a/test_other.py",
                                "FAILED (errors=1)"])
        timeout = "\n".join(["Begin (8/90):", f"python3 /sglang-checkout/{TEST_FILE}", "✗ TIMEOUT: x"])

        def status(jobs, logs, **kw):
            gh = mock.Mock(job_log=lambda i: logs[i])
            jobs = [{"id": i, "name": n, "conclusion": c, "html_url": f"u{i}"} for i, n, c in jobs]
            st, job = af_select.run_status(gh, jobs, j, tests, **kw)
            return st, (job or {}).get("id")
        # The file timed out in its partition while the other passed: no pass is read into it.
        self.assertEqual(status([(1, p3, "failure"), (2, p1, "success")], {1: timeout, 2: PASSED_LOG.replace(
            TEST_FILE, "test/registered/a/test_other2.py")}), ("other", 1))
        # The partition that would run it has not finished: the run says nothing yet.
        self.assertEqual(status([(1, p3, None), (2, p1, "failure")], {2: other_only}), (None, None))
        # It ran and passed in another partition, whose log shows it.
        self.assertEqual(status([(1, p3, "failure"), (2, p1, "success")], {1: other_only, 2: PASSED_LOG}),
                         ("passed", 2))
        # One test failed and one passed: mixed.
        two = [(TEST_FILE, TEST_FUNC), (TEST_FILE, "TestMiniMaxHD128AsmPrefill.test_other")]
        gh = mock.Mock(job_log=lambda i: FAILED_LOG.replace(
            "Ran 1 test", "test_other (__main__.TestMiniMaxHD128AsmPrefill.test_other) ... ok\nRan 1 test"))
        st, _ = af_select.run_status(gh, [{"id": 1, "name": p3, "conclusion": "failure", "html_url": "u"}], j, two)
        self.assertEqual(st, "other")
        # Past the history cap only its own partition decides, unread.
        self.assertEqual(status([(1, p1, "failure"), (2, p3, "success")], {}, read_logs=False), ("passed", 2))

    def test_a_job_listed_twice_counts_where_it_ran(self):
        # The run lists the job on two pools; the first listed was cancelled, the second failed.
        gpu1 = SMALL
        other = SMALL.replace("linux-mi300-1gpu-sglang", "linux-mi300-1gpu-other")

        class Twice(TimelineGitHub):
            def jobs(self, run_id, fresh=False):
                jobs = super().jobs(run_id)
                if run_id == 201:
                    jobs.insert(0, {"id": 1, "name": other, "conclusion": "cancelled", "html_url": "u", "labels": []})
                return jobs
        gh = Twice([("2026-11-11T19:05:00Z", {gpu1: False}), ("2026-11-11T13:10:00Z", {gpu1: False}),
                    ("2026-11-11T01:10:00Z", {gpu1: True})])
        plan, why = self.build(problem(), gh)
        self.assertEqual((why, plan["failing_runs"]), ("", 2))

    def test_the_last_pass_is_found_past_the_history_cap(self):
        # 7 failures, then the pass: the stalled rule needs that pass.
        history = ["failed"] * (af_config.HISTORY_RUNS + 1) + ["passed"]
        stale = {48701: open_pr(48701, datetime(2026, 10, 30, tzinfo=timezone.utc))}
        plan, why = self.build(problem(fix_pr=48701), FakeGitHub(history, pulls=stale))
        self.assertEqual(why, "")
        self.assertEqual((plan["last_pass"]["date"], plan["stalled_fix_prs"]), ("2026-11-02", [48701]))

    def test_a_perf_job_among_others_does_not_make_a_performance_regression(self):
        # R636 (Dec 6): an ImportError at server start failed 120 jobs, perf jobs among them.
        p = problem()
        perf = {**p.jobs[0], "job_id": 9, "job_name": "nightly-perf-2-gpu-text (rocm10)"}
        both = af_select.Problem(p.id, p.name, [p.jobs[0], perf], tests=p.tests)
        plan, why = self.build(both, FakeGitHub(["failed", "failed", "passed"]))
        self.assertEqual((why, [j["job_id"] for j in plan["jobs"]]), ("", [7]))
        only = af_select.Problem(p.id, p.name, [perf], tests=p.tests)
        self.assertEqual(self.build(only, FakeGitHub(["failed", "failed", "passed"]))[1], "performance regression")
        slow = problem(job={"analysis": p.jobs[0]["analysis"].replace(
            "AttributeError: no attribute 'layer_router'", "AssertionError: output throughput 812 tok/s < 900")})
        self.assertEqual(self.build(slow, FakeGitHub(["failed", "failed", "passed"]))[1], "performance regression")

    def test_gpu_memory_is_infrastructure_only_for_the_jobs_first_file(self):
        busy = problem(job={"analysis": problem().jobs[0]["analysis"].replace(
            "AttributeError: no attribute 'layer_router'", "RuntimeError: The memory capacity is unbalanced.")})
        # FAILED_LOG runs test_other.py first: an earlier test could have left its server running.
        self.assertEqual(self.build(busy, FakeGitHub(["failed", "failed", "passed"]))[1], "")

        class First(FakeGitHub):
            def job_log(self, job_id):
                return FAILED_LOG.replace("test/registered/a/test_other.py", TEST_FILE, 1)
        self.assertIn("infrastructure (GPU memory taken before the job)",
                      self.build(busy, First(["failed", "failed", "passed"]))[1])

    def test_two_jobs_of_one_run_are_one_failure(self):
        r10, r720 = SMALL, SMALL.replace("rocm10", "rocm720")
        gh = TimelineGitHub([("2026-11-11T19:05:00Z", {r10: False, r720: False}),
                             ("2026-11-11T13:10:00Z", {r10: True, r720: True})])
        self.assertIsNone(self.build(two_rocm_problem(), gh)[0])

    def test_not_scheduled_infra_and_no_recipe(self):
        class Manual(FakeGitHub):
            def run(self, run_id, fresh=False):
                return {**super().run(run_id), "event": "workflow_dispatch"}
        self.assertIn("not a scheduled failure", self.build(problem(), Manual(["failed", "failed"]))[1])
        infra = problem(job={"analysis": problem().jobs[0]["analysis"].replace(
            "AttributeError: no attribute 'layer_router'", "OSError: No space left on device")})
        self.assertIn("infrastructure", self.build(infra, FakeGitHub(["failed", "failed"]))[1])
        miles = problem(job={"workflow": "nightly-test-amd-miles-rocm10.yml"})
        self.assertIn("Miles image", self.build(miles, FakeGitHub(["failed", "failed"]))[1])


class ReportParsingTest(unittest.TestCase):
    SUMMARY = "\n".join([
        "## Failures by problem",
        "### <!-- R386 --> 🆕 MiniMax fp8 prefill test crashes — pr-test-amd · ❌ no fix",
        "- **In-flight fix**: ❌ none found",
        "### <!-- R414 --> DeepSeek-V4-Pro FP4 crashes — nightly-test-amd · ✅ fix open",
        "- **In-flight fix**: ✅ [#49028](https://github.com/sgl-project/sglang/pull/49028) (open since Nov 8)",
        "### <!-- R332 · R269 --> Nightly: failures continuing from earlier days — nightly-test-amd · ✅ fix open",
        "| Problem | Workflow | Job |",
        "|---|---|---|",
        "| <!-- R332 --> Qwen3.8-Flash-Next FP8 crashes on MI300 | nightly | x |",
        "| <!-- R269 --> [VLM](https://x) accuracy below the floor | nightly | y |",
    ])

    def test_names_and_fixes(self):
        sections = af_select.problem_sections(self.SUMMARY)
        self.assertEqual(sections["R386"]["name"], "MiniMax fp8 prefill test crashes")
        self.assertEqual((sections["R386"]["fix"], sections["R386"]["fix_pr"]), (False, None))
        self.assertEqual((sections["R414"]["fix"], sections["R414"]["fix_pr"]), (True, 49028))
        # A group heading names neither problem, and its "fix open" is not theirs.
        self.assertEqual(sections["R332"]["name"], "Qwen3.8-Flash-Next FP8 crashes on MI300")
        self.assertEqual(sections["R269"]["name"], "VLM accuracy below the floor")
        self.assertFalse(sections["R332"]["fix"])


class OwnTestsTest(unittest.TestCase):
    """One job can be in several problems; its analysis lists every failure (R392-R394, Nov 6)."""

    ANALYSIS = "\n".join([
        "### Failed Tests",
        "| Test File | Test Function | Error |",
        "|---|---|---|",
        "| `test/registered/kernels/ops/attention/test_dsv4_q_rope_store.py` | `TestQRopeStore.test_exact_output_and_padding` | build failed |",
        "| `test/registered/kernels/ops/attention/test_dsv4_q_rope_store.py` | `test_exact_output_and_padding` | same |",
        "| `test/registered/kernels/ops/gemm/test_hc_mix_flydsl.py` | `test_gated_residual_dispatch`, "
        "`test_gated_residual_dispatch_many_rows[32/96/128]` (4 failed, 1 passed) | ModuleNotFoundError: aiter.ops.flydsl.hc_mix |",
        "| `test/registered/amd/test_minimax_hd128_asm_prefill.py` | `TestMiniMaxHD128AsmPrefill.test_first_chunk_reads_fp8_pool` "
        "| AttributeError: layer_router |",
    ])
    JOB = {"job_id": 127910655397, "job_name": "stage-b-test-1-gpu-small-amd-mi35x (rocm10, linux-mi35x-gpu-1)",
           "run_url": "https://github.com/sgl-project/sglang/actions/runs/42223350044", "workflow": "pr-test-amd.yml",
           "analysis": ANALYSIS}

    def test_functions_are_split_out_of_prose(self):
        self.assertEqual(af_select.split_functions(
            "`test_gated_residual_dispatch`, `test_gated_residual_dispatch_many_rows[32/96/128]` (4 failed, 1 passed)"),
            ["test_gated_residual_dispatch", "test_gated_residual_dispatch_many_rows"])
        self.assertEqual(af_select.split_functions(
            "test_blend_matches_per_slice_loop[100--2-dtype1]` (blend_extent=100 → clamped to 70)"),
            ["test_blend_matches_per_slice_loop[100--2-dtype1]"])
        self.assertEqual(af_select.split_functions("`TestX.setUpClass`"), ["TestX.setUpClass"])
        # R605 (Dec 4): the cell starts with prose and names the cases with a wildcard.
        self.assertEqual(af_select.split_functions("all 105 cases (`test_rmsnorm[*]`, `test_fused_add_rmsnorm[…]`)"),
                         ["test_rmsnorm", "test_fused_add_rmsnorm"])
        self.assertEqual(af_select.split_functions("test_a[seed-*]`, `test_b[1-2]"), ["test_a", "test_b[1-2]"])
        self.assertEqual(af_select.split_functions("— (server crashed before any test)"), [])

    def test_a_qualified_name_absorbs_the_bare_one(self):
        tests = af_select.problem_tests([self.JOB])
        self.assertIn(("test/registered/kernels/ops/attention/test_dsv4_q_rope_store.py",
                       "TestQRopeStore.test_exact_output_and_padding"), tests)
        self.assertNotIn(("test/registered/kernels/ops/attention/test_dsv4_q_rope_store.py",
                          "test_exact_output_and_padding"), tests)

    def test_each_problem_keeps_only_the_files_its_text_names(self):
        r392 = "| pr-test-amd | `stage-b-test-1-gpu-small-amd-mi35x` | `test/registered/kernels/ops/attention/test_dsv4_q_rope_store.py` |"
        r394 = "| <!-- R394 --> aiter `hc_mix` missing | same | same | `test/registered/kernels/ops/gemm/test_hc_mix_flydsl.py` |"
        self.assertEqual({f for f, _ in af_select.own_tests([self.JOB], r392, exclusive=False)},
                         {"test/registered/kernels/ops/attention/test_dsv4_q_rope_store.py"})
        self.assertEqual([fn for _, fn in af_select.own_tests([self.JOB], r394, exclusive=False)],
                         ["test_gated_residual_dispatch", "test_gated_residual_dispatch_many_rows"])
        # Nothing names its files and another problem shares the job: no tests, so no attempt.
        self.assertEqual(af_select.own_tests([self.JOB], "", exclusive=False), [])
        self.assertEqual(len(af_select.own_tests([self.JOB], "", exclusive=True)), 4)

    def test_a_test_no_text_names_goes_to_the_problem_whose_jobs_it_failed_in(self):
        def job(job_id, rows):
            return {**self.JOB, "job_id": job_id, "analysis": "\n".join(
                ["### Failed Tests", "| Test File | Test Function | Error |", "|---|---|---|", *rows])}
        draft = "| `test/unit/test_glm53_draft.py` | `test_step_tables` | InterpreterError |"
        server = "| `test/test_qwen38_server.py` | `test_gsm8k` | 4 h limit |"
        a, b, c = job(1, [draft]), job(2, [draft, server]), job(3, [draft])
        # One report row holds all three problems and names no file.
        everywhere = af_select.Problem("R632", "draft tests", [a, b, c])
        one_job = af_select.Problem("R616", "4 h limit", [b])
        named = af_select.Problem("R600", "named", [c], tests=[("test/other.py", "test_x")])
        af_select.claim_unnamed_tests([everywhere, one_job, named], [everywhere, one_job])
        self.assertEqual(everywhere.tests, [("test/unit/test_glm53_draft.py", "test_step_tables")])
        self.assertEqual(one_job.tests, [("test/test_qwen38_server.py", "test_gsm8k")])
        self.assertEqual(named.tests, [("test/other.py", "test_x")])
        # Two problems with the same jobs: the test is neither's.
        twins = [af_select.Problem("R1", "x", [a]), af_select.Problem("R2", "y", [a])]
        af_select.claim_unnamed_tests(twins, twins)
        self.assertEqual([p.tests for p in twins], [[], []])

    def test_report_shorthand_for_file_names(self):
        text = "`test/registered/amd/test_deepseek_v4_pro_fp4_mtp.py` · `_fp4_tbo_mtp.py`"
        self.assertTrue(af_select.file_named("test/registered/amd/test_deepseek_v4_pro_fp4_tbo_mtp.py", text))
        self.assertFalse(af_select.file_named("test/registered/amd/test_kimi.py", text))

    def test_section_text_follows_the_problem(self):
        summary = "\n".join([
            "### <!-- R392 --> RoPE kernels do not compile — pr-test-amd · ✅ fix open",
            "| pr-test-amd | job | `test_dsv4_q_rope_store.py` | `test_x` |",
            "### <!-- R393 · R394 --> Two tests fail — pr-test-amd",
            "| <!-- R393 --> Stale KV-pool mock | pr | job | `test_minimax_hd128_asm_prefill.py` | `t` |",
            "| <!-- R394 --> aiter `hc_mix` missing | same | same | `test_hc_mix_flydsl.py` | `t` |",
            "## Workflow drill-down",
            "| job | `test_other.py` | `t` | <!-- R392 --> RoPE | x |",
        ])
        sections = af_select.problem_sections(summary)
        text = {pid: "\n".join(sections[pid]["text"]) for pid in ("R392", "R393", "R394")}
        self.assertIn("test_dsv4_q_rope_store.py", text["R392"])
        self.assertIn("test_other.py", text["R392"])
        self.assertNotIn("test_hc_mix_flydsl.py", text["R393"])
        self.assertIn("test_hc_mix_flydsl.py", text["R394"])
        self.assertNotIn("test_minimax", text["R394"])


class VerifyRunTest(unittest.TestCase):
    PLAN = {"tests": [[TEST_FILE, TEST_FUNC]],
            "jobs": [{"job_id": 7, "job_name": SMALL, "run_url": "u", "labels": ["linux-mi300-1gpu-sglang"],
                      "tests": [[TEST_FILE, TEST_FUNC]]}],
            "recipe": {"workflow": "pr-test-amd.yml", "families": [af_ci.job_family(SMALL)]}}
    REC = {"head_sha": "abc", "fix": {"fix_kind": "root-cause"}}
    RUN = {"id": 9, "path": ".github/workflows/pr-test-amd.yml", "head_sha": "abc", "status": "completed",
           "html_url": "https://github.com/x/runs/9"}

    def jobs(self, name=SMALL.replace(", 3)", ", 5)"), labels=("linux-mi300-1gpu-sglang",), status="completed"):
        return [{"id": 10, "name": name, "status": status, "labels": list(labels), "html_url": "https://j/10"}]

    def test_passed_in_another_partition(self):
        v = autofix.verify_run(self.PLAN, self.REC, self.RUN, self.jobs(), lambda _: PASSED_LOG)
        self.assertEqual((v["done"], v["ok"]), (True, True), v["reasons"])

    def test_waits_for_the_job(self):
        v = autofix.verify_run(self.PLAN, self.REC, self.RUN, self.jobs(status="in_progress"), lambda _: PASSED_LOG)
        self.assertFalse(v["done"])

    def test_failures(self):
        for jobs, log, why in (
            (self.jobs(), FAILED_LOG, "failed"),
            (self.jobs(), ci_log("OK", "", retried=True), "retry"),
            (self.jobs(labels=("linux-mi325-1gpu-sglang",)), PASSED_LOG, "ran on"),
            (self.jobs(name=SMALL.replace("rocm10", "rocm720")), PASSED_LOG, "has no"),
        ):
            v = autofix.verify_run(self.PLAN, self.REC, self.RUN, jobs, lambda _: log)
            self.assertFalse(v["ok"], why)
            self.assertIn(why, " ".join(v["reasons"]))
        v = autofix.verify_run(self.PLAN, {**self.REC, "head_sha": "other"}, self.RUN, self.jobs(), lambda _: PASSED_LOG)
        self.assertFalse(v["ok"])

    def test_a_crusoe_failure_passes_on_arc_with_the_same_gpu(self):
        # R551: the scheduled 8-GPU job failed on Crusoe; the branch dispatch ran on ARC's MI35x pool.
        name = "base-c-test-large-8-gpu-amd-mi35x (rocm10, {}, 0)"
        plan = {**self.PLAN,
                "jobs": [{**self.PLAN["jobs"][0], "job_name": name.format("linux-sglang-mi35x-spur"),
                          "labels": ["linux-sglang-mi35x-spur"]}],
                "recipe": {**self.PLAN["recipe"], "families": [af_ci.job_family(name.format("x"))]}}
        arc = name.format("linux-mi35x-gpu-8")
        v = autofix.verify_run(plan, self.REC, self.RUN, self.jobs(name=arc, labels=("linux-mi35x-gpu-8",)),
                               lambda _: PASSED_LOG)
        self.assertTrue(v["ok"], v["reasons"])
        v = autofix.verify_run(plan, self.REC, self.RUN, self.jobs(name=arc, labels=("linux-mi300-8gpu-sglang",)),
                               lambda _: PASSED_LOG)
        self.assertIn("ran on", " ".join(v["reasons"]))

    def test_a_partition_that_died_early_does_not_hide_the_pass(self):
        jobs = [{"id": 11, "name": SMALL.replace(", 3)", ", 0)"), "status": "completed",
                 "labels": ["linux-mi300-1gpu-sglang"], "html_url": "https://j/11"}] + self.jobs()
        logs = {7: FAILED_LOG, 11: "2026-11-07T01:00:00Z docker: container exited\n", 10: PASSED_LOG}
        v = autofix.verify_run(self.PLAN, self.REC, self.RUN, jobs, logs.get)
        self.assertTrue(v["ok"], v["reasons"])
        self.assertEqual(v["results"][0]["job_url"], "https://j/10")

    # R10164's re-run (Dec 19): pytest segfaulted in another file before it reached the test.
    R10164_CRASH = "\n".join(f"2026-12-19T06:59:18.6475646Z {line}" for line in (
        "sglang/multimodal_gen/test/unit/test_minimax_h3_vae_fast_path.py::test_batched_decode_matches_eager_on_cpu"
        "[caps1-expected_batches1] OpenBLAS warning: precompiled NUM_THREADS exceeded, adding auxiliary array",
        "Fatal Python error: Segmentation fault", "##[error]Process completed with exit code 245."))

    @staticmethod
    def stopped(*end: str) -> str:
        """A run_suite log that ran another file, then *end*."""
        return "\n".join(f"2026-11-07T01:33:53.4850848Z {line}" for line in
                         ("Begin (0/90):", "python3 /sglang-checkout/test/registered/a/test_other.py", *end))

    def test_a_test_a_crash_timeout_or_cancel_kept_from_running_can_run_again(self):
        for log, conclusion, how in (
            (self.R10164_CRASH, "failure", "Fatal Python error: Segmentation fault"),
            (self.stopped("##[error]The action 'Run diffusion unit tests' has timed out after 30 minutes."), "failure",
             "The action 'Run diffusion unit tests' has timed out after 30 minutes"),
            (self.stopped("##[error]The operation was canceled."), "cancelled", "The operation was canceled"),
            (self.stopped(), "cancelled", "the job was cancelled"),
            (self.stopped("Killed", "##[error]Process completed with exit code 137."), "failure",
             "Process completed with exit code 137"),
            # The multimodal runner exits with pytest's return code: 256 - SIGKILL, with nothing else printed.
            (self.stopped("##[error]Process completed with exit code 247."), "failure", "Process completed with exit code 247"),
            (self.stopped("bash: line 1: 4242 Bus error (core dumped) python3 x.py",
                          "##[error]Process completed with exit code 135."), "failure",
             "bash: line 1: 4242 Bus error (core dumped) python3 x.py"),
            (self.stopped("##[error]The runner has received a shutdown signal. This can happen when the runner service is "
                          "stopped.", "##[error]The operation was canceled."), "failure",
             "The runner has received a shutdown signal"),
            # Before the first test: in the job's setup.
            ("2026-11-07T01:33:53Z Run bash scripts/ci/amd/amd_ci_install_dependency.sh\n"
             "2026-11-07T01:33:54Z ##[error]The operation was canceled.", "cancelled", "The operation was canceled"),
            ("2026-11-07T01:33:54Z ##[error]The action 'Start CI container' has timed out after 30 minutes.", "failure",
             "The action 'Start CI container' has timed out after 30 minutes"),
        ):
            jobs = [{**self.jobs()[0], "conclusion": conclusion}]
            v = autofix.verify_run(self.PLAN, self.REC, self.RUN, jobs, {7: FAILED_LOG, 10: log}.get)
            self.assertEqual((v["ok"], v["inconclusive"], v["not_run"]), (False, True, True), how)
            self.assertEqual(v["cut_short"], [f"`{SMALL.replace(', 3)', ', 5)')}`: {how}"])
        # GitHub keeps no log of a job whose runner was lost, or that was cancelled before it got one.
        for job, how in (({"conclusion": "failure", "runner_name": "arc-1", "steps": []}, "the runner was lost"),
                         ({"conclusion": "cancelled", "runner_name": ""}, "the job was cancelled")):
            jobs = [{**self.jobs()[0], **job}]
            v = autofix.verify_run(self.PLAN, self.REC, self.RUN, jobs, {7: FAILED_LOG, 10: "[Failed to fetch logs: HTTP 404]"}.get)
            self.assertEqual((v["done"], v["not_run"], v["cut_short"]), (True, True, [f"`{jobs[0]['name']}`: {how}"]))

    def test_a_run_again_would_not_change_the_rest(self):
        crash = "\n2026-11-07T01:33:53.4850848Z Fatal Python error: Segmentation fault"
        skipped = ("test_first_chunk_reads_fp8_pool (__main__.TestMiniMaxHD128AsmPrefill.test_first_chunk_reads_fp8_pool)"
                   " ... skipped 'x'")
        job = {**self.jobs()[0], "conclusion": "failure"}
        for jobs, log, not_run, why in (
            # The test did not run, but no job was cut short: it is not in them.
            ([job], self.stopped("##[error]Process completed with exit code 1."), True, "ended on its own"),
            ([{**job, "conclusion": "success"}], self.stopped("Fatal Python error: Segmentation fault"), True, "succeeded"),
            # A crash its suite went on past; the fix's title, which names the crash it fixes.
            ([job], self.stopped("Fatal Python error: Segmentation fault", "Test Summary: 0/1 passed",
                                 "##[error]Process completed with exit code 1."), True, "suite went on"),
            ([job], "2026-11-07T01:33:53Z HEAD is now at abcdef1 [Fix] [AMD] moe: Avoid the Memory access fault by GPU "
                    "and the Segmentation fault in fused_moe\n" + self.stopped("##[error]Process completed with exit code 1."),
             True, "commit subject"),
            # Another runner, a skip, a log that names no result: the same run again changes none of them.
            ([{**job, "labels": ["linux-mi325-1gpu-sglang"]}], self.stopped("Fatal Python error: x"), False, "runner"),
            ([job], ci_log("OK (skipped=1)", skipped) + crash, False, "skip"),
            ([job], ci_log("OK", "") + crash, False, "not named"),
            # The test failed: the fix did, whatever else crashed.
            ([job], FAILED_LOG + crash, False, "failed"),
        ):
            v = autofix.verify_run(self.PLAN, self.REC, self.RUN, jobs, {7: FAILED_LOG, 10: log}.get)
            self.assertEqual((v["ok"], v["not_run"], v["cut_short"]), (False, not_run, []), why)
        self.assertFalse(v["inconclusive"])
        # A job cancelled right after it failed the test, with no other test line: its failure still counts.
        cancelled = {**job, "id": 11, "name": SMALL.replace(", 3)", ", 0)"), "conclusion": "cancelled"}
        failed = ("2026-11-07T01:33:53Z ERROR: test_first_chunk_reads_fp8_pool "
                  "(__main__.TestMiniMaxHD128AsmPrefill.test_first_chunk_reads_fp8_pool)\n"
                  "2026-11-07T01:33:54Z ##[error]The operation was canceled.")
        v = autofix.verify_run(self.PLAN, self.REC, self.RUN, [cancelled], {7: FAILED_LOG, 11: failed}.get)
        self.assertEqual((v["ok"], v["inconclusive"], v["not_run"], v["cut_short"]), (False, False, False, []), v["reasons"])

    def test_a_passing_file_that_names_no_test_is_unknown(self):
        failed = ci_log("FAILED (errors=1, skipped=2)", "ERROR: test_first_chunk_reads_fp8_pool "
                        "(__main__.TestMiniMaxHD128AsmPrefill.test_first_chunk_reads_fp8_pool)")
        # As many skipped as before is no proof: the test may have gone FAILED -> SKIPPED while another
        # went SKIPPED -> PASSED. Nor is a clean `OK`: the fix may have deleted or renamed the test.
        for log in (ci_log("OK (skipped=2)", ""), ci_log("OK", "")):
            v = autofix.verify_run(self.PLAN, self.REC, self.RUN, self.jobs(), {7: failed, 10: log}.get)
            self.assertEqual((v["ok"], v["inconclusive"], v["results"][0]["status"]), (False, True, "unknown"))
        # sglang's unittest logs name no test but mark each one CustomTestCase starts: started, in a
        # file that passed with nothing skipped, it passed. With skips, it may have skipped itself.
        marker = "[CI Test Method] TestMiniMaxHD128AsmPrefill.test_first_chunk_reads_fp8_pool"
        for result, ok in (("OK", True), ("OK (skipped=2)", False)):
            v = autofix.verify_run(self.PLAN, self.REC, self.RUN, self.jobs(), {7: failed, 10: ci_log(result, marker)}.get)
            self.assertEqual(v["ok"], ok, v["reasons"])

    # What sglang's retry() prints before `retry() failed once`: a test method's re-run, or a Hub lookup's.
    TEST_RETRY = ("Traceback (most recent call last):\n  File \"/sglang-checkout/python/sglang/test/test_utils.py\", "
                  "line 2534, in _callTestMethod\nAssertionError: x\n"
                  "retry() failed once (0th try, maximum 1 retries). Will delay 2.00s and retry. Error: x")
    HUB_RETRY = ("Traceback (most recent call last):\n  File \"/sglang-checkout/python/sglang/srt/configs/model_config.py\", "
                 "line 2312, in <lambda>\nHTTPError: 429\nretry() failed once (0th try, maximum 2 retries).")

    def test_a_pass_after_an_in_process_retry_is_not_a_pass(self):
        # sglang's CustomTestCase re-runs a failed method in the same process; its line still says `ok`.
        line = ("test_first_chunk_reads_fp8_pool (__main__.TestMiniMaxHD128AsmPrefill.test_first_chunk_reads_fp8_pool) ... "
                f"[CI Test Method] TestMiniMaxHD128AsmPrefill.test_first_chunk_reads_fp8_pool\n{self.TEST_RETRY}\nok")
        v = autofix.verify_run(self.PLAN, self.REC, self.RUN, self.jobs(), lambda _: ci_log("OK", line))
        self.assertFalse(v["ok"])
        self.assertEqual(v["results"][0]["status"], "passed after a retry")
        # Another test's retry is not this one's.
        other = f"test_other (__main__.TestMiniMaxHD128AsmPrefill.test_other) ... \n{self.TEST_RETRY}\nok\n{PASSED_LINE}"
        log = ci_log("OK", other)
        self.assertTrue(autofix.verify_run(self.PLAN, self.REC, self.RUN, self.jobs(), lambda _: log)["ok"])
        # Nor is a Hub lookup's, in setUpClass or in the test's own server launch.
        marker = "[CI Test Method] TestMiniMaxHD128AsmPrefill.test_first_chunk_reads_fp8_pool"
        for text in (f"{self.HUB_RETRY}\n{PASSED_LINE}", f"{marker}\n{self.HUB_RETRY}"):
            log = ci_log("OK", text)
            self.assertTrue(autofix.verify_run(self.PLAN, self.REC, self.RUN, self.jobs(), lambda _: log)["ok"])
        # A job that passed the test only on a retry, even with no line naming it, outweighs another's pass.
        jobs = self.jobs() + [{**self.jobs()[0], "id": 11, "html_url": "https://j/11"}]
        v = autofix.verify_run(self.PLAN, self.REC, self.RUN, jobs,
                               {7: FAILED_LOG, 10: PASSED_LOG, 11: ci_log("OK", "", retried=True)}.get)
        self.assertFalse(v["ok"])

    def test_a_marker_proves_a_pass_only_in_a_clean_file(self):
        marker = "[CI Test Method] TestMiniMaxHD128AsmPrefill.test_first_chunk_reads_fp8_pool"
        log = ci_log("OK (expected failures=1)", marker)
        self.assertFalse(autofix.verify_run(self.PLAN, self.REC, self.RUN, self.jobs(), lambda _: log)["ok"])
        # A test's own output that counts something skipped is not the file's result.
        log = ci_log("OK", f"{marker}\n0 skipped (total 3)\n2 skipped (total 5)")
        self.assertTrue(autofix.verify_run(self.PLAN, self.REC, self.RUN, self.jobs(), lambda _: log)["ok"])
        # setUpClass passed when a test of its class started; a file's OK alone does not say the class ran.
        plan = {**self.PLAN, "tests": [[TEST_FILE, "TestMiniMaxHD128AsmPrefill.setUpClass"]]}
        for line, ok in ((marker, True), ("[CI Test Method] TestOther.test_y", False)):
            v = autofix.verify_run(plan, self.REC, self.RUN, self.jobs(), lambda _: ci_log("OK (skipped=1)", line))
            self.assertEqual(v["ok"], ok, v["reasons"])

    def test_a_retry_after_the_test_ended_is_not_its_own(self):
        # The next class's setUpClass launches a server and retries a Hub lookup after this test's `ok`.
        log = ci_log("OK", f"{PASSED_LINE}\n{self.TEST_RETRY}")
        self.assertTrue(autofix.verify_run(self.PLAN, self.REC, self.RUN, self.jobs(), lambda _: log)["ok"])
        # A marker naming the running test keeps its parameter.
        f = "test/registered/unit/test_p.py"
        lines = [f"{f}::TestX::test_x[p]", "[CI Test Method] TestX.test_x", *self.TEST_RETRY.splitlines(), "PASSED"]
        self.assertTrue(af_ci._retried_in(lines, "TestX::test_x[p]", f))

    def test_a_retry_on_the_tests_own_line_counts(self):
        line = PASSED_LINE.replace("... ok", f"... {self.TEST_RETRY}\nok")
        v = autofix.verify_run(self.PLAN, self.REC, self.RUN, self.jobs(), lambda _: ci_log("OK", line))
        self.assertEqual(v["results"][0]["status"], "passed after a retry")

    def test_a_shown_pass_beats_an_unnamed_one_whatever_the_job_order(self):
        jobs = self.jobs() + [{**self.jobs()[0], "id": 11, "html_url": "https://j/11"}]
        for logs in ({7: FAILED_LOG, 10: ci_log("OK", ""), 11: PASSED_LOG},
                     {7: FAILED_LOG, 10: PASSED_LOG, 11: ci_log("OK", "")}):
            self.assertTrue(autofix.verify_run(self.PLAN, self.REC, self.RUN, jobs, logs.get)["ok"])

    def test_another_job_that_failed_the_test_outweighs_a_pass(self):
        jobs = self.jobs() + [{**self.jobs()[0], "id": 11, "html_url": "https://j/11"}]
        v = autofix.verify_run(self.PLAN, self.REC, self.RUN, jobs, {7: FAILED_LOG, 10: PASSED_LOG, 11: FAILED_LOG}.get)
        self.assertEqual((v["ok"], v["inconclusive"], v["results"][0]["status"]), (False, False, "failed"))
        v = autofix.verify_run(self.PLAN, self.REC, self.RUN, jobs,
                               {7: FAILED_LOG, 10: PASSED_LOG, 11: ci_log("OK", PASSED_LINE, retried=True)}.get)
        self.assertEqual((v["ok"], v["results"][0]["status"]), (False, "passed after a retry"))

    def test_each_case_that_failed_must_pass(self):
        f, fn = "test/registered/unit/test_p.py", "test_x"
        plan = {**self.PLAN, "tests": [[f, fn]], "jobs": [{**self.PLAN["jobs"][0], "tests": [[f, fn]]}]}

        def log(*lines):
            return "\n".join(["Begin (1/2):", f"python3 /sglang-checkout/{f}", *lines,
                              "=== 2 passed in 1.0s ===", "End (1/2):"])
        failed = log(f"{f}::test_x[a] FAILED", f"{f}::test_x[b] FAILED", f"{f}::test_x[c] SKIPPED")
        for now, status in ((log(f"{f}::test_x[a] PASSED", f"{f}::test_x[b] PASSED", f"{f}::test_x[c] SKIPPED"), "passed"),
                            (log(f"{f}::test_x[a] PASSED", f"{f}::test_x[b] SKIPPED"), "skipped"),
                            (log(f"{f}::test_x[a] PASSED"), "unknown")):
            v = autofix.verify_run(plan, self.REC, self.RUN, self.jobs(), {7: failed, 10: now}.get)
            self.assertEqual(v["results"][0]["status"], status, v["reasons"])
            self.assertEqual(v["ok"], status == "passed")
        # A case that failed before and is skipped now is reported as skipped, the result the next attempt reads.
        rec = {**self.REC, "fix": {"fix_kind": "workaround"}}
        v = autofix.verify_run(plan, rec, self.RUN, self.jobs(), {7: failed, 10: log(f"{f}::test_x[a] SKIPPED")}.get)
        self.assertEqual((v["ok"], v["results"][0]["status"]), (False, "skipped"))
        # Cases that failed in different jobs of the failing run all count.
        plan2 = {**plan, "jobs": plan["jobs"] + [{**plan["jobs"][0], "job_id": 8}]}
        logs = {7: log(f"{f}::test_x[a] FAILED"), 8: log(f"{f}::test_x[b] FAILED"),
                10: log(f"{f}::test_x[a] PASSED", f"{f}::test_x[b] SKIPPED")}
        self.assertFalse(autofix.verify_run(plan2, self.REC, self.RUN, self.jobs(), logs.get)["ok"])
        # A case that failed only in the failing job's first attempt failed too.
        retried = log(f"{f}::test_x[a] FAILED") + "\n" + log(f"{f}::test_x[a] SKIPPED", f"{f}::test_x[b] FAILED")
        v = autofix.verify_run(plan, self.REC, self.RUN, self.jobs(), {7: retried, 10: log(f"{f}::test_x[b] PASSED")}.get)
        self.assertEqual(v["results"][0]["status"], "unknown")
        # A test that failed whole and is parametrized now: every case named now must pass.
        v = autofix.verify_run(plan, self.REC, self.RUN, self.jobs(), {7: log(f"{f}::test_x FAILED"),
                               10: log(f"{f}::test_x[a] PASSED", f"{f}::test_x[b] SKIPPED")}.get)
        self.assertEqual((v["ok"], v["inconclusive"]), (False, True))
        # A failing log that expired: the cases that failed are not known.
        logs[8], logs[10] = "[Failed to fetch logs for job 8]", log(f"{f}::test_x[a] PASSED")
        v = autofix.verify_run(plan2, self.REC, self.RUN, self.jobs(), logs.get)
        self.assertEqual((v["done"], v["ok"], v["inconclusive"]), (True, False, True))
        # With no failing case known, a skipped case leaves it unknown.
        plan["jobs"] = [{**plan["jobs"][0], "tests": []}]
        v = autofix.verify_run(plan, self.REC, self.RUN, self.jobs(),
                               lambda i: log(f"{f}::test_x[a] PASSED", f"{f}::test_x[b] SKIPPED") if i == 10 else "")
        self.assertEqual((v["ok"], v["inconclusive"]), (False, True))

    def test_one_jobs_pass_hides_no_other_jobs_skip(self):
        passed, skipped = PASSED_LOG, ci_log("OK (skipped=1)", PASSED_LINE.replace("... ok", "... skipped 'x'"))
        jobs = self.jobs()
        jobs.append({**jobs[0], "id": jobs[0]["id"] + 100})
        v = autofix.verify_run(self.PLAN, self.REC, self.RUN, jobs,
                               lambda i: skipped if i == jobs[-1]["id"] else passed)
        self.assertFalse(v["ok"])

    def test_a_skip_never_passes(self):
        line = "test_first_chunk_reads_fp8_pool (__main__.TestMiniMaxHD128AsmPrefill.test_first_chunk_reads_fp8_pool) ... skipped 'x'"
        log = ci_log("OK (skipped=1)", line)
        for kind in ("root-cause", "workaround"):
            rec = {**self.REC, "fix": {"fix_kind": kind}}
            self.assertFalse(autofix.verify_run(self.PLAN, rec, self.RUN, self.jobs(), lambda _: log)["ok"], kind)


class ModeOffTest(unittest.TestCase):
    def test_off_reads_and_writes_nothing(self):
        boom = mock.Mock(side_effect=AssertionError("no GitHub access with AUTOFIX_MODE=off"))
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.multiple(autofix, find_issue=boom, post_comment=boom, update_comment=boom,
                                    load_problems=boom, ensure_sglang_repo=boom, start_attempt=boom,
                                    push_and_dispatch=boom):
            gh = mock.Mock(side_effect=AssertionError)
            self.assertEqual(autofix.fix_phase("t", "o/r", "off", 3, gh, Path(tmp)), 0)
            self.assertEqual(autofix.publish_phase("t", "o/r", "off", 3, gh, Path(tmp)), 0)
            self.assertEqual(list(Path(tmp).iterdir()), [])

    def test_mode_defaults_to_off(self):
        self.assertEqual(af_config.DEFAULT_MODE, "off")
        self.assertEqual(autofix.MODES, ("off", "live"))

    def test_the_script_runs_from_the_command_line(self):
        # The workflow runs the file; a lost `__main__` guard once made it exit 0 doing nothing.
        for phase in ("fix", "publish"):
            r = subprocess.run([sys.executable, str(ROOT / "scripts" / "autofix.py"), phase, "--bot-repo", "o/r"],
                               capture_output=True, text=True, timeout=60,
                               env={**os.environ, "GH_PAT": "x", "AUTOFIX_MODE": "off", "AUTOFIX_TOKEN": ""})
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("AUTOFIX_MODE=off; nothing to do", r.stdout + r.stderr, phase)

    def test_the_switch(self):
        for value, mode in ((None, "off"), ("", "off"), ("LIVE", "live"), (" live ", "live"), ("on", "off"),
                            ("dry-run", "off")):
            env = {} if value is None else {"AUTOFIX_MODE": value}
            with mock.patch.dict(os.environ, env, clear=True):
                self.assertEqual(af_config.mode_from_env(), mode, value)
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(af_config.max_per_hour_from_env(), 3)

    def test_the_fix_job_refuses_the_write_token(self):
        env = {"GH_PAT": "ro", "AUTOFIX_TOKEN": "push", "AUTOFIX_MODE": "live"}
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(sys, "argv", ["autofix.py", "fix", "--bot-repo", "o/r"]), \
                mock.patch.object(autofix, "fix_phase", side_effect=AssertionError("must not start")):
            self.assertEqual(autofix.main(), 1)


class TickTest(unittest.TestCase):
    def test_a_workaround_dispatched_before_the_policy_is_not_opened(self):
        entry = {"status": "dispatched", "updated": NOW.isoformat(), "pushed": ["bingxche/autofix-r1-x"],
                 "plan": {"tests": []}, "attempt": {"branch": "bingxche/autofix-r1-x", "head_sha": "abc",
                                                    "fix": {"fix_kind": "workaround"}}}
        opened = {"state": "open", "html_url": "https://github.com/sgl-project/sglang/pull/9"}
        # No PR: given up, branch deleted. An open one (at any head): kept. A closed one: given up, branch kept.
        for prs, status, deleted in (([], "gave-up", 1), ([opened], "opened", 0), ([{"state": "closed"}], "gave-up", 0)):
            state = autofix.new_day_state({}, "2026-12-17", NOW)
            state["problems"]["R1"] = e = json.loads(json.dumps(entry))
            gh = mock.Mock()
            gh.prs_for_branch.return_value = prs
            with mock.patch.object(autofix, "poll_dispatched") as poll:
                autofix.check_dispatched("R1", e, gh, state, NOW, TEMPLATE)
            poll.assert_not_called()  # no PR is opened from it, whatever its GPU run says
            self.assertEqual((e["status"], gh.delete_branch.call_count), (status, deleted))
            # A branch a PR used stays (the publish job deletes what `pushed` lists), so people can reopen it.
            if prs:
                self.assertNotIn("pushed", e)
        # One labelled root-cause whose recorded diff skips a test is a workaround too.
        e = json.loads(json.dumps(entry))
        e["attempt"]["fix"]["fix_kind"] = "root-cause"
        e["attempt"]["diff"] = ("diff --git a/test/registered/a/test_x.py b/test/registered/a/test_x.py\n--- a/x\n+++ b/x\n"
                                "@@ -1 +1 @@\n+@unittest.skipIf(is_hip(), 'x')\n")
        state = autofix.new_day_state({}, "2026-12-17", NOW)
        state["problems"]["R1"] = e
        gh = mock.Mock()
        gh.prs_for_branch.return_value = []
        with mock.patch.object(autofix, "poll_dispatched") as poll:
            autofix.check_dispatched("R1", e, gh, state, NOW, TEMPLATE)
        poll.assert_not_called()
        self.assertEqual(e["status"], "gave-up")

    def test_a_fix_dispatched_before_the_gpt_review_bound_opens_only_with_its_pass(self):
        entry = {"status": "dispatched", "updated": NOW.isoformat(), "attempts": 1, "pushed": ["bingxche/autofix-r1-x"],
                 "plan": {"tests": []}, "attempt": {"branch": "bingxche/autofix-r1-x", "head_sha": "abc",
                                                    "fix": {"fix_kind": "root-cause"}, "checks": {"review": "PASS"}}}
        for shadow, opens in (({}, False), ({"1": {"verdict": "FAIL"}}, False), ({"1": {"error": "TimeoutError"}}, False),
                              ({"1": {"verdict": "PASS"}}, True)):
            state = autofix.new_day_state({}, "2026-12-17", NOW)
            state["problems"]["R1"] = e = {**json.loads(json.dumps(entry)), "shadow": shadow}
            gh = mock.Mock()
            gh.prs_for_branch.return_value = []
            with mock.patch.object(autofix, "poll_dispatched", return_value=("waiting", {})) as poll:
                autofix.check_dispatched("R1", e, gh, state, NOW, TEMPLATE)
            self.assertEqual((poll.called, e["status"]), (opens, "dispatched" if opens else "gave-up"), shadow)
        # Today's attempts carry the GPT review's PASS in their checks.
        state = autofix.new_day_state({}, "2026-12-18", NOW)
        state["problems"]["R1"] = e = json.loads(json.dumps(entry))
        e["attempt"]["checks"]["gpt_review"] = "PASS"
        with mock.patch.object(autofix, "poll_dispatched", return_value=("waiting", {})) as poll:
            autofix.check_dispatched("R1", e, mock.Mock(), state, NOW, TEMPLATE)
        poll.assert_called_once()

    def test_a_pr_closed_unmerged_gives_the_problem_up(self):
        pr_url = "https://github.com/sgl-project/sglang/pull/58122"
        for pr, status in (({"state": "closed", "merged_at": None}, "gave-up"),
                           ({"state": "closed", "merged_at": "2026-12-17T10:00:00Z"}, "opened"),
                           ({"state": "open", "merged_at": None}, "opened"), (None, "opened")):
            state = autofix.new_day_state({}, "2026-12-18", NOW)
            state["problems"]["R708"] = e = {"name": "x", "attempts": 1, "status": "opened", "pr": pr_url,
                                             "updated": NOW.isoformat()}
            gh = mock.Mock()
            gh.pull.return_value = pr
            autofix.check_opened("R708", e, gh, state, NOW)
            self.assertEqual((e["status"], e.get("merged_at")), (status, (pr or {}).get("merged_at")), pr)
            gh.pull.assert_called_once_with(58122)
        # Given up with the PR named with its repo (a bare #N links to this repo's own), in the day's log.
        self.assertEqual((state["events"], e.get("reason")), ([], None))
        state["problems"]["R708"] = e = {"name": "x", "attempts": 1, "status": "opened", "pr": pr_url,
                                         "updated": NOW.isoformat()}
        gh = mock.Mock(**{"pull.return_value": {"state": "closed", "merged_at": None}})
        autofix.check_opened("R708", e, gh, state, NOW)
        link = "[sglang#58122](https://redirect.github.com/sgl-project/sglang/pull/58122)"
        self.assertEqual((e["reason"], state["events"][-1]["event"]),
                         (f"PR {link} closed unmerged", f"PR {link} closed unmerged; gave up"))
        # The log's table says so too, not only the day's decisions (which a long day trims).
        state["date"] = NOW.strftime("%Y-%m-%d")
        self.assertIn(f"| ❌ gave up | 1 | PR {link} closed unmerged |", autofix.render_log_comment(state, "live", 3, NOW))
        # An sgl-amd-mono PR is read in its repo; a PR that cannot be read now is read next tick, quietly.
        mono = {"name": "x", "attempts": 1, "status": "opened",  # no "repo": the URL names it
                "pr": "https://github.com/sgl-project/sgl-amd-mono/pull/337", "updated": NOW.isoformat()}
        gh = mock.Mock()
        gh.at.return_value.pull.side_effect = requests.HTTPError("403 rate limit")
        events = len(state["events"])
        autofix.check_opened("R9", mono, gh, state, NOW)
        gh.at.assert_called_once_with("sgl-project/sgl-amd-mono")
        gh.at.return_value.pull.assert_called_once_with(337)
        self.assertEqual((mono["status"], len(state["events"])), ("opened", events))
        # Each publish job reads its opened problems.
        state = autofix.new_day_state({}, "2026-12-18", NOW)
        state["problems"]["R708"] = {"name": "x", "attempts": 1, "status": "opened", "pr": pr_url,
                                     "updated": NOW.isoformat()}
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.multiple(autofix, find_log_comment=mock.Mock(return_value=None), ensure_sglang_repo=mock.Mock(),
                                    pr_template=mock.Mock(return_value=TEMPLATE), post_comment=mock.Mock(return_value={}),
                                    get_issue_comments=mock.Mock(return_value=[]), check_opened=mock.Mock(),
                                    update_open_prs=mock.Mock(return_value=None)):
            autofix.save_handoff(Path(tmp), 5, state)
            autofix.publish_phase("t", "o/r", "live", 3, mock.Mock(), Path(tmp), NOW)
            self.assertEqual(autofix.check_opened.call_args.args[0], "R708")
        # A merged PR is not read again.
        merged = {"name": "x", "attempts": 1, "status": "opened", "pr": pr_url, "merged_at": "2026-12-17T10:00:00Z"}
        gh = mock.Mock()
        autofix.check_opened("R708", merged, gh, state, NOW)
        gh.pull.assert_not_called()

    def test_the_audit_judges_workarounds_by_the_rules_of_their_day(self):
        import autofix_audit
        files = [{"filename": "test/registered/a/test_x.py", "patch": "@@ -1 +1 @@\n+@unittest.skipIf(is_hip(), 'x')"}]
        pr = {"number": 1, "title": "[Test] [AMD] x: Skip y when z", "body": "### Workaround\n", "labels": [],
              "created_at": "2026-12-10T00:00:00Z"}
        old = autofix_audit.audit_pr_text(pr, files, TEMPLATE, False, "workaround")
        self.assertFalse([x for x in old if "no longer opens" in x])
        new = autofix_audit.audit_pr_text({**pr, "created_at": "2026-12-18T00:00:00Z"}, files, TEMPLATE, False)
        self.assertTrue([x for x in new if "no longer opens" in x])

    """Live ticks end to end, every GitHub and agent call faked: fix job, publish job, then the PR."""

    def test_fix_then_publish_then_open_the_pr(self):
        posted, updated = [], []
        p = plan("R386", 2, "2026-11-08")
        p.update(tests=[[TEST_FILE, TEST_FUNC]], jobs=VerifyRunTest.PLAN["jobs"],
                 recipe={**VerifyRunTest.PLAN["recipe"], "inputs": {"target_stage": "x"}},
                 first_fail=None, failing_runs=2)
        record = {"branch": "bingxche/autofix-r386-x", "base_sha": "base", "fix": fix_report(),
                  "title": "[Fix] [AMD] attention: x", "message": "m", "patch": b"diff --git a/x b/x\r\n\xff",
                  "diff": "d", "checks": {"pre_commit": True, "review": "PASS", "gpt_review": "PASS"}}
        gh = mock.Mock()
        common = dict(
            find_issue=mock.Mock(return_value=5), ensure_sglang_repo=mock.Mock(), ensure_source_repo=mock.Mock(),
            find_log_comment=mock.Mock(return_value=None),
            workflow_yaml_at=mock.Mock(return_value=YAMLS.get), pr_template=mock.Mock(return_value=TEMPLATE),
            post_comment=mock.Mock(side_effect=lambda t, r, n, body: posted.append(body) or {"id": 1}),
            update_comment=mock.Mock(side_effect=lambda t, r, i, body: updated.append(body) or {"id": i}),
            get_issue_comments=mock.Mock(return_value=[]), update_open_prs=mock.Mock(return_value=None),
        )
        start = mock.Mock(return_value=autofix.AttemptResult("ready", record=record))
        with tempfile.TemporaryDirectory() as tmp:
            handoff = Path(tmp)
            # The fix job: one problem starts, its patch is handed over, nothing is written to GitHub.
            with mock.patch.multiple(autofix, read_state=mock.Mock(return_value=({}, None)),
                                     load_problems=mock.Mock(return_value=[problem()]),
                                     build_plan=mock.Mock(return_value=(p, "")), start_attempt=start, **common):
                autofix.fix_phase("t", "o/r", "live", 3, gh, handoff, NOW)
            self.assertEqual((posted, updated), ([], []))
            # Byte for byte: CRLF and non-UTF-8 text survive the handover.
            self.assertEqual(autofix.patch_path(handoff, "R386").read_bytes(), record["patch"])
            data = json.loads((handoff / autofix.STATE_FILE).read_text())
            self.assertEqual(data["state"]["problems"]["R386"]["status"], "ready")
            self.assertNotIn("patch", data["state"]["problems"]["R386"]["attempt"])

            # The publish job: pushes the patch and dispatches the job.
            pushed = mock.Mock(side_effect=lambda plan, rec, patch, gh: rec.update(
                head_sha="abc", dispatched_at=NOW.isoformat()) or True)
            with mock.patch.multiple(autofix, push_and_dispatch=pushed, **common):
                autofix.publish_phase("t", "o/r", "live", 3, gh, handoff, NOW)
            self.assertEqual(pushed.call_args.args[2], record["patch"])
            state = af_state.load_state(posted[-1])
            self.assertEqual(state["problems"]["R386"]["status"], "dispatched")
            self.assertEqual([e["id"] for e in state["entered"]], ["R386"])

        # An hour later the run passed: the next publish job opens the PR.
        gh.pr_for_branch.return_value = None
        gh.create_pr.return_value = {"number": 49001, "html_url": "https://github.com/sgl-project/sglang/pull/49001"}
        verified = {"done": True, "ok": True, "reasons": [], "results": [], "run_url": "r", "run_id": 9}
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.multiple(autofix, read_state=mock.Mock(return_value=(state, {"id": 1})),
                                    poll_dispatched=mock.Mock(return_value=("verified", verified)),
                                    find_fix_pr=mock.Mock(return_value=None),
                                    newest_failure=mock.Mock(return_value=None), **common):
            autofix.publish_phase("t", "o/r", "live", 3, gh, Path(tmp), NOW + timedelta(hours=1))
        state = af_state.load_state(updated[-1])
        self.assertEqual(state["problems"]["R386"]["status"], "opened")
        title, body, branch = gh.create_pr.call_args.args
        self.assertEqual(branch, "bingxche/autofix-r386-x")
        self.assertIn("## Test plan", body)
        self.assertEqual(start.call_count, 1)

    def test_a_stalled_fix_pr_that_merged_meanwhile_comes_first(self):
        gh = mock.Mock()
        gh.pr_for_branch.return_value = None
        gh.pull.return_value = {"number": 48701, "state": "closed", "merged_at": "2026-11-09T15:00:00Z"}
        state = autofix.new_day_state({}, "2026-11-09", NOW)
        entry = {"name": "x", "attempts": 1, "status": "dispatched", "updated": NOW.isoformat(),
                 "pushed": ["bingxche/autofix-r1-x"], "plan": {"tests": [], "stalled_fix_prs": [48701]},
                 "attempt": {"branch": "bingxche/autofix-r1-x", "head_sha": "a", "checks": {"gpt_review": "PASS"}, "dispatched_at": NOW.isoformat()}}
        state["problems"]["R1"] = entry
        verified = {"done": True, "ok": True, "reasons": [], "results": []}
        opened = mock.Mock()
        with mock.patch.multiple(autofix, poll_dispatched=mock.Mock(return_value=("verified", verified)),
                                 find_fix_pr=mock.Mock(return_value=None), open_pr=opened):
            autofix.check_dispatched("R1", entry, gh, state, NOW, TEMPLATE)
        self.assertEqual((entry["status"], entry["reason"]), ("gave-up", "#48701 came first"))
        opened.assert_not_called()
        gh.delete_branch.assert_called_once_with("bingxche/autofix-r1-x")

    def test_a_fix_pr_opened_during_the_attempt_comes_first_however_old(self):
        # Planned 3 days ago; a person's fix PR was opened 2 days ago and is still open.
        planned = NOW - timedelta(days=3)
        gh = FakeGitHub([], fix_prs=[49100], fix_pr_age=timedelta(days=2))
        gh.pr_for_branch = mock.Mock(return_value=None)
        gh.delete_branch = mock.Mock()
        state = autofix.new_day_state({}, "2026-11-09", NOW)
        entry = {"name": "x", "attempts": 1, "status": "dispatched", "updated": NOW.isoformat(),
                 "pushed": ["bingxche/autofix-r1-x"],
                 "plan": {"tests": [[TEST_FILE, TEST_FUNC]], "last_pass": {"at": "2026-11-05T01:00:00Z"}},
                 "attempt": {"branch": "bingxche/autofix-r1-x", "head_sha": "a", "checks": {"gpt_review": "PASS"}, "dispatched_at": planned.isoformat()}}
        state["problems"]["R1"] = entry
        verified = {"done": True, "ok": True, "reasons": [], "results": []}
        with mock.patch.multiple(autofix, poll_dispatched=mock.Mock(return_value=("verified", verified)),
                                 open_pr=mock.Mock()):
            autofix.check_dispatched("R1", entry, gh, state, NOW, TEMPLATE)
        self.assertEqual((entry["status"], entry["reason"]), ("gave-up", "#49100 came first"))

    def test_an_unreadable_stalled_pr_waits_for_the_next_tick(self):
        gh = mock.Mock()
        gh.pr_for_branch.return_value = None
        gh.pull.return_value = None
        state = autofix.new_day_state({}, "2026-11-09", NOW)
        entry = {"name": "x", "attempts": 1, "status": "dispatched", "updated": NOW.isoformat(),
                 "plan": {"tests": [], "stalled_fix_prs": [48701]},
                 "attempt": {"branch": "bingxche/autofix-r1-x", "head_sha": "a", "checks": {"gpt_review": "PASS"}, "dispatched_at": NOW.isoformat()}}
        state["problems"]["R1"] = entry
        verified = {"done": True, "ok": True, "reasons": [], "results": []}
        opened = mock.Mock()
        with mock.patch.multiple(autofix, poll_dispatched=mock.Mock(return_value=("verified", verified)),
                                 find_fix_pr=mock.Mock(return_value=None), open_pr=opened):
            autofix.check_dispatched("R1", entry, gh, state, NOW, TEMPLATE)
        opened.assert_not_called()
        self.assertEqual(entry["status"], "dispatched")

    def test_a_stalled_pr_closed_meanwhile_is_not_linked(self):
        gh = mock.Mock()
        gh.pr_for_branch.return_value = None
        gh.pull.side_effect = lambda n: {"number": n, "state": "closed" if n == 48701 else "open", "merged_at": None}
        state = autofix.new_day_state({}, "2026-11-09", NOW)
        plan = {"tests": [], "stalled_fix_prs": [48701, 48702]}
        entry = {"name": "x", "attempts": 1, "status": "dispatched", "updated": NOW.isoformat(), "plan": plan,
                 "attempt": {"branch": "bingxche/autofix-r1-x", "head_sha": "a", "checks": {"gpt_review": "PASS"}, "dispatched_at": NOW.isoformat()}}
        state["problems"]["R1"] = entry
        verified = {"done": True, "ok": True, "reasons": [], "results": []}
        opened = mock.Mock(return_value={"html_url": "https://github.com/sgl-project/sglang/pull/1"})
        with mock.patch.multiple(autofix, poll_dispatched=mock.Mock(return_value=("verified", verified)),
                                 find_fix_pr=mock.Mock(return_value=None), open_pr=opened):
            autofix.check_dispatched("R1", entry, gh, state, NOW, TEMPLATE)
        self.assertEqual(opened.call_args.args[0]["stalled_fix_prs"], [48702])

    def test_failed_gpu_run_retries_then_gives_up(self):
        gh = mock.Mock()
        state = autofix.new_day_state({}, "2026-11-09", NOW)
        entry = {"name": "x", "attempts": 1, "status": "dispatched", "updated": NOW.isoformat(),
                 "pushed": ["bingxche/autofix-r1-x"],
                 "plan": {"tests": []}, "attempt": {"branch": "bingxche/autofix-r1-x", "head_sha": "a", "checks": {"gpt_review": "PASS"}, "diff": ""}}
        state["problems"]["R1"] = entry
        failed = {"done": True, "ok": False, "reasons": ["`t.py::f` failed"], "results": []}
        with mock.patch.object(autofix, "poll_dispatched", return_value=("failed", failed)):
            autofix.check_dispatched("R1", entry, gh, state, NOW, TEMPLATE)
            self.assertEqual(entry["status"], "retry")
            self.assertIn("the GPU re-run failed", entry["previous"])
            gh.delete_branch.assert_not_called()
            entry.update(status="dispatched", attempts=2)
            autofix.check_dispatched("R1", entry, gh, state, NOW, TEMPLATE)
        self.assertEqual(entry["status"], "gave-up")
        self.assertTrue(entry["reason"].startswith("GPU check failed: "), entry["reason"])
        gh.delete_branch.assert_called_once_with("bingxche/autofix-r1-x")
        gh.dispatch.assert_not_called()
        self.assertNotIn("plan", entry)

    ARC = {"workflow": "pr-test-amd.yml", "inputs": {"target_stage": "x"}}
    # R10164 (Dec 19): both reviewers passed the fix; partition 1 segfaulted in another file before the test.
    STOPPED = {"done": True, "ok": False, "inconclusive": True, "not_run": True, "results": [], "run_url": "r",
               "reasons": [f"`{TEST_FILE}` did not run"], "cut_short": ["`x (1)`: Fatal Python error: Segmentation fault"]}

    def dispatched(self, attempts: int, plan: dict | None = None) -> dict:
        return {"name": "x", "attempts": attempts, "status": "dispatched", "updated": NOW.isoformat(), "run_id": 9,
                "run_url": "r", "pushed": ["bingxche/autofix-r1-x"],
                "plan": plan or {"tests": [[TEST_FILE, TEST_FUNC]], "recipe": dict(self.ARC)},
                "attempt": {"branch": "bingxche/autofix-r1-x", "head_sha": SHA, "checks": {"gpt_review": "PASS"},
                            "diff": "", "dispatched_at": NOW.isoformat()}}

    def test_a_run_cut_short_before_the_tests_runs_the_same_fix_once_more(self):
        gh = mock.Mock()
        state = autofix.new_day_state({}, "2026-12-19", NOW)
        state["problems"]["R1"] = entry = self.dispatched(2)
        with mock.patch.object(autofix, "poll_dispatched", return_value=("failed", self.STOPPED)):
            autofix.check_dispatched("R1", entry, gh, state, NOW, TEMPLATE)
            # The same commit on the same recipe: no agent ran and no attempt was used.
            gh.dispatch.assert_called_once_with("bingxche/autofix-r1-x", SHA, self.ARC)
            self.assertEqual((entry["status"], entry["attempts"], entry["run_id"], entry["attempt"]["reran"]),
                             ("dispatched", 2, None, True))
            self.assertEqual(state["events"][-1]["event"],
                             "the GPU run stopped before the tests ran; running the same fix again")
            self.assertEqual(state["events"][-1]["detail"], "r: `x (1)`: Fatal Python error: Segmentation fault; "
                                                            f"`{TEST_FILE}` did not run")
            # Cut short again: the attempt ends as not reached, not as a failed fix.
            autofix.check_dispatched("R1", entry, gh, state, NOW, TEMPLATE)
        gh.dispatch.assert_called_once()
        self.assertEqual(entry["status"], "gave-up")
        self.assertEqual(entry["reason"], "GPU run did not reach the tests: `x (1)`: Fatal Python error: Segmentation fault; "
                                          f"`{TEST_FILE}` did not run")
        # With an attempt left, the next agent reads that its fix was not reached.
        state["problems"]["R1"] = entry = self.dispatched(1)
        entry["attempt"]["reran"] = True
        with mock.patch.object(autofix, "poll_dispatched", return_value=("failed", self.STOPPED)):
            autofix.check_dispatched("R1", entry, gh, state, NOW, TEMPLATE)
        self.assertEqual(entry["status"], "retry")
        self.assertIn("# Previous attempt: the GPU re-run did not reach the tests", entry["previous"])
        self.assertIn("- `x (1)`: Fatal Python error: Segmentation fault", entry["previous"])

    def test_only_a_run_cut_short_runs_again(self):
        # Did not run with no job cut short (the test is not in them), or another runner, a skip, a log that
        # names no result: a run again would not change it. A failure is the fix's.
        for v, what in (({**self.STOPPED, "cut_short": []}, "GPU run did not reach the tests"),
                        ({**self.STOPPED, "not_run": False, "cut_short": [], "reasons": ["`x` ran on y"]}, "GPU check failed"),
                        ({**self.STOPPED, "inconclusive": False, "not_run": False, "cut_short": [],
                          "reasons": [f"`{TEST_FILE}::{TEST_FUNC}` failed"]}, "GPU check failed")):
            gh = mock.Mock()
            state = autofix.new_day_state({}, "2026-12-19", NOW)
            state["problems"]["R1"] = entry = self.dispatched(2)
            with mock.patch.object(autofix, "poll_dispatched", return_value=("failed", v)):
                autofix.check_dispatched("R1", entry, gh, state, NOW, TEMPLATE)
            gh.dispatch.assert_not_called()
            self.assertEqual(entry["status"], "gave-up")
            self.assertTrue(entry["reason"].startswith(what + ": "), entry["reason"])

    def test_crusoe_falls_back_to_arc_first_then_arc_runs_again_once(self):
        gh = mock.Mock()
        crusoe = {"workflow": "test-amd-mi35x-spur.yml", "inputs": {}, "dispatch_ref": "main", "ref_input": "ref"}
        state = autofix.new_day_state({}, "2026-12-19", NOW)
        state["problems"]["R1"] = entry = self.dispatched(
            2, {"tests": [[TEST_FILE, TEST_FUNC]], "recipe": crusoe, "fallback_recipe": dict(self.ARC)})
        with mock.patch.object(autofix, "poll_dispatched", return_value=("failed", self.STOPPED)):
            for _ in range(3):
                autofix.check_dispatched("R1", entry, gh, state, NOW, TEMPLATE)
        self.assertEqual([c.args[2] for c in gh.dispatch.call_args_list], [self.ARC, self.ARC])
        self.assertEqual([e["event"] for e in state["events"]][:2],
                         ["the Crusoe run could not tell; re-running the job on ARC",
                          "the GPU run stopped before the tests ran; running the same fix again"])
        self.assertEqual(entry["status"], "gave-up")

    def test_a_run_again_github_refuses_ends_the_attempt(self):
        def resp(code: int, headers: dict | None = None, text: str = "") -> requests.Response:
            r = requests.Response()
            r.status_code, r._content = code, text.encode()
            r.headers.update(headers or {})
            return r

        # A branch a person deleted refuses every dispatch: asked again each tick, the attempt would never end; so
        # does a token without the right. A rate limit, a server error or a lost response may pass or may have
        # started the run: the next tick reads the run again.
        for r, status in ((resp(422, text='{"message": "No ref found for: bingxche/autofix-r1-x"}'), "gave-up"),
                          (resp(403, text='{"message": "Resource not accessible by personal access token"}'), "gave-up"),
                          (resp(429), "dispatched"),
                          (resp(403, {"Retry-After": "60"}, '{"message": "You have exceeded a secondary rate limit."}'),
                           "dispatched"),
                          (resp(403, {"x-ratelimit-remaining": "0", "x-ratelimit-reset": "1"}), "dispatched"),
                          (resp(502), "dispatched"), (resp(501), "dispatched")):
            gh = mock.Mock()
            gh.dispatch.side_effect = requests.HTTPError(str(r.status_code), response=r)
            state = autofix.new_day_state({}, "2026-12-19", NOW)
            state["problems"]["R1"] = entry = self.dispatched(2)
            with mock.patch.object(autofix, "poll_dispatched", return_value=("failed", self.STOPPED)):
                if status == "dispatched":
                    with self.assertRaises(requests.HTTPError):
                        autofix.check_dispatched("R1", entry, gh, state, NOW, TEMPLATE)
                    self.assertEqual(entry["run_id"], 9)
                else:
                    autofix.check_dispatched("R1", entry, gh, state, NOW, TEMPLATE)
            self.assertEqual((entry["status"], entry.get("attempt", {}).get("reran")), (status, None), r.headers)
        state["problems"]["R1"] = entry = self.dispatched(2)
        gh.dispatch.side_effect = requests.HTTPError("422", response=resp(422))
        with mock.patch.object(autofix, "poll_dispatched", return_value=("failed", self.STOPPED)):
            autofix.check_dispatched("R1", entry, gh, state, NOW, TEMPLATE)
        self.assertTrue(entry["reason"].startswith("GPU run did not reach the tests: "), entry["reason"])
        self.assertTrue(entry["reason"].endswith("; GitHub refused to run it again (422)"), entry["reason"])

    def test_the_smoke_test_runs_a_run_cut_short_again_too(self):
        failed = {**self.STOPPED, "inconclusive": False, "not_run": False, "cut_short": [], "reasons": ["`x` failed"]}
        for repo in (None, "sgl-project/sgl-amd-mono"):  # each in its own repo
            gh = mock.Mock()
            plan = {"id": "R1", "tests": [[TEST_FILE, TEST_FUNC]], "recipe": dict(self.ARC), **({"repo": repo} if repo else {})}
            with tempfile.TemporaryDirectory() as tmp:
                handoff, out = Path(tmp) / "handoff", Path(tmp) / "out"
                autofix.patch_path(handoff, "R1").parent.mkdir(parents=True)
                autofix.patch_path(handoff, "R1").write_bytes(b"patch")
                (handoff / autofix.SMOKE_FILE).write_text(json.dumps({
                    "plan": plan, "status": "ready", "reason": "", "agent_secs": 1,
                    "record": {"branch": "bingxche/autofix-r1-x", "head_sha": SHA, "diff": "d"}}))
                with mock.patch.multiple(autofix, ensure_sglang_repo=mock.Mock(), push_and_dispatch=mock.Mock(),
                                         poll_dispatched=mock.Mock(side_effect=[("failed", self.STOPPED), ("failed", failed)])):
                    autofix.smoke_publish(gh, handoff, out)
                summary = json.loads((out / "summary.json").read_text())
            (gh.at.return_value if repo else gh).dispatch.assert_called_once_with("bingxche/autofix-r1-x", SHA, self.ARC)
            self.assertEqual((summary["reran"], summary["reasons"]), (self.STOPPED["cut_short"], ["`x` failed"]))
        gh.dispatch.assert_not_called()


@mock.patch.dict(os.environ, AUTOFIX_SLACK_MODE="", AUTOFIX_SLACK_WEBHOOK_URL="")
class AskForCiTest(unittest.TestCase):
    """open_pr() asks for sglang's PR tests until the PR has run-ci (#55822 and #56200 never ran them)."""

    REC = {"branch": "bingxche/autofix-r1-x", "head_sha": "a", "title": "t", "fix": {"fix_kind": "root_cause"},
           "checks": {}}

    def open(self, existing, repo="sgl-project/sglang"):
        gh = mock.Mock(repo=repo)
        gh.pr_for_branch.return_value = existing
        gh.create_pr.return_value = {"number": 49001}
        with mock.patch.object(af_pr, "render_pr_body", return_value="body"):
            af_pr.open_pr({}, self.REC, {}, gh, TEMPLATE)
        return gh

    @mock.patch.object(af_pr.requests, "post")
    def test_slack_requires_live_and_webhook(self, post):
        os.environ["AUTOFIX_SLACK_WEBHOOK_URL"] = "https://example.invalid/test"
        self.open(None)
        os.environ.update(AUTOFIX_SLACK_MODE="live", AUTOFIX_SLACK_WEBHOOK_URL="")
        self.open(None)
        post.assert_not_called()

    @mock.patch.object(af_pr.requests, "post")
    def test_slack_only_on_creation_and_title_is_plain_text(self, post):
        webhook = "https://example.invalid/test"
        os.environ.update(AUTOFIX_SLACK_MODE="live", AUTOFIX_SLACK_WEBHOOK_URL=webhook)
        post.return_value = mock.Mock(status_code=200, text="ok")
        with mock.patch.dict(self.REC, title="Fix <!channel>"):
            self.open(None)
            self.open({"number": 49001})
        post.assert_called_once_with(webhook, json=mock.ANY, timeout=5, allow_redirects=False)
        payload = post.call_args.kwargs["json"]
        self.assertIn("https://github.com/sgl-project/sglang/pull/49001", payload["text"])
        self.assertNotIn("<!channel>", payload["text"])
        self.assertEqual(payload["blocks"][1]["text"], {"type": "plain_text", "text": "Fix <!channel>"})

    @mock.patch.object(af_pr.requests, "post")
    def test_slack_failure_does_not_leak_webhook_or_block_ci(self, post):
        webhook = "https://example.invalid/test"
        os.environ.update(AUTOFIX_SLACK_MODE="live", AUTOFIX_SLACK_WEBHOOK_URL=webhook)
        post.side_effect = [requests.Timeout(webhook), mock.Mock(status_code=429, text=webhook)]
        for _ in range(2):
            with self.assertLogs("autofix", level="WARNING") as logs:
                self.open(None).comment.assert_called_once_with(49001, "/tag-and-rerun-ci")
            self.assertNotIn(webhook, str(logs.output))

    def test_a_new_pr_gets_the_command(self):
        self.open(None).comment.assert_called_once_with(49001, "/tag-and-rerun-ci")

    def test_a_pr_a_dead_tick_left_without_run_ci_gets_it_next_tick(self):
        gh = self.open({"number": 49001, "state": "open", "labels": [{"name": "diffusion"}]})
        gh.create_pr.assert_not_called()
        gh.comment.assert_called_once_with(49001, "/tag-and-rerun-ci")

    def test_not_again_once_labelled_nor_on_sgl_amd_mono(self):
        self.open({"number": 49001, "state": "open", "labels": [{"name": "run-ci"}]}).comment.assert_not_called()
        self.open(None, repo="sgl-project/sgl-amd-mono").comment.assert_not_called()


class AttemptTest(unittest.TestCase):
    """start_attempt() with git, the worktree and both agents faked."""

    DIFF = ("diff --git a/sgl-kernel/csrc/topk.cuh b/sgl-kernel/csrc/topk.cuh\n--- a/x\n+++ b/x\n@@ -1 +1 @@\n"
            "-  mask = 0xffffffff;\n+  mask = warp::kFullMask;\n")
    PLAN = {"id": "R386", "name": "topk mask", "tests": [[TEST_FILE, TEST_FUNC]], "jobs": [],
            "recipe": {"workflow": "pr-test-amd.yml", "inputs": {}, "families": []}}

    GPT_PASS = {"verdict": "PASS", "claude": "PASS", "agrees": True}
    GPT_FAIL = {"verdict": "FAIL", "claude": "PASS", "agrees": False}

    def attempt(self, reviews, fixes=None, diff=None, gpt=None, served=True):
        """*gpt*: the GPT review's verdicts in turn, each a record or an exception (PASS when not given);
        a FAIL's objection is its ``objection``."""
        review = mock.Mock(side_effect=reviews)
        verdicts = iter(gpt or [])

        def gpt_review(patch, fix, title, claude):
            record = next(verdicts, self.GPT_PASS)
            if isinstance(record, Exception):
                raise record
            record = dict(record)
            objection = record.pop("objection", None) or f"objection {record.get('verdict')}"
            return record, ([objection] if record.get("verdict") == "FAIL" else [])

        self.shadow = mock.Mock()
        self.shadow.return_value.review.side_effect = gpt_review
        self.fix = mock.Mock(side_effect=fixes or [fix_report()] * 3)
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(af_agents, "ShadowReview", self.shadow), \
                mock.patch.multiple(
                af_agents, gateway_serves=mock.Mock(return_value=served),
                git=mock.Mock(return_value="base\n"), create_agent_worktree=mock.Mock(return_value=Path(tmp)),
                remove_agent_worktree=mock.Mock(), collect_ci_runtime_env=mock.Mock(return_value=""),
                run_fix_agent=self.fix,
                staged_diff=mock.Mock(return_value=diff or self.DIFF),
                staged_patch=mock.Mock(return_value=self.DIFF.encode()),
                worktree_patch=mock.Mock(return_value=(diff or self.DIFF).encode()),
                run_checks=mock.Mock(return_value=([], {"pre_commit": True})), run_review_agent=review):
            result = af_agents.start_attempt(self.PLAN, 1, mock.Mock(), "base")
        return result, review

    def test_the_second_review_sees_the_first(self):
        first = {"verdict": "FAIL", "checks": {"root_cause": "OK"}, "reasons": ["the PR text overstates the cause"]}
        result, review = self.attempt([first, {"verdict": "PASS", "reasons": []}])
        self.assertEqual(result.status, "ready")
        self.assertIsNone(review.call_args_list[0].args[6])
        self.assertEqual(review.call_args_list[1].args[6], first)
        self.assertEqual(result.record["checks"]["review"], "PASS")
        # What is published is the bytes both reviewers passed, not the worktree read again after them.
        self.assertEqual(result.record["patch"], self.shadow.return_value.review.call_args.args[0])
        self.assertTrue(result.record["branch"].startswith("bingxche/autofix-r386-"))
        self.assertNotIn("Co-Authored-By", result.record["message"])  # commits carry no AI attribution
        # The GPT review judges only the patch the Claude reviewer passed, and passes it too.
        gpt = self.shadow.return_value.review
        self.assertEqual((gpt.call_count, gpt.call_args.args[3]["verdict"]), (1, "PASS"))
        self.assertEqual((result.record["checks"]["gpt_review"], result.shadow["verdict"], result.shadow["turn"]),
                         ("PASS", "PASS", 2))

    def test_a_gpt_fail_goes_back_to_the_fixer_once(self):
        result, review = self.attempt([{"verdict": "PASS", "reasons": []}] * 2, gpt=[self.GPT_FAIL, self.GPT_PASS])
        self.assertEqual((result.status, review.call_count, self.fix.call_count), ("ready", 2, 2))
        self.assertEqual(self.fix.call_args.args[5], "# Rejected\n\n- turn 1, GPT review: objection FAIL\n")
        # One ShadowReview per attempt: its second look is a second review() on the same one.
        self.assertEqual((self.shadow.call_count, self.shadow.return_value.review.call_count), (1, 2))
        self.assertEqual(review.call_args_list[1].args[6]["verdict"], "PASS")
        self.assertEqual(result.record["checks"]["gpt_review"], "PASS")

    def test_reviewers_that_still_disagree_publish_nothing(self):
        claude = {"verdict": "PASS", "checks": {"root_cause": "the mask is the cause"}, "reasons": []}
        objection = {**self.GPT_FAIL, "objection": "cc @alice: `mask = @x` is wrong"}
        result, _ = self.attempt([claude] * 2, gpt=[self.GPT_FAIL, objection])
        self.assertEqual((result.status, self.fix.call_count), ("disputed", 2))
        self.assertEqual(result.reason, "GPT review: cc @\u2060alice: `mask = @\u2060x` is wrong")  # links no one
        self.assertEqual(result.record["claude"], {"verdict": "PASS", "checks": {"root_cause": "the mask is the cause"}})
        self.assertEqual((result.record["gpt"], result.record["diff"], result.record["diff_chars"]),
                         (["cc @alice: `mask = @x` is wrong"], self.DIFF, len(self.DIFF)))
        self.assertEqual((result.record["repo"], result.record["base_sha"]), ("sgl-project/sglang", "base"))
        self.assertNotIn("patch", result.record)  # nothing to push
        self.assertEqual((result.shadow["verdict"], result.shadow["turn"]), ("FAIL", 2))
        # Checks of another shape than the reviewer's object are not carried into the notice.
        result, _ = self.attempt([{**claude, "checks": ["root cause ok"]}] * 2, gpt=[self.GPT_FAIL, self.GPT_FAIL])
        self.assertEqual(result.record["claude"], {"verdict": "PASS", "checks": {}})

    def test_a_later_turn_sees_every_rejection(self):
        fail, ok = {"verdict": "FAIL", "reasons": ["root cause not shown"]}, {"verdict": "PASS", "reasons": []}
        self.attempt([fail, ok, ok], gpt=[self.GPT_FAIL, self.GPT_PASS])
        self.assertEqual(self.fix.call_args.args[5], "# Rejected\n\n- turn 1, review: root cause not shown\n"
                                                     "- turn 2, GPT review: objection FAIL\n")

    def test_a_second_workaround_is_not_fixed_even_after_a_fix(self):
        workaround = fix_report("workaround", workaround="TileLang owns it")
        result, _ = self.attempt([{"verdict": "PASS", "reasons": []}], fixes=[workaround, fix_report(), workaround],
                                 gpt=[self.GPT_FAIL])
        self.assertEqual((result.status, self.fix.call_count), ("no-fix", 3))

    def test_an_unserved_gpt_model_costs_no_fix_work(self):
        result, review = self.attempt([], served=False)
        self.assertEqual((result.status, self.fix.call_count, review.call_count), ("model-unavailable", 0, 0))
        self.assertIn("gpt-6.3-astra is not served", result.reason)

    def test_each_rejection_has_its_own_revision(self):
        fail, ok = {"verdict": "FAIL", "reasons": ["root cause not shown"]}, {"verdict": "PASS", "reasons": []}
        result, _ = self.attempt([fail, ok, ok], gpt=[self.GPT_FAIL, self.GPT_PASS])
        self.assertEqual((result.status, self.fix.call_count, result.shadow["turn"]), ("ready", 3, 3))
        result, _ = self.attempt([ok, fail, ok], gpt=[self.GPT_FAIL])
        self.assertEqual(result.status, "ready")  # the checks' revision was not used yet: turn 3 passes
        result, _ = self.attempt([fail, ok, fail], gpt=[self.GPT_FAIL])
        self.assertEqual((result.status, self.fix.call_count), ("failed", 3))
        self.assertIn("root cause not shown", result.reason)

    def test_a_gpt_review_that_did_not_finish_publishes_nothing(self):
        error = {"model": "gpt-6.3-astra", "error": "TimeoutError: stage 3: no time left of 1200 s", "claude": "PASS"}
        result, _ = self.attempt([{"verdict": "PASS", "reasons": []}], gpt=[error])
        self.assertEqual((result.status, self.fix.call_count), ("failed", 1))
        self.assertIn("the GPT review did not finish, so the patch the Claude reviewer passed was not judged: "
                      "TimeoutError", result.reason)
        self.assertEqual(result.shadow["error"], error["error"])
        result, _ = self.attempt([{"verdict": "PASS", "reasons": []}], gpt=[utils.ModelUnavailable("no gpt-6.3-astra")])
        self.assertEqual(result.status, "model-unavailable")

    def test_an_unlabelled_workaround_twice_is_not_fixed(self):
        skip = ("diff --git a/test/registered/a/test_x.py b/test/registered/a/test_x.py\n--- a/x\n+++ b/x\n"
                "@@ -1 +1 @@\n+@unittest.skipIf(is_hip(), 'x')\n")
        result, review = self.attempt([], fixes=[fix_report(), fix_report()], diff=skip)
        self.assertEqual((result.status, review.call_count), ("no-fix", 0))
        # The agent's no-fix reason, which may name an owner, pings nobody on the daily issue.
        result, _ = self.attempt([], fixes=[{"status": "no-fix", "reason": "AITER's kernel; ask @someone"}])
        self.assertIn("`@someone`", result.reason)

    def test_a_workaround_is_sent_back_once_then_not_fixed(self):
        # R708 (Dec 14): a skip of a subtest whose cause was in the test itself went out as a PR.
        workaround = fix_report("workaround", workaround="TileLang owns it")
        result, review = self.attempt([{"verdict": "PASS", "reasons": []}], fixes=[workaround, fix_report()])
        self.assertEqual(result.status, "ready")  # told why, the agent fixed the cause on its second turn
        result, review = self.attempt([], fixes=[workaround, workaround])
        self.assertEqual((result.status, review.call_count), ("no-fix", 0))
        self.assertIn("TileLang owns it", result.reason)

    def test_two_failed_reviews_end_the_attempt_before_any_push(self):
        fail = {"verdict": "FAIL", "reasons": ["root cause not shown"]}
        result, review = self.attempt([fail, fail])
        self.assertEqual((result.status, review.call_count), ("failed", 2))
        self.assertIn("root cause not shown", result.reason)
        self.shadow.return_value.review.assert_not_called()

    def probes_then_timeout(self, outputs, reports=0):
        """A fix agent that reports *reports* times, then runs probes with these outputs (oldest first) and is
        stopped."""
        turns = iter(range(10))

        def fix(wt, *args):
            if next(turns) < reports:
                return fix_report()
            probes = wt / ".ci-context" / "probes"
            probes.mkdir(parents=True, exist_ok=True)
            for i, output in enumerate(outputs):
                out = probes / f"p{i}-p17976{i}.out"
                out.write_text(f"gpu-probe p{i}.py --with-changes --rocm rocm10 at sglang 17682c446e5f: DONE 0\n"
                               f"{output}\n")
                os.utime(out, (1_000_000 + i, 1_000_000 + i))
            raise utils.AgentTimeout("Claude Code timed out after 7200s")
        return fix

    def test_a_fix_agent_out_of_time_hands_its_change_and_probes_to_the_next_attempt(self):
        # R10164 (Dec 19): stopped with a fix its first probe had backed; attempt 2 got only "timed out".
        fail = {"verdict": "FAIL", "reasons": ["root cause not shown"]}
        result, review = self.attempt([fail], fixes=self.probes_then_timeout(["1 failed, 11 passed", "12 passed"], 1))
        self.assertEqual((result.status, review.call_count), ("failed", 1))
        self.assertEqual(result.reason, "agent or git failed: Claude Code timed out after 7200s")
        previous = result.record["previous"]
        self.assertTrue(previous.startswith("# Previous attempt: the fix agent ran out of time"))
        self.assertIn("- turn 1, review: root cause not shown", previous)
        self.assertIn("+  mask = warp::kFullMask;", previous)
        self.assertLess(previous.index("1 failed, 11 passed"), previous.index("12 passed"))
        self.assertIn("`gpu-probe p1.py --with-changes --rocm rocm10 at sglang 17682c446e5f: DONE 0`", previous)

    def test_what_a_timed_out_agent_hands_on_fits_the_state(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(af_agents, "worktree_patch", return_value=(self.DIFF + "+" * 20_000 + "\n").encode()):
            wt = Path(tmp)
            probes = wt / ".ci-context" / "probes"
            probes.mkdir(parents=True)
            for i in range(9):
                (probes / f"p{i}.out").write_text(f"gpu-probe p{i}.py {'c' * 900}\n{'x' * 9_000} ended {i}\n")
                os.utime(probes / f"p{i}.out", (1_000_000 + i, 1_000_000 + i))
            (probes / "not-a-file.out").mkdir()
            previous = af_agents.timed_out_text(wt, [f"turn {i % 2 + 1}, review: {i} " + "y" * 400 for i in range(20)])
        self.assertLessEqual(len(previous), af_config.MAX_PREVIOUS)
        self.assertTrue(previous.startswith("# Previous attempt: the fix agent ran out of time"))
        self.assertIn("(the last 6 of 20)", previous)
        self.assertIn("- turn 2, review: 19 ", previous)
        self.assertIn(f"its first {af_config.MAX_STATE_DIFF} of", previous)
        self.assertIn("+  mask = warp::kFullMask;", previous)  # the head of the diff, where the fix is
        self.assertIn("ended 8", previous)  # the newest first, each its head and tail
        self.assertIn("gpu-probe p8.py", previous)
        self.assertNotIn("ended 0", previous)
        self.assertIn("older probe outputs left out", previous)
        result, _ = self.attempt([], fixes=self.probes_then_timeout([]))
        self.assertTrue(result.record["previous"].endswith("## Its GPU probes, oldest first\n\n(none)\n"))

    def test_a_probe_of_an_earlier_version_of_the_change_is_marked(self):
        final = hashlib.sha256(af_agents.applied_part(self.DIFF.encode())[0]).hexdigest()[:12]
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(af_agents, "worktree_patch",
                                                                      return_value=self.DIFF.encode()):
            probes = Path(tmp) / ".ci-context" / "probes"
            probes.mkdir(parents=True)
            for i, patch in enumerate(["0123456789ab", final]):
                (probes / f"p{i}.out").write_text(f"gpu-probe p{i}.py --with-changes (patch {patch}) --rocm rocm10 "
                                                  f"--image auto at sglang base: DONE 0\n{i} passed\n")
                os.utime(probes / f"p{i}.out", (1_000_000 + i, 1_000_000 + i))
            previous = af_agents.timed_out_text(Path(tmp), [])
        self.assertIn("(patch 0123456789ab) --rocm rocm10 --image auto at sglang base: DONE 0` (an earlier version "
                      "of the change)", previous)
        self.assertIn(f"(patch {final}) --rocm rocm10 --image auto at sglang base: DONE 0`\n", previous)

    def test_a_probes_own_output_not_the_jobs_header_fills_the_head(self):
        models = " ".join(f"org/model-{i}" for i in range(50))  # job.sh names every model in the node's cache
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(af_agents, "worktree_patch", return_value=b""):
            probes = Path(tmp) / ".ci-context" / "probes"
            probes.mkdir(parents=True)
            (probes / "p.out").write_text(
                "gpu-probe p.py --rocm rocm10 --image rocm/sgl-dev:x at sglang base: DONE 1\n"
                "PROBE: crsuse2-m2m-v3-022 GPU 0 (/dev/dri/renderD128), image rocm/sgl-dev:x\n"
                f"PROBE: models (read-only, offline): {models}\nPROBE: ---- output ----\n"
                f"built 1, configured 2\n{'x' * 5_000}\nPROBE: ---- exit 1 ----\n")
            previous = af_agents.timed_out_text(Path(tmp), [])
        self.assertIn("```\nbuilt 1, configured 2\n", previous)
        self.assertNotIn("org/model-0", previous)
        self.assertIn("PROBE: ---- exit 1 ----", previous)

    def test_what_a_timed_out_agent_left_reaches_github_without_secrets_or_links(self):
        # The state is a GitHub comment; code the agent ran could link a probe output to the probe key.
        key = "-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1rZXktdjEAAAAA\n-----END OPENSSH PRIVATE KEY-----"
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(af_agents, "worktree_patch", return_value=f"+{key}\n".encode()):
            probes = Path(tmp) / ".ci-context" / "probes"
            probes.mkdir(parents=True)
            (Path(tmp) / "key").write_text(f"{key}\nKEY-FILE-BODY\n")
            os.link(Path(tmp) / "key", probes / "linked.out")
            (probes / "own.out").write_text(f"gpu-probe own.py --rocm rocm10: DONE 0\nghp_{'a' * 36} {key}\n")
            previous = af_agents.timed_out_text(Path(tmp), [])
        self.assertNotIn("KEY-FILE-BODY", previous)
        self.assertNotIn("b3BlbnNzaC1rZXktdjEAAAAA", previous)
        self.assertNotIn("ghp_aaaa", previous)
        self.assertIn("`gpu-probe own.py --rocm rocm10: DONE 0`", previous)

    def test_a_secret_is_redacted_before_any_cut(self):
        # A cut that drops a key's BEGIN line must not leave its body and END line unredacted.
        key = "-----BEGIN OPENSSH PRIVATE KEY-----\n" + "SECRETBODY" * 20 + "\n-----END OPENSSH PRIVATE KEY-----\n"
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(af_agents, "worktree_patch", return_value=("+" * 5_990 + key).encode()):
            probes = Path(tmp) / ".ci-context" / "probes"
            probes.mkdir(parents=True)
            (probes / "p.out").write_text(f"gpu-probe p.py: DONE 0\n{'x' * 1_700}{key}{'y' * 1_300}")
            previous = af_agents.timed_out_text(Path(tmp), [])
        self.assertNotIn("SECRETBODY", previous)
        self.assertIn("y" * 100, previous)

    def test_a_linked_probes_folder_is_not_read(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(af_agents, "worktree_patch", return_value=b""):
            elsewhere = Path(tmp) / "elsewhere"
            elsewhere.mkdir()
            (elsewhere / "secret.out").write_text("gpu-probe x.py: DONE 0\nOUTSIDE-THE-WORKTREE\n")
            (Path(tmp) / ".ci-context").mkdir()
            try:
                os.symlink(elsewhere, Path(tmp) / af_agents.PROBES_DIR, target_is_directory=True)
            except OSError:
                self.skipTest("symlinks need privileges here")
            previous = af_agents.timed_out_text(Path(tmp), [])
        self.assertNotIn("OUTSIDE-THE-WORKTREE", previous)

    def test_an_unreadable_timed_out_worktree_still_records_the_timeout(self):
        with mock.patch.object(af_agents, "timed_out_text", side_effect=OSError("dangling link")):
            result, _ = self.attempt([], fixes=self.probes_then_timeout([]))
        self.assertEqual((result.status, result.reason, result.record["previous"]),
                         ("failed", "agent or git failed: Claude Code timed out after 7200s", ""))

    def test_the_next_attempt_gets_what_the_timed_out_one_had(self):
        state, plan = {"problems": {}, "events": []}, {"name": "topk mask"}
        timed_out = af_agents.AttemptResult("failed", "agent or git failed: timed out", record={"previous": "# had"})
        autofix.record_attempt(state, "R1", plan, 1, timed_out, NOW)
        self.assertEqual((state["problems"]["R1"]["status"], state["problems"]["R1"]["previous"]), ("retry", "# had"))
        autofix.record_attempt(state, "R2", plan, 1, af_agents.AttemptResult("failed", "pre-commit fails"), NOW)
        self.assertEqual(state["problems"]["R2"]["previous"],
                         "# Previous attempt: rejected before the GPU re-run\n\npre-commit fails\n")


class ReviewFixesTest(unittest.TestCase):
    """The second code review's findings, one test each."""

    def test_the_culprit_and_the_suspect_are_not_a_fix(self):
        gh = FakeGitHub(["failed", "failed"])
        culprit = {"commit": {"message": "[Fix] dsa: add indexer RoPE (#48547)\n\nbody"}}
        gh.commits_touching = mock.Mock(return_value=[culprit])
        self.assertIsNone(af_select.find_fix_pr(gh, [(TEST_FILE, TEST_FUNC)], "2026-11-06T13:10:00Z", exclude={48547}))
        # Commits are looked up from the failing run's start time, not from midnight.
        self.assertEqual(gh.commits_touching.call_args.args[1], "2026-11-06T13:10:00Z")

    def test_a_pr_merged_before_the_newest_failure_is_not_a_fix(self):
        gh = FakeGitHub(["failed", "failed"])
        gh.commits_touching = mock.Mock(return_value=[])
        gh.search_prs = mock.Mock(return_value=[
            {"number": 52944, "state": "closed", "pull_request": {"merged_at": "2026-12-04T23:03:00Z"}}])
        tests = [(TEST_FILE, TEST_FUNC)]
        self.assertIsNone(af_select.find_fix_pr(gh, tests, "2026-12-04T13:10:00Z", failed_at="2026-12-05T01:10:00Z"))
        self.assertEqual(gh.commits_touching.call_args.args[1], "2026-12-05T01:10:00Z")
        self.assertEqual(af_select.find_fix_pr(gh, tests, "2026-12-04T13:10:00Z", failed_at="2026-12-04T13:10:00Z"), 52944)
        # With no failing run known, one merged before the first failure is no fix either.
        self.assertIsNone(af_select.find_fix_pr(gh, tests, "2026-12-05T01:10:00Z"))
        self.assertEqual(af_select.find_fix_pr(gh, tests, "2026-12-04T13:10:00Z"), 52944)

    def test_a_pr_whose_comment_names_the_test_is_not_a_fix(self):
        # sgl-amd-mono's CI comments every PR with the unit tests main fails too (R632, mono#277).
        gh = FakeGitHub(["failed", "failed"])
        gh.commits_touching = mock.Mock(return_value=[])
        gh.search_prs = mock.Mock(return_value=[])
        self.assertIsNone(af_select.find_fix_pr(gh, [(TEST_FILE, TEST_FUNC)], "2026-12-05T13:10:00Z"))
        self.assertIn("in:title,body", gh.search_prs.call_args.args[0])
        # The file name with and without `.py`: the search does not find `test_x` inside `test_x.py`.
        name = Path(TEST_FILE).name
        self.assertEqual([c.args[0].split('"')[1] for c in gh.search_prs.call_args_list], [name, Path(name).stem])

    def test_a_pr_that_changes_the_test_file_for_something_else_is_not_a_fix(self):
        # #55146 (a LoRA feature) edited another test of R563's file; #55845 updated est_time values.
        tests = [(TEST_FILE, "TestX." + TEST_FUNC + "[fp8]")]
        name = Path(TEST_FILE).name
        other = {"filename": TEST_FILE, "patch": "@@ -297,7 +297,7 @@ def test_another(monkeypatch):\n-    a\n+    b"}
        own = {"filename": TEST_FILE, "patch": f"@@ -10,7 +10,7 @@ def {TEST_FUNC}(self):\n-    a\n+    b"}
        gh = FakeGitHub(["failed", "failed"])
        gh.commits_touching = mock.Mock(return_value=[{"commit": {"message": "[Feat] lora (#55146)"}}])
        gh.search_prs = mock.Mock(return_value=[{"number": 55845, "state": "open", "pull_request": {},
                                                 "title": "[Chore] ci: Update test est_time values"}])
        gh.open_prs = mock.Mock(return_value=[{"number": 55678, "title": "[Feat] qsa: Size the ring"}])
        for files, fix in (([other], None), ([own], 55146), ([{"filename": TEST_FILE}], 55146)):
            gh.pr_files = mock.Mock(return_value=files)
            self.assertEqual(af_select.find_fix_pr(gh, tests, "2026-12-05T13:10:00Z"), fix)
        # A PR titled as a fix counts when a hunk is outside the other tests: the fix can be in setUpClass.
        setup = {"filename": TEST_FILE, "patch": "@@ -20,7 +20,7 @@ def setUpClass(cls):\n-    a\n+    b"}
        gh.commits_touching = mock.Mock(return_value=[{"commit": {"message": "[Fix] lora: server args (#55147)"}}])
        source = {"filename": "python/sglang/x.py", "patch": "+fix"}
        for files in ([setup, source], [{"filename": TEST_FILE, "patch": other["patch"] + "\n" + setup["patch"]}, source]):
            gh.pr_files = mock.Mock(return_value=files)
            self.assertEqual(af_select.find_fix_pr(gh, tests, "2026-12-05T13:10:00Z"), 55147)
        # One that changes another test, adds its own (#53230 for R317) or changes a helper (#55964) fixes those.
        added = {"filename": TEST_FILE, "patch": "@@ -393,6 +393,44 @@ def tiny_decoder():\n+def test_new_case(x):\n+    b"}
        helper = {"filename": TEST_FILE, "patch": "@@ -1626,7 +1626,6 @@ class AliasedDecoder(Decoder):\n-    a\n+    b"}
        for files in ([other, source], [added, source], [helper, source]):
            gh.pr_files = mock.Mock(return_value=files)
            self.assertIsNone(af_select.find_fix_pr(gh, tests, "2026-12-05T13:10:00Z"))
        # A fix that changes nothing but tests is for them, even in a helper (#55663 for R643).
        gh.pr_files = mock.Mock(return_value=[helper])
        self.assertEqual(af_select.find_fix_pr(gh, tests, "2026-12-05T13:10:00Z"), 55147)
        # A PR that leaves the file alone and names it in its title or body may be the fix, if titled
        # as one; a `[Perf]` or `[Chore]` PR names it in its test plan (#54299 for R554).
        gh.commits_touching = mock.Mock(return_value=[])
        gh.pr_files = mock.Mock(return_value=[{"filename": "python/sglang/x.py", "patch": "+fix"}])
        self.assertIsNone(af_select.find_fix_pr(gh, tests, "2026-12-05T13:10:00Z"))
        gh.search_prs = mock.Mock(return_value=[{"number": 55845, "state": "open", "pull_request": {},
                                                 "title": "[Fix] [AMD] x: Handle y"}])
        self.assertEqual(af_select.find_fix_pr(gh, tests, "2026-12-05T13:10:00Z"), 55845)
        # So may an open PR whose diff of another file names the test file.
        gh.search_prs = mock.Mock(return_value=[])
        self.assertIsNone(af_select.find_fix_pr(gh, tests, "2026-12-05T13:10:00Z"))
        gh.pr_files = mock.Mock(return_value=[{"filename": "ci.yml", "patch": f"+  - {name}"}])
        self.assertEqual(af_select.find_fix_pr(gh, tests, "2026-12-05T13:10:00Z"), 55678)

    def test_a_pr_that_names_the_test_file_in_a_comment_is_not_a_fix(self):
        # sgl-amd-mono's modules say which SGLang names test_contract.py pins. Open PRs for other
        # things that add or keep that comment held R11124 back from Dec 20 to Dec 22; mono#356 was its fix.
        tests = [("test/unit/test_contract.py", "test_sglang_reads"), ("test/e2e/test_glm53_server.py", "test_x")]
        mono355 = [{"filename": "sgl_amd_mono/deepseek_v41/gfx950/indexer/runner.py", "patch":
                    "@@ -14,6 +14,7 @@\n+from .k2i import MAX_ROWS\n from .walk_plan import fill_walk_plan_device, new_plan\n \n"
                    " # the SGLang names this module reads, pinned by test/unit/test_contract.py"}]
        mentions = [  # real patch excerpts, then made-up lines
            (346, "[Fix] mistral_large4: Fix FlyDSL 0.5.5 decode launch", "sgl_amd_mono/mistral_large4/spec.py",
             "@@ -0,0 +1,331 @@\n+    index_head_dim=128,\n+)\n+\n"
             "+# The SGLang names this module reads (test/unit/test_contract.py pins them). The\n"
             "+# Mistral Large 4 model's own names (the decoder layers' attention and indexer"),
            (350, "[Feat] [MI300X] glm53_flash: Add GLM-5.3-Flash MTP verify monokernels", "sgl_amd_mono/glm53_flash/__init__.py",
             "@@ -10,6 +10,13 @@\n+from sgl_amd_mono.common.arch import GFX942\n+\n"
             " # The SGLang names this module reads (test/unit/test_contract.py pins them)\n"
             ' SGLANG_READS = {"srt/configs/mamba_utils.py": ("mamba2_state_dtype",)}'),
            (352, "[Feat] [MI300X] minimax_m31: Add MiniMax-M3.1-Flash DSpark verify and draft monokernels",
             "sgl_amd_mono/minimax_m31/gfx942/draft.py",
             '@@ -0,0 +1,1050 @@\n+KV_STOCK = "SGLang\'s ops (%s)"\n+\n'
             '+# by file under sglang/ (``f(p)``: a parameter, ``"x"``: a literal); test_contract.py\n'
             "+# pins them\n+SGLANG_READS = {"),
            (355, "[Perf] [MI355X] deepseek_v41: Compile the monokernel builds in worker processes", mono355[0]["filename"],
             mono355[0]["patch"]),
            (351, "[Feat] [MI300X] glm53: Add GLM-5.3 decode and MTP verify monokernels", "test/e2e/test_glm53_mi300x_server.py",
             '@@ -0,0 +1,483 @@\n+# SPDX-License-Identifier: Apache-2.0\n'
             '+"""GLM-5.3 with --enable-amd-monokernel on MI300X (gfx942), TP8 on the FP8 checkpoint\n+\n'
             "+As ``test_glm53_server.py`` is for gfx950, with gfx942's rows. Needs 8 gfx942 GPUs and"),
            (9001, "[Docs] agents: Say which test pins the names", "AGENTS.md",
             "@@ -90,3 +90,3 @@\n-  `test/unit/test_contract.py` checks them.\n+  `test/unit/test_contract.py` checks each one."),
            (9002, "[Docs] x: y", "docs/developer_guide/contribution_guide.mdx", "@@ -1 +1 @@\n+python3 test/unit/test_contract.py"),
            (9003, "[Feat] x: y", "sgl_amd_mono/x.py", "@@ -1 +1 @@\n+SGLANG_READS = {}  # pinned by test/unit/test_contract.py"),
            (9004, "[Feat] x: y", "sgl_amd_mono/x.py", '@@ -1 +1 @@\n+    """Read by test_contract.py."""'),
            (9005, "[Feat] x: y", "sgl_amd_mono/x.py", '@@ -1,2 +1,2 @@\n-    "a",\n+    "b",\n     "test/unit/test_contract.py",'),
            (9006, "[Feat] x: y", "sgl_amd_mono/x.py", '@@ -1,2 +1,2 @@\n+    "test/unit/old_test_contract.py",\n+    "test/unit/test_contract.pyi",'),
            (9007, "[Feat] x: y", "csrc/x.hip", "@@ -1,2 +1,2 @@\n+// checked by test_contract.py\n+ * and by test_contract.py"),
            # The test file's own diff, made for something else: counts() judges it.
            (9008, "[Feat] x: y", "test/unit/test_contract.py",
             "@@ -1,3 +1,3 @@\n-    python -m pytest test/unit/test_contract.py -v\n+    python -m pytest test/unit/test_contract.py -v -s\n"
             "@@ -300,3 +300,6 @@ def test_other():\n+def test_new_case():\n+    pass"),
        ]
        changes = [  # a changed line of code or CI config: still a fix, whatever the title
            ("scripts/ci/models.py", '@@ -1,3 +1,3 @@\n+    "test/unit/test_contract.py",'),
            ("ci.yml", "@@ -1,3 +1,3 @@\n-  - test/unit/test_contract.py  # broken by #53199"),
            # mono#233 stopped running it in CI.
            ("scripts/ci/run_model.py", '@@ -40,3 +40,3 @@\n-            f"python3 -m pytest -v -rA --junitxml={xml} test/unit/test_contract.py",'),
            ("scripts/ci/x.py", '@@ -1 +1 @@\n+    run(cases[: len(cases) // 2], "test/unit/test_contract.py")'),
            ("scripts/ci/x.py", '@@ -1,3 +1,3 @@\n+CMD = """\n+python -m pytest test/unit/test_contract.py\n+"""'),
            # Another failing file's diff that names this one.
            ("test/e2e/test_glm53_server.py", '@@ -10,3 +10,4 @@ def test_other():\n+    run("test/unit/test_contract.py")'),
        ]
        # #355 names it in its body too, but is not titled as a fix nor changes it.
        searched = [{"number": 355, "state": "open", "pull_request": {}, "title": mentions[3][1],
                     "body": "`test_contract.py` fails for `deepseek_v41/draft_sampler.py`"}]
        files = {355: mono355}
        gh = FakeGitHub(["failed", "failed"])
        gh.search_prs = mock.Mock(return_value=searched)
        gh.pr_files = mock.Mock(side_effect=lambda n: files[n])
        for number, title, path, patch in mentions:
            gh.open_prs = mock.Mock(return_value=[{"number": number, "title": title}])
            files[number] = [{"filename": path, "patch": patch}]
            self.assertIsNone(af_select.find_fix_pr(gh, tests, "2026-12-19T13:10:00Z"), number)
            files[355] = mono355
        gh.open_prs = mock.Mock(return_value=[{"number": 9100, "title": "[Feat] x: y"}])
        for path, patch in changes:
            files[9100] = [{"filename": path, "patch": patch}]
            self.assertEqual(af_select.find_fix_pr(gh, tests, "2026-12-19T13:10:00Z"), 9100, patch)
        # #356 keeps the comment as context and leaves the test file alone: its body names the file.
        files[356] = [{"filename": "sgl_amd_mono/deepseek_v41/draft_sampler.py", "patch":
                       "@@ -16,7 +16,10 @@\n \n # by file under sglang/ (test_contract.py pins them)\n"
                       ' SGLANG_READS = {\n-    "kernels/plugin_kernels/nvidia/spec.py": ("draft_sampler", "graph_variants"),\n'
                       '+    "kernels/plugin_kernels/megakernel/spec.py|kernels/plugin_kernels/nvidia/spec.py": ('}]
        title = "[Fix] deepseek_v41: Follow SGLang #53199 and #54707 in the DSpark draft sampler and KV inject"
        gh.open_prs = mock.Mock(return_value=[{"number": 356, "title": title}])
        self.assertIsNone(af_select.find_fix_pr(gh, tests, "2026-12-19T13:10:00Z"))
        gh.search_prs = mock.Mock(return_value=[{"number": 356, "state": "open", "pull_request": {}, "title": title,
            "body": "The Nightly (AMD) `common` job fails in `test/unit/test_contract.py`"}] + searched)
        self.assertEqual(af_select.find_fix_pr(gh, tests, "2026-12-19T13:10:00Z"), 356)

    def test_the_bots_pr_for_other_tests_of_the_file_is_not_a_fix(self):
        # #53923 (R557's workaround) changed another test of R563's file: R563's fix passed on GPUs and was dropped.
        def bot_pr(func):
            data = {"problem": "R557", "tests": [[TEST_FILE, func]]}
            return {"state": "open", "body": f"text\n\n<!-- amd-bot-autofix: R557 -->\n{af_pr.PR_DATA_PREFIX}{json.dumps(data)} -->\n"}
        tests = [(TEST_FILE, "TestX::" + TEST_FUNC)]
        patch = {"filename": TEST_FILE, "patch": "@@ -740,9 +740,18 @@ async def check():\n-    a\n+    b"}
        for func, fix in (("TestY::test_another", None), ("TestX." + TEST_FUNC + "[fp8]", 53923)):
            gh = FakeGitHub(["failed", "failed"], pulls={53923: bot_pr(func)})
            gh.search_prs = mock.Mock(return_value=[])
            gh.open_prs = mock.Mock(return_value=[{"number": 53923, "title": "[Test] [AMD] x: Work around y"}])
            gh.pr_files = mock.Mock(return_value=[patch])
            self.assertEqual(af_select.find_fix_pr(gh, tests, "2026-11-29T13:10:00Z"), fix)
        # The daily report asks by file alone: the bot's PR for any test of the file is shown.
        gh.pull = mock.Mock(return_value=bot_pr("TestY::test_another"))
        self.assertEqual(af_select.find_fix_pr(gh, [(TEST_FILE, "")], "2026-11-29T13:10:00Z"), 53923)
        # A marker that is not the bot's shape is read as none.
        gh.pull = mock.Mock(return_value={"body": af_pr.PR_DATA_PREFIX + '{"tests": ["x", ["a"], 3]} -->'})
        self.assertEqual(af_select.find_fix_pr(gh, tests, "2026-11-29T13:10:00Z"), 53923)

    def test_a_pr_that_names_a_longer_file_name_is_not_a_fix(self):
        # #54299 added `test_hicache_page_first_write_back_runs.py`; R554's file is `…_write_back.py`.
        name = Path(TEST_FILE)
        longer = f"{name.stem}_runs.py"
        gh = FakeGitHub(["failed", "failed"])
        gh.pr_files = mock.Mock(return_value=[{"filename": f"test/{longer}", "patch": "+new"}])
        for body, fix in ((f"Adds `{longer}`.", None), (f"Fixes `{name.name}`.", 54299), (f"Fixes {name.stem}.", 54299)):
            gh.search_prs = mock.Mock(return_value=[{"number": 54299, "state": "open", "pull_request": {},
                                                     "title": "[Fix] [NVIDIA] x: y", "body": body}])
            self.assertEqual(af_select.find_fix_pr(gh, [(TEST_FILE, TEST_FUNC)], "2026-12-05T13:10:00Z"), fix)

    def test_verification_takes_the_newest_failure_since_the_plan(self):
        job = {"workflow": "pr-test-amd.yml", "job_name": SMALL}
        gh = TimelineGitHub([("2026-12-05T13:10:00Z", {SMALL: False}), ("2026-12-05T01:10:00Z", {SMALL: False})])
        self.assertEqual(af_select.newest_failure(gh, [job]), "2026-12-05T13:10:00Z")
        gh = TimelineGitHub([("2026-12-05T13:10:00Z", {SMALL: True}), ("2026-12-05T01:10:00Z", {SMALL: False})])
        self.assertIsNone(af_select.newest_failure(gh, [job]))

    def test_a_later_stage_not_listed_yet_is_waited_for(self):
        plan = {**VerifyRunTest.PLAN, "recipe": {"workflow": "pr-test-amd.yml", "families": [
            af_ci.job_family(SMALL), af_ci.job_family("stage-c-test-4-gpu-amd (rocm10, linux-mi300-4gpu-sglang, 0)")]}}
        run = {**VerifyRunTest.RUN, "status": "in_progress"}
        v = af_ci.verify_run(plan, VerifyRunTest.REC, run, VerifyRunTest().jobs(), lambda _: PASSED_LOG)
        self.assertFalse(v["done"])
        v = af_ci.verify_run(plan, VerifyRunTest.REC, VerifyRunTest.RUN, VerifyRunTest().jobs(), lambda _: PASSED_LOG)
        self.assertTrue(v["done"])
        self.assertIn("has no", " ".join(v["reasons"]))

    def test_the_job_that_names_the_test_decides(self):
        jobs = [{"id": i, "name": SMALL.replace(", 3)", f", {i})"), "status": "completed",
                 "labels": ["linux-mi300-1gpu-sglang"], "html_url": f"https://j/{i}"} for i in (1, 2)]
        logs = {7: FAILED_LOG, 1: "no suite markers here\nRan 3 tests\nOK (skipped=1)",
                2: "test_first_chunk_reads_fp8_pool (__main__.TestMiniMaxHD128AsmPrefill.test_first_chunk_reads_fp8_pool) ... ok"}
        v = af_ci.verify_run(VerifyRunTest.PLAN, VerifyRunTest.REC, VerifyRunTest.RUN, jobs, logs.get)
        self.assertTrue(v["ok"], v["reasons"])
        self.assertEqual(v["results"][0]["job_url"], "https://j/2")

    def test_an_interrupted_attempt_counts(self):
        state = af_state.new_day_state({}, "2026-11-09", NOW)
        p = {"id": "R1", "name": "x"}
        autofix.mark_running(state, p, 1, NOW)
        autofix.mark_running(state, {"id": "R2", "name": "y"}, 2, NOW)
        autofix.finish_interrupted(state, NOW)
        self.assertEqual((state["problems"]["R1"]["status"], state["problems"]["R1"]["attempts"]), ("retry", 1))
        self.assertEqual(state["problems"]["R2"]["status"], "gave-up")

    def test_an_unavailable_model_is_not_an_attempt(self):
        state = af_state.new_day_state({}, "2026-11-09", NOW)
        p = {"id": "R1", "name": "x"}
        autofix.mark_running(state, p, 2, NOW)
        autofix.record_attempt(state, "R1", p, 2, af_agents.AttemptResult("model-unavailable", "404"), NOW)
        self.assertEqual((state["problems"]["R1"]["status"], state["problems"]["R1"]["attempts"]), ("retry", 1))

    def test_a_branch_pushed_before_a_failed_dispatch_is_deleted_on_give_up(self):
        state = af_state.new_day_state({}, "2026-11-09", NOW)
        state["problems"]["R1"] = {"name": "x", "attempts": 2, "status": "ready", "updated": NOW.isoformat(),
                                   "plan": {"id": "R1", "tests": []},
                                   "attempt": {"branch": "bingxche/autofix-r1-x", "base_sha": "b"}}
        gh = mock.Mock()

        def push_then_fail(plan, rec, patch, gh):
            rec["head_sha"] = "abc"
            raise requests.HTTPError("422 dispatch refused")

        with tempfile.TemporaryDirectory() as tmp:
            handoff = Path(tmp)
            autofix.patch_path(handoff, "R1").parent.mkdir(parents=True)
            autofix.patch_path(handoff, "R1").write_bytes(b"diff")
            autofix.save_handoff(handoff, 5, state)
            with mock.patch.multiple(autofix, push_and_dispatch=push_then_fail, ensure_sglang_repo=mock.Mock(),
                                     pr_template=mock.Mock(return_value=TEMPLATE), find_log_comment=mock.Mock(),
                                     write_log=mock.Mock(), get_issue_comments=mock.Mock(return_value=[]),
                                     update_open_prs=mock.Mock(return_value=None)):
                autofix.publish_phase("t", "o/r", "live", 3, gh, handoff, NOW)
        gh.delete_branch.assert_called_once_with("bingxche/autofix-r1-x")
        self.assertEqual(state["problems"]["R1"]["status"], "ready")  # the saved copy; publish read its own

    def test_publish_git_has_no_token_and_no_user_config(self):
        env = af_github.clean_git_env(Path("/tmp/x"))
        self.assertEqual(env["GIT_CONFIG_GLOBAL"], os.devnull)
        self.assertEqual(env["GIT_CONFIG_NOSYSTEM"], "1")
        self.assertFalse({"GH_PAT", "AUTOFIX_TOKEN", "GITHUB_TOKEN"} & set(env))

    def test_commit_and_push_run_no_hooks(self):
        gh = mock.Mock(write_token="t")
        gh.identity.return_value = ("bingxche", "1+bingxche@users.noreply.github.com")
        calls = []
        with mock.patch.object(af_github, "git", side_effect=lambda wt, *a, **k: calls.append(a) or "sha\n"):
            af_github.push_branch(Path("."), "bingxche/autofix-r1-x", "m", gh)
        commit = next(a for a in calls if "commit" in a)
        push = next(a for a in calls if "push" in a)
        for args in (commit, push):
            self.assertIn("core.hooksPath=/dev/null", args)
            self.assertIn("--no-verify", args)

    def test_an_old_pr_from_the_same_branch_name_is_not_ours(self):
        gh = af_github.GitHub("t")
        old = {"number": 1, "state": "closed", "head": {"sha": "old"}}
        with mock.patch.object(gh, "_get", return_value=[old]):
            self.assertIsNone(gh.pr_for_branch("bingxche/autofix-r1-x", "new"))
            self.assertEqual(gh.pr_for_branch("bingxche/autofix-r1-x", "old"), old)

    def test_checks_run_agent_code_without_tokens(self):
        envs, cmds = [], []

        def fake_run(cmd, **kw):
            envs.append(kw.get("env"))
            cmds.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ, {"GH_PAT": "ghp_x", "AUTOFIX_TOKEN": "ghp_y", "PATH": "/bin"}), \
                mock.patch.object(af_agents.subprocess, "run", side_effect=fake_run):
            (Path(tmp) / "test").mkdir()
            (Path(tmp) / "test" / "test_x.py").write_text("x = 1\n")
            af_agents.run_checks(Path(tmp), ["test/test_x.py"])
        self.assertEqual(len(envs), 2)  # pre-commit and pytest --collect-only
        # pre-commit as a module: its script is in ~/.local/bin, not on the runner's PATH (11-10: every fix rejected).
        self.assertEqual(cmds[0][1:4], ["-m", "pre_commit", "run"])
        for env in envs:
            self.assertNotIn("GH_PAT", env)
            self.assertNotIn("AUTOFIX_TOKEN", env)

    def test_a_malformed_problem_does_not_stop_the_others(self):
        bad = af_select.Problem("R9", "bad", [{"job_id": 1, "job_name": SMALL, "run_url": "not-a-run",
                                               "workflow": "pr-test-amd.yml", "analysis": ""}],
                                tests=[(TEST_FILE, TEST_FUNC)])
        good = problem()
        with tempfile.TemporaryDirectory() as tmp, mock.patch.multiple(
                autofix, find_issue=mock.Mock(return_value=5), read_state=mock.Mock(return_value=({}, None)),
                ensure_sglang_repo=mock.Mock(), ensure_source_repo=mock.Mock(),
                workflow_yaml_at=mock.Mock(return_value=YAMLS.get),
                load_problems=mock.Mock(return_value=[bad, good]),
                start_attempt=mock.Mock(return_value=af_agents.AttemptResult("failed", "x")),
                deepen_clone=mock.Mock()):
            autofix.fix_phase("t", "o/r", "live", 3, FakeGitHub(["failed", "failed", "passed"]), Path(tmp), NOW)
            state = json.loads((Path(tmp) / autofix.STATE_FILE).read_text())["state"]
        self.assertIn("could not plan it", state["problems"]["R9"]["skip"])
        self.assertEqual(state["problems"]["R386"]["attempts"], 1)

    def test_a_fix_dropped_for_another_fix_pr_is_tried_again_when_that_pr_no_longer_counts(self):
        # R563's fix passed on GPUs and was dropped for #53923, which was for another test of the file.
        # Not one that used both attempts, one the other PR merged for, or one the agent gave up.
        for reason, attempts, merged, after in (("#53923 came first", 1, None, 2), ("#53923 came first", 2, None, 2),
                                                ("#53923 came first", 1, "2026-12-07T01:00:00Z", 1),
                                                ("no fix: upstream came first", 1, None, 1)):
            gave_up = {"status": "gave-up", "reason": reason, "attempts": attempts, "name": "x",
                       "updated": NOW.isoformat()}
            start = mock.Mock(return_value=af_agents.AttemptResult("failed", "x"))
            with tempfile.TemporaryDirectory() as tmp, mock.patch.multiple(
                    autofix, find_issue=mock.Mock(return_value=5),
                    read_state=mock.Mock(return_value=({"problems": {"R386": gave_up}}, None)),
                    ensure_sglang_repo=mock.Mock(), ensure_source_repo=mock.Mock(),
                    workflow_yaml_at=mock.Mock(return_value=YAMLS.get),
                    load_problems=mock.Mock(return_value=[problem()]), start_attempt=start, deepen_clone=mock.Mock()):
                gh = FakeGitHub(["failed", "failed", "passed"], pulls={53923: {"state": "closed", "merged_at": merged}})
                autofix.fix_phase("t", "o/r", "live", 3, gh, Path(tmp), NOW)
                state = json.loads((Path(tmp) / autofix.STATE_FILE).read_text())["state"]
            self.assertEqual((state["problems"]["R386"]["attempts"], start.call_count), (after, after - attempts))


SPUR_YAML = """
on:
  workflow_dispatch:
    inputs:
      ref:
        description: 'Branch, tag or SHA to test.'
      suite:
        options: [stage-a-test-1-gpu-small-amd, stage-b-test-1-gpu-small-amd-mi35x, all]
"""
MI35X = "stage-b-test-1-gpu-small-amd-mi35x (rocm10, linux-mi35x-gpu-1)"


class CrusoeTest(unittest.TestCase):
    """Re-running an MI35x 1-GPU failure on Crusoe first, ARC as the fallback."""

    yaml = staticmethod({**YAMLS, "test-amd-mi35x-spur.yml": SPUR_YAML,
                         "pr-test-amd.yml": PR_TEST_YAML + "\n  stage-b-test-1-gpu-small-amd-mi35x:\n    if: "
                         "contains(format(',{0},', inputs.target_stage), ',stage-b-test-1-gpu-small-amd-mi35x,')\n"}.get)

    def test_after_49389_a_spur_failure_falls_back_to_arc_on_the_same_gpu(self):
        # sglang#49389 runs the scheduled MI35x stage-b job on Spur itself: the failure names that runner.
        on_spur = "stage-b-test-1-gpu-small-amd-mi35x (rocm10, linux-sglang-mi35x-spur)"
        self.assertEqual(af_ci.job_family(on_spur), af_ci.job_family(MI35X))
        self.assertIsNotNone(af_ci.crusoe_recipe_for("pr-test-amd.yml", on_spur, self.yaml))
        plan = {"tests": [[TEST_FILE, TEST_FUNC]],
                "jobs": [{"job_id": 1, "job_name": on_spur, "run_url": "u", "labels": ["linux-sglang-mi35x-spur"]}],
                "recipe": {"workflow": "pr-test-amd.yml", "families": [af_ci.job_family(on_spur)], "gpu": "mi35x"}}
        run = {"id": 9, "path": ".github/workflows/pr-test-amd.yml", "head_sha": "abc", "status": "completed",
               "html_url": "u"}
        arc_job = [{"id": 2, "name": MI35X, "status": "completed", "labels": ["linux-mi35x-gpu-1"], "html_url": "j"}]
        rec = {"head_sha": "abc", "fix": {"fix_kind": "root-cause"}}
        self.assertTrue(af_ci.verify_run(plan, rec, run, arc_job, lambda _: PASSED_LOG)["ok"])
        mi300 = [{**arc_job[0], "labels": ["linux-mi300-1gpu-sglang"]}]
        self.assertFalse(af_ci.verify_run(plan, rec, run, mi300, lambda _: PASSED_LOG)["ok"])

    def test_suites_come_from_the_spur_workflow(self):
        # sglang#49387 adds the 8-GPU stage-c suite to the Spur workflow's options.
        stage_c = "stage-c-test-large-8-gpu-amd-mi35x (rocm10, linux-mi35x-gpu-8, 0)"
        self.assertIsNone(af_ci.crusoe_recipe_for("pr-test-amd.yml", stage_c, self.yaml))
        with_c = SPUR_YAML.replace("stage-b-test-1-gpu-small-amd-mi35x, all]",
                                   "stage-b-test-1-gpu-small-amd-mi35x, stage-c-test-large-8-gpu-amd-mi35x, all]")
        self.assertIsNotNone(af_ci.crusoe_recipe_for("pr-test-amd.yml", stage_c,
                                                     {**YAMLS, "test-amd-mi35x-spur.yml": with_c}.get))
        # stage-a is offered too, but the scheduled stage-a runs on MI300: not the same GPU.
        stage_a = "stage-a-test-1-gpu-small-amd (rocm10, linux-mi300-1gpu-sglang)"
        self.assertIsNone(af_ci.crusoe_recipe_for("pr-test-amd.yml", stage_a, self.yaml))

    def test_only_the_mi35x_suite_goes_to_crusoe(self):
        r = af_ci.crusoe_recipe_for("pr-test-amd.yml", MI35X, self.yaml)
        self.assertEqual((r.workflow, r.dispatch_ref, r.ref_input), ("test-amd-mi35x-spur.yml", "main", "ref"))
        self.assertEqual(dict(r.inputs), {"suite": "stage-b-test-1-gpu-small-amd-mi35x", "rocm_version": "rocm10"})
        # The MI300 suite would change GPUs; nightly and extra jobs have no Spur suite.
        self.assertIsNone(af_ci.crusoe_recipe_for("pr-test-amd.yml", SMALL, self.yaml))
        self.assertIsNone(af_ci.crusoe_recipe_for("nightly-test-amd.yml", MI35X, self.yaml))
        # A Spur workflow without a ref input cannot test a branch.
        self.assertIsNone(af_ci.crusoe_recipe_for("pr-test-amd.yml", MI35X, {**YAMLS, "test-amd-mi35x-spur.yml": "on: {}"}.get))

    def test_the_plan_carries_crusoe_first_and_arc_as_fallback(self):
        r, _ = af_ci.recipe_for("pr-test-amd.yml", MI35X, self.yaml)
        recipes = af_select.plan_recipes([(r, {"workflow": "pr-test-amd.yml", "job_name": MI35X})], self.yaml)
        self.assertEqual(recipes["recipe"]["workflow"], "test-amd-mi35x-spur.yml")
        self.assertEqual(recipes["recipe"]["families"], [af_ci.job_family("stage-b-test-1-gpu-small-amd-mi35x-spur")])
        self.assertEqual(recipes["fallback_recipe"]["inputs"]["target_stage"], "stage-b-test-1-gpu-small-amd-mi35x")
        self.assertEqual((recipes["recipe"]["gpu"], recipes["fallback_recipe"]["gpu"]), ("mi35x", "mi35x"))
        r, _ = af_ci.recipe_for("pr-test-amd.yml", SMALL, self.yaml)
        self.assertNotIn("fallback_recipe", af_select.plan_recipes([(r, {"workflow": "pr-test-amd.yml", "job_name": SMALL})],
                                                                 self.yaml))

    def test_main_is_dispatched_only_with_the_autofix_commit_as_input(self):
        gh = af_github.GitHub("t", "w")
        spur = {"workflow": "test-amd-mi35x-spur.yml", "inputs": {"suite": "s"}, "dispatch_ref": "main", "ref_input": "ref"}
        with mock.patch.object(gh, "_write") as write:
            gh.dispatch("bingxche/autofix-r1-x", SHA, spur)
        # The commit, not the branch name: its checkout logs `HEAD is now at <sha7>`.
        self.assertEqual(write.call_args.kwargs["json"], {"ref": "main", "inputs": {"suite": "s", "ref": SHA}})
        for bad in ({**spur, "ref_input": ""}, spur):
            with mock.patch.object(gh, "_write") as write, self.assertRaises(RuntimeError):
                gh.dispatch("bingxche/autofix-r1-x", "main" if bad is spur else SHA, bad)
            write.assert_not_called()

    def test_a_second_crusoe_dispatch_in_one_tick_counts_as_busy(self):
        gh = af_github.GitHub("t", "w")
        spur = {"workflow": "test-amd-mi35x-spur.yml", "inputs": {}, "dispatch_ref": "main", "ref_input": "ref"}
        with mock.patch.object(gh, "_get", return_value={"workflow_runs": []}):
            self.assertFalse(gh.dispatch_busy("test-amd-mi35x-spur.yml"))
            with mock.patch.object(gh, "_write"):
                gh.dispatch("bingxche/autofix-r1-x", SHA, spur)
            # GitHub may not list our run yet; ours would cancel it.
            self.assertTrue(gh.dispatch_busy("test-amd-mi35x-spur.yml"))

    def test_our_run_on_main_is_the_one_created_while_we_dispatched(self):
        gh = mock.Mock()
        gh.branch_runs.return_value = [
            {"id": 4, "created_at": "2026-11-09T15:20:00Z", "actor": {"login": "bingxche"}},  # by hand, later
            {"id": 3, "created_at": "2026-11-09T15:04:01Z", "actor": {"login": "bingxche"}},
            {"id": 2, "created_at": "2026-11-09T15:04:00Z", "actor": {"login": "michaelzhang-ai"}},
            {"id": 1, "created_at": "2026-11-09T15:03:00Z", "actor": {"login": "bingxche"}},  # by hand, earlier
        ]
        recipe = {"workflow": "test-amd-mi35x-spur.yml", "dispatch_ref": "main"}
        started, after = (datetime(2026, 11, 9, 15, 4, 0, tzinfo=timezone.utc),
                          datetime(2026, 11, 9, 15, 4, 2, tzinfo=timezone.utc))
        run = af_github.find_dispatched_run(gh, recipe, "bingxche/autofix-r1-x", SHA, after, started)
        self.assertEqual(run["id"], 3)
        gh.branch_runs.return_value = gh.branch_runs.return_value[:1] + gh.branch_runs.return_value[2:]
        self.assertIsNone(af_github.find_dispatched_run(gh, recipe, "bingxche/autofix-r1-x", SHA, after, started))

    def plan(self):
        return {"tests": [[TEST_FILE, TEST_FUNC]], "jobs": [],
                "recipe": {"workflow": "test-amd-mi35x-spur.yml", "ref_input": "ref", "gpu": "mi35x",
                           "families": [af_ci.job_family("stage-b-test-1-gpu-small-amd-mi35x-spur")]}}

    def test_a_crusoe_run_is_checked_against_the_commit_in_its_log(self):
        rec = {"head_sha": "abcdef1234", "fix": {"fix_kind": "root-cause"}}
        run = {"id": 9, "path": ".github/workflows/test-amd-mi35x-spur.yml", "head_sha": "mainsha",
               "status": "completed", "html_url": "u"}
        jobs = [{"id": 1, "name": "stage-b-test-1-gpu-small-amd-mi35x-spur", "status": "completed",
                 "labels": ["linux-sglang-mi35x-spur"], "html_url": "j"}]
        ours = "2026-11-09T01:00:00Z HEAD is now at abcdef1 fix\n" + PASSED_LOG
        self.assertTrue(af_ci.verify_run(self.plan(), rec, run, jobs, lambda _: ours)["ok"])
        v = af_ci.verify_run(self.plan(), rec, run, jobs, lambda _: "HEAD is now at 0000000 main\n" + PASSED_LOG)
        self.assertEqual((v["ok"], v["inconclusive"]), (False, True))
        # A reused workspace is reset to the last job's commit first, and the install script checks out
        # dependencies after: only actions/checkout's own line counts, and it must be the pushed commit.
        reused = ("HEAD is now at 0000000 last job\n##[group]Checking out the ref\nHEAD is now at abcdef1 fix\n"
                  "HEAD is now at 1111111 aiter\n" + PASSED_LOG)
        self.assertTrue(af_ci.verify_run(self.plan(), rec, run, jobs, lambda _: reused)["ok"])
        # git prints a longer abbreviation when 7 characters are ambiguous: all of it must match.
        for sha, ok in (("abcdef12", True), ("abcdef1f", False)):
            log = f"HEAD is now at {sha} x\n" + PASSED_LOG
            self.assertEqual(af_ci.verify_run(self.plan(), rec, run, jobs, lambda _: log)["ok"], ok)
        other = "HEAD is now at abcdef1 fix\n##[group]Checking out the ref\nHEAD is now at abcdef9 other\n" + PASSED_LOG
        v = af_ci.verify_run(self.plan(), rec, run, jobs, lambda _: other)
        self.assertEqual((v["ok"], v["inconclusive"]), (False, True))
        # A test that did not run (the suite stopped at an earlier failure) cannot tell either.
        other = "HEAD is now at abcdef1 fix\n" + PASSED_LOG.replace(TEST_FILE, "test/registered/a/test_z.py")
        v = af_ci.verify_run(self.plan(), rec, run, jobs, lambda _: other)
        self.assertEqual((v["ok"], v["inconclusive"]), (False, True))
        # A real failure is not inconclusive.
        v = af_ci.verify_run(self.plan(), rec, run, jobs, lambda _: "HEAD is now at abcdef1 fix\n" + FAILED_LOG)
        self.assertEqual((v["ok"], v["inconclusive"]), (False, False))

    def test_fallback_to_arc_only_when_crusoe_cannot_tell(self):
        arc = {"workflow": "pr-test-amd.yml", "inputs": {"target_stage": "x"}}
        for inconclusive, falls_back in ((True, True), (False, False)):
            plan = {"recipe": {"workflow": "test-amd-mi35x-spur.yml"}, "fallback_recipe": dict(arc)}
            rec, entry, gh = {"branch": "bingxche/autofix-r1-x", "head_sha": SHA}, {"run_id": 9}, mock.Mock()
            self.assertEqual(autofix.try_fallback(plan, rec, entry, {"inconclusive": inconclusive}, gh), falls_back)
            if falls_back:
                self.assertEqual((plan["recipe"], entry["run_id"]), (arc, None))
                gh.dispatch.assert_called_once_with("bingxche/autofix-r1-x", SHA, arc)
            else:
                gh.dispatch.assert_not_called()

    def test_a_failed_arc_dispatch_leaves_the_crusoe_plan_as_it_was(self):
        crusoe, arc = {"workflow": "test-amd-mi35x-spur.yml"}, {"workflow": "pr-test-amd.yml", "inputs": {}}
        plan = {"recipe": crusoe, "fallback_recipe": arc}
        rec, entry, gh = {"branch": "bingxche/autofix-r1-x", "head_sha": SHA}, {"run_id": 9}, mock.Mock()
        gh.dispatch.side_effect = RuntimeError("502")
        with self.assertRaises(RuntimeError):
            autofix.try_fallback(plan, rec, entry, {"inconclusive": True}, gh)
        # The next tick reads the Crusoe run again and can still fall back.
        self.assertEqual((plan["recipe"], plan["fallback_recipe"], entry["run_id"]), (crusoe, arc, 9))

    def test_a_busy_crusoe_queue_sends_the_run_to_arc(self):
        arc = {"workflow": "pr-test-amd.yml", "inputs": {}}
        plan = {"recipe": {"workflow": "test-amd-mi35x-spur.yml", "inputs": {}, "dispatch_ref": "main",
                           "ref_input": "ref"}, "fallback_recipe": arc}
        rec = {"branch": "bingxche/autofix-r1-x", "base_sha": "b", "message": "m"}
        gh = mock.Mock()
        gh.dispatch_busy.return_value = True
        with mock.patch.multiple(autofix, clean_checkout=mock.Mock(), git=mock.Mock(),
                                 push_branch=mock.Mock(return_value="sha")):
            autofix.push_and_dispatch(plan, rec, b"patch", gh)
        gh.dispatch.assert_called_once_with("bingxche/autofix-r1-x", "sha", arc)
        self.assertEqual(rec["head_sha"], "sha")
        self.assertEqual(plan["arc_because"], "Crusoe is busy")

    def test_a_failed_crusoe_dispatch_goes_to_arc(self):
        arc = {"workflow": "pr-test-amd.yml", "inputs": {}}
        crusoe = {"workflow": "test-amd-mi35x-spur.yml", "inputs": {}, "dispatch_ref": "main", "ref_input": "ref"}
        plan = {"recipe": crusoe, "fallback_recipe": arc}
        rec = {"branch": "bingxche/autofix-r1-x", "base_sha": "b", "message": "m"}
        gh = mock.Mock()
        gh.dispatch_busy.return_value = False
        gh.dispatch.side_effect = [RuntimeError("422 unexpected input"), None]
        with mock.patch.multiple(autofix, clean_checkout=mock.Mock(), git=mock.Mock(),
                                 push_branch=mock.Mock(return_value="sha")):
            autofix.push_and_dispatch(plan, rec, b"patch", gh)
        self.assertEqual(gh.dispatch.call_args.args, ("bingxche/autofix-r1-x", "sha", arc))
        self.assertEqual(plan["recipe"], arc)
        self.assertLessEqual(rec["dispatch_started"], rec["dispatched_at"])

    def test_a_log_github_cannot_serve_yet_is_read_again(self):
        rec = {"head_sha": SHA, "fix": {"fix_kind": "root-cause"}}
        run = {"id": 9, "path": ".github/workflows/test-amd-mi35x-spur.yml", "status": "completed", "html_url": "u"}
        jobs = [{"id": 1, "name": "stage-b-test-1-gpu-small-amd-mi35x-spur", "status": "completed",
                 "labels": ["linux-sglang-mi35x-spur"], "html_url": "j"}]
        v = af_ci.verify_run(self.plan(), rec, run, jobs, lambda _: "[Failed to fetch logs: HTTP 404]")
        self.assertFalse(v["done"])
        gh = af_github.GitHub("t")
        with mock.patch.object(af_github, "download_job_logs",
                               side_effect=["[Failed to fetch logs: HTTP 404]", "log", "other"]) as dl:
            self.assertEqual([gh.job_log(1), gh.job_log(1), gh.job_log(1)],
                             ["[Failed to fetch logs: HTTP 404]", "log", "log"])
        self.assertEqual(dl.call_count, 2)


class ArtifactTest(unittest.TestCase):
    """The failing run's log artifacts reach the fix agent (R313: the worker log lived only there)."""

    ARTIFACTS = [
        {"id": 1, "name": "diffusion-failures-amd-2gpu-rocm720-0-1", "size_in_bytes": 8000, "expired": False},
        {"id": 2, "name": "diffusion-failures-amd-2gpu-rocm10-0-1", "size_in_bytes": 8000, "expired": False},
        {"id": 3, "name": "zimage-turbo-outputs-rocm720", "size_in_bytes": 80000, "expired": False},
        {"id": 4, "name": "server-logs", "size_in_bytes": 10**9, "expired": False},
        {"id": 5, "name": "old-logs", "size_in_bytes": 10, "expired": True},
    ]

    @staticmethod
    def write_zip(artifact, path):
        """An artifact like the diffusion one: a long log, a binary, and a disagg-style log tarball."""
        tar = io.BytesIO()
        with tarfile.open(fileobj=tar, mode="w:gz") as tf:
            data = b"prefill server: HIP out of memory\n"
            info = tarfile.TarInfo("./prefill/server.log")
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
        with zipfile.ZipFile(path, "w") as zf:
            zf.writestr("zimage_turbo_bcg_tp2.log", b"x" * 3_000_000 + b"\nhipErrorCapturedEvent in watchdog\n")
            zf.writestr("frame.png", b"\x89PNG\0\0binary")
            zf.writestr("disagg_logs.tar.gz", tar.getvalue())

    def test_only_log_artifacts_of_the_failed_rocm_version(self):
        gh = af_github.GitHub("t")
        downloaded = []

        def download(tok, artifact, path):
            downloaded.append(artifact["id"])
            self.write_zip(artifact, path)

        with mock.patch.object(gh, "_get", return_value={"artifacts": self.ARTIFACTS}) as get, \
                mock.patch.object(af_github, "_download_artifact_archive", download):
            files = gh.log_artifacts(42679924010, "rocm720")
            self.assertIs(gh.log_artifacts(42679924010, "rocm720"), files)  # once per run
        self.assertEqual((downloaded, get.call_count), ([1], 1))
        name = "diffusion-failures-amd-2gpu-rocm720-0-1"
        self.assertEqual(list(files), [f"{name}/disagg_logs.tar.gz/prefill/server.log",
                                       f"{name}/zimage_turbo_bcg_tp2.log"])
        self.assertEqual(files[f"{name}/disagg_logs.tar.gz/prefill/server.log"], "prefill server: HIP out of memory\n")
        text = files[f"{name}/zimage_turbo_bcg_tp2.log"]
        self.assertTrue(text.endswith("hipErrorCapturedEvent in watchdog\n"))  # the tail is kept
        self.assertEqual(len(text), af_config.MAX_ARTIFACT_FILE_CHARS)

    def test_the_prompt_names_the_artifacts_as_one_folder(self):
        files = {"problem.md": "", **{f"artifacts/1/a/{i}.log": "" for i in range(500)}}
        self.assertEqual(af_agents.context_list(files), ".ci-context/problem.md, .ci-context/artifacts/ (500 files)")

    def test_the_agent_gets_them_in_its_context(self):
        plan = {**AttemptTest.PLAN, "jobs": [{"job_id": 7, "job_name": SMALL.replace("rocm10", "rocm720"),
                                              "run_url": "https://github.com/sgl-project/sglang/actions/runs/42",
                                              "workflow": "pr-test-amd.yml", "sha": "s", "labels": [], "tests": []}]}
        gh = mock.Mock()
        gh.job_log.return_value = FAILED_LOG
        gh.log_artifacts.return_value = {"diffusion-failures/worker.log": "hipErrorCapturedEvent"}
        seen = {}

        def fix_agent(wt, plan, attempt, base, context, feedback=""):
            seen.update(context)
            return {"status": "no-fix", "reason": "x"}

        with tempfile.TemporaryDirectory() as tmp, mock.patch.multiple(
                af_agents, gateway_serves=mock.Mock(return_value=True),
                git=mock.Mock(return_value="base\n"), create_agent_worktree=mock.Mock(return_value=Path(tmp)),
                remove_agent_worktree=mock.Mock(), collect_ci_runtime_env=mock.Mock(return_value=""),
                run_fix_agent=fix_agent, ShadowReview=mock.Mock()):
            af_agents.start_attempt(plan, 1, gh, "base")
        gh.log_artifacts.assert_called_once_with(42, "rocm720", prefer="stage-b-test-1-gpu-small-amd")
        self.assertEqual(seen["artifacts/42/diffusion-failures/worker.log"], "hipErrorCapturedEvent")

    def test_a_log_without_the_tests_segments_gives_its_tail(self):
        # R641 (Dec 6): two tests of a file the log has no segment for gave the agent "\n\n".
        plan = {**AttemptTest.PLAN, "tests": [["test/x/test_vla.py", "test_http[base]"], ["test/x/test_vla.py", "test_http[robotwin]"]],
                "jobs": [{"job_id": 7, "job_name": SMALL, "run_url": "https://github.com/sgl-project/sglang/actions/runs/42",
                          "workflow": "pr-test-amd.yml", "sha": "s", "labels": [], "tests": []}]}
        gh = mock.Mock()
        gh.job_log.return_value = "2026-12-06T13:00:00.0000000Z E   AssertionError: assert 5 == 10\n"
        gh.log_artifacts.return_value = {}
        seen = {}

        def fix_agent(wt, plan, attempt, base, context, feedback=""):
            seen.update(context)
            return {"status": "no-fix", "reason": "x"}

        with tempfile.TemporaryDirectory() as tmp, mock.patch.multiple(
                af_agents, gateway_serves=mock.Mock(return_value=True),
                git=mock.Mock(return_value="base\n"), create_agent_worktree=mock.Mock(return_value=Path(tmp)),
                remove_agent_worktree=mock.Mock(), collect_ci_runtime_env=mock.Mock(return_value=""),
                run_fix_agent=fix_agent, ShadowReview=mock.Mock()):
            af_agents.start_attempt(plan, 1, gh, "base")
        self.assertIn("assert 5 == 10", seen["logs/7.txt"])


class FixReportFollowUpTest(unittest.TestCase):
    """An unreadable report is asked for once more, in the fix agent's own session."""

    PLAN = {"id": "R678", "name": "TileLang crash"}
    GOOD = "```json autofix\n" + json.dumps(fix_report()) + "\n```"

    def run_agent(self, *replies, diffs=("d", "d", "d"), gate=(), context=None):
        agent = mock.Mock(side_effect=list(replies))
        with mock.patch.object(af_agents, "claude_code_analyze", agent), \
                mock.patch.object(af_agents, "gate_patch", mock.Mock(return_value=list(gate))), \
                mock.patch.object(af_agents, "staged_diff", mock.Mock(side_effect=list(diffs))):
            try:
                out = af_agents.run_fix_agent(Path("."), self.PLAN, 1, "base", context or {"problem.md": "x"})
            except utils.ModelUnavailable:
                raise
            except (ValueError, RuntimeError) as exc:
                out = exc
        return out, agent.call_args_list

    def test_a_readable_report_needs_no_follow_up(self):
        out, calls = self.run_agent(self.GOOD)
        self.assertEqual(out["fix_kind"], "root-cause")
        self.assertEqual(len(calls), 1)
        self.assertTrue(calls[0].kwargs["session_id"])
        self.assertFalse(calls[0].kwargs.get("resume"))

    def test_the_agent_knows_its_deadline_and_when_probes_are_closed(self):
        start = datetime(2026, 12, 19, 3, 8, 53, tzinfo=timezone.utc).timestamp()  # R10164's attempt 1
        with mock.patch.object(af_agents.time, "time", return_value=start):
            _, calls = self.run_agent(self.GOOD)
        prompt = calls[0].args[0]
        self.assertIn("\nDeadline: 05:08 UTC, 120 minutes after this prompt\n", prompt)
        self.assertIn("\nGPU probes closed: 03:25-05:00 UTC\n", prompt)
        self.assertEqual(calls[0].kwargs["extra_env"], {"AUTOFIX_DEADLINE": str(int(start) + 7200)})
        with mock.patch.object(af_agents.time, "time", return_value=start - 86400):  # a Friday
            _, calls = self.run_agent(self.GOOD)
        self.assertIn("\nGPU probes closed: none\n", calls[0].args[0])
        self.PLAN = {**self.PLAN, "repo": "sgl-project/sgl-amd-mono"}  # only sglang worktrees can be probed
        _, calls = self.run_agent(self.GOOD)
        self.assertNotIn("GPU probes", calls[0].args[0])
        self.assertIn("\nDeadline: ", calls[0].args[0])

    def test_the_models_the_failing_logs_load_are_fetched_for_every_probe(self):
        context = {"problem.md": "x", "suspect-pr.diff": "--model-path org/not-a-log",
                   "logs/1.txt": "command=sglang serve --model-path Qwen/Qwen3-8B --host 127.0.0.1\n"}
        _, calls = self.run_agent(self.GOOD, context=context)
        self.assertIn("\nGPU probe models: Qwen/Qwen3-8B\n", calls[0].args[0])
        self.assertEqual(calls[0].kwargs["extra_env"]["AUTOFIX_PROBE_MODELS"], "Qwen/Qwen3-8B")
        self.PLAN = {**self.PLAN, "repo": "sgl-project/sgl-amd-mono"}  # its worktrees are not probed
        _, calls = self.run_agent(self.GOOD, context=context)
        self.assertNotIn("GPU probe models", calls[0].args[0])
        self.assertNotIn("AUTOFIX_PROBE_MODELS", calls[0].kwargs["extra_env"])

    def test_the_same_session_re_emits_the_block(self):
        out, calls = self.run_agent("```json autofix\n{\"root_cause\": \"x\",\n```", self.GOOD)
        self.assertEqual(out["fix_kind"], "root-cause")
        first, again = calls
        self.assertEqual(again.kwargs["session_id"], first.kwargs["session_id"])
        self.assertTrue(again.kwargs["resume"])
        self.assertNotIn("context_files", again.kwargs)
        prompt = again.args[0]
        self.assertTrue(prompt.startswith("Task: CI Autofix\n"))
        self.assertIn("Follow-up: report", prompt)
        self.assertIn("Error: ", prompt)
        self.assertLessEqual(again.kwargs["max_turns"], af_config.FOLLOW_UP_MAX_TURNS)

    def test_only_once(self):
        out, calls = self.run_agent("no block", "still no block")
        self.assertIsInstance(out, ValueError)
        self.assertEqual(len(calls), 2)

    def test_a_pr_text_over_the_limit_is_rewritten_in_the_same_session(self):
        # R678 (Dec 10) and R701 (Dec 13) gave up on the word count after the fix had passed the gate.
        long = fix_report(motivation=fix_report()["pr"]["motivation"] + " word" * 300)
        out, calls = self.run_agent("```json autofix\n" + json.dumps(long) + "\n```", self.GOOD)
        self.assertEqual(out["fix_kind"], "root-cause")
        self.assertIn("words", calls[1].args[0])
        self.assertTrue(calls[1].kwargs["resume"])
        self.assertEqual(calls[1].kwargs["tools"], ("Read",))
        # The readable report keeps its findings: only the PR text comes from the follow-up.
        other = fix_report()
        other["root_cause"] = "something else"
        out, _ = self.run_agent("```json autofix\n" + json.dumps(long) + "\n```",
                                "```json autofix\n" + json.dumps(other) + "\n```")
        self.assertEqual(out["root_cause"], long["root_cause"])
        self.assertEqual(out["pr"], other["pr"])
        # A follow-up of another kind (or a no-fix) changes nothing: the gate judges the original.
        for reply in (json.dumps(fix_report("workaround")), '{"status": "no-fix", "reason": "x"}'):
            out, _ = self.run_agent("```json autofix\n" + json.dumps(long) + "\n```",
                                    "```json autofix\n" + reply + "\n```")
            self.assertEqual(out, long)
        # An unreadable follow-up leaves the long text to the gate too.
        out, _ = self.run_agent("```json autofix\n" + json.dumps(long) + "\n```", "no block")
        self.assertEqual(out["pr"], long["pr"])
        # A patch the gate rejects anyway is not worth a follow-up.
        out, calls = self.run_agent("```json autofix\n" + json.dumps(long) + "\n```", gate=["forbidden path"])
        self.assertEqual(len(calls), 1)
        # A follow-up that cannot run leaves the long text to the gate, as before.
        out, _ = self.run_agent("```json autofix\n" + json.dumps(long) + "\n```", RuntimeError("timed out"))
        self.assertEqual(af_pr.check_pr_text(out)[0][:16], "the PR text has ")

    def test_a_follow_up_that_changes_files_is_rejected(self):
        out, _ = self.run_agent("no block", self.GOOD, diffs=("d", "d2"))
        self.assertIsInstance(out, RuntimeError)  # ends the attempt
        self.assertIn("changed files", str(out))
        # Also when the follow-up then failed.
        out, _ = self.run_agent("no block", RuntimeError("timed out"), diffs=("d", "d2"))
        self.assertIn("changed files", str(out))

    def test_a_failed_follow_up_is_still_a_report_problem(self):
        out, _ = self.run_agent("no block", RuntimeError("timed out"))
        self.assertIsInstance(out, ValueError)
        self.assertIn("no ```json autofix```", str(out))
        with self.assertRaises(utils.ModelUnavailable):
            self.run_agent("no block", utils.ModelUnavailable("gone"))


class SmokePlanTest(unittest.TestCase):
    def test_a_smoke_plan_needs_a_dispatch_that_re_runs_a_test(self):
        # Two file-only jobs of one dispatch (no function known) and one named test in another: the plan
        # takes the dispatch with the test, not the one with more jobs.
        named = problem().jobs[0]
        bare = [{**named, "job_id": 20 + i, "analysis": "",
                 "job_name": f"stage-c-test-large-8-gpu-amd-mi35x (rocm10, linux-mi35x-gpu-8, {i})"} for i in range(2)]
        p = af_select.Problem("R1", "x", bare + [named], tests=[(TEST_FILE, TEST_FUNC)])
        gh = mock.Mock()
        gh.run.return_value = {"created_at": "2026-11-09T01:00:00Z", "head_sha": "s"}
        gh.jobs.return_value = []
        with mock.patch.multiple(autofix, workflow_yaml_at=mock.Mock(return_value=YAMLS.get)):
            plan = autofix.smoke_plan("t", "o/r", gh, "2026-11-09", "R1", "base", problem=p)
        self.assertEqual(plan["tests"], [[TEST_FILE, TEST_FUNC]])
        self.assertEqual(plan["recipe"]["inputs"]["target_stage"], "stage-b-test-1-gpu-small-amd")
        # None at all: no plan, rather than one that passes on any log.
        p = af_select.Problem("R1", "x", bare, tests=[(TEST_FILE, TEST_FUNC)])
        with mock.patch.multiple(autofix, workflow_yaml_at=mock.Mock(return_value=YAMLS.get)):
            self.assertIsNone(autofix.smoke_plan("t", "o/r", gh, "2026-11-09", "R1", "base", problem=p))

    def test_a_plan_without_tests_proves_nothing(self):
        t = VerifyRunTest()
        v = autofix.verify_run({**t.PLAN, "tests": []}, t.REC, t.RUN, t.jobs(), lambda _: PASSED_LOG)
        self.assertEqual((v["ok"], v["inconclusive"], v["reasons"]), (False, True, ["the plan names no test"]))


class ShepherdTest(unittest.TestCase):
    """The bot's open PRs and the next step for each (advice only)."""

    NOW = datetime(2026, 12, 16, 12, tzinfo=timezone.utc)
    R720 = SMALL.replace("rocm10", "rocm720")
    STAGE_C = "stage-c-test-large-8-gpu-amd-mi35x (rocm10, linux-mi35x-gpu-8, 1)"
    DATA = {"workflow": "test-amd-mi35x-spur.yml", "families": ["x-spur|"], "tests": [[TEST_FILE, TEST_FUNC]],
            "failed": {"workflow": "pr-test-amd.yml", "families": [af_ci.job_family(SMALL)]}}

    def row(self, **kw):
        row = {"repo": "sgl-project/sglang", "opened": "2026-12-15T00:00:00Z", "draft": False, "conflicts": False,
               "fix_kind": "root-cause", "lanes": [af_ci.job_family(SMALL)], "run_ci": True, "ci": "success",
               "review": "", "main": "failed", "main_at": "2026-12-16T01:00:00Z"}
        row.update(kw)
        return row

    def status(self, gh, data=None):
        return af_shepherd.main_status(gh, gh.job_log, self.DATA if data is None else data)

    def test_tests_on_main_are_read_from_the_lane_that_failed(self):
        # The lane is the failed one (`failed`), not the Crusoe re-run's; another lane's run says nothing.
        gh = TimelineGitHub([("2026-12-16T01:10:00Z", {self.R720: False}),
                             ("2026-12-15T13:10:00Z", {SMALL: True})])
        status, run = self.status(gh)
        self.assertEqual((status, run["created_at"]), ("passed", "2026-12-15T13:10:00Z"))
        self.assertEqual(self.status(TimelineGitHub([("2026-12-16T01:10:00Z", {SMALL: False})]))[0], "failed")
        self.assertEqual(self.status(TimelineGitHub([])), ("unknown", {}))
        self.assertEqual(self.status(TimelineGitHub([]), {}), ("unknown", {}))

    def test_every_lane_must_pass(self):
        data = {**self.DATA, "failed": {"workflow": "pr-test-amd.yml",
                                        "families": [af_ci.job_family(SMALL), af_ci.job_family(self.STAGE_C)]}}
        for order in ((SMALL, self.STAGE_C), (self.STAGE_C, SMALL)):
            jobs = dict.fromkeys(order)
            jobs[SMALL], jobs[self.STAGE_C] = True, False
            gh = TimelineGitHub([("2026-12-16T01:10:00Z", jobs)])
            self.assertEqual(self.status(gh, data)[0], "failed", order)

    def test_a_pass_must_name_each_test(self):
        # A test the newest run did not show (one of two), or a pass no line names, is no pass;
        # an older run's pass does not stand in for it.
        data = {**self.DATA, "tests": [[TEST_FILE, TEST_FUNC], ["test/other.py", "test_gone"]]}
        gh = TimelineGitHub([("2026-12-16T01:10:00Z", {SMALL: True}), ("2026-12-15T01:10:00Z", {SMALL: True})])
        status, run = self.status(gh, data)
        self.assertEqual((status, run["created_at"]), ("unknown", "2026-12-16T01:10:00Z"))
        with mock.patch.object(af_shepherd, "test_outcome", return_value=af_ci.Outcome("passed", named=False)):
            self.assertEqual(self.status(gh)[0], "unknown")
        # A lane still running is skipped for the newest finished one.
        gh = TimelineGitHub([("2026-12-16T13:10:00Z", {SMALL: None}, "running"),
                             ("2026-12-16T01:10:00Z", {SMALL: False})])
        self.assertEqual(self.status(gh)[1]["created_at"], "2026-12-16T01:10:00Z")

    def test_each_test_is_judged_in_the_lanes_that_run_it(self):
        # One dispatch covers two stages, each running its own file: both pass, so the PR passes;
        # a test no lane runs any more is not shown to pass.
        data = {**self.DATA, "tests": [[TEST_FILE, TEST_FUNC], ["test/b.py", "test_b"]],
                "failed": {"workflow": "pr-test-amd.yml",
                           "families": [af_ci.job_family(SMALL), af_ci.job_family(self.STAGE_C)]}}
        gh = TimelineGitHub([("2026-12-16T01:10:00Z", {SMALL: True, self.STAGE_C: True})])
        where = {(af_ci.job_family(SMALL), TEST_FILE), (af_ci.job_family(self.STAGE_C), "test/b.py")}

        def ran(jobs, job_log, test, known):
            return "passed" if (af_shepherd.lane_of(jobs[0]["name"]), test[0]) in where else "not-run"
        with mock.patch.object(af_shepherd, "test_status", side_effect=ran):
            self.assertEqual(self.status(gh, data)[0], "passed")
            where.discard((af_ci.job_family(self.STAGE_C), "test/b.py"))
            self.assertEqual(self.status(gh, data)[0], "unknown")

    def test_a_failure_in_any_partition_outweighs_a_pass(self):
        part = SMALL.replace(", 3)", ", 1)")
        for jobs in ({SMALL: True, part: False}, {part: False, SMALL: True}):
            gh = TimelineGitHub([("2026-12-16T01:10:00Z", jobs)])
            self.assertEqual(self.status(gh)[0], "failed", list(jobs))

    def test_the_log_budget_leaves_a_lane_unknown(self):
        gh = TimelineGitHub([("2026-12-16T01:10:00Z", {SMALL: False})])
        budget = af_shepherd.Budget()
        budget.logs = af_shepherd.MAX_LOGS
        self.assertEqual(af_shepherd.main_status(gh, budget.reader(gh), self.DATA, budget)[0], "unknown")
        # A marker of an unexpected shape says nothing; it raises nothing.
        self.assertEqual(self.status(gh, {**self.DATA, "failed": True, "tests": [["x"]]}), ("unknown", {}))

    def test_mono_weekly_is_its_nightly(self):
        self.assertEqual(af_shepherd.lane_of("weekly (deepseek_v41)"), af_ci.job_family("nightly (deepseek_v41)"))

    def test_next_step(self):
        step = af_shepherd.next_step
        self.assertEqual(step(self.row(), self.NOW), "waiting for a review")
        self.assertEqual(step(self.row(ci="in_progress"), self.NOW), "waiting for its CI")
        self.assertIn("could not be read", step(self.row(review="unreadable", opened="2026-12-10T00:00:00Z"), self.NOW))
        self.assertNotIn("no review", step(self.row(review="unreadable", opened="2026-12-10T00:00:00Z"), self.NOW))
        self.assertTrue(step(self.row(main="passed"), self.NOW).startswith("its tests pass on main (2026-12-16)"))
        self.assertIn("no longer fixed", step(self.row(lanes=["x|rocm720"]), self.NOW))
        # A lane without a ROCm version (sgl-amd-mono's model, disagg's config) is still fixed.
        self.assertNotIn("no longer fixed", step(self.row(lanes=["nightly|deepseek_v41"]), self.NOW))
        self.assertIn("workaround", step(self.row(fix_kind="workaround"), self.NOW))
        self.assertIn("/tag-and-rerun-ci", step(self.row(run_ci=False), self.NOW))
        # Labelled, but the gate says no test ran on the head commit (rebased, or never approved).
        self.assertIn("/tag-and-rerun-ci", step(self.row(ci="skipped"), self.NOW))
        self.assertNotIn("its CI failed", step(self.row(ci="skipped"), self.NOW))
        self.assertIn("mark it ready", step(self.row(run_ci=False, draft=True), self.NOW))
        self.assertNotIn("its CI failed", step(self.row(draft=True, ci="failure"), self.NOW))
        self.assertNotIn("/tag-and-rerun-ci", step(self.row(run_ci=False, draft=True), self.NOW))
        self.assertNotIn("/tag-and-rerun-ci", step(self.row(run_ci=False, repo="sgl-project/sgl-amd-mono"), self.NOW))
        self.assertIn("its CI failed", step(self.row(ci="failure"), self.NOW))
        # Without `run-ci` sglang's gate fails only because no test ran.
        self.assertNotIn("its CI failed", step(self.row(ci="failure", run_ci=False), self.NOW))
        self.assertIn("rebase", step(self.row(conflicts=True), self.NOW))
        self.assertIn("no review in 2+ days", step(self.row(opened="2026-12-10T00:00:00Z"), self.NOW))
        self.assertEqual(step(self.row(opened="2026-12-10T00:00:00Z", review="APPROVED"), self.NOW),
                         "approved: waiting to merge")

    def test_a_request_for_changes_outweighs_another_approval(self):
        a, b = {"login": "a"}, {"login": "b"}
        self.assertEqual(af_shepherd.review_state([{"user": a, "state": "CHANGES_REQUESTED"},
                                                   {"user": b, "state": "APPROVED"}]), "CHANGES_REQUESTED")
        self.assertEqual(af_shepherd.review_state([{"user": a, "state": "CHANGES_REQUESTED"},
                                                   {"user": a, "state": "APPROVED"}]), "APPROVED")
        self.assertEqual(af_shepherd.review_state([{"user": a, "state": "COMMENTED"}]), "")

    def test_a_gate_that_ran_no_test_is_not_a_ci_failure(self):
        gh = mock.Mock(repo="sgl-project/sglang", reviews=mock.Mock(return_value=[]),
                       check_run=mock.Mock(return_value={"id": 5, "conclusion": "failure"}),
                       annotations=mock.Mock(return_value=[{"message": "Tests were skipped: the PR is a draft, …"}]))
        pr = {"number": 1, "html_url": "u", "title": "t", "created_at": "2026-12-15T00:00:00Z",
              "head": {"sha": "s"}, "labels": [{"name": "run-ci"}]}
        self.assertEqual(af_shepherd.pr_row(gh, gh.job_log, pr, self.NOW)["ci"], "skipped")
        gh.annotations.return_value = [{"message": "Process completed with exit code 1."}]
        self.assertEqual(af_shepherd.pr_row(gh, gh.job_log, pr, self.NOW)["ci"], "failure")

    def test_github_reads(self):
        gh = af_github.GitHub("t")
        with mock.patch.object(gh, "_get", side_effect=[[{"state": "APPROVED"}] * 100, [{"state": "COMMENTED"}]]):
            self.assertEqual(len(gh.reviews(1)), 101)
        with mock.patch.object(gh, "_get", return_value={"statuses": [{"context": "x", "state": "failure"},
                                                                      {"context": "AMD PR test", "state": "success"}]}):
            self.assertEqual(gh.commit_status("s", "AMD PR test"), "success")
        with mock.patch.object(gh, "_get", return_value=None):
            self.assertEqual((gh.check_run("s", "pr-test-finish"), gh.commit_status("s", "x")), ({}, ""))

    def test_a_row_is_kept_when_its_ci_cannot_be_read(self):
        gh = mock.Mock(repo="sgl-project/sglang", check_run=mock.Mock(side_effect=requests.ConnectionError()))
        pr = {"number": 1, "html_url": "u", "title": "t", "created_at": "2026-12-15T00:00:00Z",
              "head": {"sha": "s"}, "labels": []}
        gh.reviews.return_value = [{"user": {"login": "a"}, "state": "CHANGES_REQUESTED"}]
        row = af_shepherd.pr_row(gh, gh.job_log, pr, self.NOW)
        self.assertEqual((row["ci"], row["main"], row["review"]), ("unreadable", "unknown", "CHANGES_REQUESTED"))

    def test_prs_come_from_the_state_and_a_search(self):
        # The state drops a PR when its problem is tried again (R347's #50404); search lags (#58122).
        state = {"problems": {"R708": {"status": "opened", "pr": "https://github.com/sgl-project/sglang/pull/58122"},
                              "R1": {"status": "gave-up", "pr": None},
                              "R2": {"status": "opened", "pr": "https://github.com/sgl-project/sglang/pull/2",
                                     "merged_at": "2026-12-17T10:00:00Z"}}}  # merged: no row, not read
        gh = mock.Mock(search_prs=mock.Mock(return_value=[{"number": 50404}]))  # a fake is sglang's
        gh.at.return_value = mock.Mock(search_prs=mock.Mock(return_value=[]))
        self.assertEqual(af_shepherd.bot_prs(gh, state),
                         {("sgl-project/sglang", 58122): "R708", ("sgl-project/sglang", 50404): ""})
        # A search that fails leaves the state's PRs.
        gh.search_prs.side_effect = requests.ConnectionError()
        self.assertEqual(af_shepherd.bot_prs(gh, state), {("sgl-project/sglang", 58122): "R708"})

    def test_the_bots_own_comment_and_its_age(self):
        made = self.NOW - timedelta(hours=1)
        body = af_shepherd.render([], [], made)
        comments = [{"id": 80, "user": {"login": "someone"}, "body": body},
                    {"id": 81, "user": {"login": "amd-bot"}, "body": body},
                    {"id": 82, "user": {"login": "amd-bot"}, "body": "quote: " + body}]
        self.assertEqual(af_shepherd.table_comment(comments, "amd-bot"), (comments[1], made))
        broken = [{"id": 83, "user": {"login": "amd-bot"}, "body": af_shepherd.MARKER + "later -->"}]
        self.assertEqual(af_shepherd.table_comment(broken, "amd-bot"), (broken[0], None))
        with mock.patch.object(af_shepherd, "bot_prs") as prs:
            self.assertIsNone(af_shepherd.update_open_prs(mock.Mock(), {"problems": {}}, made, self.NOW))
        prs.assert_not_called()

    def test_the_table(self):
        row = {**self.row(main="passed", main_url="https://github.com/x/runs/1"), "number": 1,
               "url": "https://github.com/sgl-project/sglang/pull/1", "title": "[Fix] a | b", "next": "close it"}
        with mock.patch.object(af_shepherd, "bot_prs", return_value={("sgl-project/sglang", 1): "",
                                                                      ("sgl-project/sglang", 2): ""}), \
                mock.patch.object(af_shepherd, "pr_row", return_value=row):
            gh = mock.Mock(pull=mock.Mock(side_effect=[{"state": "open", "head": {"ref": "bingxche/autofix-r1-x"}},
                                                       requests.ConnectionError()]))
            body = af_shepherd.update_open_prs(gh, {"problems": {}}, None, self.NOW)
        self.assertTrue(body.startswith(af_shepherd.MARKER + self.NOW.isoformat()))
        self.assertIn("Could not read: sglang#2.", body)
        # Links through redirect.github.com add no "mentioned this" entry to the PRs every day.
        self.assertIn("| [sglang#1](https://redirect.github.com/sgl-project/sglang/pull/1) [Fix] a \\| b | 1 d "
                      "| stage-b-test-1-gpu-small-amd\\|rocm10 | [passed](https://redirect.github.com/x/runs/1) "
                      "| success / no review | close it |", body)
        # A PR that cannot be found is unread, not "none open".
        with mock.patch.object(af_shepherd, "bot_prs", return_value={("sgl-project/sglang", 3): ""}):
            body = af_shepherd.update_open_prs(mock.Mock(pull=mock.Mock(return_value=None)), {"problems": {}},
                                               None, self.NOW)
        self.assertIn("Could not read: sglang#3.", body)
        self.assertNotIn("None open.", body)
        self.assertIn("`@triton`", af_shepherd.render([{**row, "title": "Fix @triton.jit kernels"}], [], self.NOW))
        big = af_shepherd.render([{**row, "title": "x" * 80, "next": "y" * 2000}] * 40, [], self.NOW)
        self.assertLessEqual(len(big), af_config.MAX_COMMENT_CHARS)
        self.assertIn("more not shown", big)

    def test_publish_posts_then_updates_the_table(self):
        calls = []
        with mock.patch.multiple(autofix, write_log=mock.Mock(return_value={"user": {"login": "amd-bot"}}),
                                 get_issue_comments=mock.Mock(return_value=[]),
                                 update_open_prs=mock.Mock(return_value="table"),
                                 post_comment=mock.Mock(side_effect=lambda *a: calls.append(("post", a[-1]))),
                                 update_comment=mock.Mock(side_effect=lambda *a: calls.append(("update", a[-1]))),
                                 find_issue=mock.Mock(return_value=5), read_state=mock.Mock(return_value=({}, None)),
                                 ensure_sglang_repo=mock.Mock(), pr_template=mock.Mock(return_value=TEMPLATE)), \
                tempfile.TemporaryDirectory() as tmp:
            autofix.publish_phase("t", "o/r", "live", 3, mock.Mock(), Path(tmp), self.NOW)
            self.assertEqual(calls, [("post", "table")])
            mine = [{"id": 9, "user": {"login": "amd-bot"}, "body": af_shepherd.render([], [], self.NOW)}]
            with mock.patch.object(autofix, "get_issue_comments", mock.Mock(return_value=mine)):
                autofix.publish_phase("t", "o/r", "live", 3, mock.Mock(), Path(tmp), self.NOW)
            self.assertEqual(calls[-1], ("update", "table"))


class RerunTestTest(unittest.TestCase):
    """Verification with sglang's rerun-test.yml: only the failing tests, in their suite's container."""

    SUITE = "base-b-test-1-gpu-large-amd"
    JOB = f"{SUITE} (rocm10, linux-mi300-1gpu-sglang, 2)"
    TEST = ("test/registered/attention/unittests/gdn/test_aiter.py",
            "TestAiterGDNVerifyBackendPolicy.test_replayssm_spec_rejects_aiter_verify")
    YAML = {"pr-test-amd.yml": f"""
jobs:
  {SUITE}:
    steps:
      - uses: ./.github/actions/setup-amd-ci
      - run: bash scripts/ci/amd/amd_ci_exec.sh -w "/sglang-checkout/test" python3 run_suite.py --hw amd --suite {SUITE}
  base-c-test-4-gpu-amd:
    steps:
      - uses: ./.github/actions/setup-amd-ci
      - run: |
          bash scripts/ci/amd/amd_ci_exec.sh -w "/sglang-checkout/test" python3 run_suite.py \\
            --hw amd --suite base-c-test-4-gpu-amd --auto-partition-id 0
  base-b-disaggregation-test-large-8-gpu-amd-mi35x:
    steps:
      - run: bash scripts/ci/amd/amd_ci_exec.sh python3 run_suite.py --hw amd --suite base-b-disaggregation-test-large-8-gpu-amd-mi35x
""", "rerun-test.yml": """
on:
  workflow_dispatch:
    inputs:
      mode:
        options:
          - cuda
          - amd
      suite:
        type: string
      runs_on:
        type: string
      pr_head_sha:
        type: string
"""}
    SHA = "3c5c09a2e70adc29601f4888b0fe2e4c10f47200"

    def job(self, name=None):
        return {"workflow": "pr-test-amd.yml", "job_name": name or self.JOB, "job_id": 7,
                "run_url": "https://github.com/sgl-project/sglang/actions/runs/42", "tests": [list(self.TEST)],
                "labels": ["linux-mi300-1gpu-sglang"]}

    def recipe(self, jobs=None, tests=None):
        return af_ci.rerun_recipe(jobs or [self.job()], tests or [self.TEST], self.YAML.get)

    def test_the_recipe_names_the_tests_the_suite_and_the_runner(self):
        r = self.recipe()
        self.assertEqual(r["inputs"], {"mode": "amd", "suite": self.SUITE, "runs_on": "linux-mi300-1gpu-sglang",
                                       "test_command": "registered/attention/unittests/gdn/test_aiter.py "
                                                       "TestAiterGDNVerifyBackendPolicy.test_replayssm_spec_rejects_aiter_verify"})
        self.assertEqual((r["dispatch_ref"], r["ref_input"], r["gpu"]), ("main", "pr_head_sha", "mi300"))
        # Two tests of a file share a line; a parametrized or bare function runs its whole file.
        tests = [self.TEST, (self.TEST[0], "TestX::test_y"), ("test/registered/b/test_b.py", "test_case[fp8]"),
                 ("test/registered/c/test_c.py", "TestC.setUpClass")]
        self.assertEqual(self.recipe(tests=tests)["inputs"]["test_command"],
                         f"registered/attention/unittests/gdn/test_aiter.py {self.TEST[1]} TestX.test_y\n"
                         "registered/b/test_b.py\nregistered/c/test_c.py TestC")
        # Partitions of one suite on one runner are one dispatch; a suite on a multi-line command counts.
        part = self.job(self.JOB.replace(", 2)", ", 3)"))
        self.assertTrue(self.recipe([self.job(), part]))
        four = "base-c-test-4-gpu-amd (rocm10, linux-mi300-4gpu-sglang, 0)"
        self.assertEqual(self.recipe([self.job(four)])["inputs"]["suite"], "base-c-test-4-gpu-amd")
        # Too long a command for the run name, even as whole files: the job re-run.
        many = [(f"test/registered/x/test_{'y' * 60}_{i}.py", "TestX.test_y") for i in range(8)]
        self.assertIsNone(self.recipe(tests=many))

    def test_no_recipe_where_rerun_test_cannot_run_the_tests(self):
        for jobs, tests in (
                # The multimodal-gen jobs run their own runner: rerun-test knows no such AMD suite.
                ([self.job("multimodal-gen-test-1-gpu-amd (rocm10, linux-mi300-1gpu-sglang, 3)")], None),
                ([self.job(self.JOB.replace("rocm10", "rocm720"))], None),
                (None, [("python/sglang/multimodal_gen/test/unit/test_x.py", "TestX.test_y")]),
                ([self.job(), self.job(self.JOB.replace(", 2)", ", 3)").replace("mi300-1gpu", "mi300-2gpu"))], None),
                # A suite without setup-amd-ci (rerun-test refuses it), and a Spur submitter's label.
                ([self.job("base-b-disaggregation-test-large-8-gpu-amd-mi35x (rocm10, linux-mi35x-gpu-8, 0)")], None),
                ([self.job(self.JOB.replace("linux-mi300-1gpu-sglang", "linux-sglang-mi35x-spur"))], None)):
            self.assertIsNone(self.recipe(jobs, tests), (jobs, tests))
        self.assertIsNone(af_ci.rerun_recipe([self.job()], [self.TEST], {**self.YAML, "rerun-test.yml": ""}.get))

    def test_plans_prefer_crusoe_then_rerun_test_then_the_job(self):
        recipe = af_ci.Recipe("pr-test-amd.yml", ("g",), self.SUITE, "target_stage", ())
        plan = af_select.plan_recipes([(recipe, self.job())], self.YAML.get, [self.TEST])
        self.assertEqual((plan["recipe"]["workflow"], plan["fallback_recipe"]["workflow"]),
                         ("rerun-test.yml", "pr-test-amd.yml"))
        self.assertNotIn("fallback_recipe", af_select.plan_recipes([(recipe, self.job())], self.YAML.get, []))

    def log(self, sha: str, result: str) -> str:
        return "\n".join([
            "##[group]Checking out the ref", f"[command]/usr/bin/git checkout --progress --force {sha}",
            f"HEAD is now at {sha[:7]} the fix", "##[group]Checking out the ref",
            "[command]/usr/bin/git checkout --progress --force bb4c995827a0fdc7afe3ccd646d2c98aa106ccd7",
            "HEAD is now at bb4c995 main", f"Begin (1/1): python3 {self.TEST[0][5:]} {self.TEST[1]}",
            f"[CI Test Method] {self.TEST[1]}", "----", "Ran 1 test in 0.618s", result, "End (1/1): elapsed=33s"])

    def verify(self, log: str, sha: str = SHA, conclusion: str = "success"):
        run = {"id": 9, "html_url": "u", "path": ".github/workflows/rerun-test.yml", "head_sha": "main-sha",
               "status": "completed"}
        jobs = [{"id": 10, "name": "rerun-test-amd (partition 1)", "status": "completed", "conclusion": conclusion,
                 "labels": ["linux-mi300-1gpu-sglang"], "html_url": "j"},
                {"id": 11, "name": "rerun-test-cuda (partition ${{ matrix.partition }})", "status": "completed",
                 "conclusion": "skipped", "labels": [], "html_url": "k"}]
        plan = {"recipe": self.recipe(), "tests": [list(self.TEST)], "jobs": [self.job()]}
        failing = self.log("1ad788da8052610f049ce6fa91a58f49ef2ead42", "FAILED (errors=1)")
        return autofix.verify_run(plan, {"head_sha": sha, "fix": {"fix_kind": "root-cause"}}, run, jobs,
                                  {7: failing, 10: log, 11: ""}.get)

    def test_the_run_is_read_from_its_first_checkout_and_its_one_line_segments(self):
        v = self.verify(self.log(self.SHA, "OK"))
        self.assertEqual((v["ok"], v["results"][0]["status"]), (True, "passed"))
        self.assertFalse(self.verify(self.log(self.SHA, "FAILED (errors=1)"))["ok"])
        # amd_ci_exec.sh ran the test again offline after a crash: a retry, not a clean pass.
        crashed = self.log(self.SHA, "OK").replace("Ran 1 test", "First attempt failed with exit code 139\n"
                                                    "Retrying with HF_HUB_OFFLINE=1 (offline mode to use cached models)...\n"
                                                    "Ran 1 test")
        self.assertFalse(self.verify(crashed)["ok"])
        # A run rerun-test refused (prepare-partitions failed) lists its job skipped: the job re-run comes at once.
        v = self.verify(self.log(self.SHA, "OK"), conclusion="skipped")
        self.assertEqual((v["done"], v["ok"], v["inconclusive"]), (True, False, True))
        # A job that printed OK but failed (a command after it, a cancel) proves nothing.
        v = self.verify(self.log(self.SHA, "OK"), conclusion="failure")
        self.assertEqual((v["ok"], v["inconclusive"]), (False, True))
        # The trusted CI files are checked out from main after the commit: that one is not the tested one.
        v = self.verify(self.log("bb4c995827a0fdc7afe3ccd646d2c98aa106ccd7", "OK"))
        self.assertEqual((v["ok"], v["inconclusive"]), (False, True))

    def test_the_switch_and_the_pr_text(self):
        with mock.patch.dict(os.environ, {"AUTOFIX_RERUN_TEST": "off"}):
            self.assertIsNone(self.recipe())
        plan = {"recipe": self.recipe(), "jobs": [self.job()], "tests": [list(self.TEST)]}
        text = af_pr.render_test_plan(plan, {"run_url": "https://r", "results": []})
        self.assertIn("Re-ran the failing tests alone on this commit", text)

    def test_the_run_is_found_by_the_commit_in_its_name(self):
        now = datetime(2026, 12, 16, 17, 18, tzinfo=timezone.utc)
        runs = [{"id": 1, "created_at": "2026-12-16T17:18:01Z", "actor": {"login": "bingxche"},
                 "display_title": "[rerun-test] x 1ad788da8052610f049ce6fa91a58f49ef2ead42"},
                {"id": 2, "created_at": "2026-12-16T17:18:02Z", "actor": {"login": "bingxche"},
                 "display_title": f"[rerun-test] x {self.SHA}"}]
        gh = mock.Mock()
        gh.branch_runs.return_value = runs
        self.assertEqual(af_github.find_dispatched_run(gh, self.recipe(), "b", self.SHA, now)["id"], 2)
        self.assertEqual(gh.branch_runs.call_args.args[2], "bingxche")  # others dispatch it on main too

    def test_rerun_test_is_dispatched_without_waiting_for_a_busy_group(self):
        plan = {"recipe": self.recipe(), "fallback_recipe": {"workflow": "pr-test-amd.yml"}}
        gh = mock.Mock()
        gh.dispatch_busy.return_value = True
        with mock.patch.object(autofix, "dispatch") as dispatch, mock.patch.object(autofix, "clean_checkout"), \
                mock.patch.object(autofix, "git"), mock.patch.object(autofix, "push_branch", return_value=self.SHA):
            autofix.push_and_dispatch(plan, {"branch": "bingxche/autofix-r1-x", "base_sha": "b", "message": "m"},
                                      b"diff", gh)
        self.assertEqual(dispatch.call_args.args[0]["workflow"], "rerun-test.yml")
        # A fix to CI files rerun-test takes from main is re-run as the whole job.
        plan = {"recipe": self.recipe(), "fallback_recipe": {"workflow": "pr-test-amd.yml"}}
        ci_fix = b"diff --git a/test/run_suite.py b/test/run_suite.py\n--- a/x\n+++ b/x\n@@ -1 +1 @@\n-a\n+b\n"
        with mock.patch.object(autofix, "dispatch") as dispatch, mock.patch.object(autofix, "clean_checkout"), \
                mock.patch.object(autofix, "git"), mock.patch.object(autofix, "push_branch", return_value=self.SHA):
            autofix.push_and_dispatch(plan, {"branch": "bingxche/autofix-r1-x", "base_sha": "b", "message": "m"},
                                      ci_fix, gh)
        self.assertEqual(dispatch.call_args.args[0]["workflow"], "pr-test-amd.yml")


class PushGuardTest(unittest.TestCase):
    def test_push_refuses_a_token_of_another_account(self):
        gh = mock.Mock(write_token="t")
        gh.identity.return_value = ("amd-bot", "1+amd-bot@users.noreply.github.com")
        with mock.patch.object(af_github, "git", side_effect=AssertionError("must not commit or push")):
            with self.assertRaises(RuntimeError):
                af_github.push_branch(Path("."), "bingxche/autofix-r1-x", "m", gh)


class BranchGuardTest(unittest.TestCase):
    def test_only_autofix_branches(self):
        gh = autofix.GitHub("t", "w")
        for call in (lambda: gh.delete_branch("main"), lambda: gh.dispatch("feature/x", SHA, {"workflow": "x.yml", "inputs": {}}),
                     lambda: gh.create_pr("t", "b", "michael/fix")):
            with self.assertRaises(RuntimeError):
                call()


MONO = "sgl-project/sgl-amd-mono"
MONO_WF = utils.MONO_NIGHTLY_WORKFLOW
MONO_JOB = "nightly (deepseek_v41)"
MONO_FILE = "test/unit/test_contract.py"
MONO_FUNC = "test_sglang_provides_what_the_plugin_reads"
MONO_YAML = """
on:
  workflow_dispatch:
    inputs:
      weekly:
      models:
      tier:
      image:
"""


def mono_log(unit: str, pinned: str = "FAILED", image: str = "rocm/sgl-dev:v0.5.23-rocm10-mi35x-20261129") -> str:
    """An sgl-amd-mono nightly job log, shaped like 46359329663's: the pinned release's contract
    step (the image's mono, not the tested commit), then the tested commit's unit step."""
    test = f"{MONO_FILE}::{MONO_FUNC}[sgl_amd_mono/minimax_m3/spec.py]"
    lines = [
        f"  CI_IMAGE: {image}",
        '##[group]Run bash harness/scripts/ci/slurm_launch.sh "deepseek_v41" "tests"',
        "[mono-ci 05:42:21] $ python3 -m pytest -v -rA --junitxml=/ci/out/logs/pinned-contract.xml "
        f"{MONO_FILE}  (cwd=/sgl-workspace/sgl-amd-mono, log=pinned-contract.log)",
        f"{test} {pinned} [ 80%]",
        "[mono-ci 05:49:30] $ python3 -m pytest -v -rA --junitxml=/ci/out/logs/unit.xml test/unit  "
        "(cwd=/ci/pr, log=unit.log)",
        f"{test} {unit} [ 12%]",
        "[mono-ci 05:50:53] exit 1: unit",
        "Node `crsuse2-m2m-v3-060` · baseline: n/a · SGLang `332d662a9a 2026-11-29 [Refactor] hicache: x (#53495)`",
    ]
    return "\n".join(f"2026-11-30T05:42:30.4280204Z {line}" for line in lines)


class MonoGitHub(TimelineGitHub):
    """sgl-amd-mono's runs: ``at()`` must be asked for, and job logs are mono's."""

    def __init__(self, runs, **kw):
        super().__init__(runs, **kw)
        self.repo = af_config.REPO
        self.asked = []

    def at(self, repo):
        self.asked.append(repo)
        self.repo = repo
        return self

    def run(self, run_id, fresh=False):
        assert self.repo == MONO, "a mono run read through sglang's API"
        return super().run(run_id)

    def job_log(self, job_id):
        return mono_log("PASSED" if super().job_log(job_id) is PASSED_LOG else "FAILED")


def mono_problem(**kw) -> af_select.Problem:
    analysis = ("### Failed Tests\n| Test File | Test Function | Error |\n|---|---|---|\n"
                f"| `{MONO_FILE}` | `{MONO_FUNC}[…/minimax_m3/spec.py]` | no file matches minimax_sparse_backend.py |\n")
    job = {"job_id": 7, "job_name": MONO_JOB, "workflow": MONO_WF, "analysis": analysis,
           "run_url": f"https://github.com/{MONO}/actions/runs/46359329663"}
    kw.setdefault("tests", af_select.own_tests([job], "", exclusive=True))
    return af_select.Problem("R546", "MiniMax-M3 file move", [job], **kw)


class MonoTest(unittest.TestCase):
    """sgl-amd-mono's nightly: planned, re-run and checked on sgl-amd-mono."""

    yaml = staticmethod({**YAMLS, MONO_WF: MONO_YAML}.get)

    def test_each_model_is_its_own_job_and_dispatch(self):
        self.assertNotEqual(af_ci.job_family(MONO_JOB), af_ci.job_family("nightly (glm53)"))
        # A runner label is no model: one job on two pools stays one family.
        self.assertEqual(af_ci.job_family("x (linux-mi325-gpu-1)"), af_ci.job_family("x (linux-mi325-gpu-2)"))
        recipe, why = af_ci.recipe_for(MONO_WF, MONO_JOB, self.yaml)
        self.assertEqual(why, "")
        self.assertEqual(af_ci.dispatch_inputs([recipe]), {"models": "deepseek_v41"})
        glm, _ = af_ci.recipe_for(MONO_WF, "nightly (glm53)", self.yaml)
        self.assertNotEqual(recipe.group, glm.group)
        # Saturday's weekly runs every benchmark; the PR test runs each PR's own change.
        self.assertIsNone(af_ci.recipe_for(MONO_WF, "weekly (deepseek_v41)", self.yaml)[0])
        self.assertIn("each PR's own change", af_ci.recipe_for(utils.MONO_PR_TEST_WORKFLOW, "test (x, full)",
                                                                self.yaml)[1])
        self.assertIsNone(af_ci.recipe_for(MONO_WF, MONO_JOB, YAMLS.get)[0])
        # Without `tier` the workflow is the one whose branch dispatches share the nightly's group.
        old = {MONO_WF: MONO_YAML.replace("      tier:\n", "")}.get
        self.assertIn("no `tier` input", af_ci.recipe_for(MONO_WF, MONO_JOB, old)[1])
        # sgl-amd-mono#233: no `tier`; a dispatch runs the tests and GSM8K, and the speed test only with `speed`.
        new = {MONO_WF: MONO_YAML.replace("      tier:\n", "      speed:\n")}.get
        recipe, why = af_ci.recipe_for(MONO_WF, MONO_JOB, new)
        self.assertEqual((why, af_ci.dispatch_inputs([recipe])), ("", {"models": "deepseek_v41"}))
        gh = MonoGitHub([("2026-11-30T05:24:00Z", {MONO_JOB: False}), ("2026-11-29T05:20:00Z", {MONO_JOB: False}),
                         ("2026-11-26T05:21:00Z", {MONO_JOB: True})])
        plan, why = autofix.build_plan(mono_problem(), gh, new, NOW)
        self.assertEqual((why, plan["recipe"]["inputs"]), ("", {"models": "deepseek_v41",
                                                                "image": "rocm/sgl-dev:v0.5.23-rocm10-mi35x-20261129"}))
        # Its job log states the image's SGLang commit as `SGLang: <sha> <date> <title>`.
        log = ("2026-12-07T05:42:30Z [mono-ci 05:42:21]   SGLang image: rocm/sgl-dev:x\n"
               "2026-12-07T05:42:30Z [mono-ci 05:42:21]   SGLang: 6c383e7e85 2026-12-06 [Fix] x (#1)")
        self.assertEqual(af_ci.log_value(log, "sglang"), "6c383e7e85 2026-12-06")

    def test_saturdays_weekly_run_counts_in_the_history(self):
        # R632: first failed in the Dec 5 weekly run, then in the Dec 6 nightly; sure on Dec 6.
        weekly = "weekly (deepseek_v41)"
        self.assertTrue(af_ci.same_job(weekly, MONO_JOB))
        self.assertFalse(af_ci.same_job(weekly, "nightly (glm53)"))
        self.assertFalse(af_ci.same_job("weekly (rocm10, linux-mi35x-gpu-1)", "nightly (rocm10, linux-mi35x-gpu-1)"))
        gh = MonoGitHub([("2026-12-06T05:24:00Z", {MONO_JOB: False}), ("2026-12-05T05:20:00Z", {weekly: False}),
                         ("2026-12-04T05:21:00Z", {MONO_JOB: True})])
        plan, why = autofix.build_plan(mono_problem(), gh, self.yaml, NOW)
        self.assertEqual((why, plan["failing_runs"], plan["first_fail"]["date"]), ("", 2, "2026-12-05"))

    def test_the_pinned_release_step_is_not_the_tested_commit(self):
        # 11-30: the image's pinned mono release fails the contract test whatever main does.
        self.assertEqual(af_ci.test_outcome(mono_log("PASSED"), MONO_FILE, MONO_FUNC).status, "passed")
        self.assertEqual(af_ci.test_outcome(mono_log("FAILED", pinned="PASSED"), MONO_FILE, MONO_FUNC).status,
                         "failed")
        self.assertIn("(cwd=/ci/pr, log=unit.log)", af_ci.segment_text(mono_log("FAILED"), MONO_FILE))
        log = mono_log("FAILED")
        self.assertEqual((af_ci.log_value(log, "image"), af_ci.log_value(log, "tier"), af_ci.log_value(log, "sglang")),
                         ("rocm/sgl-dev:v0.5.23-rocm10-mi35x-20261129", "tests", "332d662a9a 2026-11-29"))
        # An sglang log has no mono steps and is read whole, as before.
        self.assertEqual(af_ci.tested_lines(["a", "b"]), ["a", "b"])

    def test_a_mono_failure_is_planned_on_mono(self):
        gh = MonoGitHub([("2026-11-30T05:24:00Z", {MONO_JOB: False}), ("2026-11-29T05:20:00Z", {MONO_JOB: False}),
                         ("2026-11-26T05:21:00Z", {MONO_JOB: True})])
        plan, why = autofix.build_plan(mono_problem(), gh, self.yaml, NOW)
        self.assertEqual(why, "")
        self.assertIn(MONO, gh.asked)
        self.assertEqual(plan["repo"], MONO)
        self.assertEqual(plan["tests"], [[MONO_FILE, MONO_FUNC]])
        # The re-run pins the failing run's image and tier.
        self.assertEqual(plan["recipe"]["inputs"], {"models": "deepseek_v41", "tier": "tests",
                                                    "image": "rocm/sgl-dev:v0.5.23-rocm10-mi35x-20261129"})
        self.assertEqual(plan["sglang_ref"], {"sha": "332d662a9a", "date": "2026-11-29"})
        self.assertEqual(plan["failing_runs"], 2)

    def test_the_common_job_is_the_cheapest_rerun(self):
        # Every model job runs the unit tests; `common` runs little else.
        p = mono_problem()
        common = {**p.jobs[0], "job_id": 8, "job_name": "nightly (common)"}
        p = af_select.Problem(p.id, p.name, [p.jobs[0], common], tests=p.tests)
        gh = MonoGitHub([("2026-11-30T05:24:00Z", {MONO_JOB: False, "nightly (common)": False}),
                         ("2026-11-29T05:20:00Z", {MONO_JOB: False, "nightly (common)": False})])
        plan, why = autofix.build_plan(p, gh, self.yaml, NOW)
        self.assertEqual((why, plan["recipe"]["inputs"]["models"]), ("", "common"))

    def test_fix_links_are_read_per_repo(self):
        summary = "\n".join([
            "### <!-- R1 --> Plugin reads — sgl-amd-mono nightly-amd · ✅ fix open",
            "- **In-flight fix**: ✅ [sgl-project/sgl-amd-mono#223](https://github.com/sgl-project/sgl-amd-mono/pull/223)",
            "### <!-- R2 --> Draft capture — sgl-amd-mono nightly-amd · ✅ fix merged",
            "- **In-flight fix**: ✅ [#53137](https://github.com/sgl-project/sglang/pull/53137) merged",
            "### <!-- R3 --> Issue — pr-test-amd · ✅ fix open",
            "- **In-flight fix**: ✅ [#12](https://github.com/sgl-project/sglang/issues/12)",
        ])
        sections = af_select.problem_sections(summary)
        self.assertEqual(sections["R1"]["fix_ref"], (MONO, 223))
        self.assertEqual((sections["R1"].get("elsewhere"), sections["R1"]["fix_pr"]), (True, None))
        self.assertEqual(sections["R2"]["fix_ref"], (af_config.REPO, 53137))
        self.assertEqual((sections["R3"]["fix_ref"], sections["R3"].get("elsewhere")), (("", 12), True))

    def test_a_fix_pr_in_a_problems_own_table_row_is_read(self):
        # The "Continuing from earlier days" block: one row per problem, the fix PR in its last cell.
        sections = af_select.problem_sections("\n".join([
            "| Problem | Test File | Workflows × Jobs | In-flight fix |", "|---|---|---|---|",
            "| <!-- R457 --> QSA does not compile | `test_qsa.py` | pr-test-amd ×1 | ✅ [#54081](https://github.com/sgl-project/sglang/pull/54081) |",
            "| <!-- R613 --> GEMM kernel not found | `test_glm53.py` | Scout ×1 | ❌ |",
            "| <!-- R1 · R2 --> two problems | — | Scout ×1 | ✅ [#7](https://github.com/sgl-project/sglang/pull/7) |"]))
        self.assertEqual(sections["R457"]["fix_pr"], 54081)
        self.assertIsNone(sections["R613"].get("fix_ref"))
        self.assertIsNone(sections["R1"].get("fix_ref"))
        # For a mono problem, an SGLang fix is a fix elsewhere; a mono fix PR is its own.
        gh = MonoGitHub([("2026-11-30T05:24:00Z", {MONO_JOB: False}), ("2026-11-29T05:20:00Z", {MONO_JOB: False})])
        self.assertEqual(autofix.build_plan(mono_problem(fix_elsewhere=True), gh, self.yaml, NOW)[1],
                         "the report shows a fix in another repo")
        gh.pulls = {223: open_pr(223, NOW - timedelta(hours=3))}
        self.assertEqual(autofix.build_plan(mono_problem(fix_pr=223), gh, self.yaml, NOW)[1],
                         "the report shows a fix PR (#223)")

    def test_mono_reads_and_writes_go_to_mono(self):
        gh = af_github.GitHub("t", "w")
        mono = gh.at(MONO)
        self.assertIs(af_github.for_repo(gh, af_config.REPO), gh)
        self.assertIs(af_github.for_repo(gh, MONO), mono)
        # From mono's client back to sglang's (the suspect PR of a mono problem is often SGLang's).
        self.assertEqual(af_github.for_repo(mono, af_config.REPO).repo, af_config.REPO)
        self.assertEqual(mono.api, f"https://api.github.com/repos/{MONO}")
        with mock.patch.object(mono, "_get", return_value={"workflow_runs": []}) as get:
            mono.scheduled_runs(MONO_WF)
        self.assertEqual(get.call_args.args[0], "actions/workflows/nightly-amd.yml/runs")
        recipe = {"workflow": MONO_WF, "inputs": {"models": "deepseek_v41", "tier": "tests"}}
        with mock.patch.object(af_github.requests, "request") as req:
            mono.dispatch("bingxche/autofix-r546-x", "a" * 40, recipe)
        self.assertEqual(req.call_args.args[1],
                         f"https://api.github.com/repos/{MONO}/actions/workflows/nightly-amd.yml/dispatches")
        self.assertEqual(req.call_args.kwargs["json"]["ref"], "bingxche/autofix-r546-x")

    def test_a_mono_run_is_verified_from_its_tested_steps(self):
        plan = {"repo": MONO, "tests": [[MONO_FILE, MONO_FUNC]],
                "jobs": [{"job_id": 7, "job_name": MONO_JOB, "run_url": "u", "labels": ["self-hosted", "sgl-amd-mono-mi355x"],
                          "tests": [[MONO_FILE, MONO_FUNC]]}],
                "recipe": {"workflow": MONO_WF, "families": [af_ci.job_family(MONO_JOB)]}}
        run = {"id": 9, "path": ".github/workflows/nightly-amd.yml", "head_sha": "abc", "status": "completed",
               "html_url": f"https://github.com/{MONO}/actions/runs/9"}
        jobs = [{"id": 10, "name": MONO_JOB, "status": "completed", "labels": ["self-hosted", "sgl-amd-mono-mi355x"],
                 "html_url": "https://j/10"}]
        v = af_ci.verify_run(plan, VerifyRunTest.REC, run, jobs, lambda _: mono_log("PASSED"))
        self.assertEqual((v["done"], v["ok"]), (True, True), v["reasons"])
        v = af_ci.verify_run(plan, VerifyRunTest.REC, run, jobs, lambda _: mono_log("FAILED", pinned="PASSED"))
        self.assertFalse(v["ok"])
        wrong = {**run, "path": ".github/workflows/pr-test-amd.yml"}
        self.assertTrue(af_ci.verify_run(plan, VerifyRunTest.REC, wrong, jobs, lambda _: "")["inconclusive"])

    def test_the_agent_gets_mono_and_sglangs_source(self):
        plan = {"id": "R546", "name": "MiniMax-M3 file move", "repo": MONO, "tests": [[MONO_FILE, MONO_FUNC]],
                "jobs": [], "image": "rocm/sgl-dev:x", "sglang_ref": {"sha": "332d662a9a", "date": "2026-11-29"},
                "recipe": {"workflow": MONO_WF, "inputs": {"models": "deepseek_v41"}, "families": []}}
        text = af_agents.render_problem_context(plan, af_agents.SGLANG_REF_DIR)
        self.assertIn(f"Repository: {MONO}", text)
        self.assertIn("`332d662a9a` of 2026-11-29", text)
        self.assertIn(".ci-context/sglang/", text)
        created, attached = mock.Mock(), mock.Mock(return_value=True)
        with tempfile.TemporaryDirectory() as tmp:
            created.return_value = Path(tmp)
            with mock.patch.multiple(
                    af_agents, gateway_serves=mock.Mock(return_value=True),
                    git=mock.Mock(return_value="base\n"), create_agent_worktree=created,
                    remove_agent_worktree=mock.Mock(), collect_ci_runtime_env=mock.Mock(side_effect=AssertionError),
                    attach_sglang=attached, run_fix_agent=mock.Mock(return_value={"status": "no-fix", "reason": "x"}),
                    ShadowReview=mock.Mock()):
                result = af_agents.start_attempt(plan, 1, mock.Mock(), "origin/main")
        self.assertEqual(result.status, "no-fix")
        self.assertEqual(created.call_args.kwargs["source"], utils.source_repo_path(MONO))
        attached.assert_called_once()

    def test_checks_on_a_mono_test_need_only_mono(self):
        runs = []

        def fake_run(cmd, **kw):
            runs.append((cmd, kw.get("env", {}).get("PYTHONPATH")))
            out = "E   ModuleNotFoundError: No module named 'sglang'" if "pytest" in cmd else ""
            return subprocess.CompletedProcess(cmd, 1 if "pytest" in cmd else 0, stdout=out, stderr="")

        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(af_agents.subprocess, "run", side_effect=fake_run):
            (Path(tmp) / "test" / "unit").mkdir(parents=True)
            (Path(tmp) / MONO_FILE).write_text("x = 1\n")
            problems, _ = af_agents.run_checks(Path(tmp), [MONO_FILE], MONO)
            self.assertEqual(problems, [])
            self.assertEqual(next(p for c, p in runs if "pytest" in c), tmp)
            # In sglang, a missing sglang module is a broken test.
            runs.clear()
            problems, _ = af_agents.run_checks(Path(tmp), [MONO_FILE])
        self.assertTrue(problems)


class PinnedModelTest(unittest.TestCase):
    """Both autofix tasks: Opus 5.5 1M at effort max, no override, no fallback, no token."""

    TASKS = ("CI Autofix", "CI Autofix Review")
    ENV = {"ANTHROPIC_BASE_URL": "https://gw", "AGENT_MODEL_CI_AUTOFIX": "sonnet",
           "AGENT_MODEL_CI_AUTOFIX_REVIEW": "haiku", "ANTHROPIC_DEFAULT_SONNET_MODEL": "S",
           "ANTHROPIC_DEFAULT_HAIKU_MODEL": "H", "GH_PAT": "ghp_secret", "AUTOFIX_TOKEN": "ghp_push",
           "AGENT_GH_TOKEN": "ghp_ro", "GITHUB_TOKEN": "ghs_x"}

    def session(self, work: Path, model: str, name: str = "s") -> None:
        project = Path.home() / ".claude" / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(work.resolve()))
        project.mkdir(parents=True, exist_ok=True)
        (project / f"{name}.jsonl").write_text(json.dumps(
            {"type": "assistant", "message": {"role": "assistant", "model": model, "content": []}}) + "\n")
        self.addCleanup(lambda: (project / f"{name}.jsonl").unlink(missing_ok=True))

    def run_task(self, task: str, stdout="done", rc=0, model="Claude-Opus-5.5", **kwargs):
        seen = []

        def fake_run(cmd, **kwargs):
            seen.append((list(cmd), kwargs["env"]))
            return subprocess.CompletedProcess(cmd, rc, stdout=stdout, stderr="")

        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, self.ENV, clear=True), \
                mock.patch.object(utils.subprocess, "run", side_effect=fake_run), \
                mock.patch.object(utils.Path, "home", return_value=Path(tmp) / "home"):
            work = Path(tmp) / "wt"
            work.mkdir()
            self.session(work, model, kwargs.get("session_id") or "s")
            try:
                out = utils.claude_code_analyze(f"Task: {task}\nProblem: x", work_dir=work, **kwargs)
            except utils.ModelUnavailable as exc:
                out = exc
        return out, seen

    def test_command_line(self):
        for task in self.TASKS:
            out, seen = self.run_task(task)
            self.assertEqual(out, "done")
            cmd, env = seen[0]
            self.assertEqual(cmd[cmd.index("--model") + 1], "Claude-Opus-5.5[1m]", task)
            self.assertEqual(cmd[cmd.index("--effort") + 1], "max", task)
            self.assertNotIn("--dangerously-skip-permissions", cmd)
            self.assertIn("--restricted", cmd)
            self.assertEqual(cmd[cmd.index("--permission-mode") + 1], "dontAsk")
            allowed = cmd[cmd.index("--allowedTools") + 1:cmd.index("--disallowedTools")]
            self.assertNotIn("Bash", allowed)
            if task == "CI Autofix Review":
                self.assertFalse({"Edit", "Write"} & set(allowed))
            # The git options that write a file or read one outside the worktree.
            denied = cmd.index("--disallowedTools") + 1
            self.assertEqual(tuple(cmd[denied:denied + len(utils.DENIED_TOOLS)]), utils.DENIED_TOOLS)
            self.assertIn("Bash(*--output*)", utils.DENIED_TOOLS)
            # The reviewer reaches git only through git-ro: direct git, which Claude Code would run
            # as read-only with no allow rule, is denied; the fix agent keeps its git rules.
            after = cmd[denied + len(utils.DENIED_TOOLS)]
            if task == "CI Autofix Review":
                self.assertEqual(after, "Bash(git:*)")
            else:
                self.assertTrue(after.startswith("--"), after)
            for name in ("GH_PAT", "GH_TOKEN", "GITHUB_TOKEN", "AGENT_GH_TOKEN", "AUTOFIX_TOKEN"):
                self.assertNotIn(name, env, task)

    def test_an_empty_answer_is_no_reply(self):
        """Exit 0 with nothing to return (the R641 replay's stage 3) is NoReply; any other failed run is not."""
        with self.assertRaises(utils.NoReply):
            self.run_task("CI Autofix Review", stdout="")
        with self.assertRaises(RuntimeError) as failed:
            self.run_task("CI Autofix Review", stdout="", rc=1)
        self.assertNotIsInstance(failed.exception, utils.NoReply)

    def test_a_named_session_and_its_follow_up(self):
        out, seen = self.run_task("CI Autofix", session_id="s-1")
        self.assertEqual(out, "done")  # the session's own log passes the model check
        cmd = seen[0][0]
        self.assertEqual(cmd[cmd.index("--session-id") + 1], "s-1")
        self.assertNotIn("--resume", cmd)
        out, seen = self.run_task("CI Autofix", session_id="s-1", resume=True)
        self.assertEqual(out, "done")
        cmd = seen[0][0]
        self.assertEqual(cmd[cmd.index("--resume") + 1], "s-1")
        self.assertNotIn("--session-id", cmd)
        self.assertIn("--restricted", cmd)
        out, seen = self.run_task("CI Autofix", session_id="s-1", resume=True, tools=("Read",))
        self.assertEqual(out, "done")
        cmd = seen[0][0]
        self.assertEqual(cmd[cmd.index("--tools") + 1], "Read")
        self.assertEqual(cmd[cmd.index("--allowedTools") + 1], "Read")

    def test_the_gpt_shadow_agent(self):
        """GPT through the gateway's /Unified endpoint, every model of the session the task's, the reviewer's tools."""
        out, seen = self.run_task("CI Autofix Shadow Review", model="gpt-6.3-astra")
        self.assertEqual(out, "done")
        cmd, env = seen[0]
        self.assertEqual(cmd[cmd.index("--model") + 1], "gpt-6.3-astra")
        self.assertEqual(cmd[cmd.index("--effort") + 1], "max")
        allowed = cmd.index("--allowedTools") + 1
        self.assertEqual(tuple(cmd[allowed:allowed + len(utils.AUTOFIX_REVIEW_TOOLS) + 1]),
                         (*utils.AUTOFIX_REVIEW_TOOLS, "--disallowedTools"))
        denied = cmd.index("--disallowedTools") + 1
        self.assertEqual(tuple(cmd[denied:denied + len(utils.DENIED_TOOLS) + 1]), (*utils.DENIED_TOOLS, "Bash(git:*)"))
        self.assertEqual(env["ANTHROPIC_BASE_URL"], "https://gw/Unified")
        for name in ("ANTHROPIC_MODEL", "ANTHROPIC_SMALL_FAST_MODEL", "ANTHROPIC_DEFAULT_OPUS_MODEL",
                     "ANTHROPIC_DEFAULT_SONNET_MODEL", "ANTHROPIC_DEFAULT_HAIKU_MODEL", "ANTHROPIC_DEFAULT_FABLE_MODEL"):
            self.assertEqual(env[name], "gpt-6.3-astra", name)
        for name in ("GH_PAT", "GH_TOKEN", "GITHUB_TOKEN", "AGENT_GH_TOKEN", "AUTOFIX_TOKEN"):
            self.assertNotIn(name, env)
        self.assertIsInstance(self.run_task("CI Autofix Shadow Review", model="Claude-Opus-5.5")[0], utils.ModelUnavailable)
        with mock.patch.dict(self.ENV, {"ANTHROPIC_BASE_URL": ""}), \
                self.assertRaisesRegex(RuntimeError, "needs its model and the LLM gateway"):
            self.run_task("CI Autofix Shadow Review", model="gpt-6.3-astra")

    def test_a_named_session_is_checked_alone(self):
        """The Claude reviewer's session in the same worktree can end seconds before the shadow agent starts."""
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(utils.Path, "home", return_value=Path(tmp)):
            work = Path(tmp) / "wt"
            work.mkdir()
            project = Path(tmp) / ".claude" / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(work.resolve()))
            project.mkdir(parents=True)
            for name, model in (("review", "claude-opus-5-5"), ("shadow", "gpt-6.3-astra")):
                (project / f"{name}.jsonl").write_text(json.dumps(
                    {"type": "assistant", "message": {"model": model, "content": []}}) + "\n")
            started = 0.0
            self.assertEqual(utils._session_models(work, started, "shadow"), {"gpt-6.3-astra"})
            self.assertEqual(utils._session_models(work, started), {"claude-opus-5-5", "gpt-6.3-astra"})
            self.assertEqual(utils._session_models(work, started, "missing"), set())

    def test_a_resumed_session_counts_only_this_run(self):
        """A resumed session's log holds the earlier stages: their model and report do not count again."""
        now = datetime.now(timezone.utc)

        def turn(secs: int, text: str, model: str | None = "gpt-6.3-astra") -> str:
            at = (now + timedelta(seconds=secs)).isoformat().replace("+00:00", "Z")
            message = {"role": "assistant", "content": [{"type": "text", "text": text}], **({"model": model} if model else {})}
            return json.dumps({"type": "assistant", "timestamp": at, "message": message}) + "\n"

        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(utils.Path, "home", return_value=Path(tmp)):
            work = Path(tmp) / "sgl-project__sgl-amd-mono-wt-autofix-R1-1"  # "_" is "-" in the log directory
            work.mkdir()
            project = Path(tmp) / ".claude" / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(work.resolve()))
            project.mkdir(parents=True)
            earlier = turn(-2, "stage 1 " * 20 + "\n```json autofix-shadow-expect\n{}\n```")
            short = "Looks good.\n```json autofix-shadow-patch\n{}\n```"
            (project / "s.jsonl").write_text(earlier + turn(1, "stage 2 " * 20, model=None) + turn(2, short, model=None))
            # Another agent in the same directory, which ended a second before this run started.
            (project / "fixer.jsonl").write_text(turn(-1, "THE FIXER'S REPORT " * 10, model="claude-opus-5-5"))
            started = now.timestamp()
            self.assertEqual(utils._session_models(work, 0.0, "s"), {"gpt-6.3-astra"})
            self.assertEqual(utils._session_models(work, started, "s"), set())  # the stage-2 turns name no model
            self.assertEqual(utils._session_models(work, started), set())
            self.assertIsNone(utils._recover_text_from_session_log(work, "```json autofix-shadow-expect", started, "s"))
            self.assertEqual(utils._recover_text_from_session_log(work, "```json autofix-shadow-patch", started, "s"), short)
            self.assertIsNone(utils._recover_text_from_session_log(work, "THE FIXER'S REPORT", started))
            self.assertIsNotNone(utils._recover_text_from_session_log(work, "THE FIXER'S REPORT", started - 5))
            self.assertIn("stage 1", utils._recover_text_from_session_log(work, "```json autofix-shadow-expect", 0.0, "s"))

    def test_the_archive_keeps_the_named_session_alone(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(utils.Path, "home", return_value=Path(tmp)), \
                mock.patch.dict(os.environ, {"AGENT_ARCHIVE_DIR": str(Path(tmp) / "archive")}):
            work = Path(tmp) / "wt"
            work.mkdir()
            project = Path(tmp) / ".claude" / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(work.resolve()))
            project.mkdir(parents=True)
            for name in ("review", "shadow"):
                (project / f"{name}.jsonl").write_text("{}\n")
            utils._archive_agent_session(work, 0.0, "Task: CI Autofix Shadow Review\nx", "shadow")
            [dest] = (Path(tmp) / "archive").iterdir()
            self.assertEqual(sorted(p.name for p in dest.iterdir()), ["prompt.txt", "shadow.jsonl"])

    def test_extra_env_reaches_the_agent_and_a_timeout_is_its_own_error(self):
        _, seen = self.run_task("CI Autofix", extra_env={"AUTOFIX_DEADLINE": "1797656933", "GH_PAT": "ghp_again"})
        self.assertEqual(seen[0][1]["AUTOFIX_DEADLINE"], "1797656933")
        self.assertNotIn("GH_PAT", seen[0][1])  # extra_env never brings a token back
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, self.ENV, clear=True), \
                mock.patch.object(utils.subprocess, "run", side_effect=subprocess.TimeoutExpired("claude", 7200)), \
                mock.patch.object(utils.Path, "home", return_value=Path(tmp) / "home"):
            with self.assertRaisesRegex(utils.AgentTimeout, "timed out after 7200s"):
                utils.claude_code_analyze("Task: CI Autofix\nProblem: x", work_dir=Path(tmp), timeout_secs=7200)

    def test_unserved_model_fails_without_fallback(self):
        out, seen = self.run_task("CI Autofix", rc=1, stdout='API Error: 400 Deployment of "Claude-Opus-5.5" is not found!')
        self.assertIsInstance(out, utils.ModelUnavailable)
        self.assertEqual(len(seen), 1)

    def test_another_model_in_the_session_fails(self):
        out, _ = self.run_task("CI Autofix Review", model="Claude-Sonnet-5.5")
        self.assertIsInstance(out, utils.ModelUnavailable)

    def test_model_names(self):
        self.assertTrue(utils.model_matches("Claude-Opus-5.5[1m]", "claude-opus-5-5-20261001"))
        self.assertFalse(utils.model_matches("Claude-Opus-5.5[1m]", "claude-opus-5-1"))
        self.assertTrue(utils.model_matches("gpt-6.3-astra", "GPT-6.3-Astra"))
        self.assertTrue(utils.model_matches("gpt-6.3-astra", "gpt-6.3-astra-2026-11-01"))
        for other in ("gpt-6.3-astra-mini", "gpt-6.3-astra-2"):
            self.assertFalse(utils.model_matches("gpt-6.3-astra", other), other)

    def test_other_tasks_keep_their_behaviour(self):
        with mock.patch.dict(os.environ, {"AGENT_MODEL_JOB_FAILURE_ANALYSIS": "X"}, clear=True):
            self.assertEqual(utils.task_model("Job Failure Analysis"), "X")
        self.assertFalse(utils.AGENT_TASKS["Job Failure Analysis"].pinned)


if __name__ == "__main__":
    unittest.main()
