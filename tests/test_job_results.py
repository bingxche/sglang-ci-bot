"""job_results.parse_job_log() on the log shapes of the monitored workflows (cut from real logs)."""

import unittest

from job_results import failure_excerpt, failure_lines, parse_job_log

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

    def test_a_mono_check_that_failed_with_no_test_named_is_a_failure(self):
        # 12-17 nightly (qwen38_flash_next): the server did not start, and its accuracy run failed;
        # its server tests' own failures are named by pytest, so that check is not told again.
        res = parse_job_log(log(
            "[mono-ci 06:16:09] $ pip install -q sgl-eval==0.1.3  (cwd=/ci, log=setup.log)",
            "[mono-ci 07:11:46] check server-startup: fail: TP1: the server did not start: TypeError: Downcast from tirx.Sub to ir.IntImm failed.",
            "[mono-ci 07:11:46] $ python3 -m pytest -v test/e2e/test_q.py  (cwd=/ci/pr, log=server-tests.log)",
            "FAILED test/e2e/test_q.py::TestV::test_a", "===== 1 failed in 1.00s =====",
            "[mono-ci 08:38:38] check server-tests: fail: 1 test cases in 1 file: **1 failed**<br><br>Failed files:<br>`test_q.py`",
            "[mono-ci 08:42:57] check kernel-speed: warn: no kernel timing script for this model in CI yet",
            "[mono-ci 09:16:52] check server-accuracy: fail: gsm8k: monokernels on: server did not start"))
        self.assertEqual(found(res), {
            ("test/e2e/test_q.py", "TestV.test_a", ""),
            ("", "check server-startup", ""), ("", "check server-accuracy", ""),
        })
        self.assertEqual(next(f.error for f in res.failures if f.name == "check server-startup"),
                         "TP1: the server did not start: TypeError: Downcast from tirx.Sub to ir.IntImm failed.")
        # What the check ran, to its own line, is the evidence.
        lines = failure_lines(log("[mono-ci 06:16:11] exit 0: install-pr",
                                  "[mono-ci 06:16:11] server server-startup: python3 -m sglang.launch_server --tp 1",
                                  "[mono-ci 07:11:31] server server-startup exited -9 during startup",
                                  "[mono-ci 07:11:46] check server-startup: fail: TP1: the server did not start: TypeError: Downcast failed.",
                                  "[mono-ci 07:11:46] $ python3 -m pytest -v test/e2e/test_q.py  (cwd=/ci/pr, log=server-tests.log)"),
                              "", "check server-startup")
        self.assertEqual([line.split("] ", 1)[1][:30] for line in lines[-2:]],
                         ["server server-startup exited -", "check server-startup: fail: TP"])
        # Before sgl-amd-mono#233 a check was a stage, and its steps had other log names.
        staged = parse_job_log(log("[mono-ci 03:41:29] $ python3 -m pytest -v test/e2e/test_g.py  (cwd=/ci/pr, log=e2e-gate.log)",
                                   "FAILED test/e2e/test_g.py::TestG::test_a", "===== 1 failed in 1.00s =====",
                                   "[mono-ci 03:44:35] stage server-check: fail: e2e-gate: 1 failed; first: test.e2e.test_g.TestG"))
        self.assertEqual(found(staged), {("test/e2e/test_g.py", "TestG.test_a", "")})  # its steps named it: not told again
        # A check that ended before a cancel: the cancel cut none of its tests.
        cut = parse_job_log(log("[mono-ci 07:48:44] $ python3 -m pytest -v test/e2e/test_q.py  (cwd=/ci/pr, log=server-tests.log)",
                                "test/e2e/test_q.py::TestQ::test_a ",
                                "[mono-ci 09:33:51] check server-tests: fail: no results: pytest timed out",
                                "##[error]The operation was canceled."))
        self.assertEqual([(f.name, f.error) for f in cut.failures], [("check server-tests", "no results: pytest timed out")])
        # Only a check's line left in the log, and an image-baked check's why after the image's.
        start = "[mono-ci-job] start on crsuse2-m2m-v3-123 job=427642 model=q tier=full image=x"
        bare = parse_job_log(log(start, "[mono-ci 07:11:46] check server-startup: fail: TypeError: x", "##[error]The operation was canceled."))
        self.assertEqual([f.name for f in bare.failures], ["check server-startup"])
        # A check's line that a test printed makes no mono log of another job's.
        printed = parse_job_log(log("[mono-ci 06:20:00] check server-startup: pass: ok", "FAILED test/e2e/test_a.py::test_bad - x",
                                    "===== 1 failed in 1.00s ====="))
        self.assertEqual([f.name for f in printed.failures], ["test_bad"])
        # A pytest check whose steps named nothing (a collection error): its first error, not its counts;
        # one whose run was cut is a failure whatever its steps named before.
        coll = parse_job_log(log("[mono-ci 05:27:30] $ python3 -m pytest -v test/unit  (cwd=/ci/pr, log=unit-tests.log)",
                                 "[mono-ci 05:29:26] check unit-tests: fail: 3170 test cases in 36 files: 3167 passed, **1 failed**<br><br>"
                                 "Failed files:<br>• `test_x.py` (1 case)<br><br>First error msg:<br>`ImportError: cannot import name 'y'`"))
        self.assertEqual([f.error for f in coll.failures], ["ImportError: cannot import name 'y'"])
        hung = parse_job_log(log("[mono-ci 07:48:44] $ python3 -m pytest -v test/e2e/test_q.py  (cwd=/ci/pr, log=server-tests.log)",
                                 "FAILED test/e2e/test_q.py::TestQ::test_a", "test/e2e/test_q.py::TestQ::test_b ",
                                 "[mono-ci 10:48:44] check server-tests: fail: no results: pytest timed out after 3 h"))
        self.assertEqual(sorted(f.name for f in hung.failures), ["TestQ.test_a", "check server-tests"])
        # The base branch's failures, which a PR test runs first, do not stand for the PR's own check.
        base = parse_job_log(log("[mono-ci 05:20:00] $ python3 -m pytest -v test/unit  (cwd=/ci/base, log=unit-tests-base.log)",
                                 "FAILED test/unit/test_old.py::test_known", "===== 1 failed in 1.00s =====",
                                 "[mono-ci 05:27:30] $ python3 -m pytest -v test/unit  (cwd=/ci/pr, log=unit-tests.log)",
                                 "[mono-ci 05:29:26] check unit-tests: fail: ImportError: no 'y'"))
        self.assertEqual(sorted((f.name, f.context) for f in base.failures),
                         [("check unit-tests", ""), ("test_known", "unit-tests-base")])
        # A node that died mid-check: that check failed, and the checks after it never ran.
        plan = "[mono-ci-job] start on crsuse2-m2m-v3-123 job=427642 model=q checks=server-startup,server-tests,kernel-tests image=x"
        install = "[mono-ci 05:22:19] $ pip install -q --no-deps -e /ci/pr  (cwd=/ci, log=install-pr.log)"
        dead = "ERROR: job 427642 started but ended (NODE_FAIL NodeDown) without writing an exit code"
        died = parse_job_log(log(plan, install, "[mono-ci 06:16:11] check server-startup: fail: TP1: the server did not start: TypeError: x",
                                 "[mono-ci 06:20:00] $ python3 -m pytest -v test/e2e/test_q.py  (cwd=/ci/pr, log=server-tests.log)",
                                 "test/e2e/test_q.py::TestQ::test_a ", dead))
        self.assertEqual(([f.name for f in died.failures], died.missing),
                         (["check server-startup", "check server-tests"], 1))
        self.assertIn("NODE_FAIL NodeDown", died.failures[1].error)
        # One that died installing, before its first check said anything: that check is the one it was in.
        died = parse_job_log(log(plan, install, dead))
        self.assertEqual(([f.name for f in died.failures], died.missing), (["check server-startup"], 1))
        # Its evidence: what it ran, to the line that says the job ended.
        tests = "[mono-ci 06:20:00] $ python3 -m pytest -v test/e2e/test_q.py  (cwd=/ci/pr, log=server-tests.log)"
        lines = failure_lines(log(plan, install, "[mono-ci 06:16:11] check server-startup: fail: TP1: x", tests,
                                  "test/e2e/test_q.py::TestQ::test_a ", dead), "", "check server-tests")
        self.assertTrue(lines[-1].endswith("without writing an exit code") and any("TestQ::test_a" in x for x in lines))
        # The harness's word that the job ended before its checks finished (its time limit, or the cluster).
        short = parse_job_log(log(plan, install, "[mono-ci 06:16:11] check server-startup: pass: ok", tests,
                                  "[mono-ci-job] exit 0 2026-12-17T06:14:07Z",
                                  "\u274c the job ended before its checks finished (its time limit, or the cluster)"))
        self.assertEqual(([(f.name, f.error) for f in short.failures], short.missing),
                         ([("check server-tests", "the job ended before the check did (its time limit, or the cluster)")], 1))
        # A pytest that exited before every test ran: the check failed, whatever it named, and says so.
        aborted = parse_job_log(log(plan, tests, "FAILED test/e2e/test_q.py::TestQ::test_a - x", "===== 1 failed in 1.00s =====",
                                    "[mono-ci 06:40:00] check server-tests: fail: 2 test cases in 1 file: 1 passed, **1 failed** "
                                    "(**pytest exited 139**: not every test ran)<br><br>First error msg:<br>x"))
        self.assertEqual([f.error for f in aborted.failures if f.name == "check server-tests"],
                         ["2 test cases in 1 file: 1 passed, 1 failed (pytest exited 139: not every test ran)"])
        # A PR test's check: the evidence is its own code's, not the base branch's run before it.
        lines = failure_lines(log("[mono-ci 05:20:00] $ python3 -m pytest -v test/unit  (cwd=/ci/base, log=unit-tests-base.log)",
                                  "Traceback (most recent call last):", '  File "x.py", line 1, in <module>', "KeyError: 'BASE_ONLY'",
                                  "[mono-ci 05:27:30] $ python3 -m pytest -v test/unit  (cwd=/ci/pr, log=unit-tests.log)",
                                  "collecting ...", "[mono-ci 05:29:26] check unit-tests: fail: **no results**: pytest timed out"),
                              "", "check unit-tests")
        self.assertTrue(lines and not any("BASE_ONLY" in x for x in lines))
        # The report's bold and code are taken off; an error's own "**" stays, and a long one keeps its end.
        own = parse_job_log(log(start, "[mono-ci 07:11:46] check server-startup: fail: **TP8**: `TypeError: unsupported operand type(s) for ** or pow()`"))
        self.assertEqual(own.failures[0].error, "TP8: TypeError: unsupported operand type(s) for ** or pow()")
        long = parse_job_log(log(start, "[mono-ci 07:11:46] check server-startup: fail: TP8: the server did not start: " + "x" * 400 + " KeyError: 'w'"))
        self.assertTrue(long.failures[0].error.endswith("KeyError: 'w'"))
        baked = parse_job_log(log("[mono-ci 06:16:09] $ pip install -q sgl-eval==0.1.3  (cwd=/ci, log=setup.log)",
                                  "[mono-ci 06:20:00] check image-baked-mono-server-startup: fail: Image `rocm/sgl-dev:x`<br>sgl-amd-mono in it: "
                                  "`db7d660`<br><br>the server did not start: TypeError: fused_accept_tail"))
        self.assertEqual([(f.error, f.context) for f in baked.failures],
                         [("the server did not start: TypeError: fused_accept_tail", "image-baked-mono-server-startup")])
        old = parse_job_log(log("[mono-ci 08:01:57] $ pip install -e /ci/pr  (cwd=/ci, log=install-pr.log)",
                                "[mono-ci 08:01:59] stage server-check: fail: fail: the server did not start: KeyError: 'w'"))
        self.assertEqual([(f.name, f.error) for f in old.failures], [("check server-check", "the server did not start: KeyError: 'w'")])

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


class TestFailureExcerpt(unittest.TestCase):
    def test_a_tests_report_block_in_its_files_last_attempt(self):
        raw = log("Begin (0/2):", "python3 /sglang-checkout/test/registered/a/test_a.py",
                  "_____ TestA.test_x[p] _____", "    def test_x(self):", "E   KeyError: 'first try'",
                  "End (0/2):", "Begin (1/2):", "python3 /sglang-checkout/test/registered/a/test_a.py",
                  "_____ TestA.test_x[p] _____", "    def test_x(self):", "E   KeyError: 'k'",
                  "test_a.py:5: KeyError", "----- Captured stdout call -----", "server noise",
                  "End (1/2):")
        ex = failure_excerpt(raw, "test/registered/a/test_a.py", "TestA.test_x[p]")
        self.assertIn("KeyError: 'k'", ex)
        self.assertNotIn("first try", ex)  # the last attempt
        self.assertNotIn("server noise", ex)  # up to its captured output

    def test_a_subtests_report_and_a_unittest_failure(self):
        raw = log("_ TestO.test_auto (config='VDN', model_path='o/v') _", "E   ValueError: bad backend", "x/test_o.py:12: ValueError",
                  "==== short test summary info ====")
        self.assertIn("ValueError: bad backend", failure_excerpt(raw, "python/sglang/x/test_o.py", "TestO.test_auto"))
        raw = log("FAIL: test_a (__main__.TestX.test_a)", "-" * 30, "Traceback (most recent call last):",
                  "AttributeError: no 'accept_lens_pool'", "", "-" * 30, "Ran 3 tests")
        ex = failure_excerpt(raw, "", "TestX.test_a")
        self.assertIn("accept_lens_pool", ex)
        self.assertNotIn("Ran 3 tests", ex)

    def test_with_no_report_its_own_output_not_another_tests_traceback(self):
        raw = log("x/test_z.py::test_other PASSED", "Traceback (most recent call last):", "ZMQError: in use",
                  "x/test_y.py::TestY::test_y the server said no", "x/test_y.py::TestY::test_y SUBFAILED(c='a')")
        ex = failure_excerpt(raw, "x/test_y.py", "TestY.test_y")
        self.assertTrue(ex.endswith("SUBFAILED(c='a')"))
        self.assertNotIn("ZMQError", ex)
        raw = log("noise", "Traceback (most recent call last):", '  File "/sglang-checkout/python/sglang/k.py", line 3, in <module>',
                  "NameError: name 'register_kernel' is not defined", "more noise", "##[error]Process completed with exit code 1.")
        self.assertIn("NameError", failure_excerpt(raw))  # a job-level failure: its traceback
        self.assertIn("rc=1", failure_excerpt(log("waiting", "ERROR: benchmark failed (rc=1)", "##[error]Process completed with exit code 1.")))

    def test_a_long_block_keeps_its_first_error_and_its_end(self):
        raw = log("_____ test_x _____", "def test_x():", "t/test_x.py:2: in test_x", "E   RuntimeError: Server exited early",
                  *[f"E   log line {i}" for i in range(200)], "E   RuntimeError: Scheduler worker exited")
        ex = failure_excerpt(raw, "t/test_x.py", "test_x", max_lines=20).splitlines()
        self.assertEqual(len(ex), 20)
        self.assertIn("Server exited early", "\n".join(ex[:10]))
        self.assertIn("Scheduler worker exited", ex[-1])


class TestExcerptIsTheTestsOwn(unittest.TestCase):
    def test_each_parameter_and_class_gets_its_own_report(self):
        raw = log("_____ TestA.test_contract[plugin_a] _____", "E   KeyError: 'a'", "t/test_a.py:5: KeyError",
                  "_____ TestA.test_contract[plugin_b] _____", "E   RuntimeError: b", "t/test_a.py:5: RuntimeError",
                  "_____ TestB.test_other _____", "E   ValueError: c", "t/test_a.py:9: ValueError",
                  "==== short test summary info ====")
        self.assertIn("KeyError", failure_excerpt(raw, "t/test_a.py", "TestA.test_contract[plugin_a]"))
        self.assertNotIn("KeyError", failure_excerpt(raw, "t/test_a.py", "TestA.test_contract[plugin_b]"))
        self.assertEqual(failure_excerpt(raw, "t/test_a.py", "TestA.test_contract[plugin_c]"), "")
        raw = log("_____ TestA.test_x _____", "E   KeyError: 'a'", "t/test_c.py:3: KeyError",
                  "_____ TestB.test_x _____", "E   KeyError: 'b'", "t/test_c.py:8: KeyError")
        self.assertEqual(failure_excerpt(raw, "t/test_c.py", "TestC.test_x"), "")  # another class's test
        raw = log("_____ TestC.test_z _____", "E   KeyError: 'c'", "t/test_c.py:3: KeyError",
                  "_____ TestC.test_z _____", "E   ValueError: 'd'", "t/test_d.py:3: ValueError")
        self.assertIn("KeyError", failure_excerpt(raw, "t/test_c.py", "TestC.test_z"))  # the file's own
        raw = log("[gw0] FAILED t/test_a.py::test_a", "Traceback (most recent call last):", "KeyError: 'a'",
                  "[gw1] FAILED t/test_a.py::test_b")
        self.assertNotIn("KeyError", failure_excerpt(raw, "t/test_a.py", "test_b"))  # xdist: the result line only

    def test_its_own_output_its_late_status_and_a_kill_while_it_ran(self):
        raw = log("t/test_y.py::TestY::test_y ", "server said no", "FAILED", "t/test_z.py::test_z PASSED")
        self.assertIn("server said no", failure_excerpt(raw, "t/test_y.py", "TestY.test_y"))
        raw = log("t/test_z.py::test_z PASSED", "Traceback (most recent call last):", "ZMQError: in use",
                  "t/test_y.py::TestY::test_y ", "loading 40%", "##[error]The action 'Run' has timed out after 30 minutes.")
        ex = failure_excerpt(raw, "t/test_y.py", "TestY.test_y")
        self.assertIn("loading 40%", ex)
        self.assertNotIn("ZMQError", ex)

    def test_a_unittest_named_without_a_file(self):
        raw = log("FAIL: test_a (__main__.A.test_a)", "-" * 30, "AssertionError: a", "", "=" * 30,
                  "ERROR: test_b (__main__.B.test_b)", "-" * 30, "RuntimeError: b", "", "-" * 30, "Ran 2 tests")
        self.assertIn("AssertionError: a", failure_excerpt(raw, "", "A.test_a"))
        self.assertNotIn("RuntimeError", failure_excerpt(raw, "", "A.test_a"))

    def test_the_step_that_ran_it(self):
        raw = log("[mono-ci 05:49:30] $ pytest  (cwd=/sgl-workspace, log=image-baked-mono-unit-tests.log)",
                  "_____ test_reads _____", "E   KeyError: 'image'", "test/test_contract.py:3: KeyError",
                  "[mono-ci 05:50:30] $ pytest  (cwd=/ci/pr, log=unit.log)",
                  "_____ test_reads _____", "E   KeyError: 'tested'", "test/test_contract.py:3: KeyError")
        self.assertIn("'tested'", failure_excerpt(raw, "test/test_contract.py", "test_reads"))
        self.assertIn("'image'", failure_excerpt(raw, "test/test_contract.py", "test_reads", "image-baked-mono-unit-tests"))
        self.assertIn("node lost", failure_excerpt(raw + "\n" + log("ERROR: node lost", "##[error]Process completed with exit code 1.")))

    def test_miles_files_and_a_log_without_the_files_attempt(self):
        raw = log("Begin (0/2):", "Traceback (most recent call last):", "RuntimeError: a broke", "End (0/2):",
                  "filename='/root/miles/tests/e2e/test_a.py', elapsed=10", "Begin (1/2):",
                  "Traceback (most recent call last):", "RuntimeError: b broke", "End (1/2):",
                  "filename='/root/miles/tests/e2e/test_b.py', elapsed=10")
        self.assertIn("a broke", failure_excerpt(raw, "tests/e2e/test_a.py"))
        self.assertNotIn("b broke", failure_excerpt(raw, "tests/e2e/test_a.py"))
        self.assertEqual(failure_excerpt(raw, "tests/e2e/test_c.py"), "")  # not the other files' tracebacks

    def test_a_job_level_failure_and_a_file_without_an_attempt_of_its_own(self):
        raw = log("Traceback (most recent call last):", "ConnectionError: retrying", *["ok"] * 400,
                  "ERROR: benchmark failed (rc=1)", "##[error]Process completed with exit code 1.")
        ex = failure_excerpt(raw)
        self.assertIn("rc=1", ex)
        self.assertNotIn("ConnectionError", ex)  # handled long before the job ended
        raw = log("tests/test_a.py running", "Traceback (most recent call last):", "RuntimeError: a",
                  "FAILED: tests/test_a.py returned exit code 1", "tests/test_b.py running",
                  "Traceback (most recent call last):", "RuntimeError: b", "FAILED: tests/test_b.py returned exit code 1")
        self.assertIn("RuntimeError: a", failure_excerpt(raw, "tests/test_a.py"))
        self.assertNotIn("RuntimeError: b", failure_excerpt(raw, "tests/test_a.py"))
        self.assertNotIn("RuntimeError: a", failure_excerpt(raw, "tests/test_b.py"))  # from the previous file's verdict
        raw = log("Begin (0/1):", "python3 /sglang-checkout/test/registered/a/test_a.py",
                  "Traceback (most recent call last):", "ConnectionError: handled by test_a", "t PASSED",
                  "FAILED registered/a/test_a.py::test_b - AssertionError: 3 != 4", "End (0/1):")
        ex = failure_excerpt(raw, "test/registered/a/test_a.py", "test_b")
        self.assertIn("3 != 4", ex)
        self.assertNotIn("ConnectionError", ex)  # another test's traceback in the same file

    def test_how_a_job_ended(self):
        from job_results import job_exception
        raw = log("Traceback (most recent call last):", "ConnectionError: handled", *["ok"] * 400,
                  "Traceback (most recent call last):", '  File "/sglang-checkout/python/sglang/kernels/ops/__init__.py", line 9',
                  "NameError: name 'register_kernel' is not defined",
                  "Exit code 1 indicates test failure (not network issue), not retrying", "##[error]Process completed with exit code 1.")
        self.assertEqual(job_exception(raw), "NameError: name 'register_kernel' is not defined")
        self.assertEqual(job_exception(log("waiting", "##[error]Process completed with exit code 1.")), "")
        raw = log("ConnectionError: setup could not reach the cache", "##[error]Cache step failed (allowed to fail)",
                  "running tests", "NameError: name 'register_kernel' is not defined", "##[error]Process completed with exit code 1.")
        self.assertEqual(job_exception(raw), "NameError: name 'register_kernel' is not defined")  # not an earlier step's

    def test_where_a_jobs_exception_was_raised(self):
        from job_results import job_exception_at
        end = ("NameError: name 'register_kernel' is not defined", "##[error]Process completed with exit code 1.")
        python = log("Traceback (most recent call last):", '  File "/sglang-checkout/python/sglang/kernels/ops/__init__.py", line 39, in <module>',
                     "    import_module(x)", '  File "/usr/lib/python3.12/importlib/__init__.py", line 90, in import_module',
                     '  File "<frozen importlib._bootstrap>", line 488, in _call_with_frames_removed',
                     '  File "/sglang-checkout/python/sglang/kernels/ops/layernorm/__init__.py", line 65, in <module>',
                     "    register_kernel(", "    ^^^^^^^^^^^^^^^", *end)
        self.assertEqual(job_exception_at(python), "layernorm/__init__.py")
        # pytest's frames, relative to its rootdir or the repo: the same file.
        pytest = log("../../ops/__init__.py:39: in <module>", "    import_module(x)", "../../ops/attention/__init__.py:662: in <module>",
                     "    register_kernel(", "E   NameError: name 'register_kernel' is not defined", "##[error]Process completed with exit code 1.")
        self.assertEqual(job_exception_at(pytest), "attention/__init__.py")
        installed = log("Traceback (most recent call last):",
                        '  File "/usr/local/lib/python3.10/dist-packages/torch/_ops.py", line 1158, in __call__', "    return f(x)", *end)
        self.assertEqual(job_exception_at(installed), "torch/_ops.py")
        stdlib = log("Traceback (most recent call last):", '  File "/usr/lib/python3.12/json/decoder.py", line 355, in raw_decode',
                     "    raise X", "json.decoder.JSONDecodeError: Expecting value: line 1 column 1 (char 0)",
                     "##[error]Process completed with exit code 1.")
        self.assertEqual(job_exception_at(stdlib), "json/decoder.py")  # whatever Python runs it
        editable = log("Traceback (most recent call last):", '  File "/sgl-workspace/aiter/aiter/__init__.py", line 3, in <module>',
                       "    import x", *end)
        self.assertEqual(job_exception_at(editable), job_exception_at(installed.replace("torch/_ops.py", "aiter/__init__.py")))
        made = log("Traceback (most recent call last):", '  File "/tmp/torchinductor_root/7x/c7xq2kd.py", line 9, in call',
                   "    kernel(x)", *end)
        self.assertEqual(job_exception_at(made), "")  # compiled at run time: no place of its own
        # pytest's frozen importlib frames on the way are passed; one with no file of its own last is no place.
        frozen = log("<frozen importlib._bootstrap>:1331: in _find_and_load_unlocked", "    ???",
                     "../../ops/attention/__init__.py:662: in <module>", "    register_kernel(",
                     "E   NameError: name 'register_kernel' is not defined", "##[error]Process completed with exit code 1.")
        self.assertEqual(job_exception_at(frozen), "attention/__init__.py")
        self.assertEqual(job_exception_at(log("../../ops/attention/__init__.py:662: in <module>", "    register_kernel(",
                                              "<frozen importlib._bootstrap>:1331: in _find_and_load_unlocked", "    ???",
                                              "E   NameError: name 'register_kernel' is not defined",
                                              "##[error]Process completed with exit code 1.")), "")
        string = log("Traceback (most recent call last):", '  File "/repo/setup/a.py", line 3, in main', "    exec(code)",
                     '  File "<string>", line 1, in <module>', "KeyError: 'k'", "##[error]Process completed with exit code 1.")
        self.assertEqual(job_exception_at(string), "")
        # A SyntaxError's file, in pytest's E lines; an Actions script is made at run time.
        syntax = log("python/sglang/srt/x.py:3: in <module>", "    import b", 'E     File "/repo/python/sglang/srt/b.py", line 3',
                     "E       def f(:", "E             ^", "E   SyntaxError: invalid syntax", "##[error]Process completed with exit code 1.")
        self.assertEqual(job_exception_at(syntax), "srt/b.py")
        # pytest's long report names the compiler below them; a source with no file is no place.
        compiled = log("/usr/lib/python3.12/ast.py:52: in parse", "    return compile(source, filename, mode, flags,",
                       'E     File "/repo/python/sglang/srt/b.py", line 3', "E       def f(:", "E             ^",
                       "E   SyntaxError: invalid syntax", "", "/usr/lib/python3.12/ast.py:52: SyntaxError",
                       "##[error]Process completed with exit code 1.")
        self.assertEqual(job_exception_at(compiled), "srt/b.py")
        self.assertEqual(job_exception_at(compiled.replace("/repo/python/sglang/srt/b.py", "<unknown>")), "")
        actions = log("Traceback (most recent call last):", '  File "/home/runner/work/_temp/3f2a9c1e.py", line 4, in <module>',
                      "    run()", "KeyError: 'k'", "##[error]Process completed with exit code 1.")
        self.assertEqual(job_exception_at(actions), "")
        self.assertEqual(job_exception_at(actions.replace("_temp/3f2a9c1e.py", "_templates/render.py")), "_templates/render.py")
        self.assertEqual(job_exception_at(log("conftest.py:4: in <module>", "    import x",
                                              "E   NameError: name 'x' is not defined", "##[error]Process completed with exit code 1.")), "")
        # pytest's long report: the place below its E lines, its source line above.
        long = log("    def test_x():", ">       foo()", "", "test/registered/test_x.py:12: ", "_ _ _ _", "    def foo():",
                   ">       raise KeyError('k')", "E       KeyError: 'k'", "", "python/sglang/srt/managers/mod.py:5: KeyError",
                   "##[error]Process completed with exit code 1.")
        self.assertEqual(job_exception_at(long), "managers/mod.py")
        tmp = log("Traceback (most recent call last):", '  File "/dev/shm/pytest-of-root/pytest-0/t0/test_retry.py", line 3, in t', "    x()",
                  "KeyError: 'k'", "##[error]Process completed with exit code 1.")
        self.assertEqual(job_exception_at(tmp), "")
        # A warning printed after a Python traceback is not where it was raised.
        warned = log("Traceback (most recent call last):", '  File "/sgl-workspace/sglang/python/sglang/srt/managers/scheduler.py", line 9, in run',
                     "    raise ValueError(x)", "ValueError: bad config",
                     "/usr/lib/python3.12/multiprocessing/resource_tracker.py:279: UserWarning: leaked semaphore objects",
                     "##[error]Process completed with exit code 1.")
        self.assertEqual(job_exception_at(warned), "managers/scheduler.py")
        # A message with no traceback right above it was raised nowhere it says.
        self.assertEqual(job_exception_at(log('  File "/x/a.py", line 1, in f', "running the tests", *end)), "")

    def test_a_crash_after_a_recovered_traceback(self):
        raw = log("Begin (0/1):", "python3 /sglang-checkout/test/registered/a/test_a.py",
                  "Traceback (most recent call last):", "ConnectionError: retrying", *["ok"] * 50,
                  "Fatal Python error: Aborted", "Current thread 0x1 (most recent call first):", "End (0/1):")
        self.assertIn("Fatal Python error: Aborted", failure_excerpt(raw, "test/registered/a/test_a.py"))


if __name__ == "__main__":
    unittest.main()
