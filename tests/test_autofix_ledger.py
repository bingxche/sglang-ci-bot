"""CI autofix reading its problems from the ledger (autofix_select.load_ledger_problems): the tests
are the ones the ledger read from each job's log, whatever the analyses' tables name."""

import tempfile
import unittest
from datetime import datetime, timezone
from unittest import mock

import autofix
import autofix_select as af_select
import ledger
from daily_cross_workflow_summary import LEDGER_SUMMARY_MARKER
from test_autofix import NOW as AF_NOW
from test_autofix import SMALL, TEST_FILE, TEST_FUNC, YAMLS, FakeGitHub

NOW = datetime(2026, 11, 9, 14, 30, tzinfo=timezone.utc)
RUN = "https://github.com/sgl-project/sglang/actions/runs/42"


def ledger_job(failures, *, jid=7, name=SMALL, context=""):
    return {"job_id": jid, "run_id": 42, "repo": "sgl-project/sglang", "workflow": "pr-test-amd.yml", "name": name,
            "completed_at": "2026-11-09T05:00:00Z", "started_at": "2026-11-09T03:00:00Z",
            "run_created_at": "2026-11-09T01:00:00Z", "conclusion": "failure", "pr": 0,
            "url": f"{RUN}/job/{jid}", "head_sha": "abc", "commit": "abc", "image": "",
            "failures": [{"file": f, "name": n, "error": e, "context": context} for f, n, e in failures],
            "error": None, "extraction": "complete", "missing": 0}


def store_with(dirname, jobs, notes=None):
    st = ledger.LocalStore(dirname)
    st.put("jobs/2026-11-09.json", {str(j["job_id"]): j for j in jobs}, None, "")
    incs = ledger.build_incidents(jobs)
    state = {"incidents": incs, "problems": ledger.group_problems(incs), "next_rid": 0, "updated": "2026-11-09T06:00:00Z"}
    ledger.assign_groups(state, 700)
    st.put("problems.json", state, None, "")
    if notes:
        st.put("notes.json", notes, None, "")
    return st, state


def analysis(rows=""):
    return {"job_id": 7, "job_name": SMALL, "run_url": RUN, "workflow": "pr-test-amd.yml",
            "analysis": "### Failed Tests\n| Test File | Test Function | Error |\n|---|---|---|\n" + rows}


class TestLedgerProblems(unittest.TestCase):
    def test_a_test_the_analysis_left_out_is_still_fixed(self):
        # R706: the analysis named no test, so the report's text gave the problem none.
        error = "AttributeError: 'KDAAttnBackend' object has no attribute 'accept_lens_pool'"
        with tempfile.TemporaryDirectory() as d:
            st, state = store_with(d, [ledger_job([(TEST_FILE, TEST_FUNC, error)])])
            (p,) = af_select.load_ledger_problems("t", "b/r", NOW, st)
        self.assertEqual(p.tests, [(TEST_FILE, TEST_FUNC)])
        self.assertEqual(af_select.problem_tests(p.jobs), [(TEST_FILE, TEST_FUNC)])
        plan, why = autofix.build_plan(p, FakeGitHub(["failed", "failed", "passed"]), YAMLS.get, AF_NOW)
        self.assertEqual(why, "")
        self.assertEqual(plan["tests"], [[TEST_FILE, TEST_FUNC]])

    def test_the_ledgers_errors_decide_infrastructure(self):
        # The analysis has no row for the test: the error comes from the ledger, not from nowhere.
        with tempfile.TemporaryDirectory() as d:
            st, _ = store_with(d, [ledger_job([(TEST_FILE, TEST_FUNC, "OSError: [Errno 28] No space left on device")])])
            (p,) = af_select.load_ledger_problems("t", "b/r", NOW, st)
        self.assertEqual(autofix.build_plan(p, FakeGitHub(["failed", "failed", "passed"]), YAMLS.get, AF_NOW)[1],
                         "infrastructure (disk full)")

    def test_parameters_are_one_test_as_the_analyses_name_it(self):
        failures = [(TEST_FILE, f"{TEST_FUNC}[{c}]", "KeyError: 'k'") for c in ("a", "b", "c")]
        with tempfile.TemporaryDirectory() as d:
            st, _ = store_with(d, [ledger_job(failures)])
            (p,) = af_select.load_ledger_problems("t", "b/r", NOW, st)
        self.assertEqual(p.tests, [(TEST_FILE, TEST_FUNC)])

    def test_the_fix_is_the_one_the_summary_shows(self):
        with tempfile.TemporaryDirectory() as d:
            st, state = store_with(d, [ledger_job([(TEST_FILE, TEST_FUNC, "KeyError: 'k'")])])
            (pr,) = state["problems"].values()
            pr["fix_pr"] = {"repo": "sgl-project/sglang", "number": 7, "source": "code"}
            st.put("problems.json", state, None, "")
            notes = {"problems": {pr["group"]: {"fix": {"repo": "sgl-project/sglang", "number": 8}}}}
            st.put("notes.json", notes, None, "")
            for states, want in (({7: "open", 8: "closed"}, 7), ({7: "missing", 8: "missing"}, None), ({7: "open", 8: "open"}, 8)):
                with mock.patch("ledger_render.pr_state_reader", return_value=lambda r, n, s=states: s[n]):
                    (p,) = af_select.load_ledger_problems("t", "b/r", NOW, st)
                self.assertEqual(p.fix_pr, want)

    def test_a_fix_in_another_repo_holds_the_dispatch_back(self):
        # The fix PR keeps its repo: AITER's #2071 is no sglang PR to look up, it is a fix elsewhere.
        with tempfile.TemporaryDirectory() as d:
            st, state = store_with(d, [ledger_job([(TEST_FILE, TEST_FUNC, "KeyError: 'k'")])])
            (pr,) = state["problems"].values()
            st.put("notes.json", {"problems": {pr["group"]: {"fix": {"repo": "ROCm/aiter", "number": 2071}}}}, None, "")
            with mock.patch("ledger_render.pr_state_reader", return_value=lambda r, n: "open"):
                (p,) = af_select.load_ledger_problems("t", "b/r", NOW, st)
        self.assertEqual((p.fix_pr, p.fix_repo), (2071, "ROCm/aiter"))
        self.assertEqual(autofix.build_plan(p, FakeGitHub(["failed", "failed", "passed"]), YAMLS.get, AF_NOW)[1],
                         "the report shows a fix in another repo")

    def test_each_problem_takes_only_its_own_tests_of_a_shared_job(self):
        jobs = [ledger_job([(TEST_FILE, TEST_FUNC, "KeyError: 'k'"),
                            ("test/registered/amd/test_other.py", "TestO.test_o", "ImportError: cannot import name 'z'")])]
        with tempfile.TemporaryDirectory() as d:
            st, _ = store_with(d, jobs)
            problems = af_select.load_ledger_problems("t", "b/r", NOW, st)
        self.assertEqual(sorted(p.tests for p in problems),
                         sorted([[("test/registered/amd/test_other.py", "TestO.test_o")], [(TEST_FILE, TEST_FUNC)]]))

    def test_the_notes_give_the_fix_and_suspect(self):
        sus = {"cluster": "R700", "repo": "sgl-project/sglang", "pr": 133, "sha": "a" * 40, "confidence": "HIGH"}
        with tempfile.TemporaryDirectory() as d:
            st, state = store_with(d, [ledger_job([(TEST_FILE, TEST_FUNC, "KeyError: 'k'")])])
            rid = next(iter(state["problems"].values()))["group"]
            notes = {"problems": {rid: {"title": "the pool is gone", "suspect": {**sus, "cluster": rid},
                                        "fix": {"repo": "sgl-project/sglang", "number": 58122}}}}
            st.put("notes.json", notes, None, "")
            (held,) = af_select.load_ledger_problems("t", "b/r", NOW, st)
            notes["problems"][rid]["jobs"] = [7]
            st.put("notes.json", notes, None, "")
            (p,) = af_select.load_ledger_problems("t", "b/r", NOW, st)
        self.assertEqual((p.id, p.name, p.fix_pr, p.report_fix, p.suspect["pr"]), (rid, "the pool is gone", 58122, True, 133))
        self.assertIsNone(held.suspect)  # a job the notes did not cover: held back, as in the summary
        with tempfile.TemporaryDirectory() as d:
            st, _ = store_with(d, [ledger_job([(TEST_FILE, TEST_FUNC, "KeyError: 'k'")])], {"problems": {rid: {"suspect": sus}}})
            (past,) = af_select.load_ledger_problems("t", "b/r", NOW, st, past=True)
        self.assertEqual(past.suspect["pr"], 133)  # a past day's report: today's notes were not written on its jobs

    def test_a_step_on_other_code_gives_nothing_and_an_unanalysed_job_counts(self):
        jobs = [ledger_job([(TEST_FILE, TEST_FUNC, "KeyError: 'k'")], context="image-baked-mono-unit-tests"),
                ledger_job([("test/registered/amd/test_b.py", "test_b", "KeyError: 'b'")], jid=8)]
        with tempfile.TemporaryDirectory() as d:
            st, _ = store_with(d, jobs)
            (p,) = af_select.load_ledger_problems("t", "b/r", NOW, st)
        # No agent analysed job 8: the ledger describes it, so autofix does not wait for one.
        self.assertEqual(p.tests, [("test/registered/amd/test_b.py", "test_b")])
        (j,) = p.jobs
        self.assertEqual((j["job_id"], j["job_name"], j["run_url"], j["workflow"]),
                         (8, SMALL, RUN, "pr-test-amd.yml"))

    def test_a_ledger_summary_is_read_from_the_ledger_without_the_analyses(self):
        body = f"<!-- daily-cross-workflow-summary:start -->\n{LEDGER_SUMMARY_MARKER}\n# x\n<!-- daily-cross-workflow-summary:end -->"
        with mock.patch.object(af_select, "get_issue", return_value={"body": body, "title": "[CI Monitor] Daily Report - 2026-11-09"}), \
                mock.patch.object(af_select, "collect_workflow_analyses") as analyses, \
                mock.patch.object(af_select, "load_ledger_problems", return_value=["from the ledger"]) as from_ledger:
            self.assertEqual(af_select.load_problems("t", "b/r", 1), ["from the ledger"])
        analyses.assert_not_called()  # a failed read of the analysis comments cannot stop it
        self.assertEqual(from_ledger.call_args[0][2], datetime(2026, 11, 9, 23, 59, 59, tzinfo=timezone.utc))

    def test_an_earlier_attempts_job_keeps_its_labels(self):
        with tempfile.TemporaryDirectory() as d:
            rec = {**ledger_job([(TEST_FILE, TEST_FUNC, "KeyError: 'k'")]), "labels": ["linux-mi300-1gpu-sglang"]}
            st, _ = store_with(d, [rec])
            (p,) = af_select.load_ledger_problems("t", "b/r", NOW, st)
        self.assertEqual((p.jobs[0]["labels"], p.jobs[0]["run_url"]), (["linux-mi300-1gpu-sglang"], RUN))


class TestSameTest(unittest.TestCase):
    def test_one_test_whoever_named_it(self):
        # R708: the state kept the analyses' form, the ledger names it from pytest's output.
        state_form = ("python/sglang/multimodal_gen/test/unit/test_server_args.py", "TestOffloadDefaults::test_auto_tier")
        ledger_form = ("python/sglang/multimodal_gen/test/unit/test_server_args.py", "TestOffloadDefaults.test_auto_tier[x]")
        pytest_form = ("sglang/multimodal_gen/test/unit/test_server_args.py", "test_auto_tier")
        self.assertTrue(af_select.same_test(state_form, ledger_form))
        self.assertTrue(af_select.same_test(pytest_form, state_form))
        # Another file of the same name, another class, or another named parameter is another test.
        self.assertFalse(af_select.same_test(("test/a/test_server.py", "test_x"), ("test/b/test_server.py", "test_x")))
        self.assertFalse(af_select.same_test(("test/a.py", "TestA.test_x"), ("test/a.py", "TestB.test_x")))
        self.assertFalse(af_select.same_test(("test/a.py", "test_x[fp16]"), ("test/a.py", "test_x[fp32]")))
        self.assertTrue(af_select.same_test(("test/a.py", "test_x"), ("test/a.py", "test_x[fp32]")))
        self.assertFalse(af_select.same_test(["test/a.py"], ("test/a.py", "test_x")))  # a malformed state entry

    def test_a_test_of_another_repo_is_another_test(self):
        state = autofix.new_day_state({}, "2026-12-16", AF_NOW)
        state["problems"]["R1"] = {"status": "opened", "name": "sglang's", "attempts": 1,
                                   "tests": [["test/registered/unit/test_contract.py", "TestOps::test_x"]]}
        plan = {"id": "R2", "name": "mono's", "failed_jobs": 1, "repo": "sgl-project/sgl-amd-mono",
                "tests": [["test/unit/test_contract.py", "TestOps.test_x"]]}
        self.assertEqual(len(autofix.drop_same_tests(state, [plan], AF_NOW)), 1)

    def test_a_test_tried_under_the_old_form_counts_as_tried(self):
        state = autofix.new_day_state({}, "2026-12-16", AF_NOW)
        state["problems"]["R708"] = {"status": "opened", "name": "VDN-H3 subtest", "attempts": 1,
                                     "tests": [["python/sglang/multimodal_gen/test/unit/test_server_args.py",
                                                "TestOffloadDefaults::test_auto_tier"]]}
        plan = {"id": "R730", "name": "x", "failed_jobs": 2,
                "tests": [["python/sglang/multimodal_gen/test/unit/test_server_args.py", "TestOffloadDefaults.test_auto_tier[p]"]]}
        self.assertEqual(autofix.drop_same_tests(state, [plan], AF_NOW), [])
        self.assertIn("VDN-H3 subtest", state["problems"]["R730"]["skip"])


if __name__ == "__main__":
    unittest.main()
