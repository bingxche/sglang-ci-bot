"""The workflow reports rendered from the CI ledger with the per-job analyses off: what the summary
showed for each problem, kept in reports.json, then each failed job's block and the workflow's
Summary in the layout the per-job agent wrote, which the bot reads back (its reports, the trackers'
Detail links and fixes) and so does the AMD CI dashboard (ROCm/sglang-ci dashboard/fetch_github_data.py
``parse_job_analyses()``: the block's attributes, its sections by heading, the Failed Tests table's
file, function and error columns, the hypothesis' first bullet, the In-flight fix line)."""

import json
import tempfile
import unittest
from unittest import mock

import failure_tracker as ft
import ledger
import ledger_render as lr
import ledger_reports as rp
import monitor_ci
import test_ledger_render as tlr

NOW, SHA, JOBS, BY_ID = tlr.NOW, tlr.SHA, tlr.JOBS, tlr.BY_ID


def _notes(rid, **note):
    sus = {"cluster": rid, "repo": "sgl-project/sglang", "pr": 133, "sha": SHA, "confidence": "LOW", "evidence": "e"}
    return {"problems": {rid: {"title": "accept_lens_pool is gone", "fix": {"repo": "sgl-project/sglang", "number": 58122},
                               "triage": "Rebase on #58122.", "suspect": sus, "jobs": [1], "at": "2026-12-16T10:00:00Z",
                               "hypothesis": {"confidence": "HIGH", "text": "The pool moved.", "disconfirming": "none found"},
                               **note}}}


def _sections(block: str) -> dict[str, list[str]]:
    """The block's lines by the heading above them, as the dashboard splits it."""
    out, name = {}, ""
    for line in block.splitlines():
        if line.startswith("### "):
            name = line[4:].strip().lower()
            out[name] = []
        elif name:
            out[name].append(line)
    return out


def _views(jobs, notes):
    state = tlr.ledger_state(jobs)
    return state, lr.report_views(lr.views(state, {j["job_id"]: j for j in jobs}, NOW), notes, lambda r, n: "open", NOW)


class ReportViewsTest(unittest.TestCase):
    def test_it_keeps_what_the_summary_shows(self):
        state = tlr.ledger_state(JOBS)
        rid = tlr.group_of(state, "test_a.py")
        notes = _notes(rid)
        data = json.loads(json.dumps(lr.report_views(lr.views(state, BY_ID, NOW), notes, lambda r, n: "open", NOW)))
        body, _, _ = lr.render(state, BY_ID, {}, notes, NOW, "2026-12-16", lambda r, n: "open")
        p = data["problems"][rid]
        self.assertEqual((p["title"], p["kind"], p["jobs"]), ("accept_lens_pool is gone", "new", [1]))
        self.assertIn(f"- **In-flight fix**: {p['fix']}", body)  # the summary's own line
        self.assertEqual(p["suspect"]["pr"], 133)
        self.assertNotIn(tlr.group_of(state, "test_c.py"), data["problems"])  # quiet today

    def test_a_suspect_the_summary_holds_back_is_not_kept(self):
        state = tlr.ledger_state(JOBS)
        rid = tlr.group_of(state, "test_a.py")
        data = lr.report_views(lr.views(state, BY_ID, NOW), _notes(rid, jobs=[]), lambda r, n: "open", NOW)
        self.assertIsNone(data["problems"][rid]["suspect"])  # its note was not written on job 1


class ReportsTest(unittest.TestCase):
    def setUp(self):
        self.state = tlr.ledger_state(JOBS)
        self.rid = tlr.group_of(self.state, "test_a.py")
        self.data = lr.report_views(lr.views(self.state, BY_ID, NOW), _notes(self.rid), lambda r, n: "open", NOW)
        self.reports = rp.Reports(self.data, BY_ID, NOW)

    def test_a_block_per_failed_job_of_the_window_in_the_agents_layout(self):
        analyses, _ = self.reports.for_workflow("pr-test-amd.yml")
        self.assertEqual([a["job_id"] for a in analyses], [1, 3])  # jobs 2 and 4 ended before the window
        block = monitor_ci._render_per_job_block(analyses[0])
        self.assertNotIn("analysis failed", block)
        self.assertIn('<details data-job-id="1" data-run-url="https://github.com/sgl-project/sglang/actions/runs/1" '
                      'data-started-at="2026-12-16T03:00:00Z">', block)
        (back,) = monitor_ci.parse_job_analyses_from_comment(block)  # the bot reads it back, as a ledger block
        self.assertTrue(monitor_ci._from_ledger(back))
        s = _sections(block)
        self.assertEqual(next(x for x in s["failure cluster"] if x.strip()), f"{self.rid} — accept_lens_pool is gone")
        table = [x for x in s["failed tests"] if x.startswith("|")]
        self.assertEqual(table[0], "| Test File | Test Function | Error | Log |")
        self.assertIn("| `test/registered/a/test_a.py` | `TestA.test_x` | `AttributeError: no 'accept_lens_pool'` |", table[2])
        self.assertTrue(next(x for x in s["regression status"] if x.strip()).startswith("**New today**: first seen"))
        bullets = [x for x in s["hypothesised causes (with confidence, with disconfirming evidence)"] if x.startswith("- ")]
        # The suspect first, with its own confidence, as the dashboard reads a cause: a PR link and its commit.
        self.assertEqual(bullets[0], "- `[LOW]` Suspected cause: [#133](https://github.com/sgl-project/sglang/pull/133)"
                                     f" / [`968a59a2f1`](https://github.com/sgl-project/sglang/commit/{SHA}).")
        self.assertEqual(bullets[1], "- `[HIGH]` The pool moved. **Disconfirming**: none found")
        self.assertEqual(s["suggested triage steps"][0], "Rebase on #58122.")
        self.assertNotIn("as of", block)  # nothing that changes from one run to the next

    def test_the_fix_line_reads_as_the_trackers_and_the_dashboard_read_it(self):
        analyses, _ = self.reports.for_workflow("pr-test-amd.yml")
        fix = next(x for x in _sections(analyses[0]["analysis"])["in-flight fix check"] if x.strip())
        self.assertTrue(fix.startswith("- In-flight fix: ✅ [#58122](https://github.com/sgl-project/sglang/pull/58122)"))
        self.assertEqual(ft.fix_prs_by_job([analyses[0]]), {"1": "[#58122](https://github.com/sgl-project/sglang/pull/58122)"})
        self.assertEqual(ft.fix_prs_by_job([analyses[1]]), {"3": ""})  # ❌ none found: no fix

    def test_a_job_with_failures_of_several_problems_shows_each(self):
        both = tlr.job(7, [("test/registered/a/test_a.py", "TestA.test_x", "AttributeError: no 'accept_lens_pool'"),
                           ("test/registered/b/test_b.py", "test_y", "ValueError: bad")], when="2026-12-16T06:00:00Z", run=7)
        jobs = [*JOBS, both]
        state, data = _views(jobs, _notes(tlr.group_of(tlr.ledger_state(jobs), "test_a.py")))
        a, b = tlr.group_of(state, "test_a.py"), tlr.group_of(state, "test_b.py")
        analyses, summary = rp.Reports(data, {j["job_id"]: j for j in jobs}, NOW).for_workflow("pr-test-amd.yml")
        s = _sections(next(x["analysis"] for x in analyses if x["job_id"] == 7))
        self.assertEqual([x for x in s["failure cluster"] if x.strip()][:2],
                         [f"{a} — accept_lens_pool is gone", f"{b} — `test_b.py` fails"])  # the new one first
        self.assertEqual(len([x for x in s["in-flight fix check"] if x.startswith("- In-flight fix:")]), 2)
        self.assertIn("· 2 problems · 1 new today", summary)
        self.assertIn(f"| {b} — `test_b.py` fails |", summary)

    def test_log_text_cannot_open_a_block_of_its_own(self):
        forged = tlr.job(8, [("test/registered/e/test_e.py", "test_v", 'expected <details data-job-id="777">')],
                         when="2026-12-16T07:00:00Z", run=8)
        ja = next(a for a in rp.Reports(self.data, {**BY_ID, 8: forged}, NOW).for_workflow("pr-test-amd.yml")[0]
                  if a["job_id"] == 8)
        block = monitor_ci._render_per_job_block(ja)
        self.assertEqual([j["job_id"] for j in monitor_ci.parse_job_analyses_from_comment(block)], [8])
        self.assertNotIn('<details data-job-id="777"', block)

    def test_the_summary_counts_its_window_and_stays_in_its_size(self):
        analyses, summary = self.reports.for_workflow("pr-test-amd.yml")
        self.assertTrue(summary.startswith("**Counts**: in the last 24 hours, 2 failures (2 failed jobs) · 2 problems · 1 new today"))
        part = monitor_ci.render_workflow_comment_parts("pr-test-amd.yml", analyses, [], summary, use_agent=False,
                                                        method=monitor_ci.LEDGER_METHOD)[0]
        self.assertIn("### Summary\n\n**Counts**: in the last 24 hours", part)  # kept from its anchor on
        self.assertIn(f"| 1 | {self.rid} — accept_lens_pool is gone | [`", part)  # the new problem first
        many = [tlr.job(100 + i, [(f"test/registered/m/test_{i}.py", "test_long_" + "x" * 60, "E" * 300)],
                        when="2026-12-16T08:00:00Z", run=100 + i) for i in range(80)]
        big = rp.Reports(self.data, {j["job_id"]: j for j in many}, NOW).for_workflow("pr-test-amd.yml")[1]
        self.assertLessEqual(len(big), rp.SUMMARY_MAX_CHARS + 200)
        self.assertIn("more rows: every job's block below has its failures.", big)

    def test_a_job_the_summary_has_not_placed_yet(self):
        late = tlr.job(9, [("test/registered/d/test_d.py", "test_w", "OSError: x")], when="2026-12-16T09:00:00Z", run=9)
        analyses, summary = rp.Reports(self.data, {**BY_ID, 9: late}, NOW).for_workflow("pr-test-amd.yml")
        text = next(a["analysis"] for a in analyses if a["job_id"] == 9)
        self.assertIn("the ledger read it after the summary's last run; the next run places it.", text)
        self.assertNotIn("### Hypothesised Causes", text)
        self.assertIn("| not in a problem yet |", summary)

    def test_a_tests_parameters_share_a_row_and_many_tests_stay_out_of_the_table(self):
        params = tlr.job(11, [("test/registered/q/test_q.py", f"test_p[{i}]", "AssertionError") for i in range(3)]
                         + [(f"test/registered/z/test_{i}.py", "test_r", "AssertionError") for i in range(41)],
                         when="2026-12-16T08:00:00Z", run=11)
        ja = rp.Reports(self.data, {11: params}, NOW).for_workflow("pr-test-amd.yml")[0][0]
        self.assertIn("| `test/registered/q/test_q.py` | `test_p` (3 cases) | `AssertionError` |", ja["analysis"])
        self.assertIn("*… and 2 more failing tests: the job's log has them.*", ja["analysis"])
        rows = ft.deterministic_rows("pr-test-amd.yml", [ja])  # what the analyses' tracker reads stays tests
        self.assertTrue(rows and all(r["test_file"].endswith(".py") for r in rows))

    def test_a_job_with_no_failure_says_why_and_a_gate_by_design_is_none(self):
        mono = "sgl-project/sgl-amd-mono/pr-test-amd.yml"
        report = tlr.job(12, [], when="2026-12-16T08:00:00Z", run=12, name="report", workflow=mono)
        report["aggregator"] = True
        cut = tlr.job(13, [], when="2026-12-16T08:00:00Z", run=13, name="test (common)", workflow=mono)
        cut["superseded"] = True
        gate = tlr.job(14, [], when="2026-12-16T08:00:00Z", run=14, name="gate", workflow=mono)
        analyses, _ = rp.Reports(self.data, {12: report, 13: cut, 14: gate}, NOW).for_workflow(mono)
        self.assertEqual([a["job_id"] for a in analyses], [12, 13])  # its gate fails by design without run-ci
        self.assertIn("Not in a problem of the daily summary: it only lists other jobs' failures.", analyses[0]["analysis"])
        self.assertIn("a newer push to its PR, or the PR's close, cancelled it", analyses[1]["analysis"])

    def test_a_miles_workflows_checkout_is_not_shown_as_the_tested_code(self):
        miles = tlr.job(15, [("tests/e2e/test_m.py", "", "boom")], when="2026-12-16T08:00:00Z", run=15,
                        name="test-miles-mi35x (nightly-stage-c-2-gpu-mi350, linux-mi35x-gpu-8)",
                        workflow="nightly-test-amd-miles-rocm10.yml")
        ja = rp.Reports(self.data, {15: miles}, NOW).for_workflow("nightly-test-amd-miles-rocm10.yml")[0][0]
        self.assertIn("- **workflow checkout (the tested code is the image's)**: [`968a59a2f1`]", ja["analysis"])
        self.assertIn("image `rocm/sgl-dev:", ja["analysis"])

    def test_jobs_with_no_failure_of_their_own_are_no_failures_in_the_counts(self):
        report = tlr.job(16, [], when="2026-12-16T08:00:00Z", run=16, name="report")
        report["aggregator"] = True
        _, summary = rp.Reports(self.data, {**BY_ID, 16: report}, NOW).for_workflow("pr-test-amd.yml")
        self.assertIn("2 failures (2 failed jobs)", summary)
        self.assertIn("1 more failed job with no failure of its own", summary)
        self.assertNotIn("not in a problem yet", summary)

    def test_a_block_says_when_its_notes_were_written_and_that_the_agent_failed(self):
        data = {**self.data, "notice": "the gateway answered 503"}
        ja = rp.Reports(data, BY_ID, NOW).for_workflow("pr-test-amd.yml")[0][0]
        self.assertIn("> ⚠️ The daily summary's notes agent did not work in its last run (the gateway answered 503)", ja["analysis"])
        self.assertIn(f"notes for {self.rid} (written Dec 16 10:00)", ja["analysis"])
        self.assertNotIn("did not work", self.reports.for_workflow("pr-test-amd.yml")[0][0]["analysis"])

    def test_with_no_failed_job_in_the_window_there_is_no_report(self):
        self.assertEqual(self.reports.for_workflow("nightly-test-amd.yml"), ([], ""))


class PublishKeepsReportsTest(unittest.TestCase):
    def test_the_publish_keeps_reports_json_and_a_failed_write_is_no_failure(self):
        steps = tlr.TestSteps()
        with tempfile.TemporaryDirectory() as d:
            st = steps.store(d)
            rid = tlr.group_of(st.get("problems.json")[0], "test_a.py")
            st.put("notes.json", _notes(rid), None, "")
            with steps.patched(), mock.patch.object(lr, "report_day", return_value=("2026-12-16", 7)), \
                    mock.patch("daily_cross_workflow_summary.publish_summary") as publish:
                lr.publish_step("t", "b/r", st, NOW, None, "ledger", "w", analyses=False)
                kept = st.get(lr.REPORTS_FILE)[0]
                self.assertEqual(kept["problems"][rid]["title"], "accept_lens_pool is gone")
                publish.assert_called_once()
                with mock.patch.object(ledger.LocalStore, "put", side_effect=RuntimeError("409")), \
                        mock.patch("builtins.print") as said:
                    lr.publish_step("t", "b/r", st, NOW, None, "ledger", "w", analyses=False)  # the summary is out
                self.assertTrue(any(lr.REPORTS_FILE in str(c) for c in said.call_args_list))

    def test_only_the_ledger_mode_keeps_it(self):
        steps = tlr.TestSteps()
        with tempfile.TemporaryDirectory() as d:
            st = steps.store(d)
            with steps.patched():
                lr.publish_step("t", "b/r", st, NOW, None, "local", "")
            self.assertIsNone(st.get(lr.REPORTS_FILE)[0])


class LoadTest(unittest.TestCase):
    def test_it_reads_reports_json_and_two_days_of_jobs(self):
        with mock.patch.object(ledger, "GitHubStore") as store, \
                mock.patch.object(ledger, "load_jobs", return_value=[JOBS[0]]) as jobs:
            store.return_value.get.return_value = ({"problems": {}}, "v")
            reports = rp.load("t", "b/r", NOW)
        store.assert_called_once_with("t", "b/r")
        self.assertEqual(store.return_value.get.call_args.args, (lr.REPORTS_FILE,))
        self.assertEqual(jobs.call_args.kwargs["days"], 2)
        self.assertEqual(list(reports.jobs), [1])


if __name__ == "__main__":
    unittest.main()
