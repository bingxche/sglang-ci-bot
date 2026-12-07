import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import utils  # noqa: E402

JOB_URL = "https://github.com/sgl-project/sglang/actions/runs/47591608047/job/145899125788"
# The shape of job 145899125788's log (Dec 6): one failed test among passing suites.
LOG = """2026-12-06T01:38:23Z   - /sglang-checkout/test/registered/kernels/ops/attention/test_dcp_owned_asm_gfx95.py (est_time=20.0)
2026-12-06T01:47:55Z registered/kernels/ops/attention/test_dcp_owned_asm_gfx95.py::test_asm_sparse_mla_matches_triton[24] FAILED [ 33%]
2026-12-06T01:47:55Z registered/kernels/ops/attention/test_dcp_owned_asm_gfx95.py::test_asm_sparse_mla_matches_triton[144] PASSED [ 66%]
2026-12-06T01:47:55Z FAILED registered/kernels/ops/attention/test_dcp_owned_asm_gfx95.py::test_asm_sparse_mla_matches_triton[24]
2026-12-06T01:47:55Z ✗ FAILED: /sglang-checkout/test/registered/kernels/ops/attention/test_dcp_owned_asm_gfx95.py returned exit code 1
2026-12-06T01:48:00Z ✗ FAILED: /sglang-checkout/test/registered/other/test_crash.py returned exit code 1
2026-12-06T02:25:47Z ✗ FAILED:
"""
FILES = {"test_dcp_owned_asm_gfx95.py", "test_crash.py"}
DCP = ("test/registered/kernels/ops/attention/test_dcp_owned_asm_gfx95.py", "test_asm_sparse_mla_matches_triton[24]")

# What the agent wrote for that job on Dec 6: another job's LingBot-VLA failure.
FOREIGN = """### Commit Info
- sha

### Failed Tests
| Test File | Test Function | Error | Log |
|-----------|--------------|-------|-----|
| `python/sglang/multimodal_gen/test/single_test_file/test_lingbot_vla_v2.py` | `test_lingbot_vla_v2_http[base]` | `assert 5 == 10` | [Log](x) |

Other suites passed.

### Failure Summary
text
"""


class FailedTestsInLogTest(unittest.TestCase):
    def test_pytest_lines_and_run_suite_verdicts(self):
        self.assertEqual(utils.failed_tests_in_log(LOG), [DCP, ("test/registered/other/test_crash.py", "")])


class ReconcileTest(unittest.TestCase):
    def test_another_jobs_rows_are_dropped_and_this_jobs_failure_added(self):
        self.assertEqual(utils.foreign_failed_tests(FOREIGN, LOG),
                         ["python/sglang/multimodal_gen/test/single_test_file/test_lingbot_vla_v2.py"])
        out = utils.reconcile_failed_tests(FOREIGN, LOG, JOB_URL, FILES)
        table = out[out.index("### Failed Tests"):out.index("### Failure Summary")]
        self.assertNotIn("| `python/sglang/multimodal_gen", table)
        self.assertIn("Removed the rows for test_lingbot_vla_v2.py", table)
        self.assertIn(f"| `{DCP[0]}` | `{DCP[1]}` | Not in the analysis", table)
        self.assertIn("| `test/registered/other/test_crash.py` | `—` |", table)
        self.assertTrue(out.startswith("### Commit Info"))
        self.assertIn("Other suites passed.", out)

    def test_a_complete_table_is_left_alone(self):
        analysis = FOREIGN.replace(
            "| `python/sglang/multimodal_gen/test/single_test_file/test_lingbot_vla_v2.py` | `test_lingbot_vla_v2_http[base]` "
            "| `assert 5 == 10` | [Log](x) |",
            "| `test_dcp_owned_asm_gfx95.py` | `test_asm_sparse_mla_matches_triton[24]` | LSE | [Log](x) |\n"
            "| `test_crash.py` | `setUpClass` | crash | [Log](x) |")
        self.assertEqual(utils.reconcile_failed_tests(analysis, LOG, JOB_URL, FILES), analysis)

    def test_an_analysis_without_a_table_gets_one(self):
        out = utils.reconcile_failed_tests("### Commit Info\n- sha\n", LOG, JOB_URL, FILES)
        self.assertIn("### Failed Tests\n| Test File | Test Function | Error | Log |", out)
        self.assertIn(f"| `{DCP[0]}`", out)

    def test_retried_passes_logger_lines_and_pytester_files_are_not_failures(self):
        log = (
            "2026-12-06T02:22:11Z sglang/test/unit/test_comfyui_options.py::test_warmup ERROR:sglang.registry:no config\n"
            "2026-12-06T02:26:18Z ../../tmp/pytest-of-root/pytest-0/x0/test_retry.py::test_slow FAILED\n"
            "2026-12-06T02:26:18Z test_perf_fixture.py::TestRequests::test_gen[failed] FAILED\n"
            "2026-12-06T02:26:19Z test/registered/a/test_flaky.py::test_once FAILED [ 50%]\n"
            "2026-12-06T02:26:20Z test/registered/a/test_flaky.py::test_once PASSED [ 50%]\n"
            "2026-12-06T02:26:21Z FAILED test/registered/a/test_real.py::test_x - AssertionError\n"
        )
        self.assertEqual(utils.failed_tests_in_log(log), [("test_perf_fixture.py", "TestRequests::test_gen[failed]"),
                                                          ("test/registered/a/test_real.py", "test_x")])
        out = utils.reconcile_failed_tests("### Commit Info\n", log, JOB_URL, repo_files={"test_real.py"})
        self.assertIn("test_real.py", out)
        self.assertNotIn("test_perf_fixture.py", out)


class AnalyzeJobWithAgentTest(unittest.TestCase):
    def test_the_job_log_is_handed_over_and_a_foreign_table_is_analysed_again(self):
        good = FOREIGN.replace("python/sglang/multimodal_gen/test/single_test_file/test_lingbot_vla_v2.py",
                               DCP[0]).replace("test_lingbot_vla_v2_http[base]", DCP[1])
        calls = []

        def fake_analyze(prompt, work_dir, context_files=None, **kw):
            calls.append((prompt, context_files))
            return FOREIGN if len(calls) == 1 else good
        job = {"name": "base-b-test-1-gpu-small-amd-mi35x (rocm10)", "id": 145899125788, "steps": []}
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(utils, "download_job_logs", return_value=LOG), \
                mock.patch.object(utils, "checkout_file_names", return_value={"test_crash.py", "test_dcp_owned_asm_gfx95.py"}), \
                mock.patch.object(utils, "claude_code_analyze", side_effect=fake_analyze):
            out = utils.analyze_job_with_agent(job, JOB_URL.rsplit("/job/", 1)[0], Path(tmp), "pr-test-amd.yml",
                                               github_token="t")
        self.assertEqual(len(calls), 2)
        self.assertIn("Job log: .ci-context/job.log\n", calls[0][0])
        self.assertEqual(calls[0][1], {"job.log": LOG})
        self.assertNotIn("lingbot", out["analysis"])
        self.assertIn("test/registered/other/test_crash.py", out["analysis"])

    def test_artifact_workflows_are_not_checked_against_the_job_log(self):
        # sgl-amd-mono's report job: its log has only the exit code, the tests are in artifacts.
        calls = []

        def fake_analyze(prompt, work_dir, context_files=None, **kw):
            calls.append(prompt)
            return FOREIGN
        wf = next(iter(utils.RUN_ARTIFACT_PREFIXES))
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(utils, "download_job_logs", return_value="exit 1\n"), \
                mock.patch.object(utils, "prepare_run_artifact_context", return_value=None), \
                mock.patch.object(utils, "claude_code_analyze", side_effect=fake_analyze):
            out = utils.analyze_job_with_agent({"name": "report", "id": 1, "steps": []},
                                               JOB_URL.rsplit("/job/", 1)[0], Path(tmp), wf, github_token="t")
        self.assertEqual(len(calls), 1)
        self.assertEqual(out["analysis"], FOREIGN)

    def test_a_failed_log_download_still_runs_the_agent(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(utils, "download_job_logs", side_effect=ConnectionError("reset")), \
                mock.patch.object(utils, "claude_code_analyze", return_value=FOREIGN) as agent:
            out = utils.analyze_job_with_agent({"name": "j", "id": 1, "steps": []}, JOB_URL.rsplit("/job/", 1)[0],
                                               Path(tmp), "pr-test-amd.yml", github_token="t")
        self.assertEqual(out["analysis"], FOREIGN)
        self.assertNotIn("Job log:", agent.call_args.kwargs["prompt"])


class MoreLogShapesTest(unittest.TestCase):
    def test_timeouts_xdist_and_the_suite_listing(self):
        log = (
            "2026-12-06T01:00:00Z   - /sglang-checkout/test/registered/a/test_sibling.py (est_time=20.0)\n"
            "2026-12-06T01:00:01Z ✗ TIMEOUT: /sglang-checkout/test/registered/a/test_slow.py after 1800 seconds\n"
            "2026-12-06T01:00:02Z [gw1] [ 50%] FAILED registered/a/test_x.py::test_once\n"
            "2026-12-06T01:00:03Z [gw1] [ 50%] PASSED registered/a/test_x.py::test_once\n"
        )
        self.assertEqual(utils.failed_tests_in_log(log), [("test/registered/a/test_slow.py", "")])
        sibling = FOREIGN.replace("python/sglang/multimodal_gen/test/single_test_file/test_lingbot_vla_v2.py",
                                  "test/registered/a/test_sibling.py")
        self.assertEqual(utils.foreign_failed_tests(sibling, log), ["test/registered/a/test_sibling.py"])
        shorthand = FOREIGN.replace("python/sglang/multimodal_gen/test/single_test_file/test_lingbot_vla_v2.py",
                                    "…_fp8_tbo.py")
        self.assertEqual(utils.foreign_failed_tests(shorthand, log), [])

    def test_odd_tables_do_not_break_it(self):
        dashes_only = "### Commit Info\n\n### Failed Tests\nprose\n---\n*Note: agent timed out*\n"
        out = utils.reconcile_failed_tests(dashes_only, LOG, JOB_URL, {"test_dcp_owned_asm_gfx95.py"})
        self.assertIn(f"| `{DCP[0]}`", out)
        counted = FOREIGN.replace("### Failed Tests", "### Failed Tests (1)")
        out = utils.reconcile_failed_tests(counted, LOG, JOB_URL, {"test_dcp_owned_asm_gfx95.py"})
        self.assertEqual(out.count("Failed Tests"), 1)
        self.assertNotIn("test_lingbot_vla_v2.py` |", out)

    def test_added_rows_are_capped(self):
        log = "".join(f"FAILED test/registered/a/test_k.py::test_case[{i}]\n" for i in range(30))
        out = utils.reconcile_failed_tests("### Commit Info\n", log, JOB_URL, {"test_k.py"})
        self.assertEqual(out.count("test_case["), utils.MAX_ADDED_ROWS)
        self.assertIn("10 more failed tests", out)


class ScratchDirTest(unittest.TestCase):
    def test_each_agent_gets_its_own_tmpdir_outside_the_worktree(self):
        seen = {}

        def fake_run(cmd, **kw):
            seen["TMPDIR"] = kw["env"]["TMPDIR"]
            assert Path(seen["TMPDIR"]).is_dir()
            return mock.Mock(returncode=0, stdout="### Commit Info\nok", stderr="")
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(utils.subprocess, "run", side_effect=fake_run):
            utils.claude_code_analyze("Task: Job Failure Analysis\nJob: x", work_dir=Path(tmp))
            self.assertNotIn(str(Path(tmp)), seen["TMPDIR"])
            self.assertFalse(Path(seen["TMPDIR"]).exists())  # removed afterwards
            self.assertFalse((Path(tmp) / ".ci-context").exists())


if __name__ == "__main__":
    unittest.main()
