"""job_results.parse_job_log() on the log shapes of the monitored workflows (cut from real logs)."""

import unittest

from job_results import parse_job_log

TS = "2026-12-13T04:25:06.2514578Z "


def log(*lines: str) -> str:
    return "\n".join(TS + line for line in lines)


def found(res) -> set:
    return {(f.file, f.name, f.context) for f in res.failures}


SUITE = log(
    "[command]/usr/bin/git log -1 --format=%H",
    "937059aa242df4e75bd17ccc0747f19f3eb4acb1",
    "Found available image: rocm/sgl-dev:v1.0.0-rocm720-mi30x-20261212",
    "Begin (0/3):",
    "python3 /sglang-checkout/test/registered/kernels/ops/diffusion/test_modulate.py",
    "FAILED registered/kernels/ops/diffusion/test_modulate.py::test_ltx2_ada_values9[True-1] - AssertionError: assert False",
    "FAILED registered/kernels/ops/diffusion/test_modulate.py::test_ltx2_ada_values9[True-2]",
    "================== 2 failed, 89 passed, 104 skipped in 12.86s ==================",
    "End (0/3):",
    "✗ FAILED: /sglang-checkout/test/registered/kernels/ops/diffusion/test_modulate.py returned exit code 1",
    "Begin (1/3):",
    "python3 /sglang-checkout/test/registered/unit/test_x.py",
    "FAIL: test_a (__main__.TestX.test_a)",
    "AttributeError: 'KDAAttnBackend' object has no attribute 'accept_lens_pool'",
    "FAILED (failures=1)",
    "End (1/3):",
    "✗ FAILED: /sglang-checkout/test/registered/unit/test_x.py returned exit code 1",
    "Begin (2/3):",
    "python3 /sglang-checkout/test/registered/unit/test_ok.py",
    "OK",
    "End (2/3):",
    "Test Summary: 1/3 passed",
)


class TestSuiteLogs(unittest.TestCase):
    def test_pytest_and_unittest_files(self):
        res = parse_job_log(SUITE)
        self.assertEqual(found(res), {
            ("test/registered/kernels/ops/diffusion/test_modulate.py", "test_ltx2_ada_values9[True-1]", ""),
            ("test/registered/kernels/ops/diffusion/test_modulate.py", "test_ltx2_ada_values9[True-2]", ""),
            ("test/registered/unit/test_x.py", "TestX.test_a", ""),
        })
        self.assertEqual(res.extraction, "complete")
        self.assertEqual(res.commit, "937059aa242df4e75bd17ccc0747f19f3eb4acb1")
        self.assertEqual(res.image, "rocm/sgl-dev:v1.0.0-rocm720-mi30x-20261212")
        err = {f.name: f.error for f in res.failures}
        self.assertEqual(err["test_ltx2_ada_values9[True-1]"], "AssertionError: assert False")
        self.assertIn("accept_lens_pool", err["TestX.test_a"])

    def test_summary_counts_more_failed_files_than_named(self):
        res = parse_job_log(SUITE.replace("Test Summary: 1/3 passed", "Test Summary: 1/4 passed"))
        self.assertEqual((res.extraction, res.missing), ("partial", 1))

    def test_passed_on_retry_is_not_a_failure(self):
        res = parse_job_log(log(
            "Begin (0/1):", "python3 /sglang-checkout/test/registered/unit/test_y.py",
            "FAIL: test_b (__main__.TestY.test_b)", "FAILED (failures=1)", "End (0/1):",
            "Begin (0/1):", "python3 /sglang-checkout/test/registered/unit/test_y.py", "OK", "End (0/1):",
            "Test Summary: 1/1 passed"))
        self.assertEqual(res.failures, [])
        self.assertEqual(res.passed_on_retry, ["test/registered/unit/test_y.py"])

    def test_a_retry_that_passes_outweighs_the_first_verdict(self):
        res = parse_job_log(log(
            "Begin (0/1):", "python3 /sglang-checkout/test/registered/unit/test_y.py",
            "FAIL: test_b (__main__.TestY.test_b)", "FAILED (failures=1)", "End (0/1):",
            "✗ FAILED: /sglang-checkout/test/registered/unit/test_y.py returned exit code 1",
            "[CI Retry] Attempt 2/2 for /sglang-checkout/test/registered/unit/test_y.py",
            "Begin (0/1):", "python3 /sglang-checkout/test/registered/unit/test_y.py", "OK", "End (0/1):",
            "Test Summary: 1/1 passed"))
        self.assertEqual(res.failures, [])
        self.assertEqual(res.passed_on_retry, ["test/registered/unit/test_y.py"])

    def test_a_file_killed_mid_run_is_blamed(self):
        res = parse_job_log(log(
            "Begin (0/2):", "python3 /sglang-checkout/test/registered/unit/test_ok.py", "OK", "End (0/2):",
            "Begin (1/2):", "python3 /sglang-checkout/test/registered/unit/test_hang.py",
            "registered/unit/test_hang.py::TestX::test_y ",
            "##[error]The action 'Run test' has timed out after 60 minutes."))
        self.assertEqual(found(res), {("test/registered/unit/test_hang.py", "TestX.test_y", "")})
        self.assertIn("timed out after 60 minutes", res.failures[0].error)

    def test_each_unittest_failure_keeps_its_own_error(self):
        res = parse_job_log(log(
            "Begin (0/1):", "python3 /sglang-checkout/test/registered/unit/test_x.py",
            "======================================================================",
            "FAIL: test_a (__main__.TestX.test_a)", "AssertionError: A",
            "======================================================================",
            "ERROR: test_b (__main__.TestX.test_b)", "RuntimeError: B",
            "----------------------------------------------------------------------",
            "FAILED (failures=1, errors=1)", "End (0/1):",
            "✗ FAILED: /sglang-checkout/test/registered/unit/test_x.py returned exit code 1"))
        self.assertEqual({f.name: f.error for f in res.failures},
                         {"TestX.test_a": "AssertionError: A", "TestX.test_b": "RuntimeError: B"})

    def test_failures_named_before_a_cancel_count(self):
        res = parse_job_log(log(
            "Begin (0/1):", "python3 /sglang-checkout/test/registered/unit/test_x.py",
            "FAILED registered/unit/test_x.py::test_a - AssertionError: no",
            "##[error]The operation was canceled."))
        self.assertEqual(found(res), {("test/registered/unit/test_x.py", "test_a", "")})

    def test_a_file_that_failed_with_no_test_named(self):
        res = parse_job_log(log(
            "Begin (0/1):", "python3 /sglang-checkout/test/registered/unit/test_z.py",
            "RuntimeError: HIP error: an illegal memory access was encountered",
            "End (0/1):", "✗ TIMEOUT: /sglang-checkout/test/registered/unit/test_z.py after 1800 seconds",
            "Test Summary: 0/1 passed"))
        self.assertEqual(found(res), {("test/registered/unit/test_z.py", "", "")})
        self.assertIn("illegal memory access", res.failures[0].error)


class TestPytestLogs(unittest.TestCase):
    def test_log_output_on_a_test_line_is_not_its_result(self):
        # multimodal: the test's own logging follows its id on the same line
        res = parse_job_log(log(
            "sglang/multimodal_gen/test/unit/test_async_output_save.py::test_deferred[True] "
            "ERROR:sglang.multimodal_gen.runtime.managers.scheduler:Deferred output finalize failed: disk full",
            "sglang/multimodal_gen/test/unit/test_async_output_save.py::test_deferred[True] PASSED",
            "======== 1 passed in 3.0s ========"))
        self.assertEqual(res.failures, [])

    def test_subtest_failure_sticks_after_the_test_passes(self):
        res = parse_job_log(log(
            "sglang/multimodal_gen/test/unit/test_server_args.py::TestOffload::test_auto_tier SUBFAILED(config='V') ",
            "sglang/multimodal_gen/test/unit/test_server_args.py::TestOffload::test_auto_tier PASSED",
            "= 1 failed, 2392 passed, 832 subtests passed in 578.64s (0:09:38) ="))
        self.assertEqual(found(res), {("python/sglang/multimodal_gen/test/unit/test_server_args.py", "TestOffload.test_auto_tier", "")})
        self.assertEqual(res.extraction, "complete")

    def test_a_suite_run_several_times_is_counted_once_per_run(self):
        session = ("FAILED sglang/multimodal_gen/test/single_test_file/test_disagg_server.py::TestA::test_x",
                   "ERROR sglang/multimodal_gen/test/single_test_file/test_disagg_server.py::TestB::test_y",
                   "====== 1 failed, 4 deselected, 1 error in 1726.00s (0:28:46) ======")
        res = parse_job_log(log(*session, *session, *session))
        self.assertEqual(len(res.failures), 2)
        self.assertEqual((res.extraction, res.missing), ("complete", 0))

    def test_a_step_timeout_blames_the_file_that_was_running(self):
        res = parse_job_log(log(
            "sglang/multimodal_gen/test/unit/test_runtime_utils_regressions.py::test_video_prefix PASSED",
            "##[error]The action 'Run diffusion unit tests' has timed out after 30 minutes."))
        self.assertEqual(found(res), {("python/sglang/multimodal_gen/test/unit/test_runtime_utils_regressions.py", "", "")})
        self.assertIn("timed out after 30 minutes", res.failures[0].error)

    def test_a_crash_blames_the_test_that_was_running(self):
        res = parse_job_log(log(
            "sglang/multimodal_gen/test/server/test_server_2_gpu.py::TestTwoGpu::test_gen[a] PASSED",
            "sglang/multimodal_gen/test/server/test_server_2_gpu.py::TestTwoGpu::test_gen[b] ",
            "##[error]Process completed with exit code 134."))
        self.assertEqual(found(res), {("python/sglang/multimodal_gen/test/server/test_server_2_gpu.py", "TestTwoGpu.test_gen[b]", "")})
        self.assertIn("code 134", res.failures[0].error)

    def test_a_status_on_a_later_line_counts(self):
        res = parse_job_log(log(
            "test/unit/test_a.py::test_x ", "server log line", "PASSED",
            "test/unit/test_a.py::test_z ", "more output", "FAILED",
            "===== 1 failed, 1 passed in 9.0s =====",
            "##[error]Process completed with exit code 137."))
        self.assertEqual({(f, n) for f, n, _ in found(res)}, {("test/unit/test_a.py", "test_z")})

    def test_a_job_timeout_blames_the_running_test(self):
        res = parse_job_log(log(
            "test/unit/test_a.py::test_x PASSED", "test/unit/test_a.py::test_slow ",
            "##[error]The job running on runner r1 has exceeded the maximum execution time of 90 minutes."))
        self.assertEqual({(f, n) for f, n, _ in found(res)}, {("test/unit/test_a.py", "test_slow")})

    def test_a_normal_exit_code_blames_nothing_extra(self):
        res = parse_job_log(log("test/unit/test_a.py::test_x ", "##[error]Process completed with exit code 1."))
        self.assertEqual(res.failures, [])

    def test_unittest_and_pytest_failures_are_both_kept(self):
        res = parse_job_log(log(
            "FAILED test/unit/test_a.py::test_x", "===== 1 failed in 1.0s =====",
            "FAIL: test_b (__main__.TestB.test_b)", "FAILED (failures=1)"))
        self.assertEqual({(f, n) for f, n, _ in found(res)}, {("test/unit/test_a.py", "test_x"), ("", "TestB.test_b")})

    def test_a_subtest_failure_is_cleared_by_a_later_session(self):
        res = parse_job_log(log(
            "test/unit/test_a.py::TestA::test_x SUBFAILED(n=1) ", "===== 1 failed in 1.0s =====",
            "test/unit/test_a.py::TestA::test_x PASSED", "===== 1 passed in 1.0s ====="))
        self.assertEqual(res.failures, [])

    def test_a_later_step_timeout_blames_no_finished_test(self):
        res = parse_job_log(log(
            "test/unit/test_a.py::test_a PASSED", "===== 1 passed in 1.0s =====",
            "##[error]The action 'Upload artifacts' has timed out after 30 minutes."))
        self.assertEqual(res.failures, [])

    def test_a_hang_is_added_to_other_failures(self):
        res = parse_job_log(log(
            "FAILED sglang/multimodal_gen/test/unit/test_a.py::test_x - AssertionError: no",
            "===== 1 failed, 3 passed in 9.0s =====",
            "sglang/multimodal_gen/test/unit/test_b.py::test_y ",
            "##[error]The action 'Run diffusion unit tests' has timed out after 30 minutes."))
        self.assertEqual({(f, n) for f, n, _ in found(res)}, {
            ("python/sglang/multimodal_gen/test/unit/test_a.py", "test_x"),
            ("python/sglang/multimodal_gen/test/unit/test_b.py", "test_y")})

    def test_a_test_file_a_test_wrote_does_not_count(self):
        # sglang's pytester-based test runs an inner file with no directory, which fails on purpose
        res = parse_job_log(log(
            "FAILED test_perf_fixture_retains_failed_case_results.py::TestRequests::test_diffusion_generation",
            "========================= 1 failed in 0.01s =========================="))
        self.assertEqual(res.failures, [])

    def test_pytest_own_plugin_tests_do_not_count(self):
        res = parse_job_log(log(
            "FAILED /tmp/pytest-of-root/pytest-0/test_x0/test_x.py::test_inner",
            "========================= 1 failed, 1 passed in 0.01s =========================="))
        self.assertEqual(res.failures, [])


class TestOtherHarnesses(unittest.TestCase):
    def test_miles_file_verdicts(self):
        res = parse_job_log(log(
            "Begin (0/18):", ".", "End (0/18):",
            "filename='tests/e2e/megatron/test_q/test_tp4.py', elapsed=403",
            "FAILED: tests/e2e/megatron/test_q/test_tp4.py returned exit code 1",
            "Test Summary: 17/18 passed"))
        self.assertEqual(found(res), {("tests/e2e/megatron/test_q/test_tp4.py", "", "")})
        self.assertEqual(res.extraction, "complete")

    def test_miles_summary_counts_failed_files(self):
        res = parse_job_log(log(
            "FAILED: tests/e2e/megatron/test_q/test_tp4.py returned exit code 1",
            "Test Summary: 16/18 passed"))
        self.assertEqual((res.extraction, res.missing), ("partial", 1))

    def test_mono_steps_keep_the_image_baked_release_apart(self):
        res = parse_job_log(log(
            "CI_IMAGE: rocm/sgl-dev:v1.0.0-rocm10-mi35x-20261213",
            "[mono-ci 05:28:04] $ python3 -m pytest -v test/unit  (cwd=/sgl-workspace/sgl-amd-mono, log=image-baked-mono-unit-tests.log)",
            "test/unit/test_contract.py::test_reads[sgl_amd_mono/qwen38_flash_next/draft.py] FAILED [ 12%]",
            "======= 1 failed, 700 passed in 60.0s =======",
            "[mono-ci 05:29:40] $ python3 -m pytest -v test/unit  (cwd=/ci/pr, log=unit-tests.log)",
            "FAILED test/unit/test_kimi_k3_forward_drift.py::test_drift[KimiK3DecoderLayer-forward]",
            "====== 1 failed, 3067 passed in 102.21s ======"))
        self.assertEqual(found(res), {
            ("test/unit/test_contract.py", "test_reads[sgl_amd_mono/qwen38_flash_next/draft.py]", "image-baked-mono-unit-tests"),
            ("test/unit/test_kimi_k3_forward_drift.py", "test_drift[KimiK3DecoderLayer-forward]", ""),
        })
        self.assertEqual(res.image, "rocm/sgl-dev:v1.0.0-rocm10-mi35x-20261213")

    def test_mono_names_the_tested_commit_and_its_pr(self):
        res = parse_job_log(log(
            "[command]/usr/bin/git log -1 --format=%H", "8f03f1e00a8d1f8a3be7ad336991a3ef22d680de",
            "  CI_PR: 266", "  CI_PR_SHA: c40b4ac29ccf32ddca456441878c652bf89520ea",
            "[mono-ci 03:10:28] $ python3 -m pytest -v test/e2e  (cwd=/ci/pr, log=server-tests.log)",
            "FAILED test/e2e/test_a.py::TestA::test_x", "===== 1 failed in 1.00s ====="))
        self.assertEqual((res.commit, res.pr), ("c40b4ac29ccf32ddca456441878c652bf89520ea", 266))

    def test_pytest_errors_from_the_failure_reports(self):
        res = parse_job_log(log(
            "[mono-ci 03:10:28] $ python3 -m pytest -v test/e2e  (cwd=/ci/pr, log=server-tests.log)",
            "==================================== ERRORS ====================================",
            "____ ERROR at setup of TestV.test_a ____",
            "E   Exception: retry() exceed maximum number of retries.",
            "=================================== FAILURES ===================================",
            "___ TestF.test_b ____",
            "E       AssertionError: unexpectedly None : the server kept running",
            "ERROR test/e2e/test_s.py::TestV::test_a",
            "ERROR test/e2e/test_s.py::TestV::test_c",
            "FAILED test/e2e/test_s.py::TestF::test_b",
            "===== 1 failed, 2 errors in 9.00s ====="))
        err = {f.name: f.error for f in res.failures}
        self.assertEqual(err, {"TestV.test_a": "Exception: retry() exceed maximum number of retries.",
                               "TestV.test_c": "Exception: retry() exceed maximum number of retries.",
                               "TestF.test_b": "AssertionError: unexpectedly None : the server kept running"})

    def test_a_crash_stack_names_the_test(self):
        segment = ("Begin (3/4):", "python3 /sglang-checkout/test/registered/k/test_dec.py",
                   "registered/k/test_dec.py::test_decode[16-4-1-128-0-hca] PASSED [ 28%]",
                   "Fatal Python error: Aborted", "",
                   "Current thread 0x00007015a016f140 (most recent call first):",
                   '  File "/opt/venv/lib/python3.12/site-packages/flydsl/compiler/jit_function.py", line 515 in _run',
                   '  File "/sglang-checkout/test/registered/k/test_dec.py", line 158 in decode',
                   '  File "/sglang-checkout/test/registered/k/test_dec.py", line 229 in test_decode',
                   '  File "/sglang-checkout/test/registered/k/test_dec.py", line 557 in <module>',
                   "End (3/4):",
                   "✗ FAILED: /sglang-checkout/test/registered/k/test_dec.py returned exit code -6")
        res = parse_job_log(log(*segment))
        self.assertEqual(found(res), {("test/registered/k/test_dec.py", "test_decode", "")})
        self.assertEqual(res.failures[0].error, "Fatal Python error: Aborted")
        # A traceback that is no crash's names nothing.
        res = parse_job_log(log(*[x for x in segment if not x.startswith("Fatal")]))
        self.assertEqual(found(res), {("test/registered/k/test_dec.py", "", "")})

    def test_report_headers_with_spaces_and_names_in_two_files(self):
        res = parse_job_log(log(
            "[mono-ci 03:10:28] $ python3 -m pytest -v test/e2e  (cwd=/ci/pr, log=server-tests.log)",
            "____ TestA.test_x ____", "E   ValueError: first",
            "____ TestB.test_y[a b] ____", "E   RuntimeError: second",
            "_ ERROR at setup of TestLong.test_a_very_long_name_that_fills_the_line _", "E   OSError: long",
            "_ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _", "E   ValueError: the cause of OSError",
            "____ TestC.test_z ____", "E   KeyError: 'a'",
            "____ TestC.test_z ____", "E   KeyError: 'b'",
            "FAILED test/e2e/test_a.py::TestA::test_x", "FAILED test/e2e/test_b.py::TestB::test_y[a b]",
            "FAILED test/e2e/test_c.py::TestC::test_z", "FAILED test/e2e/test_d.py::TestC::test_z",
            "ERROR test/e2e/test_l.py::TestLong::test_a_very_long_name_that_fills_the_line",
            "===== 4 failed, 1 error in 9.00s ====="))
        err = {(f.file, f.name): f.error for f in res.failures}
        self.assertEqual(err[("test/e2e/test_a.py", "TestA.test_x")], "ValueError: first")
        self.assertEqual(err[("test/e2e/test_b.py", "TestB.test_y[a b]")], "RuntimeError: second")
        self.assertEqual(err[("test/e2e/test_l.py", "TestLong.test_a_very_long_name_that_fills_the_line")],
                         "ValueError: the cause of OSError")
        self.assertEqual(err[("test/e2e/test_c.py", "TestC.test_z")], "")  # which file's is unknown

    def test_a_crash_in_another_thread_names_no_test(self):
        res = parse_job_log(log(
            "Begin (0/1):", "python3 /sglang-checkout/test/registered/k/test_dec.py",
            "Fatal Python error: Segmentation fault", "",
            "Thread 0x1234 (most recent call first):",
            '  File "/sglang-checkout/test/registered/k/test_dec.py", line 80 in test_wait', "",
            "Current thread 0x5678 (most recent call first):",
            '  File "/sglang-checkout/python/sglang/worker.py", line 42 in execute', "",
            "End (0/1):", "✗ FAILED: /sglang-checkout/test/registered/k/test_dec.py returned exit code -11"))
        self.assertEqual(found(res), {("test/registered/k/test_dec.py", "", "")})

    def test_a_c_assert_is_the_error_and_a_hang_names_its_last_started_test(self):
        res = parse_job_log(log(
            "Begin (0/2):", "python3 /sglang-checkout/test/registered/e2e/test_u.py",
            "python3: IRCore.h:534: ~ErrorCapture(): Assertion `errors.empty()' failed.",
            "End (0/2):", "✗ FAILED: /sglang-checkout/test/registered/e2e/test_u.py returned exit code -6",
            "Begin (1/2):", "python3 /sglang-checkout/test/registered/e2e/test_h.py",
            "[CI Test Method] TestH.test_one", "[CI Test Method] TestH.test_two",
            "End (1/2):", "✗ TIMEOUT: /sglang-checkout/test/registered/e2e/test_h.py after 3600 seconds"))
        by = {f.file: f for f in res.failures}
        self.assertIn("Assertion `errors.empty()' failed", by["test/registered/e2e/test_u.py"].error)
        hang = by["test/registered/e2e/test_h.py"]
        self.assertEqual((hang.name, hang.last_started), ("", "TestH.test_two"))

    def test_a_test_named_in_the_warnings_summary_did_not_fail(self):
        res = parse_job_log(log(
            "sglang/t/unit/test_z.py::TestZ::test_list_lengths PASSED",
            "sglang/t/unit/test_s.py::TestS::test_tier SUBFAILED(config='V', model_path='o/V') [ 50%]",
            "=============================== warnings summary ===============================",
            "sglang/t/unit/test_z.py::TestZ::test_list_lengths",
            "  /opt/venv/torch/x.py:1: UserWarning: something",
            "=========================== short test summary info ============================",
            "SUBFAILED(config='V', model_path='o/V') sglang/t/unit/test_s.py::TestS::test_tier - AssertionError",
            "= 1 failed, 3008 passed, 47 warnings, 1211 subtests passed in 798.17s (0:13:18) ="))
        self.assertEqual(found(res), {("python/sglang/t/unit/test_s.py", "TestS.test_tier", "")})

    def test_run_suites_own_verdicts_decide(self):
        res = parse_job_log(log(
            "Begin (0/1):", "python3 /sglang-checkout/test/registered/c/test_e.py",
            "AssertionError: expandable segments", "End (0/1):",
            "✗ FAILED: /sglang-checkout/test/registered/c/test_e.py returned exit code 1",
            "Begin (1/1):", "python3 /sglang-checkout/test/registered/c/test_d.py", "End (1/1):",
            "Test Summary: 1/2 passed",
            '{"file": "/sglang-checkout/test/registered/c/test_e.py", "passed": false, "elapsed": 42}',
            '{"file": "/sglang-checkout/test/registered/c/test_d.py", "passed": true, "elapsed": 36}',
            "##[error]Process completed with exit code 255."))
        self.assertEqual(found(res), {("test/registered/c/test_e.py", "", "")})
        self.assertEqual((res.extraction, res.missing), ("complete", 0))

    def test_an_earlier_verdict_does_not_hide_a_later_failure(self):
        res = parse_job_log(log(
            "Begin (0/1):", "python3 /sglang-checkout/test/registered/c/test_x.py", "OK", "End (0/1):",
            '{"file": "/sglang-checkout/test/registered/c/test_x.py", "passed": true, "elapsed": 3}',
            "Begin (0/1):", "python3 /sglang-checkout/test/registered/c/test_x.py",
            "FAIL: test_a (__main__.TestX.test_a)", "AssertionError: no", "FAILED (failures=1)",
            "##[error]The operation was canceled."))
        self.assertEqual(found(res), {("test/registered/c/test_x.py", "TestX.test_a", "")})

    def test_a_log_with_no_test_result(self):
        res = parse_job_log(log("##[error]Process completed with exit code 1."))
        self.assertEqual((res.failures, res.extraction), ([], "none"))


if __name__ == "__main__":
    unittest.main()
