"""The ledger's incidents and problems, its local store, and the comparison with a daily issue."""

import tempfile
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace

import requests
from unittest import mock

from ledger import (
    LocalStore,
    build_incidents,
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

    def test_a_job_with_no_test_is_a_job_level_incident(self):
        rec = job(5, error={"kind": "runner-lost", "steps": [], "excerpt": "", "infra": None})
        (key, facts), = incident_keys(rec)
        self.assertEqual(key, "sgl-project/sglang::job:base-b-test-1-gpu-small-amd (rocm10)::runner-lost")
        self.assertEqual(facts["job_level"], "runner-lost")

    def test_an_aggregator_job_has_no_incidents_of_its_own(self):
        rec = job(6, [("test/unit/test_a.py", "test_x", "")], name="report")
        rec["aggregator"] = True
        self.assertEqual(incident_keys(rec), [])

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
                  "completed_at": "2026-12-14T10:00:00Z", "html_url": ""}
        with mock.patch("ledger.download_job_logs", return_value="[Failed to fetch logs: HTTP 404]"):
            self.assertIsNone(record_job("t", "pr-test-amd.yml", {"id": 1}, failed))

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
