"""The ledger's incidents and problems, its local store, and the comparison with a daily issue."""

import tempfile
from pathlib import Path
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace

import requests
from unittest import mock

from ledger import (
    LocalStore,
    assign_groups,
    report_next_free,
    run_summary,
    build_incidents,
    unsigned,
    collect,
    find_fixes,
    list_runs,
    record_job,
    group_problems,
    incident_keys,
    job_base,
    link_report,
    signature,
    update_problems,
)
from ledger_compare import compare


def job(jid, failures=(), *, name="base-b-test-1-gpu-small-amd (rocm10, linux-mi300-1gpu-sglang, 3)",
        repo="sgl-project/sglang", when="2026-12-14T10:00:00Z", error=None, run=1, pr=0):
    return {"job_id": jid, "run_id": run, "repo": repo, "workflow": "pr-test-amd.yml", "name": name, "pr": pr,
            "completed_at": when, "conclusion": "failure", "head_sha": "abc1234def", "commit": "abc1234def",
            "image": "rocm/sgl-dev:v1.0.0-rocm10-mi30x-20261214", "extraction": "complete", "missing": 0,
            "failures": [{"file": f, "name": n, "error": e, "context": ""} for f, n, e in failures],
            "error": error}


MISSING_ATTR = "AttributeError: 'KDAAttnBackend' object has no attribute 'accept_lens_pool'"


class TestProblems(unittest.TestCase):
    def test_tests_of_one_file_are_one_problem(self):
        incs = build_incidents([job(1, [("test/a.py", "TestA.test_x", "AssertionError: assert False"),
                                        ("test/a.py", "TestA.test_y", "ValueError: bad")])])
        self.assertEqual(len(group_problems(incs)), 1)

    def test_one_specific_error_joins_files_and_a_generic_one_does_not(self):
        incs = build_incidents([
            job(1, [("test/a.py", "test_x", MISSING_ATTR), ("test/b.py", "test_y", MISSING_ATTR)]),
            job(2, [("test/c.py", "test_z", "AssertionError: assert False"),
                    ("test/d.py", "test_w", "AssertionError: assert False")]),
        ])
        sizes = sorted(len(p["incidents"]) for p in group_problems(incs).values())
        self.assertEqual(sizes, [1, 1, 2])

    def test_a_failed_mono_check_is_its_jobs(self):
        check = [("", "check server-startup", "TP1: the server did not start: TypeError: Downcast failed.")]
        incs = build_incidents([job(1, check, name="nightly (qwen38_flash_next)", repo="sgl-project/sgl-amd-mono"),
                                job(2, check, name="nightly (glm53)", repo="sgl-project/sgl-amd-mono")])
        self.assertEqual(sorted(k.rsplit("::", 1)[0] for k in incs),
                         ["sgl-project/sgl-amd-mono::job:nightly (glm53)::check server-startup",
                          "sgl-project/sgl-amd-mono::job:nightly (qwen38_flash_next)::check server-startup"])
        # A job whose checks failed keeps how it ended; it is a job-level failure too only for its infrastructure.
        rec = job(3, check, name="nightly (glm53)", repo="sgl-project/sgl-amd-mono",
                  error={"kind": "step-failed", "steps": ["Run on the CI node"], "excerpt": "", "infra": None})
        self.assertEqual(len(incident_keys(rec)), 1)
        rec["error"]["infra"] = "runner-lost"
        self.assertEqual([k.split("::")[2] for k, _ in incident_keys(rec)], ["check server-startup", "step Run on the CI node"])
        # The Saturday weekly's check is the nightly's; a check's counts, scores and dates are no new cause.
        weekly = job(4, [("", "check server-accuracy", "gsm8k: off 0.9100 -> on 0.4123 (reference of 2026-12-13); 37 lost")],
                     name="weekly (glm53)", repo="sgl-project/sgl-amd-mono")
        nightly = job(5, [("", "check server-accuracy", "gsm8k: off 0.9200 -> on 0.4000 (reference of 2026-12-20); 41 lost")],
                      name="nightly (glm53)", repo="sgl-project/sgl-amd-mono")
        self.assertEqual(incident_keys(weekly)[0][0], incident_keys(nightly)[0][0])
        self.assertEqual(unsigned(incident_keys(weekly)[0][0]), incident_keys(weekly)[0][0])  # no job-level split
        fp4, fp8 = (job(j, [("", "check kernel-tests", f"{q} GEMM: no results")], name="nightly (glm53)", repo="sgl-project/sgl-amd-mono")
                    for j, q in ((8, "fp4"), (9, "fp8")))
        self.assertNotEqual(incident_keys(fp4)[0][0], incident_keys(fp8)[0][0])  # a number in a word is no count
        # Read again, a job whose checks failed keeps how it ended (read_log()).
        import ledger
        got = {**job(6, [], repo="sgl-project/sgl-amd-mono"), "ended": {"kind": "step-failed", "steps": ["Run on the CI node"]}}
        ledger.read_log(got, "[mono-ci-job] start on n job=1 model=glm53 checks=server-startup image=x\n"
                             "[mono-ci 07:11:46] check server-startup: fail: TypeError: x\n##[error]Process completed with exit code 1.")
        self.assertEqual((got["failures"][0]["name"], got["error"]["excerpt"]), ("check server-startup", "Process completed with exit code 1."))
        # Like a failed step, a check that failed another way is another cause.
        other = [("", "check server-startup", "TP1: the server did not start: KeyError: 'w'")]
        incs = build_incidents([job(1, check, name="nightly (glm53)", repo="sgl-project/sgl-amd-mono"),
                                job(2, other, name="nightly (glm53)", repo="sgl-project/sgl-amd-mono", run=2)])
        self.assertEqual(len(group_problems(incs)), 2)
        # A check that needed the server joins the check that says why it did not start, in its job.
        both = check + [("", "check server-accuracy", "gsm8k: monokernels on: server did not start")]
        incs = build_incidents([job(1, both, name="nightly (qwen38_flash_next)", repo="sgl-project/sgl-amd-mono"),
                                job(2, check, name="nightly (glm53)", repo="sgl-project/sgl-amd-mono")])
        self.assertEqual(sorted(len(p["incidents"]) for p in group_problems(incs).values()), [1, 2])
        self.assertEqual(signature("gsm8k: monokernels on: server did not start · gpqa: monokernels on: server did not start"), "")
        # It joins the error that failed in each of its jobs, though the job failed other ways on other days.
        regressed = [("", "check server-accuracy", "gsm8k: off 0.91 -> on 0.41; 37 lost: significant")]
        incs = build_incidents([job(j, f, name="nightly (q)", repo="sgl-project/sgl-amd-mono", run=j)
                                for j, f in ((1, regressed), (2, both), (3, both))])
        self.assertEqual(sorted(len(p["incidents"]) for p in group_problems(incs).values()), [1, 2])

    def test_two_failed_checks_of_one_job_take_no_report_id_by_their_job_alone(self):
        import ledger
        from types import SimpleNamespace as NS
        checks = [("", "check server-startup", "TypeError: a"), ("", "check image-baked-mono-server-startup", "TypeError: b")]
        rec = job(1, checks, name="nightly (deepseek_v41)", repo="sgl-project/sgl-amd-mono")
        rec["failures"][1]["context"] = "image-baked-mono-server-startup"
        state = {"incidents": build_incidents([rec])}
        state["problems"] = group_problems(state["incidents"])
        self.assertEqual(len(state["problems"]), 2)
        ledger.link_report(state, [NS(id="R722", jobs=[{"job_id": 1}], tests=[], suspect=None, fix_pr=None)])
        self.assertEqual([p.get("report_ids") for p in state["problems"].values()], [[], []])
        # Job-level problems of different jobs that the report put together keep its ID.
        lost = [job(j, [], name=f"test (m{j})", repo="sgl-project/sgl-amd-mono", run=j,
                    error={"kind": "runner-lost", "steps": [], "excerpt": "", "infra": None}) for j in (7, 8)]
        state = {"incidents": build_incidents(lost)}
        state["problems"] = group_problems(state["incidents"])
        ledger.link_report(state, [NS(id="R650", jobs=[{"job_id": 7}, {"job_id": 8}], tests=[], suspect=None, fix_pr=None)])
        self.assertEqual([p.get("report_ids") for p in state["problems"].values()], [["R650"], ["R650"]])
        # Two checks that met in a job the report problem does not have are each its own there.
        recs = [job(1, checks, name="nightly (deepseek_v41)", repo="sgl-project/sgl-amd-mono"),
                job(2, checks[:1], name="nightly (deepseek_v41)", repo="sgl-project/sgl-amd-mono", run=2),
                job(3, checks[1:], name="nightly (deepseek_v41)", repo="sgl-project/sgl-amd-mono", run=3)]
        state = {"incidents": build_incidents(recs)}
        state["problems"] = group_problems(state["incidents"])
        ledger.link_report(state, [NS(id="R723", jobs=[{"job_id": 2}, {"job_id": 3}], tests=[], suspect=None, fix_pr=None)])
        self.assertEqual([p.get("report_ids") for p in state["problems"].values()], [["R723"], ["R723"]])

    def test_a_failure_that_says_nothing_joins_its_files_error_only_where_that_error_failed_too(self):
        # R694 and R696: a bit-exact mismatch on every ROCm, and an FP8 error on one of them.
        fp8 = "NotImplementedError: \"index_cpu\" not implemented for 'Float8_e4m3fn'"
        rocm720 = [("test/k.py", "test_bitwise[a]", "AssertionError: assert False"), ("test/k.py", "test_rows", fp8)]
        rocm10 = [("test/k.py", "test_bitwise[a]", "AssertionError: assert False")]
        incs = build_incidents([job(1, rocm720), job(2, rocm10, name="base-b-test-1-gpu-small-amd (rocm10, linux-mi35x-1gpu, 3)")])
        self.assertEqual(sorted(len(p["incidents"]) for p in group_problems(incs).values()), [1, 1])
        incs = build_incidents([job(1, rocm720)])  # only where the FP8 error failed too: one cause
        self.assertEqual(len(group_problems(incs)), 1)

    def test_an_error_joins_where_it_failed_not_where_its_test_failed_otherwise(self):
        # sgl-amd-mono#266's test_qwen35_a17b_fp8_server.py: both tests ran out of retries in one job;
        # one of them said "the server kept running" in another.
        kept = "AssertionError: unexpectedly None : the server kept running"
        retry = "Exception: retry() exceed maximum number of retries."
        incs = build_incidents([job(1, [("test/q.py", "test_a", retry), ("test/q.py", "test_b", retry)]),
                                job(2, [("test/q.py", "test_a", kept)], run=2)])
        self.assertEqual(sorted(len(p["incidents"]) for p in group_problems(incs).values()), [1, 1])

    def test_a_split_leaves_the_id_with_the_part_still_failing(self):
        # R10183: a specific error once, Dec 3, and a test that says nothing, failing till Dec 16.
        once = [("test/h.py", "TestNoSync.test_a", "AssertionError: AssertionError not raised"), ("test/h.py", "TestSync.test_b", "")]
        old = group_problems(build_incidents([job(1, once, when="2026-12-03T10:00:00Z")]))
        (pid,) = old
        incs = build_incidents([job(1, once, when="2026-12-03T10:00:00Z"),
                                job(2, [("test/h.py", "TestSync.test_b", "")], when="2026-12-16T10:00:00Z", run=2)])
        new = group_problems(incs, old)
        self.assertEqual(len(new), 2)
        self.assertEqual(new[pid]["incidents"], ["sgl-project/sglang::test/h.py::TestSync.test_b"])
        # Still failing beats bigger: two tests of one error that stopped, one that says nothing that did not.
        twice = [("test/h.py", "test_a", "KeyError: 'k'"), ("test/h.py", "test_b", "KeyError: 'k'"), ("test/h.py", "test_c", "")]
        old = group_problems(build_incidents([job(1, twice, when="2026-12-03T10:00:00Z")]))
        (pid,) = old
        new = group_problems(build_incidents([job(1, twice, when="2026-12-03T10:00:00Z"),
                                              job(2, [("test/h.py", "test_c", "")], when="2026-12-14T10:00:00Z", run=2)]), old)
        self.assertEqual(new[pid]["incidents"], ["sgl-project/sglang::test/h.py::test_c"])

    def test_a_problem_keeps_its_id(self):
        incs = build_incidents([job(1, [("test/a.py", "test_x", "")])])
        first = group_problems(incs)
        incs = build_incidents([job(1, [("test/a.py", "test_x", "")]), job(2, [("test/a.py", "test_y", "")])])
        self.assertEqual(set(group_problems(incs, first)), set(first))

    def test_a_split_keeps_every_incident(self):
        incs = build_incidents([job(1, [("test/a.py", "test_x", MISSING_ATTR), ("test/b.py", "test_y", MISSING_ATTR)])])
        first = group_problems(incs)
        (pid, p), = first.items()
        p["fix_pr"] = {"number": 9, "source": "code"}
        incs = build_incidents([job(2, [("test/a.py", "test_x", "ImportError: no 'x'"),
                                        ("test/b.py", "test_y", "KeyError: 'y'"), ("test/b.py", "test_z", "")])])
        second = group_problems(incs, first)
        self.assertEqual(sorted(k for q in second.values() for k in q["incidents"]), sorted(incs))
        self.assertEqual(len(second), 2)
        self.assertIn(pid, second)
        self.assertEqual(second[pid]["fix_pr"]["number"], 9)

    def test_a_merge_keeps_the_older_id_and_both_links(self):
        incs = build_incidents([job(1, [("test/a.py", "test_x", "")], when="2026-12-10T00:00:00Z"),
                                job(2, [("test/b.py", "test_y", "")], when="2026-12-12T00:00:00Z")])
        first = group_problems(incs)
        older = next(pid for pid, p in first.items() if "test/a.py" in p["incidents"][0])
        newer = next(pid for pid in first if pid != older)
        first[newer]["fix_pr"] = {"number": 7, "source": "code"}
        incs = build_incidents([job(1, [("test/a.py", "test_x", MISSING_ATTR)], when="2026-12-10T00:00:00Z"),
                                job(2, [("test/b.py", "test_y", MISSING_ATTR)], when="2026-12-12T00:00:00Z")])
        merged = group_problems(incs, first)
        self.assertEqual(list(merged), [older])
        self.assertEqual(merged[older]["merged_ids"], [newer])
        self.assertEqual(merged[older]["fix_pr"]["number"], 7)

    def test_a_pr_tests_failures_stay_that_prs(self):
        incs = build_incidents([job(1, [("test/a.py", "test_x", MISSING_ATTR)]),
                                job(2, [("test/a.py", "test_x", MISSING_ATTR)], pr=266),
                                job(3, [("test/a.py", "test_y", MISSING_ATTR)], pr=267)])
        problems = group_problems(incs)
        self.assertEqual(sorted((p["pr"], len(p["incidents"])) for p in problems.values()), [(0, 1), (266, 1), (267, 1)])

    def test_a_job_recorded_before_the_pr_was_kept_is_its_runs(self):
        old = job(1, [("test/a.py", "test_x", "")], run=11)
        del old["pr"]
        old["workflow"] = "sgl-project/sgl-amd-mono/pr-test-amd.yml"
        (key, facts), = incident_keys(old)
        self.assertEqual((key.endswith(" #pr-11"), facts["pr"]), (True, -11))

    def test_a_split_looks_up_both_parts_again(self):
        incs = build_incidents([job(1, [("test/a.py", "test_x", MISSING_ATTR), ("test/b.py", "test_y", MISSING_ATTR)])])
        first = group_problems(incs)
        for p in first.values():
            p["fix_checked"] = "2026-12-14T11:00:00Z"
        incs = build_incidents([job(2, [("test/a.py", "test_x", "ImportError: no 'x'"), ("test/b.py", "test_y", "KeyError: 'y'")])])
        self.assertEqual([p["fix_checked"] for p in group_problems(incs, first).values()], [None, None])

    def test_a_wrapped_subprocess_error_joins_nothing(self):
        self.assertEqual(signature("subprocess.CalledProcessError: Command '['bash', '-c', 'x']' returned non-zero exit status 1."), "")
        self.assertEqual(signature("Fatal Python error: Segmentation fault"), "")
        self.assertEqual(signature("Exception: retry() exceed maximum number of retries."), "")
        self.assertEqual(signature("Exception: Server process exited with code -9. Check server logs for errors."), "")
        for died in ("RuntimeError: Server process exited with code -9", "RuntimeError: Server process exited with code 1",
                     "Exception: Server unexpectedly exited (return_code=-9). Check server logs for errors.",
                     "RuntimeError: Server exited early (code -9).", "RuntimeError: Server at http://127.0.0.1:30000 exited with code -9",
                     "RuntimeError: Scheduler worker exited (pid=26764); restart the server. Possible SIGKILL from a host/cgroup OOM",
                     "RuntimeError: Disaggregation router exited; restart the server.",
                     "Exception: Scheduler worker exited; restart the server."):
            self.assertEqual(signature(died), "", died)
        self.assertNotEqual(signature("RuntimeError: Server config has no model path"), "")

    def test_two_servers_that_died_are_not_one_problem(self):
        died = "RuntimeError: Scheduler worker exited (pid=31773); restart the server. Possible SIGKILL from a host/cgroup OOM"
        incs = build_incidents([job(1, [("test/server/test_server_2_gpu.py", "test_gen[wan2_1_i2v]", died)]),
                                job(2, [("test/server/test_server_1_gpu.py", "test_gen[wan2_2_animate]", died)])])
        self.assertEqual(len(group_problems(incs)), 2)

    def test_a_job_with_no_test_is_a_job_level_incident(self):
        rec = job(5, error={"kind": "runner-lost", "steps": [], "excerpt": "", "infra": None})
        (key, facts), = incident_keys(rec)
        self.assertEqual(key, "sgl-project/sglang::job:base-b-test-1-gpu-small-amd (rocm10)::runner-lost")
        self.assertEqual(facts["job_level"], "runner-lost")

    def test_an_aggregator_job_has_no_incidents_of_its_own(self):
        rec = job(6, [("test/unit/test_a.py", "test_x", "")], name="report")
        rec["aggregator"] = True
        self.assertEqual(incident_keys(rec), [])

    def test_the_mono_pr_tests_gate_is_no_failure_of_its_own(self):
        gate = job(7, error={"kind": "step-failed", "steps": ["Check the labels"], "excerpt": "", "infra": None},
                   name="gate", repo="sgl-project/sgl-amd-mono")
        gate["workflow"] = "sgl-project/sgl-amd-mono/pr-test-amd.yml"  # recorded before it counted as one
        self.assertEqual(incident_keys(gate), [])

    def test_job_base_keeps_the_model_and_stage(self):
        self.assertEqual(job_base("nightly (common)"), "nightly (common)")
        self.assertEqual(job_base("test-miles-mi30x (nightly-stage-c-8-gpu-mi350, linux-mi300-8gpu-sglang)"),
                         "test-miles-mi30x (nightly-stage-c-8-gpu-mi350)")

    def test_signature_drops_values(self):
        self.assertEqual(signature("RuntimeError: got 3.5 of 4096 at 0x7f00 in /opt/a/b.py line 12"),
                         "RuntimeError: got _ of _ at _ in _b.py _")
        self.assertEqual(signature("AssertionError: assert False"), "")
        self.assertNotEqual(signature("ModuleNotFoundError: No module named 'aiter'"),
                            signature("ModuleNotFoundError: No module named 'triton_kernels'"))


class TestCollect(unittest.TestCase):
    def test_an_unreadable_log_leaves_the_job_for_the_next_tick(self):
        failed = {"id": 9, "status": "completed", "conclusion": "failure", "name": "base-b (rocm10)",
                  "runner_name": "r1", "steps": [{"conclusion": "failure", "name": "Run"}],
                  "completed_at": f"{datetime.now(timezone.utc):%Y-%m-%dT%H:%M:%SZ}", "html_url": ""}
        with mock.patch("ledger.download_job_logs", return_value="[Failed to fetch logs: HTTP 404]"):
            self.assertIsNone(record_job("t", "pr-test-amd.yml", {"id": 1}, failed))  # not uploaded yet

    def test_a_job_knows_the_pr_it_tested(self):
        failed = {"id": 9, "status": "completed", "conclusion": "failure", "name": "test (glm53)",
                  "runner_name": "r1", "steps": [{"conclusion": "failure", "name": "Run"}],
                  "completed_at": "2026-12-14T10:00:00Z", "html_url": ""}
        mono = "2026-12-14T10:00:00Z   CI_PR: 266\n" + TS_LOG
        with mock.patch("ledger.download_job_logs", return_value=mono):
            self.assertEqual(record_job("t", "sgl-project/sgl-amd-mono/pr-test-amd.yml", {"id": 1}, failed)["pr"], 266)
        with mock.patch("ledger.download_job_logs", return_value=TS_LOG):
            pr_run = {"id": 1, "event": "pull_request", "pull_requests": [{"number": 57}]}
            self.assertEqual(record_job("t", "pr-test-amd.yml", pr_run, failed)["pr"], 57)
            # GitHub lists PRs on scheduled runs of main too; those test main.
            self.assertEqual(record_job("t", "pr-test-amd.yml", {**pr_run, "event": "schedule"}, failed)["pr"], 0)
            self.assertEqual(record_job("t", "pr-test-amd.yml", {**pr_run, "pull_requests": []}, failed)["pr"], -1)
            mono = "sgl-project/sgl-amd-mono/pr-test-amd.yml"
            for event in ("pull_request_target", "workflow_dispatch"):  # labelled or dispatched by hand
                run = {"id": 7, "event": event, "pull_requests": [], "display_title": "PR Test (AMD) #266"}
                self.assertEqual(record_job("t", mono, run, failed)["pr"], 266)
            self.assertEqual(record_job("t", mono, {**run, "display_title": "x"}, failed)["pr"], -7)

    def test_one_unreadable_run_does_not_lose_the_others(self):
        good = {"id": 9, "status": "completed", "conclusion": "failure", "name": "base-b (rocm10)",
                "runner_name": "r1", "steps": [{"conclusion": "failure", "name": "Run"}],
                "completed_at": "2026-12-14T10:00:00Z", "html_url": ""}
        runs = [{"id": 1, "updated_at": "2026-12-14T11:00:00Z"}, {"id": 2, "updated_at": "2026-12-14T11:00:00Z"}]

        def jobs(token, repo, run_id):
            if run_id == 1:
                raise requests.HTTPError("404")
            return [good]
        with tempfile.TemporaryDirectory() as d, \
                mock.patch("ledger.list_runs", return_value=runs), mock.patch("ledger.run_jobs", side_effect=jobs), \
                mock.patch("ledger.download_job_logs", return_value=TS_LOG):
            store = LocalStore(d)
            added = collect("t", store, datetime(2026, 12, 14, tzinfo=timezone.utc),
                            datetime(2026, 12, 14, 23, tzinfo=timezone.utc), ["pr-test-amd.yml"])
            self.assertEqual(added, 1)
            self.assertIn("9", store.get("jobs/2026-12-14.json")[0])


TS_LOG = "2026-12-14T10:00:00Z FAILED test/unit/test_a.py::test_x\n2026-12-14T10:00:00Z ===== 1 failed in 1.0s ====="


class TestReread(unittest.TestCase):
    NOW = datetime(2026, 12, 14, 12, tzinfo=timezone.utc)

    def store(self, d, recs):
        import ledger
        st = ledger.LocalStore(d)
        st.put("jobs/2026-12-14.json", {str(r["job_id"]): r for r in recs}, None, "")
        return st

    def logs(self, by_job, meta=None):
        """GitHub as ``requests.get`` gives it: a job's log, (status, text) by job ID, and the job
        itself (*meta*, a failed job with no failed step unless given)."""
        def get(url, headers=None, timeout=None, **kw):
            jid = int(url.split("/jobs/")[1].split("/")[0])
            if not url.endswith("/logs"):
                job_json = (meta or {}).get(jid, {"conclusion": "failure", "steps": []})
                return mock.Mock(status_code=200, headers={}, json=lambda: job_json, raise_for_status=lambda: None)
            status, text = by_job[jid]
            return mock.Mock(status_code=status, text=text, headers={"X-RateLimit-Remaining": "0"} if status == 403 else {})
        return mock.patch("ledger.requests.get", side_effect=get)

    def test_records_of_an_older_parser_are_read_again_once(self):
        import ledger
        old = {**job(1, [("test/registered/a/test_a.py", "test_list_lengths", "")]), "runner": "r1", "repo": "sgl-project/sglang",
               "log": "gone"}  # recorded without its log, which GitHub serves again
        gone = {**job(2, [("test/registered/b/test_b.py", "test_b", "KeyError: 'b'")]), "runner": "r1", "repo": "sgl-project/sglang"}
        current = {**job(3, []), "runner": "r1", "repo": "sgl-project/sglang", "parser": ledger.PARSER_VERSION}
        legacy = {**job(4, [("test/registered/d/test_d.py", "test_d", "KeyError: 'd'")]), "runner": "r1", "repo": "sgl-project/sglang",
                  "commit": "c" * 40}
        del legacy["pr"]  # recorded before the ledger kept the PR
        with tempfile.TemporaryDirectory() as d:
            st = self.store(d, [old, gone, current, legacy])
            with self.logs({1: (200, TS_LOG), 2: (404, ""), 4: (200, TS_LOG)}) as get:
                self.assertEqual(ledger.reread("t", st, self.NOW), 3)
                self.assertEqual(ledger.reread("t", st, self.NOW), 0)
            self.assertEqual(len([c for c in get.call_args_list if c.args[0].endswith("/logs")]), 3)  # each stale one once
            data, _ = st.get("jobs/2026-12-14.json")
        self.assertEqual(data["1"]["failures"], ledger.parse_job_log(TS_LOG).to_dict()["failures"])
        self.assertIn("reread_at", data["1"])  # its failures changed: its notes are asked again
        self.assertNotIn("log", data["1"])  # read: no longer gone
        self.assertEqual(data["2"]["failures"], gone["failures"])  # its log is gone: what it had stays
        self.assertNotIn("pr", data["4"])  # still a job of its run's unknown PR, if it was one
        self.assertEqual(data["4"]["commit"], "c" * 40)  # a log that states no commit keeps the known one
        self.assertEqual({r.get("parser") for r in data.values()}, {ledger.PARSER_VERSION})

    def test_a_job_level_record_read_again_unchanged_is_not_marked(self):
        import ledger
        rec = {**job(7, []), "runner": "r1", "repo": "sgl-project/sglang",
               "error": {"kind": "step-failed", "steps": ["Run tests"], "excerpt": "Process completed with exit code 1.", "infra": None}}
        with tempfile.TemporaryDirectory() as d:
            st = self.store(d, [rec])
            with self.logs({7: (200, "waiting\n##[error]Process completed with exit code 1.")}):
                ledger.reread("t", st, self.NOW)
            self.assertNotIn("reread_at", st.get("jobs/2026-12-14.json")[0]["7"])

    def test_how_a_job_ended_survives_a_re_read(self):
        import ledger
        rec = {**job(5, [("test/registered/a/test_a.py", "test_x", "")]), "runner": "r1", "repo": "sgl-project/sglang",
               "conclusion": "timed_out"}
        api_job = {"conclusion": "timed_out", "steps": [{"name": "Run tests", "conclusion": "failure"}], "runner_name": "r1"}
        with tempfile.TemporaryDirectory() as d:
            st = self.store(d, [rec, {**job(6, []), "runner": "r1", "repo": "sgl-project/sglang",
                                      "error": {"kind": "runner-lost", "steps": []}}])
            with self.logs({5: (200, "nothing named\n##[error]The job running on runner r1 has exceeded the maximum execution time of 60 minutes.")},
                           {5: api_job}) as get:
                ledger.reread("t", st, self.NOW)
            self.assertNotIn(6, [int(c.args[0].split("/jobs/")[1].split("/")[0]) for c in get.call_args_list])  # it lost its runner
            data, _ = st.get("jobs/2026-12-14.json")
        self.assertEqual(data["5"]["error"]["kind"], "timed-out")
        self.assertEqual(data["6"]["parser"], ledger.PARSER_VERSION)

    def test_a_log_not_readable_now_is_tried_later_and_a_rate_limit_or_the_budget_stops(self):
        import ledger
        recs = [{**job(i, []), "runner": "r1", "repo": "sgl-project/sglang"} for i in (1, 2)]
        with tempfile.TemporaryDirectory() as d:
            st = self.store(d, recs)
            with self.logs({1: (502, ""), 2: (200, "  ")}):
                ledger.reread("t", st, self.NOW)
            data, _ = st.get("jobs/2026-12-14.json")
            self.assertEqual({ledger._tries(r) for r in data.values()}, {1})  # an empty log counts as not read
            self.assertNotIn("parser", data["1"])
            for _ in range(2):
                with self.logs({1: (502, ""), 2: (502, "")}):
                    ledger.reread("t", st, self.NOW)
            data, _ = st.get("jobs/2026-12-14.json")
            self.assertEqual(data["1"]["parser"], ledger.PARSER_VERSION)  # after REREAD_TRIES, what it had stays
            st = self.store(d, recs)
            with self.logs({1: (403, ""), 2: (200, TS_LOG)}) as get:
                ledger.reread("t", st, self.NOW)
            self.assertEqual(get.call_count, 1)  # rate-limited: the rest waits for the next tick
            with self.logs({1: (200, TS_LOG), 2: (200, TS_LOG)}) as get:
                self.assertEqual(ledger.reread("t", st, self.NOW, budget=0), 0)
            get.assert_not_called()


class TestRereadKeepsWhatItHad(TestReread):
    def test_a_parse_that_fails_keeps_the_record_and_a_plain_403_is_one_job(self):
        import ledger
        recs = [{**job(i, [("test/registered/a/test_a.py", "test_x", "KeyError: 'x'")]), "runner": "r1", "repo": "sgl-project/sglang",
                 "error": {"kind": "step-failed", "steps": []}} for i in (1, 2)]
        with tempfile.TemporaryDirectory() as d:
            st = self.store(d, recs)
            with self.logs({1: (200, TS_LOG), 2: (200, TS_LOG)}), mock.patch("ledger.parse_job_log", side_effect=ValueError("bad")):
                ledger.reread("t", st, self.NOW)
            data, _ = st.get("jobs/2026-12-14.json")
            self.assertEqual(data["1"]["failures"], recs[0]["failures"])
            self.assertNotIn("parser", data["1"])
            self.assertEqual(ledger._tries(data["1"]), 1)

            def forbidden(url, headers=None, timeout=None, **kw):  # one job's 403, with requests left
                return mock.Mock(status_code=403 if "/1/" in url else 200, text=TS_LOG, headers={"X-RateLimit-Remaining": "4000"})
            with mock.patch("ledger.requests.get", side_effect=forbidden):
                ledger.reread("t", st, self.NOW)
            data, _ = st.get("jobs/2026-12-14.json")
            self.assertEqual(data["2"]["parser"], ledger.PARSER_VERSION)  # the other job went on

    def test_a_day_file_another_writer_moved_is_merged(self):
        import ledger
        with tempfile.TemporaryDirectory() as d:
            st = ledger.LocalStore(d)
            st.put("jobs/2026-12-14.json", {"1": {"job_id": 1, "parser": 2}}, None, "")
            conflict = requests.HTTPError(response=mock.Mock(status_code=409))
            with mock.patch.object(st, "put", side_effect=[conflict, ""]) as put:
                held = ledger._put_merged(st, "jobs/2026-12-14.json", [{"2": {"job_id": 2}}, "old"], "m")
            self.assertEqual(set(held[0]), {"1", "2"})
            self.assertEqual(put.call_count, 2)

class TestValidateLive(unittest.TestCase):
    """validate_live.py's ledgersummary: its copy of the ledger holds what the live run reads."""

    def test_validate_live_copies_the_days_the_live_run_reads(self):
        import importlib
        import ledger
        import ledger_render as lr
        saved = requests.Session.request
        try:
            validate_live = importlib.import_module("validate_live")  # it blocks writes on import
        finally:
            requests.Session.request = saved
        asked = []

        class Source:
            def __init__(self, *a):
                pass

            def get(self, path):
                asked.append(path)
                return None, None
        import os
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"VALIDATE_LEDGER_DIR": d}), \
                mock.patch("ledger.GitHubStore", Source), mock.patch("ledger.tick"), \
                mock.patch("ledger_render.notes_step", return_value=""), \
                mock.patch("ledger_render.publish_step", return_value=("", [], "")), mock.patch("builtins.print"):
            os.environ.pop("VALIDATE_NOW", None)  # a replay copies nothing
            Path(d, "notes.json").write_text("{}", encoding="utf-8")  # kept from a first run: not read again
            validate_live.ledgersummary()
        self.assertNotIn("notes.json", asked)
        self.assertEqual(sum(p.startswith("jobs/") for p in asked), max(ledger.KEEP_DAYS, lr.JOBS_DAYS))
        self.assertEqual(sum(p.startswith("runs/") for p in asked), lr.JOBS_DAYS)


class TestStoreWrites(unittest.TestCase):
    """GitHubStore.put against the contents API: a conflict, a server error or no answer is sent
    again until the file holds what was sent, and a file another writer changed fails as a 409."""

    def put(self, answers, current, version="old"):
        import ledger
        st = ledger.GitHubStore("t", "b/r")
        current = [self.mine if c == "mine" else c for c in current]
        with mock.patch("ledger.requests.put", side_effect=answers) as put, \
                mock.patch.object(st, "_blob", side_effect=current) as blob, mock.patch("ledger.time.sleep"):
            try:
                out = st.put("runs/2026-12-16.json", {"a": 1}, version, "m")
            except requests.HTTPError as e:
                out = e.response.status_code
            return out, put.call_count, blob.call_count

    mine = "a31f33945ca04cd63bcd4b189ac5e029fa3543f4"  # git hash-object of '{\n "a": 1\n}'

    @staticmethod
    def answer(status, sha="new"):
        resp = mock.Mock(status_code=status, json=lambda: {"content": {"sha": sha}})
        resp.raise_for_status = mock.Mock(side_effect=None if status < 400 else
                                          requests.HTTPError(str(status), response=mock.Mock(status_code=status)))
        return resp

    def test_a_server_error_that_made_the_write_is_not_sent_again(self):
        self.assertEqual(self.put([self.answer(500)], ["mine"]), (self.mine, 1, 1))

    def test_a_server_error_or_no_answer_that_wrote_nothing_is_sent_again(self):
        self.assertEqual(self.put([self.answer(502), self.answer(201)], ["old"])[:2], ("new", 2))
        self.assertEqual(self.put([requests.Timeout("read"), self.answer(201)], ["old"])[:2], ("new", 2))

    def test_a_write_sent_again_that_meets_its_own_is_done(self):
        self.assertEqual(self.put([self.answer(500), self.answer(409)], ["old", "mine"])[:2], (self.mine, 2))
        # A new file: sent again with no sha, GitHub answers 422.
        self.assertEqual(self.put([self.answer(502), self.answer(422)], [None, "mine"], version=None)[:2], (self.mine, 2))

    def test_a_file_another_writer_changed_fails_as_a_conflict(self):
        for first in (409, 500):  # after a server error too, so the callers that merge read it again
            self.assertEqual(self.put([self.answer(first)] * 4, ["theirs"] * 4)[:2], (409, 1))
        # Seen once, it is not forgotten when a later read fails.
        self.assertEqual(self.put([self.answer(500), self.answer(500)], ["old", "theirs"])[:2], (409, 2))

    def test_a_blob_that_could_not_be_read_is_not_the_write_done(self):
        # Unchanged content (its blob is the one named): an unread blob must not pass for it.
        out = self.put([self.answer(409)] * 4, [requests.ConnectionError("x")] * 4, version=self.mine)
        self.assertEqual(out[:2], (409, 4))

    def test_a_conflict_the_branch_moved_is_sent_again(self):
        self.assertEqual(self.put([self.answer(409), self.answer(200)], ["old"])[:2], ("new", 2))
        # The file's blob could not be read: as if unchanged.
        self.assertEqual(self.put([self.answer(409), self.answer(200)], [requests.ConnectionError("x")])[:2], ("new", 2))

    def test_a_write_github_keeps_refusing_gives_up_within_its_time(self):
        with mock.patch("ledger.PUT_SECS", 10):  # the 5 s wait fits, the 15 s one does not
            self.assertEqual(self.put([self.answer(500)] * 4, ["old"] * 4)[:2], (500, 2))

    def test_the_blob_is_read_once_from_the_branch(self):
        import ledger
        st = ledger.GitHubStore("t", "b/r")
        with mock.patch("ledger.requests.get", side_effect=[mock.Mock(status_code=404),
                                                            mock.Mock(status_code=200, json=lambda: {"sha": "abc"})]) as get:
            self.assertIsNone(st._blob("runs/x.json"))
            self.assertEqual(st._blob("runs/x.json"), "abc")
        self.assertEqual(get.call_args.kwargs["params"], {"ref": "ledger"})

    def test_server_errors_give_up_after_the_retries_and_other_errors_at_once(self):
        self.assertEqual(self.put([self.answer(500)] * 4, ["old"] * 4)[:2], (500, 4))
        self.assertEqual(self.put([self.answer(403)], []), (403, 1, 0))
        self.assertEqual(self.put([self.answer(422)], []), (422, 1, 0))  # a file that must exist


class TestPrTestsANewerPushCancelled(unittest.TestCase):
    """sgl-amd-mono#266 on 12-17: eight PR-test jobs cancelled by the next push, one problem each."""
    PUSHED = "Canceling since a higher priority waiting request for pr-test-amd-266 exists"

    def test_a_runs_cancels_are_told_by_its_jobs_annotations(self):
        import ledger
        jobs = [{"id": 1, "conclusion": "cancelled", "runner_name": "", "status": "completed"},
                {"id": 2, "conclusion": "cancelled", "runner_name": None, "status": "completed"},
                {"id": 3, "conclusion": "failure", "runner_name": "r2", "status": "completed"}]  # queued; waiting on other jobs; failed
        said = {1: [{"annotation_level": "failure", "message": self.PUSHED}]}
        for notes, want in (({1: [{"annotation_level": "failure", "message": self.PUSHED}]}, {1: True, 2: True}),
                            # The PR was closed (sgl-amd-mono's cancel-pr-runs-on-close.yml).
                            ({1: [{"annotation_level": "failure", "message": "The run was canceled by @github-actions[bot]."}]}, {1: True, 2: True}),
                            ({1: [{"annotation_level": "failure", "message": "The run was canceled by @jhinpan."}]}, {1: False, 2: False}),
                            ({1: [{"annotation_level": "failure", "message": "The job running on runner r1 has exceeded the maximum "
                                                                             "execution time of 360 minutes."}]}, {1: False, 2: False})):
            with mock.patch("ledger._annotations", side_effect=lambda t, repo, jid, until: notes.get(jid, [])) as asked:
                self.assertEqual(ledger.superseded("t", "sgl-project/sgl-amd-mono", jobs, 0), want)
            self.assertEqual(asked.call_count, 1)  # a job that waited on others has none
        # A job that timed out keeps its own reason in a run a push cancelled.
        jobs.append({"id": 4, "conclusion": "cancelled", "runner_name": "r3", "status": "completed"})
        said[4] = [{"annotation_level": "failure", "message": "The job running on runner r3 has exceeded the maximum execution time of 360 minutes."}]
        with mock.patch("ledger._annotations", side_effect=lambda t, repo, jid, until: said.get(jid, [])):
            self.assertEqual(ledger.superseded("t", "sgl-project/sgl-amd-mono", jobs, 0), {1: True, 2: True, 4: False})
        # Another attempt goes with its own jobs; one whose jobs have not all ended is not told yet.
        again = [{"id": 5, "conclusion": "cancelled", "runner_name": None, "status": "completed", "run_attempt": 2},
                 {"id": 6, "conclusion": None, "runner_name": "r4", "status": "in_progress", "run_attempt": 2}]
        with mock.patch("ledger._annotations", side_effect=lambda t, repo, jid, until: said.get(jid, [])):
            got = ledger.superseded("t", "sgl-project/sgl-amd-mono", jobs + again, 0)
        self.assertEqual((got[2], got[5]), (True, None))
        # Annotations not read, or a job that started with none, leave that job unknown, not the others.
        with mock.patch("ledger._annotations", return_value=None):
            self.assertEqual(ledger.superseded("t", "sgl-project/sgl-amd-mono", jobs, 0), {1: None, 2: None, 4: None})
        quiet = jobs + [{"id": 7, "conclusion": "cancelled", "runner_name": "r5", "status": "completed"}]
        with mock.patch("ledger._annotations", side_effect=lambda t, repo, jid, until: said.get(jid, [])):
            got = ledger.superseded("t", "sgl-project/sgl-amd-mono", quiet, 0)
        self.assertEqual((got[1], got[2], got[7]), (True, True, None))

    def record(self, pushed, *, failures=False, workflow="sgl-project/sgl-amd-mono/pr-test-amd.yml", pr=266, hours=1,
               steps=(("Run on the CI node", "cancelled"),)):
        import ledger
        from datetime import timedelta
        log = "FAILED test/a.py::test_x - ValueError: bad\nThe operation was canceled." if failures else "The operation was canceled."
        ended = datetime.now(timezone.utc) - timedelta(hours=hours)
        rec = {"id": 7, "name": "test (glm53_flash)", "status": "completed", "conclusion": "cancelled", "runner_name": "r1",
               "completed_at": f"{ended:%Y-%m-%dT%H:%M:%SZ}", "steps": [{"name": n, "conclusion": c} for n, c in steps]}
        run = {"id": 1, "event": "pull_request" if pr else "schedule", "pull_requests": [{"number": pr}] if pr else [], "head_sha": "abc"}
        with mock.patch("ledger.download_job_logs", return_value=log):
            return ledger.record_job("t", workflow, run, rec, True, pushed)

    def test_a_pr_test_a_newer_push_cancelled_is_no_failure(self):
        import ledger
        got = self.record(True)
        self.assertEqual((got["superseded"], ledger.incident_keys(got)), (True, []))

    def test_a_pr_test_cancelled_otherwise_or_after_a_failed_test_stays_a_failure(self):
        import ledger
        got = self.record(False)
        self.assertEqual((got["superseded"], len(ledger.incident_keys(got))), (False, 1))
        got = self.record(True, failures=True)  # its failed test is a failure whatever cancelled it
        self.assertEqual((got["superseded"], len(ledger.incident_keys(got))), (True, 1))
        cut = {**got, "failures": [{"file": "test/a.py", "name": "test_y", "error": "the job was cancelled while this test ran"}]}
        self.assertEqual(ledger.incident_keys(cut), [])  # the test the push cut short did not fail
        got = self.record(True, workflow="sgl-project/sgl-amd-mono/nightly-amd.yml", pr=0)  # main: not a PR's push
        self.assertEqual(("superseded" in got, len(ledger.incident_keys(got))), (False, 1))

    def test_annotations_that_cannot_be_read_leave_the_job_for_the_next_tick(self):
        import ledger
        self.assertIsNone(self.record(None))
        got = self.record(None, hours=ledger.LOG_GONE_HOURS + 1)  # as with a log: recorded at last, as cancelled
        self.assertEqual(("superseded" in got, len(ledger.incident_keys(got))), (False, 1))

    def test_a_step_that_failed_before_the_push_and_failures_with_no_verdict_stay(self):
        import ledger
        got = self.record(True, steps=(("Judge", "failure"), ("Cleanup", "cancelled")))
        self.assertEqual((got["superseded"], len(ledger.incident_keys(got))), (False, 1))
        got = self.record(None, failures=True)  # its own failure is recorded now, whatever cancelled it
        self.assertEqual(("superseded" in got, len(ledger.incident_keys(got))), (False, 1))

    def test_failures_counted_but_not_named_before_the_push_stay(self):
        import ledger
        got = {**self.record(True), "missing": 2}  # its harness said "2 failed" and named none
        self.assertEqual(len(ledger.incident_keys(got)), 1)

    def test_annotations_are_read_once_within_the_ticks_time(self):
        import ledger
        import time
        with mock.patch("ledger.requests.get") as get:
            self.assertIsNone(ledger._annotations("t", "r/x", 1, time.monotonic() - 1))  # its time is up
        get.assert_not_called()
        for body, want in (([{"message": "m"}], [{"message": "m"}]), ({"message": "Not Found"}, None)):
            with mock.patch("ledger.requests.get", return_value=mock.Mock(status_code=200, json=lambda: body)) as get:
                self.assertEqual(ledger._annotations("t", "r/x", 1, time.monotonic() + 60), want)
        self.assertEqual((get.call_count, get.call_args.kwargs["params"]), (1, {"per_page": 100}))

    def test_a_failed_check_before_the_push_stays(self):
        import ledger
        got = {**self.record(True), "failures": [{"file": "", "name": "check server-startup", "error": "the server did not start"}]}
        self.assertEqual(len(ledger.incident_keys(got)), 1)  # the case the parser used to miss: dropped as superseded

    def test_a_job_level_failure_before_the_push_stays(self):
        import ledger
        got = self.record(True)
        failed = {**got, "error": {**got["error"], "exception": "TypeError: unsupported operand type(s) for +: 'int' and 'str'"}}
        self.assertEqual(len(ledger.incident_keys(failed)), 1)  # a check that failed before the push cancelled the job

    def test_a_runs_cancels_are_read_once_and_only_for_a_pr_run(self):
        mono, nightly = "sgl-project/sgl-amd-mono/pr-test-amd.yml", "sgl-project/sgl-amd-mono/nightly-amd.yml"
        job = lambda i, c, runner="r1": {"id": i, "status": "completed", "conclusion": c, "name": f"test (m{i})", "runner_name": runner,
                                         "steps": [{"conclusion": c, "name": "Run"}], "completed_at": "2026-12-14T10:00:00Z", "html_url": ""}
        pr_run = {"id": 1, "updated_at": "2026-12-14T11:00:00Z", "created_at": "2026-12-14T09:00:00Z", "event": "pull_request",
                  "pull_requests": [{"number": 266}]}
        main_run = {**pr_run, "id": 2, "event": "schedule", "pull_requests": []}
        for workflow, run, asked, kept in ((mono, pr_run, 1, {"3"}), (nightly, main_run, 0, {"1", "2", "3"})):
            jobs = [job(1, "cancelled"), job(2, "cancelled", None), job(3, "failure")]
            pushed = [{"annotation_level": "failure", "message": self.PUSHED}]
            with tempfile.TemporaryDirectory() as d, mock.patch("ledger.list_runs", return_value=[run]), \
                    mock.patch("ledger.run_jobs", return_value=jobs), \
                    mock.patch("ledger.download_job_logs", side_effect=lambda t, jid, repo: TS_LOG if jid == 3 else "The operation was canceled."), \
                    mock.patch("ledger._annotations", return_value=pushed) as notes:
                store = LocalStore(d)
                collect("t", store, datetime(2026, 12, 14, tzinfo=timezone.utc), datetime(2026, 12, 14, 23, tzinfo=timezone.utc), [workflow])
                recs = store.get("jobs/2026-12-14.json")[0]
            self.assertEqual(notes.call_count, asked, workflow)
            self.assertEqual({j for j, r in recs.items() if build_incidents([r])}, kept, workflow)


class TestJobsWhoseLogIsGone(unittest.TestCase):
    def test_a_job_whose_log_is_gone_is_recorded_as_its_steps_say(self):
        import ledger
        from datetime import timedelta
        now = datetime.now(timezone.utc)
        rec = {"id": 7, "name": "nightly-mi355x-2n (kimik26-fp8-1k1k-1p1d)", "status": "completed", "conclusion": "failure",
               "runner_name": "pit2-sglang-mi355x-di-02", "completed_at": f"{now - timedelta(hours=7):%Y-%m-%dT%H:%M:%SZ}",
               "steps": [{"name": "Run benchmark", "conclusion": "failure"}]}
        wf = "nightly-amd-mi355x-disagg.yml"
        for gone in ("[Failed to fetch logs: HTTP 404]", "[Failed to fetch logs: HTTP 410]"):
            with mock.patch("ledger.download_job_logs", return_value=gone):
                got = ledger.record_job("t", wf, {"id": 1}, rec)
            self.assertEqual((got["failures"], got["error"]["kind"], got["error"]["steps"], got["log"]),
                             ([], "step-failed", ["Run benchmark"], "gone"))
        with mock.patch("ledger.download_job_logs", return_value="[Failed to fetch logs: HTTP 404]"):
            late = {**rec, "completed_at": f"{now - timedelta(hours=1):%Y-%m-%dT%H:%M:%SZ}"}
            self.assertIsNone(ledger.record_job("t", wf, {"id": 1}, late))  # not uploaded yet: read again
        with mock.patch("ledger.download_job_logs", return_value="[Failed to fetch logs: HTTP 403]"):
            self.assertIsNone(ledger.record_job("t", wf, {"id": 1}, rec))  # not gone, just not readable now


class TestJobLevelCauses(unittest.TestCase):
    def test_a_specific_last_exception_tells_two_causes_of_one_failed_step_apart(self):
        import ledger
        base = {**job(1, []), "error": {"kind": "step-failed", "steps": ["Run tests"], "excerpt": "", "infra": None}}
        crash = {**base, "job_id": 2, "error": {**base["error"], "exception": "NameError: name 'register_kernel' is not defined"}}
        generic = {**base, "job_id": 3, "error": {**base["error"], "exception": "Exception: Server process exited with code -9."}}
        (k1, _), = ledger.incident_keys(base)
        (k2, f2), = ledger.incident_keys(crash)
        (k3, _), = ledger.incident_keys(generic)
        self.assertNotEqual(k1, k2)
        self.assertEqual(k1, k3)  # a generic one keeps the key it had
        self.assertIn("register_kernel", f2["error"])
        self.assertEqual(ledger.job_signature("torch.OutOfMemoryError: HIP out of memory on GPU 1"),
                         ledger.job_signature("torch.OutOfMemoryError: HIP out of memory on GPU 2"))

    def test_a_new_cause_split_off_by_its_exception_gets_a_new_id_and_the_old_part_keeps_it(self):
        import ledger
        old = {**job(1, [], when="2026-12-03T05:00:00Z"), "error": {"kind": "step-failed", "steps": ["Run tests"], "excerpt": ""}}
        new = {**job(2, [], when="2026-12-16T13:00:00Z"), "error": {"kind": "step-failed", "steps": ["Run tests"], "excerpt": ""}}
        before = ledger.group_problems(ledger.build_incidents([old, new]))
        (pid,) = before
        before[pid]["group"] = "R728"
        new["error"]["exception"] = "NameError: name 'register_kernel' is not defined"  # read again with parser 2
        after = ledger.group_problems(ledger.build_incidents([old, new]), before)
        self.assertEqual(len(after), 2)
        kept = after[pid]
        (split,) = [p for q, p in after.items() if q != pid]
        self.assertEqual((kept["group"], kept["first_seen"]), ("R728", old["completed_at"]))
        self.assertIsNone(split["group"])
        self.assertEqual(split["was_in"], ["R728"])  # never takes R728 back from the report
        # The part with most jobs keeps the ID: the cause it was given for.
        many = [{**new, "job_id": 10 + i} for i in range(3)]
        for r in many:
            r["error"] = {**new["error"]}
        before = ledger.group_problems(ledger.build_incidents([{**old, "error": {**old["error"]}}] +
                                                              [{**r, "error": {k: v for k, v in r["error"].items() if k != "exception"}} for r in many]))
        (pid,) = before
        before[pid]["group"] = "R728"
        after = ledger.group_problems(ledger.build_incidents([old] + many), before)
        self.assertEqual(sorted(after[pid]["jobs"]), [10, 11, 12])

    def test_one_exception_raised_in_two_places_is_two_causes_and_keeps_the_old_id(self):
        import ledger
        name_error = "NameError: name 'register_kernel' is not defined"
        def crash(jid, at, day):
            err = {"kind": "step-failed", "steps": ["Run tests"], "excerpt": "", "exception": name_error}
            return {**job(jid, [], when=f"2026-12-{day}T14:00:00Z", run=jid), "error": {**err, **({"exception_at": at} if at else {})}}
        # Read before the ledger kept where it was raised: one problem for both breaks of the job.
        before = ledger.group_problems(ledger.build_incidents([crash(1, "", 16), crash(2, "", 17)]))
        (pid,) = before
        before[pid]["group"] = "R728"
        recs = [crash(1, "attention/__init__.py", 16), crash(2, "layernorm/__init__.py", 17)]
        incs = ledger.build_incidents(recs)
        self.assertEqual(sorted(k.rsplit(" @ ", 1)[1] for k in incs), ["attention/__init__.py", "layernorm/__init__.py"])
        after = ledger.group_problems(incs, before)
        self.assertEqual(len(after), 2)
        self.assertIn(pid, after)  # one part keeps the old ID, the other is new
        # The daily report's problem a crashed job is under is its, though that problem names tests elsewhere;
        # a lost runner's is not.
        state = {"incidents": incs, "problems": after}
        rp = SimpleNamespace(id="R733", jobs=[{"job_id": 2}, {"job_id": 9}], tests=[("test/perf/test_p.py", "test_server_batch")],
                             suspect=None, fix_pr=None)
        ledger.link_report(state, [rp])
        self.assertEqual([p.get("report_ids") for p in after.values() if 2 in p["jobs"]], [["R733"]])
        # The report's own problem of no test for that job comes first.
        bare = SimpleNamespace(id="R734", jobs=[{"job_id": 2}], tests=[], suspect=None, fix_pr=None)
        for p in after.values():
            p["report_ids"] = []
        ledger.link_report(state, [rp, bare])
        self.assertEqual([p.get("report_ids") for p in after.values() if 2 in p["jobs"]], [["R734"]])
        # A job that failed another way too (a failed check) is no crash of that report problem's.
        mono = {**crash(5, "layernorm/__init__.py", 17), "repo": "sgl-project/sgl-amd-mono", "name": "nightly (q)",
                "failures": [{"file": "", "name": "check server-startup", "error": "TypeError: x", "context": ""}],
                "error": {**crash(5, "layernorm/__init__.py", 17)["error"], "infra": "disk full"}}
        st2 = {"incidents": ledger.build_incidents([mono])}
        st2["problems"] = ledger.group_problems(st2["incidents"])
        ledger.link_report(st2, [SimpleNamespace(id="R760", jobs=[{"job_id": 5}], tests=[("test/x.py", "test_y")], suspect=None, fix_pr=None)])
        self.assertEqual([p.get("report_ids") for p in st2["problems"].values() if not any("check " in k for k in p["incidents"])], [[]])
        # Its other job, which failed that way only, still is.
        only = {**mono, "job_id": 6, "run_id": 6, "failures": []}
        st3 = {"incidents": ledger.build_incidents([mono, only])}
        st3["problems"] = ledger.group_problems(st3["incidents"])
        ledger.link_report(st3, [SimpleNamespace(id="R760", jobs=[{"job_id": 5}, {"job_id": 6}], tests=[("test/x.py", "test_y")],
                                                 suspect=None, fix_pr=None)])
        self.assertEqual([p.get("report_ids") for p in st3["problems"].values() if not any("check " in k for k in p["incidents"])],
                         [["R760"]])
        lost = {**job(2, [], run=2), "error": {"kind": "runner-lost", "steps": [], "excerpt": "", "infra": None}}
        st = {"incidents": ledger.build_incidents([lost])}
        st["problems"] = ledger.group_problems(st["incidents"])
        ledger.link_report(st, [rp])
        self.assertEqual([p.get("report_ids") for p in st["problems"].values()], [[]])
        # An import error is raised where each caller imports: its message names the cause, not the file.
        imp = [{**crash(j, at, 17), "error": {**crash(j, at, 17)["error"], "exception": "ImportError: cannot import name 'x' from 'y'"}}
               for j, at in ((5, "layers/a.py"), (6, "managers/b.py"))]
        self.assertEqual([" @ " in k for k in ledger.build_incidents(imp)], [False])  # one incident, its file left out
        # A HIP fault surfaces at the next sync: where is no cause.
        hip = {**crash(7, "cuda/streams.py", 17), "error": {**crash(7, "", 17)["error"], "exception_at": "cuda/streams.py",
                                                            "exception": "torch.AcceleratorError: HIP error: an illegal memory access was encountered"}}
        self.assertEqual([" @ " in k for k in ledger.build_incidents([hip])], [False])
        # A check's key keeps an " @ " of its own.
        self.assertEqual(ledger.unplaced("r::job:nightly (m)::check accuracy::x @ a/b.py"), "r::job:nightly (m)::check accuracy::x @ a/b.py")
        self.assertEqual(ledger.unplaced("r::job:a (rocm10)::step Run::KeyError: 'k' @ a/b.py #pr-5"), "r::job:a (rocm10)::step Run::KeyError: 'k' #pr-5")
        # A failure with a file takes the ID of the same message without one only for the same jobs read again.
        bare = {**crash(1, "", 16), "error": {**crash(1, "", 16)["error"], "exception": "KeyError: 'k'"}}
        first = ledger.group_problems(ledger.build_incidents([bare]))
        (old_pid,) = first
        new = [{**crash(j, "managers/x.py", 17), "error": {**crash(j, "managers/x.py", 17)["error"], "exception": "KeyError: 'k'"}} for j in (2, 3)]
        again = ledger.group_problems(ledger.build_incidents([bare] + new), first)
        self.assertEqual(again[old_pid]["jobs"], [1])  # the failure with no traceback keeps its ID
        # Nor that of the step's failure whose log showed no exception, in other jobs.
        none = {**crash(6, "", 15), "error": {k: v for k, v in crash(6, "", 15)["error"].items() if k != "exception"}}
        first = ledger.group_problems(ledger.build_incidents([none]))
        (old_pid,) = first
        self.assertEqual(ledger.group_problems(ledger.build_incidents([none, crash(7, "", 17), crash(8, "", 17)]), first)[old_pid]["jobs"], [6])
        # A message's own " @ HIP" is the message: such an exception says what happened.
        hipm = {**crash(4, "", 17), "error": {**crash(4, "", 17)["error"], "exception": "RuntimeError: launch failed @ HIP"}}
        one = {"incidents": ledger.build_incidents([hipm])}
        self.assertIsNone(ledger.job_exception_of(one, {"incidents": list(one["incidents"])}))
        # The file it was raised in is no message: one raised in a connector module still joins.
        conn = {**crash(3, "connector/__init__.py", 17), "error": {**crash(3, "", 17)["error"], "exception_at": "connector/__init__.py",
                                                                   "exception": "KeyError: 'x'"}}
        one = {"incidents": ledger.build_incidents([conn])}
        self.assertIsNotNone(ledger.job_exception_of(one, {"incidents": list(one["incidents"])}))
        for i in one["incidents"].values():  # as kept before the ledger kept the message apart
            del i["exception_msg"]
        self.assertIsNotNone(ledger.job_exception_of(one, {"incidents": list(one["incidents"])}))

    def test_a_job_level_failure_whose_exception_stops_telling_causes_apart_keeps_its_id(self):
        import ledger
        rec = {**job(1, []), "error": {"kind": "step-failed", "steps": ["Run tests"], "excerpt": "",
                                         "exception": "RuntimeError: worker died"}}
        before = ledger.group_problems(ledger.build_incidents([rec]))
        (pid,) = before
        before[pid].update(group="R801", fix_pr={"number": 5, "source": "report"})
        with mock.patch("ledger.job_signature", return_value=""):  # signature() learned it says nothing
            after = ledger.group_problems(ledger.build_incidents([rec]), before)
        self.assertEqual(list(after), [pid])
        self.assertEqual((after[pid]["group"], after[pid]["fix_pr"]["number"]), ("R801", 5))

    def test_a_job_level_failure_read_again_as_failed_checks_keeps_its_id(self):
        import ledger
        rec = {**job(1, [], name="nightly (glm53)", repo="sgl-project/sgl-amd-mono"),
               "error": {"kind": "step-failed", "steps": ["Run on the CI node"], "excerpt": "", "exception": "TypeError: x"}}
        before = ledger.group_problems(ledger.build_incidents([rec]))
        (pid,) = before
        before[pid].update(group="R801", fix_pr={"number": 5, "source": "report"})
        checks = [{"file": "", "name": "check server-startup", "error": "TP1: the server did not start: TypeError: x", "context": ""},
                  {"file": "", "name": "check server-accuracy", "error": "gsm8k: monokernels on: server did not start", "context": ""}]
        again = {**rec, "failures": checks, "error": {**rec["error"], "infra": None}}
        after = ledger.group_problems(ledger.build_incidents([again, {**again, "job_id": 2}]), before)
        self.assertEqual(list(after), [pid])
        self.assertEqual((after[pid]["group"], after[pid]["fix_pr"]["number"], after[pid]["jobs"]), ("R801", 5, [1, 2]))
        # A check of other jobs is another problem.
        after = ledger.group_problems(ledger.build_incidents([rec, {**again, "job_id": 2}]), before)
        self.assertEqual(sorted(len(p["incidents"]) for p in after.values()), [1, 2])
        self.assertEqual(after[pid]["jobs"], [1])

    def test_a_key_whose_file_changed_or_was_lost_when_read_again_keeps_its_problem(self):
        import ledger

        def crash(jid, at):
            err = {"kind": "step-failed", "steps": ["Run tests"], "excerpt": "", "exception": "KeyError: 'k'"}
            return {**job(jid, [], run=jid), "error": {**err, **({"exception_at": at} if at else {})}}
        before = ledger.group_problems(ledger.build_incidents([crash(1, "setup/a.py")]))
        (pid,) = before
        for at in ("", "srt/b.py"):
            self.assertEqual(list(ledger.group_problems(ledger.build_incidents([crash(1, at)]), before)), [pid])
        self.assertNotIn(pid, ledger.group_problems(ledger.build_incidents([crash(2, "")]), before))  # another job's is another failure

    def test_a_re_read_over_two_ticks_keeps_the_old_id(self):
        import ledger

        def crash(jid, at):
            err = {"kind": "step-failed", "steps": ["Run tests"], "excerpt": "", "exception": "KeyError: 'k'", "exception_at": at}
            return {**job(jid, [], run=jid, when=f"2026-12-1{jid}T03:00:00Z"), "error": err}
        first = ledger.group_problems(ledger.build_incidents([crash(1, "setup/a.py"), crash(2, "setup/a.py")]))
        (pid,) = first
        half = ledger.group_problems(ledger.build_incidents([crash(1, "setup/a.py"), crash(2, "srt/b.py")]), first)
        full = ledger.group_problems(ledger.build_incidents([crash(1, "srt/b.py"), crash(2, "srt/b.py")]), half)
        self.assertEqual((list(full), full[pid]["jobs"]), ([pid], [1, 2]))

    def test_a_job_level_failure_read_again_as_a_check_keeps_its_id_though_its_message_fails_with_a_file_elsewhere(self):
        import ledger

        def rec(jid, at=None):
            return {**job(jid, [], name="nightly (glm53)", repo="sgl-project/sgl-amd-mono", run=jid),
                    "error": {"kind": "step-failed", "steps": ["Run on the CI node"], "excerpt": "", "exception": "KeyError: 'x'",
                              **({"exception_at": at} if at else {})}}
        before = ledger.group_problems(ledger.build_incidents([rec(1)]))
        (pid,) = before
        check = [{"file": "", "name": "check server-startup", "error": "TP1: the server did not start: KeyError: 'x'", "context": ""}]
        after = ledger.group_problems(ledger.build_incidents([{**rec(1), "failures": check}, rec(9, "srt/x.py")]), before)
        self.assertIn(pid, after)
        self.assertEqual(after[pid]["jobs"], [1])  # job 9's failure is another one
        # Two read again as one check both pass their IDs to it: a merge, which keeps the oldest.
        two = [{**rec(j), "job_id": j, "completed_at": f"2026-12-1{j}T03:00:00Z",
                "error": {**rec(j)["error"], "exception": e}} for j, e in ((1, "KeyError: 'x'"), (2, "ValueError: y"))]
        before = ledger.group_problems(ledger.build_incidents(two))
        p1, p2 = sorted(before, key=lambda p: before[p]["first_seen"])
        after = ledger.group_problems(ledger.build_incidents([{**r, "failures": check, "error": {**r["error"], "infra": None}} for r in two]), before)
        self.assertEqual([(pid, p["merged_ids"]) for pid, p in after.items()], [(p1, [p2])])

    def test_a_job_level_failure_read_again_goes_to_the_check_that_ended_its_newest_job(self):
        import ledger
        mono = dict(name="nightly (q)", repo="sgl-project/sgl-amd-mono")
        rec = {**job(4, [], **mono), "error": {"kind": "step-failed", "steps": ["Run on the CI node"], "excerpt": "", "exception": ""}}
        before = ledger.group_problems(ledger.build_incidents([rec]))
        (pid,) = before
        startup = ("", "check server-startup", "TP1: the server did not start: TypeError: Downcast")
        dead = ("", "check server-tests", "the job ended before the check did (NODE_FAIL NodeDown)")
        recs = [job(j, [startup], **mono, run=j) for j in (1, 2, 3)] + [job(4, [startup, dead], **mono, run=4)]
        after = ledger.group_problems(ledger.build_incidents(recs), before)
        self.assertEqual(after[pid]["jobs"], [4])
        self.assertTrue(all("NODE_FAIL" in k for k in after[pid]["incidents"]))

    def test_a_new_failure_with_no_exception_does_not_take_a_cause_still_failing(self):
        import ledger
        crash = {**job(1, []), "error": {"kind": "step-failed", "steps": ["Run tests"], "excerpt": "",
                                           "exception": "NameError: name 'register_kernel' is not defined"}}
        before = ledger.group_problems(ledger.build_incidents([crash]))
        (pid,) = before
        before[pid]["group"] = "R728"
        lost = [{**crash, "job_id": 2 + i, "error": {k: v for k, v in crash["error"].items() if k != "exception"}} for i in range(2)]
        after = ledger.group_problems(ledger.build_incidents([crash] + lost), before)
        self.assertEqual((after[pid]["jobs"], after[pid]["group"]), ([1], "R728"))  # the crash keeps its ID

    def test_causes_that_stop_being_told_apart_merge_and_keep_their_links(self):
        import ledger
        recs = [{**job(i, [], when=f"2026-12-1{i}T05:00:00Z"),
                 "error": {"kind": "step-failed", "steps": ["Run tests"], "excerpt": "", "exception": f"RuntimeError: cause {i}"}}
                for i in (1, 2)]
        before = ledger.group_problems(ledger.build_incidents(recs))
        (old, new) = sorted(before, key=lambda q: before[q]["first_seen"])
        before[new]["fix_pr"] = {"number": 9, "source": "report"}
        with mock.patch("ledger.job_signature", return_value=""):
            after = ledger.group_problems(ledger.build_incidents(recs), before)
        self.assertEqual(list(after), [old])
        self.assertEqual((after[old]["merged_ids"], after[old]["fix_pr"]["number"]), ([new], 9))


class TestRunsAndFixes(unittest.TestCase):
    def test_a_window_over_the_api_cap_is_read_in_halves(self):
        since, until = datetime(2026, 12, 1, tzinfo=timezone.utc), datetime(2026, 12, 15, tzinfo=timezone.utc)
        calls = []

        def fake(token, workflow, a, b):
            calls.append((a, b))
            if b - a > (until - since) / 2:  # the whole window is over the cap, each half is not
                return [{"id": i} for i in range(1000)]
            return [{"id": i} for i in range(600)] if a == since else [{"id": i} for i in range(500, 1100)]
        with mock.patch("ledger._list_runs", side_effect=fake):
            runs = list_runs("t", "pr-test-amd.yml", since, until)
        self.assertEqual(len(calls), 3)
        self.assertEqual(len(runs), 1100)

    def _state(self, now):
        incs = build_incidents([job(1, [("test/registered/a/test_a.py", "test_x", "")], when=now),
                                job(2, [("test/registered/b/test_b.py", "test_y", "")], when=now, pr=5)])
        return {"incidents": incs, "problems": group_problems(incs)}

    def test_a_problems_fix_pr_is_looked_up_by_code(self):
        now = datetime(2026, 12, 14, 12, tzinfo=timezone.utc)
        state = self._state("2026-12-14T10:00:00Z")
        with mock.patch("autofix_select.find_fix_pr", return_value=57001) as find:
            self.assertEqual(find_fixes("t", state, now), 1)  # the PR test's problem is not looked up
        (gh, tests, since), kw = find.call_args
        self.assertEqual((gh.repo, tests, since, kw["scan_open"]),
                         ("sgl-project/sglang", [("test/registered/a/test_a.py", "test_x")], "2026-12-14T10:00:00Z", False))
        main = next(p for p in state["problems"].values() if not p["pr"])
        self.assertEqual(main["fix_pr"], {"repo": "sgl-project/sglang", "number": 57001, "source": "code"})
        with mock.patch("autofix_select.find_fix_pr", return_value=None) as find:
            self.assertEqual(find_fixes("t", state, now), 0)  # checked an hour ago: not yet again
            self.assertEqual(find_fixes("t", state, datetime(2026, 12, 14, 19, tzinfo=timezone.utc)), 1)
        self.assertIsNone(main["fix_pr"])  # the code-found fix no longer counts

    def test_the_fix_window_is_the_runs_not_the_jobs(self):
        late = job(1, [("test/registered/a/test_a.py", "test_x", "")], when="2026-12-14T22:00:00Z")
        late.update(run_created_at="2026-12-14T00:10:00Z", started_at="2026-12-14T20:00:00Z")
        incs = build_incidents([late])
        state = {"incidents": incs, "problems": group_problems(incs)}
        with mock.patch("autofix_select.find_fix_pr", return_value=None) as find:
            find_fixes("t", state, datetime(2026, 12, 14, 23, tzinfo=timezone.utc))
        (_, _, since), kw = find.call_args
        self.assertEqual((since, kw["failed_at"]), ("2026-12-14T00:10:00Z", "2026-12-14T00:10:00Z"))

    def test_a_file_level_problem_takes_only_a_fix_titled_pr(self):
        incs = build_incidents([job(1, [("test/registered/a/test_hang.py", "", "step timed out")])])
        state = {"incidents": incs, "problems": group_problems(incs)}
        now = datetime(2026, 12, 14, 12, tzinfo=timezone.utc)
        for title, found in (("[Refactor] kernels: Share test helpers", None), ("[Fix] [AMD] Stop the hang", 58453)):
            for p in state["problems"].values():
                p["fix_checked"] = None
            with mock.patch("autofix_select.find_fix_pr", return_value=58453), \
                    mock.patch("autofix_github.GitHub.pull", return_value={"title": title}):
                find_fixes("t", state, now)
            (p,) = state["problems"].values()
            self.assertEqual((p["fix_pr"] or {}).get("number"), found)

    def test_a_rate_limit_ends_the_lookups(self):
        incs = build_incidents([job(i, [(f"test/registered/a/test_{i}.py", "test_x", "")]) for i in range(3)])
        state = {"incidents": incs, "problems": group_problems(incs)}
        limited = requests.HTTPError(response=SimpleNamespace(status_code=403))
        with mock.patch("autofix_select.find_fix_pr", side_effect=limited) as find:
            self.assertEqual(find_fixes("t", state, datetime(2026, 12, 14, 12, tzinfo=timezone.utc)), 1)
        self.assertEqual(find.call_count, 1)
        # The one that hit the limit waits an hour; the others go first next tick.
        state["problems"] = group_problems(incs, state["problems"])
        with mock.patch("autofix_select.find_fix_pr", return_value=None) as find:
            find_fixes("t", state, datetime(2026, 12, 14, 12, 30, tzinfo=timezone.utc))
        self.assertEqual(find.call_count, 2)

    def test_a_problems_fix_check_time_carries_over(self):
        state = self._state("2026-12-14T10:00:00Z")
        for p in state["problems"].values():
            p["fix_checked"] = "2026-12-14T11:00:00Z"
        again = group_problems(state["incidents"], state["problems"])
        self.assertEqual({p["fix_checked"] for p in again.values()}, {"2026-12-14T11:00:00Z"})


class TestStoreAndLinks(unittest.TestCase):
    def test_update_problems_from_a_local_store(self):
        with tempfile.TemporaryDirectory() as d:
            store = LocalStore(d)
            store.put("jobs/2026-12-14.json", {"1": job(1, [("test/a.py", "test_x", MISSING_ATTR)])}, None, "")
            state = update_problems(store, datetime(2026, 12, 14, 23, tzinfo=timezone.utc))
            self.assertEqual(len(state["problems"]), 1)
            self.assertEqual(store.get("problems.json")[0]["incidents"].keys(), state["incidents"].keys())

    def test_link_report_takes_suspect_and_fix_from_the_report(self):
        state = {"incidents": build_incidents([job(1, [("test/a.py", "test_x", "")])])}
        state["problems"] = group_problems(state["incidents"])
        rp = SimpleNamespace(id="R706", jobs=[{"job_id": 1}], tests=[("test/a.py", "test_x")],
                             suspect={"pr": 123, "confidence": "HIGH"}, fix_pr=456)
        other = SimpleNamespace(id="R1", jobs=[{"job_id": 1}], tests=[("test/zzz.py", "t")], suspect=None, fix_pr=None)
        link_report(state, [rp, other])
        p, = state["problems"].values()
        self.assertEqual(p["report_ids"], ["R706"])
        self.assertEqual(p["suspect"]["source"], "report")
        self.assertEqual(p["fix_pr"], {"number": 456, "source": "report"})


class TestDisplayIds(unittest.TestCase):
    def test_a_report_problem_naming_no_file_claims_no_test(self):
        state = {"incidents": build_incidents([job(1, [("test/a.py", "test_x", "")]),
                                               job(1, error={"kind": "runner-lost", "steps": [], "excerpt": "", "infra": None},
                                                   name="nightly (glm53)")])}
        state["problems"] = group_problems(state["incidents"])
        vague = SimpleNamespace(id="R678", jobs=[{"job_id": 1}], tests=[], suspect=None, fix_pr=None)
        link_report(state, [vague])
        linked = {p["incidents"][0].split("::")[1]: p.get("report_ids") for p in state["problems"].values()}
        self.assertEqual(linked, {"test/a.py": [], "job:nightly (glm53)": ["R678"]})

    def test_ids_come_from_the_report_then_the_next_free_one(self):
        state = {"incidents": build_incidents([job(1, [("test/a.py", "test_x", MISSING_ATTR)]),
                                               job(2, [("test/b.py", "test_y", "KeyError: 'y'")], when="2026-12-14T11:00:00Z")]),
                 "next_rid": 0, "updated": "2026-12-14T12:00:00Z"}
        state["problems"] = group_problems(state["incidents"])
        rp = SimpleNamespace(id="R706", jobs=[{"job_id": 1}], tests=[("test/a.py", "test_x")], suspect=None, fix_pr=None)
        link_report(state, [rp])
        assign_groups(state, floor=728)
        got = {p["incidents"][0].split("::")[1]: (p["group"], p["group_at"]) for p in state["problems"].values()}
        self.assertEqual(got, {"test/a.py": ("R706", "report"), "test/b.py": ("R728", "2026-12-14T12:00:00Z")})
        self.assertEqual(state["next_rid"], 729)
        # The next tick keeps them, and a test of b.py's error elsewhere joins its ID.
        incs = build_incidents([job(1, [("test/a.py", "test_x", MISSING_ATTR)]),
                                job(2, [("test/b.py", "test_y", "KeyError: 'y'")], when="2026-12-14T11:00:00Z"),
                                job(3, [("test/c.py", "test_z", "KeyError: 'y'")], when="2026-12-14T13:00:00Z")])
        again = {"incidents": incs, "problems": group_problems(incs, state["problems"]), "next_rid": state["next_rid"]}
        assign_groups(again)
        self.assertEqual(sorted(p["group"] for p in again["problems"].values()), ["R706", "R728"])
        self.assertEqual(again["next_rid"], 729)

    def test_job_level_failures_of_other_jobs_with_one_specific_exception_are_one_problem(self):
        import ledger
        def crash(jid, name, exc, **kw):
            return {**job(jid, [], name=name, when=f"2026-12-14T1{jid}:00:00Z", run=jid, **kw),
                    "error": {"kind": "step-failed", "steps": ["Run tests"], "excerpt": "", "exception": exc}}
        name_error = "NameError: name 'register_kernel' is not defined"
        recs = [crash(1, "nightly-8-gpu-glm53 (rocm10)", name_error), crash(2, "nightly-2-gpu (rocm10)", name_error),
                crash(3, "nightly-4-gpu (rocm10)", "torch.OutOfMemoryError: HIP out of memory. Tried to allocate 2.00 GiB"),
                crash(4, "nightly-8-gpu (rocm10)", "torch.OutOfMemoryError: HIP out of memory. Tried to allocate 4.00 GiB"),
                crash(5, "pr-test (rocm10)", name_error, pr=7)]
        state = {"incidents": build_incidents(recs), "next_rid": 0, "updated": "2026-12-14T20:00:00Z"}
        state["problems"] = group_problems(state["incidents"])
        assign_groups(state, floor=700)
        by = {p["incidents"][0].split("::")[1]: p["group"] for p in state["problems"].values()}
        # The import crash is one problem in the jobs of main, not with a PR's; an OOM joins nothing.
        self.assertEqual(by["job:nightly-8-gpu-glm53 (rocm10)"], by["job:nightly-2-gpu (rocm10)"])
        self.assertEqual(len(set(by.values())), 4)
        for exc in ("TimeoutError: x timed out", "ConnectionResetError: [Errno 104] Connection reset by peer",
                    "RuntimeError: HIP error: an illegal memory access was encountered", "RuntimeError: RCCL error: unhandled",
                    "RuntimeError: CUDA error: invalid device ordinal", "torch.distributed.DistBackendError: ProcessGroupNCCL x",
                    "Fatal signal SIGSEGV received", "OSError: [Errno 28] No space left on device",
                    "MemoryError", "OSError: [Errno 12] Cannot allocate memory", "RuntimeError: server failed to start",
                    "RuntimeError: hipStreamSynchronize failed: an illegal memory access was encountered",
                    "OSError: [Errno 101] Network is unreachable", "RuntimeError: Server startup failed",
                    "RuntimeError: 'HIP out of memory'", "RuntimeError: Failed to allocate 4.00 GiB on GPU 1",
                    "aiohttp.client_exceptions.ServerDisconnectedError: Server disconnected",
                    "OSError: We couldn't connect to 'https://huggingface.co' to load this file",
                    "RuntimeError", "RuntimeError: the server did not start"):
            self.assertIsNone(ledger.job_exception_of(build_state := {"incidents": build_incidents([crash(1, "a (rocm10)", exc)])},
                                                      {"incidents": list(build_state["incidents"])}), exc)
        # A job that timed out ended for that, whatever exception its log showed last.
        hung = {**crash(1, "a (rocm10)", name_error), "error": {"kind": "timed-out", "steps": [], "excerpt": "", "exception": name_error}}
        one = {"incidents": build_incidents([hung])}
        self.assertIsNone(ledger.job_exception_of(one, {"incidents": list(one["incidents"])}))
        for exc in ("EOFError", "ProcessExitedException: process 1 terminated with signal SIGKILL", "AssertionError: accuracy 0.42 < 0.80",
                    "HfHubHTTPError: 504 Server Error: Gateway Time-out", "RuntimeError: Initialization failed. Please see the error messages above."):
            one = {"incidents": build_incidents([crash(1, "a (rocm10)", exc)])}
            self.assertIsNone(ledger.job_exception_of(one, {"incidents": list(one["incidents"])}), exc)
        # A quoted name is the cause, whatever it says; a step's name is no exception.
        step_hung = {**crash(1, "a (rocm10)", name_error), "error": {"kind": "step-failed", "steps": ["Accuracy"], "exception": name_error,
                                                                     "excerpt": "The action 'Accuracy' has timed out after 60 minutes."}}
        one = {"incidents": build_incidents([step_hung])}
        self.assertIsNone(ledger.job_exception_of(one, {"incidents": list(one["incidents"])}))
        for exc in ("AttributeError: module 'asyncio' has no attribute 'timeout'", "ModuleNotFoundError: No module named 'aiohttp.connector'",
                    "SyntaxError: unterminated string literal (detected at line 3)", "TypeError: bad signature for f"):
            one = {"incidents": build_incidents([crash(1, "a (rocm10)", exc)])}
            self.assertIsNotNone(ledger.job_exception_of(one, {"incidents": list(one["incidents"])}), exc)
        step = {**crash(1, "a (rocm10)", ""), "error": {"kind": "step-failed", "steps": ["Run test_x.py::test_foo"], "excerpt": ""}}
        one = {"incidents": build_incidents([step])}
        self.assertIsNone(ledger.job_exception_of(one, {"incidents": list(one["incidents"])}))
        # Problems already shown apart join the oldest one's ID, unless the agent split one off.
        p1, p2 = (next(p for p in state["problems"].values() if p["incidents"][0].split("::")[1] == f"job:{n}")
                  for n in ("nightly-8-gpu-glm53 (rocm10)", "nightly-2-gpu (rocm10)"))
        p2["group"] = "R900"
        assign_groups(state)
        self.assertEqual(p2["group"], p1["group"])
        p2["group"], p2["apart"] = "R901", p1["group"]
        again = {**state, "problems": group_problems(state["incidents"], state["problems"])}
        assign_groups(again)
        self.assertEqual(again["problems"][p2["id"]]["group"], "R901")
        # A job read late, older than all of them, takes their ID rather than give them a new one,
        # and one that joins an ID the daily report gave is the report's too.
        p1["group_at"] = "report"
        late = crash(0, "nightly-1-gpu (rocm10)", name_error)
        incs = build_incidents(recs + [late])
        later = {**state, "incidents": incs, "problems": group_problems(incs, state["problems"])}
        assign_groups(later)
        crashes = [p for p in later["problems"].values() if (k := ledger.job_exception_of(later, p)) and not k[2] and not p.get("apart")]
        self.assertEqual(len(crashes), 2)
        self.assertEqual({(p["group"], p["group_at"]) for p in crashes}, {(p1["group"], "report")})
        # The ID most of them hold wins; one the agent or the report put with other problems stays there.
        more = recs + [late] + [crash(j, f"nightly-{j}-gpu (rocm10)", name_error) for j in (6, 7)]
        incs = build_incidents(more)
        st = {**later, "incidents": incs, "problems": group_problems(incs, later["problems"])}
        assign_groups(st)
        by = {p["incidents"][0].split("::")[1]: p for p in st["problems"].values()}
        for n in ("nightly-6-gpu (rocm10)", "nightly-7-gpu (rocm10)"):
            by[f"job:{n}"]["group"] = "R950"
        by["job:nightly-1-gpu (rocm10)"]["group"] = "R960"
        by["job:nightly-4-gpu (rocm10)"]["group"] = "R960"  # with an OOM: the agent's regroup
        assign_groups(st)
        self.assertEqual(by["job:nightly-8-gpu-glm53 (rocm10)"]["group"], "R950")
        self.assertEqual(by["job:nightly-1-gpu (rocm10)"]["group"], "R960")

    def test_code_never_undoes_a_split_nor_a_report_id(self):
        import ledger
        def crash(jid, name, exc, run=None):
            return {**job(jid, [], name=name, when=f"2026-12-14T1{jid}:00:00Z", run=run or jid),
                    "error": {"kind": "step-failed", "steps": ["Run tests"], "excerpt": "", "exception": exc}}
        x, oom = "NameError: name 'register_kernel' is not defined", "torch.OutOfMemoryError: HIP out of memory"
        recs = [crash(1, "a (rocm10)", x), crash(2, "b (rocm10)", x), crash(3, "c (rocm10)", oom)]
        state = {"incidents": build_incidents(recs), "next_rid": 0, "updated": "2026-12-14T20:00:00Z"}
        state["problems"] = group_problems(state["incidents"])
        by = {p["incidents"][0].split("::")[1]: p for p in state["problems"].values()}
        for p in state["problems"].values():
            p["group"] = "R5"  # the agent's regroup
        by["job:b (rocm10)"].update(group="R10000", apart="R5")  # and its split
        recs.append(crash(4, "d (rocm10)", x))
        incs = build_incidents(recs)
        st = {**state, "incidents": incs, "problems": group_problems(incs, state["problems"])}
        assign_groups(st)
        by = {p["incidents"][0].split("::")[1]: p["group"] for p in st["problems"].values()}
        self.assertEqual((by["job:a (rocm10)"], by["job:b (rocm10)"]), ("R5", "R10000"))
        self.assertNotIn(by["job:d (rocm10)"], ("R5", "R10000"))  # neither the mixed ID nor the split-off one
        # The daily report's ID of one of them is the others' too; one it gave with another cause is no one's.
        recs = [crash(1, "a (rocm10)", x), crash(2, "b (rocm10)", x)]
        state = {"incidents": build_incidents(recs), "next_rid": 0, "updated": "2026-12-14T20:00:00Z"}
        state["problems"] = group_problems(state["incidents"])
        rp = SimpleNamespace(id="R706", jobs=[{"job_id": 2}], tests=[], suspect=None, fix_pr=None)
        link_report(state, [rp])
        assign_groups(state, floor=728)
        self.assertEqual({(p["group"], p["group_at"]) for p in state["problems"].values()}, {("R706", "report")})
        recs = [crash(1, "a (rocm10)", x, run=9), crash(3, "c (rocm10)", oom, run=9), crash(2, "b (rocm10)", x)]
        state = {"incidents": build_incidents(recs), "next_rid": 0, "updated": "2026-12-14T20:00:00Z"}
        state["problems"] = group_problems(state["incidents"])
        link_report(state, [SimpleNamespace(id="R706", jobs=[{"job_id": 1}, {"job_id": 3}], tests=[], suspect=None, fix_pr=None)])
        assign_groups(state, floor=728)
        by = {p["incidents"][0].split("::")[1]: p["group"] for p in state["problems"].values()}
        self.assertEqual((by["job:a (rocm10)"], by["job:c (rocm10)"]), ("R706", "R706"))
        self.assertNotEqual(by["job:b (rocm10)"], "R706")


class TestReviewCases(unittest.TestCase):
    def test_a_split_never_reuses_an_id_in_use(self):
        incs = build_incidents([job(1, [("test/f.py", "t1", "")])])
        first = group_problems(incs)
        incs = build_incidents([job(1, [("test/f.py", "t1", "")]), job(2, [("test/f.py", "t0", ""), ("test/f.py", "t2", "")])])
        second = group_problems(incs, first)
        incs = build_incidents([job(3, [("test/f.py", "t0", "ImportError: no 'x'"), ("test/f.py", "t2", "ImportError: no 'x'"),
                                        ("test/f.py", "t1", "KeyError: 'k'")])])
        third = group_problems(incs, second)
        self.assertEqual(sorted(k for p in third.values() for k in p["incidents"]), sorted(incs))
        self.assertEqual(len(third), 2)

    def test_a_split_by_error_gives_the_other_part_a_new_display_id(self):
        incs = build_incidents([job(1, [("test/c.py", "test_a", ""), ("test/c.py", "test_b", "")])])
        state = {"incidents": incs, "problems": group_problems(incs), "next_rid": 0, "updated": "2026-12-14T12:00:00Z"}
        assign_groups(state, floor=700)
        incs = build_incidents([job(2, [("test/c.py", "test_a", "KeyError: 'x'"), ("test/c.py", "test_b", "ImportError: y")])])
        again = {"incidents": incs, "problems": group_problems(incs, state["problems"]), "next_rid": state["next_rid"]}
        assign_groups(again)
        self.assertEqual(len({p["group"] for p in again["problems"].values()}), 2)

    def test_a_report_id_held_by_another_problem_is_not_taken(self):
        incs = build_incidents([job(1, [("test/x.py", "t", "KeyError: 'x'")])])
        state = {"incidents": incs, "problems": group_problems(incs), "next_rid": 0, "updated": "2026-12-14T12:00:00Z"}
        assign_groups(state, floor=100)  # the ledger gives test_x R100
        incs = build_incidents([job(1, [("test/x.py", "t", "KeyError: 'x'")]), job(2, [("test/y.py", "t", "ValueError: y")])])
        again = {"incidents": incs, "problems": group_problems(incs, state["problems"]), "next_rid": state["next_rid"],
                 "updated": "2026-12-14T13:00:00Z"}
        new = next(p for p in again["problems"].values() if "test/y.py" in p["incidents"][0])
        new["report_ids"] = ["R100"]  # the report, still numbering, gave test_y the same number
        assign_groups(again, floor=100)
        self.assertEqual(sorted(p["group"] for p in again["problems"].values()), ["R100", "R101"])

    def test_the_ledgers_own_ids_stay_clear_of_the_reports_while_it_numbers(self):
        incs = build_incidents([job(1, [("test/x.py", "t", "KeyError: 'x'")])])
        state = {"incidents": incs, "problems": group_problems(incs), "next_rid": 0, "updated": "2026-12-14T12:00:00Z"}
        assign_groups(state, floor=728, report_numbers=True)
        self.assertEqual([p["group"] for p in state["problems"].values()], ["R10000"])

    def test_a_split_off_part_does_not_take_its_old_id_back_from_the_report(self):
        incs = build_incidents([job(1, [("test/c.py", "test_a", ""), ("test/c.py", "test_b", "")])])
        state = {"incidents": incs, "problems": group_problems(incs), "next_rid": 0, "updated": "2026-12-14T12:00:00Z"}
        rp = SimpleNamespace(id="R700", jobs=[{"job_id": 1}], tests=[("test/c.py", "test_a")], suspect=None, fix_pr=None)
        link_report(state, [rp])
        assign_groups(state)
        incs = build_incidents([job(1, [("test/c.py", "test_a", "KeyError: 'x'"), ("test/c.py", "test_b", "ImportError: y")])])
        again = {"incidents": incs, "problems": group_problems(incs, state["problems"]), "next_rid": state["next_rid"]}
        link_report(again, [rp])  # the report still names the file under R700
        assign_groups(again)
        self.assertEqual(len({p["group"] for p in again["problems"].values()}), 2)

    def test_a_problem_keeps_its_ids_when_its_test_path_is_made_the_repos(self):
        old_job = job(1, [("sglang/multimodal_gen/test/unit/test_s.py", "TestS.test_x", "KeyError: 'k'")])
        incs = build_incidents([old_job])
        first = group_problems(incs)
        # Before repo_path mapped it, the key held pytest's path.
        (pid, p), = first.items()
        p["incidents"] = ["sgl-project/sglang::sglang/multimodal_gen/test/unit/test_s.py::TestS.test_x"]
        p["group"] = "R708"
        again = group_problems(incs, first)
        self.assertEqual([(q["id"], q["group"]) for q in again.values()], [(pid, "R708")])

    def test_canonical_keys_of_file_level_and_both_forms(self):
        from ledger import canonical_key
        self.assertEqual(canonical_key("sgl-project/sglang::sglang/x/test_s.py #pr15"),
                         "sgl-project/sglang::python/sglang/x/test_s.py #pr15")
        self.assertEqual(canonical_key("sgl-project/sglang::job:base (rocm10)::runner-lost"),
                         "sgl-project/sglang::job:base (rocm10)::runner-lost")

    def test_a_summary_rendered_from_the_ledger_is_not_linked_back(self):
        from ledger import tick
        with tempfile.TemporaryDirectory() as d:
            store = LocalStore(d)
            with mock.patch("ledger.collect", return_value=0), mock.patch("ledger._daily_issue", return_value=375), \
                    mock.patch("ledger.report_next_free", return_value=(10005, True)), \
                    mock.patch("autofix_select.load_problems") as load:
                state = tick("t", store, datetime(2026, 12, 14, tzinfo=timezone.utc), datetime(2026, 12, 14, 23, tzinfo=timezone.utc),
                             [], "b/r", fix_lookup=False)
            load.assert_not_called()
            self.assertFalse(state["report_numbers"])

    def test_yesterdays_report_links_are_not_carried(self):
        incs = build_incidents([job(1, [("test/a.py", "t", "")])])
        first = group_problems(incs)
        next(iter(first.values()))["report_ids"] = ["R678", "R690"]
        self.assertEqual(next(iter(group_problems(incs, first).values()))["report_ids"], [])

    def test_a_report_is_its_own_failure_only_when_alone(self):
        failed = {"id": 9, "status": "completed", "conclusion": "failure", "name": "report", "runner_name": "r1",
                  "steps": [{"conclusion": "failure", "name": "Judge"}], "completed_at": "2026-12-14T10:00:00Z", "html_url": ""}
        log = "2026-12-14T10:00:00Z ##[error]fail: changes existing owner lines\n"
        mono = "sgl-project/sgl-amd-mono/pr-test-amd.yml"
        with mock.patch("ledger.download_job_logs", return_value=log):
            alone = record_job("t", mono, {"id": 1}, failed, others_failed=False)
            with_others = record_job("t", mono, {"id": 1}, failed, others_failed=True)
        self.assertEqual(len(incident_keys(alone)), 1)  # the CODEOWNERS rule
        self.assertEqual(incident_keys(with_others), [])  # it only lists the others' failures'

    def test_a_relative_path_names_the_cause(self):
        self.assertNotEqual(signature("AssertionError: SGLang no longer provides what sgl_amd_mono/glm53/draft.py reads"),
                            signature("AssertionError: SGLang no longer provides what sgl_amd_mono/kimi_k31/draft.py reads"))
        self.assertEqual(signature("OSError: /opt/venv/lib/x.so: bad"), signature("OSError: /usr/lib/x.so: bad"))

    def test_run_summary_counts_the_latest_attempt_and_no_gate(self):
        jobs = [{"name": "a (rocm10)", "run_attempt": 1, "status": "completed", "conclusion": "failure"},
                {"name": "a (rocm10)", "run_attempt": 2, "status": "completed", "conclusion": "success"},
                {"name": "b (rocm720)", "run_attempt": 1, "status": "in_progress", "conclusion": None},
                {"name": "gate", "run_attempt": 1, "status": "completed", "conclusion": "failure"}]
        run = {"id": 5, "created_at": "x", "event": "pull_request_target", "display_title": "PR Test (AMD) #266"}
        s = run_summary("sgl-project/sgl-amd-mono/pr-test-amd.yml", run, jobs)
        self.assertEqual((s["jobs"]["passed"], s["jobs"]["failed"], s["jobs"]["running"], s["pr"]), (1, 0, 1, 266))
        self.assertEqual(s["rocm"], ["rocm10", "rocm720"])
        self.assertEqual(s["passed"], ["a (rocm10)"])  # passed on its re-run; b still runs
        self.assertEqual(s["failed"], {})
        # Two jobs of one name (a matrix): passed only when both did, whichever the API lists first.
        bench = [{"id": 7, "name": "bench", "run_attempt": 1, "status": "completed", "conclusion": "success"},
                 {"id": 8, "name": "bench", "run_attempt": 1, "status": "completed", "conclusion": "skipped"}]
        for order in (bench, bench[::-1]):
            self.assertEqual(run_summary("pr-test-amd.yml", run, order)["passed"], [])
        failed = run_summary("pr-test-amd.yml", run, [{**bench[1], "conclusion": "failure"}, bench[0]])
        self.assertEqual((failed["passed"], failed["failed"]), ([], {"8": "bench"}))  # each failed job by its ID
        # Every attempt's failed jobs, but no gate's: the first attempt of a job that passed on a re-run failed too.
        attempts = [{"id": 11, "name": "a", "run_attempt": 1, "status": "completed", "conclusion": "failure"},
                    {"id": 12, "name": "a", "run_attempt": 2, "status": "completed", "conclusion": "success"},
                    {"id": 13, "name": "pr-test-amd-finish", "run_attempt": 1, "status": "completed", "conclusion": "failure"}]
        s = run_summary("pr-test-amd.yml", run, attempts)
        self.assertEqual((s["failed"], s["failed_jobs"]), ({}, [11]))

    def test_the_reports_next_free_id(self):
        body = ("<!-- daily-cross-workflow-summary:start -->\n<!-- daily-cross-workflow-summary -->\n# x\n"
                "<!-- next-free-id: R728 -->\n<!-- daily-cross-workflow-summary:end -->")
        with mock.patch("utils.get_issue", return_value={"body": body}):
            self.assertEqual(report_next_free("t", "b/r", 1), (728, False))
        rendered = body.replace("# x", "<!-- daily-summary-source: ledger -->\n# x")
        with mock.patch("utils.get_issue", return_value={"body": rendered}):
            self.assertEqual(report_next_free("t", "b/r", 1), (728, True))
        with mock.patch("utils.get_issue", return_value={"body": ""}):
            self.assertEqual(report_next_free("t", "b/r", 1), (0, False))


class TestCompare(unittest.TestCase):
    def test_finds_what_each_side_lacks(self):
        ledger_jobs = {1: job(1, [("test/registered/unit/test_contract.py", "test_reads[x/y.py]", MISSING_ATTR)]),
                       2: job(2, error={"kind": "runner-lost", "steps": [], "excerpt": "", "infra": None})}
        table = ("### Commit Info\nabc1234 on rocm/sgl-dev:v1.0.0-rocm10-mi30x-20261214\n### Failed Tests\n"
                 "| Test File | Test Function | Error |\n|---|---|---|\n| `test/registered/unit/test_other.py` | `test_q` | boom |\n")
        analyses = {1: {"job_id": 1, "workflow": "pr-test-amd.yml", "job_name": "x", "analysis": table},
                    3: {"job_id": 3, "workflow": "pr-test-amd.yml", "job_name": "y", "analysis": ""}}
        problems = [SimpleNamespace(id="R706", name="missing attr", jobs=[{"job_id": 1}], tests=[], fix_pr=None),
                    SimpleNamespace(id="R5", name="runner lost", jobs=[{"job_id": 2}], tests=[], fix_pr=None)]
        res = compare(analyses, problems, ledger_jobs, "2026-12-14")
        self.assertEqual([j["job"] for j in res["jobs_report_only"]], [3])
        self.assertEqual([j["job"] for j in res["jobs_ledger_only"]], [2])
        t, = res["tests"]
        self.assertEqual(t["report_only"], [("test_other.py", "test_q")])
        self.assertEqual(t["ledger_only"], [("test_contract.py", "test_reads")])
        self.assertEqual(res["counts"]["of_which_ledger_has_tests"], 1)
        self.assertEqual(res["counts"]["of_which_ledger_job_level"], 1)
        self.assertEqual(res["commit"], [])


if __name__ == "__main__":
    unittest.main()
